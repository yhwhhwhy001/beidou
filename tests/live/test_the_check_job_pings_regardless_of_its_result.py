"""The hourly check pings the off-host dead-man whatever its checks found (WP-R1, D-P4 reopened 2026-09-28).

The ping says THE CHECK JOB IS ALIVE, not that everything passed: results still leave through `notify`
and the exit code, and on 2026-09-28 this job carried a report FAIL every hour.  A ping gated on
`$failed` would have the service report the check as dead for as long as any check fails, and teach the
operator to ignore the one page that says the host itself is gone.

Two halves, because each misses what the other sees.  The text half pins the shape: the ping is the last
statement before `exit "$failed"`, at top level, and nothing before it can leave the script early.  The
stub half runs the real script under `/bin/bash` - 3.2 on the Mac, where launchd runs it - once with
every `beidou` call passing and once with every one failing, and counts what a local server receives.
"""

from __future__ import annotations

import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "deploy" / "run_check.sh"
PING_OPENS = 'if [ -n "${BEIDOU_DEADMAN_CHECK_URL:-}" ]; then'
TOKEN = "check-token-that-must-stay-off-argv"


def _code(lines: list[str]) -> list[str]:
    return [line for line in lines if line.strip() and not line.lstrip().startswith("#")]


def test_the_ping_is_the_last_statement_before_the_exit_and_behind_no_result() -> None:
    lines = CHECK.read_text(encoding="utf-8").splitlines()
    assert _code(lines)[-1] == 'exit "$failed"', "run_check.sh no longer ends by exiting with its checks' result"
    # Exact and at column 0: not indented under a branch, and not behind a `[ "$failed" … ] &&` guard.
    assert PING_OPENS in lines, "the dead-man ping is gone, or no longer opens the way this test reads it"
    opens = lines.index(PING_OPENS)
    closes = lines.index("fi", opens)
    assert not [line for line in lines[opens : closes + 1] if re.search(r"\$\{?failed\b", line)], "it reads the result"
    # Only `exit "$failed"` follows, and it is the script's last statement, so no `if`, loop or function
    # can enclose the ping: whatever opened it would have to close after the exit.
    assert _code(lines[closes + 1 :]) == ['exit "$failed"']
    # And nothing before it leaves early.  `cd "$REPO" || exit 78` is the one exit allowed: a job that
    # cannot reach its repo cannot check anything, and its silence is what should page.  `set -e` would
    # turn any failing command into another way out - the failure mode FM-PR1 named.
    before = _code(lines[:opens])
    assert [line for line in before if re.search(r"(^|[\s;&|])exit(\s|$)", line)] == ['cd "$REPO" || exit 78']
    assert not [line for line in before if re.match(r"\s*set\s+-[a-z]*e", line)], "errexit would skip the ping"


class _Service(BaseHTTPRequestHandler):
    hits: list[str]

    def do_GET(self) -> None:
        type(self).hits.append(self.path)
        self.send_response(404 if "unknown" in self.path else 200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


class _LocalServer(HTTPServer):
    def server_bind(self) -> None:
        """`HTTPServer.server_bind` calls `socket.getfqdn`, a reverse lookup measured at 35 s on the Mac."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", int(self.server_address[1])


@pytest.fixture
def service() -> Iterator[tuple[str, list[str]]]:
    handler = type("Service", (_Service,), {"hits": []})
    server = _LocalServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler.hits
    finally:
        server.shutdown()
        server.server_close()


def _run(
    tmp_path: Path,
    *,
    beidou_exit: int,
    url: str | None,
    beidou_script: str | None = None,
    paper_output: str | None = None,
    cumulative: bool = False,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """The real run_check.sh in a fake repo: every `beidou` call exits `beidou_exit`, curl logs its argv.

    HOME is a scratch directory, so the script finds no `~/.zshrc` to eval and no env.sh to source: the
    only channel it can reach is the one handed to it here.
    """
    run = tmp_path / f"run-{beidou_exit}-{'url' if url else 'none'}-{len(list(tmp_path.iterdir()))}"
    repo, home, fake_bin = run / "repo", run / "home", run / "bin"
    for directory in (repo / "deploy", repo / ".venv" / "bin", home, fake_bin):
        directory.mkdir(parents=True)
    shutil.copy(CHECK, repo / "deploy" / "run_check.sh")
    if paper_output is not None:
        paper = repo / ".beidou" / "paper-l3"
        paper.mkdir(parents=True)
        (paper / "cycles.jsonl").touch()
        if cumulative:
            (paper / "observation-cumulative.json").touch()
        beidou_script = f"""#!/bin/sh
if [ "$1 $2" = 'live soak' ]; then
  cat <<'PAPER_OUTPUT'
{paper_output}
PAPER_OUTPUT
  exit 1
fi
exit 0
"""
    stubs = {
        repo / ".venv" / "bin" / "beidou": beidou_script or f'#!/bin/sh\necho "stub beidou $*"\nexit {beidou_exit}\n',
        repo / ".venv" / "bin" / "python": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n',
        fake_bin / "sleep": '#!/bin/sh\necho "waiting $1 seconds before retry" >&2\n',
    }
    real_curl = shutil.which("curl")
    assert real_curl, "curl is what the job pings with"
    argv_log = run / "curl-argv.log"
    stubs[fake_bin / "curl"] = f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{argv_log}"\nexec "{real_curl}" "$@"\n'
    for path, text in stubs.items():
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    proxies = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    env = {
        key: value for key, value in os.environ.items() if key.lower() not in proxies and not key.startswith("BEIDOU_")
    }
    env.update(HOME=str(home), PATH=f"{fake_bin}{os.pathsep}{env.get('PATH', '')}", NO_PROXY="127.0.0.1")
    if url:
        env["BEIDOU_DEADMAN_CHECK_URL"] = url
    result = subprocess.run(
        ["/bin/bash", str(repo / "deploy" / "run_check.sh")],
        env=env,
        cwd=run,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return result, argv_log.read_text(encoding="utf-8") if argv_log.exists() else ""


@pytest.mark.parametrize("beidou_exit", [0, 1], ids=["checks-pass", "checks-fail"])
def test_the_check_job_pings_regardless_of_its_result(
    tmp_path: Path, service: tuple[str, list[str]], beidou_exit: int
) -> None:
    base, hits = service
    url = f"{base}/ping/{TOKEN}"

    result, argv = _run(tmp_path, beidou_exit=beidou_exit, url=url)

    assert result.returncode == beidou_exit, (
        f"the ping must not change the job's result:\n{result.stdout}{result.stderr}"
    )
    assert hits == [f"/ping/{TOKEN}"], f"one ping per run, whatever the checks said; got {hits}"
    if beidou_exit:
        assert "FAIL status" in result.stdout, "precondition: this run really took the failure branch"
    assert argv, "precondition: the logging curl stub was the curl that ran"
    assert TOKEN not in argv, "the URL was on curl's argv, where every user on the machine reads it through `ps`"
    assert TOKEN not in result.stdout + result.stderr


def test_no_url_means_no_ping_and_no_curl(tmp_path: Path, service: tuple[str, list[str]]) -> None:
    _, hits = service

    result, argv = _run(tmp_path, beidou_exit=0, url=None)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hits == [] and argv == ""


def test_a_refused_ping_is_logged_without_its_url_and_changes_nothing(
    tmp_path: Path, service: tuple[str, list[str]]
) -> None:
    """healthchecks.io answers 404 for a check it does not know - a mistyped export, say."""
    base, hits = service
    url = f"{base}/unknown/{TOKEN}"

    result, _ = _run(tmp_path, beidou_exit=0, url=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert hits == [f"/unknown/{TOKEN}"]
    assert "dead-man ping failed" in result.stdout
    assert TOKEN not in result.stdout + result.stderr


def test_verify_json_stays_readable_with_network_diagnostics(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        beidou_exit=0,
        url=None,
        beidou_script="""#!/bin/sh
echo "network attempt fixture" >&2
echo '{"max_contribution_diff": 0.0}'
""",
    )
    assert result.returncode == 0
    assert "ok   verify (max_contribution_diff 0.0)" in result.stdout
    assert "network attempt fixture" in result.stderr
    assert "max_contribution_diff ?" not in result.stdout


@pytest.mark.parametrize(
    ("first_error", "still_unavailable", "expected_attempts", "expected_exit"),
    [
        ("复算行情读取失败（ConnectError）", False, 2, 0),
        ("复算行情读取失败（ConnectError）", True, 2, 1),
        ("模型已无法复现上一周期的 contributions", False, 1, 1),
        ("复算行情读取失败（HTTP 429）", False, 1, 1),
    ],
    ids=[
        "recovers-after-transport-failure",
        "persistent-transport-failure-pages",
        "model-mismatch-pages-immediately",
        "rate-limit-uses-http-client-policy",
    ],
)
def test_verify_retries_only_transient_market_data_failures(
    tmp_path: Path, first_error: str, still_unavailable: bool, expected_attempts: int, expected_exit: int
) -> None:
    result, _ = _run(
        tmp_path,
        beidou_exit=0,
        url=None,
        beidou_script=f"""#!/bin/sh
if [ "$1 $2" != 'live verify' ]; then
  exit 0
fi
echo 'verify attempt' >&2
if [ ! -e verify-attempted ] || [ '{int(still_unavailable)}' = 1 ]; then
  touch verify-attempted
  echo 'verbose network diagnostic' >&2
  echo 'Error: {first_error}' >&2
  exit 1
fi
echo '{{"max_contribution_diff": 0.0}}'
""",
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
    assert result.stderr.count("verify attempt") == expected_attempts
    assert ("waiting 45 seconds before retry" in result.stderr) == (expected_attempts == 2)
    assert ("FAIL verify:" in result.stdout) == bool(expected_exit)
    assert "verbose network diagnostic" in result.stderr
    assert "verbose network diagnostic" not in result.stdout
    assert ("重试后通过" in result.stdout) == (expected_exit == 0)


@pytest.mark.parametrize(
    ("cumulative", "observation", "wallet", "expected_failure"),
    [
        (False, "", True, ""),
        (True, "", True, ""),
        (True, "事务链     BROKEN", True, "事务链"),
        (True, "  ! ERROR cycle decided something: 2026-12-15", True, "ERROR cycle"),
        (False, "", False, "钱包"),
        (False, "Traceback: process interrupted", True, "中断"),
    ],
    ids=[
        "legacy-round-awaiting-time",
        "historical-chain-does-not-fail-active-round",
        "active-round-transaction-chain-broken",
        "error-cycle-acted",
        "wallet-readback-missing",
        "reader-crashed-after-printing",
    ],
)
def test_paper_monitor_distinguishes_pending_observation_from_failure(
    tmp_path: Path, cumulative: bool, observation: str, wallet: bool, expected_failure: str
) -> None:
    history = "soak     73 cycles, 2.99/7 days\nL3 判据     FAIL\n事务链     BROKEN\n" if cumulative else ""
    progress = "累计有效时长 69.00/168 小时，完整周期 70 个\n" if cumulative else ""
    active = "soak     72 cycles, 2.88/7 days\nERROR 连段   PASS\nL3 判据     FAIL\n"
    if cumulative and "事务链" not in observation:
        active += "事务链     closed\n"
    account = "Paper 钱包及收入归因对账通过\n" if wallet else ""
    result, _ = _run(
        tmp_path,
        beidou_exit=0,
        url=None,
        paper_output=history + progress + active + observation + "\n" + account,
        cumulative=cumulative,
    )

    assert result.returncode == bool(expected_failure), result.stdout + result.stderr
    assert ("FAIL paper-wallet:" in result.stdout) == bool(expected_failure)
    if expected_failure:
        assert any(expected_failure in line for line in result.stdout.splitlines() if "FAIL paper-wallet:" in line)


@pytest.mark.parametrize("health_failure", [False, True])
def test_historical_streak_blocks_paper_without_masking_current_health(tmp_path: Path, health_failure: bool) -> None:
    rows = """累计有效时长 290.00/168 小时，完整周期 291 个
soak     308 cycles, 12.08/7 days
ERROR 连段   FAIL
L3 判据     FAIL
事务链     closed
Paper 钱包及收入归因对账通过"""
    if health_failure:
        rows += "\nPAPER_HEALTH_FAIL 观察轮末次周期已过期或位于未来"
    result, _ = _run(tmp_path, beidou_exit=0, url=None, paper_output=rows, cumulative=True)
    assert result.returncode == int(health_failure)
    assert ("BLOCKED Paper L3" in result.stdout) != health_failure
    assert ("FAIL paper-wallet:" in result.stdout) == health_failure
