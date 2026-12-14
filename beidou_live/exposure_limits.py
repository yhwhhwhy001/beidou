"""Use exchange positions to enforce limits at the order boundary."""

from __future__ import annotations

import math
from collections.abc import Mapping

from beidou_live.guards import GuardParams
from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot


def _exposure_equity(snapshot: Snapshot, params: GuardParams) -> tuple[float, str | None]:
    equity = snapshot.equity
    if params.max_gross_denominator == "usdt_equity":
        usdt = snapshot.account.usdt_equity
        if usdt is None or not math.isfinite(usdt) or usdt <= 0:
            return equity, "NO_USDT_EQUITY"
        equity = min(usdt, equity)
    if not math.isfinite(equity) or equity <= 0:
        return equity, "ACTUAL_EXPOSURE_UNREADABLE"
    return equity, None


def exposure_refusal(snapshot: Snapshot, params: GuardParams, order: PlannedOrder | None = None) -> str | None:
    equity, problem = _exposure_equity(snapshot, params)
    if problem:
        return problem

    sizes = {}
    for symbol, position in (snapshot.positions | snapshot.foreign_positions).items():
        price = snapshot.prices.get(symbol, 0.0)
        if not math.isfinite(price) or price <= 0 or not math.isfinite(position.qty):
            return "ACTUAL_EXPOSURE_UNREADABLE"
        sizes[symbol] = abs(position.qty * price)
    gross = sum(sizes.values())
    if params.max_gross > 0 and gross > params.max_gross * equity:
        return "ACTUAL_GROSS_LIMIT"
    if params.max_weight > 0 and max(sizes.values(), default=0) > params.max_weight * equity:
        return "ACTUAL_SYMBOL_LIMIT"
    if order is None:
        return None

    mark = snapshot.prices.get(order.symbol, 0.0)
    if not math.isfinite(mark) or mark <= 0 or not math.isfinite(order.price) or order.price <= 0:
        return "ACTUAL_EXPOSURE_UNREADABLE"
    if not order.quantity.is_finite() or order.quantity <= 0:
        return "ACTUAL_EXPOSURE_UNREADABLE"
    held = snapshot.positions.get(order.symbol)
    qty = held.qty if held else 0.0
    # Prices can move between planning and submission. Reserve the higher observed price.
    projected = max(abs(qty), abs(qty + float(order.quantity) * order.side.sign)) * max(mark, order.price)
    if params.max_gross > 0 and gross - sizes.get(order.symbol, 0.0) + projected > params.max_gross * equity:
        return "ACTUAL_GROSS_LIMIT"
    if params.max_weight > 0 and projected > params.max_weight * equity:
        return "ACTUAL_SYMBOL_LIMIT"
    return None


def correction_targets(
    snapshot: Snapshot, params: GuardParams, targets: Mapping[str, float], sizing_equity: float
) -> dict[str, float]:
    """On a confirmed breach, cap the existing book and allow only reductions this bar."""
    if sizing_equity <= 0 or not snapshot.positions_agree():
        return {}
    if exposure_refusal(snapshot, params) not in {"ACTUAL_GROSS_LIMIT", "ACTUAL_SYMBOL_LIMIT"}:
        return {}
    equity, _ = _exposure_equity(snapshot, params)
    notionals = {symbol: pos.qty * snapshot.prices[symbol] for symbol, pos in snapshot.positions.items()}
    maximum = params.max_weight * equity if params.max_weight > 0 else math.inf
    sizes = {symbol: min(abs(held), maximum) for symbol, held in notionals.items()}
    standing = math.fsum(sizes.values())
    foreign = math.fsum(abs(pos.qty * snapshot.prices[symbol]) for symbol, pos in snapshot.foreign_positions.items())
    scale = (
        min(1.0, max(0.0, params.max_gross * equity - foreign) / standing) if standing and params.max_gross > 0 else 1.0
    )
    corrected = {}
    for symbol, held in notionals.items():
        desired = targets.get(symbol, 0.0) * sizing_equity
        if held * desired <= 0:
            corrected[symbol] = 0.0
        else:
            corrected[symbol] = math.copysign(min(abs(desired), sizes[symbol] * scale), held) / sizing_equity
    return corrected
