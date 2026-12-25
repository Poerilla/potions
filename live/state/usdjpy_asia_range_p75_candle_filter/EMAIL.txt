# USDJPY Asia-range P75-candle filter

Research only. Frozen `S_3_1_3` Engine campaign tapes.
P75 candle = causal `P75Book` new range on a completed hourly or 1m bar.
Primary filter: Asia window `[D-1 19:00, D 03:00)` contains 1 or 2 hourly P75 candles.
Lift rule: filtered closed net and closed N/S both strictly beat that book's baseline, and the kept set is non-empty.
Refresh: years after 2021. Closed-path metrics, JPY/110. Not a new broker replay.
DSR `TRL-USDJPY-ASIA-P75-CANDLE-20261225`. Ledger `brl_ad9aa4bc7b5c`.

Closed-path N/S here uses campaign-equity drawdown. The live combined book's broker MTM N/S remains **7.23**.

## Count coverage

Hourly P75 candles inside Asia are rare: mean **0.03** per campaign, and `hourly_ge1` equals `hourly_1or2` because no session had 3 or more. 1m P75 candles are common: mean **~6** per Asia window, so `m1_ge1` keeps almost every campaign and `m1_1or2` keeps about 9%.

| Book | N | Hourly P75 mean | Hourly 1or2 | Hourly >=1 | 1m P75 mean | 1m 1or2 | 1m >=1 |
|---|---:|---:|---:|---:|---:|---:|---:|
| unfiltered | 1673 | 0.03 | 40 | 40 | 5.96 | 155 | 1662 |
| january_only | 1508 | 0.02 | 34 | 34 | 5.96 | 138 | 1498 |
| combined | 861 | 0.03 | 22 | 22 | 5.87 | 75 | 853 |

## January

January campaigns on the unfiltered tape: **165 / −$28,886 / closed N/S −0.67**.

| Filter | N | Net | Closed N/S | Refresh net |
|---|---:|---:|---:|---:|
| January baseline | 165 | −$28,886 | −0.67 | −$18,799 |
| hourly 1 or 2 | 6 | −$4,884 | −0.85 | $0 |
| 1m 1 or 2 | 17 | −$10,051 | −0.88 | −$1,694 |
| 1m >=1 | 164 | −$29,507 | −0.67 | −$19,420 |

The P75 keep-filters shrink January losses by sitting out most January sessions. They do not turn January positive, and January closed N/S stays negative. January skip remains the better January rule.

January-only book plus the primary hourly filter: **34 / $34,800 / closed N/S 7.36** versus January-only **1,508 / $182,627 / 3.40**. Closed N/S rises because exposure collapses. Net falls by **$147,827**. That fails the lift rule.

## Whole book

| Book | Baseline N / net / closed N/S | Primary hourly 1or2 | 1m >=1 |
|---|---|---|---|
| Unfiltered | 1,673 / $153,741 / 2.25 | 40 / $29,917 / 3.22 | 1,662 / $153,696 / 2.23 |
| January-only | 1,508 / $182,627 / 3.40 | 34 / $34,800 / 7.36 | 1,498 / $183,203 / 3.43 |
| Combined live | 861 / $178,142 / 8.63 | 22 / $26,721 / 8.93 | 853 / $178,971 / 7.46 |

Primary hourly 1-or-2 raises closed N/S on the three books and cuts most of the net. It fails the frozen lift rule on every book.

The only full-sample lift flag is January-only `m1_ge1`: net **+$576**, closed N/S **3.40 → 3.43**. Refresh net and refresh N/S both weaken (**$169,066 → $165,427**, **6.56 → 6.42**). That is not a useful gate.

1m `1 or 2` is worse than baseline on every book.

## Scorecard

| Book | Filter | N | Keep | WR | Net | Closed DD | Closed N/S | Refresh N | Refresh net | Refresh N/S | Lift |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| unfiltered | baseline | 1673 | 100.0% | 49.2% | $153,741 | -$68,391 | 2.25 | 793 | $150,267 | 5.35 | baseline |
| unfiltered | hourly_1or2 | 40 | 2.4% | 45.0% | $29,917 | -$9,296 | 3.22 | 16 | $27,144 | 9.07 | no |
| unfiltered | hourly_ge1 | 40 | 2.4% | 45.0% | $29,917 | -$9,296 | 3.22 | 16 | $27,144 | 9.07 | no |
| unfiltered | hourly_eq1 | 38 | 2.3% | 47.4% | $32,692 | -$9,296 | 3.52 | 14 | $29,919 | 17.28 | no |
| unfiltered | hourly_eq2 | 2 | 0.1% | 0.0% | -$2,775 | -$1,318 | -2.11 | 2 | -$2,775 | -2.11 | no |
| unfiltered | m1_1or2 | 155 | 9.3% | 49.0% | -$10,244 | -$22,117 | -0.46 | 77 | -$163 | -0.01 | no |
| unfiltered | m1_ge1 | 1662 | 99.3% | 49.2% | $153,696 | -$68,953 | 2.23 | 787 | $146,007 | 5.20 | no |
| january_campaigns | baseline | 165 | 100.0% | 44.8% | -$28,886 | -$43,277 | -0.67 | 72 | -$18,799 | -0.77 | baseline |
| january_campaigns | hourly_1or2 | 6 | 3.6% | 33.3% | -$4,884 | -$5,749 | -0.85 | 0 | $0 | 0.00 | no |
| january_campaigns | hourly_ge1 | 6 | 3.6% | 33.3% | -$4,884 | -$5,749 | -0.85 | 0 | $0 | 0.00 | no |
| january_campaigns | hourly_eq1 | 6 | 3.6% | 33.3% | -$4,884 | -$5,749 | -0.85 | 0 | $0 | 0.00 | no |
| january_campaigns | hourly_eq2 | 0 | 0.0% | 0.0% | $0 | $0 | 0.00 | 0 | $0 | 0.00 | no |
| january_campaigns | m1_1or2 | 17 | 10.3% | 41.2% | -$10,051 | -$11,371 | -0.88 | 4 | -$1,694 | -0.46 | no |
| january_campaigns | m1_ge1 | 164 | 99.4% | 44.5% | -$29,507 | -$43,898 | -0.67 | 71 | -$19,420 | -0.80 | no |
| january_only | baseline | 1508 | 100.0% | 49.7% | $182,627 | -$53,686 | 3.40 | 721 | $169,066 | 6.56 | baseline |
| january_only | hourly_1or2 | 34 | 2.3% | 47.1% | $34,800 | -$4,731 | 7.36 | 16 | $27,144 | 9.07 | no |
| january_only | hourly_ge1 | 34 | 2.3% | 47.1% | $34,800 | -$4,731 | 7.36 | 16 | $27,144 | 9.07 | no |
| january_only | hourly_eq1 | 32 | 2.1% | 50.0% | $37,576 | -$4,731 | 7.94 | 14 | $29,919 | 17.28 | no |
| january_only | hourly_eq2 | 2 | 0.1% | 0.0% | -$2,775 | -$1,318 | -2.11 | 2 | -$2,775 | -2.11 | no |
| january_only | m1_1or2 | 138 | 9.2% | 50.0% | -$192 | -$22,117 | -0.01 | 73 | $1,530 | 0.07 | no |
| january_only | m1_ge1 | 1498 | 99.3% | 49.7% | $183,203 | -$53,374 | 3.43 | 716 | $165,427 | 6.42 | yes |
| combined | baseline | 861 | 100.0% | 50.4% | $178,142 | -$20,648 | 8.63 | 519 | $121,124 | 5.87 | baseline |
| combined | hourly_1or2 | 22 | 2.6% | 45.5% | $26,721 | -$2,993 | 8.93 | 14 | $24,994 | 8.35 | no |
| combined | hourly_ge1 | 22 | 2.6% | 45.5% | $26,721 | -$2,993 | 8.93 | 14 | $24,994 | 8.35 | no |
| combined | hourly_eq1 | 20 | 2.3% | 50.0% | $29,497 | -$1,738 | 16.97 | 12 | $27,769 | 16.04 | no |
| combined | hourly_eq2 | 2 | 0.2% | 0.0% | -$2,775 | -$1,318 | -2.11 | 2 | -$2,775 | -2.11 | no |
| combined | m1_1or2 | 75 | 8.7% | 44.0% | $9,799 | -$13,257 | 0.74 | 48 | $14,795 | 1.12 | no |
| combined | m1_ge1 | 853 | 99.1% | 50.5% | $178,971 | -$23,997 | 7.46 | 514 | $117,485 | 4.90 | no |

## Primary nulls

| Book | Observed ΔN/S | Shift p | Matched p |
|---|---:|---:|---:|
| unfiltered:hourly_1or2 | 0.97 | 0.097 | 0.045 |
| january_campaigns:hourly_1or2 | -0.18 | 0.773 | 0.698 |
| january_only:hourly_1or2 | 3.95 | 0.027 | 0.013 |
| combined:hourly_1or2 | 0.30 | 0.018 | 0.011 |

January-only and combined N/S lifts versus shifted or matched masks do not rescue the rule: the frozen lift test also requires net to rise, and net falls.

## Stance

**Reject the sit-in.** No frozen book beats its baseline on both closed net and closed N/S under the primary hourly 1-or-2 P75 rule. January stays negative under the keep-filters. Keep the current January skip and roll50 book. Research only. No demo, daemon, or funding change.

Hub: `/home/tester/hsm/potions/live/state/usdjpy_asia_range_p75_candle_filter`
