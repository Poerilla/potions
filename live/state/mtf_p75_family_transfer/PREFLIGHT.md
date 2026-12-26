# P75 entry-family transfer

Research only. No live, demo, daemon, or funding changes.

The NAS100 4-hour book is the discovery sample. This screen does not retune that book. It tests whether two frozen families travel to other instruments and parent timeframes.

## Families

1. Price geometry. Frozen after the NAS100 4-hour scale-in sweep: 10% delayed entry, 60% stop, original 1R target, one trade, reentry off, quantity 1. The add books lost to both the boundary book and this delay control, so they are not transferred.
2. Timeframe convergence. After the parent breakout, wait for a completed H1 close on the lag side of the H1 EMA 400. The EMA period is frozen at 400 for every instrument and parent. Stop and target stay the original full-range levels. Quantity is 1.

## Baseline

Each instrument and parent also runs minute E0 with the original full-range stop and quantity 1.

## Grid

- Instruments: XAUUSD, XAGUSD, NAS100, SPX500, US30, EURUSD, GBPUSD, USDJPY, AUDJPY.
- Parents: hourly P75, 4-hour P75, daily P75.
- The 4-hour parent uses the same UTC grid on every instrument: buckets start at 01/05/09/13/17/21 UTC.
- No per-instrument stop, delay, or EMA search.

## Timing

- Parent range and breakout are known only when the parent bar completes.
- H1 EMA uses completed hourly bars only.
- The confirming bar sets `live_after_ts`. Fills require a later M1 bar.
- 2024+ refresh is selection-conditioned.

## Decision

- A family transfers on a cell when it beats that cell's E0 on both N/S and opportunity expectancy.
- Report the count of cells where each family transfers. Do not promote from this screen.
- JPY nets stay in quote units. N/S is the cross-instrument comparison.
