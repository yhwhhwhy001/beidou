"""What one live cycle feeds the model: closed bars, the latest funding rates and, when the model reads it,
funding history over the same window.

Shared by the engine and by ``beidou live verify`` so the offline reproduction of a cycle (M-011) builds its
inputs through exactly the same code as the cycle itself.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from beidou_alpha.panel import interval_seconds
from beidou_live.bar_sanity import check_bars
from beidou_live.ports import MarketData, SignalModel


def required_history(model: SignalModel, floor: int) -> int:
    """Closed bars a cycle must request: the listing-age filter plus the model's warmup under its real params."""
    needed = int(getattr(model, "min_history_bars", 0)) + int(getattr(model, "warmup_bars", 0))
    return max(int(floor), needed)


def first_open_ms(frame: pd.DataFrame) -> int | None:
    """Open time of the first bar in a closed-bar frame (``open_time`` column or a UTC DatetimeIndex)."""
    if len(frame) == 0:
        return None
    if "open_time" in frame.columns:
        return int(frame["open_time"].iloc[0])
    if isinstance(frame.index, pd.DatetimeIndex):
        stamp = pd.Timestamp(frame.index[0])
        stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp
        return int(stamp.timestamp() * 1000)
    return None


@dataclass
class ModelInputs:
    bars: dict[str, pd.DataFrame]
    funding: dict[str, float]
    funding_history: dict[str, pd.Series] | None = None
    dropped: list[str] = field(default_factory=list)  # symbols whose frame was missing or too short
    # G6: `bar_sanity.check_bars` over `bars`.  A reading for the cycle row and the daily report; the
    # model is never handed it, so no weight can depend on it.  Not in `to_dict`: `inputs` keeps its shape.
    sanity: dict[str, Any] = field(default_factory=dict)

    def settled_symbols(self) -> int:
        """Symbols carrying at least one settlement this cycle.  A zero column and no column are one input."""
        if self.funding_history is None:
            return 0
        return sum(1 for series in self.funding_history.values() if float(series.abs().sum()) > 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbols": len(self.bars),
            "bars": min((len(frame) for frame in self.bars.values()), default=0),
            "funding_history": self.funding_history is not None,
            # The live twin of `Panel.settled_symbols`, and the question the flag above cannot answer.
            # `funding_history is not None` says a frame was FETCHED - it stayed true for 37 cycles
            # while the crowding modifier was inert (D-042) - and a symbol with no archive comes back
            # as a column of zeros, which the modifier cannot tell from calm funding.  Research has
            # recorded `symbols_settled` in every report since `_funding_facts`; the loop recorded a
            # boolean, so the two halves of one comparison were not comparable.
            "symbols_settled": self.settled_symbols(),
            "dropped": list(self.dropped),
        }


def _bar_times(frame: pd.DataFrame) -> np.ndarray:
    if "open_time" in frame:
        return frame["open_time"].to_numpy(dtype="int64")
    if isinstance(frame.index, pd.DatetimeIndex):
        return frame.index.to_numpy(dtype="datetime64[ms]").astype("int64")
    return np.array([], dtype="int64")


def valid_closed_bars(bars: Mapping[str, pd.DataFrame], interval: str) -> dict[str, pd.DataFrame]:
    step = interval_seconds(interval) * 1000
    times = {symbol: _bar_times(frame) for symbol, frame in bars.items() if frame is not None and len(frame) >= 2}
    latest = max((int(t[-1]) for t in times.values() if len(t)), default=None)
    return {
        symbol: bars[symbol]
        for symbol, t in times.items()
        if len(t)
        and t[-1] == latest
        and np.all(np.diff(t) == step)
        and {"open", "close"} <= set(bars[symbol])
        and np.isfinite(bars[symbol][["open", "close"]].to_numpy(dtype=float)).all()
        and (bars[symbol][["open", "close"]] > 0).all().all()
    }


async def model_inputs(
    market: MarketData, model: SignalModel, symbols: Sequence[str], interval: str, history_bars: int
) -> ModelInputs:
    """Fetch the cycle's inputs.  Funding history is fetched only when the model consumes it (KILL-027)."""
    bars = await market.closed_bars(symbols, interval, history_bars)
    usable = valid_closed_bars(bars, interval)
    dropped = [symbol for symbol in symbols if symbol not in usable]
    if not usable:
        raise RuntimeError("no closed bars returned for the universe")
    funding = await market.funding_rates(symbols)
    history: dict[str, pd.Series] | None = None
    if bool(getattr(model, "needs_funding", False)):
        starts = [start for start in (first_open_ms(frame) for frame in usable.values()) if start is not None]
        history = await market.funding_history(list(usable), min(starts) if starts else 0)
        for symbol in tuple(usable):
            series = history.get(symbol)
            if (
                series is None
                or series.empty
                or not np.isfinite(series.to_numpy(dtype=float)).all()
                or (_bar_times(usable[symbol])[-1] - int(series.index[-1].timestamp() * 1000) >= 8 * 3_600_000)
            ):
                del usable[symbol]
                dropped.append(symbol)
        if not usable:
            raise RuntimeError("no contract has usable bars and recent settled funding")
        history = {symbol: history[symbol] for symbol in usable}
    sanity = check_bars(usable, interval)  # alert only, never raises (see its module docstring)
    return ModelInputs(bars=usable, funding=dict(funding), funding_history=history, dropped=dropped, sanity=sanity)


def latest_closes(bars: Mapping[str, pd.DataFrame]) -> dict[str, float]:
    return {symbol: float(frame["close"].iloc[-1]) for symbol, frame in bars.items()}
