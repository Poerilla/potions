# MTF daily P75 CFD preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Parent family: daily P75 both cap1 `S_0_1_0` on the index CFDs NAS100, SPX500, and US30.
- Parent range, breakout direction, cap, and original 1.0R target geometry stay frozen.
- LTF entries replace only the entry mechanism. No new partial exits, trailing stops, or break-even rules.
- Non-MA catalog rows keep canonical Pass-1 parameters. Screen is E1/R0.
- EMA/MA-based entries use longer periods than the M1 Pass-1 defaults:
  - `ema_pullback_long`: M1 EMA 100 / EMA 400, replacing EMA 20 / EMA 50
  - `kama_flip_long`: M1 KAMA 50, replacing KAMA 10
  - H1 EMA lag: 400, 500, 800 completed-hour periods
  - M1 EMA lag: 400, 800
  - M1 SMA lag: 200, 400
- Short EMA 20/50, KAMA 10, and H1 EMA 100/200/300 are not ranked on this CFD daily pass.
- MACD, Bollinger, and CCI stay on their canonical oscillator/band periods.
- Primary comparison: matched parent-opportunity expectancy versus minute E0, with N/S reported beside it.
- 2024+ refresh is selection-conditioned.

## Data contract

- NAS100 M1: `fx/nas100_1m.csv`, tape end 2025-10-01 00:12 NY, last complete daily KA date 2025-09-30
- SPX500 M1: `fx/spx500_1m.csv`, tape end 2026-08-28 09:30 NY, last complete daily KA date 2026-08-27
- US30 M1: `fx/us30_1m.csv`, tape end 2025-07-15 13:34 NY, last complete daily KA date 2025-07-14
- Daily known-answer uses each instrument's daily CSV clipped to that instrument's last M1 New York date that contains a 23:59 bar. Incomplete final sessions stay out of the daily KA.
- Alternative entries execute on the same M1 tape.
- Tick 0.25 / 0.25 / 1.0. Point value $1 per point. Fee 0. Slippage 1 tick plus the existing spread model.
- Volume tools require non-zero session volume.

## Dependency timeline

```text
M1 bar close -> D1 complete at 23:59 NY or on NY calendar-date jump
-> P75 / breakout known at D1 completion
-> LTF pattern or longer MA/EMA lag known at its completed bar
-> order live_after_ts = confirming bar ts
-> earliest fill on a later M1 bar
```

H1 EMA lag uses only completed hourly closes. M1 EMA/SMA lag uses the confirming M1 close.

## Validation

1. Reproduce each CFD daily Engine KA on the clipped daily tape before ranking catalog rows.
2. Minute E0 is the execution baseline for LTF comparisons.
3. Causality: fills strictly after live_after_ts.
4. Record every attempted configuration, including failures.
5. Do not claim untouched validation from 2024+.
6. A row is a research candidate only if it beats that instrument's minute E0 on opportunity expectancy and N/S. Promotion still waits on remaining families, nulls, and frozen transfer.
