"""The bar-driven live loop.

startup: rules -> one-way mode check -> cancel stale orders -> leverage -> snapshot
cycle:   (new UTC day: universe refresh) -> closed bars (mainnet) -> venue snapshot
         -> income since last cycle (attribution; external cash flows re-baseline) -> probe stop rules
         -> model targets (seeded with last cycle's) -> drawdown throttle -> exit overlay -> guards
         -> plan (participation cap) -> margin scaling -> execute -> persist state/heartbeat
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from beidou_alpha.overlays.exits import ExitParams
from beidou_alpha.overlays.exposure import DrawdownThrottleParams, drawdown_scalar
from beidou_alpha.overlays.ladder import ladder_step
from beidou_alpha.panel import Panel, interval_seconds
from beidou_alpha.portfolio import PortfolioParams, asset_vol, enterable, entry_line, per_name_risk
from beidou_alpha.registry import MAIN_BOOK, evidence_construction_digest
from beidou_alpha.signals import get_signal
from beidou_data.alignment import SPOT_BASIS_COLUMN, Verification, admits_live_signal
from beidou_exchange.rules import meets_min_notional
from beidou_governance.policy import Policy, policy_digest, venue_drawdown_ladder
from beidou_live import deadman, soak
from beidou_live.account_shape import margin_mode_problems
from beidou_live.alerts import WebhookAlerts
from beidou_live.attribution import (
    INCOME_TYPES,
    attribute,
    commission_receipts,
    external_flows,
    strategy_shares,
    summarize_income,
    usdt_day_flow,
)
from beidou_live.construction import CONSTRUCTION_PAYLOAD_VERSION
from beidou_live.demo_recovery import DemoOrders, DemoReconciliationRequired, matches_ack
from beidou_live.execution import ExecutionReport, execute_order, execution_status
from beidou_live.exits import ExitOverlay
from beidou_live.exposure_limits import correction_targets, exposure_refusal
from beidou_live.guards import GuardDecision, GuardParams, describe_guard_reason, evaluate_guards
from beidou_live.inputs import latest_closes, model_inputs, required_history
from beidou_live.leverage import VOL_TIERS, by_vol_problems, derive_leverage, plan_leverage, scale_orders_to_margin
from beidou_live.liquidation import min_liquidation_distance
from beidou_live.mainnet_execution import (
    MAINNET_EQUITY_LIMIT,
    MainnetExecutionBlocked,
    MainnetLimits,
    MainnetOrderIntent,
    amount,
    budget_risk_increases,
    entry_directions_match,
    split_reductions,
)
from beidou_live.mainnet_handoff import read_mainnet_handoff
from beidou_live.paper import PaperVenue
from beidou_live.ports import Clock, MarketData, SignalModel, UniverseProvider, UniverseUpdate, Venue
from beidou_live.probe import ProbeParams, probe_status
from beidou_live.rebalancer import PlannedOrder, RebalanceParams, flatten_orders, plan_rebalance
from beidou_live.reconciler import Snapshot, is_own_order, startup_reconcile, take_snapshot
from beidou_live.risk_budget import RiskBudgetParams, attributed_drawdown_state, collateral_share
from beidou_live.scheduler import (
    ALREADY_REBALANCED_REASON,
    BACKOFF_REASON,
    CYCLE_OVERRUN_REASON,
    DOWNTIME_MAX_BARS,
    DOWNTIME_REASON,
    last_closed_bar_open_ms,
    late_seconds,
    rebalance_window_seconds,
    restart_reason,
    wait_for_bar_close,
    within_rebalance_window,
)
from beidou_live.state import LiveState, StateStore, utc_now_iso
from beidou_shared.async_reads import gather_reads
from beidou_shared.network_evidence import capture_network, network_readings
from beidou_shared.submission import checked_submission, read_budget
from beidou_shared.types import OrderAck, VenueError

logger = logging.getLogger(__name__)

# The public kline endpoint serves at most this many bars per request.  A model that needs more must fail loudly at
# startup instead of trading on a silently truncated window (E-042: 817 bars for a 720-bar horizon).
MAX_HISTORY_BARS = 1500

# How far behind venue-now the funding window ends (2026-09-27).  The venue stamps a FUNDING_FEE row at
# the settlement and publishes it later; the cycle asks for income ~27 s after the hour (20-40 s).  From
# 09-15 to 09-27, 36 settlements queried 24-40 s after owed 507 rows and recorded 6 (BTCUSDT, 24-28 s),
# while queries 175 s and 259 s after one (09-03T08, 09-04T08) and one an hour late (09-23T16) recorded
# all of theirs: 12, 10 and 13, i.e. every row of those two was visible within 175 s and 259 s.  The lag
# must exceed the slowest publication; ten minutes is over twice the looser bound.  That the delay is
# the cause is inferred - no keyed `incomeType=FUNDING_FEE` reconciliation has confirmed it yet.
FUNDING_SETTLE_LAG_MS = 10 * 60 * 1000
METRICS_POLL_SECONDS = 10.0


class StopRequested:
    """A cooperative stop flag (DL-L6).

    ``launchctl unload`` sends SIGTERM and SIGKILLs after ExitTimeOut (30s).  Dying wherever the
    process happens to be means dying between sending orders and recording them; this lets the loop
    finish the cycle it is in and decline to start another.  The handler that sets it is installed by
    the CLI, not here - signal handlers are process-global and a library has no business owning one.
    """

    def __init__(self) -> None:
        self.requested = False
        self.reason = ""

    def request(self, reason: str) -> None:
        self.requested = True
        self.reason = reason


class BreakerTripped(Exception):
    """The breaker decided to stop this process, and said so out loud first.

    Distinct from the errors that caused it so the CLI can exit 0 - which under
    ``KeepAlive.SuccessfulExit=false`` is what stops launchd relaunching into the same wall every
    60 seconds.  Raised only after an alert was accepted by a channel (see ``breaker_stop``).
    """


async def breaker_stop(
    alerts: Any, *, consecutive_errors: int, detail: str, original: BaseException | None = None
) -> None:
    """Announce the stop, then decide how loudly to fail.

    A clean exit has to be earned.  If a channel took the alert, raise ``BreakerTripped`` and the
    process ends quietly and stays ended.  If nothing took it - no webhook configured, or both
    channels down - the original exception propagates instead: a non-zero exit, launchd relaunches,
    and the operator eventually finds a log full of restarts.  That is worse than a clean stop and
    much better than a book that vanishes without a word (KILL-P1).
    """
    delivered = await alerts.send(
        f"北斗熔断：连续 {consecutive_errors} 次周期失败，已停止循环"
        f"（干净退出后 launchd 不会重启；恢复请执行 `beidou live run`）：{detail}",
        key="breaker",
        force=True,
    )
    if delivered:
        raise BreakerTripped(f"{consecutive_errors} consecutive cycle failures: {detail}")
    logger.error("breaker tripped but no alert channel accepted it; failing loudly instead of exiting quietly")
    if original is not None:
        raise original
    raise RuntimeError(f"{consecutive_errors} consecutive cycle failures and no alert channel: {detail}")


#: Where a mainnet loop reads its capital cap.  An environment variable rather than a profile key because the
#: repository is public and the cap says how much money is on the account (cutover plan §10 item 9); the
#: launcher hands every `BEIDOU_*` variable through, and like the API key it has no default.
MAINNET_EQUITY_CAP_ENV = "BEIDOU_MAINNET_MAX_EQUITY_USDT"


@dataclass(frozen=True)
class AccountGate:
    """The three startup refusals a mainnet loop adds (MAINNET_READINESS B3, B4, B8; cutover plan M3).

    Built only for a profile whose venue is a mainnet host, so demo and testnet start exactly as before.
    Each describes the ACCOUNT, not the construction - the same reason `expect_multi_assets` stays out of
    `construction_fingerprint` - so none of them moves a digest.

    1. The state directory is this venue's own.  A copy of demo's state carries demo's `equity_hwm`, and the
       first mainnet cycle would read a deep drawdown against it and fire the ladder.
    2. A first start meets a flat account with no open orders.  Refuse rather than cancel or close: what is
       on the account was put there by someone, and the loop cannot know whom.
    3. Equity at or under the operator's cap.  Over it at startup refuses; over it while running sizes the
       book as if equity were the cap (`sizing_equity`), so growth past the cap never adds risk.
    """

    host: str
    cap_env: str = MAINNET_EQUITY_CAP_ENV

    def max_equity_usdt(self) -> float:
        raw = os.environ.get(self.cap_env, "").strip()
        if not raw:
            raise RuntimeError(f"{self.cap_env} is not set; a mainnet loop has no default capital cap")
        try:
            cap = float(raw)
        except ValueError:
            raise RuntimeError(f"{self.cap_env} is not a number") from None
        if not math.isfinite(cap) or cap <= 0:
            raise RuntimeError(f"{self.cap_env} must be a positive number")
        return cap


CONTINUOUS_PAPER_GATE = AccountGate("continuous.invalid", "BEIDOU_CONTINUOUS_PAPER_CAP")
PAPER_DEMO_GATE = AccountGate("parity.invalid", "BEIDOU_PARITY_CAP")


def account_gate_refusal(
    gate: AccountGate, state: LiveState, snapshot: Snapshot, *, cap: float | None, resident_mock: bool = False
) -> str | None:
    """Why this mainnet start must not proceed, or None.  Pure, so every branch is a unit test."""
    if state.cycles > 0 or state.venue_host is not None:
        if state.venue_host != gate.host:
            return (
                f"the state directory holds {state.cycles} cycles written against "
                f"{state.venue_host or 'an unrecorded venue'}, not {gate.host}; a mainnet loop starts from "
                "its own fresh state directory"
            )
    else:
        if state.equity_hwm is not None or state.last_equity is not None:
            return "a first mainnet start found an equity history in the state file; use a fresh state directory"
        held = sorted({*snapshot.positions, *snapshot.foreign_positions})
        if held:
            return f"a first mainnet start needs a flat account; it holds {', '.join(held)}"
        if snapshot.open_orders:
            ids = sorted(order.client_order_id for order in snapshot.open_orders)
            return f"a first mainnet start needs no open orders; the account has {', '.join(ids)}"
    # Only the isolated simulator may resume above the cap, and only to manage prior risk.
    if (
        cap is not None
        and snapshot.equity > cap
        and not (
            (gate == CONTINUOUS_PAPER_GATE or (resident_mock and state.continuous_budget_digest))
            and state.venue_host == gate.host
        )
    ):
        return f"equity {snapshot.equity:,.2f} is above the {cap:,.2f} cap in {gate.cap_env}"
    return None


@dataclass(frozen=True)
class LiveConfig:
    interval: str
    history_bars: int
    universe: tuple[str, ...]
    leverage: int
    rebalance: RebalanceParams
    guards: GuardParams
    kill_switch_path: Path
    # L1-07: the configured path resolves against the working directory, so it is one of possibly
    # several files meaning "stop".  The account-scoped one goes here; the guard reads the union.
    kill_switch_paths: tuple[Path, ...] = ()
    strategy_weights: dict[str, float] = field(default_factory=dict)
    poll_attempts: int = 5
    poll_interval_seconds: float = 1.0
    # How long after a bar closes the loop wakes up and fetches it.  It was 5.0, and `SETTLE_SECONDS`
    # in `verify.py` is 15.0 - measured, not assumed - so the loop read every bar while the venue was
    # still aggregating it.  `flow` is the only book that reads `taker_buy_quote` / `quote_volume`, the
    # two kline fields the exchange finalises last, and it is the only book the six KILL-027
    # reproduction failures of 2026-09-10..12 ever landed in.
    #
    # What this does NOT buy: the book was never wrong in a way it could act on.  The largest target
    # difference those failures produced was 1.13e-05 of equity - 0.12 USDT against a `no_trade_band`
    # of 0.5% (54 USDT at this size), 441x below it - so an unsettled read has never changed an order
    # and could not have.  What it buys is M-011: the monitor went red on a known-benign cause often
    # enough that a real divergence would have been read as that one, and the honest way to quiet a
    # monitor is to remove its noise SOURCE rather than to widen the tolerance it fires on.
    #
    # Priced against what it costs: the book acts 15s later on a 3600s bar (0.42%), and the DL-L4
    # rebalance window, which is DERIVED from this, widens by the same 15s (70.7s -> 85.7s).  Not made
    # configurable, for the reason the dedup window stopped being configurable an hour earlier: this
    # number is a property of the venue's aggregation, not a choice this deployment gets to make.
    grace_seconds: float = 20.0
    max_consecutive_errors: int = 12
    # DL-L4: launchd's ThrottleInterval, mirrored here because the rebalance window is derived from
    # it (deploy/com.beidou.live.plist).  A relaunch can sit in that queue before this process starts.
    throttle_interval_seconds: float = 60.0
    dry_run: bool = False
    exits: ExitParams = field(default_factory=ExitParams)
    throttle: DrawdownThrottleParams = field(default_factory=DrawdownThrottleParams)
    leverage_mode: str = "fixed"  # fixed | auto (D-016) | by_vol (2026-09-27)
    margin_cap: float = 0.40
    max_leverage: int = 5
    margin_buffer: float = 0.10
    # `by_vol`'s three knobs, read by that mode only (`plan_leverage`) and hashed in every mode, like the rest of
    # the leverage block: the vol at which a symbol keeps `auto`'s leverage, the ladder, and how many
    # consecutive cycles a new tier must hold before it is sent.
    leverage_sigma_ref: float = 0.90
    leverage_tiers: tuple[int, ...] = VOL_TIERS
    leverage_hysteresis: int = 168
    leverage_daily_changes: int = 0  # zero keeps the original by_vol policy
    # D-031's shape, one source over: how many consecutive cycles a symbol may return no closed bars
    # before the loop stops holding it and flattens it as delisted.  1 reproduces the behaviour this
    # field was added to make visible - a single empty REST answer zeroed the target, `plan_rebalance`
    # read that as `closing`, and the position was crossed out and re-opened the next cycle, paying two
    # spreads and resetting the exit anchor for what was usually a hiccup.  Raising it is a real change
    # to the book, so it is a priced one.
    dropped_after: int = 1
    # Which symbols may trade at all.  Carried here so `construction_fingerprint` can see it: it is a
    # portfolio-construction parameter in every sense that matters and was outside the digest until
    # 2026-09-09, which meant lowering it would have changed the tradable universe with nothing on the
    # running record saying so - P10 cell B's shape, one field over.
    min_history_bars: int = 720
    universe_refresh: bool = False  # D-014: re-rank once per UTC day through the UniverseProvider
    # 2026-09-09: when the registry pins a universe, the daily re-rank still RUNS and is still recorded,
    # and it no longer decides anything.  Observation kept, decision removed - the same split the
    # governance plan applies to every other construction change, applied to the population.
    universe_pinned: bool = False
    liquidity_window: int = 24
    quarantine_after: int = 0  # D-031: rejected cycles before a symbol leaves the universe (0 = off)
    probes: tuple[ProbeParams, ...] = ()  # D-019: probe books with their automatic stop rules
    max_bar_alignment_ms: int = 60_000  # how far the wake-up may sit from a real bar boundary (D-025)
    # D-026 second half: the digest could see the caps and the bands but not the vol target that sets
    # the book's size, because LiveConfig never carried it.  Changing `vol_target` changed every weight
    # and left the construction digest identical, which is the same silence the digest was built to end.
    portfolio: PortfolioParams = field(default_factory=PortfolioParams)
    # DL-X1 / KILL-R19: the collateral mode the evidence was produced under.  Asserted at startup and
    # never set - flipping an account's margin mode under an open book has consequences the loop
    # cannot evaluate, so this refuses and hands the decision back.
    expect_multi_assets: bool = False
    # M-Q06's floor, in daily-volatility units.  Alerts; never trades - the same separation
    # `risk_budget` makes, and for the same reason: rewriting position sizing from an instrument is a
    # different risk from measuring it.  Baseline measured 2026-09-07: nearest reachable liquidation
    # 242 units (TUTUSDT), so this floor is 24x below where the book actually sits.
    min_liq_distance: float = 10.0
    # Mainnet only (cutover plan M3); None on demo and testnet, which start exactly as before.
    account_gate: AccountGate | None = None
    mainnet_limits: MainnetLimits | None = None
    mainnet_attended: bool = False

    @property
    def interval_ms(self) -> int:
        return interval_seconds(self.interval) * 1000


class LiveEngine:
    _resident = False
    _resident_rehearsal = False
    _idle_check: Callable[[], Awaitable[None]] | None = None

    def __init__(
        self,
        config: LiveConfig,
        *,
        model: SignalModel,
        market: MarketData,
        venue: Venue,
        clock: Clock,
        store: StateStore,
        alerts: WebhookAlerts | None = None,
        pool: UniverseProvider | None = None,
        universe_sink: Callable[[UniverseUpdate], None] | None = None,
        metrics_store: Any = None,
        spot_verification: Verification | None = None,
        record_metrics: bool = True,
        journal_demo_orders: bool = False,
        runtime_build: str | None = None,
        runtime_profile: str | None = None,
        deadman_url: str = "",
        dropped_after: int | None = None,
        order_concurrency: int = 1,
        state: LiveState | None = None,
    ) -> None:
        self.config = config
        self.runtime_build, self.runtime_profile = runtime_build, runtime_profile
        if config.mainnet_limits and config.mainnet_limits.equity_based and not self._resident:
            raise ValueError("equity policy is exclusive to the protected resident")
        self._continuous_budget = config.account_gate == CONTINUOUS_PAPER_GATE or self._resident
        loss_budget = config.mainnet_limits.continuous_loss_usdt if config.mainnet_limits else None
        if loss_budget is not None and (
            not self._continuous_budget
            or config.mainnet_limits is None
            or not loss_budget.is_finite()
            or not 0 < loss_budget < config.mainnet_limits.principal_usdt
        ):
            raise ValueError("continuous loss budget requires isolated Paper or protected resident and a valid limit")
        if config.account_gate == CONTINUOUS_PAPER_GATE:
            if (
                type(venue) is not PaperVenue
                or config.mainnet_attended
                or config.portfolio.vol_target not in (0.175, 0.35, 0.4, 0.45, 0.5)
                or not config.mainnet_limits
                or not config.mainnet_limits.planned_gross_usdt
                or not config.universe_refresh
                or config.universe_pinned
                or not config.leverage_tiers
                or max(config.leverage_tiers) > 10
            ):
                raise ValueError("continuous research requires isolated local Paper with explicit limits")
        elif config.account_gate == PAPER_DEMO_GATE:
            if type(venue) is not PaperVenue or config.portfolio.vol_target != 0.175 or not config.mainnet_limits:
                raise ValueError("Demo parity requires the local Paper venue, Demo target and explicit limits")
        elif (
            config.leverage_daily_changes
            and (config.account_gate is not None or config.mainnet_limits is not None)
            and (
                not self._resident
                or (config.leverage_hysteresis, config.leverage_daily_changes)
                != (24, 10 if config.mainnet_limits and config.mainnet_limits.equity_based else 5)
            )
        ):
            raise ValueError("daily leverage scheduling requires Demo or the matching protected resident policy")
        if config.mainnet_limits is not None and (config.account_gate is None or order_concurrency != 1):
            raise ValueError("mainnet pilot limits require an account gate and serial order execution")
        self.model, self.market, self.venue = model, market, venue
        self.clock, self.store = clock, store
        self.alerts = alerts or WebhookAlerts("")
        # DL-Q6: the loop's own recording of the metrics it could read, which is what makes research
        # and live one source rather than two (KILL-Q11).  Optional, because a paper or offline run
        # has nothing to record for.
        self.metrics_store = metrics_store
        # DL-Q6's store is what the ARMED loop could read.  A shadow reads it (coverage gating
        # needs that) and does not write it: `MetricsStore.append` is read-modify-write through
        # one tmp path per symbol, so a second writer can publish a file the first was still
        # writing, and rows a paper process added would make M-011 compare the live decision
        # against data no live decision was made on.
        self.record_metrics = record_metrics
        # WP-R1: pinged after each cycle that gets through execution.  Empty - the default, and what
        # every caller but the armed `live run` passes - pings nothing; `deadman` says why.
        self.deadman_url = deadman_url
        self.pool = pool
        self._gate_reading: dict[str, Any] | None = None  # the pool entry gate's last reading, for the record
        self.universe_sink = universe_sink
        # DL-G9: the construction's INPUTS, written once per process into the append-only record.
        # The Phase 0 replay found six construction changes in the live log and could attribute none of
        # them: `cycles.jsonl` and `heartbeat.json` carry a digest and nothing else, a digest does not
        # invert, and the startup heartbeat that does hold the payload is overwritten by the next start.
        # A construction can only change at startup (the engine builds its model once - KILL-Q15), so
        # writing it on this process's first completed cycle row records every change exactly once.
        # `_finish_cycle` sets this right after `append_cycle`.  Set when `run_cycle` built the row, a
        # cycle that then failed (orders out, `_quarantine` raising) left an ERROR row without the
        # payload and a flag saying it was written; set after the heartbeat, a heartbeat that failed
        # would let the next row write it twice.  Not onto the ERROR row: `report_common._cycles` drops
        # rows with no equity, and `_liquidity_to_close` would read the previous process's knobs.
        self._construction_recorded = False
        # The cycle currently in flight, for the ERROR path to read.  None between cycles.
        self._cycle_record: dict[str, Any] | None = None
        # `by_vol`'s bracket table (E-029), read once a UTC day by `_bracket_tables`.
        self._brackets: dict[str, list[tuple[float, int]]] = {}
        self._brackets_day: str | None = None
        # `state` is the way in for a caller that must run WITHOUT a readable state file.
        # `store.load()` refuses a corrupt one on purpose (it is the only copy of the income
        # watermark, the equity high-water mark and the exit anchors), and `beidou live run`
        # must inherit that refusal.  `beidou live flatten` must not: it needs the venue's
        # positions and nothing else, and an emergency exit that a broken file can block is a
        # worse failure than the one the refusal prevents.  So the refusal lives in the store
        # and the exemption is explicit at the call site, rather than the store guessing which
        # caller it has.
        trading = journal_demo_orders or config.mainnet_limits is not None
        self.state: LiveState = store.load(for_trading=trading) if state is None else state
        self.demo_orders = DemoOrders(venue, store, self.state) if journal_demo_orders else None
        if self.state.cycles > 0:  # M-004: this process is a restart, not a first start
            self.state.restarts = self.state.restarts + 1
            self.state.restarted_at = utc_now_iso()
        # 2026-09-09.  A pinned universe is a DECISION, moved by governance transaction; the persisted
        # one is the last OBSERVATION of a daily re-rank, and before the pin existed that observation
        # WAS the decision.  So the pin outranks it - and the names it drops leave the way a re-rank's
        # leavers do, reduce-only through `leaving`, rather than being orphaned holding a position no
        # cycle manages.
        #
        # Without this the pin moved `registry_digest` and nothing else: the loop would report a
        # universe it is not trading, which is KILL-Q15 with the sign flipped and harder to see, since
        # the file and the digest would agree with each other and only the positions would not.
        # Measured on 2026-09-09: pinned 18 symbols, `state.universe` won, and the loop would have
        # reported the pinned list while holding the persisted one.
        self.universe: list[str]
        if config.universe_pinned:
            self.universe = list(config.universe)
            orphans = [symbol for symbol in self.state.universe if symbol not in self.universe]
            self.state.universe = list(self.universe)
            if orphans:
                self.state.leaving = list(dict.fromkeys([*self.state.leaving, *orphans]))
        else:
            persisted = list(self.state.universe) if config.universe_refresh else []
            self.universe = persisted or list(config.universe)
        self.rules: dict[str, Any] = {}
        self.exits = ExitOverlay(config.exits, config.interval_ms)
        self._alignment_alerted = False
        # DL-L2: the error streak is a property of this process, not of the book.  Persisting it is what
        # made a tripped breaker trip again on the next start (L1-03 / KILL-R29).
        self.consecutive_errors = 0
        # DL-D5: the spot stamp measurement `beidou data spot` took against the venue, read back off
        # the data root by `live_cmd` and handed in here.  `None` is the honest default and stays the
        # honest answer for every caller that has no root to read - a paper run, a test, `live flatten`
        # - because "nobody has shown the offset" and "the offset is wrong" are the same answer to "may
        # a signal trade this".  A parameter and not a config key, for the reason `_startup` states: an
        # operator must not be able to open this gate by editing YAML, and the only thing that may set
        # it is a `Verification` re-derived from the counts of a measurement somebody actually ran.
        self.spot_verification: Verification | None = spot_verification
        self.missed_rebalances = 0
        self.startup_seconds = 0.0
        # `AccountGate.max_equity_usdt()`, read once at startup.  None without a gate.
        self.equity_cap: float | None = None
        #: The rebalance window this process allows, written onto every cycle row.  Until 2026-09-10 it
        #: was computed for the startup check and thrown away, so the only rows carrying it were the
        #: restart misses - and M-Q03's "迟到周期占比" therefore had a numerator that could contain
        #: nothing but restarts.  The bar a scheduled cycle should be judged against is this same one,
        #: and it is the engine's to state rather than the reporter's to invent (KILL-R6).
        self.rebalance_window: float | None = None
        self._own_orders: set[tuple[str, str]] | None = None  # D-032, seeded lazily from the trade log
        # How many consecutive cycles a symbol's bars may be missing before the loop treats it as a
        # DELISTING and flattens, rather than as the data wobble it usually is.  Same shape as D-031's
        # `quarantine_after`, and deliberately a constructor parameter rather than a config key: it
        # changes no weight and no threshold, so it has no business inside `construction_fingerprint`,
        # and a knob in YAML that the digest cannot see is the other half of D-036.
        self.dropped_after = config.dropped_after if dropped_after is None else int(dropped_after)
        # Orders per `asyncio.gather` batch.  1 is today's serial loop, byte for byte; see
        # `_execute_orders` for why >1 changes nothing about WHAT is sent and why it is off by default.
        self.order_concurrency = int(order_concurrency)
        # A3: set when `last_income_ms` is missing on a loop that has already run cycles - written onto
        # the first cycle row of this process so a post-mortem can find the hole from the record.
        self._income_watermark_lost: dict[str, Any] | None = None
        if self.state.stopped_books:  # a probe stopped in an earlier run stays stopped across restarts
            self.model = _without_books(self.model, list(self.state.stopped_books))

    @property
    def runtime_identity(self) -> dict[str, str]:
        return {
            k: value
            for k, value in (("runtime_build", self.runtime_build), ("runtime_profile", self.runtime_profile))
            if value is not None
        }

    # --- lifecycle ------------------------------------------------------------
    def strategies_needing_metrics(self) -> list[str]:
        """Which enabled strategies declare they read metrics, under THEIR params.

        Under their params, not under the signal's defaults: `uses_funding` learned that lesson for
        the funding term, where a grid arm that zeroes it makes the same signal need nothing.
        """
        out: list[str] = []
        for entry in getattr(self.model, "entries", ()):
            try:
                spec = get_signal(entry.id)
            except Exception:  # a mined id resolved in another process is not a reason to refuse
                continue
            if _needs_metrics(spec, entry.params):
                out.append(entry.id)
        return sorted(out)

    def strategies_needing_spot(self) -> list[str]:
        """Which enabled strategies declare they read `panel.spot` (DL-D5), under THEIR params.

        Same walk as `strategies_needing_metrics`, and deliberately a second method rather than a
        parameterised one: the two refusals are cured by different things.  Metrics is a coverage
        question that time fixes on its own once the live recorder has run 30 days; spot is an
        event-time question that only a MEASUREMENT fixes, and nothing here waits it out.
        """
        out: list[str] = []
        for entry in getattr(self.model, "entries", ()):
            try:
                spec = get_signal(entry.id)
            except Exception:  # a mined id resolved in another process is not a reason to refuse
                continue
            predicate = getattr(spec, "needs_spot", None)
            if callable(predicate) and bool(predicate(entry.params)):
                out.append(entry.id)
        return sorted(out)

    async def _snapshot_metrics(self) -> dict[str, Any]:
        """One poll of the REST metrics window, recorded where the decision is made (DL-Q6)."""
        if self.metrics_store is None:
            return {"stored": {}, "reason": "no metrics store wired"}
        if not self.record_metrics:
            # Recorded, not silent: a cycle that did not write says so, in the same place a cycle
            # that did says what it wrote.
            return {"stored": {}, "reason": "not the account's process; the shared record is the armed loop's"}
        client = getattr(self.market, "client", None)
        if client is None:
            return {"stored": {}, "reason": "market feed exposes no client"}
        from beidou_data.metrics_snapshot import snapshot_metrics

        # Observation is best effort and runs after the order path has finished.
        progress: dict[str, Any] = {"stored": {}}
        symbols = self.managed_symbols()
        with checked_submission(None), read_budget(None), read_budget(METRICS_POLL_SECONDS):
            try:
                async with asyncio.timeout(METRICS_POLL_SECONDS):
                    return await snapshot_metrics(client, self.metrics_store, symbols, progress=progress)
            except TimeoutError:
                return progress | {
                    "reason": "metrics poll deadline exceeded",
                    "unrecorded_symbols": sorted(set(symbols) - set(progress["stored"])),
                }

    def managed_symbols(self) -> list[str]:
        """The universe plus symbols that left it but still hold a position (D-014: exits follow positions)."""
        return list(dict.fromkeys([*self.universe, *self.state.leaving]))

    async def startup(self) -> Snapshot:
        started_ms = self.clock.now_ms()
        if self.history_bars > MAX_HISTORY_BARS:
            raise RuntimeError(
                f"the model needs {self.history_bars} closed bars per cycle (min_history "
                f"{getattr(self.model, 'min_history_bars', 0)} + warmup {getattr(self.model, 'warmup_bars', 0)}) "
                f"but the market data port serves at most {MAX_HISTORY_BARS}"
            )
        if bool(getattr(self.model, "needs_funding", False)) and not callable(
            getattr(self.market, "funding_history", None)
        ):
            raise RuntimeError(
                "an enabled signal reads funding history but the market data port cannot supply it; "
                "refusing to trade an unvalidated configuration (KILL-027)"
            )
        # D-016's invariant, checked instead of assumed - and only in the modes that claim it: `auto`,
        # and `by_vol`, whose margin is held at or under `auto`'s (`hold_margin_to_auto`).
        # `derive_leverage` picks the smallest leverage keeping initial margin at the gross
        # cap under `margin_cap`, then clamps to `max_leverage`, and that clamp silently wins: at
        # max_gross 3.0 / margin_cap 0.40 / max_leverage 5 the loop settles on 5x and runs at 60%
        # initial margin against a 40% policy without raising a word.  Today it is unreachable only
        # because 2.0 = 5 x 0.40 happens to be exact; move any one of the three and the policy becomes
        # decoration.  `fixed` is deliberately exempt: there the operator set the number and margin_cap
        # is not consulted at all (the profile's own note - "was 100% at a fixed 2x" - is that state).
        if self.config.leverage_mode == "by_vol":
            problems = by_vol_problems(
                self.config.leverage_tiers, self.config.leverage_sigma_ref, self.config.leverage_hysteresis
            )
            if problems:
                raise RuntimeError("; ".join(problems) + " (`leverage: by_vol`)")
        if self.config.leverage_mode in ("auto", "by_vol"):
            implied_margin = self.config.guards.max_gross / max(1, self.config.max_leverage)
            if implied_margin > self.config.margin_cap + 1e-9:
                raise RuntimeError(
                    f"max_gross {self.config.guards.max_gross} at the {self.config.max_leverage}x policy cap "
                    f"needs {implied_margin:.0%} initial margin, above the {self.config.margin_cap:.0%} "
                    "margin_cap; raise max_leverage, lower max_gross, or raise margin_cap deliberately (D-016)"
                )
        sync = getattr(self.venue, "sync_clock", None)
        if callable(sync):
            # Establish the venue offset deterministically instead of leaving it to the first -1021 to
            # discover: the income window (D-030) reads it, and a zero offset there is a silent hour of
            # missing attribution rather than a loud error.
            try:
                logger.info("venue clock offset: %+.1fs", int(await sync()) / 1000.0)
            except Exception as exc:
                if self.config.mainnet_attended or self._resident:
                    raise MainnetExecutionBlocked(
                        "attended pilot could not synchronize the venue clock"
                        if self.config.mainnet_attended
                        else "resident could not synchronize the venue clock"
                    ) from exc
                logger.warning("could not sync the venue clock (%s); the income window falls back to the host", exc)
        self.rules = await self.venue.rules()
        tradable = [symbol for symbol in self.universe if symbol in self.rules and self.rules[symbol].tradable]
        dropped = sorted(set(self.universe) - set(tradable))
        if dropped:
            logger.warning("dropping non-tradable symbols from universe: %s", dropped)
        if not tradable:
            raise RuntimeError("no tradable symbols in the universe")
        if self.config.mainnet_limits is not None and self.config.universe_pinned and dropped:
            raise MainnetExecutionBlocked("approved universe includes contracts that are no longer tradable")
        self.universe = tradable
        # Pair the lists, as the other three mutation sites do.  `live verify` reads only
        # `state.universe`, so persisting the pre-filter list made the reproduction rank over a larger
        # population than the cycle scored - D-042's contract, KILL-027's shape.
        self.state.universe = list(self.universe)
        hedge_probe = getattr(self.venue, "hedge_mode", None)
        if callable(hedge_probe) and await hedge_probe():
            raise RuntimeError("account is in hedge (dual-side) position mode; switch to one-way mode first")
        # DL-X1 / KILL-R19: the second account-shape refusal, in the same place and the same shape as
        # the first.  `getattr` because paper and fake venues do not implement the probe - a venue that
        # cannot report its margin mode is not evidence that the mode is wrong.
        needs = self.strategies_needing_metrics()
        if needs:
            from beidou_data.metrics_snapshot import live_coverage_bars

            coverage = (
                live_coverage_bars(self.metrics_store, self.managed_symbols(), interval_ms=self.config.interval_ms)
                if self.metrics_store is not None
                else 0
            )
            refusal = metrics_refusal(
                needs_metrics=needs,
                live_coverage_bars=coverage,
                required_bars=self.history_bars,
            )
            if refusal is not None:
                raise RuntimeError(refusal)
            raise RuntimeError(f"need metrics for {', '.join(needs)}: the live model input path has no metrics feed")
        # DL-D5 / RISK-G3, in the same place and the same shape as the two refusals above it.  The
        # verification is an attribute rather than a config key on purpose: an operator must not be
        # able to open this gate by editing YAML, because what it asserts is a measurement, and the
        # only thing that may set it is code that has taken one.
        spot_needs = self.strategies_needing_spot()
        if spot_needs:
            refusal = spot_refusal(needs_spot=spot_needs, verification=self.spot_verification)
            if refusal is not None:
                raise RuntimeError(refusal)
            raise RuntimeError(f"need spot for {', '.join(spot_needs)}: the live model input path has no spot feed")
        margin_probe = getattr(self.venue, "margin_mode", None)
        if callable(margin_probe):
            refusal = margin_mode_refusal(
                await margin_probe(),
                expect_multi_assets=self.config.expect_multi_assets,
                symbols=self.managed_symbols(),
            )
            if refusal is not None:
                raise RuntimeError(refusal)
        gate = self.config.account_gate
        first_gated_start = gate is not None and self.state.cycles == 0 and self.state.venue_host is None
        limits = self.config.mainnet_limits
        pilot_started = self.venue_now_ms() if limits is not None and first_gated_start else None
        if self.demo_orders is not None:
            # Read outstanding orders before startup is allowed to cancel any.
            await self.demo_orders.recover()
        account_read_from_ms = self.venue_now_ms()
        snapshot = await startup_reconcile(
            self.venue,
            self.managed_symbols(),
            # a first mainnet start refuses an account with open orders instead of tidying it (AccountGate 2)
            cancel_stale_orders=not self.config.dry_run and not first_gated_start and limits is None,
            require_agreement=self.demo_orders is not None or gate is not None,
        )
        account_read_through_ms = self.venue_now_ms()
        if not snapshot.account.can_trade:
            raise RuntimeError("venue reports canTrade=false for this account")
        if gate is not None:
            # before the first write below (`_ensure_leverage`), so a refused start has sent nothing
            if gate not in (PAPER_DEMO_GATE, CONTINUOUS_PAPER_GATE):
                venue_drawdown_ladder(gate.host, float(self.config.portfolio.vol_target))
            if limits and limits.equity_based:
                limits.at_snapshot(snapshot)
                if first_gated_start and snapshot.account.usdt_equity != snapshot.equity:
                    raise MainnetExecutionBlocked("initial USDT and account equity disagree")
                self.equity_cap = None
            else:
                self.equity_cap = gate.max_equity_usdt()
            refusal = account_gate_refusal(
                gate, self.state, snapshot, cap=self.equity_cap, resident_mock=self._resident_rehearsal
            )
            if refusal is not None:
                raise RuntimeError(refusal)
        if limits is not None:
            if self.state.continuous_budget_digest is not None and not self._continuous_budget:
                raise MainnetExecutionBlocked("cannot reopen a continuous journal without its budget")
            if first_gated_start:
                if self.store.cycles_path.exists() or self.store.trades_path.exists():
                    raise MainnetExecutionBlocked("mainnet trial state is missing for an existing trading record")
                if not math.isfinite(snapshot.equity) or amount(snapshot.equity) != limits.principal_usdt:
                    raise MainnetExecutionBlocked("first mainnet equity does not match the approved trial principal")
            elif self.state.mainnet_pilot_principal != str(limits.principal_usdt.normalize()):
                raise MainnetExecutionBlocked("mainnet trial principal does not match the recorded principal")
            elif self.state.last_income_ms is None:
                self._latch_mainnet_pilot("MAINNET_PILOT_INCOME_BASELINE_LOST")
            if self._continuous_budget:
                self._bind_continuous_budget(first_gated_start)
                if not first_gated_start:
                    await self._check_continuous_flows()
            await self._recover_mainnet_order()
            await self._check_mainnet_open_orders(ordinary=snapshot.open_orders)
        if gate is not None:
            self.state.venue_host = gate.host
            if limits is not None and pilot_started is not None:
                self.state.mainnet_pilot_principal = str(limits.principal_usdt.normalize())
                self.state.mainnet_pilot_started_ms = pilot_started
                self.state.last_income_ms = pilot_started
                self._roll_day(pilot_started, snapshot.equity)
                self.store.save(self.state)
        if limits is not None:
            self._mainnet_pilot_reason(snapshot.equity)
            if self.config.mainnet_attended:
                await self._check_attended_pilot_cash_flows()
        self.state.leaving = [symbol for symbol in self.state.leaving if symbol in snapshot.positions]
        switching_stopped = kill_switch_engaged((self.config.kill_switch_path, *self.config.kill_switch_paths))
        frozen = self._continuous_budget and (
            self.state.continuous_freeze or self.state.mainnet_pilot_day_stop == _utc_day(self.venue_now_ms())
        )
        if frozen:
            actual = await self._mainnet_leverage()
            if any(not self._mainnet_leverage_agrees(symbol, actual) for symbol in snapshot.positions):
                raise MainnetExecutionBlocked("frozen account leverage mismatch")
        elif not self.config.dry_run and not self.state.mainnet_pilot_stop and not switching_stopped:
            if self.config.leverage_mode != "by_vol":
                # The tier memory belongs to `by_vol`.  Any other mode sends its own values below, so a later
                # switch back re-tiers from scratch instead of trusting settings it no longer made.
                self.state.leverage_tiered, self.state.leverage_streaks = [], {}
            await self._ensure_leverage(self.managed_symbols(), reassert=True)
            if limits is not None:
                readback = await self._mainnet_leverage()
                if any(not self._mainnet_leverage_agrees(symbol, readback) for symbol in self.managed_symbols()):
                    raise MainnetExecutionBlocked(
                        "mainnet startup leverage readback did not match the requested settings"
                    )
            self.state.leverage_reasserted_day = _utc_day(
                self.venue_now_ms() if self._resident else self.clock.now_ms()
            )
        self._record_day_anchor(snapshot, account_read_from_ms, account_read_through_ms)
        # A3, and it has to be asked HERE: the line below is what makes the watermark non-None again,
        # so by the time `_ingest_income` reads it the evidence of the loss is already gone.
        await self._note_lost_income_watermark()
        if self.state.last_income_ms is None:
            self.state.last_income_ms = self.clock.now_ms()
        self.state.equity_hwm = max(self.state.equity_hwm or snapshot.equity, snapshot.equity)
        self.store.save(self.state)
        self.store.heartbeat(
            {
                "phase": "ERROR" if self.state.mainnet_pilot_stop else "STARTED",
                **({"error": self.state.mainnet_pilot_stop} if self.state.mainnet_pilot_stop else {}),
                "equity": snapshot.equity,
                "universe": self.universe,
                "leaving": list(self.state.leaving),
                "leverage": dict(self.state.leverage_set),
                "history_bars": self.history_bars,
                "construction": construction_fingerprint(self.config),
                **self.runtime_identity,
                "registry": registry_digest(self.model),
                # R9 beside DL-Q0, on the same terms: until a cycle of this process lands, the heartbeat
                # is the only place that says which RULES it imported.  Gated by the same switch as the
                # cycle row, so the switch keeps meaning what it says.
                **({"governance": policy_digest()} if Policy().record_digest_every_cycle else {}),
                "dry_run": self.config.dry_run,
                "foreign_positions": sorted(snapshot.foreign_positions),
            }
        )
        if snapshot.foreign_positions:
            # DL-L5's last clause: alert, not only log.  These are open positions on the venue that the
            # loop has decided not to manage, and a line in a file nobody reads is exactly what
            # "silent" means to an operator (L1-06's family).
            names = sorted(snapshot.foreign_positions)
            logger.warning("positions outside the managed universe are left untouched: %s", names)
            await self.alerts.send(
                f"北斗启动：有 {len(names)} 个持仓不在本循环管理的 universe 内，保持不动：{', '.join(names)}",
                key="foreign-positions",
            )
        else:
            self.alerts.clear("foreign-positions")
        # AC-L5: the FILTER has been right since DL-L5 and is verified against the real venue (a
        # hand-placed `manual-…` order survived a real reconcile on 2026-09-07).  Telling anyone was
        # the missing half.  A resting order the loop did not place is either the operator's or the
        # leftover of something that crashed, and both are better heard at startup than discovered in
        # a fill.
        foreign_orders = [o.client_order_id for o in snapshot.open_orders if not is_own_order(o.client_order_id)]
        if foreign_orders:
            logger.warning("open orders this loop did not place are left alone: %s", sorted(foreign_orders))
            await self.alerts.send(
                f"北斗启动：有 {len(foreign_orders)} 个挂单不是本循环下的，保持不动："
                f"{', '.join(sorted(foreign_orders))}",
                key="foreign-orders",
            )
        else:
            self.alerts.clear("foreign-orders")
        # DL-L4: what the rebalance window is built from - measured, not assumed.
        self.startup_seconds = max(0.0, (self.clock.now_ms() - started_ms) / 1000.0)
        return snapshot

    async def run(
        self, cycles: int | None = None, *, immediate: bool = False, stop: StopRequested | None = None
    ) -> int:
        """Run ``cycles`` bar cycles (forever when None).  Returns the number of cycles that completed without error."""
        await self.startup()
        attempted = succeeded = 0
        self.rebalance_window = rebalance_window_seconds(
            grace_seconds=self.config.grace_seconds,
            throttle_interval=self.config.throttle_interval_seconds,
            startup_seconds=self.startup_seconds,
        )
        # The bar `immediate` handles below is its own; without `immediate` the last closed bar is part of
        # the gap too, because nothing after this line will ever trade it.
        last_closed = last_closed_bar_open_ms(self.clock.now_ms(), self.config.interval_ms)
        self._record_downtime(before_ms=last_closed if immediate else last_closed + self.config.interval_ms)
        if immediate:
            bar = last_closed_bar_open_ms(self.clock.now_ms(), self.config.interval_ms)
            window = self.rebalance_window
            age = late_seconds(bar, self.config.interval_ms, at_ms=self.clock.now_ms())
            if self.state.last_bar_ms != bar and within_rebalance_window(
                seconds_since_close=age, window_seconds=window
            ):
                attempted += 1
                if await self.guarded_cycle(bar) is not None:
                    succeeded += 1
                self._record_elapsed_bars()
            else:
                # Reconciliation already ran in startup(); what is skipped is only the rebalance, and
                # the skip is recorded rather than inferred - L1-01's error was counting the fills that
                # happened instead of the ones that should not have (KILL-R6).
                #
                # Whether it is a MISS is a separate question from whether it is LATE, and the record
                # answers it: an operator restart a minute after this bar was rebalanced skipped a
                # second rebalance of a bar already traded, which is what anyone would want, while a
                # restart onto a bar the loop never traded skipped the only one it was going to get.
                # Both were charged to M-Q03 until 2026-09-10, so `查重启原因` fired on restarts with
                # nothing to look into.
                self._record_missed_rebalance(
                    bar, age, window, reason=restart_reason(bar_open_ms=bar, last_traded_bar_ms=self.state.last_bar_ms)
                )
        stop = stop or StopRequested()
        while cycles is None or attempted < cycles:
            if stop.requested:
                logger.info("stopping cleanly: %s", stop.reason)
                break
            bar = await wait_for_bar_close(
                self.clock,
                self.config.interval_ms,
                self.config.grace_seconds,
                check=self._idle_check,
                stopping=(lambda: stop.requested) if self._resident else None,
            )
            if stop.requested:  # the signal arrived while we slept through the bar
                logger.info("stopping cleanly before the cycle: %s", stop.reason)
                break
            attempted += 1
            if await self.guarded_cycle(bar) is not None:
                succeeded += 1
            self._record_elapsed_bars()
        return succeeded

    def _record_elapsed_bars(self) -> None:
        self._record_downtime(
            before_ms=last_closed_bar_open_ms(self.clock.now_ms(), self.config.interval_ms) + self.config.interval_ms,
            reason=CYCLE_OVERRUN_REASON,
        )

    def _record_downtime(self, *, before_ms: int, reason: str = DOWNTIME_REASON) -> None:
        """One row per bar that closed while no process was running, up to (not including) ``before_ms``.

        The gap starts after the newest bar the record already names, not after `state.last_bar_ms`:
        that is the last COMPLETED cycle, and a process that failed or backed off before it died has
        already written its own ERROR and SKIPPED rows for the bars after it - charging them again here
        would count one miss twice.  A record with no rows of this process's kind is a first start, and
        a first start owes nothing.
        """
        interval = self.config.interval_ms
        named = [
            int(bar)
            for row in self.store.read_jsonl(self.store.cycles_path)
            if bool(row.get("dry_run")) == self.config.dry_run and isinstance(bar := row.get("bar_open_ms"), int)
        ]
        if self.state.last_bar_ms is not None:
            named.append(int(self.state.last_bar_ms))
        if not named:
            return
        first = max(named) + interval
        owed = max(0, (before_ms - first) // interval)
        if owed == 0:
            return
        if owed > DOWNTIME_MAX_BARS:
            logger.error(
                "%d bars closed with no process running; charging the newest %d (DOWNTIME_MAX_BARS)",
                owed,
                DOWNTIME_MAX_BARS,
            )
            first = before_ms - DOWNTIME_MAX_BARS * interval
        now = self.clock.now_ms()
        window = self.rebalance_window if self.rebalance_window is not None else 0.0
        for bar in range(first, before_ms, interval):
            self._record_missed_rebalance(bar, late_seconds(bar, interval, at_ms=now), window, reason=reason)
        logger.warning(
            "%d bar closes missed (%s .. %s): %s",
            (before_ms - first) // interval,
            datetime.fromtimestamp(first / 1000, tz=UTC).isoformat(),
            datetime.fromtimestamp((before_ms - interval) / 1000, tz=UTC).isoformat(),
            reason,
        )

    def _record_missed_rebalance(
        self, bar_open_ms: int, age_seconds: float, window_seconds: float, *, reason: str
    ) -> None:
        if reason != ALREADY_REBALANCED_REASON:
            self.missed_rebalances += 1
        self.store.append_cycle(
            {
                "bar_open_ms": bar_open_ms,
                "bar": datetime.fromtimestamp(bar_open_ms / 1000, tz=UTC).isoformat(),
                "phase": "SKIPPED",
                "reason": reason,
                "late_seconds": age_seconds,
                "window_seconds": window_seconds,
                "missed_rebalances": self.missed_rebalances,
                "targets": dict(self.state.last_targets),
                "orders": [],
                "dry_run": self.config.dry_run,
            }
        )
        self.store.heartbeat(
            {
                "phase": "SKIPPED",
                "bar_open_ms": bar_open_ms,
                "late_seconds": age_seconds,
                # DL-Q0's two digests, on the ONE heartbeat that gets written before any cycle completes.
                # Without them `live status --check` falls back to the newest cycles row carrying a
                # registry - written by the PREVIOUS process - and reports a disagreement that the
                # restart just resolved, for as long as it takes the next bar to close.  Measured
                # 2026-09-13: an intentional restart at 11:03Z left the check non-zero until 12:00Z,
                # and the hourly job fires at :10, i.e. inside that window every time.  The instrument
                # exists to say what the process is running; the one moment it could not answer was
                # the moment right after that answer changed.
                "registry": registry_digest(self.model),
                **({"governance": policy_digest()} if Policy().record_digest_every_cycle else {}),
                "construction": construction_fingerprint(self.config)["digest"][:12],
                **self.runtime_identity,
                # Which process this reading belongs to.  The heartbeat is one file that whoever runs
                # against this directory overwrites, and the readers of these digests refuse a dry run's
                # answer for the same reason they skip its cycle rows.
                "dry_run": self.config.dry_run,
            }
        )
        if reason == DOWNTIME_REASON:
            return  # `_record_downtime` says it once for the whole gap
        if reason == BACKOFF_REASON:
            logger.warning(
                "failure backoff slept through the close of bar %s (%.1fs ago); counted as a missed rebalance",
                bar_open_ms,
                age_seconds,
            )
        else:
            logger.warning(
                "restart was %.1fs after the bar close (window %.1fs); reconciled but did not rebalance",
                age_seconds,
                window_seconds,
            )

    async def _notify_resident_stop(self) -> None:
        try:
            async with asyncio.timeout(5):
                intent = self.state.mainnet_order_intent or {}
                symbol = intent.get("symbol") or ""
                warning = (
                    f"{symbol} 订单未核实，可能存在无止损仓位，请先在币安检查成交、仓位和条件单。不要重发。"
                    if intent
                    else "保护状态需复核，停机不会自动平仓。请先检查币安仓位和条件单。"
                )
                delivered = await self.alerts.send(
                    f"北斗常驻交易已停机，请立即接管。{warning}原因 {self.state.mainnet_pilot_stop}",
                    key="resident-stop",
                )
                if not delivered:
                    logger.error("resident stop notification was not acknowledged")
        except Exception:
            logger.exception("resident stop notification failed")

    async def guarded_cycle(self, bar_open_ms: int) -> dict[str, Any] | None:
        self._cycle_record = None
        try:
            record = await self.run_cycle(bar_open_ms)
        except Exception as exc:
            self.consecutive_errors += 1
            self.store.save(self.state)
            partial: dict[str, Any] = self._cycle_record or {}
            detail = f"{type(exc).__name__}: {exc}"
            if not str(exc).strip():
                # Timeouts often have no message. Use only the sanitized transport trace.
                for attempt in reversed(partial.get("network") or []):
                    if attempt.get("failure_kind") in {"dns", "dns_tcp", "tls", "response_read", "pool_wait"}:
                        detail += f"最近网络异常 {attempt['failure_kind']} {attempt.get('host')}{attempt.get('path')}"
                        break
            self.store.heartbeat(
                {
                    "phase": "ERROR",
                    "bar_open_ms": bar_open_ms,
                    "error": detail,
                    "consecutive_errors": self.consecutive_errors,
                    # This heartbeat OVERWRITES the one that carried the digests, so it has to carry them
                    # itself or DL-Q0 / R9 lose their answer for the length of the outage.  Measured
                    # 2026-09-15, twelve minutes after the restart that shipped their readers: the
                    # 08:49:16Z restart wrote them correctly, the 09:00Z cycle died on a proxy 503, and
                    # both checks fell to "还没有任何周期记录过 digest" - honest, and still blind, in the
                    # one window these instruments exist for.  An outage is a reason to want the answer.
                    "registry": registry_digest(self.model),
                    **({"governance": policy_digest()} if Policy().record_digest_every_cycle else {}),
                    "construction": construction_fingerprint(self.config)["digest"][:12],
                    **self.runtime_identity,
                    "dry_run": self.config.dry_run,
                }
            )
            # A failed cycle must leave a durable row: the heartbeat is overwritten by the next cycle, so
            # without this the only trace of an outage is a log line (that is how the -1023 on 2026-09-04
            # left no record).  No `equity` key, so the drift check keeps ignoring it; `bar_open_ms` puts it
            # in the right day, and the targets still in force are carried so the daily report stays readable.
            # L3 / KILL-AR-20 reads five keys off this row to ask whether a failed cycle DECIDED
            # anything.  They used to be absent (and `orders` a literal `[]`), so the answer was always
            # "no" and the gate could not fail: `run_cycle` places orders and only then runs
            # `_quarantine`, `_summarize` and `_finish_cycle`, so a raise in any of those three left
            # fills on the venue and a row saying none were placed.  `no_decisions()` is the empty
            # shape; the partial record overlays whatever this cycle got as far as doing.
            decided = soak.no_decisions() | {k: v for k, v in partial.items() if k in soak.DECISION_KEYS}
            self.store.append_cycle(
                {
                    "bar_open_ms": bar_open_ms,
                    "bar": datetime.fromtimestamp(bar_open_ms / 1000, tz=UTC).isoformat(),
                    "phase": "ERROR",
                    "error": detail,
                    "consecutive_errors": self.consecutive_errors,
                    "window_seconds": self.rebalance_window,
                    "targets": dict(self.state.last_targets),
                    "dry_run": self.config.dry_run,
                    **decided,
                    "timing": partial.get("timing", {}),
                    "network": partial.get("network", []),
                    "rebalance_status": (
                        "unknown"
                        if self.state.demo_order_intents or self.state.mainnet_order_intent
                        else partial.get("rebalance_status", "incomplete")
                    ),
                    **({"skipped": partial.get("skipped", [])} if self.config.mainnet_limits is not None else {}),
                    **({"pilot_readback": partial["pilot_readback"]} if "pilot_readback" in partial else {}),
                    **({"batch_budget": partial["batch_budget"]} if "batch_budget" in partial else {}),
                }
            )
            logger.exception("cycle %s failed", bar_open_ms)
            if self._resident and self.state.mainnet_pilot_stop:
                await self._notify_resident_stop()
                raise MainnetExecutionBlocked(self.state.mainnet_pilot_stop) from exc
            if self.state.mainnet_pilot_stop == MAINNET_EQUITY_LIMIT:
                handoff = await self._mainnet_handoff("equity-cap")
                self.store.append_mainnet_handoff(handoff)
                if await self._alert_mainnet_handoff(handoff):
                    raise BreakerTripped(MAINNET_EQUITY_LIMIT) from exc
                raise
            # Deduplicated on the failure's type: a venue that is down for six hours says so once an
            # hour, not six times, and the operator's channel stays readable (DL-L3 / KILL-R7).
            await self.alerts.send(
                f"北斗周期失败（连续第 {self.consecutive_errors} 次）：{detail}",
                key=f"cycle-failed:{type(exc).__name__}",
            )
            if self.consecutive_errors >= self.config.max_consecutive_errors:
                await breaker_stop(
                    self.alerts,
                    consecutive_errors=self.consecutive_errors,
                    detail=detail,
                    original=exc,
                )
            # M-004: back off exponentially, capped at an hour, before the next attempt.  launchd's
            # ThrottleInterval only paces process restarts; a loop that stays up and retries a failing
            # venue every cycle needs its own brake, and the plan capped it at 1h.
            await self._backoff(bar_open_ms)
            return None
        self.consecutive_errors = 0
        self.alerts.clear("cycle-failed")
        return record

    # --- one bar ----------------------------------------------------------------
    @property
    def history_bars(self) -> int:
        """Closed bars requested per cycle: the listing-age filter plus the model's warmup under its real params."""
        return required_history(self.model, self.config.history_bars)

    async def run_cycle(self, bar_open_ms: int) -> dict[str, Any]:
        remaining = (
            None
            if self.rebalance_window is None
            else self.rebalance_window - late_seconds(bar_open_ms, self.config.interval_ms, at_ms=self.clock.now_ms())
        )
        with capture_network(), read_budget(remaining), checked_submission(lambda: self._check_cycle_time(bar_open_ms)):
            return await self._run_cycle(bar_open_ms)

    async def _run_cycle(self, bar_open_ms: int) -> dict[str, Any]:
        config = self.config
        self._cycle_record = {
            "bar_open_ms": bar_open_ms,
            "timing": {"started_ms": self.clock.now_ms(), "phase": "universe"},
            "network": network_readings(),
            **self.runtime_identity,
            **soak.no_decisions(),
        }
        self._check_cycle_time(bar_open_ms)
        if config.mainnet_limits is not None:
            await self._recover_mainnet_order()
        demo_recovery_blocked = False
        if self.demo_orders is not None:
            self._cycle_record["timing"]["phase"] = "order_recovery"
            recovering = bool(self.state.demo_order_intents)
            try:
                await self.demo_orders.recover()
            except DemoReconciliationRequired:
                demo_recovery_blocked = True
            finally:
                if recovering:
                    self._own_orders = None
        self._cycle_record["timing"]["phase"] = "universe"
        universe_update = await self._maybe_refresh_universe(bar_open_ms)
        self._cycle_record["universe_update"] = universe_update
        managed = self.managed_symbols()
        remaining = (
            None
            if self.rebalance_window is None
            else max(
                0.0, self.rebalance_window - late_seconds(bar_open_ms, config.interval_ms, at_ms=self.clock.now_ms())
            )
        )
        timing = self._cycle_record["timing"]
        async with asyncio.timeout(remaining):
            timing["phase"] = "model_inputs"
            inputs = await model_inputs(self.market, self.model, managed, config.interval, self.history_bars)
            usable = inputs.bars
            mark = getattr(self.venue, "mark", None)
            if callable(mark):  # paper venue: marks follow the newest closed bar
                mark(latest_closes(usable))
            timing["market_ready_ms"] = self.clock.now_ms()
            timing["phase"] = "clock"
            clock = await self._clock_skew()
            timing["phase"] = "snapshot"
            if self.demo_orders is not None or config.mainnet_limits is not None:
                self.rules = await self.venue.rules()
            account_read_from_ms = self.venue_now_ms()
            snapshot = await take_snapshot(self.venue, managed)
            account_read_through_ms = self.venue_now_ms()
        if config.mainnet_limits is not None and self._mainnet_pilot_reason(snapshot.equity) == MAINNET_EQUITY_LIMIT:
            self._check_mainnet_pilot_completion()
        self._cycle_record["timing"]["inputs_ready_ms"] = self.clock.now_ms()
        self._check_cycle_time(bar_open_ms)
        timing["phase"] = "income"
        self._record_day_anchor(snapshot, account_read_from_ms, account_read_through_ms)
        if config.mainnet_limits is not None:
            self._mainnet_pilot_reason(snapshot.equity)
        self.state.leaving = [symbol for symbol in self.state.leaving if symbol in snapshot.positions]
        flows = (
            {"total": 0.0, "rows": 0, "by_type": {}, "rebaselined": False}
            if config.dry_run or demo_recovery_blocked
            else await self._ingest_income(bar_open_ms, snapshot.equity, balance_read_from_ms=account_read_from_ms)
        )
        self._check_cycle_time(bar_open_ms)
        timing["phase"] = "probes_and_risk"
        probes = await self._check_probes(bar_open_ms)
        ladder = await self._risk_ladder(bar_open_ms)
        self._cycle_record["risk_ladder"] = ladder
        timing["phase"] = "model"
        verification_inputs = {
            "universe": list(self.universe),
            "leaving": [symbol for symbol in managed if symbol not in self.universe],
            "previous": self.state.last_contributions,
            "stopped_books": sorted(self.state.stopped_books),
        }
        targets = self.model.targets(
            usable,
            inputs.funding,
            previous=self.state.last_contributions,
            funding_history=inputs.funding_history,
            # P1-01 / DL-Q1: the cross-sectional population is the universe this cycle manages, declared
            # rather than inferred from whichever frames came back.  `leaving` names are excluded: they
            # are held only to be reduced out (D-014), and research ranks against members, not exits.
            reference_symbols=list(self.universe),
        )
        verification_inputs["model_targets"] = dict(targets.weights)
        latest_bar_ms = int(targets.as_of.timestamp() * 1000)
        expected = bar_open_ms + int(clock.get("whole_bars") or 0) * config.interval_ms
        if self.rebalance_window is not None and latest_bar_ms != expected:
            raise RuntimeError(f"cycle bar mismatch: expected {expected}, model {latest_bar_ms}")
        self._check_cycle_time(bar_open_ms)
        # Equity repricing is not attributed drawdown. See docs/CONTINUOUS_EXECUTION.md before enabling D-015.
        hwm = max(self.state.equity_hwm or snapshot.equity, snapshot.equity)
        self.state.equity_hwm = hwm
        drawdown = 0.0 if hwm <= 0 else max(0.0, 1.0 - snapshot.equity / hwm)
        # D-017's overlay throttle (disabled) and R8's ladder are different rules on different
        # rulers; they multiply rather than one shadowing the other.
        scalar = drawdown_scalar(drawdown, config.throttle) * float(ladder["scalar"])
        raw = {symbol: float(weight) for symbol, weight in targets.weights.items()}
        for symbol in managed:
            raw.setdefault(symbol, 0.0)
        dropped_inputs = await self._hold_dropped(raw, inputs.dropped)
        for symbol in dropped_inputs["held"]:
            raw[symbol] = snapshot.weights().get(symbol, 0.0)
        # D-014's exit side follows positions, but its ENTRY side follows the universe.  Reading `leaving`
        # here instead of the universe left a hole: `leaving` is filtered to symbols that still hold a
        # position a few lines above, so the cycle after a departing symbol is flattened it is still in
        # `managed` (that list was built before the filter), the model still scores it, and nothing zeroes
        # it - the loop opened a fresh 952 USDT long in a symbol that had left the pool the day before.
        pool = set(self.universe)
        for symbol in raw:
            if symbol not in pool:
                raw[symbol] = 0.0
        # The pre-throttle weights this cycle actually produced, which is what the NEXT cycle holds
        # onto for any symbol whose bars go missing.  Written here rather than in `_finish_cycle`
        # because that is where `raw` exists; persisted by the same `store.save`.
        self.state.last_raw_targets = dict(raw)
        throttled = {symbol: weight * scalar for symbol, weight in raw.items()}
        # exit overlay (D-012): venue positions are the reference, state persists across restarts
        adjusted, exit_states, exit_events = self.exits.apply(
            throttled,
            positions=snapshot.positions,
            bars=usable,
            states=self.state.exit_states,
            bar_open_ms=bar_open_ms,
        )
        if self.exits.enabled:
            self.state.exit_states = {**self.state.exit_states, **exit_states}
        decision = evaluate_guards(
            adjusted,
            current_weights=snapshot.weights(),
            kill_switch=demo_recovery_blocked
            or kill_switch_engaged((config.kill_switch_path, *config.kill_switch_paths)),
            equity=snapshot.equity,
            day_start_equity=self.state.day_start_equity,
            latest_bar_ms=latest_bar_ms,
            expected_bar_ms=bar_open_ms,
            interval_ms=config.interval_ms,
            params=config.guards,
            usdt_equity=snapshot.account.usdt_equity,
            daily_baseline_required=self._uses_usdt_day_anchor(),
            daily_equity=snapshot.account.usdt_equity if self._uses_usdt_day_anchor() else None,
        )
        ranking_failed = bool(
            getattr(self.pool, "independent", False) and universe_update and universe_update.get("error")
        )
        if ranking_failed:
            decision.allow_increase = False
            decision.reasons.append("MAINNET_POOL_UNAVAILABLE")
            await self.alerts.send(
                "北斗主网全市场排名不可用，暂停增仓并保留减仓和退出，下个小时重试", key="mainnet-pool"
            )
        if self._continuous_budget:
            freeze = self._mainnet_pilot_reason(snapshot.equity)
            if freeze:
                decision.allow_increase = False
                if freeze not in decision.reasons:
                    decision.reasons.append(freeze)
        corrections = (
            correction_targets(snapshot, config.guards, decision.targets, self.sizing_equity(snapshot.equity))
            if (self.demo_orders is not None or config.mainnet_limits is not None) and not decision.skip_cycle
            else {}
        )
        if corrections:
            decision.allow_increase = False
            decision.targets = dict.fromkeys(decision.targets, 0.0) | corrections
            decision.reasons.append("ACTUAL_LIMIT_CORRECTION")
        record: dict[str, Any] = {
            **self._cycle_record,
            "bar_open_ms": bar_open_ms,
            "bar": datetime.fromtimestamp(bar_open_ms / 1000, tz=UTC).isoformat(),
            "as_of_ms": latest_bar_ms,
            "equity": snapshot.equity,
            # L1-10: how much of that equity is collateral rather than USDT.  Recorded, not subtracted:
            # the ladder and the vol sizing still divide by `equity`.  The gross cap reads the USDT slice
            # when `max_gross_denominator` says so (risk-g11-denominator, 2026-09-28), and from this block
            # a reader can recompute the cap each bar was held to.  It also tells a BTC-driven drawdown from
            # a real one.
            "collateral": collateral_share(equity=snapshot.equity, usdt_equity=snapshot.account.usdt_equity),
            # R8's ruler (`attributed_drawdown_state`) needs the book's OPEN P&L, not only what it has
            # realised: an income-only path learns about a drawdown after the position is closed, which
            # over 2021-2026 meant the ladder never fired at all.  Managed positions only - a foreign
            # position is not this book's.  The venue supplies the figure; `Position.unrealized_pnl` is
            # what the parser already reads off `positionRisk`.
            "unrealized": sum(position.unrealized_pnl for position in snapshot.positions.values()),
            "gross_before": snapshot.gross_notional(),
            "positions_before": {
                symbol: {"qty": position.qty, "mark": position.mark_price, "notional": position.notional}
                for symbol, position in snapshot.positions.items()
            },
            "verification_inputs": verification_inputs,
            "rebalance_status": "incomplete",
            # M-007 is about the standing book, not about what one cycle's orders ask for: record the
            # initial margin the positions already consume so the daily report can read a real series.
            "margin_usage": snapshot.margin_usage(self.state.leverage_set, config.leverage),
            "margin_fields_reliable": snapshot.account.margin_fields_reliable,
            "guard_reasons": list(decision.reasons),
            "skip": decision.skip_cycle,
            "dry_run": config.dry_run,
            "universe": list(self.universe),
            "leaving": list(self.state.leaving),
            "universe_update": universe_update,
            "inputs": inputs.to_dict(),
            # What the loop DID about `inputs.dropped`, next to the list itself.  The list has been in
            # this row since the beginning and had no reader anywhere in the tree (D-041 / DL-Q0's
            # shape: written down, nobody reads it); this is the reader's own record.
            "dropped_inputs": dropped_inputs,
            # G6: were the bars above plausible as prices?  Read by the daily report and by nothing here.
            "bar_sanity": inputs.sanity,
            "construction": construction_fingerprint(config)["digest"],
            # DL-G9: the same construction, restricted to what a validation report can describe, so a
            # later reader can compare the two as strings.  Cheap enough to write every cycle (16 chars),
            # and writing it only on change would make a row's meaning depend on finding an earlier row.
            "evidence_construction": evidence_construction_of(config),
            # ...and the full payload once per process, which is once per possible change.
            **({} if self._construction_recorded else {"construction_full": construction_fingerprint(config)}),
            # DL-Q0: which registry this PROCESS is running, not which one is on disk (KILL-Q15).
            "registry": registry_digest(self.model),
            # R9, the same instrument pointed at the rules: which governance thresholds this process is
            # running under.  KILL-Q15 was a registry edited on disk while the loop held the old model for
            # 96 cycles; a policy edited on disk would be the same failure with promotions attached.
            # Read back by `live status --check`, which is what turns it from a number into an
            # instrument.  Conditional on the rule's own switch: `record_digest_every_cycle` was in
            # `policy_digest()` - so the digest PROMISED that changing it was visible - while nothing
            # consulted it, which is a threshold that looks live and is dead.
            **({"governance": policy_digest()} if Policy().record_digest_every_cycle else {}),
            "clock": clock,
            "external_flows": flows,
            "throttle": {"scalar": scalar, "drawdown": drawdown, "equity_hwm": hwm},
            "risk_ladder": ladder,
            "exit_events": exit_events,
            "probes": probes,
            "targets": decision.targets,
            # The stage-1 sizing divisor per symbol, so the daily report can show that risk IS
            # adapted per symbol - in the weight, where it belongs - next to the exchange leverage,
            # which is uniform by construction and adapts to nothing (D-037).  `getattr` because
            # this is observability: a model that cannot supply it must still be able to trade.
            "asset_vol": dict(getattr(targets, "asset_vol", {}) or {}),
            # The construction describing ITSELF, which until now it could not.  `vol_target` says what
            # the book asks for; `ex_ante` is what the weights leaving the model actually carry, after
            # `combine_books` has summed sleeves without re-targeting (a 1/3 sleeve took the 2026-09-07
            # book from 32.24% vol to 35.66%) and after `max_weight` has taken some back off - and
            # `clipped` is how much it took, which 49 of 95 cycles' worth of counts could not say
            # (GAP-AM02).  Both `None` when the model could not compute them, never 0.0: the same rule
            # `enforced: false` follows elsewhere (D-035), because a book that is warming up and a book
            # at zero volatility are different facts.
            "book_vol": {
                "target": config.portfolio.vol_target,
                "ex_ante": getattr(targets, "portfolio_vol", None),
                "clipped_risk_share": getattr(targets, "clipped_risk_share", None),
            },
            # DL-X1 / M-Q06: how far the nearest liquidation is, in the daily-vol units `exits`
            # already speaks.  Foreign positions are in it: under cross margin a liquidation is an
            # account event, and D-014's "leave them alone" is about not TRADING them, not about not
            # looking at them.  They have no `asset_vol`, which is why the view counts what it cannot
            # measure separately from what the venue says is out of reach.
            "min_liq_distance": liquidation_view(
                positions=[*snapshot.positions.values(), *snapshot.foreign_positions.values()],
                daily_vol=daily_vol_from_annual(dict(getattr(targets, "asset_vol", {}) or {})),
            ),
            # M-018: what the crowding modifier DID this bar, not merely that its input arrived.
            # `inputs.funding_history` says a frame was fetched; it stayed true for 37 cycles while the
            # modifier was inert because the process held crowding_window 0 (D-042's correction).  Two
            # counts, because under `conviction_mode: sign` a shrink only matters when it drops the
            # score under `entry_threshold` - the rest are absorbed by the +-1 rewrite.
            "crowding": _crowding_effect(self.model, inputs),
            "orders": [],
            "skipped": [],
        }
        # The same object the rest of this method mutates.  `guarded_cycle` reads it when a cycle
        # raises, so an ERROR row can carry the decisions already taken instead of asserting none.
        self._cycle_record = record
        await self._announce_guards(decision, bar_open_ms)
        # M-Q06.  Before the skip check on purpose: a book approaching liquidation while a guard has
        # stopped it trading is exactly the state an operator needs told about, and it is the state in
        # which the loop will do nothing about it on its own.
        breach = liquidation_alert(record["min_liq_distance"], threshold=self.config.min_liq_distance)
        if breach is not None:
            await self.alerts.send(breach, key="liquidation-distance")
        if self.equity_cap is not None:
            record["equity_cap"] = {"cap": self.equity_cap, "sizing_equity": self.sizing_equity(snapshot.equity)}
            if snapshot.equity > self.equity_cap:
                await self.alerts.send(
                    f"北斗实盘：权益 {snapshot.equity:,.0f} U 超过上限 {self.equity_cap:,.0f} U，"
                    "按上限定仓位，不再加风险",
                    key="equity-cap",
                )
            else:
                self.alerts.clear("equity-cap")
        if decision.skip_cycle:
            self._check_mainnet_pilot_completion(record)
            if config.mainnet_attended:
                raise MainnetExecutionBlocked("attended pilot skipped the scheduled rebalance")
            record["rebalance_status"] = "guard_skip"
            record["metrics_snapshot"] = await self._snapshot_metrics()
            self._finish_cycle(
                record, targets.contributions, getattr(targets, "book_weights", None), latest_closes(usable)
            )
            return record
        self._check_cycle_time(bar_open_ms)
        timing["phase"] = "plan_and_execute"
        timing["plan_ready_ms"] = self.clock.now_ms()
        if not config.dry_run and decision.allow_increase and self.state.pending_pool_leverage:
            names = [symbol for symbol in self.state.pending_pool_leverage if symbol in self.universe]
            if names:
                await self._ensure_leverage(names)
            self.state.pending_pool_leverage = []
        liquidity = self._liquidity(usable) if config.rebalance.max_participation > 0 else None
        decision_closes = latest_closes(usable)
        orders, skipped = plan_rebalance(
            decision.targets,
            managed_symbols=managed,
            equity=self.sizing_equity(snapshot.equity),
            positions=snapshot.positions,
            prices=snapshot.prices,
            rules=self.rules,
            bar_open_ms=bar_open_ms,
            params=config.rebalance,
            liquidity=liquidity,
            # R8's ladder shrinks every weight by one scalar, and `no_trade_rel_band` used to eat the
            # first rung's whole 25% before it reached the venue.  The ladder's own state is what
            # lifts the relative band off reductions - the rung is a risk action, not a rebalance.
            deescalating=bool(ladder.get("acting")),
            mandatory_reductions=corrections.keys(),
        )
        if ranking_failed:
            skipped.extend(
                {"symbol": o.symbol, "reason": "MAINNET_POOL_UNAVAILABLE"} for o in orders if not o.reduce_only
            )
            orders = [o for o in orders if o.reduce_only]
        margin_debit = 0.0
        if config.leverage_mode == "by_vol" and decision.allow_increase:
            # `by_vol`: after the orders are planned - leverage decides none of them - and before the pre-check,
            # so the pre-check reads the settings this cycle's orders will actually meet at the venue.
            record["leverage_tiers"] = await self._retier_leverage(targets, decision.targets, snapshot)
            margin_debit = record["leverage_tiers"].get("margin_debit", 0.0)
        if (
            orders
            and self.demo_orders is None
            and (config.mainnet_limits is None or config.mainnet_limits.planned_gross_usdt is None)
        ):
            orders, margin = scale_orders_to_margin(
                orders,
                max(0.0, snapshot.available_margin(self.state.leverage_set, config.leverage) - margin_debit),
                self.state.leverage_set,
                self.rules,
                buffer=config.margin_buffer,
                default_leverage=config.leverage,
            )
            record["margin"] = margin
            skipped.extend(margin.get("dropped", []))
        record["skipped"] = skipped
        reports = await self._execute_orders(
            orders,
            record,
            bar_open_ms=bar_open_ms,
            decision_closes=decision_closes,
            snapshot=snapshot,
            margin_debit=margin_debit,
        )
        if self.demo_orders is not None or config.mainnet_limits is not None:
            checked = await take_snapshot(self.venue, self.managed_symbols()) if reports else snapshot
            limit_violation = exposure_refusal(checked, config.guards)
            if limit_violation:
                record["actual_exposure_limit"] = limit_violation
                await self.alerts.send(f"北斗实仓风控 {limit_violation}", key="actual-exposure-limit")
            else:
                self.alerts.clear("actual-exposure-limit")
        statuses = {report.status for report in reports}
        if "UNKNOWN" in statuses:
            record["rebalance_status"] = "unknown"
        elif record.get("actual_exposure_limit"):
            record["rebalance_status"] = "risk_limit"
        elif statuses == {"REJECTED"}:
            record["rebalance_status"] = "rejected"
            await self.alerts.send("北斗本轮委托全部被拒，需核对账户与交易所状态", key="all-orders-rejected")
        else:
            record["rebalance_status"] = "completed"
            if statuses & {"FILLED", "PARTIAL"}:
                self.alerts.clear("all-orders-rejected")
        if config.mainnet_attended:
            await self._readback_attended_pilot(record)
        elif (
            config.mainnet_limits is not None
            and reports
            and self.equity_cap is not None
            and (await self.venue.account()).equity > self.equity_cap
        ):
            if self._continuous_budget:
                self._freeze_increases()
            else:
                self._latch_mainnet_pilot(MAINNET_EQUITY_LIMIT)
        self._check_mainnet_pilot_completion(record)
        record["quarantined"] = await self._quarantine(reports)
        record["summary"] = _summarize(reports, record["orders"] if config.dry_run else [])
        if self.deadman_url and record["rebalance_status"] == "completed":
            # After the orders are out: a ping may take its whole timeout, the rebalance window is about
            # 90 s.  Not in `_finish_cycle`, which a guard-skipped cycle also reaches: nothing traded or
            # exited there, so it is not the OK the service is being told about.
            record["deadman"] = await deadman.ping(self.deadman_url)
        record["metrics_snapshot"] = await self._snapshot_metrics()
        self._finish_cycle(record, targets.contributions, getattr(targets, "book_weights", None), latest_closes(usable))
        return record

    def _check_cycle_time(self, bar_open_ms: int) -> None:
        if self.rebalance_window is None:
            return
        now = self.clock.now_ms()
        age = late_seconds(bar_open_ms, self.config.interval_ms, at_ms=now)
        next_bar_closed = last_closed_bar_open_ms(now, self.config.interval_ms) > bar_open_ms
        if next_bar_closed or not within_rebalance_window(
            seconds_since_close=age, window_seconds=self.rebalance_window
        ):
            raise TimeoutError(
                f"cycle deadline exceeded: bar {bar_open_ms}, age {age}s, window {self.rebalance_window}s"
            )

    async def _place(self, order: PlannedOrder, *, before_submit: Callable[[], None] | None = None) -> ExecutionReport:
        def check_and_record() -> None:
            if self.rebalance_window is not None:
                self._check_cycle_time(int((self._cycle_record or {})["bar_open_ms"]))
            if before_submit is not None:
                before_submit()

        return await execute_order(
            self.venue,
            order,
            self.clock,
            poll_attempts=self.config.poll_attempts,
            poll_interval_seconds=self.config.poll_interval_seconds,
            retry_fill_price=self._resident or (self.demo_orders is not None and self.config.mainnet_limits is None),
            before_submit=check_and_record if before_submit is not None or self.rebalance_window is not None else None,
        )

    def _record_fill(
        self,
        report: ExecutionReport,
        record: dict[str, Any],
        *,
        bar_open_ms: int,
        decision_closes: Mapping[str, float],
        at_ms: int | None = None,
    ) -> None:
        """Keep the completion time and decision close for every fill. See docs/CONTINUOUS_EXECUTION.md."""
        self.store.append_trade(
            {
                "bar_open_ms": bar_open_ms,
                "late_seconds": late_seconds(
                    bar_open_ms,
                    self.config.interval_ms,
                    at_ms=self.clock.now_ms() if at_ms is None else at_ms,
                ),
                "decision_close": decision_closes.get(report.order.symbol),
                **({"close_shares": self._close_shares(report.order)} if report.order.reduce_only else {}),
                **report.to_dict(),
            }
        )
        self._remember_order(report)
        record["orders"].append(report.to_dict())

    async def _check_mainnet_open_orders(self, *, ordinary: Sequence[OrderAck] | None = None) -> None:
        has_algo = getattr(self.venue, "has_open_algo_orders", None)
        if not callable(has_algo):
            raise MainnetExecutionBlocked("mainnet conditional order book cannot be read")
        ordinary = await self.venue.open_orders() if ordinary is None else ordinary
        if ordinary or await has_algo():
            raise MainnetExecutionBlocked("mainnet account has outstanding ordinary or conditional orders")

    async def _demo_leverage_refusal(self, snapshot: Snapshot, symbol: str) -> str | None:
        readback = getattr(self.venue, "configured_leverage", None)
        if not callable(readback):
            return "LEVERAGE_UNVERIFIED"
        actual = (await readback()).get(symbol)
        position = snapshot.positions.get(symbol)
        if not actual or actual != self.state.leverage_set.get(symbol):
            return "LEVERAGE_READBACK_MISMATCH"
        if position is not None and position.leverage != actual:
            return "LEVERAGE_READBACK_MISMATCH"
        return await self._live_account_shape_refusal()

    async def _live_account_shape_refusal(self) -> str | None:
        hedge = getattr(self.venue, "hedge_mode", None)
        margin = getattr(self.venue, "margin_mode", None)
        if callable(hedge) and await hedge():
            return "ACCOUNT_HEDGE_MODE"
        if callable(margin) and margin_mode_refusal(
            await margin(), expect_multi_assets=self.config.expect_multi_assets, symbols=self.managed_symbols()
        ):
            return "ACCOUNT_MARGIN_MODE"
        return None

    async def _mainnet_leverage(self) -> Mapping[str, int]:
        readback: Callable[[], Awaitable[Mapping[str, int]]] | None = getattr(self.venue, "configured_leverage", None)
        if not callable(readback):
            raise MainnetExecutionBlocked("mainnet configured leverage cannot be read")
        return await readback()

    def _mainnet_leverage_agrees(self, symbol: str, readback: Mapping[str, int]) -> bool:
        limits = self.config.mainnet_limits
        assert limits is not None
        actual = readback.get(symbol, 0)
        cap = min(limits.leverage, limits.leverage_ceiling)
        return type(actual) is int and 0 < actual <= cap and actual == self.state.leverage_set.get(symbol)

    def _latch_mainnet_stop(self, intent: MainnetOrderIntent) -> None:
        paths = (self.config.kill_switch_path, *self.config.kill_switch_paths)
        if not all(path.exists() for path in paths):
            engage_kill_switches(paths, f"mainnet order requires reconciliation: {intent.client_order_id}\n")

    def _latch_mainnet_pilot(self, reason: str) -> None:
        if not self.state.mainnet_pilot_stop:
            self.state.mainnet_pilot_stop = reason
            self.store.save(self.state)
            logger.error("mainnet pilot stopped: %s", reason)
        paths = (self.config.kill_switch_path, *self.config.kill_switch_paths)
        if not all(path.exists() for path in paths):
            engage_kill_switches(paths, f"{self.state.mainnet_pilot_stop}\n")

    def _continuous_protection_terms(self) -> tuple[str, ...]:
        return ()

    def _bind_continuous_budget(self, initial: bool) -> None:
        # A new principal or policy needs a separately reconciled journal.
        terms = (
            construction_fingerprint(self.config)["digest"],
            self.equity_cap,
            self._continuous_protection_terms(),
        )
        digest = hashlib.sha256(json.dumps(terms).encode()).hexdigest()
        if initial:
            self.state.continuous_budget_digest = digest
        elif self.state.continuous_budget_digest != digest:
            raise MainnetExecutionBlocked("continuous budget missing or changed since startup")
        elif not self.state.day or not self.state.day_start_equity or self.state.day_start_equity <= 0:
            raise MainnetExecutionBlocked("missing continuous daily equity baseline")

    async def _check_continuous_flows(self) -> None:
        # Paper income excludes the lower endpoint. Recheck that millisecond for a late transfer.
        since, now = self.state.last_income_ms, self.venue_now_ms()
        if since is None or since > now:
            self._latch_mainnet_pilot("MAINNET_PILOT_INCOME_CLOCK_MISMATCH")
            raise MainnetExecutionBlocked("unverified continuous income window")
        rows = await self.venue.income(max(0, since - 1), now)
        if any(row.get("incomeType") not in INCOME_TYPES for row in rows):
            self._latch_mainnet_pilot("MAINNET_PILOT_EXTERNAL_CASH_FLOW")
            raise MainnetExecutionBlocked("continuous cash flow requires a new baseline")

    def _freeze_increases(self, reason: str = "PAPER_PROFIT_CAP_FREEZE") -> None:
        if not self._continuous_budget:
            raise MainnetExecutionBlocked("continuous risk policy has no live release")
        if self.state.continuous_freeze is None:
            self.state.continuous_freeze = reason
            try:
                self.store.save(self.state)
            except Exception:
                self.state.continuous_freeze = None
                raise

    def _mainnet_pilot_reason(self, equity: float) -> str | None:
        limits = self.config.mainnet_limits
        assert limits is not None
        reason = self.state.mainnet_pilot_stop
        if reason is None:
            if limits.total_loss_reached(equity):
                reason = "MAINNET_PILOT_TOTAL_LOSS"
            elif (
                limits.continuous_loss_usdt is not None
                and limits.principal_usdt - amount(equity) >= limits.continuous_loss_usdt
            ):
                self._freeze_increases("PAPER_TOTAL_LOSS_FREEZE")
            elif self.equity_cap is not None and equity > self.equity_cap:
                if self._continuous_budget:
                    self._freeze_increases()
                else:
                    reason = MAINNET_EQUITY_LIMIT
        day = _utc_day(self.venue_now_ms())
        if reason is None and self.config.mainnet_attended:
            started = self.state.mainnet_pilot_started_ms
            if started is None or _utc_day(started) != day:
                reason = "MAINNET_PILOT_WINDOW_ENDED"
        if reason is not None:
            self._latch_mainnet_pilot(reason)
            return reason
        if self.state.day == day:
            start = self.state.day_start_equity
            if limits.equity_based:
                if not start or not math.isfinite(start) or start <= 0 or limits.daily_loss_reached(equity, start):
                    return "MAINNET_DAILY_LOSS_LIMIT"
                return self.state.continuous_freeze
            if (
                self.state.mainnet_pilot_day_stop != day
                and start
                and math.isfinite(start)
                and limits.daily_loss_reached(equity, start)
            ):
                self.state.mainnet_pilot_day_stop = day
                self.store.save(self.state)
            if self.state.mainnet_pilot_day_stop == day:
                return "MAINNET_DAILY_LOSS_LIMIT"
        if self._continuous_budget and self.state.continuous_freeze:
            return self.state.continuous_freeze
        return None

    def _check_mainnet_pilot_completion(self, record: dict[str, Any] | None = None) -> None:
        if self.state.mainnet_pilot_stop:
            raise MainnetExecutionBlocked(f"mainnet pilot stopped: {self.state.mainnet_pilot_stop}")
        if self.state.mainnet_pilot_day_stop == _utc_day(self.venue_now_ms()):
            limits = self.config.mainnet_limits
            if (
                limits is not None
                and limits.planned_gross_usdt is not None
                and not self.config.mainnet_attended
                and record is not None
                and all(order.get("reduce_only") for order in record.get("orders", []))
            ):
                reasons = record.setdefault("guard_reasons", [])
                if "MAINNET_DAILY_LOSS_LIMIT" not in reasons:
                    reasons.append("MAINNET_DAILY_LOSS_LIMIT")
                return
            raise MainnetExecutionBlocked("mainnet pilot daily loss stop is active")

    async def _check_attended_pilot_cash_flows(self) -> None:
        if self.state.mainnet_pilot_stop:
            return
        started, now = self.state.mainnet_pilot_started_ms, self.venue_now_ms()
        if started is None or now < started or _utc_day(now) != _utc_day(started):
            self._latch_mainnet_pilot("MAINNET_PILOT_WINDOW_ENDED")
            return
        rows = await self.venue.income(started, now)
        if external_flows(rows)["rows"]:
            self._latch_mainnet_pilot("MAINNET_PILOT_EXTERNAL_CASH_FLOW")

    async def _readback_attended_pilot(self, record: dict[str, Any]) -> None:
        try:
            await self._check_attended_pilot_cash_flows()
            snapshot = await take_snapshot(self.venue, self.managed_symbols())
            if not snapshot.positions_agree():
                raise MainnetExecutionBlocked("attended pilot account and position endpoints disagree")
            await self._check_mainnet_open_orders()
        except Exception:
            self._latch_mainnet_pilot("MAINNET_PILOT_FINAL_READBACK_FAILED")
            raise
        limits = self.config.mainnet_limits
        assert limits is not None and self.equity_cap is not None
        self._mainnet_pilot_reason(snapshot.equity)
        _, exposure_problem = limits.checked_exposure(snapshot)
        if exposure_problem or snapshot.foreign_positions:
            self._latch_mainnet_pilot("MAINNET_PILOT_FINAL_EXPOSURE")
        record["pilot_readback"] = {"positions": len(snapshot.positions), "ordinary_orders": 0, "conditional_orders": 0}
        if snapshot.positions:
            logger.warning("attended pilot requires operator handoff of %d open positions", len(snapshot.positions))

    async def _intent_agrees(self, intent: MainnetOrderIntent, ack: OrderAck | None) -> bool:
        if ack is None or not ack.is_terminal:
            return False
        account, positions = await gather_reads(self.venue.account(), self.venue.positions())
        # A new open can be temporarily absent from either or both reads. Only re-read
        # after a matching terminal fill. Never retry a write or accept conflicting sizes.
        left = {s: amount(p.qty) for s, p in account.positions.items() if p.qty}
        right = {s: amount(p.qty) for s, p in positions.items() if p.qty}
        sym = intent.symbol
        if (
            self._resident
            and not intent.reduce_only
            and intent.qty_before is not None
            and Decimal(intent.qty_before) == 0
            and ack.filled
            and intent.matches_terminal_ack(ack)
            and (sym not in left or sym not in right)
        ):
            expected = left | {sym: ack.executed_qty * ack.side.sign}
            previous = {s: q for s, q in expected.items() if s != sym}
            if left not in (previous, expected) or right not in (previous, expected):
                return False
            await self.clock.sleep(0.25)
            account, positions = await gather_reads(self.venue.account(), self.venue.positions())
            if any(
                {s: amount(p.qty) for s, p in book.items() if p.qty} != expected
                for book in (account.positions, positions)
            ):
                return False
        elif left != right:
            return False
        position = positions.get(intent.symbol)
        return intent.agrees_with(ack, position.qty if position else 0.0)

    def _mainnet_order_logged(self, ack: OrderAck) -> bool:
        return any(matches_ack(row, ack) for row in reversed(self.store.read_jsonl(self.store.trades_path)))

    def _clear_mainnet_intent(self) -> None:
        pending = self.state.mainnet_order_intent
        self.state.mainnet_order_intent = {}
        try:
            self.store.save(self.state)
        except Exception:
            self.state.mainnet_order_intent = pending
            raise

    async def reconcile_mainnet_order(self) -> bool:
        """Recover an existing intent without starting the trading loop or submitting an order."""
        gate = self.config.account_gate
        if gate is None or self.state.venue_host != gate.host:
            raise MainnetExecutionBlocked("reconciliation requires the recorded mainnet state for this venue")
        if not self.state.mainnet_order_intent:
            return False
        await self._recover_mainnet_order()
        return True

    async def _recover_mainnet_order(self) -> None:
        if not self.state.mainnet_order_intent:
            return
        intent = MainnetOrderIntent(**self.state.mainnet_order_intent)
        self._latch_mainnet_stop(intent)
        if not all(path.is_file() for path in (self.config.kill_switch_path, *self.config.kill_switch_paths)):
            raise MainnetExecutionBlocked("cannot reconcile the mainnet order until every kill switch is engaged")
        ack = await self.venue.query_order(intent.symbol, intent.client_order_id)
        if not await self._intent_agrees(intent, ack):
            raise MainnetExecutionBlocked(f"mainnet order {intent.client_order_id} is still unresolved")
        assert ack is not None
        if not intent.reduce_only:
            limits = self.config.mainnet_limits
            ceiling = (
                amount(float(intent.approved_order_usdt))
                if intent.approved_order_usdt
                else (limits.order_usdt if limits is not None else None)
            )
            if ceiling is None:
                raise MainnetExecutionBlocked("recovering a risk-increasing order requires the original pilot limits")
            if ack.executed_qty * amount(ack.avg_price) > ceiling:
                self._latch_mainnet_pilot("MAINNET_PILOT_ORDER_FILL_LIMIT")
        if not self._mainnet_order_logged(ack):
            self.store.append_trade(
                {
                    **asdict(intent),
                    **({"flatten": True} if intent.bar_open_ms is None else {}),
                    "order_id": ack.order_id,
                    "venue_status": ack.status,
                    "executed_qty": str(ack.executed_qty),
                    "avg_price": ack.avg_price,
                    "status": execution_status(ack),
                    "reconciled_after_interruption": True,
                }
            )
        self._clear_mainnet_intent()
        self._own_orders = None
        await self.alerts.send(
            f"北斗实盘订单已完成交易所对账，停机开关仍生效：{intent.client_order_id}",
            key="mainnet-order-reconciled",
        )

    async def _execute_mainnet_orders(
        self,
        orders: Sequence[PlannedOrder],
        record: dict[str, Any],
        *,
        bar_open_ms: int,
        decision_closes: Mapping[str, float],
    ) -> list[ExecutionReport]:
        limits, equity_cap = self.config.mainnet_limits, self.equity_cap
        assert limits is not None and (equity_cap is not None or limits.equity_based)
        await self._check_mainnet_open_orders()
        if not orders:
            return []
        leverage: Mapping[str, int] = {}
        if any(not order.reduce_only for order in orders):
            try:
                leverage = await self._mainnet_leverage()
            except (ValueError, KeyError, TypeError, VenueError, MainnetExecutionBlocked) as exc:
                logger.warning("mainnet leverage readback failed: %s", exc)
        reports: list[ExecutionReport] = []
        blocked: set[str] = set()
        account_shape = await self._live_account_shape_refusal() if leverage else None
        if limits.planned_gross_usdt is not None and any(
            not self._mainnet_leverage_agrees(symbol, leverage) for symbol in self.managed_symbols()
        ):
            # Any drift blocks the entire budgeted batch of adds, never reductions.
            account_shape = account_shape or "MAINNET_LEVERAGE_READBACK"
        for order in orders:
            if self.config.mainnet_attended and not order.reduce_only:
                await self._check_attended_pilot_cash_flows()
            snapshot = await take_snapshot(self.venue, self.managed_symbols())
            pilot_stop = self._mainnet_pilot_reason(snapshot.equity)
            if not order.reduce_only:
                reason = pilot_stop or limits.refusal(
                    order, snapshot, equity_cap=equity_cap, day_start_equity=self.state.day_start_equity
                )
                reason = reason or account_shape or exposure_refusal(snapshot, self.config.guards, order)
                leverage_ok = self._mainnet_leverage_agrees(order.symbol, leverage)
                # A valid resident add enters ProtectedExecution._submit_mainnet_order synchronously.
                # Its first await checks both order books, hedge mode and ledger. Never cache across orders.
                if reason is None and not (
                    self._resident and limits.equity_based and leverage_ok and snapshot.positions_agree()
                ):
                    await self._check_mainnet_open_orders()
                if not leverage_ok:
                    reason = reason or "MAINNET_LEVERAGE_READBACK"
                if reason is None and not snapshot.positions_agree():
                    reason = "ACCOUNT_POSITION_ENDPOINTS_DISAGREE"
                if reason:
                    if limits.correctable(reason) or (limits.equity_based and reason == "MAINNET_DAILY_LOSS_LIMIT"):
                        record.setdefault("skipped", []).append({"symbol": order.symbol, "reason": reason})
                        continue
                    if limits.planned_gross_usdt is not None and reason in {
                        "MAINNET_GROSS_LIMIT",
                        "MAINNET_SYMBOL_LIMIT",
                    }:
                        _, held_problem = limits.checked_exposure(snapshot)
                        if held_problem == reason:
                            self._latch_mainnet_pilot(reason)
                    blocked.add(reason)
                    record.setdefault("skipped", []).append({"symbol": order.symbol, "reason": reason})
                    continue
            position = snapshot.positions.get(order.symbol)
            report = await self._submit_mainnet_order(
                order,
                position.qty if position else 0.0,
                record,
                bar_open_ms=bar_open_ms,
                decision_closes=decision_closes,
            )
            if report is None:
                continue
            if (
                not order.reduce_only
                and report.ack is not None
                and limits.at_snapshot(snapshot).fill_exceeds_order_budget(report.ack)
            ):
                blocked.add("MAINNET_PILOT_ORDER_FILL_LIMIT")
            reports.append(report)
        if blocked:
            raise MainnetExecutionBlocked("mainnet increases refused: " + ", ".join(sorted(blocked)))
        return reports

    async def _submit_mainnet_order(
        self,
        order: PlannedOrder,
        qty_before: float,
        record: dict[str, Any],
        *,
        bar_open_ms: int | None,
        decision_closes: Mapping[str, float],
    ) -> ExecutionReport | None:
        if self.state.mainnet_order_intent:
            raise MainnetExecutionBlocked("reconcile the pending mainnet order before submitting another")
        submitted_limits = self.config.mainnet_limits
        if self._continuous_budget and not order.reduce_only:
            await self._check_continuous_flows()
            if self.config.mainnet_limits and self.config.mainnet_limits.equity_based:
                fresh = await take_snapshot(self.venue, self.managed_symbols())
                position = fresh.positions.get(order.symbol)
                if (
                    not fresh.positions_agree()
                    or fresh.open_orders
                    or amount(position.qty if position else 0.0) != amount(qty_before)
                ):
                    raise MainnetExecutionBlocked("equity order snapshot changed")
                reason = self._mainnet_pilot_reason(fresh.equity) or self.config.mainnet_limits.refusal(
                    order, fresh, equity_cap=None, day_start_equity=self.state.day_start_equity
                )
                submitted_limits = self.config.mainnet_limits.at_snapshot(fresh)
                if submitted_limits.correctable(reason) or reason == "MAINNET_DAILY_LOSS_LIMIT":
                    record.setdefault("skipped", []).append({"symbol": order.symbol, "reason": reason})
                    return None
            else:
                reason = self._mainnet_pilot_reason((await self.venue.account()).equity)
            if reason or self.state.day != _utc_day(self.venue_now_ms()):
                raise MainnetExecutionBlocked(reason or "continuous day baseline is stale")
        intent = MainnetOrderIntent(
            order.symbol,
            order.client_order_id,
            order.side.value,
            str(order.quantity),
            str(amount(qty_before)),
            str(self.rules[order.symbol].step_size),
            order.reduce_only,
            bar_open_ms,
            decision_closes.get(order.symbol),
            close_shares=self._close_shares(order),
        )

        if not order.reduce_only and submitted_limits is not None:
            intent = replace(intent, approved_order_usdt=str(submitted_limits.order_usdt))

        def save_intent() -> None:
            if not self.state.mainnet_order_intent:
                self.state.mainnet_order_intent = asdict(intent)
                self.store.save(self.state)

        try:
            report = await self._place(order, before_submit=save_intent)
            submitted_here = bool(self.state.mainnet_order_intent)
            if not submitted_here and report.ack is not None and self._mainnet_order_logged(report.ack):
                return None
            reconciled = submitted_here and await self._intent_agrees(intent, report.ack)
            if submitted_here and report.status == "REJECTED" and report.ack is None:
                position = (await self.venue.positions()).get(intent.symbol)
                reconciled = amount(position.qty if position else 0.0) == amount(qty_before)
            if report.status == "UNKNOWN" or not reconciled:
                if not submitted_here:
                    # An existing order without its pre-submit position needs manual reconciliation.
                    self.state.mainnet_order_intent = asdict(intent) | {"qty_before": None}
                    self.store.save(self.state)
                report = ExecutionReport(
                    order, "UNKNOWN", report.ack, report.error or "account and order have not been reconciled"
                )
            if bar_open_ms is None:
                self.store.append_trade({"bar_open_ms": None, "flatten": True, **report.to_dict()})
                self._remember_order(report)
            else:
                self._record_fill(report, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes)
            if report.status == "UNKNOWN":
                raise MainnetExecutionBlocked(f"mainnet order {intent.client_order_id} is unresolved")
            limits = submitted_limits
            if (
                not order.reduce_only
                and limits is not None
                and report.ack is not None
                and limits.fill_exceeds_order_budget(report.ack)
            ):
                self._latch_mainnet_pilot("MAINNET_PILOT_ORDER_FILL_LIMIT")
            self._clear_mainnet_intent()
        except Exception:
            if self.state.mainnet_order_intent:
                self._latch_mainnet_stop(intent)
            raise
        return report

    async def _execute_resident_entries(
        self,
        orders: Sequence[PlannedOrder],
        record: dict[str, Any],
        *,
        bar_open_ms: int,
        decision_closes: Mapping[str, float],
    ) -> list[ExecutionReport]:
        raise MainnetExecutionBlocked("equity entries require a protected resident")

    async def _execute_budgeted_batch(
        self,
        orders: Sequence[PlannedOrder],
        record: dict[str, Any],
        *,
        bar_open_ms: int,
        decision_closes: Mapping[str, float],
    ) -> list[ExecutionReport]:
        config = self.config
        limits = config.mainnet_limits
        assert limits is not None
        if not config.dry_run:
            await self._check_mainnet_open_orders()
        if not orders:
            return []
        snapshot = await take_snapshot(self.venue, self.managed_symbols())
        reductions, increases = split_reductions(orders, snapshot)
        reports: list[ExecutionReport] = []
        if reductions and not config.dry_run:
            reports = await self._execute_mainnet_orders(
                reductions, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes
            )
            snapshot = await take_snapshot(self.venue, self.managed_symbols())
        reason = self._mainnet_pilot_reason(snapshot.equity)
        if reason is not None:
            record.setdefault("skipped", []).extend({"symbol": order.symbol, "reason": reason} for order in increases)
            increases = []
        increases, margin = scale_orders_to_margin(
            increases,
            snapshot.available_margin(self.state.leverage_set, config.leverage),
            self.state.leverage_set,
            self.rules,
            buffer=config.margin_buffer,
            default_leverage=config.leverage,
        )
        planned, skipped, budget = budget_risk_increases(increases, snapshot, limits, self.rules)
        flat_entry = planned and not (reductions or snapshot.positions or record.get("positions_before"))
        if (
            flat_entry
            and limits.allocation == "side_minimum"
            and not entry_directions_match(record.get("targets"), planned)
        ):
            veto = "MAINNET_ENTRY_DIRECTION_MISMATCH"
            skipped.extend({"symbol": order.symbol, "reason": veto} for order in planned)
            planned = []
            budget.update(blocking_reason=veto, planned_add_usdt=0.0, projected_gross_usdt=0.0)
        capacity = getattr(self.venue, "entry_capacity", None)
        serial = self._resident and limits.equity_based and not config.dry_run
        if planned and not serial and callable(capacity) and not capacity(len(planned)):
            reason = "MAINNET_REQUEST_RESERVE"
            skipped.extend({"symbol": order.symbol, "reason": reason} for order in planned)
            planned = []
            budget.update(planned_add_usdt=0.0, projected_gross_usdt=budget["standing_gross_usdt"])
            record.setdefault("guard_reasons", []).append(reason)
            await self.alerts.send("北斗：请求额度不足，本轮暂停增仓，保留减仓和对账。", key="request-reserve")
        if reason is not None:
            budget["blocking_reason"] = reason
        record["margin"] = margin
        record["batch_budget"] = budget
        record.setdefault("skipped", []).extend([*margin.get("dropped", []), *skipped])
        if config.dry_run:
            for order in (*reductions, *planned):
                record["orders"].append({**order.to_dict(), "status": "DRY_RUN"})
        elif planned:
            execute = self._execute_resident_entries if serial else self._execute_mainnet_orders
            added = await execute(planned, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes)
            reports.extend(added)
            if serial:
                # Value only attempted legs at the same conservative prices as the original plan.
                attempted = sum(
                    r.order.quantity * amount(max(r.order.price, snapshot.prices[r.order.symbol])) for r in added
                )
                budget.update(
                    planned_add_usdt=float(attempted),
                    projected_gross_usdt=float(budget["standing_gross_usdt"] or 0) + float(attempted),
                )
            after = await take_snapshot(self.venue, self.managed_symbols())
            self._mainnet_pilot_reason(after.equity)
            _, exposure_problem = limits.checked_exposure(after)
            if limits.correctable(exposure_problem):
                record.setdefault("guard_reasons", []).append("MAINNET_SYMBOL_LIMIT")
                exposure_problem = None
            if exposure_problem or after.foreign_positions:
                reason = exposure_problem or "MAINNET_ACCOUNT_OR_POSITION_MISMATCH"
                self._latch_mainnet_pilot(reason)
                raise MainnetExecutionBlocked(f"mainnet batch post-fill readback refused: {reason}")
        return reports

    async def _execute_orders(
        self,
        orders: Sequence[PlannedOrder],
        record: dict[str, Any],
        *,
        bar_open_ms: int,
        decision_closes: Mapping[str, float],
        snapshot: Snapshot | None = None,
        margin_debit: float = 0.0,
    ) -> list[ExecutionReport]:
        """Send this bar's orders.  ``order_concurrency`` 1 is the serial loop this has always been.

        Why concurrency is worth having at all: `execute_order` sleeps 1.0s up to `poll_attempts`
        times whenever an ack is not terminal, so a bar's LAST order can be sent tens of seconds after
        its first.  The later the fill, the further the price is from `decision_close` - and
        `decision_close` is the benchmark M-Q08 measures slippage against, recorded on every one of
        these rows.  Serial sending therefore inflates the very number it is measured by.

        Why it is off by default, and why 1 must stay byte-identical: the fix is a LATENCY change and
        nothing else.  Concurrency cannot double-send (`client_order_id` is derived from the bar, and
        `execute_order` queries before it submits), but it does change the order fills arrive in, and
        two things must not follow that order - `store.append_trade` and `record["orders"]`, which are
        the append-only trade log and the cycle row that every reader reconstructs a bar from.  Both
        are written below in PLANNED order (``asyncio.gather`` returns results positionally, whatever
        the completion order was), so the record is the same sequence at any concurrency.

        Turning it on is a wiring decision, taken outside this file.

        Two rules hold at any concurrency (2026-09-25).  Reductions are sent first: they free margin,
        and they are the orders a bar can least afford to lose.  And one order raising no longer
        cancels the orders behind it: the serial path used to stop at the first raise, so a 503 that
        outlasted the retries of one order's pre-submit query kept every order planned after it -
        exits included - from being sent.  Both paths now send everything, record what came back, and
        only then re-raise the first failure, so the ERROR row still says the cycle failed.
        """
        if self.rebalance_window is not None:
            self._check_cycle_time(int(record["bar_open_ms"]))
        orders = sorted(orders, key=lambda order: not order.reduce_only)
        limits = self.config.mainnet_limits
        if limits is not None and limits.planned_gross_usdt is not None:
            return await self._execute_budgeted_batch(
                orders, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes
            )
        if self.config.dry_run:
            for order in orders:
                record["orders"].append({**order.to_dict(), "status": "DRY_RUN"})
            return []
        if self.config.mainnet_limits is not None:
            return await self._execute_mainnet_orders(
                orders, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes
            )
        if self.demo_orders is not None:
            assert snapshot is not None
            reports = []
            failure: Exception | None = None
            reductions, increases = split_reductions(orders, snapshot)
            scaled_increases: dict[str, PlannedOrder] | None = None
            for order in (*reductions, *increases):
                if order.reduce_only and any(
                    intent.get("symbol") == order.symbol for intent in self.state.demo_order_intents.values()
                ):
                    continue
                if not order.reduce_only:
                    if self.state.demo_order_intents or failure is not None:
                        break
                    snapshot, ordinary = await gather_reads(
                        take_snapshot(self.venue, self.managed_symbols()), self.venue.open_orders()
                    )
                    if standing_problem := exposure_refusal(snapshot, self.config.guards):
                        record.setdefault("skipped", []).append({"symbol": order.symbol, "reason": standing_problem})
                        continue
                    available = snapshot.available_margin(self.state.leverage_set, self.config.leverage)
                    if scaled_increases is None:
                        sized, margin = scale_orders_to_margin(
                            increases,
                            max(0.0, available - margin_debit),
                            self.state.leverage_set,
                            self.rules,
                            buffer=self.config.margin_buffer,
                            default_leverage=self.config.leverage,
                        )
                        scaled_increases = {item.client_order_id: item for item in sized}
                        record["margin"] = margin
                        originals = {item.symbol: item for item in increases}
                        for dropped in margin.get("dropped", []):
                            reason = exposure_refusal(snapshot, self.config.guards, originals[dropped["symbol"]])
                            record.setdefault("skipped", []).append(dropped | {"reason": reason or dropped["reason"]})
                    if order.client_order_id not in scaled_increases:
                        continue
                    order = scaled_increases[order.client_order_id]
                    has_algo = getattr(self.venue, "has_open_algo_orders", None)
                    reason = exposure_refusal(snapshot, self.config.guards, order)
                    held = snapshot.positions.get(order.symbol)
                    if held is not None and held.qty * order.side.sign < 0:
                        reason = "DEMO_REDUCTION_NOT_CONFIRMED"
                    mark = snapshot.prices.get(order.symbol, 0.0)
                    rule = self.rules.get(order.symbol)
                    if reason is None and (
                        rule is None or not meets_min_notional(order.quantity, min(mark, order.price), rule)
                    ):
                        reason = "MIN_NOTIONAL"
                    leverage = self.state.leverage_set.get(order.symbol, self.config.leverage)
                    if reason is None and (
                        float(order.quantity) * max(mark, order.price) / max(1, leverage)
                        > available * (1 - self.config.margin_buffer)
                    ):
                        reason = "MARGIN_RECHECK"
                    if reason is None:
                        reason = await self._demo_leverage_refusal(snapshot, order.symbol)
                    if reason is None and (ordinary or not callable(has_algo) or await has_algo()):
                        reason = "OPEN_ORDERS_OR_UNVERIFIED"
                    if reason is None and (
                        not snapshot.account.can_trade
                        or not snapshot.account.margin_fields_reliable
                        or snapshot.foreign_positions
                        or not snapshot.positions_agree()
                    ):
                        reason = "ACCOUNT_OR_POSITION_MISMATCH"
                    if reason:
                        record.setdefault("skipped", []).append({"symbol": order.symbol, "reason": reason})
                        continue
                held = snapshot.positions.get(order.symbol)
                rules = self.rules[order.symbol]
                intent = MainnetOrderIntent(
                    order.symbol,
                    order.client_order_id,
                    order.side.value,
                    str(order.quantity),
                    str(amount(held.qty if held else 0)),
                    str(rules.step_size),
                    order.reduce_only,
                    bar_open_ms,
                    decision_closes.get(order.symbol),
                    close_shares=self._close_shares(order),
                )
                try:
                    report = await self.demo_orders.submit(intent, order, self._place)
                except Exception as exc:
                    failure = failure or exc
                    continue
                if (
                    report.ack is not None
                    and order.client_order_id not in self.state.demo_order_intents
                    and self._mainnet_order_logged(report.ack)
                ):
                    continue
                self._record_fill(report, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes)
                self.demo_orders.settle(intent, report)
                reports.append(report)
            if self.state.demo_order_intents:
                raise DemoReconciliationRequired("Demo has an unresolved order; verify exchange positions and orders")
            if failure is not None:
                raise failure
            return reports
        if self.order_concurrency <= 1 or len(orders) < 2:
            reports = []
            failure = None
            for order in orders:
                try:
                    report = await self._place(order)
                except Exception as exc:
                    failure = failure or exc
                    continue
                reports.append(report)
                self._record_fill(report, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes)
            if failure is not None:
                raise failure
            return reports
        gate = asyncio.Semaphore(self.order_concurrency)

        async def send(order: PlannedOrder) -> tuple[ExecutionReport, int]:
            async with gate:
                report = await self._place(order)
                return report, self.clock.now_ms()

        # `return_exceptions=True` so a failure in one order cannot leave the others running as
        # orphans past the cycle that owns them: everything that DID come back is recorded first, in
        # planned order, and only then does the first failure propagate - which is what the serial
        # path does too (it records each order before the next one can raise).
        settled = await asyncio.gather(*(send(order) for order in orders), return_exceptions=True)
        done: list[ExecutionReport] = []
        for outcome in settled:
            if isinstance(outcome, BaseException):
                continue
            report, at_ms = outcome
            done.append(report)
            self._record_fill(report, record, bar_open_ms=bar_open_ms, decision_closes=decision_closes, at_ms=at_ms)
        for outcome in settled:
            if isinstance(outcome, BaseException):
                raise outcome
        return done

    async def _mainnet_handoff(self, stage: str) -> dict[str, Any]:
        return {
            "stage": stage,
            "stop_reason": self.state.mainnet_pilot_stop,
            "equity_cap_usdt": self.equity_cap,
            "pending_order": self.state.mainnet_order_intent.get("client_order_id"),
            **await read_mainnet_handoff(self.venue),
        }

    async def _alert_mainnet_handoff(self, handoff: dict[str, Any]) -> bool:
        delivered = await self.alerts.send(
            "北斗实盘停机交接。请值守人核对仓位与挂单，按授权处置。交易所读回字段为空表示需人工确认。\n"
            + json.dumps(handoff, ensure_ascii=False),
            key=f"mainnet-handoff:{handoff['stage']}",
            force=True,
        )
        self.store.append_mainnet_handoff(
            {"stage": "alert-receipt", "for_stage": handoff["stage"], "delivered": delivered}
        )
        return delivered

    async def _check_flatten_order_books(self, before: Mapping[str, Any]) -> None:
        if before["ordinary_open_orders"] or before["conditional_orders_open"]:
            raise MainnetExecutionBlocked("mainnet account has outstanding ordinary or conditional orders")

    async def flatten(self) -> list[ExecutionReport]:
        """Close positions with reduce-only orders, with persistent readbacks for mainnet."""
        gate = self.config.account_gate
        if gate is None:
            if self.state.demo_order_intents:
                await DemoOrders(self.venue, self.store, self.state).recover()
            before = await read_mainnet_handoff(self.venue)
            if not before["readback_complete"] or before["ordinary_open_orders"] or before["conditional_orders_open"]:
                raise DemoReconciliationRequired("Demo exit requires confirmed positions and empty order books")
            reports = await self._flatten_positions(journalled=False)
            after = await read_mainnet_handoff(self.venue)
            if (
                self.state.demo_order_intents
                or not after["readback_complete"]
                or any(after[field] for field in ("positions", "ordinary_open_orders", "conditional_orders_open"))
            ):
                raise DemoReconciliationRequired("Demo exit could not confirm flat positions and empty order books")
            return reports
        if self.state.venue_host != gate.host:
            raise MainnetExecutionBlocked("flatten requires the recorded mainnet state for this venue")
        switches = (self.config.kill_switch_path, *self.config.kill_switch_paths)
        engage_kill_switches(switches, "engaged by mainnet flatten\n")
        if not all(path.is_file() for path in switches):
            raise MainnetExecutionBlocked("mainnet flatten could not engage every kill switch")
        before = await self._mainnet_handoff("exit-before")
        self.store.append_mainnet_handoff(before)
        try:
            if self.state.mainnet_order_intent:
                raise MainnetExecutionBlocked("reconcile the pending mainnet order before flattening")
            if not before["readback_complete"]:
                raise MainnetExecutionBlocked("mainnet exit readback unavailable before flatten")
            await self._check_flatten_order_books(before)
            reports = await self._flatten_positions(journalled=True)
        except Exception:
            incomplete = await self._mainnet_handoff("exit-incomplete")
            self.store.append_mainnet_handoff(incomplete)
            await self._alert_mainnet_handoff(incomplete)
            raise

        after = await self._mainnet_handoff("exit-after")
        if not after["readback_complete"] or any(
            after[field] for field in ("positions", "ordinary_open_orders", "conditional_orders_open", "pending_order")
        ):
            after["stage"] = "exit-incomplete"
            self.store.append_mainnet_handoff(after)
            await self._alert_mainnet_handoff(after)
            raise MainnetExecutionBlocked("mainnet exit could not confirm flat positions and empty order books")
        self.store.append_mainnet_handoff(after)
        return reports

    async def _flatten_positions(self, *, journalled: bool) -> list[ExecutionReport]:
        self.rules = await self.venue.rules()
        snapshot = await take_snapshot(self.venue, self.managed_symbols())
        if not snapshot.positions_agree():
            raise MainnetExecutionBlocked("account and position endpoints disagree before flatten")
        positions = snapshot.positions | snapshot.foreign_positions
        expected = {symbol: amount(position.qty) for symbol, position in positions.items()}
        reports: list[ExecutionReport] = []
        for order in flatten_orders(positions, self.rules, self.clock.now_ms()):
            position = (await self.venue.positions()).get(order.symbol)
            if position is None or amount(position.qty) != expected[order.symbol]:
                raise MainnetExecutionBlocked(f"position changed before a flatten leg: {order.symbol}")
            if journalled:
                report = await self._submit_mainnet_order(order, position.qty, {}, bar_open_ms=None, decision_closes={})
                if report is None:
                    continue
            else:
                demo = DemoOrders(self.venue, self.store, self.state)
                intent = MainnetOrderIntent(
                    order.symbol,
                    order.client_order_id,
                    order.side.value,
                    str(order.quantity),
                    str(expected[order.symbol]),
                    str(self.rules[order.symbol].step_size),
                    True,
                    None,
                    None,
                )
                report = await demo.submit(intent, order, self._place)
                self.store.append_trade({"bar_open_ms": None, "flatten": True, **report.to_dict()})
                self._remember_order(report)
                demo.settle(intent, report)
            if report.status != "FILLED" or report.ack is None:
                raise MainnetExecutionBlocked(f"flatten incomplete: {order.symbol} {report.status}")
            expected[order.symbol] += report.ack.executed_qty * order.side.sign
            reports.append(report)
        return reports

    # --- helpers ----------------------------------------------------------------
    def sizing_equity(self, equity: float) -> float:
        """The equity target weights are multiplied by: the account's, capped on mainnet (AccountGate 3).

        Only sizing reads the cap.  Guards, the drawdown ladder and attribution keep reading the real
        equity, so a capped book still sees its own losses.
        """
        if self.config.account_gate is None:
            return equity
        if (
            self.config.mainnet_limits
            and self.config.mainnet_limits.equity_based
            and self.state.continuous_budget_digest
        ):
            return equity
        if self.equity_cap is None:
            raise RuntimeError("a gated loop sized a cycle before startup read its capital cap")
        if self._continuous_budget and self.config.mainnet_limits:
            return min(equity, float(self.config.mainnet_limits.principal_usdt))
        return min(equity, self.equity_cap)

    async def _quarantine(self, reports: Sequence[ExecutionReport]) -> list[str]:
        """D-031: a symbol the venue keeps rejecting leaves the universe and takes the reduce-only exit path.

        Evidence, not suspicion.  A streak only advances when the same cycle placed a non-rejected order
        somewhere else, so an account-wide condition - margin, clock skew, an IP ban - can never empty the
        pool through this path; that belongs to the guards, which own stopping the whole book.  The cost of
        that choice is a blind spot: a cycle whose single order is rejected proves nothing about the symbol,
        so it does not count.  A cycle that places no order for a symbol is silent rather than exonerating,
        so the streak survives the no-trade band.  Recovery is the pool's decision alone: a quarantined
        symbol returns only when the daily refresh selects it again.

        Pre-registered falsifier (2026-09-04): if this fires more than twice in 30 days with no venue
        incident behind it, ``quarantine_after`` is too tight and the rule is what is broken, not the symbol.
        """
        after = self.config.quarantine_after
        successful = {report.order.symbol for report in reports if report.status in ("FILLED", "PARTIAL")}
        rejected = {report.order.symbol for report in reports if report.status == "REJECTED"}
        if after <= 0:
            return []
        streak = {symbol: count for symbol, count in self.state.reject_streak.items() if symbol not in successful}
        isolated = rejected - successful if successful else set()
        for symbol in isolated:
            streak[symbol] = streak.get(symbol, 0) + 1
        hit = sorted(symbol for symbol in isolated if streak[symbol] >= after and symbol in self.universe)
        self.state.reject_streak = {symbol: count for symbol, count in streak.items() if symbol not in hit}
        if hit:
            self.universe = [symbol for symbol in self.universe if symbol not in hit]
            self.state.universe = list(self.universe)
            self.state.leaving = list(dict.fromkeys([*self.state.leaving, *hit]))
            # The digest has to follow the traded set, or this path is KILL-Q15 again: measured
            # 2026-09-09, one quarantine left the loop trading 17 of 18 PINNED symbols while
            # `registry_digest` stayed byte-identical, so `live status --check` kept reporting
            # agreement.  Moving it makes the check report a divergence - which is the true statement:
            # the process is no longer trading the universe the registry names.
            self.model = _without_symbols(self.model, hit)
            logger.warning("quarantined after %d rejected cycles, exiting reduce-only: %s", after, hit)
            if self.config.universe_pinned:
                # Under a pin the daily re-rank records a proposal and adopts nothing, so nothing puts
                # a quarantined symbol back: the traded set stays smaller than the registry's until
                # somebody restarts.  That is a machine departing from a governed decision, and it has
                # to be said out loud rather than left in a log line and a moved digest.
                await self.alerts.send(
                    f"北斗：{hit} 连续 {after} 个周期被交易所拒单，已退出（reduce-only）。"
                    "universe 由 registry 钉住，每日重排只记录不采纳——**不重启就不会回来**，"
                    "且 registry digest 已随之改变"
                )
        return hit

    async def _hold_dropped(self, raw: dict[str, float], dropped: Sequence[str]) -> dict[str, Any]:
        """A symbol with no usable bars this cycle keeps LAST cycle's target; only a streak flattens it.

        This is a deliberate behaviour change (2026-09-13), and it is a change that can only REDUCE
        trading.  What it replaces: `closed_bars` returns an empty frame or a single bar for a symbol
        (a delisting, a public-endpoint wobble, the empty body a rate limit hands back), `model_inputs`
        puts it in `dropped`, the model scores nothing for it, the `setdefault` above fills it with
        0.0, and `plan_rebalance` reads a target of 0 against an open position as `closing` - a
        reduce-only market order that flattens the whole line.  Next cycle the data comes back and the
        signal re-opens it.  The bill for one missing HTTP response is two crossings of the spread, a
        reset exit anchor (the new entry is a new anchor, so the stop distance is recomputed) and a
        cooldown.

        Flattening on an actual delisting is RIGHT, so the fix is not "never flatten"; it is being able
        to tell the two apart, and the only thing that tells them apart is whether the data comes back.
        So: hold for `dropped_after - 1` cycles, flatten on the `dropped_after`-th.  Exactly D-031's
        `quarantine_after` shape, one input over - evidence, then act.

        Why it cannot increase trading: the only weights this touches are ones the caller had just set
        to 0.0, and it replaces them with the previous cycle's own weight for the same symbol.  A held
        weight equal to the last one plans no order (the no-trade band sees no change); a flatten that
        is merely postponed is the same flatten, later.  Nothing here can open a line the model did not
        already have on.

        What it COSTS, stated rather than discovered later: for the cycles a symbol is held, the exit
        overlay cannot evaluate it - `ExitOverlay.apply` skips any symbol with fewer than two bars, so
        a stop cannot fire while the data is gone.  The old behaviour flattened instead, which is more
        protective in exactly that case.  The trade is deliberate: flattening pays two spreads, a reset
        anchor and a cooldown on EVERY wobble, while the exposure it avoids is at most
        `dropped_after - 1` bars of an already-open position that the venue is still marking and still
        liquidating against.  If that ever stops being the right side of the trade, `dropped_after` is
        where to say so.
        """
        dropped = list(dropped)
        streak = {symbol: self.state.dropped_streak.get(symbol, 0) + 1 for symbol in dropped}
        # Only the symbols missing RIGHT NOW carry a streak: one good cycle is what clears it, and a
        # symbol that left the universe takes its count with it rather than leaving a stale one behind.
        self.state.dropped_streak = streak
        if not dropped:
            self.alerts.clear("inputs-dropped")
            return {"symbols": [], "held": [], "flattened": [], "after": self.dropped_after}
        held: list[str] = []
        flattened: list[str] = []
        for symbol in dropped:
            # `dropped_after <= 0` is the old behaviour, kept reachable on purpose: a symbol that is
            # not in the traded pool is zeroed a few lines below anyway, so holding it there would be
            # a weight nothing acts on and a `leaving` name that never leaves.
            if self.dropped_after > 0 and streak[symbol] < self.dropped_after and symbol in set(self.universe):
                raw[symbol] = float(self.state.last_raw_targets.get(symbol, raw.get(symbol, 0.0)))
                held.append(symbol)
            else:
                flattened.append(symbol)
        logger.warning(
            "no usable bars for %s this cycle (streak %s); holding %s, flattening %s",
            dropped,
            {symbol: streak[symbol] for symbol in dropped},
            held or "nothing",
            flattened or "nothing",
        )
        await self.alerts.send(
            f"北斗：本周期有 {len(dropped)} 个标的拿不到可用 K 线（{', '.join(dropped)}）。"
            f"连续次数 { ({symbol: streak[symbol] for symbol in dropped}) }；"
            f"保持上一轮目标：{held or '无'}；按退市平掉（连续 {self.dropped_after} 轮）：{flattened or '无'}",
            key="inputs-dropped",
        )
        return {"symbols": dropped, "held": held, "flattened": flattened, "streak": streak, "after": self.dropped_after}

    async def _maybe_refresh_universe(self, bar_open_ms: int) -> dict[str, Any] | None:
        """Once per UTC day: re-rank through the pool; what leaves is flattened, what enters waits for history."""
        if not self.config.universe_refresh or self.pool is None:
            return None
        day = datetime.fromtimestamp(bar_open_ms / 1000, tz=UTC).strftime("%Y-%m-%d")
        if self.state.universe_day == day:
            return None
        gate = self._entry_gate(day) if self.config.portfolio.pool_entry_gate else None
        try:
            if gate is None:
                update = await self.pool.select(self.universe, self.rules)
            else:
                update = await self.pool.select(self.universe, self.rules, gate=gate)
        except Exception as exc:  # keep trading the previous universe (T-P05)
            logger.warning("universe refresh failed (%s); keeping %s", exc, self.universe)
            return {"error": f"{type(exc).__name__}: {exc}", "universe": list(self.universe)}
        fresh = [symbol for symbol in update.symbols if symbol in self.rules and self.rules[symbol].tradable]
        if not fresh:
            logger.warning("universe refresh returned no tradable symbols; keeping %s", self.universe)
            return {"error": "EMPTY_UNIVERSE", "universe": list(self.universe)}
        left = [symbol for symbol in self.universe if symbol not in fresh]
        entered = [symbol for symbol in fresh if symbol not in self.universe]
        if self.config.universe_pinned:
            # Recorded, not adopted.  `universe.json` is deliberately NOT written either: every cited
            # report records the universe fingerprint it was produced under, so writing a new one is
            # what expired restartability daily - the loop re-ranked at about 01:00Z and the dataset
            # gate then refused the next start.  The day is still marked so this runs once a day rather
            # than every cycle; what a batch window acts on is this row.
            self.state.universe_day = day
            return {
                "proposal": list(fresh),
                "entering": entered,
                "leaving": left,
                "universe": list(self.universe),
                "adopted": False,
                **({"gate": self._gate_reading} if gate is not None else {}),
            }
        self.universe = fresh
        self.state.universe = list(fresh)
        self.state.universe_day = day
        self.state.leaving = list(dict.fromkeys([*self.state.leaving, *left]))
        if entered and not self.config.dry_run:
            self.state.pending_pool_leverage = list(dict.fromkeys([*self.state.pending_pool_leverage, *entered]))
        if self.universe_sink is not None:
            try:
                self.universe_sink(update)
            except Exception as exc:  # persistence of the selection is best effort
                logger.warning("could not persist universe update: %s", exc)
        if entered or left:
            logger.info("universe refreshed: entered=%s left=%s", entered, left)
            await self.alerts.send(f"北斗 universe 换手：新进 {entered}，移出 {left}")
        reading = {"gate": self._gate_reading} if gate is not None else {}
        return {**update.to_dict(), "entered": entered, "left": left, "day": day, **reading}

    def _entry_gate(self, day: str) -> Callable[[list[str]], Awaitable[set[str]]]:
        """The pool entry gate's live half (`PortfolioParams.pool_entry_gate`): which candidates the book could NOT open.

        Read the way research reads the same refresh (`beidou_cli.research_pool_gate`): the book's risk per name
        from the newest row decided before ``day``, each candidate's sigma from its closed bars before it.
        """
        before = pd.Timestamp(day, tz="UTC")

        async def judge(symbols: list[str]) -> set[str]:
            rows = [
                row
                for row in self.store.read_jsonl(self.store.cycles_path)
                if row.get("book_weights")
                and row.get("asset_vol")
                and int(row.get("as_of_ms") or 0) < before.value // 10**6
            ]
            if not rows:
                raise RuntimeError("pool entry gate: no cycle row decided before this day carries the book's weights")
            book = pd.DataFrame([rows[-1]["book_weights"].get(MAIN_BOOK) or {}])
            risk = float(per_name_risk(book, pd.DataFrame([rows[-1]["asset_vol"]])).iloc[0])
            bars = await self.market.closed_bars(symbols, self.config.interval, self.history_bars)
            panel = Panel.from_frames(
                {s: f for s, f in bars.items() if f is not None and len(f)}, interval=self.config.interval
            )
            close = panel.close.loc[: before - pd.Timedelta(nanoseconds=1)]
            sigma = asset_vol(close, self.config.portfolio, panel.bars_per_year).iloc[[-1]]
            line = entry_line(self.config.portfolio)
            allowed = enterable(pd.Series(risk, index=sigma.index), sigma, line).iloc[0]
            would_be = {} if math.isnan(risk) else {s: risk / float(v) for s, v in sigma.iloc[0].items() if v > 0}
            self._gate_reading = {"book_risk": None if math.isnan(risk) else risk, "line": line, "would_be": would_be}
            # What it blocks, not what it allows: a candidate it could not judge (no bars) is not blocked.
            return {symbol for symbol in symbols if not bool(allowed.get(symbol, True))}

        return judge

    async def _leverage_targets(self, symbols: Sequence[str]) -> dict[str, int]:
        if self.config.leverage_mode not in ("auto", "by_vol"):
            return dict.fromkeys(symbols, self.config.leverage)
        brackets: Mapping[str, int] = {}
        probe = getattr(self.venue, "leverage_brackets", None)
        if callable(probe):
            try:
                brackets = await probe()
            except Exception as exc:
                logger.warning("leverage brackets unavailable (%s); using policy caps only", exc)
        auto = {
            symbol: derive_leverage(
                self.config.guards.max_gross, self.config.margin_cap, self.config.max_leverage, brackets.get(symbol)
            )
            for symbol in symbols
        }
        if self.config.leverage_mode == "auto":
            return auto
        # `by_vol` at startup or on entry, before any sigma of this process: the tier this loop last sent
        # a symbol it has tiered (what the venue should already hold), `auto`'s value for one it has not.
        # The first cycle then tiers the latter at once (`plan_leverage`, rule 1).
        tiered = set(self.state.leverage_tiered)
        return {
            symbol: self.state.leverage_set.get(symbol, auto[symbol]) if symbol in tiered else auto[symbol]
            for symbol in symbols
        }

    async def _ensure_leverage(self, symbols: Sequence[str], *, reassert: bool = False) -> None:
        """Set the derived leverage on the venue; a refusal keeps the old setting and never stops the loop.

        The ledger tracks acknowledgements. Demo readback has varied across API versions.
        Reassert on startup even on a cache hit, since an account reset can cause drift.
        """
        await self._push_leverage(await self._leverage_targets(symbols), reassert=reassert)

    async def _push_leverage(
        self, wanted: Mapping[str, int], *, reassert: bool = False
    ) -> tuple[dict[str, int], dict[str, str]]:
        """Send each setting that differs from the record (all of them on ``reassert``); what went and what failed.

        A refusal keeps the venue's setting and the record's, and never stops the loop: nothing that
        follows depends on a send succeeding, because the margin pre-check reads ``leverage_set``, which
        only a send that came back moves (T-10).  It also alerts, in every mode: `by_vol` sends every day
        rather than at startup only, so a refusal is no longer something an operator is there to see.
        """
        sent: dict[str, int] = {}
        refused: dict[str, str] = {}
        if self.state.mainnet_pilot_stop or kill_switch_engaged(
            (self.config.kill_switch_path, *self.config.kill_switch_paths)
        ):
            return sent, refused
        limits = self.config.mainnet_limits
        for symbol, leverage in wanted.items():
            if limits is not None:
                leverage = min(leverage, limits.leverage, limits.leverage_ceiling)
            if not reassert and self.state.leverage_set.get(symbol) == leverage:
                continue
            try:
                applied = await self.venue.set_leverage(symbol, leverage)
                if self.config.leverage_daily_changes and (type(applied) is not int or applied != leverage):
                    raise ValueError(f"unexpected leverage acknowledgement {applied} for {leverage}x")
                if limits is not None and (type(applied) is not int or applied != leverage):
                    raise MainnetExecutionBlocked(
                        f"leverage acknowledgement {applied} differs from requested {leverage}"
                    )
            except (
                Exception
            ) as exc:  # e.g. -4028 invalid leverage for this symbol: margin math falls back to config.leverage
                logger.warning("leverage %sx refused for %s (%s); keeping the venue setting", leverage, symbol, exc)
                refused[symbol] = str(exc)[:200]
                if limits is not None:
                    self.state.leverage_set.pop(symbol, None)
                continue
            self.state.leverage_set[symbol] = sent[symbol] = int(applied)
        if refused:
            listed = "、".join(f"{symbol} {wanted[symbol]}x" for symbol in sorted(refused))
            action = "暂停增仓，核对交易所设置" if limits else "保留原设置，循环照常"
            await self.alerts.send(f"北斗 交易所杠杆下发被拒：{listed}。{action}", key="leverage-refused")
        return sent, refused

    async def _bracket_tables(self, day: str) -> dict[str, list[tuple[float, int]]]:
        """Every bracket per symbol (E-029), read once a UTC day; a failed read keeps the last table and retries."""
        probe = getattr(self.venue, "leverage_bracket_table", None)
        if self._brackets_day != day and callable(probe):
            try:
                self._brackets = {symbol: sorted(rows) for symbol, rows in (await probe()).items()}
                self._brackets_day = day
            except Exception as exc:
                logger.warning("leverage bracket table unavailable (%s); keeping the last one read", exc)
        return self._brackets

    async def _retier_leverage(self, targets: Any, weights: Mapping[str, float], snapshot: Snapshot) -> dict[str, Any]:
        """`by_vol`, once a cycle and before the margin pre-check: move each exchange leverage toward its vol tier.

        Daily reassertion repairs drift. Only changes consume the daily allowance, including
        reservations whose sends fail. Dry runs neither change settings nor consume allowance.
        """
        time_ms = self.venue_now_ms() if self._resident else self.clock.now_ms()
        config, managed, day = self.config, self.managed_symbols(), _utc_day(time_ms)
        tables = await self._bracket_tables(day)
        cap = config.guards.max_gross, config.margin_cap, config.max_leverage
        first = {symbol: rows[0][1] for symbol, rows in tables.items() if rows}  # bracket 1, what `auto` reads
        limit = config.leverage_daily_changes
        used = self.state.leverage_changes_used if self.state.leverage_changes_day == day else 0
        tiers = config.leverage_tiers
        if (limits := config.mainnet_limits) is not None:
            ceiling = min(limits.leverage, limits.leverage_ceiling)
            tiers = tuple(sorted({min(t, ceiling) for t in tiers}))
        plan = plan_leverage(
            managed=managed,
            sigma=dict(getattr(targets, "asset_vol", {}) or {}),
            standing=self.state.leverage_set,
            tiered=set(self.state.leverage_tiered),
            streaks=self.state.leverage_streaks,
            target_notional={
                symbol: float(weights.get(symbol, 0.0)) * self.sizing_equity(snapshot.equity) for symbol in managed
            },
            position_notional={symbol: position.notional for symbol, position in snapshot.positions.items()},
            auto={symbol: derive_leverage(*cap, first.get(symbol)) for symbol in managed},
            tables=tables,
            base=derive_leverage(*cap),
            sigma_ref=config.leverage_sigma_ref,
            tiers=tiers,
            cycles=config.leverage_hysteresis,
            change_budget=max(0, limit - used) if limit else None,
        )
        equity = snapshot.equity
        row: dict[str, Any] = {
            "ideal": plan.ideal,
            "clamped": plan.clamped,
            "raised": plan.raised,
            "pending": plan.streaks,
            # Initial margin of the target book as a share of equity, tiered and under `auto`: the first may
            # not exceed the second (M7).  Both are the pre-check's arithmetic, not the venue's.
            "margin": {key: value / equity for key, value in plan.margin.items()} if equity > 0 else None,
        }
        if config.dry_run:
            return {**row, "wanted": plan.wanted}
        reassert = self.state.leverage_reasserted_day != day
        if limit:
            # Charge the day before sending. A refusal or a crash cannot buy another attempt.
            # Save only the reservation on top of the last completed state, not a partial cycle.
            before = dict(self.state.leverage_set)
            unknown = plan.wanted.keys() - before.keys()
            changes = sum(before.get(s, v) != v for s, v in plan.wanted.items())
            self.state.leverage_changes_day = day
            self.state.leverage_changes_used = used + changes
            if changes:
                saved = self.store.load()
                saved.leverage_changes_day, saved.leverage_changes_used = day, used + changes
                self.store.save(saved)
            row.update(changes_used=used + changes, daily_limit=limit)
            # Never spend a release that was refused. Still honour mandatory bracket cuts.
            cuts = {s: v for s, v in plan.wanted.items() if before.get(s, v) > v and s not in plan.clamped}
            # Retry an unconfirmed initial setting only on the daily reassertion.
            sent, refused = await self._push_leverage(
                {s: v for s, v in plan.wanted.items() if s not in cuts and (reassert or s not in unknown)},
                reassert=reassert,
            )
            if refused or unknown - sent.keys():
                row["deferred"] = sorted(cuts)
            else:
                lowered, failed = await self._push_leverage(cuts)
                sent.update(lowered)
                refused.update(failed)
            # A reliable availableBalance predates these changes. The fallback already uses
            # updated tiers. Never credit new headroom before the next venue snapshot.
            if snapshot.account.margin_fields_reliable:
                # A timeout on a decrease could mean it was applied. Reserve the extra margin.
                assumed = {s: min(before[s], plan.wanted[s]) for s in refused if before.get(s)}
                assumed.update(sent)
                debit = sum(
                    abs(pos.notional) * (1 / assumed[s] - 1 / before[s])
                    for s, pos in snapshot.positions.items()
                    if s in assumed and before.get(s)
                )
                row["margin_debit"] = max(0.0, debit)
        else:
            sent, refused = await self._push_leverage(plan.wanted, reassert=reassert)
        if reassert:
            self.state.leverage_reasserted_day = day
        self.state.leverage_streaks = plan.streaks
        self.state.leverage_tiered = sorted(set(managed) & (set(plan.ideal) | set(self.state.leverage_tiered)))
        standing = {symbol: self.state.leverage_set[symbol] for symbol in managed if symbol in self.state.leverage_set}
        return {**row, "sent": sent, "refused": refused, "reasserted": reassert, "set": standing}

    def _liquidity(self, bars: Mapping[str, pd.DataFrame]) -> dict[str, float]:
        """Average quote volume per bar over the trailing window (falls back to volume x close)."""
        out: dict[str, float] = {}
        window = max(1, self.config.liquidity_window)
        for symbol, frame in bars.items():
            tail = frame.tail(window)
            if "quote_volume" in tail.columns:
                value = float(tail["quote_volume"].astype(float).mean())
            else:
                value = float((tail["volume"].astype(float) * tail["close"].astype(float)).mean())
            if len(tail) == window and math.isfinite(value) and value > 0:
                out[symbol] = value
        return out

    async def _clock_skew(self) -> dict[str, Any]:
        """Where the host clock sits relative to the venue's, and whether that endangers the cycle (D-025).

        The operator's decision is that the host clock is the reference, so a *constant* offset is an
        accepted state, not a fault: with an offset close to a whole number of intervals the loop still
        wakes just after a real bar close and trades the bar that just closed.  What is dangerous is the
        remainder - how far the wake-up sits from a real bar boundary - and a *jump*, which remaps every
        label and can send the income watermark backwards (the -1023 of 2026-09-04).  Both are watched
        here; the raw offset is recorded but never alerted on.  The probe is free (the port already asks
        the venue for its time) and must never be why a cycle fails, so every error is swallowed.
        """
        probe = getattr(self.market, "server_time_ms", None)
        if not callable(probe):
            return {"skew_ms": None, "alignment_ms": None, "whole_bars": None, "beyond_tolerance": False}
        try:
            before = self.clock.now_ms()
            server = int(await probe())
            after = self.clock.now_ms()
        except Exception as exc:
            logger.warning("clock skew probe failed (%s); continuing", exc)
            return {"skew_ms": None, "alignment_ms": None, "whole_bars": None, "beyond_tolerance": False}
        interval = self.config.interval_ms
        skew = float(server - (before + after) / 2)
        alignment = ((skew + interval / 2) % interval) - interval / 2  # signed distance to a bar boundary
        beyond = abs(alignment) > self.config.max_bar_alignment_ms
        previous = self.state.last_clock_skew_ms
        jumped = previous is not None and abs(skew - previous) > interval / 2
        self.state.last_clock_skew_ms = skew
        if beyond:
            logger.warning(
                "the wake-up sits %.1fs from a real bar boundary (offset %.0fs); the loop may act on a bar "
                "that has not closed at the venue",
                alignment / 1000.0,
                skew / 1000.0,
            )
        if jumped:
            logger.warning(
                "host clock jumped %.0fs since the last cycle; labels before and after differ",
                (skew - (previous or 0.0)) / 1000.0,
            )
        if (beyond and not self._alignment_alerted) or jumped:
            self._alignment_alerted = True
            await self.alerts.send(
                f"北斗时钟：本机与交易所相差 {skew / 1000.0:+.0f}s，距 K 线边界 {alignment / 1000.0:+.1f}s"
                + (f"；自上一周期跳变 {(skew - (previous or 0.0)) / 1000.0:+.0f}s" if jumped else "")
            )
        if not beyond:
            self._alignment_alerted = False
        return {
            "skew_ms": skew,
            "alignment_ms": alignment,
            "whole_bars": round(skew / interval),
            "beyond_tolerance": beyond,
            "jumped": jumped,
        }

    def _remember_order(self, report: ExecutionReport) -> None:
        """Keep the D-032 order-id set current within a run; a fill of this order must not read as foreign."""
        if report.ack is not None and report.ack.order_id:
            self._placed_order_ids().add((report.ack.symbol, str(report.ack.order_id)))

    def _close_shares(self, order: PlannedOrder) -> dict[str, float] | None:
        if not order.reduce_only:
            return None
        return strategy_shares(self.state.last_contributions, self.config.strategy_weights, order.symbol)

    async def _own_trade_ids(
        self,
        since: int,
        now: int,
        close_shares: dict[tuple[str, str], dict[str, float]] | None = None,
        *,
        fee_fills: list[dict[str, Any]] | None = None,
    ) -> set[tuple[str, str]] | None:
        """Join income to user trades and local order IDs. None means provenance was unavailable. See docs/CONTINUOUS_EXECUTION.md."""
        probe = getattr(self.venue, "user_trades", None)
        if not callable(probe):
            return None
        try:
            fills = await probe(since, now)
        except Exception as exc:
            logger.warning("userTrades unavailable (%s); fill ownership is unverified", type(exc).__name__)
            if self.demo_orders is not None or self.config.mainnet_limits is not None:
                raise
            return None
        if fee_fills is not None:
            fee_fills.extend(fills)
        own_orders = self._placed_order_ids()
        if close_shares is not None and fills:
            owners = {
                (str(row["symbol"]), str(row["order_id"])): row["close_shares"]
                for row in self.store.read_jsonl(self.store.trades_path)
                if row.get("symbol")
                and row.get("order_id")
                and row.get("status") != "UNKNOWN"
                and isinstance(row.get("close_shares"), dict)
            }
            for fill in fills:
                symbol = str(fill.get("symbol") or "")
                key = (symbol, str(fill.get("orderId")))
                if key in owners and fill.get("id") is not None:
                    close_shares[(symbol, str(fill["id"]))] = owners[key]
        return {
            (symbol, str(fill["id"]))
            for fill in fills
            if fill.get("id") is not None
            and (symbol := str(fill.get("symbol") or ""))
            and (symbol, str(fill.get("orderId"))) in own_orders
        }

    def _placed_order_ids(self) -> set[tuple[str, str]]:
        """Order ids this loop got an ack for, from its own append-only trade log."""
        if self._own_orders is None:
            self._own_orders = {
                (str(row["symbol"]), str(row["order_id"]))
                for row in self.store.read_jsonl(self.store.trades_path)
                if row.get("order_id") and row.get("symbol") and row.get("status") != "UNKNOWN"
            }
        return self._own_orders

    def venue_now_ms(self) -> int:
        """Now on the venue's clock, falling back to the host's for venues that do not keep an offset."""
        probe = getattr(self.venue, "venue_time_ms", None)
        if not callable(probe):
            return self.clock.now_ms()
        try:
            return int(probe())
        except Exception as exc:  # never a reason for a cycle to fail
            logger.warning("venue clock unavailable (%s); using the host clock for the income window", exc)
            return self.clock.now_ms()

    async def _note_lost_income_watermark(self) -> dict[str, Any] | None:
        """Report a missing watermark once. Never infer a clean first start after completed cycles. See docs/CONTINUOUS_EXECUTION.md."""
        if self.state.last_income_ms is not None or self.state.cycles <= 0:
            return None
        fact = {
            "lost": True,
            "cycles": int(self.state.cycles),
            "restarts": int(self.state.restarts),
            "restarted_from": self.state.last_bar_ms,
            "at": utc_now_iso(),
        }
        self._income_watermark_lost = fact
        logger.error(
            "income watermark (last_income_ms) is missing after %d cycles; income earned since the last "
            "cycle will never enter attribution.jsonl",
            self.state.cycles,
        )
        await self.alerts.send(
            f"北斗：state.json 的收入水位线（last_income_ms）丢了——已跑过 {self.state.cycles} 个周期却没有它。"
            "停机期间的 income 永远不会进 attribution.jsonl，M-010 的样本外窗口从现在重新起算，"
            "而读数上只会显示窗口变短。请核对 attribution.jsonl 的 since_ms/until_ms 衔接，并记下这个缺口。",
            key="income-watermark-lost",
        )
        return fact

    async def _ingest_income(
        self, bar_open_ms: int, equity: float, *, balance_read_from_ms: int | None = None
    ) -> dict[str, Any]:
        """Use venue time and separate funding cutoffs. Attribute late funding to the previous book. See docs/CONTINUOUS_EXECUTION.md."""
        now = self.venue_now_ms()
        # Reachable when a cycle runs without `startup` having asked first (`run_cycle` is called
        # directly by the reproduction path and by tests); the alert key makes the two at most one
        # message.  `lost` is consumed here rather than re-read, so exactly one cycle row carries it.
        lost = self._income_watermark_lost or await self._note_lost_income_watermark()
        self._income_watermark_lost = None
        since = self.state.last_income_ms or now
        if self.state.last_funding_ms is None or lost is not None:
            # A state.json from before the lagged window, or a first start: begin at `since` and never
            # before it - the old window already read every row that was visible to it, and reading them
            # again counts them twice.  After A3 the main window restarts at now, and a funding watermark
            # left behind would credit the whole outage's funding to the book held before it.
            self.state.last_funding_ms = since
        if since > now:
            # The watermark is in the future, so [since, now] would be rejected with -1023 and abort the
            # whole cycle before it can trade; moving the watermark back would silently drop the income in
            # between.  Skip ingestion for this cycle, keep the watermark, and let the cycle trade.  Reached
            # on 2026-09-04 when the host clock moved backwards by 3,612 s, and still reachable now that the
            # window is venue-basis: the venue's clock can move too, and a venue that cannot be reached
            # falls this back to the host's.  The funding window is skipped with it, both watermarks kept.
            skew = since - now
            if self.config.mainnet_limits is not None:
                self._latch_mainnet_pilot("MAINNET_PILOT_INCOME_CLOCK_MISMATCH")
            logger.warning("income watermark is %d ms ahead of the clock; skipping ingestion this cycle", skew)
            return {"total": 0.0, "rows": 0, "by_type": {}, "rebaselined": False, "clock_skew_ms": skew}
        if self._continuous_budget:
            await self._check_continuous_flows()
        fetched = await self.venue.income(since, now)
        anchor = self.state.day_start_observed_ms
        day_flow = (
            usdt_day_flow(fetched, anchor, since, self.state.day_start_observed_from_ms, balance_read_from_ms)
            if self._uses_usdt_day_anchor() and anchor is not None
            else 0.0
        )
        seen = {
            event
            for record in self.store.read_jsonl(self.store.attribution_path)
            if int(record.get("until_ms", 0)) >= since - FUNDING_SETTLE_LAG_MS
            for event in record.get("venue_income_ids", [])
        }

        def event_key(row: Mapping[str, Any]) -> str | None:
            if row.get("tranId") is None:
                return None
            return json.dumps([row.get(k) for k in ("tranId", "symbol", "incomeType", "asset", "time")])

        def unseen(row: Mapping[str, Any]) -> bool:
            key = event_key(row)
            if key is None:
                return True
            if key in seen:
                return False
            seen.add(key)
            return True

        rows = [row for row in fetched if row.get("incomeType") != "FUNDING_FEE" and unseen(row)]
        flows = external_flows(rows, asset="USDT" if self._uses_usdt_day_anchor() else None)
        if self.config.mainnet_limits is not None and flows["rows"]:
            self._latch_mainnet_pilot("MAINNET_PILOT_EXTERNAL_CASH_FLOW")
        late, current, window = await self._settled_funding(since, now)
        late = [row for row in late if unseen(row)]
        current = [row for row in current if unseen(row)]
        flows["rebaselined"] = False
        if window is not None:
            flows["funding_window"] = window
        late_record = self._late_funding_record(late, since)
        records: list[dict[str, Any]] = []
        if late_record is not None:
            records.append(late_record | {"venue_income_ids": [key for row in late if (key := event_key(row))]})
        # Every other type exactly as before; this window's own FUNDING_FEE rows are the lagged one's.
        charged = [row for row in rows if row.get("incomeType") != "FUNDING_FEE"] + current
        if charged and (
            self.state.last_contributions or self.demo_orders is not None or self.config.mainnet_limits is not None
        ):
            close_shares: dict[tuple[str, str], dict[str, float]] = {}
            fee_fills: list[dict[str, Any]] = []
            own_trade_ids = await self._own_trade_ids(since, now, close_shares, fee_fills=fee_fills)
            receipts = commission_receipts(fee_fills, charged, own_trade_ids)
            result = attribute(
                charged,
                self.state.last_contributions,
                self.config.strategy_weights,
                own_trade_ids=own_trade_ids,
                close_shares=close_shares,
            )
            foreign = result["foreign"]
            if foreign["rows"]:
                logger.warning(
                    "%d income row(s) totalling %+.2f USDT came from fills this loop did not place (%s); "
                    "reported under `foreign`, kept out of the strategy series",
                    foreign["rows"],
                    foreign["total"],
                    ", ".join(sorted(foreign["by_symbol"])) or "no symbol",
                )
                await self.alerts.send(
                    f"北斗：{foreign['rows']} 条流水共 {foreign['total']:+.2f} USDT 来自本循环没下过的成交"
                    f"（{', '.join(sorted(foreign['by_symbol'])) or '无标的'}），已排除在策略归因之外"
                )
            if result["by_symbol"] or foreign["rows"]:
                records.append(
                    {
                        "bar_open_ms": self.state.last_bar_ms or bar_open_ms,
                        "since_ms": since,
                        "until_ms": now,
                        **(
                            {"venue_income_ids": keys}
                            if (keys := [key for row in charged if (key := event_key(row))])
                            else {}
                        ),
                        **({"order_fees": receipts} if receipts else {}),
                        **result,
                    }
                )
        for record in records:  # nothing is written until both windows answered; the older bar goes first
            self.store.append_attribution(record)
        self.state.last_income_ms = now
        if window is not None:
            self.state.last_funding_ms = window["until_ms"]
        self.state.income_prev_contributions = {k: dict(v) for k, v in self.state.last_contributions.items()}
        self.state.income_prev_bar_ms = self.state.last_bar_ms or bar_open_ms
        if self._uses_usdt_day_anchor() and self.state.day_start_equity is not None:
            base = self.state.day_start_equity
            if day_flow is None or not math.isfinite(base + day_flow) or base + day_flow <= 0:
                self.state.day_start_equity = None
                flows["day_baseline_unverified"] = True
            elif day_flow:
                self.state.day_start_equity += day_flow
                flows["day_start_adjustment_usdt"] = day_flow
        if flows["rows"] > 0:
            flows["rebaselined"] = True
            logger.warning(
                "external cash flow %+.2f over %d row(s) %s since %s; current equity %.2f",
                flows["total"],
                flows["rows"],
                flows["by_type"],
                datetime.fromtimestamp(since / 1000, tz=UTC).isoformat(timespec="seconds"),
                equity,
            )
            if not self._uses_usdt_day_anchor():
                self.state.day_start_equity = equity
            self.state.equity_hwm = equity
            await self.alerts.send(
                f"北斗外部资金变动 {flows['total']:+.2f} USDT（{flows['rows']} 条流水 {flows['by_type']}）；"
                f"当前权益 {equity:.2f}，日初基线 {self.state.day_start_equity}"
            )
        if lost is not None:
            flows["watermark_lost"] = lost
        return flows

    async def _settled_funding(
        self, since: int, now: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int] | None]:
        """Read (last_funding_ms, now - lag], propagating failures before advancing either watermark. See docs/CONTINUOUS_EXECUTION.md."""
        start, until = int(self.state.last_funding_ms or since), now - FUNDING_SETTLE_LAG_MS
        if until <= start:
            return [], [], None
        late: list[dict[str, Any]] = []
        current: list[dict[str, Any]] = []
        for row in await self.venue.income(start, until):
            if row.get("incomeType") != "FUNDING_FEE":
                continue
            try:
                stamp: int | None = int(row["time"])
            except (KeyError, TypeError, ValueError):
                stamp = None
            if stamp is not None and not start < stamp <= until:
                continue
            (late if stamp is not None and stamp < since else current).append(row)
        return late, current, {"since_ms": start, "until_ms": until, "rows": len(late) + len(current)}

    def _late_funding_record(self, late: list[dict[str, Any]], since: int) -> dict[str, Any] | None:
        """Credit delayed funding to the previous book. See docs/CONTINUOUS_EXECUTION.md."""
        if not late:
            return None
        book, bar = self.state.income_prev_contributions, self.state.income_prev_bar_ms
        if not book or bar is None:
            summed = sum(bucket["total"] for bucket in summarize_income(late).values())
            logger.warning("%d funding row(s), %+.4f USDT, paid before this loop held a book", len(late), summed)
            return None
        result = attribute(late, book, self.config.strategy_weights, own_trade_ids=frozenset())
        start = int(self.state.last_funding_ms or since)
        return {"bar_open_ms": bar, "since_ms": start, "until_ms": since, "late_funding": True, **result}

    async def _risk_ladder(self, bar_open_ms: int) -> dict[str, Any]:
        """Persist the attributed drawdown ladder separately from equity repricing and registry changes. See docs/CONTINUOUS_EXECUTION.md."""
        policy = Policy()
        base = float(self.config.portfolio.vol_target)
        gate = self.config.account_gate
        # mainnet acts on its own rungs (M2), which live outside `Policy` so demo's digest does not move; the
        # ruler's `action` label is built from the same rungs, since the class defaults describe demo's
        rungs, params = policy.drawdown_ladder, RiskBudgetParams()
        if gate is not None and gate not in (PAPER_DEMO_GATE, CONTINUOUS_PAPER_GATE):
            rungs = venue_drawdown_ladder(gate.host, base)
            (first_at, first_to), (last_at, last_to) = sorted(rungs, reverse=True)
            params = RiskBudgetParams(
                deescalate_at=-first_at, rollback_at=-last_at, deescalate_to=first_to, rollback_to=last_to
            )
        if gate == CONTINUOUS_PAPER_GATE:
            # Same relative cuts as Demo for sensitivity analysis only.
            rungs = ((-0.2803, base * 0.75), (-0.4005, base * 0.5))
            params = RiskBudgetParams(
                deescalate_at=0.2803, rollback_at=0.4005, deescalate_to=base * 0.75, rollback_to=base * 0.5
            )
        step = ladder_step(
            reading=attributed_drawdown_state(
                self.store.read_jsonl(self.store.cycles_path),
                self.store.read_jsonl(self.store.attribution_path),
                params,
                usdt_basis=self.config.guards.max_gross_denominator == "usdt_equity",
            ),
            standing=dict(self.state.risk_ladder or {}),
            base=base,
            rungs=rungs,
            grace_cycles=policy.drawdown_grace_cycles,
            bar_open_ms=bar_open_ms,
            now=utc_now_iso(),
        )
        if gate is not None:
            # demo's are inside `policy_digest`, which every cycle records; these are not, so the block says them
            step.block["rungs"] = [list(rung) for rung in rungs]
        if step.standing is not None:
            self.state.risk_ladder = step.standing
        for message in step.warnings:
            logger.warning("%s", message)
        for message in step.alerts:
            await self.alerts.send(message)
        return step.block

    async def _check_probes(self, bar_open_ms: int) -> list[dict[str, Any]]:
        """D-019: evaluate every probe book's stop rule on its mark-to-market P&L; a stopped book leaves the model.

        The message quotes the reading that fired, the marked one (`probe_status`, since the 2026-10-03 batch).
        It used to format `pnl_pct`, which on the new gate can be None while the marked reading crosses - the
        realised series is empty whenever no position closed in the window.
        """
        if not self.config.probes:
            return []
        rows = self.store.read_jsonl(self.store.attribution_path)
        now = self.clock.now_ms()
        statuses: list[dict[str, Any]] = []
        for probe in self.config.probes:
            stopped = self.state.stopped_books.get(probe.book)
            if stopped is not None:
                statuses.append({"book": probe.book, "strategy": probe.strategy, "status": "STOPPED", **stopped})
                continue
            status = probe_status(
                probe,
                rows,
                equity=self.state.last_equity,
                now_ms=now,
                # the second caliber's inputs; see `probe.marked_pnl`
                cycles=self.store.read_jsonl(self.store.cycles_path),
            )
            if status["stop"]:
                reason = (
                    f"近 {probe.window_days} 天盯市盈亏占权益 {status['marked_pnl_pct']:.4f}"
                    f"（{status['marked_bars']} 根 bar）已跌破 -{probe.max_loss}"
                )
                if probe.halts:
                    self.state.stopped_books[probe.book] = {
                        "at": utc_now_iso(),
                        "bar_open_ms": bar_open_ms,
                        "pnl": status["pnl"],
                        "pnl_pct": status["pnl_pct"],
                        "marked_pnl_pct": status["marked_pnl_pct"],
                        "reason": reason,
                    }
                    self.model = _without_books(self.model, [probe.book])
                    status["status"] = "STOPPED"
                    logger.warning("probe book %s stopped: %s", probe.book, reason)
                    await self.alerts.send(f"北斗：探针账本 {probe.book}（{probe.strategy}）已停用 —— {reason}")
                else:
                    # §3: a main sleeve that fires is DEMOTED and recounts, it does not stop trading.
                    # Recorded and alerted all the same - the transition is a governance action taken
                    # on this row, and a row nobody is told about is not a control.
                    status["status"] = "STOP_REPORTED"
                    logger.warning("main book %s hit its stop (not halted): %s", probe.book, reason)
                    await self.alerts.send(
                        f"北斗：主账本 {probe.book}（{probe.strategy}）触发 P&L stop —— {reason}。"
                        "按 §3 降级回 probe 重新计窗口，**未停止交易**"
                    )
            statuses.append(status)
        return statuses

    def backoff_seconds(self) -> float:
        """Delay after a failed cycle: 60s doubling per consecutive error, capped at 1 hour (M-004)."""
        return float(min(3600.0, 60.0 * 2 ** max(0, self.consecutive_errors - 1)))

    async def _backoff(self, bar_open_ms: int) -> None:
        """Sleep the failure backoff, then charge M-Q03 for every bar that closed while we slept.

        The backoff itself is right (M-004) and unchanged.  What was wrong until 2026-09-13 is that
        the bars it eats left NO trace anywhere a threshold could see: the ERROR row belongs to the
        bar that failed, `wait_for_bar_close` returns the next bar to close and never mentions the
        ones already gone, and `_record_missed_rebalance` - the only thing that moves
        `missed_rebalances` - was reachable from the restart path alone.  From the seventh consecutive
        failure each sleep is a whole 1h bar (60 -> 120 -> ... -> 3600, capped), and the running total
        by then is about 7,380s, so a venue outage could silently cost two bars and more against a
        `max_missed_rebalances: 0` that would report zero.

        One row per bar, at the same reason-bearing shape the restart misses use, so `restart_cost`
        counts them with no change on its side.  The scan is bounded by the sleep we actually measured
        rather than by the clock alone: a clock that jumped forward is a different fault and must not
        be able to write an unbounded number of rows out of this one.
        """
        started = self.clock.now_ms()
        delay = self.backoff_seconds()
        if self._idle_check is None:
            await self.clock.sleep(delay)
        else:
            while delay > 0:
                slice_seconds = min(60.0, delay)
                await self.clock.sleep(slice_seconds)
                await self._idle_check()
                delay -= slice_seconds
        resumed = self.clock.now_ms()
        interval = self.config.interval_ms
        # Always set by `run()` before the first cycle; 0.0 only when a cycle is driven directly.
        window = self.rebalance_window if self.rebalance_window is not None else 0.0
        last_closed = last_closed_bar_open_ms(resumed, interval)
        # Bars that had already closed when the sleep began are owed too, and are read off the clock
        # BEFORE the sleep, so a jump during it cannot inflate them.  Until 2026-09-30 the bound was the
        # sleep alone, which assumed the failed cycle ran on time: on 2026-09-29 the host slept, the
        # 06:00 cycle failed at 08:58Z with 07:00 already closed, a 4.78h sleep allowed 5 rows for the 6
        # bars 07-12, and 12:00 was left with none.
        already = max(0, (last_closed_bar_open_ms(started, interval) - bar_open_ms) // interval)
        limit = already + int(max(0, resumed - started) // interval) + 1
        bar = bar_open_ms + interval
        while bar <= last_closed and limit > 0:
            self._record_missed_rebalance(
                bar, late_seconds(bar, interval, at_ms=resumed), window, reason=BACKOFF_REASON
            )
            bar += interval
            limit -= 1

    async def _announce_guards(self, decision: GuardDecision, bar_open_ms: int) -> None:
        """Alert on every change of the guard state, in both directions (M-001).

        Edge-triggered: a stale-data stretch or an engaged kill switch alerts once when it
        starts and once when it clears, rather than every hour or never.  Without this a
        guard could stop the book trading for a whole day and leave nothing but a heartbeat
        field, which is the opposite of what "unattended" is supposed to mean.
        """
        reasons = list(decision.reasons)
        if reasons == self.state.last_guard_reasons:
            return
        bar = datetime.fromtimestamp(bar_open_ms / 1000, tz=UTC).isoformat()
        if reasons:
            skipped = "，本周期已跳过" if decision.skip_cycle else ""
            told = "、".join(describe_guard_reason(reason) for reason in reasons)
            await self.alerts.send(f"北斗风控触发 {bar}：{told}{skipped}")
        else:
            await self.alerts.send(f"北斗风控解除 {bar}：已恢复正常交易")
        logger.warning("guard state changed: %s -> %s", self.state.last_guard_reasons, reasons)
        self.state.last_guard_reasons = reasons

    def _finish_cycle(
        self,
        record: dict[str, Any],
        contributions: Mapping[str, Mapping[str, float]],
        book_weights: Mapping[str, Mapping[str, float]] | None = None,
        closes: Mapping[str, float] | None = None,
    ) -> None:
        record.setdefault("timing", {}).update(completed_ms=self.clock.now_ms(), phase="complete")
        # Reaching here means the cycle completed (a guard skip is a completed cycle too), so the error streak
        # is over.  The count used to live on the persisted state and had to be cleared before the save, or a
        # restart in the gap loaded a phantom error; since DL-L2 it is a process attribute and that whole class
        # of bug is gone with the field - a fresh process starts at zero because it cannot do otherwise.
        self.consecutive_errors = 0
        # T-L07: every position change must trace back to (bar, strategy, score, weight).  The score lives in
        # `contributions`, which state.json overwrites every cycle, so without this line the trail is gone within
        # the hour; cycles.jsonl is append-only and already carries the bar and the final weights.
        record["contributions"] = {
            strategy: {symbol: float(value) for symbol, value in values.items() if value}
            for strategy, values in contributions.items()
        }
        # Which book each of those strategies belongs to.  `contributions` keys by STRATEGY, and two
        # instruments that ask a question about ONE book were both answering it on the sum of two:
        # M-015's `compression` (the 2026-09-12 alert: 0.96 combined, 0.1195 on the main book alone)
        # and M-Q08's slippage (5.47 bps combined; 0.80 main-only, 16.18 on the four names the probe
        # adds).  Neither reader has the registry, so neither could tell the books apart.  One line of
        # fact, written where the cycle already writes what it ran - not a new measurement.
        record["books"] = {entry.id: entry.book for entry in self.model.entries}
        # Each book's own weights before `combine_books` sums them (2026-09-12 pre-registration).
        # A sleeve's mark-to-market P&L - the quantity its evidence is in, and the one the probe stop
        # is calibrated against - cannot be computed from anything else the record holds:
        # `contributions` is per strategy and pre-sizing, and `targets` is already the sum.
        if book_weights:
            record["book_weights"] = {
                book: {symbol: float(value) for symbol, value in weights.items() if value}
                for book, weights in book_weights.items()
            }
        if closes:
            # The bar's own closes, so a per-book mark-to-market P&L is computable from the RECORD
            # rather than from a store that syncs on its own schedule.  Eighteen floats a cycle, and
            # it is the fact rather than the conclusion: a derived scalar would answer only the
            # question asked today, and the probe stop is the second caliber question this month.
            record["closes"] = {symbol: float(value) for symbol, value in closes.items()}
        self.state.last_bar_ms = int(record["bar_open_ms"])
        self.state.last_targets = dict(record["targets"])
        # per-strategy memory for the hold seed (D-005): symbols that left the managed set keep their last
        # contribution, as the backtest's forward-fill does; strategies no longer in the model are dropped.
        self.state.last_contributions = {
            strategy: {**self.state.last_contributions.get(strategy, {}), **{s: float(v) for s, v in values.items()}}
            for strategy, values in contributions.items()
        }
        self.state.last_equity = float(record["equity"])
        self.state.cycles += 1
        self.store.save(self.state)
        if self.rebalance_window is not None:
            record["window_seconds"] = self.rebalance_window
        self.store.append_cycle(record)
        # DL-G9: on disk now, and not a line earlier - see `_construction_recorded` for both directions.
        if "construction_full" in record:
            self._construction_recorded = True
        self.store.heartbeat(
            {
                "phase": "SKIPPED" if record["skip"] else "OK",
                "rebalance_status": record.get("rebalance_status"),
                "actual_exposure_limit": record.get("actual_exposure_limit"),
                "bar_open_ms": record["bar_open_ms"],
                "equity": record["equity"],
                "orders": len(record["orders"]),
                "guard_reasons": record["guard_reasons"],
                "exit_events": len(record.get("exit_events") or []),
                "external_flows": (record.get("external_flows") or {}).get("total", 0.0),
                "clock_skew_ms": (record.get("clock") or {}).get("skew_ms"),
                "clock_alignment_ms": (record.get("clock") or {}).get("alignment_ms"),
                "throttle_scalar": (record.get("throttle") or {}).get("scalar", 1.0),
                "universe_size": len(self.universe),
                "history_bars": self.history_bars,
                "construction": construction_fingerprint(self.config)["digest"][:12],
                "registry": registry_digest(self.model),
                "probes": {str(p["book"]): str(p["status"]) for p in (record.get("probes") or [])},
                "next_bar_close_ms": int(record["bar_open_ms"]) + 2 * self.config.interval_ms,
                **self.runtime_identity,
                "dry_run": self.config.dry_run,
            }
        )

    def _uses_usdt_day_anchor(self) -> bool:
        return self.config.mainnet_limits is None and self.config.guards.max_gross_denominator == "usdt_equity"

    def _record_day_anchor(
        self, snapshot: Snapshot, observed_from_ms: int | None = None, observed_through_ms: int | None = None
    ) -> None:
        now = self.venue_now_ms() if observed_through_ms is None else observed_through_ms
        if not self._uses_usdt_day_anchor():
            self._roll_day(now, snapshot.equity)
            return
        day = _utc_day(now)
        if self.state.day == day and self.state.day_start_observed_ms is not None:
            return
        self.state.day = day
        self.state.day_start_equity = None
        self.state.day_start_observed_ms = None
        self.state.day_start_observed_from_ms = None
        usdt = snapshot.account.usdt_equity
        if now % 86_400_000 > 120_000:
            for row in reversed(self.store.read_jsonl(self.store.cycles_path)):
                at = row.get("at")
                if not at or not str(at).startswith(day):
                    break
                observed = int(datetime.fromisoformat(str(at)).timestamp() * 1000)
                past = (row.get("collateral") or {}).get("usdt_equity")
                if not row.get("dry_run") and observed % 86_400_000 <= 120_000 and isinstance(past, (int, float)):
                    now, usdt = observed, float(past)
                    observed_from_ms = observed - observed % 86_400_000
                    break
        start = now if observed_from_ms is None else observed_from_ms
        if (
            _utc_day(start) == day
            and start <= now
            and now % 86_400_000 <= 120_000
            and usdt is not None
            and math.isfinite(usdt)
            and usdt > 0
        ):
            self.state.day_start_equity = usdt
            self.state.day_start_observed_ms = now
            self.state.day_start_observed_from_ms = start

    def _roll_day(self, now_ms: int, equity: float) -> None:
        day = datetime.fromtimestamp(now_ms / 1000, tz=UTC).strftime("%Y-%m-%d")
        if self.state.day != day or self.state.day_start_equity is None:
            self.state.day = day
            self.state.day_start_equity = equity
            self.state.day_start_observed_ms = now_ms


def _utc_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def _needs_metrics(spec: Any, params: Mapping[str, Any]) -> bool:
    predicate = getattr(spec, "needs_metrics", None)
    return bool(predicate(params)) if callable(predicate) else False


def kill_switch_engaged(paths: Sequence[Path]) -> bool:
    """Engaged if ANY of them exists.  A kill switch fails toward stopping.

    Two paths, because one of them is wherever the operator's habit points: the account-scoped file
    (L1-07) and whatever the profile configured.  Reading only the new one would silently ignore an
    operator who engaged the old one, which is the same defect this fixes, aimed the other way.
    """
    return any(path.exists() for path in paths)


def engage_kill_switches(paths: Sequence[Path], reason: str) -> list[Path]:
    """Write every path, returning those written.  Both, so there is no window where it is weaker."""
    written: list[Path] = []
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(reason, encoding="utf-8")
        written.append(path)
    return written


def release_kill_switches(paths: Sequence[Path]) -> list[Path]:
    """Remove every one that exists.  Release has to clear both or the operator cannot get back in."""
    removed: list[Path] = []
    for path in paths:
        if path.exists():
            path.unlink()
            removed.append(path)
    return removed


def daily_vol_from_annual(annual: Mapping[str, float]) -> dict[str, float]:
    """Turn stage 1's annualised sizing divisor into the daily unit the exit overlay is written in.

    ``asset_vol`` is annualised (``beidou_alpha.portfolio.asset_vol``); ``exits.stop_loss`` is in daily
    volatility units.  Dividing by sqrt(365) puts the liquidation distance on the same axis as the
    stop, so "the stop is 6 units away and the liquidation is 40" is a sentence an operator can read
    off one cycle row.

    Which way the floor errs is worth knowing: ``asset_vol`` is clipped at ``min_asset_vol``, so a
    genuinely quiet symbol is divided by a volatility LARGER than its own and therefore reads CLOSER
    to liquidation than it is.  Conservative, and stated rather than discovered.
    """
    out: dict[str, float] = {}
    for symbol, value in annual.items():
        try:
            vol = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(vol) or vol <= 0.0:
            continue
        out[str(symbol)] = vol / math.sqrt(365.0)
    return out


def liquidation_view(*, positions: Sequence[Any], daily_vol: Mapping[str, float]) -> dict[str, Any]:
    """M-Q06 for one cycle: how close the account is to a liquidation, and how much it cannot see.

    Observability, so it may not stop a cycle - the same contract as ``asset_vol`` above and
    ``_crowding_effect`` below.  A metric that can halt the book is a worse instrument than no metric,
    so its own failure is recorded in the row instead of raised.
    """
    empty: dict[str, Any] = {
        "min_distance": None,
        "symbol": None,
        "measured": 0,
        "unreachable": 0,
        "unmeasurable": 0,
    }
    try:
        return min_liquidation_distance(list(positions), daily_vol)
    except Exception as exc:
        return empty | {"error": f"{type(exc).__name__}: {exc}"}


def liquidation_alert(view: Mapping[str, Any], *, threshold: float) -> str | None:
    """M-Q06's failure action: the message to send, or ``None`` when there is nothing to say.

    Only a *measured* distance can breach.  "Every position is out of reach" is the account's ordinary
    state under cross margin - 14 of 18 on 2026-09-07 - and the instrument's own failure is a bug
    report, not a margin call; neither is an alarm about the book, and treating them as one would
    train the operator to ignore this channel.

    Baseline, measured rather than left as the plan's "unmeasured": the nearest reachable liquidation
    sat at 242 daily-vol units (TUTUSDT), 24x this threshold.
    """
    distance = view.get("min_distance")
    if not isinstance(distance, (int, float)) or distance >= threshold:
        return None
    return (
        f"北斗：最近的强平距离只剩 {distance:.1f} 个日波动单位（{view.get('symbol')}），"
        f"已进入 {threshold:.0f} 个单位的下限内（M-Q06）；本次有 {view.get('measured')} 个持仓可测"
    )


def metrics_refusal(*, needs_metrics: Sequence[str], live_coverage_bars: int, required_bars: int) -> str | None:
    """KILL-027, made structural: a metrics signal may not trade on data live cannot see.

    Research eats the T+1 daily metrics archive; live can only read the 30-day REST window.  Ingesting
    the archive and letting a strategy use it is the purest form of "research panel strictly larger
    than the live panel" - the defect P1-01 closed for the cross-sectional operators and KILL-027 named
    in general - and it would arrive silently, as a signal that backtests well and trades on nothing.

    So the ingestion ships with its own refusal: a strategy that declares it needs metrics does not
    start until the LIVE source can answer for the history it needs.  Costs nothing to any strategy
    shipping today, because none of them declare it.

    History is not all the wiring job owes (backtest-guard 2026-09-29).  Research gives a bar the bucket that
    closed AT its close; REST publishes it minutes later (`report_data.snapshot_lag` counts how late), and
    `run_cycle` polls after the targets.  A decision reading the store before its own poll is an hour behind.
    """
    if not needs_metrics:
        return None
    if live_coverage_bars >= required_bars:
        return None
    return (
        f"{', '.join(sorted(needs_metrics))} need metrics, and the live metrics source covers "
        f"{live_coverage_bars} of the {required_bars} bars they require; research reads the T+1 archive "
        "and live cannot, so trading this would be a research panel the live loop does not have "
        "(KILL-027)"
    )


def spot_refusal(*, needs_spot: Sequence[str], verification: Verification | None) -> str | None:
    """RISK-G3 at startup: a signal that reads spot may not trade until the spot/perp offset is shown.

    This is `beidou_data.alignment`'s first production caller, and the boundary it stands on is the
    one the module names: "该列不进实盘".  Not panel construction - `beidou_live.composition.load_panel`
    builds the RESEARCH panel too, and a gate there would have made the basis leaf unminable rather
    than untradeable, which is a different rule than the one anybody wrote down.

    Fail-closed, and until 2026-09-09 permanently so: `beidou_data.spot` recorded a real measurement
    (744/744 bars at lag 0, 0/743 one bar either way) and a sentence in a docstring is not a
    `Verification`, which `admits_live_signal` is deliberately unable to read.  What opens it now is
    still a measurement someone runs rather than an edit someone makes - `beidou data spot` re-takes it
    against the venue and writes the counts to `spot_alignment.json`, and `alignment.read_spot_verification`
    re-derives the verdict from those counts instead of believing the one written beside them.

    What this gate does NOT assert, and the distinction matters because the two failures look alike from
    here: that the LIVE panel carries a spot column at all.  `AlphaModel.targets` builds its panel from
    the bars the market-data port supplies and nothing supplies spot to it, so a basis strategy that got
    past this gate would raise `ExprError` from `_required_spot` on its first cycle.  Loud, immediate,
    and at startup rather than at some later bar - which is why this refusal is about the offset and the
    other half is a wiring job (DL-D5 block 4) rather than a second clause here that would have to guess.

    Only `spot_close` is asked about.  `Basis` is the sole spot reader and reads only the close, and
    admitting a column on its neighbours' evidence is precisely the fourth refusal `admits_live_signal`
    exists for - four of the six metrics columns passed M-011 on comparisons that never touched them.
    """
    if not needs_spot:
        return None
    admitted, reason = admits_live_signal(SPOT_BASIS_COLUMN, verification)
    if admitted:
        return None
    return (
        f"{', '.join(sorted(needs_spot))} read panel.spot, and {reason}; the perpetual and the spot "
        "bar are only comparable if that offset has been measured, and an unmeasured one is the DL-D2 "
        "defect one market over - systematic, always favourable, and silent"
    )


def margin_mode_refusal(mode: Mapping[str, Any], *, expect_multi_assets: bool, symbols: Sequence[str]) -> str | None:
    """KILL-R19 at startup: the reason to refuse this account, or ``None`` to proceed.

    Scoped to the symbols this book can trade.  ``positionRisk`` returns every listed contract - 736
    rows against a universe of 18 on 2026-09-07 - so an unscoped assertion would refuse to start over
    a symbol no order will ever be sent for.

    A residual this does NOT cover, recorded rather than left to be found: the universe is re-ranked
    daily (D-014), and a symbol that enters it later is not re-checked until the next restart.
    """
    wanted = set(symbols)
    problems = margin_mode_problems(
        multi_assets=bool(mode.get("multi_assets", False)),
        isolated_symbols=[str(s) for s in mode.get("isolated_symbols", ()) if str(s) in wanted],
        expect_multi_assets=expect_multi_assets,
    )
    return "; ".join(problems) if problems else None


def _crowding_effect(model: Any, inputs: Any) -> dict[str, Any]:
    """M-018, best-effort: observability must never be able to stop a cycle.

    Mirrors `asset_vol` above - a model or a signal that cannot supply it still trades, and the daily
    report renders the absence rather than reading a missing key as a zero (D-035's rule).
    """
    try:
        from beidou_alpha.panel import Panel
        from beidou_alpha.signals.tsmom import crowding_effect

        entry = next((e for e in model.entries if e.id == "tsmom"), None)
        if entry is None or inputs.funding_history is None:
            return {"enabled": False, "reason": "tsmom not enabled" if entry is None else "no funding history"}
        panel = Panel.from_frames(inputs.bars, model.interval, funding=inputs.funding_history)
        return crowding_effect(panel, entry.params)
    except Exception as exc:  # pragma: no cover - an instrument may not stop a trading cycle
        return {"enabled": False, "reason": f"{type(exc).__name__}: {exc}"}


def registry_digest(model: Any) -> str:
    """Digest of the strategy configuration the *running process* holds (DL-Q0 / KILL-Q15).

    The engine builds its model once, at startup, and never reloads it.  So editing
    ``config/alpha_registry.yaml`` changes what the file says without changing what the loop
    trades, and nothing in the live record could tell the two apart: the construction
    fingerprint (D-026) covers the portfolio layer only, the startup evidence gate runs before
    the divergence exists, and ``live verify`` rebuilds its model from the same file it is
    supposed to be checking.  On 2026-09-04 that gap opened for 93 cycles - the loop started at
    17:21Z, ``crowding_window`` went 0 -> 72 on disk at 20:03Z, and the process kept running 0.

    Twelve hex characters per cycle, next to the construction digest, so "what ran" is answerable
    from the record instead of from a commit timestamp.
    """

    def canonical(entry: Any) -> Mapping[str, Any]:
        """Params with the signal's defaults filled in, so an omitted default and an explicit one agree.

        A generated ``mined_*`` id may not be registered in this process; its raw params are
        then the honest answer, and still change when the configuration changes.
        """
        try:
            return get_signal(str(entry.id)).canonical_params(entry.params)
        except KeyError:
            return dict(entry.params)

    def stop_of(entry: Any) -> Mapping[str, Any] | None:
        """The stop rule this entry gives the loop, or None when it gives none.

        Built through `ProbeParams` rather than by reading the YAML, so the digest covers exactly the
        fields the loop acts on and cannot drift from them: prose (`reason`, `accepted_by`) stays out,
        and `accepted_on` stays IN because it decides where the trailing window starts.
        """
        probe = getattr(entry, "probe", None)
        if not probe:
            return None
        params = ProbeParams.from_entry(str(getattr(entry, "book", "main")), str(entry.id), probe)
        return {
            "window_days": params.window_days,
            "max_loss": params.max_loss,
            "review_after_days": params.review_after_days,
            "accepted_on": params.accepted_on,
            "halts": params.halts,
        }

    payload = {
        "strategies": {
            str(entry.id): {
                "book": str(getattr(entry, "book", "main")),
                "weight": float(getattr(entry, "weight", 1.0)),
                "params": canonical(entry),
                # 2026-09-09.  The threshold that STOPS A BOOK was in no digest at all - not this one,
                # not `construction_fingerprint`, not `registry_fingerprint`.  Measured: the shipped
                # registry, the same registry with tsmom's stop deleted, and the same registry with
                # `max_loss` tightened sixty-fold all produced the identical three digests.  So a probe's
                # stop could be relaxed, tightened until it fired daily, or removed, and `live status
                # --check` would keep reporting "registry：与正在运行的循环一致".
                #
                # KILL-Q15's shape on a risk control, which is worse than on the universe: that one
                # changes WHAT is traded, this one changes whether a book gets halted at all.
                # Conditional, for the reason the universe key is: a strategy that declares no probe
                # adds no key, so every registry without one keeps the digest it has.
                **({"probe_stop": stop} if (stop := stop_of(entry)) is not None else {}),
            }
            for entry in getattr(model, "entries", ())
        },
        "books": dict(sorted(getattr(model, "books", {}).items())),
        "ensemble_method": str(getattr(model, "ensemble_method", "mean")),
    }
    pinned = tuple(getattr(model, "universe", ()) or ())
    if pinned:
        # 2026-09-09.  A pinned universe decides WHICH SYMBOLS this process may hold, so a loop running
        # one while the file says another is KILL-Q15's exact shape - the failure this digest exists to
        # make visible.  It was nearly missed: `registry_fingerprint` (what a research report records)
        # and this function (what the loop reports every cycle) are two different payloads, and putting
        # the universe only in the first would have left the running record unable to tell.
        #
        # Conditional, for the reason the whole `CONSTRUCTION_PAYLOAD_VERSION` apparatus exists one
        # fingerprint over: adding the KEY unconditionally moves the digest of every registry that pins
        # nothing, and `live verify` would then report the running loop as diverged from a file
        # identical to the one it loaded.  The key appears exactly when a universe is pinned, and
        # pinning one SHOULD move the digest.
        payload["universe"] = list(pinned)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def construction_fingerprint(config: LiveConfig) -> dict[str, Any]:
    """Digest of the portfolio construction a cycle ran under (D-026).

    The registry fingerprint identifies the *signals*; the startup evidence gate compares *strategy*
    params.  Neither can see the construction - the vol target, the caps, the no-trade bands, the exit
    overlay, the throttle - even though changing one of them changes every weight.  Adopting P10 cell B
    on 2026-09-04 made that concrete: the live band moved to 0.40 while tsmom's cited evidence had been
    validated at 0.25, and nothing in the running record said so.  This does not gate anything; it makes
    a live record self-describing, which is what a later reader needs.
    """
    payload = {
        "portfolio": {
            "vol_target": config.portfolio.vol_target,
            "vol_halflife": config.portfolio.vol_halflife,
            "covariance_halflife": config.portfolio.covariance_halflife,
            "min_asset_vol": config.portfolio.min_asset_vol,
            "max_scalar": config.portfolio.max_scalar,
            # v4 (2026-09-09).  `AlphaModel.eligible` excludes any symbol with fewer than this many observed bars -
            # "new listings are excluded", in its own words - so it decides WHICH SYMBOLS the book may hold, and a
            # book holding different symbols is a different book; lowering it would have moved no digest.  Amended
            # 2026-09-09: lowering it ALONE unblocks nothing (#27), because `universe.min_age_days` refuses to RANK
            # a listing for 30 days first - measured, 0 of 799 listings are pool members inside their first 14 days.
            "min_history_bars": config.min_history_bars,
            # v5 (P30, 2026-09-12).  A per-bar gross cap on each non-main book, applied before its
            # fraction.  It is 0.0 - off - in the shipped profile and in every profile that does not
            # name it, so this field's arrival moves the digest without moving a weight; the alias in
            # `construction.CONSTRUCTION_ALIASES` is declared with that proof, same as v3 and v4.  It belongs
            # in the fingerprint rather than only in the research CLI because turning it on WOULD change
            # every weight of a book the loop holds, and D-036's other half was `LiveConfig` not
            # carrying `vol_target`: a knob the record cannot see is a knob that moves silently.
            "sleeve_max_gross": config.portfolio.sleeve_max_gross,
            # The pool entry gate (2026-09-30).  Hashed only when on (`RECORDED_WHEN_ON`): off is the literal
            # previous expression, so its arrival moves no digest and needs no alias; on, it decides which names
            # the book holds, and the digest moves with no alias - a construction change, like v9 and v11.
            **({"pool_entry_gate": True} if config.portfolio.pool_entry_gate else {}),
        },
        "guards": {
            "max_gross": config.guards.max_gross,
            "max_weight": config.guards.max_weight,
            "daily_loss_pause": config.guards.daily_loss_pause,
            "stale_bars_max": config.guards.stale_bars_max,
            # v12 (risk-g11-denominator, 2026-09-28).  What `max_gross` is a multiple of.  Arrived switched to
            # `usdt_equity`, so like v9 and v11 there is no alias: the cap a bar is held to moved.  Absent from
            # `evidence_construction` for the reason `exempt_crossings` is: the backtest holds no collateral,
            # so no report can disagree with it.
            "max_gross_denominator": config.guards.max_gross_denominator,
        },
        "rebalance": {
            "no_trade_band": config.rebalance.no_trade_band,
            "no_trade_rel_band": config.rebalance.no_trade_rel_band,
            "max_participation": config.rebalance.max_participation,
            "max_order_notional": config.rebalance.max_order_notional,
            # v6 (+ rebalance.exempt_reductions), 2026-09-13.  Declared before it is ever written, on
            # the same proof as v3/v4/v5: the shipped profile does not name the key and False is off,
            # so recomputed against it the value is False on both sides and only the shape of what is
            # hashed moved.  It belongs here rather than only in `RebalanceParams` because turning it
            # on changes which orders the cap refuses, i.e. the book the loop holds - and a knob the
            # record cannot see is the other half of D-036.
            "exempt_reductions": config.rebalance.exempt_reductions,
            # v7 (+ rebalance.exempt_crossings, + rebalance.flat_inside_band), 2026-09-14.  Declared
            # before either is ever written, on the same proof as v3-v6: the shipped profile names
            # neither key and False is off for both, so recomputed against it the values are False on
            # both sides of the change and only the shape of what is hashed moved.  Without the alias
            # the next restart would reset M-010's window - and, since 2026-09-14, would also trip
            # `test_the_construction_is_frozen_until_the_holdout_matures` - for a byte-identical book.
            #
            # What False means for each is the literal previous expression, and both are asserted
            # rather than left to this comment.  `exempt_crossings`: the absolute band applies to
            # every planned change, including a close to zero - which is NOT what
            # `beidou_alpha.portfolio.apply_no_trade_band` does, so False is a live/backtest
            # divergence this knob names rather than creates.  `flat_inside_band`: a target may land
            # strictly inside the band and leave a position that can never be closed again.
            "exempt_crossings": config.rebalance.exempt_crossings,
            "flat_inside_band": config.rebalance.flat_inside_band,
            # v9 (+ rebalance.band_entry_multiple), 2026-09-17.  **Declared WITHOUT an alias, which is
            # the difference between this bump and v3-v8.**  Every one of those added a field whose
            # shipped value was off on both sides, so the digest moved while the book did not, and the
            # alias said so.  This commit turns `exempt_crossings` and `flat_inside_band` ON in the
            # same breath, so the book DID change: aliasing the new digest to the old one would be a
            # false statement about evidence, and M-010's window is supposed to reset here.
            "band_entry_multiple": config.rebalance.band_entry_multiple,
        },
        # v6's third field.  How many consecutive cycles a symbol may come back with no closed
        # bars before the loop treats it as delisted and flattens it.  1 is today's behaviour
        # exactly - one bad REST answer flattens the symbol and the next cycle re-opens it - so
        # the alias's proof holds.  Anything above 1 holds the position through the gap instead,
        # which trades two crossings and a reset exit anchor for `dropped_after - 1` bars of an
        # unpriced position: a real change to the book, and therefore a priced one.
        "inputs": {"dropped_after": config.dropped_after},
        "exits": {
            "stop_loss": config.exits.stop_loss,
            "trailing_stop": config.exits.trailing_stop,
            "take_profit": config.exits.take_profit,
            "cooldown_bars": config.exits.cooldown_bars,
            "vol_halflife": config.exits.vol_halflife,
            "unit_mode": config.exits.unit_mode,
            "regime_window": config.exits.regime_window,
            "regime_er_cut": config.exits.regime_er_cut,
            "regime_tp_scale": config.exits.regime_tp_scale,
            "regime_side": config.exits.regime_side,
            # v6's second field, 2026-09-13.  How many consecutive unjudgable bars the overlay holds
            # a position through before it gives the symbol up.  Inert on THIS path today - the live
            # adapter skips a symbol whose close is missing before `exit_step` ever sees it - so the
            # live construction is unchanged and the alias's proof holds.  It is hashed anyway for the
            # reason every other `exits` field is: the day someone wires the live adapter to the same
            # rule, a knob the record cannot see is KILL-Q15's shape, and the record has to have been
            # carrying it from before that day, not from after it.
            "stale_carry_bars": config.exits.stale_carry_bars,
            # v8 (EXP-AE3, 2026-09-17).  How far in PROFIT a position must have been before
            # `trailing_stop` is allowed to fire.  It ships at 0.0 - arm from entry, which is what the
            # overlay has always done - and `_armed` short-circuits on `<= 0` before reading anything,
            # so the value is unchanged on both sides of this addition and only the shape of what is
            # hashed moved; `CONSTRUCTION_ALIASES` carries that proof.  It is hashed for the reason
            # every other `exits` key is: turning it on changes which bar closes a position, and a knob
            # the record cannot see is KILL-Q15's shape.
            "trailing_activate": config.exits.trailing_activate,
            # v10 (EXP-SL1, 2026-09-17).  The ceiling on the price move `stop_loss` may ask for, as a
            # fraction of entry.  Ships at 0.0 - off - and `_stop_threshold` returns `stop_loss`
            # untouched before any arithmetic runs, so the value is unchanged on both sides of this
            # addition and only the shape of what is hashed moved; the alias carries that proof.
            "stop_loss_price_cap": config.exits.stop_loss_price_cap,
        },
        "throttle": {
            "enabled": config.throttle.enabled,
            "start": config.throttle.start,
            "stop": config.throttle.stop,
            "floor": config.throttle.floor,
        },
        "leverage": {
            "mode": config.leverage_mode,
            "margin_cap": config.margin_cap,
            "max_leverage": config.max_leverage,
            "margin_buffer": config.margin_buffer,
            # v11 (`by_vol`, 2026-09-27).  What `by_vol` sets depends on these three, and what it sets decides
            # how much of the pre-check's room a book uses; the mode already was in here for the same
            # reason.  Arrived with the mode switched on, so the digest moves and there is no alias.
            "sigma_ref": config.leverage_sigma_ref,
            "tiers": list(config.leverage_tiers),
            "hysteresis": config.leverage_hysteresis,
            **({"daily_changes": config.leverage_daily_changes} if config.leverage_daily_changes else {}),
        },
        "strategy_weights": dict(sorted(config.strategy_weights.items())),
    }
    limits = config.mainnet_limits
    if limits is not None and limits.planned_gross_usdt is not None:
        batch: dict[str, Any] = {
            "planned_gross_usdt": str(limits.planned_gross_usdt.normalize()),
            "hard_gross_usdt": str(limits.gross_usdt.normalize()),
            "order_usdt": str(limits.order_usdt.normalize()),
            "symbol_usdt": str(limits.symbol_usdt.normalize()),
            "daily_loss_usdt": str(limits.daily_loss_usdt.normalize()),
            "max_leverage": limits.leverage,
        }
        if limits.allocation == "side_minimum":
            batch.update(allocation=limits.allocation, flat_entry_directions="match_targets")
        if limits.continuous_loss_usdt is not None:
            batch["continuous_loss_usdt"] = str(limits.continuous_loss_usdt.normalize())
        if limits.equity_based:
            batch = {
                "basis": "current_usdt_equity",
                "gross_multiple": 2.0,
                "symbol_fraction": 0.15,
                "daily_loss_fraction": 0.10,
                "max_leverage": 15,
                "allocation": "proportional",
            }
        payload["batch_order_budget"] = batch
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    # `payload_version` is deliberately NOT part of what is hashed.  Inside, it would move the digest the
    # moment it was introduced - which is the exact failure it exists to make legible (2026-09-07).
    return {"digest": digest, "payload_version": CONSTRUCTION_PAYLOAD_VERSION, **payload}


def evidence_construction(config: LiveConfig) -> dict[str, Any]:
    """The three blocks a validation report can describe, shaped exactly as a report records them.

    DL-G9's live half.  `construction_fingerprint` above covers more than a backtest can have an
    opinion about - throttle, leverage, `strategy_weights` - so it can never equal anything a report
    writes.  This is the intersection, and it is what makes "the evidence was produced under the
    construction the loop holds" answerable from two recorded strings instead of from a config that
    only exists while the process is alive.

    It duplicates `beidou_live.config.live_overlay_blocks` in shape rather than calling it, because
    that function reads the raw profile mapping and the engine holds a parsed `LiveConfig`; a test
    holds the two together so the duplication cannot drift.
    """
    return {
        "portfolio": {
            "vol_target": config.portfolio.vol_target,
            "vol_halflife": config.portfolio.vol_halflife,
            "covariance_halflife": config.portfolio.covariance_halflife,
            "min_asset_vol": config.portfolio.min_asset_vol,
            "max_scalar": config.portfolio.max_scalar,
            "max_weight": config.guards.max_weight,
            "max_gross": config.guards.max_gross,
            "no_trade_band": config.rebalance.no_trade_band,
            "no_trade_rel_band": config.rebalance.no_trade_rel_band,
            "sleeve_max_gross": config.portfolio.sleeve_max_gross,
            # D2's and D3's backtest-visible halves, so DL-G9's intersection keeps matching
            # `CONSTRUCTION_KEYS`.  `exempt_crossings` stays absent for the reason recorded there: it
            # has no backtest counterpart, so no report can disagree with it.
            "flat_inside_band": config.portfolio.flat_inside_band,
            "band_entry_multiple": config.portfolio.band_entry_multiple,
            **({"pool_entry_gate": True} if config.portfolio.pool_entry_gate else {}),
        },
        "book_guards": {
            "max_weight": config.guards.max_weight,
            "max_gross": config.guards.max_gross,
            "daily_loss_pause": config.guards.daily_loss_pause,
        },
        "exits": dict(vars(config.exits)) if config.exits.enabled else None,
    }


def evidence_construction_of(config: LiveConfig) -> str:
    blocks = evidence_construction(config)
    return evidence_construction_digest(blocks["portfolio"], blocks["book_guards"], blocks["exits"])


def _without_symbols(model: SignalModel, symbols: Sequence[str]) -> SignalModel:
    """Drop quarantined symbols from a model that pins a universe (``AlphaModel.without_symbols``)."""
    drop = getattr(model, "without_symbols", None)
    if not symbols or not callable(drop):
        return model
    reduced: SignalModel = drop(list(symbols))
    return reduced


def _without_books(model: SignalModel, books: Sequence[str]) -> SignalModel:
    """Drop stopped probe books from a model that supports it (``AlphaModel.without_books``)."""
    drop = getattr(model, "without_books", None)
    if not books or not callable(drop):
        return model
    reduced: SignalModel = drop(list(books))
    return reduced


def _summarize(reports: Sequence[ExecutionReport], planned: Sequence[Any]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for report in reports:
        counts[report.status] = counts.get(report.status, 0) + 1
    traded = sum(float(r.ack.executed_qty) * (r.ack.avg_price or r.order.price) for r in reports if r.ack is not None)
    return {"statuses": counts, "traded_notional": traded, "planned": len(planned) + len(reports)}
