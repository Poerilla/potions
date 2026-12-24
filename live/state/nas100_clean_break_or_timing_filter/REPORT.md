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

## Immediate next-1m breakout with P75 candle filter

Definitions tested:

- OR completes at 09:45 NY. `immediate_next_1m` keeps first entries on the 09:45 one-minute candle only.
- `entry_range_ge_or_p75` requires the first-entry candle high-low range to be at least the 75th percentile of the OR-building 1m candle ranges from 09:30-09:44.
- `entry_body_ge_or_p75` is the same idea using candle body. These P75 values are causal at 09:45.

| filter | n | kept | wins | losses | win rate | net | avg net | net lift | avg lift |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| baseline | 1166 | 100.0% | 150 | 1016 | 12.9% | 9449.35 | 8.10 | 0.00 | 0.00 |
| immediate_next_1m | 370 | 31.7% | 56 | 314 | 15.1% | 4230.55 | 11.43 | -5218.80 | 3.33 |
| entry_range_ge_or_p75 | 351 | 30.1% | 61 | 290 | 17.4% | 5020.00 | 14.30 | -4429.35 | 6.20 |
| entry_body_ge_or_p75 | 465 | 39.9% | 88 | 377 | 18.9% | 7453.90 | 16.03 | -1995.45 | 7.93 |
| immediate_and_range_p75 | 117 | 10.0% | 26 | 91 | 22.2% | 2034.70 | 17.39 | -7414.65 | 9.29 |
| immediate_and_body_p75 | 134 | 11.5% | 30 | 104 | 22.4% | 1934.60 | 14.44 | -7514.75 | 6.33 |
| immediate_and_range_or_body_p75 | 169 | 14.5% | 32 | 137 | 18.9% | 1280.95 | 7.58 | -8168.40 | -0.52 |

Era split:

| filter | era | n | kept | wins | win rate | net | avg net |
|---|---|---:|---:|---:|---:|---:|---:|
| baseline | 2024_plus | 215 | 100.0% | 35 | 16.3% | 3052.75 | 14.20 |
| immediate_next_1m | 2024_plus | 67 | 31.2% | 14 | 20.9% | 1923.35 | 28.71 |
| entry_range_ge_or_p75 | 2024_plus | 63 | 29.3% | 15 | 23.8% | 1744.15 | 27.68 |
| entry_body_ge_or_p75 | 2024_plus | 89 | 41.4% | 20 | 22.5% | 2630.05 | 29.55 |
| immediate_and_range_p75 | 2024_plus | 22 | 10.2% | 8 | 36.4% | 1416.80 | 64.40 |
| immediate_and_body_p75 | 2024_plus | 34 | 15.8% | 9 | 26.5% | 1114.65 | 32.78 |
| immediate_and_range_or_body_p75 | 2024_plus | 34 | 15.8% | 9 | 26.5% | 1114.65 | 32.78 |
| baseline | pre_2024 | 951 | 100.0% | 115 | 12.1% | 6396.60 | 6.73 |
| immediate_next_1m | pre_2024 | 303 | 31.9% | 42 | 13.9% | 2307.20 | 7.61 |
| entry_range_ge_or_p75 | pre_2024 | 288 | 30.3% | 46 | 16.0% | 3275.85 | 11.37 |
| entry_body_ge_or_p75 | pre_2024 | 376 | 39.5% | 68 | 18.1% | 4823.85 | 12.83 |
| immediate_and_range_p75 | pre_2024 | 95 | 10.0% | 18 | 18.9% | 617.90 | 6.50 |
| immediate_and_body_p75 | pre_2024 | 100 | 10.5% | 21 | 21.0% | 819.95 | 8.20 |
| immediate_and_range_or_body_p75 | pre_2024 | 135 | 14.2% | 23 | 17.0% | 166.30 | 1.23 |

Read: requiring the breakout/first-entry candle to be the immediate next 1m candle after OR completion is historically constructive. Adding an OR-derived P75 range/body requirement is more selective but does not improve total historical net; range-P75 raises average per kept trade while discarding too many campaigns. Treat as a prospective research candidate only.

## P75 candle plus entry within 8 minutes; NY AM/PM sessions

Primary P75 is candle body >= OR body P75 because that was the best-balanced P75 candidate in the prior pass. Range-P75 is included for comparison. `entry_le_8m` means first entry no later than 09:53 NY.

| filter | n | kept | wins | losses | win rate | net | avg net | net lift | avg lift |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| baseline | 1166 | 100.0% | 150 | 1016 | 12.9% | 9449.35 | 8.10 | 0.00 | 0.00 |
| entry_le_8m | 825 | 70.8% | 113 | 712 | 13.7% | 6894.55 | 8.36 | -2554.80 | 0.25 |
| body_p75 | 465 | 39.9% | 88 | 377 | 18.9% | 7453.90 | 16.03 | -1995.45 | 7.93 |
| range_p75 | 351 | 30.1% | 61 | 290 | 17.4% | 5020.00 | 14.30 | -4429.35 | 6.20 |
| body_p75_and_entry_le_8m | 321 | 27.5% | 63 | 258 | 19.6% | 5101.35 | 15.89 | -4348.00 | 7.79 |
| range_p75_and_entry_le_8m | 247 | 21.2% | 46 | 201 | 18.6% | 4285.90 | 17.35 | -5163.45 | 9.25 |
| range_or_body_p75_and_entry_le_8m | 377 | 32.3% | 65 | 312 | 17.2% | 3987.05 | 10.58 | -5462.30 | 2.47 |

NY session windows by first-entry/breakout time:

| filter | n | kept | wins | losses | win rate | net | avg net |
|---|---:|---:|---:|---:|---:|---:|---:|
| before_1130 | 1157 | 99.2% | 149 | 1008 | 12.9% | 9502.10 | 8.21 |
| 1130_to_1400 | 7 | 0.6% | 0 | 7 | 0.0% | -54.95 | -7.85 |
| after_1400 | 2 | 0.2% | 1 | 1 | 50.0% | 2.20 | 1.10 |
| before_1130_body_p75 | 463 | 39.7% | 87 | 376 | 18.8% | 7458.80 | 16.11 |
| after_1400_body_p75 | 1 | 0.1% | 1 | 0 | 100.0% | 10.45 | 10.45 |
| before_1130_range_p75 | 349 | 29.9% | 60 | 289 | 17.2% | 5017.40 | 14.38 |
| after_1400_range_p75 | 1 | 0.1% | 1 | 0 | 100.0% | 10.45 | 10.45 |

Era split for requested filters:

| filter | era | n | wins | win rate | net | avg net |
|---|---|---:|---:|---:|---:|---:|
| baseline | 2024_plus | 215 | 35 | 16.3% | 3052.75 | 14.20 |
| body_p75_and_entry_le_8m | 2024_plus | 69 | 15 | 21.7% | 2065.30 | 29.93 |
| range_p75_and_entry_le_8m | 2024_plus | 47 | 12 | 25.5% | 1762.65 | 37.50 |
| before_1130 | 2024_plus | 214 | 35 | 16.4% | 3057.10 | 14.29 |
| after_1400 | 2024_plus | 0 | 0 | nan% | 0.00 | nan |
| before_1130_body_p75 | 2024_plus | 89 | 20 | 22.5% | 2630.05 | 29.55 |
| after_1400_body_p75 | 2024_plus | 0 | 0 | nan% | 0.00 | nan |
| baseline | pre_2024 | 951 | 115 | 12.1% | 6396.60 | 6.73 |
| body_p75_and_entry_le_8m | pre_2024 | 252 | 48 | 19.0% | 3036.05 | 12.05 |
| range_p75_and_entry_le_8m | pre_2024 | 200 | 34 | 17.0% | 2523.25 | 12.62 |
| before_1130 | pre_2024 | 943 | 114 | 12.1% | 6445.00 | 6.83 |
| after_1400 | pre_2024 | 2 | 1 | 50.0% | 2.20 | 1.10 |
| before_1130_body_p75 | pre_2024 | 374 | 67 | 17.9% | 4828.75 | 12.91 |
| after_1400_body_p75 | pre_2024 | 1 | 1 | 100.0% | 10.45 | 10.45 |

Read: body-P75 + entry within 8 minutes is a stronger quality filter than entry timing alone and keeps about a third of campaigns. Session-wise, most trades already occur before 11:30; after-14:00 breakouts are sparse and historically negative, so PM breakout filtering is plausible but sample size is tiny.

## Body-P75 + <=8m weekday concentration

Subset: `body_ge_or_p75` and `entry_delay_min <= 8`.

| weekday | n | wins | losses | win rate | net | avg net | winner share | loser share | net share |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Monday | 66 | 17 | 49 | 25.8% | 2706.30 | 41.00 | 27.0% | 19.0% | 53.1% |
| Tuesday | 74 | 13 | 61 | 17.6% | 1543.25 | 20.85 | 20.6% | 23.6% | 30.3% |
| Wednesday | 65 | 14 | 51 | 21.5% | 862.90 | 13.28 | 22.2% | 19.8% | 16.9% |
| Thursday | 48 | 10 | 38 | 20.8% | -112.25 | -2.34 | 15.9% | 14.7% | -2.2% |
| Friday | 68 | 9 | 59 | 13.2% | 101.15 | 1.49 | 14.3% | 22.9% | 2.0% |

Era split:

| era | weekday | n | wins | losses | win rate | net | avg net |
|---|---|---:|---:|---:|---:|---:|---:|
| 2024_plus | Monday | 17 | 4 | 13 | 23.5% | 1152.60 | 67.80 |
| 2024_plus | Tuesday | 16 | 5 | 11 | 31.2% | 1280.15 | 80.01 |
| 2024_plus | Wednesday | 13 | 2 | 11 | 15.4% | -88.15 | -6.78 |
| 2024_plus | Thursday | 8 | 1 | 7 | 12.5% | -391.90 | -48.99 |
| 2024_plus | Friday | 15 | 3 | 12 | 20.0% | 112.60 | 7.51 |
| pre_2024 | Monday | 49 | 13 | 36 | 26.5% | 1553.70 | 31.71 |
| pre_2024 | Tuesday | 58 | 8 | 50 | 13.8% | 263.10 | 4.54 |
| pre_2024 | Wednesday | 52 | 12 | 40 | 23.1% | 951.05 | 18.29 |
| pre_2024 | Thursday | 40 | 9 | 31 | 22.5% | 279.65 | 6.99 |
| pre_2024 | Friday | 53 | 6 | 47 | 11.3% | -11.45 | -0.22 |

Read: winner count is mostly Monday/Tuesday/Thursday, but net contribution is concentrated in **Monday**. The weakest weekday in this filtered subset is **Thursday**. Treat this as selection-conditioned; sample sizes are small by weekday.

## Excluding Thursday and Friday

Rule: keep Monday/Tuesday/Wednesday only. Shown for both full baseline and Body-P75 + entry <=8m subset.

| filter | n | kept of all | kept of parent | wins | losses | win rate | net | avg net |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| baseline_all_days | 1166 | 100.0% | 100.0% | 150 | 1016 | 12.9% | 9449.35 | 8.10 |
| baseline_mon_tue_wed | 717 | 61.5% | 61.5% | 98 | 619 | 13.7% | 8018.60 | 11.18 |
| body_p75_le8_all_days | 321 | 27.5% | 100.0% | 63 | 258 | 19.6% | 5101.35 | 15.89 |
| body_p75_le8_mon_tue_wed | 205 | 17.6% | 63.9% | 44 | 161 | 21.5% | 5112.45 | 24.94 |

Era split:

| era | filter | n | kept of parent | wins | win rate | net | avg net |
|---|---|---:|---:|---:|---:|---:|---:|
| 2024_plus | baseline_all_days | 215 | 100.0% | 35 | 16.3% | 3052.75 | 14.20 |
| 2024_plus | baseline_mon_tue_wed | 132 | 61.4% | 21 | 15.9% | 2079.35 | 15.75 |
| 2024_plus | body_p75_le8_all_days | 69 | 100.0% | 15 | 21.7% | 2065.30 | 29.93 |
| 2024_plus | body_p75_le8_mon_tue_wed | 46 | 66.7% | 11 | 23.9% | 2344.60 | 50.97 |
| pre_2024 | baseline_all_days | 951 | 100.0% | 115 | 12.1% | 6396.60 | 6.73 |
| pre_2024 | baseline_mon_tue_wed | 585 | 61.5% | 77 | 13.2% | 5939.25 | 10.15 |
| pre_2024 | body_p75_le8_all_days | 252 | 100.0% | 48 | 19.0% | 3036.05 | 12.05 |
| pre_2024 | body_p75_le8_mon_tue_wed | 159 | 63.1% | 33 | 20.8% | 2767.85 | 17.41 |

Read: removing Thu/Fri modestly improves the full baseline average and strongly improves the Body-P75 <=8m subset by preserving almost all of its net while cutting weak Thu/Fri trades.
