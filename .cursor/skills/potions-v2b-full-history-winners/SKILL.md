---
name: potions-v2b-full-history-winners
description: >-
  Reproduces fixed plain V2B S_1_0_0/S_0_1_0 and frozen prior-opposed
  sizing-winner validations over each futures market's full locally available
  causal minute history, including OR-normal filters, nulls, refresh gates,
  ledgers, reports, and resumable recovery. Use for V2B historical extension,
  winner retests, filtered/unfiltered variants, or full-history reruns.
---

# V2B full-history winners

Use this workflow only after the fixed implementation and causal tape contract
in `potions-v2b-family-validator` pass. "Full history" means all complete
sessions in the locally banked causal pre-open-selected one-minute tape, not
contract inception and not an unsafe all-contract loader.

## Frozen matrix

Run plain `S_1_0_0` and `S_0_1_0` plus one frozen prior-opposed sizing winner:

| Market | Prior-opposed winner | Local causal minute coverage starts |
|---|---|---|
| NQ | `S_3_1_3` | 2010 |
| ES | `S_0_5_0` | 2010 |
| MES | `S_0_5_0` | 2019 |
| YM | `S_0_5_0` | 2010 |
| MYM | `S_5_0_0` | 2019 |
| MNQ | `S_3_1_1` carry-forward | 2021 |

These are raw best-N/S books from the prior sizing sweeps. Do not silently
substitute the separately banked/promoted `S_1_1_3` label. Do not resweep on
the extended history; that would turn the validation into another search.

## Causal inputs

- Tape: `live/state/v2b_fixed_cross_market_or_width/tapes/<market>_preopen_rth_1m.csv`.
- Selector: freeze one outright from prior Globex-open through 09:29:59 ET
  volume. Never use current RTH or full-session volume.
- Session: require all 390 RTH minute labels plus the causal 16:00 market-fill
  bar. Do not densify a missing or early-close tail.
- Prior-opposed gate: `resting_limit`, with the state order available only
  after its source hour completes.
- NQ/ES/MES/YM use completed-hour state and `st_signal_stamp=completed_hour`.
- MYM's banked source is left-labelled and must use
  `st_signal_stamp=left_label`; the loader then adds one hour. Passing that tape
  as `completed_hour` arms orders an hour early and invalidates the result.
- OR-normal: completed 09:30-09:45 OR width, trailing 60-session percentile,
  `min_periods=20`; filter the campaign before any eligible entry.

## Preregister

Before looking at outputs, append one DSR row per book to
`data/validation/dsr_trial_ledger.csv`. Freeze:

- baseline and `or_norm_only`
- full, legacy (before 2021-03-04), banked (through 2026-03-06), and refresh
- exact one-minute MTM stress and `$1.50` per closed unit
- 5,000 year-month matched-exposure null draws
- 1,000 circular timing shifts
- BH correction across all 15 newly replayed books
- minimum 20 baseline refresh trades; thinner refresh fails closed

## Run and recover

```bash
cd /home/tester/hsm/potions
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
export MPLCONFIGDIR=/tmp/matplotlib-cache
python -m live.v2b_full_history_winners --resume
```

The runner is sequential and checkpoints every market under
`live/state/v2b_full_history_winners/analysis/`. To recover one market:

```bash
python -m live.v2b_full_history_winners --markets nq --resume
python -m live.v2b_full_history_winners --finalize-only
```

Use `--resume` only after confirming the saved state was made with the same
causal tape, strategy ID, winner map, and state-timestamp convention. The final
command combines all five checkpoints, marks DSR trials, appends baseline and
filter rows to the broker ledger once, and writes the compact report.

## Acceptance and interpretation

Require zero entry fills at/before `live_after_ts`, zero causality violations,
zero engine errors, positive full and banked baseline net, OR-normal full N/S
above baseline, and nonnegative baseline/filtered refresh with enough trades.

The sizing winners were selected on overlapping historical data. Their full
rows are selection-conditioned, not independent confirmation. Emphasize the
legacy extension, refreshed tail, yearly concentration, and matched/shift
nulls. A pass is a research-survival result, not automatic demo promotion.

## Current known answer (2026-12-17)

- Full unfiltered winner N/S: NQ `S_3_1_3` `14.29`, ES `S_0_5_0` `10.33`,
  MES `S_0_5_0` `7.38`, YM `S_0_5_0` `21.06`, MYM `S_5_0_0` `11.58`.
- Every eligible pre-2021 winner slice is positive.
- Refresh is positive for ES/MES (59 trades each), negative for NQ (63),
  negative/thin for YM (7), and absent for MYM.
- OR-normal lowers winner N/S in 5/5 and no matched/shift null survives BH.
- Plain V2B is negative in 9/10 full rows; NQ `S_0_1_0` is positive overall
  but negative in both legacy and refresh.
- All 15 frozen combined gates fail. No filter, plain-family, or sizing
  promotion follows from this batch.

Canonical hub:
`live/state/v2b_full_history_winners/`.

## Finish

1. Update `data/validation/broker_run_ledger.csv` and the DSR trial statuses.
2. Update `live/Platform.md`, `live/CHANGE_LOG.md`, `live/PROGRESS.md`,
   `data/docs/AUDIT_TRACKER.md`, and `mnq/case_studies/STRATEGY_TRACKER.md`.
3. Commit code, skills, ledgers, docs, and compact CSV/Markdown/JSON reports.
4. Exclude tapes, state roots, bars, events, charts, and other large artifacts.
5. Send the detailed multipart report with compact CSV attachments only after
   documentation and Git are current.

## Related

- `potions-v2b-family-validator`
- `potions-causality-audit`
- `potions-run-ledger`
- `potions-tracker-docs`
- `potions-git-backup`
- `potions-job-email`
