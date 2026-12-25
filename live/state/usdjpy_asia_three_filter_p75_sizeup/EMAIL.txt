# USDJPY Asia three-filter book and hourly P75 size-up

Research only. No live, demo, daemon, or funding changes.

## Broker-like three-filter baseline

Yes. The causal Engine+PaperBroker A1 replay already is January skip + roll50 + shorts only when D-1 ADX >= 25.
January and roll50 are the certified `S_3_1_3_flt` session list: 943 sessions, no January.
A1: **652 campaigns / $215,739 / stress -$22,706 / N/S 9.50**. Ledger `brl_626e5b6fc5f7`. 0 causality violations.
The archived combined January+roll50 tape is 861 / $178,142 / N/S 7.23. That is the book behind the earlier arithmetic table.

## Mark-to-market size-up ladder

Qualifying rule for the earlier table: exactly one hourly P75 candle.
1x scale must recover the source tape. Combined 1x net should be about $178,142. A1 1x net should be about $215,739.

| Book | Rule | Size | Qualifying N | Net | Delta | Stress DD | N/S | Peak units |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| combined_archived | eq1 | 1.00x | 20 | $178,142 | $0 | -$24,627 | 7.23 | 7 |
| combined_archived | eq1 | 1.25x | 20 | $185,516 | $7,374 | -$24,627 | 7.53 | 9 |
| combined_archived | eq1 | 1.50x | 20 | $192,890 | $14,748 | -$24,627 | 7.83 | 10 |
| combined_archived | eq1 | 2.00x | 20 | $207,638 | $29,497 | -$24,627 | 8.43 | 14 |
| combined_archived | eq1 | 3.00x | 20 | $237,135 | $58,993 | -$26,517 | 8.94 | 21 |
| combined_archived | ge1 | 1.00x | 22 | $178,142 | $0 | -$24,627 | 7.23 | 7 |
| combined_archived | ge1 | 1.25x | 22 | $184,822 | $6,680 | -$24,627 | 7.50 | 9 |
| combined_archived | ge1 | 1.50x | 22 | $191,502 | $13,361 | -$24,627 | 7.78 | 10 |
| combined_archived | ge1 | 2.00x | 22 | $204,863 | $26,721 | -$24,627 | 8.32 | 14 |
| combined_archived | ge1 | 3.00x | 22 | $231,584 | $53,442 | -$26,517 | 8.73 | 21 |
| a1_three_filter | eq1 | 1.00x | 16 | $215,739 | $0 | -$22,706 | 9.50 | 7 |
| a1_three_filter | eq1 | 1.25x | 16 | $223,541 | $7,803 | -$22,706 | 9.84 | 9 |
| a1_three_filter | eq1 | 1.50x | 16 | $231,344 | $15,606 | -$22,706 | 10.19 | 10 |
| a1_three_filter | eq1 | 2.00x | 16 | $246,950 | $31,211 | -$22,706 | 10.88 | 14 |
| a1_three_filter | eq1 | 3.00x | 16 | $278,161 | $62,422 | -$22,706 | 12.25 | 21 |
| a1_three_filter | ge1 | 1.00x | 17 | $215,739 | $0 | -$22,706 | 9.50 | 7 |
| a1_three_filter | ge1 | 1.25x | 17 | $223,214 | $7,475 | -$22,706 | 9.83 | 9 |
| a1_three_filter | ge1 | 1.50x | 17 | $230,689 | $14,950 | -$22,706 | 10.16 | 10 |
| a1_three_filter | ge1 | 2.00x | 17 | $245,638 | $29,900 | -$22,706 | 10.82 | 14 |
| a1_three_filter | ge1 | 3.00x | 17 | $275,538 | $59,799 | -$22,706 | 12.13 | 21 |

## Engine size-up on the three-filter book

| Replay | N | Net | Stress DD | N/S | Max units | Peak notional | Refresh net | Causality |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| A1 1x known answer | 652 | $215,739 | -$22,706 | 9.50 | 7 | $1,131,725 | $67,354 | 0 |
| a1_p75_eq1_2x | 652 | $246,950 | -$22,706 | 10.88 | 14 | $2,174,004 | $80,762 | 0 |
| a1_p75_eq1_3x | 652 | $278,161 | -$22,706 | 12.25 | 21 | $3,261,006 | $94,170 | 0 |

Peak notional uses USDJPY point value 1,000 per 1.0 price unit. Practice margin rate is account-specific.
1x MTM scale check: A1 $215,739 / stress -$22,706.

Engine 2x and 3x match the A1 mark-to-market scale: same 652 campaigns, 16 sessions sized 14/6/2 and 21/9/3, stress DD unchanged at -$22,706, close DD unchanged at -$22,535. Refresh net rises from $67,354 to $80,762 at 2x and $94,170 at 3x. Peak open units rise from 7 to 14 and 21. Peak notional rises from $1,131,725 to $2,174,004 and $3,261,006.

The earlier arithmetic table is the archived combined January+roll50 book. Its 3x net of $237,135 matches that scale, and combined stress DD worsens from -$24,627 to -$26,517 at 3x. That archived path is not the causal three-filter Engine book.

## Stance

- Three-filter broker-like baseline: retain. It already exists as A1.
- Hourly P75 3x size-up: net and stress N/S rise on the three-filter Engine book, and stress DD does not worsen. Research only. 16 qualifying campaigns. No demo or funding change.
- DSR `TRL-USDJPY-ASIA-P75-SIZEUP-20261225`. Ledger `brl_27cb047f1866`.
