"""Check the bars of a point-in-time research panel before publishing evidence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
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


def pit_coverage(panel: Panel, membership: pd.DataFrame) -> dict[str, Any]:
    """Name each unexplained member gap and fingerprint the complete, bounded model inputs."""
    grid = pd.date_range(panel.index.min(), panel.index.max(), freq=bar_freq(panel.interval))
    members = membership.reindex(columns=panel.close.columns).reindex(grid, method="ffill").fillna(False).astype(bool)
    expected = 0
    gaps: list[dict[str, Any]] = []
    for symbol in members.columns:
        active = members.index[members[symbol]]
        expected += len(active)
        observed = panel.close[symbol].dropna().index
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
