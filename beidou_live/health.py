"""M-001: how much of the loop's own job it actually did, from the append-only cycle log.

The plan promised two numbers and neither existed: a cycle success rate with a 95%
floor, and a run of days without intervention.  Both are computed here as pure
functions over ``cycles.jsonl`` rows so the threshold can be enforced wherever the
operator looks, and so the definitions are testable rather than implied.

"Unattended" is not directly observable - nobody records a human decision - so what
is measured is its closest honest proxy: a day is *clean* when every cycle that ran
that day completed and no restart happened.  A restart is either a crash or an
operator acting; either way the run of untouched days ends, which is exactly what the
metric is for.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from beidou_live.scheduler import ALREADY_REBALANCED_REASON, BACKOFF_REASON, NO_WAKE_REASONS, last_closed_bar_open_ms

#: When a run of ERROR cycles stops being the proxy blinking and becomes an incident.  `live status
#: --check` fails on `phase == "ERROR" and consecutive_errors >= 3`, which is the alarm that pages the
#: operator, and §5 L3's streak bar is the same number by construction: a week that contained an
#: incident the hourly check was paging about is not a week that proved unattended operation.  Defined
#: here rather than as a literal in each reader so the two cannot drift apart - if L3 and the hourly
#: check ever disagree about what "stuck" means, one of them has invented a number (KILL-R6).
STUCK_IN_ERROR_STREAK = 3


@dataclass(frozen=True)
class CycleHealth:
    attempts: int
    failures: int
    window_hours: float
    success_rate: float | None  # None when nothing ran in the window
    clean_days: int
    last_failure: str | None

    def restarts_note(self) -> str:
        return "无失败记录" if self.last_failure is None else f"最近一次失败在 {self.last_failure}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "failures": self.failures,
            "window_hours": self.window_hours,
            "success_rate": self.success_rate,
            "clean_days": self.clean_days,
            "last_failure": self.last_failure,
        }


def _stamp(row: Mapping[str, Any]) -> datetime | None:
    bar = row.get("bar_open_ms")
    if isinstance(bar, int | float):
        return datetime.fromtimestamp(float(bar) / 1000, tz=UTC)
    at = row.get("at")
    if at:
        try:
            return datetime.fromisoformat(str(at))
        except ValueError:
            return None
    return None


def _restart_metadata(row: Mapping[str, Any]) -> bool:
    return row.get("phase") == "SKIPPED" and row.get("reason") == ALREADY_REBALANCED_REASON and not row.get("orders")


def cycle_health(
    rows: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    window_hours: float = 24.0,
    restarted_at: str | None = None,
) -> CycleHealth:
    """Success rate over the trailing window, and the run of days with no failure and no restart.

    A failed cycle is a row with ``phase == "ERROR"`` (written since 2026-09-04); a
    guard-skipped cycle counts as a success, because the loop did the right thing.
    Dry runs and records of an idempotent restart are excluded from the attempt count. So are the skip rows
    no process woke to write (`NO_WAKE_REASONS`): the bars a restart charges for the time no process
    ran, and the bars the failure backoff slept through.  Nothing attempted them, and as SKIPPED rows
    each would count as a success.  The bars are M-Q03's to charge; this rate is about the cycles that
    ran.  The backoff half was measured on 2026-09-30's 01:43Z check: 12 attempts, 2 failed, 83.3%.
    Six of the twelve were backoff rows for bars 05:00 and 07:00-11:00; without them, 2 of 6 failed,
    66.7%.
    """
    cutoff = now - timedelta(hours=window_hours)
    attempts = failures = 0
    failure_days: set[str] = set()
    last_failure: str | None = None
    for row in rows:
        if row.get("dry_run") or _restart_metadata(row) or row.get("reason") in NO_WAKE_REASONS:
            continue
        stamp = _stamp(row)
        if stamp is None:
            continue
        failed = str(row.get("phase", "")) == "ERROR"
        if failed:
            failure_days.add(stamp.strftime("%Y-%m-%d"))
            last_failure = stamp.isoformat()
        if stamp >= cutoff:
            attempts += 1
            failures += int(failed)
    rate = None if attempts == 0 else 1.0 - failures / attempts
    return CycleHealth(
        attempts=attempts,
        failures=failures,
        window_hours=window_hours,
        success_rate=rate,
        clean_days=_clean_days(now, failure_days, restarted_at),
        last_failure=last_failure,
    )


def _clean_days(now: datetime, failure_days: set[str], restarted_at: str | None) -> int:
    """Whole UTC days back from today with no failed cycle and no restart."""
    restart_day: str | None = None
    if restarted_at:
        try:
            restart_day = datetime.fromisoformat(restarted_at).astimezone(UTC).strftime("%Y-%m-%d")
        except ValueError:
            restart_day = None
    days = 0
    while True:
        day = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        if day in failure_days or day == restart_day:
            return days
        days += 1
        if days > 3650:  # a decade of clean days means the inputs are wrong, not that the loop is perfect
            return days


def schedule_health(
    rows: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    interval_ms: int,
    window_hours: float = 24.0,
    window_seconds: float = 0.0,
    started_at: str | None = None,
) -> dict[str, Any]:
    """Read each due bar, allowing the current bar its recorded execution window."""
    live = [r for r in rows if not r.get("dry_run") and isinstance(r.get("bar_open_ms"), int)]
    last_due = last_closed_bar_open_ms(int(now.timestamp() * 1000 - window_seconds * 1000), interval_ms)
    first = last_due - max(0, int(window_hours * 3_600_000 / interval_ms) - 1) * interval_ms
    if started_at:
        start = datetime.fromisoformat(started_at)
        first = max(first, last_closed_bar_open_ms(int(start.timestamp() * 1000), interval_ms))
    elif live:
        first = max(first, min(int(r["bar_open_ms"]) for r in live))
    expected = set(range(first, last_due + 1, interval_ms))
    by_bar: dict[int, list[Mapping[str, Any]]] = {}
    for row in live:
        bar = int(row["bar_open_ms"])
        if bar in expected and not _restart_metadata(row):
            by_bar.setdefault(bar, []).append(row)
    missing = sorted(expected - by_bar.keys())
    missed = sum(any(r.get("reason") in NO_WAKE_REASONS for r in group) for group in by_bar.values())
    duplicates = sum(max(0, len(group) - 1) for group in by_bar.values())
    conflicting_orders = 0
    for group in by_bar.values():
        ids: dict[str, set[str]] = {}
        for row in group:
            for order in row.get("orders") or []:
                if order.get("client_order_id") and order.get("order_id"):
                    ids.setdefault(str(order["client_order_id"]), set()).add(str(order["order_id"]))
        conflicting_orders += sum(max(0, len(values) - 1) for values in ids.values())
    mismatched = 0
    for group in by_bar.values():
        for row in group:
            clock = row.get("clock") or {}
            offset = clock.get("whole_bars")
            as_of = row.get("as_of_ms")
            if offset is not None and as_of is not None:
                mismatched += int(int(as_of) != int(row["bar_open_ms"]) + int(offset) * interval_ms)
    successes = [r for r in live if r.get("phase") not in ("ERROR", "SKIPPED") and not r.get("skip") and r.get("at")]
    last_success = max((str(r["at"]) for r in successes), default=None)
    return {
        "expected": len(expected),
        "recorded": len(by_bar),
        "missing": len(missing),
        "missing_bars": missing,
        "missed": missed,
        "backoff_bars": sorted(
            bar for bar, group in by_bar.items() if any(r.get("reason") == BACKOFF_REASON for r in group)
        ),
        "duplicates": duplicates,
        "conflicting_orders": conflicting_orders,
        "bar_mismatches": mismatched,
        "last_success_at": last_success,
    }


def schedule_summary(coverage: Mapping[str, Any], interval_s: int) -> str:
    coverage_line = (
        f"计划周期：应有 {coverage['expected']} 根，记录 {coverage['recorded']} 根，缺失 {coverage['missing']} 根，"
        f"未运行 {coverage['missed']} 根，重复尝试 {coverage['duplicates']} 次，同标识多订单 {coverage['conflicting_orders']} 个，"
        f"行情归属异常 {coverage['bar_mismatches']} 根；"
        f"最后成功 {coverage['last_success_at'] or '暂无'}"
    )
    if coverage["backoff_bars"]:
        latest_close = (coverage["backoff_bars"][-1] / 1000) + interval_s
        coverage_line += (
            f"；其中失败退避跳过 {len(coverage['backoff_bars'])} 根，"
            f"最近收盘 {datetime.fromtimestamp(latest_close, UTC).isoformat()}"
        )
    return coverage_line


__all__ = ["CycleHealth", "cycle_health", "schedule_health", "schedule_summary"]
