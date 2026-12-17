# Causal Validation Audit Tracker

**Last updated:** 2026-12-16
**Normative design:** [`live/specs/CAUSAL_VALIDATION_MASTER_SPEC.md`](../live/specs/CAUSAL_VALIDATION_MASTER_SPEC.md)  
**Platform implementation truth:** [`live/Platform.md`](../live/Platform.md)  
**Mechanism hypotheses:** [`live/specs/CAUSAL_GRAPH.md`](../live/specs/CAUSAL_GRAPH.md)

Use this as the single run-control checklist before major milestones. Link pass/fail to artifacts; do not mark pass without a file path.

---

## P0 — Active misrepresentations (close first)

| Item | Status | Artifact / notes |
|---|---|---|
| STRATEGY_TRACKER gate-null table | **PASS** | [`mnq/case_studies/STRATEGY_TRACKER.md`](../mnq/case_studies/STRATEGY_TRACKER.md) § Allocator validation — 200-seed stratified NQ/MNQ/YM/MYM |
| IMPLEMENTATION_STATUS gate-null claim | **PASS** | [`IMPLEMENTATION_STATUS.md`](../live/state/strategy_validation_scorecard/IMPLEMENTATION_STATUS.md) — two-family NQ nulls documented |
| Scorecard primary null = gate replay | **PASS** | [`SCORECARD_REPORT.md`](../live/state/strategy_validation_scorecard/SCORECARD_REPORT.md) § Two-Family Permutation Nulls (NQ) |
| Campaign-level PSR/DSR primary | **PASS** | Scorecard § Trial Ledger / DSR (campaign-level primary) |

---

## Time-bucket stratification decision (FD5)

**Decision (2026-06-26):** Completed 200-seed runs use **`stratified_fine_buckets`** (implementation buckets in `v2b_prior_opposed_random_gate_replay._time_bucket`: `09:30-09:45`, `09:45-10:30`, `10:30-12:00`, `12:00-14:00`, `14:00-15:30`). This is **not** the master spec's coarser `09:30-10:30` … `14:00-15:55` set.

**Policy:** Report completed cross-market results as **`stratified_fine_buckets`**. Queue **`stratified_coarse_buckets`** (spec-aligned) as the next 200-seed batch before scaling to 2,000 seeds. Do not label fine-bucket runs as "per spec stratified" in allocator materials.

| Run | Family name | Seeds | Markets | Status |
|---|---|---:|---|---|
| Primary allocator null | `stratified_fine_buckets` | 200 | NQ, MNQ, YM, MYM | **DONE** — [`live/state/v2b_prior_opposed_random_gate_replays/INDEX.md`](../live/state/v2b_prior_opposed_random_gate_replays/INDEX.md) |
| Spec-aligned stratified | `stratified_coarse_buckets` | 0 | — | **DEFERRED** — runner stub in `v2b_prior_opposed_random_gate_replay.py`; queue 200-seed batch before 2,000-seed scale (not started 2026-06-26) |
| Unconstrained event count | `unconstrained_event_count` | 1 smoke (NQ) | NQ | **PENDING** 200-seed |
| Shuffled ST+PMC side (mechanistic) | `shuffled_stpmc_side` | 200 | NQ | **DONE** — null median $370,025, p=0.0050, ledger `TRL-2026-00061` |
| Shuffled ST+PMC side | `shuffled_stpmc_side` | 0 | MNQ, YM, MYM | **QUEUED** — before 2,000-seed scale |
| ES stratified | blocked | — | ES | **BLOCKED** — missing `es/raw/glbx-mdp3-20100606-20260425.ohlcv-1m.dbn.zst` |

---

## Part I — Engine correctness

| ID | Check | Status | Evidence |
|---|---|---|---|
| 1.1 | Reference engine / model candles | **FAIL** | Not implemented |
| 1.2 | Broker realism known-answer cases | **PASS** | [`live/broker_realism_validation.py`](../live/broker_realism_validation.py), [`live/tests/test_broker_realism.py`](../live/tests/test_broker_realism.py) |
| 1.3 | Worst-case production fill mode | **PARTIAL** | Gap-through stops, stop-first OCO — implicit, not `DecisionMode` enum |
| 1.4 | Same-1m / pre-arm-touch classified | **PASS** | [`live/v2b_prior_opposed_execution_scrutiny.py`](../live/v2b_prior_opposed_execution_scrutiny.py) |
| 1.5 | `tick_recon_status` in ledger | **FAIL** | Column not in [`data/validation/dsr_trial_ledger.csv`](../data/validation/dsr_trial_ledger.csv) |
| 1.6 | Tick reconstruction executed | **FAIL** | Manifests only; [`live/tick_replay_audit.py`](../live/tick_replay_audit.py) synthetic smoke |

---

## Part II — Sharpe inference

| ID | Check | Status | Evidence |
|---|---|---|---|
| P1 | PSR reported with SR | **PARTIAL** | Daily-return PSR in scorecard only |
| P2 | Campaign-level primary inference | **FAIL** | Phase 1a |
| P3 | HAC / MinBTL / haircut schedule | **FAIL** | Phase 3 |
| P4 | Banned p-value phrase scan | **FAIL** | — |
| P5 | DSR with N_eff | **PASS** | N_eff=53 backfill; peer DSR suppressed |

---

## Part III — False discovery control

| ID | Check | Status | Evidence |
|---|---|---|---|
| FD1 | True engine null replay exists | **PASS** | [`live/v2b_prior_opposed_random_gate_replay.py`](../live/v2b_prior_opposed_random_gate_replay.py) |
| FD2 | 200-seed stratified cross-market | **PASS** | INDEX — all p=0.0050, 0 causality violations |
| FD3 | Null wired to scorecard | **PASS** | [`SCORECARD_REPORT.md`](../live/state/strategy_validation_scorecard/SCORECARD_REPORT.md) |
| FD4 | `counts_toward_permutation_test` in null CSV | **PASS** | `summary_by_seed.csv` column + ledger rows |
| FD5 | Time-bucket policy documented | **PASS** | This file § Time-bucket decision |
| FD6 | `NullReplayGuard` / seed hash | **PASS** | `run_metadata.json` + ledger `run_hash` |
| FD7 | 2,000-seed formal run | **FAIL** | Resolution-only; queue below |

---

## Part V — Causal ordering (CO1 / CO2)

| ID | Check | Status | Evidence |
|---|---|---|---|
| CO1 | Prior-opposed rule audit | **PARTIAL** | `causality_violations` = post-hoc campaign-level check in `validate_prior_opposite_entries()` — not bar-level |
| CO2 | `assert_causal_ordering()` at signal→order | **FAIL** | Not implemented |
| CO2b | `live_after_ts` bar fill guard | **PASS** | [`live/broker.py`](../live/broker.py) |
| CO3 | NAS100 clean-break ma_aligned size_1.5 | **CONDITIONAL_PASS** | [`live/state/nas100_clean_break_ma_aligned_size15_broker/LOOKAHEAD_REVIEW.md`](../live/state/nas100_clean_break_ma_aligned_size15_broker/LOOKAHEAD_REVIEW.md) — Engine tape + fill-asof `ma5_align` clean; 135 arm↔fill MA flips; arm-asof size-up still lifts (DSR `TRL-2026-00200`) |
| CO4 | NAS100 NQ-lead coupled stream | **PASS** (stream) / **REJECT** (as the Oct 2 add-on) | [`live/state/nas100_v2b_nq_lead_coupled_resting_limit/`](../live/state/nas100_v2b_nq_lead_coupled_resting_limit/) — hour-complete resting-limit; campaign after NQ bar complete; exits not preloaded; 0 entry-before-complete rows. Book N/S 2.40 (DSR `TRL-2026-00203`). Left-label preload remains diagnostic only. |
| CO5 | NQ prior-opposed + or_norm on refreshed tape (→2026-10-11) | **PASS** | [`live/state/nq_prior_opposed_last5m_or_norm/CAUSAL_RECHECK.md`](../live/state/nq_prior_opposed_last5m_or_norm/CAUSAL_RECHECK.md) — 0 guard violations; 484/484 fills after confirming bar; ST gate `st_resting_limit_hour_complete` avail≤arm 1114/1114; OR finalized 297,647/297,647; or_norm earliest entry 09:45:00 (0 pre-09:45). Deployable-to-demo edge confirmed causal. |
| CO6 | Plain v2b equity breadth / low-vol overlays | **PARTIAL** (timing) / **REJECT** (deployment) | [`ROBUSTNESS.md`](../../live/state/v2b_equity_overlay_hp/robustness_20261208/ROBUSTNESS.md) — original breadth universe uses future full-sample coverage. Backward-only PIT membership replacement has 0/8,583 D-1 violations and positive ΔN/S in 4/4 books, but matched/shift BH `q<=0.10` pass in 0/4; historical price-column coverage is incomplete (71.4% minimum). Low-vol matched p=0.5189. |
| CO7 | Futures hourly ST+PMC 1h-only (`sl25_tp75_3r`, `base_1x_50sl_150tp`, YM variants) | **FAIL / INVALIDATED** | `live/hourly_st_pmc_strategyplugin_variants.py` (`use_1m=False`) consumes left-labeled 1h bars before hour completion. Completed-hour 1m-fill ledger reruns (`2026-08-23`): NQ `sl25_tp75_3r` `5.87 → −0.09` (`brl_3c9cbd87d89e`), YM `sl25_tp75_3r` `−0.77` (`brl_df5d92beedc9`), `sl50_tp150_3r_1mfill` MNQ `0.41` / NQ `0.47` / MYM `−0.67` / YM `−0.76` (`brl_5abbadcc62fc`). MNQ `4.44` (and `brl_af9d52fc8918` `9.23`) not causal — do not cite or allocate. |
| CO8 | MNQ plain v2b target/state/EOD/roll implementation and viability | **CAUSAL REPAIRED STATES PASS / REJECT PAPER** | [`Initial review`](../../live/state/mnq_v2b_plain_s010_viability_review/SUMMARY.md), [`ablation`](../../live/state/mnq_v2b_plain_ablation_review/SUMMARY.md), [`decay attribution`](../../live/state/v2b_family_validation/INDEX.md) — `S_1_0_0` is explicitly TP1-only and `S_0_1_0` TP2-only, but shared OCO state produces 585 long TP1 mismatches in the published `S_0_1_0` row. Repaired states use complete sessions, pre-open selection, exact book configs, zero fills at/before `live_after_ts`, and zero guard violations. They remain economically weak: post-cutoff average trade falls `$39.75` / `$53.17`; frozen OR-width mix explains only `+$0.59` / `-$7.55`, while within-bucket deterioration explains `-$40.34` / `-$45.61`. Median OR width doubles and target rates fall. Do not cite old N/S `4.31` or promote either plain book. Cross-market validation must fail closed on legacy full-session-volume loaders. |
| CO9 | MNQ plain v2b inherited `or_norm` width filter | **CAUSAL PASS / REFRESH FAIL / REJECT PROMOTION** | [`live/state/mnq_v2b_plain_or_width_filter/SUMMARY.md`](../../live/state/mnq_v2b_plain_or_width_filter/SUMMARY.md) — exact inherited rule is the middle third of a causal trailing 60-session percentile of completed 09:30–09:45 OR width (`min_periods=20`), not ATR normalization. Gate is available at 09:45; sessions are excluded before either OCO direction arms; stress is rebuilt from 1m MTM. Full-history N/S rises `0.34 -> 4.71` (TP1) and `0.38 -> 5.32` (TP2), with year-month matched and circular-shift BH `q <= 0.006`. The pre-registered primary fails because post-2026-03-06 net remains `-$488 / -$546`; treat as historical risk throttle and frozen replication lead only. |
| CO10 | Fixed V2B cross-market OCO/state/EOD + inherited OR-width replication | **IMPLEMENTATION PASS / 14 OF 14 PROMOTION GATES FAIL / MYM PRIOR ROW WITHDRAWN** | [`live/state/v2b_fixed_cross_market_or_width/SUMMARY.md`](../../live/state/v2b_fixed_cross_market_or_width/SUMMARY.md) — causal pre-open contract selection, complete 390-minute sessions plus actual 16:00 next-pass market fill, preserved direction sizing, explicit full-TP1 policy, one-tick slip/spread, and $1.50/unit. Plain states and non-MYM prior-opposed states have clean mechanical invariants. NQ/MNQ `or_norm` improves N/S but baseline refresh is negative and matched BH q is `0.067 / 0.076`; no economics promotion. The published MYM prior-opposed `S_0_5_0` row is withdrawn because its left-labelled ST source was passed as `completed_hour`, arming it one hour early. Plain MYM is unaffected; use the corrected full-history workflow for new MYM prior-opposed evidence. |
| CO11 | Fixed V2B full-history plain books + frozen prior-opposed sizing winners | **CAUSAL PASS / WINNERS SURVIVE / FILTER AND PROMOTION GATES FAIL** | [`live/state/v2b_full_history_winners/SUMMARY.md`](../../live/state/v2b_full_history_winners/SUMMARY.md) — NQ/ES/MES/YM/MYM complete local causal tapes, pre-open contract selection, exact 1m stress, 15 preregistered books, and zero early entries/violations/engine errors. Unfiltered winner N/S: NQ `14.29`, ES `10.33`, MES `7.38`, YM `21.06`, MYM `11.58`; every eligible pre-2021 slice is positive. OR-normal lowers N/S in all five and no matched/shift null survives BH. Refresh: ES/MES positive on 59 trades each; NQ negative on 63; YM negative on 7; MYM unavailable. All 15 combined gates fail; no filter or plain-family promotion. MYM correctly uses left-label +1h availability. |

---

## Strategy-family validation parity

| Family | Broker-like | Execution scrutiny | Primary null | Scorecard section | Causal graph |
|---|---|---|---|---|---|
| v2b prior-opposed | **PASS** | **PASS** | **PASS** (stratified cross-market + shuffled NQ) | **PASS** (two-family exhibit) | **PASS** (see CAUSAL_GRAPH) |
| Yearly ORB scaleout3 | **PASS** | **FAIL** | **FAIL** | **FAIL** | **PARTIAL** |
| ATR supertrend DCA | **PASS** | **FAIL** | **FAIL** | **FAIL** | **PARTIAL** |

---

## Pre-2000-seed gate (summary)

- [x] Phase 0 docs: Platform.md, this tracker, CAUSAL_GRAPH.md
- [x] Phase 1a: scorecard two-family null wiring + campaign PSR
- [x] Ledger CONTROL_NULL rows for stratified gate null (NQ/MNQ/YM/MYM) and shuffled NQ (`TRL-2026-00061`)
- [ ] **Scale queue (resolution-only after mechanistic cross-market):**
  1. Shuffled-label 200-seed MNQ, YM, MYM
  2. `stratified_coarse_buckets` 200-seed NQ
  3. 2,000-seed `stratified_fine_buckets` all five markets (after ES DBN)
- [ ] ES 1m DBN restored or ES excluded with documented reason
- [ ] Block-bootstrap p05 Sharpe > 0 (Phase 4)
- [ ] CPCV PBO < 20% (Phase 4)
