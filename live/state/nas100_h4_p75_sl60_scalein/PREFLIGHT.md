# NAS100 4-hour P75 60% stop first-attempt 30% add

Research only. No live, demo, daemon, or funding changes.

The earlier 10% and 20% add screen was held after the fill profile. This screen tests one change.

## Contract

- Parent: NAS100 4-hour P75. Entry: boundary reclaim, E1, next bar.
- Stop: 60% of the range from the broken boundary. Target: original 1R.
- Second attempt stays the existing same-side reclaim after a stop. No add on the second attempt.
- First-attempt candidate: boundary entry plus one risk-neutral add at 30% penetration.
- Risk budget per attempt: 10 units times the boundary-to-60%-stop distance.
- Boundary-only baseline uses the whole budget on the reclaim. The add book splits that budget in half between the reclaim and the 30% add.
- An add is armed only on the first attempt, on a bar after the entry, and only if that bar retraces 30% and does not print the stop or the target.
- The confirming bar sets `live_after_ts`. The fill must be on a later bar.
- After the add fill, the stop and target are replaced for the combined quantity.
- Primary comparison: the 30% add book versus the boundary-only book, on net, stress, N/S, and opportunity expectancy.
- Delayed-entry and time controls stay a separate screen. They are not combined with this add.
- 2024+ refresh is selection-conditioned.
- No promotion from this screen.
