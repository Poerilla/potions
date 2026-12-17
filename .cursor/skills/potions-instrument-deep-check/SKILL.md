---
name: potions-instrument-deep-check
description: >-
  Runs year-by-year net/stress/N/S and NQ-style robustness deep-checks on a
  single potions instrument/strategy book, plus entry/exit timing and win/loss
  chart samples. Also runs causal calendar, NFP/CPI/FOMC, HTF MA/RSI/ATR, and
  completed-outcome streak checks for prior-opposed futures. Use when auditing
  one symbol after a sweep, asking for yearly breakdown, high-probability or
  sit-out conditions, net/stress by year, full SL counts, or win/loss charts.
---

# Potions instrument deep-check

**Platform calculates; agent emails HTML; human decides promote.**

Use after a strategy hub finishes and one instrument looks interesting (e.g.
USDJPY on London KZ sweep or Asia-range v2b).

## Inputs

| Kind | State root example |
|------|--------------------|
| Broker-like plugin | `live/state/<hub>/states/<strategy_id>/` with `fills.csv` + `equity_curve.csv` |
| Research sim | same layout with `trades.csv` only (London sweep) |

Read `metrics.json` for symbol/quote/book. JPY books must stay USD-normalized (`/110`).

## Procedure

1. Deep-check (yearly + robustness + timing):

```bash
export PYTHONPATH="/home/tester/hsm/potions:/home/tester/hsm/potions/v20-python/src"
python -m live.instrument_deep_check \
  --state-root live/state/<hub>/states/<strategy_id> \
  --label "<human label>" \
  --email
```

Add `--prior-opposed` only when gap/OR columns exist (NQ-style prior-opposed).
Skip for London KZ / Asia-range clocks.

Artifacts → `live/state/<hub>/deep_check/<strategy_id>/`:

- `YEARLY.md` / `yearly_breakdown.csv` — net, stress, N/S, $100k compound return/year
- `ROBUSTNESS_AUDIT.md` — concentration, rolling 50, exits, recovery, ATR/range quartiles
- `entry_hour_dist.csv` / `exit_hour_dist.csv` + timing charts
- `EMAIL.html` + `EMAIL.txt` (HTML multipart via `notify_email`)

2. Win/loss charts (50/50 default):

```bash
python -m live.instrument_winloss_charts \
  --state-root live/state/<hub>/states/<strategy_id> \
  --wins 50 --losses 50 --email
```

Artifacts → `live/state/<hub>/winloss_charts/<strategy_id>/` (`INDEX.md`, `charts/`, zip).

3. Prior-opposed futures condition add-on (diagnostic):

```bash
python -m live.prior_opposed_causal_deep_check \
  --unit-trades live/state/<hub>/states/<strategy_id>/unit_trades.csv \
  --daily-rth live/state/<prior_run>/rth_daily.csv \
  --event-calendar data/validation/us_macro_event_calendar_2010_2026.csv \
  --split-date <frozen-YYYY-MM-DD> \
  --market mnq --label "MNQ prior-opposed" \
  --output-root live/state/prior_opposed_causal_deep_check/mnq
```

Use `--minute-bars <canonical_1m.csv>` instead of `--daily-rth` on the first
run. Require zero availability violations. Do not promote rows that fail the
chronological holdout, circular-shift null, BH q<=0.10, sample, or yearly
consistency gates. Fed-chair archive dates are retrospective-only.

The first exploratory run may omit `--split-date` to obtain an automatic 70/30
boundary. Record that date, then pass it explicitly on every refresh. Never let
new observations move the boundary and become discovery data. Treat
`entry_near_ma*` as diagnostic until the submitted order level and timestamp
are joined from the intent/order tape.

4. Always email (skill `potions-job-email`) when supported. Prefer `--email` on both drivers.
   HTML multipart: `send_email(..., html=..., attachments=[...])`.
5. **Run ledger:** `instrument_deep_check` auto-logs `run_class=deep_check` into
   `data/validation/broker_run_ledger.csv` (skill `potions-run-ledger`). If you
   only ran charts or an older hub, backfill with
   `python -m live.run_ledger log-hub --hub <deep_check_dir> --run-class deep_check`.

### Rare SMA150 selected-sleeve deep-check

The reproducible driver runs both MNQ and NQ selected sleeves with fixed
boundaries, 999 circular shifts, and 2,000 bootstrap samples:

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions:/home/tester/hsm/potions/v20-python/src"
export MPLCONFIGDIR=/tmp/matplotlib-cache
python -m live.rare_prior_session_sma150_sizeup_experiment
```

Read `nested_deep_check_shortlist.csv` and `deep_check/{mnq,nq}/SUMMARY.md`.
This is a nested post-selection analysis, so no second filter is deployable
without a new frozen holdout. Current known answer: every nested lead has BH
q=1.0; calendar, streak, and RSI/MA winner concentrations add no validated rule.

## What “good” looks like in the yearly board

- Report every traded year: **net**, **stress**, **N/S**, **return on start equity** (compound from $100k at year 1).
- Call out weakest N/S year and full-initial-SL share.
- Timing: modal entry/exit hours; % hit TP vs % EOD flatten vs full SL.

## Equity / equity-basket books

Futures/FX campaign fills do not apply to contribution sleeves (SPMO + Top1
rotation, baskets, DCA hybrids). Use the equity adapter instead:

```bash
export PYTHONPATH="/home/tester/hsm/potions:/home/tester/hsm/potions/v20-python/src"
python -m live.equity_basket_deep_check \
  --equity-csv live/state/spmo_top1_hybrid_retention_study/equity/equity_S3_retain_0_2016_SPMO.csv \
  --runner-up-csv live/state/spmo_top1_hybrid_retention_study/equity/equity_REF_60_SPMO_40_Top1_rotation_2016_SPMO.csv \
  --label "S3_retain_0" \
  --runner-up-label "REF_60_40_rebal" \
  --email
```

Artifacts → `live/state/spmo_top1_s3_retain0_deep_check/` (or `--output-root`):
unit-NAV yearly TWR, CF-MDD, sleeve weights, Rank1 vs Rank2 holding returns,
rolling 3y/5y, EMAIL + ledger. No TP/SL / entry-hour sections.

## Related

- `live/nq_v2b_prior_opposed_robustness_audit.py` — futures prior-opposed reference
- `live/equity_basket_deep_check.py` — contribution equity / basket deep-check
- `potions-job-email` — notify on complete/crash
- `potions-run-ledger` — catalog deep-check + parent broker metrics
- `strategy-completion-report` — hub-wide promote boards (not per-instrument forensics)
