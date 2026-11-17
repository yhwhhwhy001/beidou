from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from beidou_cli.live_cmd import live_soak
from beidou_governance.promote import digest_of
from beidou_live.scheduler import ALREADY_REBALANCED_REASON, MISSED_REBALANCE_REASON
from beidou_live.soak import SoakReading, score, score_observation

START = datetime(2026, 11, 9, 6, tzinfo=UTC)


def _rows(hours: int = 168) -> list[dict[str, Any]]:
    return [
        {
            "at": (START + timedelta(hours=hour)).isoformat(),
            "bar_open_ms": int((START + timedelta(hours=hour - 1)).timestamp() * 1000),
            "registry": "registry-1",
            "construction": "construction-1",
            "orders": [],
        }
        for hour in range(hours + 1)
    ]


def _observe(rows: list[dict[str, Any]], *, now: datetime | None = None) -> SoakReading:
    return score_observation(
        rows,
        since=START,
        now=now or START + timedelta(days=7),
        interval_seconds=3600,
        registry="registry-1",
        construction="construction-1",
        transactions_closed=True,
    )


def test_old_incident_remains_visible_but_recovery_has_its_own_week() -> None:
    old = [{"at": (START - timedelta(hours=3 - hour)).isoformat(), "phase": "ERROR"} for hour in range(3)]
    rows = old + _rows()
    assert not score(rows).passes
    assert _observe(rows).passes


@pytest.mark.parametrize("hours", [0, 24, 167])
def test_a_recovery_week_cannot_pass_early(hours: int) -> None:
    assert not _observe(_rows(hours), now=START + timedelta(hours=hours)).passes


@pytest.mark.parametrize(
    "fault",
    ["gap", "stale", "construction", "registry", "no_wake", "deciding", "streak", "dry_run", "phase", "future_bars"],
)
def test_a_recovery_week_retains_safety_and_coverage_requirements(fault: str) -> None:
    rows = _rows()
    now = START + timedelta(days=7)
    if fault == "gap":
        del rows[30]
    elif fault == "stale":
        now += timedelta(hours=2)
    elif fault in ("construction", "registry"):
        rows[30][fault] = "changed"
    elif fault == "no_wake":
        rows[30].update(phase="SKIPPED", reason="no process was running at this bar's close")
    elif fault == "deciding":
        rows[30].update(phase="ERROR", orders=[{"symbol": "BTCUSDT"}])
    elif fault == "dry_run":
        for row in rows:
            row["dry_run"] = True
    elif fault == "phase":
        rows[30]["phase"] = "STARTING"
    elif fault == "future_bars":
        for row in rows:
            row["bar_open_ms"] += 30 * 86_400_000
    else:
        for row in rows[30:33]:
            row["phase"] = "ERROR"
    assert not _observe(rows, now=now).passes


def test_sparse_records_and_a_start_inside_an_error_streak_fail() -> None:
    rows = _rows()
    assert not _observe([rows[0], rows[-1]]).passes
    rows[0]["phase"] = "ERROR"
    assert not _observe(rows).passes


def test_no_record_is_rewritten_and_an_empty_window_fails() -> None:
    rows = _rows()
    before = json.dumps(rows)
    assert _observe(rows).passes
    assert json.dumps(rows) == before
    assert not _observe([]).passes


def test_the_named_first_completed_cycle_must_have_a_full_week_after_it() -> None:
    rows = _rows()
    since = START + timedelta(minutes=59)
    rows[0]["at"] = since.isoformat()
    reading = score_observation(
        rows,
        since=since,
        now=START + timedelta(days=7),
        interval_seconds=3600,
        registry="registry-1",
        construction="construction-1",
    )
    assert reading.days < 7
    assert not reading.passes


def test_cli_keeps_history_and_reads_the_explicit_observation(tmp_path: Path) -> None:
    rows = _rows(1)
    path = tmp_path / "cycles.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    registry_text = "test registry\n"
    (tmp_path / "registry.yaml").write_text(registry_text)
    (tmp_path / "observation.json").write_text(
        json.dumps(
            {
                "since": START.isoformat(),
                "interval_seconds": 3600,
                "registry": "registry-1",
                "construction": "construction-1",
                "registry_path": "registry.yaml",
                "transaction_anchor": digest_of(registry_text),
            }
        )
    )
    before = path.read_bytes()
    result = CliRunner().invoke(live_soak, ["--state-dir", str(tmp_path), "--root", str(tmp_path), "--check"])
    assert result.exit_code == 1, result.output
    assert "全历史" in result.output and "修复后观察轮" in result.output
    assert path.read_bytes() == before


def test_invalid_observation_metadata_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "cycles.jsonl").write_text(json.dumps(_rows(0)[0]) + "\n")
    (tmp_path / "observation.json").write_text('{"since": "invalid"}')
    result = CliRunner().invoke(live_soak, ["--state-dir", str(tmp_path), "--check"])
    assert result.exit_code != 0
    assert "observation.json" in result.output


def _restart_metadata(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "at": (datetime.fromisoformat(row["at"]) + timedelta(minutes=5)).isoformat(),
        "bar_open_ms": row["bar_open_ms"],
        "phase": "SKIPPED",
        "orders": [],
        "reason": ALREADY_REBALANCED_REASON,
    }


def test_restart_metadata_keeps_existing_observation_without_rewriting_history() -> None:
    rows = _rows()
    rows[30]["skip"] = True  # A guard-completed cycle still updated last_bar_ms.
    first = _restart_metadata(rows[30])
    second = {**first, "at": (datetime.fromisoformat(first["at"]) + timedelta(minutes=5)).isoformat()}
    augmented = [*rows[:31], first, second, *rows[31:]]
    original = json.dumps(augmented)
    result = _observe(augmented)
    assert result.passes and result.cycles == len(rows) and result.skipped_cycles == 0
    assert any("2" in note and "restart" in note for note in result.notes)
    assert json.dumps(augmented) == original
    assert score(augmented).skipped_cycles == 2


@pytest.mark.parametrize(
    "fault",
    [
        "orders",
        "leaving",
        "quarantined",
        "risk_ladder",
        "universe_update",
        "registry",
        "construction",
        "dry_run",
        "earlier",
        "future",
        "old_bar",
        "late",
        "phase",
    ],
)
def test_restart_metadata_requires_completed_witness_and_valid_event(fault: str) -> None:
    rows = _rows()
    event = _restart_metadata(rows[30])
    if fault in ("orders", "leaving", "quarantined"):
        event[fault] = [{"symbol": "BTCUSDT"}]
    elif fault == "risk_ladder":
        event[fault] = {"acting": True}
    elif fault == "universe_update":
        event[fault] = {"adopted": True}
    elif fault in ("registry", "construction"):
        event[fault] = "changed"
    elif fault == "dry_run":
        event[fault] = True
    elif fault == "earlier":
        event["at"] = rows[29]["at"]
    elif fault == "future":
        event["at"] = (START + timedelta(days=8)).isoformat()
    elif fault == "old_bar":
        event["bar_open_ms"] = rows[29]["bar_open_ms"]
    elif fault == "late":
        event["at"] = (datetime.fromisoformat(rows[30]["at"]) + timedelta(hours=1)).isoformat()
    else:
        event["phase"] = "OK"
    assert not _observe([*rows[:31], event, *rows[31:]]).passes


@pytest.mark.parametrize("reason", [ALREADY_REBALANCED_REASON, MISSED_REBALANCE_REASON])
def test_restart_metadata_cannot_replace_an_unexecuted_cycle(reason: str) -> None:
    rows = _rows()
    rows[30].update(phase="SKIPPED", reason=reason)
    assert not _observe(rows).passes


def test_restart_metadata_does_not_extend_freshness_or_observation_duration() -> None:
    rows = _rows(167)
    event = _restart_metadata(rows[-1])
    assert not _observe([*rows, event], now=START + timedelta(days=7)).passes
    assert not _observe([*rows, event], now=START + timedelta(hours=168, minutes=30)).passes


def test_restart_metadata_after_error_is_not_a_completed_cycle_witness() -> None:
    rows = _rows()
    rows[30]["phase"] = "ERROR"
    assert not _observe([*rows[:31], _restart_metadata(rows[30]), *rows[31:]]).passes
