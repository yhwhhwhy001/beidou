"""Account-specific limits and reconciliation for the attended mainnet pilot."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot
from beidou_shared.types import OrderAck, Side

PILOT_PRINCIPAL_ENV = "BEIDOU_MAINNET_PILOT_PRINCIPAL_USDT"


class MainnetExecutionBlocked(RuntimeError):
    """The signed account or write-ahead record cannot support another order."""


@dataclass(frozen=True)
class MainnetLimits:
    order_usdt: Decimal
    symbol_usdt: Decimal
    gross_usdt: Decimal
    daily_loss_usdt: Decimal
    leverage: int
    principal_usdt: Decimal

    @classmethod
    def from_env(cls, *, paper_balance: float | None = None) -> MainnetLimits:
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
        try:
            principal = Decimal(
                os.environ.get(PILOT_PRINCIPAL_ENV, "") if paper_balance is None else str(paper_balance)
            )
        except InvalidOperation:
            raise ValueError(f"{PILOT_PRINCIPAL_ENV} must be set to the approved trial principal") from None
        if not principal.is_finite() or principal <= 0:
            raise ValueError(f"{PILOT_PRINCIPAL_ENV} must be positive and finite")
        return cls(order, symbol, gross, daily_loss, int(leverage), principal)

    def check_pilot_budget(self, equity_cap: float) -> None:
        """Check the operator's signed pilot ceilings before connecting the execution client."""
        if not self.principal_usdt <= amount(equity_cap) <= Decimal(20000):
            raise ValueError("pilot principal must fit within the account equity limit of 20,000 USDT")
        if self.symbol_usdt > 5000 or self.gross_usdt > 20000 or self.leverage > 5:
            raise ValueError("pilot limits exceed the 5,000 USDT symbol, 20,000 USDT gross or 5x leverage ceiling")
        if self.order_usdt > self.principal_usdt * Decimal("0.20"):
            raise ValueError("pilot order limit exceeds 20% of principal")
        if self.daily_loss_usdt > self.principal_usdt * Decimal("0.30"):
            raise ValueError("pilot daily loss trigger exceeds 30% of principal")

    def total_loss_reached(self, equity: float) -> bool:
        return not math.isfinite(equity) or amount(equity) <= self.principal_usdt / 2

    def daily_loss_reached(self, equity: float, day_start_equity: float) -> bool:
        return amount(day_start_equity) - amount(equity) >= self.daily_loss_usdt

    def fill_exceeds_order_budget(self, ack: OrderAck) -> bool:
        return ack.executed_qty > 0 and (
            not math.isfinite(ack.avg_price)
            or ack.avg_price <= 0
            or ack.executed_qty * amount(ack.avg_price) > self.order_usdt
        )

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
            or self.daily_loss_reached(snapshot.equity, day_start_equity)
        ):
            return "MAINNET_DAILY_LOSS_LIMIT"

        exposure, exposure_problem = self.checked_exposure(snapshot)
        if exposure_problem:
            return exposure_problem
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

    def checked_exposure(self, snapshot: Snapshot) -> tuple[dict[str, Decimal], str | None]:
        exposure: dict[str, Decimal] = {}
        for symbol, position in snapshot.positions.items():
            price = snapshot.prices.get(symbol)
            if not price or not math.isfinite(price) or price <= 0 or not math.isfinite(position.qty):
                return exposure, "MAINNET_EXPOSURE_UNREADABLE"
            exposure[symbol] = abs(amount(position.qty) * amount(price))
            if exposure[symbol] > self.symbol_usdt:
                return exposure, "MAINNET_SYMBOL_LIMIT"
        return exposure, "MAINNET_GROSS_LIMIT" if sum(exposure.values()) > self.gross_usdt else None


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
