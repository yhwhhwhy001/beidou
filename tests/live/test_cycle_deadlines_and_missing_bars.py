from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from beidou_alpha.panel import Panel
from beidou_live.engine import LiveEngine
from beidou_live.scheduler import NO_WAKE_REASONS
from beidou_live.state import StateStore
from tests.fakes.fake_venue import FakeVenue
from tests.live.fakes import FakeClock, FakeMarketData
from tests.live.test_live_loop import _config, _model, _prices

HOUR = 3_600_000


@pytest.fixture
def world(august_panel: Panel, tmp_path: Path) -> dict[str, Any]:
    market = FakeMarketData(august_panel, 400)
    venue = FakeVenue(balance=10_000, prices=_prices(august_panel, 400))
    clock = FakeClock(market.bar_open_ms(400) + 5_000)
    store = StateStore(tmp_path / "live")
    engine = LiveEngine(_config(tmp_path), model=_model(), market=market, venue=venue, clock=clock, store=store)
    return {
        "engine": engine,
        "market": market,
        "venue": venue,
        "clock": clock,
        "store": store,
        "bar": market.bar_open_ms(399),
    }


async def test_a_slow_presubmit_query_cannot_send_an_expired_order(world: dict[str, Any]) -> None:
    engine, venue, clock = world["engine"], world["venue"], world["clock"]
    await engine.startup()
    engine.rebalance_window = 90.0
    query = venue.query_order

    async def slow_query(symbol: str, client_order_id: str) -> Any:
        result = await query(symbol, client_order_id)
        clock.advance(100)
        return result

    venue.query_order = slow_query
    assert await engine.guarded_cycle(world["bar"]) is None
    assert not venue.order_log


async def test_a_newer_model_bar_cannot_trade_under_the_previous_bar_id(world: dict[str, Any]) -> None:
    engine, market = world["engine"], world["market"]
    await engine.startup()
    engine.rebalance_window = 90.0
    market.cursor += 1
    assert await engine.guarded_cycle(world["bar"]) is None
    assert not world["venue"].order_log


async def test_a_slow_success_records_the_bar_it_crossed(world: dict[str, Any]) -> None:
    engine, clock, store = world["engine"], world["clock"], world["store"]
    cycle = engine.guarded_cycle

    async def slow_cycle(bar: int) -> dict[str, Any] | None:
        result = await cycle(bar)
        clock.advance(4000)
        return result

    engine.guarded_cycle = slow_cycle
    assert await engine.run(cycles=1, immediate=True) == 1
    rows = store.read_jsonl(store.cycles_path)
    missed = [r for r in rows if r.get("reason") in NO_WAKE_REASONS]
    assert [r["bar_open_ms"] for r in missed] == [world["bar"] + HOUR]


async def test_a_delay_before_inputs_produces_no_expired_plan(world: dict[str, Any]) -> None:
    engine, market, clock = world["engine"], world["market"], world["clock"]
    await engine.startup()
    engine.rebalance_window = 90.0
    closed_bars = market.closed_bars

    async def delayed_bars(*args: Any) -> Any:
        clock.advance(100)
        return await closed_bars(*args)

    market.closed_bars = delayed_bars
    assert await engine.guarded_cycle(world["bar"]) is None
    assert not world["venue"].order_log


async def test_a_slow_startup_cannot_extend_trading_into_the_next_closed_bar(world: dict[str, Any]) -> None:
    engine = world["engine"]
    await engine.startup()
    engine.rebalance_window = 7200.0
    world["clock"].advance(3600)
    assert await engine.guarded_cycle(world["bar"]) is None
    assert not world["venue"].order_log
