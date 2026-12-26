"""Every date in the checkout that changes what something does, read off the file that holds it.

On 2026-09-25 it took a 63 KB analysis (`docs/analysis/2026-09-25-october-13-readiness.md`) to see that
three switches would flip in the same instant on 10-13 (E-PR16).  They lived in a shell launcher, a
test's constant and a test-side exemption, and nothing listed them side by side - each was written by
the session that needed it, next to the code it gated, which is the right place for the switch and the
wrong place for the only question an operator asks about them: what flips this week?

So this module lists them.  It does not remember them: every row is re-read from its file on every call,
from the line that holds it, so a date that moves in its file moves here, and a switch deleted from its
file leaves the list.  It acts on none of them either - a list that could fire the thing it lists is the
shape R10 forbids, and the readers already do what their dates tell them.

**Three statuses, and what each claims.**

* `past` - the date is behind `now`, so its reader has already flipped (or would have, had it run).
* `inert` - the date is ahead, but reaching it changes nothing, because what it gates was settled some
  other way, such as an already applied window change.
* `pending` - the date is ahead and reaching it changes what its reader does.  Also the answer whenever
  inertness could not be asked: a switch that might bite is reported as one that will.

The calendar tracks batch windows, reopen conditions, queued changes and probe reviews.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from beidou_alpha.registry import MAIN_BOOK, parse_registry
from beidou_governance import reopen, window_changes
from beidou_governance.admission import window_start
from beidou_governance.policy import Policy
from beidou_governance.reopen import instant
from beidou_shared.config import load_yaml

ADMISSION = "beidou_governance/admission.py"
REGISTRY = "config/alpha_registry.yaml"
#: Every file a row can come from, for whoever needs a checkout the calendar can read.
SOURCES = (ADMISSION, reopen.LIST, window_changes.LIST, REGISTRY)

Status = Literal["pending", "inert", "past"]


@dataclass(frozen=True)
class DatedSwitch:
    """One date and what happens on it.  `source` is `file:line`, relative to the checkout."""

    at: datetime
    source: str
    reader: str  # who acts on the date: a launcher, a test, a command, the daily report
    consequence: str  # what that reader does differently from `at` on, and why the status is what it is
    status: Status

    def as_dict(self) -> dict[str, str]:
        return {
            "at": self.at.astimezone(UTC).isoformat(),
            "source": self.source,
            "reader": self.reader,
            "consequence": self.consequence,
            "status": self.status,
        }


def dated_switches(
    *,
    repo: Path,
    registry_path: str = REGISTRY,
    now: datetime,
    until: datetime | None = None,
) -> list[DatedSwitch]:
    """Read the checkout’s dated switches through the inclusive horizon, soonest first."""
    rows = [
        *_window_rollover(repo, now),
        *_reopen(repo, now),
        *_window_changes(repo, now),
        *_probe_reviews(repo, registry_path, now),
    ]
    return sorted((row for row in rows if until is None or row.at <= until), key=lambda row: (row.at, row.source))


def _status(at: datetime, now: datetime, *, settled: bool = False) -> Status:
    """`past` from the instant itself on: every reader here compares with `>=`."""
    if at <= now:
        return "past"
    return "inert" if settled else "pending"


def _lines(repo: Path, relative: str) -> list[str]:
    """An absent file holds no switch: deleting the file is how its switch leaves the checkout."""
    path = repo / relative
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _dated_constant(repo: Path, relative: str, name: str) -> tuple[datetime, str] | None:
    """Read the dated constant from the selected checkout and record its source line."""
    pattern = re.compile(rf'^{re.escape(name)}\s*=\s*"([^"]+)"')
    for number, line in enumerate(_lines(repo, relative), 1):
        if (match := pattern.match(line)) and (at := instant(match.group(1))):
            return at, f"{relative}:{number}"
    return None


def _where(relative: str, lines: Sequence[str], entry_id: str, key: str) -> str:
    """`file:line` of `key:` inside the list item `- id: <entry_id>`; a yaml path if the text will not say.

    The YAML loader keeps no line numbers, so the line is found in the text: the item's `- id:` line opens
    it and the next `- id:` closes it.  A yaml path in place of a line fails
    `test_every_dated_switch_is_on_the_calendar`, which is the point - a row nobody can open is not a row.
    """
    head = re.compile(rf"""^\s*-\s+id:\s*["']?{re.escape(entry_id)}["']?\s*(#.*)?$""")
    item = re.compile(r"^\s*-\s+id:")
    field = re.compile(rf"^\s*{re.escape(key)}:")
    inside = False
    for number, line in enumerate(lines, 1):
        if item.match(line):
            inside = bool(head.match(line))
        elif inside and field.match(line):
            return f"{relative}:{number}"
    return f"{relative} {entry_id}.{key}"


def _window_rollover(repo: Path, now: datetime) -> list[DatedSwitch]:
    """The next batch-window boundary: R1's and R4's per-window counts start again from it.

    Recurring, so only the next one is listed; the one after appears once this one has passed.  Off
    `admission.window_start`, the one calendar R1 and R4 both count in.  Always `pending`: whether the
    reset frees anything depends on the window's spend, which is the ledger's to say, not a file's.
    """
    found = _dated_constant(repo, ADMISSION, "WINDOW_ANCHOR")
    if found is None:
        return []
    anchor, source = found
    policy = Policy()
    at = window_start(policy, anchor=anchor.isoformat(), now=now) + timedelta(days=policy.window_days)
    return [
        DatedSwitch(
            at,
            source,
            "`research mine`、`governance next`（R1），`governance plan|apply|advance`（R4）",
            f"批次窗口翻页（每 {policy.window_days} 天）：R1 的每窗口 ledger 行数与 mine round 数、R4 的每窗口晋升数按日历清零",
            "pending",
        )
    ]


def _reopen(repo: Path, now: datetime) -> list[DatedSwitch]:
    lines = _lines(repo, reopen.LIST)
    rows: list[DatedSwitch] = []
    for entry in reopen.load(repo / reopen.LIST) if lines else []:
        at = instant(str(entry.args.get("date", ""))) if entry.check == "date_after" else None
        if at is not None:
            rows.append(
                DatedSwitch(
                    at,
                    _where(reopen.LIST, lines, entry.id, "date"),
                    "beidou governance reopen",
                    f"{entry.id} 从 NOT MET 变 MET：日期到了只说明可以重新裁定，裁定仍要人来做",
                    _status(at, now),
                )
            )
    return rows


def _window_changes(repo: Path, now: datetime) -> list[DatedSwitch]:
    lines = _lines(repo, window_changes.LIST)
    rows: list[DatedSwitch] = []
    for change in window_changes.load(repo / window_changes.LIST) if lines else []:
        at = instant(change.earliest_window)
        if at is None:
            continue
        if change.applied:
            consequence = f"{change.id} 已 APPLIED，这个日期不再改 `governance window` 的读数"
        else:
            consequence = f"{change.id} 从 WAITING 变 DUE：窗口开了，应用仍是一次 `governance apply` 事务"
        where = _where(window_changes.LIST, lines, change.id, "earliest_window")
        rows.append(
            DatedSwitch(
                at, where, "beidou governance window", consequence, _status(at, now, settled=bool(change.applied))
            )
        )
    return rows


def _probe_reviews(repo: Path, registry_path: str, now: datetime) -> list[DatedSwitch]:
    """`accepted_on + review_after_days` of each probe the daily report reads (`probe.probes_from_registry`).

    Its filter and its default of 90 days are copied here because this package may not import
    `beidou_live`; `test_every_dated_switch_is_on_the_calendar` holds the copy to the original.  A probe
    with no `accepted_on` counts from its first attributed row, a fact of the live record rather than of a
    file, and is not listed.
    """
    lines = _lines(repo, registry_path)
    rows: list[DatedSwitch] = []
    for entry in parse_registry(load_yaml(repo / registry_path)).enabled if lines else ():
        probe = entry.probe or {}
        if not probe or not (probe.get("stop") or entry.book != MAIN_BOOK):
            continue
        accepted = instant(str(probe.get("accepted_on", "") or ""))
        if accepted is None:
            continue
        days = int(probe.get("review_after_days", 90))
        at = accepted + timedelta(days=days)
        rows.append(
            DatedSwitch(
                at,
                _where(registry_path, lines, entry.id, "accepted_on"),
                "日报 Probe books 段（`beidou_live/probe.py` 的 review_due）",
                f"{entry.id}（{entry.book}）的 probe 复核到期：日报从 OK 报成 REVIEW_DUE（accepted_on + {days} 天）",
                _status(at, now),
            )
        )
    return rows
