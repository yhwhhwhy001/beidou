"""mainnet 循环没人看着就不启动（切换方案 M7，操作者 2026-10-19 卡片「作为硬门」）。

两样都要有：两个告警通道（一条 URL 是单点静默，DL-L3），以及宿主外的 dead-man（每个通道都从这台机器发出，
机器一停就什么都发不出去：10-03 到 10-08 demo 循环停了 5.5 天，没有一条告警）。mainnet 的 dead-man 是自己的
check：两个循环 ping 同一个 check，任何一个活着它就是绿的。
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from beidou_cli import live_cmd
from beidou_cli.live_cmd import live_run
from beidou_data.manifest import ManifestCheck
from beidou_live.deadman import LOOP_URL_ENV, MAINNET_URL_ENV, loop_url, mainnet_watch_problems
from beidou_live.mainnet_execution import PLANNED_GROSS_ENV
from beidou_live.state import StateStore

WATCHED = ("https://hooks.example/one", "https://other-provider.example/two")


def test_two_channels_and_a_dead_man_may_start() -> None:
    assert mainnet_watch_problems(WATCHED, "https://deadman.example/check") == []


@pytest.mark.parametrize(
    ("urls", "deadman", "missing"),
    [
        (WATCHED[:1], "https://deadman.example/check", ["two alert channels"]),
        ((), "https://deadman.example/check", ["two alert channels"]),
        (("", WATCHED[1]), "https://deadman.example/check", ["two alert channels"]),
        (WATCHED, "", [MAINNET_URL_ENV]),
        ((), "", ["two alert channels", MAINNET_URL_ENV]),
    ],
)
def test_each_missing_watch_is_named(urls: tuple[str, ...], deadman: str, missing: list[str]) -> None:
    problems = mainnet_watch_problems(urls, deadman)
    assert len(problems) == len(missing)
    assert all(word in problem for word, problem in zip(missing, problems, strict=True))
    assert not any("example" in problem for problem in problems), "names only: the URLs are tokens"


def test_each_loop_pings_its_own_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOOP_URL_ENV, "https://deadman.example/demo")
    monkeypatch.setenv(MAINNET_URL_ENV, "https://deadman.example/mainnet")
    assert MAINNET_URL_ENV != LOOP_URL_ENV
    assert loop_url() == "https://deadman.example/demo"
    assert loop_url(MAINNET_URL_ENV) == "https://deadman.example/mainnet"


def test_live_run_asks_before_a_mainnet_start() -> None:
    """The refusal itself is two lines in `live_run`; what needs the source is that it is asked at all."""
    source = inspect.getsource(live_run.callback)
    assert "mainnet_watch_problems(alerts.urls, deadman_url)" in source
    assert "loop_url(MAINNET_URL_ENV if account_gate(payload) is not None else LOOP_URL_ENV)" in source


MAINNET_ARGS = ["--profile", "config/live.mainnet.yaml", "--armed", "--mainnet"]


@pytest.mark.parametrize("extra", [[], ["--cycles", "2"], ["--cycles", "0"]])
def test_attended_mode_requires_exactly_one_cycle(extra: list[str]) -> None:
    result = CliRunner().invoke(live_run, [*MAINNET_ARGS, "--attended-pilot", *extra])
    assert result.exit_code == 1
    assert "requires an armed mainnet profile and --cycles 1" in result.output


def test_attended_mode_cannot_start_without_a_terminal() -> None:
    result = CliRunner().invoke(live_run, [*MAINNET_ARGS, "--attended-pilot", "--cycles", "1"])
    assert result.exit_code == 1
    assert "requires a foreground terminal" in result.output


@pytest.mark.parametrize(
    ("attended", "primary", "message"),
    [
        (True, "", "requires the existing primary alert channel"),
        (False, WATCHED[0], "refuses to start unwatched"),
        (True, WATCHED[0], None),
    ],
)
def test_one_alert_is_admitted_only_in_the_foreground_trial(
    attended: bool, primary: str, message: str | None, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(live_cmd, "sys", SimpleNamespace(stdin=tty, stdout=tty, stderr=tty))
    monkeypatch.setattr(live_cmd, "venue_release", lambda *args, **kwargs: None)
    monkeypatch.setattr(live_cmd, "registry_evidence_problems", lambda *args: [])
    monkeypatch.setattr(live_cmd, "registry_dataset_problems", lambda *args: ManifestCheck([], []))
    monkeypatch.setattr(live_cmd, "resolve_universe", lambda *args, **kwargs: ["BTCUSDT"])
    monkeypatch.setattr(live_cmd, "build_store", lambda *args, **kwargs: StateStore(tmp_path))

    class ReachedMarket(Exception):
        pass

    def market(*args):
        raise ReachedMarket

    monkeypatch.setattr(live_cmd, "build_market_data", market)
    for name, value in {
        "BEIDOU_ALERTS_WEBHOOK_URL": primary,
        "BEIDOU_ALERTS_WEBHOOK_URL_2": "",
        MAINNET_URL_ENV: "",
        "BEIDOU_MAINNET_PILOT_PRINCIPAL_USDT": "1000",
        "BEIDOU_MAINNET_MAX_EQUITY_USDT": "20000",
        "BEIDOU_MAINNET_MAX_ORDER_USDT": "200",
        "BEIDOU_MAINNET_MAX_SYMBOL_USDT": "5000",
        "BEIDOU_MAINNET_MAX_GROSS_USDT": "20000",
        "BEIDOU_MAINNET_MAX_DAILY_LOSS_USDT": "300",
        "BEIDOU_MAINNET_MAX_LEVERAGE": "5",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(PLANNED_GROSS_ENV, raising=False)
    if attended:
        monkeypatch.setenv(PLANNED_GROSS_ENV, "180")
    flags = ["--attended-pilot", "--cycles", "1"] if attended else []
    result = CliRunner().invoke(live_run, [*MAINNET_ARGS, *flags])
    if message is None:
        assert result.exit_code == 1 and ("sign-off" in result.output or "mainnet release" in result.output)
        assert not isinstance(result.exception, ReachedMarket)
    else:
        assert result.exit_code == 1 and message in result.output
