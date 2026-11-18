"""Reproduce the fixed T8 comparison registered in 4caa89fd and df4642d9."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from beidou_alpha.backtest import CostModel, ImpactModel, run_backtest
from beidou_alpha.overlays.exits import ExitParams
from beidou_alpha.overlays.exposure import BookGuardParams
from beidou_alpha.portfolio import entry_line
from beidou_alpha.validation.pipeline import score_book
from beidou_cli.research_panel import _entry, _load, _membership, _model, _resolve_symbols
from beidou_data.binance_public import PublicClient
from beidou_data.pool import membership_at_bars
from beidou_exchange.rules import quantize_qty
from beidou_live.composition import load_registry
from beidou_live.config import live_config
from beidou_live.rebalancer import plan_rebalance
from beidou_live.report_risk import effective_bets
from beidou_shared.binance_rules import parse_exchange_info
from beidou_shared.config import load_yaml
from beidou_shared.types import Position

ARMS = {
    "baseline": {},
    "pool_gate": {"pool_entry_gate": True},
    "hrp": {"budget_mode": "hrp", "hrp_refit_bars": 720},
}
CAPITALS = (5_000, 10_000, 50_000, 100_000)


def risk_series(panel, weights):
    """The production estimator on identical complete returns strictly before each execution."""
    returns = panel.close.pct_change(fill_method=None).to_numpy(dtype=float)
    values = weights.to_numpy(dtype=float)
    locations = panel.index.get_indexer(weights.index)
    btc = list(panel.close.columns).index("BTCUSDT")
    measured, correlation = {}, {}
    for offset in range(4000, len(weights)):
        exposure = values[offset]
        held = np.flatnonzero(exposure != 0.0)
        if len(held) < 2:
            continue
        columns = held if btc in held else np.append(held, btc)
        stop = locations[offset]
        frame = returns[max(0, stop - 168) : stop, columns]
        common = frame[np.isfinite(frame).all(axis=1)]
        if len(common) < 84 or np.any(common.std(axis=0) <= 0):
            continue
        own = common[:, : len(held)]
        bets = effective_bets(exposure[held], np.cov(own, rowvar=False))
        if bets is None:
            continue
        upper = np.triu_indices(len(held), 1)
        size = np.abs(exposure[held][upper[0]]) * np.abs(exposure[held][upper[1]])
        same = np.sign(exposure[held][upper[0]]) == np.sign(exposure[held][upper[1]])
        rho = np.corrcoef(own, rowvar=False)[upper]
        stamp = weights.index[offset]
        measured[stamp] = bets
        correlation[stamp] = float((size[same] * rho[same]).sum() / size[same].sum()) if same.any() else None
    return pd.Series(measured, dtype=float), pd.Series(correlation, dtype=float)


def execution_scenarios(panel, raw, held, membership, profile, rules):
    prices = panel.close.iloc[-1].dropna().to_dict()
    targets = raw.iloc[-1][membership.iloc[-1].reindex(raw.columns, fill_value=False)].fillna(0.0).to_dict()
    params = live_config(profile, list(targets), load_registry(profile["registry"]), dry_run=True).rebalance
    window = int((profile.get("pool") or {}).get("liquidity_window", 24))
    volume = panel.quote_volume if panel.quote_volume is not None else panel.volume * panel.close
    liquidity = volume.tail(window).mean().dropna().to_dict()
    stamp = int(panel.index[-1].timestamp() * 1000)
    cases = []
    for capital in CAPITALS:
        entries, skipped = plan_rebalance(
            targets,
            managed_symbols=list(targets),
            equity=capital,
            positions={},
            prices=prices,
            rules=rules,
            bar_open_ms=stamp,
            params=params,
            liquidity=liquidity,
        )
        exits = []
        for factor in (1.0, 0.5):
            marked = {symbol: price * factor for symbol, price in prices.items()}
            positions = {}
            missing = []
            for symbol, weight in held.iloc[-1].items():
                if not weight or symbol not in prices:
                    continue
                if symbol not in rules:
                    missing.append(symbol)
                    continue
                quantity = quantize_qty(abs(weight) * capital / prices[symbol], rules[symbol])
                if quantity:
                    positions[symbol] = Position(
                        symbol, float(quantity) * np.sign(weight), prices[symbol], marked[symbol]
                    )
            orders, refused = plan_rebalance(
                {},
                managed_symbols=list(positions),
                equity=capital,
                positions=positions,
                prices=marked,
                rules=rules,
                bar_open_ms=stamp,
                params=params,
                liquidity=liquidity,
            )
            residual = {symbol: position.qty for symbol, position in positions.items()}
            for order in orders:
                residual[order.symbol] += order.side.sign * float(order.quantity)
            exits.append(
                {
                    "price_factor": factor,
                    "held": len(positions),
                    "orders": len(orders),
                    "skip_reasons": dict(Counter(row["reason"] for row in refused)),
                    "residual_notional": sum(abs(qty) * marked[symbol] for symbol, qty in residual.items()),
                    "missing_rules": missing,
                }
            )
        cases.append(
            {
                "capital": capital,
                "entry_orders": len(entries),
                "entry_skip_reasons": dict(Counter(row["reason"] for row in skipped)),
                "participation_capped": sum(order.note == "PARTICIPATION_CAPPED" for order in entries),
                "exit_scenarios": exits,
            }
        )
    return cases


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--rules-snapshot", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    root, snapshot = Path(args.root), Path(args.rules_snapshot)
    if not snapshot.exists():
        with PublicClient(trust_env=False) as public:
            snapshot.write_text(
                json.dumps({"at": datetime.now(UTC).isoformat(), "exchange_info": public.exchange_info()})
            )
    snapshot_payload = json.loads(snapshot.read_text())
    rules = parse_exchange_info(snapshot_payload["exchange_info"])
    base = load_yaml("config/live.demo.yaml")
    results, risks, correlations = {}, {}, {}
    for arm, overrides in ARMS.items():
        profile = {**base, "portfolio": {**base["portfolio"], **overrides}}
        report_path = next(Path(f"reports/research/health-completion-{arm}").glob("*.json"))
        report = json.loads(report_path.read_text())
        selected = _resolve_symbols(str(root), "", "1h", "pit", profile)
        panel = _load(str(root), selected, "1h", "2021-01-01", "2026-11-17", True)
        membership = _membership(str(root), "pit", panel, 0, profile)
        entry = _entry("tsmom", "config/alpha_registry.yaml", '{"crowding_window":72}')
        model = _model(entry, profile, "1h")
        decisions, _, per_strategy = model.evaluate(panel, membership)
        raw = model.weights_from(per_strategy, panel.close, panel.bars_per_year, band=False)
        guards = BookGuardParams(**report["book_guards"])
        cost = CostModel(**report["costs"])
        impact = ImpactModel(**report["impact_model"])
        priced, overlaid = score_book(
            panel, decisions, cost, guards=guards, exits=ExitParams(**report["exits"]), impact=impact
        )
        assert abs(priced.summary()["annualized_sharpe"] - report["full_sample"]["annualized_sharpe"]) < 1e-9
        risks[arm], correlations[arm] = risk_series(panel, priced.weights)
        daily_raw = raw.groupby(raw.index.floor("D")).last()
        daily_members = (
            membership.reindex(columns=raw.columns, fill_value=False).groupby(membership.index.floor("D")).last()
        )
        wanted = daily_raw.abs().gt(0)
        blocked = wanted & daily_raw.abs().lt(entry_line(model.portfolio)) & daily_members
        base_table = pd.read_parquet(root / "membership.parquet")
        common_members = membership_at_bars(base_table, daily_raw.index)
        capacities = []
        for capital in CAPITALS:
            result = run_backtest(panel, overlaid, cost, guards=guards, impact=replace(impact, capital=capital))
            capacities.append(
                {
                    "capital": capital,
                    "net_sharpe": result.summary()["annualized_sharpe"],
                    "cost_per_hour": float(result.costs.sum(axis=1).mean()),
                    "annualized_cost": float(result.costs.sum(axis=1).mean()) * panel.bars_per_year,
                }
            )
        results[arm] = {
            "validation_report": str(report_path),
            "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
            "portfolio": report["portfolio"],
            "validation_verdict": report["verdict"],
            "full_sample_sharpe": report["full_sample"]["annualized_sharpe"],
            "oos_sharpe": report["walk_forward"]["oos_sharpe"],
            "oos_max_drawdown_magnitude": abs(report["walk_forward"]["oos_max_drawdown"]),
            "fold_sharpes": report["walk_forward"]["fold_sharpes"],
            "cost_per_hour": float(priced.costs.sum(axis=1).mean()),
            "turnover_units": float(priced.turnover.sum()),
            "blocked_member_days": int(blocked.to_numpy().sum()),
            "member_days": int(daily_members.to_numpy().sum()),
            "common_candidate_member_days": int(common_members.to_numpy().sum()),
            "risk_unmeasured_oos_bars": len(priced.weights.iloc[4000:]) - len(risks[arm]),
            "pool_daily_symmetric_difference": float(
                daily_members.astype(int).diff().abs().sum(axis=1).iloc[1:].mean()
            ),
            "capacity": capacities,
            "current_rule_scenarios": execution_scenarios(panel, raw, priced.weights, membership, profile, rules),
        }
        print("completed", arm, flush=True)
    common_risk = pd.concat(risks, axis=1, sort=True).dropna()
    common_correlation = pd.concat(correlations, axis=1, sort=True).reindex(common_risk.index)
    for arm, result in results.items():
        result["median_effective_bets"] = float(common_risk[arm].median())
        result["median_same_side_correlation"] = float(common_correlation[arm].median())
        result["blocked_member_day_fraction"] = result["blocked_member_days"] / result["member_days"]
        result["blocked_common_denominator_fraction"] = (
            result["blocked_member_days"] / result["common_candidate_member_days"]
        )
    assert len({r["common_candidate_member_days"] for r in results.values()}) == 1
    baseline = results["baseline"]
    for arm in ("pool_gate", "hrp"):
        result = results[arm]
        checks = {
            "existing_validation_gate": result["validation_verdict"] in ("PASS", "WEAK_PASS"),
            "oos_sharpe": result["oos_sharpe"] >= baseline["oos_sharpe"] - 0.10,
            "drawdown": result["oos_max_drawdown_magnitude"] <= baseline["oos_max_drawdown_magnitude"] * 1.10,
            "cost": result["cost_per_hour"] <= baseline["cost_per_hour"] * 1.25,
        }
        checks["specific_objective"] = (
            result["blocked_common_denominator_fraction"] <= baseline["blocked_common_denominator_fraction"] * 0.8
            if arm == "pool_gate"
            else result["median_effective_bets"] >= baseline["median_effective_bets"] * 1.1
        )
        result["research_checks"] = checks
        result["decision"] = "REVIEW" if all(checks.values()) else "REJECT"
    output = {
        "generated_at": datetime.now(UTC).isoformat(),
        "analysis_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "membership_sha256": hashlib.sha256((root / "membership.parquet").read_bytes()).hexdigest(),
        "gated_membership_sha256": hashlib.sha256((root / "membership.gated.parquet").read_bytes()).hexdigest(),
        "gated_record_sha256": hashlib.sha256((root / "membership.gated.json").read_bytes()).hexdigest(),
        "preregistration": ["4caa89fd", "df4642d9"],
        "historical_cutoff_exclusive": "2026-11-17T00:00:00Z",
        "history_reused": True,
        "current_rules_at": snapshot_payload["at"],
        "rules_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "common_oos_risk_bars": len(common_risk),
        "arms": results,
        "limitations": [
            "Historical walk-forward samples were previously observed; forward economic evidence is pending.",
            "Impact coefficients and current exchange rules are assumptions/counterfactuals for historical bars.",
            "Exit scenarios use fixed equity, final replay target holdings and full fills at stressed prices.",
            "Hourly observations and overlapping covariance windows are dependent descriptive samples.",
            "The legacy compact evidence_construction digest omits budget_mode; full portfolio and ledger digests distinguish arms.",
            "The common blocked-member denominator is the frozen baseline PIT member-day count over identical dates.",
        ],
    }
    Path(args.out).write_text(json.dumps(output, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
