# NAS100 Body-P75 <=8m MTW 70% retrace + 3R runner charts

Research-only pandas sidecar and chart pack. No Engine replay rerun and no demo/order/config changes.

Variant: main break is the signal; 70% OR retrace entry. First sidecar leg is fixed 3 contracts to 1R / -1R. Added runner leg is another fixed 3 contracts targeting 3R; runner SL moves to breakeven when 1R is hit.

## Performance summary

| signals | filled | fill rate | main net | 1R leg net | runner net | sidecar combo net | sidecar / main | main + sidecar | combo win rate | combo PF | runner 3R | runner BE | runner stop | runner EOD |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 205 | 123 | 60.0% | $5112.45 | $652.71 | $1365.57 | $2018.28 | 39.5% | $7130.73 | 56.1% | 1.12 | 9 | 25 | 49 | 40 |

## Charts

| # | session | main net | 1R net | runner net | combo net | runner exit | chart |
|---:|---|---:|---:|---:|---:|---|---|
| 1 | 2016-12-27 | $-53.70 | $0.00 | $0.00 | $0.00 | no_fill | [charts/01_20161227_tue_loss_runner3r.png](charts/01_20161227_tue_loss_runner3r.png) |
| 2 | 2017-03-08 | $-14.50 | $0.00 | $0.00 | $0.00 | no_fill | [charts/02_20170308_wed_loss_runner3r.png](charts/02_20170308_wed_loss_runner3r.png) |
| 3 | 2017-06-05 | $-7.55 | $15.30 | $10.80 | $26.10 | eod_close | [charts/03_20170605_mon_win_runner3r.png](charts/03_20170605_mon_win_runner3r.png) |
| 4 | 2018-01-08 | $-1.95 | $33.00 | $60.75 | $93.75 | eod_close | [charts/04_20180108_mon_win_runner3r.png](charts/04_20180108_mon_win_runner3r.png) |
| 5 | 2018-06-18 | $101.15 | $0.00 | $0.00 | $0.00 | no_fill | [charts/05_20180618_mon_loss_runner3r.png](charts/05_20180618_mon_loss_runner3r.png) |
| 6 | 2018-06-19 | $-3.95 | $117.90 | $183.78 | $301.68 | eod_close | [charts/06_20180619_tue_win_runner3r.png](charts/06_20180619_tue_win_runner3r.png) |
| 7 | 2018-07-02 | $179.20 | $0.00 | $0.00 | $0.00 | no_fill | [charts/07_20180702_mon_loss_runner3r.png](charts/07_20180702_mon_loss_runner3r.png) |
| 8 | 2018-07-25 | $-2.75 | $60.90 | $191.70 | $252.60 | target_3r | [charts/08_20180725_wed_win_runner3r.png](charts/08_20180725_wed_win_runner3r.png) |
| 9 | 2019-01-23 | $-6.05 | $-69.30 | $-69.30 | $-138.60 | stop | [charts/09_20190123_wed_loss_runner3r.png](charts/09_20190123_wed_loss_runner3r.png) |
| 10 | 2019-05-15 | $114.00 | $0.00 | $0.00 | $0.00 | no_fill | [charts/10_20190515_wed_loss_runner3r.png](charts/10_20190515_wed_loss_runner3r.png) |
| 11 | 2019-07-10 | $-55.05 | $80.52 | $75.72 | $156.24 | eod_close | [charts/11_20190710_wed_win_runner3r.png](charts/11_20190710_wed_win_runner3r.png) |
| 12 | 2019-09-23 | $-10.45 | $70.80 | $38.61 | $109.41 | eod_close | [charts/12_20190923_mon_win_runner3r.png](charts/12_20190923_mon_win_runner3r.png) |
| 13 | 2020-08-12 | $175.10 | $0.00 | $0.00 | $0.00 | no_fill | [charts/13_20200812_wed_loss_runner3r.png](charts/13_20200812_wed_loss_runner3r.png) |
| 14 | 2021-01-13 | $-4.05 | $150.30 | $260.76 | $411.06 | eod_close | [charts/14_20210113_wed_win_runner3r.png](charts/14_20210113_wed_win_runner3r.png) |
| 15 | 2021-03-10 | $-2.05 | $-297.00 | $-297.00 | $-594.00 | stop | [charts/15_20210310_wed_loss_runner3r.png](charts/15_20210310_wed_loss_runner3r.png) |
| 16 | 2021-03-31 | $259.40 | $0.00 | $0.00 | $0.00 | no_fill | [charts/16_20210331_wed_loss_runner3r.png](charts/16_20210331_wed_loss_runner3r.png) |
| 17 | 2021-06-02 | $-9.95 | $102.60 | $-4.50 | $98.10 | breakeven_stop | [charts/17_20210602_wed_win_runner3r.png](charts/17_20210602_wed_win_runner3r.png) |
| 18 | 2021-12-07 | $220.90 | $0.00 | $0.00 | $0.00 | no_fill | [charts/18_20211207_tue_loss_runner3r.png](charts/18_20211207_tue_loss_runner3r.png) |
| 19 | 2022-01-19 | $-19.85 | $-266.10 | $-266.10 | $-532.20 | stop | [charts/19_20220119_wed_loss_runner3r.png](charts/19_20220119_wed_loss_runner3r.png) |
| 20 | 2022-03-30 | $-23.15 | $160.50 | $-4.50 | $156.00 | breakeven_stop | [charts/20_20220330_wed_win_runner3r.png](charts/20_20220330_wed_win_runner3r.png) |
| 21 | 2022-04-19 | $312.40 | $0.00 | $0.00 | $0.00 | no_fill | [charts/21_20220419_tue_loss_runner3r.png](charts/21_20220419_tue_loss_runner3r.png) |
| 22 | 2022-08-02 | $-24.35 | $259.50 | $122.40 | $381.90 | eod_close | [charts/22_20220802_tue_win_runner3r.png](charts/22_20220802_tue_win_runner3r.png) |
| 23 | 2022-09-28 | $-26.25 | $224.40 | $682.20 | $906.60 | target_3r | [charts/23_20220928_wed_win_runner3r.png](charts/23_20220928_wed_win_runner3r.png) |
| 24 | 2022-10-26 | $-13.15 | $-4.86 | $-10.86 | $-15.72 | eod_close | [charts/24_20221026_wed_loss_runner3r.png](charts/24_20221026_wed_loss_runner3r.png) |
| 25 | 2022-11-09 | $-16.85 | $139.80 | $-4.50 | $135.30 | breakeven_stop | [charts/25_20221109_wed_win_runner3r.png](charts/25_20221109_wed_win_runner3r.png) |
| 26 | 2023-01-31 | $-6.45 | $198.90 | $488.28 | $687.18 | eod_close | [charts/26_20230131_tue_win_runner3r.png](charts/26_20230131_tue_win_runner3r.png) |
| 27 | 2023-05-22 | $-23.05 | $110.40 | $102.30 | $212.70 | eod_close | [charts/27_20230522_mon_win_runner3r.png](charts/27_20230522_mon_win_runner3r.png) |
| 28 | 2023-07-03 | $-4.45 | $-114.30 | $-114.30 | $-228.60 | stop | [charts/28_20230703_mon_loss_runner3r.png](charts/28_20230703_mon_loss_runner3r.png) |
| 29 | 2023-07-12 | $-59.90 | $-121.20 | $-121.20 | $-242.40 | stop | [charts/29_20230712_wed_loss_runner3r.png](charts/29_20230712_wed_loss_runner3r.png) |
| 30 | 2023-09-06 | $-30.65 | $-138.30 | $-138.30 | $-276.60 | stop | [charts/30_20230906_wed_loss_runner3r.png](charts/30_20230906_wed_loss_runner3r.png) |
| 31 | 2023-11-01 | $-31.95 | $154.80 | $473.40 | $628.20 | target_3r | [charts/31_20231101_wed_win_runner3r.png](charts/31_20231101_wed_win_runner3r.png) |
| 32 | 2024-06-25 | $-8.95 | $0.00 | $0.00 | $0.00 | no_fill | [charts/32_20240625_tue_loss_runner3r.png](charts/32_20240625_tue_loss_runner3r.png) |
| 33 | 2024-07-08 | $-20.45 | $127.20 | $-4.50 | $122.70 | breakeven_stop | [charts/33_20240708_mon_win_runner3r.png](charts/33_20240708_mon_win_runner3r.png) |
| 34 | 2024-07-10 | $-14.35 | $133.80 | $410.40 | $544.20 | target_3r | [charts/34_20240710_wed_win_runner3r.png](charts/34_20240710_wed_win_runner3r.png) |
| 35 | 2024-09-02 | $-11.55 | $-89.40 | $-89.40 | $-178.80 | stop | [charts/35_20240902_mon_loss_runner3r.png](charts/35_20240902_mon_loss_runner3r.png) |
| 36 | 2024-09-30 | $-11.45 | $-274.80 | $-274.80 | $-549.60 | stop | [charts/36_20240930_mon_loss_runner3r.png](charts/36_20240930_mon_loss_runner3r.png) |
| 37 | 2025-02-12 | $-53.75 | $0.00 | $0.00 | $0.00 | no_fill | [charts/37_20250212_wed_loss_runner3r.png](charts/37_20250212_wed_loss_runner3r.png) |
| 38 | 2025-04-07 | $959.45 | $0.00 | $0.00 | $0.00 | no_fill | [charts/38_20250407_mon_loss_runner3r.png](charts/38_20250407_mon_loss_runner3r.png) |
| 39 | 2025-07-21 | $-87.55 | $0.00 | $0.00 | $0.00 | no_fill | [charts/39_20250721_mon_loss_runner3r.png](charts/39_20250721_mon_loss_runner3r.png) |
| 40 | 2025-07-28 | $-5.95 | $113.70 | $-4.50 | $109.20 | breakeven_stop | [charts/40_20250728_mon_win_runner3r.png](charts/40_20250728_mon_win_runner3r.png) |
