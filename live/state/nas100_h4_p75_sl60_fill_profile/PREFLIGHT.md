# NAS100 4-hour P75 60% stop fill profile

Research only. No live, demo, daemon, or funding changes.

## Discrepancy

First-attempt arm paths are 46 targets and 40 stops. Engine fills are 34 targets and 46 stops. This profile reconstructs the filled trades from the actual entry price, entry timestamp, and later bars.

## Frozen measurement

- Source fills: the banked 60% stop plus second-reclaim Engine book.
- First attempts and second attempts stay separate.
- The walk starts on the bar after the actual entry fill. The entry bar itself is not a scale-in signal.
- Penetration is measured from the broken boundary, using the frozen range on the arm.
- The 60% stop and the original target are the trade's own exit levels.
- A scale-in opportunity is executable only when a later bar retraces the frozen depth, that bar does not print the stop or the target, and the next bar can still receive the add before the trade has already exited.
- Depths: 10%, 20%, and 30%.
- A fill is late if the original target printed after the arm and before the entry.
- 2024+ refresh is selection-conditioned.

## After this profile

The preferred candidate is a first-attempt boundary entry with a risk-neutral add at 30% penetration. The second attempt stays unchanged. The 10% and 20% add screen stays queued off until this fill profile is read. Combined first-and-second modifications stay deferred.
