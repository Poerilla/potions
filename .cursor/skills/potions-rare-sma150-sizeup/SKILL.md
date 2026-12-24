---
name: potions-rare-sma150-sizeup
description: >-
  Reproduces and audits the MNQ/NQ rare prior-session SMA150 retest prior-opposed
  model, its causal D-1 session gate, stress-normalized contract sizing, full
  base-book paper overlay, permissive experimental FDR policy, charts, and
  nested deep-check. Use when asked about rare SMA150 retests, MNQ/NQ 16/8
  contract size-up, q=0.616, permissive q 0.65 experimentation, or this model's rerun.
---

# Rare SMA150 prior-opposed size-up

## Truth and stance

Read in order:

1. [`canonical SUMMARY`](../../../live/state/rare_prior_session_sma150_retest_prior_opposed/SUMMARY.md)
2. [`paper experiment SUMMARY`](../../../live/state/rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment/SUMMARY.md)
3. [`known-answer reference`](references/known-answer.md)

Canonical q<=0.10 remains `NOT_VALIDATED`. Experimental q<=0.65 was selected
post-hoc to admit NQ q=0.616; call it `EXPERIMENT_ENABLED_PAPER_ONLY`, never a
validated FDR pass, funded rule, or demo-live approval.

## Full rerun

```bash
cd /home/tester/hsm/potions
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions:/home/tester/hsm/potions/v20-python/src"
export MPLCONFIGDIR=/tmp/matplotlib-cache
python -m live.rare_prior_session_sma150_retest_prior_opposed --replay
python -m live.rare_prior_session_sma150_sizeup_experiment
```

The second command is a heavy full Engine + PaperBroker run and currently
writes about 2.7 GB. Do not delete or overwrite other dirty state hubs.

Refresh only generated charts and Markdown after report-code changes:

```bash
python -m live.rare_prior_session_sma150_sizeup_experiment --report-only
```

## Required checks

- Require D-1 SMA150, completed retest session D, and D+1-only eligibility.
- Require `available_at_ts <= arm_ts` for every session sizing override.
- Require the same-session opposite ST resting event before V2B arm.
- Require zero broker and deep-check causality rows.
- Require all campaign keys, entries, exits, and quantities in
  `replay_execution_audit.csv` to match.
- Keep cumulative/loss-frequency sizes diagnostic; execute only stress-matched
  MNQ 16 (3/3/10) and NQ 8 (2/2/4) in this paper experiment.
- Treat nested calendar/RSI/MA/streak results as descriptive; they reuse the
  selected sleeve and need a new holdout before becoming rules.

## Code map

- `live/rare_prior_session_sma150_retest_prior_opposed.py`: canonical model.
- `live/rare_prior_session_sma150_sizeup_experiment.py`: policy, sizing, replay,
  deep-check, reports, and charts.
- `live/strategies/v2b_scaleout.py`: fail-safe `session_sizing_overrides` hook.
- `live/nq_v2b_prior_opposed_replay.py`: replay map and `max_contracts` wiring.
- `live/tests/test_v2b_session_sizing_overrides.py`: causal sizing unit tests.

Daily visual checks are in `charts/mnq_daily_rare_sma150_prior_opposed.png`
and `charts/nq_daily_rare_sma150_prior_opposed.png`. Red dots are actual D+1
entry prices; the orange line is the SMA150 known at each session open and is
therefore shifted one session rather than using that day's close.

## Related skills

- `potions-causality-audit`: timing and availability review.
- `potions-instrument-deep-check`: condition mill and frozen splits.
- `potions-futures-intraday-hp-sizeup`: canonical HP policy distinction.
