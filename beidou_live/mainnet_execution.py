"""Account-specific limits and reconciliation for the attended mainnet pilot."""

from __future__ import annotations

import hashlib
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation

from beidou_exchange.rules import meets_min_notional, quantize_qty
from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot
from beidou_shared.types import InstrumentRules, OrderAck, Side

PILOT_PRINCIPAL_ENV = "BEIDOU_MAINNET_PILOT_PRINCIPAL_USDT"
PLANNED_GROSS_ENV = "BEIDOU_MAINNET_MAX_PLANNED_GROSS_USDT"
MAINNET_EQUITY_LIMIT = "MAINNET_EQUITY_LIMIT"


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
    planned_gross_usdt: Decimal | None = None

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
        raw_planned = os.environ.get(PLANNED_GROSS_ENV)
        planned = None
        if raw_planned is not None:
            try:
                planned = Decimal(raw_planned)
            except InvalidOperation:
                raise ValueError(f"{PLANNED_GROSS_ENV} must be positive and below the gross limit") from None
            if not planned.is_finite() or not 0 < planned < gross:
                raise ValueError(f"{PLANNED_GROSS_ENV} must be positive and below the gross limit")
        return cls(order, symbol, gross, daily_loss, int(leverage), principal, planned)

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
            return MAINNET_EQUITY_LIMIT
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
        projected_gross = sum(exposure.values())
        if projected_gross > self.gross_usdt:
            return "MAINNET_GROSS_LIMIT"
        if self.planned_gross_usdt is not None and projected_gross > self.planned_gross_usdt:
            return "MAINNET_PLANNED_GROSS_LIMIT"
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


def split_reductions(
    orders: Sequence[PlannedOrder], snapshot: Snapshot
) -> tuple[list[PlannedOrder], list[PlannedOrder]]:
    """Keep risk-reducing legs separate even when the original order crossed zero."""
    reductions, increases = [], []
    for order in orders:
        if order.reduce_only:
            reductions.append(order)
            continue
        position = snapshot.positions.get(order.symbol)
        if position is None or not math.isfinite(position.qty) or position.qty * order.side.sign >= 0:
            increases.append(order)
            continue
        close_qty = min(abs(amount(position.qty)), order.quantity)
        close_id = hashlib.sha256(order.client_order_id.encode()).hexdigest()[:24]
        reductions.append(replace(order, quantity=close_qty, reduce_only=True, client_order_id=f"bd-close-{close_id}"))
        if order.quantity > close_qty:
            increases.append(replace(order, quantity=order.quantity - close_qty, current_notional=0.0))
    return reductions, increases


def budget_risk_increases(
    orders: Sequence[PlannedOrder],
    snapshot: Snapshot,
    limits: MainnetLimits,
    rules: Mapping[str, InstrumentRules],
) -> tuple[list[PlannedOrder], list[dict[str, str]], dict[str, float | str | None]]:
    """Budget from confirmed positions. Round down and never credit an unfilled reduction."""
    ceiling = limits.planned_gross_usdt
    assert ceiling is not None
    exposures, problem = limits.checked_exposure(snapshot)
    if snapshot.foreign_positions or snapshot.open_orders or not snapshot.account.can_trade:
        problem = "MAINNET_ACCOUNT_OR_POSITION_MISMATCH"
    standing = sum(exposures.values(), Decimal(0))
    usable: list[tuple[PlannedOrder, Decimal, Decimal, InstrumentRules]] = []
    skipped: list[dict[str, str]] = []
    for order in orders:
        current = snapshot.positions.get(order.symbol)
        qty = current.qty if current else 0.0
        mark = snapshot.prices.get(order.symbol, 0.0)
        rule = rules.get(order.symbol)
        reason = problem
        if reason is None and qty * order.side.sign < 0:
            reason = "BATCH_REDUCTION_NOT_CONFIRMED"
        if reason is None and (
            rule is None
            or not rule.tradable
            or not all(math.isfinite(p) and p > 0 for p in (mark, order.price))
            or not order.quantity.is_finite()
            or order.quantity <= 0
        ):
            reason = "BATCH_ORDER_UNPRICEABLE"
        if reason is not None:
            skipped.append({"symbol": order.symbol, "reason": reason})
            continue
        assert rule is not None
        price = max(amount(mark), amount(order.price))
        held = abs(amount(qty)) * price
        standing += held - exposures.get(order.symbol, Decimal(0))
        maximum = max(Decimal(0), min(limits.order_usdt, limits.symbol_usdt - held))
        usable.append((order, min(order.quantity, maximum / price), price, rule))
    requested = sum((maximum * price for _, maximum, price, _ in usable), Decimal(0))
    remaining = max(Decimal(0), ceiling - standing)
    factor = min(Decimal(1), remaining / requested) if requested else Decimal(0)
    planned: list[PlannedOrder] = []
    added = Decimal(0)
    for order, maximum, price, rule in usable:
        available = max(Decimal(0), remaining - added)
        quantity = quantize_qty(min(maximum * factor, available / price), rule)
        minimum_price = min(order.price, snapshot.prices[order.symbol])
        if quantity <= 0 or not meets_min_notional(quantity, minimum_price, rule):
            skipped.append({"symbol": order.symbol, "reason": "BATCH_BUDGET_BELOW_MINIMUM"})
            continue
        planned.append(replace(order, quantity=quantity))
        added += quantity * price
    return (
        planned,
        skipped,
        {
            "cap_usdt": float(ceiling),
            "standing_gross_usdt": float(standing) if problem is None else None,
            "planned_add_usdt": float(added),
            "projected_gross_usdt": float(standing + added) if problem is None else None,
            "scale": float(factor),
            "blocking_reason": problem,
        },
    )


@dataclass(frozen=True)
class MainnetOrderIntent:
    symbol: str
    client_order_id: str
    side: str
    quantity: str
    qty_before: str | None
    step_size: str
    reduce_only: bool
    bar_open_ms: int | None
    decision_close: float | None
    approved_order_usdt: str | None = None
    close_shares: dict[str, float] | None = None

    def matches_terminal_ack(self, ack: OrderAck) -> bool:
        return not (
            not ack.is_terminal
            or not ack.executed_qty.is_finite()
            or ack.executed_qty < 0
            or ack.symbol != self.symbol
            or ack.client_order_id != self.client_order_id
            or ack.side is not Side(self.side)
            or not ack.order_id
            or ack.reduce_only != self.reduce_only
            or (ack.status == "FILLED" and ack.executed_qty != Decimal(self.quantity))
            or ack.executed_qty > Decimal(self.quantity)
            or (ack.filled and (not math.isfinite(ack.avg_price) or ack.avg_price <= 0))
        )

    def agrees_with(self, ack: OrderAck | None, qty_now: float | None) -> bool:
        if ack is None or self.qty_before is None or qty_now is None or not self.matches_terminal_ack(ack):
            return False
        expected = Decimal(self.qty_before) + ack.executed_qty * ack.side.sign
        return math.isfinite(qty_now) and abs(amount(qty_now) - expected) < Decimal(self.step_size) / 2
