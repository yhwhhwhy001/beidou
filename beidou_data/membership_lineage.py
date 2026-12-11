"""Content identity and atomic publication for the daily research membership table."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pandas as pd

from beidou_data.store import _fsync

LEGACY_MEMBERSHIP_FILE = "membership-legacy.parquet"


def membership_content(table: pd.DataFrame) -> str:
    """Identify dated member sets, independent of Parquet encoding and unused columns."""
    dates = pd.DatetimeIndex(pd.to_datetime(table.index, utc=True))
    rows = [
        (date.isoformat(), sorted(str(symbol) for symbol in row.index[row]))
        for date, (_, row) in zip(dates, table.astype(bool).iterrows(), strict=True)
    ]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def membership_dates(table: pd.DataFrame) -> pd.DatetimeIndex:
    dates = pd.DatetimeIndex(pd.to_datetime(table.index, utc=True))
    if (
        dates.empty
        or dates.hasnans
        or not dates.equals(dates.normalize())
        or not dates.is_unique
        or not dates.is_monotonic_increasing
    ):
        raise ValueError("membership must have unique, increasing UTC dates at midnight")
    return dates


@contextmanager
def membership_writer(root: Path) -> Iterator[None]:
    """Serialize full rebuilds and daily appends without delaying readers."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".membership.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def publish_membership(candidate: Path, table: Path, snapshot: Path | None, legacy: Path) -> None:
    """Install the compatibility snapshot before the candidate, under the writer lock."""
    if snapshot is not None:
        _fsync(snapshot)
        os.replace(snapshot, legacy)
        _fsync(table.parent)
    os.replace(candidate, table)
    _fsync(table.parent)
