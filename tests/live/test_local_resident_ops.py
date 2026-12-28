import json
import runpy
from datetime import UTC, datetime
from pathlib import Path

import pytest

ops = runpy.run_path(str(Path(__file__).resolve().parents[2] / "deploy/resident_ops.py"))


def test_risk(tmp_path):
    now = datetime.now(UTC)
    for f, x in [
        ("heartbeat", {"at": now.isoformat(), "phase": "OK", "dry_run": False}),
        (
            "resident-monitor",
            {
                "phase": "MONITORING",
                "risk": "MAINNET_DAILY_LOSS_LIMIT",
                "positions": 0,
                "checked_ms": now.timestamp() * 1000,
            },
        ),
        ("state", {"venue_host": "fapi.binance.com", "continuous_budget_digest": "verified"}),
    ]:
        (tmp_path / (f + ".json")).write_text(json.dumps(x))
    assert any("MAINNET_DAILY_LOSS_LIMIT" in p for p in ops["issues"](tmp_path, True, now, {}))


@pytest.mark.parametrize("mode", ["running", "bad_hash", "stopped", "repeat", "throttle", "failure", "wrong_identity"])
def test_stop_review(mode, tmp_path):
    import hashlib

    now = datetime.now(UTC)
    script = tmp_path / "deploy/resident_recovery.py"
    script.parent.mkdir()
    script.write_text("fixture")
    (script.parent / "operations.json").write_text(
        json.dumps(
            {
                "files": {
                    "deploy/resident_recovery.py": "wrong"
                    if mode == "bad_hash"
                    else hashlib.sha256(script.read_bytes()).hexdigest()
                }
            }
        )
    )
    folder = tmp_path / ops["STATE"]
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(
        json.dumps(
            {
                "day": "2026-12-28",
                "last_bar_ms": int(now.timestamp() * 1000) - 7200000,
                "mainnet_pilot_stop": "RESIDENT_MONITOR_UNVERIFIED",
                "mainnet_order_intent": {},
            }
        )
    )
    (folder / "resident-monitor.json").write_text(
        json.dumps(
            {"phase": "ERROR", "checked_ms": 123, "runtime_build": "old" if mode == "wrong_identity" else "test"}
        )
    )
    (folder / "cycles.jsonl").write_text("")
    (folder / "KILL_SWITCH").touch()
    launched = []

    def run(*args, **kw):
        launched.append((args, kw))
        if mode == "failure":
            raise TimeoutError
        if mode == "throttle":
            return {"matched": False, "requires_human": True, "unverified": "rate_limit"}
        return {"matched": True, "requires_human": True}

    for _i in range(2):
        result = ops["review"](tmp_path, mode == "running", now, {"runtime_build": "test"}, run)
    if mode in ("running", "bad_hash", "wrong_identity"):
        assert not launched
    else:
        assert len(launched) == 1 and result["requires_human"]
        assert result.get("matched") == (mode not in ("failure", "throttle"))
        assert (folder / "KILL_SWITCH").exists()
        assert (tmp_path / "logs/stop-review.json").exists()


def test_local_only():
    assert "pulse" not in ops and "ping" not in ops
    assert "monitor-url" not in (Path(__file__).resolve().parents[2] / "deploy/resident_ops.py").read_text()
