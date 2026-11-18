from __future__ import annotations

from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from beidou_alpha.panel import Panel
from beidou_alpha.portfolio import PortfolioParams
from beidou_cli import live_cmd
from beidou_cli.live_cmd import live_kill_switch, live_run
from beidou_live.engine import MAINNET_EQUITY_CAP_ENV, AccountGate, LiveEngine
from beidou_live.mainnet_execution import MainnetExecutionBlocked, MainnetLimits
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
