"""Single-writer protection journal for one-way positions. Persist write intent before sending.

A close-all stop tracks partial reductions without a cancel/replace gap. A new position
requires a new entry id. The caller supplies reconciled ledger quantities independently
of the exchange readback. Never infer ownership from a symbol or a name prefix.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Protocol

from beidou_live.state import StateStore
from beidou_shared.types import InstrumentRules, Position


class ProtectionBlocked(RuntimeError):
    """Latch a handoff; do not submit another entry or repeat an ambiguous request."""


@dataclass(frozen=True)
class Stop:
    symbol: str
    side: str
    trigger: str
    client_id: str

    def params(self) -> dict[str, str]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "positionSide": "BOTH",
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "workingType": "MARK_PRICE",
            "closePosition": "true",
            "triggerPrice": self.trigger,
            "clientAlgoId": self.client_id,
            "priceProtect": "false",
        }


def _check_liquidation(p: Position, trigger: Decimal) -> None:
    # Cross-margin liquidation can move even if this symbol's own position is unchanged.
    if p.liquidation_price is None:
        return
    liq = Decimal(str(p.liquidation_price))
    if not liq.is_finite() or liq < 0 or (liq and (trigger <= liq if p.qty > 0 else trigger >= liq)):
        raise ProtectionBlocked(f"{p.symbol} stop does not precede liquidation")


def plan_stop(
    p: Position, rule: InstrumentRules, entry_id: str, sigma: Decimal, *, units: Decimal, distance_cap: Decimal
) -> Stop:
    """Explicit research scenario. Round toward entry and reject already breached triggers."""
    qty, entry, mark = (Decimal(str(x)) for x in (p.qty, p.entry_price, p.mark_price))
    tick = rule.tick_size
    if (
        not entry_id
        or p.symbol != rule.symbol
        or not rule.tradable
        or rule.quote_asset != "USDT"
        or not qty.is_finite()
        or not qty
        or not all(x.is_finite() and x > 0 for x in (entry, mark, sigma, tick, units, distance_cap))
        or distance_cap >= 1
    ):
        raise ProtectionBlocked("invalid stop inputs")
    long = qty > 0
    move = min(units * sigma, distance_cap)
    raw = entry * (1 - move if long else 1 + move)
    trigger = (raw / tick).to_integral_value(rounding=ROUND_CEILING if long else ROUND_FLOOR) * tick
    if not (0 < trigger < min(mark, entry) if long else trigger > max(mark, entry)):
        raise ProtectionBlocked("stop crossed or below tick precision")
    _check_liquidation(p, trigger)
    side = "SELL" if long else "BUY"
    key = hashlib.sha256(f"{entry_id}|{p.symbol}|{side}".encode()).hexdigest()[:28]
    return Stop(p.symbol, side, format(trigger.normalize(), "f"), "bdsl-" + key)


class Book(Protocol):
    async def read(self) -> list[Stop]: ...
    async def create(self, stop: Stop) -> None: ...
    async def cancel(self, stop: Stop) -> None: ...


class Protection:
    def __init__(self, path: Path, book: Book):
        self.path, self.book = path, book

    def load(self) -> tuple[dict[str, Stop], dict[str, Stop]]:
        if not self.path.exists():
            return {}, {}

        def decode(rows: list[dict[str, str]]) -> dict[str, Stop]:
            data = {row["symbol"]: Stop(**row) for row in rows}
            if len(data) != len(rows) or len({s.client_id for s in data.values()}) != len(data):
                raise ProtectionBlocked("duplicate protection journal")
            return data

        data = json.loads(self.path.read_bytes())
        return decode(data["before"]), decode(data["after"])

    def save(self, before: dict[str, Stop], after: dict[str, Stop]) -> None:
        StateStore._atomic_write(
            self.path,
            json.dumps(
                {"before": [asdict(s) for s in before.values()], "after": [asdict(s) for s in after.values()]},
                sort_keys=True,
            ),
        )

    async def snapshot(self) -> dict[str, Stop]:
        rows = await self.book.read()
        data = {s.symbol: s for s in rows}
        if len(data) != len(rows) or len({s.client_id for s in rows}) != len(rows):
            raise ProtectionBlocked("duplicate conditional orders")
        return data

    async def verify(self, positions: dict[str, Position], ledger: dict[str, Decimal]) -> dict[str, Stop]:
        before, after = self.load()
        actual = await self.snapshot()
        if actual != after:
            raise ProtectionBlocked("missing, modified, unknown or pending protection")
        self.check_coverage(actual, positions, ledger)
        if before != after:
            self.save(after, after)
        return actual

    @staticmethod
    def check_coverage(actual: dict[str, Stop], positions: dict[str, Position], ledger: dict[str, Decimal]) -> None:
        if set(actual) != set(positions) or set(actual) != set(ledger):
            raise ProtectionBlocked("stop coverage mismatch")
        for symbol, p in positions.items():
            s = actual[symbol]
            mark = Decimal(str(p.mark_price))
            price = Decimal(s.trigger)
            qty = Decimal(str(p.qty))
            if (
                symbol != p.symbol
                or not qty.is_finite()
                or not qty
                or qty != ledger[symbol]
                or s.side != ("SELL" if qty > 0 else "BUY")
                or not mark.is_finite()
                or mark <= 0
                or not price.is_finite()
                or price <= 0
                or (price >= mark if qty > 0 else price <= mark)
            ):
                raise ProtectionBlocked("position mismatch or stop trigger reached")
            _check_liquidation(p, price)

    async def after_fill(
        self, symbol: str, positions: dict[str, Position], ledger: dict[str, Decimal], new_stop: Stop | None = None
    ) -> None:
        """One confirmed transition under the account lock. No write for same-side resize."""
        before, after = self.load()
        if before != after or await self.snapshot() != before:
            raise ProtectionBlocked("pending or foreign order; reconcile first")
        if {s: Decimal(str(p.qty)) for s, p in positions.items()} != ledger or any(
            s != p.symbol or not ledger[s].is_finite() or not ledger[s] for s, p in positions.items()
        ):
            raise ProtectionBlocked("unreconciled fill")
        target = before.copy()
        if symbol not in positions and symbol in before:
            target.pop(symbol)
        elif symbol in positions and symbol not in before:
            if new_stop is None or new_stop.symbol != symbol or not new_stop.client_id.startswith("bdsl-"):
                raise ProtectionBlocked("need entry-specific protection")
            target[symbol] = new_stop
        elif new_stop is not None:
            raise ProtectionBlocked("do not replace a live stop on resize")
        if set(target) != set(positions):
            raise ProtectionBlocked("unexpected position transition")
        for key, stop in target.items():
            mark = Decimal(str(positions[key].mark_price))
            price = Decimal(stop.trigger)
            if (
                stop.side != ("SELL" if ledger[key] > 0 else "BUY")
                or not mark.is_finite()
                or mark <= 0
                or not price.is_finite()
                or price <= 0
                or (price >= mark if ledger[key] > 0 else price <= mark)
            ):
                raise ProtectionBlocked("position reversal or stop already triggered")
        if before != target:
            self.save(before, target)
            if symbol in target:
                await self.book.create(target[symbol])
            else:
                await self.book.cancel(before[symbol])
        await self.verify(positions, ledger)
