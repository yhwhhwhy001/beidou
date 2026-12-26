from datetime import UTC, datetime

from beidou_live.health import schedule_health
from beidou_live.scheduler import ALREADY_REBALANCED_REASON, CYCLE_OVERRUN_REASON

NOW = datetime(2026, 11, 17, 12, 10, tzinfo=UTC)
HOUR = 3_600_000
BAR = int(NOW.replace(minute=0).timestamp() * 1000) - HOUR


def test_fresh_success_cannot_hide_a_missing_scheduled_bar() -> None:
    rows = [{"bar_open_ms": BAR - 2 * HOUR}, {"bar_open_ms": BAR, "at": NOW.isoformat()}]
    result = schedule_health(rows, now=NOW, interval_ms=HOUR, window_hours=3)
    assert result["expected"] == 3 and result["recorded"] == 2
    assert result["missing_bars"] == [BAR - HOUR]


def test_recorded_misses_are_visible_and_successful_restart_duplicates_are_allowed() -> None:
    rows = [
        {"bar_open_ms": BAR - HOUR, "reason": CYCLE_OVERRUN_REASON, "phase": "SKIPPED"},
        {"bar_open_ms": BAR},
        {"bar_open_ms": BAR, "reason": ALREADY_REBALANCED_REASON, "phase": "SKIPPED"},
    ]
    result = schedule_health(rows, now=NOW, interval_ms=HOUR, window_hours=2)
    assert result["missed"] == 1 and result["duplicates"] == 0 and result["missing"] == 0


def test_current_cycle_has_its_execution_window_before_it_is_due() -> None:
    rows = [{"bar_open_ms": BAR - HOUR}]
    result = schedule_health(rows, now=NOW.replace(minute=1), interval_ms=HOUR, window_seconds=90)
    assert result["missing"] == 0


def test_verified_whole_bar_clock_offset_is_accepted() -> None:
    rows = [{"bar_open_ms": BAR, "as_of_ms": BAR + HOUR, "clock": {"whole_bars": 1}}]
    assert schedule_health(rows, now=NOW, interval_ms=HOUR)["bar_mismatches"] == 0
    rows[0]["clock"] = {"whole_bars": 0}
    assert schedule_health(rows, now=NOW, interval_ms=HOUR)["bar_mismatches"] == 1


def test_same_bar_recovery_and_idempotent_receipts_are_distinguished_from_double_orders() -> None:
    order = {"client_order_id": "bd-bar-BTCUSDT", "order_id": "1"}
    rows = [
        {"bar_open_ms": BAR, "phase": "ERROR", "orders": []},
        {"bar_open_ms": BAR, "orders": [order]},
        {"bar_open_ms": BAR, "orders": [order]},
    ]
    result = schedule_health(rows, now=NOW, interval_ms=HOUR)
    assert result["duplicates"] == 2 and result["conflicting_orders"] == 0
    rows.append({"bar_open_ms": BAR, "orders": [{**order, "order_id": "2"}]})
    assert schedule_health(rows, now=NOW, interval_ms=HOUR)["conflicting_orders"] == 1


def test_backoff_misses_are_distinguished_from_other_skips_and_age_out() -> None:
    from beidou_live.scheduler import BACKOFF_REASON

    rows = [
        {"bar_open_ms": BAR - 2 * HOUR, "reason": BACKOFF_REASON},
        {"bar_open_ms": BAR - HOUR, "reason": BACKOFF_REASON},
        {"bar_open_ms": BAR, "reason": CYCLE_OVERRUN_REASON},
    ]
    result = schedule_health(rows, now=NOW, interval_ms=HOUR, window_hours=2)
    assert result["missed"] == 2 and result["backoff_bars"] == [BAR - HOUR]
