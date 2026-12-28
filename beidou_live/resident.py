"""Protected hourly loop with inter-bar risk checks. Production requires a distinct single-use grant."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from beidou_exchange.binance_usdm.rest_client import ENTRY_WEIGHT_LIMIT, USED_WEIGHT_WARN
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_exchange.guard import GuardError, mainnet_refusal
from beidou_live.engine import LiveConfig, kill_switch_engaged
from beidou_live.execution import ExecutionReport
from beidou_live.mainnet_approval import MainnetApproval
from beidou_live.mainnet_execution import MainnetExecutionBlocked, MainnetLimits
from beidou_live.mainnet_protection import MainnetProtectedEngine
from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot, take_snapshot
from beidou_shared.network_evidence import capture_network, network_readings
from beidou_shared.submission import monitor_connections

# Reserve time for entry reconciliation and a protective order. No extension of the grant.
ENTRY_RESERVE_SECONDS = 120
MONITOR_TIMEOUT_SECONDS = 60
MONITOR_WARNING_SECONDS = 15
# Measured request mix in test_resident_quota: 190 per preflight + 191 to submit
# + 152 through confirmed native protection. Round up and leave room for final reads.
PRE_WRITE_WEIGHT = 420
PROTECTED_LEG_WEIGHT = 600
FINAL_READ_WEIGHT = 100
MIN_ENTRY_MS = 15000


class _EntryDeferred(Exception):
    """A local refusal before saving an intent. Never catch an ambiguous submission."""


def resident_budget(payload: dict[str, Any], config: LiveConfig, limits: MainnetLimits) -> MainnetLimits:
    rule = payload.get("resident")
    refresh = config.universe_refresh
    field = "selection" if refresh else "symbols"
    if limits.equity_based:
        if (
            rule != {"selection": "daily", "risk": "equity"}
            or not refresh
            or config.universe_pinned
            or not config.universe
            or len(set(config.universe)) != len(config.universe)
            or payload.get("pool", {}).get("refresh") != "daily"
            or config.interval != "1h"
            or config.leverage_mode != "by_vol"
            or config.expect_multi_assets
            or config.guards.max_gross_denominator != "usdt_equity"
            or (config.leverage_hysteresis, config.leverage_daily_changes, max(config.leverage_tiers)) != (24, 10, 15)
            or (
                config.portfolio.vol_target,
                config.guards.max_gross,
                config.guards.max_weight,
                config.guards.daily_loss_pause,
            )
            != (0.5, 2.0, 0.15, -0.1)
            or (
                config.exits.stop_loss,
                config.exits.take_profit,
                config.exits.trailing_activate,
                config.exits.trailing_stop,
            )
            != (6.0, 6.0, 3.0, 2.0)
            or payload.get("native_protection")
            != {"units": "6", "distance_cap": "0.20", "on_reject": "reduce_known_gap"}
        ):
            raise ValueError("equity resident requires the selected risk, exits and daily universe")
        limits.check_pilot_budget(None)
        return limits
    if not isinstance(rule, dict) or set(rule) != {"continuous_loss_usdt", field}:
        raise ValueError("resident needs a loss budget and either a daily selection policy or fixed symbols")
    if refresh and (config.universe_pinned or rule[field] != "daily"):
        raise ValueError("daily resident cannot override a pinned registry")
    try:
        loss = Decimal(str(rule["continuous_loss_usdt"]))
    except InvalidOperation as exc:
        raise ValueError("invalid resident loss budget") from exc
    if not loss.is_finite() or not 0 < loss < limits.principal_usdt:
        raise ValueError("resident loss budget must be positive and below principal")
    if (
        not config.universe
        or (not refresh and rule["symbols"] != list(config.universe))
        or len(set(config.universe)) != len(config.universe)
        or payload.get("pool", {}).get("refresh") != ("daily" if refresh else "never")
        or config.interval != "1h"
        or config.leverage_mode != "by_vol"
        or config.expect_multi_assets
        or (config.leverage_daily_changes and (config.leverage_hysteresis, config.leverage_daily_changes) != (24, 5))
        or not all(math.isfinite(x) and x > 0 for x in (config.exits.stop_loss, config.exits.take_profit))
        or not limits.planned_gross_usdt
    ):
        raise ValueError("resident requires approved selection, hourly exits, single asset and by-vol leverage")
    return replace(limits, continuous_loss_usdt=loss)


@dataclass(frozen=True)
class ResidentLaunch:
    approval: MainnetApproval
    receipt: Path
    key_digest: str
    equity_cap: float | None
    selection_digest: str = ""

    def __post_init__(self) -> None:
        if self.approval.expires - self.approval.starts > timedelta(days=30):
            raise GuardError("resident approval cannot exceed 30 days")

    def seconds_left(self) -> float:
        return (self.approval.expires - datetime.now(UTC)).total_seconds()

    def verify(self, venue: BinanceUsdmVenue, cap: float | None) -> None:
        client = venue.rest_client
        release = client.mainnet_release
        if (
            not release
            or release.exit_only
            or mainnet_refusal(release)
            or release.signoff_path != self.approval.path
            or release.write_check != self.approval.check
            or self.key_digest != client.account_key_digest
            or cap != self.equity_cap
        ):
            raise GuardError("resident approval does not match this venue, capital or account")
        self.approval.check()
        try:
            consumed = self.receipt.read_bytes()
        except OSError as exc:
            raise GuardError("resident approval receipt unavailable") from exc
        if self.receipt.name != self.approval.id or consumed != (self.approval.record_sha256 + "\n").encode():
            raise GuardError("resident approval receipt mismatch")


class ResidentProtectedEngine(MainnetProtectedEngine):
    _resident = True

    def __init__(
        self, config: LiveConfig, *, venue: BinanceUsdmVenue, launch: ResidentLaunch | None = None, **kwargs: Any
    ) -> None:
        limits, gate = config.mainnet_limits, config.account_gate
        if (
            (launch is None and not venue.rest_client.local_mock)
            or gate is None
            or config.mainnet_attended
            or config.dry_run
            or limits is None
            or not limits.continuous
            or limits.planned_gross_usdt is None
            or config.universe_pinned == config.universe_refresh
            or config.universe_refresh != bool(launch and launch.selection_digest)
            or config.universe_refresh != (kwargs.get("pool") is not None)
            or kwargs.get("universe_sink") is not None
        ):
            raise ValueError(
                "resident needs a signed launch or mock transport, approved selection and explicit continuous limits"
            )
        self._resident_rehearsal = launch is None
        self._launch = launch
        cap = None if limits.equity_based else gate.max_equity_usdt()
        limits.check_pilot_budget(cap)
        if launch is not None:
            launch.verify(venue, cap)
        super().__init__(config, venue=venue, **kwargs)
        self._idle_check = self.monitor
        self._last_check_ms = 0
        self._expiry_notice: int | None = None

    def _mainnet_pilot_reason(self, equity: float) -> str | None:
        reason = super()._mainnet_pilot_reason(equity)
        if not reason and self._launch and self._launch.seconds_left() <= ENTRY_RESERVE_SECONDS:
            return "RESIDENT_APPROVAL_ENDING"
        return reason

    def _check_entry_release(self) -> None:
        super()._check_entry_release()
        if self._launch and self._launch.seconds_left() <= ENTRY_RESERVE_SECONDS:
            raise MainnetExecutionBlocked("RESIDENT_APPROVAL_ENDING")

        if (
            self.config.mainnet_limits
            and self.config.mainnet_limits.equity_based
            and not self.state.mainnet_order_intent
        ):
            self._require_running()
            if not self._binance_venue.rest_client.entry_capacity():
                raise _EntryDeferred("weight_changed_before_intent")

    async def _execute_resident_entries(
        self,
        orders: Sequence[PlannedOrder],
        record: dict[str, Any],
        *,
        bar_open_ms: int,
        decision_closes: Mapping[str, float],
    ) -> list[ExecutionReport]:
        """Recheck one original leg at a time, never queue or replay a submitted intent."""
        client = self._binance_venue.rest_client
        reports: list[ExecutionReport] = []
        events: list[dict[str, Any]] = []
        audit = record["request_budget"] = {"planned": len(orders), "events": events, "attempted": 0, "waited_ms": 0}
        deadline = (
            None
            if self.rebalance_window is None
            else (bar_open_ms + self.config.interval_ms + int(self.rebalance_window * 1000))
        )
        previous = self.clock.now_ms()
        floor_minute, floor, reserve = -1, 0, PROTECTED_LEG_WEIGHT
        reason = "MAINNET_REQUEST_RESERVE"
        while len(reports) < len(orders):
            order = orders[len(reports)]
            self._require_running()
            self._check_cycle_time(bar_open_ms)
            ready = await client.batch_entry_capacity(1)
            now, used, backoff = client.request_meter()
            minute = now // 60000
            effective = max(used or 0, floor if minute == floor_minute else 0)
            remaining = ENTRY_WEIGHT_LIMIT - effective
            host = self.clock.now_ms()
            left = None if deadline is None else deadline - host
            event: dict[str, Any] = {
                "symbol": order.symbol,
                "minute": minute,
                "used": used,
                "effective": effective,
                "remaining": max(0, remaining) if used is not None else None,
                "reserve": reserve,
                "window_ms": left,
            }
            events.append(event)
            if host < previous or minute < floor_minute:
                event["decision"] = "clock_regressed"
                break
            if left is not None and left < MIN_ENTRY_MS:
                event["decision"] = "entry_window_short"
                break
            previous = host
            if backoff or used is None or (not ready and used < USED_WEIGHT_WARN):
                event["decision"] = "retry_after" if backoff else "weight_unverified"
                break
            if effective + PRE_WRITE_WEIGHT >= USED_WEIGHT_WARN or remaining < reserve + FINAL_READ_WEIGHT:
                event["decision"] = "weight_high" if effective >= USED_WEIGHT_WARN else "reserve_exceeded"
                wait = 60250 - now % 60000
                if (
                    audit["waited_ms"]
                    or left is None
                    or left < wait + MIN_ENTRY_MS
                    or (now + wait) // 86400000 != now // 86400000
                    or (self._launch and self._launch.seconds_left() <= ENTRY_RESERVE_SECONDS + wait / 1000)
                ):
                    break
                audit["waited_ms"] = wait
                event["wait_ms"] = wait
                await self.clock.sleep(wait / 1000)
                self._require_running()
                if self.clock.now_ms() < host or client.request_meter()[0] // 60000 != minute + 1:
                    event["decision"] = "clock_changed"
                    break
                continue
            self._check_cycle_time(bar_open_ms)
            self._require_running()
            event["decision"] = "admit"
            try:
                result = await self._execute_mainnet_orders(
                    [order], record, bar_open_ms=bar_open_ms, decision_closes=decision_closes
                )
            except _EntryDeferred as exc:
                event.update(decision=str(exc), used_before_intent=client.request_meter()[1])
                break
            except Exception as exc:
                event.update(
                    status="interrupted", error_type=type(exc).__name__, pending=bool(self.state.mainnet_order_intent)
                )
                raise
            end, after, _ = client.request_meter()
            event["used_after"] = after
            if end < now:
                raise MainnetExecutionBlocked("request clock moved backwards during entry")
            if end // 60000 == minute:
                delta = None if after is None else after - used
                event["observed_delta"] = delta
                floor_minute, floor = minute, effective + reserve
                reserve = max(reserve, delta or 0)
            else:
                # A fill crossing the minute boundary cannot be attributed to just one window.
                floor_minute, floor = end // 60000, reserve
            reports.extend(result)
            audit["attempted"] = len(reports)
            event["status"] = result[0].status if result else "not_submitted"
            if result:
                event["attempted_usdt"] = result[0].order.notional
            if not result or result[0].status != "FILLED":
                reason = "MAINNET_ENTRY_SEQUENCE_STOPPED"
                break
        else:
            return reports
        # A risk skip is already recorded by the individual order checks.
        offset = len(reports) + int(events[-1].get("status") == "not_submitted")
        tail = orders[offset:]
        audit["stopped_by"] = events[-1]["decision"] if reason == "MAINNET_REQUEST_RESERVE" else events[-1]["status"]
        if tail:
            decision = audit["stopped_by"]
            if decision == "entry_window_short":
                reason = "MAINNET_ENTRY_WINDOW_SHORT"
            elif decision in ("clock_regressed", "clock_changed"):
                reason = "MAINNET_ENTRY_CLOCK_UNVERIFIED"
            record.setdefault("skipped", []).extend({"symbol": o.symbol, "reason": reason} for o in tail)
            record.setdefault("guard_reasons", []).append(reason)
            record["batch_budget"]["blocking_reason"] = reason
            detail = {
                "clock_regressed": "检测到时钟回退，请检查系统时间",
                "clock_changed": "等待后时间与预期分钟不符，请核查",
                "retry_after": "交易所要求暂停请求",
                "weight_unverified": "无法核实请求权重",
                "weight_high": "分钟请求权重达到警戒线",
                "reserve_exceeded": "剩余请求额度不足以完成下一笔核账及保护",
                "weight_changed_before_intent": "提交前请求额度发生变化或不可用",
            }.get(decision, f"上一笔结果 {decision}，请核查")
            if decision == "entry_window_short":
                detail = (
                    f"调仓窗口剩余 {events[-1]['window_ms'] / 1000:.3f} 秒，低于增仓预留 {MIN_ENTRY_MS / 1000:g} 秒"
                )
            await self.alerts.send(
                f"北斗本轮停止新增仓位。{detail}。已尝试 {len(reports)}/{len(orders)}，剩余 {len(tail)} 笔不补发。此提示仅涉及本轮增仓。",
                key=f"entry-{decision}",
            )
        return reports

    async def _warn_before_expiry(self) -> None:
        if not self._launch:
            return
        left = self._launch.seconds_left()
        stage = next((n for n in (ENTRY_RESERVE_SECONDS, 3600, 86400) if 0 < left <= n), None)
        if stage is None or (self._expiry_notice is not None and stage >= self._expiry_notice):
            return
        grant = self._launch.approval
        when = grant.expires.astimezone().isoformat(timespec="seconds")
        status = "已暂停增仓。" if stage == ENTRY_RESERVE_SECONDS else ""
        text = f"北斗连续授权将于 {when} 到期。{status}到期停机，不自动平仓或续期，请核对保护并准备接管。"
        try:
            async with asyncio.timeout(3):
                if await self.alerts.send(text, key=f"resident-expiry-{grant.id}-{stage}"):
                    self._expiry_notice = stage
                    return
        except Exception:
            logging.getLogger(__name__).warning("resident expiry alert failed")
        logging.getLogger(__name__).warning("%s", text)

    async def _push_leverage(
        self, wanted: Mapping[str, int], *, reassert: bool = False
    ) -> tuple[dict[str, int], dict[str, str]]:
        sent, refused = await super()._push_leverage(wanted, reassert=reassert)
        if not sent or not self.config.leverage_daily_changes:
            return sent, refused
        # Confirm the first batch before a dependent cut can consume the released margin.
        try:
            confirmed = await self._mainnet_leverage()
        except Exception as exc:
            logging.getLogger(__name__).warning("resident leverage readback failed: %s", type(exc).__name__)
            confirmed = {}
        mismatch = [s for s in sent if not self._mainnet_leverage_agrees(s, confirmed)]
        if mismatch:
            for symbol in mismatch:
                sent.pop(symbol)
                self.state.leverage_set.pop(symbol, None)
                refused[symbol] = "MAINNET_LEVERAGE_READBACK"
            await self.alerts.send(
                f"北斗杠杆读回不一致，暂停增仓，请核对 {'、'.join(mismatch)}", key="resident-leverage"
            )
        return sent, refused

    def _continuous_protection_terms(self) -> tuple[str, ...]:
        identity = (self._launch.key_digest, "protected-resident") if self._launch else ()
        return (
            *identity,
            *super()._continuous_protection_terms(),
            self._policy.on_reject,
            *(
                (self._launch.selection_digest,)
                if self._launch and self._launch.selection_digest
                else sorted(self.config.universe)
            ),
        )

    def _check_active_release(self) -> None:
        if self._launch:
            gate = self.config.account_gate
            assert gate is not None
            limits = self.config.mainnet_limits
            assert limits is not None
            self._launch.verify(self._binance_venue, None if limits.equity_based else gate.max_equity_usdt())
        super()._check_active_release()

    def _require_running(self) -> None:
        if (
            self.state.mainnet_pilot_stop
            or self.state.mainnet_order_intent
            or kill_switch_engaged((self.config.kill_switch_path, *self.config.kill_switch_paths))
        ):
            raise MainnetExecutionBlocked(self.state.mainnet_pilot_stop or "resident handoff required")
        self._check_active_release()

    async def startup(self) -> Snapshot:
        if self._launch:
            self._require_running()
            if self.state.demo_order_intents or (self.store.directory / "emergency-exit").exists():
                raise MainnetExecutionBlocked("resident requires independent pending order reconciliation")
        snapshot = await super().startup()
        self._require_running()
        self._last_check_ms = self.venue_now_ms()
        return snapshot

    _verified_ms: int | None = None

    async def _monitor_snapshot(self, detail: dict[str, Any]) -> tuple[Snapshot, str | None]:
        detail["stage"] = "release"
        self._require_running()
        detail["stage"] = "orders_and_protection"
        await self._check_mainnet_open_orders()
        self._require_running()
        detail["stage"] = "income"
        await self._check_continuous_flows()
        detail["stage"] = "snapshot"
        snapshot = await take_snapshot(self.venue, self.managed_symbols())
        if not snapshot.account.can_trade or snapshot.foreign_positions or not snapshot.positions_agree():
            raise MainnetExecutionBlocked("resident account mismatch")
        limits = self.config.mainnet_limits
        assert limits is not None
        _, problem = limits.checked_exposure(snapshot)
        if problem and not limits.correctable(problem):
            raise MainnetExecutionBlocked(problem)
        if snapshot.positions:
            detail["stage"] = "leverage"
            leverage = await self._mainnet_leverage()
            if any(not self._mainnet_leverage_agrees(s, leverage) for s in snapshot.positions):
                raise MainnetExecutionBlocked("resident leverage mismatch")
        detail["stage"] = "risk"
        now = self.venue_now_ms()
        if now < self._last_check_ms:
            raise MainnetExecutionBlocked("resident venue clock regressed")
        self._last_check_ms = now
        previous = self.state.day
        self._roll_day(now, snapshot.equity)
        if previous != self.state.day:
            self.store.save(self.state)
        reason = self._mainnet_pilot_reason(snapshot.equity) or problem
        self._require_running()
        return snapshot, reason

    async def _monitor_warning(self, detail: dict[str, Any]) -> None:
        await asyncio.sleep(MONITOR_WARNING_SECONDS)
        detail["slow"] = True
        try:
            async with asyncio.timeout(3):
                detail["notice_delivered"] = bool(
                    await self.alerts.send(
                        f"北斗巡检超过 {MONITOR_WARNING_SECONDS} 秒，阶段 {detail['stage']}。账户待核验，暂不交易，请关注保护状态。",
                        key="resident-unverified",
                    )
                )
        except Exception:
            detail["notice_delivered"] = False

    async def monitor(self) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        detail: dict[str, Any] = {
            "stage": "release",
            "slow": False,
            "rechecked": False,
            "previous_verified_ms": self._verified_ms,
        }

        def diagnostics() -> dict[str, Any]:
            rows = network_readings()
            failed = [r for r in rows if r.get("failure_kind")]
            _, weight, cooldown = self._binance_venue.rest_client.request_meter()
            return {
                **detail,
                "elapsed_ms": round((loop.time() - start) * 1000),
                "attempts": len(rows),
                "retries": sum(r["attempt"] > 1 for r in rows),
                "tls_handshakes": sum("tls" in r["phases_ms"] for r in rows),
                "first_failure": failed[0].get("failure_kind") if failed else None,
                "first_failure_ms": failed[0]["started_ms"] if failed else None,
                "http_error": next((r["status_code"] for r in failed if (r.get("status_code") or 0) >= 400), None),
                "used_weight": weight,
                "remaining_weight": None if weight is None else max(0, ENTRY_WEIGHT_LIMIT - weight),
                "verified_age_ms": None if self._verified_ms is None else self.venue_now_ms() - self._verified_ms,
                "cooldown": cooldown,
            }

        with capture_network():
            warning = asyncio.create_task(self._monitor_warning(detail))
            try:
                async with asyncio.timeout(MONITOR_TIMEOUT_SECONDS):
                    with monitor_connections():
                        snapshot, reason = await self._monitor_snapshot(detail)
                        # Only refresh a successful, slow read round. Never swallow blocked calls,
                        # re-enter a failed protection transition, or restart the outer deadline.
                        if detail["slow"] and not reason:
                            self._require_running()
                            detail["rechecked"] = True
                            snapshot, reason = await self._monitor_snapshot(detail)
                        checked = self.venue_now_ms()
                        row = {
                            "phase": "MONITORING",
                            "checked_ms": checked,
                            "risk": reason,
                            "positions": len(snapshot.positions),
                            "bar_open_ms": self.state.last_bar_ms,
                            "diagnostics": diagnostics(),
                            **self.runtime_identity,
                        }
                        self.store._atomic_write(self.store.directory / "resident-monitor.json", json.dumps(row))
                        self._verified_ms = checked
                        logging.getLogger(__name__).info("resident check %s", json.dumps(row["diagnostics"]))
            except Exception as exc:
                self._latch_mainnet_pilot("RESIDENT_MONITOR_UNVERIFIED")
                reason = self.state.mainnet_pilot_stop or "resident monitor failed"
                failure = {"reason": reason, "checked_ms": self.venue_now_ms(), "diagnostics": diagnostics()}
                self.store.heartbeat(
                    {"phase": "ERROR", "error": reason, "dry_run": self.config.dry_run, **self.runtime_identity}
                )
                self.store.append_mainnet_handoff({"stage": "resident-stop", **failure})
                self.store._atomic_write(
                    self.store.directory / "resident-monitor.json",
                    json.dumps({"phase": "ERROR", **failure, **self.runtime_identity}),
                )
                await self._notify_resident_stop()
                raise MainnetExecutionBlocked(reason) from exc
            finally:
                warning.cancel()
                await asyncio.gather(warning, return_exceptions=True)
        await self._warn_before_expiry()
