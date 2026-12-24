# XAUUSD EMA400 + Daily P75 adaptive sizing sweep

Research only. Daily sidecar from completed Engine+PaperBroker joint tape; no fresh Engine replay and no demo/live change.

Hub: `live/state/xauusd_hourly_ema400_daily_p75_joint/adaptive_sizing`
DSR: `TRL-XAU-H1EMA400-D1P75-JOINT-ADAPT-20261224`

## 1x reference

- Native 1x joint tape: net $538,122, stress -$47,903, N/S 11.23.
- 1x survivable capital with 25% buffer: $4,502.
- 1x at that capital: survived True, net $538,122, stress -$47,903.
- 1x at $100k: survived True, net $538,122, stress -$47,903.

## Adaptive board

| policy | mode | capital | survived | net | vs 1x | stress | N/S | Calmar | max units | end units |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| A50_1y | min_survivable | $29,192,926 | no | -$70,802,090 | -$71,340,212 | -$514,016,228 | -0.14 | -0.74 | 14952.98 | 0.00 |
| A50_1y | capital_100k | $100,000 | no | -$243,311 | -$781,432 | -$1,770,379 | -0.14 | -0.74 | 51.50 | 0.00 |
| A50_2y | min_survivable | $29,192,926 | no | $3,573,097,054 | $3,572,558,932 | -$474,329,886 | 7.53 | 0.24 | 27060.00 | 27060.00 |
| A50_2y | capital_100k | $100,000 | no | $11,933,756 | $11,395,634 | -$1,584,539 | 7.53 | 0.24 | 90.40 | 90.40 |
| A75_2y | min_survivable | $29,192,926 | no | -$84,692,577 | -$85,230,698 | -$685,611,490 | -0.12 | -0.74 | 19944.77 | 0.00 |
| A75_2y | capital_100k | $100,000 | no | -$297,939 | -$836,060 | -$2,445,223 | -0.12 | -0.74 | 71.13 | 0.00 |

## Stance

Adaptive sizing materially changes path exposure. Treat this as research only; no deployment or demo sizing change.
