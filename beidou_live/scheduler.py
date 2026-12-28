"""Bar clock: align cycles to interval boundaries (UTC) with a small grace period after the close."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class SystemClock:
    def now_ms(self) -> int:
        return int(time.time() * 1000)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


def bar_open_ms(now_ms: int, interval_ms: int) -> int:
    return (now_ms // interval_ms) * interval_ms


def last_closed_bar_open_ms(now_ms: int, interval_ms: int) -> int:
    """Open time of the most recent bar whose close is already in the past."""
    return bar_open_ms(now_ms, interval_ms) - interval_ms


def next_close_ms(now_ms: int, interval_ms: int) -> int:
    return bar_open_ms(now_ms, interval_ms) + interval_ms


async def wait_for_bar_close(
    clock: object,
    interval_ms: int,
    grace_seconds: float = 5.0,
    *,
    check: Callable[[], Awaitable[None]] | None = None,
    stopping: Callable[[], bool] | None = None,
) -> int:
    """Sleep until the current bar closes (+grace).  Returns that bar's open time (the bar that just closed)."""
    now = clock.now_ms()  # type: ignore[attr-defined]
    target = next_close_ms(now, interval_ms) + int(grace_seconds * 1000)
    while True:
        now = clock.now_ms()  # type: ignore[attr-defined]
        remaining = (target - now) / 1000.0
        if remaining <= 0:
            break
        await clock.sleep(min(remaining, 60.0))  # type: ignore[attr-defined]
        if stopping is not None and stopping():
            break
        if check is not None:
            await check()
    return target - int(grace_seconds * 1000) - interval_ms


# --- DL-L4: a restart always reconciles, and only rebalances if it is still on time -------------


def rebalance_window_seconds(*, grace_seconds: float, throttle_interval: float, startup_seconds: float) -> float:
    """How late a restart may be and still act on the bar it missed.

    Derived, not chosen.  The 09-05 draft picked 120s and KILL-R6 showed what a picked number does:
    a 143-second catch-up would have become a 57-minute stale book.  The parts are the grace period
    the scheduler already waits after the close, launchd's ThrottleInterval (how long a relaunch can
    sit in the queue), and how long this process actually took to start - measured, not assumed.
    """
    return max(0.0, float(grace_seconds)) + max(0.0, float(throttle_interval)) + max(0.0, float(startup_seconds))


def within_rebalance_window(*, seconds_since_close: float, window_seconds: float) -> bool:
    """Inclusive at the boundary.  A negative age is host/venue clock skew (D-030), not earliness."""
    return float(seconds_since_close) <= float(window_seconds)


def late_seconds(bar_open_ms: int, interval_ms: int, *, at_ms: int) -> float:
    """How long after its bar closed something happened.  Never negative: earliness is not lateness."""
    close_ms = int(bar_open_ms) + int(interval_ms)
    return round(max(0.0, (int(at_ms) - close_ms) / 1000.0), 3)


#: What a restart that woke outside the rebalance window actually did.  Two reasons, not one, because
#: the two are different events with the same symptom: on 2026-09-10 a proxy 503 killed `exchangeInfo`
#: at startup and the loop woke 3135s after a close whose rebalance never happened, while ninety minutes
#: later an operator restart woke 125s after a close that had already been rebalanced with 18 fills.
#: M-Q03 counted both, so its `查重启原因` fired on a restart with no reason to look into.
MISSED_REBALANCE_REASON = "restart outside the rebalance window"
ALREADY_REBALANCED_REASON = "restart outside the rebalance window; this bar was already rebalanced"

#: The third way a bar goes untraded, and the one that was invisible until 2026-09-13.  A failed cycle
#: backs off 60s doubling to a 3600s cap (`LiveEngine.backoff_seconds`), so from the seventh
#: consecutive failure each sleep is a whole 1h bar and the running total by then is about 7,380s -
#: two bars.  Those bars get no ERROR row (the error belongs to the bar before), no SKIPPED row, and
#: did not reach `missed_rebalances`, while `config/live.demo.yaml` sets `max_missed_rebalances: 0`
#: (M-Q03).  A threshold of zero that one whole path cannot move is not a threshold.
#: It sits beside the two above because `restart_cost` charges every SKIPPED row that is not
#: ALREADY_REBALANCED_REASON, so naming it here is all the wiring a miss needs.
BACKOFF_REASON = "failure backoff slept through this bar's close"

#: The fourth, and the one the other three all assumed away: no process at all.  A restart charged the
#: ONE bar it woke on and nothing before it, and the backoff only runs inside a live process, so the
#: bars between the last one in the record and the restart left no row.  Measured 2026-09-30: the host
#: slept and shut down after the 09-29 13:00 bar, came back at 01:36Z, and the restart row said
#: `missed_rebalances: 1` for a gap of eleven bars.  Its own name rather than MISSED_REBALANCE_REASON
#: because `restart_cost` counts every non-backoff skip as a restart - one outage is one restart, not ten.
DOWNTIME_REASON = "no process was running at this bar's close"

#: The skip rows no process woke to write for their own bar: the backoff's, from a process asleep through
#: the close, and the downtime's, from the next process.  Both are misses and M-Q03 charges them; neither
#: is a restart (`restart_cost`) nor an attempted cycle (M-001, `cycle_health`).  One set for both readers,
#: because they ask the same question of the same rows.
CYCLE_OVERRUN_REASON = "previous cycle crossed this bar's close"
NO_WAKE_REASONS = frozenset({BACKOFF_REASON, DOWNTIME_REASON, CYCLE_OVERRUN_REASON})

#: How far back a restart charges.  A week: past that the days are out of every window M-Q03 and the
#: daily report read, and a state directory that old is a different question from a missed bar.
DOWNTIME_MAX_BARS = 168


def restart_reason(*, bar_open_ms: int, last_traded_bar_ms: int | None) -> str:
    """Which of the two a late restart is, decided by the record rather than by the clock.

    Equality only.  `None` is a loop with no history - a first start, or a state file that lost its
    bar - and a later bar in state means the two disagree about which bar this is; neither is evidence
    that THIS bar was traded, and absent knowledge does not excuse a miss.
    """
    if last_traded_bar_ms is not None and int(last_traded_bar_ms) == int(bar_open_ms):
        return ALREADY_REBALANCED_REASON
    return MISSED_REBALANCE_REASON
