"""Bounded Demo alignment remains local even when using the pilot order journal."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from beidou_live.engine import PAPER_DEMO_GATE as GATE
from beidou_live.engine import AccountGate, LiveEngine
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.paper import PaperVenue
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import StateStore
from beidou_shared.types import OrderRequest, Side
from scripts.demo_parity import BALANCE, HOUR, Archive, configuration
from tests.fakes.fake_venue import DEFAULT_RULES, FakeVenue
from tests.live.fakes import FakeClock

SYMBOL = "BNBUSDT"


def build(tmp_path: Path, **overrides: Any) -> LiveEngine:
    model, cfg = configuration([SYMBOL], tmp_path)
    clock = FakeClock(1794963659000)
    venue = PaperVenue(
        rules=DEFAULT_RULES, balance=float(BALANCE), state_path=tmp_path / "account.json", now_ms=clock.now_ms
    )
    venue.mark({SYMBOL: 600.0})
    kwargs: dict[str, Any] = {
        "venue": venue,
        "model": model,
        "clock": clock,
        "market": Archive.__new__(Archive),
        "store": StateStore(tmp_path),
    }
    return LiveEngine(overrides.pop("config", cfg), **(kwargs | overrides))


def test_parity_rejects_other_venues_and_real_gates(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="local Paper"):
        build(tmp_path, venue=FakeVenue())
    _, cfg = configuration([SYMBOL], tmp_path)
    with pytest.raises(
        ValueError, match="daily leverage scheduling requires Demo or the matching protected resident policy"
    ):
        build(tmp_path, config=replace(cfg, account_gate=AccountGate("fapi.binance.com")))
    with pytest.raises(ValueError, match="local Paper"):
        build(tmp_path, config=replace(cfg, portfolio=replace(cfg.portfolio, vol_target=0.50)))
    with pytest.raises(ValueError, match="local Paper"):
        build(tmp_path, config=replace(cfg, mainnet_limits=None))
    with pytest.raises(ValueError, match="serial"):
        build(tmp_path, order_concurrency=2)


def test_parity_config_is_separate(tmp_path: Path) -> None:
    cfg = build(tmp_path).config
    assert cfg.portfolio.vol_target == 0.175
    assert cfg.universe_refresh and not cfg.universe_pinned
    assert max(cfg.leverage_tiers) == 10
    assert (cfg.leverage_hysteresis, cfg.leverage_daily_changes) == (24, 10)
    assert cfg.probes[0].max_loss == 0.051
    assert cfg.kill_switch_path.parent == tmp_path and not cfg.kill_switch_paths
    assert (cfg.exits.stop_loss, cfg.exits.take_profit, cfg.exits.cooldown_bars) == (6, 6, 24)


async def test_pool_does_not_use_later_snapshots() -> None:
    pool = Archive.__new__(Archive)
    pool.bar = 0
    pool.updates = {HOUR: {"at_ms": 2 * HOUR + 30_000, "symbols": [SYMBOL], "volumes": {SYMBOL: 1}}}
    with pytest.raises(LookupError):
        await pool.select([], DEFAULT_RULES)
    pool.bar = HOUR
    result = await pool.select(["ETHUSDT"], DEFAULT_RULES)
    assert result.entered == (SYMBOL,) and result.left == ("ETHUSDT",)
    pool.updates[HOUR]["at_ms"] = 3 * HOUR
    with pytest.raises(ValueError, match="timestamp"):
        await pool.select([], DEFAULT_RULES)


async def test_settlement_survives_reprocessing(tmp_path: Path) -> None:
    pool = Archive.__new__(Archive)
    pool.bar = 0
    pool.events = {0: [(SYMBOL, HOUR + 2, 600, 0.001)]}
    venue = build(tmp_path).venue
    assert isinstance(venue, PaperVenue)
    venue.qty[SYMBOL] = 0.02
    pool.settle(venue)
    pool.settle(venue)
    assert len(venue.income_log) == 1 and venue.balance == pytest.approx(float(BALANCE) - 0.012)


@pytest.mark.parametrize("lost", [False, True])
async def test_post_fill_power_loss_reconciles_or_stays_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    monkeypatch.setenv(GATE.cap_env, str(BALANCE + 10))
    engine = build(tmp_path)
    await engine.startup()
    place = engine.venue.place_order

    async def crash(request: OrderRequest) -> None:
        await place(request)
        raise SystemExit("power loss")

    monkeypatch.setattr(engine.venue, "place_order", crash)
    order = PlannedOrder(SYMBOL, Side.BUY, Decimal("0.02"), False, "bd-paper-test", 0.08, 0, 12, 600)
    with pytest.raises(SystemExit):
        await engine._execute_orders(
            [order],
            {"orders": [], "targets": {SYMBOL: 0.08}},
            bar_open_ms=1794960000000,
            decision_closes={SYMBOL: 600.0},
        )
    assert engine.store.load().mainnet_order_intent
    recovered = build(tmp_path)
    assert isinstance(recovered.venue, PaperVenue)
    if lost:
        recovered.venue.orders.clear()
        with pytest.raises(MainnetExecutionBlocked, match="unresolved"):
            await recovered.startup()
        assert recovered.store.load().mainnet_order_intent
    else:
        await recovered.startup()
        assert not recovered.store.load().mainnet_order_intent
        assert len(recovered.venue.orders) == 1
        assert len(recovered.store.read_jsonl(recovered.store.trades_path)) == 1
    assert recovered.venue.qty == {SYMBOL: 0.02}
    assert recovered.config.kill_switch_path.exists()
