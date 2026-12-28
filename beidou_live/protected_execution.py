"""Protected ordinary execution and conditional-fill reconciliation."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from beidou_live.attribution import strategy_shares
from beidou_live.conditional_orders import MainnetStopBook, TestnetStopBook
from beidou_live.demo_recovery import matches_ack
from beidou_live.engine import LiveEngine, daily_vol_from_annual
from beidou_live.execution import ExecutionReport
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.protection import Protection, ProtectionBlocked, Stop, plan_stop
from beidou_live.rebalancer import PlannedOrder
from beidou_shared.async_reads import gather_reads
from beidou_shared.types import OrderAck, Position, Side


class ProtectedExecution(LiveEngine):
    _native_book: TestnetStopBook | MainnetStopBook | None = None
    _stop_units = Decimal(6)
    _stop_distance_cap = Decimal(".20")
    _protection_failure = "PAPER_PROTECTION_UNRESOLVED"

    def _continuous_protection_terms(self) -> tuple[str, ...]:
        return ("native" if self._native_book else "local", str(self._stop_units), str(self._stop_distance_cap))

    def _freeze_after_protective_exit(self) -> None:
        self._freeze_increases("PAPER_STOP_FILLED_FREEZE")

    protection: Protection

    def ledger(self, rows: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Decimal]:
        qty: dict[str, Decimal] = {}
        ids = set()
        if rows is None:
            rows = self.store.read_jsonl(self.store.trades_path)
        for t in rows:
            key = t["client_order_id"]
            if not isinstance(key, str) or not key or key in ids or t["side"] not in ("BUY", "SELL"):
                raise ProtectionBlocked("unresolved or duplicate execution")
            ids.add(key)
            executed = t.get("executed_qty")
            filled = Decimal(str(executed)) if executed is not None else Decimal(0)
            terminal = t.get("venue_status") in {"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"}
            if not filled.is_finite() or filled < 0:
                raise ProtectionBlocked("invalid ledger quantity")
            if not filled and (
                (t["status"] == "REJECTED" and t.get("venue_status") in (None, "REJECTED"))
                or (t["status"] == "CANCELED" and terminal)
            ):
                continue
            if not filled or not (t["status"] == "FILLED" or (t["status"] == "PARTIAL" and terminal)):
                raise ProtectionBlocked("unresolved execution in protection ledger")
            sym = t["symbol"]
            qty[sym] = qty.get(sym, Decimal(0)) + filled * (1 if t["side"] == "BUY" else -1)
        return {k: v for k, v in qty.items() if v}

    async def _read_protective_ack(
        self, stop: Stop, quantity_before: Decimal, account_quantity: Decimal, position_quantity: Decimal
    ) -> OrderAck | None:
        if self._native_book is None:
            return await self.venue.query_order(stop.symbol, stop.client_id)
        receipt = await self._native_book.read_execution(
            stop,
            position_before=quantity_before,
            account_position=account_quantity,
            position_readback=position_quantity,
        )
        return OrderAck(
            stop.symbol,
            stop.client_id,
            receipt.order_id,
            Side(stop.side),
            receipt.order_status,
            receipt.filled_quantity,
            float(receipt.average_fill_price),
            True,
            {
                "native_execution": {
                    "trade_ids": list(receipt.trade_ids),
                    "fill_income": receipt.fill_income,
                    "realized_pnl_usdt": str(receipt.realized_pnl_usdt),
                    "commissions": {asset: str(value) for asset, value in receipt.commissions.items()},
                }
            },
        )

    async def _reconcile_protective_exits(
        self,
        positions: dict[str, Position],
        ledger: dict[str, Decimal],
        rows: Sequence[Mapping[str, Any]],
        account_positions: dict[str, Position] | None,
    ) -> None:
        before, expected = self.protection.load()
        actual = await self.protection.snapshot()
        if actual == expected:
            self.protection.check_coverage(actual, positions, ledger)
            if before != expected:
                self.protection.save(expected, expected)
            return
        if before != expected or any(expected.get(symbol) != stop for symbol, stop in actual.items()):
            raise ProtectionBlocked("unresolved journal or unexpected conditional order")
        if account_positions is None:
            account_positions = (await self.venue.account()).positions
        account_quantities = {s: Decimal(str(p.qty)) for s, p in account_positions.items()}
        position_quantities = {s: Decimal(str(p.qty)) for s, p in positions.items()}
        if account_quantities != position_quantities:
            raise ProtectionBlocked("account and position reads disagree")

        remaining = dict(ledger)
        logged = {row["client_order_id"]: row for row in rows}
        used_order_ids = {(row["symbol"], row.get("order_id")) for row in rows if row.get("order_id")}
        new_rows = []
        uncovered = set()
        for symbol in sorted(expected.keys() - actual.keys()):
            stop = expected[symbol]
            quantity = ledger.get(symbol, Decimal(0))
            existing = logged.get(stop.client_id)
            if existing is not None:
                if existing.get("protective_exit") is not True or existing["symbol"] != symbol:
                    raise ProtectionBlocked("conditional order id conflicts with a previous trade")
                quantity -= Decimal(str(existing["executed_qty"])) * Side(stop.side).sign
            ack = await self._read_protective_ack(
                stop,
                quantity,
                account_quantities.get(symbol, Decimal(0)),
                position_quantities.get(symbol, Decimal(0)),
            )
            if (
                ack is None
                or ack.status not in {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"}
                or (ack.symbol, ack.client_order_id, ack.side.value) != (symbol, stop.client_id, stop.side)
                or not ack.reduce_only
                or not ack.order_id
                or not ack.executed_qty.is_finite()
                or ack.executed_qty <= 0
                or not math.isfinite(ack.avg_price)
                or ack.avg_price <= 0
            ):
                raise ProtectionBlocked("protective exit has no verified terminal fill")

            delta = ack.executed_qty * ack.side.sign
            native_evidence = ack.raw.get("native_execution")
            if existing is not None:
                if not matches_ack(existing, ack) or existing.get("native_execution") != native_evidence:
                    raise ProtectionBlocked("protective exit receipt conflicts with recorded fill")
            elif (symbol, ack.order_id) in used_order_ids:
                raise ProtectionBlocked("protective exit order id already recorded")
            used_order_ids.add((symbol, ack.order_id))

            residual = quantity + delta
            if quantity * delta >= 0 or abs(delta) > abs(quantity) or (residual and ack.status == "FILLED"):
                raise ProtectionBlocked("protective fill cannot explain the position change")
            if residual:
                remaining[symbol] = residual
                uncovered.add(symbol)
            else:
                remaining.pop(symbol, None)
            if existing is None:
                new_rows.append(
                    {
                        "symbol": symbol,
                        "client_order_id": stop.client_id,
                        "order_id": ack.order_id,
                        "side": stop.side,
                        "reduce_only": True,
                        "executed_qty": str(ack.executed_qty),
                        "avg_price": ack.avg_price,
                        "venue_status": ack.status,
                        "status": "PARTIAL" if residual else "FILLED",
                        "protective_exit": True,
                        **({"native_execution": native_evidence} if native_evidence is not None else {}),
                        "close_shares": strategy_shares(
                            self.state.last_contributions, self.config.strategy_weights, symbol
                        ),
                    }
                )

        if remaining != position_quantities:
            raise ProtectionBlocked("protective receipts do not reconcile all positions")
        self.protection.check_coverage(
            actual,
            {s: p for s, p in positions.items() if s not in uncovered},
            {s: qty for s, qty in remaining.items() if s not in uncovered},
        )
        # Freeze first. If interrupted while appending fills, the next start can verify
        # each prior append against its original receipt before finalizing the stop journal.
        self._freeze_after_protective_exit()
        for row in new_rows:
            self.store.append_trade(row)
            self._own_orders = None
        if uncovered:
            for symbol in sorted(uncovered):
                self.store.append_mainnet_handoff(
                    {
                        "stage": "unprotected-residual",
                        "symbol": symbol,
                        "quantity": str(remaining[symbol]),
                        "client_id": expected[symbol].client_id,
                        "checked_ms": self.venue_now_ms(),
                    }
                )
            raise ProtectionBlocked("terminal partial stop fill left an unprotected position")
        self.protection.save(actual, actual)

    async def _sync_protection(self, order: PlannedOrder | None = None, record: dict[str, Any] | None = None) -> None:
        try:
            rows = self.store.read_jsonl(self.store.trades_path)
            ledger = self.ledger(rows)
            account_positions = None
            if self._native_book is None:
                pos = await self.venue.positions()
            else:
                # As in take_snapshot, compare both reads before touching the stop journal.
                account, pos = await gather_reads(self.venue.account(), self.venue.positions())
                # The earlier fill check already succeeded. A transient empty read here can
                # still strand a new open before its stop. Require exact ledger agreement.
                if (
                    self._resident
                    and order is not None
                    and not order.reduce_only
                    and order.symbol in ledger
                    and (order.symbol not in pos or order.symbol not in account.positions)
                    and rows[-1].get("client_order_id") == order.client_order_id
                    and ledger[order.symbol] == order.side.sign * Decimal(str(rows[-1]["executed_qty"]))
                ):
                    prior = {s: q for s, q in ledger.items() if s != order.symbol}
                    if all(
                        {s: Decimal(str(p.qty)) for s, p in book.items()} in (prior, ledger)
                        for book in (account.positions, pos)
                    ):
                        await self.clock.sleep(0.25)
                        account, pos = await gather_reads(self.venue.account(), self.venue.positions())
                        if {s: Decimal(str(p.qty)) for s, p in pos.items()} != ledger:
                            raise ProtectionBlocked("fresh opening position still differs from ledger")
                account_positions = account.positions
                if {s: p.qty for s, p in account_positions.items()} != {s: p.qty for s, p in pos.items()}:
                    raise ProtectionBlocked("account and position reads disagree")
            if order is None:
                await self._reconcile_protective_exits(pos, ledger, rows, account_positions)
            else:
                stop = None
                old, _ = self.protection.load()
                sym = order.symbol
                if sym in pos and sym not in old:
                    sigma = daily_vol_from_annual((record or {}).get("asset_vol", {})).get(sym, 0)
                    # Initial distance is entry-based. A same-side resize keeps the close-all stop.
                    stop = plan_stop(
                        pos[sym],
                        self.rules[sym],
                        order.client_order_id,
                        Decimal(str(sigma)),
                        units=self._stop_units,
                        distance_cap=self._stop_distance_cap,
                    )
                await self.protection.after_fill(sym, pos, ledger, stop)
                # Only an opening fill has an independent entry-price reference.
                # Check after the exchange confirms the stop, even for a partial fill.
                if self._resident and stop is not None:
                    fill = rows[-1]
                    average = Decimal(str(fill.get("avg_price")))
                    entry_price = Decimal(str(pos[sym].entry_price))
                    if (
                        fill.get("client_order_id") != order.client_order_id
                        or not average.is_finite()
                        or average <= 0
                        or abs(average - entry_price) >= self.rules[sym].tick_size
                    ):
                        self._latch_mainnet_pilot("MAINNET_ENTRY_PRICE_MISMATCH")
                        self.store.append_mainnet_handoff(
                            {
                                "stage": "opening-price-review",
                                "symbol": sym,
                                "client_order_id": order.client_order_id,
                                "reported_average": str(average),
                                "position_entry": str(entry_price),
                                "stop_confirmed": True,
                            }
                        )
                        raise ProtectionBlocked("opening fill price requires reconciliation")
                if record is not None:
                    audit: dict[str, Any] = {"symbol": sym, "count": len(pos)}
                    retained = old.get(sym)
                    if sym in pos and retained is not None:
                        entry = Decimal(str(pos[sym].entry_price))
                        if not entry.is_finite() or entry <= 0:
                            raise ProtectionBlocked("invalid average entry after resize")
                        distance = (entry - Decimal(retained.trigger)) / entry
                        if pos[sym].qty < 0:
                            distance = -distance
                        audit.update(
                            retained_trigger=retained.trigger,
                            average_entry=str(entry),
                            adverse_distance=str(distance),
                            beyond_initial_cap=distance > self._stop_distance_cap,
                        )
                    record.setdefault("protection_audits", []).append(audit)
        except Exception as exc:
            self._latch_mainnet_pilot(self._protection_failure)
            raise MainnetExecutionBlocked("protection requires reconciliation") from exc

    async def _check_mainnet_open_orders(self, *, ordinary: Sequence[OrderAck] | None = None) -> None:
        try:
            await super()._check_mainnet_open_orders(ordinary=ordinary)
        except MainnetExecutionBlocked:
            self._latch_mainnet_pilot(self._protection_failure)
            raise
        await self._sync_protection()

    async def _ingest_income(
        self, bar_open_ms: int, equity: float, *, balance_read_from_ms: int | None = None
    ) -> dict[str, Any]:
        await self._check_mainnet_open_orders()
        return await super()._ingest_income(bar_open_ms, equity, balance_read_from_ms=balance_read_from_ms)

    async def _submit_mainnet_order(
        self,
        order: PlannedOrder,
        qty_before: float,
        record: dict[str, Any],
        *,
        bar_open_ms: int | None,
        decision_closes: Mapping[str, float],
    ) -> ExecutionReport | None:
        await self._check_mainnet_open_orders()
        if self.state.mainnet_pilot_stop and (bar_open_ms is not None or not order.reduce_only):
            raise MainnetExecutionBlocked("protection stop is still latched")
        if not order.reduce_only and self.state.continuous_freeze:
            raise MainnetExecutionBlocked("risk frozen before submission")
        if self.ledger().get(order.symbol, Decimal(0)) != Decimal(str(qty_before)):
            raise MainnetExecutionBlocked("planned quantity changed during protection reconciliation")
        report = await super()._submit_mainnet_order(
            order, qty_before, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes
        )
        if report and report.ack and report.ack.executed_qty:
            await self._protect_confirmed_fill(order, record)
        return report

    async def _protect_confirmed_fill(self, order: PlannedOrder, record: dict[str, Any]) -> None:
        await self._sync_protection(order, record)
