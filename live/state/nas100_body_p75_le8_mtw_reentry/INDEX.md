# NAS100 Body-P75 <=8m MTW re-entry sidecar

Research-only pandas sidecar on existing filtered clean-break campaigns. No replay rerun and no demo changes.

Assumption: one optional pullback re-entry per initial campaign, half of initial total size, entry at OR high minus pct*OR range for longs, TP +1 OR range, SL -1 OR range, EOD close if neither hits. Same-bar TP/SL tie resolves to stop first.

## Sweep summary

| pct | campaigns | filled | fill rate | sidecar net | combined net | lift | targets | stops | eod | avg sidecar |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 70% | 205 | 123 | 60.0% | -108.94 | 5003.51 | -108.94 | 59 | 49 | 15 | -0.89 |
| 60% | 205 | 132 | 64.4% | -307.01 | 4805.44 | -307.01 | 62 | 55 | 15 | -2.33 |
| 90% | 205 | 104 | 50.7% | -615.59 | 4496.86 | -615.59 | 43 | 46 | 15 | -5.92 |
| 80% | 205 | 110 | 53.7% | -755.54 | 4356.91 | -755.54 | 43 | 52 | 15 | -6.87 |

## Charts using best variant 70%

| idx | session | weekday | trade | init net | re filled | re net | exit | chart |
|---:|---|---|---|---:|---|---:|---|---|
| 1 | 2016-12-27 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20161227_01` | -53.70 | False | 0.00 | no_fill | [chart](charts/01_20161227_tue_loss_re70.png) |
| 2 | 2017-03-08 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20170308_01` | -14.50 | False | 0.00 | no_fill | [chart](charts/02_20170308_wed_loss_re70.png) |
| 3 | 2017-06-05 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20170605_01` | -7.55 | True | 5.10 | eod_close | [chart](charts/03_20170605_mon_loss_re70.png) |
| 4 | 2018-01-08 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20180108_01` | -1.95 | True | 5.50 | target | [chart](charts/04_20180108_mon_loss_re70.png) |
| 5 | 2018-06-18 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20180618_01` | 101.15 | False | 0.00 | no_fill | [chart](charts/05_20180618_mon_win_re70.png) |
| 6 | 2018-06-19 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20180619_01` | -3.95 | True | 19.65 | target | [chart](charts/06_20180619_tue_loss_re70.png) |
| 7 | 2018-07-02 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20180702_01` | 179.20 | False | 0.00 | no_fill | [chart](charts/07_20180702_mon_win_re70.png) |
| 8 | 2018-07-25 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20180725_01` | -2.75 | True | 10.15 | target | [chart](charts/08_20180725_wed_loss_re70.png) |
| 9 | 2019-01-23 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20190123_01` | -6.05 | True | -11.55 | stop | [chart](charts/09_20190123_wed_loss_re70.png) |
| 10 | 2019-05-15 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20190515_01` | 114.00 | False | 0.00 | no_fill | [chart](charts/10_20190515_wed_win_re70.png) |
| 11 | 2019-07-10 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20190710_01` | -55.05 | True | 40.26 | eod_close | [chart](charts/11_20190710_wed_loss_re70.png) |
| 12 | 2019-09-23 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20190923_01` | -10.45 | True | 11.80 | target | [chart](charts/12_20190923_mon_loss_re70.png) |
| 13 | 2020-08-12 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20200812_01` | 175.10 | False | 0.00 | no_fill | [chart](charts/13_20200812_wed_win_re70.png) |
| 14 | 2021-01-13 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20210113_01` | -4.05 | True | 25.05 | target | [chart](charts/14_20210113_wed_loss_re70.png) |
| 15 | 2021-03-10 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20210310_01` | -2.05 | True | -49.50 | stop | [chart](charts/15_20210310_wed_loss_re70.png) |
| 16 | 2021-03-31 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20210331_01` | 259.40 | False | 0.00 | no_fill | [chart](charts/16_20210331_wed_win_re70.png) |
| 17 | 2021-06-02 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20210602_01` | -9.95 | True | 17.10 | target | [chart](charts/17_20210602_wed_loss_re70.png) |
| 18 | 2021-12-07 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20211207_01` | 220.90 | False | 0.00 | no_fill | [chart](charts/18_20211207_tue_win_re70.png) |
| 19 | 2022-01-19 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20220119_01` | -19.85 | True | -44.35 | stop | [chart](charts/19_20220119_wed_loss_re70.png) |
| 20 | 2022-03-30 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20220330_01` | -23.15 | True | 26.75 | target | [chart](charts/20_20220330_wed_loss_re70.png) |
| 21 | 2022-04-19 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20220419_01` | 312.40 | False | 0.00 | no_fill | [chart](charts/21_20220419_tue_win_re70.png) |
| 22 | 2022-08-02 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20220802_01` | -24.35 | True | 43.25 | target | [chart](charts/22_20220802_tue_loss_re70.png) |
| 23 | 2022-09-28 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20220928_01` | -26.25 | True | 37.40 | target | [chart](charts/23_20220928_wed_loss_re70.png) |
| 24 | 2022-10-26 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20221026_01` | -13.15 | True | -0.81 | eod_close | [chart](charts/24_20221026_wed_loss_re70.png) |
| 25 | 2022-11-09 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20221109_01` | -16.85 | True | 23.30 | target | [chart](charts/25_20221109_wed_loss_re70.png) |
| 26 | 2023-01-31 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20230131_01` | -6.45 | True | 33.15 | target | [chart](charts/26_20230131_tue_loss_re70.png) |
| 27 | 2023-05-22 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20230522_01` | -23.05 | True | 36.80 | eod_close | [chart](charts/27_20230522_mon_loss_re70.png) |
| 28 | 2023-07-03 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20230703_01` | -4.45 | True | -19.05 | stop | [chart](charts/28_20230703_mon_loss_re70.png) |
| 29 | 2023-07-12 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20230712_01` | -59.90 | True | -60.60 | stop | [chart](charts/29_20230712_wed_loss_re70.png) |
| 30 | 2023-09-06 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20230906_01` | -30.65 | True | -23.05 | stop | [chart](charts/30_20230906_wed_loss_re70.png) |
| 31 | 2023-11-01 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20231101_01` | -31.95 | True | 25.80 | target | [chart](charts/31_20231101_wed_loss_re70.png) |
| 32 | 2024-06-25 | Tuesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20240625_01` | -8.95 | False | 0.00 | no_fill | [chart](charts/32_20240625_tue_loss_re70.png) |
| 33 | 2024-07-08 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20240708_01` | -20.45 | True | 21.20 | target | [chart](charts/33_20240708_mon_loss_re70.png) |
| 34 | 2024-07-10 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20240710_01` | -14.35 | True | 22.30 | target | [chart](charts/34_20240710_wed_loss_re70.png) |
| 35 | 2024-09-02 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20240902_01` | -11.55 | True | -14.90 | stop | [chart](charts/35_20240902_mon_loss_re70.png) |
| 36 | 2024-09-30 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20240930_01` | -11.45 | True | -45.80 | stop | [chart](charts/36_20240930_mon_loss_re70.png) |
| 37 | 2025-02-12 | Wednesday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20250212_01` | -53.75 | False | 0.00 | no_fill | [chart](charts/37_20250212_wed_loss_re70.png) |
| 38 | 2025-04-07 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20250407_01` | 959.45 | False | 0.00 | no_fill | [chart](charts/38_20250407_mon_win_re70.png) |
| 39 | 2025-07-21 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20250721_01` | -87.55 | False | 0.00 | no_fill | [chart](charts/39_20250721_mon_loss_re70.png) |
| 40 | 2025-07-28 | Monday | `nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_20250728_01` | -5.95 | True | 18.95 | target | [chart](charts/40_20250728_mon_loss_re70.png) |
