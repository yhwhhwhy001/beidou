"""Independent local checks for a single Beidou release. No exchange client or service control."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from beidou_live.alerts import LARK_HOSTS, WebhookAlerts
from beidou_live.backup import BACKUP_KEEP, stage_restore, write_backup
from beidou_live.config import load_profile
from beidou_live.construction import runtime_profile_digest, runtime_source_digest

PROFILE = "config/live.mainnet.equity.yaml"
STATE = ".beidou/live-mainnet"
REPORTS = ".beidou/reports-mainnet"
LOOP = "com.beidou.live-mainnet"
JOBS = {"watch": "com.beidou.mainnet-check", "daily": "com.beidou.mainnet-daily"}
ROOT = Path(__file__).resolve().parents[1]
RISK_LABELS = {
    code: "巡检风险限制 " + code
    for code in ("MAINNET_DAILY_LOSS_LIMIT", "MAINNET_SYMBOL_LIMIT", "RESIDENT_APPROVAL_ENDING")
}
SYMBOL_LIMIT = RISK_LABELS["MAINNET_SYMBOL_LIMIT"]
REMINDER_SECONDS = 1800


def read(path):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(json.dumps(data, ensure_ascii=False, default=str).encode() + b"\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def verify_root(root):
    meta = read(root / "release.json")
    if meta["release"] != root.name or root != Path(sys.prefix).resolve().parent:
        raise ValueError("release mismatch")
    for name, digest in meta["inputs"].items():
        if sha(root / name) != digest:
            raise ValueError("release input mismatch")
    if any(sha(root / f) != h for f, h in read(root / "deploy/operations.json")["files"].items()):
        raise ValueError("monitor input mismatch")
    profile = load_profile(root / PROFILE)
    if profile.get("profile") != "mainnet" or profile.get("paths") != {"state_dir": STATE, "reports_dir": REPORTS}:
        raise ValueError("paths mismatch")
    for rel in (STATE, REPORTS, "logs"):
        path = root / rel
        if not path.is_dir() or path.resolve() != path:
            raise ValueError("invalid directory")
    build = runtime_source_digest()
    if build != read(root / "deploy/operations.json")["runtime_build"]:
        raise ValueError("build mismatch")
    return {"runtime_build": build, "runtime_profile": runtime_profile_digest(profile, root)}


def issues(folder, running, now, identity):
    problems = []
    if not running:
        problems.append("实盘进程已退出或未运行")
    if (folder / "KILL_SWITCH").exists():
        problems.append("停机锁已触发")
    if not (folder / "state.json").is_file():
        return [*problems, "没有可核验的独立账本"]
    state = read(folder / "state.json")
    if state.get("venue_host") != "fapi.binance.com" or not state.get("continuous_budget_digest"):
        problems.append("账户环境或连续预算记录异常")
    if state.get("mainnet_pilot_stop"):
        problems.append("交易程序已锁停")
    if state.get("mainnet_order_intent"):
        problems.append("订单回执待核实，可能存在无保护仓位")
    protected = []
    book_path = folder / "stop-journal.json"
    if book_path.is_file():
        book = read(book_path)
        if not isinstance(book.get("before"), list) or book["before"] != book.get("after"):
            problems.append("保护单变更尚未确认")
        else:
            protected = book["after"]
            if (
                len({r.get("symbol") for r in protected}) != len(protected)
                or len({r.get("client_id") for r in protected}) != len(protected)
                or any(
                    not r.get("symbol")
                    or not str(r.get("client_id")).startswith("bdsl-")
                    or r.get("side") not in {"BUY", "SELL"}
                    or not (math.isfinite(float(r["trigger"])) and float(r["trigger"]) > 0)
                    for r in protected
                )
            ):
                problems.append("保护记录不完整或重复")
    elif (folder / "trades.jsonl").is_file():
        problems.append("有成交日志但缺少保护记录")
    hb = read(folder / "heartbeat.json")
    age = (now - datetime.fromisoformat(hb["at"])).total_seconds()
    if hb.get("phase") not in ("OK", "STARTED", "SKIPPED") or not -15 <= age <= 4200:
        problems.append("小时心跳异常或超时")
    if "dry_run" not in hb or any(k not in hb for k in identity):
        problems.append("小时心跳缺少运行模式或版本信息，无法核实")
    elif hb.get("dry_run") is not False or any(hb.get(k) != v for k, v in identity.items()):
        problems.append("实盘模式、版本或配置不一致")
    monitor = folder / "resident-monitor.json"
    if not monitor.exists() and hb.get("phase") == "STARTED" and -15 <= age < 180:
        return problems
    # Downtime rows may replace STARTED before the first scheduled sample.
    # Grace is tied to the actual restart, never to the most recent skipped bar.
    if (
        running
        and not problems
        and not monitor.exists()
        and hb.get("phase") == "SKIPPED"
        and state.get("restarted_at")
        and not book_path.exists()
        and not (folder / "trades.jsonl").exists()
    ):
        restart_age = (now - datetime.fromisoformat(state["restarted_at"])).total_seconds()
        if 0 <= age <= restart_age < 180:
            return problems
    if not monitor.is_file():
        return [*problems, "缺少分钟巡检记录"]
    sample = read(monitor)
    if sample.get("phase") != "MONITORING" or not -15 <= now.timestamp() - sample["checked_ms"] / 1000 <= 180:
        problems.append("分钟巡检异常或超过三分钟")
    if any(k not in sample for k in identity):
        problems.append("分钟巡检版本信息缺失，无法核实")
    elif any(sample.get(k) != v for k, v in identity.items()):
        problems.append("分钟巡检版本不符")
    if sample.get("risk"):
        code = sample["risk"]
        problems.append(RISK_LABELS.get(code, "巡检风险限制 请核对本机风险记录"))
    count = sample.get("positions")
    # Compare only a completed snapshot, never a transient mid-batch journal.
    stable = not book_path.exists() or book_path.stat().st_mtime * 1000 <= sample["checked_ms"]
    if type(count) is not int or count < 0:
        problems.append("分钟巡检无有效仓位数，无法确认保护覆盖")
    elif stable and count != len(protected):
        problems.append("分钟巡检仓位数与已确认保护数未对齐")
    return problems


def backup_verified(folder, target, now):
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.resolve() != target or any(p.is_symlink() for p in folder.iterdir()):
        raise ValueError("unsafe backup path")
    with tempfile.TemporaryDirectory(dir=target) as d:
        work = Path(d)
        tmp = write_backup(folder, work, now=now)
        staged = stage_restore(tmp, work)
        if (staged.directory / ".writer.lock").exists():
            raise ValueError("lock copied")
        dest = target / tmp.name
        if dest.exists():
            raise FileExistsError("backup name reused")
        os.replace(tmp, dest)
    for old in sorted(target.glob("live-*.tar.gz"))[:-BACKUP_KEEP]:
        old.unlink()
    return dest


def report(root, folder, out):
    # Explicit --state-dir disables CLI notifications. Only the watcher can notify.
    args = [
        sys.executable,
        "-IB",
        "-m",
        "beidou_cli",
        "report",
        "daily",
        "--profile",
        PROFILE,
        "--state-dir",
        str(folder),
        "--data-root",
        str(root / ".beidou/data"),
        "--out",
        str(out),
    ]
    proc = subprocess.run(
        args,
        cwd=root,
        env={"PATH": "/bin:/usr/bin", "HOME": str(Path.home()), "VECLIB_MAXIMUM_THREADS": "1"},
        capture_output=True,
        timeout=180,
    )
    if proc.returncode:
        raise RuntimeError("daily report failed")
    daily = max(out.glob("????-??-??.json"), key=lambda p: p.stat().st_mtime_ns)
    result = read(daily)
    if not daily.with_suffix(".md").is_file() or result["day"] != daily.stem:
        raise ValueError("bad report")
    from beidou_live.reports import daily_alerts

    alerts, notices = daily_alerts(result)
    return daily, alerts, notices


def maintenance(root, folder, backups, now):
    # Independent jobs. A broken report must not prevent a ledger backup, or vice versa.
    problems = []
    status = {}
    if not (folder / "cycles.jsonl").is_file():
        return ["暂无已完成交易周期，无法执行日报与备份"], status
    try:
        path = backup_verified(folder, backups, now)
        status["backup"] = path.name
    except Exception as e:
        problems.append("实盘备份或恢复校验失败 " + type(e).__name__)
    try:
        daily, alerts, notices = report(root, folder, root / REPORTS / "daily")
        status.update(report=daily.name, alerts=len(alerts), notices=len(notices))
        if alerts or notices:
            problems.append(f"实盘日报有 {len(alerts)} 项告警、{len(notices)} 项提示，请核对独立日报")
    except Exception as e:
        problems.append("实盘日报生成失败 " + type(e).__name__)
    return problems, status


def launch_jobs():
    rows = subprocess.check_output(["/bin/launchctl", "list"], text=True, timeout=10)
    return {r[2]: int(r[0]) for line in rows.splitlines() if len(r := line.split()) == 3 and r[0].isdigit()}


def dispatch(problems, previous, now, sender):
    # Mark prices can cross the single-symbol limit back and forth every minute.
    # Carry only that standalone receipt through clean checks. Never extend its
    # deadline on a duplicate or apply it to a changed or escalated finding.
    timestamp = now.timestamp()
    last = previous.get("problems")
    deadline = previous.get("next") if last else previous.get("symbol_limit_next")
    valid = isinstance(deadline, (int, float)) and timestamp < deadline <= timestamp + REMINDER_SECONDS
    symbol_receipt = valid and last in ([], [SYMBOL_LIMIT])
    if not problems:
        if symbol_receipt:
            return {"sent": False, "next": 0, "symbol_limit_next": deadline}
        return {"sent": False, "next": 0}
    if (valid and last == problems) or (symbol_receipt and problems == [SYMBOL_LIMIT]):
        return {"sent": False, "next": deadline}
    if problems == [SYMBOL_LIMIT]:
        text = "单币敞口超过权益的 15%（MAINNET_SYMBOL_LIMIT）。超限时限制增仓，允许减仓和退出。请核对持仓和保护单。"
    else:
        text = "；".join(problems) + "。请核对币安持仓、普通单和条件单。停机不会自动平仓。"
    delivered = sender("北斗实盘巡检提醒。" + text)
    return {"sent": bool(delivered), "next": timestamp + REMINDER_SECONDS if delivered else 0}


def send_lark(text):
    url = os.environ.get("BEIDOU_ALERTS_WEBHOOK_URL", "")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in LARK_HOSTS or parsed.username:
        return False
    return asyncio.run(WebhookAlerts(url, timeout=5, label="实盘").send(text, force=True))


def notification_settings():
    # Read only literal webhook exports. Never source shell code or use a trading key.
    path = Path.home() / "Library/Application Support/beidou/env.sh"
    if not path.is_file():
        path = Path.home() / ".zshrc"
    if not path.is_file():
        return
    names = ("BEIDOU_ALERTS_WEBHOOK_URL", "BEIDOU_ALERTS_WEBHOOK_URL_2")
    for line in path.read_text().splitlines():
        for name in names:
            if not line.strip().startswith("export " + name + "="):
                continue
            words = shlex.split(line, comments=True)
            if len(words) == 2 and words[1].startswith(name + "="):
                os.environ[name] = words[1].split("=", 1)[1]


def read_only_child(root, script):
    p = subprocess.run(
        [sys.executable, "-IB", str(script), "stopped-review"],
        timeout=36,
        cwd=root,
        check=True,
        capture_output=True,
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
    )
    result = json.loads(p.stdout)
    if result.get("requires_human") is not True or type(result.get("matched")) is not bool:
        raise ValueError("review format")
    return result


def review(root, running, now, identity, run=read_only_child):
    if running:
        return None
    folder = root / STATE
    dest = root / "logs/stop-review.json"
    script = root / "deploy/resident_recovery.py"
    if (
        script.is_symlink()
        or not script.is_file()
        or read(root / "deploy/operations.json")["files"].get("deploy/resident_recovery.py") != sha(script)
    ):
        return {"requires_human": True, "matched": False, "unverified": "review_hash"}
    sample = read(folder / "resident-monitor.json") if (folder / "resident-monitor.json").exists() else {}
    if any(sample.get(k) != v for k, v in identity.items()):
        return {"requires_human": True, "matched": False, "unverified": "monitor_identity"}
    state = read(folder / "state.json")
    incident = hashlib.sha256(
        json.dumps(
            [root.name, sample.get("checked_ms"), state.get("restarted_at"), state.get("mainnet_pilot_stop")]
        ).encode()
    ).hexdigest()[:16]
    previous = read(dest) if dest.exists() else {}
    if previous.get("incident") == incident and previous["retry_at"] > now.timestamp():
        return previous
    if previous.get("incident") == incident and previous.get("blocked"):
        return previous
    last_ok = (
        sample.get("diagnostics", {}).get("previous_verified_ms")
        if sample.get("phase") == "ERROR"
        else sample.get("checked_ms")
    )
    late = (
        max(0, (int(now.timestamp() * 1000) - state["last_bar_ms"]) // 3600000 - 1)
        if state.get("last_bar_ms")
        else None
    )
    review = {
        "at": now.isoformat(),
        "incident": incident,
        "last_verified_ms": last_ok,
        "hours_since_completed_bar": late,
        "stopped_reason": state.get("mainnet_pilot_stop"),
        "intent_pending": bool(state.get("mainnet_order_intent")),
        "locked": (folder / "KILL_SWITCH").exists(),
        "requires_human": True,
        "matched": False,
        "approval": "manual_review_required",
        "trading_authorized": False,
    }
    try:
        review.update(run(root, script))
    except Exception as exc:
        review["unverified"] = type(exc).__name__
    # Limit failed probes. Never auto-retry a venue refusal or persistent permission failure.
    review["blocked"] = review.get("unverified") in (
        "rate_limit",
        "request-refused",
        "readonly-scope",
        "readonly-unavailable",
    )
    review["retry_at"] = now.timestamp() + (900 if "unverified" not in review else 55)
    atomic(dest, review)
    with (root / "logs" / "stop-review-history.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(review, ensure_ascii=False) + "\n")
    return review


def save_event(root, mode, result):
    atomic(root / "logs" / ("ops-" + mode + ".json"), result)
    with (root / "logs" / ("ops-" + mode + "-history.jsonl")).open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")


def main(mode):
    os.umask(0o077)
    if mode == "inspect":
        # Deliberately does not consult credentials, register, notify or write ledgers.
        verify_root(ROOT)
        print(json.dumps({"release": ROOT.name, "state": STATE, "profile": PROFILE, "automatic_start": False}))
        return 0
    jobs = launch_jobs()
    if mode not in JOBS or jobs.get(JOBS[mode]) != os.getpid():
        return 78
    now = datetime.now(UTC)
    log = ROOT / "logs" / ("ops-" + mode + ".json")
    try:
        previous = read(log)
    except (OSError, ValueError):
        previous = {}
    extra = {}
    verified = False
    try:
        notification_settings()
        identity = verify_root(ROOT)
        folder = ROOT / STATE
        if mode == "watch":
            problems = issues(folder, LOOP in jobs, now, identity)
            verified = True
        else:
            problems, extra = maintenance(ROOT, folder, ROOT.parent.parent / "backup-mainnet" / ROOT.name, now)
    except Exception as e:
        problems = ["独立巡检无法确认版本或账本 " + type(e).__name__]
    try:
        delivery = dispatch(problems, previous, now, send_lark)
    except Exception:
        delivery = {"sent": False, "next": 0}
    event = {"at": now.isoformat(), "problems": problems, **delivery, **extra}
    save_event(ROOT, mode, event)
    if mode == "watch" and verified and LOOP not in jobs:
        # The urgent alert is sent first. A stopped review never delays it or restarts trading.
        try:
            outcome = review(ROOT, LOOP in launch_jobs(), now, identity)
            if outcome:
                event["review"] = {k: outcome.get(k) for k in ("incident", "matched", "unverified", "requires_human")}
                atomic(log, event)
        except Exception as exc:
            atomic(
                log, {**event, "review": {"matched": False, "requires_human": True, "unverified": type(exc).__name__}}
            )
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
