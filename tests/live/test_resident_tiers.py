"""Bounded tier scheduling only on the independently protected path. No network."""

from types import SimpleNamespace

import pytest

from beidou_live.config import build_model_from_profile, live_config, load_profile
from beidou_live.engine import construction_fingerprint
from beidou_live.reconciler import take_snapshot
from tests.live.test_mainnet_protection_candidate import SYMBOL, enter
from tests.live.test_resident_protection import resident as resident
from tests.live.test_resident_protection import setup as setup


def profile():
    value = load_profile("config/live.mainnet.yaml")
    value["resident"] = {"selection": "daily", "continuous_loss_usdt": "3"}
    value["native_protection"] = {"units": "6", "distance_cap": ".20", "on_reject": "reduce_known_gap"}
    value["portfolio"].update(leverage_hysteresis=24, leverage_daily_changes=5)
    return value


def test_protected_leverage_parameter_matches_demo():
    value = load_profile("config/live.mainnet.equity.yaml")
    demo = load_profile("config/live.demo.yaml")

    def lever(p):
        _, registry = build_model_from_profile(p)
        return construction_fingerprint(live_config(p, [SYMBOL], registry, dry_run=False))["leverage"]

    assert lever(value) == lever(demo)
    assert lever(value)["daily_changes"] == 10


@pytest.mark.parametrize("limit", [5, 9, 11])
def test_equity_resident_requires_ten_daily_changes(limit):
    value = load_profile("config/live.mainnet.equity.yaml")
    value["portfolio"]["leverage_daily_changes"] = limit
    _, registry = build_model_from_profile(value)
    with pytest.raises(ValueError, match="leverage_daily_changes"):
        live_config(value, [SYMBOL], registry, dry_run=False)


@pytest.mark.parametrize(
    "fault", ["missing", "ordinary", "wrong_mode", "limit", "hysteresis", "fraction", "label", "host"]
)
def test_limit_not_open_to_other_paths(fault):
    p = profile()
    _, reg = build_model_from_profile(p)
    if fault == "missing":
        del p["native_protection"]
    if fault == "ordinary":
        del p["resident"]
    if fault == "wrong_mode":
        p["portfolio"]["leverage"] = "auto"
    if fault == "limit":
        p["portfolio"]["leverage_daily_changes"] = 6
    if fault == "hysteresis":
        p["portfolio"]["leverage_hysteresis"] = 168
    if fault == "fraction":
        p["portfolio"]["leverage_hysteresis"] = 24.1
    if fault == "label":
        p["profile"] = "demo"
    if fault == "host":
        p["venue"]["rest_url"] = "https://demo-fapi.binance.com"
    with pytest.raises(ValueError, match="leverage_daily_changes"):
        live_config(p, [SYMBOL], reg, dry_run=False)


def scheduled(make):
    return make(leverage_daily_changes=5, leverage_hysteresis=24)


async def retier(engine):
    snapshot = await take_snapshot(engine.venue, engine.managed_symbols())
    return await engine._retier_leverage(SimpleNamespace(asset_vol={SYMBOL: 0.01}), {SYMBOL: 0.04}, snapshot)


async def test_resident_budget_is_persisted_before_writing_and_survives_restart(resident, monkeypatch):
    provider, _, make, _ = resident
    e = scheduled(make)
    await e.startup()
    original = e.venue.set_leverage
    reservations = []

    async def write(symbol, level):
        reservations.append(e.store.load().leverage_changes_used)
        return await original(symbol, level)

    with monkeypatch.context() as m:
        m.setattr(e.venue, "set_leverage", write)
        row = await retier(e)
    assert reservations == [1] and row["sent"] == {SYMBOL: 10}
    assert row["changes_used"] == 1 and row["daily_limit"] == 5
    assert row["set"] == await provider.venue.configured_leverage()
    e.store.save(e.state)
    restarted = scheduled(make)
    await restarted.startup()
    assert (await retier(restarted))["changes_used"] == 1
    assert not provider.ordinary_writes


@pytest.mark.parametrize("failure", ["wrong", "timeout", "bad_ack"])
async def test_bad_retier_blocks_adds_and_keeps_protection(resident, monkeypatch, failure):
    provider, _, make, _ = resident
    e = scheduled(make)
    await e.startup()
    assert (await enter(e, e.clock)).status == "FILLED"
    before = list(provider.native.mutations)

    async def write(symbol, level):
        if failure == "bad_ack":
            return 11
        if failure == "timeout":
            raise TimeoutError
        return level  # positive acknowledgement, but the exchange did not apply the change

    monkeypatch.setattr(e.venue, "set_leverage", write)
    row = await retier(e)
    assert not row["sent"] and SYMBOL in row["refused"]
    assert SYMBOL not in e.state.leverage_set and e.state.leverage_changes_used == 1
    assert provider.native.mutations == before
    assert (await e.flatten())[0].status == "FILLED"
    assert [o.reduce_only for o in provider.ordinary_writes] == [False, True]


@pytest.mark.parametrize("mandatory", [False, True])
async def test_exhausted_budget_only_allows_safety_repair_until_venue_rolls(resident, monkeypatch, mandatory):
    from beidou_live.engine import _utc_day

    provider, clock, make, _ = resident
    e = scheduled(make)
    await e.startup()
    day = _utc_day(e.venue_now_ms())
    e.state.leverage_changes_day = day
    e.state.leverage_changes_used = 5
    e.store.save(e.state)
    e = scheduled(make)
    await e.startup()
    assert e.state.leverage_changes_used == 5
    if mandatory:

        async def brackets(day):
            return {SYMBOL: [(100000, 3)]}

        monkeypatch.setattr(e, "_bracket_tables", brackets)
    row = await retier(e)
    if mandatory:
        assert row["set"] == row["sent"] == {SYMBOL: 3}
        assert row["changes_used"] == 6 and row["clamped"] == {SYMBOL: 3}
    else:
        assert not row["sent"] and row["changes_used"] == 5
        monkeypatch.setattr(e, "venue_now_ms", lambda: clock.now_ms() + 86400000)
        e.state.leverage_streaks[SYMBOL] = 24
        row = await retier(e)
        assert row["changes_used"] == 1 and row["set"] == {SYMBOL: 10}
        assert e.state.leverage_changes_day != day
    assert not provider.ordinary_writes
