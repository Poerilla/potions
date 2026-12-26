# NAS100 4-hour P75 boundary reclaim stop and reentry preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Same parent and entry as the completed 4-hour book: NAS100, `parent=h4_p75`, `boundary_reclaim` E1, both sides.
- Baseline already banked: full-range stop, original 1R target, one trade per range. 86 / $3,908 / −$1,621 / N/S 2.41.
- Stop variants move only the stop. The target stays the original 1R measured move.
- Stop fraction is measured from the broken boundary toward the opposite side of the P75 range.
  - Long stop = range high − fraction × range width.
  - Short stop = range low + fraction × range width.
  - Fractions under test: 0.50 and 0.60. Fraction 1.00 is the banked far-edge stop.
- Second reclaim: after a stop exit only, allow one more boundary reclaim on the same range and same side. A target exit, flatten, or new P75 range does not reopen. Maximum two trades per range. The second reclaim must print on a later bar than the stop fill.
- An opposite completed 4-hour breakout cancels a waiting second reclaim.
- Primary comparison: net and stress N/S versus the banked full-range one-trade book. A variant improves the book only if both net and N/S rise. Refresh after 2024-01-01 is reported separately and is selection-conditioned.
- No promotion from this screen.

## Data and timing

- Same M1 tape and 4-hour completion rule as `live/state/nas100_h4_p75_boundary_reclaim/PREFLIGHT.md`.
- Stop and target are known at the reclaim close. Fill is on a later M1 bar.
- Second reclaim is known only after the stop fill timestamp.

## Variants

1. Stop 50%, one trade per range.
2. Stop 60%, one trade per range.
3. Full-range stop, second reclaim after a stop.
4. Stop 50%, second reclaim after a stop.
5. Stop 60%, second reclaim after a stop.
