"""Regression checks for the pre-registered comparison's measurement and execution seams."""

import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from beidou_live.report_risk import _correlation_window
from beidou_shared.config import load_yaml
from beidou_shared.types import InstrumentRules


def comparison():
    path = Path(__file__).resolve().parents[1] / "scratchpad/health_completion_comparison.py"
    spec = importlib.util.spec_from_file_location("health_comparison", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_capital_and_exit_scenarios_use_existing_planner():
    index = pd.date_range("2026-11-16", periods=24, freq="h", tz="UTC")
    close = pd.DataFrame({"BTCUSDT": 65_000.0, "ETHUSDT": 1_900.0}, index=index)
    panel = SimpleNamespace(close=close, index=index, quote_volume=close * 1000, volume=close * 0 + 1000)
    raw = pd.DataFrame({"BTCUSDT": -0.02, "ETHUSDT": -0.005}, index=index)
    rules = {
        symbol: InstrumentRules(symbol, Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("5"))
        for symbol in close.columns
    }
    result = comparison().execution_scenarios(panel, raw, raw, raw.notna(), load_yaml("config/live.demo.yaml"), rules)
    assert [row["capital"] for row in result] == [5000, 10000, 50000, 100000]
    assert all(len(row["exit_scenarios"]) == 2 for row in result)
    assert result[0]["entry_skip_reasons"]["BAND_BLOCKS_ENTRY"] == 1


def test_vectorized_risk_matches_production_estimator_and_excludes_future():
    index = pd.date_range("2026-01-01", periods=4200, freq="h", tz="UTC")
    rng = np.random.default_rng(47)
    close = pd.DataFrame(
        np.exp(np.cumsum(rng.normal(0, 0.01, (4200, 3)), axis=0)),
        index=index,
        columns=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    )
    weights = close * 0 + [0.2, -0.1, -0.15]
    module = comparison()
    measured, correlations = module.risk_series(SimpleNamespace(close=close, index=index), weights)
    frame = close.pct_change(fill_method=None).iloc[-169:-1].copy()
    frame.index = frame.index.as_unit("ms").asi8
    reference = _correlation_window(frame, weights.iloc[-1].to_numpy(), 7)
    assert measured.iloc[-1] == pytest.approx(reference["effective_bets"], abs=1e-12)
    assert correlations.iloc[-1] == pytest.approx(reference["same_side"]["weighted_mean"], abs=1e-12)
    changed = close.copy()
    changed.iloc[-1] *= 100
    replay, _ = module.risk_series(SimpleNamespace(close=changed, index=index), weights)
    assert replay.iloc[-1] == measured.iloc[-1]
