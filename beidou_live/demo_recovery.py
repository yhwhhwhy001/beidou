"""Durable order recovery for the Demo engine."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from typing import Any, Protocol

from beidou_live.execution import ExecutionReport, execution_status
from beidou_live.mainnet_execution import MainnetOrderIntent
from beidou_live.ports import Venue
from beidou_live.rebalancer import PlannedOrder
from beidou_live.state import LiveState, StateStore
from beidou_shared.async_reads import gather_reads
from beidou_shared.types import OrderAck


class DemoReconciliationRequired(RuntimeError):
    pass


class Place(Protocol):
    def __call__(self, order: PlannedOrder, *, before_submit: Callable[[], None]) -> Awaitable[ExecutionReport]: ...


def matches_ack(row: Mapping[str, Any], ack: OrderAck) -> bool:
    return (
        row.get("client_order_id") == ack.client_order_id
        and row.get("symbol") == ack.symbol
        and row.get("side") == ack.side.value
        and row.get("reduce_only") is ack.reduce_only
        and row.get("order_id") == ack.order_id
        and row.get("venue_status") == ack.status
        and row.get("executed_qty") == str(ack.executed_qty)
        and row.get("avg_price") == ack.avg_price
        and row.get("status") != "UNKNOWN"
    )


class DemoOrders:
    def __init__(self, venue: Venue, store: StateStore, state: LiveState) -> None:
        self.venue = venue
        self.store = store
        self.state = state

    def _write(self, intents: dict[str, dict[str, Any]]) -> None:
        previous = self.state.demo_order_intents
        self.state.demo_order_intents = intents
        try:
            self.store.save(self.state)
        except Exception:
            self.state.demo_order_intents = previous
            raise

    async def submit(self, intent: MainnetOrderIntent, order: PlannedOrder, place: Place) -> ExecutionReport:
        key = intent.client_order_id

        def record_intent() -> None:
            if key not in self.state.demo_order_intents:
                self._write(self.state.demo_order_intents | {key: asdict(intent)})

        report = await place(order, before_submit=record_intent)
        ack = report.ack
        if report.status == "UNKNOWN" or (ack is not None and not intent.matches_terminal_ack(ack)):
            if key not in self.state.demo_order_intents:
                # The pre-submit position is unavailable when an earlier process sent the order.
                self._write(self.state.demo_order_intents | {key: asdict(intent) | {"qty_before": None}})
            return ExecutionReport(order, "UNKNOWN", ack, "terminal order not confirmed")
        return report

    def settle(self, intent: MainnetOrderIntent, report: ExecutionReport) -> None:
        """Call after persisting the trade. Unconfirmed intents survive process failure."""
        key = intent.client_order_id
        ack = report.ack
        resolved = (ack is not None and intent.matches_terminal_ack(ack) and report.status != "UNKNOWN") or (
            report.status == "REJECTED" and ack is None
        )
        if key in self.state.demo_order_intents and resolved:
            self._write({k: v for k, v in self.state.demo_order_intents.items() if k != key})

    async def recover(self) -> None:
        pending = self.state.demo_order_intents
        if not pending:
            return
        conditional_orders = getattr(self.venue, "has_open_algo_orders", None)
        if not callable(conditional_orders):
            raise DemoReconciliationRequired("Demo conditional order book could not be read")
        account, positions, open_orders, has_conditions = await gather_reads(
            self.venue.account(), self.venue.positions(), self.venue.open_orders(), conditional_orders()
        )
        if not account.can_trade or open_orders or has_conditions:
            raise DemoReconciliationRequired("Demo recovery requires a readable account and empty order books")
        if {s: p.qty for s, p in account.positions.items() if p.qty} != {
            s: p.qty for s, p in positions.items() if p.qty
        }:
            raise DemoReconciliationRequired("Demo account and position endpoints disagree")
        for key, saved in pending.items():
            intent = MainnetOrderIntent(**saved)
            ack = await self.venue.query_order(intent.symbol, key)
            position = positions.get(intent.symbol)
            if not intent.agrees_with(ack, position.qty if position else 0.0):
                raise DemoReconciliationRequired(f"Demo order {key} requires exchange reconciliation")
            assert ack is not None
            if not any(matches_ack(row, ack) for row in self.store.read_jsonl(self.store.trades_path)):
                self.store.append_trade(
                    {
                        **saved,
                        "order_id": ack.order_id,
                        "venue_status": ack.status,
                        "executed_qty": str(ack.executed_qty),
                        "avg_price": ack.avg_price,
                        "status": execution_status(ack),
                        "reconciled_after_interruption": True,
                    }
                )
        self._write({})
