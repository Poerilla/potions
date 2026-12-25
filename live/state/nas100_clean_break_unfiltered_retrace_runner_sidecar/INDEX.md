# NAS100 clean-break unfiltered retrace-runner sidecar

Research-only pandas sidecar on the frozen NAS100 clean-break Engine+PaperBroker 1m-fill campaign tape. No Engine rerun, no live/demo daemon/config/order changes.

## Thinking and process

The filtered Body-P75 <=8m MTW study showed that a pullback/retrace entry could add value when the main clean-break campaign was used as a signal rather than the only execution. This check removes those filters and asks whether the same mechanical sidecar has broad expectancy value across the entire incumbent clean-break tape.

Process:
- Source parent campaigns from `unit_trades.csv`, summed by `trade_id`.
- Derive each session OR high/low from `fx/nas100_1m.csv` 09:30-09:44 NY bars.
- Start looking for the 70% retrace only after the frozen Engine campaign has its first main entry.
- Sidecar leg A: fixed 3 contracts at the 70% retrace, TP +1 OR range, SL -1 OR range.
- Sidecar leg B: another fixed 3 contracts at the same retrace, TP +3 OR ranges, initial SL -1 OR range, SL to breakeven after +1R.
- Conservative same-bar ambiguity: if stop and target are both touched in the same bar, the stop wins.
- Compare campaign-level expectancy main-only versus main-plus-sidecar; no filtered subset is applied.

## Result

| book | campaigns | net | expectancy | win rate | PF | closed DD | net/DD | expectancy lift vs main |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| main_only | 1166 | $9449.35 | $8.10 | 12.9% | 1.40 | $-1428.35 | 6.62 | $0.00 |
| sidecar_only | 1166 | $18050.88 | $15.48 | 33.6% | 1.17 | $-11880.36 | 1.52 | $7.38 |
| main_plus_sidecar | 1166 | $27500.23 | $23.59 | 44.7% | 1.23 | $-8407.06 | 3.27 | $15.48 |

Sidecar participation:
- Filled: **716 / 1166** (61.4%).
- 1R leg exits: `{'target': 307, 'stop': 282, 'eod_close': 127}`.
- Runner exits: `{'stop': 282, 'eod_close': 276, 'breakeven_stop': 118, 'target_3r': 40}`.

## Verdict
The unfiltered sidecar **improves dollar expectancy versus main-only** in this pandas sidecar attribution, but it is not an Engine executable result and it materially increases exposure. Treat as a broad research lead, not a deployment change. The next proper step would be an Engine/PaperBroker implementation only if this mechanism remains interesting after risk/margin and sequence controls.

## Artifacts
- `sidecar_trades.csv`
- `performance_summary.csv`
- `annual_breakdown.csv`
- `equity_curves.csv`
