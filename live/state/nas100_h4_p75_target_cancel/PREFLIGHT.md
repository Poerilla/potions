# NAS100 4-hour P75 target-cancel and breakout OCO

Research only. No live, demo, daemon, or funding changes.

## Books

1. Baseline: boundary reclaim, 60% stop, one second reclaim after a stop. This is the banked stronger book.
2. Same book, plus a causal cancel: if the original target prints after the first-attempt arm and before the first entry, the pending first entry is cancelled. No second attempt follows, because no stop occurred.
3. Breakout OCO: once the 4-hour range is known, rest a buy stop at the range high and a sell stop at the range low. One fill cancels the other. Stop is 60% of the range from the broken boundary. Target is the original 1R. One trade per range. No reclaim wait and no second attempt.

## Timing

- The range is known at the completing 4-hour bar. OCO orders are live only after that bar.
- A target touch is known at the close of the bar that reaches the original target. The cancel happens on that bar, before any later fill.
- Fills still require a later bar after `live_after_ts`.
- Quantity is 1, matching the banked book.

## Order

1. After the delayed-entry screen, replay the banked 60% stop reclaim book and the breakout OCO book.
2. After that comparison, replay the same 60% stop reclaim book with the first-entry target cancel.

## Comparison

- Primary: net, stress drawdown, and N/S versus the baseline.
- The OCO book is a separate entry mechanism, not a filter on the reclaim book.
- 2024+ refresh is selection-conditioned.
- No promotion from this screen.
