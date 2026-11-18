"""Task-local checks for each attempt to submit an order."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

submission_check: ContextVar[Callable[[], None] | None] = ContextVar("submission_check", default=None)
_read_deadline: ContextVar[float | None] = ContextVar("read_deadline", default=None)
_submission_deadline: ContextVar[float | None] = ContextVar("submission_deadline", default=None)


def _earliest(*deadlines: float | None) -> float | None:
    return min((value for value in deadlines if value is not None), default=None)


@contextmanager
def checked_submission(check: Callable[[], None] | None) -> Iterator[None]:
    token = submission_check.set(check)
    deadline_token = _submission_deadline.set(_earliest(_read_deadline.get(), _submission_deadline.get()))
    try:
        yield
    finally:
        _submission_deadline.reset(deadline_token)
        submission_check.reset(token)


@contextmanager
def read_budget(seconds: float | None) -> Iterator[None]:
    deadline = None if seconds is None else asyncio.get_running_loop().time() + max(0.0, seconds)
    if seconds is not None:
        deadline = _earliest(deadline, _read_deadline.get())
    token = _read_deadline.set(deadline)
    try:
        yield
    finally:
        _read_deadline.reset(token)


def read_deadline() -> float | None:
    deadline = _read_deadline.get()
    return _earliest(deadline, _submission_deadline.get()) if submission_check.get() is not None else deadline


async def bounded_read[T](request: Awaitable[T]) -> T:
    async with asyncio.timeout_at(read_deadline()):
        return await request
