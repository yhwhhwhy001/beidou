"""Owner-only offline backups outside the checkout. See docs/CONTINUOUS_EXECUTION.md for scope."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from beidou_live.state import StateStore, StateUnreadable

BACKUP_KEEP = 14
REPOSITORY = Path(__file__).resolve().parents[1]
_RECORD_FILES = {
    "state.json",
    "heartbeat.json",
    "cycles.jsonl",
    "trades.jsonl",
    "attribution.jsonl",
    "mainnet-handoff.jsonl",
    "stop-journal.json",
    "resident-monitor.json",
    "KILL_SWITCH",
}
_REQUIRED_FILES = {"state.json", "cycles.jsonl"}


class BackupRefused(ValueError):
    """The archive cannot be written or staged safely."""


@dataclass(frozen=True)
class RestoreStage:
    directory: Path
    ledger_rows: dict[str, int]
    pending_demo_orders: int
    pending_mainnet_order: bool
    unknown_trade_rows: int
    pending_protection: bool
    stop_latched: bool


def write_backup(source: Path, target: Path, keep: int = BACKUP_KEEP, *, now: datetime | None = None) -> Path:
    """Publish a timestamped archive by atomic rename, keeping the newest copies."""
    if keep < 1:
        raise BackupRefused(f"keep must be at least 1, not {keep}")
    if target.resolve().is_relative_to(REPOSITORY):
        raise BackupRefused(f"{target} is inside the repository, which is public: the live record never goes there")
    if not (source / "cycles.jsonl").is_file():
        raise BackupRefused(f"{source} holds no cycles.jsonl: nothing that looks like the live record")
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(0o700)
    name = f"live-{(now or datetime.now(UTC)):%Y%m%dT%H%M%SZ}.tar.gz"
    staging = target / f".{name}.partial"
    identity = {
        file.name: (file.stat().st_size, file.stat().st_mtime_ns) for file in source.iterdir() if file.is_file()
    }
    try:
        with (
            os.fdopen(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as raw,
            tarfile.open(fileobj=raw, mode="w:gz") as archive,
        ):
            # A process lock is never portable. Keep all other unknown files visible to restore validation.
            archive.add(source, arcname="live", filter=lambda item: None if item.name == "live/.writer.lock" else item)
        after = {
            file.name: (file.stat().st_size, file.stat().st_mtime_ns) for file in source.iterdir() if file.is_file()
        }
        if identity != after:
            raise BackupRefused("live state changed while the archive was being made")
        with tarfile.open(staging, "r:gz") as archive:
            if not {"live/cycles.jsonl", "live/state.json"} <= set(archive.getnames()):
                raise BackupRefused("archive is missing the cycle ledger or state")
            state_file = archive.extractfile("live/state.json")
            cycle_file = archive.extractfile("live/cycles.jsonl")
            if state_file is None or cycle_file is None:
                raise BackupRefused("archive state or cycle ledger is unreadable")
            bar = json.load(state_file).get("last_bar_ms")
            if bar is not None and not any(
                json.loads(line).get("bar_open_ms") == bar for line in cycle_file if line.strip()
            ):
                raise BackupRefused("archive state refers to a cycle absent from its ledger")
        staging.replace(target / name)
    finally:
        staging.unlink(missing_ok=True)
    for old in sorted(target.glob("live-*.tar.gz"))[:-keep]:
        old.unlink()
    return target / name


def stage_restore(archive_path: Path, parent: Path) -> RestoreStage:
    """Validate and restore to a new private directory for offline inspection and later reconciliation."""
    parent = parent.resolve()
    if parent.is_relative_to(REPOSITORY):
        raise BackupRefused("restore staging directory must be outside the repository")
    directory = Path(tempfile.mkdtemp(prefix="beidou-restore-", dir=parent))
    complete = False
    try:
        _copy_record(archive_path, directory)
        store = StateStore(directory)
        state = store.load(for_trading=True)
        ledgers = {
            str(path.relative_to(directory)): store.read_jsonl(path) for path in sorted(directory.rglob("*.jsonl"))
        }
        if state.last_bar_ms is None or not any(
            row.get("bar_open_ms") == state.last_bar_ms and isinstance(row.get("contributions"), dict)
            for row in ledgers["cycles.jsonl"]
        ):
            raise BackupRefused("archive state does not identify a completed cycle in its ledger")
        for path in directory.rglob("*.json"):
            if not isinstance(json.loads(path.read_bytes()), dict):
                raise BackupRefused(f"invalid {path.name} in archive")
        if any(
            not isinstance(intent, dict) or intent.get("client_order_id") != key
            for key, intent in state.demo_order_intents.items()
        ):
            raise BackupRefused("archive has an invalid Demo order-intent identifier")
        monitor = directory / "resident-monitor.json"
        if monitor.exists():
            # A monitor is historical evidence only. Never use it to clear a lock or infer liveness.
            sample = json.loads(monitor.read_bytes())
            if (
                not state.continuous_budget_digest
                or sample.get("phase") not in ("MONITORING", "ERROR")
                or type(sample.get("checked_ms")) is not int
                or sample["checked_ms"] <= 0
                or (sample["phase"] == "ERROR" and not state.mainnet_pilot_stop)
            ):
                raise BackupRefused("invalid or inconsistent resident monitor")
        protection = directory / "stop-journal.json"
        pending = False
        if protection.exists():
            journal = json.loads(protection.read_bytes())
            for phase in ("before", "after"):
                rows = journal.get(phase)
                if (
                    not isinstance(rows, list)
                    or any(
                        not isinstance(r, dict)
                        or not all(
                            isinstance(r.get(k), str) and r[k] for k in ("symbol", "side", "trigger", "client_id")
                        )
                        or r["side"] not in ("SELL", "BUY")
                        or not r["client_id"].startswith("bdsl-")
                        or not 0 < float(r["trigger"]) < float("inf")
                        for r in rows
                    )
                    or any(len({r[k] for r in rows}) != len(rows) for k in ("symbol", "client_id"))
                ):
                    raise BackupRefused("invalid protection journal")
            pending = journal["before"] != journal["after"]
        elif (state.venue_host == "continuous.invalid" or state.continuous_budget_digest is not None) and ledgers.get(
            "trades.jsonl"
        ):
            raise BackupRefused("no protection journal for a traded continuous rehearsal")
        result = RestoreStage(
            directory,
            {name: len(rows) for name, rows in ledgers.items()},
            len(state.demo_order_intents),
            bool(state.mainnet_order_intent),
            sum(
                row.get("status") == "UNKNOWN"
                for name, rows in ledgers.items()
                if name.endswith("trades.jsonl")
                for row in rows
            ),
            pending,
            bool(
                state.mainnet_pilot_stop
                or state.continuous_freeze
                or (state.mainnet_pilot_day_stop and state.mainnet_pilot_day_stop == state.day)
                or (directory / "KILL_SWITCH").exists()
            ),
        )
        complete = True
        return result
    except BackupRefused:
        raise
    except (OSError, EOFError, tarfile.TarError, StateUnreadable, ValueError) as exc:
        raise BackupRefused(str(exc)) from exc
    finally:
        if not complete:
            shutil.rmtree(directory)


def _copy_record(archive_path: Path, directory: Path) -> None:
    roots = {"live", "live/emergency-exit"}
    allowed = {f"{root}/{name}" for root in roots for name in _RECORD_FILES}
    seen: set[str] = set()
    with gzip.open(archive_path, "rb") as compressed:
        with tarfile.open(fileobj=compressed, mode="r|") as archive:
            for member in archive:
                name = member.name
                if name in seen:
                    raise BackupRefused(f"duplicate archive member {name!r}")
                seen.add(name)
                if member.isdir() and name in roots:
                    continue
                if not member.isfile() or name not in allowed:
                    raise BackupRefused(f"unexpected archive member {name!r}")
                destination = directory / name.removeprefix("live/")
                destination.parent.mkdir(mode=0o700, exist_ok=True)
                source = archive.extractfile(member)
                assert source is not None
                with (
                    source,
                    os.fdopen(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as target,
                ):
                    shutil.copyfileobj(source, target)
        while compressed.read(1024 * 1024):
            pass  # Force the gzip checksum and length validation.
    if not {f"live/{name}" for name in _REQUIRED_FILES} <= seen:
        raise BackupRefused("archive is missing the cycle ledger or state")


__all__ = ["BACKUP_KEEP", "BackupRefused", "RestoreStage", "stage_restore", "write_backup"]
