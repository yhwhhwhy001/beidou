"""Offline protected equity path. Weights are a deterministic scenario, not telemetry."""

from collections import Counter
from dataclasses import replace
from decimal import Decimal
from urllib.parse import parse_qsl

import httpx
import pytest

from beidou_cli.live_cmd import _execution_engine
from beidou_live.mainnet_execution import MainnetExecutionBlocked, MainnetLimits
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import StateStore
from beidou_shared.types import Side
from tests.live import test_mainnet_protection_candidate as base
from tests.live.test_mainnet_protection_candidate import setup as setup

POOL = (base.SYMBOL, *(f"TEST{i}USDT" for i in range(11)))
WEIGHTS = {
    "account": 5,
    "positionRisk": 5,
    "premiumIndex": 10,
    "openOrders": 40,
    "openAlgoOrders": 40,
    "dual": 30,
    "multiAssetsMargin": 30,
    "symbolConfig": 5,
    "income": 30,
    "order": 1,
    "algoOrder": 1,
    "time": 1,
}


@pytest.fixture
async def desk(setup, tmp_path, monkeypatch):
    server, clock, make = setup
    seed = make()
    sim = server.venue
    for s in POOL:
        sim._rules[s] = replace(sim._rules[base.SYMBOL], symbol=s)
    prices = dict.fromkeys(POOL, 0.75)
    sim.mark(prices)
    client = seed.venue.rest_client
    monkeypatch.setattr(seed.venue, "venue_time_ms", clock.now_ms)
    monkeypatch.setattr(client, "_timestamp_ms", clock.now_ms)
    calls = []
    meter = {"used": 0, "minute": clock.now_ms() // 60000, "active": False}

    async def route(req):
        key = req.url.path.split("/")[-1]
        if key == "exchangeInfo":
            rule = (await server.respond(req)).json()["symbols"][0]
            response = httpx.Response(200, json={"symbols": [dict(rule, symbol=s) for s in POOL]})
        elif key == "symbolConfig":
            response = httpx.Response(
                200, json=[{"symbol": s, "leverage": sim.leverage.get(s, 1), "marginType": "CROSSED"} for s in POOL]
            )
        elif key == "leverageBracket":
            response = httpx.Response(200, json=[{"symbol": s, "brackets": [{"initialLeverage": 15}]} for s in POOL])
        elif key == "premiumIndex":
            response = httpx.Response(200, json=[{"symbol": s, "markPrice": ".75"} for s in POOL])
        elif key == "time":
            response = httpx.Response(200, json={"serverTime": clock.now_ms()})
        elif key in ("order", "leverage"):
            data = req.url.params if req.method == "GET" else dict(parse_qsl(req.content.decode()))
            with monkeypatch.context() as patch:
                patch.setattr(base, "SYMBOL", data["symbol"])
                response = await server.respond(req)
        else:
            response = await server.respond(req)
        if meter["active"]:
            minute = clock.now_ms() // 60000
            if minute != meter["minute"]:
                meter.update(used=0, minute=minute)
            meter["used"] += WEIGHTS[key]
            calls.append((req.method, key, meter["used"]))
        if meter.get("burst") and key == "order" and req.method == "GET":
            meter["used"] = 1805
        if meter.get("slow") and key == "order" and req.method == "POST":
            clock.advance(1)
        if meter.get("unknown") and key == "order" and req.method == "POST":
            sim.orders.clear()
            raise httpx.ReadTimeout("unknown after accepting write")
        if meter.get("extra") and key == "algoOrder":
            meter["used"] += meter["extra"]
        if not meter.get("missing"):
            response.headers["x-mbx-used-weight-1m"] = str(meter.get("fixed", meter["used"]))
        return response

    monkeypatch.setattr(client._client._transport, "handler", route)
    cfg = replace(
        seed.config,
        mainnet_limits=MainnetLimits.equity(base.CAPITAL),
        universe=POOL,
        leverage_daily_changes=10,
        leverage_hysteresis=24,
    )
    engine = _execution_engine(
        cfg,
        venue=seed.venue,
        store=StateStore(tmp_path),
        clock=clock,
        model=seed.model,
        market=seed.market,
        protection=seed._policy,
        record_metrics=False,
    )
    await engine.startup()
    meter["active"] = True
    bar = clock.now_ms() - 3600000
    engine.rebalance_window = 85.576
    record = {"bar_open_ms": bar, "orders": [], "asset_vol": dict.fromkeys(POOL, 0.5)}
    engine._cycle_record = record

    async def run(n, *, reduce=False, age=None):
        orders = [
            PlannedOrder(s, Side.BUY if i % 2 == 0 else Side.SELL, Decimal(8), False, f"ticket-{i}", 0.05, 0, 6, 0.75)
            for i, s in enumerate(POOL[:n])
        ]
        if reduce:
            orders[0] = replace(orders[0], side=Side.SELL, reduce_only=True, client_order_id="close-0")
        if age is not None:
            record["bar_open_ms"] = clock.now_ms() - 3600000 - age * 1000
        return await engine._execute_budgeted_batch(
            orders, record, bar_open_ms=record["bar_open_ms"], decision_closes=prices
        )

    return engine, server, clock, meter, calls, record, run


async def test_budget_exhaustion_rechecks_once_and_only_submits_unattempted(desk):
    engine, server, _clock, meter, calls, record, run = desk
    meter["used"] = 900
    reports = await run(12)
    assert len(reports) == 4
    assert [e["used"] for e in record["request_budget"]["events"]] == [1040, 1573, 1, 534, 1067, 1600]
    assert len(server.native.open) == len(reports) == len({o.symbol for o in server.ordinary_writes})
    assert [o.symbol for o in server.ordinary_writes] == list(POOL[: len(reports)])
    assert len([x for x in calls if x[1] == "time"]) == 1
    assert record["batch_budget"]["planned_add_usdt"] == 6 * len(reports)
    assert record["batch_budget"]["projected_gross_usdt"] == 6 * len(reports)
    assert len(record["skipped"]) == 12 - len(reports)
    assert all(x["reason"] == "MAINNET_REQUEST_RESERVE" for x in record["skipped"])
    assert not engine.state.mainnet_order_intent


async def test_request_trace_includes_both_protection_reads_and_final_snapshot(desk):
    _engine, _server, clock, meter, calls, record, run = desk
    assert len(await run(1)) == 1
    (event,) = record["request_budget"]["events"]
    assert event["used"] == 140 and event["remaining"] == 1960
    assert event["observed_delta"] == 533 and event["reserve"] == 600
    assert [row for row in calls if row[0] == "POST"] == [("POST", "order", 522), ("POST", "algoOrder", 583)]
    assert meter["used"] == 693
    assert Counter(k for _, k, _ in calls) == {
        "account": 10,
        "positionRisk": 11,
        "premiumIndex": 4,
        "openOrders": 3,
        "openAlgoOrders": 6,
        "dual": 4,
        "multiAssetsMargin": 1,
        "symbolConfig": 1,
        "income": 1,
        "order": 2,
        "algoOrder": 1,
    }
    assert not clock.sleeps


@pytest.mark.parametrize(("used", "expected"), [(1139, 1), (1140, 1), (1239, 1), (1240, 0), (1659, 0), (1660, 0)])
async def test_cannot_wait_outside_window_or_trade_without_prewrite_room(desk, used, expected):
    engine, server, clock, meter, calls, record, run = desk
    engine.rebalance_window = 16
    meter["used"] = used
    assert len(await run(2)) == expected
    assert not clock.sleeps and not any(k == "time" for _, k, _ in calls)
    assert len(server.native.open) == expected
    assert record["batch_budget"]["planned_add_usdt"] == 6 * expected


@pytest.mark.parametrize("mode", ["short", "no_window", "missing", "burst", "stale_peak", "slow_window"])
async def test_no_retry_on_invalid_or_late_admission(desk, mode):
    engine, server, clock, meter, calls, record, run = desk
    if mode == "short":
        engine.rebalance_window = 14
    elif mode == "no_window":
        engine.rebalance_window = None
        meter["used"] = 1700
    elif mode == "stale_peak":
        meter["fixed"] = 1801
    elif mode == "slow_window":
        meter["used"] = 1700
        engine.rebalance_window = 16.25
        meter["slow"] = True
    else:
        meter[mode] = True
    reports = await run(3)
    assert len(reports) == (1 if mode == "slow_window" else 0)
    assert len(server.ordinary_writes) == len(reports)
    assert not engine.state.mainnet_order_intent
    assert len(clock.sleeps) == int(mode in ("stale_peak", "slow_window"))
    assert [k for _, k, _ in calls].count("time") == int(mode in ("missing", "stale_peak", "slow_window"))
    if mode == "burst":
        assert record["request_budget"]["stopped_by"] == "weight_changed_before_intent"


async def test_same_minute_flat_headers_cannot_release_infinite_entries(desk):
    engine, _server, _clock, meter, _calls, record, run = desk
    meter["fixed"] = 5
    engine.rebalance_window = None
    assert len(await run(12)) == 3
    assert [e["effective"] for e in record["request_budget"]["events"]] == [5, 605, 1205, 1805]


@pytest.mark.parametrize("mode", ["kill", "revoked", "oversleep", "foreign", "hedged", "leverage", "day"])
async def test_wait_revalidates_before_any_submission(desk, mode, monkeypatch):
    engine, server, clock, meter, _calls, _record, run = desk
    meter["used"] = 1700
    engine.rebalance_window = 40
    sleep = clock.sleep

    async def changed(seconds):
        await sleep(seconds)
        if mode == "kill":
            engine.config.kill_switch_path.touch()
        elif mode == "revoked":
            server.approved = False
        elif mode == "oversleep":
            clock.advance(45)
        elif mode == "foreign":
            server.others = [
                {
                    "symbol": POOL[0],
                    "clientOrderId": "foreign",
                    "orderId": 9,
                    "side": "BUY",
                    "status": "NEW",
                    "executedQty": "0",
                }
            ]
        elif mode == "hedged":
            server.hedge = True
        elif mode == "leverage":
            server.venue.leverage[POOL[0]] = 99
        else:
            engine.state.day = "1999-01-01"

    monkeypatch.setattr(clock, "sleep", changed)
    with pytest.raises((MainnetExecutionBlocked, base.GuardError, TimeoutError)):
        await run(4)
    assert len(clock.sleeps) == 1 and not server.ordinary_writes


@pytest.mark.parametrize("mode", ["rejected", "partial", "unknown", "stop"])
async def test_no_retry_or_next_order_past_failed_leg(desk, mode):
    engine, server, _clock, meter, _calls, record, run = desk
    if mode == "unknown":
        meter["unknown"] = True
    elif mode == "partial":
        server.partial_entry = Decimal(7)
    elif mode == "stop":
        server.reject_stop = True
    else:
        server.reject_entry = True
    if mode in ("unknown", "stop"):
        with pytest.raises(MainnetExecutionBlocked):
            await run(3)
        assert engine.config.kill_switch_path.exists()
        if mode == "unknown":
            assert engine.store.load().mainnet_order_intent and engine.state.mainnet_order_intent
        else:
            assert engine.state.mainnet_pilot_stop
    else:
        reports = await run(3)
        assert len(reports) == 1 and reports[0].status == ("PARTIAL" if mode == "partial" else "REJECTED")
        assert len(record["skipped"]) == 2
        assert len(server.native.open) == int(mode == "partial")
    assert len([o for o in server.ordinary_writes if not o.reduce_only]) == 1


async def test_reduction_and_stop_cleanup_not_blocked_by_high_weight(desk):
    engine, server, clock, meter, _calls, _record, run = desk
    assert len(await run(1)) == 1
    meter["fixed"] = 1900
    engine.rebalance_window = 16
    reports = await run(2, reduce=True)
    assert len(reports) == 1 and reports[0].order.reduce_only
    assert not server.native.open and not await server.venue.positions()
    assert len(server.ordinary_writes) == 2 and not clock.sleeps


async def test_realistic_window_no_old_signal_replay(desk):
    _engine, server, clock, meter, _calls, record, run = desk
    clock.advance(28)
    meter.update(minute=clock.now_ms() // 60000, used=1700)
    assert len(await run(12, age=27)) == 3
    assert clock.sleeps == [33.25]
    assert record["request_budget"]["events"][1]["window_ms"] == 25326
    assert len(server.native.open) == 3 and len(record["skipped"]) == 9


async def test_shared_usage_raises_estimate(desk):
    _engine, _server, _clock, meter, _calls, record, run = desk
    meter["extra"] = 200
    assert len(await run(2)) == 2
    assert [e["reserve"] for e in record["request_budget"]["events"]] == [600, 733]


async def test_wait_cannot_unfreeze_daily_loss(desk, monkeypatch):
    engine, server, clock, meter, _calls, record, run = desk
    meter["used"] = 1700
    sleep = clock.sleep

    async def changed(seconds):
        await sleep(seconds)
        engine.state.day_start_equity *= 1.2

    monkeypatch.setattr(clock, "sleep", changed)
    assert not await run(4)
    assert not server.ordinary_writes and len(record["skipped"]) == 4
    assert record["skipped"][0]["reason"] == "MAINNET_DAILY_LOSS_LIMIT"


async def test_no_wait_across_utc_boundary(desk):
    _engine, server, clock, meter, _calls, _record, run = desk
    clock.advance((86399000 - clock.now_ms() % 86400000) / 1000)
    meter.update(minute=clock.now_ms() // 60000, used=1700)
    assert not await run(2, age=0)
    assert not clock.sleeps and not server.ordinary_writes


async def test_alarm_separates_remaining_time_from_clock(desk, monkeypatch):
    engine, _server, _clock, _meter, _calls, record, run = desk
    alerts = []

    async def capture(text, **kwargs):
        alerts.append(text)

    monkeypatch.setattr(engine.alerts, "send", capture)
    engine.rebalance_window = 14.088
    assert not await run(2)
    assert record["request_budget"]["stopped_by"] == "entry_window_short"
    assert record["skipped"][0]["reason"] == "MAINNET_ENTRY_WINDOW_SHORT"
    assert "14.088" in alerts[0] and "15" in alerts[0] and "时钟" not in alerts[0]


async def test_clock_regression_is_distinct(desk, monkeypatch):
    engine, server, clock, _meter, _calls, record, run = desk
    client = engine.venue.rest_client
    admit = client.batch_entry_capacity

    async def rewind(count):
        ok = await admit(count)
        clock.advance(-0.1)
        return ok

    monkeypatch.setattr(client, "batch_entry_capacity", rewind)
    assert not await run(1)
    assert record["request_budget"]["stopped_by"] == "clock_regressed"
    assert not server.ordinary_writes


async def test_monitor_timeout_budget_and_fail_closed(desk, monkeypatch):
    import asyncio

    import beidou_live.resident as resident

    engine, server, _clock, _meter, _calls, _record, _run = desk
    assert resident.MONITOR_TIMEOUT_SECONDS == 60
    monkeypatch.setattr(resident, "MONITOR_TIMEOUT_SECONDS", 0.02)

    async def stalled():
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "_check_mainnet_open_orders", stalled)
    with pytest.raises(MainnetExecutionBlocked):
        await engine.monitor()
    assert engine.state.mainnet_pilot_stop == "RESIDENT_MONITOR_UNVERIFIED"
    assert engine.config.kill_switch_path.exists() and not server.ordinary_writes


@pytest.mark.parametrize("danger", ["ordinary", "hedge", "unknown", "stop"])
async def test_last_read_inside_protected_submit_cannot_be_skipped(desk, monkeypatch, danger):
    engine, server, _clock, _meter, calls, _record, run = desk
    submit = engine._submit_mainnet_order

    async def inject(*args, **kwargs):
        if danger == "ordinary":
            server.others = [
                {
                    "symbol": POOL[0],
                    "clientOrderId": "manual",
                    "orderId": 5,
                    "side": "BUY",
                    "status": "NEW",
                    "executedQty": "0",
                }
            ]
        elif danger == "hedge":
            server.hedge = True
        elif danger == "unknown":

            async def broken():
                raise httpx.ReadTimeout("final ordinary book unavailable")

            monkeypatch.setattr(engine.venue, "open_orders", broken)
        else:
            server.native.open["manual"] = {
                "clientAlgoId": "manual",
                "symbol": POOL[0],
                "algoType": "CONDITIONAL",
                "orderType": "STOP_MARKET",
                "side": "SELL",
                "positionSide": "BOTH",
                "workingType": "MARK_PRICE",
                "triggerPrice": "0.6",
                "closePosition": "true",
                "priceProtect": "false",
                "algoStatus": "NEW",
            }
        return await submit(*args, **kwargs)

    monkeypatch.setattr(engine, "_submit_mainnet_order", inject)
    with pytest.raises(MainnetExecutionBlocked):
        await run(1)
    assert engine.config.kill_switch_path.exists() and not engine.state.mainnet_order_intent
    assert not server.ordinary_writes and not server.native.mutations and not any(m == "POST" for m, _, _ in calls)


async def test_protected_entry_weight_after_coalescing_adjacent_reads(desk):
    _engine, server, _clock, _meter, _calls, record, run = desk
    assert len(await run(1)) == len(server.native.open) == 1
    assert record["request_budget"]["events"][0]["observed_delta"] == 533
