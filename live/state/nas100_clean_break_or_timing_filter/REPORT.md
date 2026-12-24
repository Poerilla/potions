# NAS100 clean-break OR timing diagnostic

Research only. Existing Engine+PaperBroker 1m-fill validation tape; no replay rerun and no demo changes.

Source state: `live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill`.

## Core timing summary

| group | n | win rate | net | avg delay min | median | p25 | p75 |
|---|---:|---:|---:|---:|---:|---:|---:|
| all | 1166 | 12.9% | 9449.35 | 9.0 | 3.0 | 0.0 | 10.0 |
| winners | 150 | 100.0% | 33024.15 | 8.0 | 2.0 | 0.0 | 8.0 |
| losers | 1016 | 0.0% | -23574.80 | 9.2 | 3.0 | 0.0 | 11.0 |

Opening range is treated as formed at **09:45 NY**. Delay is first live fill timestamp minus 09:45.

## Delay buckets

| bucket min after OR | n | wins | win rate | net | avg net |
|---|---:|---:|---:|---:|---:|
| <=0 | 370 | 56 | 15.1% | 4230.55 | 11.43 |
| 0-5 | 361 | 45 | 12.5% | 1791.10 | 4.96 |
| 5-10 | 149 | 19 | 12.8% | 1721.00 | 11.55 |
| 10-15 | 99 | 13 | 13.1% | 620.20 | 6.26 |
| 15-20 | 50 | 6 | 12.0% | 81.90 | 1.64 |
| 20-30 | 55 | 1 | 1.8% | -553.45 | -10.06 |
| 30-45 | 49 | 8 | 16.3% | 1505.75 | 30.73 |
| 45-60 | 14 | 0 | 0.0% | -118.95 | -8.50 |
| 60-90 | 9 | 1 | 11.1% | 229.05 | 25.45 |
| 90-120 | 2 | 0 | 0.0% | -9.40 | -4.70 |
| 120-180 | 4 | 0 | 0.0% | -37.80 | -9.45 |
| 180-240 | 1 | 0 | 0.0% | -4.95 | -4.95 |
| 240-360 | 3 | 1 | 33.3% | -5.65 | -1.88 |

## Best simple filters by average net (minimum 120 campaigns)

| filter | n | kept | win rate | net | avg net | lift avg |
|---|---:|---:|---:|---:|---:|---:|
| keep_005_010 | 192 | 16.5% | 14.6% | 3249.70 | 16.93 | 8.82 |
| keep_005_015 | 291 | 25.0% | 14.1% | 3869.90 | 13.30 | 5.19 |
| keep_010_015 | 128 | 11.0% | 14.8% | 1678.95 | 13.12 | 5.01 |
| keep_005_020 | 341 | 29.2% | 13.8% | 3951.80 | 11.59 | 3.48 |
| keep_delay_le_000 | 370 | 31.7% | 15.1% | 4230.55 | 11.43 | 3.33 |
| keep_005_045 | 445 | 38.2% | 12.6% | 4904.10 | 11.02 | 2.92 |
| keep_005_065 | 463 | 39.7% | 12.3% | 5080.65 | 10.97 | 2.87 |
| keep_005_070 | 465 | 39.9% | 12.3% | 5074.45 | 10.91 | 2.81 |
| keep_005_075 | 465 | 39.9% | 12.3% | 5074.45 | 10.91 | 2.81 |
| keep_005_040 | 434 | 37.2% | 12.7% | 4728.50 | 10.90 | 2.79 |

## Era split for candidate filters

| filter | era | n | wins | win rate | net | avg net |
|---|---|---:|---:|---:|---:|---:|
| baseline | 2024_plus | 215 | 35 | 16.3% | 3052.75 | 14.20 |
| baseline | pre_2024 | 951 | 115 | 12.1% | 6396.60 | 6.73 |
| keep_delay_le_000 | 2024_plus | 67 | 14 | 20.9% | 1923.35 | 28.71 |
| keep_delay_le_000 | pre_2024 | 303 | 42 | 13.9% | 2307.20 | 7.61 |
| keep_005_010 | 2024_plus | 41 | 7 | 17.1% | 1001.70 | 24.43 |
| keep_005_010 | pre_2024 | 151 | 21 | 13.9% | 2248.00 | 14.89 |
| keep_005_015 | 2024_plus | 55 | 10 | 18.2% | 1341.55 | 24.39 |
| keep_005_015 | pre_2024 | 236 | 31 | 13.1% | 2528.35 | 10.71 |
| keep_005_020 | 2024_plus | 61 | 10 | 16.4% | 1224.70 | 20.08 |
| keep_005_020 | pre_2024 | 280 | 37 | 13.2% | 2727.10 | 9.74 |
| keep_005_045 | 2024_plus | 73 | 13 | 17.8% | 1825.60 | 25.01 |
| keep_005_045 | pre_2024 | 372 | 43 | 11.6% | 3078.50 | 8.28 |
| keep_005_065 | 2024_plus | 75 | 13 | 17.3% | 1765.75 | 23.54 |
| keep_005_065 | pre_2024 | 388 | 44 | 11.3% | 3314.90 | 8.54 |
| keep_005_070 | 2024_plus | 75 | 13 | 17.3% | 1765.75 | 23.54 |
| keep_005_070 | pre_2024 | 390 | 44 | 11.3% | 3308.70 | 8.48 |
| keep_010_015 | 2024_plus | 17 | 4 | 23.5% | 680.55 | 40.03 |
| keep_010_015 | pre_2024 | 111 | 15 | 13.5% | 998.40 | 8.99 |

## Interpretation

- Winners average **8.0 minutes** after OR completion; losers average **9.2 minutes**. Winner median is **2.0 min**, loser median is **3.0 min**.
- Best robust-looking simple historical timing gate from this scan: `keep_005_010` (n=192, win rate 14.6%, net 3249.70, avg 16.93 vs baseline avg 8.10).
- This is **selection-conditioned**. Treat any timing gate as a prospective research hypothesis, not a deployment change.
- Timing-only filters can reduce losers, but they may also remove rare large winners; any candidate needs a frozen Engine replay and null/era checks before use.

## Practical timing filters

These are simple exclusions rather than narrow cherry-picked windows.

| filter | n | wins | win rate | net | avg net | net lift | avg lift |
|---|---:|---:|---:|---:|---:|---:|---:|
| baseline | 1166 | 150 | 12.9% | 9449.35 | 8.10 |  |  |
| keep_le20 | 1029 | 139 | 13.5% | 8444.75 | 8.21 | -1004.60 | 0.10 |
| exclude_20_30 | 1111 | 149 | 13.4% | 10002.80 | 9.00 | 553.45 | 0.90 |
| exclude_gt45 | 1133 | 148 | 13.1% | 9397.05 | 8.29 | -52.30 | 0.19 |
| exclude_20_30_and_gt45 | 1078 | 147 | 13.6% | 9950.50 | 9.23 | 501.15 | 1.13 |
| keep_le65 | 1151 | 149 | 12.9% | 9573.60 | 8.32 | 124.25 | 0.21 |
| keep_0_20 | 1029 | 139 | 13.5% | 8444.75 | 8.21 | -1004.60 | 0.10 |
| keep_0_45 | 1133 | 148 | 13.1% | 9397.05 | 8.29 | -52.30 | 0.19 |

Practical read: excluding entries **20-30 minutes after OR completion** is the least invasive timing-only idea from this pass. It removed 55 campaigns, only 1 winner, and lifted historical net by $553.45. This is too small and too selected to use directly, but it is worth freezing as a prospective diagnostic filter.

## First 2m59s after OR filter

Rule tested: keep only first entries with `entry_delay_min <= 2.9833`, i.e. entries before 09:48:00 NY when the OR completes at 09:45. In this tape timestamps are minute-granular, so this keeps entries at 09:45, 09:46, and 09:47, and excludes 09:48.

| filter | n | kept | wins | losses | win rate | net | avg net | net lift | avg lift |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| baseline | 1166 | 100.0% | 150 | 1016 | 12.9% | 9449.35 | 8.10 | 0.00 | 0.00 |
| keep_first_2m59s | 553 | 47.4% | 77 | 476 | 13.9% | 4121.30 | 7.45 | -5328.05 | -0.65 |

Era split:

| filter | era | n | kept | wins | win rate | net | avg net |
|---|---|---:|---:|---:|---:|---:|---:|
| baseline | 2024_plus | 215 | 100.0% | 35 | 16.3% | 3052.75 | 14.20 |
| keep_first_2m59s | 2024_plus | 98 | 45.6% | 16 | 16.3% | 930.05 | 9.49 |
| baseline | pre_2024 | 951 | 100.0% | 115 | 12.1% | 6396.60 | 6.73 |
| keep_first_2m59s | pre_2024 | 455 | 47.8% | 61 | 13.4% | 3191.25 | 7.01 |

Read: the first-2m59s filter improves win rate and average net, but cuts the book to 47.4% of campaigns and lowers total historical net by $5328.05. It is useful as a candidate defensive/quality lens, not as a standalone total-PnL improvement from this tape.
