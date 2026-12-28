"""Bind an operator approval to one launch and its exact trading inputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from beidou_exchange.guard import GuardError
from beidou_live.mainnet_execution import MainnetLimits


def approval_fingerprint(
    *,
    profile: Mapping[str, Any],
    paths: Iterable[Path],
    universe: Iterable[str],
    api_key: str,
    limits: MainnetLimits,
    equity_cap: float | None,
    mode: str,
    cycles: int | None,
) -> str:
    files = {str(path.resolve()): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    facts = {
        "profile": profile,
        "files": files,
        "universe": list(universe),
        "account_key_sha256": hashlib.sha256(api_key.encode()).hexdigest(),
        "limits": asdict(limits),
        "equity_cap": equity_cap,
        "mode": mode,
        "cycles": cycles,
    }
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()


class ApprovalAlreadyConsumed(GuardError):
    """A consumed approval requires a fresh handoff and must not be retried by the supervisor."""


@dataclass(frozen=True)
class MainnetApproval:
    path: Path
    record_sha256: str
    id: str
    starts: datetime
    expires: datetime

    @classmethod
    def read(cls, path: Path, fingerprint: str) -> MainnetApproval:
        try:
            raw = path.read_bytes()
            record = yaml.safe_load(raw)["approval"]
            identity = record["id"]
            starts = datetime.fromisoformat(str(record["starts_at"]))
            expires = datetime.fromisoformat(str(record["expires_at"]))
            if not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", identity):
                raise ValueError("invalid id")
            if starts.tzinfo is None or expires.tzinfo is None or expires <= starts:
                raise ValueError("expected an increasing, timezone-aware window")
            approved_fingerprint = record["fingerprint"]
        except (OSError, TypeError, KeyError, ValueError, yaml.YAMLError) as exc:
            raise GuardError("mainnet approval needs id, starts_at, expires_at and fingerprint") from exc
        if approved_fingerprint != fingerprint:
            raise GuardError("mainnet approval does not bind the current candidate, account and limits")
        approval = cls(path, hashlib.sha256(raw).hexdigest(), identity, starts, expires)
        approval.check()
        return approval

    def check(self) -> None:
        if not self.starts <= datetime.now(UTC) < self.expires:
            raise GuardError("mainnet approval is outside its active window")
        try:
            unchanged = hashlib.sha256(self.path.read_bytes()).hexdigest() == self.record_sha256
        except OSError:
            unchanged = False
        if not unchanged:
            raise GuardError("mainnet approval was withdrawn or changed")

    def consume(self, journal: Path) -> None:
        self.check()
        try:
            journal.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (journal / self.id).open("x", encoding="utf-8") as handle:
                handle.write(self.record_sha256 + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            directory = os.open(journal, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except FileExistsError as exc:
            raise ApprovalAlreadyConsumed("this mainnet approval was already consumed") from exc
        except OSError as exc:
            raise GuardError("mainnet approval could not be durably consumed") from exc
