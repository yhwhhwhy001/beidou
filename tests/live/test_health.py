"""M-001: cycle success rate and the run of untouched days, from the append-only cycle log."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from beidou_live.health import cycle_health, schedule_health
from beidou_live.scheduler import ALREADY_REBALANCED_REASON, BACKOFF_REASON, MISSED_REBALANCE_REASON

NOW = datetime(2026, 9, 4, 12, 0, tzinfo=UTC)


def _row(hours_ago: float, *, phase: str | None = None, dry_run: bool = False) -> dict:
    stamp = NOW - timedelta(hours=hours_ago)
    row: dict = {"bar_open_ms": int(stamp.timestamp() * 1000), "orders": []}
    if phase is not None:
        row["phase"] = phase
    if dry_run:
        row["dry_run"] = True
    return row


def test_success_rate_counts_failures_and_ignores_rehearsals() -> None:
    rows = [_row(h) for h in range(1, 20)] + [_row(3, phase="ERROR"), _row(2, dry_run=True)]
    health = cycle_health(rows, now=NOW)
    assert health.attempts == 20, "the dry run is a rehearsal, not the loop doing its job"
    assert health.failures == 1 and health.success_rate == 0.95
    assert health.last_failure is not None

    # a guard skip is the loop behaving correctly, so it counts as a success
    skipped = cycle_health([_row(1), {**_row(2), "skip": True, "guard_reasons": ["STALE_MARKET_DATA"]}], now=NOW)
    assert skipped.success_rate == 1.0 and skipped.failures == 0


def test_window_excludes_older_cycles_but_the_streak_still_sees_them() -> None:
    yesterday = _row(30, phase="ERROR")  # 2026-09-03 06:00, outside the 24h rate window
    rows = [yesterday, *[_row(h) for h in range(1, 5)]]
    health = cycle_health(rows, now=NOW, window_hours=24.0)
    assert health.attempts == 4 and health.failures == 0 and health.success_rate == 1.0
    assert health.clean_days == 1, "only today is clean; yesterday's failure ends the streak there"
    assert cycle_health(rows, now=NOW, window_hours=48.0).attempts == 5

    older = cycle_health([_row(40, phase="ERROR"), _row(1)], now=NOW)
    assert older.clean_days == 2, "a failure two days back leaves today and yesterday clean"


def test_no_cycles_in_window_is_not_a_failure() -> None:
    health = cycle_health([_row(100)], now=NOW)
    assert health.attempts == 0 and health.success_rate is None


def test_a_restart_ends_the_run_of_untouched_days() -> None:
    rows = [_row(h) for h in (1, 25, 49, 73)]
    assert cycle_health(rows, now=NOW).clean_days > 3, "no failures and no restart means the streak keeps running"
    interrupted = cycle_health(rows, now=NOW, restarted_at="2026-09-03T08:00:00+00:00")
    assert interrupted.clean_days == 1, "the day of a restart is not an untouched day"
    assert cycle_health(rows, now=NOW, restarted_at="2026-09-04T01:00:00+00:00").clean_days == 0
    assert cycle_health(rows, now=NOW, restarted_at="not a timestamp").clean_days > 3


def test_failures_are_dated_by_the_bar_not_by_the_write() -> None:
    """The clock can be an hour behind, so the bar the cycle was for is the honest date."""
    stamp = NOW - timedelta(days=1)
    row = {"bar_open_ms": int(stamp.timestamp() * 1000), "at": NOW.isoformat(), "phase": "ERROR"}
    assert cycle_health([row], now=NOW).clean_days == 0 or cycle_health([row], now=NOW).clean_days == 1
    health = cycle_health([row], now=NOW)
    assert health.last_failure is not None and health.last_failure.startswith("2026-09-03")


def test_bars_the_backoff_slept_through_are_not_attempts() -> None:
    """2026-09-30's 01:43Z check read 83.3%: 12 rows, 2 failed, and 6 of the 12 were backoff rows.

    No cycle ran for those bars, yet as SKIPPED rows each counted as a success, so the longer the
    backoff slept, the better the rate read.  They are M-Q03's misses (`restart_cost` charges them);
    this rate is about the cycles that ran.  The shape below is that window, bar for bar.
    """
    backoff = {"phase": "SKIPPED", "reason": BACKOFF_REASON}
    rows = [
        _row(23),
        _row(22),
        _row(21, phase="ERROR"),
        {**_row(20), **backoff},
        _row(19, phase="ERROR"),
        *[{**_row(h), **backoff} for h in (18, 17, 16, 15, 14)],
        _row(12),
        # A restart row stays an attempt: that process woke, reconciled, and decided not to trade late.
        {**_row(1), "phase": "SKIPPED", "reason": MISSED_REBALANCE_REASON},
    ]
    health = cycle_health(rows, now=NOW)
    assert (health.attempts, health.failures) == (6, 2)
    assert health.success_rate is not None and round(health.success_rate, 4) == 0.6667


def test_idempotent_restart_metadata_cannot_raise_the_attempt_success_rate() -> None:
    rows = [_row(h) for h in range(1, 22)] + [_row(22, phase="ERROR"), _row(23, phase="ERROR")]
    metadata = {**_row(1, phase="SKIPPED"), "reason": ALREADY_REBALANCED_REASON}
    health = cycle_health([*rows, *[metadata] * 17], now=NOW)
    assert (health.attempts, health.failures, health.success_rate) == (23, 2, 1 - 2 / 23)


def test_error_with_restart_reason_still_counts_as_a_scheduled_attempt() -> None:
    error = {**_row(1, phase="ERROR"), "reason": ALREADY_REBALANCED_REASON}
    assert cycle_health([error], now=NOW).failures == 1
    schedule = schedule_health([error], now=NOW, interval_ms=3600000, window_hours=1)
    assert (schedule["expected"], schedule["recorded"], schedule["missing"]) == (1, 1, 0)
