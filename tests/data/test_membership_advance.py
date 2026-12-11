"""Safe daily PIT changes, including the migration of existing validation reports."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import Mock

import click
import pandas as pd
import pytest

from beidou_cli import data_cmd
from beidou_cli.data_cmd import _pit_contracts_for_days, _publish_pit_append, _repair_pit_summary, _sync_pit_member_days
from beidou_cli.research_panel import _pit_evidence_range
from beidou_data.binance_public import PublicClient
from beidou_data.manifest import build_manifest, manifest_check
from beidou_data.membership_lineage import LEGACY_MEMBERSHIP_FILE, membership_writer
from beidou_data.pool import DAILY, DAY_MS, MEMBERSHIP_FILE, advance_membership, sync_daily
from beidou_data.store import FundingStore, KlineStore
from beidou_data.universe import UniverseConfig

OLD_END = "2026-12-09 23:00:00+00:00"
NEW_START = "2026-12-10 00:00:00+00:00"


def _table(days: int) -> pd.DataFrame:
    dates = pd.date_range("2026-12-08", periods=days, tz="UTC")
    return pd.DataFrame({"BTCUSDT": True, "ETHUSDT": False}, index=dates)


@pytest.mark.parametrize("legacy", [False, True])
def test_a_verified_append_preserves_the_cited_window(tmp_path: Path, legacy: bool) -> None:
    path = tmp_path / MEMBERSHIP_FILE
    _table(2).to_parquet(path)
    recorded = build_manifest(tmp_path).to_dict()
    if legacy:
        recorded.pop("membership_sha256")
        shutil.copyfile(path, tmp_path / LEGACY_MEMBERSHIP_FILE)
    new = _table(3)
    new["XRPUSDT"] = [False, False, True]
    new.to_parquet(path)
    current = build_manifest(tmp_path)
    assert not manifest_check(recorded, current, universe_mode="pit", evidence_end=OLD_END).blocking
    assert manifest_check(recorded, current, universe_mode="pit", evidence_end=NEW_START).blocking
    assert manifest_check(recorded, current, universe_mode="pit").blocking
    assert manifest_check(recorded, current, universe_mode="static", evidence_end=OLD_END).blocking

    # Member counts are unchanged, but both historical member sets were rewritten.
    new.loc[new.index[:2], ["BTCUSDT", "ETHUSDT"]] = [False, True]
    new.to_parquet(path)
    assert manifest_check(recorded, build_manifest(tmp_path), universe_mode="pit", evidence_end=OLD_END).blocking


def test_gap_or_unavailable_legacy_snapshot_refuses_append(tmp_path: Path) -> None:
    path = tmp_path / MEMBERSHIP_FILE
    _table(2).to_parquet(path)
    recorded = build_manifest(tmp_path).to_dict()
    new = _table(4)
    new.drop(new.index[2]).to_parquet(path)
    assert manifest_check(recorded, build_manifest(tmp_path), universe_mode="pit", evidence_end=OLD_END).blocking
    recorded.pop("membership_sha256")
    new.to_parquet(path)
    assert manifest_check(recorded, build_manifest(tmp_path), universe_mode="pit", evidence_end=OLD_END).blocking


def test_uncovered_new_evidence_is_refused_before_any_append(tmp_path: Path) -> None:
    _table(2).to_parquet(tmp_path / MEMBERSHIP_FILE)
    current = build_manifest(tmp_path)
    check = manifest_check(current.to_dict(), current, universe_mode="pit", evidence_end=NEW_START)
    assert check.blocking and "after its last covered UTC membership date" in check.blocking[0]


def test_append_keeps_history_and_seeds_hysteresis_from_the_published_last_row() -> None:
    old = _table(2)
    days = pd.date_range("2026-12-08", periods=4, tz="UTC")
    # ETH outranks BTC, but the retained BTC remains inside the exit rank.
    volume = pd.DataFrame({"BTCUSDT": 10.0, "ETHUSDT": 100.0}, index=days)
    config = UniverseConfig(top_n=1, enter_rank=1, exit_rank=2, min_age_days=2, volume_lookback_days=2)
    listed = dict.fromkeys(volume.columns, days[0])
    advanced = advance_membership(old, volume, config, through=days[2], listed_from=listed)
    expected = _table(3)
    expected.loc[days[2], "ETHUSDT"] = True
    pd.testing.assert_frame_equal(advanced, expected, check_freq=False)
    assert advance_membership(advanced, volume, config, through=days[2], listed_from=listed) is advanced
    with pytest.raises(ValueError, match="only append its own UTC day"):
        advance_membership(old, volume, config, through=days[3], listed_from=listed)


def test_missing_daily_data_cannot_silently_exclude_a_rankable_contract() -> None:
    old = _table(2)
    days = pd.date_range("2026-12-08", periods=3, tz="UTC")
    volume = pd.DataFrame({"BTCUSDT": [10.0, 10.0, 10.0], "ETHUSDT": [4.0, None, 25.0]}, index=days)
    config = UniverseConfig(min_age_days=2, volume_lookback_days=2)
    with pytest.raises(ValueError, match=r"incomplete daily volume.*ETHUSDT"):
        advance_membership(old, volume, config, through=days[-1], listed_from=dict.fromkeys(volume.columns, days[0]))


def test_small_public_pages_preserve_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    def kline(open_time: int) -> list[object]:
        return [open_time, *([1] * 5), open_time + DAY_MS - 1, 1, 1, 1, 1, 0]

    mocked = Mock(side_effect=[[kline(day * DAY_MS) for day in range(99)], [kline(99 * DAY_MS)]])
    with PublicClient(page_limit=99) as public:
        monkeypatch.setattr(public, "get", mocked)
        frame = public.klines_range("BTCUSDT", DAILY, 0, 99 * DAY_MS, pause_seconds=0)
    assert len(frame) == 100
    assert [call.args[1]["limit"] for call in mocked.call_args_list] == [99, 99]
    assert mocked.call_args_list[1].args[1]["startTime"] == 98 * DAY_MS + 1


def test_daily_sync_repairs_an_interior_gap_and_ignores_the_open_candle(tmp_path: Path) -> None:
    store = KlineStore(tmp_path)
    symbol = "BTCUSDT"
    store.append(symbol, DAILY, pd.DataFrame({"open_time": [0, 2 * DAY_MS], "quote_volume": [10, 30]}))
    now = 3 * DAY_MS + 1
    public = Mock(spec=PublicClient)
    public.klines_range.return_value = pd.DataFrame(
        {
            "open_time": [DAY_MS, 2 * DAY_MS, 3 * DAY_MS],
            "close_time": [2 * DAY_MS - 1, 3 * DAY_MS - 1, 4 * DAY_MS - 1],
            "quote_volume": [20, 999, 40],
        }
    )
    report = sync_daily(
        symbol,
        store=store,
        public=public,
        archive=None,
        now_ms=now,
        start_ms=0,
        listed=True,
        through_open_ms=2 * DAY_MS,
    )
    assert not report.error
    public.klines_range.assert_called_once_with(symbol, DAILY, DAY_MS, now)
    archived = store.load(symbol, DAILY)
    assert archived["open_time"].tolist() == [0, DAY_MS, 2 * DAY_MS]
    assert archived["quote_volume"].tolist() == [10, 20, 30]


def test_registry_preflight_publishes_both_files_only_after_a_safe_check(tmp_path: Path) -> None:
    active = tmp_path / MEMBERSHIP_FILE
    legacy = tmp_path / LEGACY_MEMBERSHIP_FILE
    _table(2).to_parquet(active)
    original = active.read_bytes()
    recorded = build_manifest(tmp_path).to_dict()
    recorded.pop("membership_sha256")
    report = tmp_path / "validation.json"
    registry = tmp_path / "registry.yaml"
    archive = tmp_path / "separately-archived.parquet"
    archive.write_bytes(original)

    def write_report(end: str, *, malformed: bool = False, empty: bool = False) -> None:
        payload = (
            "{invalid json"
            if malformed
            else json.dumps({"dataset": {} if empty else recorded, "universe_mode": "pit", "range": {"end": end}})
        )
        report.write_text(payload, encoding="utf-8")
        sha256 = hashlib.sha256(report.read_bytes()).hexdigest()
        registry.write_text(
            f"version: 1\nstrategies:\n  - id: tsmom\n    evidence:\n      report: {report}\n      sha256: {sha256}\n",
            encoding="utf-8",
        )

    def publish(days: int, baseline: Path | None = archive) -> None:
        with membership_writer(tmp_path):
            _publish_pit_append(tmp_path, _table(days), "1h", (str(registry),), summary={}, legacy_baseline=baseline)

    write_report(NEW_START)
    with pytest.raises(click.ClickException, match="现有策略证据会被阻断"):
        publish(3)
    assert active.read_bytes() == original
    assert not legacy.exists()

    write_report(OLD_END, malformed=True)
    with pytest.raises(ValueError, match="Expecting property"):
        publish(3)
    assert not legacy.exists()

    write_report(OLD_END, empty=True)
    with pytest.raises(ValueError, match="缺少可核对的成员表数据清单"):
        publish(3)
    assert active.read_bytes() == original
    assert not legacy.exists()

    write_report(OLD_END)
    with pytest.raises(click.ClickException, match="现有策略证据会被阻断"):
        publish(3, None)
    publish(3)
    publish(4, None)
    assert legacy.read_bytes() == original
    pd.testing.assert_frame_equal(pd.read_parquet(active), _table(4), check_freq=False)


def test_each_missed_day_requires_its_own_roster(tmp_path: Path) -> None:
    public = Mock(spec=PublicClient)
    day1, day2, today = pd.date_range("2026-12-09", periods=3, tz="UTC")
    config = UniverseConfig()
    day1_contract = {
        "symbol": "OLDUSDT",
        "quoteAsset": "USDT",
        "contractType": "PERPETUAL",
        "status": "TRADING",
        "onboardDate": 0,
    }
    day2_contract = {**day1_contract, "symbol": "NEWUSDT"}
    public.exchange_info.side_effect = [
        {"symbols": [day1_contract]},
        {"symbols": [day2_contract]},
        {"symbols": [day2_contract]},
    ]
    prior = day1 - pd.Timedelta(days=1)
    receipts = [prior, day1, today]
    public.server_time_ms.side_effect = [int(day.timestamp() * 1000) for day in receipts]
    _pit_contracts_for_days(tmp_path, pd.DatetimeIndex([]), public, config, observed_at=prior)
    _pit_contracts_for_days(tmp_path, pd.DatetimeIndex([]), public, config, observed_at=day1)
    rosters = _pit_contracts_for_days(tmp_path, pd.DatetimeIndex([day1, day2]), public, config, observed_at=today)
    assert list(rosters[day1]) == ["OLDUSDT"]
    assert list(rosters[day2]) == ["NEWUSDT"]
    with pytest.raises(ValueError, match="缺少当日合约清单"):
        _pit_contracts_for_days(tmp_path, pd.DatetimeIndex([prior, day1]), public, config, observed_at=today)
    folder = tmp_path / "membership-contracts"
    newest = folder / f"{day2.date()}.json"
    value = json.loads(newest.read_text("utf-8"))
    value["observed_at"] = day2.isoformat()
    newest.write_text(json.dumps(value), "utf-8")
    with pytest.raises(ValueError, match="观测日期无效"):
        _pit_contracts_for_days(tmp_path, pd.DatetimeIndex([day2]), public, config, observed_at=today)


def test_a_returning_member_requires_complete_data_across_appended_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _table(2)
    old["ETHUSDT"] = [True, False]
    current = _table(4)
    current["BTCUSDT"] = False
    current["ETHUSDT"] = [True, False, True, True]
    store = KlineStore(tmp_path)
    public = Mock(spec=PublicClient)
    sync = Mock()
    sync.return_value.errors = []
    monkeypatch.setattr(data_cmd, "sync_klines", sync)
    monkeypatch.setattr(data_cmd, "sync_funding", Mock())
    config = UniverseConfig()
    with pytest.raises(click.ClickException, match="成员日 K 线或资金费不完整"):
        _sync_pit_member_days(old, current, config, store, tmp_path, public, 0)

    first_ms = int(current.index[-2].timestamp() * 1000)
    last_ms = first_ms + DAY_MS
    funding = FundingStore(tmp_path)

    def save_prices(day: int) -> None:
        hourly = list(range(day, day + DAY_MS, 3_600_000))
        prices = {"open_time": hourly, **dict.fromkeys(("open", "high", "low", "close"), 1.0)}
        store.append("ETHUSDT", "1h", pd.DataFrame(prices))
        funding.append("ETHUSDT", pd.DataFrame({"funding_time": [day], "funding_rate": [0.01], "mark_price": [1.0]}))

    save_prices(first_ms)
    with pytest.raises(click.ClickException, match="成员日 K 线或资金费不完整"):
        _sync_pit_member_days(old, current, config, store, tmp_path, public, 0)
    save_prices(last_ms)
    _sync_pit_member_days(old, current, config, store, tmp_path, public, 0)
    assert sync.call_count == 2


def test_default_pit_evidence_end_is_covered_before_loading_prices(tmp_path: Path) -> None:
    _table(2).to_parquet(tmp_path / MEMBERSHIP_FILE)
    assert _pit_evidence_range(str(tmp_path), "pit", None)[0] == "2026-12-10"
    assert _pit_evidence_range(str(tmp_path), "pit", "2026-12-08")[0] == "2026-12-08"
    with pytest.raises(click.ClickException, match="结束时间不得晚于"):
        _pit_evidence_range(str(tmp_path), "pit", "2026-12-11")


def test_summary_is_repaired_without_rewriting_parquet(tmp_path: Path) -> None:
    path = tmp_path / MEMBERSHIP_FILE
    _table(2).to_parquet(path)
    before = path.read_bytes()
    (tmp_path / "membership.json").write_text("{bad", "utf-8")
    _repair_pit_summary(tmp_path, pd.read_parquet(path), KlineStore(tmp_path))
    repaired = json.loads((tmp_path / "membership.json").read_text("utf-8"))
    assert repaired["last"] == "2026-12-09 00:00:00+00:00"
    assert "coverage" in repaired
    assert path.read_bytes() == before
