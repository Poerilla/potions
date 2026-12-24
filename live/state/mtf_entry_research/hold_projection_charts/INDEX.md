# XAUUSD P75 hold-time projection charts

Research only. No backtest rerun. Baselines: daily P75 E0/R0 and hourly P75 E0/R0 Engine+PaperBroker unit fills.

Projection rule: at each trade entry, TP endpoint time = entry time + prior winning-trade median hold time for that strategy; SL endpoint time = entry time + prior losing-trade median hold time for that strategy. Medians use only trades already exited before that entry.

## Hold-time stats

| strategy | outcome | n | avg hours | median hours | avg days | median days |
|---|---|---:|---:|---:|---:|---:|
| daily_p75 | winner | 24 | 466.40 | 225.53 | 19.43 | 9.40 |
| daily_p75 | loser | 26 | 512.78 | 357.20 | 21.37 | 14.88 |
| hourly_p75 | winner | 436 | 50.82 | 26.42 | 2.12 | 1.10 |
| hourly_p75 | loser | 344 | 49.70 | 23.30 | 2.07 | 0.97 |

## Charts

| idx | strategy | trade | side | exit | usd | win med h | loss med h | chart |
|---:|---|---|---|---|---:|---:|---:|---|
| 1 | hourly_p75 | `r393_long_2010-12-27T02:59:00-05:00` | long | target | 1076 | 23.3 | 25.0 | [chart](charts/001_hourly_p75_r393_long_2010-12-27T025900-0500.png) |
| 2 | hourly_p75 | `r617_long_2015-09-18T09:59:00-04:00` | long | close | -287 | 26.4 | 23.7 | [chart](charts/002_hourly_p75_r617_long_2015-09-18T095900-0400.png) |
| 3 | hourly_p75 | `r50_short_2004-05-07T13:59:00-04:00` | short | close | -209 | 23.5 | 24.3 | [chart](charts/003_hourly_p75_r50_short_2004-05-07T135900-0400.png) |
| 4 | daily_p75 | `r9_long_2008-01-10T23:59:00-05:00` | long | stop | -2604 | 170.0 | 310.8 | [chart](charts/004_daily_p75_r9_long_2008-01-10T235900-0500.png) |
| 5 | daily_p75 | `r54_long_2023-11-29T23:59:00-05:00` | long | target | 3285 | 322.9 | 357.2 | [chart](charts/005_daily_p75_r54_long_2023-11-29T235900-0500.png) |
| 6 | daily_p75 | `r32_long_2017-04-12T23:59:00-04:00` | long | stop | -2328 | 316.5 | 435.2 | [chart](charts/006_daily_p75_r32_long_2017-04-12T235900-0400.png) |
| 7 | daily_p75 | `r61_short_2025-10-21T23:59:00-04:00` | short | target | 17585 | 242.8 | 367.9 | [chart](charts/007_daily_p75_r61_short_2025-10-21T235900-0400.png) |
| 8 | daily_p75 | `r39_short_2019-05-19T22:00:00-04:00` | short | stop | -1985 | 356.5 | 370.1 | [chart](charts/008_daily_p75_r39_short_2019-05-19T220000-0400.png) |
| 9 | daily_p75 | `r36_long_2018-08-21T23:59:00-04:00` | long | target | 2098 | 282.8 | 372.2 | [chart](charts/009_daily_p75_r36_long_2018-08-21T235900-0400.png) |
| 10 | daily_p75 | `r17_short_2011-08-14T23:59:00-04:00` | short | stop | -7458 | 202.9 | 372.2 | [chart](charts/010_daily_p75_r17_short_2011-08-14T235900-0400.png) |
| 11 | hourly_p75 | `r660_long_2016-11-09T04:59:00-05:00` | long | stop | -2162 | 26.4 | 23.8 | [chart](charts/011_hourly_p75_r660_long_2016-11-09T045900-0500.png) |
| 12 | hourly_p75 | `r261_long_2008-11-24T10:59:00-05:00` | long | stop | -2086 | 23.1 | 23.3 | [chart](charts/012_hourly_p75_r261_long_2008-11-24T105900-0500.png) |
| 13 | hourly_p75 | `r185_long_2008-01-03T08:59:00-05:00` | long | close | -454 | 29.0 | 28.8 | [chart](charts/013_hourly_p75_r185_long_2008-01-03T085900-0500.png) |
| 14 | hourly_p75 | `r863_long_2021-11-04T13:59:00-04:00` | long | target | 1379 | 26.3 | 23.8 | [chart](charts/014_hourly_p75_r863_long_2021-11-04T135900-0400.png) |
| 15 | daily_p75 | `r28_long_2014-06-30T23:59:00-04:00` | long | stop | -4618 | 316.5 | 372.2 | [chart](charts/015_daily_p75_r28_long_2014-06-30T235900-0400.png) |
| 16 | daily_p75 | `r16_long_2010-10-06T23:59:00-04:00` | long | target | 2909 | 242.8 | 372.2 | [chart](charts/016_daily_p75_r16_long_2010-10-06T235900-0400.png) |
| 17 | hourly_p75 | `r484_long_2013-01-17T17:59:00-05:00` | long | stop | -1792 | 26.0 | 24.2 | [chart](charts/017_hourly_p75_r484_long_2013-01-17T175900-0500.png) |
| 18 | hourly_p75 | `r89_short_2006-02-10T16:59:00-05:00` | short | target | 884 | 27.6 | 27.4 | [chart](charts/018_hourly_p75_r89_short_2006-02-10T165900-0500.png) |
| 19 | daily_p75 | `r29_short_2015-03-11T23:59:00-04:00` | short | stop | -3707 | 316.5 | 492.8 | [chart](charts/019_daily_p75_r29_short_2015-03-11T235900-0400.png) |
| 20 | daily_p75 | `r55_short_2023-12-05T23:59:00-05:00` | short | close | 2835 | 282.8 | 357.2 | [chart](charts/020_daily_p75_r55_short_2023-12-05T235900-0500.png) |
| 21 | hourly_p75 | `r1006_short_2025-02-25T16:59:00-05:00` | short | target | 3413 | 26.7 | 23.6 | [chart](charts/021_hourly_p75_r1006_short_2025-02-25T165900-0500.png) |
| 22 | daily_p75 | `r23_long_2012-11-07T23:59:00-05:00` | long | stop | -4206 | 316.5 | 370.1 | [chart](charts/022_daily_p75_r23_long_2012-11-07T235900-0500.png) |
| 23 | hourly_p75 | `r266_long_2008-12-24T15:59:00-05:00` | long | target | 1062 | 23.1 | 23.4 | [chart](charts/023_hourly_p75_r266_long_2008-12-24T155900-0500.png) |
| 24 | daily_p75 | `r46_short_2020-09-23T23:59:00-04:00` | short | close | 3034 | 242.8 | 367.9 | [chart](charts/024_daily_p75_r46_short_2020-09-23T235900-0400.png) |
| 25 | daily_p75 | `r40_long_2019-06-23T22:00:00-04:00` | long | target | 3595 | 356.5 | 367.9 | [chart](charts/025_daily_p75_r40_long_2019-06-23T220000-0400.png) |
| 26 | daily_p75 | `r41_long_2019-08-06T23:59:00-04:00` | long | target | 3587 | 322.9 | 367.9 | [chart](charts/026_daily_p75_r41_long_2019-08-06T235900-0400.png) |
| 27 | daily_p75 | `r18_long_2011-09-04T21:00:00-04:00` | long | stop | -11236 | 202.9 | 310.8 | [chart](charts/027_daily_p75_r18_long_2011-09-04T210000-0400.png) |
| 28 | hourly_p75 | `r313_long_2009-09-08T07:59:00-04:00` | long | stop | -828 | 23.1 | 24.6 | [chart](charts/028_hourly_p75_r313_long_2009-09-08T075900-0400.png) |
| 29 | daily_p75 | `r45_long_2020-08-05T23:59:00-04:00` | long | stop | -6419 | 242.8 | 370.1 | [chart](charts/029_daily_p75_r45_long_2020-08-05T235900-0400.png) |
| 30 | daily_p75 | `r31_short_2016-10-06T23:59:00-04:00` | short | stop | -4588 | 316.5 | 372.2 | [chart](charts/030_daily_p75_r31_short_2016-10-06T235900-0400.png) |
| 31 | hourly_p75 | `r162_short_2007-09-14T17:59:00-04:00` | short | stop | -855 | 29.1 | 32.1 | [chart](charts/031_hourly_p75_r162_short_2007-09-14T175900-0400.png) |
| 32 | daily_p75 | `r33_short_2018-06-19T23:59:00-04:00` | short | target | 2752 | 316.5 | 372.2 | [chart](charts/032_daily_p75_r33_short_2018-06-19T235900-0400.png) |
| 33 | daily_p75 | `r38_short_2019-03-04T23:59:00-05:00` | short | stop | -2519 | 356.5 | 372.2 | [chart](charts/033_daily_p75_r38_short_2019-03-04T235900-0500.png) |
| 34 | daily_p75 | `r53_long_2023-10-18T23:59:00-04:00` | long | target | 6278 | 356.5 | 357.2 | [chart](charts/034_daily_p75_r53_long_2023-10-18T235900-0400.png) |
| 35 | hourly_p75 | `r95_long_2006-04-19T18:59:00-04:00` | long | target | 855 | 26.3 | 27.7 | [chart](charts/035_hourly_p75_r95_long_2006-04-19T185900-0400.png) |
| 36 | hourly_p75 | `r595_long_2015-04-27T16:59:00-04:00` | long | close | 918 | 26.5 | 23.5 | [chart](charts/036_hourly_p75_r595_long_2015-04-27T165900-0400.png) |
| 37 | hourly_p75 | `r297_long_2009-05-21T00:59:00-04:00` | long | target | 1087 | 22.9 | 24.6 | [chart](charts/037_hourly_p75_r297_long_2009-05-21T005900-0400.png) |
| 38 | daily_p75 | `r58_long_2024-04-08T23:59:00-04:00` | long | target | 6266 | 322.9 | 357.2 | [chart](charts/038_daily_p75_r58_long_2024-04-08T235900-0400.png) |
| 39 | hourly_p75 | `r640_long_2016-03-16T20:59:00-04:00` | long | stop | -3201 | 26.5 | 23.5 | [chart](charts/039_hourly_p75_r640_long_2016-03-16T205900-0400.png) |
| 40 | daily_p75 | `r43_short_2020-01-09T23:59:00-05:00` | short | stop | -4320 | 282.8 | 367.9 | [chart](charts/040_daily_p75_r43_short_2020-01-09T235900-0500.png) |
| 41 | daily_p75 | `r48_short_2021-08-08T23:59:00-04:00` | short | stop | -4516 | 282.8 | 367.9 | [chart](charts/041_daily_p75_r48_short_2021-08-08T235900-0400.png) |
| 42 | daily_p75 | `r59_short_2024-11-11T23:59:00-05:00` | short | stop | -9746 | 282.8 | 357.2 | [chart](charts/042_daily_p75_r59_short_2024-11-11T235900-0500.png) |
| 43 | hourly_p75 | `r473_short_2012-11-02T14:59:00-04:00` | short | stop | -1651 | 25.8 | 24.2 | [chart](charts/043_hourly_p75_r473_short_2012-11-02T145900-0400.png) |
| 44 | daily_p75 | `r34_short_2018-07-19T23:59:00-04:00` | short | target | 1885 | 242.8 | 372.2 | [chart](charts/044_daily_p75_r34_short_2018-07-19T235900-0400.png) |
| 45 | hourly_p75 | `r326_short_2009-12-04T19:59:00-05:00` | short | target | 1837 | 22.9 | 24.6 | [chart](charts/045_hourly_p75_r326_short_2009-12-04T195900-0500.png) |
| 46 | daily_p75 | `r50_short_2023-02-13T23:59:00-05:00` | short | stop | -5736 | 322.9 | 357.2 | [chart](charts/046_daily_p75_r50_short_2023-02-13T235900-0500.png) |
| 47 | daily_p75 | `r22_long_2012-09-16T23:59:00-04:00` | long | stop | -5606 | 316.5 | 367.9 | [chart](charts/047_daily_p75_r22_long_2012-09-16T235900-0400.png) |
| 48 | hourly_p75 | `r939_long_2023-06-23T13:59:00-04:00` | long | stop | -1100 | 26.7 | 23.8 | [chart](charts/048_hourly_p75_r939_long_2023-06-23T135900-0400.png) |
| 49 | hourly_p75 | `r397_short_2011-01-20T15:59:00-05:00` | short | target | 1305 | 23.3 | 25.4 | [chart](charts/049_hourly_p75_r397_short_2011-01-20T155900-0500.png) |
| 50 | hourly_p75 | `r221_long_2008-06-18T17:59:00-04:00` | long | target | 1447 | 24.1 | 23.9 | [chart](charts/050_hourly_p75_r221_long_2008-06-18T175900-0400.png) |
| 51 | daily_p75 | `r44_long_2020-08-02T22:00:00-04:00` | long | target | 5478 | 282.8 | 370.1 | [chart](charts/051_daily_p75_r44_long_2020-08-02T220000-0400.png) |
| 52 | hourly_p75 | `r180_long_2007-12-26T16:59:00-05:00` | long | target | 484 | 29.0 | 28.8 | [chart](charts/052_hourly_p75_r180_long_2007-12-26T165900-0500.png) |
| 53 | daily_p75 | `r12_long_2008-09-21T21:00:00-04:00` | long | stop | -9181 | 202.9 | 249.4 | [chart](charts/053_daily_p75_r12_long_2008-09-21T210000-0400.png) |
| 54 | daily_p75 | `r8_short_2007-11-15T23:59:00-05:00` | short | stop | -4078 | 170.0 | 372.2 | [chart](charts/054_daily_p75_r8_short_2007-11-15T235900-0500.png) |
| 55 | daily_p75 | `r6_long_2006-04-06T23:59:00-04:00` | long | target | 1893 | 97.2 | 381.4 | [chart](charts/055_daily_p75_r6_long_2006-04-06T235900-0400.png) |
| 56 | hourly_p75 | `r113_long_2006-09-05T13:59:00-04:00` | long | stop | -698 | 29.0 | 27.7 | [chart](charts/056_hourly_p75_r113_long_2006-09-05T135900-0400.png) |
| 57 | hourly_p75 | `r487_long_2013-02-04T16:59:00-05:00` | long | close | -838 | 26.0 | 23.9 | [chart](charts/057_hourly_p75_r487_long_2013-02-04T165900-0500.png) |
| 58 | hourly_p75 | `r874_short_2022-02-22T11:59:00-05:00` | short | stop | -1601 | 26.3 | 23.8 | [chart](charts/058_hourly_p75_r874_short_2022-02-22T115900-0500.png) |
| 59 | hourly_p75 | `r764_short_2019-09-06T09:59:00-04:00` | short | stop | -1353 | 26.3 | 23.8 | [chart](charts/059_hourly_p75_r764_short_2019-09-06T095900-0400.png) |
| 60 | daily_p75 | `r65_short_2026-03-19T23:59:00-04:00` | short | open_mark | -1639 | 225.5 | 367.9 | [chart](charts/060_daily_p75_r65_short_2026-03-19T235900-0400.png) |
| 61 | hourly_p75 | `r737_long_2019-01-07T01:59:00-05:00` | long | close | -708 | 26.3 | 23.8 | [chart](charts/061_hourly_p75_r737_long_2019-01-07T015900-0500.png) |
| 62 | daily_p75 | `r14_short_2010-07-06T23:59:00-04:00` | short | stop | -4734 | 242.8 | 310.8 | [chart](charts/062_daily_p75_r14_short_2010-07-06T235900-0400.png) |
| 63 | hourly_p75 | `r1030_long_2026-01-21T03:59:00-05:00` | long | stop | -6076 | 26.6 | 23.4 | [chart](charts/063_hourly_p75_r1030_long_2026-01-21T035900-0500.png) |
| 64 | daily_p75 | `r10_short_2008-03-21T00:00:00-04:00` | short | target | 5964 | 170.0 | 249.4 | [chart](charts/064_daily_p75_r10_short_2008-03-21T000000-0400.png) |
| 65 | hourly_p75 | `r675_long_2017-05-17T14:59:00-04:00` | long | stop | -699 | 26.3 | 23.8 | [chart](charts/065_hourly_p75_r675_long_2017-05-17T145900-0400.png) |
| 66 | hourly_p75 | `r384_short_2010-10-19T13:59:00-04:00` | short | target | 1500 | 22.8 | 25.0 | [chart](charts/066_hourly_p75_r384_short_2010-10-19T135900-0400.png) |
| 67 | hourly_p75 | `r711_short_2018-06-20T17:59:00-04:00` | short | target | 693 | 26.4 | 23.8 | [chart](charts/067_hourly_p75_r711_short_2018-06-20T175900-0400.png) |
| 68 | hourly_p75 | `r871_long_2022-02-03T16:59:00-05:00` | long | close | -988 | 26.3 | 23.9 | [chart](charts/068_hourly_p75_r871_long_2022-02-03T165900-0500.png) |
| 69 | daily_p75 | `r7_short_2006-06-14T23:59:00-04:00` | short | stop | -4402 | 170.0 | 381.4 | [chart](charts/069_daily_p75_r7_short_2006-06-14T235900-0400.png) |
| 70 | hourly_p75 | `r528_short_2013-09-12T08:59:00-04:00` | short | target | 1658 | 25.9 | 23.9 | [chart](charts/070_hourly_p75_r528_short_2013-09-12T085900-0400.png) |
| 71 | hourly_p75 | `r952_long_2023-08-29T15:59:00-04:00` | long | close | 1012 | 26.6 | 23.8 | [chart](charts/071_hourly_p75_r952_long_2023-08-29T155900-0400.png) |
| 72 | daily_p75 | `r49_short_2022-07-06T23:59:00-04:00` | short | target | 4821 | 282.8 | 357.2 | [chart](charts/072_daily_p75_r49_short_2022-07-06T235900-0400.png) |
| 73 | daily_p75 | `r52_short_2023-10-02T23:59:00-04:00` | short | stop | -3371 | 356.5 | 367.9 | [chart](charts/073_daily_p75_r52_short_2023-10-02T235900-0400.png) |
| 74 | hourly_p75 | `r552_long_2014-04-02T13:59:00-04:00` | long | stop | -871 | 26.1 | 24.2 | [chart](charts/074_hourly_p75_r552_long_2014-04-02T135900-0400.png) |
| 75 | hourly_p75 | `r794_short_2020-06-05T13:59:00-04:00` | short | stop | -2407 | 26.3 | 23.8 | [chart](charts/075_hourly_p75_r794_short_2020-06-05T135900-0400.png) |
| 76 | daily_p75 | `r27_short_2014-05-28T23:59:00-04:00` | short | stop | -3029 | 316.5 | 492.8 | [chart](charts/076_daily_p75_r27_short_2014-05-28T235900-0400.png) |
| 77 | daily_p75 | `r26_short_2013-06-26T23:59:00-04:00` | short | stop | -7401 | 316.5 | 372.2 | [chart](charts/077_daily_p75_r26_short_2013-06-26T235900-0400.png) |
| 78 | hourly_p75 | `r1005_long_2025-02-04T13:59:00-05:00` | long | target | 2028 | 26.8 | 23.6 | [chart](charts/078_hourly_p75_r1005_long_2025-02-04T135900-0500.png) |
| 79 | hourly_p75 | `r789_long_2020-02-18T16:59:00-05:00` | long | target | 1127 | 26.3 | 23.8 | [chart](charts/079_hourly_p75_r789_long_2020-02-18T165900-0500.png) |
| 80 | hourly_p75 | `r199_long_2008-03-05T16:59:00-05:00` | long | close | -908 | 27.6 | 26.4 | [chart](charts/080_hourly_p75_r199_long_2008-03-05T165900-0500.png) |
| 81 | hourly_p75 | `r704_long_2018-03-21T19:59:00-04:00` | long | target | 1213 | 26.4 | 23.7 | [chart](charts/081_hourly_p75_r704_long_2018-03-21T195900-0400.png) |
| 82 | hourly_p75 | `r762_long_2019-08-14T16:59:00-04:00` | long | close | -285 | 26.3 | 23.8 | [chart](charts/082_hourly_p75_r762_long_2019-08-14T165900-0400.png) |
| 83 | daily_p75 | `r13_long_2009-01-26T23:59:00-05:00` | long | target | 5048 | 202.9 | 310.8 | [chart](charts/083_daily_p75_r13_long_2009-01-26T235900-0500.png) |
| 84 | hourly_p75 | `r288_short_2009-04-03T12:59:00-04:00` | short | target | 1391 | 23.1 | 24.6 | [chart](charts/084_hourly_p75_r288_short_2009-04-03T125900-0400.png) |
| 85 | daily_p75 | `r20_short_2012-03-06T23:59:00-05:00` | short | target | 10457 | 242.8 | 367.9 | [chart](charts/085_daily_p75_r20_short_2012-03-06T235900-0500.png) |
| 86 | daily_p75 | `r60_long_2025-04-13T22:00:00-04:00` | long | target | 11286 | 282.8 | 367.9 | [chart](charts/086_daily_p75_r60_long_2025-04-13T220000-0400.png) |
| 87 | daily_p75 | `r11_short_2008-08-12T23:59:00-04:00` | short | target | 4676 | 163.0 | 249.4 | [chart](charts/087_daily_p75_r11_short_2008-08-12T235900-0400.png) |
| 88 | hourly_p75 | `r577_short_2014-10-29T19:59:00-04:00` | short | target | 1133 | 26.3 | 24.2 | [chart](charts/088_hourly_p75_r577_short_2014-10-29T195900-0400.png) |
| 89 | hourly_p75 | `r732_long_2018-11-30T20:59:00-05:00` | long | target | 478 | 26.3 | 23.8 | [chart](charts/089_hourly_p75_r732_long_2018-11-30T205900-0500.png) |
| 90 | hourly_p75 | `r71_long_2005-10-06T18:59:00-04:00` | long | target | 630 | 27.6 | 27.4 | [chart](charts/090_hourly_p75_r71_long_2005-10-06T185900-0400.png) |
| 91 | hourly_p75 | `r895_long_2022-08-09T08:59:00-04:00` | long | stop | -2192 | 26.3 | 23.8 | [chart](charts/091_hourly_p75_r895_long_2022-08-09T085900-0400.png) |
| 92 | daily_p75 | `r37_long_2019-01-28T23:59:00-05:00` | long | target | 2345 | 322.9 | 372.2 | [chart](charts/092_daily_p75_r37_long_2019-01-28T235900-0500.png) |
| 93 | daily_p75 | `r19_long_2012-01-26T23:59:00-05:00` | long | target | 6395 | 202.9 | 367.9 | [chart](charts/093_daily_p75_r19_long_2012-01-26T235900-0500.png) |
| 94 | daily_p75 | `r51_long_2023-03-23T23:59:00-04:00` | long | target | 7076 | 322.9 | 367.9 | [chart](charts/094_daily_p75_r51_long_2023-03-23T235900-0400.png) |
| 95 | hourly_p75 | `r945_long_2023-07-20T01:59:00-04:00` | long | stop | -1268 | 26.6 | 23.8 | [chart](charts/095_hourly_p75_r945_long_2023-07-20T015900-0400.png) |
| 96 | hourly_p75 | `r293_long_2009-04-29T12:59:00-04:00` | long | stop | -1352 | 22.9 | 25.4 | [chart](charts/096_hourly_p75_r293_long_2009-04-29T125900-0400.png) |
| 97 | hourly_p75 | `r777_long_2019-11-13T04:59:00-05:00` | long | target | 1130 | 26.3 | 23.8 | [chart](charts/097_hourly_p75_r777_long_2019-11-13T045900-0500.png) |
| 98 | hourly_p75 | `r913_long_2023-01-06T16:59:00-05:00` | long | target | 1955 | 26.5 | 23.8 | [chart](charts/098_hourly_p75_r913_long_2023-01-06T165900-0500.png) |
| 99 | hourly_p75 | `r67_short_2005-07-05T00:59:00-04:00` | short | target | 502 | 29.0 | 33.0 | [chart](charts/099_hourly_p75_r67_short_2005-07-05T005900-0400.png) |
| 100 | hourly_p75 | `r241_long_2008-09-04T07:59:00-04:00` | long | stop | -1793 | 23.5 | 23.3 | [chart](charts/100_hourly_p75_r241_long_2008-09-04T075900-0400.png) |
