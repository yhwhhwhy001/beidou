from __future__ import annotations

import asyncio
from typing import Any

import pytest

from beidou_live.demo_recovery import DemoOrders, DemoReconciliationRequired
from beidou_live.engine import LiveEngine
from beidou_live.report_execution import restart_cost
from beidou_live.report_risk import _held_at_snapshot
from beidou_live.state import LiveState
from beidou_live.verify import replay_cycle_state
from beidou_shared.types import OrderOutcomeUnknown, VenueError
from tests.live.test_cycle_deadlines_and_missing_bars import world as world


async def test_optional_metrics_cannot_use_the_order_submission_window(world: dict[str, Any]) -> None:
    engine, clock, venue = world["engine"], world["clock"], world["venue"]
    await engine.startup()
    engine.rebalance_window = 85.785

    async def metrics() -> dict[str, Any]:
        assert venue.order_log
        clock.advance(90)
        return {"stored": {}}

    engine._snapshot_metrics = metrics
    row = await engine.guarded_cycle(world["bar"])
    assert row is not None
    assert row["rebalance_status"] == "completed"


async def test_missing_position_snapshot_leaves_pool_leverage_pending(world: dict[str, Any]) -> None:
    engine, venue, store = world["engine"], world["venue"], world["store"]
    await engine.startup()
    engine.state.pending_pool_leverage = ["BTCUSDT"]
    venue.calls.clear()

    async def position_failure() -> Any:
        raise VenueError("positionRisk exhausted TLS retries")

    venue.positions = position_failure
    assert await engine.guarded_cycle(world["bar"]) is None
    assert not any("place_order" in call or "leverage" in call for call in venue.calls)
    assert store.load().pending_pool_leverage == ["BTCUSDT"]


async def test_metrics_poll_has_its_own_timeout(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    engine = world["engine"]
    engine.metrics_store = object()
    engine.market.client = object()
    monkeypatch.setattr("beidou_live.engine.METRICS_POLL_SECONDS", 0.001)
    cancelled = False

    async def fetch(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal cancelled
        try:
            await asyncio.sleep(1)
        finally:
            cancelled = True
        return {}

    monkeypatch.setattr("beidou_data.metrics_snapshot.snapshot_metrics", fetch)
    assert (await engine._snapshot_metrics())["reason"] == "metrics poll deadline exceeded"
    assert cancelled


async def test_demo_unknown_fill_survives_restart_and_reconciles_by_order_and_quantity(
    world: dict[str, Any],
) -> None:
    engine, venue, store = world["engine"], world["venue"], world["store"]
    engine.demo_orders = DemoOrders(venue, store, engine.state)
    await engine.startup()
    original_submit, original_query = venue.place_order, venue.query_order
    lost_id: str | None = None

    async def lose_receipt(request: Any) -> Any:
        nonlocal lost_id
        assert request.client_order_id in store.load().demo_order_intents
        await original_submit(request)
        lost_id = request.client_order_id
        raise OrderOutcomeUnknown(
            "connection lost after submission", client_order_id=request.client_order_id, symbol=request.symbol
        )

    async def query(symbol: str, key: str) -> Any:
        return None if key == lost_id else await original_query(symbol, key)

    async def no_conditions() -> bool:
        return False

    venue.has_open_algo_orders = no_conditions
    venue.place_order, venue.query_order = lose_receipt, query
    assert await engine.guarded_cycle(world["bar"]) is None
    assert len(venue.order_log) == 1
    assert lost_id and lost_id in store.load().demo_order_intents
    assert store.read_jsonl(store.cycles_path)[-1]["rebalance_status"] == "unknown"

    fresh = LiveEngine(
        engine.config,
        model=engine.model,
        market=engine.market,
        venue=venue,
        clock=engine.clock,
        store=store,
        journal_demo_orders=True,
    )
    assert fresh.demo_orders is not None
    with pytest.raises(DemoReconciliationRequired, match="requires exchange reconciliation"):
        await fresh.demo_orders.recover()
    assert lost_id in store.load().demo_order_intents
    venue.query_order = original_query
    await fresh.demo_orders.recover()
    await fresh.demo_orders.recover()
    assert not store.load().demo_order_intents
    assert len(venue.order_log) == 1
    rows = store.read_jsonl(store.trades_path)
    assert [r["status"] for r in rows] == ["UNKNOWN", "FILLED"]
    assert rows[-1]["reconciled_after_interruption"]


def test_same_bar_reads_original_population_and_seed() -> None:
    state = LiveState(universe=["BTCUSDT", "STRKUSDT"], last_targets={"STRKUSDT": 0.02})
    row = {
        "universe": ["BTCUSDT"],
        "leaving": [],
        "contributions": {"tsmom": {"BTCUSDT": 1.0}},
        "targets": {"BTCUSDT": 0.05},
        "verification_inputs": {
            "universe": ["BTCUSDT"],
            "leaving": [],
            "previous": {"tsmom": {"BTCUSDT": -1.0}},
            "stopped_books": [],
        },
    }
    frozen, inputs = replay_cycle_state(state, row)
    assert frozen.universe == ["BTCUSDT"]
    assert inputs["previous"] == {"tsmom": {"BTCUSDT": -1.0}}
    assert frozen.last_targets == {"BTCUSDT": 0.05}
    assert frozen.last_contributions == row["contributions"]
    older = {k: v for k, v in row.items() if k != "verification_inputs"}
    assert replay_cycle_state(state, older)[0].universe == ["BTCUSDT"]


def test_pool_refresh_is_not_rebalance_and_unknown_is_reported_separately() -> None:
    failed = {"bar_open_ms": 3_600_000, "phase": "ERROR", "universe_update": {"entered": ["STRKUSDT"]}}
    assert restart_cost([failed])["missed_rebalances"] == 1
    assert restart_cost([failed, {**failed, "phase": "OK"}])["missed_rebalances"] == 0
    cost = restart_cost([{**failed, "rebalance_status": "unknown", "orders": [{"status": "UNKNOWN"}]}])
    assert (cost["unknown_rebalance_bars"], cost["missed_rebalances"], cost["status"]) == (1, 0, "ALERT")


def test_full_before_snapshot_rebuilds_even_when_a_held_order_was_skipped() -> None:
    row = {
        "gross_before": 150,
        "equity": 500,
        "positions_before": {"BTCUSDT": {"notional": -100}, "ETHUSDT": {"notional": -50}},
        "skipped": [{"symbol": "BTCUSDT", "reason": "MIN_NOTIONAL"}],
    }
    assert _held_at_snapshot(row) == ({"BTCUSDT": -0.2, "ETHUSDT": -0.1}, 1.0, None)
    row["positions_before"].pop("BTCUSDT")
    weights, coverage, reason = _held_at_snapshot(row)
    assert not weights and coverage == pytest.approx(1 / 3) and reason


def test_pit_coverage_reports_interior_gaps_and_unverified_tails() -> None:
    import pandas as pd

    from beidou_alpha.panel import Panel
    from beidou_alpha.pit_integrity import pit_coverage

    index = pd.date_range("2026-10-28T00:00Z", periods=5, freq="h")
    prices = pd.DataFrame(
        {"PUMPUSDT": [1.0, None, 2.0, 2.0, 2.0], "LUNAUSDT": [2.0, 2.0, 2.0, None, None]}, index=index
    )
    membership = pd.DataFrame(True, index=index, columns=[*prices.columns, "OUT_OF_SCOPE"])
    base = Panel("1h", prices, prices, prices, prices, prices)
    report = pit_coverage(base, membership)
    assert report["member_bars_expected"] == 10
    assert {(g["symbol"], g["kind"], g["bars"]) for g in report["gaps"]} == {
        ("PUMPUSDT", "internal", 1),
        ("LUNAUSDT", "after_last", 2),
    }
    assert not report["complete"]
    complete_prices = prices.fillna(1.4)
    repaired = pit_coverage(
        Panel("1h", complete_prices, complete_prices, complete_prices, complete_prices, complete_prices), membership
    )
    assert repaired["complete"] and repaired["inputs_sha256"] != report["inputs_sha256"]


def test_pit_coverage_includes_eligible_symbols_with_no_downloads() -> None:
    import pandas as pd

    from beidou_alpha.panel import Panel
    from beidou_alpha.pit_integrity import pit_coverage

    index = pd.date_range("2026-10-28T00:00Z", periods=3, freq="h")
    prices = pd.DataFrame({"BTCUSDT": [1.0, 2.0, 3.0]}, index=index)
    membership = pd.DataFrame({"BTCUSDT": True, "ABSENTUSDT": [False, True, True]}, index=index)
    panel = Panel("1h", prices, prices, prices, prices, prices)
    report = pit_coverage(panel, membership, expected_symbols=list(membership.columns))

    assert report["member_bars_expected"] == 5
    assert not report["complete"]
    assert [(row["symbol"], row["kind"], row["bars"]) for row in report["gaps"]] == [("ABSENTUSDT", "no_history", 2)]


def test_followup_main_stops_do_not_count_as_probe_stops() -> None:
    from beidou_cli.governance_cmd import _fold
    from beidou_governance.lifecycle import Book, Candidate, State
    from beidou_governance.policy import Policy
    from beidou_governance.tenure import tenure

    rows = [
        {
            "at": f"2026-10-23T{hour}:00:00+00:00",
            "probes": [
                {"book": "main", "strategy": "tsmom", "stop": True},
            ],
        }
        for hour in ("03", "04", "06")
    ]
    book = Book(candidates={"tsmom": Candidate("tsmom", state=State.MAIN)})
    for row in rows:
        (event,) = tenure([row], book="main", started_at=row["at"], window_anchor="2026-10-23T00:00:00Z").events
        book, _ = _fold(book, "tsmom", event, True, Policy())
    assert book.candidates["tsmom"].state == State.PROBE
    assert book.consecutive_probe_stops == 0


def test_lifecycle_evidence_drops_only_the_verified_terminal_tail() -> None:
    import pandas as pd

    from beidou_alpha.panel import Panel
    from beidou_alpha.pit_integrity import apply_terminal_bars, pit_coverage

    index = pd.date_range("2022-05-13T05:00Z", periods=4, freq="h")
    symbol = "LUNAUSDT"
    prices = pd.DataFrame({symbol: [0.008, 0.008, None, None]}, index=index)
    membership = pd.DataFrame(True, index=index, columns=[symbol])
    panel = Panel("1h", prices, prices, prices, prices, prices)
    row = {
        "last_bar_open": index[1].isoformat(),
        "source": "https://example.com/archive.zip",
        "sha256": "1" * 64,
    }
    adjusted, audit = apply_terminal_bars(panel, membership, {symbol: row})
    assert adjusted[symbol].to_list() == [True, True, False, False]
    assert membership[symbol].all()
    assert audit[symbol]["removed_member_bars"] == 2
    assert pit_coverage(panel, adjusted)["complete"]
    with pytest.raises(ValueError, match="stored last bar"):
        apply_terminal_bars(panel, membership, {symbol: row | {"last_bar_open": index[0].isoformat()}})


async def test_blank_timeout_reports_last_transport_phase_without_dumping_requests(world: dict[str, Any]) -> None:
    engine, store = world["engine"], world["store"]
    await engine.startup()

    async def timed_out(bar: int) -> None:
        engine._cycle_record = {
            "network": [
                {
                    "host": "fapi.binance.com",
                    "path": "/fapi/v1/time",
                    "failure_kind": "dns_tcp",
                    "request_id": "detail",
                },
                {"failure_kind": "cancelled"},
            ]
        }
        raise TimeoutError()

    engine.run_cycle = timed_out
    assert await engine.guarded_cycle(world["bar"]) is None
    error = store.read_heartbeat()["error"]
    assert error == store.read_jsonl(store.cycles_path)[-1]["error"]
    assert "dns_tcp fapi.binance.com/fapi/v1/time" in error and "detail" not in error
