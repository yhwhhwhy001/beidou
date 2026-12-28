import json
import os
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

dispatch = runpy.run_path(str(Path(__file__).resolve().parents[2] / "deploy/resident_ops.py"))["dispatch"]
SYMBOL = "巡检风险限制 MAINNET_SYMBOL_LIMIT"


def test_symbol_limit_flapping_keeps_the_original_deadline():
    start = datetime.now(UTC)
    previous = {}
    notices = []
    for seconds, problems in [(0, [SYMBOL]), (60, []), (120, []), (180, [SYMBOL]), (1799, [SYMBOL]), (1800, [SYMBOL])]:
        result = dispatch(
            problems, previous, start + timedelta(seconds=seconds), lambda text: notices.append(text) or True
        )
        assert result["sent"] == (seconds in (0, 1800))
        previous = json.loads(json.dumps({"problems": problems, **result}))
    assert len(notices) == 2
    assert all("单币" in text and "MAINNET_SYMBOL_LIMIT" in text for text in notices)


@pytest.mark.parametrize(
    "urgent", ["实盘进程已退出或未运行", "保护单变更尚未确认", "巡检风险限制 MAINNET_DAILY_LOSS_LIMIT"]
)
def test_urgent_findings_still_page_and_rearm_immediately(urgent):
    now = datetime.now(UTC)
    previous = {"problems": [SYMBOL], "next": now.timestamp() + 1600, "sent": False}
    for problems in ([SYMBOL, urgent], [], [SYMBOL, urgent]):
        result = dispatch(problems, previous, now, lambda text: urgent in text)
        assert result["sent"] == bool(problems)
        previous = {"problems": problems, **result}


@pytest.mark.parametrize("deadline", [0, None, "bad", float("inf"), 1801])
def test_bad_receipt_or_failed_delivery_cannot_silence_a_retry(deadline):
    now = datetime.now(UTC)
    if isinstance(deadline, int):
        deadline += now.timestamp()
    previous = {"problems": [SYMBOL], "next": deadline}
    failed = dispatch([SYMBOL], previous, now, lambda text: False)
    assert not failed["sent"] and not failed["next"]
    assert dispatch([SYMBOL], {"problems": [SYMBOL], **failed}, now, lambda text: True)["sent"]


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
