# NAS100 4-hour P75 conditional penetration profile

Research only. Hub: `live/state/nas100_h4_p75_penetration_profile`

Parent opportunities: 92. Walk starts on the bar after the breakout arm.
Depth is the retracement back into the range, as a fraction of range width.
Conditional target rate is target-before-stop after the first touch, excluding same-bar touches.

Unconditional path: 51 target, 30 stop, 10 new range, 1 open. Target rate 55%.
Winner median max penetration 19%. Stop median max penetration 101%.
18 of 51 targets never retraced 10%.

| Depth | Reached | Reach rate | Conditional N | Target | Stop | Target rate | Median minutes |
|---|---:|---:|---:|---:|---:|---:|---:|
| 10% | 71 | 77% | 71 | 33 | 30 | 52% | 832 |
| 20% | 62 | 67% | 62 | 25 | 30 | 45% | 1052 |
| 30% | 57 | 62% | 57 | 20 | 30 | 40% | 1151 |
| 40% | 51 | 55% | 51 | 15 | 30 | 33% | 1326 |
| 50% | 43 | 47% | 43 | 10 | 30 | 25% | 2013 |
| 60% | 40 | 43% | 40 | 7 | 30 | 19% | 4811 |
| 70% | 38 | 41% | 38 | 6 | 30 | 17% | 5639 |
| 80% | 32 | 35% | 32 | 1 | 30 | 3% | 5941 |

The 30 stops reach every depth through 80%. Deeper touches drop winners that never came back that far, so the conditional rate falls. A 10% retrace still has a 52% target rate, close to the 55% unconditional rate. From 20% the conditional rate is already below that baseline.

2024+ refresh, selection-conditioned: 26 opportunities, 17 targets. After a 10% touch, 11 target and 4 stop. After a 20% touch, 9 target and 4 stop.

## Frozen ladder

Reentry stays off. Risk budget is 10 units times the range width. Quantity is resized so the stop distance uses that same budget, capped at 20.

1. Immediate E0, quantity 10, original stop and target.
2. Delayed entry after a 10% retrace.
3. Time control: wait 832 minutes, then enter at the then price.
4. Delayed entry after a 20% retrace, the first depth where the conditional rate falls below the unconditional rate.
5. Time control: wait 1052 minutes, then enter at the then price.

Scale-in waits until the delayed-entry books are compared with their time controls. The question is whether a better entry helps, or only the wait.

DSR `TRL-NAS100-H4P75-PENETRATION-20261226`. Ledger `brl_0baef4ca8fd6`.
