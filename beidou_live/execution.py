"""Idempotent order execution: query-before-submit, unknown-outcome recovery, bounded polling."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from beidou_live.ports import Clock, Venue
from beidou_live.rebalancer import PlannedOrder
from beidou_shared.submission import checked_submission, read_budget
from beidou_shared.types import OrderAck, OrderOutcomeUnknown, OrderRequest, VenueError


@dataclass
class ExecutionReport:
    order: PlannedOrder
    status: str  # FILLED | PARTIAL | REJECTED | UNKNOWN | CANCELED | SKIPPED_EXISTING
    ack: OrderAck | None = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.order.to_dict(),
            "status": self.status,
            "order_id": None if self.ack is None else self.ack.order_id,
            "venue_status": None if self.ack is None else self.ack.status,
            "executed_qty": None if self.ack is None else str(self.ack.executed_qty),
            "avg_price": None if self.ack is None else self.ack.avg_price,
            "error": self.error,
        }


async def execute_order(
    venue: Venue,
    order: PlannedOrder,
    clock: Clock,
    *,
    poll_attempts: int = 5,
    poll_interval_seconds: float = 1.0,
    before_submit: Callable[[], None] | None = None,
    retry_fill_price: bool = False,
) -> ExecutionReport:
    existing = await venue.query_order(order.symbol, order.client_order_id)
    if existing is not None:
        return ExecutionReport(order, execution_status(existing), existing, "already submitted for this bar")
    request = OrderRequest(
        order.symbol, order.side, order.quantity, order.client_order_id, reduce_only=order.reduce_only
    )
    if before_submit is not None:
        before_submit()
    # Once submission starts, its result is reconciled under the venue's finite query policy.
    with checked_submission(None), read_budget(None):
        try:
            with checked_submission(before_submit):
                ack: OrderAck | None = await venue.place_order(request)
        except OrderOutcomeUnknown as exc:
            ack = await _poll(venue, order, clock, poll_attempts, poll_interval_seconds)
            if ack is None:
                return ExecutionReport(order, "UNKNOWN", None, f"outcome unknown after {poll_attempts} queries: {exc}")
        except VenueError as exc:
            return ExecutionReport(order, "REJECTED", None, f"{exc} (code {exc.code})")
        if ack is not None and not ack.is_terminal:
            latest = await _poll(
                venue, order, clock, poll_attempts, poll_interval_seconds, until_terminal=True, known=ack
            )
            ack = latest or ack
            if not ack.is_terminal:
                canceled = final = None
                recovery_errors = []
                try:
                    canceled = await venue.cancel_order(order.symbol, order.client_order_id)
                except VenueError as exc:
                    recovery_errors.append(f"cancel: {exc}")
                try:
                    final = await venue.query_order(order.symbol, order.client_order_id)
                except VenueError as exc:
                    recovery_errors.append(f"final query: {exc}")
                if canceled is not None and canceled.executed_qty >= ack.executed_qty:
                    ack = canceled
                latest = final or canceled
                if latest is not None and latest.executed_qty < ack.executed_qty:
                    return ExecutionReport(
                        order, "UNKNOWN", ack, "recovery acknowledgement decreased known executed quantity"
                    )
                ack = latest or ack
                if not ack.is_terminal:
                    detail = "; ".join(recovery_errors) or "final query did not confirm a terminal order"
                    return ExecutionReport(order, "UNKNOWN", ack, detail)
        assert ack is not None
        ack, price_error = await _resolve_fill_price(
            venue, order, ack, clock, poll_attempts if retry_fill_price else 1, poll_interval_seconds
        )
        return ExecutionReport(order, execution_status(ack), ack, price_error)


async def _resolve_fill_price(
    venue: Venue, order: PlannedOrder, ack: OrderAck, clock: Clock, attempts: int, interval: float
) -> tuple[OrderAck, str]:
    """Demo RESULT can precede query visibility. Never resubmit or replace known execution facts."""
    if not ack.filled or (math.isfinite(ack.avg_price) and ack.avg_price > 0):
        return ack, ""
    # Keep the original immediate read. Bound all extra reads together, including transport retries.
    deadline = None
    for attempt in range(max(1, attempts)):
        try:
            async with asyncio.timeout_at(deadline):
                if attempt:
                    await clock.sleep(interval)
                settled = await venue.query_order(order.symbol, order.client_order_id)
        except (VenueError, TimeoutError) as exc:
            return ack, f"fill price unresolved: {type(exc).__name__}"
        if settled is not None:
            if (
                not ack.order_id
                or settled.order_id != ack.order_id
                or settled.client_order_id != ack.client_order_id
                or settled.symbol != ack.symbol
                or settled.side != ack.side
                or settled.reduce_only != ack.reduce_only
                or settled.executed_qty != ack.executed_qty
                or settled.status != ack.status
            ):
                return ack, "fill price query contradicted confirmed execution"
            if math.isfinite(settled.avg_price) and settled.avg_price > 0:
                return settled, ""
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + 5.0
    return ack, "fill price unresolved after final query"


async def _poll(
    venue: Venue,
    order: PlannedOrder,
    clock: Clock,
    attempts: int,
    interval: float,
    *,
    until_terminal: bool = False,
    known: OrderAck | None = None,
) -> OrderAck | None:
    found = known
    for _ in range(max(1, attempts)):
        await clock.sleep(interval)
        try:
            latest = await venue.query_order(order.symbol, order.client_order_id)
        except VenueError as exc:
            if not exc.retryable:
                break
            continue
        if latest is not None and (found is None or latest.executed_qty >= found.executed_qty):
            found = latest
        if found is not None and (not until_terminal or found.is_terminal):
            return found
    return found


def execution_status(ack: OrderAck) -> str:
    if ack.status == "FILLED":
        return "FILLED"
    if ack.status in {"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"}:
        return "PARTIAL" if ack.executed_qty > 0 else "CANCELED"
    if ack.status == "REJECTED":
        return "REJECTED"
    return "PARTIAL" if ack.executed_qty > 0 else "UNKNOWN"
