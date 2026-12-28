"""``beidou live ...`` and ``beidou report ...`` commands.

报告层（`beidou_live.reports` 与 `beidou_live.report_*`）不在模块顶层 import。只有四个命令用它：
`live status`、`report daily`、`report weekly`、`report beta`，各自在函数里 import。`report weekly` 的 helper
`_source_lines_days_before_head` 也在函数里 import。

原因是 armed 循环。`beidou live run` 从 `beidou_cli` 起，而 `beidou_cli` 一 import 就载入本模块。
报告层若在顶层，它 import 时一抛异常，循环和全部 `beidou` 子命令就一起起不来。
`tests/live/test_the_armed_process_does_not_import_the_report_layer.py` 在干净子进程里钉住这一点。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
import httpx

from beidou_alpha.model import AlphaModel
from beidou_alpha.overlays.exits import ExitParams
from beidou_alpha.panel import interval_seconds
from beidou_alpha.portfolio import PortfolioParams
from beidou_alpha.registry import Registry
from beidou_alpha.validation.ledger import MINED_SEARCH_STRATEGY, parse_ledger, resolve_ledger_path
from beidou_cli import live, report
from beidou_data.alignment import read_spot_verification
from beidou_data.binance_public import DEFAULT_BASE_URL, PublicClient
from beidou_data.store import MetricsStore, interval_ms
from beidou_exchange.binance_usdm.venue import BinanceUsdmVenue
from beidou_exchange.guard import MAINNET_HOSTS, GuardError, MainnetRelease, mainnet_refusal
from beidou_governance.policy import policy_digest
from beidou_governance.promote import pending_registry_change
from beidou_live.alerts import HOURLY_CALLER_WINDOW_SECONDS, WebhookAlerts, redacted
from beidou_live.backup import BACKUP_KEEP, BackupRefused, stage_restore, write_backup
from beidou_live.benchmark import beta_reading
from beidou_live.composition import build_model, load_registry, portfolio_params
from beidou_live.config import (
    account_gate,
    account_kill_switches,
    build_market_data,
    build_model_from_profile,
    build_pool,
    build_store,
    build_venue,
    expects_multi_assets,
    http_trust_env,
    live_config,
    load_profile,
    mainnet_release,
    registry_dataset_problems,
    registry_evidence_problems,
    resolve_universe,
    universe_sink,
)
from beidou_live.construction import runtime_profile_digest, runtime_source_digest, runtime_source_files
from beidou_live.deadman import LOOP_URL_ENV, MAINNET_URL_ENV, loop_url, mainnet_watch_problems
from beidou_live.demo_recovery import DemoReconciliationRequired
from beidou_live.engine import (
    AccountGate,
    BreakerTripped,
    LiveConfig,
    LiveEngine,
    StopRequested,
    construction_fingerprint,
    engage_kill_switches,
    registry_digest,
    release_kill_switches,
)
from beidou_live.execution_fidelity import ReplayInputs
from beidou_live.exposure_limits import exposure_refusal
from beidou_live.factor_loadings import archive_funding, archive_history, factor_reading
from beidou_live.guards import GuardParams
from beidou_live.health import STUCK_IN_ERROR_STREAK, cycle_health, schedule_health, schedule_summary
from beidou_live.inputs import required_history
from beidou_live.lock import APP_SUPPORT, LockBusy, SingleInstanceLock, account_lock_path
from beidou_live.mainnet_approval import ApprovalAlreadyConsumed, MainnetApproval, approval_fingerprint
from beidou_live.mainnet_execution import PLANNED_GROSS_ENV, MainnetExecutionBlocked, MainnetLimits
from beidou_live.mainnet_protection import MainnetProtectedEngine, ProtectionPolicy
from beidou_live.paper import PaperVenue, paper_wallet_check
from beidou_live.ports import Venue
from beidou_live.probe import probes_from_registry
from beidou_live.reconciler import take_snapshot
from beidou_live.resident import ResidentLaunch, ResidentProtectedEngine, resident_budget
from beidou_live.risk_budget import RiskBudgetParams
from beidou_live.scheduler import SystemClock
from beidou_live.staleness import RULES, rules_binding
from beidou_live.state import LiveState, StateStore, StateUnreadable
from beidou_live.verify import (
    cycle_clock,
    fetch_lag_seconds,
    last_cycle,
    last_recorded_governance_digest,
    last_recorded_registry_digest,
    last_scored_cycle,
    replay_cycle_state,
    verify_live_targets,
)
from beidou_shared.config import env_secret


def _paper_state_dir(payload: Mapping[str, Any], state_dir: str) -> Path:
    """`--state-dir` verbatim when given, the profile's sibling `paper` directory when not.

    The second branch is the historical behaviour and `with_name` is what makes the paper directory a
    SIBLING of the live one rather than a child.  Applied to an explicit `--state-dir` it silently
    threw the flag away - `--paper --state-dir .beidou/live-shadow` wrote to `.beidou/paper` - so a
    flag whose entire purpose is isolation delivered none, and two paper canaries would have collided
    on one `state.json` without either of them saying so.
    """
    if state_dir:
        return Path(state_dir)
    return Path((payload.get("paths", {}) or {}).get("state_dir", ".beidou/live")).with_name("paper")


def _account_writer_lock(payload: dict[str, Any], gate: AccountGate | None) -> SingleInstanceLock:
    venue = payload.get("venue", {}) or {}
    identity = gate.host if gate is not None else env_secret(str(venue.get("api_key_env", "BEIDOU_DEMO_API_KEY")))
    return SingleInstanceLock(account_lock_path(identity))


def _state_writer_lock(store: StateStore) -> SingleInstanceLock:
    return SingleInstanceLock(store.directory.resolve() / ".writer.lock")


def clock_skew_seconds(rest_url: str, *, trust_env: bool = True) -> float | None:
    """Venue server time minus this host's clock, in seconds; ``None`` when the venue cannot be reached.

    A drifting host clock does not stop the loop (the REST client measures its own offset for signing, and
    the staleness guard is one-directional), but every timestamp the loop writes - the cycle `bar`, the
    heartbeat `at`, the UTC-day boundary that triggers the pool refresh - comes from this clock.
    """
    try:
        with PublicClient(rest_url, timeout=10.0, max_retries=1, trust_env=trust_env) as public:
            before = time.time()
            server = public.server_time_ms()
            after = time.time()
    except Exception:
        return None
    return (server - (before + after) / 2 * 1000) / 1000.0


def _paper_venue(market_url: str, balance: float, state_path: Path, *, trust_env: bool = True) -> PaperVenue:
    """Paper venue with mainnet trading rules (public exchangeInfo) and persistent simulated positions."""
    with PublicClient(market_url, trust_env=trust_env) as public:
        payload = public.exchange_info()
    return PaperVenue.from_exchange_info(payload, balance=balance, state_path=state_path)


def _logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Verbose too.  One line per request (14 kline pulls a cycle) is noise in an unattended log, and the line
    # spells the full URL - for the alert webhook, the credential (2026-09-30).  Errors still surface.
    logging.getLogger("httpx").setLevel(logging.WARNING)


@live.command("network")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--timeout-seconds", default=10.0, type=click.FloatRange(min=0, max=60, min_open=True))
@click.option("--check", is_flag=True, help="Exit non-zero when the independent direct probe fails.")
def network_cmd(profile: str, timeout_seconds: float, check: bool) -> None:
    """Measure direct DNS/TCP/TLS separately without credentials or order actions."""
    from beidou_live.network_probe import probe_network

    payload = load_profile(profile)
    venue = payload["venue"]
    result = probe_network(str(venue["rest_url"]), timeout_seconds)
    result["configured_http_trust_env"] = http_trust_env(venue.get("trust_env", True))
    click.echo(json.dumps(result, indent=2))
    if check and not result["ok"]:
        raise SystemExit(1)


def trades_the_account(*, dry_run: bool, paper: bool, state_dir: str, registry_override: str | None) -> bool:
    """DL-G5: is this the process trading the account?  Only that one may write the shared records.

    Two of them, found one at a time and the same shape both times.

    `universe.json` lives under the DATA root, which neither `--state-dir` nor `--paper` isolates, and
    every enabled strategy's cited evidence records the universe fingerprint it was produced under.
    Refreshing it therefore invalidates the ARMED loop's evidence, and `registry_dataset_problems`
    then refuses its next start.

    Measured on 2026-09-08: a shadow started at 18:00Z re-ranked the pool, the fingerprint moved
    d47dbc7c -> 788ade10, and an armed restart went from clean to blocked.  The armed loop refreshes
    daily at about 01:00Z on its own, so restartability was going to expire that night anyway - the
    shadow brought it forward by seven hours, which is the whole harm and is also exactly enough to
    matter during an incident.

    The first version of this guard named `--state-dir` and `--registry`, because a canary was what
    had just done it.  A bare `--paper` was not covered and did it again at 18:00Z the same day,
    swapping CYSUSDT -> PUMPUSDT in the shared file; the universe pin proposed the next morning was
    built from that file and named a symbol the armed loop had never held.  The condition was never
    the flag - it is whether this process is the one trading the account.

    A shadow wants the universe the armed loop is holding, not a fresh opinion about it, so this is
    what the check is FOR rather than a limitation of it.  `--symbols` is how a person says otherwise,
    deliberately and in the shell history.

    The SECOND record is `metrics_snapshot`, found 2026-09-09 while about to start the L3 paper soak.
    `MetricsStore.append` is read-modify-write through one `.parquet.tmp` per symbol, so two writers
    do not merely lose rows - they can publish a file one of them was still writing.  And DL-Q6 says
    that store is "the metrics the loop could read", meaning the ARMED loop: a paper process adding
    rows to it makes the parity check (M-011) compare the live decision against data no live decision
    was made on.  A shadow still READS it - coverage gating needs that the moment a metrics-using
    strategy is enabled - it just does not write.
    """
    return not (dry_run or paper or state_dir or registry_override)


def alert_label(profile: Mapping[str, Any]) -> str:
    """「实盘」 on every page from a mainnet profile, nothing on demo's (切换方案 M6; see `WebhookAlerts.label`)."""
    return "实盘" if account_gate(profile) is not None else ""


def writes_the_data_root(profile: Mapping[str, Any], *, trades: bool) -> bool:
    """`trades_the_account` and demo: `universe.json` and the metrics snapshot under `.beidou/data` have one writer.

    The mainnet loop trades its own account and still only reads them (M6).  It re-ranks the pool in memory
    on the same rule over the same public data, so it trades the population demo would; writing would make
    two processes race one read-modify-write file and move the fingerprint demo's evidence was cited under.
    """
    return trades and account_gate(profile) is None


def kill_switch_path(payload: dict[str, Any]) -> Path:
    """The configured kill switch, resolved.

    One helper so this module and ``live_config`` cannot disagree inside one process.  It does NOT
    make the path stable across working directories - `.resolve()` anchors a relative path to
    `os.getcwd()` - which is what `kill_switch_targets` is for.
    """
    guards = payload.get("guards", {}) or {}
    return Path(str(guards.get("kill_switch_path", ".beidou/live/KILL_SWITCH"))).resolve()


def kill_switch_targets(payload: dict[str, Any]) -> tuple[Path, ...]:
    """Every file that means "stop" for this account (L1-07).

    The configured path AND the account-scoped one.  Measured against the running loop on 2026-09-07:
    engaging from a worktree wrote `<worktree>/.beidou/live/KILL_SWITCH` while the loop read
    `<repo>/.beidou/live/KILL_SWITCH`, printed success and stopped nothing.  Both are written and both
    are cleared, so an operator's existing habit keeps working and there is no window in which the
    emergency stop is weaker than it was.
    """
    return (kill_switch_path(payload), *account_kill_switches(payload))


def engage_kill_switch(payload: dict[str, Any], reason: str) -> Path:
    """Engage EVERY path that means stop for this account, and return the configured one.

    `live flatten` engages the switch through here, and flatten is the one command whose entire
    purpose is to stop - so it writing a file two of the three readers cannot see would be the L1-07
    defect at its least funny.
    """
    written = engage_kill_switches(kill_switch_targets(payload), reason)
    return written[0] if written else kill_switch_path(payload)


MAINNET_OPTION_HELP = (
    "one of the three conditions for a mainnet host (docs/MAINNET_READINESS.md §4.2): this run is meant to trade "
    "real money.  The other two are the operator's sign-off in governance/MAINNET_ENABLED naming this profile, and "
    "a profile whose file name and `profile:` key both say mainnet; the guard refuses unless all three hold"
)


def venue_release(profile_path: str, payload: dict[str, Any], *, flag: bool) -> MainnetRelease:
    """The release this command presents, refusing `--mainnet` on a profile whose venue is not mainnet.

    The guard only consults the release for a mainnet host, so `--mainnet` on the demo profile would be
    accepted and mean nothing - and a flag that is typed every day without effect stops being read, which is
    `--armed`'s lesson (§4.3).  Saying so out loud keeps the flag meaning exactly one thing.
    """
    venue = payload.get("venue", {}) or {}
    host = (urlsplit(str(venue.get("rest_url", ""))).hostname or "").lower()
    if flag and host not in MAINNET_HOSTS:
        raise click.ClickException(f"--mainnet was passed but this profile's venue host {host!r} is not mainnet")
    return mainnet_release(payload, profile_path, flag=flag)


def _native_protection_policy(payload: dict[str, Any]) -> ProtectionPolicy | None:
    try:
        return ProtectionPolicy.from_profile(payload)
    except (TypeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


def _execution_engine(
    config: LiveConfig, *, protection: ProtectionPolicy | None, venue: Venue, **kwargs: Any
) -> LiveEngine:
    if protection is None:
        if config.mainnet_limits and config.mainnet_limits.continuous:
            raise GuardError("continuous mainnet execution requires native protection")
        return LiveEngine(config, venue=venue, **kwargs)
    if not isinstance(venue, BinanceUsdmVenue):
        raise GuardError("native protection requires the bound Binance USD-M venue")
    if config.mainnet_limits and config.mainnet_limits.continuous:
        # A real transport must also carry a matching consumed resident approval.
        return ResidentProtectedEngine(config, venue=venue, policy=protection, **kwargs)
    release = venue.rest_client.mainnet_release
    if not config.mainnet_attended and not (release and release.exit_only):
        raise ValueError("protected execution needs an attended launch or an explicit continuous rehearsal budget")
    return MainnetProtectedEngine(config, venue=venue, policy=protection, **kwargs)


def refuse_second_instance(busy: LockBusy) -> tuple[int, str]:
    """Exit code and message for an instance that lost the lock.

    Zero, deliberately: launchd is configured with ``KeepAlive.SuccessfulExit=false``, so a
    non-zero exit here would relaunch the loser every ThrottleInterval and alert every time -
    an alert storm about the guard working correctly (KILL-R20(d)).
    """
    return 0, f"已有另一个北斗实例持有这个账户的锁：{busy}"


@live.command("run")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--dry-run", is_flag=True, help="compute targets and planned orders; never write to the venue")
@click.option(
    "--paper", is_flag=True, help="simulate fills in-process at mainnet marks; no credentials or exchange writes"
)
@click.option("--paper-balance", default=10_000.0, show_default=True)
@click.option("--cycles", default=None, type=int, help="stop after N bar cycles (default: run forever)")
@click.option(
    "--immediate", is_flag=True, help="run one cycle on the last closed bar right away, then follow the schedule"
)
@click.option("--symbols", default="", help="comma-separated universe override")
@click.option("--allow-unvalidated", is_flag=True, help="start even if enabled strategies lack validation evidence")
@click.option(
    "--armed",
    is_flag=True,
    help="required for a non-dry-run, non-paper loop: this sends real orders to the configured account",
)
@click.option("--mainnet", is_flag=True, help=MAINNET_OPTION_HELP)
@click.option("--protected-resident", is_flag=True, help="separately approved protected mainnet loop")
@click.option("--attended-pilot", is_flag=True, help="run one supervised mainnet cycle with the existing alert channel")
@click.option("--approval-preview", is_flag=True, help="print the mainnet approval fingerprint without connecting")
@click.option("--data-root", default=".beidou/data", show_default=True)
@click.option(
    "--registry",
    "registry_override",
    default="",
    help=(
        "DL-G5: read a CANDIDATE registry instead of the profile's, so a canary can soak one.  "
        "Refused without --dry-run or --paper: an armed loop is promoted by writing the registry file "
        "(a transaction that can roll back), never by pointing at a different one."
    ),
)
@click.option(
    "--state-dir",
    default="",
    help=(
        "DL-G5: write this run's state somewhere other than the profile's `paths.state_dir`, so a "
        "canary can soak a candidate registry beside the armed loop without touching its record.  "
        "Refused without --dry-run or --paper: an armed loop with a forked state.json is two books."
    ),
)
@click.option("--verbose", is_flag=True)
@click.option("--stop-on-consumed-approval", is_flag=True, hidden=True)
def live_run(
    registry_override: str,
    state_dir: str,
    profile: str,
    dry_run: bool,
    paper: bool,
    paper_balance: float,
    cycles: int | None,
    immediate: bool,
    symbols: str,
    allow_unvalidated: bool,
    armed: bool,
    mainnet: bool,
    attended_pilot: bool,
    data_root: str,
    verbose: bool,
    protected_resident: bool = False,
    approval_preview: bool = False,
    stop_on_consumed_approval: bool = False,
) -> None:
    """Run the bar-driven live loop against the configured venue (demo unless the guard releases mainnet)."""
    _logging(verbose)
    # DL-L1: sending real orders is opt-in.  Before this, the only thing between a worktree
    # experiment and the live account was remembering to type --dry-run (KILL-R20).
    if not dry_run and not paper and not armed:
        raise click.ClickException(
            "this would send real orders to the configured account; pass --armed to confirm, or --dry-run / --paper"
        )
    # Beside --armed's own refusal, and before anything reads the profile or the data archive.  A
    # safety check that runs after the dataset gate is one that can be bypassed by deleting data, and
    # both of these are about what this process may touch rather than about whether it has evidence.
    #
    # `state.json` carries the day's equity mark, the leaving set, the exit anchors and
    # `stopped_books`; an armed loop reading a different copy is a second book trading the same
    # account, and the account lock would not stop it - that lock is keyed on the API key, not the
    # directory.  And an armed loop is promoted by WRITING the registry as a transaction that can roll
    # back, never by pointing at another file: that would be a running book no file on disk describes.
    if not (dry_run or paper):
        for flag, value in (("--state-dir", state_dir), ("--registry", registry_override)):
            if value:
                raise click.ClickException(f"{flag} requires --dry-run or --paper")
    payload = load_profile(profile)
    if mainnet and paper:
        raise click.ClickException("--mainnet and --paper together mean nothing: paper never reaches a venue")
    gate = account_gate(payload)
    protection = _native_protection_policy(payload)
    if protected_resident != ("resident" in payload):
        raise click.ClickException("resident profile and --protected-resident must be used together")
    if protected_resident and (
        not protection
        or not mainnet
        or not armed
        or gate is None
        or attended_pilot
        or paper
        or dry_run
        or immediate
        or cycles is not None
    ):
        raise click.ClickException("protected resident needs exclusive armed mainnet mode with native protection")
    if protection is not None and not (
        gate is not None and mainnet and armed and (attended_pilot or protected_resident) and not (dry_run or paper)
    ):
        raise click.ClickException("native_protection requires an armed one-cycle mainnet attended pilot")
    budgeted = PLANNED_GROSS_ENV in os.environ
    if budgeted and (gate is None or not (paper or attended_pilot or protected_resident)):
        raise click.ClickException(f"{PLANNED_GROSS_ENV} requires mainnet-profile Paper or --attended-pilot")
    if attended_pilot:
        if gate is None or not (armed and mainnet) or paper or dry_run or cycles != 1:
            raise click.ClickException("--attended-pilot requires an armed mainnet profile and --cycles 1")
        if not (sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()):
            raise click.ClickException("--attended-pilot requires a foreground terminal")
        if not budgeted:
            raise click.ClickException(f"--attended-pilot requires {PLANNED_GROSS_ENV} below the gross limit")
    release = venue_release(profile, payload, flag=mainnet)
    if approval_preview and (gate is None or not mainnet or not armed or paper or dry_run):
        raise click.ClickException("--approval-preview requires the intended armed mainnet arguments")
    if gate is not None and armed and not (dry_run or paper) and (allow_unvalidated or symbols.strip()):
        raise click.ClickException("mainnet armed runs require validated evidence and the configured universe")
    if registry_override:
        payload["registry"] = registry_override
    model, registry = build_model_from_profile(payload)
    problems = registry_evidence_problems(registry, payload)
    # D-041: the dataset manifest, read rather than only written.  Advisory lines are printed and do not
    # stop anything - the daily sync moves klines/funding, and the loop rewrites universe.json itself.
    dataset = registry_dataset_problems(registry, data_root, _interval(payload))
    for message in (*dataset.blocking, *dataset.advisory):
        click.echo(f"dataset: {message}")
    if problems or dataset.blocking:
        for problem in problems:
            click.echo(f"evidence: {problem}")
        if not allow_unvalidated and not dry_run and not paper:
            raise click.ClickException(
                "enabled strategies lack validation evidence, or cite data that has since changed; "
                + (
                    "reissue the mainnet evidence using the approved data and construction"
                    if gate is not None
                    else "run `beidou research validate` or pass --allow-unvalidated"
                )
            )
    account_dir = Path((payload.get("paths") or {}).get("state_dir", ".beidou/live")).resolve()
    if state_dir:
        payload.setdefault("paths", {})["state_dir"] = state_dir
    universe = resolve_universe(
        payload, [s for s in symbols.split(",") if s.strip()] or None, data_root, registry=registry
    )
    config = live_config(payload, universe, registry, dry_run=dry_run)
    paper_dir = state_dir or (".beidou/paper-mainnet" if gate is not None else "")
    if paper:
        proposed = _paper_state_dir(payload, paper_dir).resolve()
        account_dirs = {account_dir, Path(".beidou/live").resolve(), Path(".beidou/live-mainnet").resolve()}
        if any(proposed == path or proposed.is_relative_to(path) for path in account_dirs):
            raise click.ClickException("Paper needs an isolated state directory")
    store = StateStore(_paper_state_dir(payload, paper_dir)) if paper else build_store(payload, dry_run=dry_run)
    if gate is not None and (not dry_run or budgeted):
        try:
            if (
                protected_resident
                and isinstance(payload.get("resident"), dict)
                and payload["resident"].get("risk") == "equity"
            ):
                limits = MainnetLimits.equity_from_env()
            else:
                limits = MainnetLimits.from_env(paper_balance=paper_balance if paper else None)
            if protected_resident:
                limits = resident_budget(payload, config, limits)
            if not paper or budgeted:
                limits.check_pilot_budget(None if limits.equity_based else gate.max_equity_usdt())
            config = replace(config, mainnet_limits=limits, mainnet_attended=attended_pilot)
        except (RuntimeError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        if paper and store.directory.resolve() == config.kill_switch_path.parent:
            raise click.ClickException("mainnet paper needs an isolated state directory")
    if paper:
        # Paper health pages through the check job. Simulation reads its own stop flag.
        config = replace(config, kill_switch_path=(store.directory / "KILL_SWITCH").resolve(), kill_switch_paths=())
    alert_config = {} if paper else (payload.get("alerts", {}) or {})
    alerts = WebhookAlerts(
        str(alert_config.get("webhook_url", "")),
        secondary_url="" if attended_pilot else str(alert_config.get("webhook_url_2", "")),
        dedup_window_seconds=float(alert_config.get("dedup_window_seconds", HOURLY_CALLER_WINDOW_SECONDS)),
        # One dedup window across every process that can alert (DL-L3): the loop, `report daily` and
        # `run_check.sh` share the file, so a standing problem announces itself once an hour rather
        # than once per process per hour.
        state_path=ALERT_DEDUP_STATE,
        label=alert_label(payload),
    )
    trades = trades_the_account(dry_run=dry_run, paper=paper, state_dir=state_dir, registry_override=registry_override)
    writes_data = writes_the_data_root(payload, trades=trades)
    # WP-R1 / M7: only the process trading the account pings, each loop its own check (`deadman` says why)
    deadman_url = loop_url(MAINNET_URL_ENV if account_gate(payload) is not None else LOOP_URL_ENV) if trades else ""
    if attended_pilot:
        if not alerts.urls:
            raise click.ClickException("--attended-pilot requires the existing primary alert channel")
        deadman_url = ""
    elif protected_resident:
        if not alerts.url:
            raise click.ClickException("protected resident requires a primary alert channel")
        problems = mainnet_watch_problems(alerts.urls, deadman_url, personal=True)
        if problems:
            raise click.ClickException("invalid personal monitoring settings: " + "; ".join(problems))
    elif trades and account_gate(payload) is not None:
        # M7, operator's card 2026-10-19「作为硬门」: a mainnet loop does not start unwatched
        problems = mainnet_watch_problems(alerts.urls, deadman_url)
        if problems:
            raise click.ClickException("mainnet refuses to start unwatched: " + "; ".join(problems))
    approval = None
    launch = None
    daily = protected_resident and config.universe_refresh
    pool_path = Path(payload.get("universe", "config/universe.yaml")) if daily else None
    if gate is not None and trades:
        approved_limits = config.mainnet_limits
        assert approved_limits is not None
        if not mainnet:
            raise click.ClickException("a mainnet approval requires --mainnet")
        loaded = [Path(profile), Path(payload["registry"]), Path(payload["costs"])]
        loaded.extend(Path(data_root) / name for name in ("membership.json", "membership.parquet"))
        loaded.extend(runtime_source_files())
        loaded.extend(
            Path(str(entry.evidence["report"]))
            for entry in registry.enabled
            if entry.evidence and entry.evidence.get("report")
        )
        refusal = mainnet_refusal(release) if not approval_preview else None
        if refusal:
            raise click.ClickException(refusal)
        try:
            key = env_secret(str(payload["venue"]["api_key_env"]))
            equity_cap = None if approved_limits.equity_based else gate.max_equity_usdt()
            selection_digest = ""
            if pool_path:
                loaded.append(pool_path)
                selection_digest = hashlib.sha256(pool_path.read_bytes()).hexdigest()
            bound = payload
            if protected_resident:
                bound = {
                    **payload,
                    "_resident_scope": [
                        deadman_url,
                        str(account_dir),
                        str(Path(data_root).resolve()),
                        selection_digest,
                    ],
                }
            fingerprint = approval_fingerprint(
                profile=bound,
                paths=loaded,
                universe=universe,
                api_key=key,
                limits=approved_limits,
                equity_cap=equity_cap,
                mode="protected-resident" if protected_resident else "attended" if attended_pilot else "unattended",
                cycles=cycles,
            )
            if approval_preview:
                click.echo(json.dumps({"approval_fingerprint": fingerprint, "universe": universe}))
                return
            approval = MainnetApproval.read(release.signoff_path, fingerprint)
            if protected_resident:
                launch = ResidentLaunch(
                    approval,
                    APP_SUPPORT / "mainnet-approvals" / approval.id,
                    hashlib.sha256(key.encode()).hexdigest(),
                    equity_cap,
                    selection_digest,
                )
        except (KeyError, OSError, GuardError) as exc:
            raise click.ClickException(str(exc)) from exc
        release = replace(release, write_check=approval.check)
        config = replace(config, universe_pinned=not daily)
    market = build_market_data(payload)
    venue: Venue
    if paper:
        venue = _paper_venue(
            market.base_url,
            paper_balance,
            store.directory / "paper_venue.json",
            trust_env=http_trust_env((payload.get("market_data", {}) or {}).get("trust_env", True)),
        )
    else:
        venue = build_venue(payload, (config.kill_switch_path, *config.kill_switch_paths), mainnet=release)
    pool = None
    if trades and (gate is None or daily):
        pool = build_pool(payload, market)
        if pool_path and (
            not launch or not pool or hashlib.sha256(pool_path.read_bytes()).hexdigest() != launch.selection_digest
        ):
            raise click.ClickException("daily pool missing or changed since approval")
    # DL-L6: `launchctl unload` sends SIGTERM and SIGKILLs after ExitTimeOut (30s in the plist).
    # Without this the loop dies wherever it is, which during a cycle means orders sent and not yet
    # recorded.  Installed here rather than in the engine: signal handlers are process-global.
    stop = StopRequested()

    def _stop(signum: int, _frame: object) -> None:
        stop.request(signal.Signals(signum).name)
        click.echo(f"{signal.Signals(signum).name} received; finishing this cycle then stopping")

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    async def main() -> int:
        try:
            engine = _execution_engine(
                config,
                protection=protection,
                model=model,
                market=market,
                venue=venue,
                clock=SystemClock(),
                store=store,
                alerts=alerts,
                pool=pool,
                universe_sink=universe_sink(data_root) if pool is not None and writes_data else None,
                # DL-Q6: the loop records the metrics it could read, which is what makes research and live one
                # source rather than two (KILL-Q11).
                metrics_store=MetricsStore(data_root, kind="metrics_snapshot"),
                # DL-D5 / RISK-G3: the spot stamp measurement `beidou data spot` last wrote to THIS root, with
                # its verdict re-derived from its own counts.  Read here rather than in the engine because the
                # engine must not learn where data lives - and read from the data root rather than from the
                # profile, so the loop is authorised by the same ingest that produced the bars it trades on.
                # `None` when no measurement was ever taken here, which is the refusal `spot_refusal` prints.
                spot_verification=read_spot_verification(data_root),
                # Read always, write only from demo's account process; see `trades_the_account` and `writes_the_data_root`.
                record_metrics=writes_data,
                journal_demo_orders=(trades or (paper and not dry_run)) and gate is None,
                runtime_build=runtime_source_digest(),
                runtime_profile=runtime_profile_digest(payload, Path.cwd()),
                deadman_url=deadman_url,
                **({"launch": launch} if launch else {}),
            )
            leverage = config.leverage_mode if config.leverage_mode != "fixed" else str(config.leverage)
            click.echo(
                f"universe={engine.universe} interval={config.interval} leverage={leverage} pool_refresh={pool is not None} "
                f"exits={config.exits.enabled} throttle={config.throttle.enabled} dry_run={dry_run} paper={paper} "
                f"kill_switch={','.join(str(p) for p in (config.kill_switch_path, *config.kill_switch_paths))} "
                f"state={store.directory}"
            )
            return await engine.run(cycles, immediate=immediate, stop=stop)
        finally:
            close = getattr(venue, "aclose", None)
            if callable(close):
                await close()
            await market.aclose()

    with ExitStack() as writer_locks:
        try:
            if not dry_run and not paper:
                writer_locks.enter_context(_account_writer_lock(payload, gate))
            writer_locks.enter_context(_state_writer_lock(store))
        except LockBusy as busy:
            if attended_pilot:
                raise click.ClickException("another mainnet writer is running; no pilot cycle was executed") from None
            code, message = refuse_second_instance(busy)
            click.echo(message)
            asyncio.run(alerts.send(f"北斗：{message}", key="second-instance"))
            raise SystemExit(code) from None

        try:
            emergency = store.directory / "emergency-exit"
            if trades and gate is None and emergency.exists():
                raise click.ClickException(f"reconcile the emergency exit evidence in {emergency} before resuming")
            if trades and pending_registry_change(Path(payload["registry"])).exists():
                raise click.ClickException("an interrupted registry change needs reconciliation before trading")
            if approval is not None:
                approval.consume(APP_SUPPORT / "mainnet-approvals")
            done = asyncio.run(main())
        except ApprovalAlreadyConsumed as exc:
            if stop_on_consumed_approval and gate is not None and not attended_pilot:
                click.echo("mainnet stopped: approval already consumed, operator handoff required", err=True)
                return
            raise click.ClickException(str(exc)) from exc
        except GuardError as exc:
            raise click.ClickException(str(exc)) from exc
        except BreakerTripped as tripped:
            if attended_pilot:
                raise click.ClickException(f"pilot stopped before completing its cycle: {tripped}") from None
            click.echo(f"breaker tripped: {tripped}")
            click.echo("exiting 0 so launchd does not relaunch; run `beidou live run` to resume")
            return
    click.echo(f"completed {done} cycle(s) without error")
    if cycles is not None and done < cycles:
        raise click.ClickException(f"{cycles - done} of {cycles} cycle(s) failed; see {store.heartbeat_path}")


@live.command("soak")
@click.option("--state-dir", default=".beidou/paper-l3", show_default=True, help="Which soak to score.")
@click.option("--days", default=7.0, show_default=True, help="Minimum observation span for §5 L3.")
@click.option("--root", default=".", help="Checkout to read the transaction log from.")
@click.option("--check", is_flag=True, help="Exit non-zero when L3 as ruled fails.")
@click.option("--require-execution", is_flag=True, help="Require a frozen build and a natural, reconciled Paper fill.")
def live_soak(state_dir: str, days: float, root: str, check: bool, require_execution: bool = False) -> None:
    """L3's criterion, computed - and computed three ways, because §5 states it two that disagree.

    "7 天无 ERROR 相" counts ERROR cycles; "ERROR 相不产生任何治理决定" is a claim about their
    consequences.  On the armed record the second holds and the first cannot: 0.318 ERROR/day gives a
    10.8% chance of seven consecutive clean days, and the cause is the proxy §5 names itself.  Nothing
    computed either reading until 2026-09-09, so the soak ran for a criterion that lived in prose.

    **Ruled 2026-09-10**: `--check` gates on the no-decision reading AND a bar on the longest ERROR
    streak.  The no-decision sentence is the one with a mechanism behind it - `no_decision_phases` is
    enforced and falsifiable per cycle - while the literal count tallies a phase that means the loop
    declined to act on bad data.  The streak bar closes what neither reading covered: six hours of 503s
    decide nothing either.  It is `STUCK_IN_ERROR_STREAK`, the same 3 this file's `status --check`
    already pages on, so the two cannot disagree about what "stuck" means.

    The literal reading is still computed and printed.  Ruling it out of the gate is not deleting it.
    """
    from beidou_governance.policy import Policy
    from beidou_governance.promote import closed, closed_observation, digest_of, read_log
    from beidou_live.soak import render, score, score_observation

    path = Path(state_dir) / "cycles.jsonl"
    if not path.exists():
        raise click.ClickException(f"no soak record at {path}")
    try:
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise click.ClickException("PAPER_HEALTH_FAIL 无法读取周期账本") from exc
    log = read_log(Path(root).resolve() / "governance" / "transactions.jsonl")
    # R10: the phase list is the policy's, not this call site's.  `score`'s default happens to match it
    # today, which is exactly how a threshold stops having one home - KILL-AR-20 put it in `Policy` and
    # nothing read it from there.
    reading = score(
        rows,
        required_days=days,
        transactions_closed=closed(log) if log else None,
        no_decision_phases=Policy().no_decision_phases,
    )
    observation = Path(state_dir) / "observation.json"
    metadata: dict[str, Any] = {}
    since: datetime | None = None
    if observation.exists():
        click.echo("全历史（保留原始失败记录）")
        click.echo(render(reading))
        try:
            metadata = json.loads(observation.read_text(encoding="utf-8"))
            since = datetime.fromisoformat(metadata["since"])
            checkout = Path(root).resolve()
            registry_path = checkout / metadata["registry_path"]
            transaction_path = checkout / "governance" / "transactions.jsonl"
            round_closed = closed_observation(
                transaction_path.read_text(encoding="utf-8") if transaction_path.exists() else "",
                since=since,
                now=datetime.now(UTC),
                anchor=metadata["transaction_anchor"],
                current_digest=digest_of(registry_path.read_text(encoding="utf-8")),
                registry_path=registry_path,
                root=checkout,
            )
            reading = score_observation(
                rows,
                since=since,
                now=datetime.now(UTC),
                interval_seconds=float(metadata["interval_seconds"]),
                registry=metadata["registry"],
                construction=metadata["construction"],
                required_days=days,
                transactions_closed=round_closed,
                no_decision_phases=Policy().no_decision_phases,
                runtime_build=metadata.get("runtime_build"),
                runtime_profile=metadata.get("runtime_profile"),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise click.ClickException(f"PAPER_HEALTH_FAIL invalid {observation}: {exc}") from exc
        click.echo(f"修复后观察轮 {since.isoformat()}")
    click.echo(render(reading))
    wallet_problem = None
    paper_state = Path(state_dir) / "paper_venue.json"
    if paper_state.exists():
        store = StateStore(state_dir)
        try:
            state = store.load()
            rows = store.read_jsonl(store.attribution_path)
            wallet_problem = paper_wallet_check(
                paper_state, rows, state.last_income_ms, funding_watermark=state.last_funding_ms
            )
        except (OSError, ValueError, KeyError, TypeError, StateUnreadable):
            wallet_problem = "Paper 钱包或归因账本读回不完整"
        click.echo(f"PAPER_ACCOUNT_FAIL {wallet_problem}" if wallet_problem else "Paper 钱包及收入归因对账通过")
    if reading.observation_problems:
        click.echo("PAPER_HEALTH_FAIL " + "，".join(reading.observation_problems))
    if require_execution:
        filled = any(
            since is not None
            and datetime.fromisoformat(str(row["at"])) >= since
            and row.get("rebalance_status") == "completed"
            and "DAILY_BASELINE_UNVERIFIED" not in (row.get("guard_reasons") or [])
            and any(
                order.get("status") in {"FILLED", "PARTIAL"} and float(order.get("executed_qty") or 0) > 0
                for order in row.get("orders", [])
            )
            for row in rows
        )
        if (
            not filled
            or not paper_state.is_file()
            or wallet_problem
            or not (metadata.get("runtime_build") and metadata.get("runtime_profile"))
        ):
            raise click.ClickException("Paper 执行验收待完成：需要构建与配置登记、自然成交和钱包核销")
    if check and (not reading.passes or wallet_problem is not None):
        raise SystemExit(1)


def _tier_status(store: StateStore) -> tuple[list[int], str]:
    """Compare each completed cycle's settings with its own ideals, excluding retired symbols."""
    values: list[int] = []
    note = "合约杠杆分档记录不足，无法比较理想档位"
    streak = 0
    for row in reversed(store.read_jsonl(store.cycles_path)):
        if row.get("phase") not in (None, "OK") or row.get("skip") or row.get("dry_run"):
            continue
        tiers = row.get("leverage_tiers")
        universe, leaving = row.get("universe"), row.get("leaving", [])
        if not isinstance(tiers, dict) or not isinstance(universe, list) or not isinstance(leaving, list):
            break
        names = universe + leaving
        if not names or not all(isinstance(symbol, str) for symbol in names):
            break
        managed = sorted(set(names))
        current, ideal = tiers.get("set"), tiers.get("ideal")
        if not isinstance(current, dict) or any(type(current.get(s)) is not int or current[s] <= 0 for s in managed):
            break
        levels = sorted({current[s] for s in managed})
        if not values:
            values = levels
        # Keep the current settings visible even when a missing sigma prevents comparison.
        if not isinstance(ideal, dict) or any(type(ideal.get(s)) is not int or ideal[s] <= 0 for s in managed):
            break
        if not streak:
            delta = [f"{s} {current[s]}→{ideal[s]}" for s in managed if current[s] != ideal[s]]
            note = f"合约杠杆（本地下发记录 {row.get('at', '')}）偏离理想档位 {len(delta)}/{len(managed)}"
            if delta:
                note += "（下发→理想）" + "、".join(delta)
        if len(levels) != 1 or len({ideal[s] for s in managed}) == 1:
            break
        streak += 1
    if streak >= 24:  # One day of effective hourly decisions. Advisory only, never a check failure.
        note += f"。提示：连续 {streak} 个有效周期同档，但理想档位分散，请核查换档和保证金约束"
    return values, note


async def _demo_account_check(payload: dict[str, Any], state: LiveState, guards: GuardParams) -> list[str]:
    venue = build_venue(payload, kill_switch_targets(payload))
    symbols = sorted(set(state.universe) | set(state.leaving))
    try:
        snapshot, tiers, hedge, mode, orders, algo = await asyncio.gather(
            take_snapshot(venue, symbols),
            venue.configured_leverage(),
            venue.hedge_mode(),
            venue.margin_mode(),
            venue.open_orders(),
            venue.has_open_algo_orders(),
        )
    finally:
        await venue.aclose()
    problems = []
    drifted = [
        symbol
        for symbol in symbols
        if not tiers.get(symbol)
        or tiers[symbol] != state.leverage_set.get(symbol)
        or (symbol in snapshot.positions and snapshot.positions[symbol].leverage != tiers[symbol])
    ]
    click.echo(f"交易所杠杆读回：{len(symbols) - len(drifted)}/{len(symbols)} 与账本相符")
    if drifted or not symbols:
        problems.append("交易所杠杆不一致或未核验：" + "、".join(drifted))
    if hedge or mode["multi_assets"] != expects_multi_assets(payload) or set(symbols) & set(mode["isolated_symbols"]):
        problems.append("交易所持仓或保证金模式与配置不一致")
    if orders or algo or not snapshot.positions_agree() or snapshot.foreign_positions or not snapshot.account.can_trade:
        problems.append("签名核对发现挂单、外部仓位或账户与持仓接口不一致")
    exposure = exposure_refusal(snapshot, guards)
    if exposure:
        problems.append(f"实际敞口检查：{exposure}")
    if snapshot.account.usdt_equity and snapshot.account.usdt_equity > 0:
        click.echo(f"实际总敞口：{snapshot.gross_notional() / snapshot.account.usdt_equity:.4f} 倍 USDT 权益")
    return problems


@live.command("status")
@click.option("--exchange-readback", is_flag=True, help="verify signed Demo positions and leverage")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--paper", is_flag=True, help="inspect the paper-mode state directory instead")
@click.option(
    "--check",
    is_flag=True,
    help="exit non-zero when the heartbeat is stale or the loop is erroring (cron/launchd alerts)",
)
@click.option("--max-age-seconds", default=None, type=float, help="staleness threshold (default: 2 x interval)")
@click.option(
    "--max-skew-seconds",
    default=60.0,
    show_default=True,
    help="tolerated distance between the wake-up and a real bar boundary (a whole-bar offset is fine)",
)
@click.option(
    "--min-success-rate",
    default=0.95,
    show_default=True,
    help="M-001: fail the check when fewer than this share of recent cycles completed",
)
@click.option("--min-success-window", default=24, show_default=True, help="hours of cycles the rate covers")
@click.option("--state-dir", default="", help="Read a particular run's state directory")
def live_status(
    profile: str,
    paper: bool,
    check: bool,
    max_age_seconds: float | None,
    max_skew_seconds: float,
    min_success_rate: float,
    min_success_window: int,
    exchange_readback: bool = False,
    state_dir: str = "",
) -> None:
    """Show heartbeat and state written by the running loop."""
    payload = load_profile(profile)
    # Mirror live_run before computing the fingerprint, including the exact path spelling.
    if state_dir:
        payload.setdefault("paths", {})["state_dir"] = state_dir
    store = _store_for(payload, paper, state_dir)
    heartbeat = store.read_heartbeat()
    state = store.load()
    click.echo(json.dumps({"heartbeat": heartbeat, "state": state.to_dict()}, indent=2, sort_keys=True, default=str))
    # 报告层在这里才 import（为什么不放模块顶层，见模块 docstring）。放在 dump 之后，报告层坏了时
    # `live status | jq` 仍拿得到心跳与状态，命令随后非零退出。`--check` 在这一行就退出，下面的时钟、
    # 两个 digest、心跳与成功率检查一项都没跑。每小时巡检（`deploy/run_check.sh`）于是报 status 失败，
    # `report daily --check` 那一格也失败。循环不 import 报告层，照常交易。
    from beidou_live.reports import latest_risk_adaptation, plain_leverage_lines, risk_adaptation_headline

    # Beside the dump rather than inside it: the dump is what `live status | jq` reads, and the number
    # this line explains - `state.leverage_set`, eighteen identical 5s - is in there.  Unconditional,
    # above the `--check` return, because the reader who needs it is the one running this by hand.
    # Then the same rows in the operator's words: the sixth time the question came back, it came back
    # to a line that answered it in the system's (`plain_leverage_lines`, 2026-09-26).
    adaptation = latest_risk_adaptation(store)
    if not paper and payload.get("profile") == "demo" and (payload.get("portfolio") or {}).get("leverage") == "by_vol":
        values, note = _tier_status(store)
        if values:
            adaptation.update(leverage_values=values, leverage_distinct=len(values))
        click.echo(note)
    click.echo(risk_adaptation_headline(adaptation))
    plain = plain_leverage_lines(adaptation)
    click.echo("\n".join([plain[0], *(f"  {line}" for line in plain[1:])]))
    exchange_problems: list[str] = []
    if exchange_readback:
        if paper or state_dir or payload.get("profile") != "demo" or account_gate(payload) is not None:
            raise click.ClickException("--exchange-readback requires the Demo trading profile")
        _, registry = build_model_from_profile(payload)
        config = live_config(payload, state.universe, registry, dry_run=False)
        try:
            exchange_problems = asyncio.run(_demo_account_check(payload, state, config.guards))
        except Exception as exc:
            exchange_problems = [f"交易所读回未验证（{type(exc).__name__}）"]
        recorded_construction = (heartbeat or {}).get("construction")
        if isinstance(recorded_construction, dict):
            recorded_construction = recorded_construction.get("digest")
        if (
            not recorded_construction
            or construction_fingerprint(config)["digest"][:12] != str(recorded_construction)[:12]
        ):
            exchange_problems.append("运行构造与磁盘配置未对齐")
        if (heartbeat or {}).get("runtime_build") != runtime_source_digest():
            exchange_problems.append("进程代码版本与磁盘不一致或缺少版本证据")
        recent_cycle = last_scored_cycle(store) or {}
        tier_report = recent_cycle.get("leverage_tiers") or {}
        if tier_report.get("refused"):
            exchange_problems.append("最新周期含被拒的杠杆设置")
        if "个有效周期同档" in note:
            exchange_problems.append(note)
        for problem in exchange_problems:
            click.echo(problem)
    if not check:
        return
    interval = str((payload.get("market_data", {}) or {}).get("interval", "1h"))
    threshold = max_age_seconds if max_age_seconds is not None else 2.0 * interval_seconds(interval)
    problems: list[str] = list(exchange_problems)
    if state.demo_order_intents:
        problems.append(f"Demo 有 {len(state.demo_order_intents)} 笔待核对订单，暂停增加敞口")
    skew = clock_skew_seconds(
        str((payload.get("market_data", {}) or {}).get("rest_url", DEFAULT_BASE_URL)),
        trust_env=http_trust_env((payload.get("market_data", {}) or {}).get("trust_env", True)),
    )
    if skew is None:
        click.echo("时钟：取不到交易所时间（本项跳过）")
    else:
        span = float(interval_seconds(interval))
        alignment = ((skew + span / 2) % span) - span / 2
        click.echo(f"时钟：交易所与本机相差 {skew:+.1f}s（距 K 线边界 {alignment:+.1f}s）")
        # D-025: the host clock is the reference, so a whole-bar offset is accepted; the remainder is what
        # decides whether the loop wakes on a bar the venue has already closed.
        if abs(alignment) > max_skew_seconds:
            problems.append(
                f"唤醒时点距 K 线边界 {alignment:+.1f}s（> {max_skew_seconds:.0f}s）："
                "循环可能在交易所尚未收线的 K 线上动作"
            )
    # DL-Q0 / KILL-Q15: the loop loads the registry once at startup and never reloads it, so an edit
    # to the file changes what it SAYS without changing what the loop TRADES.  Comparing the digest the
    # last cycle recorded against the file's own digest is the only thing that can see that gap - the
    # construction fingerprint covers the portfolio layer, the evidence gate runs before the edit, and
    # `live verify` rebuilds its model from the same file it would be checking.
    recorded = last_recorded_registry_digest(store, state.restarted_at)
    if recorded is None:
        click.echo("registry：还没有任何周期记录过 digest")
    else:
        on_disk = registry_digest(build_model(load_registry(payload["registry"]), payload))
        if recorded == on_disk:
            click.echo(f"registry：与正在运行的循环一致（{recorded}）")
        else:
            problems.append(
                f"磁盘上的 registry（{on_disk}）不是循环正在跑的那份（{recorded}）；"
                "下次重启会静默改变交易内容 —— 要么有意识地重启，要么把文件改回去"
            )
    # R9 / RISK-G8, same shape one layer up: the loop imports `policy.py` once, so a rule edit changes
    # the repository and not the process.  The digest was already in every cycle row; this is the
    # comparison that turns it into an instrument.
    recorded_policy = last_recorded_governance_digest(store, state.restarted_at)
    if recorded_policy is None:
        click.echo("治理规则：还没有任何周期记录过 digest")
    elif recorded_policy == policy_digest():
        click.echo(f"治理规则：与正在运行的循环一致（{recorded_policy}）")
    else:
        problems.append(
            f"磁盘上的治理规则（{policy_digest()}）不是循环正在跑的那份（{recorded_policy}）；"
            "阈值改了但进程还按旧的判 —— 要么重启，要么把 policy.py 改回去"
        )
    if heartbeat is None:
        problems.append("没有心跳")
    else:
        if heartbeat.get("runtime_profile") and heartbeat["runtime_profile"] != runtime_profile_digest(
            payload, Path.cwd()
        ):
            problems.append("运行参数及输入文件与磁盘不一致")
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(str(heartbeat.get("at")))).total_seconds()
        except ValueError:
            age = float("inf")
        if age > threshold:
            problems.append(f"心跳已过期 {age:.0f}s（> {threshold:.0f}s）")
        if heartbeat.get("phase") == "ERROR" and (int(heartbeat.get("consecutive_errors", 0)) >= STUCK_IN_ERROR_STREAK):
            problems.append(f"循环处于报错状态：{heartbeat.get('error')}")
        if heartbeat.get("rebalance_status") in {"risk_limit", "rejected"}:
            problems.append(f"最新周期交易未完成：{heartbeat.get('actual_exposure_limit') or '全部委托被拒'}")
    # M-001: what share of the loop's own cycles completed, from the append-only log rather than the heartbeat
    health = cycle_health(
        store.read_jsonl(store.cycles_path),
        now=datetime.now(UTC),
        window_hours=float(min_success_window),
        restarted_at=state.restarted_at,
    )
    if health.success_rate is None:
        click.echo(f"周期：最近 {health.window_hours:.0f} 小时内没有任何周期")
    else:
        click.echo(
            f"周期：最近 {health.window_hours:.0f} 小时共 {health.attempts} 次，完成 "
            f"{health.success_rate:.1%}（失败 {health.failures} 次）；连续无故障无重启 {health.clean_days} 天；"
            f"{health.restarts_note()}"
        )
        if health.success_rate < min_success_rate:
            problems.append(
                f"周期成功率 {health.success_rate:.1%} < {min_success_rate:.0%}"
                f"（{health.attempts} 次中失败 {health.failures} 次，最近一次在 {health.last_failure}）"
            )
    recent = last_scored_cycle(store) or {}
    coverage = schedule_health(
        store.read_jsonl(store.cycles_path),
        now=datetime.now(UTC),
        interval_ms=interval_seconds(interval) * 1000,
        window_hours=float(min_success_window),
        window_seconds=float(recent.get("window_seconds") or 0.0),
        started_at=state.started_at,
    )
    coverage_line = schedule_summary(coverage, interval_seconds(interval))
    click.echo(coverage_line)
    if any(coverage[k] for k in ("missing", "missed", "conflicting_orders", "bar_mismatches")):
        problems.append("计划周期完整性异常；" + coverage_line)
    if coverage["last_success_at"] is None:
        problems.append("没有成功完成的交易周期")
    else:
        success_age = (datetime.now(UTC) - datetime.fromisoformat(coverage["last_success_at"])).total_seconds()
        if success_age > threshold or success_age < -60:
            problems.append(f"最后成功周期不新鲜，距当前 {success_age:.0f}s")
    # "Why did that symbol flatten?" is asked at this prompt, and the answer was spread over five
    # settings in three packages with two of them binding on only one side of the system.  Printed as
    # the live half plus the count of what research does differently, so the divergence is visible to
    # the operator who would have to price closing it (see `beidou_live/staleness.py`).
    live_rules = rules_binding("live")
    research_only = [rule for rule in RULES if rule.binds == "research"]
    click.echo(
        f"不可交易判定：实盘 {len(live_rules)} 条（"
        + "、".join(rule.label for rule in live_rules)
        + "）"
        + (f"；研究侧另有 {len(research_only)} 条实盘不绑（{research_only[0].label}）" if research_only else "")
    )
    if problems:
        raise click.ClickException("; ".join(problems))


def _store_for(payload: dict[str, Any], paper: bool, state_dir: str = "") -> StateStore:
    if state_dir:
        return StateStore(state_dir)
    if paper:
        configured = Path((payload.get("paths", {}) or {}).get("state_dir", ".beidou/live"))
        l3 = configured.with_name("paper-l3")
        return StateStore(l3 if (l3 / "heartbeat.json").is_file() else configured.with_name("paper"))
    return build_store(payload, dry_run=False)  # status/report read what the LIVE loop wrote


@live.command("verify")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--paper", is_flag=True, help="verify the paper-mode state directory instead")
@click.option("--tolerance", default=1e-9, show_default=True, help="max |difference| per contribution")
@click.option("--check", is_flag=True, help="exit non-zero when the last cycle's contributions do not reproduce")
@click.option("--data-root", default=".beidou/data", show_default=True)
@click.option("--state-dir", default="", help="Read a particular run's state directory")
def live_verify(profile: str, paper: bool, tolerance: float, check: bool, data_root: str, state_dir: str = "") -> None:
    """M-011: recompute the last cycle's model output from public data + state.json and diff it (KILL-027 monitor).

    Reads only.  Contributions must reproduce to the tolerance; a target difference is informational
    because state.json holds the post-throttle / post-exit / post-guard targets.
    """
    _logging(False)
    payload = load_profile(profile)
    model, registry = build_model_from_profile(payload)
    store = _store_for(payload, paper, state_dir)
    state = store.load()
    bar_ms = state.last_bar_ms
    if bar_ms is None:
        raise click.ClickException("state.json 里还没有任何已完成的周期")
    scored_cycle = last_scored_cycle(store, bar_ms=bar_ms)
    if scored_cycle is None:
        raise click.ClickException("复算无法验证：找不到与 state.json 对应的成功周期")
    state, replay = replay_cycle_state(state, scored_cycle)
    if replay["stopped_books"]:
        model = model.without_books(list(replay["stopped_books"]))
    if scored_cycle.get("verification_inputs") is not None and scored_cycle.get("registry") != registry_digest(model):
        raise click.ClickException("复算无法验证：当前策略摘要与成功周期记录不一致")
    universe = list(dict.fromkeys([*state.universe, *state.leaving])) or resolve_universe(payload, None, data_root)
    config = live_config(payload, universe, registry, dry_run=True)
    recorded_as_of = scored_cycle.get("as_of_ms")
    recorded_as_of_ms = int(recorded_as_of) if isinstance(recorded_as_of, int | float) else None
    source_bar_ms = bar_ms if recorded_as_of_ms is None else recorded_as_of_ms
    market = build_market_data(payload, replay_close_ms=source_bar_ms + config.interval_ms)

    async def main() -> dict[str, Any]:
        try:
            return await verify_live_targets(
                model,
                market,
                universe,
                config.interval,
                required_history(model, config.history_bars),
                state,
                tolerance,
                recorded_as_of_ms=recorded_as_of_ms,
                # How long after the bar closed the cycle being checked actually read it.  Six
                # KILL-027 failures in 48h all came from cycles that fetched inside the venue's
                # settle window; without this the alert could only say "it no longer reproduces".
                fetch_lag=fetch_lag_seconds(scored_cycle),
                # P1-01: rank against the names the cycle itself declared (state.universe), not
                # against `universe`, which adds the `leaving` symbols this reproduction fetches.
                reference_symbols=list(state.universe) or universe,
                previous_contributions=replay["previous"],
                recorded_model_targets=(scored_cycle.get("verification_inputs") or {}).get("model_targets"),
            )
        finally:
            await market.aclose()

    try:
        result = asyncio.run(main())
    except (httpx.TransportError, TimeoutError) as exc:
        from beidou_live.network_probe import verification_probe

        click.echo(
            verification_probe(str((payload.get("market_data") or {}).get("rest_url", DEFAULT_BASE_URL))), err=True
        )
        raise click.ClickException(f"复算行情读取失败（{type(exc).__name__}）") from exc
    except httpx.HTTPStatusError as exc:
        raise click.ClickException(f"复算行情读取失败（HTTP {exc.response.status_code}）") from exc
    result["last_cycle_clock"] = cycle_clock(last_cycle(store))
    click.echo(json.dumps(result, indent=2, sort_keys=True, default=str))
    if check and not result.get("ok"):
        # Keep the evidence before raising.  Six of these fired between 2026-09-10 and 2026-09-12 and
        # every one of them was unrecoverable an hour later: the check job pages with the last three
        # lines of this JSON, stdout rolls, and the state the diff describes is overwritten by the next
        # cycle.  Append-only, beside the other cross-process state; a failure that leaves no trace is
        # indistinguishable from one that never happened.
        try:
            APP_SUPPORT.mkdir(parents=True, exist_ok=True)
            with (APP_SUPPORT / "verify-failures.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"at": datetime.now(UTC).isoformat(), **result}, default=str) + "\n")
        except OSError as error:  # never let the record-keeping swallow the failure it is recording
            click.echo(f"（写不下 verify-failures.jsonl：{error}）", err=True)
        raise click.ClickException(str(result.get("note")))


@live.command("flatten")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--yes", is_flag=True, help="confirm closing every position with reduce-only market orders")
@click.option("--reconcile-only", is_flag=True, help="check one pending mainnet order without submitting an order")
@click.option(
    "--rejected-stop-symbol", default="", help="reduce a single reconciled exposure after a confirmed stop rejection"
)
@click.option("--mainnet", is_flag=True, help=MAINNET_OPTION_HELP)
@click.option("--data-root", default=".beidou/data", show_default=True)
def live_flatten(
    profile: str, yes: bool, reconcile_only: bool, mainnet: bool, data_root: str, rejected_stop_symbol: str = ""
) -> None:
    """Close positions with reduce-only orders, or reconcile a pending mainnet order."""
    if reconcile_only and (not mainnet or yes):
        raise click.ClickException("--reconcile-only requires --mainnet and cannot be combined with --yes")
    if not yes and not reconcile_only:
        raise click.ClickException("pass --yes to confirm flattening every position")
    _logging(False)
    payload = load_profile(profile)
    gate = account_gate(payload)
    protection = _native_protection_policy(payload)
    if protection is not None and (gate is None or not mainnet):
        raise click.ClickException("native protection exit requires the explicit mainnet profile")
    if rejected_stop_symbol and (protection is None or reconcile_only or not yes):
        raise click.ClickException("--rejected-stop-symbol requires --yes and a native protection mainnet profile")
    release = replace(venue_release(profile, payload, flag=mainnet), exit_only=True)
    registry = Registry(1, "mean", 0.0, ())
    model = AlphaModel((), PortfolioParams(), "1h")
    config = live_config(
        {k: v for k, v in payload.items() if k in ("profile", "venue", "guards", "paths")}, [], registry, dry_run=False
    )

    if not reconcile_only:
        engaged = engage_kill_switch(payload, f"engaged by `beidou live flatten` {datetime.now(UTC).isoformat()}")
        click.echo(f"kill switch engaged: {engaged}")
    venue = build_venue(payload, (config.kill_switch_path, *config.kill_switch_paths), mainnet=release)

    async def main() -> None:
        try:
            store = build_store(payload, dry_run=False)
            with _account_writer_lock(payload, gate), _state_writer_lock(store):
                try:
                    state = store.load(for_trading=gate is None)
                except StateUnreadable as exc:
                    if gate is not None:
                        raise click.ClickException(
                            "mainnet state is unreadable; verify pending orders with the operator"
                        ) from exc
                    store = StateStore(store.directory / "emergency-exit")
                    click.echo(f"正式状态不可用，减仓证据单独写到 {store.directory}：{exc}", err=True)
                    state = store.load()
                execution_config = config
                if (
                    reconcile_only
                    and state.mainnet_order_intent.get("reduce_only") is False
                    and not state.mainnet_order_intent.get("approved_order_usdt")
                ):
                    execution_config = replace(config, mainnet_limits=MainnetLimits.from_env())
                alert_config = (payload.get("alerts", {}) or {}) if gate is not None and not reconcile_only else {}
                alerts = WebhookAlerts(
                    str(alert_config.get("webhook_url", "")),
                    secondary_url=str(alert_config.get("webhook_url_2", "")),
                    label=alert_label(payload),
                )
                engine = _execution_engine(
                    execution_config,
                    protection=protection,
                    model=model,
                    market=build_market_data(payload),
                    venue=venue,
                    clock=SystemClock(),
                    store=store,
                    alerts=alerts,
                    state=state,
                )
                if reconcile_only:
                    recovered = await engine.reconcile_mainnet_order()
                    click.echo(json.dumps({"reconciled": recovered, "pending_order": False}))
                elif rejected_stop_symbol:
                    if not isinstance(engine, MainnetProtectedEngine):
                        raise MainnetExecutionBlocked("single-symbol protection recovery has no bound engine")
                    item = await engine.reduce_after_confirmed_stop_rejection(rejected_stop_symbol)
                    click.echo(json.dumps(item.to_dict(), default=str))
                else:
                    for item in await engine.flatten():
                        click.echo(json.dumps(item.to_dict(), default=str))
        finally:
            await venue.aclose()

    try:
        asyncio.run(main())
    except LockBusy as exc:
        writer = "mainnet writer" if gate is not None else "Demo writer"
        raise click.ClickException(f"another {writer} is running; complete the stopped-loop handoff") from exc
    except (MainnetExecutionBlocked, DemoReconciliationRequired, GuardError, StateUnreadable, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


# DL-L3: shared by every process that can alert, beside the lock and the kill switch.
ALERT_DEDUP_STATE = APP_SUPPORT / "alert-dedup.json"
# `report daily --check` in ALERT with its page out - sent now, or inside the window.  The hourly check
# (`deploy/run_check.sh`) then logs the FAIL and does not page the same content a second time (operator
# ruling 2026-10-02, the 09-30 system audit's D2 option a).  1 still means "in ALERT, page not out", and a
# crash exits 1 too, so both keep paging from there.
REPORT_PAGED = 3


def alert_transport() -> httpx.AsyncBaseTransport | None:
    """Seam for the drill's tests; None means a real network client."""
    return None


@live.command("alert-test")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--repeat", default=1, show_default=True, help="trigger N times; AC-L3 wants 10 -> 1 message")
def live_alert_test(profile: str, repeat: int) -> None:
    """Send one drill alert and say honestly whether it landed (AC-L3).

    Before this the only path to the alert channel was a real failure, so the one signal the breaker's
    clean exit depends on could not be exercised without first breaking something - which is why it
    never had been.  With a single channel (operator ruling 2026-09-07) this is the whole verification
    instrument, so it exits non-zero whenever nothing was delivered, including the case the hardened
    `accepted()` exists for: HTTP 200 and the message quietly gone.

    Deliberately NOT joined to the shared dedup file the loop and the check job use: a drill run twice
    in an hour must send twice, or the instrument would report a failure the second time and teach the
    operator to distrust it.  `--repeat` still demonstrates the window, in this process.
    """
    payload = load_profile(profile)
    config = payload.get("alerts", {}) or {}
    alerts = WebhookAlerts(
        str(config.get("webhook_url", "")),
        secondary_url=str(config.get("webhook_url_2", "")),
        dedup_window_seconds=float(config.get("dedup_window_seconds", HOURLY_CALLER_WINDOW_SECONDS)),
        transport=alert_transport(),
        label=alert_label(payload),
    )
    if not alerts.enabled:
        click.echo("没有配置告警通道：请在 profile 里设置 alerts.webhook_url")
        raise SystemExit(1)
    for url in alerts.urls:
        click.echo(f"通道：{redacted(url)}")
    stamp = datetime.now(UTC).isoformat()
    text = f"北斗告警演练 {stamp}：这是一条告警通道测试消息，无需处理"
    delivered = suppressed = 0
    for _ in range(max(1, repeat)):
        if asyncio.run(alerts.send(text, key="alert-drill")):
            delivered += 1
        else:
            suppressed += 1
    if delivered:
        click.echo(f"已送达 {delivered} 条；{suppressed} 条因去重窗口被抑制")
        return
    click.echo("未送达：没有任何通道接收这次演练 —— 熔断时将无法对外报出停机")
    raise SystemExit(1)


@live.command("kill-switch")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--engage/--release", default=True, help="engage (default) or release the durable kill switch")
def live_kill_switch(profile: str, engage: bool) -> None:
    """Engage/release the kill-switch file: while engaged, only risk-reducing orders are sent."""
    payload = load_profile(profile)
    targets = kill_switch_targets(payload)
    # L1-07 once more.  `account_kill_switches` returns an empty tuple in two different situations - a
    # paper run with no account to scope to, and an operator whose shell lacks the export - and this
    # command must not treat the second like the first.  Measured 2026-09-13T20:44Z on the running demo
    # loop: a `--release` without the credential printed one success line, exited 0, and left the
    # account-scoped file engaged, so the book stayed stopped while the operator had been told it was
    # released.  Release therefore refuses before touching anything; engage still writes what it can,
    # because a kill switch fails toward stopping, and only then says the stop is weaker than it looks.
    name = str((payload.get("venue", {}) or {}).get("api_key_env", ""))
    # a mainnet switch is addressed by host (`venue_kill_switch_path`), so no credential is missing there
    blind = bool(name) and not os.environ.get(name) and account_gate(payload) is None
    if blind and not engage:
        raise click.ClickException(
            f"{name} 不在环境里：账户级 kill switch 的路径由 API key 派生，这次只会清掉配置路径，"
            "循环仍然被挡住。先载入凭据再跑 --release。"
        )
    if engage:
        for written in engage_kill_switches(targets, f"engaged {datetime.now(UTC).isoformat()}\n"):
            click.echo(f"kill switch engaged: {written}")
        if blind:
            raise click.ClickException(f"{name} 不在环境里：只写了配置路径，账户级开关没有落下——这个停止比看上去弱。")
    else:
        if account_gate(payload) is not None:
            state_path = Path(payload.get("paths", {}).get("state_dir", ".beidou/live")) / "state.json"
            if state_path.exists():
                try:
                    current = StateStore(state_path.parent).load()
                except StateUnreadable as exc:
                    raise click.ClickException(str(exc)) from exc
                if current.mainnet_pilot_stop:
                    raise click.ClickException("stopped mainnet pilot requires review and approval of a new trial")
                if current.mainnet_order_intent:
                    raise click.ClickException(
                        "mainnet order reconciliation must finish before releasing the kill switch"
                    )
        removed = release_kill_switches(targets)
        for cleared in removed:
            click.echo(f"kill switch released: {cleared}")
        if not removed:
            click.echo(f"kill switch was not engaged (checked {len(targets)} path(s))")


@live.command("backup")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--keep", default=BACKUP_KEEP, show_default=True, type=click.IntRange(min=1), help="copies kept")
@click.option("--to", "destination", default=None, help="directory for the copies [default: <app support>/backup]")
def live_backup(profile: str, keep: int, destination: str | None) -> None:
    """Copy the live record, newest --keep kept (`beidou_live/backup.py`); `deploy/run_data.sh` runs it nightly.

    A failure pages: a backup nobody sees fail is the one that is missing on the day it is needed.
    """
    from beidou_live import lock

    payload = load_profile(profile)
    source = Path((payload.get("paths", {}) or {}).get("state_dir", ".beidou/live"))
    try:
        written = write_backup(source, Path(destination) if destination else lock.APP_SUPPORT / "backup", keep)
    except (BackupRefused, OSError, tarfile.TarError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
        config = payload.get("alerts", {}) or {}
        channel = WebhookAlerts(
            str(config.get("webhook_url", "")),
            secondary_url=str(config.get("webhook_url_2", "")),
            state_path=lock.APP_SUPPORT / "alert-dedup.json",
            label=alert_label(payload),
        )
        if channel.enabled and not asyncio.run(channel.send(f"北斗夜间备份失败：{reason}", key="live-backup")):
            click.echo("提示：上面这条备份失败没有送达任何通道", err=True)
        raise click.ClickException(f"backup failed: {reason}") from exc
    click.echo(f"ok   backup: {written} ({written.stat().st_size / 1e6:.1f} MB)")


@live.command("restore-check")
@click.argument("archive", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--to", "parent", required=True, type=click.Path(exists=True, file_okay=False, path_type=Path))
def live_restore_check(archive: Path, parent: Path) -> None:
    """Validate ARCHIVE and stage a private copy for exchange reconciliation."""
    try:
        stage = stage_restore(archive, parent)
    except (BackupRefused, OSError) as exc:
        raise click.ClickException(f"restore check failed: {exc}") from exc
    click.echo(json.dumps(asdict(stage) | {"exchange_reconciliation_required": True}, default=str))


def _interval(profile: dict[str, Any]) -> str:
    return str((profile.get("market_data", {}) or {}).get("interval", "1h"))


def _evidence_reports(registry: Registry) -> dict[str, Any]:
    """The reports the enabled strategies cite.  `report daily` and `report weekly` had byte-identical
    copies of this loop; one copy is what let the dataset check be added to both at once."""
    evidence: dict[str, Any] = {}
    for entry in registry.enabled:
        report_path = Path(str((entry.evidence or {}).get("report", "")))
        if report_path.exists():
            evidence[entry.id] = json.loads(report_path.read_text(encoding="utf-8"))
    return evidence


def _report_budget(profile: Mapping[str, Any], store: StateStore, paper: bool) -> RiskBudgetParams:
    """Use the reconciled initial principal for both equity-resident reports, never today's balance."""
    budget = RiskBudgetParams.from_mapping(profile.get("risk_budget", {}) or {})
    if paper or profile.get("resident") != {"risk": "equity", "selection": "daily"}:
        return budget
    state = store.load()
    if state.venue_host != "fapi.binance.com" or not state.continuous_budget_digest:
        return replace(budget, usdt_baseline=None)
    try:
        baseline = float(state.mainnet_pilot_principal or "")
    except (TypeError, ValueError):
        baseline = 0.0
    return replace(budget, usdt_baseline=baseline if math.isfinite(baseline) and baseline > 0 else None)


@report.command("daily")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--paper", is_flag=True, help="report on the paper-mode state directory")
@click.option(
    "--date",
    "day",
    default=None,
    help="YYYY-MM-DD (default: the UTC day of the newest cycle row, i.e. yesterday until today's first bar "
    "closes; today UTC when nothing is recorded)",
)
@click.option(
    "--out", default=None, help="directory for the markdown/json report (default: profile paths.reports_dir/daily)"
)
@click.option("--check", is_flag=True, help="exit non-zero when the report is in ALERT (for the hourly monitor)")
@click.option("--data-root", default=".beidou/data", show_default=True)
@click.option("--state-dir", default="", help="Read a particular run's state directory")
def report_daily(
    profile: str, paper: bool, day: str | None, out: str | None, check: bool, data_root: str, state_dir: str = ""
) -> None:
    """Render the daily attribution report (with drift vs validation expectations) from the live state files."""
    from beidou_live.report_common import newest_day
    from beidou_live.report_risk import RISK_BUDGET_ALERT_PREFIX
    from beidou_live.reports import daily_alerts, daily_markdown, daily_payload, expectations_from_evidence

    payload = load_profile(profile)
    store = _store_for(payload, paper, state_dir)
    # Not the host clock's today: the hourly check's 00:10Z run is the one that closes yesterday (`newest_day`).
    latest_day = newest_day(store)
    chosen = day or latest_day or datetime.now(UTC).strftime("%Y-%m-%d")
    registry = load_registry(payload.get("registry", "config/alpha_registry.yaml"))
    data = daily_payload(
        store,
        chosen,
        expectations_from_evidence(_evidence_reports(registry)),
        probes_from_registry(registry),
        _report_budget(payload, store, paper),
        usdt_only=not expects_multi_assets(payload),
        dataset=asdict(registry_dataset_problems(registry, data_root, _interval(payload))),
        vol_target=portfolio_params(payload).vol_target,
        # The policy, not `PortfolioParams` - `margin_cap` is a live-config field (D-016) and does not
        # exist on the research dataclass.  Absent from a profile, M-007 falls back to the plan's 50%.
        margin_cap=float((payload.get("portfolio", {}) or {}).get("margin_cap", 0.0)) or None,
        data_root=data_root,
        exits=ExitParams.from_mapping(payload.get("exits", {}) or {}),
        fidelity=ReplayInputs.from_profile(payload, registry, data_root),
        ledger=_uncommitted_verdicts(),
    )
    markdown = daily_markdown(data)
    reports = Path((payload.get("paths", {}) or {}).get("reports_dir", "reports"))
    local_report = paper or bool(state_dir)
    directory = Path(out) if out else (store.directory / "reports" if local_report else reports) / "daily"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{chosen}.md").write_text(markdown, encoding="utf-8")
    (directory / f"{chosen}.json").write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    click.echo(markdown)
    click.echo(f"已写入 {directory / f'{chosen}.md'}")
    alerts, notices = daily_alerts(data)
    for notice in notices:
        click.echo(f"提示 {chosen}：{notice}")
    risk = next((finding for finding in alerts if finding.startswith(RISK_BUDGET_ALERT_PREFIX)), None)
    remaining, enabled = (
        (alerts, False)
        if local_report
        else asyncio.run(
            _page_daily_findings(
                payload, chosen, alerts, data["risk_budget"], risk=risk, persist_risk=chosen == latest_day
            )
        )
    )
    if alerts:
        click.echo(f"北斗日报 {chosen}：" + " | ".join(remaining or alerts), err=True)
        if enabled and remaining:
            click.echo(f"提示 {chosen}：上面这条告警没有送达任何通道", err=True)
    if check and alerts:
        raise SystemExit(1 if remaining else REPORT_PAGED)


async def _page_daily_findings(
    payload: dict[str, Any],
    day: str,
    alerts: list[str],
    budget: dict[str, Any],
    *,
    risk: str | None,
    persist_risk: bool,
) -> tuple[list[str], bool]:
    config = payload.get("alerts") or {}
    primary, secondary = str(config.get("webhook_url", "")).strip(), str(config.get("webhook_url_2", "")).strip()
    if not primary and not secondary:
        return alerts, False
    label = alert_label(payload)
    other = list(alerts)
    failed: list[str] = []
    if persist_risk:
        codes = budget.get("alert_codes") or []
        key = "+".join(sorted(codes)) if risk and codes else None
        # This cache outlives the hourly one and is scoped to one profile.
        state = ALERT_DEDUP_STATE.with_name(f"alert-dedup-risk-{'mainnet' if label else 'demo'}.json")
        if key or state.exists():
            channel = WebhookAlerts(
                primary, secondary_url=secondary, state_path=state, label=label, dedup_window_seconds=86_340
            )
            channel.retain_only(key)
            if key and risk:
                other.remove(risk)
                message = f"北斗日报 {day}：{risk}"
                if not channel.recently_sent(message, key=key) and not await channel.send(message, key=key):
                    failed.append(risk)
    if other:
        channel = WebhookAlerts(primary, secondary_url=secondary, state_path=ALERT_DEDUP_STATE, label=label)
        message = f"北斗日报 {day}：" + " | ".join(other)
        if not channel.recently_sent(message) and not await channel.send(message):
            failed.extend(other)
    return failed, True


def _changed_lines(since: datetime, until: datetime) -> dict[str, int] | None:
    """Lines added plus removed per path over what landed on main in [since, until); None outside a git checkout.

    The weekly's own window, not the last N commits (operator, 2026-09-29): M-PR01 asks for the effort share
    of a whole week.  Counted on HEAD's first-parent chain with each merge diffed against its first parent,
    so a PR counts once, in the week it merged, whatever dates its branch commits carry, and "merge main
    into the branch" commits are never walked.  ``--first-parent`` has implied ``--diff-merges=first-parent``
    since git 2.31; it is spelled out anyway so the count leans on neither that nor ``log.diffMerges``.
    """
    try:
        raw = subprocess.run(
            [
                "git",
                "log",
                "--first-parent",
                "--diff-merges=first-parent",
                "--numstat",
                "--format=",
                f"--since={since.isoformat()}",
                f"--until={(until - timedelta(seconds=1)).isoformat()}",  # --until is inclusive
                "HEAD",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    totals: dict[str, int] = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, path = parts
        count = (int(added) if added.isdigit() else 0) + (int(removed) if removed.isdigit() else 0)
        totals[path] = totals.get(path, 0) + count
    return totals or None


def _uncommitted_verdicts(path: str = "governance/verdicts.jsonl") -> dict[str, Any] | None:
    """Rows the nightly governance gate appended in this checkout and nobody committed; None outside git.

    `deploy/run_governance_gate.sh` appends to a tracked file in the checkout it runs from, and committing
    it is a manual step (RUNBOOK「治理裁决入库」).  The rows of 2026-09-25 and 09-27 sat uncommitted in the
    main checkout until 09-28 (#239), one `git checkout -- .` from lost, and no report said so.  Reported
    only: the gate pages on its own FAIL, and a missing commit is not something to fix inside the hour.
    """
    try:
        committed = subprocess.run(["git", "show", f"HEAD:{path}"], capture_output=True, text=True, check=True).stdout
        current = Path(path).read_text(encoding="utf-8")
    except (OSError, subprocess.CalledProcessError):
        return None
    if not current.startswith(committed):  # a committed row changed: not the gate's append, and not ours to guess
        return {"rows": None, "append_only": False, "latest": None}
    try:
        rows = [json.loads(line) for line in current[len(committed) :].splitlines() if line.strip()]
    except ValueError:
        return {"rows": None, "append_only": False, "latest": None}
    latest = rows[-1] if rows else {}
    return {
        "rows": len(rows),
        "append_only": True,
        "latest": {key: latest.get(key) for key in ("at", "kind", "subject", "ruling")} if rows else None,
    }


def _source_lines_days_before_head(days: int) -> dict[str, int] | None:
    """`package_lines` on the tree first-parent history held `days` before HEAD, or None if git cannot say.

    Measured back from HEAD's own commit time, not from today: the main checkout is fast-forwarded by
    hand, and on a checkout two days behind, a week counted back from today books five days of growth as
    seven.  The old tree is unpacked and counted by the same function as the working tree, so both ends of
    the difference share one definition of a line.  A package that did not exist yet counts as 0 lines;
    `git archive` refuses a path it cannot find, which would have read as "git cannot say".
    """
    from beidou_live.report_governance import SOURCE_PACKAGES, package_lines

    def git(*args: str) -> bytes:
        return subprocess.run(["git", *args], capture_output=True, check=True).stdout

    try:
        head = int(git("log", "-1", "--format=%ct"))
        rev = git("rev-list", "-1", "--first-parent", f"--before=@{head - days * 86_400}", "HEAD").decode().strip()
        present = set(git("ls-tree", "--name-only", rev).decode().split())
        archive = git("archive", rev, *(package for package in SOURCE_PACKAGES if package in present))
    except (OSError, ValueError, subprocess.CalledProcessError):  # no git, no checkout, no commit that old
        return None
    with tempfile.TemporaryDirectory() as scratch, tarfile.open(fileobj=io.BytesIO(archive)) as tree:
        tree.extractall(scratch, filter="data")
        return package_lines(Path(scratch))


def _log_first_mentions(strategies: Iterable[str]) -> dict[str, str | None]:
    """The earliest commit that introduced a mention of each strategy into `docs/RESEARCH_LOG.md`.

    `-S` matches commits where the number of occurrences of the string CHANGED, which is what "first
    mentioned" means; `git log` walks newest first, so the last line is the earliest such commit.
    """
    out: dict[str, str | None] = {}
    for strategy in strategies:
        try:
            raw = subprocess.run(
                ["git", "log", "--format=%aI", f"-S{strategy}", "--", "docs/RESEARCH_LOG.md"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            out[strategy] = None
            continue
        stamps = [line.strip() for line in raw.splitlines() if line.strip()]
        out[strategy] = stamps[-1] if stamps else None
    return out


def _search_charged() -> dict[str, str]:
    """When each mined candidate was first charged to the one ledger (DL-K2)."""
    path = resolve_ledger_path()
    if not path.exists():
        return {}
    charged: dict[str, str] = {}
    for record in parse_ledger(path.read_text(encoding="utf-8").splitlines(), MINED_SEARCH_STRATEGY):
        seen = charged.get(record.param_key)
        if seen is None or record.recorded_at < seen:
            charged[record.param_key] = record.recorded_at
    return charged


def _validations_since(directory: Path, since_ms: int) -> list[dict[str, str]]:
    """Every report inside the window that can promote something, as {path, strategy, generated_at}.

    Both kinds, because both promote.  Globbing `*-validation-*.json` alone let a candidate taken
    through `research book` skip the ordering check - the same shape as `ledger_scope` reaching
    `validate` and not `book`, and a protocol whose coverage depends on which command an operator
    happened to run is not a protocol.  For a book it is the SLEEVE that is being promoted, so the
    sleeve is the strategy the ordering is checked against.
    """
    reports: list[dict[str, str]] = []
    for candidate in sorted([*directory.glob("*-validation-*.json"), *directory.glob("book-*.json")]):
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        stamp = str(payload.get("generated_at", ""))
        try:
            produced = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if produced.timestamp() * 1000 < since_ms:
            continue
        if payload.get("kind") == "book":
            strategy = str((payload.get("sleeve") or {}).get("strategy", ""))
        else:
            strategy = str(payload.get("strategy", ""))
        reports.append({"path": str(candidate), "strategy": strategy, "generated_at": stamp})
    return reports


@report.command("weekly")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--paper", is_flag=True, help="report on the paper-mode state directory")
@click.option("--date", "day", default=None, help="YYYY-MM-DD, the last day of the week (default: today UTC)")
@click.option("--out", default=None, help="directory for the report (default: profile paths.reports_dir/weekly)")
@click.option("--data-root", default=".beidou/data", show_default=True)
@click.option("--research-dir", "research_dir", default="reports/research", show_default=True)
def report_weekly(
    profile: str, paper: bool, day: str | None, out: str | None, data_root: str, research_dir: str
) -> None:
    """The plan's weekly research report: the week's decisions next to the week's evidence."""
    from beidou_live.report_governance import package_lines
    from beidou_live.reports import (
        PREREGISTRATION_EFFECTIVE_FROM,
        expectations_from_evidence,
        preregistration_problems,
        preregistration_skipped,
        weekly_markdown,
        weekly_payload,
    )

    payload = load_profile(profile)
    store = _store_for(payload, paper)
    chosen = day or datetime.now(UTC).strftime("%Y-%m-%d")
    week_end = datetime.strptime(chosen, "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(days=1)  # weekly_payload's end
    registry = load_registry(payload.get("registry", "config/alpha_registry.yaml"))
    data = weekly_payload(
        store,
        chosen,
        expectations=expectations_from_evidence(_evidence_reports(registry)),
        changed_lines=_changed_lines(week_end - timedelta(days=7), week_end),
        dataset=asdict(registry_dataset_problems(registry, data_root, _interval(payload))),
        source_lines=package_lines(Path.cwd()),
        source_lines_week_ago=_source_lines_days_before_head(7),
        usdt_baseline=_report_budget(payload, store, paper).usdt_baseline,
        data_root=data_root,  # D-049: the regime state, so the weekly reads M-010 and the decay rule as the daily does
    )
    # DL-K3: the week's validations, checked for the one ordering the protocol depends on and nothing
    # verified - that the hypothesis was written down before the result was seen (KILL-R9).
    validations = _validations_since(Path(research_dir), int(data["since_ms"]))
    skipped = preregistration_skipped(validations, effective_from=PREREGISTRATION_EFFECTIVE_FROM)
    data["preregistration"] = {
        "checked": len(validations) - skipped,
        "skipped_as_predating_the_check": skipped,
        "effective_from": PREREGISTRATION_EFFECTIVE_FROM,
        "problems": preregistration_problems(
            validations,
            first_mentioned=_log_first_mentions({row["strategy"] for row in validations}),
            search_charged=_search_charged(),
            effective_from=PREREGISTRATION_EFFECTIVE_FROM,
        ),
    }
    markdown = weekly_markdown(data)
    directory = Path(out or Path((payload.get("paths", {}) or {}).get("reports_dir", "reports")) / "weekly")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{chosen}.md").write_text(markdown, encoding="utf-8")
    (directory / f"{chosen}.json").write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    click.echo(markdown)
    click.echo(f"已写入 {directory / f'{chosen}.md'}")


@report.command("beta")
@click.option("--profile", default="config/live.demo.yaml", show_default=True)
@click.option("--paper", is_flag=True, help="report on the paper-mode state directory")
@click.option("--strategy", default="tsmom", show_default=True, help="whose contributions to read")
@click.option("--data-root", default=".beidou/data", show_default=True)
@click.option("--out", default=None, help="write the markdown/json here (default: stdout only)")
def report_beta(profile: str, paper: bool, strategy: str, data_root: str, out: str | None) -> None:
    """D-045: how much of the live book's return was the market's, and how much was the signal's."""
    from beidou_live.report_beta import factor_markdown
    from beidou_live.reports import _store_closes, beta_markdown

    payload = load_profile(profile)
    store = _store_for(payload, paper)
    # The daily report's `beta` block is this same call, so the page and the block cannot disagree.
    data = beta_reading(
        store.read_jsonl(store.cycles_path),
        store.read_jsonl(store.attribution_path),
        _store_closes(data_root, _interval(payload)),
        strategy,
    )
    if "reason" in data:
        raise click.ClickException(str(data["reason"]))
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    def show(name: str, page: str, body: dict[str, Any]) -> None:
        click.echo(page)
        if out:
            directory = Path(out)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{name}-{today}.md").write_text(page, encoding="utf-8")
            (directory / f"{name}-{today}.json").write_text(
                json.dumps(body, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
            )
            click.echo(f"已写入 {directory / f'{name}-{today}.md'}")

    # D-045's page is written before the factor page is read, as it was before that page existed: a
    # failure over there must not take this one down with it.
    show("beta", beta_markdown(data), data)
    # #6.4 / #6.9's second page, the daily report's `factor_loadings` block by the same call.  Its own
    # files, so `beta-*.json` stays the daily `beta` block to the bit.  When it fails, its files say why
    # and the exception still ends the command, whole, with a non-zero exit.
    try:
        factors = factor_reading(
            store.read_jsonl(store.cycles_path),
            store.read_jsonl(store.attribution_path),
            archive_history(data_root, _interval(payload)),
            archive_funding(data_root),
            strategy,
            step_ms=interval_ms(_interval(payload)),
        )
    except Exception as exc:
        refusal: dict[str, Any] = {"measured": False, "reason": f"{type(exc).__name__}: {exc}"}
        show("factors", factor_markdown(refusal), refusal)
        raise
    show("factors", factor_markdown(factors), factors)


__all__ = [
    "live_alert_test",
    "live_flatten",
    "live_kill_switch",
    "live_run",
    "live_status",
    "live_verify",
    "report_beta",
    "report_daily",
    "report_weekly",
]
