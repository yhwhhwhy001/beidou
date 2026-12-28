"""Task-local checks for each attempt to submit an order."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

submission_check: ContextVar[Callable[[], None] | None] = ContextVar("submission_check", default=None)
_read_deadline: ContextVar[float | None] = ContextVar("read_deadline", default=None)
_submission_deadline: ContextVar[float | None] = ContextVar("submission_deadline", default=None)


_monitor_connections: ContextVar[bool] = ContextVar("monitor_connections", default=False)


@contextmanager
def monitor_connections() -> Iterator[None]:
    """Give read-only monitoring time to retry a failed connection within its existing deadline."""
    token = _monitor_connections.set(True)
    try:
        yield
    finally:
        _monitor_connections.reset(token)


def monitoring_reads() -> bool:
    return _monitor_connections.get()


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


@contextmanager
def protective_readback_budget(seconds: float) -> Iterator[None]:
    """Use a separate short window after an ordinary fill has been confirmed.

    The caller must confine this window to protection/readback of that fill.
    REST account, authorization and write checks remain in force.
    """
    deadline = asyncio.get_running_loop().time() + seconds
    read_token = _read_deadline.set(deadline)
    time_token = _submission_deadline.set(deadline)
    check_token = submission_check.set(None)
    try:
        yield
    finally:
        submission_check.reset(check_token)
        _submission_deadline.reset(time_token)
        _read_deadline.reset(read_token)


async def bounded_read[T](request: Awaitable[T]) -> T:
    async with asyncio.timeout_at(read_deadline()):
        return await request
