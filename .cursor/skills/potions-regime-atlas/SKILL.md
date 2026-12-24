---
name: potions-regime-atlas
description: >-
  Builds or refreshes causal regime attribution for banked Potions strategies
  using completed campaign/equity artifacts. Use for economic-regime,
  calendar, political, market-state, entry-vs-exposure, fingerprint,
  complementarity, episode concentration, passive comparison, or regime FDR
  questions. Never use it to add a live gate or rerun minute Engine implicitly.
---

# Potions Regime Atlas

## Read first

1. [`live/state/regime_atlas/SUMMARY.md`](../../../live/state/regime_atlas/SUMMARY.md)
2. [`live/state/regime_atlas/REGIME_REGISTRY.csv`](../../../live/state/regime_atlas/REGIME_REGISTRY.csv)
3. [`live/regime_atlas.py`](../../../live/regime_atlas.py)
4. [`live/state/regime_atlas_lead_followup/SUMMARY.md`](../../../live/state/regime_atlas_lead_followup/SUMMARY.md)
5. [`live/state/regime_atlas_priority_followups/SUMMARY.md`](../../../live/state/regime_atlas_priority_followups/SUMMARY.md)
6. [`live/state/regime_atlas_engine_validation/SUMMARY.md`](../../../live/state/regime_atlas_engine_validation/SUMMARY.md), when present
7. `potions-causality-audit`, `potions-run-ledger`, `potions-tracker-docs`, and `potions-job-email`

## Non-negotiable contract

- Use completed trade, campaign, equity, and market artifacts. Do not start Engine unless a later, separately authorized experiment requires it.
- Freeze `REGIME_REGISTRY.csv` and append the DSR trial row before inspecting conditional outcomes.
- Attach only labels with `effective_timestamp <= entry_timestamp`.
- A daily-close feature becomes available on the following session. Missing history or vintages become `UNKNOWN`; never use final revised macro values as point-in-time history.
- Build formula-known calendar labels through the latest campaign timestamp, not the last market-source row. SPY-session windows beyond the frozen SPY tape must be `UNKNOWN`, never carried forward or silently treated as `OTHER`.
- Keep entry attribution separate from exposure attribution. Exposure uses existing marked changes; never manufacture intrabar MTM stress from campaign closes.
- Keep native-dollar strategy P/L and passive percentage returns separate. Do not invent R when initial risk is absent.
- Cluster by regime episode, report concentration, run circular shifts and year-block bootstrap, then BH-correct the whole declared family.
- Treat 2024+ as selection-conditioned. Regimes are diagnostic, never automatic gates or sizing rules.
- Do not modify demos, daemons, accounts, funding, strategy definitions, or the running MTF programme.

## Run

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
export MPLCONFIGDIR=/tmp/mpl
export OPENBLAS_NUM_THREADS=1
export OMP_NUM_THREADS=1
python3 -m live.regime_atlas --freeze-only
python3 -m live.regime_atlas --iterations 399
python3 -m live.regime_atlas_lead_followup --iterations 1999 --email
python3 -m live.regime_atlas_priority_followups --iterations 1999 --email
python3 -m live.regime_atlas_engine_validation --freeze-only
python3 -m live.regime_atlas_engine_validation --email
python3 -m live.regime_atlas_engine_validation --email-only
```

The driver is single-process and caches `EXPOSURE_DAYS.parquet` after streaming large marked paths. Delete or invalidate that cache only when the frozen source manifest changes.

## Acceptance checks

```bash
python3 - <<'PY'
import pandas as pd
h = "live/state/regime_atlas/"
for name in ["TRADE_REGIME_TAGS.parquet", "EXPOSURE_REGIME_TAGS.parquet"]:
    d = pd.read_parquet(h + name)
    assert not ((~d.causal_ok) & d.effective_timestamp.notna()).any()
assert not pd.read_parquet(h + "TRADE_REGIME_TAGS.parquet").duplicated(
    ["strategy_id", "trade_id", "regime_id"]).any()
print("PASS")
PY
```

Also reconcile every complete partition such as `C01` back to each source book's campaign count and net. Confirm `RUN_COMPLETE.json` says `minute_engine_reruns=0` and `live_changes=0`.

For raw-lead follow-ups, require neighboring thresholds/windows, circular-shift max-T family-wise correction, day-cluster sensitivity, year bootstrap and deletion, pre-2024/2024+, top-winner deletion, and cross-book checks where a second book exists. A targeted pass advances only to preregistered Engine replay or prospective shadowing, never directly to a gate.

For the four priority leads, use `live.regime_atlas_priority_followups`. It performs the unchanged-risk NAS100 Engine comparison, causal MNQ within-week sequence attribution, D-1 Asia ADX direction/composition decomposition, and exact submitted-stop USDJPY ATR initial-risk normalization. `--reuse-nas` may reuse the completed expensive Engine artifacts while rerunning attribution studies. Legacy USDJPY campaign tapes may label quote-currency P/L as `net_usd`; confirm units and apply the frozen 110 JPY/USD conversion before publishing dollar results.

The 2026-12-23 priority result supersedes the earlier replay-candidate wording: NAS100 quarter-start does not improve matched Engine N/S, MNQ sequence explains only about one quarter of the Wednesday/Thursday gap, Asia ADX is mainly within-side strength rather than side composition, and the ATR lift does not clear max-T plus year-bootstrap gates after exact R normalization. All remain research-only.

For the frozen Asia ADX participation and MNQ Wednesday-entry Engine study,
use `live.regime_atlas_engine_validation`. It preregisters A0-A6 and B0-B5,
persists each Engine state, reconstructs intrabar stress, records campaign R and
MAE/MFE, and runs block, matched-risk, circular-shift (where mechanically
valid), LOYO, concentration, and BH checks. The archived Asia `S_3_1_3` tape
must not be silently treated as a current-plugin known answer: reconcile its
historical shared-OCO sizing overwrite and same-bar EOD fill against the
corrected causal baseline in `KNOWN_ANSWER_RECONCILIATION.csv`. Never compare
an overnight-deferred 11:59 close to the archive; supply a real later broker
bar and label the result as a new fixed baseline. Gmail, rather than Resend, is
required by this specific study brief. Use `--email-only` after a completed run
to resend the existing Asia and MNQ multipart reports without starting Engine.
Representative MNQ playback selection must join the saved shadow DD50 event to
the first later opposite-side campaign in the same NY week; shifted fills retain
ordinary trade ids and cannot be found by searching for `shift` in `trade_id`.

## Close out

- Update `FINDINGS.csv`, `DATA_GAPS.csv`, summary, charts, run ledger, DSR status, tracker, audit tracker, changelog, and progress log.
- Email concise asset-class stages and one multipart HTML consolidated report through `live.notify_email`.
- A raw p-value lead is not a finding after FDR. Any proposed gate requires a new frozen Engine experiment and prospective validation.
