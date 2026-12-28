"""A retained close-all order must still precede any reachable liquidation after a resize."""

from dataclasses import replace
from decimal import Decimal

import pytest

from beidou_live.mainnet_execution import MainnetExecutionBlocked
from beidou_live.protection import Protection, ProtectionBlocked
from scripts.protected_replay import LocalBook
from tests.live.test_continuous_candidate import POS, S, plan
from tests.live.test_mainnet_protection_candidate import SYMBOL, enter
from tests.live.test_resident_protection import resident as resident
from tests.live.test_resident_protection import setup as setup


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("shift", [0, 1])
async def test_stop_priority_survives_resize_and_restart(tmp_path, sign, shift):
    book = LocalBook(tmp_path / "orders")
    journal = tmp_path / "journal"
    protection = Protection(journal, book)
    pos = replace(POS, qty=sign * 0.1)
    stop = plan(pos)
    await protection.after_fill(S, {S: pos}, {S: Decimal(str(pos.qty))}, stop)
    before = journal.read_bytes()
    resized = replace(pos, qty=sign * 0.2, entry_price=100 + sign, liquidation_price=float(stop.trigger) + shift * sign)
    ledger = {S: Decimal(str(resized.qty))}
    with pytest.raises(ProtectionBlocked, match="liquidation"):
        await protection.after_fill(S, {S: resized}, ledger)
    with pytest.raises(ProtectionBlocked, match="liquidation"):
        await Protection(journal, book).verify({S: resized}, ledger)
    assert journal.read_bytes() == before and await book.read() == [stop]
    safe = replace(resized, liquidation_price=float(stop.trigger) - 0.1 * sign)
    await protection.after_fill(S, {S: safe}, ledger)
    assert journal.read_bytes() == before and await book.read() == [stop]


@pytest.mark.parametrize("value", ["0.70", "broken", "NaN", "Infinity", "-1", None, True, "absent"])
async def test_resident_stops_on_unsafe_or_invalid_liquidation_readback(resident, monkeypatch, value):
    provider, clock, make, _ = resident
    engine = make()
    await engine.startup()
    assert (await enter(engine, clock)).status == "FILLED"
    (stop,) = await engine.protection.book.read()
    assert float(stop.trigger) < 0.70
    original = provider.positions

    async def drift():
        rows = await original()
        assert rows[0]["symbol"] == SYMBOL
        if value == "absent":
            rows[0].pop("liquidationPrice", None)
        else:
            rows[0]["liquidationPrice"] = value
        return rows

    monkeypatch.setattr(provider, "positions", drift)
    with pytest.raises(MainnetExecutionBlocked):
        await engine.monitor()
    assert engine.config.kill_switch_path.exists()
    assert engine.store.load().mainnet_pilot_stop
    assert len(provider.ordinary_writes) == 1
    assert provider.native.mutations == [("POST", stop.client_id)]
    assert await engine.protection.book.read() == [stop]


@pytest.mark.parametrize("sign", [1, -1])
async def test_add_records_drift_without_replacing_or_loosening_stop(resident, sign):
    from beidou_live.rebalancer import PlannedOrder
    from beidou_shared.types import Side

    provider, clock, make, _ = resident
    engine = make()
    await engine.startup()
    side = Side.BUY if sign > 0 else Side.SELL
    for i, mark in enumerate([0.75, 0.9 if sign > 0 else 0.60]):
        provider.venue.mark({SYMBOL: mark})
        quantity = Decimal(8 if mark >= 0.75 else 10)
        order = PlannedOrder(SYMBOL, side, quantity, False, f"resize-{i}", 0.05 * sign, 0, 6, mark)
        record = {"orders": [], "asset_vol": {SYMBOL: 1.0}}
        report = await engine._submit_mainnet_order(
            order, sign * i * 8, record, bar_open_ms=clock.now_ms() - 3600000, decision_closes={SYMBOL: mark}
        )
        assert report.status == "FILLED"
    (stop,) = await engine.protection.book.read()
    assert provider.native.mutations == [("POST", stop.client_id)]
    (audit,) = record["protection_audits"]
    assert audit["retained_trigger"] == stop.trigger and audit["beyond_initial_cap"]
    assert Decimal(audit["adverse_distance"]) > Decimal("0.20")
