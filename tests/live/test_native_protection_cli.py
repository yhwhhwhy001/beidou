"""Use the production CLI, real approval fingerprint and a local Binance mock."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import yaml
from click.testing import CliRunner

from beidou_cli import live_cmd
from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_exchange.guard import WriteGuard
from beidou_live.alerts import WebhookAlerts
from beidou_live.engine import AccountGate
from beidou_live.mainnet_protection import MainnetProtectedEngine
from beidou_live.paper import PaperVenue
from beidou_live.state import StateStore
from beidou_shared.types import InstrumentRules
from scripts.demo_parity import Archive, configuration
from tests.live.fakes import FakeClock
from tests.live.test_mainnet_protection_candidate import CAPITAL, SYMBOL, BinanceFixture, enter


@pytest.fixture
def cli(tmp_path, monkeypatch):
    clock = FakeClock(int(datetime.now(UTC).timestamp() * 1000))
    model, config = configuration([SYMBOL], tmp_path, CAPITAL, research_vol=0.50)
    gate = AccountGate("fapi.binance.com", "BEIDOU_MAINNET_MAX_EQUITY_USDT")
    config = replace(
        config, account_gate=gate, leverage_daily_changes=0, universe_refresh=False, expect_multi_assets=False
    )
    exchange = PaperVenue(
        rules={SYMBOL: InstrumentRules(SYMBOL, Decimal(".001"), Decimal(".1"), Decimal(".1"), Decimal(5))},
        balance=float(CAPITAL),
        now_ms=clock.now_ms,
    )
    exchange.mark({SYMBOL: 0.75})
    server = BinanceFixture(exchange)
    for suffix, value in {
        "EQUITY_USDT": CAPITAL + 10,
        "ORDER_USDT": 15,
        "SYMBOL_USDT": 18,
        "GROSS_USDT": 60,
        "DAILY_LOSS_USDT": 1,
        "LEVERAGE": 10,
        "PLANNED_GROSS_USDT": 50,
    }.items():
        monkeypatch.setenv("BEIDOU_MAINNET_MAX_" + suffix, str(value))
    monkeypatch.setenv("BEIDOU_MAINNET_PILOT_PRINCIPAL_USDT", str(CAPITAL))
    monkeypatch.setenv("BEIDOU_MAINNET_API_KEY", "fixture")
    profile = tmp_path / "mainnet-protected.yaml"
    signoff = tmp_path / "fixture-signoff"
    source = tmp_path / "included-source.py"
    source.write_text("# fixture\n")
    registry_path = tmp_path / "registry.yaml"
    costs = tmp_path / "costs.yaml"
    for path in (registry_path, costs, tmp_path / "membership.json", tmp_path / "membership.parquet"):
        path.write_text("fixture")
    policy = {"units": "6", "distance_cap": "0.20", "on_reject": "handoff"}
    payload = {
        "profile": "mainnet-protected",
        "venue": {"rest_url": "https://fapi.binance.com", "api_key_env": "BEIDOU_MAINNET_API_KEY"},
        "registry": str(registry_path),
        "costs": str(costs),
        "alerts": {"webhook_url": "https://alerts.invalid/fixture"},
        "native_protection": policy,
    }
    profile.write_text(yaml.safe_dump(payload))
    monkeypatch.setattr(live_cmd, "APP_SUPPORT", tmp_path)
    monkeypatch.setattr(live_cmd, "account_lock_path", lambda *_: tmp_path / "account.lock")
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(live_cmd, "sys", SimpleNamespace(stdin=tty, stdout=tty, stderr=tty))
    monkeypatch.setattr(live_cmd, "signal", SimpleNamespace(SIGTERM=15, SIGINT=2, signal=lambda *_: None))
    monkeypatch.setattr(live_cmd, "resolve_universe", lambda *_, **__: [SYMBOL])
    monkeypatch.setattr(live_cmd, "registry_evidence_problems", lambda *_, **__: [])
    monkeypatch.setattr(
        live_cmd, "registry_dataset_problems", lambda *_, **__: SimpleNamespace(blocking=[], advisory=[])
    )
    monkeypatch.setattr(live_cmd, "build_store", lambda *_, **__: StateStore(tmp_path / "state"))
    monkeypatch.setattr(live_cmd, "live_config", lambda *_, **__: config)
    monkeypatch.setattr(live_cmd, "runtime_source_files", lambda: [source])
    monkeypatch.setattr(live_cmd, "pending_registry_change", lambda *_: tmp_path / "no-pending")
    monkeypatch.setattr(live_cmd, "SystemClock", lambda: clock)
    monkeypatch.setattr(live_cmd, "read_spot_verification", lambda *_: None)
    monkeypatch.setattr(live_cmd, "build_model_from_profile", lambda *_: (model, live_cmd.Registry(1, "mean", 0.0, ())))
    original_release = live_cmd.venue_release
    monkeypatch.setattr(
        live_cmd, "venue_release", lambda *a, **kw: replace(original_release(*a, **kw), signoff_path=signoff)
    )
    requests = []

    def venue(*_, mainnet):
        requests.append(mainnet.exit_only)
        guard = WriteGuard("https://fapi.binance.com", config.kill_switch_path, mainnet=mainnet)
        return BinanceUsdmVenue(
            BinanceRestClient(
                "https://fapi.binance.com",
                "fixture",
                "fixture",
                guard=guard,
                max_retries=0,
                transport=httpx.MockTransport(server.handle),
            )
        )

    class Market(Archive):
        def __init__(self):
            pass

        async def aclose(self):
            pass

    monkeypatch.setattr(live_cmd, "build_venue", venue)
    monkeypatch.setattr(live_cmd, "build_market_data", lambda *_: Market())
    monkeypatch.setattr(live_cmd, "engage_kill_switch", lambda *_: config.kill_switch_path)
    monkeypatch.setattr(
        live_cmd,
        "WebhookAlerts",
        lambda *a, **kw: WebhookAlerts(
            *a, **kw, transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"code": 0}))
        ),
    )

    async def scheduled_cycle(engine, cycles, **kwargs):
        assert cycles == 1 and engine.config.mainnet_attended
        await engine.startup()
        result = await enter(engine, clock)
        assert result.status == "FILLED"
        record = {}
        await engine._readback_attended_pilot(record)
        assert record["pilot_readback"]["conditional_orders"] == 1
        return 1

    monkeypatch.setattr(MainnetProtectedEngine, "run", scheduled_cycle)
    common = ["--profile", str(profile), "--data-root", str(tmp_path), "--mainnet"]
    run_flags = [*common, "--attended-pilot", "--cycles", "1", "--armed"]
    return SimpleNamespace(
        runner=CliRunner(),
        profile=profile,
        payload=payload,
        server=server,
        requests=requests,
        source=source,
        signoff=signoff,
        common=common,
        run_flags=run_flags,
    )


def sign_preview(cli):
    import json

    preview = cli.runner.invoke(live_cmd.live_run, [*cli.run_flags, "--approval-preview"])
    assert preview.exit_code == 0, preview.exception or preview.output
    fingerprint = json.loads(preview.output)["approval_fingerprint"]
    now = datetime.now(UTC)
    approval = {
        "profile": str(cli.profile),
        "approval": {
            "id": "fixture-protected",
            "starts_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(minutes=15 if "--protected-resident" in cli.run_flags else 1)).isoformat(),
            "fingerprint": fingerprint,
        },
    }
    cli.signoff.write_text(yaml.safe_dump(approval))


@pytest.mark.parametrize("changed", [None, "policy", "source"])
def test_signed_native_launch_and_explicit_exit(cli, changed):
    sign_preview(cli)
    assert not cli.requests
    if changed == "policy":
        cli.payload["native_protection"]["distance_cap"] = ".15"
        cli.profile.write_text(yaml.safe_dump(cli.payload))
    elif changed == "source":
        cli.source.write_text("# changed source fixture\n")
    result = cli.runner.invoke(live_cmd.live_run, cli.run_flags)
    if changed:
        assert result.exit_code and "does not bind" in result.output
        assert not cli.requests and not cli.server.ordinary_writes and not cli.server.native.mutations
        return
    assert result.exit_code == 0, result.exception or result.output
    assert len(cli.server.native.open) == 1 and cli.requests == [False]
    # The exit command uses the original exit-only guard even after normal approval is reclaimed.
    cli.signoff.unlink()
    result = cli.runner.invoke(live_cmd.live_flatten, [*cli.common, "--yes"])
    assert result.exit_code == 0, result.exception or result.output
    assert cli.requests == [False, True]
    assert [row.reduce_only for row in cli.server.ordinary_writes] == [False, True]
    assert [method for method, _ in cli.server.native.mutations] == ["POST", "DELETE"]
    assert not cli.server.native.open


def test_native_plan_cannot_enter_unattended_through_legacy_flags(cli):
    result = cli.runner.invoke(live_cmd.live_run, [*cli.common, "--armed"])
    assert result.exit_code and "one-cycle mainnet attended" in result.output
    assert not cli.requests


def test_single_symbol_exit_uses_durable_rejection_after_approval_is_removed(cli):
    sign_preview(cli)
    cli.server.reject_stop = True
    failure = cli.runner.invoke(live_cmd.live_run, cli.run_flags)
    assert failure.exit_code == 1 and "stop coverage unverified" in str(failure.exception)
    assert [row.reduce_only for row in cli.server.ordinary_writes] == [False]
    cli.signoff.unlink()
    result = cli.runner.invoke(live_cmd.live_flatten, [*cli.common, "--yes", "--rejected-stop-symbol", SYMBOL])
    assert result.exit_code == 0, result.exception or result.output
    assert cli.requests == [False, True]
    assert [row.reduce_only for row in cli.server.ordinary_writes] == [False, True]
    assert not cli.server.native.open
