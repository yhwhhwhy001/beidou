"""Protected mainnet execution under the existing account lock and write approval."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_exchange.guard import GuardError
from beidou_live.conditional_orders import MainnetStopBook, StopRejected, verify_native_income
from beidou_live.engine import LiveConfig, LiveEngine, StopRequested
from beidou_live.execution import ExecutionReport
from beidou_live.mainnet_execution import MainnetExecutionBlocked, MainnetOrderIntent
from beidou_live.protected_execution import ProtectedExecution
from beidou_live.protection import Protection, ProtectionBlocked, Stop
from beidou_live.protective_income import review_exits
from beidou_live.rebalancer import PlannedOrder, flatten_orders
from beidou_live.reconciler import Snapshot
from beidou_live.state import StateStore
from beidou_shared.async_reads import gather_reads
from beidou_shared.submission import protective_readback_budget
from beidou_shared.types import OrderAck

MAINNET = "https://fapi.binance.com"
PROTECTION_SECONDS = 10


@dataclass(frozen=True)
class ProtectionPolicy:
    units: Decimal
    distance_cap: Decimal
    on_reject: str = "handoff"

    def __post_init__(self) -> None:
        if (
            not self.units.is_finite()
            or self.units <= 0
            or not self.distance_cap.is_finite()
            or not 0 < self.distance_cap < 1
            or self.on_reject not in ("handoff", "reduce_known_gap")
        ):
            raise ValueError("invalid explicit protection parameters")

    @classmethod
    def from_profile(cls, profile: Mapping[str, Any]) -> ProtectionPolicy | None:
        if "native_protection" not in profile:
            return None
        raw = profile["native_protection"]
        if not isinstance(raw, dict) or set(raw) != {"units", "distance_cap", "on_reject"}:
            raise ValueError("native_protection requires units, distance_cap and on_reject")
        try:
            return cls(Decimal(str(raw["units"])), Decimal(str(raw["distance_cap"])), raw["on_reject"])
        except InvalidOperation as exc:
            raise ValueError("invalid native_protection numeric setting") from exc


class MainnetProtectedEngine(ProtectedExecution):
    _protection_failure = "MAINNET_PROTECTION_UNRESOLVED"

    def __init__(
        self,
        config: LiveConfig,
        *,
        policy: ProtectionPolicy,
        venue: BinanceUsdmVenue,
        store: StateStore,
        **kwargs: Any,
    ) -> None:
        release = venue.rest_client.mainnet_release
        if release is None or config.account_gate is None or config.account_gate.host != "fapi.binance.com":
            raise ValueError("native protection requires the mainnet account guard")
        if not release.exit_only and (release.write_check is None or not config.mainnet_limits):
            raise ValueError("native protection requires a write approval and mainnet limits")
        self._release, self._policy = release, policy
        self._native_book = MainnetStopBook(
            venue.rest_client, self._check_active_release, self._check_exit_or_active_release
        )
        self.protection = Protection(store.directory / "stop-journal.json", self._native_book)
        self._stop_units, self._stop_distance_cap = policy.units, policy.distance_cap
        self._binance_venue = venue
        venue.require_liquidation_price = True
        super().__init__(config, venue=self._binance_venue, store=store, **kwargs)

    def _check_active_release(self) -> None:
        if self._release.exit_only or self._release.write_check is None:
            raise GuardError("an exit-only release cannot create native protection or start trading")
        self._release.write_check()

    def _check_exit_or_active_release(self) -> None:
        if not self._release.exit_only:
            self._check_active_release()

    async def startup(self) -> Snapshot:
        self._check_active_release()
        # Validate position mode before the base startup can write leverage.
        if await self._binance_venue.hedge_mode():
            raise MainnetExecutionBlocked("native protection requires one-way position mode")
        return await super().startup()

    async def run(
        self, cycles: int | None = None, *, immediate: bool = False, stop: StopRequested | None = None
    ) -> int:
        try:
            return await super().run(cycles, immediate=immediate, stop=stop)
        finally:
            # A failed read must not replace the original stop or authorize a new submission.
            if self.state.mainnet_pilot_stop and self.state.venue_host == "fapi.binance.com":
                try:
                    async with asyncio.timeout(55):
                        await review_exits(self.store, self.clock, self.venue_now_ms, self.audit_protective_income)
                except Exception as error:
                    logging.getLogger(__name__).error("protective income review incomplete: %s", type(error).__name__)
                    self.store.append_mainnet_handoff(
                        {
                            "stage": "protective-income-interrupted",
                            "failure": type(error).__name__,
                            "checked_ms": self.clock.now_ms(),
                        }
                    )

    def _freeze_after_protective_exit(self) -> None:
        self._latch_mainnet_pilot("MAINNET_PROTECTION_TRIGGERED")

    async def audit_protective_income(self, client_id: str, start_ms: int, end_ms: int) -> dict[str, Any]:
        """Read-only after a trigger. No journal changes, automatic release or position actions."""
        if not client_id or not 0 < start_ms <= end_ms < start_ms + 86_400_000:
            raise MainnetExecutionBlocked("expected a protective id and a window within one day")
        trades = self.store.read_jsonl(self.store.trades_path)
        matches = [t for t in trades if t.get("client_order_id") == client_id]
        if len(matches) != 1:
            raise MainnetExecutionBlocked("protective exit missing or ambiguous")
        rows = await self._binance_venue.rest_client.get(
            "/fapi/v1/income", {"startTime": start_ms, "endTime": end_ms, "limit": 1000}, signed=True
        )
        receipt = verify_native_income(matches[0], rows)
        ids = matches[0]["native_execution"]["fill_income"]
        for row in rows:
            if (
                row.get("symbol") == matches[0]["symbol"]
                and str(row.get("tradeId")) in ids
                and row.get("incomeType") in ("REALIZED_PNL", "COMMISSION")
            ):
                stamp = row.get("time")
                if type(stamp) is not int or not start_ms <= stamp <= end_ms:
                    raise ProtectionBlocked("protective income outside its requested window")
        return receipt

    async def _check_mainnet_open_orders(self, *, ordinary: Sequence[OrderAck] | None = None) -> None:
        try:
            if ordinary is None:
                ordinary, hedged = await gather_reads(self.venue.open_orders(), self._binance_venue.hedge_mode())
            else:
                hedged = await self._binance_venue.hedge_mode()
            if ordinary or hedged:
                raise MainnetExecutionBlocked("ordinary open order or incompatible position mode")
        except Exception as error:
            self._latch_mainnet_pilot(self._protection_failure)
            raise MainnetExecutionBlocked("ordinary orders or position mode unverified") from error
        await self._sync_protection()

    async def _check_flatten_order_books(self, before: Mapping[str, Any]) -> None:
        if before["ordinary_open_orders"]:
            raise MainnetExecutionBlocked("emergency exit cannot take ownership of ordinary orders")
        self._check_exit_or_active_release()
        await self._check_mainnet_open_orders()

    async def _readback_attended_pilot(self, record: dict[str, Any]) -> None:
        await super()._readback_attended_pilot(record)
        record["pilot_readback"]["conditional_orders"] = len(self.protection.load()[1])

    async def _intent_agrees(self, intent: MainnetOrderIntent, ack: OrderAck | None) -> bool:
        with protective_readback_budget(PROTECTION_SECONDS):
            return await super()._intent_agrees(intent, ack)

    def _check_entry_release(self) -> None:
        self._check_active_release()

    async def _place(self, order: PlannedOrder, *, before_submit: Callable[[], None] | None = None) -> ExecutionReport:
        def authorized_submit() -> None:
            if order.reduce_only:
                self._check_exit_or_active_release()
            else:
                self._check_entry_release()
            if before_submit is not None:
                before_submit()

        return await super()._place(order, before_submit=authorized_submit)

    async def _protect_confirmed_fill(self, order: PlannedOrder, record: dict[str, Any]) -> None:
        try:
            with protective_readback_budget(PROTECTION_SECONDS):
                async with asyncio.timeout(PROTECTION_SECONDS):
                    # The separate timing window applies only after the ordinary fill was confirmed.
                    # This method only reads and writes its own close-all stop.
                    await self._sync_protection(order, record)
                    await self._sync_protection()
        except (MainnetExecutionBlocked, TimeoutError) as error:
            self._latch_mainnet_pilot(self._protection_failure)
            with protective_readback_budget(PROTECTION_SECONDS):
                handoff = await self._mainnet_handoff("native-protection-unverified")
            rejected = error.__cause__
            if isinstance(rejected, StopRejected):
                handoff["rejected_stop"] = {"client_id": rejected.stop.client_id, "code": rejected.code}
            self.store.append_mainnet_handoff({**handoff, "affected_symbol": order.symbol})
            if isinstance(rejected, StopRejected) and self._policy.on_reject == "reduce_known_gap":
                await self.reduce_after_confirmed_stop_rejection(order.symbol)
                raise MainnetExecutionBlocked(
                    "protective stop rejected; approved reduce-only recovery completed"
                ) from error
            raise MainnetExecutionBlocked("stop coverage unverified after ordinary fill") from error

    async def reduce_after_confirmed_stop_rejection(self, symbol: str) -> ExecutionReport:
        """Explicit recovery rehearsal for one known exit after a deterministic stop rejection."""
        self._check_exit_or_active_release()
        if self.state.mainnet_pilot_stop != self._protection_failure or self.state.mainnet_order_intent:
            raise MainnetExecutionBlocked("recovery requires a latched protection failure and no unresolved order")
        before, target = self.protection.load()
        pending = target.get(symbol)
        if pending is None or symbol in before or target != (before | {symbol: pending}):
            raise MainnetExecutionBlocked("recovery requires a single unprotected addition")
        events = self.store.read_jsonl(self.store.mainnet_handoff_path)
        failure = next((row for row in reversed(events) if row.get("stage") == "native-protection-unverified"), {})
        rejected = failure.get("rejected_stop", {})
        if (
            failure.get("affected_symbol") != symbol
            or rejected.get("client_id") != pending.client_id
            or rejected.get("code") not in (-2021, -1111)
        ):
            raise MainnetExecutionBlocked("no definitive rejection of this stop was recorded")
        with protective_readback_budget(PROTECTION_SECONDS):
            async with asyncio.timeout(PROTECTION_SECONDS):
                return await self._reduce_confirmed_gap(symbol, before)

    async def _reduce_confirmed_gap(self, symbol: str, before: dict[str, Stop]) -> ExecutionReport:
        if await self._binance_venue.hedge_mode() or await self.venue.open_orders():
            raise MainnetExecutionBlocked("recovery refuses incompatible position mode or ordinary orders")
        positions = await self.venue.positions()
        ledger = self.ledger()
        account = await self.venue.account()
        if (
            set(positions) != set(ledger)
            or {s: Decimal(str(p.qty)) for s, p in positions.items()} != ledger
            or {s: Decimal(str(p.qty)) for s, p in account.positions.items()} != ledger
            or symbol not in positions
            or await self.protection.snapshot() != before
        ):
            raise MainnetExecutionBlocked("recovery could not reconcile the known exposure and conditional orders")
        self.protection.check_coverage(
            before,
            {s: p for s, p in positions.items() if s != symbol},
            {s: q for s, q in ledger.items() if s != symbol},
        )
        self._check_exit_or_active_release()
        self.rules = await self.venue.rules()
        orders = flatten_orders({symbol: positions[symbol]}, self.rules, self.clock.now_ms())
        if len(orders) != 1 or not orders[0].reduce_only or orders[0].quantity != abs(ledger[symbol]):
            raise MainnetExecutionBlocked("recovery cannot close the exact confirmed quantity")
        (order,) = orders
        self._check_exit_or_active_release()
        report = await LiveEngine._submit_mainnet_order(
            self, order, positions[symbol].qty, {}, bar_open_ms=None, decision_closes={}
        )
        if report is None or report.status != "FILLED":
            raise MainnetExecutionBlocked("recovery exit is incomplete; protection remains latched")
        remaining = await self.venue.positions()
        account_remaining = (await self.venue.account()).positions
        actual = await self.protection.snapshot()
        if (
            actual != before
            or symbol in remaining
            or {s: p.qty for s, p in remaining.items()} != {s: p.qty for s, p in account_remaining.items()}
        ):
            raise MainnetExecutionBlocked("recovery did not reconcile the final position and stop book")
        self.protection.check_coverage(actual, remaining, self.ledger())
        self.protection.save(before, before)
        self.store.append_mainnet_handoff({"stage": "confirmed-stop-rejection-exit", "affected_symbol": symbol})
        return report
