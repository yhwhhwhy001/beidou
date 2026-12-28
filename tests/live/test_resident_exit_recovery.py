"""Read overlap, fail-closed cancellation, and the actual resident backup format."""

import asyncio
from copy import deepcopy

import pytest

from beidou_live.backup import BackupRefused, stage_restore, write_backup
from beidou_live.mainnet_execution import MainnetExecutionBlocked
from tests.live.test_mainnet_protection_candidate import enter
from tests.live.test_resident_protection import resident as resident
from tests.live.test_resident_protection import setup as setup


async def snapshot_record(resident, tmp_path, loss):
    provider, clock, make, _ = resident
    engine = make()
    await engine.startup()
    await enter(engine, clock)
    engine.state.cycles = 1
    engine.state.last_bar_ms = clock.now_ms() - 3600000
    engine.store.append_cycle({"bar_open_ms": engine.state.last_bar_ms, "contributions": {}})
    engine.store.save(engine.state)
    provider.venue.balance -= loss
    await engine.monitor()
    # A launch directory would not contain the fixture's approval file.
    source = tmp_path / "journal"
    source.mkdir()
    for p in tmp_path.glob("*.json*"):
        (source / p.name).write_bytes(p.read_bytes())
    return source


@pytest.mark.parametrize("loss", [0, 1.1, 3.1])
async def test_restore_resident_monitor_and_freeze(resident, tmp_path, loss):
    source = await snapshot_record(resident, tmp_path, loss)
    stage = stage_restore(write_backup(source, tmp_path / "backup"), tmp_path)
    assert stage.stop_latched is (loss > 0)
    for name in ("resident-monitor.json", "stop-journal.json", "trades.jsonl", "state.json"):
        assert (source / name).read_bytes() == (stage.directory / name).read_bytes()
    assert not stage.pending_protection and not stage.pending_mainnet_order


async def test_missing_stop_journal_in_protected_resident_backup(resident, tmp_path):
    source = await snapshot_record(resident, tmp_path, 0)
    (source / "resident-monitor.json").unlink()
    (source / "stop-journal.json").unlink()
    with pytest.raises(BackupRefused, match="protection"):
        stage_restore(write_backup(source, tmp_path / "backup"), tmp_path)


async def test_day_lock_is_reported_even_without_monitor(resident, tmp_path):
    source = await snapshot_record(resident, tmp_path, 1.1)
    (source / "resident-monitor.json").unlink()
    assert stage_restore(write_backup(source, tmp_path / "backup"), tmp_path).stop_latched


@pytest.mark.parametrize("failure", ["account", "hedge_mode"])
async def test_paired_reads_drained_before_handoff(resident, monkeypatch, failure):
    provider, clock, make, _ = resident
    engine = make()
    await engine.startup()
    await enter(engine, clock)
    initial = deepcopy(provider.native.open)
    watching = asyncio.Event()
    finished = asyncio.Event()

    async def delayed():
        try:
            watching.set()
            await asyncio.sleep(2)
        finally:
            finished.set()

    async def interrupted():
        await asyncio.wait_for(watching.wait(), timeout=0.5)
        raise TimeoutError("injected read failure")

    paired = "positions" if failure == "account" else "open_orders"
    monkeypatch.setattr(engine.venue, paired, delayed)
    monkeypatch.setattr(engine.venue, failure, interrupted)
    with pytest.raises(MainnetExecutionBlocked):
        await asyncio.wait_for(engine._check_mainnet_open_orders(), timeout=1)
    assert finished.is_set() and engine.config.kill_switch_path.exists()
    assert len(provider.ordinary_writes) == 1 and provider.native.open == initial
    assert len(provider.native.mutations) == 1


@pytest.mark.parametrize(
    "broken", [{"phase": "ERROR", "checked_ms": 42}, {"phase": "MONITORING", "checked_ms": True}, {}]
)
async def test_invalid_monitor_not_imported(resident, tmp_path, broken):
    import json

    source = await snapshot_record(resident, tmp_path, 0)
    (source / "resident-monitor.json").write_text(json.dumps(broken))
    with pytest.raises(BackupRefused, match="monitor"):
        stage_restore(write_backup(source, tmp_path / "backup"), tmp_path)


@pytest.mark.parametrize("loss", [3.1, -12.0])
async def test_staged_restart_can_reduce_but_not_add_after_utc_rollover(resident, tmp_path, loss):
    from beidou_cli.live_cmd import _execution_engine
    from beidou_live.state import StateStore

    provider, clock, make, _ = resident
    source = await snapshot_record(resident, tmp_path, loss)
    stage = stage_restore(write_backup(source, tmp_path / "backup"), tmp_path)
    assert stage.stop_latched
    clock.advance(86400)
    provider.venue.balance += loss
    base = make()
    restored = _execution_engine(
        base.config,
        model=base.model,
        market=base.market,
        venue=base.venue,
        clock=clock,
        store=StateStore(stage.directory),
        protection=base._policy,
        record_metrics=False,
    )
    await restored.startup()
    await restored.monitor()
    assert len(provider.native.open) == 1 and restored.state.continuous_freeze
    with pytest.raises(MainnetExecutionBlocked, match="frozen"):
        await enter(restored, clock, ticket="no-trade")
    assert len(provider.ordinary_writes) == 1
    (report,) = await restored.flatten()
    assert report.status == "FILLED" and not provider.native.open
    assert [o.reduce_only for o in provider.ordinary_writes] == [False, True]
    assert restored.store.load().continuous_freeze and not restored.state.mainnet_order_intent
