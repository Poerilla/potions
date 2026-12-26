# NAS100 4-hour P75 60% stop scale-in sweep

Research only. No live, demo, daemon, or funding changes.

## Contract

- Parent: NAS100 4-hour P75. Reentry stays off. One attempt per range.
- Stop: 60% of the range from the broken boundary. Target: original 1R.
- Risk budget per attempt: 10 units times the boundary-to-60%-stop distance.
- Boundary-only baseline enters on the boundary reclaim and uses the whole budget.
- Add books enter on the same reclaim and split that budget equally across the reclaim and each add.
- Frozen add ladder: 10% add, 20% add, and 10% plus 20% adds.
- An add is armed on a bar after the entry, and only if that bar reaches the add depth and does not print the stop or the target.
- The confirming bar sets `live_after_ts`. The fill must be on a later bar.
- After an add fill, the stop and target are replaced for the combined quantity.
- Explicit control: 10% delayed entry. The whole budget is placed only after a later bar reaches 10% penetration. Same 60% stop, same target, same budget. No reclaim and no add.
- The delayed-entry control is skipped if the 60% stop or the original target prints before that entry.

## Comparison

- Primary: each add book versus the boundary-only book, on N/S and opportunity expectancy.
- Control: each add book versus the 10% delayed entry, to separate a scale-in benefit from simply waiting for a better price.
- The banked full-range 10% delay is not the control, because its stop and budget differ.
- 2024+ refresh is selection-conditioned.
- No promotion from this screen.
