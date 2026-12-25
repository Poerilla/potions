# CFD hourly P75 range-filter preflight

Research only. Frozen before results. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Three-filter Asia book: causal Engine A1 `S_3_1_3` with January skip, shadow roll50 WR40/PF1, and shorts only when D-1 ADX >= 25.
- CFD non-P75 range books, frozen tapes already Engine+PaperBroker:
  - EURUSD Monday OR `M1_S2_R2`
  - USDJPY Monday OR `M2_S3_R1` skip Aug/Sep
  - US30 Monday OR `M3_S3_R2`
  - EURUSD NY v2b ungated `S_1_1_1`
  - NAS100 London v2b ungated `S_1_1_3`
  - US30 London prior-opposed `S_1_1_3`
- Overlay: keep a frozen campaign only when the preregistered hourly P75 rule is true. No resize and no new entries.
- Primary metric: campaign win rate and payoff (mean win / abs(mean loss)). Net, closed N/S, and refresh after 2021 are reported separately.
- Lift rule, frozen before peek: kept set non-empty, and win rate or payoff strictly beats that book's baseline.

## Range windows and hourly P75 membership

P75 candle = `live.mtf_entry.p75.P75Book` `new_range` on a completed hourly bar. ATR(14), SuperTrend 3.0, `min_legs=10`.

| Book | Range window (America/New_York) | Primary keep rule |
|---|---|---|
| Asia A1 | `[D-1 19:00, D 03:00)` | at least 1 hourly P75 completed inside the Asia window |
| Monday OR | Monday NY calendar day | at least 1 hourly P75 completed on that Monday |
| EURUSD NY v2b | `09:30–09:45` | last hourly bar completed at or before 09:45 is P75 |
| NAS100 / US30 London | `03:00–03:15` | last hourly bar completed at or before 03:15 is P75 |

A 15-minute opening range cannot contain a completed hourly bar. The last completed hourly bar is known before the range ends and before the first entry.

Analog, reported separately: at least 1 hourly P75 completed in the 8 hours ending at range completion.

## Data contract

- Asia A1 campaigns: `live/state/regime_atlas_engine_validation/states/regime_atlas_asia_a1/campaigns.csv` (already USD).
- Other books: `unit_trades.csv` grouped by `trade_id` when present; otherwise fills via the condition-profile campaign builder.
- Hourly bars: native `fx/<symbol>_1h.csv` when it has at least 5,000 rows; otherwise resample `fx/<symbol>_1m.csv`. EURUSD native 1h is incomplete and is resampled.
- Left-labeled hourly bars complete at label+1h.

## Dependency timeline

```text
hourly bar complete -> P75Book update -> available at bar close
range window ends -> P75 flag known -> earliest entry after range end
```

Monday OR entries start Tuesday, after the Monday range is complete.

## Validation

Baseline first on each book. Then the primary keep rule, then the 8-hour analog.
Circular session-shift null and year-month matched-count null, 999 draws, seed 20261225.
No promotion from this overlay alone.
