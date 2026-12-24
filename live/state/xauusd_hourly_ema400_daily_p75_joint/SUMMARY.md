# XAUUSD Hourly EMA400 + Daily P75 joint tape

Research only. Sidecar combination of completed Engine+PaperBroker tapes; no fresh Engine replay and no demo/live change.

## Sources

- Hourly EMA400: `xauusd_h1p75_E1_R0_ema400_lag` (live/state/mtf_entry_research/ema300_lag_sensitivity/audits/xauusd_h1p75_E1_R0_ema400_lag/xauusd_h1p75_E1_R0_ema400_lag/reports/MTM_AUDIT.md)
- Daily P75: `xauusd_all_year_S_3R` (live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xauusd_all_year_S_3R/xauusd_all_year_S_3R/reports/MTM_AUDIT.md)
- Common window: 2003-05-06 00:01:00-04:00 -> 2026-03-31 23:59:00-04:00
- DSR: `TRL-XAU-H1EMA400-D1P75-JOINT-20261224`

## Native-size joint performance

| Metric | Value |
|---|---:|
| Net profit | $538,122 |
| Intrabar stress DD | -$47,903 |
| Closed-equity DD (daily path) | -$43,644 |
| N/S | 11.23 |
| Calmar (exact independent required capital) | 0.33 |
| CAGR (exact independent required capital) | 24.96% |
| Sharpe / Sortino (exact independent required capital) | 0.80 / 0.76 |
| Profit factor (closed units) | 1.93 |
| Win rate (closed units) | 55.51% |
| Closed units / started-or-active units | 753 / 753 |
| Stop frequency (closed units) | 39.44% |
| Expectancy per closed unit | $715 |
| Peak independent IM | $46,702 |
| One-year / two-year rolling close DD | -$43,090 / -$43,090 |
| Time underwater | 6,427 days (90.17%) |
| Longest recovery | 1,601 days |

## Required capital including margin

| Basis | Capital | Notes |
|---|---:|---|
| Exact independent-lot daily requirement | $3,288 | Minimum daily path capital such that equity covers initial margin at close and stress equity covers maintenance margin. |
| Repo conservative independent convention | $94,604 | Existing pair convention: peak independent IM + absolute bar-aligned stress DD. |
| Existing same-XAU netted convention | $74,784 | Existing sidecar netted convention for same-symbol XAU margin. Use as lower-bound/optimistic versus independent lots. |
| Peak independent initial margin | $46,702 | Full native size. |
| Peak netted initial margin convention | $26,881 | Full native size. |

## Annual breakdown

See `yearly_breakdown.csv`. Average yearly net $22,287; average yearly stress DD -$16,447; average yearly N/S 1.27 across 24 calendar years.

## Stance

Strong historical joint tape, but this is still research-only and uses completed research artifacts. No live/demo/funding change.

Hub: `live/state/xauusd_hourly_ema400_daily_p75_joint`
