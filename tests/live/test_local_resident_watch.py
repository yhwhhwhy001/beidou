import json
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ops = runpy.run_path(str(Path(__file__).resolve().parents[2] / "deploy/resident_ops.py"))
now = datetime.now(UTC)
identity = {"runtime_build": "test", "runtime_profile": "fixture"}


@pytest.mark.parametrize(
    "case",
    [
        "restarted",
        "no_pid",
        "old",
        "startup_no_timestamp",
        "latched",
        "intent",
        "trade",
        "stop",
        "wrong_code",
        "missing_monitor_after_ok",
        "monitor_failed",
    ],
)
def test_first_sample(tmp_path, case):
    def put(name, row):
        (tmp_path / name).write_text(json.dumps(row))

    state = {
        "venue_host": "fapi.binance.com",
        "continuous_budget_digest": "present",
        "restarted_at": (now - timedelta(seconds=59)).isoformat(),
    }
    if case == "old":
        state["restarted_at"] = (now - timedelta(seconds=185)).isoformat()
    if case == "startup_no_timestamp":
        state.pop("restarted_at")
    if case == "latched":
        (tmp_path / "KILL_SWITCH").touch()
    if case == "intent":
        state["mainnet_order_intent"] = {"id": "pending"}
    if case == "trade":
        (tmp_path / "trades.jsonl").touch()
    if case == "stop":
        put("stop-journal.json", {"before": [], "after": []})
    if case == "monitor_failed":
        put("resident-monitor.json", dict(identity, phase="ERROR", checked_ms=now.timestamp() * 1000))
    put("state.json", state)
    hb = dict(
        identity,
        dry_run=False,
        phase="OK" if case == "missing_monitor_after_ok" else "SKIPPED",
        at=(now - timedelta(seconds=52)).isoformat(),
    )
    if case == "wrong_code":
        hb["runtime_build"] = "other"
    put("heartbeat.json", hb)
    assert bool(ops["issues"](tmp_path, case != "no_pid", now, identity)) == (case != "restarted")
