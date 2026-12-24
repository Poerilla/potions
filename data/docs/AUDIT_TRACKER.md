# Causal Validation Audit Tracker

**Last updated:** 2026-12-24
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
| CO12 | Native completed-range width filter across NAS100 V2B, Asia range, and Monday OR | **CAUSAL FEATURE PASS / NAS BASE PAPER LEAD / DEMO BLOCKED 403** | [`live/state/intraday_native_or_width_filter/SUMMARY.md`](../../live/state/intraday_native_or_width_filter/SUMMARY.md), [`charts`](../../live/state/intraday_native_or_width_filter/nas100_base_normal_width_charts/INDEX.md) — trailing-60 percentile uses only the completed native range and up to 59 predecessors. Final 30% holdout, matched exposure, shifts, BH, and NAS one-minute path marking are banked. NAS base path N/S `0.84 -> 5.73`, q `0.027/0.010`; tape ends 2025-09-30. Live plugin parity passes every banked row and a fresh 59-session OANDA seed is wired to base `S_1_1_1`. Account 006 was flat, but instrument/pricing/stream endpoints returned 403; daemon not started, no orders. Prior-opposed/clean-break remain leads; Asia/Monday reject. |
| CO13 | NAS100 base V2B normal-width sizing sweep | **CAUSAL ENGINE PASS / SIZING LEAD / PAPER ONLY** | [`live/state/nas100_v2b_normal_width_sizing_sweep/SUMMARY.md`](../../live/state/nas100_v2b_normal_width_sizing_sweep/SUMMARY.md) — 679 sessions contain the complete OR and a real 16:00 next-pass broker bar; 34 truncated/early-close sessions are quarantined. Seven TP1/TP2/runner presence classes are Engine-replayed with one-tick slip, spread, and fee. Exact multiplicity expansion passes an independent `S_2_1_1` replay with zero net/stress delta. Baseline `S_1_1_1` N/S is `4.74`; same-stress `S_0_0_3` is `6.00` and `S_0_3_0` is `5.82`, both positive in the final 30%. The width-selected tape ends 2025-09-29, so no automatic daemon sizing promotion. |
| CO14 | US30 Monday OR fib70 continuation and exit improvement | **BASE ENGINE PASS / CORRECTED PAPER DEMO / NO STATISTICAL PROMOTION** | [`SUMMARY.md`](../../live/state/us30_monday_fib70_cont_improvement_20261218/SUMMARY.md), [`production parity`](../../live/state/us30_monday_fib70_cont_improvement_20261218/production_plugin_parity/SUMMARY.md), [`corrected charts`](../../live/state/us30_monday_fib70_cont_improvement_20261218/chart_packs/fib700_touch_corrected/INDEX.md) — exact RTH baseline parity: 888 campaigns, $29,297.66 / -$8,576.30 stress, N/S 3.42. Published 7.33 is a post-hoc closed-path score with double-charged campaign fees; 441 old short charts reverse generic buy/sell entry interpretation. Integrated 24h fib70 is 4.07 versus base 3.91; every 15-cell candidate has week-paired/shift BH q=0.999. The production plugin matches all 2,051 integrated fills (744 entries), with zero guard rows. A user-directed OANDA practice demo on account-002 is fail-closed, RTH-decision/full-session-feature wired; it is not a promotion claim. Minute history ends 2025-07-15. |
| CO15 | Multi-asset annual adaptive DD50/DD75 allocator | **CAUSAL ALLOCATOR PASS / LEGACY FULL-BASKET PROXY FAIL / SUPERSEDED BY CO16** | [`FINAL_REPORT.md`](../../live/state/futures_cfd_equities_adaptive_regime_study/FINAL_REPORT.md), [`SIZING_DECISIONS.csv`](../../live/state/futures_cfd_equities_adaptive_regime_study/SIZING_DECISIONS.csv), [`ACCOUNTING_RECONCILIATION.csv`](../../live/state/futures_cfd_equities_adaptive_regime_study/ACCOUNTING_RECONCILIATION.csv) — annual decisions use only completed prior history and requested/permitted/filled exposure are separate. Fixed primary futures earns $154,090 / 5.7% peak-relative stress DD / N/S 9.44. The original A50/A75 run reached 22 books and failed a proxy that charged maximum complete-basket margin whenever any sleeve traded. CO16 adds synchronized MES/MYM marks and actual-open margin, so the historical liquidation interpretation is withdrawn. $10k remains infeasible; PIT margins and CFD reconciliation remain provisional. |
| CO16 | Frozen futures/CFD/equities allocation extension | **CAUSAL SIZING PASS / 22-BOOK PROXY LIQUIDATION WITHDRAWN / CONTINUE PAPER** | [`SUMMARY.md`](../../live/state/futures_cfd_equities_adaptive_regime_study/allocation_extension/SUMMARY.md), [`MARGIN_FAILURE_RECONSTRUCTION.csv`](../../live/state/futures_cfd_equities_adaptive_regime_study/allocation_extension/MARGIN_FAILURE_RECONSTRUCTION.csv), [`REQUESTED_VS_EXECUTED_EXPOSURE.csv`](../../live/state/futures_cfd_equities_adaptive_regime_study/allocation_extension/REQUESTED_VS_EXECUTED_EXPOSURE.csv) — synchronized MES/MYM canonical audit curves and exact open quantities separate prospective entry capacity from actual-open maintenance. The legacy 22-book proxy fails 2/2 A50/A75 rows; the same exposure on actual-open contracts fails 0/2. A fixed 25% free-equity buffer caps both at 17 books prospectively. Forty-six annual changes defer until flat; requested ≥ permitted ≥ executed throughout. $100k fixed futures: $156,800 / -$16,048 / N/S 9.77; buffered A50/A75 end $650,587 with 30.5% stress DD and no liquidation. $200k leveraged mixes trail all-S3 Retain 0 terminal wealth but improve historical risk-adjusted metrics. PIT margins and US30 CFD accounting remain provisional; no promotion or demo change. The later $100k comparison uses annually rebalanced S3 as the fair passive benchmark; see CO17. |
| CO17 | Date-aligned $100k futures/CFD/S3 portfolio comparison | **FROZEN BOOKS / RESEARCH ONLY / MIX PROVISIONAL** | [`SUMMARY.md`](../../live/state/futures_cfd_equities_adaptive_regime_study/final_100k_comparison/SUMMARY.md), [`COMPARISON.csv`](../../live/state/futures_cfd_equities_adaptive_regime_study/final_100k_comparison/COMPARISON.csv) — every book starts at $100,000 on 2021-03-04 and ends 2025-07-15. Against annually rebalanced S3 ($557,897 / 48.3% / 30.4% / Calmar 1.59), adaptive-DD50 futures baskets are historically competitive. The $50k+$50k mix ends at $741,985 / 58.3% / 20.5% / Calmar 2.84 and is ahead of rebalanced S3 on every reported metric. Retain 0 still has the most terminal wealth. Mix evidence stays provisional pending CFD accounting, point-in-time margins, and forward demo results. |
| CO18 | NAS100 clean-break width-filter 1m-fill broker replay | **PASS / RESEARCH LEAD** | [`a2_clean_break_width/SUMMARY.md`](../../live/state/certified_cfd_fx_basket_study/a2_clean_break_width/SUMMARY.md) — 0 causality violations, 0 fills at/before activation, N/S 7.09 vs unfiltered 6.18. Default-off gate; live clean-break unchanged. |
| CO19 | Frozen shortlist top-basket forward-execution equivalence | **SLEEVE TIMING MOSTLY PASS / PORTFOLIO EQUIVALENCE FAIL / CONTINUE PAPER** | [`SUMMARY.md`](../../live/state/frozen_portfolio_research_shortlists/codex_realism_causality_review_20261220/SUMMARY.md), [`SLEEVE_AUDIT.csv`](../../live/state/frozen_portfolio_research_shortlists/codex_realism_causality_review_20261220/SLEEVE_AUDIT.csv), [`BASKET_SCORECARD.csv`](../../live/state/frozen_portfolio_research_shortlists/codex_realism_causality_review_20261220/BASKET_SCORECARD.csv) — 28 unique sleeves: 9 full timestamp passes, 12 order-timing passes without feature snapshots, 5 scheduled-close tapes need pre-submit/next-pass proof, and MNQ/NAS100 clean-break fail exact parity because completed-close decisions fill at the same close. No early entries, feature-order inversions, or recorded guard violations. Net-only next-open sensitivity is +$178.50 / +$51.10, so clean-break net is not shown to be favorably inflated, but stress is not rebuilt. All 40 basket rows fail forward-result equivalence: retrospective DD50 sizing, no shared-account replay, selection-conditioned holdout, fractional futures scaling, and proxy margin. Ledger `brl_a13e156efe00`. |
| CO20 | XAUUSD MTF entry Pass-1 checkpoint forward equivalence | **ORDER TIMING PASS / AUTOMATION AND STATISTICAL PROMOTION FAIL / CONTINUE RESEARCH** | [`SUMMARY.md`](../../live/state/mtf_entry_research/reviews/realism_value_checkpoint_20261223/SUMMARY.md), [`FINDINGS.csv`](../../live/state/mtf_entry_research/reviews/realism_value_checkpoint_20261223/FINDINGS.csv), [`YEAR_BLOCK_FDR.csv`](../../live/state/mtf_entry_research/reviews/realism_value_checkpoint_20261223/YEAR_BLOCK_FDR.csv) — 21 completed Pass-1 books plus EMA300/SMA200/EMA400: 39,338 fills strictly after activation and EMA400 true-cross parity 716/716, but all feature snapshot tables are empty. No distinct candidate survives year-block sign flips plus BH (minimum q=0.480). `bb_squeeze` trails E0 by $18,689 before 2024; EMA400 leads by only $6,197 before 2024, with most full-sample lift in the selection-conditioned refresh. Forward daemon equivalence fails on unpersisted P75/EMA/opportunity state, positional length-only pattern-cache identity, entry-minute bracket mismatch, synthetic spreads, and omitted financing. EMA400 is a prospective shadow lead only; prior "supersedes" language is an in-sample Engine rank, not promotion. Ledger `brl_8fc33eefb574`. |
| CO21 | Multi-asset Regime Atlas priority pilot | **CAUSAL LABEL PASS / 0 OF 878 DUAL-FDR FINDINGS / DIAGNOSTIC ONLY** | [`SUMMARY.md`](../../live/state/regime_atlas/SUMMARY.md), [`registry`](../../live/state/regime_atlas/REGIME_REGISTRY.csv), [`nulls`](../../live/state/regime_atlas/REGIME_NULLS_FDR.csv) — 16 books, 14,292 campaigns, and 73,382 existing daily close-mark observations. Zero attached-label timestamp violations; missing source history fails closed to `UNKNOWN_NO_PRIOR_LABEL`. Market-state features use D-1 completed bars. Calendar-known labels now extend through the campaign horizon; SPY-session labels beyond the frozen source fail closed to `UNKNOWN`. Entry and exposure attribution are separate; no intraday stress or R is manufactured. No comparison survives both circular-shift and year-block BH q<=0.10. Macro/VIX/breadth labels remain unavailable pending point-in-time sources. No Engine replay, strategy gate, demo, account, sizing or funding change. Ledger `brl_4a21f5bb46b3`; DSR `TRL-REGIME-ATLAS-PILOT-20261223`. |
| CO22 | Regime Atlas four-lead targeted follow-up | **CAUSAL FOLLOW-UP PASS / TWO ENGINE-REPLAY LEADS / TWO WATCHLIST INTERACTIONS** | [`SUMMARY.md`](../../live/state/regime_atlas_lead_followup/SUMMARY.md), [`results`](../../live/state/regime_atlas_lead_followup/ROBUSTNESS_RESULTS.csv), [`verdicts`](../../live/state/regime_atlas_lead_followup/VERDICTS.csv) — 4,486 campaign observations and 23 frozen adjacent definitions with 1,999 circular-shift max-T/year resamples. D-1 ADX/ATR and entry-calendar labels have zero causal violations. MNQ Thursday and NAS100 quarter-start pass campaign/day-cluster family-wise tests, pre-2024, 2024+, year deletion and top-winner deletion; advance only to preregistered Engine replay. Asia ADX is short-specific and lacks cross-book replication; USDJPY ATR is long/recent concentrated. Atlas calendar audit found and corrected 37 stale MNQ post-2026-06-01 weekday labels. No strategy gate, Engine replay, demo, sizing, account or funding change. Final ledger `brl_6c71498e2623`; DSR `TRL-REGIME-ATLAS-LEADS-20261223`. |
| CO23 | Regime Atlas priority matched replay and causal attribution | **CAUSAL/REPLAY PASS / 0 OF 4 PROMOTION GATES PASS / RESEARCH ONLY** | [`SUMMARY.md`](../../live/state/regime_atlas_priority_followups/SUMMARY.md), [`verdicts`](../../live/state/regime_atlas_priority_followups/VERDICTS.csv), [`chart`](../../live/state/regime_atlas_priority_followups/charts/priority_followups.png) — NAS100 matched Engine first-five-quarter sessions retain 93/1166 trades and $3,634 net, with exact retained-unit parity and zero timing violations, but N/S 6.00 trails baseline 6.18. MNQ causal sequence/side/era controls explain only 25–30% of the Thursday-Wednesday gap; adjusted +$296 CI [$27, $578]. Asia ADX side standardization retains $376 of the raw $382 lift, so side composition explains only 1.65%. USDJPY ATR has complete submitted DD30/DD50 initial risk for 1907/1907 campaigns; top-quartile +0.148R fails max-T p=0.120 and year-bootstrap CI [-0.089, 0.402]R. Earlier replay-lead wording is superseded. No gate, strategy, demo, sizing, account or funding change. Ledgers `brl_0d185db04b23`, `brl_bd3f938eda99`, `brl_ce0511e6f388`, `brl_07e8003e27a9`; four DSR trials are `peek_complete`. |
| CO24 | Regime Atlas Asia ADX and MNQ Wednesday frozen Engine study | **CAUSAL ENGINE PASS / ASIA A1 CREDIBLE / MNQ B2 RESEARCH ONLY** | [`SUMMARY.md`](../../live/state/regime_atlas_engine_validation/SUMMARY.md), [`robustness`](../../live/state/regime_atlas_engine_validation/ROBUSTNESS_RESULTS.csv), [`reconciliation`](../../live/state/regime_atlas_engine_validation/KNOWN_ANSWER_RECONCILIATION.csv), [`playbacks`](../../live/state/regime_atlas_engine_validation/playbacks/INDEX.csv) — 13 Engine variants and all feature/order timing checks have zero causality violations. Archived Asia N/S 7.23 is not current-plugin reproducible because its nominal S_3_1_3 tape emitted effective 1/1/5 exits and same-completed-bar EOD fills; corrected causal A0 is 861 / $162,535 / -$24,627 / N/S 6.60. Preregistered A1 short-only D-1 ADX>=25 is 652 / $215,739 / -$22,706 / N/S 9.50, with positive year-block CI, matched/bootstrap BH `q=0.003/0.006`, positive LOYO, and N/S lift in 5/5 bounded frozen trio substitutions. MNQ B0 fee-adjusted known answer passes. B2 shift lifts to N/S 9.01 but week-block CI crosses zero and bootstrap BH `q=0.395`; it remains prospective shadow research. No daemon, demo, funding, incumbent, or automatic promotion change. DSR trials are `peek_complete`. |

---

## Research causality notes

| Item | Status | Artifact / notes |
|---|---|---|
| XAUUSD EMA300 lag Engine M1 | **PASS** | 0 / 1462 fill-after-`live_after_ts` violations. Hub [`live/state/mtf_entry_research/ema300_lag_engine/`](../../live/state/mtf_entry_research/ema300_lag_engine/). Ledger `brl_e09b493fdf1f`. Research only. |
| XAUUSD MA200 / EMA400 lag sensitivity | **PASS ORDER TIMING / NO PROMOTION** | MA200 0 / 1524 and EMA400 0 / 1432 fill-after-`live_after_ts` violations. Hub [`live/state/mtf_entry_research/ema300_lag_sensitivity/`](../../live/state/mtf_entry_research/ema300_lag_sensitivity/). Ledger `brl_ba162e6da467`. EMA400 is the in-sample Engine ranking lead only; CO20 finds no year-block/FDR pass and no restart-safe forward implementation. |
| Futures hourly P75 M1 E0 vs EMA300 lag | **PASS** | All 12 books 0 causality violations. Hub [`live/state/mtf_entry_research/ema300_lag_futures/`](../../live/state/mtf_entry_research/ema300_lag_futures/). Ledger `brl_69b8ba80face`. Research only. Lift 5 / 6. |
| XAUUSD Donchian Engine M1 | **PASS** | 0 / 1692 fill-after-`live_after_ts` violations. Hub [`live/state/mtf_entry_research/donchian_engine/`](../../live/state/mtf_entry_research/donchian_engine/). Ledger `brl_27c77aa91cce`. Research only. Matches Pass-1 846 / $123,849 / N/S 3.08. |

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
