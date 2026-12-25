# USDJPY Asia three-filter P75 size-up preflight

Research only. Frozen before results. No live, demo, daemon, or funding changes.

## Broker-like baseline

The three-filter Asia book already has an Engine+PaperBroker replay:

- Hub state: `live/state/regime_atlas_engine_validation/states/regime_atlas_asia_a1/`
- Book: causal `S_3_1_3` 7/3/1
- January skip and roll50 WR40/PF1: the certified filtered session list `regime_dates` from `S_3_1_3_flt` (943 sessions, no January)
- Shorts: enabled only when D-1 ADX >= 25, available before the 03:00 NY decision
- Known answer: 652 campaigns, fee-adjusted net $215,739, stress -$22,706, N/S 9.50, 0 causality violations
- Ledger `brl_626e5b6fc5f7`

The archived combined January+roll50 tape remains 861 / $178,142 / stress -$24,627 / N/S 7.23. That archived path is the source of the earlier arithmetic size-up table. It is not the causal three-filter Engine book.

## Size-up contract

- Qualifying day: a taken campaign whose completed Asia window contains exactly one causal hourly P75 candle. This matches the earlier 20-campaign combined-book count.
- Sensitivity: at least one hourly P75 candle.
- P75 is known at 03:00 NY, before the first London entry.
- Primary size: 3× on qualifying days. Ladder reported separately: 1.25×, 1.5×, 2×, 3×.
- 2× and 3× are integer books: 14/6/2 and 21/9/3. 1.25× and 1.5× are not integer 7/3/1 books, so they stay mark-to-market scales of the existing Engine tape.
- Primary Engine check: replay the three-filter A1 book with 3× size on exactly-one hourly P75 sessions, `max_contracts=21`.
- Also Engine-replay 2× because that size is an integer book.

## Metrics

- Net, stress DD, and N/S from the Engine equity path.
- Mark-to-market scale of the existing tape recalculates combined stress DD. It is labeled as a scale of Engine fills, not a new replay.
- Margin proxy: peak open units and peak notional at USDJPY point value 1,000 per 1.0 price unit. Practice margin rate is account-specific and is not changed here.
- Refresh: years from 2024, reported separately.
- A size-up is useful only if net rises and stress N/S does not fall versus the 1× three-filter baseline.

## Dependency timeline

```text
Asia window completes 03:00 -> hourly P75 count known -> size chosen -> London entry after 03:00
D-1 ADX available before 03:00 -> short eligibility
```
