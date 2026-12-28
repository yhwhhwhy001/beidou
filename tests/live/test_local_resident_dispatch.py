import json
import os
import runpy
from pathlib import Path

import pytest


@pytest.mark.parametrize("case", ["stopped", "clean", "host_down", "hash_error", "pause"])
def test_flow(case, tmp_path, monkeypatch):
    ops = runpy.run_path(str(Path(__file__).resolve().parents[2] / "deploy/resident_ops.py"))["main"]
    g = ops.__globals__
    folder = tmp_path / g["STATE"]
    folder.mkdir(parents=True)
    (tmp_path / "logs").mkdir()
    (folder / "resident-monitor.json").write_text("{}")
    steps = []

    def jobs():
        if case == "host_down":
            return {}
        return {g["JOBS"]["watch"]: os.getpid(), **({} if case == "stopped" else {g["LOOP"]: 123})}

    def verify(root):
        if case == "hash_error":
            raise ValueError("fixture")
        return {}

    def notification(text):
        steps.append("notice")
        return True

    def worker(root, running, now, identity):
        assert not running
        steps.append("review")
        return {"requires_human": True, "matched": False}

    for name, fn in {
        "ROOT": tmp_path,
        "launch_jobs": jobs,
        "verify_root": verify,
        "notification_settings": lambda: None,
        "issues": lambda *args: [] if case == "clean" else ["alarm"],
        "send_lark": notification,
        "review": worker,
    }.items():
        monkeypatch.setitem(g, name, fn)
    status = ops("watch")
    if case == "host_down":
        assert status == 78 and not steps
        return
    assert status == int(case != "clean")
    assert steps == {"clean": [], "stopped": ["notice", "review"], "pause": ["notice"], "hash_error": ["notice"]}[case]
    log = tmp_path / "logs/ops-watch-history.jsonl"
    assert len(log.read_text().splitlines()) == 1
    assert json.loads(log.read_text())["sent"] == (case != "clean")
