# Potions Cursor skills

Project skills for agents working in this repo. **Skills encode workflow; hub docs encode truth.**

Location: `.cursor/skills/<name>/SKILL.md` (auto-discovered; no `disable-model-invocation`).

| Skill | Use for |
|-------|---------|
| [potions-repo-router](potions-repo-router/SKILL.md) | Task → doc routing; when to open Platform.md |
| [potions-git-backup](potions-git-backup/SKILL.md) | Git check-in, large-file pack/unpack, rclone Drive |
| [potions-demo-status](potions-demo-status/SKILL.md) | Live/demo paper & OANDA morning status |
| [potions-adherence-monitor](potions-adherence-monitor/SKILL.md) | Active OANDA health, plugin replay coverage, and agent multipart email |
| [potions-oanda-live-sim-reconcile](potions-oanda-live-sim-reconcile/SKILL.md) | Live OANDA fills vs plugin on stored demo bars |
| [potions-oanda-tick-demo-plugin-parity](potions-oanda-tick-demo-plugin-parity/SKILL.md) | OANDA practice ticks → demo vs StrategyPlugin parity (+ ledger/email) |
| [potions-oanda-reconcile](potions-oanda-reconcile/SKILL.md) | Query OANDA practice; repair local demo positions |
| [potions-strategy-plugin](potions-strategy-plugin/SKILL.md) | New StrategyPlugin + registry |
| [potions-strategy-build-preflight](potions-strategy-build-preflight/SKILL.md) | Mandatory rule/data/timeline/validation contract before strategy work |
| [potions-quick-backtest](potions-quick-backtest/SKILL.md) | Broker-like / quick replays |
| [potions-causality-audit](potions-causality-audit/SKILL.md) | Causality / lookahead / AUDIT_TRACKER |
| [potions-instrument-deep-check](potions-instrument-deep-check/SKILL.md) | Yearly robustness and causal condition deep-checks |
| [potions-v2b-family-validator](potions-v2b-family-validator/SKILL.md) | Fixed plain/prior-opposed V2B cross-market validation, causal pre-open tapes, OR-width nulls, and refresh gates |
| [potions-v2b-full-history-winners](potions-v2b-full-history-winners/SKILL.md) | Full local causal-history plain books and frozen prior-opposed sizing winners, filters, nulls, and recovery |
| [potions-futures-intraday-hp-sizeup](potions-futures-intraday-hp-sizeup/SKILL.md) | Futures conditional size-up/null studies |
| [potions-rare-sma150-sizeup](potions-rare-sma150-sizeup/SKILL.md) | MNQ/NQ rare prior-session SMA150 model and paper size-up overlay |
| [potions-tracker-docs](potions-tracker-docs/SKILL.md) | STRATEGY_TRACKER, CHANGE_LOG, PROGRESS, Platform sync |
| [strategy-completion-report](strategy-completion-report/SKILL.md) | Post-batch completion report + phone email; headless `agent -p` |
| [potions-public-track-record](potions-public-track-record/SKILL.md) | Public GitHub Pages track record export + daily Pages cron |

## Hub docs (do not duplicate into skills)

- [`README.md`](../../README.md) — workspace map
- [`mnq/case_studies/STRATEGY_TRACKER.md`](../../mnq/case_studies/STRATEGY_TRACKER.md) — rankings
- [`live/Platform.md`](../../live/Platform.md) — platform machinery
- [`live/CHANGE_LOG.md`](../../live/CHANGE_LOG.md) — dated changes
- [`live/demo/README.md`](../../live/demo/README.md) — demo ops
- [`data/docs/AUDIT_TRACKER.md`](../../data/docs/AUDIT_TRACKER.md) — audit pass/fail
- [`scripts/LARGE_FILES_MANIFEST.md`](../../scripts/LARGE_FILES_MANIFEST.md) — archive policy
