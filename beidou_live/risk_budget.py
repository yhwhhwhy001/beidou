"""P13's pre-registered monitoring: is the book still inside the risk budget it was sized for?

`vol_target` is 0.175 against 70% of tradable USDT (2026-09-27, D-035 under honest drift); 0.60 against 70%
of total equity from 2026-09-14; before that 0.30 against 50%, from a bootstrap whose q95 sat at
-43.7%/-49.5%.  That bootstrap resamples weekly blocks, so it keeps
within-week autocorrelation and destroys the multi-month regime structure real bear markets have — it is
optimistic by construction, and the de-escalation ladder below is what covers the gap.  The thresholds were
written before the change went live and are not renegotiated when they fire.  Acting on the EQUITY reading
is deliberately not automated; R8 acts on the attributed one, in the loop (`LiveEngine._risk_ladder`).

Every metric here refuses to read zero when it cannot be computed (the failure this project keeps
finding): a window with too few bars, or one straddling a construction change, reports `enforced: false`
with the reason rather than a number that looks like a pass.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

from beidou_alpha.registry import MAIN_BOOK
from beidou_live.construction import canonical_construction
from beidou_live.cycle_record import latest

DAY_MS = 86_400_000


@dataclass(frozen=True)
class RiskBudgetParams:
    # 2026-09-27 (policy 0.3.6): re-derived with k 0.60 -> 0.175 and the -70% budget read on tradable
    # USDT at factor 1.7479, by the shipped rule transcribed (see `Policy.drawdown_ladder`, which is what
    # ACTS - these four are the reporting copy and the two must not disagree).  0.49/0.70/0.45/0.30 were
    # k=0.60's.  A mismatch here does not raise; it just makes `action` describe a rung the ladder does not have.
    deescalate_at: float = 0.2803  # drawdown from the high-water mark -> step vol_target down
    rollback_at: float = 0.4005  # -> all the way back
    deescalate_to: float = 0.13125
    rollback_to: float = 0.0875
    vol_band: tuple[float, float] = (0.1516666667, 0.2216666667)  # k=0.175, k=0.30 pair's width; profile rules
    vol_window_days: int = 30
    min_vol_bars: int = 240  # ten days of hourly cycles before the vol estimate says anything
    # M-Q08 states the bar as "slippage <= 2x model", so it is expressed that way rather than as a
    # standalone number: a constant drifts away from the model it is supposed to track.  The old
    # `max_slippage_bps: 10.0` was set "against the cost model's 7 bps" - but 7 is `turnover_bps`,
    # which bundles the 5 bps taker fee with 2 bps of slippage, while this instrument measures price
    # slippage alone.  A fee-inclusive budget judging a fee-exclusive measurement, at 2.5x the stated
    # bar, could not fail: the measured +4.3 bps sat outside M-Q08's 4 and well inside the gate's 10.
    model_slippage_bps: float = 2.0  # what the backtest's cost model charges for slippage
    slippage_multiple: float = 2.0  # M-Q08's "2x"
    slippage_window_days: int = 30
    min_slippage_fills: int = 30
    # M-Q03 (DL-L4 / RISK-P2).  Transcribed from the 2026-09-06 remediation plan's own row - baseline
    # "稳态 0/8", bar "<= 5% / 0" - rather than chosen here, for the same reason `model_slippage_bps`
    # is: the numbers existed, in force, in a document, with nothing reading them.  The share is
    # counted PER CYCLE, which is the reading KILL-R6 explicitly allowed ("或至少按周期计") and the
    # reading its own 0/8 baseline was taken in; the plan's preferred bar-hour weighting needs how long
    # a late-entered position was HELD, and no file records that.  See `reports.restart_cost`.
    max_late_cycle_share: float = 0.05
    max_missed_rebalances: int = 0
    guard_window_days: int = 90
    bars_per_year: float = 8760.0
    # The USDT the account's P&L is counted from (operator, 2026-09-30).  An account fact, declared, not read
    # off the record: a demo reset and a real deposit both land as TRANSFER rows.  5000 is the USDT balance after
    # the 2026-09-04 demo reset (E-044).  None prints none rather than a P&L counted from zero.
    usdt_baseline: float | None = 5000.0

    def __post_init__(self) -> None:
        if not 0 < self.deescalate_at < self.rollback_at < 1:
            raise ValueError("need 0 < deescalate_at < rollback_at < 1")
        if not 0 < self.vol_band[0] < self.vol_band[1]:
            raise ValueError("vol_band must be an increasing positive pair")

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> RiskBudgetParams:
        if "max_slippage_bps" in payload:
            raise ValueError(
                "max_slippage_bps is retired: the bar is M-Q08's '<= 2x model', so set model_slippage_bps "
                "and slippage_multiple instead.  Left as a plain key it would be dropped here without a "
                "word, and a threshold that silently does nothing is worse than no threshold (L1-04)"
            )
        known = {key: payload[key] for key in cls.__dataclass_fields__ if key in payload}
        if "vol_band" in known:
            low, high = known["vol_band"]
            known["vol_band"] = (float(low), float(high))
        return cls(**known)

    @property
    def max_slippage_bps(self) -> float:
        return self.model_slippage_bps * self.slippage_multiple


def _latest_ms(rows: Sequence[Mapping[str, Any]]) -> int:
    return int(rows[-1].get("bar_open_ms") or 0) if rows else 0


def collateral_share(*, equity: float, usdt_equity: float | None) -> dict[str, float | None]:
    """L1-10: the part of `equity` that is collateral rather than the book's own currency.

    The demo account is on multi-assets margin, so `totalMarginBalance` - what `drawdown_state` and the
    vol sizing divide by - carries non-USDT assets valued at mark.  BTC moves and measured equity moves
    with it on a bar where the book did nothing, so a drawdown reading that trips the ladder can belong
    to BTC rather than to the strategy.

    Reported, never enforced, and deliberately NOT subtracted from the equity the book sizes on: changing
    that denominator changes every position size, which is a construction change - it resets M-010's
    window and is the operator's decision on its own merits, not a bug fix. What was missing is that the
    divergence was invisible, and that is what this closes.

    `None` rather than 0.0 when the venue did not report a USDT balance: zero would read as "all of it is
    collateral", which is the opposite of "we do not know" - the `metrics_parity` lesson again.
    """
    if usdt_equity is None or equity <= 0:
        return {"equity": equity, "usdt_equity": usdt_equity, "collateral": None, "share": None}
    collateral = equity - usdt_equity
    return {"equity": equity, "usdt_equity": usdt_equity, "collateral": collateral, "share": collateral / equity}


def _latest_collateral_share(rows: Sequence[Mapping[str, Any]]) -> float | None:
    """The newest cycle that recorded one; ``None`` when none did (the field is newer than the log)."""
    block = latest(rows, "collateral")
    share = block.get("share") if isinstance(block, Mapping) else None
    return float(share) if isinstance(share, int | float) else None


def collateral_drift(rows: Sequence[Mapping[str, Any]], attribution: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """How much of the window's equity change was collateral being repriced rather than the book trading.

    The operator ruled on 2026-09-08 (audit question 3) that the denominator stays total equity: it is
    the venue's own margin basis, and under cross margin the collateral really does absorb losses.  That
    ruling makes a pro-cyclical amplifier a NAMED accepted risk rather than an oversight - every weight
    is a fraction of an equity that is 52% non-USDT, so collateral up 10% is every target notional up
    5.2%, and the backtest models no collateral at all.

    An accepted risk with no instrument is a sentence, which is the failure this repository keeps
    finding, so this is the instrument.  It measures and changes nothing.

    The reading is NOT a stable level, and saying so is the point of `direction` below.  Over the first
    23 cycles that recorded a collateral reading (2026-09-07T15:00Z onward) it was 73% - equity -60.11
    against attributed P&L -16.19 - and that number was written into this docstring, into the governance
    plan's §12 and into a test's `assert 0.72 < share < 0.74` as though it described the account.  Over
    the 47 cycles available on 2026-09-09 the same instrument reads 106.8%: equity +36.41 while the book
    was DOWN 2.48.  Both readings are correct and they are not the same kind of statement, so what is
    reported beside the number is which SIDE of 1.0 it sits on, which is a fact about signs rather than
    a level: above 1 the account's equity direction no longer tells you the book's P&L direction.

    Reported, never subtracted.  Subtracting it would silently turn this into the USDT-denominator book
    the operator did not choose.
    """
    priced = [row for row in rows if isinstance((row.get("collateral") or {}).get("equity"), int | float)]
    if len(priced) < 2:
        return {"enforced": False, "reason": f"needs 2 cycles with a collateral reading, has {len(priced)}"}
    first, last = priced[0]["collateral"], priced[-1]["collateral"]
    equity_change = float(last["equity"]) - float(first["equity"])
    since = int(priced[0].get("bar_open_ms") or 0)
    attributed = sum(float(row.get("total") or 0.0) for row in attribution if int(row.get("bar_open_ms") or 0) >= since)
    repriced = equity_change - attributed
    # `None` rather than 0.0 or 1.0 on a flat window: a share of nothing is not a share, and zero
    # would read as "none of it was collateral", which is the opposite of what it would mean.
    share = None if equity_change == 0.0 else repriced / equity_change
    direction = _drift_direction(share)
    return {
        "enforced": True,
        "cycles": len(priced),
        "equity_change": equity_change,
        "attributed_pnl": attributed,
        "collateral_repricing": repriced,
        "repricing_share": share,
        "direction": direction,
        # The one thing a reader of the equity line needs to be told, and the only line this instrument
        # draws.  It is definitional, not calibrated: see `ACCOUNT_MISLEADS_ABOVE`.
        "account_misleads": direction == "book_opposed",
        "collateral_share": _latest_collateral_share(rows),
    }


# The only boundary in this instrument, and there is nothing here to tune.  At `repricing_share` above
# 1 the collateral moved further than the whole equity change, which is the same statement as "the
# book's P&L and the account's equity have OPPOSITE signs" - so below it the equity line still tells a
# reader which way the book went, and above it that reading is wrong.  Moving this off 1.0 would be
# choosing a level, which is exactly the mistake the pinned "73%" made.
ACCOUNT_MISLEADS_ABOVE = 1.0


def _drift_direction(share: float | None) -> str:
    """Which of the three things a window can be, by sign rather than by magnitude.

    ``book_opposed`` is the flagged one because it is the only one that makes the account's own equity
    line misleading about the book.  ``collateral_opposed`` (share below 0) is the other disagreement -
    the book carried more than the whole move and the collateral pushed back - and it is deliberately
    NOT flagged: the equity sign still tells you the book's sign there, so folding the two together
    would leave the flag meaning "the parts disagree", which nobody can act on.
    """
    if share is None:
        return "flat"
    if share > ACCOUNT_MISLEADS_ABOVE:
        return "book_opposed"
    if share < 0.0:
        return "collateral_opposed"
    return "same_direction"


def drawdown_state(rows: Sequence[Mapping[str, Any]], params: RiskBudgetParams) -> dict[str, Any]:
    """Drawdown from the high-water mark, with the mark reset at every re-baselined cycle.

    Re-basing matters on this venue: the demo account resets, and a reset shows up as a TRANSFER row
    rather than as a loss.  Carrying a pre-reset peak forward would report a drawdown nobody suffered.
    Note the direction of the remaining error honestly: the mark is NOT reset on a construction change,
    so a drawdown that began under the old vol target still counts here.  That is deliberate — the budget
    is the operator's capital, not this construction's track record — but it does mean the ladder can
    fire on a loss the current book did not cause.
    """
    peak = drawdown = 0.0
    equity = None
    baseline_at: str | None = None
    bars = 0
    for row in rows:
        value = row.get("equity")
        if not isinstance(value, int | float) or value <= 0:
            continue
        if (row.get("external_flows") or {}).get("rebaselined"):
            peak = float(value)
            baseline_at = str(row.get("at") or "")
        equity = float(value)
        bars += 1
        if baseline_at is None:
            baseline_at = str(row.get("at") or "")
        peak = max(peak, equity)
        drawdown = max(drawdown, 0.0 if peak <= 0 else 1.0 - equity / peak)
    action: str | None = None
    if drawdown >= params.rollback_at:
        action = f"vol_target -> {params.rollback_to}"
    elif drawdown >= params.deescalate_at:
        action = f"vol_target -> {params.deescalate_to}"
    return {
        "value": drawdown,
        "equity": equity,
        "peak": peak or None,
        "baseline_at": baseline_at,
        "bars": bars,
        "deescalate_at": params.deescalate_at,
        "rollback_at": params.rollback_at,
        "action": action,
        # L1-10 measured this and the daily report printed it four blocks away from the ladder that
        # divides by the same equity.  On 2026-09-07, 52.3% of it was non-USDT collateral, so a -35%
        # reading here can belong to BTC rather than to the book.  Reported beside the reading, never
        # subtracted from it: that denominator is a construction decision, not a bug fix (L1-10).
        # `None` rather than 0.0 when no cycle recorded it - zero would read as "none of it is".
        "collateral_share": _latest_collateral_share(rows),
    }


def usdt_drawdown_state(rows: Sequence[Mapping[str, Any]], params: RiskBudgetParams) -> dict[str, Any]:
    """The drawdown of the money that can actually trade: USDT equity against its OWN high-water mark.

    A fourth ruler on a page whose stated problem was that it already carried three, and the decision it
    overturns said exactly that: on 2026-09-15 a high-water mark recomputed on the USDT series "would be
    a FOURTH ruler" (`reports.giveback_check`), so A-GB01 kept both numerators on total equity and moved
    only the denominator.  What that bought is `giveback_since_hwm_in_usdt_pct`: a total-equity giveback
    over a USDT base, measured on neither series.

    Operator ruling, 2026-09-20 - the drawdown that matters is the one the tradable capital suffered,
    numerator and denominator both.  Collateral cannot open a position, which is the argument that
    already moved M-007's denominator; a percentage of an equity half of which cannot trade is not a
    reading about this book's risk.

    The four readings on the day this was added, all of the same account:

    ==============================================  =======
    `drawdown_state` (total equity, historical max)   5.92%
    `drawdown_vs_hwm_pct` (total equity, current)     3.33%
    `giveback_since_hwm_in_usdt_pct` (mixed)          6.58%
    this, current                                     6.00%
    this, historical max                             11.40%
    ==============================================  =======

    The mixed reading is not merely imprecise.  The two series have DIFFERENT high-water marks - 13 hours
    apart on 2026-09-20, total equity 12,368.22 and USDT 6,647.18 - so its numerator and its denominator
    are not measured from the same moment.  And the gap is not cosmetic at depth: at 2026-09-16T02:00Z,
    where this ruler reads its historical max of 11.40%, the page printed 5.92%.

    `value` is CURRENT and `max_drawdown` is the deepest ever, both positive.  Stated because the two
    functions above disagree about which one `value` means - `drawdown_state` reports the historical max
    there and `attributed_drawdown_state` the current distance, negative - and that disagreement is how
    "回撤是多少" was answered with 5.92% when the question was about today.

    Reported, never acted on.  `rungs_in_this_denominator` says what P13's ladder would be asking for if
    the budget were declared in this unit, so that ruling can be made with the number in hand rather than
    after the fact - the shape `attributed_drawdown_state.equity_over_peak` already keeps, and for the
    same reason: moving a rung changes when the book de-risks, which is a risk decision and not a
    reporting one.  The conversion assumes the loss lands in USDT, which is what settlement does and what
    the record shows: over the 269 cycles carrying both readings, 5.25% of the summed absolute equity
    moves were the collateral line moving (range 62.09 U, 1.09% of its mean, against BTC's own 7.28%).
    """
    peak = current_dd = max_dd = 0.0
    usdt: float | None = None
    peak_at = deepest_at = baseline_at = None
    bars = 0
    for row in rows:
        value = (row.get("collateral") or {}).get("usdt_equity")
        if not isinstance(value, int | float) or value <= 0:
            continue
        usdt = float(value)
        if (row.get("external_flows") or {}).get("rebaselined"):
            peak = usdt
            baseline_at = str(row.get("at") or "")
        bars += 1
        if baseline_at is None:
            baseline_at = str(row.get("at") or "")
        if usdt >= peak:
            peak, peak_at = usdt, str(row.get("at") or "")
        current_dd = 0.0 if peak <= 0 else 1.0 - usdt / peak
        if current_dd > max_dd:
            max_dd, deepest_at = current_dd, str(row.get("at") or "")
    if usdt is None:
        return {
            "enforced": False,
            "why": "没有周期记录 collateral.usdt_equity，可动用资金没有序列可以量",
            "value": None,
            "max_drawdown": None,
            "bars": 0,
        }
    # How much deeper the same loss reads here than on total equity, from each series' OWN peak - which
    # is the whole difference between this ruler and the mixed one.  1.86 on 2026-09-20.
    total_peak = max(
        (float(row["equity"]) for row in rows if isinstance(row.get("equity"), int | float) and row["equity"] > 0),
        default=0.0,
    )
    factor = (total_peak / peak) if peak > 0 and total_peak > 0 else None
    return {
        "enforced": True,
        "value": current_dd,
        "max_drawdown": max_dd,
        "equity": usdt,
        "peak": peak,
        "peak_at": peak_at,
        "deepest_at": deepest_at,
        "baseline_at": baseline_at,
        "bars": bars,
        "vs_total_equity": factor,
        # What the shipped rungs ask for once converted, and the reason this block exists: at 1.86 the
        # rollback rung sits ABOVE a total loss of the tradable money, so in this denominator it cannot
        # be reached by the book alone.  Not a defect in the ladder - it is calibrated on the operator's
        # whole capital, under cross margin, where the collateral really does absorb losses - but it is
        # the number the ruling needs, and nothing printed it.
        "rungs_in_this_denominator": None
        if factor is None
        else {
            "deescalate_at": params.deescalate_at * factor,
            "rollback_at": params.rollback_at * factor,
        },
    }


def _written_at(row: Mapping[str, Any]) -> float | None:
    """When a ledger row was appended (`StateStore._append` stamps `at`), in seconds; ``None`` if unreadable."""
    try:
        stamp = datetime.fromisoformat(str(row["at"]))
    except (KeyError, ValueError):
        return None
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()


def attributed_drawdown_state(
    rows: Sequence[Mapping[str, Any]],
    attribution: Sequence[Mapping[str, Any]],
    params: RiskBudgetParams,
    *,
    usdt_basis: bool = False,
) -> dict[str, Any]:
    """R8's ruler: the drawdown of the equity path with collateral repricing taken out.

    ``drawdown_state`` above reads venue equity, which is the operator's capital and therefore the
    right denominator for P13's budget.  It is the wrong NUMERATOR for a rule that decides whether the
    book is losing money: 52% of this account is non-USDT collateral and, measured over the 23 cycles
    that carried a collateral reading, 73% of the equity change was repricing rather than trading
    (KILL-AR-05).  Read that 73% as one window's reading and not as a property - on 2026-09-09 the same
    instrument reports 106.8% over 47 cycles, i.e. the equity line was rising while the book lost money,
    which strengthens this argument rather than weakening it.  A -35% equity drawdown can be bitcoin, and
    de-risking a book that never lost anything is a real cost paid for a reading that was never about
    the book.

    So the path here is ``base + cumsum(attributed P&L)``: it starts at the account's equity and moves
    only when the book realises something.  The high-water mark re-bases on the same event
    ``drawdown_state`` uses - a cycle whose external flows were re-baselined - because a demo reset
    arrives as a TRANSFER and carrying a pre-reset peak forward reports a drawdown nobody suffered.

    Each income row is added at the row of the cycle that READ it, not at the bar it is stamped with
    (operator ruling 2026-09-25, merged with the 2026-09-27 restart so the daily report and the loop
    change rulers together).  `_ingest_income` stamps `state.last_bar_ms` - the previous cycle, whose
    orders realised the income - while row k's `unrealized` is taken before cycle k's orders.  Added at
    the stamped row, a close counted twice, once in that mark and once as income, and a winning one left
    its spike in the running peak: over the 364 live cycles to 2026-09-24T18:00Z, 331 readings moved,
    0.27pp deeper on average (1.58pp deeper, 0.51pp shallower at the extremes), the last -4.17% for
    -2.89% (`scratchpad/r8_ruler_no_double_count.py`).  By the reading cycle's snapshot the closed
    position has left `unrealized`, so income and mark describe one instant.

    The reader is the first priced row whose bar is later than the stamp:

    * SKIPPED and ERROR rows carry no equity and read nothing onto the path.  Income a failed cycle read
      waits for the next priced row, as does income stamped with a bar whose row never got written.
    * A re-run of the stamped bar (restarts wrote two to five priced rows for 16 bars, the last on
      2026-09-06) is the reader only if written strictly after the income row.  The same second cannot
      be ordered, so it goes to the next bar: that can err by a row, where reading the tie the other
      way could put the income back on the stamped row itself, which is the double count.
    * A baseline row - the first priced row, or a re-baselined one - already holds in its equity what
      its cycle read, so that income is counted in ``in_base_rows`` and not added again.

    Income newer than every written row is ``pending_rows``, off the reading: the last mark still holds
    those positions.  The loop reads before it writes its own row, so both terms now come from the
    same snapshot one cycle back, where only the unrealised one used to.

    Like every metric in this file it refuses to report zero when it cannot compute: a record with no
    priced cycle, or with no income landed past its baseline, says ``enforced: false`` and why.
    """
    # (stamp, when read, file position, total), sorted so the incomes one row reads are a prefix - in
    # any file order, as the per-bar dict this replaced was.
    incomes: list[tuple[int, float | None, int, float]] = []
    for position, row in enumerate(attribution):
        try:
            stamp = int(row.get("bar_open_ms"))  # type: ignore[arg-type]
            incomes.append((stamp, _written_at(row), position, float(row.get("total") or 0.0)))
        except (TypeError, ValueError):
            continue
    incomes.sort(key=lambda item: (item[0], item[1] is None, item[1] or 0.0, item[2]))
    landed_up_to = 0
    base: float | None = None
    path = peak = 0.0
    drawdown = 0.0
    baseline_at: str | None = None
    bars = 0
    used = in_base = 0
    # 2026-09-14: the book's OPEN positions belong in this path.  Taking collateral repricing out is
    # what KILL-AR-05 asked for and is unchanged; taking the book's unrealised P&L out was never part
    # of that and is what made this ladder inert.  Measured over 2021-2026 at k=0.60: the
    # mark-to-market ruler spends 785 bars past the first rung and this one spent 0 - five years and
    # seven months, zero firings, while the book drew down 39.85%.  A momentum book holds its losers,
    # so an income-only ruler learns about a drawdown when it is over.
    #
    # `marked_from` is set at the FIRST row that carries `unrealized`, not at the baseline, so the
    # quantity is continuous across the deploy: the carried term is 0 on that row by construction.
    # Rows written before the field exists contribute nothing and the reading says which ruler it is.
    marked_from: float | None = None
    marked_rows = 0
    for row in rows:
        value = (row.get("collateral") or {}).get("usdt_equity") if usdt_basis else row.get("equity")
        if not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
            continue
        equity = float(value)
        try:
            bar_key: int | None = int(row.get("bar_open_ms"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            bar_key = None
        written, first = _written_at(row), landed_up_to
        while bar_key is not None and landed_up_to < len(incomes):
            stamp, read_at, _, _ = incomes[landed_up_to]
            rerun = bar_key == stamp and read_at is not None and written is not None and written > read_at
            if bar_key <= stamp and not rerun:
                break
            landed_up_to += 1
        landed = incomes[first:landed_up_to]
        if base is None or (row.get("external_flows") or {}).get("rebaselined"):
            base = path = peak = equity
            baseline_at = str(row.get("at") or "")
            bars = 0
            marked_from = None  # a re-baselined path re-anchors the open-position term too
            in_base += len(landed)
        elif landed:
            path += sum(item[3] for item in landed)
            used += len(landed)
        bars += 1
        mark = row.get("unrealized")
        if isinstance(mark, int | float):
            marked_rows += 1
            if marked_from is None:
                marked_from = float(mark)
            carried = float(mark) - marked_from
        else:
            carried = 0.0
        marked = path + carried
        peak = max(peak, marked)
        current = 0.0 if peak <= 0 else marked / peak - 1.0
        drawdown = min(drawdown, current)
    if base is None:
        return {
            "enforced": False,
            "why": "no cycle carried an equity reading, so there is no path to draw down from",
            "value": None,
            "action": None,
            "rows": 0,
        }
    # Income no written row has read yet: in the loop, what this cycle just ingested, because the
    # ladder runs before the cycle appends its row.  Off the reading by design, not lost - the last mark
    # still holds the positions that income closed, and the next row adds it.  Income stamped on a bar
    # no priced cycle covers was dropped as `orphaned` until 2026-09-25; it now lands on the next row.
    pending = incomes[landed_up_to:]
    waiting = {"pending_rows": len(pending), "pending_pnl": sum(item[3] for item in pending)}
    if used == 0:
        return {
            "enforced": False,
            "why": "no income row has landed past the baseline: the book has realised nothing to measure yet",
            "value": None,
            "action": None,
            "rows": 0,
            "base": base,
            "baseline_at": baseline_at,
            **waiting,
        }
    action: str | None = None
    if current <= -params.rollback_at:
        action = f"vol_target -> {params.rollback_to}"
    elif current <= -params.deescalate_at:
        action = f"vol_target -> {params.deescalate_to}"
    return {
        "enforced": True,
        # `value` is the CURRENT distance below the running peak, because that is what a ladder is: a
        # book that recovered is not still down.  `drawdown_state` above reports the deepest reading
        # ever instead - correct for a monitor answering "was the budget ever breached", wrong for a
        # rule that acts, which would then be pinned to the worst hour this account ever had.  Both are
        # returned so neither question has to be answered with the other one's number.
        # negative, so it reads the same way as `Policy.throttle_scalar` takes it
        "value": current,
        "max_drawdown": drawdown,
        # WHICH ruler produced `value`, carried with the number rather than assumed by the reader.  A
        # record whose rows predate `unrealized` reads `attributed_pnl` and means exactly what it used
        # to; one whose rows carry it reads `attributed_pnl+unrealized` and is the book's own
        # mark-to-market with collateral still excluded.  The two are not comparable across the
        # boundary, and a name is the only thing that can say so after the fact.  `_as_read` since the
        # 2026-09-25 fix: income lands on the row that read it, so a close is counted once.  The rows a
        # loop wrote before that restart read the old names, and this is how a reader tells them apart.
        "ruler": "attributed_pnl_as_read+unrealized" if marked_rows else "attributed_pnl_as_read",
        "marked_rows": marked_rows,
        "path": path,
        "peak": peak,
        # How far this reading's denominator has drifted from the equity the POSITIONS are sized off.
        # `value` is `marked / peak - 1`, and `peak` moves only when the book makes a new high; the
        # loss that lands in its numerator is `weight x CURRENT equity`, and 52.65% of this account is
        # BTC collateral.  So a move of x% of the book reads as `x% * equity / peak`: above 1 the rung
        # fires EARLIER than the book's own move, below 1 later.  While the book sits under its own
        # high-water mark the factor has no path back to 1 - `peak` is pinned and equity keeps floating.
        # Measured 2026-09-14 over 287 live cycles: 1.000 at the baseline, 1.0154 eleven days later,
        # above 1 on 261 of them (`scratchpad/r8_denominator_drift.py`).
        #
        # Reported, never applied.  Dividing by current equity instead would change WHEN the ladder
        # fires, which is a risk decision and not a reporting one; this exists so that decision is
        # taken with the number in hand rather than after the drift has already moved the rung.
        "equity_over_peak": (equity / peak) if peak > 0 else None,
        "base": base,
        "equity_basis": "USDT" if usdt_basis else "total",
        "attributed": path - base,
        "baseline_at": baseline_at,
        "bars": bars,
        # Each income row with a readable stamp is counted once: on the path, in a base, or pending.
        "rows": used,
        "in_base_rows": in_base,
        "deescalate_at": -params.deescalate_at,
        "rollback_at": -params.rollback_at,
        **waiting,
        "action": action,
    }


def _vol_targets(rows: Sequence[Mapping[str, Any]]) -> dict[Any, float]:
    """Each construction's ``vol_target`` from the full payload a process writes into its first cycle row."""
    targets: dict[Any, float] = {}
    for row in rows:
        full = row.get("construction_full")
        value = (full.get("portfolio") or {}).get("vol_target") if isinstance(full, Mapping) else None
        if isinstance(value, int | float) and value > 0:
            targets[canonical_construction(row.get("construction"))] = float(value)
    return targets


def realised_vol(rows: Sequence[Mapping[str, Any]], params: RiskBudgetParams) -> dict[str, Any]:
    """Annualised volatility of the live equity path over the window, every return restated at today's k.

    Until 2026-09-30 it answered only on a window holding one construction.  The loop never held one for
    30 days - the longest run from go-live to that day was 9.8 days - so it had never been enforced.  The
    operator ruled that day to read across constructions instead: a vol-targeted book moves in proportion
    to its target, so a return earned under target k_a is restated as r * k_now / k_a.  The target comes
    from the row's own ``book_vol.target`` (every row since 2026-09-17), else from the construction's full
    payload.  A return whose target cannot be found is dropped rather than guessed, and so is one spanning
    more than a bar: after the host slept, the first row carries hours of market in one return.  Inside
    the newest construction nothing is restated, so a window that never changed reads as it always did.

    A bar that absorbed an external cash flow (deposit, demo reset; E-044) is a step in equity, not a
    return, and is skipped - as ``drawdown_state`` and ``reports.drift_check`` already do.  Not
    cosmetic: one +4.7% reset bar adds 0.163 of annualised vol, wider than the [0.26, 0.38] band.
    """
    cutoff = _latest_ms(rows) - params.vol_window_days * DAY_MS
    window = [row for row in rows if int(row.get("bar_open_ms") or 0) >= cutoff]
    priced = [row for row in window if isinstance(row.get("equity"), int | float)]
    known = _vol_targets(rows)

    def target(row: Mapping[str, Any]) -> float | None:
        value = (row.get("book_vol") or {}).get("target")
        if isinstance(value, int | float) and value > 0:
            return float(value)
        return known.get(canonical_construction(row.get("construction")))

    # Canonicalised: a fingerprint field-set change is not a construction change (2026-09-07, twice).
    newest = canonical_construction(priced[-1].get("construction")) if priced else None
    k_now = target(priced[-1]) if priced else None
    bar_ms = round(365 * DAY_MS / params.bars_per_year)
    returns: list[float] = []
    constructions: set[Any] = set()
    rescaled, dropped = 0, {"gaps": 0, "unknown_target": 0}
    for a, b in pairwise(priced):
        if float(a["equity"]) <= 0 or (b.get("external_flows") or {}).get("rebaselined"):
            continue
        if int(b.get("bar_open_ms") or 0) - int(a.get("bar_open_ms") or 0) != bar_ms:
            dropped["gaps"] += 1
            continue
        held = canonical_construction(a.get("construction"))
        scale = 1.0
        if held != newest:
            k_held = target(a)
            if not k_now or not k_held:
                dropped["unknown_target"] += 1
                continue
            scale, rescaled = k_now / k_held, rescaled + 1
        constructions.add(held)
        returns.append((float(b["equity"]) / float(a["equity"]) - 1.0) * scale)
    reading: dict[str, Any] = {"band": list(params.vol_band), "bars": len(returns), "rescaled": rescaled}
    reading |= {"constructions": len(constructions), "dropped": dropped}
    if len(returns) < params.min_vol_bars:
        why = f"只有 {len(returns)} 根可读的 bar，需要 {params.min_vol_bars} 根"
        return {"value": None, "enforced": False, "why": why, **reading}
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / max(1, len(returns) - 1)
    annual = math.sqrt(variance * params.bars_per_year)
    low, high = params.vol_band
    return {"value": annual, "enforced": True, "inside": low <= annual <= high, **reading}


def books_by_symbol(cycle: Mapping[str, Any] | None) -> dict[str, frozenset[str]]:
    """Which books carry each symbol, from one cycle record.  ``{}`` when the record cannot say.

    `contributions` keys by STRATEGY; `books` (written since 2026-09-12) maps strategy -> book.  A
    record from before that field exists answers "I cannot tell", and every caller then reports one
    undivided population rather than guessing that the strategy id and the book name are the same
    thing - they are not, and assuming so is how a reading about one book gets taken on two.
    """
    # The `if cycle` that used to sit on the first line only guarded THAT line; the walk below went
    # on to call `cycle.get` on the same possibly-None record.  Unreachable in practice - an empty
    # record has no `books` either, so the return above fires first - but the guard reads as if it
    # covered the function and it did not.  One early return, so it does.
    if not cycle:
        return {}
    books = cycle.get("books")
    if not isinstance(books, Mapping) or not books:
        return {}
    out: dict[str, set[str]] = {}
    for strategy, scores in (cycle.get("contributions") or {}).items():
        book = books.get(strategy)
        if book is None or not isinstance(scores, Mapping):
            continue
        for symbol, value in scores.items():
            if value:
                out.setdefault(str(symbol), set()).add(str(book))
    return {symbol: frozenset(names) for symbol, names in out.items()}


def books_by_bar(rows: Sequence[Mapping[str, Any]]) -> dict[int, dict[str, frozenset[str]]]:
    """`books_by_symbol` for every cycle that recorded `books`, keyed by its bar: what its books carried.

    A row without `books` is skipped, not keyed, because keyed it replaces an earlier row for the same
    bar.  A SKIPPED row written after the bar already traded (what a restart's `--immediate` cycle writes
    outside its window) is that row: fed every row on 2026-09-23, two of them (09-13T20:00Z, 09-17T15:00Z)
    turned 18 fills into "cannot say", 52/15/52 where the report's rows read 67/18/34.  `reports._cycles`
    drops them already; this keeps the helper right for a caller that does not.
    """
    return {
        int(row["bar_open_ms"]): books_by_symbol(row)
        for row in rows
        if isinstance(row.get("bar_open_ms"), int | float)
        and not isinstance(row.get("bar_open_ms"), bool)
        and row.get("books")
    }


def fill_grouper(books_at: Mapping[int, Mapping[str, frozenset[str]]]) -> Callable[[int, str], str]:
    """Which population a fill at (bar, symbol) belongs to: main_only, overlaid, other or unattributed.

    Operator ruling 2026-09-23 (G9): a fill is split by the books of ITS OWN cycle and the cycle
    before it - the books whose targets it moved between - never by the newest cycle's map.  Split by
    the newest, every fill read main-only once the probe went flat: 119 fills judged as the main
    book's on 2026-09-23, of which 67 are, 18 overlaid (at +12.10 bps) and 34 from cycles whose
    record cannot name the books.  Its own cycle alone misses a close: 4 fills traded a name no book carried
    on that bar, and the cycle before names who held it.  A cycle with no `books` cannot say, and
    neither can a name no book carried on either side: both are unattributed, never guessed.
    """
    bars = sorted(books_at)

    def group(bar_ms: int, symbol: str) -> str:
        own = books_at.get(bar_ms)
        if not own:
            return "unattributed"
        at = bisect_left(bars, bar_ms)
        previous = books_at.get(bars[at - 1], {}) if at > 0 else {}
        carried = own.get(symbol, frozenset()) | previous.get(symbol, frozenset())
        if carried == {MAIN_BOOK}:
            return "main_only"
        if len(carried) > 1:
            return "overlaid"
        return "other" if carried else "unattributed"

    return group


# What the paging line calls each `fill_grouper` population.  It had two names until G9 added `other`
# and `unattributed`, and on 2026-09-23 17:10Z it paged the 34 unattributed fills as 共载.
SPLIT_LABELS = {"main_only": "主书独有", "overlaid": "两本书共载", "other": "其它书独有", "unattributed": "分不出书"}


def _weighted(values: Sequence[float], sizes: Sequence[float]) -> dict[str, Any]:
    """Notional-weighted mean with the standard error the point estimate never carried.

    `n_eff` is Kish's effective sample size: a weighted mean of 34 fills whose notionals differ by
    6x does not carry 34 fills' worth of information, and dividing by the raw count would understate
    the error bar of the number the alert quotes.
    """
    total = sum(sizes)
    if not values or total <= 0:
        return {"value": None, "fills": len(values), "notional": total, "se": None}
    mean = sum(v * w for v, w in zip(values, sizes, strict=True)) / total
    n_eff = total**2 / sum(w * w for w in sizes)
    variance = sum(w * (v - mean) ** 2 for v, w in zip(values, sizes, strict=True)) / total
    return {
        "value": mean,
        "fills": len(values),
        "notional": total,
        "n_eff": n_eff,
        "sd": math.sqrt(variance),
        "se": math.sqrt(variance / n_eff) if n_eff > 0 else None,
    }


def _recovered_price(first: Mapping[str, Any], row: Mapping[str, Any]) -> float | None:
    """Only repair a missing average from an explicit matching reconciliation, never a restart plan."""
    if (
        first.get("status") != "UNKNOWN"
        or first.get("venue_status") != "FILLED"
        or first.get("avg_price") not in (0, "0", "0.0", None)
        or row.get("reconciled_after_interruption") is not True
        or row.get("status") != "FILLED"
        or row.get("venue_status") != "FILLED"
        or first.get("side") not in ("BUY", "SELL")
        or not first.get("symbol")
        or not first.get("client_order_id")
    ):
        return None
    fields = ("client_order_id", "side", "quantity", "executed_qty", "bar_open_ms", "decision_close", "reduce_only")
    if any(first.get(k) is None or first[k] != row.get(k) for k in fields):
        return None
    try:
        price = float(row.get("avg_price") or 0)
        values = (price, float(first["executed_qty"]), float(first["decision_close"]))
    except (ValueError, TypeError, OverflowError):
        return None
    return price if all(math.isfinite(v) and v > 0 for v in values) else None


def one_row_per_order(trades: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The trade log with each venue order once: the row written when it was placed.

    `execute_order` queries before it submits, and a restart that re-runs a bar whose order is already on
    the venue gets back the ack it found under THIS run's plan: the new side, quantity and price beside
    the old order's `executed_qty` and `avg_price`, and `_record_fill` writes that as a row.  It repeats a
    fill the log already holds and can carry the opposite side - order 869468534 is a SELL of 32,080
    1000PEPEUSDT at 2026-09-03T13:00:15Z and, at 13:37:34, a BUY of 33,010 with the same 32,080 filled
    ("already submitted for this bar").  Read twice it doubles the fill, signed by the second row it
    moves a mean the wrong way.

    Keyed by symbol as well as `order_id`, so two symbols' orders cannot merge even if their ids collide;
    a repeat is always the same symbol.  A row without an `order_id` never got an ack, so nothing marks it
    as a repeat and it carries no fill: it is kept.
    """
    # Preserve the incident, original side, decision and time. Reports can use the confirmed
    # price without rewriting the ledger or erasing the first UNKNOWN in the incident history.
    seen: dict[tuple[str, str], int] = {}
    recovered: dict[int, set[float]] = {}
    kept: list[Mapping[str, Any]] = []
    for row in trades:
        if row.get("order_id") not in (None, ""):
            key = (str(row.get("symbol") or ""), str(row["order_id"]))
            if key in seen:
                idx = seen[key]
                price = _recovered_price(kept[idx], row)
                if price is not None:
                    recovered.setdefault(idx, set()).add(price)
                continue
            seen[key] = len(kept)
        kept.append(row)
    for idx, prices in recovered.items():
        if len(prices) == 1:
            kept[idx] = {**kept[idx], "avg_price": next(iter(prices))}
    return kept


def slippage_bps(
    trades: Sequence[Mapping[str, Any]],
    params: RiskBudgetParams,
    *,
    latest_ms: int,
    books_at: Mapping[int, Mapping[str, frozenset[str]]] | None = None,
) -> dict[str, Any]:
    """Notional-weighted adverse fill vs the DECISION BAR CLOSE, against M-Q08's "2x model" bar.

    ``books_at`` (from `books_by_bar`) splits the reading by the books each fill traded for - see
    `fill_grouper` for the rule and for why it is not the newest cycle's map (G9, 2026-09-23).  The
    2026-09-12 ALERT is why: 5.47 bps against a 4 bps bar, which is neither book's number.  The
    fourteen names only the main book holds filled at **0.80 bps**; the four the flow probe adds
    filled at **16.18** (t = 2.31 against the bar, the only one of the three readings that clears
    its own error bar).  An aggregate over two populations describes neither, and this one was about
    to fail a demo-phase success criterion on behalf of a 1/3-fraction probe book.

    The gate is NOT moved here - `inside` still reads the combined number, because which book M-Q08
    judges is an operator's ruling and a criterion that re-points itself when it fires is the shape
    R10 forbids.  What changes is that the split and the error bar are on the page when that ruling
    is made.

    The reference is the decision bar's close because that is what the backtest enters at: weights
    decided on bar t are executed over bar t+1 at its open (`decided.shift(1)` with `open_to_close`),
    and in a continuous market that open is bar t's close.  The venue mark this used to read is an
    index price sampled when the cycle woke; comparing to it answers a question M-Q08 did not ask.

    Rows without `decision_close` - every row written before this field existed - are counted in
    `without_reference` and excluded.  Falling back to the mark is exactly how the wrong number
    would come back, and history is not backfilled.

    Each venue order is read once (`one_row_per_order`): a restart's "already submitted" row is the same
    fill again, possibly under the other side."""
    cutoff = latest_ms - params.slippage_window_days * DAY_MS
    group_of = fill_grouper(books_at) if books_at else None
    values: list[float] = []
    sizes: list[float] = []
    groups: dict[str, tuple[list[float], list[float]]] = {
        name: ([], []) for name in ("main_only", "overlaid", "other", "unattributed")
    }
    by_symbol: dict[str, tuple[list[float], list[float]]] = {}
    without_reference = 0
    for row in one_row_per_order(trades):
        if int(row.get("bar_open_ms") or 0) < cutoff or row.get("flatten"):
            continue
        reference, filled = row.get("decision_close"), row.get("avg_price")
        if reference is None and filled and row.get("executed_qty"):
            without_reference += 1
            continue
        quantity = row.get("executed_qty")
        if not reference or not filled or not quantity:
            continue
        try:
            reference, filled, quantity = float(reference), float(filled), float(quantity)
        except (TypeError, ValueError):
            continue
        if reference <= 0 or filled <= 0 or quantity <= 0:
            continue
        sign = 1.0 if str(row.get("side", "")).upper() == "BUY" else -1.0
        adverse = sign * (filled - reference) / reference * 10_000.0
        size = filled * quantity
        values.append(adverse)
        sizes.append(size)
        symbol = str(row.get("symbol") or "")
        by_symbol.setdefault(symbol, ([], []))
        by_symbol[symbol][0].append(adverse)
        by_symbol[symbol][1].append(size)
        if group_of is not None:
            key = group_of(int(row.get("bar_open_ms") or 0), symbol)
            groups[key][0].append(adverse)
            groups[key][1].append(size)
    fills = len(values)
    notional = sum(sizes)
    whole = _weighted(values, sizes)
    by_group = {name: _weighted(*group) for name, group in groups.items() if group[0]}
    # 2026-09-12 operator ruling: M-Q08 judges the MAIN BOOK.  Its clause is about the execution
    # fidelity of the book whose evidence the demo phase is testing, and a 1/3-fraction probe sleeve
    # already has its own bar for this - `§3 滑点压力 5.5 档` in `validation/book_limits.py`.  The
    # combined number stays computed and printed (the L3 / M-015 shape); what changes is which one
    # `inside` reads.  Where the record cannot split the books the combined reading is judged
    # instead - an unreadable split is not a pass, and every row written before 2026-09-12 is that case.
    # Since G9 the test is per fill: once any fill can be attributed, the main book's own fills are
    # judged, and too few of them is BLIND rather than a fall back to a number that is not the main book's.
    splittable = any(group[0] for name, group in groups.items() if name != "unattributed")
    judged_name = "main_only" if splittable else "combined"
    judged = (by_group.get("main_only") or _weighted([], [])) if splittable else whole
    judged_fills = int(judged["fills"])
    # `is None`, not falsiness: a notional-weighted slippage of exactly 0.0 is a reading, not a gap.
    if judged_fills < params.min_slippage_fills or judged.get("value") is None or notional <= 0:
        # The ruling's honest cost, said in the same breath as the refusal: the main book holds 19 of
        # the 34 fills, so M-Q08 moves from a FAIL it could not support to a BLIND that says how far
        # off an answer is.  BLIND deliberately does not page; it clears itself when the fills arrive.
        return {
            "value": None,
            "limit": params.max_slippage_bps,
            "fills": judged_fills,
            "fills_all_books": fills,
            "judged": judged_name,
            "by_group": by_group,
            "combined": whole,
            "without_reference": without_reference,
            "enforced": False,
            "why": f"{'主书' if judged_name == 'main_only' else '全书'}只有 {judged_fills} 笔成交，"
            f"需要 {params.min_slippage_fills} 笔"
            + (f"；其中 {without_reference} 笔没有 decision_close" if without_reference else "")
            + (
                f"；另有 {len(groups['unattributed'][0])} 笔分不出书，不计入"
                if splittable and groups["unattributed"][0]
                else ""
            ),
        }
    value = float(judged["value"])
    se = judged["se"]
    # Whether the breach can be told from the noise, reported beside the breach rather than instead
    # of it.  On 2026-09-12 the combined reading is 5.47 against 4.0 with se 2.59 - 0.57 SE, which is
    # not a measurement of anything.  `min_slippage_fills` counts fills; it has never asked how much
    # they disagree, and 34 fills with a 12.7 bps spread answer this question no better than 3 do.
    decisive = None if se is None else abs(value - params.max_slippage_bps) > 2.0 * se
    return {
        "value": value,
        "judged": judged_name,
        "limit": params.max_slippage_bps,
        "fills": judged_fills,
        "fills_all_books": fills,
        "without_reference": without_reference,
        "notional": judged.get("notional"),
        "se": se,
        "sd": judged.get("sd"),
        "n_eff": judged.get("n_eff"),
        "decisive": decisive,
        # The whole book as traded, always, whichever reading the bar was taken on.
        "combined": whole,
        "by_group": by_group,
        "worst_symbols": [
            {"symbol": symbol, **_weighted(*rows)}
            for symbol, rows in sorted(by_symbol.items(), key=lambda item: -abs(_weighted(*item[1])["value"] or 0.0))[
                :5
            ]
        ],
        "enforced": True,
        "inside": value <= params.max_slippage_bps,
    }


def guard_firings(rows: Sequence[Mapping[str, Any]], params: RiskBudgetParams) -> dict[str, Any]:
    """How often the two formerly dormant guards actually fire (M-003).

    Reported, never enforced here: the pre-registered test is against the backtest's own frequency, and
    that number lives in a research report rather than in the live state files.  A count that says
    nothing about its comparator is still worth having, because at vol_target 0.15 both were zero.
    """
    cutoff = _latest_ms(rows) - params.guard_window_days * DAY_MS
    window = [row for row in rows if int(row.get("bar_open_ms") or 0) >= cutoff]
    counts = {"DAILY_LOSS_PAUSE": 0, "GROSS_CAPPED": 0}
    for row in window:
        for reason in row.get("guard_reasons") or []:
            if reason in counts:
                counts[reason] += 1
    return {
        "daily_loss_pause_bars": counts["DAILY_LOSS_PAUSE"],
        "gross_capped_bars": counts["GROSS_CAPPED"],
        "bars": len(window),
        "window_days": params.guard_window_days,
    }


def risk_budget_status(
    rows: Sequence[Mapping[str, Any]],
    trades: Sequence[Mapping[str, Any]],
    params: RiskBudgetParams,
    attribution: Sequence[Mapping[str, Any]] = (),
    *,
    usdt_only: bool = False,
) -> dict[str, Any]:
    """Report P13 as ALERT on a breach, BLIND on missing readings, or OK when all readings pass."""
    # Read the USDT field already present in old and new cycle records. Keep rows with missing USDT
    # in place so the volatility window and gap checks still use the recorded bar times.
    equity_rows = (
        [dict(row, equity=(row.get("collateral") or {}).get("usdt_equity")) for row in rows] if usdt_only else rows
    )
    drawdown = drawdown_state(equity_rows, params)
    # R8 uses the live strategy attribution series, independently of the account equity series.
    attributed = attributed_drawdown_state(rows, attribution, params, usdt_basis=usdt_only)
    tradable = usdt_drawdown_state(equity_rows, params)
    volatility = realised_vol(equity_rows, params)
    slippage = slippage_bps(trades, params, latest_ms=_latest_ms(rows), books_at=books_by_bar(rows))
    guards = guard_firings(rows, params)
    reasons: dict[str, str] = {}
    notices: list[str] = []  # breaches read at review rather than paged; `daily_alerts` routes them
    latest_ladder: Mapping[str, Any] = next(
        (row["risk_ladder"] for row in reversed(rows) if row.get("risk_ladder")), {}
    )
    attributed["runtime"] = {key: latest_ladder.get(key) for key in ("scalar", "acting", "drawdown", "grace_cycles")}
    if attributed["enforced"] and tradable["enforced"]:
        peak, current = float(tradable["peak"]), float(tradable["equity"])
        ruler_peak = float(attributed["peak"])
        ruler_drawdown = float(attributed["value"])
        tradable["account_peak_ratio_rungs"] = tradable.pop("rungs_in_this_denominator")
        tradable["r8_constant_peak_sensitivity"] = {
            name: {
                "additional_loss_usdt": loss,
                "usdt_drawdown_at_trigger": (peak - current + loss) / peak,
            }
            for name, threshold in (("deescalate", params.deescalate_at), ("rollback", params.rollback_at))
            for loss in (max(0.0, (threshold + ruler_drawdown) * ruler_peak),)
        }
    if attributed["enforced"] and attributed["action"]:
        reasons[f"r8-{attributed['action']}"] = (
            f"归因回撤 {attributed['value']:.1%}（R8 口径）触线 {attributed['action']}。"
            f"最近记录的执行系数 {latest_ladder.get('scalar', '未核验')}"
        )
    if drawdown["action"]:
        basis = "USDT 权益" if usdt_only else "权益"
        detail = "历史最大值，R8 不据此动作" if usdt_only else "含抵押品重估，R8 不据此动作"
        reasons[f"drawdown-{drawdown['action']}"] = f"{basis}自高水位回撤 {drawdown['value']:.1%}（{detail}）"
    if volatility["enforced"] and not volatility["inside"]:
        low, high = volatility["band"]
        basis_prefix = "USDT 权益" if usdt_only else ""
        code = "vol-low" if volatility["value"] < low else "vol-high"
        reasons[code] = f"{basis_prefix}实现波动率 {volatility['value']:.1%} 已跑出 {low:.0%}-{high:.0%} 区间"
    if slippage["enforced"] and not slippage["inside"]:
        # The breach, its error bar and its split, in the line that pages.  Quoting the point estimate
        # alone is how "5.5 > 4" read as a finding for two days while it sat 0.57 SE from the bar and
        # the main book - the one M-Q08 was written about - filled at 0.80.
        detail = ""
        if slippage.get("se"):
            detail = f"（±{slippage['se']:.1f}，{'可分辨' if slippage.get('decisive') else '与噪声不可分辨'}）"
        split = "；".join(
            f"{SPLIT_LABELS.get(name, name)} {group['value']:.1f} bps/{group['fills']} 笔"
            for name, group in (slippage.get("by_group") or {}).items()
            if group.get("value") is not None
        )
        line = (
            f"滑点（{'主书' if slippage.get('judged') == 'main_only' else '全书合并'}）"
            f"{slippage['value']:.1f} bps 高于假设的 {slippage['limit']:.0f} bps{detail}"
            + (f"；分书读：{split}" if split else "")
        )
        # Operator ruling 2026-10-02 (09-30 system audit, D2 option b2): it pages only when it can be told
        # from noise, |reading - limit| > 2 SE - `decisive`, the test the line above already prints.  From
        # 09-17 it paged every hour at 5.1 +- 2.0 against 4.  `decisive` is None only with no reading at
        # all, and then it pages as before.  M-Q08 reads `slippage` itself, so its judgement does not move.
        if slippage.get("decisive") is False:
            notices.append(line)
        else:
            reasons["slippage"] = line
    unreadable = [
        {"metric": name, "why": str(block.get("why", ""))}
        for name, block in (("realised_vol", volatility), ("slippage", slippage))
        if not block["enforced"]
    ]
    if usdt_only:
        drawdown.pop("collateral_share", None)
        if not tradable["enforced"]:
            drawdown.update(value=None, why=tradable["why"])
            unreadable.append({"metric": "drawdown", "why": str(tradable["why"])})
    return {
        "status": "ALERT" if reasons else ("BLIND" if unreadable else "OK"),
        "reasons": list(reasons.values()),
        "alert_codes": list(reasons),
        "notices": notices,
        "unreadable": unreadable,
        "equity_basis": "USDT" if usdt_only else "total",
        "drawdown": drawdown,
        "attributed_drawdown": attributed,
        "usdt_drawdown": tradable,
        "realised_vol": volatility,
        "slippage": slippage,
        "guards": guards,
    }


__all__ = [
    "ACCOUNT_MISLEADS_ABOVE",
    "RiskBudgetParams",
    "attributed_drawdown_state",
    "books_by_symbol",
    "collateral_drift",
    "drawdown_state",
    "guard_firings",
    "one_row_per_order",
    "realised_vol",
    "risk_budget_status",
    "slippage_bps",
    "usdt_drawdown_state",
]
