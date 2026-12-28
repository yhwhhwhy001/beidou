"""The real account never takes a seed from the demo universe."""

import json
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from beidou_alpha.overlays.exits import COOLDOWN, STOP_LOSS, ExitParams
from beidou_alpha.panel import Panel
from beidou_data.mainnet_pool import ROOT, SNAPSHOT, MainnetPool, publish
from beidou_data.mainnet_sync import DAY_MS, settlements
from beidou_live.config import build_pool, load_profile, resolve_universe
from beidou_shared.types import InstrumentRules
from tests.live.test_overlays_pool_sizing import FakePool, _world


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    raw = load_profile("config/live.mainnet.equity.yaml")
    raw["universe"] = str(Path(raw["universe"]).resolve())
    monkeypatch.chdir(tmp_path)
    ROOT.mkdir(parents=True)
    shared = Path(".beidou/data")
    shared.mkdir()
    (shared / "universe.json").write_text(json.dumps({"symbols": ["DEMOUSDT"]}))
    symbols = ["BTCUSDT", "ETHUSDT", *[f"ALT{i}USDT" for i in range(60)]]
    volumes = {s: float(100 - i) for i, s in enumerate(symbols)}
    now = time.time_ns() // 1000000
    publish(now, volumes, [])

    async def server_time_ms():
        return now

    rules = {s: InstrumentRules(s, Decimal("0.1"), Decimal("1"), Decimal("1"), Decimal("5")) for s in symbols}
    market = SimpleNamespace(client=SimpleNamespace(server_time_ms=server_time_ms))
    return raw, market, rules, symbols, volumes, now


async def test_cold_and_warm(scenario):
    raw, market, rules, symbols, volumes, now = scenario
    assert resolve_universe(raw) == symbols[:15]
    assert resolve_universe({"universe": raw["universe"]}) == ["DEMOUSDT"]
    p = build_pool(raw, market)
    assert isinstance(p, MainnetPool)
    assert (await p.select([symbols[19], symbols[20]], rules)).symbols == (*symbols[:15], symbols[19])
    volumes[symbols[-1]] = 10000
    publish(now, volumes, [])
    assert (await p.select([], rules)).symbols[0] == symbols[-1]
    with pytest.raises(ValueError, match="disagree"):
        await p.select([], dict(list(rules.items())[:-1]))


@pytest.mark.parametrize("failure", ["stale", "future", "damaged", "missing", "pin", "shortlist", "override", "host"])
def test_launch_refuses(scenario, failure):
    raw, _, _, symbols, volumes, now = scenario
    if failure == "stale":
        publish(now - DAY_MS, volumes, [])
    if failure == "future":
        publish(now + DAY_MS, volumes, [])
    if failure == "damaged":
        SNAPSHOT.write_text(SNAPSHOT.read_text().replace("BTC", "BAD"))
    if failure == "missing":
        SNAPSHOT.unlink()
    if failure == "pin":
        publish(now, {s: v for s, v in volumes.items() if s != symbols[0]}, [])
    if failure == "shortlist":
        raw["pool"]["candidates"] = 45
    if failure == "host":
        raw["market_data"]["rest_url"] = "https://demo-fapi.binance.com"
    with pytest.raises(ValueError):
        resolve_universe(raw, ["BTCUSDT"] if failure == "override" else None)


def test_partial_funding_rejected(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(ValueError, match="incomplete"):
        settlements(SimpleNamespace(get=lambda *args: [{}] * 1000), 100 * DAY_MS)


async def test_private_failure_prevents_open_and_retries(august_panel, tmp_path):
    class PrivateFake(FakePool):
        independent = True

    pool = PrivateFake([TimeoutError("unavailable")])
    world = _world(august_panel, tmp_path, pool=pool, universe_refresh=True)
    engine = world["engine"]
    await engine.startup()
    bar = world["market"].bar_open_ms(world["cursor"] - 1)
    first = await engine.run_cycle(bar)
    assert "MAINNET_POOL_UNAVAILABLE" in first["guard_reasons"]
    assert not first["orders"] and not world["venue"].qty
    world["market"].cursor += 1
    second = await engine.run_cycle(bar + 3600000)
    assert len(pool.calls) == 2 and "MAINNET_POOL_UNAVAILABLE" not in second["guard_reasons"]


async def test_missing_ranking_preserves_strategy_stop(august_panel: Panel, tmp_path: Path) -> None:
    class FailingPool(FakePool):
        independent = True

    pool = FailingPool([])
    world = _world(
        august_panel,
        tmp_path,
        pool=pool,
        universe_refresh=True,
        exits=ExitParams(stop_loss=0.5, cooldown_bars=3, vol_halflife=24),
    )
    engine, venue, market = world["engine"], world["venue"], world["market"]
    await engine.startup()
    bar = market.bar_open_ms(world["cursor"] - 1)
    first = await engine.run_cycle(bar)
    longs = [s for s, w in first["targets"].items() if w > 0 and venue.qty.get(s, 0.0) > 0]
    assert longs, "the august panel should open at least one long"
    victim = longs[0]
    crafted = {}
    for field in ("open", "high", "low", "close", "volume"):
        frame = getattr(august_panel, field).copy()
        if field != "volume":
            frame.loc[frame.index[world["cursor"]], victim] *= 0.7  # one 30% flash-crash bar after the entry
        crafted[field] = frame
    market.panel = Panel(interval="1h", **crafted)
    market.cursor += 1
    engine.state.universe_day = ""
    pool.plan.append(TimeoutError("ranking unavailable"))
    second = await engine.run_cycle(bar + 3_600_000)
    assert "MAINNET_POOL_UNAVAILABLE" in second["guard_reasons"]
    assert all(o["reduce_only"] for o in second["orders"])
    events = {event["symbol"]: event["rule"] for event in second["exit_events"]}
    assert events.get(victim) == STOP_LOSS and second["targets"][victim] == 0.0
    closing = [o for o in second["orders"] if o["symbol"] == victim]
    assert closing and closing[0]["reduce_only"] and closing[0]["status"] == "FILLED"
    assert venue.qty.get(victim, 0.0) == 0.0
    market.cursor += 1
    third = await engine.run_cycle(bar + 2 * 3_600_000)
    assert {e["symbol"]: e["rule"] for e in third["exit_events"]}.get(victim) == COOLDOWN
    assert third["targets"][victim] == 0.0 and venue.qty.get(victim, 0.0) == 0.0
    assert engine.state.exit_states[victim]["cooldown_direction"] == 1
