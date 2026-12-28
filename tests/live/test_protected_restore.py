import json

import pytest

from beidou_live.backup import BackupRefused, stage_restore, write_backup


def record(tmp_path):
    d = tmp_path / "record"
    d.mkdir()
    (d / "cycles.jsonl").write_text('{"bar_open_ms":1,"contributions":{}}\n')
    (d / "trades.jsonl").write_text('{"status":"FILLED"}\n')
    (d / "state.json").write_text(
        json.dumps(
            {
                "last_income_ms": 4,
                "last_bar_ms": 1,
                "cycles": 1,
                "venue_host": "continuous.invalid",
                "continuous_freeze": "PAPER_PROFIT_CAP_FREEZE",
            }
        )
    )
    return d


def test_keep_pending_stop_and_kill_not_lock(tmp_path):
    d = record(tmp_path)
    (d / "KILL_SWITCH").write_text("paused")
    (d / ".writer.lock").write_text("local only")
    row = {"symbol": "ETHUSDT", "side": "BUY", "trigger": "100", "client_id": "bdsl-example"}
    (d / "stop-journal.json").write_text(json.dumps({"before": [], "after": [row]}))
    stage = stage_restore(write_backup(d, tmp_path / "backup"), tmp_path)
    assert stage.pending_protection and stage.stop_latched
    assert (stage.directory / "KILL_SWITCH").read_text() == "paused"
    assert not (stage.directory / ".writer.lock").exists()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {},
        {"before": [], "after": [{}]},
        {"before": [], "after": [{"symbol": "X", "trigger": "NaN", "side": "BUY", "client_id": "bdsl-x"}]},
    ],
)
def test_refuse_missing_or_invalid_protection(tmp_path, invalid):
    d = record(tmp_path)
    if invalid is not None:
        (d / "stop-journal.json").write_text(json.dumps(invalid))
    with pytest.raises(BackupRefused, match="protection"):
        stage_restore(write_backup(d, tmp_path / "backup"), tmp_path)
    assert not list(tmp_path.glob("beidou-restore-*"))
