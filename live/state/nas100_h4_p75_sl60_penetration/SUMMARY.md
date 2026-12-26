# NAS100 4-hour P75 60% stop penetration profile

Research only. Hub: `live/state/nas100_h4_p75_sl60_penetration`

First and second attempts are separate. The stop is 60% of the range from the broken boundary. Full-range conditional rates are not reused.

First attempts: 94 opportunities, 87 filled. Path from the arm: 46 target, 40 stop at 60%, 8 new range. Filled exits: 34 target, 46 stop, 7 close.
Second attempts: 17 opportunities, 17 filled. Path from the reclaim arm: 7 target, 9 stop, 1 new range. Filled exits: 7 target, 9 stop, 1 close.

| Attempt | Depth | Reached | Conditional N | Target | Stop | Target rate | Post-entry retrace |
|---|---|---:|---:|---:|---:|---:|---:|
| first | 10% | 72 | 66 | 26 | 40 | 39% | 77/87 |
| first | 20% | 64 | 59 | 19 | 40 | 32% | 69/87 |
| first | 30% | 59 | 54 | 14 | 40 | 26% | 63/87 |
| first | 40% | 51 | 48 | 8 | 40 | 17% | 55/87 |
| first | 50% | 43 | 43 | 3 | 40 | 7% | 49/87 |
| first | 60% | 40 | 0 | 0 | 0 | stop | 46/87 |
| second | 10% | 15 | 15 | 6 | 9 | 40% | 15/17 |
| second | 20% | 11 | 11 | 2 | 9 | 18% | 11/17 |
| second | 30% | 10 | 10 | 1 | 9 | 10% | 10/17 |
| second | 40% | 9 | 8 | 0 | 8 | 0% | 9/17 |
| second | 50% | 9 | 8 | 0 | 8 | 0% | 9/17 |
| second | 60% | 9 | 0 | 0 | 0 | stop | 9/17 |

The full-range profile had a 52% target rate after a 10% retrace. On this 60% stop book the same 10% retrace leaves a 39% target rate on first attempts and 40% on second attempts. A 20% retrace leaves 32% and 18%. After a 40% retrace, no second attempt still reached the target.

Most filled attempts still retrace: 77 of 87 first attempts and 15 of 17 second attempts trade back 10% after the entry. A shallow add would fire on most trades, including the ones that later stop.

The path that retraces less is the stronger continuation path. That is a quality split, separate from whether a risk-neutral add improves the average entry.

2024+ refresh is selection-conditioned.
DSR `TRL-NAS100-H4P75-SL60-PENETRATION-20261226`. Ledger `brl_fcdb92011e83`.
