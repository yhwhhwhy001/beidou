"""离线复算已记录的 by_vol 决策、候选规则及从旧状态切换的第一步。

    PYTHONPATH=. python -B scratchpad/leverage_policy_replay.py --cycles ../cycles.jsonl --switch-after 2430

只读快照，不填缺失周期。固定原有波动率、目标、订单，假定新设置都被接受。
历史没有完整交易所档位表，故只支持未触发上限或拒绝的记录。结果只验证分档和
保证金预检，不重建信号、订单执行、成交或收益。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

from beidou_live.engine import LiveConfig
from beidou_live.leverage import derive_leverage, plan_leverage, scale_orders_to_margin
from scratchpad.per_symbol_leverage_by_vol_replay import ROOT, _orders, load_config

Row = dict[str, Any]


def _precheck(
    row: Row, prior_targets: dict[str, float], original: dict[str, int], before: dict[str, int],
    after: dict[str, int], buffer: float, stats: Counter[str], *, legacy: bool,
) -> None:
    """Compare recorded orders at the original pre-change snapshot and the simulated margin.

    Use each order's current notional and approximate other positions with prior targets.
    Reserve the net margin increase from this cycle without crediting an expected release.
    Separately stress the whole observed gross at the largest extra margin per unit across
    pre- and post-change tiers. This second check needs no proxy positions or released margin.
    """
    margin = row.get("margin") or {}
    orders = _orders(row)
    if margin.get("scaled") or any("MARGIN_SCALED" in order.note for order in orders):
        raise ValueError("ledger contains scaled orders without original sizes")
    if not orders:
        return
    if not row["margin_fields_reliable"] or "budget" not in margin:
        raise ValueError("cannot reconstruct the available balance")
    available = margin["budget"] / (1 - buffer)
    kept, historic = scale_orders_to_margin(orders, available, row["leverage_tiers"]["set"], {}, buffer=buffer)
    if kept != orders or not math.isclose(margin["needed_margin"], historic["needed_margin"], abs_tol=1e-9):
        raise ValueError("recorded margin precheck could not be reproduced")
    positions = {s: abs(prior_targets.get(s, 0.0)) * row["equity"] for s in before}
    positions.update({o.symbol: abs(o.current_notional) for o in orders})
    shift = sum(positions[s] * (1 / original[s] - 1 / before[s]) for s in before)
    net_change = sum(positions[s] * (1 / after[s] - 1 / before[s]) for s in before)
    adjusted = available if legacy else max(0.0, available + shift - max(0.0, net_change))
    extra = max(1 / min(before[s], after[s]) - 1 / original[s] for s in before)
    stress = available - row["gross_before"] * max(0, extra)
    candidate, result = scale_orders_to_margin(orders, adjusted, after, {}, buffer=buffer)
    stats["order_cycles"] += 1
    stats["orders"] += len(orders)
    stats["reduce_only"] += sum(o.reduce_only for o in orders)
    stats["precheck_changed_cycles"] += candidate != orders
    stats["scaled_cycles"] += result["scaled"]
    stats["stress_shortfall_cycles"] += result["needed_margin"] > max(stress, 0) * (1 - buffer)


def replay(rows: list[Row], config: LiveConfig, *, legacy: bool = False, seed: Row | None = None) -> Row:
    """Start at auto or an actual completed cycle. A migrated state has no daily counter."""
    if not rows:
        raise ValueError("no eligible rows")
    base = derive_leverage(config.guards.max_gross, config.margin_cap, config.max_leverage)
    old = seed["leverage_tiers"] if seed else {}
    standing = old.get("set", {})
    streaks = old.get("pending", {})
    previous = seed["targets"] if seed else {}
    tiered = set(standing)
    stats: Counter[str] = Counter(order_cycles=0, orders=0, reduce_only=0, precheck_changed_cycles=0, scaled_cycles=0, stress_shortfall_cycles=0)
    changes: Counter[str] = Counter()
    margin_peak = 0.0
    initial = 0
    first_split = None
    for index, row in enumerate(rows):
        logged = row["leverage_tiers"]
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None or logged["clamped"] or logged["refused"]:
            raise ValueError("missing timezone or unsupported venue cap/refusal")
        day = at.astimezone(UTC).date().isoformat()
        managed = sorted(set(row["universe"]) | set(row["leaving"]))
        if set(logged["set"]) != set(managed) or not managed or not row["equity"] > 0:
            raise ValueError("inconsistent managed universe or equity")
        before = {s: standing.get(s, base) for s in managed}
        original = {s: old.get("set", {}).get(s, base) for s in managed}
        plan = plan_leverage(
            managed=managed,
            sigma=row["asset_vol"],
            standing=before,
            tiered=tiered,
            streaks=streaks,
            target_notional={s: row["targets"].get(s, 0.0) * row["equity"] for s in managed},
            position_notional={},  # no historical bracket table
            auto=dict.fromkeys(managed, base),
            tables={},
            base=base,
            sigma_ref=config.leverage_sigma_ref,
            tiers=config.leverage_tiers,
            cycles=168 if legacy else config.leverage_hysteresis,
            change_budget=None if legacy else max(0, config.leverage_daily_changes - changes[day]),
        )
        after = plan.wanted
        if legacy and (
            plan.ideal != logged["ideal"] or after != logged["set"] or plan.streaks != logged["pending"]
            or plan.raised != logged["raised"] or any(
                not math.isclose(plan.margin[k] / row["equity"], logged["margin"][k], abs_tol=1e-12)
                for k in ("auto", "tiered")
            )
        ):
            raise ValueError(f"baseline diverged at {row['at']}")
        delta = sum(after[s] != before[s] for s in managed)
        stats["forced_changes"] += sum(after[s] != before[s] for s in plan.raised)
        changes[day] += delta
        if index == 0:
            initial = delta
        uniform = len(set(after.values())) == 1
        if not uniform and first_split is None:
            first_split = index + 1
        stats["same_tier"] += uniform
        stats["all_five"] += uniform and next(iter(after.values())) == 5
        stats["same_despite_distinct_ideals"] += uniform and len(set(plan.ideal.values())) > 1
        stats["ideal_observations"] += len(plan.ideal)
        stats["off_ideal"] += sum(after[s] != v for s, v in plan.ideal.items())
        stats["margin_over_auto"] += plan.margin["tiered"] > plan.margin["auto"] * (1 + 1e-12)
        margin_peak = max(margin_peak, plan.margin["tiered"] / row["equity"])
        _precheck(row, previous, original, before, after, config.margin_buffer, stats, legacy=legacy)
        tiered = set(managed) & (set(plan.ideal) | tiered)
        standing, streaks, old, previous = after, plan.streaks, logged, row["targets"]

    excluding_initial = changes.copy()
    if not seed:
        excluding_initial[next(iter(changes))] -= initial
    return {
        "cycles": len(rows),
        **stats,
        "same_tier_share": stats["same_tier"] / len(rows),
        "all_five_share": stats["all_five"] / len(rows),
        "off_ideal_share": stats["off_ideal"] / stats["ideal_observations"] if stats["ideal_observations"] else None,
        "first_nonuniform_cycle": first_split,
        "peak_target_margin_over_equity": margin_peak,
        "changes_including_initial": changes.total(),
        "peak_changes_per_day": max(changes.values()),
        "peak_excluding_initial": max(excluding_initial.values()),
        "days_over_five_excluding_initial": sum(count > 5 for count in excluding_initial.values()),
        "days_over_five": sum(count > 5 for count in changes.values()),
        "changes_by_utc_day": dict(changes),
        "last_tier_counts": dict(Counter(standing.values())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", required=True, type=Path)
    parser.add_argument("--switch-after", type=int, help="last completed JSONL line before migration (1-based)")
    args = parser.parse_args()
    config = load_config(ROOT / "config" / "live.demo.yaml")
    if config.leverage_daily_changes <= 0:
        parser.error("Demo must enable the candidate daily budget")
    raw = args.cycles.read_bytes()
    valid = {
        i: r for i, line in enumerate(raw.splitlines(), 1)
        if (r := json.loads(line)).get("leverage_tiers") and not r.get("dry_run") and not r.get("skip")
        and r.get("phase") in (None, "OK")
    }
    rows = list(valid.values())
    if not rows:
        parser.error("no eligible by_vol records")
    intervals = [b["bar_open_ms"] - a["bar_open_ms"] for a, b in pairwise(rows)]
    if any(gap <= 0 for gap in intervals):
        parser.error("eligible records are duplicated or out of order")
    report: Row = {
        "limits": [
            "Pre-change cash is adjusted for prior tiers. Only increases in net margin are charged on the current step.",
            "Fixed targets and recorded orders. No historical brackets or simulated exchange rejections.",
            "Non-order positions use previous target weights. Stress uses the entire gross at the worst margin delta.",
            "The last input is repeated for a one-step diagnostic only. Migration starts without a daily counter.",
        ],
        "candidate_hysteresis": config.leverage_hysteresis,
        "candidate_daily_changes": config.leverage_daily_changes,
        "gaps_between_hourly_decisions": sum(gap > 3_600_000 for gap in intervals),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "from": rows[0]["at"],
        "through": rows[-1]["at"],
        "observed_constructions": len({r["construction"] for r in rows}),
        "legacy": replay(rows, config, legacy=True),
        "candidate": replay(rows, config),
        "last_input_repeated_once": replay(rows[-1:], config, seed=rows[-1]),
    }
    if args.switch_after is not None:
        if args.switch_after not in valid or args.switch_after >= max(valid):
            parser.error("--switch-after needs an eligible row with later observations")
        seed = valid[args.switch_after]
        report["switch_after"] = seed["at"]
        report["switch_from_tier_counts"] = dict(Counter(seed["leverage_tiers"]["set"].values()))
        report["migration"] = replay([r for i, r in valid.items() if i > args.switch_after], config, seed=seed)
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
