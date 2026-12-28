"""Local-only percentage budget. Never connect to an exchange."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from beidou_alpha.overlays.exits import ExitState, exit_step
from beidou_live.config import build_model_from_profile, live_config, load_profile, registry_evidence_problems
from beidou_live.mainnet_execution import MainnetExecutionBlocked, MainnetLimits, budget_risk_increases
from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot
from beidou_live.resident import resident_budget
from beidou_shared.types import AccountState, InstrumentRules, Position, Side

S = "XRPUSDT"


def profile():
    raw = load_profile("config/live.mainnet.equity.yaml")
    _, registry = build_model_from_profile(raw)
    assert not registry_evidence_problems(registry, raw)
    return raw, live_config(raw, [S], registry, dry_run=False)


def snap(value, held=0):
    pos = {S: Position(S, held, 1, 1)} if held else {}
    return Snapshot(AccountState(value, value, value, pos, usdt_equity=value), pos, {S: 1.0})


@pytest.mark.parametrize("equity", [100, 200, 1000, 30000])
def test_dynamic_limits(equity):
    raw, config = profile()
    base = resident_budget(raw, config, MainnetLimits.equity(D("166.75")))
    base.check_pilot_budget(None)
    assert base.leverage_ceiling == base.leverage == 15
    snapshot = snap(equity)
    limits = base.at_snapshot(snapshot)
    assert limits.order_usdt == limits.symbol_usdt == D("0.15") * equity
    assert limits.gross_usdt == limits.planned_gross_usdt == equity * 2
    assert base.daily_loss_reached(equity * 0.90, equity)
    assert not base.daily_loss_reached(equity * 0.91, equity)
    assert not base.continuous_loss_usdt
    order = PlannedOrder(S, Side.BUY, D(equity), False, "dynamic", 0.15, 0, 0, 1)
    rules = {S: InstrumentRules(S, D(".01"), D(".01"), D(".01"), D(5))}
    planned, _, record = budget_risk_increases([order], snapshot, base, rules)
    assert planned[0].quantity == limits.order_usdt
    assert record["cap_usdt"] == equity * 2
    assert base.refusal(planned[0], snapshot, equity_cap=None, day_start_equity=equity) is None
    assert base.refusal(order, snapshot, equity_cap=None, day_start_equity=equity)
    assert not budget_risk_increases([replace(order, quantity=D(2))], snapshot, base, rules)[0]


@pytest.mark.parametrize("bad", [None, 0, -1, float("inf"), float("nan")])
def test_invalid_equity_must_stop(bad):
    snapshot = snap(100)
    snapshot.account = replace(snapshot.account, usdt_equity=bad)
    with pytest.raises(MainnetExecutionBlocked):
        MainnetLimits.equity(D(100)).at_snapshot(snapshot)


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("daily", [0.01, 0.02])
def test_trailing_at_volatility_units_after_restart(sign, daily):
    _, cfg = profile()
    state = ExitState()
    for bar, units in enumerate((0, 2, 0, 4, 3, 2)):
        state, _, reason = exit_step(state, sign * 0.1, 100 + sign * units * (100 * daily), daily, bar, cfg.exits)
        assert reason == ("TRAILING_STOP" if bar == 5 else "")
        if bar == 3:
            state = ExitState.from_dict(state.to_dict())
    assert state.cooldown_direction == sign


def test_actual_gross_and_symbol():
    limits = MainnetLimits.equity(D(100))
    s = snap(100)
    for i in range(14):
        symbol = f"S{i}USDT"
        s.positions[symbol] = Position(symbol, 15, 1, 1)
        s.prices[symbol] = 1
    assert limits.checked_exposure(s)[1] == "MAINNET_GROSS_LIMIT"
    assert limits.checked_exposure(snap(100, 16))[1] == "MAINNET_SYMBOL_LIMIT"
    assert limits.checked_exposure(snap(200, 16))[1] is None


@pytest.mark.parametrize("bad", ["", "0", "-1", "NaN", "Infinity"])
def test_equity_needs_explicit_principal_without_pilot_settings(monkeypatch, bad):
    key = "BEIDOU_MAINNET_RESIDENT_PRINCIPAL_USDT"
    monkeypatch.setenv(key, bad)
    with pytest.raises(ValueError):
        MainnetLimits.equity_from_env()
    monkeypatch.setenv(key, "166.75")
    assert MainnetLimits.equity_from_env().principal_usdt == D("166.75")
    monkeypatch.setenv("BEIDOU_MAINNET_MAX_ORDER_USDT", "15")
    with pytest.raises(ValueError, match="mixed"):
        MainnetLimits.equity_from_env()


def test_one_overweight_symbol_cannot_mask_gross_breach():
    base = MainnetLimits.equity(D(100))
    s = snap(100, 16)
    assert base.correctable(base.checked_exposure(s)[1])
    s.positions["BTCUSDT"] = Position("BTCUSDT", 185, 1, 1)
    s.prices["BTCUSDT"] = 1
    assert base.checked_exposure(s)[1] == "MAINNET_GROSS_LIMIT"
    assert not base.correctable(base.checked_exposure(s)[1])


def test_cannot_authorize_wrong_budget_or_missing_trail():
    raw, cfg = profile()
    base = MainnetLimits.equity(D(100))
    for altered in (
        replace(base, leverage=16),
        replace(base, continuous_loss_usdt=D(3)),
        replace(base, gross_usdt=D(999)),
    ):
        with pytest.raises(ValueError):
            resident_budget(raw, cfg, altered)
    with pytest.raises(ValueError):
        resident_budget(raw, replace(cfg, exits=replace(cfg.exits, trailing_stop=0, trailing_activate=0)), base)
    with pytest.raises(ValueError):
        base.check_pilot_budget(110)


def test_reports_anchor_to_initial_principal_only(tmp_path):
    from beidou_cli.live_cmd import _report_budget
    from beidou_live.state import StateStore

    raw, _ = profile()
    store = StateStore(tmp_path)
    assert _report_budget(raw, store, False).usdt_baseline is None
    store.save(
        replace(
            store.load(),
            venue_host="fapi.binance.com",
            continuous_budget_digest="fixture",
            mainnet_pilot_principal="100.25",
            last_equity=150,
        )
    )
    assert _report_budget(raw, store, False).usdt_baseline == 100.25
    assert _report_budget(raw, store, True).usdt_baseline is None
