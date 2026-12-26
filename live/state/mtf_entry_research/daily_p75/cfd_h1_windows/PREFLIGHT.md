# MTF daily P75 CFD H1-window rerun preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Same parent as the finished CFD daily pass: daily P75 both cap1 on NAS100, SPX500, and US30.
- Same E1/R0 entry, original P75 stop, and original 1R target.
- Only the lookback window timeframe changes. Period counts stay the Pass-1 counts. The indicator is computed on completed H1 bars instead of M1 bars.
- The H1 signal is known only when that hour completes. Execution stays on M1. The fill must be on a later M1 bar.
- Rows under test: supertrend_flip, donchian_breakout, rsi_reclaim, rsi2_reversion, stoch_reclaim, willr_reclaim, macd_cross, roc_zero, cci_reclaim, nr7_breakout, bb_squeeze, ttm_squeeze, bb_rejection, zscore_reversal, obv_confirm, mfi_reclaim, cmf_cross, failed_breakout, spring_upthrust, flag_pennant, rectangle_breakout, fisher_turn.
- Candle patterns, session VWAP, IBS, and the already-long EMA/MA rows are not part of this rerun.
- Baseline for each row is the banked M1-window book of the same instrument and pattern.
- Primary comparison: opportunity expectancy and N/S versus that M1 book. A row differs if trades, net, expectancy, or N/S differs. No promotion from this screen.
- 2024+ refresh is selection-conditioned.

## Data and timing

- Same M1 tapes and daily KA clips as `live/state/mtf_entry_research/daily_p75/cfd/PREFLIGHT.md`.
- H1 bars use clock hours in America/New_York. An hour completes at its :59 bar or on the next hour jump. An incomplete final hour stays out.
- The H1 event is stamped on the M1 bar that completes the hour.

## Queue

- Do not start a second `live.mtf_entry_research` driver.
- The H1 rerun waits until the current CFD daily driver finishes, so US30 M1 books exist for the comparison.
- H1 opportunities dry up if the median lookback row takes fewer than half of that instrument's parent opportunities. If that happens, rerun the same rows on completed M15 windows. M15 is the fallback, not a second screen while H1 still fills the opportunities.
