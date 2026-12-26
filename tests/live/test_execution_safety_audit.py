from dataclasses import replace
from decimal import Decimal

import pytest

from beidou_live.demo_recovery import DemoOrders
from beidou_live.guards import GuardParams
from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import take_snapshot
from beidou_shared.types import Side
from tests.live.test_live_loop import world as world


async def test_demo_rejects_add_when_actual_gross_exceeds_target_cap(world):
    engine, venue, store = world["engine"], world["venue"], world["store"]
    engine.demo_orders = DemoOrders(venue, store, engine.state)
    await engine.startup()
    new = engine.universe[0]
    names = tuple(f"HELD{i}USDT" for i in range(14))
    engine.universe = [new, *names]
    venue.set_price(new, 100)
    for symbol in names:
        venue.set_price(symbol, 100)
        venue.qty[symbol], venue.entry[symbol] = 14, 100

    async def no_conditions():
        return False

    venue.has_open_algo_orders = no_conditions
    engine.config = replace(engine.config, guards=GuardParams(max_weight=0.15))
    order = PlannedOrder(new, Side.BUY, Decimal("10"), False, "bd-audit", 0.10, 0.0, 1000.0, 100.0)
    snapshot = await take_snapshot(venue, engine.managed_symbols())
    record = {"orders": []}
    await engine._execute_orders([order], record, bar_open_ms=world["bar"], decision_closes={}, snapshot=snapshot)
    assert not venue.order_log
    assert record["skipped"][0]["reason"] == "ACTUAL_GROSS_LIMIT"


@pytest.mark.parametrize("method,path", [("POST", "/fapi/v1/leverage"), ("POST", "/fapi/v1/marginType")])
def test_stop_refuses_account_mutations(method, path):
    from beidou_exchange.guard import is_risk_reducing

    assert not is_risk_reducing(method, path, {})


@pytest.mark.parametrize("fails", [False, True])
async def test_cycle_heartbeat_keeps_running_code_identity(world, fails):
    engine, market, store = world["engine"], world["market"], world["store"]
    engine.runtime_build = "candidate-runtime-digest"
    await engine.startup()
    expected = store.read_heartbeat()
    assert expected is not None
    market.fail_next = int(fails)
    await engine.guarded_cycle(world["bar"])
    heartbeat = store.read_heartbeat()
    assert heartbeat is not None
    assert heartbeat["phase"] == ("ERROR" if fails else "OK")
    assert heartbeat["runtime_build"] == expected["runtime_build"]
    assert heartbeat["construction"] == expected["construction"]["digest"][:12]


async def test_midday_restart_reuses_the_midnight_usdt_equity(world):
    from dataclasses import replace
    from datetime import UTC, datetime

    engine, venue, store = world["engine"], world["venue"], world["store"]
    engine.config = replace(engine.config, guards=GuardParams(max_gross_denominator="usdt_equity"))
    snapshot = await take_snapshot(venue, engine.managed_symbols())
    snapshot.account = replace(snapshot.account, usdt_equity=9_400.0)
    midday = int(datetime(2026, 12, 12, 3, tzinfo=UTC).timestamp() * 1000)
    engine.venue_now_ms = lambda: midday
    engine.state.day = "2026-12-12"
    engine.state.day_start_equity = 9_400.0
    engine._record_day_anchor(snapshot)
    assert engine.state.day_start_equity is None

    store.append_cycle({"at": "2026-12-12T00:00:25+00:00", "collateral": {"usdt_equity": 10_000.0}})
    engine._record_day_anchor(snapshot)
    assert engine.state.day_start_equity == 10_000.0


def test_no_liquidity_readback_blocks_an_add(world):
    from beidou_live.rebalancer import RebalanceParams, plan_rebalance

    venue = world["venue"]
    rule = venue._rules["ETHUSDT"]
    orders, skipped = plan_rebalance(
        {"ETHUSDT": 0.1},
        managed_symbols=["ETHUSDT"],
        equity=10_000.0,
        positions={},
        prices={"ETHUSDT": 100.0},
        rules={"ETHUSDT": rule},
        bar_open_ms=0,
        params=RebalanceParams(max_participation=0.02),
        liquidity={},
    )
    assert orders == []
    assert skipped == [{"symbol": "ETHUSDT", "reason": "LIQUIDITY_UNVERIFIED"}]


def test_mainnet_approval_checks_the_candidate_is_single_use_and_can_be_revoked(tmp_path):
    from beidou_exchange.guard import GuardError, MainnetRelease, WriteGuard
    from beidou_live.mainnet_approval import MainnetApproval

    profile = tmp_path / "live.mainnet.yaml"
    signoff = tmp_path / "governance" / "MAINNET_ENABLED"
    signoff.parent.mkdir()
    signoff.write_text(
        "profile: live.mainnet.yaml\napproval:\n  id: audit-pilot\n  starts_at: '2000-01-01T00:00:00Z'\n"
        "  expires_at: '2099-01-01T00:00:00Z'\n  fingerprint: real-candidate\n"
    )
    with pytest.raises(GuardError, match="does not bind"):
        MainnetApproval.read(signoff, "different-universe")
    approval = MainnetApproval.read(signoff, "real-candidate")
    approval.consume(tmp_path / "approvals")
    with pytest.raises(GuardError, match="already consumed"):
        approval.consume(tmp_path / "approvals")
    guard = WriteGuard(
        "https://fapi.binance.com",
        mainnet=MainnetRelease(str(profile), "mainnet", True, signoff, approval.check),
    )
    guard.authorize("POST", "/fapi/v1/order", {})
    signoff.unlink()
    with pytest.raises(GuardError, match="withdrawn"):
        guard.authorize("POST", "/fapi/v1/order", {})
    guard.authorize("POST", "/fapi/v1/order", {"reduceOnly": True})


async def test_leverage_does_not_accept_a_missing_ack_or_invalid_position():
    from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue, parse_position
    from beidou_shared.types import VenueError

    class EmptyAck:
        async def post(self, *args):
            return {}

    with pytest.raises(VenueError, match="leverage"):
        await BinanceUsdmVenue(EmptyAck()).set_leverage("BTCUSDT", 5)
    with pytest.raises(VenueError, match="positionAmt"):
        parse_position({"symbol": "BTCUSDT", "positionAmt": "bad"})


def test_canary_detects_the_current_order_annotation_and_requires_unique_bars():
    from beidou_governance.canary import evaluate

    record = {"bar_open_ms": 0, "construction": "a", "universe": ["BTCUSDT"]}
    annotated = {**record, "orders": [{"symbol": "BTCUSDT", "note": "PARTICIPATION_CAPPED"}]}
    assert "participation" in {v.name for v in evaluate([annotated], [record], soak_cycles=1).failures}
    duplicate = evaluate([record, record], [record, record], soak_cycles=2, strict=True)
    assert "paired_coverage" in {v.name for v in duplicate.failures}


def test_r8_uses_usdt_capital_for_both_the_origin_and_the_peak():
    from beidou_live.risk_budget import RiskBudgetParams, attributed_drawdown_state

    rows = [
        {"bar_open_ms": 1, "equity": 20_000.0, "collateral": {"usdt_equity": 10_000.0}},
        {"bar_open_ms": 2, "equity": 17_000.0, "collateral": {"usdt_equity": 7_000.0}},
    ]
    income = [{"bar_open_ms": 1, "total": -3000.0}]
    assert attributed_drawdown_state(rows, income, RiskBudgetParams())["action"] is None
    actual = attributed_drawdown_state(rows, income, RiskBudgetParams(), usdt_basis=True)
    assert actual["base"] == actual["peak"] == 10_000.0
    assert actual["value"] == pytest.approx(-0.30)
    assert actual["action"]


async def test_exit_uses_unique_reduce_only_legs_below_the_venues_market_limit(world):
    engine, venue = world["engine"], world["venue"]
    symbol = "ETHUSDT"
    venue.qty[symbol] = 12
    venue.entry[symbol] = venue.prices[symbol]
    venue._rules[symbol] = replace(venue._rules[symbol], max_market_qty=Decimal("5"))
    result = await engine.flatten()
    assert [item.order.quantity for item in result] == [5, 5, 2]
    assert all(item.order.reduce_only for item in result)
    assert len({item.order.client_order_id for item in result}) == 3
    assert not await venue.positions()


@pytest.mark.parametrize("result", ["late", "missing", "wrong_order", "wrong_quantity", "wrong_side", "wrong_status"])
async def test_demo_prices_a_delayed_terminal_fill_without_resubmitting(world, result):
    engine, venue, store = world["engine"], world["venue"], world["store"]
    engine.demo_orders = DemoOrders(venue, store, engine.state)
    await engine.startup()
    engine.config = replace(engine.config, poll_attempts=3, poll_interval_seconds=1)
    place, query = venue.place_order, venue.query_order
    reads = 0

    async def no_price(request):
        ack = await place(request)
        return replace(ack, avg_price=0.0)

    async def delayed(symbol, key):
        nonlocal reads
        ack = await query(symbol, key)
        if ack is None:
            return None
        reads += 1
        if reads == 1 or result == "missing":
            return None
        if result == "wrong_order":
            return replace(ack, order_id="other")
        if result == "wrong_quantity":
            return replace(ack, executed_qty=ack.executed_qty / 2)
        if result == "wrong_side":
            return replace(ack, side=Side.SELL)
        if result == "wrong_status":
            return replace(ack, status="NEW")
        return ack

    venue.place_order, venue.query_order = no_price, delayed
    order = PlannedOrder("BTCUSDT", Side.BUY, Decimal("0.01"), False, "bd-delay", 0.06, 0.0, 600, 60000)
    from beidou_live.mainnet_execution import MainnetOrderIntent

    intent = MainnetOrderIntent(
        order.symbol, order.client_order_id, "BUY", "0.01", "0", "0.001", False, world["bar"], 60000
    )
    report = await engine.demo_orders.submit(intent, order, engine._place)
    assert len(venue.order_log) == 1 and reads == (3 if result == "missing" else 2)
    assert report.ack.executed_qty == order.quantity
    if result == "late":
        assert report.status == "FILLED" and report.ack.avg_price > 0
    else:
        assert report.status == "UNKNOWN" and report.ack.avg_price == 0
        assert order.client_order_id in store.load().demo_order_intents
