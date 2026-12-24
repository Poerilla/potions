# XAUUSD daily P75 completed-hour H1 EMA lag entries

Research only. Engine+PaperBroker on the M1 execution tape. No demo/live/funding change.

Frozen question: after a daily P75 parent breakout, wait for the last completed H1 close to lag to the opposite side of an H1 EMA, then enter at market with original R0 stop/target.
The H1 EMA signal is updated only from completed hourly bars.

Matched M1 E0 reference:
- `xauusd_d1p75_E0_R0_original`: trades 50, net $1954.6, stress $-59765.0, N/S 0.03, opps 58, refresh $23753.0

| Config | H1 EMA | Trades | Opps | Net | Stress | N/S | Exp/opp | Refresh | Causality |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| xauusd_d1p75_E1_R0_h1_ema100_lag | 100 | 35 | 58 | -19115.5 | -58645.3 | -0.33 | -329.58 | 11501.7 | 0 |
| xauusd_d1p75_E1_R0_h1_ema200_lag | 200 | 31 | 58 | -29600.8 | -48302.4 | -0.61 | -510.36 | -9134.0 | 0 |
| xauusd_d1p75_E1_R0_h1_ema300_lag | 300 | 29 | 58 | -22682.8 | -46808.3 | -0.48 | -391.08 | -2909.0 | 0 |

Stance: RESEARCH ONLY. Add to the daily-P75 MTF result board; no promotion or demo change.
DSR TRL-MTF-D1P75-H1-EMA-LAG-20261224192407
Hub: /home/tester/hsm/potions/live/state/mtf_entry_research/daily_p75
