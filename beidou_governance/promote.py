"""R6 / DL-G4: writing the registry as a transaction that can be taken back.

KILL-Q15 is the reason this exists.  The engine builds its model once at startup, so editing
`alpha_registry.yaml` under a running loop changes nothing until a restart - and in 2026-09 that gap
ran for 96 cycles with the loop trading one registry while the file described another.  Q9 (operator
ruling, 2026-09-08) is that the machine performs this write from the first transaction, with no human
confirmation point; what stands in for the person is this module's ability to undo itself.

**One deliberate departure from the plan's ordering, and the reason.**  §2 describes: write the YAML,
request a restart, let the startup gate refuse, then roll back.  This checks the gate IN PROCESS,
before any restart is requested, so a bad write never reaches a running loop at all.  That is only
safe because it asks what startup asks - the gate is injected by the caller, and `governance_cmd._gate`
passes the two functions `live run` refuses on: `registry_evidence_problems` and the blocking half of
`registry_dataset_problems`.  It passed the first alone until 2026-09-27; D-041 had added the second
to startup and not here.  A second, similar check written here would be the divergence this whole
project keeps finding, so there isn't one; DRILL-G1 exists to prove the injected gate is the real one
by feeding it a report whose sha256 does not match.

Nothing here restarts anything.  A transaction reports `restart_required`, and who acts on that is a
question about deployment, not about the registry.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

#: What a caller must supply: the startup gate, given the registry file to judge.
Gate = Callable[[Path], Sequence[str]]

PLAN = "PLAN"
APPLY = "APPLY"
ROLLBACK = "ROLLBACK"
NOOP = "NOOP"


@dataclass(frozen=True)
class Transaction:
    """One attempt to change the registry, whatever happened to it.

    `actor` is recorded because AC-L5 asks for it: the first fully automatic window must show
    `actor = machine` on the APPLY row, and a log that cannot distinguish a machine write from a
    person's is not evidence that the machine did it.
    """

    at: str
    action: str
    actor: str
    candidate: str
    registry_path: str
    before_digest: str
    after_digest: str | None = None
    restart_required: bool = False
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)


def digest_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _append(log_path: Path, transaction: Transaction) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(transaction.to_json() + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _write(path: Path, text: str) -> None:
    """Atomic replace: a torn registry read by a starting loop is the one failure with no undo."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def pending_registry_change(registry_path: Path) -> Path:
    real = registry_path.resolve()
    return real.with_suffix(real.suffix + ".pending")


def _recover(registry_path: Path, log_path: Path, pending: Path) -> None:
    if not pending.exists():
        return
    saved = json.loads(pending.read_text(encoding="utf-8"))
    ledger = log_path.read_text(encoding="utf-8")
    if ledger and not ledger.endswith("\n"):
        raise RuntimeError(f"transaction ledger tail is incomplete; retain {pending} for reconciliation")
    ended = saved["row"] in ledger.splitlines()
    expected = saved["after"] if ended else saved["before"]
    actual = digest_of(registry_path.read_text(encoding="utf-8"))
    if actual != expected:
        if ended or actual != saved["after"] or digest_of(saved["original"]) != expected:
            raise RuntimeError(f"registry and transaction evidence disagree; retain {pending} for reconciliation")
        _write(registry_path, saved["original"])
    pending.unlink()


def _check_candidate(registry_path: Path, proposed: str, gate: Gate) -> tuple[str, ...]:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=registry_path.suffix, dir=registry_path.parent, delete=False
    ) as handle:
        scratch = Path(handle.name)
        try:
            handle.write(proposed)
            handle.close()
            return tuple(str(problem) for problem in gate(scratch))
        finally:
            scratch.unlink(missing_ok=True)


def apply(
    registry_path: Path,
    proposed: str,
    *,
    gate: Gate,
    log_path: Path,
    candidate: str,
    actor: str = "machine",
) -> Transaction:
    """Validate a private copy, then publish with enough evidence to recover an interrupted write."""
    real = registry_path.resolve()
    pending = pending_registry_change(real)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _recover(real, log_path, pending)
        current = real.read_text(encoding="utf-8")
        before = digest_of(current)
        now = datetime.now(UTC).isoformat()
        if proposed == current:
            transaction = Transaction(now, NOOP, actor, candidate, str(registry_path), before, before)
            _append(log_path, transaction)
            return transaction
        problems = _check_candidate(real, proposed, gate)
        if real.read_text(encoding="utf-8") != current:
            raise RuntimeError("registry changed during validation")
        if problems:
            transaction = Transaction(
                now, ROLLBACK, actor, candidate, str(registry_path), before, before, False, problems
            )
            _append(log_path, transaction)
            return transaction
        after = digest_of(proposed)
        transaction = Transaction(now, APPLY, actor, candidate, str(registry_path), before, after, True)
        _write(
            pending, json.dumps({"before": before, "after": after, "original": current, "row": transaction.to_json()})
        )
        try:
            _write(real, proposed)
            _append(log_path, transaction)
        except Exception:
            _recover(real, log_path, pending)
            raise
        pending.unlink()
        return transaction


def plan(registry_path: Path, proposed: str, *, gate: Gate, candidate: str, actor: str = "machine") -> Transaction:
    """What `apply` would do, without doing it - the gate is asked against a copy.

    Not merely a convenience.  `governance plan` is what a person reads before the machine is allowed
    to write anything at all, and it must exercise the identical path: a dry run that checks a
    different thing is a dry run that says nothing about the wet one.
    """
    current = registry_path.read_text(encoding="utf-8")
    before = digest_of(current)
    now = datetime.now(UTC).isoformat()
    if proposed == current:
        return Transaction(now, NOOP, actor, candidate, str(registry_path), before, before)
    problems = _check_candidate(registry_path, proposed, gate)
    return Transaction(
        now,
        PLAN,
        actor,
        candidate,
        str(registry_path),
        before,
        digest_of(proposed),
        not problems,
        problems,
    )


def read_log(log_path: Path) -> list[Transaction]:
    if not log_path.exists():
        return []
    out: list[Transaction] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            out.append(
                Transaction(
                    at=str(payload.get("at", "")),
                    action=str(payload.get("action", "")),
                    actor=str(payload.get("actor", "")),
                    candidate=str(payload.get("candidate", "")),
                    registry_path=str(payload.get("registry_path", "")),
                    before_digest=str(payload.get("before_digest", "")),
                    after_digest=payload.get("after_digest"),
                    restart_required=bool(payload.get("restart_required", False)),
                    reasons=tuple(str(r) for r in (payload.get("reasons") or [])),
                )
            )
    return out


def closed(log: Sequence[Transaction]) -> bool:
    """AC-G4's "the transaction log is closed": every write left the file at a digest the log names.

    Read as a chain rather than per row: an APPLY's `after` must be the next row's `before`, and a
    ROLLBACK must land back on its own `before`.  A gap means something changed the registry outside a
    transaction, which is exactly the hand-edit this module replaces.
    """
    previous: str | None = None
    for transaction in log:
        if previous is not None and transaction.before_digest != previous:
            return False
        if transaction.action == ROLLBACK and transaction.after_digest != transaction.before_digest:
            return False
        previous = transaction.after_digest or transaction.before_digest
    return True


def closed_observation(
    raw_log: str,
    *,
    since: datetime,
    now: datetime,
    anchor: str,
    current_digest: str,
    registry_path: Path,
    root: Path,
) -> bool:
    """Verify an authorized recovery round against its recorded file digest.

    Whole-history closure is still reported separately. Read raw lines here because skipping a
    malformed transaction would remove precisely the evidence this check needs to refuse.
    """
    if since.tzinfo is None or now.tzinfo is None or not anchor or not current_digest:
        return False
    expected = anchor
    previous: datetime | None = None
    try:
        for line in raw_log.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            stamp = datetime.fromisoformat(row["at"])
            if stamp.tzinfo is None:
                return False
            if stamp < since:
                if previous is not None:
                    return False
                continue
            if stamp > now or (previous is not None and stamp < previous):
                return False
            if (root / row["registry_path"]).resolve() != registry_path.resolve():
                return False
            if row["action"] not in (APPLY, ROLLBACK, NOOP) or row["before_digest"] != expected:
                return False
            after = row["after_digest"]
            if not isinstance(after, str) or not after:
                return False
            if row["action"] in (ROLLBACK, NOOP) and after != expected:
                return False
            expected, previous = after, stamp
    except (ValueError, KeyError, TypeError):
        return False
    return expected == current_digest
