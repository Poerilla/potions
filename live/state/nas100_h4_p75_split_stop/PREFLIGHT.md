# NAS100 4-hour P75 split-stop reclaim

Research only. No live, demo, daemon, or funding changes.

## Contract

- Parent: NAS100 4-hour P75. Entry: boundary reclaim, E1, next bar.
- Each entry is 2 contracts.
- Split book: one contract stops at 28% of the range from the broken boundary. The other contract stops at 60%. Both contracts target the original 1R.
- 28% is the frozen median winner penetration from the full-range reclaim book. It is not searched here.
- Baseline: the same 2-contract reclaim with both contracts stopped at 60%.
- If the 28% contract stops and the 60% contract is still open, the open contract stays. No new entry while any contract from that attempt is open.
- One re-entry is allowed after an attempt that had at least one stop and then went flat. The re-entry uses the same 2-contract split.
- A target exit on the last open contract does not by itself block re-entry if the other contract already stopped.
- No re-entry after an attempt where both contracts reached the target.
- Brackets are live only after the entry fill. Fills require a later bar.
- Quantity is fixed at 2. No risk-budget resize.

## Comparison

- Primary: split-stop book versus the 2-contract 60% stop book, on net, stress drawdown, and N/S.
- 2024+ refresh is selection-conditioned.
- No promotion from this screen.
