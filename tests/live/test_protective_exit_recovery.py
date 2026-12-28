"""Disconnection and fill recovery through the isolated Paper startup path."""

from dataclasses import replace
from decimal import Decimal

import pytest

from beidou_live.engine import CONTINUOUS_PAPER_GATE
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.paper import PaperVenue
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import StateStore
from beidou_shared.types import InstrumentRules, OrderRequest, Side
from scripts.demo_parity import Archive, configuration
from scripts.protected_replay import ProtectedReplay
from scripts.protection import plan_stop
from tests.live.fakes import FakeClock

CAPITAL = Decimal("166.50")
SYMBOLS = ("BNBUSDT", "ETHUSDT")
RULES = {s: InstrumentRules(s, Decimal(".1"), Decimal(".01"), Decimal(".01"), Decimal(5)) for s in SYMBOLS}


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    clock = FakeClock(1794963659000)
    monkeypatch.setenv(CONTINUOUS_PAPER_GATE.cap_env, str(CAPITAL + 10))
    model, cfg = configuration(SYMBOLS, tmp_path, CAPITAL, research_vol=0.35)

    def build(loss_budget=None):
        limits = replace(cfg.mainnet_limits, continuous_loss_usdt=loss_budget)
        venue = PaperVenue(
            rules=RULES,
            balance=float(CAPITAL),
            fee_rate=0.0005,
            state_path=tmp_path / "venue.json",
            now_ms=clock.now_ms,
        )
        if not venue.prices:
            venue.mark(dict.fromkeys(SYMBOLS, 100))
        engine = ProtectedReplay(
            replace(cfg, mainnet_limits=limits),
            model=model,
            market=Archive.__new__(Archive),
            venue=venue,
            clock=clock,
            store=StateStore(tmp_path),
        )
        return venue, engine

    return clock, build


async def open_protected(venue, engine, symbol, side):
    order = await venue.place_order(OrderRequest(symbol, side, Decimal(".1"), "entry-" + symbol))
    engine.store.append_trade(
        {
            "symbol": symbol,
            "side": side.value,
            "status": "FILLED",
            "client_order_id": order.client_order_id,
            "order_id": order.order_id,
            "executed_qty": str(order.executed_qty),
        }
    )
    positions = await venue.positions()
    stop = plan_stop(
        positions[symbol],
        RULES[symbol],
        order.client_order_id,
        Decimal(".01"),
        units=Decimal(6),
        distance_cap=Decimal(".2"),
    )
    await engine.protection.after_fill(symbol, positions, engine.ledger(), stop)
    return stop


async def simulate_trigger(venue, book, stop, size=".1", status="FILLED"):
    side = Side(stop.side)
    venue.mark({stop.symbol: float(Decimal(stop.trigger) + side.sign * Decimal(2))})
    ack = await venue.place_order(OrderRequest(stop.symbol, side, Decimal(size), stop.client_id, reduce_only=True))
    venue.orders[stop.client_id] = replace(ack, status=status)
    venue.save()
    await book.cancel(stop)


@pytest.mark.parametrize("interrupt", ["none", "append", "journal"])
async def test_restart_reconciles_long_and_short_once(scenario, monkeypatch, interrupt):
    clock, build = scenario
    venue, first = build()
    await first.startup()
    clock.advance(1)
    stops = [
        await open_protected(venue, first, s, side) for s, side in zip(SYMBOLS, (Side.BUY, Side.SELL), strict=True)
    ]
    clock.advance(60)
    for stop in stops:
        await simulate_trigger(venue, first.protection.book, stop)

    class PowerCut(BaseException):
        pass

    _, interrupted = build()
    if interrupt != "none":
        if interrupt == "append":
            append = interrupted.store.append_trade

            def stop_after_first(row):
                append(row)
                raise PowerCut

            monkeypatch.setattr(interrupted.store, "append_trade", stop_after_first)
        else:

            def stop_before_commit(*args):
                raise PowerCut

            monkeypatch.setattr(interrupted.protection, "save", stop_before_commit)
        with pytest.raises(PowerCut):
            await interrupted.startup()

    venue, recovered = build()

    async def refuse_write(*args, **kwargs):
        pytest.fail("recovery attempted a venue write")

    monkeypatch.setattr(venue, "place_order", refuse_write)
    monkeypatch.setattr(venue, "set_leverage", refuse_write)
    await recovered.startup()
    rows = recovered.store.read_jsonl(recovered.store.trades_path)
    assert len(rows) == len(venue.orders) == 4
    assert {row["client_order_id"] for row in rows if row.get("protective_exit")} == {s.client_id for s in stops}
    assert recovered.ledger() == await venue.positions() == {}
    assert recovered.protection.load() == ({}, {})
    assert recovered.state.continuous_freeze == "PAPER_STOP_FILLED_FREEZE"

    _, restarted = build()
    await restarted.startup()
    equity = (await restarted.venue.account()).equity
    await restarted._ingest_income(clock.now_ms(), equity)
    _, again = build()
    await again.startup()
    await again._ingest_income(clock.now_ms(), equity)
    attribution = again.store.read_jsonl(again.store.attribution_path)
    assert sum(row["total"] for row in attribution) == pytest.approx(equity - float(CAPITAL))
    assert sum(len(row["venue_income_ids"]) for row in attribution) == 6
    assert len(again.store.read_jsonl(again.store.trades_path)) == 4
    assert not again.state.mainnet_pilot_stop


@pytest.mark.parametrize("outcome", ["missing", "active_partial", "terminal_partial", "foreign_delta"])
async def test_unverified_exit_or_uncovered_residual_blocks(scenario, outcome):
    clock, build = scenario
    venue, first = build()
    await first.startup()
    stop = await open_protected(venue, first, SYMBOLS[0], Side.BUY)
    clock.advance(60)
    if outcome == "missing":
        await first.protection.book.cancel(stop)
    elif outcome == "foreign_delta":
        await simulate_trigger(venue, first.protection.book, stop)
        await venue.place_order(OrderRequest(SYMBOLS[1], Side.BUY, Decimal(".1"), "external"))
    else:
        status = "CANCELED" if outcome == "terminal_partial" else "PARTIALLY_FILLED"
        await simulate_trigger(venue, first.protection.book, stop, ".04", status)

    for _ in range(2):
        venue, recovered = build()
        with pytest.raises(MainnetExecutionBlocked, match="protection requires reconciliation"):
            await recovered.startup()
        protected = recovered.store.read_jsonl(recovered.store.trades_path)[1:]
        if outcome == "terminal_partial":
            assert len(protected) == 1 and protected[0]["status"] == "PARTIAL"
            assert recovered.ledger()[stop.symbol] == Decimal(".06")
        else:
            assert protected == []
        assert recovered.state.mainnet_pilot_stop == "PAPER_PROTECTION_UNRESOLVED"
        assert recovered.config.kill_switch_path.exists()


async def test_stop_reconciled_at_submission_blocks_stale_entry_and_allows_other_exit(scenario):
    clock, build = scenario
    venue, engine = build()
    await engine.startup()
    clock.advance(1)
    stop = await open_protected(venue, engine, SYMBOLS[0], Side.BUY)
    await open_protected(venue, engine, SYMBOLS[1], Side.BUY)
    await simulate_trigger(venue, engine.protection.book, stop)
    record = {"orders": []}
    stamp = clock.now_ms() - 3600000
    entry = PlannedOrder(SYMBOLS[0], Side.BUY, Decimal(".1"), False, "stale-add", 0.1, 10, 20, 100)
    with pytest.raises(MainnetExecutionBlocked, match="risk frozen"):
        await engine._submit_mainnet_order(entry, 0.1, record, bar_open_ms=stamp, decision_closes={})
    stale_close = replace(entry, side=Side.SELL, reduce_only=True, client_order_id="stale-reduce")
    with pytest.raises(MainnetExecutionBlocked, match="planned quantity changed"):
        await engine._submit_mainnet_order(stale_close, 0.1, record, bar_open_ms=stamp, decision_closes={})
    close = replace(stale_close, symbol=SYMBOLS[1], client_order_id="confirmed-reduce")
    report = await engine._submit_mainnet_order(close, 0.1, record, bar_open_ms=stamp, decision_closes={})
    assert report and report.status == "FILLED"
    assert engine.ledger() == await venue.positions() == {}
    assert await engine.protection.book.read() == []
    assert set(venue.orders).isdisjoint({"stale-add", "stale-reduce"})


async def test_optional_loss_budget_survives_rollover_profit_and_restart(scenario):
    clock, build = scenario
    venue, first = build(Decimal(3))
    await first.startup()
    day = first.state.day
    assert first._mainnet_pilot_reason(float(CAPITAL - 1)) == "MAINNET_DAILY_LOSS_LIMIT"
    clock.advance(24 * 3600)
    first._roll_day(clock.now_ms(), float(CAPITAL - Decimal("2.5")))
    assert first.state.day != day
    assert first._mainnet_pilot_reason(float(CAPITAL - Decimal("2.5"))) is None
    venue.balance = float(CAPITAL - 3)
    venue.save()
    assert first._mainnet_pilot_reason(venue.balance) == "PAPER_TOTAL_LOSS_FREEZE"
    clock.advance(24 * 3600)
    venue.balance = float(CAPITAL + 1)
    venue.save()
    _, restart = build(Decimal(3))
    await restart.startup()
    assert restart._mainnet_pilot_reason(venue.balance) == "PAPER_TOTAL_LOSS_FREEZE"
    assert not restart.state.mainnet_pilot_stop and not venue.orders


@pytest.mark.parametrize("drift", ["remove", "increase", "cap", "protection", "missing", "anchor"])
async def test_reject_policy_drift_before_leverage(scenario, monkeypatch, drift):
    _, build = scenario
    _, first = build(Decimal(3))
    await first.startup()
    if drift == "missing":
        first.state.continuous_budget_digest = None
    if drift == "anchor":
        first.state.day_start_equity = None
    first.store.save(first.state)
    venue, recovered = build({"remove": None, "increase": Decimal(4)}.get(drift, Decimal(3)))
    if drift == "cap":
        monkeypatch.setenv(CONTINUOUS_PAPER_GATE.cap_env, str(CAPITAL + 20))
    if drift == "protection":
        recovered._stop_distance_cap = Decimal(".30")

    async def forbidden(*args):
        pytest.fail("must not write leverage before restart validation")

    monkeypatch.setattr(venue, "set_leverage", forbidden)
    with pytest.raises(MainnetExecutionBlocked, match=r"continuous budget|daily equity baseline"):
        await recovered.startup()
    assert not venue.orders


@pytest.mark.parametrize("kind", ["TRANSFER", "INTERNAL_TRANSFER", "UNKNOWN", None])
@pytest.mark.parametrize("at_boundary", [False, True])
async def test_cash_change_latched_before_leverage_keeps_protection(scenario, monkeypatch, kind, at_boundary):
    clock, build = scenario
    venue, engine = build(Decimal(3))
    await engine.startup()
    stop = await open_protected(venue, engine, SYMBOLS[0], Side.BUY)
    anchor = engine.state.day_start_equity
    if not at_boundary:
        clock.advance(2)
    # Net zero should still invalidate the approved principal.
    for delta in (10, -10):
        venue.income_log.append({"incomeType": kind, "time": clock.now_ms(), "income": delta, "asset": "USDT"})
    venue.save()
    clock.advance(86400)

    async def forbidden(*args):
        pytest.fail("unexpected venue mutation")

    for _ in range(2):
        venue, restarted = build(Decimal(3))
        monkeypatch.setattr(venue, "set_leverage", forbidden)
        monkeypatch.setattr(venue, "place_order", forbidden)
        with pytest.raises(MainnetExecutionBlocked, match="cash flow"):
            await restarted.startup()
        assert restarted.state.day_start_equity == anchor
        assert restarted.store.load().mainnet_pilot_stop == "MAINNET_PILOT_EXTERNAL_CASH_FLOW"
        assert restarted.config.kill_switch_path.exists()
        assert await restarted.protection.book.read() == [stop]


@pytest.mark.parametrize("issue", ["day", "transfer", "loss", "daily", "backwards"])
async def test_recheck_immediately_before_increase(scenario, issue):
    clock, build = scenario
    venue, engine = build(Decimal(3))
    await engine.startup()
    if issue == "day":
        clock.advance(86400)
    elif issue == "transfer":
        venue.income_log.append({"time": clock.now_ms(), "incomeType": "TRANSFER", "income": 1})
    elif issue == "backwards":
        clock.advance(-2)
    else:
        venue.balance -= 3 if issue == "loss" else 1
    order = PlannedOrder(SYMBOLS[0], Side.BUY, Decimal(".1"), False, "new", 0.1, 0, 10, 100)
    with pytest.raises(MainnetExecutionBlocked):
        await engine._submit_mainnet_order(
            order, 0, {"orders": []}, bar_open_ms=clock.now_ms() - 3600000, decision_closes={}
        )
    assert not venue.orders and not engine.state.mainnet_order_intent
    if issue == "loss":
        assert engine.store.load().continuous_freeze == "PAPER_TOTAL_LOSS_FREEZE"
