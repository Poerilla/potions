# NAS100 Body-P75 <=8m MTW fixed-3.0 re-entry sidecar

Research-only pandas sidecar. No Engine replay rerun, no demo/order/config changes, and no charts generated for this pass.

Change from prior sidecars: every filled re-entry uses fixed `qty=3.0`. Fill/exit events, retrace levels, TP/SL and EOD logic are unchanged.

Main break filtered net before sidecar: **$5,112.45**.

## Sweep summary versus main break net

| pct | campaigns | filled | fill rate | fixed qty | sidecar net | sidecar / main net | combined net | combined / main net | targets | stops | eod | avg sidecar |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 70% | 205 | 123 | 60.0% | 3.0 | $652.71 | 12.8% | $5,765.16 | 112.8% | 59 | 49 | 15 | $5.31 |
| 60% | 205 | 132 | 64.4% | 3.0 | $191.28 | 3.7% | $5,303.73 | 103.7% | 62 | 55 | 15 | $1.45 |
| 90% | 205 | 104 | 50.7% | 3.0 | $-1,419.81 | -27.8% | $3,692.64 | 72.2% | 43 | 46 | 15 | $-13.65 |
| 80% | 205 | 110 | 53.7% | 3.0 | $-1,726.56 | -33.8% | $3,385.89 | 66.2% | 43 | 52 | 15 | $-15.70 |

## Verdict

Best fixed-3.0 variant is 70% retrace with $652.71 sidecar net, equal to 12.8% of the main break net. Combined net is $5,765.16, or 112.8% of main-only. Treat as research-only sidecar evidence, not an Engine result.


## Artifacts

- `reentry_summary_fixed3.csv`

- `reentry_trades_fixed3.csv`

- `RUN_META.json`
