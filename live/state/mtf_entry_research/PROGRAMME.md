# Multi-timeframe entry research programme

Research only. No live trading, demo configuration, daemon, or funding changes.

## Objective

Test whether lower-timeframe catalog entries improve frozen Potions parent
strategies. Ranked results must come from Engine+PaperBroker executions.

## Sources

- `data/docs/hp_catalog/indicator_catalog.csv` (123 indicators)
- `data/docs/hp_catalog/indicator_pattern_catalog.pdf`
- Registry: `ENTRY_PATTERN_REGISTRY.csv`

Measurement, smoothing, sizing, and classification indicators do not receive
invented standalone entries. Ambiguous PDF systems are rejected or marked
proxy before replay.

## Execution order

1. Pass 0 registry + causal pattern library + unit tests
2. XAUUSD hourly P75 M1 pilot
3. Daily P75 across eligible instruments
4. Hourly P75 remaining instruments
5. Yearly ORB
6. Plain V2B, then filtered V2B
7. Profitable monthly ORB hourly entries
8. Monthly ORB M1 high-churn
9. Expanded catalog and frozen transfer

## Current status

Pass-1 XAUUSD hourly P75 M1 pilot is complete (50/50). Leader on opportunity
expectancy: `bb_squeeze` E1/R0 784 / $176,043 / N/S 7.43. Dedicated EMA400 lag
remains the strongest verified M1 gold book. Stance: RESEARCH CANDIDATE only.

XAUUSD daily P75 M1 catalog is complete (50/50). Daily Engine KA 52 / $17,869 / N/S 0.36.
Minute E0 50 / $1,955 / N/S 0.03. Best catalog `engulfing` 58 / $38,305 / N/S 0.64.
H1 EMA 100/200/300 lag rows are negative. Stance: RESEARCH CANDIDATE only.

Current job: Daily P75 on index CFDs, with longer EMA/MA periods.
`python -m live.mtf_entry_research --pilot cfd_daily_p75 --email --workers 2 --screen e1r0`.
Hub: `live/state/mtf_entry_research/daily_p75/cfd/`.
Queued after that job: the short lookback rows recomputed on completed H1 windows, compared with the banked M1 books.
Hub: `live/state/mtf_entry_research/daily_p75/cfd_h1_windows/`.
Remaining after CFD daily:
other daily P75 instruments, hourly P75 remaining instruments, yearly ORB,
plain V2B, filtered V2B, monthly ORB H1, monthly ORB M1 high-churn, expanded catalog.

Frozen family transfer is running separately. Geometry book: 10% delayed entry with a 60% stop. Timeframe book: completed H1 EMA 400 lag. Hub: `live/state/mtf_p75_family_transfer/`.

Unavailable locally and not fabricated: GC, MGC, SI, SIL, RTY, M2K, CL, MCL.

2024+ refresh is selection-conditioned.
