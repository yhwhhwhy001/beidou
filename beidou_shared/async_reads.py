"""Concurrent read requests finish or cancel together before their caller proceeds."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any


async def gather_reads(*requests: Awaitable[Any]) -> list[Any]:
    tasks = [asyncio.ensure_future(request) for request in requests]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
