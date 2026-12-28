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
ALLOCATION_ENV = "BEIDOU_MAINNET_BATCH_ALLOCATION"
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
    allocation: str = "proportional"
    continuous_loss_usdt: Decimal | None = None

    # Dollar amounts on an equity policy are the initial projection only. Refresh from
    # the signed snapshot at planning, admission and readback, including after a restart.
    equity_based: bool = False

    @property
    def continuous(self) -> bool:
        return self.equity_based or self.continuous_loss_usdt is not None

    @classmethod
    def equity(cls, principal: Decimal) -> MainnetLimits:
        if not principal.is_finite() or principal <= 0:
            raise ValueError("resident needs a positive verified flat principal")
        symbol = principal * Decimal(".15")
        return cls(symbol, symbol, principal * 2, principal / 10, 15, principal, principal * 2, equity_based=True)

    @classmethod
    def equity_from_env(cls) -> MainnetLimits:
        if any(k.startswith("BEIDOU_MAINNET_MAX_") or k in (ALLOCATION_ENV, PILOT_PRINCIPAL_ENV) for k in os.environ):
            raise ValueError("equity resident refuses mixed pilot limits")
        try:
            return cls.equity(Decimal(os.environ.get("BEIDOU_MAINNET_RESIDENT_PRINCIPAL_USDT", "")))
        except InvalidOperation as exc:
            raise ValueError("missing or invalid verified flat principal") from exc

    def at_snapshot(self, snapshot: Snapshot) -> MainnetLimits:
        if not self.equity_based:
            return self
        usdt = snapshot.account.usdt_equity
        if usdt is None or not all(math.isfinite(x) and x > 0 for x in (usdt, snapshot.equity)):
            raise MainnetExecutionBlocked("missing or invalid USDT equity")
        available = amount(min(usdt, snapshot.equity))
        symbol = available * Decimal(".15")
        return replace(
            self, order_usdt=symbol, symbol_usdt=symbol, gross_usdt=2 * available, planned_gross_usdt=2 * available
        )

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
        allocation = os.environ.get(ALLOCATION_ENV, "proportional")
        if allocation not in {"proportional", "side_minimum"} or (planned is None and allocation != "proportional"):
            raise ValueError(f"{ALLOCATION_ENV} requires proportional or a budgeted side_minimum pilot")
        return cls(order, symbol, gross, daily_loss, int(leverage), principal, planned, allocation)

    @property
    def leverage_ceiling(self) -> int:
        # The CLI requires Paper, a supervised pilot or a separately approved protected resident.
        if self.equity_based:
            return 15
        return 10 if self.planned_gross_usdt is not None else 5

    def check_pilot_budget(self, equity_cap: float | None) -> None:
        """Check the operator's signed pilot ceilings before connecting the execution client."""
        if self.equity_based:
            if equity_cap is not None or self != self.equity(self.principal_usdt):
                raise ValueError("invalid equity resident limits")
            return
        if equity_cap is None or not self.principal_usdt <= amount(equity_cap) <= Decimal(20000):
            raise ValueError("pilot principal must fit within the account equity limit of 20,000 USDT")
        if self.symbol_usdt > 5000 or self.gross_usdt > 20000:
            raise ValueError("pilot limits exceed the 5,000 USDT symbol or 20,000 USDT gross ceiling")
        if type(self.leverage) is not int or not 1 <= self.leverage <= self.leverage_ceiling:
            raise ValueError(f"pilot leverage must be an integer from 1 to {self.leverage_ceiling}")
        if self.order_usdt > self.principal_usdt * Decimal("0.20"):
            raise ValueError("pilot order limit exceeds 20% of principal")
        if self.daily_loss_usdt > self.principal_usdt * Decimal("0.30"):
            raise ValueError("pilot daily loss trigger exceeds 30% of principal")

    def total_loss_reached(self, equity: float) -> bool:
        return not math.isfinite(equity) or amount(equity) <= self.principal_usdt / 2

    def daily_loss_reached(self, equity: float, day_start_equity: float) -> bool:
        if self.equity_based:
            return amount(equity) <= amount(day_start_equity) * Decimal(".90")
        return amount(day_start_equity) - amount(equity) >= self.daily_loss_usdt

    def fill_exceeds_order_budget(self, ack: OrderAck) -> bool:
        valid_price = math.isfinite(ack.avg_price) and ack.avg_price > 0
        return ack.executed_qty > 0 and (not valid_price or ack.executed_qty * amount(ack.avg_price) > self.order_usdt)

    def refusal(
        self,
        order: PlannedOrder,
        snapshot: Snapshot,
        *,
        equity_cap: float | None,
        day_start_equity: float | None,
    ) -> str | None:
        if not snapshot.account.can_trade or snapshot.foreign_positions:
            return "MAINNET_ACCOUNT_OR_POSITION_MISMATCH"
        if not math.isfinite(snapshot.equity) or snapshot.equity <= 0:
            return MAINNET_EQUITY_LIMIT
        if (equity_cap is None) != self.equity_based or (equity_cap is not None and not snapshot.equity <= equity_cap):
            return MAINNET_EQUITY_LIMIT
        if day_start_equity is None or not 0 < day_start_equity < math.inf:
            return "MAINNET_DAILY_LOSS_LIMIT"
        if self.daily_loss_reached(snapshot.equity, day_start_equity):
            return "MAINNET_DAILY_LOSS_LIMIT"

        resolved = self.at_snapshot(snapshot)
        exposure, exposure_problem = resolved.checked_exposure(snapshot)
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
        if order.quantity * estimated_price > resolved.order_usdt:
            return "MAINNET_ORDER_LIMIT"
        projected = max(abs(old_qty), abs(new_qty)) * estimated_price
        if projected > resolved.symbol_usdt:
            return "MAINNET_SYMBOL_LIMIT"
        exposure[order.symbol] = projected
        projected_gross = sum(exposure.values())
        if projected_gross > resolved.gross_usdt:
            return "MAINNET_GROSS_LIMIT"
        if resolved.planned_gross_usdt is not None and projected_gross > resolved.planned_gross_usdt:
            return "MAINNET_PLANNED_GROSS_LIMIT"
        return None

    def checked_exposure(self, snapshot: Snapshot) -> tuple[dict[str, Decimal], str | None]:
        resolved = self.at_snapshot(snapshot)
        exposure: dict[str, Decimal] = {}
        for symbol, position in snapshot.positions.items():
            price = snapshot.prices.get(symbol)
            if not price or not math.isfinite(price) or price <= 0 or not math.isfinite(position.qty):
                return exposure, "MAINNET_EXPOSURE_UNREADABLE"
            exposure[symbol] = abs(amount(position.qty) * amount(price))
        # A drifting symbol must never mask a hard portfolio breach.
        if sum(exposure.values()) > resolved.gross_usdt:
            return exposure, "MAINNET_GROSS_LIMIT"
        if any(size > resolved.symbol_usdt for size in exposure.values()):
            return exposure, "MAINNET_SYMBOL_LIMIT"
        return exposure, None

    def correctable(self, problem: str | None) -> bool:
        # Refuse increases, keep the close-all stop, allow the hourly correction and exits.
        return self.equity_based and problem == "MAINNET_SYMBOL_LIMIT"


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


_Leg = tuple[PlannedOrder, Decimal, Decimal, InstrumentRules]


def _side_quantities(usable: Sequence[_Leg], snapshot: Snapshot, factor: Decimal) -> dict[str, Decimal]:
    """Drop the smallest infeasible request and rescale only its side, never above the original quantity."""
    quantities: dict[str, Decimal] = {}
    for side in (Side.BUY, Side.SELL):
        legs = [leg for leg in usable if leg[0].side == side]
        envelope = sum((qty * price for _, qty, price, _ in legs), Decimal(0)) * factor
        while legs and envelope > 0:
            total = sum((qty * price for _, qty, price, _ in legs), Decimal(0))
            scale = min(Decimal(1), envelope / total)
            proposed: dict[str, Decimal] = {}
            failed: list[tuple[Decimal, str]] = []
            for order, maximum, price, rule in legs:
                qty = quantize_qty(maximum * scale, rule)
                low = min(order.price, snapshot.prices[order.symbol])
                if qty <= 0 or not meets_min_notional(qty, low, rule):
                    failed.append((maximum * price, order.symbol))
                else:
                    proposed[order.symbol] = qty
            if not failed:
                quantities.update(proposed)
                break
            _, drop = min(failed)
            legs = [leg for leg in legs if leg[0].symbol != drop]
    return quantities


def entry_directions_match(targets: object, planned: Sequence[PlannedOrder]) -> bool:
    """For a flat start compare final executable sides to the original decision, including lost legs."""
    if not isinstance(targets, Mapping) or not targets:
        return False
    if not all(
        isinstance(weight, int | float) and not isinstance(weight, bool) and math.isfinite(weight)
        for weight in targets.values()
    ):
        return False
    expected = {Side.for_delta(weight) for weight in targets.values() if weight}
    return expected == {o.side for o in planned} and all(targets.get(o.symbol, 0) * o.side.sign > 0 for o in planned)


def budget_risk_increases(
    orders: Sequence[PlannedOrder],
    snapshot: Snapshot,
    limits: MainnetLimits,
    rules: Mapping[str, InstrumentRules],
) -> tuple[list[PlannedOrder], list[dict[str, str]], dict[str, float | str | None]]:
    """Budget from confirmed positions. Round down and never credit an unfilled reduction."""
    limits = limits.at_snapshot(snapshot)
    ceiling = limits.planned_gross_usdt
    assert ceiling is not None
    exposures, problem = limits.checked_exposure(snapshot)
    if len({order.symbol for order in orders}) != len(orders):
        problem = "BATCH_DUPLICATE_SYMBOL"
    if snapshot.foreign_positions or snapshot.open_orders or not snapshot.account.can_trade:
        problem = "MAINNET_ACCOUNT_OR_POSITION_MISMATCH"
    standing = sum(exposures.values(), Decimal(0))
    usable: list[_Leg] = []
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
    selected = _side_quantities(usable, snapshot, factor) if limits.allocation == "side_minimum" else None
    planned: list[PlannedOrder] = []
    added = Decimal(0)
    for order, maximum, price, rule in usable:
        available = max(Decimal(0), remaining - added)
        share = maximum * factor if selected is None else selected.get(order.symbol, Decimal(0))
        quantity = quantize_qty(min(share, maximum, available / price), rule)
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
            "allocation": limits.allocation,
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
