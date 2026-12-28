"""Binance close-all stop placement and confirmed execution readbacks."""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from beidou_exchange.binance_usdm.rest_client import BinanceRestClient
from beidou_live.protection import ProtectionBlocked, Stop
from beidou_shared.submission import checked_submission
from beidou_shared.types import VenueError


@dataclass(frozen=True)
class ProtectiveExecution:
    order_id: str
    order_status: str
    filled_quantity: Decimal
    remaining_quantity: Decimal
    average_fill_price: Decimal
    trade_ids: tuple[int, ...]
    realized_pnl_usdt: Decimal
    commissions: dict[str, Decimal]
    fill_income: dict[str, dict[str, str]]


def _decimal(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ProtectionBlocked("missing or unreadable venue amount") from exc
    if not number.is_finite():
        raise ProtectionBlocked("non-finite venue amount")
    return number


def _parse_stop(row: Any) -> Stop:
    if (
        not isinstance(row, dict)
        or row.get("orderType") != "STOP_MARKET"
        or row.get("algoType") != "CONDITIONAL"
        or row.get("workingType") != "MARK_PRICE"
        or row.get("positionSide") != "BOTH"
        or row.get("side") not in ("BUY", "SELL")
        or str(row.get("closePosition")).lower() != "true"
        or str(row.get("priceProtect")).lower() != "false"
        or not isinstance(row.get("symbol"), str)
        or not row["symbol"]
        or not isinstance(row.get("clientAlgoId"), str)
        or not row["clientAlgoId"]
    ):
        raise ProtectionBlocked("unrecognized conditional order")
    trigger = _decimal(row.get("triggerPrice"))
    if trigger <= 0:
        raise ProtectionBlocked("invalid trigger")
    return Stop(row["symbol"], row["side"], format(trigger.normalize(), "f"), row["clientAlgoId"])


class IncomePending(ProtectionBlocked):
    """The income page does not yet contain all nonzero entries."""


class StopRejected(ProtectionBlocked):
    def __init__(self, stop: Stop, code: int):
        self.stop, self.code = stop, code
        super().__init__("venue explicitly rejected the protective order")


class _ConditionalStopBook:
    __test__ = False

    def __init__(self, client: BinanceRestClient):
        self.client = client

    async def read(self) -> list[Stop]:
        rows = await self.client.get("/fapi/v1/openAlgoOrders", signed=True)
        if not isinstance(rows, list):
            raise ProtectionBlocked("conditional book unreadable")
        out = []
        for row in rows:
            if not isinstance(row, dict) or row.get("algoStatus") != "NEW":
                raise ProtectionBlocked("conditional order is not confirmed open")
            out.append(_parse_stop(row))
        return out

    async def read_execution(
        self, stop: Stop, *, position_before: Decimal, account_position: Decimal, position_readback: Decimal
    ) -> ProtectiveExecution:
        """Read the child and fills of a known stop. Callers supply signed quantities from their own reads."""
        if (
            not stop.symbol.endswith("USDT")
            or not all(qty.is_finite() for qty in (position_before, account_position, position_readback))
            or account_position != position_readback
            or not position_before
            or stop.side != ("SELL" if position_before > 0 else "BUY")
        ):
            raise ProtectionBlocked("position evidence or stop side does not agree")

        parent = await self.client.get("/fapi/v1/algoOrder", {"clientAlgoId": stop.client_id}, signed=True)
        if _parse_stop(parent) != stop or parent.get("algoStatus") != "FINISHED":
            raise ProtectionBlocked("conditional order identity or terminal status is unverified")
        order_id = parent.get("actualOrderId")
        if not isinstance(order_id, str) or not order_id.isascii() or not order_id.isdecimal() or int(order_id) <= 0:
            raise ProtectionBlocked("conditional order has no valid execution order id")

        query = {"symbol": stop.symbol, "orderId": int(order_id)}
        child = await self.client.get("/fapi/v1/order", query, signed=True)
        if (
            not isinstance(child, dict)
            or type(child.get("orderId")) is not int
            or str(child["orderId"]) != order_id
            or child.get("symbol") != stop.symbol
            or child.get("side") != stop.side
            or child.get("positionSide") != "BOTH"
            or child.get("reduceOnly") is not True
            or child.get("type") not in ("MARKET", "STOP_MARKET")
            or child.get("status") not in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH")
        ):
            raise ProtectionBlocked("execution order identity, direction or terminal status is unverified")
        qty = _decimal(child.get("executedQty"))
        residual = position_before + (qty if stop.side == "BUY" else -qty)
        if not 0 < qty <= abs(position_before) or residual != position_readback:
            raise ProtectionBlocked("execution quantity does not reconcile the position")
        if _decimal(child.get("avgPrice")) <= 0 or (residual and child["status"] == "FILLED"):
            raise ProtectionBlocked("filled close-all order did not reconcile to a valid exit")
        if "actualQty" in parent and _decimal(parent["actualQty"]) != qty:
            raise ProtectionBlocked("conditional and execution order quantities disagree")

        limit = 1000
        fills = await self.client.get("/fapi/v1/userTrades", {**query, "limit": limit}, signed=True)
        if not isinstance(fills, list) or not 0 < len(fills) < limit:
            raise ProtectionBlocked("missing or potentially truncated execution fills")
        trade_ids: set[int] = set()
        total_qty, quote, pnl = Decimal(0), Decimal(0), Decimal(0)
        fees: dict[str, Decimal] = {}
        income: dict[str, dict[str, str]] = {}
        for fill in fills:
            if (
                not isinstance(fill, dict)
                or type(fill.get("orderId")) is not int
                or fill["orderId"] != int(order_id)
                or fill.get("symbol") != stop.symbol
                or fill.get("side") != stop.side
                or fill.get("positionSide") != "BOTH"
                or type(fill.get("id")) is not int
                or fill["id"] < 0
                or fill["id"] in trade_ids
                or not isinstance(fill.get("commissionAsset"), str)
                or not fill["commissionAsset"]
            ):
                raise ProtectionBlocked("execution fill identity is invalid or duplicated")
            trade_ids.add(fill["id"])
            fill_qty, price = _decimal(fill.get("qty")), _decimal(fill.get("price"))
            if fill_qty <= 0 or price <= 0:
                raise ProtectionBlocked("nonpositive fill quantity or price")
            total_qty += fill_qty
            quote += fill_qty * price
            realized = _decimal(fill.get("realizedPnl"))
            commission = _decimal(fill.get("commission"))
            asset = fill["commissionAsset"]
            pnl += realized
            fees[asset] = fees.get(asset, Decimal(0)) + commission
            income[str(fill["id"])] = {"pnl": str(realized), "fee": str(commission), "asset": asset}
            stamp = fill.get("time")
            if type(stamp) is int and stamp > 0:
                income[str(fill["id"])]["time"] = str(stamp)
        if total_qty != qty:
            raise ProtectionBlocked("individual fills do not sum to the execution quantity")
        average = quote / qty
        # Allow truncation at the reported last decimal, never more than one basis point.
        reported = _decimal(child["avgPrice"])
        unit = Decimal(1).scaleb(min(0, int(reported.as_tuple().exponent)))
        error = abs(average - reported)
        if error >= unit or error > average / 10000:
            raise ProtectionBlocked("execution price disagrees with individual fills")
        if "cumQuote" in child and abs(_decimal(child["cumQuote"]) - quote) >= Decimal("1e-8"):
            raise ProtectionBlocked("execution quote disagrees with individual fills")
        return ProtectiveExecution(
            order_id, child["status"], qty, residual, average, tuple(sorted(trade_ids)), pnl, fees, income
        )

    async def create(self, stop: Stop) -> None:
        await self.client.post("/fapi/v1/algoOrder", stop.params())

    async def cancel(self, stop: Stop) -> None:
        await self.client.delete("/fapi/v1/algoOrder", {"clientAlgoId": stop.client_id})


class TestnetStopBook(_ConditionalStopBook):
    def __init__(self, client: BinanceRestClient):
        if client.rest_url not in {"https://demo-fapi.binance.com", "https://testnet.binancefuture.com"}:
            raise ProtectionBlocked("no mainnet protection release")
        super().__init__(client)


class MainnetStopBook(_ConditionalStopBook):
    def __init__(self, client: BinanceRestClient, check_create: Callable[[], None], check_cancel: Callable[[], None]):
        if client.rest_url != "https://fapi.binance.com":
            raise ProtectionBlocked("expected the USD-M mainnet host")
        super().__init__(client)
        self._check_create, self._check_cancel = check_create, check_cancel

    async def create(self, stop: Stop) -> None:
        try:
            with checked_submission(self._check_create):
                await super().create(stop)
        except VenueError as exc:
            # Accept only documented validation rejections, never timeout/transport outcomes.
            if type(exc) is VenueError and exc.code in (-2021, -1111):
                assert exc.code is not None
                raise StopRejected(stop, exc.code) from exc
            raise

    async def cancel(self, stop: Stop) -> None:
        with checked_submission(self._check_cancel):
            await super().cancel(stop)


def verify_native_income(trade: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Reconcile one recorded protective exit against a separately read, bounded income page."""
    native = trade.get("native_execution")
    if (
        trade.get("protective_exit") is not True
        or trade.get("reduce_only") is not True
        or not isinstance(trade.get("symbol"), str)
        or not trade["symbol"].endswith("USDT")
        or not isinstance(native, dict)
        or not isinstance(rows, list)
        or len(rows) >= 1000
    ):
        raise ProtectionBlocked("unverified protective trade or potentially truncated income")
    ids, fills = native.get("trade_ids"), native.get("fill_income")
    if (
        not isinstance(ids, list)
        or not ids
        or any(type(k) is not int or k < 0 for k in ids)
        or len(set(ids)) != len(ids)
        or not isinstance(fills, dict)
        or set(fills) != {str(k) for k in ids}
    ):
        raise ProtectionBlocked("missing or conflicting per-fill evidence")
    expected: dict[tuple[str, str, str], Decimal] = {}
    pnl = Decimal(0)
    fees: dict[str, Decimal] = {}
    for key, fill in fills.items():
        if not isinstance(fill, dict) or not isinstance(fill.get("asset"), str) or not fill["asset"]:
            raise ProtectionBlocked("unverified commission currency")
        asset = fill["asset"]
        realized, fee = _decimal(fill.get("pnl")), _decimal(fill.get("fee"))
        expected[key, "REALIZED_PNL", "USDT"] = realized
        expected[key, "COMMISSION", asset] = -fee
        pnl += realized
        fees[asset] = fees.get(asset, Decimal(0)) + fee
    total_fees = native.get("commissions")
    if (
        not isinstance(total_fees, dict)
        or fees != {k: _decimal(v) for k, v in total_fees.items()}
        or pnl != _decimal(native.get("realized_pnl_usdt"))
    ):
        raise ProtectionBlocked("per-fill evidence disagrees with recorded totals")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ProtectionBlocked("invalid income record")
        trade_id = str(row.get("tradeId"))
        if row.get("symbol") != trade["symbol"] or trade_id not in fills:
            continue
        kind, currency = str(row.get("incomeType")), str(row.get("asset"))
        if kind not in ("REALIZED_PNL", "COMMISSION"):
            continue
        transaction = str(row.get("tranId"))
        match = trade_id, kind, currency
        if (
            not transaction.isdecimal()
            or (kind, transaction) in seen
            or expected.pop(match, None) != _decimal(row.get("income"))
        ):
            raise ProtectionBlocked("duplicate or conflicting protective income")
        seen.add((kind, transaction))
    if any(expected.values()) or not seen:
        raise IncomePending("protective income not yet confirmed")
    return {
        "symbol": trade["symbol"],
        "fills": len(ids),
        "income_rows": len(seen),
        "pnl_usdt": str(pnl),
        "fees": {k: str(v) for k, v in fees.items()},
    }
