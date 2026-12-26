# NAS100 4-hour P75 conditional penetration profile

Research only. No live, demo, daemon, or funding changes.

## Question

After a NAS100 4-hour P75 breakout, how far can price retrace into the range before the original thesis fails? The profile is diagnostic. It does not place orders.

## Frozen measurement

- Parent opportunities are the banked minute E0 arms in `live/state/nas100_h4_p75_boundary_reclaim/`.
- Range width is half the distance from the original stop to the original target. The broken boundary is the midpoint.
- The walk starts on the M1 bar after the arm. The arm bar is already known and is not a fill bar.
- Depths: 10%, 20%, 30%, 40%, 50%, 60%, 70%, and 80% of range width, measured from the broken boundary back into the range.
- A depth is reached when a later bar trades to that level before the original target.
- The walk ends at the original stop, the original target, or the next new range.
- If one bar reaches both a depth and the target, that depth is marked same-bar and left out of the conditional rate.
- Conditional success: after the first touch of that depth, a later bar hits the original target before the original stop.
- Refresh from 2024-01-01 is selection-conditioned.

## Later ladder, not run in this profile

Reentry stays off. Delayed-entry controls wait the same time and enter at the then price, so a better fill can be separated from waiting. Scale-in is tested only after that control. Total risk budget stays the baseline one-unit stop distance. No promotion from the profile.
