# Validation: tsmom — WEAK_PASS

## Range

| key | value |
| --- | --- |
| start | 2021-01-31 01:00:00+00:00 |
| end | 2026-12-09 23:00:00+00:00 |
| bars | 51335 |

## Holdout (KILL-006)

| key | value |
| --- | --- |
| months | 0 |
| note | no tail reserved: every bar was available to this run |

## Book guards / exits (the layers the loop applies)

| key | value |
| --- | --- |
| guards | max_weight=0.1500; max_gross=2.0000; daily_loss_pause=-0.0500 |
| exits | stop_loss=6.0000; stop_loss_price_cap=0.0000; trailing_stop=0.0000; trailing_activate=0.0000; take_profit=6.0000; cooldown_bars=24; vol_halflife=48; bars_per_day=24; min_unit=0.0050; unit_mode=entry; regime_window=0; regime_er_cut=0.0500; regime_tp_scale=0.5000; regime_side=low; stale_carry_bars=2 |
| margin_buffer | structural bound, not a measurement: buffer = (1 + r - c) / (gross * maintenance_margin_rate), and gross <= max_gross, so at mmr 0.005 and max_gross 2.0 it cannot fall below about 100.  Reaching the liquidation line at 1.0 would take one bar losing ~99%, so `liquidation_touches: 0` is arithmetic rather than evidence.  The channel that can actually liquidate this account is collateral repricing (52% non-USDT, KILL-AR-05) and this replay models zero collateral. |

## Best params (full sample)

| key | value |
| --- | --- |
| horizons | 168, 336, 720 |
| horizon_weights | 0.2000, 0.3000, 0.5000 |
| return_weight | 0.4000 |
| slope_weight | 0.2500 |
| persistence_weight | 0.1000 |
| return_scale | 0.2000 |
| slope_scale | 0.0100 |
| entry_threshold | 0.2000 |
| vol_window | 400 |
| crowding_window | 72 |
| crowding_cut | 0.7000 |
| crowding_penalty | 0.5000 |
| momentum_mode | fixed |
| conviction_mode | sign |

## Full sample

| key | value |
| --- | --- |
| bars | 51335 |
| gross_return | 128.6 |
| net_return | 86.7875 |
| annualized_sharpe | 1.8004 |
| annualized_sharpe_gross | 1.9354 |
| max_drawdown | -0.3357 |
| average_absolute_exposure | 1.2024 |
| turnover_units | 526.9 |
| nonzero_target_bars | 51335 |
| hit_rate | 0.5112 |
| cost_share_of_gross | 0.0699 |
| skew | 0.3751 |
| kurtosis | 22.9856 |
| sortino | 2.6055 |
| risk_free_rate | 0.0000 |
| guards | replayed=yes; gross_capped_bars=2252; daily_loss_pause_bars=265; bars=51335; min_margin_buffer=97.8945; liquidation_touches=0 |
| cagr_full_sample | 1.1460 |
| calmar_full_sample | 3.4142 |
| payoff_ratio_bar | 1.0124 |
| cagr_caliber | full-sample drift of the selected book, not the honest-drift bootstrap CAGR median the k decision reads beside vol_target in config/live.demo.yaml |

## Walk-forward (out of sample)

| key | value |
| --- | --- |
| folds | 5 |
| oos_sharpe | 1.7443 |
| oos_windows | 65 |
| oos_window_sharpe_q10 | -1.7602 |
| oos_return | 51.2612 |
| oos_max_drawdown | -0.3357 |
| oos_bars | 47335 |
| oos_t_stat | 4.0645 |
| oos_t_lags | 15 |
| fold_sharpes | 2.0701, 0.5409, 2.2083, 1.3281, 2.5136 |
| fold_consistency | 1.0000 |
| selection_consistent | yes |
| oos_is_full_sample_tail | yes |
| oos_cagr | 1.0796 |
| oos_calmar | 3.2162 |
| best_key_oos_sharpe | 1.7443 |
| selection_exercised | NO fold had a choice to make (single configuration, or every fold picked the same one), so the OOS Sharpe above is the TAIL OF ONE FULL-SAMPLE SERIES, not a selection's out-of-sample record.  D-043 caps such a report at WEAK_PASS: the number stands, the claim that a selection survived out of sample does not.  `registry.py` still admits WEAK_PASS to live use. |

## CPCV

| key | value |
| --- | --- |
| paths | 15 |
| oos_sharpe_mean | 1.7992 |
| oos_sharpe_q05 | 1.3277 |
| oos_sharpe_min | 1.2617 |
| fraction_negative | 0.0000 |
| embargo | 1442 bars, which is shorter than the model's feature lookback (tsmom max(horizons)=720, AlphaModel.warmup_bars 1442).  Training bars AFTER a test block are therefore computed from a window covering it, and `cpcv_evaluate` picks parameters on exactly those bars.  The returns stay causal, so this is selection contamination rather than look-ahead - it makes `fraction_negative`, one of D-020's hard gates, easier to pass than it should be.  Open boundary on the record: see `cpcv_splits`' docstring and docs/analysis/2026-09-13-full-repo-review.md. |

## Multiple testing

| key | value |
| --- | --- |
| n_trials | 374 |
| grid_trials | 2 |
| grid_effective_trials | 2.0000 |
| prior_trials | 172 |
| sharpe_variance_period | 0.0000 |
| candidate_sharpe_annual | 1.8004 |
| expected_max_sharpe_annual | 1.6659 |
| dsr | 0.6280 |
| dsr_p_value | 0.3720 |
| pbo | 0.1410 |
| pbo_combinations | 5000 |
| degradation_slope | -0.9849 |
| prob_oos_loss | 0.0000 |
| noise_null | sharpe_variance_period=0.0000; expected_max_sharpe_annual=1.2213; dsr_p_value=0.0799 |
| ledger_trials | 200 |
| pbo_is_informative | NOT informative and NOT enforced at grid_trials=2: CSCV ranks configurations against each other, and with fewer than four it only says that two curves traded places across sub-periods.  `verdict.decide` skips the gate below four, so a move in this number is not a cost or a gain either. |

## Selection-deflated OOS threshold (D-028)

| key | value |
| --- | --- |
| n_obs | 47335 |
| n_trials | 374 |
| alpha | 0.0500 |
| gate | max_sharpe_quantile |
| variance | 0.0000 |
| threshold_annual | 1.5609 |
| expected_max_annual | 1.2716 |
| p_family | 0.0089 |
| oos_sharpe_annual | 1.7443 |
| caliber | ENFORCED at N=374 (the per-strategy bucket): threshold 1.56, margin +0.18.  REPORTED and never enforced at N=21683 (the whole library): threshold 1.96, margin -0.22, p_family 0.4047.  Which N is the gate is R0 / KILL-AR-01, an operator ruling rather than a property of the arithmetic, and both numbers are printed so the ruling stays arguable from the artefact alone. |

## Power of that gate (D-020 + D-028): what it would have detected

| key | value |
| --- | --- |
| standard error of the OOS Sharpe (annual) | 0.4290 |
| gate (max of the two halves) | 1.5609  [selection binds] |
|   D-028 selection threshold | 1.5609 at N=374, alpha=0.05 |
|   D-020 pass line | 1.0000 |
| P(clear | true annual Sharpe = 1.0) | 9.6% |
| P(clear | true annual Sharpe = 1.2) | 20.0% |
| P(clear | true annual Sharpe = 1.5) | 44.4% |
| P(clear | true annual Sharpe = 2.0) | 84.7% |
| not included in the above | cpcv_fraction_negative, pbo, fold_consistency, cost_stress_x2 (so the true joint power is LOWER) |

## The other caliber (R0: reported, never enforced)

| key | value |
| --- | --- |
| n_obs | 47335 |
| n_trials | 21683 |
| alpha | 0.0500 |
| gate | max_sharpe_quantile |
| variance | 0.0000 |
| threshold_annual | 1.9633 |
| expected_max_annual | 1.7357 |
| p_family | 0.4047 |
| oos_sharpe_annual | 1.7443 |
| power | n_trials=21683; alpha=0.0500; se_annual=0.4290; pass_line_annual=1.0000; selection_threshold_annual=1.9633; gate_annual=1.9633; binding=selection; detects=true_sharpe_annual=1.0000; power=0.0124, true_sharpe_annual=1.2000; power=0.0376, true_sharpe_annual=1.5000; power=0.1401, true_sharpe_annual=2.0000; power=0.5341; excludes=cpcv_fraction_negative, pbo, fold_consistency, cost_stress_x2 |

## Cost stress against that gate (same folds, same N, best_key basis)

| key | value |
| --- | --- |
| x1 | oos=1.74 threshold=1.56 margin=0.18 clears=1.00 |
| x1.5 | oos=1.68 threshold=1.56 margin=0.12 clears=1.00 |
| x2 | oos=1.61 threshold=1.56 margin=0.05 clears=1.00 |

## Slippage stress against that gate (fee held fixed - the grid the question is about)

| key | value |
| --- | --- |
| slip2 | oos=1.74 threshold=1.56 margin=0.18 clears=1.00 |
| slip4.43 | oos=1.70 threshold=1.56 margin=0.14 clears=1.00 |
| slip5.5 | oos=1.68 threshold=1.56 margin=0.12 clears=1.00 |
| slip9.2 | oos=1.61 threshold=1.56 margin=0.05 clears=1.00 |

## Stability

| key | value |
| --- | --- |
| time_split_sharpes | 1.5423, 1.8237, 1.3713, 2.2707 |
| worst_neighbour_degradation | 0.0752 |
| parameter_neighbourhood | crowding_window=down=1.73 base=1.80 up=1.75; entry_threshold=down=1.67 base=1.80 up=1.67; return_scale=down=1.73 base=1.80 up=1.78; vol_window=down=1.80 base=1.80 up=1.80 |
| parameter_neighbourhood_not_perturbed | horizons |

## Sharpe by benchmark-volatility regime (reported, never enforced)

| key | value |
| --- | --- |
| low (annualised vol 0.40-0.70) | sharpe=2.97  bars=15779  window_q10=-0.35 (25 windows) |
| mid (annualised vol 0.70-0.87) | sharpe=1.69  bars=15778  window_q10=-2.42 (16 windows) |
| high (annualised vol 0.87-2.23) | sharpe=0.57  bars=15778  window_q10=-1.76 (24 windows) |
| basis: series | walk_forward oos_returns, the series time_split_sharpes splits |
| basis: state | annualised std, over vol_window_days, of benchmark_returns: equal-weight, zero cost, over the symbols the book could hold at each bar (pit members; every panel symbol if static) |
| basis: vol_window_days | 30 |
| basis: label_on_bar_t_reads | benchmark bars through t-1: what was known when bar t's position was decided |
| basis: cut_points | this sample's own terciles: the state is ex-ante, the cut points are not.  Volatility trends over years, so a tercile is partly a calendar period: read it against time_split_sharpes |
| basis: mean_annual, vol_annual | the tercile's bars' mean x bars_per_year and std (ddof 1) x sqrt(bars_per_year): a mix of terciles is priced from these, since Sharpe ratios do not mix (D-049) |
| basis: window_sharpe_q10 | q10 of the whole non-overlapping 30-day OOS windows that START in the tercile (walk_forward's oos_windows, each filed by its first bar's label); null below 10 windows |

## Against its own basket, out of sample (N2; reported, never enforced)

| key | value |
| --- | --- |
| bars | 47335 |
| book (fold-selected, out of sample) | return=+5126.122%  cagr=+107.957%  sharpe=1.74  max_drawdown=-33.566% |
| basket (pit members at each bar, equal weight, zero cost, rebalanced every bar) | return=-95.893%  cagr=-44.612%  sharpe=-0.25  max_drawdown=-98.691% |
| BTCUSDT buy and hold | return=+57.127%  cagr=+8.722%  sharpe=0.42  max_drawdown=-77.271% |
| constant: book ~ basket (passive market exposure) | beta=-0.08 (t -3.77)  alpha=0.953 bps/bar (t 4.07)  NW lags 48 |
| conditional: book ~ exposure x basket (timing counts as beta here) | beta=0.80 (t 78.90)  alpha=0.501 bps/bar (t 3.83)  NW lags 48 |
| signal state | all long 10.4%  all short 3.5%  two-sided 86.1%  flat 0.0%  net -0.04  gross 1.24 |
| basis: returns | simple per-bar returns; the live D-045 page regresses log returns |
| basis: basket | equal weight, zero cost, rebalanced every bar: a volatile basket's compounded return is mostly drag, so compare Sharpe, not return |
| basis: conditional | exposure is the book's own net exposure, so this fit counts the signal's timing as beta; whether the book is passive market exposure is the constant fit |
| basis: signal_state | signs of the executed positions, flat bars included; the live page counts the signal's +/-1 |

## Concentration by symbol (N3; reported, never enforced)

| key | value |
| --- | --- |
| full sample | top1 +8.261%  top3 +24.612%  of summed net returns +5.1808  (largest: DOGEUSDT +0.4280, SOLUSDT +0.4264, BNBUSDT +0.4207) |
| out of sample | top1 +9.096%  top3 +26.176%  of summed net returns +4.5988  (largest: SOLUSDT +0.4183, BTCUSDT +0.3972, DOGEUSDT +0.3883) |
| OOS Sharpe without its most important name | 1.69 without APEUSDT (book 1.74) |
| basis: units | sums of per-bar simple net returns, not compounded; a share exceeds 100% when other names lost |
| basis: leave_one_out | one symbol's net column dropped; nothing re-priced, weights not renormalised, guards and exits not replayed, so the error has no known sign |

## Grid (full-sample Sharpe per configuration)

- crowding_window=72: sharpe=1.80
- crowding_window=0: sharpe=1.70

## Cost stress (Sharpe)

| key | value |
| --- | --- |
| x1 | 1.8004 |
| x1.5 | 1.7365 |
| x2 | 1.6724 |
| break-even multiple m* (never enforced) | full_sample=15.06  oos=14.33  (mean net return is 0 with turnover and carry costs x m*) |

## Slippage stress (Sharpe; fee fixed)

| key | value |
| --- | --- |
| slip2 | 1.8004 |
| slip4.43 | 1.7561 |
| slip5.5 | 1.7365 |
| slip9.2 | 1.6687 |

## Same book under close_to_close

| key | value |
| --- | --- |
| annualized_sharpe | 1.7833 |

## Verdict

| key | value |
| --- | --- |
| verdict | WEAK_PASS |
| reasons | oos_is_full_sample_tail: no fold had a choice to make (single configuration, or every fold picked the same one), so this OOS is the tail of one full-sample series |
