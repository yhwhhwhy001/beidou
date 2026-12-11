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
| gross_return | 6.6858 |
| net_return | 5.1534 |
| annualized_sharpe | 1.9397 |
| annualized_sharpe_gross | 2.1669 |
| max_drawdown | -0.1039 |
| average_absolute_exposure | 0.5033 |
| turnover_units | 300.7 |
| nonzero_target_bars | 51144 |
| hit_rate | 0.5107 |
| cost_share_of_gross | 0.1048 |
| skew | 0.9950 |
| kurtosis | 27.9189 |
| sortino | 2.8677 |
| risk_free_rate | 0.0000 |
| guards | replayed=yes; gross_capped_bars=0; daily_loss_pause_bars=0; bars=51335; min_margin_buffer=107.3; liquidation_touches=0 |
| cagr_full_sample | 0.3635 |
| calmar_full_sample | 3.5000 |
| payoff_ratio_bar | 1.0199 |
| cagr_caliber | full-sample drift of the selected book, not the honest-drift bootstrap CAGR median the k decision reads beside vol_target in config/live.demo.yaml |

## Walk-forward (out of sample)

| key | value |
| --- | --- |
| folds | 5 |
| oos_sharpe | 1.8554 |
| oos_windows | 65 |
| oos_window_sharpe_q10 | -1.7846 |
| oos_return | 4.0602 |
| oos_max_drawdown | -0.1039 |
| oos_bars | 47335 |
| oos_t_stat | 4.2575 |
| oos_t_lags | 15 |
| fold_sharpes | 2.2783, 0.9880, 2.3300, 1.1593, 2.5727 |
| fold_consistency | 1.0000 |
| selection_consistent | yes |
| oos_is_full_sample_tail | yes |
| oos_cagr | 0.3499 |
| oos_calmar | 3.3694 |
| best_key_oos_sharpe | 1.8554 |
| selection_exercised | NO fold had a choice to make (single configuration, or every fold picked the same one), so the OOS Sharpe above is the TAIL OF ONE FULL-SAMPLE SERIES, not a selection's out-of-sample record.  D-043 caps such a report at WEAK_PASS: the number stands, the claim that a selection survived out of sample does not.  `registry.py` still admits WEAK_PASS to live use. |

## CPCV

| key | value |
| --- | --- |
| paths | 15 |
| oos_sharpe_mean | 1.9395 |
| oos_sharpe_q05 | 1.5244 |
| oos_sharpe_min | 1.4481 |
| fraction_negative | 0.0000 |
| embargo | 50 bars, which is shorter than the model's feature lookback (tsmom max(horizons)=720, AlphaModel.warmup_bars 1442).  Training bars AFTER a test block are therefore computed from a window covering it, and `cpcv_evaluate` picks parameters on exactly those bars.  The returns stay causal, so this is selection contamination rather than look-ahead - it makes `fraction_negative`, one of D-020's hard gates, easier to pass than it should be.  Open boundary on the record: see `cpcv_splits`' docstring and docs/analysis/2026-09-13-full-repo-review.md. |

## Multiple testing

| key | value |
| --- | --- |
| n_trials | 372 |
| grid_trials | 2 |
| grid_effective_trials | 2.0000 |
| prior_trials | 172 |
| sharpe_variance_period | 0.0000 |
| candidate_sharpe_annual | 1.9397 |
| expected_max_sharpe_annual | 1.6629 |
| dsr | 0.7506 |
| dsr_p_value | 0.2494 |
| pbo | 0.0304 |
| pbo_combinations | 5000 |
| degradation_slope | -0.9931 |
| prob_oos_loss | 0.0000 |
| noise_null | sharpe_variance_period=0.0000; expected_max_sharpe_annual=1.2129; dsr_p_value=0.0379 |
| ledger_trials | 198 |
| pbo_is_informative | NOT informative and NOT enforced at grid_trials=2: CSCV ranks configurations against each other, and with fewer than four it only says that two curves traded places across sub-periods.  `verdict.decide` skips the gate below four, so a move in this number is not a cost or a gain either. |

## Selection-deflated OOS threshold (D-028)

| key | value |
| --- | --- |
| n_obs | 47335 |
| n_trials | 372 |
| alpha | 0.0500 |
| gate | max_sharpe_quantile |
| variance | 0.0000 |
| threshold_annual | 1.5524 |
| expected_max_annual | 1.2645 |
| p_family | 0.0026 |
| oos_sharpe_annual | 1.8554 |
| caliber | ENFORCED at N=372 (the per-strategy bucket): threshold 1.55, margin +0.30.  REPORTED and never enforced at N=21681 (the whole library): threshold 1.95, margin -0.10, p_family 0.1389.  Which N is the gate is R0 / KILL-AR-01, an operator ruling rather than a property of the arithmetic, and both numbers are printed so the ruling stays arguable from the artefact alone. |

## Power of that gate (D-020 + D-028): what it would have detected

| key | value |
| --- | --- |
| standard error of the OOS Sharpe (annual) | 0.4268 |
| gate (max of the two halves) | 1.5524  [selection binds] |
|   D-028 selection threshold | 1.5524 at N=372, alpha=0.05 |
|   D-020 pass line | 1.0000 |
| P(clear | true annual Sharpe = 1.0) | 9.8% |
| P(clear | true annual Sharpe = 1.2) | 20.5% |
| P(clear | true annual Sharpe = 1.5) | 45.1% |
| P(clear | true annual Sharpe = 2.0) | 85.3% |
| not included in the above | cpcv_fraction_negative, pbo, fold_consistency, cost_stress_x2 (so the true joint power is LOWER) |

## The other caliber (R0: reported, never enforced)

| key | value |
| --- | --- |
| n_obs | 47335 |
| n_trials | 21681 |
| alpha | 0.0500 |
| gate | max_sharpe_quantile |
| variance | 0.0000 |
| threshold_annual | 1.9533 |
| expected_max_annual | 1.7269 |
| p_family | 0.1389 |
| oos_sharpe_annual | 1.8554 |
| power | n_trials=21681; alpha=0.0500; se_annual=0.4268; pass_line_annual=1.0000; selection_threshold_annual=1.9533; gate_annual=1.9533; binding=selection; detects=true_sharpe_annual=1.0000; power=0.0128, true_sharpe_annual=1.2000; power=0.0388, true_sharpe_annual=1.5000; power=0.1441, true_sharpe_annual=2.0000; power=0.5436; excludes=cpcv_fraction_negative, pbo, fold_consistency, cost_stress_x2 |

## Cost stress against that gate (same folds, same N, best_key basis)

| key | value |
| --- | --- |
| x1 | oos=1.86 threshold=1.55 margin=0.30 clears=1.00 |
| x1.5 | oos=1.75 threshold=1.55 margin=0.19 clears=1.00 |
| x2 | oos=1.64 threshold=1.55 margin=0.08 clears=1.00 |

## Slippage stress against that gate (fee held fixed - the grid the question is about)

| key | value |
| --- | --- |
| slip2 | oos=1.86 threshold=1.55 margin=0.30 clears=1.00 |
| slip4.43 | oos=1.78 threshold=1.55 margin=0.23 clears=1.00 |
| slip5.5 | oos=1.75 threshold=1.55 margin=0.19 clears=1.00 |
| slip9.2 | oos=1.63 threshold=1.55 margin=0.08 clears=1.00 |

## Stability

| key | value |
| --- | --- |
| time_split_sharpes | 1.6883, 1.9526, 1.4419, 2.3196 |
| worst_neighbour_degradation | 0.1205 |
| parameter_neighbourhood | crowding_window=down=1.85 base=1.94 up=1.91; entry_threshold=down=1.73 base=1.94 up=1.71; return_scale=down=1.84 base=1.94 up=1.86; vol_window=down=1.94 base=1.94 up=1.94 |
| parameter_neighbourhood_not_perturbed | horizons |

## Sharpe by benchmark-volatility regime (reported, never enforced)

| key | value |
| --- | --- |
| low (annualised vol 0.40-0.70) | sharpe=2.85  bars=15779  window_q10=-0.58 (25 windows) |
| mid (annualised vol 0.70-0.87) | sharpe=1.73  bars=15778  window_q10=-2.67 (16 windows) |
| high (annualised vol 0.87-2.23) | sharpe=0.81  bars=15778  window_q10=-1.59 (24 windows) |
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
| book (fold-selected, out of sample) | return=+406.019%  cagr=+34.994%  sharpe=1.86  max_drawdown=-10.386% |
| basket (pit members at each bar, equal weight, zero cost, rebalanced every bar) | return=-95.893%  cagr=-44.612%  sharpe=-0.25  max_drawdown=-98.691% |
| BTCUSDT buy and hold | return=+57.127%  cagr=+8.722%  sharpe=0.42  max_drawdown=-77.271% |
| constant: book ~ basket (passive market exposure) | beta=-0.03 (t -4.23)  alpha=0.353 bps/bar (t 4.19)  NW lags 48 |
| conditional: book ~ exposure x basket (timing counts as beta here) | beta=0.73 (t 58.52)  alpha=0.227 bps/bar (t 4.24)  NW lags 48 |
| signal state | all long 12.1%  all short 9.9%  two-sided 77.9%  flat 0.1%  net -0.02  gross 0.53 |
| basis: returns | simple per-bar returns; the live D-045 page regresses log returns |
| basis: basket | equal weight, zero cost, rebalanced every bar: a volatile basket's compounded return is mostly drag, so compare Sharpe, not return |
| basis: conditional | exposure is the book's own net exposure, so this fit counts the signal's timing as beta; whether the book is passive market exposure is the constant fit |
| basis: signal_state | signs of the executed positions, flat bars included; the live page counts the signal's +/-1 |

## Concentration by symbol (N3; reported, never enforced)

| key | value |
| --- | --- |
| full sample | top1 +10.474%  top3 +24.800%  of summed net returns +1.8987  (largest: BTCUSDT +0.1989, BNBUSDT +0.1451, SOLUSDT +0.1269) |
| out of sample | top1 +11.035%  top3 +24.824%  of summed net returns +1.6989  (largest: BTCUSDT +0.1875, SOLUSDT +0.1249, BNBUSDT +0.1094) |
| OOS Sharpe without its most important name | 1.77 without BTCUSDT (book 1.86) |
| basis: units | sums of per-bar simple net returns, not compounded; a share exceeds 100% when other names lost |
| basis: leave_one_out | one symbol's net column dropped; nothing re-priced, weights not renormalised, guards and exits not replayed, so the error has no known sign |

## Grid (full-sample Sharpe per configuration)

- crowding_window=72: sharpe=1.94
- crowding_window=0: sharpe=1.78

## Cost stress (Sharpe)

| key | value |
| --- | --- |
| x1 | 1.9397 |
| x1.5 | 1.8321 |
| x2 | 1.7243 |
| break-even multiple m* (never enforced) | full_sample=10.02  oos=9.55  (mean net return is 0 with turnover and carry costs x m*) |

## Slippage stress (Sharpe; fee fixed)

| key | value |
| --- | --- |
| slip2 | 1.9397 |
| slip4.43 | 1.8650 |
| slip5.5 | 1.8321 |
| slip9.2 | 1.7182 |

## Same book under close_to_close

| key | value |
| --- | --- |
| annualized_sharpe | 1.9126 |

## Verdict

| key | value |
| --- | --- |
| verdict | WEAK_PASS |
| reasons | oos_is_full_sample_tail: no fold had a choice to make (single configuration, or every fold picked the same one), so this OOS is the tail of one full-sample series |
