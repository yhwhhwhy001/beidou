"""The loop's own metrics recording: one truth for research and live (DL-Q6 / KILL-Q11).

KILL-Q11's finding is that research and live read *different sources* - the T+1 daily archive and the
30-day REST window - so a metrics signal validated on one and traded on the other has never been
tested on what it will actually see.  The archive/REST stamp offset showed how quietly that goes
wrong: the same numbers under two conventions, and a five-minute look-ahead in every bucket.

The answer is not a second copy of the data, it is a recording of *what the loop could read*.  The
loop polls the REST window each cycle and appends the buckets to its own store; that store is the
common truth, and the archive becomes something to CHECK it against rather than something to trade on.

**No separate five-minute daemon**, and the reasoning matters more than the code.  The granularity
that matters belongs to the BUCKET (5m), not to the poll: the REST window is 30 days deep, so one
poll an hour retrieves all twelve buckets of the past hour with nothing missed.  Polling at the bar
close also does something a 5m daemon cannot - it records exactly the buckets that had CLOSED when the
loop made its decision, which is precisely the set `align_to_bars` selects.  A daemon would be a
second process, a second failure mode and a second thing to restart, in exchange for a superset of the
same rows recorded at instants no decision was made at.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import pandas as pd

from beidou_data.metrics import REST_SOURCES, parse_rest_rows, period_ms, rest_stamp_offset_ms
from beidou_data.store import MetricsStore

#: Kept so anything naming the open-interest page by hand still resolves; the poll uses `REST_SOURCES`.
METRICS_PATH = REST_SOURCES[0][0]


class _Getter(Protocol):
    async def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any: ...


async def snapshot_metrics(
    client: _Getter,
    store: MetricsStore,
    symbols: Sequence[str],
    *,
    period: str = "5m",
    limit: int = 12,
    concurrency: int = 6,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist each completed symbol while other symbols are still fetching."""
    step = period_ms(period)
    result: dict[str, Any] = {} if progress is None else progress
    stored: dict[str, int] = result.setdefault("stored", {})
    missing: dict[str, list[str]] = {}
    errors: dict[str, list[str]] = {}
    spans: dict[str, list[int]] = {}
    gate = asyncio.Semaphore(concurrency)

    async def one(symbol: str) -> None:
        frame: pd.DataFrame | None = None
        absent: list[str] = []
        newest: dict[str, int] = {}
        for path, mapping in REST_SOURCES:
            name = path.rsplit("/", 1)[-1]
            try:
                async with gate:
                    rows = await client.get(path, {"symbol": symbol, "period": period, "limit": int(limit)})
                page = parse_rest_rows(
                    rows or [], step, mapping, symbol=symbol, stamp_offset_ms=rest_stamp_offset_ms(path, step)
                )
            except Exception as exc:
                absent.append(name)
                errors.setdefault(symbol, []).append(f"{name}: {type(exc).__name__}")
                continue
            if page.empty:
                absent.append(name)
                continue
            newest[name] = int(page["open_time"].max())
            frame = page if frame is None else _merge(frame, page, mapping.values())
        if absent:
            result["missing"] = missing
            missing[symbol] = absent
        if frame is not None:
            try:
                stored[symbol] = store.append(symbol, frame)
            except Exception as exc:
                errors.setdefault(symbol, []).append(f"store: {type(exc).__name__}")
                return
            result["newest_open_ms"] = spans
            for name, opened in newest.items():
                low, high = spans.get(name, [opened, opened])
                spans[name] = [min(low, opened), max(high, opened)]

    try:
        await asyncio.gather(*(one(symbol) for symbol in dict.fromkeys(symbols)))
    finally:
        if errors:
            result["errors"] = errors
            result["error"] = next(iter(errors.values()))[0].split(": ", 1)[1] + ": metrics poll incomplete"
    return result


def _merge(frame: pd.DataFrame, page: pd.DataFrame, columns: Any) -> pd.DataFrame:
    """Fold one endpoint's columns onto the bucket rows already collected for this symbol.

    Aligned on ``open_time``, which every page carries after `parse_rest_rows` converts the stamp -
    so an endpoint whose window is one bucket short contributes what it has and leaves the rest NaN,
    rather than shifting its values onto the wrong buckets.
    """
    indexed = page.set_index("open_time")
    out = frame.set_index("open_time")
    for column in columns:
        if column in indexed:
            out[column] = indexed[column].reindex(out.index)
    return out.reset_index()


#: Columns compared RELATIVELY, because REST publishes them to fewer digits than the archive keeps: four
#: decimals (1.3031) against six (1.302937).  Measured 2026-09-27 on 174k same-bucket pairs across the 17
#: symbols of the universe: median 1.1e-4 for the two account ratios and 1.2e-5 for the position ratio,
#: at most 3.9e-4.  1e-3 is the operator's ruling that day.  Open interest stays absolute at `tolerance`,
#: where 0 of 80,504 pairs differed.  The taker ratio is left out: aligned, 5.8% of its pairs exceed 1e-3.
RELATIVE_TOLERANCE: dict[str, float] = {
    "count_toptrader_long_short_ratio": 1e-3,
    "sum_toptrader_long_short_ratio": 1e-3,
    "count_long_short_ratio": 1e-3,
}


def metrics_parity(
    snapshot: pd.DataFrame,
    archive: pd.DataFrame,
    *,
    tolerance: float = 1e-6,
    columns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """M-011: do the two sources agree on the buckets they share?

    The rate is ``None`` rather than 1.0 when nothing overlaps.  Zero disagreements out of zero
    comparisons is not agreement - reporting it as perfect is how a dead snapshot stream would look
    healthiest exactly while it stopped recording.

    ``through`` is the newest bucket the two share, because an agreement is only as recent as that.
    A dead ARCHIVE looks the same from here: from 2026-09-09 every call compared the buckets of
    2026-09-07, the last day anything had ingested, and answered rate 0.0.

    ``columns`` names the columns a caller vouches for. Every named column needs at least one
    paired value, and freshness is limited by the oldest of their newest comparisons.
    Without an explicit list, compare the shared columns that have paired values.
    """
    no_evidence = {"overlapping": 0, "differing": 0, "rate": None, "through": None}
    if snapshot.empty or archive.empty:
        return no_evidence
    shared = [c for c in snapshot.columns if c in archive.columns and c not in ("open_time", "symbol")]
    compared = shared if columns is None else list(columns)
    if not compared or any(c not in shared for c in compared):
        return no_evidence
    merged = snapshot.merge(archive, on="open_time", suffixes=("_snap", "_arch"))
    measurable = pd.Series(False, index=merged.index)
    differing = pd.Series(False, index=merged.index)
    newest_by_column: list[int] = []
    for column in compared:
        left, right = merged[f"{column}_snap"], merged[f"{column}_arch"]
        paired = left.notna() & right.notna()
        if not paired.any():
            if columns is not None:
                return no_evidence
            continue
        newest_by_column.append(int(merged.loc[paired, "open_time"].max()))
        measurable |= paired
        allowed = RELATIVE_TOLERANCE[column] * right.abs() if column in RELATIVE_TOLERANCE else tolerance
        differing |= ~((left - right).abs() <= allowed) & paired
    overlapping = int(measurable.sum())
    if not overlapping:
        return no_evidence
    count = int(differing.sum())
    return {
        "overlapping": overlapping,
        "differing": count,
        "rate": count / overlapping,
        "through": max(newest_by_column) if columns is None else min(newest_by_column),
    }


def live_coverage_bars(store: MetricsStore, symbols: Sequence[str], *, interval_ms: int, period: str = "5m") -> int:
    """How many whole BARS the live snapshot can answer for, across the whole universe.

    Counted in bars because that is the unit a strategy's warmup is in, and taken as the THINNEST
    symbol because a book trades a universe: coverage the whole universe does not have is not
    coverage, it is coverage of a different book.

    Counted from the number of buckets actually held, not from first-to-last span.  A span treats a
    gap - the loop was down for a day - as covered, and for a GATE that is the wrong direction to be
    wrong in: it would admit a strategy onto data with holes.  Counting buckets under-reports across a
    gap instead, which delays a promotion rather than allowing a bad one.
    """
    if not symbols:
        return 0
    step = period_ms(period)
    counts: list[int] = []
    for symbol in symbols:
        frame = store.load(symbol)
        if frame.empty:
            return 0
        counts.append(len(frame))
    return int(min(counts) * step // int(interval_ms))
