"""Read-only account evidence for an operator taking over a stopped mainnet loop."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from typing import Any

from beidou_live.ports import Venue


async def _read[T](probe: Callable[[], Awaitable[T]] | None) -> T | None:
    if probe is None:
        return None
    try:
        async with asyncio.timeout(10):
            return await probe()
    except Exception:
        # A failed or timed-out read is carried as unknown without exposing request details.
        return None


async def read_mainnet_handoff(venue: Venue) -> dict[str, Any]:
    account, positions, orders, conditional = await asyncio.gather(
        _read(venue.account),
        _read(venue.positions),
        _read(venue.open_orders),
        _read(getattr(venue, "has_open_algo_orders", None)),
    )
    quantities = None
    gross = None
    if positions is not None and all(math.isfinite(pos.qty) for pos in positions.values()):
        quantities = {name: pos.qty for name, pos in sorted(positions.items())}
        if all(math.isfinite(pos.mark_price) and pos.mark_price > 0 for pos in positions.values()):
            gross = math.fsum(abs(pos.notional) for pos in positions.values())
    reading = {
        "equity_usdt": account.equity if account is not None and math.isfinite(account.equity) else None,
        "positions": quantities,
        "gross_usdt": gross,
        "ordinary_open_orders": len(orders) if orders is not None else None,
        "conditional_orders_open": conditional,
    }
    return {**reading, "readback_complete": all(value is not None for value in reading.values())}
