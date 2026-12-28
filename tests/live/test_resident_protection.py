"""Exercise the real bar scheduler with a fake clock and isolated signed HTTP fixture."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from beidou_cli.live_cmd import _execution_engine
from beidou_exchange.guard import GuardError
from beidou_live.engine import StopRequested
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.state import StateStore
from tests.live.test_mainnet_protection_candidate import SYMBOL, enter
from tests.live.test_mainnet_protection_candidate import setup as setup


@pytest.fixture
async def resident(setup, tmp_path, monkeypatch):
    provider, clock, base = setup
    seed = base()
    monkeypatch.setattr(seed.venue, "venue_time_ms", clock.now_ms)

    def make(loss="3", **overrides):
        limits = replace(seed.config.mainnet_limits, continuous_loss_usdt=None if loss is None else Decimal(loss))
        cfg = replace(seed.config, mainnet_limits=limits, **overrides)
        return _execution_engine(
            cfg,
            venue=seed.venue,
            store=StateStore(tmp_path),
            clock=clock,
            model=seed.model,
            market=seed.market,
            protection=seed._policy,
            record_metrics=False,
        )

    return provider, clock, make, base


async def trigger(provider, clock, stop):
    key = await provider.native.trigger(provider.venue, stop, quantity=Decimal(8), gap=Decimal(".01"))
    fill = provider.native.trades[key][0]
    fill["time"] = clock.now_ms()
    row = {"symbol": SYMBOL, "tradeId": str(fill["id"]), "asset": "USDT", "time": fill["time"]}
    return [
        row | {"incomeType": "COMMISSION", "tranId": 1, "income": str(-Decimal(fill["commission"]))},
        row | {"incomeType": "REALIZED_PNL", "tranId": 2, "income": fill["realizedPnl"]},
    ]


def reviews(engine):
    return [
        r["status"]
        for r in engine.store.read_jsonl(engine.store.mainnet_handoff_path)
        if r["stage"] == "protective-income"
    ]


async def test_resident_rejects_unbounded_or_real_transport(resident, monkeypatch):
    _, _, make, base = resident
    with pytest.raises(ValueError):
        make(loss=None)
    with pytest.raises(ValueError):
        make(mainnet_attended=True)
    e = make()
    monkeypatch.setattr(e.venue.rest_client, "local_mock", False)
    with pytest.raises(ValueError, match="mock transport"):
        make()
    monkeypatch.setattr(e.venue.rest_client, "local_mock", True)
    await e.startup()
    with pytest.raises(MainnetExecutionBlocked, match="budget"):
        await make("4").startup()
    with pytest.raises(MainnetExecutionBlocked, match="budget"):
        await base().startup()


@pytest.mark.parametrize("mode", ["late", "missing", "conflict", "unknown_time", "partial"])
async def test_trigger_during_wait_and_restart(resident, monkeypatch, mode):
    provider, clock, make, _ = resident
    initial = make()
    await initial.startup()
    await enter(initial, clock)
    (stop,) = await initial.protection.book.read()
    rows = []
    original = clock.sleep

    async def sleep(seconds):
        await original(seconds)
        if not rows:
            if mode == "partial":
                key = await provider.native.trigger(
                    provider.venue, stop, quantity=Decimal(3), status="EXPIRED", gap=Decimal(".01")
                )
                provider.native.trades[key][0]["time"] = clock.now_ms()
                rows.append({})
            else:
                rows.extend(await trigger(provider, clock, stop))
                if mode == "conflict":
                    provider.income = [rows[0] | {"income": "9999"}, rows[1]]
                if mode == "unknown_time":
                    next(iter(provider.native.trades.values()))[0].pop("time")
        elif mode == "late":
            provider.income = rows

    monkeypatch.setattr(clock, "sleep", sleep)
    engine = make()
    with pytest.raises(MainnetExecutionBlocked):
        await engine.run()
    assert clock.sleeps[0] == 60 and engine.store.load().mainnet_pilot_stop
    assert engine.config.kill_switch_path.exists() and len(provider.ordinary_writes) == 1
    assert len(engine.store.read_jsonl(engine.store.trades_path)) == 2
    if mode == "late":
        assert reviews(engine) == ["pending", "confirmed"] and clock.sleeps == [60, 5]
    elif mode in ("missing", "partial"):
        assert reviews(engine) == ["pending"] * 3 and clock.sleeps == [60, 5, 15]
    else:
        assert reviews(engine) == ["conflict"] and clock.sleeps == [60]
    previous = reviews(engine)
    if mode != "partial":
        provider.approved = False
        provider.income = rows
        with pytest.raises(GuardError):
            await make().run()
        assert reviews(engine) == previous + (["confirmed"] if mode == "missing" else [])
        assert await engine.venue.positions() == {}
    else:
        assert (await engine.venue.positions())[SYMBOL].qty == 5
        assert engine.store.read_jsonl(engine.store.trades_path)[-1]["status"] == "PARTIAL"
        assert any(
            r.get("stage") == "unprotected-residual" and r["symbol"] == SYMBOL
            for r in engine.store.read_jsonl(engine.store.mainnet_handoff_path)
        )
    assert len(provider.native.mutations) == len(provider.ordinary_writes) == 1
    assert engine.config.kill_switch_path.exists()


@pytest.mark.parametrize(
    "failure", ["missing_stop", "transfer", "manual_stop", "approval", "order", "leverage", "timeout"]
)
async def test_monitor_fails_closed(resident, monkeypatch, failure):
    provider, clock, make, _ = resident
    e = make()
    await e.startup()
    await enter(e, clock)
    if failure == "missing_stop":
        provider.native.open.clear()
    elif failure == "transfer":
        provider.income = [{"time": clock.now_ms(), "incomeType": "TRANSFER", "income": "6"}]
    elif failure == "manual_stop":
        e.config.kill_switch_path.write_text("stop")
    elif failure == "approval":
        provider.approved = False
    elif failure == "order":
        provider.others = {}
    elif failure == "leverage":
        provider.venue.leverage[SYMBOL] = 20
    else:

        async def fail():
            raise TimeoutError

        monkeypatch.setattr(e.venue, "account", fail)
    with pytest.raises(MainnetExecutionBlocked):
        await e.monitor()
    assert e.config.kill_switch_path.exists() and e.store.load().mainnet_pilot_stop
    assert e.store.read_heartbeat()["phase"] == "ERROR"
    assert e.store.read_heartbeat()["dry_run"] is False
    monitor = json.loads((e.store.directory / "resident-monitor.json").read_bytes())
    assert monitor["phase"] == "ERROR"
    assert all(monitor[k] == v for k, v in e.runtime_identity.items())
    assert len(provider.ordinary_writes) == 1 and len(provider.native.mutations) == 1


async def test_transient_budget_loss_sticks_but_does_not_cancel_stop(resident):
    provider, clock, make, _ = resident
    e = make()
    await e.startup()
    await enter(e, clock)
    previous = e.store.heartbeat_path.read_bytes()
    provider.venue.balance -= 3.1
    await e.monitor()
    assert e.store.heartbeat_path.read_bytes() == previous
    assert e.store.load().continuous_freeze
    assert json.loads((e.store.directory / "resident-monitor.json").read_bytes())["positions"] == 1
    provider.venue.balance += 3.1
    clock.advance(86400)
    new = make()
    await new.startup()
    with pytest.raises(MainnetExecutionBlocked, match="frozen"):
        await enter(new, clock, ticket="no-add")
    assert len(provider.ordinary_writes) == 1 and len(provider.native.open) == 1


async def test_cooperative_stop_skips_next_hour(resident, monkeypatch):
    provider, clock, make, _ = resident
    e = make()
    signal = StopRequested()
    original = clock.sleep

    async def request(seconds):
        await original(seconds)
        signal.request("stop")

    monkeypatch.setattr(clock, "sleep", request)
    assert await e.run(stop=signal) == 0
    assert clock.sleeps == [60] and not provider.ordinary_writes


async def test_resident_profit_freeze_and_daily_roll(resident):
    provider, clock, make, _ = resident
    e = make()
    await e.startup()
    provider.venue.balance -= 1.1
    await e.monitor()
    day = e.state.day
    assert e.state.mainnet_pilot_day_stop == day
    clock.advance(86400)
    await e.monitor()
    assert e.state.day != day and e._mainnet_pilot_reason(provider.venue.balance) is None
    provider.venue.balance += 12
    await e.monitor()
    assert e.state.continuous_freeze
    restarted = make()
    await restarted.startup()
    assert restarted.state.continuous_freeze and not provider.ordinary_writes
    with pytest.raises(MainnetExecutionBlocked, match="frozen"):
        await enter(restarted, clock)


async def test_long_failure_backoff_checks_for_loss_of_coverage(resident, monkeypatch):
    provider, clock, make, _ = resident
    e = make()
    await e.startup()
    await enter(e, clock)
    e.consecutive_errors = 7
    sleep = clock.sleep

    async def interrupt(seconds):
        await sleep(seconds)
        if len(clock.sleeps) == 2:
            provider.native.open.clear()

    monkeypatch.setattr(clock, "sleep", interrupt)
    with pytest.raises(MainnetExecutionBlocked):
        await e._backoff(clock.now_ms() - 3600000)
    assert clock.sleeps == [60, 60] and e.config.kill_switch_path.exists()


@pytest.mark.parametrize("issue", ["power", "rate", "stale", "repeated"])
async def test_income_recheck_after_interruption_and_throttle(resident, monkeypatch, issue):
    from beidou_shared.types import VenueError

    provider, clock, make, _ = resident
    initial = make()
    await initial.startup()
    await enter(initial, clock)
    (stop,) = await initial.protection.book.read()
    provider.income = await trigger(provider, clock, stop)
    e = make()
    original = e.audit_protective_income
    attempts = []

    class PowerCut(BaseException):
        pass

    async def read(*args):
        attempts.append(args)
        if issue == "power":
            raise PowerCut
        if issue == "rate" and len(attempts) == 1:
            raise VenueError("simulated throttle", code=-1003)
        if issue == "stale":
            provider.income[0]["time"] -= 86400000
        return await original(*args)

    monkeypatch.setattr(e, "audit_protective_income", read)
    with pytest.raises(PowerCut if issue == "power" else MainnetExecutionBlocked):
        await e.run()
    assert (
        reviews(e)
        == {"power": [], "rate": ["unavailable", "confirmed"], "stale": ["conflict"], "repeated": ["confirmed"]}[issue]
    )
    with pytest.raises(MainnetExecutionBlocked):
        await make().run()
    assert reviews(e).count("confirmed") == int(issue != "stale")
    assert e.store.load().mainnet_pilot_stop and e.config.kill_switch_path.exists()
    assert len(provider.ordinary_writes) == 1 and len(provider.native.mutations) == 1
    assert len(e.store.read_jsonl(e.store.trades_path)) == 2


async def test_resident_add_trim_restart_flat_and_reenter(resident):
    """A whole-position stop survives resizing. Only a new position gets a new stop."""
    from beidou_live.rebalancer import PlannedOrder
    from beidou_shared.types import Side

    provider, clock, make, _ = resident
    engine = make()
    await engine.startup()
    assert (await enter(engine, clock)).status == "FILLED"
    (first,) = await engine.protection.book.read()
    for label, before, after in (("add", 8, 16), ("trim", 16, 8), ("close", 8, 0), ("reopen", 0, 8)):
        if label == "close":
            engine = make()
            await engine.startup()
            assert engine.ledger() == {SYMBOL: Decimal(8)}
        reduce = before > after
        request = PlannedOrder(
            SYMBOL,
            Side.SELL if reduce else Side.BUY,
            Decimal(abs(after - before)),
            reduce,
            label,
            after * 0.75 / float(engine.config.mainnet_limits.principal_usdt),
            before * 0.75,
            after * 0.75,
            0.75,
        )
        result = await engine._submit_mainnet_order(
            request,
            float(before),
            {"orders": [], "asset_vol": {SYMBOL: 0.5}},
            bar_open_ms=clock.now_ms() - 3600000,
            decision_closes={SYMBOL: 0.75},
        )
        assert result.status == "FILLED"
        await engine.monitor()
        assert engine.ledger() == ({SYMBOL: Decimal(after)} if after else {})
        stops = await engine.protection.book.read()
        assert len(stops) == int(after > 0)
        if label in ("add", "trim"):
            assert stops[0].client_id == first.client_id
            assert provider.native.mutations == [("POST", first.client_id)]
    assert stops[0].client_id != first.client_id
    assert provider.native.mutations == [
        ("POST", first.client_id),
        ("DELETE", first.client_id),
        ("POST", stops[0].client_id),
    ]
    assert len(provider.ordinary_writes) == len(provider.venue.orders) == 5


@pytest.mark.parametrize(
    "fault", ["late-price", "one-lag", "stop-lag", "both-lag", "persistent-lag", "wrong-price", "wrong-qty"]
)
async def test_first_fill_protection_and_reconciliation(resident, monkeypatch, fault):
    provider, clock, make, _ = resident
    engine = make()
    await engine.startup()
    venue = engine.venue
    submit, query, positions = venue.place_order, venue.query_order, venue.positions
    submissions, queries, reads = [], [], []

    async def place(order):
        submissions.append(order)
        ack = await submit(order)
        if fault == "late-price":
            return replace(ack, avg_price=0.0)
        if fault == "wrong-price":
            return replace(ack, avg_price=0.68)
        if fault == "wrong-qty":
            return replace(ack, executed_qty=Decimal(3))
        return ack

    async def poll(symbol, ticket):
        if submissions and fault == "late-price":
            queries.append(ticket)
            if len(queries) == 1:
                return None
        return await query(symbol, ticket)

    get_account = venue.account
    account_calls = []

    async def read_account():
        snapshot = await get_account()
        if submissions:
            account_calls.append(True)
            if fault == "both-lag" and len(account_calls) == 1:
                return replace(snapshot, positions={})
        return snapshot

    async def read_positions():
        if submissions:
            reads.append(True)
            if (
                fault == "persistent-lag"
                or (fault in ("both-lag", "one-lag") and len(reads) == 1)
                or (fault == "stop-lag" and len(reads) == 2)
            ):
                return {}
        return await positions()

    monkeypatch.setattr(venue, "place_order", place)
    monkeypatch.setattr(venue, "query_order", poll)
    monkeypatch.setattr(venue, "positions", read_positions)
    monkeypatch.setattr(venue, "account", read_account)
    if fault in ("persistent-lag", "wrong-qty", "wrong-price"):
        with pytest.raises(MainnetExecutionBlocked):
            await enter(engine, clock)
        assert engine.config.kill_switch_path.exists()
        if fault == "wrong-price":
            assert engine.state.mainnet_pilot_stop == "MAINNET_ENTRY_PRICE_MISMATCH"
            assert len(provider.native.open) == 1
        else:
            assert engine.state.mainnet_order_intent
            assert not provider.native.open
    else:
        assert (await enter(engine, clock)).status == "FILLED"
        assert len(provider.native.open) == 1
        assert not engine.state.mainnet_order_intent
        if fault == "late-price":
            assert queries == ["trial-entry", "trial-entry"]
    assert len(submissions) == 1
