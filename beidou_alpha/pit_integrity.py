"""Check the bars of a point-in-time research panel before publishing evidence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from beidou_alpha.panel import BAR_FIELDS, Panel, bar_freq


def _frame_digest(frame: pd.DataFrame, digest: Any, name: str) -> None:
    digest.update(json.dumps([name, list(frame.columns), frame.shape], separators=(",", ":")).encode())
    # Sort/order is part of the input. Canonical numeric bytes avoid differences from floating NaN encodings.
    digest.update(pd.DatetimeIndex(frame.index).to_numpy(dtype="datetime64[ns]").astype("<i8", copy=False).tobytes())
    for column in frame.columns:
        values = frame[column].to_numpy(dtype="<f8", copy=True)
        values[np.isnan(values)] = np.nan
        digest.update(values.tobytes())


def pit_coverage(
    panel: Panel, membership: pd.DataFrame, *, expected_symbols: Sequence[str] | None = None
) -> dict[str, Any]:
    """Name each unexplained member gap and fingerprint the complete, bounded model inputs."""
    grid = pd.date_range(panel.index.min(), panel.index.max(), freq=bar_freq(panel.interval))
    aligned = membership.reindex(grid, method="ffill").fillna(False).astype(bool)
    columns = panel.close.columns
    if expected_symbols is not None:
        columns = columns.union(aligned.columns[aligned.any()].intersection(list(expected_symbols)), sort=False)
    members = aligned.reindex(columns=columns, fill_value=False)
    expected = 0
    gaps: list[dict[str, Any]] = []
    for symbol in members.columns:
        active = members.index[members[symbol]]
        expected += len(active)
        observed = panel.close[symbol].dropna().index if symbol in panel.close else grid[:0]
        missing = active.difference(observed)
        if not len(missing):
            continue
        if not len(observed):
            spans = {"no_history": missing}
        else:
            spans = {
                "before_first": missing[missing < observed.min()],
                "internal": missing[(missing > observed.min()) & (missing < observed.max())],
                "after_last": missing[missing > observed.max()],
            }
        for kind, times in spans.items():
            if len(times):
                gaps.append(
                    {
                        "symbol": symbol,
                        "kind": kind,
                        "bars": len(times),
                        "first": times[0].isoformat(),
                        "last": times[-1].isoformat(),
                    }
                )
    digest = hashlib.sha256()
    _frame_digest(members, digest, "membership")
    for name in (*BAR_FIELDS, "funding"):
        frame = getattr(panel, name)
        if frame is not None:
            _frame_digest(frame, digest, name)
    for kind in ("metrics", "spot"):
        frames: Mapping[str, pd.DataFrame] = getattr(panel, kind) or {}
        for name, frame in sorted(frames.items()):
            _frame_digest(frame, digest, f"{kind}/{name}")
    gaps.sort(key=lambda gap: (gap["symbol"], gap["kind"]))
    return {
        "version": 1,
        "member_bars_expected": expected,
        "gaps": gaps,
        "inputs_sha256": digest.hexdigest(),
        "complete": not gaps,
    }


def apply_terminal_bars(
    panel: Panel, membership: pd.DataFrame, terminals: object
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Mask membership after externally evidenced terminal bars, retaining the original daily roster."""
    if not isinstance(terminals, dict) or not terminals:
        raise ValueError("PIT lifecycle evidence must be a non-empty symbol map")
    members = membership.copy()
    applied = {}
    for symbol, entry in sorted(terminals.items()):
        if symbol not in panel.close or symbol not in members or not isinstance(entry, dict):
            raise ValueError(f"PIT lifecycle symbol or entry unavailable: {symbol}")
        source, digest = entry.get("source"), entry.get("sha256")
        if (
            not isinstance(source, str)
            or not source.startswith("https://")
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError(f"PIT lifecycle source and SHA-256 are required for {symbol}")
        last_open = entry.get("last_bar_open")
        if not isinstance(last_open, str):
            raise ValueError(f"PIT lifecycle terminal bar is required for {symbol}")
        stamp = pd.Timestamp(last_open)
        if stamp.tzinfo is None:
            raise ValueError(f"PIT lifecycle terminal bar must include a timezone for {symbol}")
        observed = panel.close[symbol].last_valid_index()
        if stamp != observed:
            raise ValueError(f"PIT lifecycle terminal bar for {symbol} does not match the stored last bar")
        after = members.index > stamp
        count = int(members.loc[after, symbol].sum())
        members.loc[after, symbol] = False
        applied[symbol] = {
            "last_bar_open": stamp.tz_convert("UTC").isoformat(),
            "source": source,
            "sha256": digest,
            "removed_member_bars": count,
        }
    return members, applied
