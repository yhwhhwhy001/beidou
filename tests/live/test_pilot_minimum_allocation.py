"""Small budget batches must not borrow across sides or raise original quantities."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from beidou_live.mainnet_approval import approval_fingerprint
from beidou_live.mainnet_execution import ALLOCATION_ENV, PLANNED_GROSS_ENV, MainnetLimits, budget_risk_increases
from beidou_live.rebalancer import PlannedOrder
from beidou_live.reconciler import Snapshot
from beidou_shared.types import AccountState, InstrumentRules, Position, Side

LIMIT = MainnetLimits(D(10), D(10), D(40), D(1), 10, D(150), D(34), "side_minimum")
SYMBOLS = "ABCDEFGHIJKL"
RULES = {s: InstrumentRules(s, D(".01"), D("1"), D("1"), D("5")) for s in SYMBOLS}
ORDERS = [PlannedOrder(s, Side.BUY if i < 4 else Side.SELL, D(10), False, s, 0, 0, 0, 1) for i, s in enumerate(SYMBOLS)]


def snapshot() -> Snapshot:
    return Snapshot(AccountState(150, 150, 150, {}), {}, dict.fromkeys(SYMBOLS, 1.0))


def test_separate_side_budgets_and_stable_tie_break() -> None:
    snap = snapshot()
    assert not budget_risk_increases(ORDERS, snap, replace(LIMIT, allocation="proportional"), RULES)[0]
    planned, skipped, info = budget_risk_increases(ORDERS, snap, LIMIT, RULES)
    assert len(planned) == 6 and len(skipped) == 6
    assert sum(o.quantity for o in planned if o.side == Side.BUY) == 10
    assert sum(o.quantity for o in planned if o.side == Side.SELL) == 20
    assert info["planned_add_usdt"] == 30
    assert set(budget_risk_increases(ORDERS[::-1], snap, LIMIT, RULES)[0]) == set(planned)


@pytest.mark.parametrize("cap", [1, 4, 5, 10, 17, 25, 34, 39])
def test_limits_steps_and_existing_positions(cap: int) -> None:
    snap = snapshot()
    snap.positions["A"] = Position("A", 8, 1, 1)
    snap.prices["F"] = 0.99
    orders = [replace(o, quantity=D(3 + i)) for i, o in enumerate(ORDERS)]
    planned, skipped, info = budget_risk_increases(orders, snap, replace(LIMIT, planned_gross_usdt=D(cap)), RULES)
    assert len(planned) + len(skipped) == len(orders)
    assert sum(o.quantity for o in planned) <= max(0, cap - 8)
    assert all(o.symbol != "A" and o.quantity * D(str(snap.prices[o.symbol])) >= 5 for o in planned)
    assert all(o.quantity <= min(10, orders[SYMBOLS.index(o.symbol)].quantity) for o in planned)
    assert info["standing_gross_usdt"] == 8


def test_duplicate_symbol_blocks_batch() -> None:
    planned, skipped, info = budget_risk_increases([*ORDERS, ORDERS[0]], snapshot(), LIMIT, RULES)
    assert not planned and info["blocking_reason"] == "BATCH_DUPLICATE_SYMBOL"
    assert len(skipped) == 13


def test_allocation_is_explicit_budgeted_and_approval_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "ORDER_USDT": 10,
        "SYMBOL_USDT": 10,
        "GROSS_USDT": 40,
        "DAILY_LOSS_USDT": 1,
        "LEVERAGE": 10,
    }.items():
        monkeypatch.setenv("BEIDOU_MAINNET_MAX_" + name, str(value))
    monkeypatch.setenv(ALLOCATION_ENV, "side_minimum")
    monkeypatch.delenv(PLANNED_GROSS_ENV, raising=False)
    with pytest.raises(ValueError, match="budgeted"):
        MainnetLimits.from_env(paper_balance=150)
    monkeypatch.setenv(PLANNED_GROSS_ENV, "34")
    assert MainnetLimits.from_env(paper_balance=150) == LIMIT
    monkeypatch.setenv(ALLOCATION_ENV, "typo")
    with pytest.raises(ValueError, match="budgeted"):
        MainnetLimits.from_env(paper_balance=150)
    monkeypatch.delenv(ALLOCATION_ENV)
    default = MainnetLimits.from_env(paper_balance=150)
    assert default.allocation == "proportional"

    def approval(limits: MainnetLimits) -> str:
        return approval_fingerprint(
            profile={},
            paths=[],
            universe=SYMBOLS,
            api_key="fake",
            limits=limits,
            equity_cap=160,
            mode="attended",
            cycles=1,
        )

    assert len({approval(LIMIT), approval(default), approval(replace(LIMIT, leverage=5))}) == 3
