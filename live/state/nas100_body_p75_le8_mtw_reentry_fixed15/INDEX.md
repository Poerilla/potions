# NAS100 Body-P75 <=8m MTW fixed-1.5 re-entry sidecar

Research-only pandas sidecar. No Engine replay rerun, no demo/order/config changes, and no charts generated for this pass.

Change from prior sidecar: every filled re-entry uses fixed `qty=1.5` instead of half of the initial campaign size. Fill/exit events, retrace levels, TP/SL and EOD logic are unchanged.

Initial filtered campaign net before sidecar: **$5,112.45**.

## Sweep summary

| pct | campaigns | filled | fill rate | fixed qty | sidecar net | combined net | lift | targets | stops | eod | avg sidecar |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 70% | 205 | 123 | 60.0% | 1.5 | $326.35 | $5,438.81 | $326.35 | 59 | 49 | 15 | $2.65 |
| 60% | 205 | 132 | 64.4% | 1.5 | $95.64 | $5,208.09 | $95.64 | 62 | 55 | 15 | $0.72 |
| 90% | 205 | 104 | 50.7% | 1.5 | $-709.90 | $4,402.55 | $-709.90 | 43 | 46 | 15 | $-6.83 |
| 80% | 205 | 110 | 53.7% | 1.5 | $-863.28 | $4,249.17 | $-863.28 | 43 | 52 | 15 | $-7.85 |

## Verdict

Best fixed-size variant is 70% retrace with $326.35 sidecar lift. Treat as research-only sidecar evidence, not an Engine result.


## Artifacts

- `reentry_summary_fixed15.csv`

- `reentry_trades_fixed15.csv`

- `RUN_META.json`
