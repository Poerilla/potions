# NAS100 4-hour P75 60% stop penetration profile

Research only. No live, demo, daemon, or funding changes.

## Why this is separate

The full-range profile treats the opposite side of the range as the stop. The stronger book stops at 60% of the range from the broken boundary, and it can take one second same-side reclaim after that stop. Those are different outcomes. Full-range conditional rates are not reused here.

## Frozen measurement

- Source arms: `live/state/nas100_h4_p75_boundary_reclaim_stops/opps/nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2.csv`.
- First attempt: the parent breakout arm. Second attempt: the later `second_reclaim` arm.
- The two attempts are summarized separately. They are not pooled.
- Range width comes from the original full-range stop and target on the arm.
- The 60% stop sits 60% of that width back from the broken boundary. The target stays the original 1R target.
- The walk starts on the M1 bar after the arm and ends at the 60% stop, the target, or the next new range.
- Depths: 10%, 20%, 30%, 40%, 50%, and 60%. A 60% touch is the stop, so deeper full-range depths are not scored.
- Conditional success: after the first touch of that depth, a later bar hits the target before the 60% stop.
- Same-bar depth and target touches stay out of the conditional rate.
- Post-entry retrace is measured only on filled attempts, from the bar after the entry, because a scale-in add can happen only while that attempt is open.
- 2024+ refresh is selection-conditioned.

## Not in this profile

No orders. Scale-in stays a later Engine screen. Reentry interaction with scale-in stays deferred.
