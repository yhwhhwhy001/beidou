#!/bin/bash
# Periodic health check for the unattended loop (M-011 + the clock guard).
#
# `live status --check` fails on a stale heartbeat, a loop stuck in ERROR, or a host clock that has drifted
# from the venue.  `live verify --check` recomputes the last cycle's model output from public data and fails
# if it no longer reproduces - the monitor that KILL-027 was missing.  Failures go to the alert webhook when
# one is configured, and always to this job's log.
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUPPORT="$HOME/Library/Application Support/beidou"
if [ -f "$SUPPORT/env.sh" ]; then
  # shellcheck disable=SC1091
  source "$SUPPORT/env.sh"
elif [ -f "$HOME/.zshrc" ]; then
  eval "$(grep -E '^export BEIDOU_[A-Z0-9_]+=' "$HOME/.zshrc" || true)"
fi
cd "$REPO" || exit 78
stamp() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
# This is the path that tells the operator the LOOP IS DOWN, and it was the second copy of a bug that
# made both alert paths silent.  It posted Slack's flat {"text": ...} to a Lark bot, which answers
# HTTP 200 with {"code": 19002, "msg": "params error, msg_type need"} and drops the message - so
# `curl -f` succeeded, the `|| echo` never fired, and the script reported nothing wrong while nothing
# was delivered.  Measured 2026-09-07 against the real bot, not inferred.
#
# It now calls the same `WebhookAlerts` the loop uses rather than hand-rolling a third copy: one
# implementation of "which shape does this provider read" and "did it actually take the message".
#
# Both channels, as the loop and `report daily` already do (DL-L3: one URL is a single point of
# silence).  Until 2026-09-25 this job passed the first URL alone, so a dead first channel silenced the
# one job that says THE LOOP IS DOWN, while the loop's own alerts still reached the second.  The URLs
# reach python through its environment rather than its argv: argv is readable by every user on the
# machine through `ps` for as long as a send takes.
notify() {
  local delivery
  echo "[$(stamp)] FAIL $1: $2"
  if [ -n "${BEIDOU_ALERTS_WEBHOOK_URL:-}${BEIDOU_ALERTS_WEBHOOK_URL_2:-}" ]; then
    if delivery="$(BEIDOU_ALERTS_WEBHOOK_URL="${BEIDOU_ALERTS_WEBHOOK_URL:-}" BEIDOU_ALERTS_WEBHOOK_URL_2="${BEIDOU_ALERTS_WEBHOOK_URL_2:-}" \
      "$REPO/.venv/bin/python" -c '
import asyncio, os, sys
from pathlib import Path
from beidou_live.alerts import HOURLY_CALLER_WINDOW_SECONDS, WebhookAlerts
# DL-L3 same-source dedup.  KILL-R7 counted 36 identical FAIL lines over 36 hours and they came from
# THIS job: a fresh process every hour, so the in-memory dedup dict is empty every time.  The state
# file is what makes the window mean anything here; the key is the check name, so a standing problem
# re-announces itself once an hour instead of once a run.
#
# G10, operator ruling 2026-09-23: a caller may pass a longer window ($3), and must then pass a state
# file of its own ($4).  `_save_state` writes back only the rows its own window kept, so any hourly
# caller that saves the shared file drops every row older than an hour: a daily row kept there would
# last only until the next hourly FAIL.  With neither argument this is the hourly window, as before.
window = float(sys.argv[4]) if sys.argv[4] else HOURLY_CALLER_WINDOW_SECONDS
alerts = WebhookAlerts(
    os.environ["BEIDOU_ALERTS_WEBHOOK_URL"],
    secondary_url=os.environ["BEIDOU_ALERTS_WEBHOOK_URL_2"],
    state_path=Path(sys.argv[3]),
    dedup_window_seconds=window,
    label=sys.argv[5],
)
message, key = sys.argv[1:3]
if alerts.recently_sent(message, key=key):
    print("skipped duplicate")
elif asyncio.run(alerts.send(message, key=key)):
    print("accepted")
else:
    sys.exit(1)
' "北斗巡检失败（${1}）：${2}" "check-$1" "${4:-$SUPPORT/alert-dedup.json}" "${3:-}" "${NOTIFY_LABEL:-}")"; then
      echo "[$(stamp)] webhook $delivery ($1)"
    else
      echo "[$(stamp)] webhook did NOT deliver ($1)"
    fi
  fi
}
# `verify`'s tolerance is 1e-9, and the reproduction's own float-level disagreement measures about
# 2e-8 - twenty times larger - so M-011 can fail on nothing at all.  Setting the tolerance from that
# needs the distribution, and `verify-failures.jsonl` cannot supply it: it records only runs that
# EXCEEDED the tolerance, which is a sample censored at the very number in question.  The successful
# runs are the other half, and this is the cheapest place to keep them - one field on a line that is
# already written, into a log that is already append-only.  Raising a tolerance to quiet an alarm is
# the move that most deserves suspicion, so the number has to exist before anyone picks one.
reading() {
  [ "$1" = verify ] || return 0
  printf ' (max_contribution_diff %s)' "$(printf '%s' "$2" | "$REPO/.venv/bin/python" -c \
    'import json,sys; print(json.load(sys.stdin)["max_contribution_diff"])' 2>/dev/null || echo '?')"
}
# The loop writes its heartbeat about 30s after each bar closes (p50 27s, max 50s over the 14 days to
# 2026-09-25) and this job runs at :10, so a healthy heartbeat is about 570s old here.  An ERROR cycle
# writes one too, so only a loop that is dead, hung past :10 or on a sleeping machine lets it age - and
# one bar it did not live to write puts it near 4,170s.  `live status --check` defaults to two bars
# (7,200s), which left a dead loop unpaged until the SECOND :10: two bars without an exit check.
HEARTBEAT_MAX_AGE_SECONDS=4000
# Which loop the per-loop checks below read (切换方案 M6, 2026-10-19).  demo first, under the names it has always
# had; then mainnet, only when its plist is installed - installing it is the operator's "this loop should be
# running", and a mainnet state directory left behind by a stopped loop must not page hourly.  Its checks are
# named `mainnet-*` and its pages carry 「实盘」 (`WebhookAlerts.label`), so the two never share a dedup key.
PROFILE=
PREFIX=
NOTIFY_LABEL=
live_check() {
  if [ "$1" = status ]; then
    local signed_readback=()
    if [ -z "$PROFILE" ]; then
      signed_readback=(--exchange-readback)
    fi
    "$REPO/.venv/bin/beidou" live status ${PROFILE:+--profile "$PROFILE"} --check --max-age-seconds "$HEARTBEAT_MAX_AGE_SECONDS" ${signed_readback[@]+"${signed_readback[@]}"}
  else
    "$REPO/.venv/bin/beidou" live "$1" ${PROFILE:+--profile "$PROFILE"} --check
  fi
}
failed=0
loop_checks() {
  local check output diagnostics attempt recovered reason
  diagnostics="$(mktemp)" || { failed=1; echo "[$(stamp)] FAIL check diagnostics creation"; return; }
  for check in status verify; do
    recovered=""
    for attempt in 1 2; do
      if output="$(live_check "$check" 2>"$diagnostics")"; then
        cat "$diagnostics" >&2
        echo "[$(stamp)] ok   ${PREFIX:-}${check}$(reading "$check" "$output")${recovered}"
        break
      fi
      cat "$diagnostics" >&2
      # The verifier already retries each request. Allow a brief interruption to clear before paging.
      # HTTP failures still follow the client's retry policy. A contribution mismatch pages immediately.
      if [ "$check" = verify ] && [ "$attempt" = 1 ] && grep -Eq \
        '^Error: 复算行情读取失败（(ConnectError|ConnectTimeout|ReadError|ReadTimeout|RemoteProtocolError|TimeoutError)）$' \
        "$diagnostics"; then
        echo "[$(stamp)] WARN ${PREFIX:-}verify: 公共行情读取失败，45 秒后复验"
        recovered="（重试后通过）"
        sleep 45
        continue
      fi
      failed=1
      reason="$(sed -n '/^Error: /s/^Error: //p' "$diagnostics")"
      if [ -z "$reason" ]; then
        reason="$( { printf '%s\n' "$output"; cat "$diagnostics"; } | tail -n 3)"
      fi
      notify "${PREFIX:-}${check}" "$(printf '%s\n' "$reason" | tr '\n' ' ')"
      break
    done
  done
  rm -f "$diagnostics"
}
loop_checks
# The plists launchd actually reads.  `deploy/com.beidou.paper-l3.plist` carried `--paper` inside an XML
# comment for a day: two dashes end a comment, so the file was not well-formed XML.  launchd took it
# anyway (CFPropertyList is more forgiving than expat) and the soak ran, so nothing said a word - but a
# file that loads only because of one parser's tolerance stops loading the day that changes, and the L3
# soak is a seven-day accumulator that dies silently.  The suite checks the repo copies; it may not
# resolve the real home (test_tests_never_touch_the_real_app_support.py forbids it, correctly), so the
# installed copies are checked here.  Gated, unlike the soak line below: this is a static file that is
# either valid or is not, the fix is one edit, and there is no window over which it is expected to fail.
if output="$("$REPO/.venv/bin/python" -c '
import plistlib, sys
from pathlib import Path
bad = []
for path in sorted((Path.home() / "Library" / "LaunchAgents").glob("com.beidou.*.plist")):
    try:
        payload = plistlib.loads(path.read_bytes())
    except Exception as error:
        bad.append(f"{path.name}: {error}")
        continue
    if not payload.get("Label") or not payload.get("ProgramArguments"):
        bad.append(f"{path.name}: parses but names no Label/ProgramArguments")
print("\n".join(bad))
sys.exit(1 if bad else 0)
' 2>&1)"; then
  echo "[$(stamp)] ok   plists"
else
  failed=1
  notify "plists" "$(echo "$output" | tail -n 3 | tr '\n' ' ')"
fi
# Which plists this repo ships that the machine is NOT running.  REPORTED, NOT GATED, and for the
# same reason the soak line below is: some of them are meant to be off (`shadow` and `paper-l3` are
# started and stopped by hand), so gating would page hourly for a deliberate choice.
#
# What made it a line.  2026-09-17 shipped `com.beidou.forward-board.plist` - the daily read of the
# candidate forward board - and nothing installed it.  The board had a candidate on it, the command
# worked, the tests were green, and the instrument was inert: a file in `deploy/` is not a job.  That
# is the third shape of the same error in one day (a fixture that tested a contract nothing produced,
# a shell line the command could not accept), so it gets a line that says it out loud once an hour.
# 空输出有两种来源：真的没有缺的，和这个检查根本没跑起来。按「输出为空 = ok」写，第二种会被报成
# 第一种——而那正是这一整条要防的错误本身。所以看退出码，不看输出是不是空的。
if missing_plists="$("$REPO/.venv/bin/python" -c '
import sys
from pathlib import Path
repo, home = Path(sys.argv[1]), Path.home() / "Library" / "LaunchAgents"
shipped = {p.name for p in (repo / "deploy").glob("com.beidou.*.plist")}
print(" ".join(sorted(shipped - {p.name for p in home.glob("com.beidou.*.plist")})))
' "$REPO" 2>&1)"; then
  if [ -n "$missing_plists" ]; then
    echo "[$(stamp)] not installed (deliberate for some; a file in deploy/ is not a job): $missing_plists"
  else
    echo "[$(stamp)] ok   plists installed"
  fi
else
  echo "[$(stamp)] plists: 装没装这条检查自己没跑起来（$(echo "$missing_plists" | tail -n 1)）"
fi

# The drift verdict used to be computed and then discarded: nothing ever sent it anywhere.  `report daily
# --check` exits non-zero on an ALERT - equity drift, per-strategy income drift (M-002/M-010), or more
# construction changes in a week than the plan allows.
#
# Exit 3 is an ALERT the report has already paged itself (REPORT_PAGED in beidou_cli/live_cmd.py): from
# 2026-09-17 the same content went out twice an hour, once from the report and once from here.  Operator
# ruling 2026-10-02 (the 09-30 system audit's D2 option a): log it and do not page it again.  Any other
# non-zero - a page that did not go out, a crash - pages here as before; this line is the fallback.
check_report() {
  local output code
  output="$("$REPO/.venv/bin/beidou" report daily ${PROFILE:+--profile "$PROFILE"} --check 2>&1)"
  code=$?
  if [ "$code" -eq 0 ]; then
    echo "[$(stamp)] ok   ${PREFIX:-}report"
  elif [ "$code" -eq 3 ]; then
    failed=1
    echo "[$(stamp)] FAIL ${PREFIX:-}report (the report paged this itself): $(echo "$output" | tail -n 3 | tr '\n' ' ')"
  else
    failed=1
    notify "${PREFIX:-}report" "$(echo "$output" | tail -n 3 | tr '\n' ' ')"
  fi
}
check_report
if [ -f "$HOME/Library/LaunchAgents/com.beidou.live-mainnet.plist" ]; then
  PROFILE=config/live.mainnet.yaml
  if [ -n "${BEIDOU_MAINNET_RESIDENT_PRINCIPAL_USDT:-}" ]; then
    PROFILE=config/live.mainnet.equity.yaml
  fi
  PREFIX=mainnet-
  NOTIFY_LABEL=实盘
  loop_checks
  check_report
  PROFILE=
  PREFIX=
  NOTIFY_LABEL=
fi
# Report PIT freshness independently of the nightly append. A failed append preserves the checked
# table. The hourly log still counts every stale check, with daily deduplication of alerts.
if output="$("$REPO/.venv/bin/beidou" data pool lag --check 2>&1)"; then
  echo "[$(stamp)] ok   membership: $output"
else
  failed=1
  notify "membership" "$(echo "$output" | tail -n 3 | tr '\n' ' ')" 86340 "$SUPPORT/alert-dedup-daily.json"
fi
# The scheduled soak reports insufficient observation time and pages on operational failures.
paper_soak() {
  # A local read-only checkout can update the Paper scorer without changing the running build.
  local monitor="$REPO/.beidou/paper-l3-monitor"
  if [ -d "$monitor" ]; then
    PYTHONPATH="$monitor" "$REPO/.venv/bin/python" -BP -m beidou_cli live soak --check
  else
    "$REPO/.venv/bin/beidou" live soak --check
  fi
}
paper_monitor_failure() {
  # The scorer can print full history before the active round. Only the last score
  # describes the round under observation. Wallet and reader failures apply to either.
  awk -v exit_code="$1" -v cumulative="$2" '
    function duration(value, fields) {
      if (value !~ /^[0-9]+([.][0-9]+)?\/[0-9]+([.][0-9]+)?$/) return -1
      split(value, fields, "/")
      return (fields[2] + 0 > 0) ? (fields[1] + 0) / (fields[2] + 0) : -1
    }
    /^累计有效时长 / { cumulative_duration = duration($2); awaiting_round = 1 }
    /^soak +[0-9]+ cycles,/ { scored_duration = duration($4); awaiting_round = 0; verdict = streak = integrity_failure = chain = "" }
    /^L3 判据 +/ { verdict = $3 }
    /^ERROR 连段 +/ { streak = $3 }
    /^事务链 +closed$/ { chain = "closed" }
    /^事务链 +BROKEN$|^  ! ERROR cycle decided something:/ { integrity_failure = $0 }
    /^Paper 钱包及收入归因对账通过$/ { wallet = 1 }
    /PAPER_(ACCOUNT|HEALTH)_FAIL / { print; explicit_failure = 1 }
    /^Traceback|^Error: / { interrupted = 1 }
    END {
      progress = cumulative ? cumulative_duration : scored_duration
      if (!explicit_failure) {
        if (interrupted || (exit_code != 0 && exit_code != 1))
          print "Paper L3 巡检中断（退出码 " exit_code "）"
        else if (integrity_failure != "") print integrity_failure
        else if (!wallet) print "Paper L3 缺少钱包及收入归因对账结果"
        else if (awaiting_round || (cumulative && chain != "closed") || progress == "" || progress < 0)
          print "Paper L3 巡检未输出所需读数"
        # Historical streaks block qualification indefinitely. Operational faults above still page.
        else if (streak == "FAIL" && verdict == "FAIL" && exit_code == 1)
          print "BLOCKED Paper L3 观察期内连续失败已达上限"
        else if (streak != "PASS")
          print "Paper L3 巡检未输出所需读数"
        # Legacy days can round up to the threshold even while the exact duration is short.
        else if (!((exit_code == 0 && verdict == "PASS") ||
                   (exit_code == 1 && verdict == "FAIL" && (cumulative ? progress < 1 : progress <= 1))))
          print "Paper L3 观察判据与退出状态异常（退出码 " exit_code "）"
      }
    }
  ' <<< "$3"
}
paper_failure=""
if [ -f "$REPO/.beidou/paper-l3/cycles.jsonl" ]; then
  output="$(paper_soak 2>&1)"
  paper_code=$?
  paper_cumulative=0
  if [ -f "$REPO/.beidou/paper-l3/observation-cumulative.json" ]; then
    paper_cumulative=1
  fi
  if ! paper_failure="$(paper_monitor_failure "$paper_code" "$paper_cumulative" "$output")"; then
    paper_failure="Paper L3 巡检结果解析失败"
  fi
  if [[ "$paper_failure" == "BLOCKED "* ]]; then
    echo "[$(stamp)] $paper_failure"
    paper_failure=""
  fi
  if [ "$paper_code" -eq 0 ] && [ -z "$paper_failure" ]; then
    echo "[$(stamp)] ok   soak"
  else
    echo "[$(stamp)] soak not yet passing:"; echo "$output" | sed "s/^/           /"
  fi
elif [ -f "$HOME/Library/LaunchAgents/com.beidou.paper-l3.plist" ]; then
  paper_failure="Paper L3 已配置但缺少周期账本"
fi
if [ -n "$paper_failure" ]; then
  failed=1
  notify "paper-wallet" "$(printf '%s\n' "$paper_failure" | tr '\n' ' ')"
fi
# 宿主外 dead-man（WP-R1，D-P4 重开，2026-09-28）。宿主一停，上面每一行连同 notify 都跟着停，所以要由宿主外的
# 服务在 ping 断掉时推送。它证明的是「巡检还活着」，不是「检查都过了」：检查结果照旧走 notify 与退出码，
# 而这个任务常带着 FAIL 跑（2026-09-28 每小时都有一条 report FAIL）。所以无论 $failed 都 ping，位置在 exit
# 之前、不在任何 $failed 分支里（tests/live/test_the_check_job_pings_regardless_of_its_result.py 按文本与
# /bin/bash 桩测两头钉住）。
# URL 是能压住告警的令牌，与 notify 的 webhook 同一个理由不上 argv：`ps` 读得到 argv。printf 是 builtin，
# URL 经管道进 curl 的 `--config -`。有的 curl 在 HTTP 404 后仍退出 0，因此同时核对 HTTP 状态。
if [ -n "${BEIDOU_DEADMAN_CHECK_URL:-}" ]; then
  deadman_status="$(printf 'url = "%s"\n' "$BEIDOU_DEADMAN_CHECK_URL" \
    | curl -q -s -m 10 --retry 2 --config - --output /dev/null --write-out '%{http_code}' 2>/dev/null)" \
    || deadman_status=""
  [[ "$deadman_status" == 2[0-9][0-9] ]] || echo "[$(stamp)] dead-man ping failed"
fi
exit "$failed"
