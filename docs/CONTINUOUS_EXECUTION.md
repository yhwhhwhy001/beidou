# Continuous execution reference

Notes extracted from LiveEngine on the d1415e9b baseline. The historical account measurements below do not describe the current live account.

## _own_trade_ids

Trade ids in the window that came from an order this loop placed (D-032).

An income row names a ``tradeId`` and nothing else about provenance; a userTrades row carries that
id plus the ``orderId``, and every order the loop placed is in trades.jsonl with its order id.  So
the join is income.tradeId -> userTrades.orderId -> our own order ids.

Returns ``None`` when the reconciliation cannot be done - the venue has no userTrades, or the call
failed.  ``None`` means "attribute everything as before", which is the old behaviour: a monitor
that cannot run must not silently reclassify a whole cycle's P&L as somebody else's.

## _note_lost_income_watermark

No `last_income_ms` on a loop that has already run cycles: the watermark was LOST (A3).

The two states are one value apart and mean opposite things.  On a first start `None` is the
truth - there is no earlier income to ingest - and the loop rightly starts the window at now.
On a loop with `cycles > 0` the same `None` means the only copy of the watermark went away
(a state file that would not parse, an edit, a restore from an older copy), and starting the
window at now drops every income row earned since the last real cycle, permanently: the rows
are never re-queried, so they never reach `attribution.jsonl` and M-010's 30-day series has a
hole that reads exactly like a shorter run.  `decay_watch` sees `live_windows` shrink and
cannot tell the two apart, which is why this has to be said out loud at the moment it happens
rather than inferred later.

Says it once per process (`alerts.send` dedups on the key), and leaves the fact for the first
cycle row to carry so the record - not only the operator's channel - holds it.

## _ingest_income

Income rows since the last cycle: strategy attribution plus external cash-flow detection.

Trading income is attributed to the strategies that held the book at
the previous cycle (its bar is recorded on the row).  Deposits,
withdrawals and demo-account resets (E-044: a reset showed up as
TRANSFER rows with the positions simply gone) make equity
non-comparable, so they re-baseline the day-start equity and the
high-water mark and are flagged on the cycle record for the drift
check to skip.

Both ends of the window are on the *venue's* clock (D-030).  ``startTime``/``endTime`` are query
parameters, so unlike a signed request's ``timestamp`` they are not corrected by the -1021 resync:
with the host an hour behind the venue (measured 2026-09-04) the loop asked for an hour-old window
and could not see anything more recent.  Proven the same day: after a manual flatten, 96 rows worth
+23.98 USDT sat at venue times 07:51-07:53 while the loop was querying [06:53, 06:58] and ingesting
nothing.  Income was not lost - it arrived an hour late, attributed to the book held an hour after
it was earned, which is exactly the corruption M-010 cannot tolerate.  The first cycle after this
change queries from the old host-basis watermark to venue-now, one wider window that recovers the
gap; from then on the watermark is venue-basis and the window is contiguous.

FUNDING_FEE rows are the exception (2026-09-27).  The venue stamps them at the settlement and
publishes them later, and this window starts where the last one ended, so a row stamped before
that and published after it was never asked for again: 6 of 507 recorded over 36 settlements.
They are read from a window that trails this one by `FUNDING_SETTLE_LAG_MS` instead
(`_settled_funding`), and one stamped before `since` was paid by the book BEFORE
`last_contributions` - the cycle in between has traded - so it is credited to that book, under
its bar, in a record of its own (`_late_funding_record`).

## _settled_funding

FUNDING_FEE rows of ``(last_funding_ms, now - FUNDING_SETTLE_LAG_MS]``: (late, current, window).

Late is stamped before ``since``, so paid by the book before `last_contributions`; current is
the main window's own book.  The same endpoint filtered here rather than by ``incomeType``, so
the port, the paper venue and every fake keep one signature; the other types it returns were
the main window's, read when it was their turn.  Half-open because `/fapi/v1/income` includes
both ends and consecutive windows share one: a row on it belongs to exactly one.  A row whose
stamp cannot be read stays with the current book rather than being dropped.

Not caught: nothing has been written or moved yet, so a failure here costs this cycle and loses
nothing.  Skipping the window instead would leave the funding watermark two books behind the
main one, and a single previous book could no longer say who paid.  That limit holds anyway
when two ingestions land less than the lag apart (a restart's ``--immediate`` cycle re-running
a bar that was just traded): the older part of the stretch is then credited to the newer book,
still counted once, one bar late.

## _risk_ladder

R8 / DL-G7: de-escalate the book on ATTRIBUTED drawdown, after two cycles of grace.

Two sentences in this file and in `risk_budget.py` say the acting is deliberately not
automated, and they are about the equity instrument: 52% of this account is collateral and
73% of its equity moves are repricing, so a rule that de-risked on that reading would pay a
real cost for a number that was never about the book.  `attributed_drawdown_state` takes that
term out - which is what makes this one defensible, and the only reason it acts (R8, KILL-AR-05).

The rungs and the grace live in `Policy`, so they are inside `policy_digest()` and the loop
already records that every cycle (R9).  Changing one is visible in the record without anything
further being added here.  The RULE they parameterise lives in
`beidou_alpha.overlays.ladder.ladder_step`, pure and replayable; what is left in this method is
the I/O it needs - read the record, persist the standing rung, page the operator - and no
branch of its own.  Before that split the state machine could not be evaluated without an
engine, so four `scratchpad/` scripts rewrote it and D-035 cites numbers they produced.

The grace is two cycles: the first crossing alerts and does nothing, because a single late
income page or one outsized fill must not halve the risk budget by itself.  The record needs no
special "before" and "after" rows - every cycle already carries this block, so the transition
is the pair of adjacent cycles.  It is deliberately NOT written to
`governance/transactions.jsonl`: that file is a registry-digest chain and `closed()` reads it as
one, so a row that changes no registry digest would break the chain it is meant to prove.

## Collateral and equity

exposure throttle (D-015): one scalar on the whole book, driven by venue equity vs its high-water mark

READ THIS BEFORE ENABLING `drawdown_throttle`.  The ruler here is VENUE equity, which on a
multi-assets-margin account moves with the collateral's own price: L1-10 measures 52% of this
account as collateral and 73% of its equity moves as repricing.  So a BTC selloff prints a
drawdown against a high-water mark this book never earned, and the throttle would de-risk the
strategy for a reason that has nothing to do with the strategy - in the bar where cutting
exposure is most expensive.  R8's ladder measures `attributed_drawdown_state` precisely to
take that term out (`_risk_ladder`'s docstring says so in as many words), so the system holds
two rulers for one question and only one of them is clean.

The line below runs anyway, every cycle, because `equity_hwm` is state and not a decision -
`config.throttle` is disabled, `drawdown_scalar` returns 1.0, and nothing downstream moves.
The trap is that the mark is ACCUMULATING while the rule that reads it is off: whoever flips
`drawdown_throttle.enabled` inherits a peak set by a collateral price, possibly months old,
and the throttle bites from its first cycle.  Enabling it therefore means re-deriving D-017
at today's `vol_target` (the config says that much) AND re-basing this mark - or moving it
onto the attributed series the ladder already computes, which is the repair that would leave
one ruler instead of two.  `_ingest_income` re-bases it on external flows only, which is a
different question (money arriving) from this one (the denominator is not the book).

## Backup and restore

The 2026-10-02 D8 decision retains 14 private nightly archives outside the checkout.
Local backup protects against accidental overwrites. A separate disk or host is still
required for machine loss. Restore only into fresh private staging. Preserve the
protective-order journal and local kill switch. Do not transfer a process lock or approval.
Reconcile against the venue before any activation, including an apparently clean restore.

## Fill timing and delayed funding

Each order records its own completion time. The serial path reads the clock after a fill.
The concurrent path passes the time that order finished. M-Q03 uses that timing to measure
bar-hours held by a late entry. L1-04 and M-Q08 compare the actual fill with the decision bar
close, the continuous-market reference for the next bar's open. The venue's snapshot mark
reflects a different time and price basis. The 10 bps budget includes fees.

Delayed funding goes to the previous book and its bar, using `income_prev_*`. Funding carries
no trade ID. The ownership check receives an empty set to mark provenance as resolved for
this purpose. Before the first book exists, log the funding amount without allocating it to
a strategy.
