"""Protected resident CLI. Only in-memory exchange, fake credentials and isolated approval files."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import yaml

from beidou_cli import live_cmd
from beidou_exchange.guard import GuardError
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.resident import ResidentProtectedEngine
from tests.live.test_mainnet_protection_candidate import SYMBOL, enter
from tests.live.test_native_protection_cli import cli as cli
from tests.live.test_native_protection_cli import sign_preview


@pytest.fixture
def plan(cli, monkeypatch):
    cli.payload["resident"] = {"continuous_loss_usdt": "3", "symbols": [SYMBOL]}
    cli.payload["alerts"]["webhook_url_2"] = "https://alternate.invalid/mocked"
    cli.payload["pool"] = {"refresh": "never"}
    cli.profile.write_text(yaml.safe_dump(cli.payload))
    monkeypatch.setenv("BEIDOU_DEADMAN_MAINNET_URL", "https://monitor.invalid/fixture")
    cli.run_flags = [*cli.common, "--armed", "--protected-resident"]
    # Exercise the non-rehearsal guard, without opening sockets.
    original = live_cmd.build_venue

    def isolated(*args, **kwargs):
        venue = original(*args, **kwargs)
        assert venue.rest_client.local_mock
        venue.rest_client.local_mock = False
        return venue

    monkeypatch.setattr(live_cmd, "build_venue", isolated)
    return cli


@pytest.mark.parametrize(
    "fault",
    [
        "budget",
        "universe",
        "key",
        "source",
        "webhook",
        "deadman",
        "expired",
        "policy",
        "old",
        "attended",
        "cycles",
        "immediate",
        "no-stop",
        "dynamic",
        "unknown",
        "nan",
        "zero",
        "unbounded",
        "no-alert",
        "no-watch",
    ],
)
def test_resident_denies_mismatched_launch(plan, monkeypatch, fault):
    sign_preview(plan)
    if fault == "budget":
        plan.payload["resident"]["continuous_loss_usdt"] = "4"
    if fault == "universe":
        plan.payload["resident"]["symbols"] = ["OTHER"]
    if fault == "key":
        monkeypatch.setenv("BEIDOU_MAINNET_API_KEY", "changed")
    if fault == "source":
        plan.source.write_text("changed")
    if fault == "webhook":
        plan.payload["alerts"]["webhook_url_2"] = "https://new.invalid/mock"
    if fault == "deadman":
        monkeypatch.setenv("BEIDOU_DEADMAN_MAINNET_URL", "https://other.invalid/new")
    if fault == "expired":
        record = yaml.safe_load(plan.signoff.read_text())
        record["approval"]["expires_at"] = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        plan.signoff.write_text(yaml.safe_dump(record))
    if fault == "policy":
        plan.payload["native_protection"]["on_reject"] = "reduce_known_gap"
    if fault == "old":
        plan.run_flags.remove("--protected-resident")
    if fault == "attended":
        plan.run_flags.extend(["--attended-pilot", "--cycles", "1"])
    if fault == "cycles":
        plan.run_flags.extend(["--cycles", "2"])
    if fault == "immediate":
        plan.run_flags.append("--immediate")
    if fault == "no-stop":
        del plan.payload["native_protection"]
    if fault == "dynamic":
        plan.payload["pool"]["refresh"] = "daily"
    if fault == "unknown":
        plan.payload["resident"]["ignored"] = True
    if fault == "nan":
        plan.payload["resident"]["continuous_loss_usdt"] = "NaN"
    if fault == "zero":
        plan.payload["resident"]["continuous_loss_usdt"] = "0"
    if fault == "unbounded":
        plan.payload["resident"]["continuous_loss_usdt"] = "999"
    if fault == "no-alert":
        del plan.payload["alerts"]["webhook_url_2"]
    if fault == "no-watch":
        monkeypatch.delenv("BEIDOU_DEADMAN_MAINNET_URL")
    plan.profile.write_text(yaml.safe_dump(plan.payload))
    res = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert res.exit_code and "Error:" in res.output and not plan.requests, res.output
    assert not plan.server.ordinary_writes and not plan.server.native.mutations


@pytest.mark.parametrize("revoked", [False, True])
def test_resident_grant_is_single_use_with_monitor_and_stops(plan, monkeypatch, revoked):
    sign_preview(plan)
    ran = []

    async def checked(engine, cycles, **kw):
        assert cycles is None and not engine.config.mainnet_attended and engine.config.universe_pinned
        assert engine.config.mainnet_limits.continuous_loss_usdt == Decimal(3)
        await engine.startup()
        assert (await enter(engine, engine.clock)).status == "FILLED"
        await engine.monitor()
        assert len(plan.server.native.open) == 1
        if revoked:
            plan.signoff.write_text("# revoked")
            with pytest.raises(MainnetExecutionBlocked):
                await engine.monitor()
            assert engine.config.kill_switch_path.exists()
            with pytest.raises(GuardError):
                engine._check_active_release()
        ran.append(True)
        return 1

    monkeypatch.setattr(ResidentProtectedEngine, "run", checked)
    res = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert res.exit_code == 0 and ran == [True], (res.exception, res.output)
    if not revoked:
        replay = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
        assert replay.exit_code and "already consumed" in replay.output
    assert ran == [True] and len(plan.server.ordinary_writes) == len(plan.server.native.open) == 1


@pytest.mark.parametrize("issue", ["key", "cap", "receipt", "clock", "emergency", "balance", "orders"])
def test_resident_checks_bound_client_before_trading(plan, monkeypatch, issue):
    sign_preview(plan)
    original = live_cmd.build_venue

    def venue(*args, **kwargs):
        result = original(*args, **kwargs)
        if issue == "key":
            result.rest_client.account_key_digest = "wrong"
        elif issue == "cap":
            monkeypatch.setenv("BEIDOU_MAINNET_MAX_EQUITY_USDT", "190")
        elif issue == "clock":

            async def failed():
                raise TimeoutError("mock failure")

            monkeypatch.setattr(result, "sync_clock", failed)
        return result

    monkeypatch.setattr(live_cmd, "build_venue", venue)
    reached = []

    async def startup(engine, *args, **kw):
        reached.append(True)
        if issue == "receipt":
            engine._launch.receipt.write_text("mismatch")
        if issue == "emergency":
            (engine.store.directory / "emergency-exit").mkdir(parents=True)
        if issue == "balance":
            plan.server.venue.balance += 1
        if issue == "orders":
            plan.server.others = [
                {
                    "symbol": SYMBOL,
                    "clientOrderId": "external",
                    "orderId": 44,
                    "side": "SELL",
                    "executedQty": "0",
                    "status": "NEW",
                    "avgPrice": "0",
                    "reduceOnly": False,
                }
            ]
        await engine.startup()
        return 1

    monkeypatch.setattr(ResidentProtectedEngine, "run", startup)
    res = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert res.exit_code and len(reached) == int(issue not in ("key", "cap")), (res.output, res.exception)
    assert isinstance(res.exception, (RuntimeError, SystemExit)), res.exception
    assert not plan.server.native.mutations and not plan.server.ordinary_writes and not plan.server.venue.leverage


@pytest.mark.parametrize("primary", ["", "http://primary.invalid/x", "https://primary.invalid/x"])
def test_personal_resident_primary_only(plan, monkeypatch, primary):
    plan.payload["alerts"] = {"webhook_url": primary}
    plan.profile.write_text(yaml.safe_dump(plan.payload))
    monkeypatch.delenv("BEIDOU_DEADMAN_MAINNET_URL")
    result = plan.runner.invoke(live_cmd.live_run, [*plan.run_flags, "--approval-preview"])
    assert (result.exit_code == 0) == primary.startswith("https://"), result.output
    assert not plan.requests


@pytest.mark.parametrize("issue", ["normal", "changed", "pinned", "no-alert", "monitor-conflict"])
def test_resident_daily_selection_uses_signed_rules_and_private_state(plan, monkeypatch, issue, tmp_path):
    from dataclasses import replace

    from beidou_data.pool import UniverseUpdate

    plan.payload["resident"] = {"continuous_loss_usdt": "3", "selection": "daily"}
    plan.payload["pool"] = {"refresh": "daily"}
    spec = tmp_path / "universe.yaml"
    spec.write_text("top_n: 15\n")
    plan.payload["universe"] = str(spec)
    plan.payload["alerts"].pop("webhook_url_2")
    monkeypatch.delenv("BEIDOU_DEADMAN_MAINNET_URL")
    original = live_cmd.live_config

    def config(*a, **kw):
        return replace(original(*a, **kw), universe_refresh=True, universe_pinned=issue == "pinned")

    monkeypatch.setattr(live_cmd, "live_config", config)
    if issue == "no-alert":
        plan.payload["alerts"]["webhook_url"] = ""
    if issue == "monitor-conflict":
        monkeypatch.setenv("BEIDOU_DEADMAN_MAINNET_URL", plan.payload["alerts"]["webhook_url"])
    plan.profile.write_text(yaml.safe_dump(plan.payload))
    if issue in ("pinned", "no-alert", "monitor-conflict"):
        res = plan.runner.invoke(live_cmd.live_run, [*plan.run_flags, "--approval-preview"])
        assert res.exit_code and "Error:" in res.output and not plan.requests
        return
    sign_preview(plan)
    if issue == "changed":
        spec.write_text("top_n: 20\n")
    choices = []

    class Rotation:
        async def select(self, previous, rules, **kw):
            choices.append(list(previous))
            return UniverseUpdate(("ADAUSDT",), ("ADAUSDT",), (SYMBOL,), 1, {})

    monkeypatch.setattr(live_cmd, "build_pool", lambda *a: Rotation())

    async def tick(engine, cycles, **kw):
        assert not engine.config.universe_pinned and engine.universe_sink is None
        await engine.startup()
        await enter(engine, engine.clock)
        engine.rules["ADAUSDT"] = replace(engine.rules[SYMBOL], symbol="ADAUSDT")
        bar = engine.clock.now_ms() - 3600000
        await engine._maybe_refresh_universe(bar)
        assert engine.universe == ["ADAUSDT"] and engine.state.pending_pool_leverage == ["ADAUSDT"]
        assert SYMBOL in engine.managed_symbols() and SYMBOL in engine.state.leaving
        assert await engine._maybe_refresh_universe(bar + 1000) is None
        assert len(plan.server.native.open) == 1 and len(plan.server.ordinary_writes) == 1
        return 1

    monkeypatch.setattr(ResidentProtectedEngine, "run", tick)
    res = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    if issue == "normal":
        assert res.exit_code == 0 and choices == [[SYMBOL]], (res.output, res.exception)
    else:
        assert res.exit_code and "does not bind" in res.output and not plan.requests


def test_overlong_resident_grant_refused_before_client(plan):
    sign_preview(plan)
    doc = yaml.safe_load(plan.signoff.read_text())
    doc["approval"]["expires_at"] = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    plan.signoff.write_text(yaml.safe_dump(doc))
    result = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert result.exit_code and "30 days" in result.output and not plan.requests


def test_resident_warns_and_stops_new_entries_before_grant_ends(plan, monkeypatch):
    from beidou_live.rebalancer import PlannedOrder
    from beidou_live.resident import ResidentLaunch
    from beidou_shared.types import Side

    sign_preview(plan)
    doc = yaml.safe_load(plan.signoff.read_text())
    start = datetime.fromisoformat(doc["approval"]["starts_at"])
    doc["approval"]["expires_at"] = (start + timedelta(days=30)).isoformat()
    plan.signoff.write_text(yaml.safe_dump(doc))
    calls = []

    async def check(engine, *args, **kwargs):
        await engine.startup()
        assert (await enter(engine, engine.clock)).status == "FILLED"

        async def notify(text, *, key):
            calls.append((key, text))
            return len(calls) > 1

        monkeypatch.setattr(engine.alerts, "send", notify)
        for seconds in (90000, 86400, 86000, 85000, 3600, 3599, 120, 119):
            monkeypatch.setattr(ResidentLaunch, "seconds_left", lambda self, n=seconds: n)
            await engine.monitor()
        assert len(calls) == 4 and len({k for k, _ in calls}) == 3
        assert all("授权" in t for _, t in calls)
        with pytest.raises(MainnetExecutionBlocked, match="APPROVAL_ENDING"):
            await engine._submit_mainnet_order(
                PlannedOrder(SYMBOL, Side.BUY, Decimal(8), False, "no-add", 0.1, 6, 12, 0.75),
                8,
                {"orders": []},
                bar_open_ms=engine.clock.now_ms() - 3600000,
                decision_closes={SYMBOL: 0.75},
            )
        # The last wire check also catches a boundary crossed AFTER the planning check.
        with pytest.raises(MainnetExecutionBlocked, match="APPROVAL_ENDING"):
            await engine._place(PlannedOrder(SYMBOL, Side.BUY, Decimal(8), False, "no-wire", 0.1, 6, 12, 0.75))
        assert not engine.state.mainnet_order_intent
        assert len(plan.server.ordinary_writes) == len(plan.server.native.open) == 1
        reduce = PlannedOrder(SYMBOL, Side.SELL, Decimal(8), True, "reduce", 0, 6, 0, 0.75)
        result = await engine._submit_mainnet_order(
            reduce, 8, {"orders": []}, bar_open_ms=engine.clock.now_ms() - 3600000, decision_closes={SYMBOL: 0.75}
        )
        assert result.status == "FILLED" and not plan.server.native.open
        assert [o.reduce_only for o in plan.server.ordinary_writes] == [False, True]
        return 1

    monkeypatch.setattr(ResidentProtectedEngine, "run", check)
    result = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert result.exit_code == 0 and calls, (result.exception, result.output)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_confirmed_policy_hands_off_with_alert(plan, monkeypatch, ambiguous):
    import httpx

    plan.payload["native_protection"]["on_reject"] = "reduce_known_gap"
    plan.profile.write_text(yaml.safe_dump(plan.payload))
    sign_preview(plan)
    original = plan.server.respond
    messages = []
    stop_posts = []

    async def respond(req):
        if req.url.path == "/fapi/v1/algoOrder" and req.method == "POST":
            stop_posts.append(req.method)
            if ambiguous:
                raise httpx.ReadTimeout("fixture timeout", request=req)
        return await original(req)

    async def check(engine, *args, **kw):
        await engine.startup()
        plan.server.reject_stop = True

        async def notify(text, *, key):
            messages.append((text, key))
            return True

        async def cycle(bar):
            return await enter(engine, engine.clock)

        monkeypatch.setattr(engine.alerts, "send", notify)
        monkeypatch.setattr(engine, "run_cycle", cycle)
        with pytest.raises(MainnetExecutionBlocked):
            await engine.guarded_cycle(engine.clock.now_ms() - 3600000)
        assert engine.config.kill_switch_path.exists()
        assert len(stop_posts) == 1
        assert [o.reduce_only for o in plan.server.ordinary_writes] == ([False] if ambiguous else [False, True])
        assert bool(await engine.venue.positions()) is ambiguous
        return 1

    monkeypatch.setattr(plan.server, "respond", respond)
    monkeypatch.setattr(ResidentProtectedEngine, "run", check)
    result = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert result.exit_code == 0 and len(messages) == 1, (result.exception, result.output)
    assert "接管" in messages[0][0]


def test_expired_grant_stops_without_forcing_exit_or_renewing(plan, monkeypatch):
    from beidou_live import mainnet_approval

    sign_preview(plan)
    verified = []

    async def check(engine, *args, **kwargs):
        await engine.startup()
        assert (await enter(engine, engine.clock)).status == "FILLED"
        before = list(plan.server.native.mutations)
        end = engine._launch.approval.expires

        class AtExpiry(datetime):
            @classmethod
            def now(cls, tz=None):
                return end.astimezone(tz)

        async def failed_notice(*args, **kwargs):
            raise TimeoutError("local mock channel unavailable")

        monkeypatch.setattr(mainnet_approval, "datetime", AtExpiry)
        monkeypatch.setattr(engine.alerts, "send", failed_notice)
        with pytest.raises(MainnetExecutionBlocked):
            await engine.monitor()
        assert engine.config.kill_switch_path.exists()
        assert len(plan.server.ordinary_writes) == len(plan.server.native.open) == 1
        assert before == plan.server.native.mutations
        with pytest.raises(GuardError, match="outside"):
            engine._check_active_release()
        verified.append(True)
        return 1

    monkeypatch.setattr(ResidentProtectedEngine, "run", check)
    result = plan.runner.invoke(live_cmd.live_run, plan.run_flags)
    assert result.exit_code == 0 and verified, (result.exception, result.output)
