"""Bounded, restartable income checks. No order actions or change to risk state."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from beidou_live.conditional_orders import IncomePending
from beidou_live.ports import Clock
from beidou_live.protection import ProtectionBlocked
from beidou_live.state import StateStore
from beidou_shared.types import VenueError

STAGE = "protective-income"
DELAYS = (0, 5, 15)


def _window(trade: dict[str, Any], now: int) -> tuple[int, int]:
    evidence = trade.get("native_execution")
    fills = evidence.get("fill_income") if isinstance(evidence, dict) else None
    if not isinstance(fills, dict) or not fills:
        raise ProtectionBlocked("missing protective fills")
    stamps = []
    for fill in fills.values():
        stamp = fill.get("time") if isinstance(fill, dict) else None
        if not isinstance(stamp, str) or not stamp.isascii() or not stamp.isdecimal() or len(stamp) > 15:
            raise ProtectionBlocked("missing fill time")
        stamps.append(int(stamp))
    start, last = min(stamps), max(stamps)
    if not 0 < start <= last <= now or last - start > 3600000:
        raise ProtectionBlocked("inconsistent fill times")
    return max(1, start - 60000), min(now, last + 60000)


async def review_exits(
    store: StateStore,
    clock: Clock,
    venue_now_ms: Callable[[], int],
    audit: Callable[[str, int, int], Awaitable[dict[str, Any]]],
) -> dict[str, str]:
    """Resume from the trade journal. A confirmed receipt never authorizes a restart."""
    events = store.read_jsonl(store.mainnet_handoff_path)
    previous = {e.get("digest"): e for e in events if e.get("stage") == STAGE}
    results: dict[str, str] = {}
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    for trade in store.read_jsonl(store.trades_path):
        if trade.get("protective_exit") is not True:
            continue
        key = trade.get("client_order_id")
        if not isinstance(key, str) or not key or key in results:
            raise ProtectionBlocked("ambiguous protective income ownership")
        digest = hashlib.sha256(json.dumps(trade, sort_keys=True).encode()).hexdigest()
        last = previous.get(digest, {})
        if last.get("client_id") == key and last.get("status") in ("confirmed", "conflict"):
            results[key] = last["status"]
        else:
            results[key] = "pending"
            pending[key] = digest, trade

    for attempt, delay in enumerate(DELAYS, 1):
        if not pending:
            break
        if delay:
            await clock.sleep(delay)
        for key, (digest, trade) in list(pending.items()):
            event: dict[str, Any] = {"stage": STAGE, "digest": digest, "client_id": key, "attempt": attempt}
            try:
                start, end = _window(trade, venue_now_ms())
                event.update(start_ms=start, end_ms=end)
                async with asyncio.timeout(10):
                    event["receipt"] = await audit(key, start, end)
                status = "confirmed"
            except IncomePending:
                status = "pending"
            except ProtectionBlocked:
                status = "conflict"
            except (TimeoutError, VenueError) as exc:
                status = "unavailable"
                event["failure"] = type(exc).__name__
            results[key] = status
            store.append_mainnet_handoff({**event, "status": status, "checked_ms": clock.now_ms()})
            if status in ("confirmed", "conflict"):
                del pending[key]
    return results
