"""Task-local checks for each attempt to submit an order."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

submission_check: ContextVar[Callable[[], None] | None] = ContextVar("submission_check", default=None)


@contextmanager
def checked_submission(check: Callable[[], None] | None) -> Iterator[None]:
    token = submission_check.set(check)
    try:
        yield
    finally:
        submission_check.reset(token)


_read_deadline: ContextVar[float | None] = ContextVar("read_deadline", default=None)


@contextmanager
def read_budget(seconds: float | None) -> Iterator[None]:
    deadline = None if seconds is None else asyncio.get_running_loop().time() + max(0.0, seconds)
    token = _read_deadline.set(deadline)
    try:
        yield
    finally:
        _read_deadline.reset(token)


async def bounded_read[T](request: Awaitable[T]) -> T:
    async with asyncio.timeout_at(_read_deadline.get()):
        return await request
