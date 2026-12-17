---
name: potions-strategy-build-preflight
description: >-
  Runs the mandatory pre-build validation contract for any new or ported
  potions trading strategy. Use before writing a StrategyPlugin, replay,
  filter, overlay, size-up, or broker demo so data timing, dependency order,
  contract selection, state transitions, refresh splits, and falsification
  tests are fixed before results are inspected.
---

# Strategy build preflight

Run this before implementing or materially changing any strategy. The output is
a short preflight section in the study `run_manifest.json` or hub `README.md`.
Do not start a promotion-grade replay until all required fields are explicit.

## 1. Fixed economic contract

- Strategy family, instrument, session timezone, entry direction(s), and book.
- Exact entry, stop, target, scale-out, reverse, and EOD rules.
- Maximum legs, units, orders, and position; terminal state after every exit.
- Primary metric and pass/fail threshold. Do not choose these after results.

## 2. Data contract

- Source files, schema, timezone, bar labels, coverage, and hashes.
- Futures outright selection: `preopen`, `prior_day`, `broker_resolved`, or
  `fixed_contract`; never current-day completed volume.
- Complete-session requirement and treatment of early closes/missing tails.
- Fees, tick size, point value, slippage, spread, and gap-through assumptions.

## 3. Dependency timeline

Write each dependency in sequence:

```text
event -> event_ts -> available_at_ts -> decision callback -> live_after_ts -> earliest fill
```

Require `event_ts <= available_at_ts <= decision_ts < fill_ts`. For left-labeled
HTF bars, use completion time. For a 09:30-09:45 OR, the 09:44-labeled final 1m
bar is known at 09:45 wall clock and cannot fill on the confirming broker pass.

## 4. Feature and filter contract

- Persist raw feature, transformed value, bucket edges, lookback, warm-up,
  `event_ts`, and `available_at_ts`.
- Rolling ranks/quantiles/z-scores are backward-only. Full-sample thresholds are
  diagnostic and cannot drive live orders.
- Display labels must match code. State whether a feature is raw width, width
  percentile, ATR ratio, or another normalization.
- Outcome fields, fill prices, exit reasons, and completed streak outcomes may
  not define a same-trade entry gate.

## 5. Validation contract

1. Pre-register the baseline and candidate overlays in the DSR ledger.
2. Run the unfiltered baseline through Engine + PaperBroker first.
3. Audit strict post-`live_after_ts` fills and zero guard violations.
4. Freeze a chronological refresh/holdout boundary before evaluating filters.
5. For filters/size-ups, run matched-exposure and timing/shift nulls, then FDR.
6. Report full sample and refresh separately. Positive historical N/S with a
   negative refresh is a risk-throttle lead, not validated alpha.
7. Decompose decay into composition versus within-bucket changes when a refresh
   disagrees with the banked result.
8. Test friction, incomplete sessions, roll choice, state restart, and EOD path.

## 6. Required artifacts

- `run_manifest.json` with this preflight contract
- `strategy_instances.csv`, `orders.csv`, `fills.csv`, `unit_trades.csv`
- `feature_snapshots.csv` and header-only `causality_violations.csv` when clean
- baseline/refresh metrics, null results, yearly breakdown, and decision label
- broker run ledger row, tracker/CHANGE_LOG/PROGRESS updates, completion email

## Stop conditions

Label the work `BLOCKED` rather than filling gaps with assumptions when contract
selection is future-dependent, a prerequisite timestamp is unavailable, the
book definition is ambiguous, or the refresh/holdout cannot be reconstructed.

## Known-answer references

- [`live/state/v2b_family_validation/`](../../../live/state/v2b_family_validation/) — causal state and decay checks
- [`live/state/mnq_v2b_plain_or_width_filter/`](../../../live/state/mnq_v2b_plain_or_width_filter/) — historical filter lift that remains negative in refresh
- [`live/Platform.md`](../../../live/Platform.md) sections 3, 7, 11-13

## Related

- `potions-strategy-plugin`
- `potions-causality-audit`
- `potions-run-ledger`
- `potions-tracker-docs`
- `potions-job-email`
