from __future__ import annotations

import json
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from beidou_alpha.panel import Panel
from beidou_alpha.portfolio import PortfolioParams
from beidou_cli import live_cmd
from beidou_cli.live_cmd import live_kill_switch, live_run
from beidou_live.alerts import WebhookAlerts
from beidou_live.engine import MAINNET_EQUITY_CAP_ENV, AccountGate, BreakerTripped, LiveEngine
from beidou_live.mainnet_execution import PLANNED_GROSS_ENV, MainnetExecutionBlocked, MainnetLimits
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import StateStore
from beidou_shared.types import OrderAck, OrderOutcomeUnknown, OrderRequest, Side
from tests.fakes.fake_venue import FakeVenue
from tests.live.fakes import FakeClock, FakeMarketData
from tests.live.test_live_loop import _config, _model, _prices

GATE = AccountGate("fapi.binance.com")
LIMITS = MainnetLimits(Decimal(1000), Decimal(2000), Decimal(4000), Decimal(200), 2, Decimal(10000))


class PilotVenue(FakeVenue):
    response_lost = False
    hide_order = False
    mismatch_leverage = False
    algo_open = False

    def __init__(self, prices: dict[str, float], store: StateStore) -> None:
        super().__init__(balance=10_000.0, prices=prices)
        self.store = store
        self.submissions: list[str] = []

    async def configured_leverage(self) -> dict[str, int]:
        return {} if self.mismatch_leverage else dict(self.leverage)

    async def has_open_algo_orders(self) -> bool:
        return self.algo_open

    async def place_order(self, request: OrderRequest) -> OrderAck:
        # Observe the durable copy as a different process would, before the mock exchange executes.
        assert self.store.load().mainnet_order_intent["client_order_id"] == request.client_order_id
        self.submissions.append(request.client_order_id)
        ack = await super().place_order(request)
        if self.response_lost:
            self.hide_order = True
            raise OrderOutcomeUnknown(
                "response lost after exchange fill", client_order_id=request.client_order_id, symbol=request.symbol
            )
        return ack

    async def query_order(self, symbol: str, client_order_id: str) -> OrderAck | None:
        if self.hide_order:
            return None
        return await super().query_order(symbol, client_order_id)


@pytest.fixture
def pilot(august_panel: Panel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LiveEngine:
    monkeypatch.setenv(MAINNET_EQUITY_CAP_ENV, "20000")
    market = FakeMarketData(august_panel, 400)
    store = StateStore(tmp_path / "live-mainnet")
    venue = PilotVenue(_prices(august_panel, 400), store)
    return LiveEngine(
        _config(
            tmp_path,
            account_gate=GATE,
            portfolio=PortfolioParams(vol_target=0.50),
            mainnet_limits=LIMITS,
            leverage=5,
        ),
        model=_model(),
        market=market,
        venue=venue,
        clock=FakeClock(market.bar_open_ms(400) + 5_000),
        store=store,
    )


def _order(pilot: LiveEngine, symbol: str, *, n: int = 0, reduce_only: bool = False) -> PlannedOrder:
    assert isinstance(pilot.venue, PilotVenue)
    price = pilot.venue.prices[symbol]
    rule = pilot.rules[symbol]
    steps = (rule.min_notional / (Decimal(str(price)) * rule.step_size)).to_integral_value(rounding=ROUND_CEILING)
    quantity = max(rule.min_qty, (steps + 1) * rule.step_size)
    if reduce_only:
        quantity = Decimal(str(abs(pilot.venue.qty[symbol])))
    return PlannedOrder(
        symbol,
        Side.SELL if reduce_only else Side.BUY,
        quantity,
        reduce_only,
        f"bd-test-{n}-{symbol}",
        0.0,
        0.0,
        0.0,
        price,
    )


async def _execute(pilot: LiveEngine, *orders: PlannedOrder) -> list:
    return await pilot._execute_orders(orders, {"orders": []}, bar_open_ms=1, decision_closes={})


def _restart(pilot: LiveEngine) -> LiveEngine:
    return LiveEngine(
        pilot.config,
        model=pilot.model,
        market=pilot.market,
        venue=pilot.venue,
        clock=pilot.clock,
        store=StateStore(pilot.store.directory),
    )


async def test_lost_response_stops_batch_and_reconciles_after_restart_with_switch_still_set(pilot: LiveEngine) -> None:
    await pilot.startup()
    first, second = (_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2])
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue.response_lost = True
    with pytest.raises(MainnetExecutionBlocked, match="unresolved"):
        await _execute(pilot, first, second)
    assert venue.submissions == [first.client_order_id]
    assert pilot.config.kill_switch_path.exists()
    assert pilot.store.load().mainnet_order_intent["client_order_id"] == first.client_order_id

    resumed = _restart(pilot)
    with pytest.raises(MainnetExecutionBlocked, match="still unresolved"):
        await resumed.startup()
    assert venue.submissions == [first.client_order_id]
    venue.hide_order = False
    await resumed.startup()
    assert resumed.store.load().mainnet_order_intent == {}
    assert resumed.config.kill_switch_path.exists()
    rows = resumed.store.read_jsonl(resumed.store.trades_path)
    assert [(row["client_order_id"], row["status"]) for row in rows] == [
        (first.client_order_id, "UNKNOWN"),
        (first.client_order_id, "FILLED"),
    ]
    assert rows[-1]["reconciled_after_interruption"]


async def test_order_ack_without_matching_position_does_not_clear_intent(pilot: LiveEngine) -> None:
    await pilot.startup()
    order = _order(pilot, pilot.managed_symbols()[0])
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue.response_lost = True
    with pytest.raises(MainnetExecutionBlocked):
        await _execute(pilot, order)
    venue.hide_order = False
    venue.qty[order.symbol] *= 2.0
    with pytest.raises(MainnetExecutionBlocked, match="still unresolved"):
        await _restart(pilot).startup()


async def test_restart_handles_power_loss_after_submission_and_before_return(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    order = _order(pilot, pilot.managed_symbols()[0])
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    place_order = venue.place_order

    async def exit_after_send(request: OrderRequest) -> OrderAck:
        await place_order(request)
        raise SystemExit("interrupted after send")

    monkeypatch.setattr(venue, "place_order", exit_after_send)
    with pytest.raises(SystemExit, match="interrupted"):
        await _execute(pilot, order)
    assert pilot.store.load().mainnet_order_intent
    assert not pilot.config.kill_switch_path.exists()

    resumed = _restart(pilot)
    await resumed.startup()
    assert resumed.config.kill_switch_path.exists()
    assert resumed.store.load().mainnet_order_intent == {}
    assert venue.submissions == [order.client_order_id]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("order", "MAINNET_ORDER_LIMIT"),
        ("symbol", "MAINNET_SYMBOL_LIMIT"),
        ("gross", "MAINNET_GROSS_LIMIT"),
        ("equity", "MAINNET_EQUITY_LIMIT"),
        ("daily", "MAINNET_DAILY_LOSS_LIMIT"),
        ("leverage", "MAINNET_LEVERAGE_READBACK"),
    ],
)
async def test_each_limit_refuses_risk_increase_but_preserves_reduce_only(
    pilot: LiveEngine, change: str, reason: str
) -> None:
    await pilot.startup()
    add_symbol, reduce_symbol = pilot.managed_symbols()[:2]
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue._fill(reduce_symbol, float(pilot.rules[reduce_symbol].step_size), venue.prices[reduce_symbol])
    add = _order(pilot, add_symbol)
    reduce = _order(pilot, reduce_symbol, reduce_only=True)
    notional = add.quantity * Decimal(str(add.price))
    if change == "order":
        pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, order_usdt=notional / 2))
    elif change == "symbol":
        pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, symbol_usdt=notional / 2))
    elif change == "gross":
        pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, gross_usdt=notional / 2))
    elif change == "equity":
        pilot.equity_cap = 9990.0
    elif change == "daily":
        pilot.state.day_start_equity = 11_000.0
    else:
        venue.mismatch_leverage = True
    with pytest.raises(MainnetExecutionBlocked, match=reason):
        await _execute(pilot, add, reduce)
    assert venue.submissions == [reduce.client_order_id]


async def test_startup_cannot_trade_while_conditional_orders_exist(pilot: LiveEngine) -> None:
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue.algo_open = True
    with pytest.raises(MainnetExecutionBlocked, match="conditional"):
        await pilot.startup()
    assert not venue.leverage and not venue.submissions


async def test_no_leverage_write_exceeds_the_limit_and_bad_readback_refuses_start(pilot: LiveEngine) -> None:
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue.mismatch_leverage = True
    with pytest.raises(MainnetExecutionBlocked, match="leverage readback"):
        await pilot.startup()
    assert set(venue.leverage.values()) == {LIMITS.leverage}
    assert not venue.submissions


@pytest.mark.parametrize("bypass", [["--allow-unvalidated"], ["--symbols", "BTCUSDT"]])
def test_cli_refuses_mainnet_evidence_and_universe_bypass_before_venue_build(bypass: list[str]) -> None:
    result = CliRunner().invoke(live_run, ["--profile", "config/live.mainnet.yaml", "--armed", "--mainnet", *bypass])
    assert result.exit_code == 1
    assert "validated evidence and the configured universe" in result.output


async def test_unknown_cycle_is_error_and_never_pings_success(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    assert isinstance(pilot.venue, PilotVenue)
    pilot.venue.response_lost = True
    pilot.deadman_url = "https://no-network.invalid"
    pilot.config = replace(
        pilot.config, mainnet_limits=replace(LIMITS, order_usdt=Decimal(5000), symbol_usdt=Decimal(5000))
    )

    async def no_ping(url: str) -> bool:
        pytest.fail("unresolved order cannot ping a success heartbeat")

    monkeypatch.setattr("beidou_live.deadman.ping", no_ping)
    assert await pilot.guarded_cycle(pilot.clock.now_ms() - 3_605_000) is None
    heartbeat = pilot.store.read_heartbeat()
    assert heartbeat and heartbeat["phase"] == "ERROR"
    assert "unresolved" in heartbeat["error"]
    assert len(pilot.venue.submissions) == 1


async def test_cli_cannot_release_an_unreconciled_mainnet_order(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    assert isinstance(pilot.venue, PilotVenue)
    pilot.venue.response_lost = True
    with pytest.raises(MainnetExecutionBlocked):
        await _execute(pilot, _order(pilot, pilot.managed_symbols()[0]))

    profile = {
        "venue": {"rest_url": "https://fapi.binance.com"},
        "guards": {"kill_switch_path": str(pilot.config.kill_switch_path)},
        "paths": {"state_dir": str(pilot.store.directory)},
    }
    monkeypatch.setattr(live_cmd, "load_profile", lambda _: profile)
    monkeypatch.setattr(live_cmd, "kill_switch_targets", lambda _: (pilot.config.kill_switch_path,))
    result = CliRunner().invoke(live_kill_switch, ["--profile", "unused", "--release"])
    assert result.exit_code == 1
    assert "must finish before releasing" in result.output
    assert pilot.config.kill_switch_path.exists()


async def test_each_add_checks_gross_again_after_the_previous_fill(pilot: LiveEngine) -> None:
    await pilot.startup()
    a, b = (_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2])
    notional_a = a.quantity * Decimal(str(a.price))
    notional_b = b.quantity * Decimal(str(b.price))
    cap = max(notional_a, notional_b)
    pilot.config = replace(
        pilot.config, mainnet_limits=replace(LIMITS, order_usdt=cap, symbol_usdt=cap, gross_usdt=cap)
    )
    assert isinstance(pilot.venue, PilotVenue)
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_GROSS_LIMIT"):
        await _execute(pilot, a, b)
    assert pilot.venue.submissions == [a.client_order_id]
    assert pilot.store.load().mainnet_order_intent == {}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("case", ["lost_buy", "lost_sell", "missing", "two_sides", "single_signal", "invalid"])
async def test_flat_side_minimum_preserves_target_directions(pilot: LiveEngine, dry_run: bool, case: str) -> None:
    limits = replace(LIMITS, planned_gross_usdt=Decimal(3400), allocation="side_minimum", leverage=10)
    pilot.config = replace(pilot.config, mainnet_limits=limits)
    await pilot.startup()
    pilot.config = replace(pilot.config, dry_run=dry_run)
    a, b = pilot.managed_symbols()[:2]
    buy = _order(pilot, a)
    sell = replace(_order(pilot, b), side=Side.SELL)
    targets = {a: 0.1, b: -0.1}
    orders = [buy, sell] if case == "two_sides" else [sell] if case == "lost_buy" else [buy]
    if case == "single_signal":
        targets[b] = 0
    if case == "invalid":
        targets[b] = float("nan")
    record: dict = {"orders": [], "positions_before": {}, "targets": targets}
    if case == "missing":
        del record["targets"]
    await pilot._execute_budgeted_batch(orders, record, bar_open_ms=1, decision_closes={})
    expected = len(orders) if case in {"two_sides", "single_signal"} else 0
    assert len(record["orders"]) == expected
    assert len(pilot.venue.submissions) == (0 if dry_run else expected)
    if not expected:
        assert record["batch_budget"]["blocking_reason"] == "MAINNET_ENTRY_DIRECTION_MISMATCH"
        assert record["batch_budget"]["planned_add_usdt"] == record["batch_budget"]["projected_gross_usdt"] == 0
        assert record["skipped"] == [{"symbol": orders[0].symbol, "reason": "MAINNET_ENTRY_DIRECTION_MISMATCH"}]
        assert not pilot.store.load().mainnet_order_intent


async def test_side_minimum_never_filters_a_reduce_only_exit(pilot: LiveEngine) -> None:
    limits = replace(LIMITS, planned_gross_usdt=Decimal(3400), allocation="side_minimum")
    pilot.config = replace(pilot.config, mainnet_limits=limits)
    await pilot.startup()
    a = pilot.managed_symbols()[0]
    pilot.venue._fill(a, float(pilot.rules[a].step_size), pilot.venue.prices[a])
    close = _order(pilot, a, reduce_only=True)
    await _execute(pilot, close)
    assert pilot.venue.submissions == [close.client_order_id]


async def test_batch_budget_rounds_and_sizes_all_adds_before_submitting(pilot: LiveEngine) -> None:
    await pilot.startup()
    orders = [_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2]]
    orders = [replace(order, quantity=order.quantity * 5) for order in orders]
    requested = sum(order.quantity * Decimal(str(order.price)) for order in orders)
    soft_cap = requested * Decimal("0.75")
    hard_cap = requested * Decimal("0.90")
    pilot.config = replace(
        pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=soft_cap, gross_usdt=hard_cap)
    )
    record: dict = {"orders": []}
    reports = await pilot._execute_orders(orders, record, bar_open_ms=1, decision_closes={})
    assert len(reports) == 2
    assert all(report.order.quantity < order.quantity for report, order in zip(reports, orders, strict=True))
    assert sum(report.order.quantity * Decimal(str(report.order.price)) for report in reports) <= soft_cap
    assert record["batch_budget"]["projected_gross_usdt"] <= float(soft_cap)
    assert pilot.store.load().mainnet_order_intent == {}


async def test_batch_flip_does_not_open_after_partial_reduction(
    pilot: LiveEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    order = _order(pilot, pilot.managed_symbols()[0])
    venue.qty[order.symbol] = float(order.quantity * 2)
    venue.entry[order.symbol] = order.price
    flip = replace(order, side=Side.SELL, quantity=order.quantity * 4)
    pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=Decimal("2000")))
    place = venue.place_order

    async def partial_reduction(request: OrderRequest) -> OrderAck:
        assert request.reduce_only
        ack = await place(replace(request, quantity=order.quantity))
        return replace(ack, status="CANCELED")

    monkeypatch.setattr(venue, "place_order", partial_reduction)
    record: dict = {"orders": []}
    reports = await pilot._execute_orders([flip], record, bar_open_ms=1, decision_closes={})
    assert len(reports) == 1
    assert reports[0].order.reduce_only
    assert venue.qty[order.symbol] == pytest.approx(float(order.quantity))
    assert record["skipped"] == [{"symbol": order.symbol, "reason": "BATCH_REDUCTION_NOT_CONFIRMED"}]
    assert pilot.store.load().mainnet_order_intent == {}


async def test_batch_preserves_daily_lock_and_records_the_held_cycle(pilot: LiveEngine) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue.balance -= float(LIMITS.daily_loss_usdt) + 1
    pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=Decimal("2000")))
    order = _order(pilot, pilot.managed_symbols()[0])
    record: dict = {"orders": []}
    assert await pilot._execute_orders([order], record, bar_open_ms=1, decision_closes={}) == []
    pilot._check_mainnet_pilot_completion(record)
    assert venue.submissions == []
    assert pilot.store.load().mainnet_pilot_day_stop == pilot.state.day
    assert record["guard_reasons"] == ["MAINNET_DAILY_LOSS_LIMIT"]
    assert record["batch_budget"]["blocking_reason"] == "MAINNET_DAILY_LOSS_LIMIT"
    record["orders"].append({"reduce_only": False})
    with pytest.raises(MainnetExecutionBlocked, match="daily loss stop"):
        pilot._check_mainnet_pilot_completion(record)
    record["orders"].clear()
    pilot.config = replace(pilot.config, mainnet_attended=True)
    with pytest.raises(MainnetExecutionBlocked, match="daily loss stop"):
        pilot._check_mainnet_pilot_completion(record)


async def test_batch_unknown_reduction_blocks_all_increases(pilot: LiveEngine) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    a, b = (_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2])
    venue.qty[a.symbol] = float(a.quantity)
    venue.entry[a.symbol] = a.price
    reduce = replace(a, reduce_only=True, side=Side.SELL)
    venue.response_lost = True
    pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=Decimal("2000")))
    with pytest.raises(MainnetExecutionBlocked, match="unresolved"):
        await _execute(pilot, b, reduce)
    assert venue.submissions == [reduce.client_order_id]
    assert pilot.store.load().mainnet_order_intent["client_order_id"] == reduce.client_order_id
    assert pilot.config.kill_switch_path.exists()


async def test_batch_rechecks_hard_cap_after_a_price_jump(pilot: LiveEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    a, b = (_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2])
    a = replace(a, quantity=a.quantity * 5)
    b = replace(b, quantity=b.quantity * 5)
    gross = sum(order.quantity * Decimal(str(order.price)) for order in (a, b))
    pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=gross, gross_usdt=gross + 1))
    place = venue.place_order

    async def jump_after_fill(request: OrderRequest) -> OrderAck:
        ack = await place(request)
        venue.prices[request.symbol] *= 4
        return ack

    monkeypatch.setattr(venue, "place_order", jump_after_fill)
    with pytest.raises(MainnetExecutionBlocked, match=r"MAINNET_(GROSS|SYMBOL)_LIMIT"):
        await _execute(pilot, a, b)
    assert venue.submissions == [a.client_order_id]
    assert pilot.store.load().mainnet_order_intent == {}


async def test_total_loss_durably_ends_pilot_and_preserves_reductions(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    symbol, held = pilot.managed_symbols()[:2]
    venue._fill(held, float(pilot.rules[held].step_size), venue.prices[held])
    venue.balance = 5000.0
    add, reduce = _order(pilot, symbol), _order(pilot, held, reduce_only=True)
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_PILOT_TOTAL_LOSS"):
        await _execute(pilot, add, reduce)
    assert venue.submissions == [reduce.client_order_id]
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_TOTAL_LOSS"
    assert pilot.config.kill_switch_path.exists()

    profile = {
        "venue": {"rest_url": "https://fapi.binance.com"},
        "paths": {"state_dir": str(pilot.store.directory)},
    }
    monkeypatch.setattr(live_cmd, "load_profile", lambda _: profile)
    release = CliRunner().invoke(live_kill_switch, ["--profile", "unused", "--release"])
    assert release.exit_code == 1 and "approval of a new trial" in release.output

    venue.balance = 8000.0
    pilot.config.kill_switch_path.unlink()
    resumed = _restart(pilot)
    await resumed.startup()
    assert resumed.config.kill_switch_path.exists()
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_PILOT_TOTAL_LOSS"):
        await _execute(resumed, _order(resumed, symbol, n=2))
    assert venue.submissions == [reduce.client_order_id]


async def test_first_equity_and_restarts_must_match_the_trial_principal(pilot: LiveEngine) -> None:
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    venue.balance = 9999.0
    with pytest.raises(MainnetExecutionBlocked, match="first mainnet equity"):
        await pilot.startup()
    assert not venue.leverage and not pilot.store.state_path.exists()
    venue.balance = 10000.0
    await pilot.startup()
    resumed = _restart(pilot)
    resumed.config = replace(resumed.config, mainnet_limits=replace(LIMITS, principal_usdt=Decimal(9000)))
    with pytest.raises(MainnetExecutionBlocked, match="does not match the recorded principal"):
        await resumed.startup()


async def test_cash_flow_even_when_net_zero_stops_risk_increase(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()

    async def transfers(since: int, now: int) -> list[dict[str, str]]:
        return [{"incomeType": "TRANSFER", "income": value} for value in ("2500", "-2500")]

    monkeypatch.setattr(pilot.venue, "income", transfers)
    await pilot._ingest_income(pilot.clock.now_ms(), 10000.0)
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_EXTERNAL_CASH_FLOW"
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_PILOT_EXTERNAL_CASH_FLOW"):
        await _execute(pilot, _order(pilot, pilot.managed_symbols()[0]))


async def test_fill_above_order_budget_stops_before_the_next_risk_increase(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    place = venue.place_order

    async def slipped_order(request: OrderRequest) -> OrderAck:
        ack = await place(request)
        return replace(ack, avg_price=float((LIMITS.order_usdt + 1) / ack.executed_qty))

    monkeypatch.setattr(venue, "place_order", slipped_order)
    first, second = (_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2])
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_PILOT_ORDER_FILL_LIMIT"):
        await _execute(pilot, first, second)
    assert venue.submissions == [first.client_order_id]
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_ORDER_FILL_LIMIT"
    assert not pilot.store.load().mainnet_order_intent


async def test_flat_pilot_below_stop_has_error_heartbeat(pilot: LiveEngine) -> None:
    await pilot.startup()
    assert isinstance(pilot.venue, PilotVenue)
    pilot.venue.balance = 5000.0
    assert await pilot.guarded_cycle(pilot.clock.now_ms() - 3_605_000) is None
    heartbeat = pilot.store.read_heartbeat()
    assert heartbeat is not None and heartbeat["phase"] == "ERROR"
    assert "MAINNET_PILOT_TOTAL_LOSS" in heartbeat["error"]
    assert not pilot.venue.submissions


async def test_attended_day_loss_stays_blocked_after_equity_rebounds(pilot: LiveEngine) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    await pilot.startup()
    assert isinstance(pilot.venue, PilotVenue)
    pilot.venue.balance = 9800.0
    order = _order(pilot, pilot.managed_symbols()[0])
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_DAILY_LOSS_LIMIT"):
        await _execute(pilot, order)
    pilot.venue.balance = 10000.0
    restarted = _restart(pilot)
    await restarted.startup()
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_DAILY_LOSS_LIMIT"):
        await _execute(restarted, order)
    assert restarted.state.mainnet_pilot_day_stop == restarted.state.day
    assert not pilot.venue.submissions


async def test_attended_pilot_cannot_cross_into_a_new_utc_day(pilot: LiveEngine) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    await pilot.startup()
    assert isinstance(pilot.clock, FakeClock)
    pilot.clock.advance(86400)
    resumed = _restart(pilot)
    await resumed.startup()
    assert resumed.store.load().mainnet_pilot_stop == "MAINNET_PILOT_WINDOW_ENDED"
    assert resumed.config.kill_switch_path.exists()


async def test_attended_pilot_rereads_late_transfer_from_start(pilot: LiveEngine, monkeypatch) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    await pilot.startup()
    started = pilot.state.mainnet_pilot_started_ms
    assert started is not None and isinstance(pilot.clock, FakeClock)
    pilot.clock.advance(20)
    pilot.state.last_income_ms = started + 10000

    async def income(start_ms: int, end_ms: int) -> list[dict[str, str]]:
        if start_ms <= started + 100 <= end_ms:
            return [{"incomeType": "TRANSFER", "income": "100"}]
        return []

    monkeypatch.setattr(pilot.venue, "income", income)
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_PILOT_EXTERNAL_CASH_FLOW"):
        await _execute(pilot, _order(pilot, pilot.managed_symbols()[0]))
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_EXTERNAL_CASH_FLOW"


async def test_attended_cash_flow_anchor_precedes_first_signed_snapshot(pilot: LiveEngine, monkeypatch) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    assert isinstance(pilot.clock, FakeClock) and isinstance(pilot.venue, PilotVenue)
    clock = pilot.clock
    transfer_time: int | None = None

    async def algo_orders() -> bool:
        nonlocal transfer_time
        clock.advance(1)
        transfer_time = clock.now_ms()
        clock.advance(1)
        return False

    async def income(start_ms: int, end_ms: int) -> list[dict[str, str]]:
        if transfer_time is not None and start_ms <= transfer_time <= end_ms:
            return [{"incomeType": "TRANSFER", "income": "1000"}]
        return []

    monkeypatch.setattr(pilot.venue, "has_open_algo_orders", algo_orders)
    monkeypatch.setattr(pilot.venue, "income", income)
    await pilot.startup()
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_EXTERNAL_CASH_FLOW"
    assert not pilot.venue.leverage


async def test_attended_day_stop_uses_venue_utc_around_host_midnight(pilot: LiveEngine, monkeypatch) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    assert isinstance(pilot.clock, FakeClock) and isinstance(pilot.venue, PilotVenue)
    clock = pilot.clock
    next_midnight = (clock.now_ms() // 86400000 + 1) * 86400000
    clock.advance((next_midnight - 10000 - clock.now_ms()) / 1000)
    monkeypatch.setattr(pilot.venue, "venue_time_ms", lambda: clock.now_ms() - 20000, raising=False)
    await pilot.startup()
    pilot.venue.balance = 9800.0
    order = _order(pilot, pilot.managed_symbols()[0])
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_DAILY_LOSS_LIMIT"):
        await _execute(pilot, order)
    original_day = pilot.state.day
    pilot.venue.balance = 10000.0
    clock.advance(15)
    resumed = _restart(pilot)
    await resumed.startup()
    assert resumed.state.day == original_day
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_DAILY_LOSS_LIMIT"):
        await _execute(resumed, order)


async def test_attended_final_readback_reports_position_and_stops_on_exposure(pilot: LiveEngine) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    await pilot.startup()
    assert isinstance(pilot.venue, PilotVenue)
    symbol = pilot.managed_symbols()[0]
    order = _order(pilot, symbol)
    await _execute(pilot, order)
    pilot.venue.prices[symbol] = float((LIMITS.symbol_usdt + 1) / order.quantity)
    record: dict = {}
    await pilot._readback_attended_pilot(record)
    assert record["pilot_readback"] == {"positions": 1, "ordinary_orders": 0, "conditional_orders": 0}
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_FINAL_EXPOSURE"


async def test_attended_final_readback_refuses_ordinary_open_orders(pilot: LiveEngine, monkeypatch) -> None:
    pilot.config = replace(pilot.config, mainnet_attended=True)
    await pilot.startup()
    order = _order(pilot, pilot.managed_symbols()[0])
    reports = await _execute(pilot, order)

    async def late_open_orders(symbol=None):
        return [reports[0].ack]

    monkeypatch.setattr(pilot.venue, "open_orders", late_open_orders)
    with pytest.raises(MainnetExecutionBlocked, match="outstanding ordinary or conditional orders"):
        await pilot._readback_attended_pilot({})
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_PILOT_FINAL_READBACK_FAILED"


@pytest.mark.parametrize(
    ("fields", "cap", "error"),
    [
        ({}, 20001.0, "account equity limit"),
        ({"principal_usdt": Decimal(20001)}, 20000.0, "account equity limit"),
        ({"symbol_usdt": Decimal(5001)}, 20000.0, "symbol"),
        ({"gross_usdt": Decimal(20001)}, 20000.0, "gross"),
        ({"leverage": 6}, 20000.0, "leverage"),
        ({"order_usdt": Decimal(2001)}, 20000.0, "20%"),
        ({"daily_loss_usdt": Decimal(3001)}, 20000.0, "30%"),
    ],
)
def test_approved_pilot_budget_is_an_upper_bound(fields: dict, cap: float, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        replace(LIMITS, **fields).check_pilot_budget(cap)


@pytest.mark.parametrize("tier", [1, 5, 6, 8, 10])
def test_budgeted_pilot_tiers_only(tier: int) -> None:
    trial = replace(LIMITS, planned_gross_usdt=Decimal(3400), leverage=tier)
    trial.check_pilot_budget(20000)
    with pytest.raises(ValueError, match="leverage"):
        replace(trial, leverage=11).check_pilot_budget(20000)
    with pytest.raises(ValueError, match="leverage"):
        replace(trial, planned_gross_usdt=None, leverage=6).check_pilot_budget(20000)


async def test_ten_is_a_ceiling_and_lower_venue_brackets_still_win(
    pilot: LiveEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = replace(LIMITS, planned_gross_usdt=Decimal(3400), leverage=10)
    pilot.config = replace(pilot.config, leverage_mode="by_vol", mainnet_limits=limits)
    snap = await pilot.startup()
    symbols = pilot.managed_symbols()

    async def brackets(day: str) -> dict:
        return {symbols[0]: [(100000.0, 3)]}

    monkeypatch.setattr(pilot, "_bracket_tables", brackets)
    targets = SimpleNamespace(asset_vol=dict.fromkeys(symbols, 0.001))
    row = await pilot._retier_leverage(targets, {}, snap)
    assert max(row["ideal"].values()) == 10
    assert row["set"][symbols[0]] == 3
    assert row["set"][symbols[1]] == 10
    assert max(pilot.venue.leverage.values()) == 10
    assert not pilot._mainnet_leverage_agrees(symbols[1], {symbols[1]: 11})
    assert not pilot.venue.submissions


async def test_budgeted_book_blocks_all_adds_on_partial_tier_drift_but_allows_exit(pilot: LiveEngine) -> None:
    pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=Decimal(3400), leverage=10))
    await pilot.startup()
    a, b, c = pilot.managed_symbols()[:3]
    pilot.venue.leverage[c] = 11
    pilot.venue._fill(b, float(pilot.rules[b].step_size), pilot.venue.prices[b])
    close = _order(pilot, b, reduce_only=True)
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_LEVERAGE_READBACK"):
        await _execute(pilot, _order(pilot, a), close)
    assert pilot.venue.submissions == [close.client_order_id]


async def test_bad_tier_ack_clears_previous_confirmation(pilot: LiveEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    await pilot.startup()
    symbol = pilot.managed_symbols()[0]

    async def wrong_ack(symbol: str, leverage: int) -> int:
        return 11

    monkeypatch.setattr(pilot.venue, "set_leverage", wrong_ack)
    sent, refused = await pilot._push_leverage({symbol: 10}, reassert=True)
    assert not sent and symbol in refused
    assert symbol not in pilot.state.leverage_set
    assert not pilot.venue.submissions


async def test_mainnet_flatten_stops_after_lost_receipt_and_recovers_above_cap(pilot: LiveEngine) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    first, second = pilot.managed_symbols()[:2]
    for symbol in (first, second):
        venue.qty[symbol] = -2.0
        venue.entry[symbol] = venue.prices[symbol]
    venue.balance = 21_000.0
    venue.response_lost = True

    with pytest.raises(MainnetExecutionBlocked, match="unresolved"):
        await pilot.flatten()
    (pending_id,) = venue.submissions
    assert first not in await venue.positions() and venue.qty[second] == -2.0
    assert pilot.store.load().mainnet_order_intent["client_order_id"] == pending_id
    assert pilot.config.kill_switch_path.is_file()

    resumed = _restart(pilot)
    with pytest.raises(RuntimeError, match=r"above the 20,000\.00 cap"):
        await resumed.startup()
    with pytest.raises(MainnetExecutionBlocked, match="still unresolved"):
        await resumed.reconcile_mainnet_order()
    assert venue.submissions == [pending_id]
    venue.hide_order = venue.response_lost = False

    assert await resumed.reconcile_mainnet_order()
    assert not await resumed.reconcile_mainnet_order()
    assert venue.submissions == [pending_id]
    assert pilot.config.kill_switch_path.is_file()
    assert pilot.store.load().mainnet_order_intent == {}
    trades = pilot.store.read_jsonl(pilot.store.trades_path)
    assert [(row["status"], row["flatten"]) for row in trades] == [("UNKNOWN", True), ("FILLED", True)]
    assert trades[-1]["reconciled_after_interruption"]

    (remaining,) = await resumed.flatten()
    assert remaining.order.reduce_only and remaining.status == "FILLED"
    assert await venue.positions() == {}
    assert venue.submissions.count(pending_id) == 1


@pytest.mark.parametrize("mode", ["recover", "busy", "corrupt"])
def test_mainnet_flatten_recovery_command(tmp_path, monkeypatch, mode: str) -> None:
    profile = {"venue": {"rest_url": "https://fapi.binance.com"}}
    store = StateStore(tmp_path)
    state = store.load()
    state.venue_host = GATE.host
    state.mainnet_order_intent = {"reduce_only": True}
    store.save(state)
    if mode == "corrupt":
        store.state_path.write_text("{")
    original_state = store.state_path.read_bytes()
    calls: list[str] = []

    class RecoveryEngine:
        def __init__(self, *args, **kwargs) -> None:
            assert kwargs["state"].mainnet_order_intent == state.mainnet_order_intent

        async def reconcile_mainnet_order(self) -> bool:
            calls.append("reconcile")
            return True

        async def flatten(self) -> list:
            pytest.fail("these cases must not submit orders")

        async def aclose(self) -> None:
            calls.append("close")

    def engage(*args) -> Path:
        calls.append("engage")
        return tmp_path / "KILL_SWITCH"

    lock_path = tmp_path / "account.lock"
    monkeypatch.setattr(live_cmd, "account_lock_path", lambda _: lock_path)
    monkeypatch.setattr(live_cmd, "load_profile", lambda *_: profile)
    monkeypatch.setattr(live_cmd, "build_store", lambda *_, **__: store)
    monkeypatch.setattr(live_cmd, "build_venue", lambda *_, **__: RecoveryEngine.__new__(RecoveryEngine))
    monkeypatch.setattr(live_cmd, "build_model_from_profile", lambda *_: (None, None))
    monkeypatch.setattr(live_cmd, "build_market_data", lambda *_: None)
    monkeypatch.setattr(live_cmd, "resolve_universe", lambda *_: [])
    monkeypatch.setattr(
        live_cmd,
        "live_config",
        lambda *_, **__: replace(_config(tmp_path, account_gate=GATE), kill_switch_path=tmp_path / "KILL_SWITCH"),
    )
    monkeypatch.setattr(live_cmd, "engage_kill_switch", engage)
    monkeypatch.setattr(live_cmd, "LiveEngine", RecoveryEngine)

    args = ["--profile", "config/live.mainnet.yaml", "--mainnet"]
    runner = CliRunner()
    if mode == "busy":
        with live_cmd.SingleInstanceLock(lock_path):
            result = runner.invoke(live_cmd.live_flatten, [*args, "--yes"])
        assert result.exit_code == 1 and "another mainnet writer is running" in result.output
        assert calls == ["engage", "close"]
    elif mode == "corrupt":
        result = runner.invoke(live_cmd.live_flatten, [*args, "--yes"])
        assert result.exit_code == 1 and "mainnet state is unreadable" in result.output
        assert calls == ["engage", "close"]
    else:
        result = runner.invoke(live_cmd.live_flatten, [*args, "--reconcile-only"])
        assert result.exit_code == 0, result.output
        assert calls == ["reconcile", "close"]
    assert store.state_path.read_bytes() == original_state


@pytest.mark.parametrize("flags", [["--reconcile-only"], ["--mainnet", "--reconcile-only", "--yes"]])
def test_reconciliation_is_a_separate_mainnet_read_mode(flags: list[str]) -> None:
    result = CliRunner().invoke(live_cmd.live_flatten, flags)
    assert result.exit_code == 1 and "--reconcile-only requires --mainnet" in result.output


@pytest.mark.parametrize("delivery", ["accepted", "refused", "conditional_unreadable"])
async def test_over_cap_stops_the_cycle_and_records_operator_handoff(
    pilot: LiveEngine, monkeypatch, delivery: str
) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    symbol = pilot.managed_symbols()[0]
    venue.qty[symbol] = -2.0
    venue.entry[symbol] = venue.prices[symbol]
    venue.balance = 21_000.0
    venue.algo_open = True
    sent: list[str] = []

    def deliver(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["content"]["text"])
        return httpx.Response(200, json={"code": 123 if delivery == "refused" else 0})

    async def conditional_unreadable() -> bool:
        raise OSError("private error detail")

    if delivery == "conditional_unreadable":
        monkeypatch.setattr(venue, "has_open_algo_orders", conditional_unreadable)
    pilot.alerts = WebhookAlerts("https://open.larksuite.com/mock", transport=httpx.MockTransport(deliver))

    bar = pilot.clock.now_ms() - 3_605_000
    failure = MainnetExecutionBlocked if delivery == "refused" else BreakerTripped
    with pytest.raises(failure, match="MAINNET_EQUITY_LIMIT"):
        await pilot.guarded_cycle(bar)
    assert venue.submissions == []
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_EQUITY_LIMIT"
    assert pilot.config.kill_switch_path.is_file()
    heartbeat = pilot.store.read_heartbeat()
    assert heartbeat and heartbeat["phase"] == "ERROR"
    snapshot, receipt = pilot.store.read_jsonl(pilot.store.mainnet_handoff_path)
    assert snapshot["stage"] == "equity-cap"
    assert snapshot["positions"] == {symbol: -2.0}
    assert snapshot["gross_usdt"] == abs(2 * venue.prices[symbol])
    assert snapshot["ordinary_open_orders"] == 0 and snapshot["pending_order"] is None
    assert snapshot["conditional_orders_open"] is (None if delivery == "conditional_unreadable" else True)
    assert receipt["delivered"] is (delivery != "refused")
    assert len(sent) == 1 and symbol in sent[0] and "private error detail" not in sent[0]


@pytest.mark.parametrize("mode", ["normal", "partial", "unknown", "ordinary", "conditional", "unreadable"])
async def test_mainnet_operator_exit_readbacks(pilot: LiveEngine, monkeypatch, mode: str) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    first, second = pilot.managed_symbols()[:2]
    for symbol in (first, second):
        venue.qty[symbol] = -2.0
        venue.entry[symbol] = venue.prices[symbol]
    venue.balance = 21_000.0
    if mode == "normal":
        assert len(await pilot.flatten()) == 2
    else:
        if mode == "partial":
            venue.fill_ratios[first] = 0.5
        elif mode == "unknown":
            venue.response_lost = True
        elif mode == "conditional":
            venue.algo_open = True
        elif mode == "ordinary":

            async def open_orders():
                return [object()]

            monkeypatch.setattr(venue, "open_orders", open_orders)
        else:

            async def unreadable():
                raise OSError("positions unavailable")

            monkeypatch.setattr(venue, "positions", unreadable)
        with pytest.raises(MainnetExecutionBlocked):
            await pilot.flatten()
    evidence = pilot.store.read_jsonl(pilot.store.mainnet_handoff_path)
    before, after = (row for row in evidence if row["stage"] != "alert-receipt")
    assert before["stage"] == "exit-before"
    assert before["positions"] == (None if mode == "unreadable" else {first: -2.0, second: -2.0})
    assert after["stage"] == ("exit-after" if mode == "normal" else "exit-incomplete")
    if mode == "normal":
        assert after["positions"] == {} and after["conditional_orders_open"] is False
    elif mode == "conditional":
        assert not venue.submissions and after["conditional_orders_open"] is True
    elif mode == "ordinary":
        assert not venue.submissions and after["ordinary_open_orders"] == 1
    elif mode == "unreadable":
        assert not venue.submissions and not after["readback_complete"] and after["positions"] is None
    else:
        assert len(venue.submissions) == 1 and after["positions"][second] == -2.0
        assert after["pending_order"] == (venue.submissions[0] if mode == "unknown" else None)


async def test_equity_breach_between_orders_stops_the_remaining_increases(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    first, second = (_order(pilot, symbol) for symbol in pilot.managed_symbols()[:2])
    place = venue.place_order

    async def first_fill_then_breach(request: OrderRequest) -> OrderAck:
        ack = await place(request)
        venue.balance = 21_000.0
        return ack

    monkeypatch.setattr(venue, "place_order", first_fill_then_breach)
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_EQUITY_LIMIT"):
        await _execute(pilot, first, second)
    assert venue.submissions == [first.client_order_id]
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_EQUITY_LIMIT"
    assert pilot.config.kill_switch_path.is_file()


@pytest.mark.parametrize("extra", [["--armed", "--mainnet"], ["--dry-run"]])
def test_budget_requires_paper_or_the_attended_mainnet_entry(monkeypatch, extra: list[str]) -> None:
    monkeypatch.setenv(PLANNED_GROSS_ENV, "180")
    result = CliRunner().invoke(live_run, ["--profile", "config/live.mainnet.yaml", *extra])
    assert result.exit_code == 1
    assert "requires mainnet-profile Paper or --attended-pilot" in result.output


def test_attended_mainnet_requires_an_explicit_planning_budget(monkeypatch) -> None:
    monkeypatch.delenv(PLANNED_GROSS_ENV, raising=False)
    terminal = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(live_cmd, "sys", SimpleNamespace(stdin=terminal, stdout=terminal, stderr=terminal))
    result = CliRunner().invoke(
        live_run,
        ["--profile", "config/live.mainnet.yaml", "--armed", "--mainnet", "--attended-pilot", "--cycles", "1"],
    )
    assert result.exit_code == 1 and PLANNED_GROSS_ENV in result.output


@pytest.mark.parametrize("planned", ["", "not-a-number", "NaN", "Infinity", "0", "200", "201"])
def test_planned_gross_must_be_finite_positive_and_strictly_below_hard_cap(monkeypatch, planned: str) -> None:
    for flag, limit in {
        "ORDER_USDT": 100,
        "SYMBOL_USDT": 100,
        "GROSS_USDT": 200,
        "DAILY_LOSS_USDT": 10,
        "LEVERAGE": 1,
    }.items():
        monkeypatch.setenv(f"BEIDOU_MAINNET_MAX_{flag}", str(limit))
    monkeypatch.setenv(PLANNED_GROSS_ENV, planned)
    with pytest.raises(ValueError, match=PLANNED_GROSS_ENV):
        MainnetLimits.from_env(paper_balance=500)


async def test_batch_quote_jump_on_last_fill_latches_the_hard_limit(pilot: LiveEngine, monkeypatch) -> None:
    await pilot.startup()
    venue = pilot.venue
    assert isinstance(venue, PilotVenue)
    order = _order(pilot, pilot.managed_symbols()[0])
    gross = Decimal(str(order.price)) * order.quantity
    candidate = replace(LIMITS, planned_gross_usdt=gross + 1, gross_usdt=gross + 2)
    pilot.config = replace(pilot.config, mainnet_limits=candidate)
    place = venue.place_order

    async def jump_after_fill(request: OrderRequest) -> OrderAck:
        ack = await place(request)
        venue.prices[request.symbol] *= 2
        return ack

    monkeypatch.setattr(venue, "place_order", jump_after_fill)
    with pytest.raises(MainnetExecutionBlocked, match="MAINNET_GROSS_LIMIT"):
        await _execute(pilot, order)
    assert venue.submissions == [order.client_order_id]
    assert not pilot.store.load().mainnet_order_intent
    assert pilot.store.load().mainnet_pilot_stop == "MAINNET_GROSS_LIMIT"
    assert pilot.config.kill_switch_path.is_file()


async def test_planned_budget_below_exchange_minimum_sends_nothing(pilot: LiveEngine) -> None:
    await pilot.startup()
    assert isinstance(pilot.venue, PilotVenue)
    pilot.config = replace(pilot.config, mainnet_limits=replace(LIMITS, planned_gross_usdt=Decimal("1")))
    order = _order(pilot, pilot.managed_symbols()[0])
    record: dict = {"orders": []}
    assert await pilot._execute_orders([order], record, bar_open_ms=1, decision_closes={}) == []
    assert pilot.venue.submissions == []
    assert record["skipped"] == [{"symbol": order.symbol, "reason": "BATCH_BUDGET_BELOW_MINIMUM"}]


@pytest.mark.parametrize("signed", [False, True])
def test_attended_budget_wiring_and_mainnet_signoff(tmp_path, monkeypatch, signed: bool) -> None:
    for suffix, value in {
        "EQUITY_USDT": 550,
        "ORDER_USDT": 100,
        "SYMBOL_USDT": 100,
        "GROSS_USDT": 200,
        "DAILY_LOSS_USDT": 10,
        "LEVERAGE": 1,
        "PLANNED_GROSS_USDT": 180,
    }.items():
        monkeypatch.setenv(f"BEIDOU_MAINNET_MAX_{suffix}", str(value))
    monkeypatch.setenv("BEIDOU_MAINNET_PILOT_PRINCIPAL_USDT", "500")
    monkeypatch.setenv("BEIDOU_ALERTS_WEBHOOK_URL", "https://open.larksuite.com/mock")
    terminal = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(live_cmd, "sys", SimpleNamespace(stdin=terminal, stdout=terminal, stderr=terminal))
    monkeypatch.setattr(live_cmd, "signal", SimpleNamespace(SIGTERM=15, SIGINT=2, signal=lambda *_: None))
    monkeypatch.setattr(live_cmd, "resolve_universe", lambda *_, **__: ["BTCUSDT"])
    monkeypatch.setattr(live_cmd, "registry_evidence_problems", lambda *_, **__: [])
    monkeypatch.setattr(
        live_cmd, "registry_dataset_problems", lambda *_, **__: SimpleNamespace(blocking=[], advisory=[])
    )
    monkeypatch.setattr(live_cmd, "build_store", lambda *_, **__: StateStore(tmp_path / "state"))
    release = live_cmd.venue_release
    monkeypatch.setattr(
        live_cmd,
        "venue_release",
        lambda *a, **kw: replace(release(*a, **kw), signoff_path=tmp_path / "ISOLATED_SIGNOFF"),
    )

    class MockVenue:
        async def aclose(self) -> None:
            pass

    class MockEngine:
        universe = ("BTCUSDT",)

        def __init__(self, config, **kwargs) -> None:
            assert config.mainnet_attended and not config.dry_run
            assert config.mainnet_limits.planned_gross_usdt == 180
            assert config.mainnet_limits.gross_usdt == 200
            assert config.mainnet_limits.principal_usdt == 500
            assert kwargs["pool"] is None
            assert isinstance(kwargs["venue"], MockVenue)

        async def run(self, cycles, **kwargs) -> int:
            assert cycles == 1
            return 1

    monkeypatch.setattr(live_cmd, "build_market_data", lambda *_: MockVenue())
    monkeypatch.setattr(live_cmd, "LiveEngine", MockEngine)
    profile = str(Path("config/live.mainnet.yaml").resolve())
    if signed:
        from beidou_exchange.guard import mainnet_refusal

        monkeypatch.setenv("BEIDOU_MAINNET_API_KEY", "test-mainnet-key")
        monkeypatch.setattr(live_cmd, "approval_fingerprint", lambda **_: "expected-fingerprint")
        monkeypatch.setattr(live_cmd, "APP_SUPPORT", tmp_path)
        (tmp_path / "ISOLATED_SIGNOFF").write_text(
            f"profile: {profile}\napproval:\n  id: test-pilot\n  starts_at: '2000-01-01T00:00:00Z'\n"
            "  expires_at: '2099-01-01T00:00:00Z'\n  fingerprint: expected-fingerprint\n"
        )

        def build_venue(*args, mainnet):
            assert mainnet_refusal(mainnet) is None
            return MockVenue()

        monkeypatch.setattr(live_cmd, "build_venue", build_venue)

    result = CliRunner().invoke(
        live_run,
        [
            "--profile",
            profile,
            "--armed",
            "--mainnet",
            "--attended-pilot",
            "--cycles",
            "1",
            "--data-root",
            str(tmp_path),
        ],
    )
    if signed:
        assert result.exit_code == 0, result.exception
        assert "completed 1 cycle(s)" in result.output
    else:
        assert result.exit_code == 1 and "no operator sign-off" in result.output
