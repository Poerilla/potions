# NAS100 4-hour P75 60% stop risk-neutral scale-in

Research only. No live, demo, daemon, or funding changes.

## Contract

- Parent: NAS100 4-hour P75. Entry: boundary reclaim, E1, next bar.
- Stop: 60% of the range from the broken boundary. Target: original 1R.
- Reentry stays off, so the add is measured on the first attempt only.
- Risk budget: 10 units times the boundary-to-60%-stop distance.
- Boundary only: the whole budget sits on the reclaim entry.
- Boundary + 10% add: half the budget on the reclaim, half on the add.
- Boundary + 20% add: half and half.
- Boundary + 10% + 20% adds: one third of the budget on each leg.
- Each leg is sized to its own stop distance at the confirming close. Unfilled adds leave that budget unused. A stop-out of every filled leg cannot exceed the budget, aside from integer rounding.
- An add is armed only while the reclaim leg is open, on a bar after the entry, and only if that bar retraces the frozen depth and does not print the stop or the target.
- At most one add per bar. The 10% add fills before the 20% add.
- The confirming bar sets `live_after_ts`. The fill must be on a later bar.
- After an add fill, the stop and target are replaced for the combined quantity.
- Primary comparison: each add book versus the boundary-only book, on net, stress, N/S, and opportunity expectancy, at the same risk budget.
- Deeper adds are deferred.
- 2024+ refresh is selection-conditioned.
- No promotion from this screen.
