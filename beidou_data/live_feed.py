"""Live closed-bar feed from mainnet public endpoints (implements ``beidou_live.ports.MarketData``)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

import httpx
import pandas as pd

from beidou_data.binance_public import (
    DEFAULT_BASE_URL,
    MAX_FUNDING_LIMIT,
    AsyncPublicClient,
    drop_unclosed,
    klines_to_frame,
)
from beidou_shared.async_reads import gather_reads

logger = logging.getLogger(__name__)


def funding_series(frame: pd.DataFrame) -> pd.Series:
    """Settled rates indexed by UTC settlement time (the shape ``Panel.from_frames`` aligns onto bar opens)."""
    if frame.empty:
        return pd.Series(dtype=float)
    times = pd.to_datetime(frame["funding_time"].astype("int64"), unit="ms", utc=True)
    series = pd.Series(frame["funding_rate"].astype(float).to_numpy(), index=pd.DatetimeIndex(times))
    return series.groupby(level=0).sum()


class PublicMarketData:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        concurrency: int = 4,
        client: AsyncPublicClient | None = None,
        trust_env: bool = True,
        replay_close_ms: int | None = None,
    ) -> None:
        self._client = client or AsyncPublicClient(base_url, trust_env=trust_env)
        self._semaphore = asyncio.Semaphore(concurrency)
        self._replay_close_ms = replay_close_ms

    @property
    def base_url(self) -> str:
        return self._client.base_url

    @property
    def client(self) -> AsyncPublicClient:
        return self._client

    async def aclose(self) -> None:
        await self._client.aclose()

    async def server_time_ms(self) -> int:
        return await self._client.server_time_ms()

    async def _one(self, symbol: str, interval: str, limit: int, now_ms: int) -> tuple[str, pd.DataFrame]:
        async with self._semaphore:
            try:
                if self._replay_close_ms is None:
                    frame = await self._client.klines(symbol, interval, limit + 1)
                else:
                    frame = await self._client.klines(symbol, interval, limit + 1, end_ms=now_ms - 1)
            except httpx.HTTPStatusError as exc:
                # A 400 is about THIS request, and on klines that is in practice an unknown symbol
                # (-1121: delisted or renamed on mainnet).  Until 2026-09-25 it raised out of `gather` and
                # failed the whole cycle, every cycle, until the breaker stopped the loop - over one name.
                # An empty frame hands it to the path built for it: `model_inputs` drops it, and the
                # engine's `_hold_dropped` flattens or holds it and pages.  A 429/418, a 5xx that outlived
                # the retries, a transport error - those are about the path, not the symbol, and still
                # fail the cycle.
                try:
                    body = exc.response.json()
                except ValueError:
                    body = {}
                if exc.response.status_code != 400 or not isinstance(body, dict) or str(body.get("code")) != "-1121":
                    raise
                logger.warning(
                    "klines for %s answered HTTP 400 (%s); no bars this cycle", symbol, exc.response.text[:200]
                )
                frame = klines_to_frame([])
        return symbol, drop_unclosed(frame, now_ms)

    async def closed_bars(self, symbols: Sequence[str], interval: str, limit: int) -> dict[str, pd.DataFrame]:
        now_ms = await self.server_time_ms()
        if self._replay_close_ms is not None:
            now_ms = min(now_ms, self._replay_close_ms)
        results = await gather_reads(*(self._one(symbol, interval, limit, now_ms) for symbol in symbols))
        return {symbol: frame.tail(limit).reset_index(drop=True) for symbol, frame in results}

    async def funding_rates(self, symbols: Sequence[str]) -> dict[str, float]:
        if self._replay_close_ms is not None:
            # The verifier's AlphaModel consumes settled history. The current premium index is not historical.
            return {}
        wanted = set(symbols)
        rows = await self._client.premium_index()
        rates: dict[str, float] = {}
        for row in rows:
            symbol = str(row.get("symbol", ""))
            if symbol in wanted:
                try:
                    rates[symbol] = float(row.get("lastFundingRate", 0.0))
                except (TypeError, ValueError):
                    continue
        return rates

    async def _funding_one(self, symbol: str, start_ms: int) -> tuple[str, pd.Series]:
        async with self._semaphore:
            cursor = start_ms
            pages = []
            for _ in range(10):
                if self._replay_close_ms is None:
                    page = await self._client.funding_rate(symbol, cursor)
                else:
                    page = await self._client.funding_rate(symbol, cursor, end_ms=self._replay_close_ms)
                pages.append(page)
                if len(page) < MAX_FUNDING_LIMIT:
                    break
                next_cursor = int(page["funding_time"].max()) + 1
                if next_cursor <= cursor:
                    raise RuntimeError(f"{symbol}: funding history pagination did not advance")
                cursor = next_cursor
                if self._replay_close_ms is not None and cursor > self._replay_close_ms:
                    break
            else:
                raise RuntimeError(f"{symbol}: funding history exceeded page budget")
        frame = pd.concat(pages, ignore_index=True).drop_duplicates(subset=["funding_time"], keep="last")
        if self._replay_close_ms is not None:
            frame = frame[frame["funding_time"] <= self._replay_close_ms]
        return symbol, funding_series(frame)

    async def funding_history(self, symbols: Sequence[str], start_ms: int) -> dict[str, pd.Series]:
        """Settled funding since ``start_ms`` per symbol (one public request each; see ``MarketData``)."""
        results = await gather_reads(*(self._funding_one(symbol, start_ms) for symbol in symbols))
        return dict(results)
