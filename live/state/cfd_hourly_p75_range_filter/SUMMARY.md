# CFD hourly P75 range filter

Research only. Frozen Engine campaign tapes.
Asia book keeps January skip, roll50 WR40/PF1, and shorts only when D-1 ADX >= 25.
Primary keep: at least one causal hourly P75 candle in the range window, or the last completed hourly bar before a 15-minute OR.
Lift rule: kept set non-empty, and win rate or payoff strictly beats that book's baseline.
Payoff = mean win / abs(mean loss). Refresh: years after 2021.
DSR `TRL-CFD-HOURLY-P75-RANGE-20261225`. Ledger `brl_aa6905287f0b`.

| Book | Filter | N | Keep | WR | Payoff | Expectancy | Net | Closed N/S | Refresh WR | Refresh payoff | Lift |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| usdjpy_asia_a1 | baseline | 652 | 100.0% | 53.8% | 1.28 | $331 | $215,739 | 11.69 | 54.6% | 1.28 | baseline |
| usdjpy_asia_a1 | hourly_ge1 | 17 | 2.6% | 52.9% | 5.58 | $1,759 | $29,900 | 17.14 | 63.6% | 4.33 | yes |
| usdjpy_asia_a1 | lookback_ge1 | 17 | 2.6% | 52.9% | 5.58 | $1,759 | $29,900 | 17.14 | 63.6% | 4.33 | yes |
| eurusd_monday_or | baseline | 2868 | 100.0% | 30.1% | 2.47 | $36 | $102,368 | 1.90 | 27.4% | 2.40 | baseline |
| eurusd_monday_or | hourly_ge1 | 194 | 6.8% | 33.5% | 1.67 | -$121 | -$23,377 | -0.54 | 37.5% | 1.71 | yes |
| eurusd_monday_or | lookback_ge1 | 194 | 6.8% | 33.5% | 1.67 | -$121 | -$23,377 | -0.54 | 37.5% | 1.71 | yes |
| usdjpy_monday_or | baseline | 1907 | 100.0% | 31.9% | 2.71 | $154 | $293,966 | 14.47 | 30.3% | 2.85 | baseline |
| usdjpy_monday_or | hourly_ge1 | 147 | 7.7% | 39.5% | 2.04 | $227 | $33,335 | 1.71 | 41.7% | 1.77 | yes |
| usdjpy_monday_or | lookback_ge1 | 147 | 7.7% | 39.5% | 2.04 | $227 | $33,335 | 1.71 | 41.7% | 1.77 | yes |
| us30_monday_or | baseline | 1121 | 100.0% | 29.2% | 2.77 | $28 | $31,330 | 1.96 | 28.9% | 2.61 | baseline |
| us30_monday_or | hourly_ge1 | 138 | 12.3% | 29.7% | 2.70 | $34 | $4,713 | 0.87 | 31.2% | 2.83 | yes |
| us30_monday_or | lookback_ge1 | 138 | 12.3% | 29.7% | 2.70 | $34 | $4,713 | 0.87 | 31.2% | 2.83 | yes |
| eurusd_v2b_ungated | baseline | 2383 | 100.0% | 39.9% | 0.90 | -$63 | -$149,578 | -0.97 | 37.4% | 0.90 | baseline |
| eurusd_v2b_ungated | hourly_ge1 | 27 | 1.1% | 48.1% | 0.57 | -$74 | -$1,994 | -1.23 | 50.0% | 1.07 | yes |
| eurusd_v2b_ungated | lookback_ge1 | 83 | 3.5% | 50.6% | 0.81 | -$29 | -$2,385 | -0.50 | 47.8% | 0.99 | yes |
| nas100_v2b_london | baseline | 1618 | 100.0% | 49.1% | 0.89 | -$10 | -$15,399 | -0.82 | 48.8% | 0.92 | baseline |
| nas100_v2b_london | hourly_ge1 | 3 | 0.2% | 33.3% | 14.61 | $238 | $713 | 6.31 | 0.0% | 0.00 | yes |
| nas100_v2b_london | lookback_ge1 | 7 | 0.4% | 42.9% | 2.40 | $59 | $413 | 1.00 | 33.3% | 0.40 | yes |
| us30_london_prior_opposed | baseline | 300 | 100.0% | 61.3% | 1.16 | $81 | $24,370 | 7.90 | 59.1% | 1.13 | baseline |
| us30_london_prior_opposed | hourly_ge1 | 2 | 0.7% | 50.0% | 0.16 | -$175 | -$350 | -0.84 | 0.0% | 0.00 | no |
| us30_london_prior_opposed | lookback_ge1 | 2 | 0.7% | 50.0% | 0.16 | -$175 | -$350 | -0.84 | 0.0% | 0.00 | no |

## Decision

Closed-path N/S on the Asia A1 tape is **11.69**. The Engine MTM N/S for the same A1 book remains **9.50**.

The frozen lift flag is win rate **or** payoff. That flag is easy to trip when the keep set shrinks. A usable gate also needs net and closed N/S to hold up.

- Asia A1 + hourly P75: **17 / 52.9% WR / payoff 5.58 / $29,900**. Win rate is slightly worse than **53.8%**. Payoff rises because a few large winners remain. Net falls from **$215,739**. Not a sit-in.
- USDJPY Monday OR: win rate **31.9% → 39.5%**, payoff **2.71 → 2.04**, net **$293,966 → $33,335**, closed N/S **14.47 → 1.71**. Shift null `p=0.018`, matched-count `p=0.066`. Win-rate lift does not survive as a book improvement.
- EURUSD Monday OR: win rate **30.1% → 33.5%**, net **$102,368 → −$23,377**.
- US30 Monday OR: win rate **29.2% → 29.7%**, net **$31,330 → $4,713**.
- EURUSD NY v2b: win rate rises, net stays negative.
- NAS100 London: keep set **3** or **7**. Too small.
- US30 London prior-opposed: no lift, keep set **2**.

## Stance

- January exclusion: retain.
- Roll50 WR/PF: retain.
- Shorts restricted to D-1 ADX >= 25: retain as the three-filter Asia baseline.
- Hourly P75 keep-filter: **reject as a gate**. Some books show a higher win rate or payoff on a thin keep set, and every usable book loses most of its net.
- Stance: **REJECT hourly P75 overlay; retain January + roll50 + short ADX>=25**.
