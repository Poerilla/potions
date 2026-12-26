# NAS100 4-hour P75 60% stop fill profile

Research only. Hub: `live/state/nas100_h4_p75_sl60_fill_profile`

## Arm path versus fills

First-attempt arm paths: 46 target, 40 stop, 8 new range.
First-attempt Engine fills: 34 target, 46 stop, 7 close.

The 46 arm-path targets split as:
- 34 filled and exited at the target
- 7 filled only after the target had already printed, then stopped
- 1 filled after the target had already printed, then closed on a new range
- 4 never filled

The 40 arm-path stops split as 39 filled stops and 1 unfilled stop.

Nine first-attempt fills happened after the original target had already printed. Seven of those nine then stopped. The reclaim entry can fire days after the arm, after the move the target was measuring has already happened. Second attempts had no target-before-entry fills.

First fills with no prior target: 78. Exits: 33 target, 39 stop, 6 close.

## Executable adds after the fill

An add is executable only when a later bar retraces the depth without printing the stop or target, and the next bar is still before the exit.

| Attempt | Depth | Reached | Executable adds | Later target | Later stop | Target rate |
|---|---|---:|---:|---:|---:|---:|
| first | 10% | 77 | 77 | 25 | 46 | 35% |
| first | 20% | 69 | 69 | 18 | 46 | 28% |
| first | 30% | 63 | 63 | 13 | 46 | 22% |
| second | 10% | 15 | 15 | 6 | 9 | 40% |
| second | 20% | 11 | 11 | 2 | 9 | 18% |
| second | 30% | 10 | 10 | 1 | 9 | 10% |

A first-attempt 30% add would have been executable on 63 of 87 fills. Of those, 13 later reached the target and 46 later stopped.

2024+ refresh is selection-conditioned.
DSR `TRL-NAS100-H4P75-SL60-FILL-PROFILE-20261226`. Ledger `brl_b51c8bba755a`.
