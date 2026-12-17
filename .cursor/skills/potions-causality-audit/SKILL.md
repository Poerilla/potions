---
name: potions-causality-audit
description: >-
  Runs potions causality and lookahead audits for StrategyPlugin replays.
  Use when checking live_after_ts, feature snapshots, CausalityGuard,
  resting-limit gates, prior-opposed ST-to-v2b sequencing, front-contract
  selection, same-bar fills, broker realism known-answers, or AUDIT_TRACKER
  pass/fail.
---

# Causality / lookahead audits

## Read order

1. [`live/Platform.md`](../../../live/Platform.md) **§7** (and §6 for `live_after_ts` / stop-first)
2. Pass/fail control: [`data/docs/AUDIT_TRACKER.md`](../../../data/docs/AUDIT_TRACKER.md)
3. Deep design only if inventing new validation: [`live/specs/CAUSAL_VALIDATION_MASTER_SPEC.md`](../../../live/specs/CAUSAL_VALIDATION_MASTER_SPEC.md)
4. Mechanism falsification (Tier-1): [`live/specs/CAUSAL_GRAPH.md`](../../../live/specs/CAUSAL_GRAPH.md)
5. Prior-opposed family: [`references/prior-opposed-resting-limit.md`](references/prior-opposed-resting-limit.md)

Code: [`live/causality.py`](../../../live/causality.py) (`CausalityGuard`).

## Checklist

- [ ] Intents set `live_after_ts` to confirming bar ts; fills only when `bar.ts` **strictly after**
- [ ] Features: `event_ts <= available_at_ts <= current_bar_ts`
- [ ] HTF gates use **bar-complete** availability (left-labeled hour → `live_after_ts + 1h`), not raw left-label as wall clock
- [ ] Replay emits `feature_snapshots.csv` when Tier-1; `causality_violations.csv` header-only if clean
- [ ] Campaign gate audit (prior-opposed): prerequisite event `event_ts < entry_ts` same session
- [ ] Promotion standard for delayed-arming family: **resting-limit hour-complete** (`gate_mode=resting_limit`)
- [ ] Contract choice uses information available at decision time; full-session volume cannot choose the current session's contract
- [ ] A market-close intent submitted after a completed bar cannot fill at that already-completed bar's close
- [ ] Same-bar / pre-arm limit touches are ambiguous unless tick/quote ordering proves the fill
- [ ] Feature research excludes unavailable warm-up rows and full-sample quantile/rank thresholds
- [ ] Discovery/holdout boundary is explicit and frozen before any refresh; never roll 70/30 forward
- [ ] Realized fill price is diagnostic-only unless the submitted order level/time proves it was available for the decision
- [ ] Session sizing maps carry `available_at_ts`; future/malformed rows fail safe to base size and cannot bypass the entry gate
- [ ] Log DSR trial row **before** peeking at results (`data/validation/dsr_trial_ledger.csv`)
- [ ] Update AUDIT_TRACKER row + link artifacts

## Known-answer / scrutiny drivers

| Driver | Role |
|--------|------|
| `live/broker_realism_validation.py` | Fill realism known-answers + charts |
| `live/v2b_prior_opposed_execution_scrutiny.py` | Timing / same-bar ambiguity / latency |
| `live/prior_opposed_causal_deep_check.py` | Calendar / HTF / streak features with availability and OOS/FDR gates |
| `live/rare_prior_session_sma150_sizeup_experiment.py` | D-1 SMA150 feature, causal session sizing, full base-overlay parity |
| `live/tests/test_institutional_hardening.py` | Guard / manifest tests |

Example SOLID review path: study `LOOKAHEAD_REVIEW.md` under resting-limit state hubs.

## After audit

- Pass + promotion narrative → `potions-tracker-docs`
- Contract/fill/guard code change → update Platform.md **same PR**

## Related skills

- `potions-strategy-plugin` — emit causal intents correctly
- `potions-quick-backtest` — regenerate states under audit
- `potions-tracker-docs` — record pass/fail in tracker/CHANGE_LOG
- `potions-repo-router` — when to open Platform vs master spec
