# NAS100 daily P75 + M1 boundary reclaim trade charts

Research only. Engine+PaperBroker fills from `nas100_d1p75_E1_R0_boundary_reclaim`.

Parent: daily P75 both cap1. After the daily break, wait for an M1 boundary reclaim in the breakout direction, then market-enter.
Long reclaim: M1 low tags the P75 high and the close finishes back above it.
Short reclaim: M1 high tags the P75 low and the close finishes back below it.
R0 keeps the original P75 stop and 1R target.
The completed book has 16 trades, so these sample charts cover the full book.

Book: 16 trades, net $5823.

| idx | trade | side | exit | net | chart |
|---:|---|---|---|---:|---|
| 1 | `r1_short_2018-02-04T23:59:00-05:00` | short | target | 177 | [001_win_short_r1_short_2018-02-04T235900-0500.png](charts/001_win_short_r1_short_2018-02-04T235900-0500.png) |
| 2 | `r2_long_2018-02-15T23:59:00-05:00` | long | target | 553 | [002_win_long_r2_long_2018-02-15T235900-0500.png](charts/002_win_long_r2_long_2018-02-15T235900-0500.png) |
| 3 | `r3_short_2018-10-24T23:59:00-04:00` | short | target | 477 | [003_win_short_r3_short_2018-10-24T235900-0400.png](charts/003_win_short_r3_short_2018-10-24T235900-0400.png) |
| 4 | `r4_short_2020-03-09T00:01:00-04:00` | short | target | 589 | [004_win_short_r4_short_2020-03-09T000100-0400.png](charts/004_win_short_r4_short_2020-03-09T000100-0400.png) |
| 5 | `r5_long_2020-03-16T09:30:00-04:00` | long | target | 854 | [005_win_long_r5_long_2020-03-16T093000-0400.png](charts/005_win_long_r5_long_2020-03-16T093000-0400.png) |
| 6 | `r6_short_2020-09-06T18:00:00-04:00` | short | target | 825 | [006_win_short_r6_short_2020-09-06T180000-0400.png](charts/006_win_short_r6_short_2020-09-06T180000-0400.png) |
| 7 | `r7_long_2020-11-08T18:00:00-05:00` | long | target | 673 | [007_win_long_r7_long_2020-11-08T180000-0500.png](charts/007_win_long_r7_long_2020-11-08T180000-0500.png) |
| 8 | `r8_short_2021-05-12T23:59:00-04:00` | short | stop | -568 | [008_loss_short_r8_short_2021-05-12T235900-0400.png](charts/008_loss_short_r8_short_2021-05-12T235900-0400.png) |
| 9 | `r9_short_2022-01-09T18:00:00-05:00` | short | target | 634 | [009_win_short_r9_short_2022-01-09T180000-0500.png](charts/009_win_short_r9_short_2022-01-09T180000-0500.png) |
| 10 | `r10_short_2022-01-23T18:00:00-05:00` | short | target | 688 | [010_win_short_r10_short_2022-01-23T180000-0500.png](charts/010_win_short_r10_short_2022-01-23T180000-0500.png) |
| 11 | `r11_short_2022-08-28T23:59:00-04:00` | short | target | 654 | [011_win_short_r11_short_2022-08-28T235900-0400.png](charts/011_win_short_r11_short_2022-08-28T235900-0400.png) |
| 12 | `r12_long_2023-05-28T23:59:00-04:00` | long | target | 420 | [012_win_long_r12_long_2023-05-28T235900-0400.png](charts/012_win_long_r12_long_2023-05-28T235900-0400.png) |
| 13 | `r13_short_2024-12-19T23:59:00-05:00` | short | stop | -1074 | [013_loss_short_r13_short_2024-12-19T235900-0500.png](charts/013_loss_short_r13_short_2024-12-19T235900-0500.png) |
| 14 | `r15_short_2025-04-06T23:59:00-04:00` | short | stop | -1263 | [014_loss_short_r15_short_2025-04-06T235900-0400.png](charts/014_loss_short_r15_short_2025-04-06T235900-0400.png) |
| 15 | `r16_long_2025-04-24T23:59:00-04:00` | long | target | 2628 | [015_win_long_r16_long_2025-04-24T235900-0400.png](charts/015_win_long_r16_long_2025-04-24T235900-0400.png) |
| 16 | `r17_short_2025-07-31T23:59:00-04:00` | short | stop | -444 | [016_loss_short_r17_short_2025-07-31T235900-0400.png](charts/016_loss_short_r17_short_2025-07-31T235900-0400.png) |
