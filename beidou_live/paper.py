"""In-process paper venue: real market data in, simulated fills at the current mark price, no exchange writes.

Used by ``beidou live run --paper`` so the whole loop (targets -> plan ->
execute -> reconcile -> attribute -> report) can run 24h without credentials.
Marks come from the market-data feed's latest closed bars, so paper equity
tracks mainnet prices.  It is NOT a substitute for demo execution evidence.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Sequence
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

from beidou_live.state import StateStore, StateUnreadable
from beidou_shared.binance_rules import parse_exchange_info
from beidou_shared.types import (
    AccountState,
    InstrumentRules,
    OrderAck,
    OrderRequest,
    Position,
    Side,
    VenueError,
)


def paper_wallet_check(
    path: Path, attribution: Sequence[dict[str, Any]], watermark: int | None, *, funding_watermark: int | None = None
) -> str | None:
    data = json.loads(path.read_bytes())
    if data.get("legacy_income_gap") or "income" not in data or watermark is None:
        return "Paper 历史损益缺失或水位未确认"
    income = data["income"]
    event_keys = {str(row["tranId"]) for row in income}
    if len(event_keys) != len(income):
        return "Paper 收入事件有重复标识"
    # Funding settles on its own delayed window. Never treat already credited events as pending.
    if funding_watermark is not None and not 0 <= funding_watermark <= watermark:
        return "Paper 资金费水位与流水不一致"
    pending_rows = [
        row
        for row in income
        if int(row["time"])
        > (funding_watermark if row.get("incomeType") == "FUNDING_FEE" and funding_watermark is not None else watermark)
    ]
    credited = [str(json.loads(key)[0]) for record in attribution for key in record.get("venue_income_ids", [])]
    if len(credited) != len(set(credited)) or set(credited).intersection(str(row["tranId"]) for row in pending_rows):
        return "Paper 归因流水重复或与待入账流水重叠"
    pending = math.fsum(float(row["income"]) for row in pending_rows)
    ledger = math.fsum(
        float(row.get("total", 0.0)) + float((row.get("foreign") or {}).get("total", 0.0)) for row in attribution
    )
    delta = float(data["balance"]) - float(data["initial_balance"])
    if not math.isclose(delta, ledger + pending, abs_tol=1e-6, rel_tol=0.0):
        return f"Paper 钱包与归因及待入账流水有差额 {delta - ledger - pending:+.8f} USDT"
    return None


class PaperVenue:
    def __init__(
        self,
        *,
        rules: dict[str, InstrumentRules],
        balance: float = 10_000.0,
        fee_rate: float = 0.0005,
        state_path: Path | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._rules = dict(rules)
        self.balance = balance
        self.initial_balance = balance
        self.fee_rate = fee_rate
        self.prices: dict[str, float] = {}
        self.qty: dict[str, float] = {}
        self.entry: dict[str, float] = {}
        self.leverage: dict[str, int] = {}
        self.orders: dict[str, OrderAck] = {}
        self.income_log: list[dict[str, Any]] = []
        self.legacy_income_gap = False
        self._state_path = state_path
        self._now_ms = now_ms or (lambda: time.time_ns() // 1_000_000)
        self._income_read_through_ms = -1
        self._next_id = 1
        if state_path is not None and state_path.exists():
            self._load(state_path)

    @classmethod
    def from_exchange_info(cls, payload: dict[str, Any], **kwargs: Any) -> PaperVenue:
        return cls(rules=parse_exchange_info(payload), **kwargs)

    # --- persistence ----------------------------------------------------------
    def _load(self, path: Path) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise StateUnreadable(f"Paper venue state is unreadable: {path}") from exc
        if not isinstance(payload, dict) or not any(key in payload for key in ("balance", "qty")):
            raise StateUnreadable(f"Paper venue state lacks account fields: {path}")
        if "income" not in payload and payload.get("orders"):
            # Old Paper state did not persist income, so a missing historical event is unrecoverable here.
            self.legacy_income_gap = True
        self.legacy_income_gap = self.legacy_income_gap or bool(payload.get("legacy_income_gap"))
        self.income_log = list(payload.get("income", []))
        self.leverage = {name: int(value) for name, value in payload.get("leverage", {}).items()}
        self.balance = float(payload.get("balance", self.balance))
        self.initial_balance = float(payload.get("initial_balance", self.balance))
        if not math.isfinite(self.balance) or not math.isfinite(self.initial_balance):
            raise StateUnreadable(f"Paper venue balance is non-finite: {path}")
        self.qty = {
            symbol: self._restore_quantity(symbol, float(qty)) for symbol, qty in payload.get("qty", {}).items()
        }
        self.entry = {k: float(v) for k, v in payload.get("entry", {}).items()}
        self.prices = {k: float(v) for k, v in payload.get("prices", {}).items()}
        self._next_id = int(payload.get("next_id", 1))
        self.orders = {
            k: OrderAck(**{**v, "side": Side(v["side"]), "executed_qty": Decimal(str(v["executed_qty"]))})
            for k, v in payload.get("orders", {}).items()
        }

    def _restore_quantity(self, symbol: str, quantity: float) -> float:
        """Old Paper files may contain round-off from adding binary floats."""
        rule = self._rules.get(symbol)
        if rule is None or rule.step_size <= 0 or not math.isfinite(quantity):
            return quantity
        units = Decimal(str(quantity)) / rule.step_size
        nearest = units.to_integral_value()
        if abs(units - nearest) <= Decimal("1e-9"):
            return float(nearest * rule.step_size)
        return quantity

    def save(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "balance": self.balance,
            "initial_balance": self.initial_balance,
            "qty": self.qty,
            "entry": self.entry,
            "prices": self.prices,
            "next_id": self._next_id,
            "income": self.income_log,
            "leverage": self.leverage,
            "legacy_income_gap": self.legacy_income_gap,
            "orders": {
                k: {
                    "symbol": a.symbol,
                    "client_order_id": a.client_order_id,
                    "order_id": a.order_id,
                    "side": a.side.value,
                    "status": a.status,
                    "executed_qty": str(a.executed_qty),
                    "avg_price": a.avg_price,
                    "reduce_only": a.reduce_only,
                }
                for k, a in list(self.orders.items())[-2000:]
            },
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        StateStore._atomic_write(self._state_path, json.dumps(payload, indent=2, sort_keys=True))

    # --- marks ----------------------------------------------------------------
    def mark(self, prices: dict[str, float]) -> None:
        self.prices.update({k: float(v) for k, v in prices.items() if v})

    def _unrealized(self, symbol: str) -> float:
        qty = self.qty.get(symbol, 0.0)
        return 0.0 if qty == 0.0 else qty * (self.prices.get(symbol, self.entry[symbol]) - self.entry[symbol])

    # --- Venue protocol --------------------------------------------------------
    async def rules(self) -> dict[str, InstrumentRules]:
        return dict(self._rules)

    async def account(self) -> AccountState:
        positions = await self.positions()
        unrealized = sum(p.unrealized_pnl for p in positions.values())
        margin = sum(abs(p.notional) / max(self.leverage.get(p.symbol, 1), 1) for p in positions.values())
        # A paper account holds nothing but USDT, so all of its equity is the USDT slice.  Left as None it
        # would read as "unknown", and a gross cap on `usdt_equity` holds a book that cannot read it.
        equity = self.balance + unrealized
        return AccountState(self.balance, equity - margin, equity, positions, usdt_equity=equity)

    async def positions(self) -> dict[str, Position]:
        return {
            symbol: Position(
                symbol,
                qty,
                self.entry[symbol],
                self.prices.get(symbol, self.entry[symbol]),
                self._unrealized(symbol),
                self.leverage.get(symbol, 0),
            )
            for symbol, qty in self.qty.items()
            if qty != 0.0
        }

    async def mark_prices(self, symbols: Sequence[str]) -> dict[str, float]:
        return {symbol: self.prices[symbol] for symbol in symbols if symbol in self.prices}

    async def set_leverage(self, symbol: str, leverage: int) -> int:
        self.leverage[symbol] = leverage
        return leverage

    async def configured_leverage(self) -> dict[str, int]:
        return dict(self.leverage)

    async def has_open_algo_orders(self) -> bool:
        return False

    async def place_order(self, request: OrderRequest) -> OrderAck:
        if request.client_order_id in self.orders:
            raise VenueError("Duplicate clientOrderId", code=-4116)
        rule = self._rules.get(request.symbol)
        price = self.prices.get(request.symbol)
        if rule is None or price is None:
            raise VenueError(f"no rules/price for {request.symbol}", code=-1121)
        qty = request.quantity
        current = self.qty.get(request.symbol, 0.0)
        if request.reduce_only:
            if current == 0.0 or (current > 0) == (request.side is Side.BUY):
                raise VenueError("ReduceOnly Order is rejected", code=-2022)
            qty = min(qty, abs(Decimal(str(current))))
        elif Decimal(str(price)) * request.quantity < rule.min_notional:
            raise VenueError("Order's notional must be no smaller than minNotional", code=-4164)
        qty = qty.quantize(rule.step_size, rounding=ROUND_DOWN)
        ack = OrderAck(
            request.symbol,
            request.client_order_id,
            str(self._next_id),
            request.side,
            "FILLED",
            qty.quantize(rule.step_size, rounding=ROUND_DOWN),
            price,
            request.reduce_only,
        )
        previous_balance, previous_qty, previous_entry = self.balance, self.qty.copy(), self.entry.copy()
        previous_income_count = len(self.income_log)
        self._fill(request.symbol, float(qty) * request.side.sign, price)
        self.orders[request.client_order_id] = ack
        self._next_id += 1
        try:
            self.save()
        except Exception:
            self._next_id -= 1
            del self.orders[request.client_order_id]
            del self.income_log[previous_income_count:]
            self.balance, self.qty, self.entry = previous_balance, previous_qty, previous_entry
            raise
        return ack

    def _fill(self, symbol: str, signed_qty: float, price: float) -> None:
        current = self.qty.get(symbol, 0.0)
        # Keep venue-step arithmetic exact even when the exposed Position stores a float.
        new = float(Decimal(str(current)) + Decimal(str(signed_qty)))
        fee = abs(signed_qty) * price * self.fee_rate
        self.balance -= fee
        # A fill following a same-millisecond income read belongs to the next (start, end] window.
        stamp = max(self._now_ms(), self._income_read_through_ms + 1)
        fill_fields = {"symbol": symbol, "time": stamp, "asset": "USDT"}
        self.income_log.append(
            fill_fields | {"incomeType": "COMMISSION", "income": -fee, "tranId": f"{self._next_id}:fee"}
        )
        if current != 0.0 and (current > 0) != (signed_qty > 0):
            closed = min(abs(current), abs(signed_qty)) * (1 if current > 0 else -1)
            realized = closed * (price - self.entry[symbol])
            self.balance += realized
            self.income_log.append(
                fill_fields | {"incomeType": "REALIZED_PNL", "income": realized, "tranId": f"{self._next_id}:pnl"}
            )
        if abs(new) < 1e-12:
            self.qty.pop(symbol, None)
            self.entry.pop(symbol, None)
            return
        if current == 0.0 or (current > 0) != (new > 0):
            self.entry[symbol] = price
        elif abs(new) > abs(current):
            self.entry[symbol] = (self.entry[symbol] * abs(current) + price * abs(signed_qty)) / abs(new)
        self.qty[symbol] = new

    async def query_order(self, symbol: str, client_order_id: str) -> OrderAck | None:
        ack = self.orders.get(client_order_id)
        return ack if ack is not None and ack.symbol == symbol else None

    async def cancel_order(self, symbol: str, client_order_id: str) -> OrderAck | None:
        return None

    async def open_orders(self, symbol: str | None = None) -> list[OrderAck]:
        return []

    async def income(self, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        if end_ms <= self._now_ms():
            self._income_read_through_ms = max(self._income_read_through_ms, end_ms)
        return [dict(row) for row in self.income_log if start_ms < row["time"] <= end_ms]
