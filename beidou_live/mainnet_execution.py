"""Account-specific limits and reconciliation for the attended mainnet pilot."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot
from beidou_shared.types import OrderAck, Side


class MainnetExecutionBlocked(RuntimeError):
    """The signed account or write-ahead record cannot support another order."""


@dataclass(frozen=True)
class MainnetLimits:
    order_usdt: Decimal
    symbol_usdt: Decimal
    gross_usdt: Decimal
    daily_loss_usdt: Decimal
    leverage: int

    @classmethod
    def from_env(cls) -> MainnetLimits:
        values: list[Decimal] = []
        for suffix in ("ORDER_USDT", "SYMBOL_USDT", "GROSS_USDT", "DAILY_LOSS_USDT", "LEVERAGE"):
            name = f"BEIDOU_MAINNET_MAX_{suffix}"
            try:
                value = Decimal(os.environ.get(name, ""))
            except InvalidOperation:
                raise ValueError(f"{name} must be set to a positive number") from None
            if not value.is_finite() or value <= 0:
                raise ValueError(f"{name} must be set to a positive finite number")
            values.append(value)
        order, symbol, gross, daily_loss, leverage = values
        if order > gross or symbol > gross:
            raise ValueError("mainnet order and symbol limits must be at or below the gross limit")
        if leverage != leverage.to_integral_value() or not 1 <= leverage <= 125:
            raise ValueError("BEIDOU_MAINNET_MAX_LEVERAGE must be an integer from 1 to 125")
        return cls(order, symbol, gross, daily_loss, int(leverage))

    def refusal(
        self,
        order: PlannedOrder,
        snapshot: Snapshot,
        *,
        equity_cap: float,
        day_start_equity: float | None,
    ) -> str | None:
        if not snapshot.account.can_trade or snapshot.foreign_positions:
            return "MAINNET_ACCOUNT_OR_POSITION_MISMATCH"
        if not math.isfinite(snapshot.equity) or not 0 < snapshot.equity <= equity_cap:
            return "MAINNET_EQUITY_LIMIT"
        if (
            day_start_equity is None
            or not math.isfinite(day_start_equity)
            or day_start_equity <= 0
            or amount(day_start_equity) - amount(snapshot.equity) >= self.daily_loss_usdt
        ):
            return "MAINNET_DAILY_LOSS_LIMIT"

        exposure: dict[str, Decimal] = {}
        for symbol, position in snapshot.positions.items():
            price = snapshot.prices.get(symbol)
            if not price or not math.isfinite(price) or price <= 0 or not math.isfinite(position.qty):
                return "MAINNET_EXPOSURE_UNREADABLE"
            exposure[symbol] = abs(amount(position.qty) * amount(price))
            if exposure[symbol] > self.symbol_usdt:
                return "MAINNET_SYMBOL_LIMIT"
        price = snapshot.prices.get(order.symbol)
        if not price or not math.isfinite(price) or price <= 0:
            return "MAINNET_EXPOSURE_UNREADABLE"
        # Use the higher of plan and latest mark for the proposed leg. A market fill can exceed both.
        if not math.isfinite(order.price) or order.price <= 0 or not order.quantity.is_finite():
            return "MAINNET_EXPOSURE_UNREADABLE"
        estimated_price = max(amount(price), amount(order.price))
        held = snapshot.positions.get(order.symbol)
        old_qty = amount(held.qty) if held else Decimal(0)
        new_qty = old_qty + order.quantity * order.side.sign
        if order.quantity * estimated_price > self.order_usdt:
            return "MAINNET_ORDER_LIMIT"
        projected = max(abs(old_qty), abs(new_qty)) * estimated_price
        if projected > self.symbol_usdt:
            return "MAINNET_SYMBOL_LIMIT"
        exposure[order.symbol] = projected
        if sum(exposure.values()) > self.gross_usdt:
            return "MAINNET_GROSS_LIMIT"
        return None


def amount(value: float) -> Decimal:
    return Decimal(str(value))


@dataclass(frozen=True)
class MainnetOrderIntent:
    symbol: str
    client_order_id: str
    side: str
    quantity: str
    qty_before: str | None
    step_size: str
    reduce_only: bool
    bar_open_ms: int
    decision_close: float | None

    def agrees_with(self, ack: OrderAck | None, qty_now: float | None) -> bool:
        if ack is None or not ack.is_terminal or self.qty_before is None or qty_now is None:
            return False
        if (
            not ack.executed_qty.is_finite()
            or ack.executed_qty < 0
            or ack.symbol != self.symbol
            or ack.client_order_id != self.client_order_id
            or ack.side is not Side(self.side)
            or not ack.order_id
            or ack.reduce_only != self.reduce_only
            or (ack.status == "FILLED" and ack.executed_qty != Decimal(self.quantity))
            or ack.executed_qty > Decimal(self.quantity)
            or (ack.filled and (not math.isfinite(ack.avg_price) or ack.avg_price <= 0))
        ):
            return False
        expected = Decimal(self.qty_before) + ack.executed_qty * ack.side.sign
        return math.isfinite(qty_now) and abs(amount(qty_now) - expected) < Decimal(self.step_size) / 2
