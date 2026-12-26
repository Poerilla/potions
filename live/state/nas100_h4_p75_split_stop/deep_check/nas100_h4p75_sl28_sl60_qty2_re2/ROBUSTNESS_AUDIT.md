# NAS100 4h P75 28/60 split-stop second reclaim — instrument deep-check / robustness

Adapted from the NQ prior-opposed robustness audit. Prior-opposed gap/OR filters are **not applicable** — skipped.

## Headline

| Metric | Value |
|---|---:|
| Campaigns | 111 |
| Net | $9933.10 |
| Campaign closed DD | $-2302.60 |
| Win rate | 44.14% |
| Profit factor | 1.639 |
| Avg trade | $89.49 |
| Median trade | $-93.27 |
| Max losing streak | 8 |
| Full initial SL losses | 57 (51.4%) |
| Hit TP (any) | 40.5% |
| EOD / flatten | 0.0% |

## Fragility

- Top-10 winners contribute more than 45% of total net.
- 9 rolling 50-campaign windows have PF < 1.0.
- At least one calendar year is net-negative.
- Weakest year is 2019: $-254.31 net, -0.47 N/S.
- Full initial SL share is high (51.4%).

## Concentration

| Metric | Value |
|---|---:|
| Top 10 winners net | $12234.25 |
| Top 10 share of net | 123.17% |
| Worst 10 losers net | $-4514.47 |
| Worst 10 share of |net| | 45.45% |

## Execution fragility

| Metric | Value |
|---|---:|
| Stop adverse fill cost | $75.99 |
| Gap-through beyond 1 tick | $62.59 |
| Filled stop count | 134 |

## Recovery

| Metric | Value |
|---|---:|
| Max recovery bars | 1420231 |
| Max recovery calendar days | 1493 |
| Unresolved recovery days | 141 |
| Bars in close-equity DD | 88.22% |

## Yearly stability

|    year |   trades |   net_usd |   stress_dd_usd |   net_over_stress |   win_rate_pct |   profit_factor |   return_on_start_equity |
|--------:|---------:|----------:|----------------:|------------------:|---------------:|----------------:|-------------------------:|
| 2017.00 |     7.00 |     55.45 |         -284.66 |              0.19 |          42.86 |            1.14 |                     0.00 |
| 2018.00 |    13.00 |   -491.72 |        -1388.07 |             -0.35 |          30.77 |            0.65 |                    -0.00 |
| 2019.00 |     9.00 |   -254.31 |         -539.12 |             -0.47 |          22.22 |            0.71 |                    -0.00 |
| 2020.00 |     7.00 |    201.15 |         -994.66 |              0.20 |          42.86 |            1.18 |                     0.00 |
| 2021.00 |    18.00 |   -521.40 |        -1614.43 |             -0.32 |          44.44 |            0.81 |                    -0.01 |
| 2022.00 |    13.00 |   4044.09 |         -966.63 |              4.18 |          61.54 |            3.20 |                     0.04 |
| 2023.00 |    16.00 |    365.58 |        -1694.62 |              0.22 |          37.50 |            1.15 |                     0.00 |
| 2024.00 |    20.00 |   2030.38 |        -1210.66 |              1.68 |          55.00 |            1.65 |                     0.02 |
| 2025.00 |     8.00 |   4503.87 |        -1427.56 |              3.15 |          50.00 |            3.89 |                     0.04 |

## Rolling stability (50)

- Windows: 62
- Worst rolling PF: 0.772
- Worst rolling Net/closed-DD: -0.69
- Rolling PF < 1.0 count: 9

## Exit dependency

| exit_reason   |   units |   net_usd |   avg_unit |
|:--------------|--------:|----------:|-----------:|
| target        |      29 |  19964.95 |     688.45 |
| stop,target   |      16 |   3209.39 |     200.59 |
| close         |       5 |   2057.10 |     411.42 |
| close,stop    |       4 |   -951.40 |    -237.85 |
| stop          |      57 | -14346.95 |    -251.70 |

## Cross-regime quartiles

### ATR14 quartile

| atr14_quartile   |   trades |   net_usd |   win_rate_pct |   profit_factor |   avg_trade |   closed_dd_usd |   net_over_closed_dd |
|:-----------------|---------:|----------:|---------------:|----------------:|------------:|----------------:|---------------------:|
| Q1 low           |       28 |  -1931.88 |          21.43 |            0.38 |      -69.00 |        -2117.43 |                -0.91 |
| Q2               |       28 |    863.30 |          46.43 |            1.26 |       30.83 |        -1420.76 |                 0.61 |
| Q3               |       27 |   5675.11 |          66.67 |            2.91 |      210.19 |         -741.52 |                 7.65 |
| Q4 high          |       28 |   5326.57 |          42.86 |            1.88 |      190.23 |        -2718.99 |                 1.96 |

## Files

- `yearly_breakdown.csv`
- `campaigns_robustness.csv`
- `rolling_50.csv`
- `exit_reason_contribution.csv`
- `entry_hour_dist.csv` / `exit_hour_dist.csv`
- `charts/`
