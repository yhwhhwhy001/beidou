"""DL-G7 / R8: the de-escalation ladder, on attributed P&L, with two cycles of grace.

Before this, `Policy.throttle_scalar` and `drawdown_grace_cycles` had no caller anywhere in the tree.
The rungs were written down, versioned, hashed into `policy_digest()` and recorded every cycle - and
nothing consulted them.  That is the same shape as the four other defects found on 2026-09-09: a thing
that looks like a control and controls nothing.

The other half is which ruler it reads.  52% of this account is non-USDT collateral and 73% of its
measured equity change was repricing, so an equity drawdown can be bitcoin moving while the book sits
flat.  T-G7-3 is the test that says so: equity halves, attribution never moves, the ladder does not
fire.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from beidou_governance.policy import Policy
from beidou_live.engine import AccountGate, LiveEngine
from beidou_live.guards import GuardParams
from beidou_live.risk_budget import RiskBudgetParams, attributed_drawdown_state
from beidou_live.state import LiveState, StateStore

BAR = 3_600_000
START = 1_788_400_000_000


class _Alerts:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)


# 0.175 is the k the rungs are derived for since 2026-09-27 (0.60 from 2026-09-14); at a different k the
# scalars below mean something else, which is the dependence `engine._risk_ladder` now clamps rather than hides.
def _engine(tmp_path: Path, *, vol_target: float = 0.175, account_gate: AccountGate | None = None) -> LiveEngine:
    engine = LiveEngine.__new__(LiveEngine)
    engine.config = type(
        "C",
        (),
        {
            "portfolio": type("P", (), {"vol_target": vol_target})(),
            "account_gate": account_gate,
            "guards": GuardParams(),
        },
    )()
    engine.store = StateStore(tmp_path)
    engine.state = LiveState()
    engine.alerts = _Alerts()
    return engine


def _cycle(store: StateStore, index: int, equity: float, **extra: Any) -> int:
    bar = START + index * BAR
    store.append_cycle(
        {"at": f"2026-09-0{1 + index // 24}T00:00:00+00:00", "bar_open_ms": bar, "equity": equity, **extra}
    )
    return bar


def _attribute(store: StateStore, bar: int, total: float) -> None:
    store.append_attribution(
        {"bar_open_ms": bar, "until_ms": bar + BAR, "total": total, "by_strategy": {"tsmom": total}}
    )


# --- T-G7-1: one set of rungs, two instruments -------------------------------------------------


def test_the_profile_and_the_policy_cannot_disagree_about_the_rungs() -> None:
    """The same four numbers live in `live.demo.yaml` and in `Policy`, and nothing joined them.

    They are not redundant - `risk_budget` is P13's monitoring on venue equity and the policy ladder is
    what R8 acts on - but they are the SAME thresholds, and a threshold written twice drifts.  This is
    the join.
    """
    profile = yaml.safe_load(Path("config/live.demo.yaml").read_text(encoding="utf-8"))
    block = profile["risk_budget"]
    rungs = dict(Policy().drawdown_ladder)
    assert rungs[-float(block["deescalate_at"])] == pytest.approx(float(block["deescalate_to"]))
    assert rungs[-float(block["rollback_at"])] == pytest.approx(float(block["rollback_to"]))


# --- T-G7-2: it fires, after the grace ---------------------------------------------------------


async def test_a_thirty_percent_attributed_drawdown_alerts_then_acts_two_cycles_later(tmp_path: Path) -> None:
    """Each loss is stamped with the bar that realised it and reaches the ruler on the NEXT row.

    That row is the cycle that read the income (2026-09-25), so every `_attribute` below is followed by
    the reader's `_cycle` before the ladder looks: the same readings as before, one row later.
    """
    engine = _engine(tmp_path)
    store = engine.store
    bar = _cycle(store, 0, 10_000.0)
    _attribute(store, bar, 0.0)
    bar = _cycle(store, 1, 10_000.0)
    first = await LiveEngine._risk_ladder(engine, bar)
    assert first["enforced"] and first["scalar"] == 1.0 and not first["acting"]

    # the book loses 30% of the account by trading; equity is left alone so only attribution moves
    _attribute(store, bar, -3_000.0)
    bar = _cycle(store, 2, 10_000.0)
    crossed = await LiveEngine._risk_ladder(engine, bar)
    assert crossed["drawdown"] == pytest.approx(-0.30)
    assert crossed["rung"] == 0.13125 and crossed["cycles"] == 1
    assert crossed["scalar"] == 1.0 and not crossed["acting"], "the first crossing must not size anything"
    assert any("不缩仓" in m for m in engine.alerts.sent), engine.alerts.sent

    bar = _cycle(store, 3, 10_000.0)
    held = await LiveEngine._risk_ladder(engine, bar)
    assert held["cycles"] == 2 and held["scalar"] == 1.0 and not held["acting"]

    bar = _cycle(store, 4, 10_000.0)
    acting = await LiveEngine._risk_ladder(engine, bar)
    assert acting["cycles"] == 3 and acting["acting"]
    assert acting["scalar"] == pytest.approx(0.75), "AC-G7: vol_target 0.175 -> 0.13125"
    assert acting["vol_target"] == 0.13125
    assert sum("已生效" in m for m in engine.alerts.sent) == 1

    # deepening past the second rung does not restart the grace - a worse loss must act faster, not slower
    _attribute(store, bar, -1_100.0)  # -41% in total, past the second rung
    bar = _cycle(store, 5, 10_000.0)
    deeper = await LiveEngine._risk_ladder(engine, bar)
    assert deeper["vol_target"] == 0.0875 and deeper["scalar"] == pytest.approx(0.5) and deeper["acting"]

    # and it lifts when the drawdown does, with the recovery said out loud
    _attribute(store, bar, 5_200.0)
    bar = _cycle(store, 6, 10_000.0)
    lifted = await LiveEngine._risk_ladder(engine, bar)
    assert not lifted["acting"] and lifted["scalar"] == 1.0
    assert engine.state.risk_ladder == {}
    assert any("恢复" in m for m in engine.alerts.sent), engine.alerts.sent


# --- T-G7-3: the ruler is the point ------------------------------------------------------------


async def test_an_equity_collapse_the_book_did_not_cause_does_not_move_the_ladder(tmp_path: Path) -> None:
    """Collateral halves; the book realised nothing.  The equity instrument screams, R8 does not act."""
    engine = _engine(tmp_path)
    store = engine.store
    bar = _cycle(store, 0, 10_000.0)
    _attribute(store, bar, 0.0)
    for index, equity in enumerate([9_000.0, 7_000.0, 5_000.0], start=1):
        bar = _cycle(store, index, equity)
        block = await LiveEngine._risk_ladder(engine, bar)
        assert block["scalar"] == 1.0 and not block["acting"]
    assert engine.state.risk_ladder == {}
    assert engine.alerts.sent == []

    from beidou_live.risk_budget import drawdown_state

    rows = store.read_jsonl(store.cycles_path)
    assert drawdown_state(rows, RiskBudgetParams())["value"] == pytest.approx(0.50), "the equity ruler does see it"
    assert attributed_drawdown_state(rows, store.read_jsonl(store.attribution_path), RiskBudgetParams())[
        "value"
    ] == pytest.approx(0.0)


# --- the state has to survive the restart, like `stopped_books` --------------------------------


async def test_a_restart_does_not_hand_the_book_a_fresh_grace(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    store = engine.store
    bar = _cycle(store, 0, 10_000.0)
    _attribute(store, bar, -3_000.0)  # -30%, on the first rung since 2026-09-27
    for index in (1, 2, 3):
        bar = _cycle(store, index, 10_000.0)
        await LiveEngine._risk_ladder(engine, bar)
    assert engine.state.risk_ladder["cycles"] == 3 and engine.state.risk_ladder["acting"]
    store.save(engine.state)

    revived = _engine(tmp_path)
    revived.state = StateStore(tmp_path).load()
    assert revived.state.risk_ladder["acting"], "the breach outlived the process"
    bar = _cycle(store, 4, 10_000.0)
    block = await LiveEngine._risk_ladder(revived, bar)
    assert block["acting"] and block["scalar"] == pytest.approx(0.75), "not a fresh two-cycle grace"


async def test_a_reading_that_cannot_be_taken_does_not_lift_a_standing_action(tmp_path: Path) -> None:
    """ "Cannot compute" is not "recovered" - the failure this repository keeps finding, in one assert."""
    engine = _engine(tmp_path)
    engine.state.risk_ladder = {"cycles": 9, "rung": 0.45, "vol_target": 0.45, "scalar": 0.75, "acting": True}
    bar = _cycle(engine.store, 0, 10_000.0)  # a cycle, but no attribution row lands on it
    block = await LiveEngine._risk_ladder(engine, bar)
    assert not block["enforced"] and block["acting"] and block["scalar"] == pytest.approx(0.75)
    assert block["held_blind"] and "realised nothing" in block["why"]


def test_pnl_on_an_unpriced_bar_reaches_the_next_row_and_newer_pnl_is_reported_pending(tmp_path: Path) -> None:
    """The path is built off priced cycles, so attribution on an unpriced bar used to vanish silently.

    Vanishing understates the drawdown, which is the permissive direction.  Until 2026-09-25 it was
    reported as `orphaned`: the path was keyed on the stamped bar, and the stamp is `state.last_bar_ms`,
    so a cycle that saved state and died before appending its row left a bar income could name and no
    row could take.  Keyed on the reader, that income lands on the next priced row.  What no written row
    has read yet is `pending` - reported, and neither dropped nor folded in.
    """
    store = StateStore(tmp_path)
    bar = _cycle(store, 0, 10_000.0)
    _attribute(store, bar, -100.0)  # read by the 01:00 cycle, which died before appending its row
    _attribute(store, bar + BAR, -200.0)  # read by the 02:00 cycle, stamped with the bar that died
    _cycle(store, 2, 10_000.0)
    _attribute(store, bar + 99 * BAR, -5_000.0)  # a bar no cycle has priced yet
    reading = attributed_drawdown_state(
        store.read_jsonl(store.cycles_path), store.read_jsonl(store.attribution_path), RiskBudgetParams()
    )
    assert reading["enforced"] and reading["rows"] == 2 and reading["path"] == pytest.approx(9_700.0)
    assert reading["pending_rows"] == 1 and reading["pending_pnl"] == pytest.approx(-5_000.0)
    assert reading["value"] == pytest.approx(-0.03), "the pending row is not silently folded in either"


# --- M2 (2026-10-19): mainnet acts on its own rungs, which `Policy` does not hold -------------


async def test_a_mainnet_book_acts_on_its_own_rungs_and_records_them(tmp_path: Path) -> None:
    """-30% crosses demo's first rung and not mainnet's; mainnet's first rung is -49%, at 0.75k of 0.50."""
    engine = _engine(tmp_path, vol_target=0.50, account_gate=AccountGate("fapi.binance.com"))
    store = engine.store
    bar = _cycle(store, 0, 10_000.0)
    _attribute(store, bar, -3_000.0)
    bar = _cycle(store, 1, 10_000.0)
    shallow = await LiveEngine._risk_ladder(engine, bar)
    assert shallow["drawdown"] == pytest.approx(-0.30) and "rung" not in shallow
    # `policy_digest` does not cover these, so the record carries them
    assert shallow["rungs"] == [[-0.49, 0.375], [-0.70, 0.25]]
    _attribute(store, bar, -2_000.0)
    bar = _cycle(store, 2, 10_000.0)
    crossed = await LiveEngine._risk_ladder(engine, bar)
    assert crossed["rung"] == 0.375 and crossed["cycles"] == 1 and not crossed["acting"]
    demo = _engine(tmp_path / "demo")
    _cycle(demo.store, 0, 10_000.0)
    assert "rungs" not in await LiveEngine._risk_ladder(demo, START), "demo's block is unchanged"


async def test_a_mainnet_k_its_rungs_were_not_derived_for_is_refused(tmp_path: Path) -> None:
    engine = _engine(tmp_path, vol_target=0.55, account_gate=AccountGate("fapi.binance.com"))
    _cycle(engine.store, 0, 10_000.0)
    with pytest.raises(RuntimeError, match=r"vol_target 0\.55 needs \(0\.4125, 0\.275\)"):
        await LiveEngine._risk_ladder(engine, START)
