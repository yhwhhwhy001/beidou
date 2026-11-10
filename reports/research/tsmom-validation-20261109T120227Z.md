# Validation: tsmom — WEAK_PASS

## Range

| key | value |
| --- | --- |
| start | 2021-01-31 01:00:00+00:00 |
| end | 2026-11-09 04:00:00+00:00 |
| bars | 50596 |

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
| bars | 50596 |
| gross_return | 6.0080 |
| net_return | 4.6149 |
| annualized_sharpe | 1.8751 |
| annualized_sharpe_gross | 2.1052 |
| max_drawdown | -0.1039 |
| average_absolute_exposure | 0.5072 |
| turnover_units | 299.3 |
| nonzero_target_bars | 50405 |
| hit_rate | 0.5104 |
| cost_share_of_gross | 0.1093 |
| skew | 1.0038 |
| kurtosis | 28.2581 |
| sortino | 2.7703 |
| risk_free_rate | 0.0000 |
| guards | replayed=yes; gross_capped_bars=0; daily_loss_pause_bars=0; bars=50596; min_margin_buffer=107.3; liquidation_touches=0 |
| cagr_full_sample | 0.3481 |
| calmar_full_sample | 3.3521 |
| payoff_ratio_bar | 1.0191 |
| cagr_caliber | full-sample drift of the selected book, not the honest-drift bootstrap CAGR median the k decision reads beside vol_target in config/live.demo.yaml |

## Walk-forward (out of sample)

| key | value |
| --- | --- |
| folds | 5 |
| oos_sharpe | 1.7847 |
| oos_windows | 64 |
| oos_window_sharpe_q10 | -1.8167 |
| oos_return | 3.6173 |
| oos_max_drawdown | -0.1039 |
| oos_bars | 46596 |
| oos_t_stat | 4.0624 |
| oos_t_lags | 15 |
| fold_sharpes | 2.2358, 0.9554, 2.4734, 1.0530, 2.2891 |
| fold_consistency | 1.0000 |
| selection_consistent | yes |
| oos_is_full_sample_tail | yes |
| oos_cagr | 0.3332 |
| oos_calmar | 3.2084 |
| best_key_oos_sharpe | 1.7847 |
| selection_exercised | NO fold had a choice to make (single configuration, or every fold picked the same one), so the OOS Sharpe above is the TAIL OF ONE FULL-SAMPLE SERIES, not a selection's out-of-sample record.  D-043 caps such a report at WEAK_PASS: the number stands, the claim that a selection survived out of sample does not.  `registry.py` still admits WEAK_PASS to live use. |

## CPCV

| key | value |
| --- | --- |
| paths | 15 |
| oos_sharpe_mean | 1.8770 |
| oos_sharpe_q05 | 1.6894 |
| oos_sharpe_min | 1.6001 |
| fraction_negative | 0.0000 |
| embargo | 50 bars, which is shorter than the model's feature lookback (tsmom max(horizons)=720, AlphaModel.warmup_bars 1442).  Training bars AFTER a test block are therefore computed from a window covering it, and `cpcv_evaluate` picks parameters on exactly those bars.  The returns stay causal, so this is selection contamination rather than look-ahead - it makes `fraction_negative`, one of D-020's hard gates, easier to pass than it should be.  Open boundary on the record: see `cpcv_splits`' docstring and docs/analysis/2026-09-13-full-repo-review.md. |

## Multiple testing

| key | value |
| --- | --- |
| n_trials | 363 |
| grid_trials | 2 |
| grid_effective_trials | 2.0000 |
| prior_trials | 172 |
| sharpe_variance_period | 0.0000 |
| candidate_sharpe_annual | 1.8751 |
| expected_max_sharpe_annual | 1.6425 |
| dsr | 0.7135 |
| dsr_p_value | 0.2865 |
| pbo | 0.0398 |
| pbo_combinations | 5000 |
| degradation_slope | -1.0027 |
| prob_oos_loss | 0.0000 |
| noise_null | sharpe_variance_period=0.0000; expected_max_sharpe_annual=1.2188; dsr_p_value=0.0558 |
| ledger_trials | 189 |
| pbo_is_informative | NOT informative and NOT enforced at grid_trials=2: CSCV ranks configurations against each other, and with fewer than four it only says that two curves traded places across sub-periods.  `verdict.decide` skips the gate below four, so a move in this number is not a cost or a gain either. |

## Selection-deflated OOS threshold (D-028)

| key | value |
| --- | --- |
| n_obs | 46596 |
| n_trials | 363 |
| alpha | 0.0500 |
| gate | max_sharpe_quantile |
| variance | 0.0000 |
| threshold_annual | 1.5622 |
| expected_max_annual | 1.2715 |
| p_family | 0.0061 |
| oos_sharpe_annual | 1.7847 |
| caliber | ENFORCED at N=363 (the per-strategy bucket): threshold 1.56, margin +0.22.  REPORTED and never enforced at N=21672 (the whole library): threshold 1.97, margin -0.18, p_family 0.3050.  Which N is the gate is R0 / KILL-AR-01, an operator ruling rather than a property of the arithmetic, and both numbers are printed so the ruling stays arguable from the artefact alone. |

## Power of that gate (D-020 + D-028): what it would have detected

| key | value |
| --- | --- |
| standard error of the OOS Sharpe (annual) | 0.4303 |
| gate (max of the two halves) | 1.5622  [selection binds] |
|   D-028 selection threshold | 1.5622 at N=363, alpha=0.05 |
|   D-020 pass line | 1.0000 |
| P(clear | true annual Sharpe = 1.0) | 9.6% |
| P(clear | true annual Sharpe = 1.2) | 20.0% |
| P(clear | true annual Sharpe = 1.5) | 44.2% |
| P(clear | true annual Sharpe = 2.0) | 84.6% |
| not included in the above | cpcv_fraction_negative, pbo, fold_consistency, cost_stress_x2 (so the true joint power is LOWER) |

## The other caliber (R0: reported, never enforced)

| key | value |
| --- | --- |
| n_obs | 46596 |
| n_trials | 21672 |
| alpha | 0.0500 |
| gate | max_sharpe_quantile |
| variance | 0.0000 |
| threshold_annual | 1.9691 |
| expected_max_annual | 1.7408 |
| p_family | 0.3050 |
| oos_sharpe_annual | 1.7847 |
| power | n_trials=21672; alpha=0.0500; se_annual=0.4303; pass_line_annual=1.0000; selection_threshold_annual=1.9691; gate_annual=1.9691; binding=selection; detects=true_sharpe_annual=1.0000; power=0.0122, true_sharpe_annual=1.2000; power=0.0369, true_sharpe_annual=1.5000; power=0.1378, true_sharpe_annual=2.0000; power=0.5286; excludes=cpcv_fraction_negative, pbo, fold_consistency, cost_stress_x2 |

## Cost stress against that gate (same folds, same N, best_key basis)

| key | value |
| --- | --- |
| x1 | oos=1.78 threshold=1.56 margin=0.22 clears=1.00 |
| x1.5 | oos=1.67 threshold=1.56 margin=0.11 clears=1.00 |
| x2 | oos=1.56 threshold=1.56 margin=0.00 clears=1.00 |

## Slippage stress against that gate (fee held fixed - the grid the question is about)

| key | value |
| --- | --- |
| slip2 | oos=1.78 threshold=1.56 margin=0.22 clears=1.00 |
| slip4.43 | oos=1.71 threshold=1.56 margin=0.15 clears=1.00 |
| slip5.5 | oos=1.67 threshold=1.56 margin=0.11 clears=1.00 |
| slip9.2 | oos=1.56 threshold=1.56 margin=-0.01 clears=0.00 |

## Stability

| key | value |
| --- | --- |
| time_split_sharpes | 1.6550, 1.9762, 1.5115, 1.9823 |
| worst_neighbour_degradation | 0.1244 |
| parameter_neighbourhood | crowding_window=down=1.79 base=1.88 up=1.85; entry_threshold=down=1.65 base=1.88 up=1.64; return_scale=down=1.76 base=1.88 up=1.79; vol_window=down=1.88 base=1.88 up=1.88 |
| parameter_neighbourhood_not_perturbed | horizons |

## Sharpe by benchmark-volatility regime (reported, never enforced)

| key | value |
| --- | --- |
| low (annualised vol 0.40-0.70) | sharpe=2.69  bars=15532  window_q10=-0.67 (24 windows) |
| mid (annualised vol 0.70-0.88) | sharpe=1.71  bars=15532  window_q10=-2.67 (16 windows) |
| high (annualised vol 0.88-2.23) | sharpe=0.80  bars=15532  window_q10=-1.59 (24 windows) |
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
| bars | 46596 |
| book (fold-selected, out of sample) | return=+361.732%  cagr=+33.323%  sharpe=1.78  max_drawdown=-10.386% |
| basket (pit members at each bar, equal weight, zero cost, rebalanced every bar) | return=-92.391%  cagr=-38.384%  sharpe=-0.13  max_drawdown=-97.357% |
| BTCUSDT buy and hold | return=+133.180%  cagr=+17.253%  sharpe=0.57  max_drawdown=-77.271% |
| constant: book ~ basket (passive market exposure) | beta=-0.02 (t -3.74)  alpha=0.342 bps/bar (t 4.01)  NW lags 48 |
| conditional: book ~ exposure x basket (timing counts as beta here) | beta=0.73 (t 57.39)  alpha=0.236 bps/bar (t 4.39)  NW lags 48 |
| signal state | all long 12.3%  all short 8.7%  two-sided 78.9%  flat 0.1%  net -0.02  gross 0.53 |
| basis: returns | simple per-bar returns; the live D-045 page regresses log returns |
| basis: basket | equal weight, zero cost, rebalanced every bar: a volatile basket's compounded return is mostly drag, so compare Sharpe, not return |
| basis: conditional | exposure is the book's own net exposure, so this fit counts the signal's timing as beta; whether the book is passive market exposure is the constant fit |
| basis: signal_state | signs of the executed positions, flat bars included; the live page counts the signal's +/-1 |

## Concentration by symbol (N3; reported, never enforced)

| key | value |
| --- | --- |
| full sample | top1 +10.265%  top3 +24.372%  of summed net returns +1.8056  (largest: BTCUSDT +0.1853, BNBUSDT +0.1338, SOLUSDT +0.1209) |
| out of sample | top1 +10.832%  top3 +24.344%  of summed net returns +1.6059  (largest: BTCUSDT +0.1740, SOLUSDT +0.1189, BNBUSDT +0.0981) |
| OOS Sharpe without its most important name | 1.70 without APEUSDT (book 1.78) |
| basis: units | sums of per-bar simple net returns, not compounded; a share exceeds 100% when other names lost |
| basis: leave_one_out | one symbol's net column dropped; nothing re-priced, weights not renormalised, guards and exits not replayed, so the error has no known sign |

## Grid (full-sample Sharpe per configuration)

- crowding_window=72: sharpe=1.88
- crowding_window=0: sharpe=1.71

## Cost stress (Sharpe)

| key | value |
| --- | --- |
| x1 | 1.8751 |
| x1.5 | 1.7661 |
| x2 | 1.6572 |
| break-even multiple m* (never enforced) | full_sample=9.62  oos=9.12  (mean net return is 0 with turnover and carry costs x m*) |

## Slippage stress (Sharpe; fee fixed)

| key | value |
| --- | --- |
| slip2 | 1.8751 |
| slip4.43 | 1.7995 |
| slip5.5 | 1.7661 |
| slip9.2 | 1.6509 |

## Same book under close_to_close

| key | value |
| --- | --- |
| annualized_sharpe | 1.8467 |

## Verdict

| key | value |
| --- | --- |
| verdict | WEAK_PASS |
| reasons | oos_is_full_sample_tail: no fold had a choice to make (single configuration, or every fold picked the same one), so this OOS is the tail of one full-sample series |
