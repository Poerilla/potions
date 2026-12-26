# NAS100 4-hour P75 delayed-entry screen

Research only. No live, demo, daemon, or funding changes.

## Contract

- Parent: NAS100 4-hour P75, both sides, one campaign per range.
- Reentry stays off.
- Stop and target stay the original full-range R0 levels.
- Risk budget: 10 units times the range width. Quantity is resized to that budget and capped at 20.
- Immediate baseline: E0 limit at the broken boundary, quantity 10.
- Delayed entry: after a later bar retraces 10% or 20% of the range, market entry on the next bar.
- Time control: wait 832 minutes for the 10% book, or 1052 minutes for the 20% book, then enter at the then price if the stop and target are still untouched.
- A wait ends with no entry if the original stop or target prints first.
- The confirming bar sets `live_after_ts`. The fill must be on a later bar.
- Primary comparison: delayed entry versus its time control, on opportunity expectancy and N/S. A better delayed book that does not beat its time control is a wait effect, not a better entry.
- Scale-in is not in this screen.
- 2024+ refresh is selection-conditioned.
- No promotion from this screen.
