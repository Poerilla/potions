---
name: potions-repo-router
description: >-
  Routes potions-repo tasks to the correct hub docs and domain skills.
  Use when the task is unfamiliar, the user asks where docs live, mentions
  Platform.md, STRATEGY_TRACKER, live/state vs live/demo, or needs task→doc
  routing before research, demos, plugins, causality, or backups.
---

# Potions repo router

Skills encode **workflow**. Hub docs encode **truth** (rankings, fill semantics, audit history). Prefer opening the hub over pasting long tables into chat.

## Path conventions

| Path | Use for |
|------|---------|
| `live/state/<slug>/` | Research/replay artifacts (`SUMMARY.md`, audits, equities, charts) |
| `live/demo/<run>/` | Continuous paper/OANDA daemons (pidfile, `PROGRESS.log`, fills) |
| `mnq/case_studies/STRATEGY_TRACKER.md` | Promotion / research rankings |
| `live/Platform.md` | Engine, broker, plugin contract, causality machinery |
| `live/CHANGE_LOG.md` | Dated runtime/research changes |
| `live/PROGRESS.log` | Append-only platform/research session notes |

## Task → doc matrix

| Task class | Read first | Then | Domain skill |
|------------|------------|------|--------------|
| Engine / broker / fills / plugin contract | [`live/Platform.md`](../../../live/Platform.md) | `live/specs/CAUSAL_*`, CHANGE_LOG | `potions-strategy-plugin`, `potions-causality-audit` |
| New/ported strategy before implementation | [`live/Platform.md`](../../../live/Platform.md) §§3,7,13 | freeze rule/data/dependency/validation contract | `potions-strategy-build-preflight` |
| Rankings / promotion status | [`mnq/case_studies/STRATEGY_TRACKER.md`](../../../mnq/case_studies/STRATEGY_TRACKER.md) | study `SUMMARY.md`, CHANGE_LOG | `potions-tracker-docs` |
| Live / paper demo ops | [`live/demo/README.md`](../../../live/demo/README.md) | per-run `PROGRESS.log` / `run.log` | `potions-demo-status`; start/stop/restart → `potions-demo-start-stop` |
| OANDA practice balance / realized PL attribution | `live/demo/oanda_practice_snapshot/PL_ATTRIBUTION.md` | transaction fill PL by instrument | `potions-oanda-pl-attribution` |
| OANDA practice sync / positions repair | `live/demo/oanda_practice_snapshot/REPORT.md` | demo `positions.csv` | `potions-oanda-reconcile` |
| OANDA live vs sim trade tape | demo `fills.csv` + stored bars | fresh spawn `config_json` drift | `potions-oanda-live-sim-reconcile` |
| OANDA tick → demo vs plugin parity | demo `fx_ticks`/`rth_ticks` | StrategyPlugin on same bars; ledger+email | `potions-oanda-tick-demo-plugin-parity` |
| Month / rolling WR-PF filters | hub `FILTERS.md` + `live/asia_range_shadow.py` | plugin `skip_entry_months` / `shadow_roll_*` | `potions-quick-backtest` |
| Causality pass/fail | [`data/docs/AUDIT_TRACKER.md`](../../../data/docs/AUDIT_TRACKER.md) | Platform §7; master spec only if designing | `potions-causality-audit` |
| Quick / broker-like backtest | [`README.md`](../../../README.md) ranking layers | family driver + `live/state/<slug>/` | `potions-quick-backtest` |
| Run catalog / metrics ledger | [`data/validation/broker_run_ledger.csv`](../../../data/validation/broker_run_ledger.csv) | `live/run_ledger.py` | `potions-run-ledger` |
| Batch finished / completion report | hub `RUN_COMPLETE.json` + `summary.csv` | `COMPLETION_REPORT.md` | `strategy-completion-report` |
| Per-instrument yearly / robustness / 50W-50L | state root `fills.csv` or `trades.csv` | hub `deep_check/` + `winloss_charts/` | `potions-instrument-deep-check` |
| V2B TP1/TP2 plain vs prior-opposed portability | `live/state/v2b_family_validation/INDEX.md` | MNQ ablation + causal state manifests | `potions-v2b-family-validator` |
| Intraday condition / HTF / calendar lift profile | hub `SUMMARY.md` + `notables.csv` | research campaign tapes | `potions-intraday-condition-profile` |
| HP catalog indicators / entry methods / retrospective inspect | [`live/state/hp_catalog/SUMMARY.md`](../../../live/state/hp_catalog/SUMMARY.md) | `python -m live.hp_catalog_inspect` | `potions-intraday-condition-profile` |
| Futures HP size-up / 1.25× nulls / deployment tiers | [`live/state/futures_intraday_hp_live_plan/DEPLOYMENT_PLAN.md`](../../../live/state/futures_intraday_hp_live_plan/DEPLOYMENT_PLAN.md) | nulls `SUMMARY.md` + `COMPARISON.md` + `canonical_ns_research/portfolio/` | `potions-futures-intraday-hp-sizeup` |
| Rare prior-session SMA150 / MNQ-NQ stress-normalized size-up | [`live/state/rare_prior_session_sma150_retest_prior_opposed/SUMMARY.md`](../../../live/state/rare_prior_session_sma150_retest_prior_opposed/SUMMARY.md) | experimental overlay `SUMMARY.md`; canonical gate remains q<=0.10 | `potions-rare-sma150-sizeup` |
| Biotech BUY / SELL / ACCUMULATE (top1/3/20) | [`live/state/biotech_trend_signals/SIGNALS.md`](../../../live/state/biotech_trend_signals/SIGNALS.md) | study hub `biotech_trend_cycle_study` | `potions-biotech-trend-signals` |
| Large data / Drive backup | [`scripts/LARGE_FILES_MANIFEST.md`](../../../scripts/LARGE_FILES_MANIFEST.md) | pack/unpack scripts | `potions-git-backup` |
| Public track-record Pages | [`live/public_track_record/README.md`](../../../live/public_track_record/README.md) | `scripts/update_public_track_record.sh` | `potions-public-track-record` |
| Outbound Resend / notify mailer (test, attach, alarms) | `live/notify_email.py` + `.env.notify.example` | `.env.resend` / `.env.notify` | `potions-resend-mailer` |
| Job completion / crash email policy | hub `EMAIL.txt` + Resend | watchers / `--email` drivers | `potions-job-email` |
| Gmail API OAuth / token / scopes | `.env.google.example` → `.env.google` | `.gmail_token.json` | `potions-gmail-access` |
| Inbound Gmail → agent prompts (`potions-prompt`) | `live/gmail_prompt_agent.py` | `scripts/gmail_prompt_agent_poll.sh` | `potions-gmail-agent` |
| Workspace map | [`README.md`](../../../README.md) | tracker | — |

## When to open Platform.md

Open [`live/Platform.md`](../../../live/Platform.md) **before**:

- Changing fill semantics, slippage, OCO, gap-through, or `live_after_ts`
- Adding/changing `CausalityGuard` / feature snapshots
- Creating or promoting a Tier-1 `StrategyPlugin`
- Explaining engine ↔ plugin ↔ PaperBroker behavior
- Changing reported institutional metrics / scorecard hooks

**Same-PR rule:** fill/causality/metric/plugin-contract code changes **must** update Platform.md (Maintenance section). Use `potions-tracker-docs` for the full doc-sync checklist.

Do **not** use Platform.md for strategy rule definitions or leaderboard rankings — those stay in the tracker and study hubs.

## Related skills

- `potions-git-backup` — commit, pack, rclone
- `potions-demo-status` — morning live/demo check
- `potions-demo-start-stop` — every daemon start / stop / restart (singleton locks, flat pre-flight)
- `potions-oanda-pl-attribution` — practice balance vs resettablePL / fill PL by instrument
- `potions-oanda-reconcile` — practice snapshot + local positions.csv repair
- `potions-oanda-live-sim-reconcile` — live OANDA fills vs StrategyPlugin replay on demo bars
- `potions-oanda-tick-demo-plugin-parity` — OANDA practice ticks through demo wiring vs plugin (+ ledger)
- `potions-strategy-plugin` — new plugin checklist
- `potions-strategy-build-preflight` — mandatory contract before any new strategy/filter/overlay implementation
- `potions-quick-backtest` — replay entry points
- `potions-causality-audit` — lookahead / audit
- `potions-tracker-docs` — tracker / CHANGE_LOG / PROGRESS
- `strategy-completion-report` — headless completion report + email after batches
- `potions-instrument-deep-check` — yearly net/stress + robustness + win/loss charts
- `potions-v2b-family-validator` — causal TP1/TP2 plain and prior-opposed cross-market matrix
- `potions-intraday-condition-profile` — DOW / RSI / OBV / MA / ATR / range-half lift vs campaign tape
- `potions-futures-intraday-hp-sizeup` — futures 1.25× HP nulls, Tier A/B/C plan, size sensitivity
- `potions-rare-sma150-sizeup` — causal SMA150 condition, stress-matched paper overlay, nested deep-check
- `potions-biotech-trend-signals` — biotech BUY (trending) / SELL (trending down) / ACCUMULATE (bottoming) for top1/3/20 + extras
- `potions-job-email` — **always** email on replay/sweep/job complete or crash
- `potions-resend-mailer` — Resend / webhook outbound mailer (CLI, attachments, alarms)
- `potions-gmail-access` — Gmail API OAuth setup + token health
- `potions-gmail-agent` — inbound `potions-prompt` poll / daemon → Cursor agent reply
- `potions-run-ledger` — **always** log Engine / pandas / deep-check runs to `broker_run_ledger.csv`
