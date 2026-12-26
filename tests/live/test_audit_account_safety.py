from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from beidou_live.attribution import attribute, usdt_day_flow
from beidou_live.construction import runtime_profile_digest
from beidou_live.demo_recovery import DemoOrders
from beidou_live.engine import LiveEngine
from beidou_live.exposure_limits import correction_targets
from beidou_live.mainnet_handoff import read_mainnet_handoff
from beidou_live.rebalancer import PlannedOrder, plan_rebalance
from beidou_live.reconciler import take_snapshot
from beidou_live.state import StateUnreadable
from beidou_shared.types import Position, Side
from tests.live.test_a_quarantine_moves_the_pinned_digest import _engine, _report
from tests.live.test_cycle_deadlines_and_missing_bars import world as world


async def test_handoff_does_not_confirm_flat_when_account_still_holds(world: dict[str, Any]) -> None:
    venue = world["venue"]
    account = await venue.account()

    async def account_with_position() -> Any:
        return replace(account, positions={"BTCUSDT": Position("BTCUSDT", 1.0, 100.0, 100.0)})

    async def no_conditions() -> bool:
        return False

    venue.account, venue.has_open_algo_orders = account_with_position, no_conditions
    assert not (await read_mainnet_handoff(venue))["readback_complete"]


@pytest.mark.parametrize("payload", [None, "{}", '{"cycles":2,"last_income_ms":"old"}'])
async def test_demo_with_history_refuses_empty_or_invalid_state(world: dict[str, Any], payload: str | None) -> None:
    store = world["store"]
    store.append_trade({"symbol": "BTCUSDT", "status": "FILLED"})
    if payload is not None:
        store.state_path.write_text(payload)
    engine = world["engine"]
    with pytest.raises(StateUnreadable):
        LiveEngine(
            engine.config,
            model=engine.model,
            market=engine.market,
            venue=engine.venue,
            clock=engine.clock,
            store=store,
            journal_demo_orders=True,
        )


async def test_midnight_cashflows_only_adjust_usdt_after_the_anchor(world: dict[str, Any]) -> None:
    engine, venue = world["engine"], world["venue"]
    engine.config = replace(engine.config, guards=replace(engine.config.guards, max_gross_denominator="usdt_equity"))
    anchor = engine.clock.now_ms() - 100
    engine.state.day_start_equity = 9_000.0
    engine.state.day_start_observed_ms = anchor
    engine.state.last_income_ms = anchor - 500

    async def income(*_args: Any) -> list[dict[str, Any]]:
        return [
            {"incomeType": "TRANSFER", "asset": asset, "income": value, "time": anchor + offset, "tranId": i}
            for i, (asset, value, offset) in enumerate([("USDT", "-1000", -1), ("USDT", "50", 1), ("USDC", "700", 2)])
        ]

    venue.income = income
    await engine._ingest_income(world["bar"], 9_000.0)
    assert engine.state.day_start_equity == 9_050.0


async def test_demo_flip_preserves_close_with_zero_available_margin(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, venue, store = world["engine"], world["venue"], world["store"]
    await engine.startup()
    engine.demo_orders = DemoOrders(venue, store, engine.state)
    venue.qty["BTCUSDT"] = 1.0
    venue.entry["BTCUSDT"] = venue.prices["BTCUSDT"] = 100.0
    order = PlannedOrder("BTCUSDT", Side.SELL, Decimal("2"), False, "bd-flip", -0.01, 100, -100, 100)
    account = venue.account

    async def no_margin() -> Any:
        return replace(await account(), available_balance=0.0)

    venue.account = no_margin
    monkeypatch.setattr("beidou_live.engine.plan_rebalance", lambda *_a, **_kw: ([order], []))
    await engine.run_cycle(world["bar"])
    assert [(r.reduce_only, r.quantity) for r in venue.order_log] == [(True, Decimal("1"))]


async def test_success_clears_a_previous_rejection_streak() -> None:
    engine = _engine(pinned=False, after=3)
    rejected = _report("CYSUSDT", "REJECTED")
    accepted = _report("CYSUSDT", "FILLED")
    peer = _report("BTCUSDT", "FILLED")
    for receipt in (rejected, accepted, rejected, accepted, rejected):
        assert not await engine._quarantine([receipt, peer])
    assert engine.state.reject_streak == {"CYSUSDT": 1}


async def test_hard_symbol_correction_bypasses_the_ordinary_band(world: dict[str, Any]) -> None:
    engine, venue = world["engine"], world["venue"]
    await engine.startup()
    symbol = "BTCUSDT"
    venue.prices[symbol] = venue.entry[symbol] = 100.0
    venue.qty[symbol] = 16.0
    snapshot = await take_snapshot(venue, [symbol])
    targets = correction_targets(snapshot, engine.config.guards, {symbol: 0.15}, snapshot.equity)
    orders, _ = plan_rebalance(
        targets,
        managed_symbols=[symbol],
        equity=snapshot.equity,
        positions=snapshot.positions,
        prices=snapshot.prices,
        rules=engine.rules,
        bar_open_ms=world["bar"],
        params=replace(engine.config.rebalance, no_trade_rel_band=0.4),
        mandatory_reductions=targets.keys(),
    )
    assert [(r.reduce_only, r.quantity) for r in orders] == [(True, Decimal("1"))]


def test_cash_during_the_account_observation_does_not_guess_an_anchor() -> None:
    row = {"asset": "USDT", "incomeType": "TRANSFER", "income": "100", "time": 99, "tranId": 4}
    assert usdt_day_flow([row], 100, 90, 98) is None
    assert usdt_day_flow([row, row], 98, 90) == 100
    assert usdt_day_flow([row], 98, 99) == 0
    assert usdt_day_flow([row], 98, 90, balance_read_from_ms=99) is None
    assert usdt_day_flow([row, row | {"income": "101"}], 98, 90) is None


def test_a_close_uses_its_own_latched_strategy_ownership() -> None:
    charged = [
        {"symbol": "QUSDT", "incomeType": "REALIZED_PNL", "income": "14.93", "tradeId": "123"},
        {"symbol": "QUSDT", "incomeType": "COMMISSION", "income": "-0.03", "tradeId": "123"},
        {"symbol": "QUSDT", "incomeType": "FUNDING_FEE", "income": "0.07"},
    ]
    result = attribute(charged, {}, {}, close_shares={("QUSDT", "123"): {"main": 0.6, "sleeve": 0.4}})
    assert result["by_strategy"] == pytest.approx({"main": 8.94, "sleeve": 5.96})
    assert result["unattributed"] == pytest.approx(0.07)
    assert result["total"] == pytest.approx(14.97)


def test_runtime_digest_observes_parameters_outside_construction() -> None:
    params = {"pool": {"liquidity_window": 24}, "market_data": {"history_bars": 400}}
    original = runtime_profile_digest(params)
    assert original != runtime_profile_digest(params | {"pool": {"liquidity_window": 1}})
    assert original != runtime_profile_digest(params | {"market_data": {"history_bars": 1499}})


def test_paper_status_fingerprints_the_explicit_run_directory(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from beidou_cli.live_cmd import live_status, load_profile
    from beidou_live.state import StateStore

    for name in ("BEIDOU_ALERTS_WEBHOOK_URL", "BEIDOU_ALERTS_WEBHOOK_URL_2"):
        monkeypatch.delenv(name, raising=False)
    profile = load_profile("config/live.demo.yaml")
    directory = str(tmp_path / "paper-test")
    profile["paths"]["state_dir"] = directory
    monkeypatch.setattr("beidou_cli.live_cmd.clock_skew_seconds", lambda *args, **kwargs: None)
    for drift in (False, True):
        expected = "changed" if drift else runtime_profile_digest(profile)
        StateStore(directory).heartbeat({"phase": "OK", "runtime_profile": expected})
        result = CliRunner().invoke(live_status, ["--paper", "--state-dir", directory, "--check"])
        assert "没有成功完成的交易周期" in result.output, result.exception
        assert ("运行参数及输入文件与磁盘不一致" in result.output) == drift
