"""Regression for an all-5x book after the last margin-releasing tier expires."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from beidou_alpha.panel import Panel
from beidou_live.leverage import VOL_TIERS
from tests.live.helpers_construction import live_config_for_profile
from tests.live.test_the_exchange_leverage_follows_each_symbols_vol import _cycles, _orders, _plan, _world


@pytest.mark.parametrize(("size", "affordable"), [(20, 8), (10, 6)])
def test_one_expiring_tier_must_not_force_unrelated_symbols_back_to_auto(size: int, affordable: int) -> None:
    # Losing the last 8x in one jump would lift all three 4x positions to 5x.
    # The intermediate 6x step fits with a drift reserve only in the smaller book.
    config = live_config_for_profile()
    before = {"A": 8, "B": 4, "C": 4, "D": 4}
    plan = _plan(
        {"A": 0.9, "B": 2.2, "C": 1.5, "D": 3.8},
        standing=before,
        tiered=set(before),
        streaks={"A": 167},
        cycles=config.leverage_hysteresis,
        target_notional={"A": 100, "B": -size, "C": size, "D": size},
        change_budget=config.leverage_daily_changes,
    )
    assert plan.wanted == {**before, "A": affordable}
    assert not plan.raised and plan.margin["tiered"] <= plan.margin["auto"]


def test_a_stuck_book_can_recover_in_order_of_margin_release() -> None:
    before = {"low": 5, "high": 5}
    plan = _plan(
        {"high": 1.1, "low": 0.75},
        standing=before,
        tiered=set(before),
        streaks=dict.fromkeys(before, 23),
        target_notional={"high": 30, "low": -100},
        change_budget=2,
    )
    assert plan.wanted == {"high": 4, "low": 6}
    assert plan.margin["tiered"] <= plan.margin["auto"]


def test_bigger_gaps_move_sooner_and_deferred_changes_keep_their_wait() -> None:
    before = {"A": 5, "B": 5, "C": 5}
    args = {"standing": before, "tiered": set(before), "streaks": dict.fromkeys(before, 11), "change_budget": 1}
    sigma = {"A": 0.75, "B": 0.56, "C": 0.56}
    plan = _plan(sigma, **args)
    assert plan.wanted == {"A": 5, "B": 8, "C": 5}
    assert plan.streaks == {"A": 12, "C": 12}
    assert _plan(dict(reversed(sigma.items())), **args).wanted == plan.wanted


def test_zero_quota_never_blocks_brackets_or_a_mandatory_margin_repair() -> None:
    plan = _plan(
        {"A": 0.5, "B": 1.5, "C": 0.3},
        standing={"A": 8, "B": 3, "C": 5},
        tiered={"A", "B", "C"},
        streaks={"C": 123},
        target_notional={"A": 100, "B": 100, "C": 10},
        tables={"A": [(1000, 5)]},
        change_budget=0,
    )
    assert plan.wanted == {"A": 5, "B": 5, "C": 5}
    assert plan.raised == ["B"] and plan.clamped == {"A": 5}
    assert plan.margin["tiered"] <= plan.margin["auto"]


@pytest.mark.parametrize("budget", [0, 1, 5])
def test_no_fabricated_tiers_if_only_auto_is_feasible(budget: int) -> None:
    before = {"a": 5, "b": 5, "c": 5}
    plan = _plan(
        {"a": 1.5, "b": 2.2, "c": math.nan},
        standing=before,
        target_notional=dict.fromkeys(before, 300),
        change_budget=budget,
    )
    assert plan.wanted == before
    assert all(lev in VOL_TIERS for lev in plan.wanted.values())


async def test_daily_budget_survives_restart_and_reasserts_are_free(august_panel: Panel, tmp_path: Path) -> None:
    cfg = {"leverage_daily_changes": 1, "leverage_hysteresis": 1}
    w = _world(august_panel, tmp_path, **cfg)
    await w["engine"].startup()
    [first] = await _cycles(w, 1)
    assert len(first["leverage_tiers"]["sent"]) == 1
    assert w["store"].load().leverage_changes_used == 1
    w2 = _world(august_panel, tmp_path, venue=w["venue"], **cfg)
    await w2["engine"].startup()
    assert w2["engine"].state.leverage_changes_used == 1
    [second] = await _cycles(w2, 1, start=1)
    assert second["leverage_tiers"]["sent"] == {}
    w2["clock"].advance(86400)
    [third] = await _cycles(w2, 1, start=2)
    block = third["leverage_tiers"]
    assert block["reasserted"] and len(block["sent"]) == 4
    assert sum(v != first["leverage_tiers"]["set"][k] for k, v in block["set"].items()) == 1
    assert w2["engine"].state.leverage_changes_used == 1


async def test_refused_increases_do_not_fund_decreases(august_panel: Panel, tmp_path: Path) -> None:
    w = _world(august_panel, tmp_path, leverage_daily_changes=5, leverage_sigma_ref=0.25)
    await w["engine"].startup()
    venue = w["venue"]
    attempted = []

    async def reject(symbol: str, value: int) -> int:
        attempted.append(value)
        raise TimeoutError

    venue.set_leverage = reject
    [row] = await _cycles(w, 1)
    assert attempted and min(attempted) > 5
    assert row["leverage_tiers"]["refused"]
    assert set(row["leverage_tiers"]["set"].values()) == {5}
    assert w["engine"].state.leverage_changes_used >= len(attempted)
    assert _orders(row)


def test_mandatory_cap_cannot_include_a_deeper_discretionary_cut() -> None:
    plan = _plan(
        {"A": 1.1, "B": 0.56},
        standing={"A": 8, "B": 5},
        tiered={"A", "B"},
        streaks={"A": 23, "B": 23},
        target_notional={"A": 30, "B": 100},
        tables={"A": [(1000, 6)]},
        change_budget=5,
    )
    assert plan.clamped == {"A": 6}
    assert plan.wanted == {"A": 6, "B": 8}


async def test_invalid_ack_never_becomes_an_applied_tier(august_panel: Panel, tmp_path: Path) -> None:
    w = _world(august_panel, tmp_path, leverage_daily_changes=5, leverage_sigma_ref=0.25)
    await w["engine"].startup()

    async def invalid(symbol: str, value: int) -> int:
        return 0

    w["venue"].set_leverage = invalid
    [row] = await _cycles(w, 1)
    assert row["leverage_tiers"]["refused"]
    assert set(row["leverage_tiers"]["set"].values()) == {5}


async def test_unknown_standing_does_not_send_unbudgeted_retries(august_panel: Panel, tmp_path: Path) -> None:
    w = _world(august_panel, tmp_path, leverage_daily_changes=1)
    engine = w["engine"]
    await engine.startup()
    await _cycles(w, 1)
    engine.state.leverage_set.pop("SOLUSDT")
    [row] = await _cycles(w, 1, start=1)
    assert not row["leverage_tiers"]["sent"]
    assert "SOLUSDT" not in row["leverage_tiers"]["set"]
    assert engine.state.leverage_changes_used == 1


@pytest.mark.parametrize(("used", "allowed"), [(0, 10), (5, 5), (9, 1), (10, 0)])
def test_ten_daily_changes_do_not_reset_prior_usage(used: int, allowed: int) -> None:
    budget = live_config_for_profile().leverage_daily_changes
    before = dict.fromkeys([f"asset{i}" for i in range(15)], 5)
    plan = _plan(dict.fromkeys(before, 0.3), standing=before, change_budget=budget - used)
    assert sum(plan.wanted[s] != old for s, old in before.items()) == allowed
