# NAS100 4-hour P75 boundary reclaim preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Instrument: NAS100 CFD.
- Parent: 4-hour P75 both cap1 `S_0_1_0`. Same causal `P75Book` as the daily and hourly parents: ATR 14, SuperTrend 3.0, minimum 10 completed legs, expanding 75th percentile of prior leg peaks.
- 4-hour bars use the banked NAS100 grid: starts at 01:00, 05:00, 09:00, 13:00, 17:00, and 21:00 UTC. A 4-hour bar is known only when that bucket completes.
- Strategy under test: `boundary_reclaim` E1/R0. After the completed 4-hour close breaks the active P75 range, wait for an M1 boundary reclaim in the breakout direction, then market-enter on the next bar.
- Long reclaim: M1 low tags the P75 high and the close finishes back above it. Short reclaim: M1 high tags the P75 low and the close finishes back below it.
- R0 keeps the original P75 stop and 1R target. No partials, trail, or break-even.
- Baseline: minute E0 retest-limit on the same 4-hour parent.
- Cap 1 trade per P75 range. A new P75 range flattens an open trade.
- Primary comparison: matched parent-opportunity expectancy versus minute E0, with N/S reported beside it.
- Research candidate only if boundary reclaim beats minute E0 on opportunity expectancy and N/S. No promotion from this single book.

## Data contract

- Execution tape: `fx/nas100_1m.csv`, 2016-11-15 through 2025-10-01 00:12 NY.
- Parent bars rebuilt from that M1 tape. Rebuilt 4-hour OHLC matches `fx/nas100_4h.csv`.
- Incomplete final 4-hour bucket stays out. Last complete 4-hour start on this tape is 2025-09-30 21:00 UTC.
- Tick 0.25. Point value $1 per point. Fee 0. Slippage 1 tick plus the existing spread model.
- NAS100 M1 volume is 0. Volume is not an input to this book.

## Dependency timeline

```text
M1 bar close -> 4h bucket complete at bucket end or next bucket jump
-> P75 / breakout known at 4h completion
-> M1 boundary reclaim known at the confirming M1 close
-> order live_after_ts = confirming bar ts
-> earliest fill on a later M1 bar
```

## Validation

1. Append the DSR row before inspecting results.
2. Run minute E0 and boundary reclaim through Engine + PaperBroker.
3. Require fills strictly after `live_after_ts` and zero causality violations.
4. Report full sample and 2024+ refresh separately. Refresh is selection-conditioned.
5. Chart every completed boundary-reclaim fill.
6. Do not change the CFD daily P75 driver while this book runs.
