# Live Runtime CHANGE_LOG

## 2026-12-16 — Canonical fixed V2B cross-market replay and OR-width replication

- **Implementation promoted:** `v2b_scaleout` now preserves both initial OCO directions' sizing, closes/advances state on a full-position TP1, applies explicit `reverse` versus `stop_after_tp1` policy, and defaults EOD callbacks to a causal market order filled on the next broker pass. Added two regression tests; the 14 canonical states have zero early entries, causality violations, or engine errors.
- **Causal data path:** Added `causal_preopen_futures_tape.py`, freezing each outright from volume known by 09:29:59 ET, and `v2b_fixed_cross_market_or_width.py` with complete 390-minute sessions plus the actual 16:00 bar, instrument tick/spread, one-tick slippage, $1.50 per closed unit, exact one-minute MTM, and recovery-only analysis/finalization modes.
- **Economics:** Plain full-sample survivors are NQ `S_1_0_0` N/S `1.24`, NQ `S_0_1_0` `4.09`, and marginal YM `S_0_1_0` `0.03`; ES, MES, MYM, and YM TP1 are negative. Prior-opposed remains strong in-sample: MNQ `S_1_1_3` `7.42`, NQ `11.53`, YM `S_0_5_0` `10.80`, MYM `8.42`.
- **Filter/refresh verdict:** `or_norm` raises NQ/MNQ prior-opposed N/S to `16.04 / 15.31` and NQ plain to `2.32 / 5.94`, but all 14 preregistered promotion gates fail because the unfiltered post-2026-03-06 sleeve is negative or MYM lacks refresh coverage. Only NQ/MNQ prior-opposed circular-shift BH q passes (`0.016`); matched q is `0.067 / 0.076`. No strategy or filter promotion. Hub: `live/state/v2b_fixed_cross_market_or_width/`.

## 2026-12-16 — MNQ plain v2b inherited OR-width filter and strategy-build preflight

- **Causal filter study:** Applied the inherited NQ prior-opposed `or_norm` gate to repaired MNQ plain `S_1_0_0` and `S_0_1_0` states. The rule is a trailing 60-session percentile of the completed 15-minute OR, not ATR normalization; it is available at 09:45 and filters the session before either OCO side can arm.
- **Historical result:** N/S improves `0.34 -> 4.71` (TP1) and `0.38 -> 5.32` (TP2). Both survive 5,000 year-month matched-exposure nulls, circular timing shifts, and BH correction (`q <= 0.006`). Stress was rebuilt on the one-minute tape rather than inferred from filtered closed trades.
- **Promotion result:** The pre-registered test fails because the frozen post-2026-03-06 sleeve remains negative (`-$488 / -$546`). The gate avoids over 92% of the base refresh loss but is classified as a historical risk throttle, not current alpha. No production/demo configuration changed.
- **Reusable controls:** Added `live/mnq_v2b_plain_or_width_filter.py`, `potions-strategy-build-preflight`, and OR-filter known-answer checks in `potions-v2b-family-validator`. `Platform.md` now requires calculation/label parity, explicit feature availability, causal contract selection, complete sessions, frozen refresh, matched-exposure and shift nulls, FDR, and fail-closed treatment of negative-refresh filters. Hub: `live/state/mnq_v2b_plain_or_width_filter/`.

## 2026-12-16 — MNQ plain v2b target/state/EOD/roll follow-up

- **Definitions recovered:** `S_1_0_0` is TP1-only at 1R and remains the documented start-small plumbing shape; `S_0_1_0` is TP2-only at 2R. The old OCO overwrite is therefore an asymmetric implementation of a TP2-labeled row, not proof that TP1 is invalid.
- **Isolated Engine ablation:** On 1,063 complete sessions with one-tick slip and $1.50/unit, explicit TP2 is `$4,721 / -$12,393 / N/S 0.38 / PF 1.03`; explicit TP1 is `$2,858 / -$9,584 / 0.30 / PF 1.02`. Ending the campaign after a TP1 win improves stress efficiency to `0.34` but changes net by only `+$5.75`.
- **EOD and roll narrowed:** A scheduled 15:59-close proxy versus causal 16:00 changes TP2 by `+$145` (`0.38 -> 0.39`); a valid 16:10 exit is `0.36`. Full-day roll differs from pre-open on 8/1,063 sessions and changes TP1 net by `-$1`. These remain implementation-contract concerns, not material edge sources.
- **Refresh verdict:** Through 2026-03-06, causal/full-session TP1 and TP2 earn `+$10.5k / +$13.7k`; later data loses `-$7.7k / -$8.9k`. Keep TP1 only as an engineering rehearsal specification; no paper/demo promotion. Hub `live/state/mnq_v2b_plain_ablation_review/`; ten broker-ledger rows, zero early fills, zero engine errors.

## 2026-12-16 — MNQ plain v2b `S_0_1_0` implementation/viability audit

- **Baseline invalidated:** The initial two-direction OCO shares a trade id and overwrites direction sizing, so 585 long fills in the published TP2-only replay used TP1 while shorts used TP2. A full-position TP1 also fails to close/advance plugin state. Production code was not changed in this review.
- **Causality/realism:** The legacy replay submits a market-close only after the completed 15:59 bar and fills at that same close, selects the current contract with future full-day volume, and extends 37 incomplete RTH sessions to 15:59. A review-only harness corrects sizing, freezes contract choice at 09:30, moves EOD fill to the next minute, and separately excludes incomplete sessions.
- **Result/stance:** Corrected causal baseline: 1,650 trades, `$7,824 / -$11,920 / N/S 0.66`, PF `1.05`, with 2026 `-$4,481`; full-session-only N/S `0.59`; 4-tick friction N/S `0.29`. **Reject for paper/demo** despite positive aggregate net. Hub: `live/state/mnq_v2b_plain_s010_viability_review/`; broker ledger `brl_c23cd90fc2d7` through `brl_302d2510127b`.

## 2026-12-15/16 — Prior-opposed ES/MES + lean sizing + plain v2b HP broker validate

- **ES/MES prior-opposed:** Fetched/extended front 1m CSVs; completed-hour ST+PMC gate tapes; resting-limit `S_1_1_3` hubs banked (`es_v2b_prior_opposed_stpmc_resting_limit`, `mes_v2b_prior_opposed_stpmc_resting_limit`). Lean Asia-style sizing sweeps on all six index futures; promote seed stays **`S_1_1_3`**; best-N/S attribution books charted weekly (MNQ `S_3_1_1`, NQ `S_3_1_3`, YM/ES/MES `S_0_5_0`, MYM `S_5_0_0`) under `live/state/prior_opposed_best_ns_weekly_charts/`.
- **Plain ungated v2b HP:** Causal condition dumps on `S_1_1_0`; tape overlays overstated lift. Broker-like Engine+PaperBroker validation (merged hub `plain_v2b_1_1_0_hp_overlay_broker_validate_merged`): trailing/streak filters **reject**; YM/MYM `week_of_month_2` and NQ/MNQ `pack_retest_OR_nfp` survive on ΔN/S; ES `prior_close_near_ma50` modest. MNQ `S_0_1_0` HP screen: **all overlays lose** to ungated baseline — reject.
- **Docs:** STRATEGY_TRACKER callout + delayed-arming/ES notes refreshed. No Engine fill-semantics change; no new funded demo from this pass.

## 2026-12-11 — Futures Hourly ST+PMC 1h-Only Rows Marked INVALIDATED (Left-Label Lookahead)

- Marked the futures hourly ST+PMC 1h-only (`use_1m=False`) rows in `STRATEGY_TRACKER.md` and `data/docs/AUDIT_TRACKER.md` (`CO7`) as **INVALIDATED** — **MNQ `sl25_tp75_3r` (4.44)**, **NQ `sl25_tp75_3r` (5.87)**, **YM `ma_bull_prior_only` (5.57)**, **YM `sl40_tp120_3r` (4.90)**, **MYM `base_1x_50sl_150tp` (4.43)**, and the `2026-11-15` MNQ gate-tape rerun (`brl_af9d52fc8918`, N/S `9.23`).
- Ledger completed-hour 1m-fill reruns (`_replay_hourly_with_1m`, `2026-08-23`) already showed the family collapses without left-label lookahead: NQ `sl25_tp75_3r` `5.87 → −0.09` (`brl_3c9cbd87d89e`), YM `sl25_tp75_3r` `−0.77` (`brl_df5d92beedc9`), and `sl50_tp150_3r_1mfill` MNQ `0.41` / NQ `0.47` / MYM `−0.67` / YM `−0.76` (`brl_5abbadcc62fc`). Do not cite or allocate to these rows unless re-verified on the completed-hour 1m-fill path.

## 2026-12-11 — `weekly_p75_5m` Plugin Bug Fix (`_flatten_all`), 24h Globex `LADDER_BE1R` Breakthrough, & Causal HP Filters

- **Critical Bug Fix (`live/strategies/weekly_p75_5m.py`):** Fixed `CancelIntent(order_id=o.order_id)` → `CancelIntent(broker_order_id=o.broker_order_id)` on `context.strategy_open_orders` in `_flatten_all()` and `on_fill()` (`move_to_be`), and aligned `_update_st()` ATR warmup (`atr_len - 1` bars `NaN`) with `compute_supertrend`. Eliminated all 46,367 `engine_error` alerts that previously prevented Friday `15:50` EOW flattening and caused multi-week accidental holds.
- **Clean Fixed RTH Baseline (`curr_week_first`, `LONG_only ALL_3_6R`, `0` errors):** NQ `$545,565 / −$340,508 / N/S 1.60` (1,374 tr), MNQ `$6,901 / −$29,822 / N/S 0.23` (439 tr), MYM `−$2,643`, MES `−$4,411`. Re-ran full basket suite, Phase 0–3 Engine audit, Packs A–F visual chart pack (`live/state/weekly_p75_5m_engine_audit/charts/`), and all no-SuperTrend trade charts (`689` NQ weeks, `215` MNQ weeks).
- **4 Experiments & Updated Exit Sweep (`live/state/weekly_p75_5m_four_experiments/`, `live/state/weekly_p75_5m_exit_sweep_updated/`):** Switching from RTH-only to **24h Globex (`Asia + London + NY`)** with **`LADDER_BE1R`** (`1R / 3R / EOW, BE@1R`) was the clear standout on fixed `Engine + PaperBroker` (`0` errors): **MNQ** `826 tr | $37,273 / −$6,122 / N/S 6.09 | PF 1.25`, **NQ** `3,042 tr | $506,665 / −$126,265 / N/S 4.01 | PF 1.19`.
- **Engine-Verified Strictly Causal HP Filters (`live/state/weekly_p75_5m_exit_sweep_updated/engine_causal_filters/`):**
  - **MNQ `Tue–Thu only`:** `524 tr` (−37%) | **`$41,792 / −$5,513 / N/S 7.58 | PF 1.45`** (`0` errors).
  - **MNQ `Skip Friday` (`Mon–Thu`):** `747 tr` | **`$37,677 / −$5,812 / N/S 6.48 | PF 1.28`** (`0` errors).
  - **NQ `Skip Friday` (`Mon–Thu`):** `2,801 tr` | **`$568,968 / −$89,018 / N/S 6.39 | PF 1.24`** (`0` errors).
  - **NQ `Tue–Thu only`:** `1,826 tr` (−40%) | **`$386,000 / −$68,272 / N/S 5.65 | PF 1.23`** (`0` errors).
- **MNQ 24h Trade Charts:** Generated all `246` traded-week PNGs (`826` trades, no SuperTrend lines) in `live/state/weekly_p75_5m_exit_sweep_updated/mnq_globex_24h_ladder_be1r_charts/`.
- **NAS100 OANDA CFD Full Broker-Like Study (`live/state/weekly_p75_5m_nas100_cfd/`, `0` errors, realistic `1.0pt`/`1.5pt` half-spread):** Profitable across all 5 Engine+PaperBroker variants (`2016-11..2025-10`, `618,968` 5m 24h bars): `GLOBEX_24H_BE1R_SKIP_FRI` (`1,344 tr | $18,620 / −$3,637 / N/S 5.12 | PF 1.20`), `GLOBEX_24H_LADDER_BE1R` (`1,470 tr | $16,276 / −$3,869 / N/S 4.21`), `GLOBEX_24H_BE1R_TUE_THU` (`890 tr | $13,331 / −$3,549 / N/S 3.76`), `GLOBEX_24H_ALL_3_6R` (`1,630 tr | $32,774 / −$8,894 / N/S 3.69`). Unit-allocation sweep showed runner-weighted sizing dominates (`S_0_0_1` runner-only **N/S 6.24**, `S_1_1_2` **N/S 4.94** vs `S_1_0_0` 1R-only negative `−0.66`). Rendered all `443` traded-week PNGs (`trade_charts_globex_24h_ladder_be1r/`).

## 2026-12-10 — Daily P75 Range V2B (cross-asset) & Weekly 5m P75 Range Breakout (`weekly_p75_5m` plugin, both sources)

- **Daily P75 Range V2B (`daily_p75_range_v2b` StrategyPlugin, Engine+PaperBroker):** Causal expanding P75 (`min_legs=10`) across 16 markets (Databento & OANDA v20 through `2026-12-08`). Top books: `es_apr_dec_S_2R` (N/S **11.60**, PF 5.86, 14/15 yrs), `nq_all_year_S_1_2_2` (N/S **7.83**, PF 5.79), `xagusd_apr_dec_S_1_2_2` (N/S **7.81**, PF 5.40), `mes_apr_dec_S_2R` (N/S **7.64**, 7/7 yrs), `spx500_all_year_S_1_1_1` (N/S **6.20**), `xauusd_all_year_S_3R` (N/S **5.24**), `gbpusd_apr_dec_S_0_1_0` (N/S **4.23**). Summary: `live/state/daily_p75_range_v2b_cross_asset_summary.md`.
- **Weekly 5m P75 Range Breakout (`weekly_p75_5m` StrategyPlugin, Engine+PaperBroker + 7-market basket):** Registered `live/strategies/weekly_p75_5m.py` supporting both `prev_week_last` and `curr_week_first` range sources. **14/14 Engine+PaperBroker runs are net positive** (`LONG_only ALL_3_6R`): NQ `curr_week_first` (**$1,199,910 / −$218,362 / N/S 5.50**, 670 trades), SPX500 `prev_week_last` (**N/S 3.39**, 312 trades), NQ `prev_week_last` (**$758,092 / −$227,858 / N/S 3.33**, 436 trades), MNQ `curr_week_first` (**$66,839 / −$21,863 / N/S 3.06**, 244 trades), MNQ `prev_week_last` (**$57,460 / −$20,162 / N/S 2.85**, 121 trades), YM both sources (**N/S 1.49–1.50**), ES/MES `prev_week_last` (**N/S 0.88–0.90**), MYM `curr_week_first` (**N/S 0.58**). With `skip_1030_1200` filter on the full basket sweep: NQ `prev_week_last` reaches **N/S 6.72** (`$714,742`, PF 1.47, 15/17 yrs) and MNQ reaches **N/S 4.80** (`$37,586`, PF 1.40, 5/6 yrs).
- **Charts & Skill:** Generated 164 MNQ traded-week charts w/ TP1/TP2 (`live/state/weekly_last_p75_5m/mnq_traded_week_charts/`) + 463 NQ `ALL_3_6R` traded-week charts (`live/state/weekly_p75_5m_broker/nq_all_3_6r_charts/`, 50 stratified random PNGs emailed). Added reusable skill `.cursor/skills/potions-weekly-p75-5m/SKILL.md`. Hub: `live/state/weekly_p75_5m_broker/SUMMARY.md`.

## 2026-12-08 — v2b equity-overlay robustness and causality

- Frozen-tape robustness for MNQ/NQ plain-OCO `S_1_0_0` and `S_1_1_3`: 5,000 matched-exposure, 2,000 calendar-shift, 2,000 best-of-five, and 2,000 same-day-order permutations per applicable case. No broker replay or runtime change.
- Original breadth uses a future-dependent full-sample coverage universe. The backward-only PIT-membership / available-price replacement has 0/8,583 D-1 timing violations and positive ΔN/S in 4/4 books, but matched/shift BH `q<=0.10` pass in 0/4. Historical constituent-price coverage is incomplete (71.4% minimum / 83.8% median on feature dates).
- NQ `S_1_0_0` low-vol headline does not survive matched exposure (ΔN/S +3.03, matched p=0.5189; shift p=0.0530; selection-aware p=0.0640). No overlay promotion. Hub `live/state/v2b_equity_overlay_hp/robustness_20261208/`; DSR `TRL-2026-00210` through `TRL-2026-00214`.

## 2026-12-04 — Opening-range second break, 1_0_1 runner (research)

- Path study of a second break after a failed 15-minute NY opening range. TP1 before the other side is 35–43%. Tracked cell is MNQ b2, stop at the boundary, half-range stop: 718 trades, $5,088, stress −$2,056, N/S 2.47. Hub `live/state/orb_second_break/`.
- 1_0_1 follow-up (TRL-2026-00209, not independent): one contract at TP1, one runner to kR or the close. MNQ k=3 is $8,210 / −$4,348 / N/S 1.89. Win rate stays 39.6% at every runner length. December is the only condition that lifts win rate on both MNQ and NQ. Diagnostic, not a filter. Hub `live/state/orb_second_break/runner_1_0_1/`. No live size change.

## 2026-12-03 — NQ prior-opposed dip ladder (broker-like, research)

- `v2b_scaleout` optional `dip_ladder`: rest a same-size add at 1/4 of the initial stop, a double-size add at 1/2, and move the protective stop to 3/4. Off unless the replay flag is set.
- PaperBroker fills a `dip_add` limit before the stop on a bar that trades through both. Other books keep stop-then-limit. Noted in Platform.md.
- NQ resting-limit `S_1_1_3` + runner, 2021-03-04 on: **$3,582,888** net, stress **−$186,983**, N/S **19.16**, **0** causal violations. Unladdered book **19.55**. Research only, not a live size change. Hub `live/state/nq_v2b_prior_opposed_dip_ladder/`.

## 2026-11-25 — Rare SMA150 always 20% of capital uncapped broker

- All rare campaigns; each sized to OR-width risk ≈ 20% of running capital; no qty/annual caps.
- MNQ: WR **93.3%**, PF **46.1**, $20k→$45.9k (0/15 trades ≥+20% capital step). NQ: WR **76.0%**, PF **6.69**, $200k→$1.46M (1/50 ≥+20% step). Hub `always_20pct_of_capital_broker/`.

## 2026-11-25 — Rare SMA150 annual 20% ladder broker-like (TRL-2026-00206)

- Engine+PaperBroker follow-up of sign-only `TRL-2026-00205`: OR-width stop-risk sizing for first/second-of-year rare sessions.
- MNQ $20k→$32.5k (binary $65.9k); NQ $200k→$1.69M (binary $5.71M). Median broker net/stake **0.28**. Fantasy path not recoverable. Hub `live/state/rare_prior_session_sma150_retest_prior_opposed/annual_two_trade_20pct_broker/`.

## 2026-11-24 — NQ Monday OR + monthly ORB vs MNQ compare

- NQ Phase-1 Monday OR (2010→, 27 cells): winner **`M3_S3_R2` N/S 5.36** (same size as MNQ). MNQ filter transfer Jul/Oct+Tue → NQ **N/S 6.42**. Monthly ORB OCO best NQ **0.84** (reject) vs MNQ **1.27** (retain). Compare hub `live/state/nq_mnq_orb_compare/`. No new live/demo promote.
- Deep-check now normalizes audit equity `*_points` → USD (fixes recovery=0 / yearly KeyError).

## 2026-11-24 — MNQ Monday OR M3_S3_R2 optimized deep-check

- Added plugin `skip_entry_weekdays` on `monday_or_breakout`.
- Best fit: **M3_S3_R2 + skip Jul/Oct + skip Tuesday**. Broker replay N/S **2.99 → 4.54** (net $56k→$57k, stress −$19k→−$13k). Hub `live/state/mnq_monday_or_m3_s3_r2_optimized/` with FILTERS.md, deep-check, win/loss charts.

## 2026-11-24 — MNQ monthly ORB + Monday OR broker research

- Databento MNQ 1m/daily extended through 2026-11-23 (`mnq_1m_latest.csv`, `mnq_daily_latest.csv`).
- Monthly ORB variant sweep (OCO+FBO): best **OCO S_1_1_1** N/S **1.27** ($50k / −$40k); all FBO cells negative. Hub `live/state/mnq_monthly_orb_variant_sweep_broker/`. Strong months Jun/Apr/May/Jul; weak Oct/Jan/Aug.
- Monday OR Phase-1 27-cell sweep on RTH 15m: best **M3_S3_R2** N/S **2.99** ($56k / −$19k). Hub `live/state/mnq_monday_or_sizing_sweep_broker/`. Strong Apr/Aug/Jun; weak Oct/Jul; Thu/Fri entries best; week-1 best.

## 2026-11-19 — harden noon adherence against OANDA timeouts

- Noon cron CRASHed on `V20Timeout` in `broker_flat` (2s poll). Raised to 15s with retries; headless health no longer aborts the live↔plugin reconcile.

## 2026-11-17 — Gmail auth + daily adherence cron

- Re-authed Gmail OAuth (`.gmail_token.json`); restarted `scripts/gmail_prompt_agent_poll.sh --daemon`.
- Installed weekday America/New_York crons via `scripts/daily_adherence.sh --install-cron`: noon mechanical Resend, 16:00 ET Cursor-agent composed email.
- Today's 16:43 adherence: NAS MATCH 0/0, Asia FUZZY 1/1, Monday OR MATCH 1/1. Report `live/state/_oanda_live_sim_reconcile/ADHERENCE_HEADLESS_20261117_1643.md`.

## 2026-11-15 — MNQ prior-opposed refresh + investor report

- MNQ 1m extended 2026-03-04..2026-11-13 from Databento (new files `mnq/raw/mnq_1m_20210304_20261114.csv`, `mnq/mnq_daily_through_20261114.csv`; canonical inputs untouched). ST gate + resting-limit `S_1_1_3` rebuilt: **493** trades, **$127,153**, stress **−$13,551**, N/S **9.38** (was 18.44). Overlap through 2026-03-03: 412/416 sessions exact ($128,346 vs $128,360). Since March: 64 campaigns, −$1,194. Hub `live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114/`.
- Investor report (MNQ candidate status, $50k-per-start-year scenarios, NQ CTA minimum, 2-month equal-risk comparison vs OANDA live): `live/state/mnq_po_investor_report_20261115/REPORT.md`. Flag: NAS clean-break live 2-month DD −$16.0k exceeds research worst at cap 30 (−$15.3k).

## 2026-11-15 — NQ prior-opposed update through 2026-11-13 + OANDA adherence

- **Data:** Databento GLBX.MDP3 `NQ.FUT` ohlcv-1m from 2026-10-12..2026-11-15 (~$0.18), front-month CSV appended (no canonical DBN overwrite). New days **29**; 1m through **2026-11-13 21:59Z**. Degraded-quality warnings on 2026-11-01 and 2026-11-08 (no campaigns those days).
- **ST gate + prior-opposed resting-limit `S_1_1_3` rebuilt.** Full book: **496** trades, **$1,343,075** net, stress **−$125,992**, N/S **10.66** (was 484 / $1,266,970 / 10.06 through 2026-10-11). Stress trough unchanged.
- **Incremental (after 2026-10-11):** **12** campaigns, **+$76,105**, WR 58.3%. Hub `live/state/nq_v2b_prior_opposed_stpmc_resting_limit_through_20261114/INCREMENTAL.md`. Frozen 19.40 baseline not replaced.
- **OANDA adherence (since 2026-11-11):** NAS FUZZY 1/1 (safety stop REDUCE_ONLY proven Nov 12); Asia MISMATCH = same-bar oco reverse (known); Monday MATCH. Report `ADHERENCE_HEADLESS_20261115_1436.md`.

## 2026-11-10 — NAS100 clean-break: broker safety stop at OR low (live)

- **What.** New plugin flag `pyramid_safety_stop` (`live/strategies/v2b_clean_break.py`), on for the `-003` book.
  - On entry fill, a reduce-only sell stop rests at the OR low for the full position.
  - It is resized on each add.
  - When the trail arms, the BE trail stop replaces it.
  - Every exit cancels it: close-back, failed or ambiguous clean close, the 2R target, trail stop, EOD, and prior-session flatten.
- **Broker guarantee.** The OANDA adapter now sends this plugin's reduce-only orders (reason prefix `v2b_clean_break_`) with `positionFill: REDUCE_ONLY`. That covers the safety stop, trail stop and 2R target. If the position is already gone when one triggers (for example, the daemon is down after a target fill), OANDA cancels it instead of opening a short. Other books are unchanged.
- **A/B.** Frozen 5m-signal / 1m-fill validation, cap 3 research units = 30 live lots. N/S 6.18 → 6.17, same 1,166 trades, same DD. The stop fired on 13 campaigns (1.1%), net −23.5 research points over 9 years. Hub `live/state/nas100_clean_break_safety_stop_20261110/`.
- **Reconciler.** Clean-break entry match window is 4 minutes (stop fills inside the 5m bar; the replay stamps the bar start).
- **Deploy.** `demo-restart` 16:14 NY while flat. pid 2067164 → 211459. Singleton audit clean.
- Daemon watchdog: `safety_stop` and `trail_stop` count as protective stop roles. Tests: `test_v2b_clean_break_safety_stop_rests_at_or_low_and_closes_with_position`, `test_oanda_clean_break_exits_use_reduce_only_position_fill`.

## 2026-11-06 — Asia-range USDJPY follow-ups (research only, no live change)

- **OCO long TP sizing.** Long TPs come through as 1 unit, so OCO longs are effectively runner-only. The "fix" was rejected and reverted:

  | Long ladder | Net | N/S |
  |---|---:|---:|
  | 0/0/7 | $191k | 7.76 |
  | 1/1/5 | | 7.23 |
  | 3/1/3 | | 6.72 |

  Live already trades the best variant, so there was no restart. Hub `live/state/asia_tp_sizing_fix_20261106/`.
- **Next-day retrace toward the prior stop (diagnostic).** After winning days, price touches the prior stop by the next London close 23–24% of the time, against 29–32% for a same-distance continuation. Driver `live/asia_next_day_sl_retrace.py`.
- **Carry a winning 11:59 close to day 2 and add 3.5/7 lots at 50% retrace: REJECT.** Live-book N/S drops from 7.76 to 3.8–5.2. Driver `live/asia_carry_add_day2.py`.
- **Standalone overnight carry sleeve: RESEARCH ONLY, parked.**
  - Rule: first signal day of a streak, regime days only, 11:59 close outside the Asia range, hold to the next 11:59, stop at the opposite side of the range.
  - N/S: 3.66 in-sample, 1.40 out-of-sample 2003–14 (≈ always-long drift).
  - Not a great edge: no demo, no plugin.
  - Driver `live/asia_overnight_carry_sleeve.py`.
- Ledger rows: `brl_fe2cea13a5c1`, `brl_5e034fdab35d`, `brl_8ed438a78276`.

## 2026-11-05 — One runner per strategy (demo singleton)

- New `live/demo/singleton.py`: `claim_runtime()` takes three `fcntl.flock` locks held for the life of the process:
  - output folder: `<run>/daemon.lock`
  - strategy: `live/demo/.locks/strategy/<sid>.lock`
  - OANDA route: `live/demo/.locks/route/<account>__<INSTR>.lock`

  A second copy exits 3 with `REFUSING start`. Locks free on any exit, including SIGKILL. A refused `--daemon` child restores the holder's pidfile.
- OANDA ownership registry `live/demo/oanda_account_ownership.json` (account → instrument → strategy_id). A runner that isn't the listed owner refuses to start.
- All 35 demo entrypoints call `claim_runtime` before state, bootstrap or runner construction. `live/tests/test_demo_singleton.py` AST-enforces this for every new runner.
- CLI:
  - Any `demo-*` with `--output-root` takes the folder lock, and `--daemon` probes it.
  - `demo-restart <book> [--not-before HH:MM --when-flat --email]` is now the only sanctioned restart.
  - `demo-singleton-audit` flags DUPLICATE_OUTPUT / DUPLICATE_STRATEGY / DUPLICATE_ROUTE / UNLOCKED / WRONG_OWNER, with a Resend alarm at most once per hour per signature.
- In-daemon watchdog (every 5 min) alarms on a replaced lock file or a sibling runner. Cron `*/5` runs `scripts/demo_singleton_audit.sh`.
- Rollout:
  - NAS clean-break restarted as pid 2067164 and Monday OR as pid 2067559. Both were flat and hold all three locks.
  - Asia-range restart is deferred to 12:05 NY, once account `-004` is flat.
  - Live refusals proven against NAS: same folder, same folder with `--daemon`, other folder with the same strategy, wrong account.

## 2026-11-05 — Duplicate OANDA daemons fixed (NAS clean-break, Asia-range)

- NAS100 clean-break ran two daemons on one state dir / `-003` since the Nov 2 16:59 restart (orphan pid 203890 from Sep 22 + pid 1580741). Nov 4: the evaluating process saw qty 0, so the 09:50 `close_back_into_range` and 15:55 EOD exits never sent; at 00:05 both sent `eod_close` → long closed −$5,587 and a stray short 10 opened (closed manually, OANDA tx 301, −$673). Sim on the same bars: −$688. Other days since Oct 30 match (entries 4/4).
- Cause: `_remove_pidfile` deleted the pidfile even when another live pid owned it, so the failed 16:56 restart let the next spawn pass its alive-check. Asia-range had the same duplicate (pid 659107 old code + 1578721), no harm yet.
- Fix: `acquire_instance_lock()` (flock `<output_root>/daemon.lock`) in the shared v2b loop and the NAS clean-break, Asia-range, Monday OR runners; second runner exits 3 with `REFUSING start`. `_remove_pidfile` only removes its own pid. Test `live/tests/test_demo_instance_lock.py`. Restarted single daemons: NAS pid 2042476, Asia pid 2042569 (both reconciled flat). Report `live/state/_oanda_live_sim_reconcile/ADHERENCE_NAS100_20261105.md`.

## 2026-11-02 — Asia roll-50 repaired; NAS cap 30; rejection/frozen alarms; conservative targets

- Accounts `-003` and `-004` were verified flat twice (0 trades, 0 pending orders, margin used 0) before restart. Asia shadow was backed up, then rebuilt from stored 1m bars and injected Asia ranges for Sep 3–Nov 2: 41 sessions evaluated, 38 campaigns appended, 3 valid no-campaign sessions. Book `107 → 145`; current roll-50 WR 56%, PF 1.142, gate open.
- Asia now advances taken and skipped days through the same unfiltered candle simulation. Session-keyed observations are idempotent. A frozen count, missing OR after deadline, campaign simulation failure on a broker-fill day, or append exception emits a **hard Resend alarm** and an audit event.
- NAS practice is entry/add 10 with a hard max of 30 (was 40). Any OANDA reject response now generates an immediate Resend alarm; `INSUFFICIENT_MARGIN` is marked `HARD ALARM`. Duplicate alerts are suppressed by broker transaction id.
- Resting reduce-only targets now fill at their limit after a quote-side touch; completed bar-close price improvement was removed. Official 2,277-session 1m-fill validation was regenerated on the deployment cap: net $9,449.35, stress DD −$1,528.40, PF 1.3980, N/S 6.1825, max units 3, zero causality/timing violations. Public Index Momentum was regenerated at 10×: end equity $194,493.50, closed DD −$14,283.50.
- Both daemons restarted flat and reconciled. Asia pid `1578721`; NAS pid `1580741`. NAS launcher now resolves config paths and loads `live/demo/.env`, closing a restart-only missing-token loop found during this deployment. Audit: `live/state/_oanda_live_sim_reconcile/REMEDIATION_20261102.md`; ledger `brl_deceeccb4893` plus official validation `brl_01a3ca332c8f`.

## 2026-10-30 — OANDA books health/adherence; drawdown context; clean-break vs v2b

- Health OK on all 3 books; 0 causality violations. Adherence: Monday OR 9/9 exact (tick 40/40), Asia-range 6/6 within 2m since Oct 22 (tick 124/124, identical P&L), NAS100 clean-break 14/14 same 5m bar (tick 34/34). No code or config change.
- Drawdowns are within research distribution: Asia (−$15.9k realized from Sep 28 peak) ≈ 5.5% of unfiltered 40-campaign windows; clean-break rolling-22 net ≈ 7th pct; Monday OR ≈ 32nd pct. Asia live vs tick replay gap since Sep 3 is the Sep 3 7-unit stub (+$6.9k missed); otherwise live ≈ $1.9k better than replay.
- Clean-break vs `v2b_scaleout` (stop at opposite OR side), same harness: N/S research 6.20 vs 0.90 (long-only 2.12); NQ 2025-10→2026-10 1.15 vs −0.47 (−0.17); demo bars −0.58 vs −0.66 (+0.07). Keep clean-break. Hub `live/state/nas100_clean_break_vs_v2b_20261030/`; report `live/state/_oanda_live_sim_reconcile/ADHERENCE_20261030.md`.

## 2026-10-22 — Live adherence; USDJPY Asia-range duplicate 1m bars fixed

- Adherence on the 3 live OANDA books (live fills vs plugin replay on stored bars + tick-fed parity). USDJPY Monday OR 8/8 exact, tick 36/36. NAS100 clean-break 10/10 in the same 5m signal bar, exits identical, tick 34/34 (tick archive Jul 24–Aug 19 only). USDJPY Asia-range 20/24 within 2m; Sep 25 / Oct 6 / Oct 15 same price, earlier bid/ask trigger than mid bars; Oct 1 extra live stop-and-reverse (same-bar, causal); tick 113/113. No config drift. Report `live/state/_oanda_live_sim_reconcile/ADHERENCE_20261022.md`.
- Asia-range runner wrote every 1m bar twice (`store.append_bar` + Engine `persist_bars=True`), 67,608 duplicate rows since 2026-08-11; trading unaffected. Removed the explicit append; skip-day candle-sim reader skips repeated timestamps. Reconciler `_load_bars` dedups by ts. Daemon restarted flat on `-004` with `--oanda-config …/usdjpy_asia_range_004.json` (README launch line updated; without it the CLI uses shared `-001`).
- Asia-range `shadow defer` now logs once per session and rechecks every 300s (was every post-EOD tick, re-reading `fills.csv` each time). Removed 1,431,239 repeated defer lines from `PROGRESS.log`, `run.log`, and `campaign_parity.csv` (first per session kept; originals in `log_archive/*.pre_cleanup_20261022.gz`). Daemon restarted flat on `-004` (pid 659107); stream reconnected after the 17:00 NY rollover.
- Asia-range shadow roll50 gate has been frozen open since the 2026-09-02 `last100_clear_roll50` reseed: take days wait on a `unit_trades.csv` the daemon never writes. Counterfactual: gate would have sat out 14 of 15 sessions from Oct 2 (live −$1,453 on those). Operator decision: leave frozen; no shadow change or backfill.


## 2026-10-13 — NQ prior-opposed overlap check, and 6J London v2b

- Reconciled the 2026-10-11 NQ resting-limit prior-opposed tape to the previous hub. 426/439 old campaigns match exactly. Through 2026-03-05, net $1,330,838 and stress −$68,610 (N/S 19.40). The N/S 10.06 headline is 51 later campaigns, net −$63,868, with the stress trough on 2026-08-05.
- 6J London v2b `S_1_1_3` (2015-01-02, OR 03:00–03:15 NY): ungated N/S −0.99 (−$257,856 / −$259,235, 2,162 trades). Prior-opposed on the 6J ST 25/75 resting-limit gate: N/S −0.99 (−$22,199 / −$22,468, 207 trades). Research reject. No demo.
- Hubs: `live/state/6j_v2b_london_ungated_S_1_1_3/`, `live/state/6j_v2b_london_prior_opposed_S_1_1_3/`. Ledger `brl_309e6f116bcc`, `brl_1579aff1ac35`.

## 2026-10-12 — NQ prior-opposed through 2026-10-11, and 6J on the USDJPY books

- Front-month 1m from the new DBN v3 batches, read with `.venv-dbn` and written as CSV for the Python 3.8 replays. NQ daily keeps the official file through 2026-03-08 and adds 1m session days through 2026-10-11.
- Rebuilt NQ hourly ST+PMC `sl25_tp75_3r` ($175,001 / −$17,236 / N/S 10.15), then prior-opposed resting-limit `S_1_1_3`: **484** trades, **$1,266,970** net, stress **−$125,992**, N/S **10.06**, **0** causality violations. Last fill 2026-10-08. Frozen 19.40 baseline is not replaced.
- 6J (CME yen, tick 0.0000005): Monday OR `M2_S3_R1` N/S −0.74, Asia-range `S_3_1_3` −0.97, monthly FBO flat to negative. Hourly ST+PMC 25/75 N/S 1.22. No demo.

## 2026-10-03 — NAS100 NQ-lead winner misses are a one-bar close giveback

- Lookahead diagnostic on the coupled sync audit (not a new causal book, not a promote).
- Of 116 NQ winners skipped for `structure_failed`, 88 already had a NAS close through the mapped range on the NQ fill minute or the completion minute. The only legal bar closes back inside by a median 6.5 points; 99% of those bars still wick the level. The close reclaims in a median 3 minutes.
- NAS's own 09:30–09:45 range matches the mapped NQ range (median width ratio 1.01, level gap 0.04 native widths). It is not a different opening range, and it would have cleared the legal close on only 37% of those winner-misses.
- Hub: `live/state/nas100_v2b_nq_lead_coupled_resting_limit/winner_miss_lookahead/`.

## 2026-10-03 — NAS100 NQ-lead coupled stream (hour-complete, no preloaded exits)

- The banked `nas100_v2b_nq_lead_synced` replay preloaded the left-label NQ book, including later TP1/stop times, and synced NAS100 to those fill stamps.
- `--coupled` reads the hour-complete resting-limit NQ book and emits each campaign only after that NQ bar is complete (`available_at = left-label fill + 1m`, decision bar strictly later). Exit times arrive as separate milestone events. Mapped OR uses the prior NAS close at reveal.
- Driver: `python -m potions.live.nq_lead_nas100_prior_opposed_replay --coupled --email`
- Hub: `live/state/nas100_v2b_nq_lead_coupled_resting_limit/`. Legacy left-label path remains diagnostic only.
- Full replay (371 sessions): **193** entries, net **$7,474**, stress **-$3,113**, N/S **2.40**, PF 1.48, win 61%. Lookahead violations **0**. 188 skips, almost all `structure_failed` on the single post-complete bar. Research only — does not support the Oct 2 left-label add-on. DSR `TRL-2026-00203`. Ledger `brl_7e47ea9129e9`.

## 2026-10-02 — TOP3 stays three sleeves; NAS100 NQ-lead add-on study

- Dropped the NQ-futures fourth sleeve. OR-norm 2× was ~85% of that basket's net.
- Replacement walk: banked NAS100 NQ-lead prior-opposed
  (`nas100_v2b_nq_lead_synced_S_1_1_1`, flat size) on the same 2021-03-04 →
  2025-09-29 joint 1m clock. TOP3 overlap N/S **7.26**.
- Plus lead **1×** N/S **8.25** (8% of net). **10×** N/S **14.42** (Δ +7.16,
  47% of net, stress DD −$31.6k vs TOP3 −$33.5k). **40×** N/S **16.89** but
  78% of net — same dominance problem. Daily close P&L corr vs TOP3 **0.04**.
- Hub: `live/state/top3_active_demo_portfolio/joint_1m_cb10x_plus_nas100_nq_lead/`.
  Live book stays TOP3. No HP size-up and no demo wiring.

## 2026-10-02 — TOP3 basket + NQ prior-opposed OR-norm 2×

- Fourth sleeve on the joint 1-minute Engine-fill book: NQ prior-opposed
  resting-limit `S_1_1_3`, sized **2×** when the opening 15m range is `or_norm`
  and 1× otherwise (best futures HP ΔN/S row; still provisional).
- Overlap window 2021-03-04 → 2025-09-29 (NQ history). TOP3 on that window
  N/S **7.26** → TOP4 **19.78** (Δ +12.52). NQ alone **19.89**. Daily close
  P&L correlation vs TOP3 **0.03**. NQ is ~85% of TOP4 net.
- Hub: `live/state/top3_active_demo_portfolio/joint_1m_cb10x_plus_nq_po_or_norm_2x/`.
  Research add-on only — not a funded promote and not a demo wiring change.

## 2026-10-01 — USDJPY Monday OR practice `-005` research-lot size

- **Review:** Oct 1 primary (00:15 ET buy 3 @ 158.233, then dd30 ×1 @ 157.843 and dd50 ×2 @ 157.583) **MATCH** vs `monday_or_breakout` on the demo's stored 15m bars. Live config and fresh spawn agreed. Practice cash was ~−$0.01 because qty mapped 1:1 to OANDA units.
- **Change:** account `-005` / `M2_S3_R1` now sends research book counts × 100,000 (entry 300,000 / dd30 100,000 / dd50 200,000; shifted entry 400,000). `week_sitout_after_pts` scales by the same factor so the +3 research-lot-point sitout is unchanged.
- Research ranking tape stays the unit book. Practice only — not a funded promote.
- Daemon restarted flat after the Oct 1 scale-out.

## 2026-09-13 — Remove NAS100 ma_aligned HP ×4 paper demo

- Stopped and **removed** `demo-nas100-clean-break-ma-aligned-hp-x4-paper`
  (runner + CLI). Artifacts: `live/demo/nas100_v2b_clean_break_trail_ma_aligned_hp_x4_paper/REMOVED.md`.
- **Why:** arm-asof `ma_aligned` @ ×4 matched nulls are **NOT VALIDATED**
  (`p_master_ΔNS`=0.860, coverage 55%; hub
  `live/state/nas100_clean_break_ma_aligned_size15_broker/nulls_x4/`). Does not
  meet size-up criteria even as a discretionary paper sleeve — Engine N/S lift
  is not superior incremental selection.
- Index Momentum OANDA `-003` clean-break base 10× unchanged (no HP size-up).

## 2026-09-12 — Index Momentum default base size = 10×

- **Stance:** `trail06_m4_e2_out_be` / practice `-003` **10×** (entry 10 / add 10 /
  max 40; ~$20k stress DD) is now the **default Index Momentum base size**, not a
  temporary size-up. Research ranking remains the unit book
  (`brl_21741b260a28`, entry 1 / max 4).
- **Public Pages:** exporter scales clean-break 1m-fill `unit_trades` ×10 and
  renormalizes legacy qty=1 practice fills to base entry 10 so LIVE/SIM and
  BACKTEST share the same flat base (still no yearly size-ups on the public path).
- Docs: META `default_base_size`, demo README / strategy docstring, tracker
  banner, Platform maintenance, `live/public_track_record/README.md` + skill.

## 2026-09-11 — NAS100 clean-break OANDA practice 10× size-up

- Account `-003` / `trail06_m4_e2_out_be`: `entry_qty`/`pyramid_add_qty` 1→10,
  `max_pyramid_qty` 4→40 (`size_mult=10`) targeting ~$20k stress DD vs ~$2k
  research unit book (`brl_21741b260a28`).
- Plugin: pyramid adds now use `pyramid_add_qty` or `entry_qty` (was hardcoded 1).
- Restarted daemon after flat `close_back_into_range` on 2026-09-11.
- **Follow-up 2026-09-12:** 10× promoted from size-up to default Index Momentum base.

## 2026-09-11 — NAS100 clean-break live soft-exit stuck

- **Bug:** OANDA wall-clock entry fills left `pending_clean_validation` forever
  (`entry_bar_ts` ≠ left-label `bar.ts`), so `close_back_into_range` never ran;
  practice days exited only via `eod_close`. Plugin on same bars used
  `failed_clean_close` / `close_back_into_range` as designed.
- **Fix:** floor fill clocks to 5m UTC left-label; default `fill_to_signal_minutes=5`;
  unblock soft-exit if entry bar already passed. Restarted `-003` daemon.

## 2026-09-08

- **NAS100 ST+PMC 3R revival (plan-only):** kitchen-sink completed-hour filter protocol at `live/state/nas100_st_pmc_3r_completed_hour_filter_mill/PLAN.md`; no mill run. Left-label condition profiles remain invalidated.
- **Public FX Momentum track record:** private exporter `live/public_track_record/`; public GitHub Pages https://poerilla.github.io/fx-momentum-track/ (abstracted backtest vs SPY $100k; no instrument/OANDA).

## 2026-09-08 — NAS100 / GBPUSD ST+PMC fair-3R invalidated (left-label)

- Same completed-hour bug as US30 fair-3R (29.39 → −0.21).
- NAS100 ~~19.56~~ → **0.53**; GBPUSD ~~8.12~~ → **−0.97**; EURUSD ~~3.01~~ → **−0.63**.
- Hub note: `live/state/fx_index_metals_st_pmc_runner_variants/INVALIDATED_LEFT_LABEL.md`.
- Tracker + canonical `BOARDS.md` marked **do not cite / do not pickup**.
- Open later: causal filter to recover post-close alpha — not a re-demo of old 3R.

## 2026-09-04 — OANDA -003/-004 live↔sim: accept parity, wait next week

- Ran `potions-oanda-live-sim-reconcile` on practice `-003` (NAS100 clean-break
  trail06) and `-004` (USDJPY Asia Range). Hub:
  `live/state/_oanda_live_sim_reconcile/` (`acc_003_004_summary.json`,
  `EMAIL_003_004.txt`, `ACCEPTANCE_003_004.md`).
- **-004:** MATCH — same entry as Engine+PaperBroker replay (buy 700k @ ~156.45,
  2026-09-04 09:33).
- **-003:** same two buys qty=1 / session / prices; live fills 3–4m after sim
  5m-bar stamp (13:45 vs 13:49/13:48) → strict ±2m MISMATCH only. Read as
  practice latency, not wrong book or stream bug.
- **Ops stance:** close enough — leave demos running; recheck next week. No
  daemon/config change.

## 2026-08-30 — CFD limit-retest replication + V2B wick-range alignment

- OCO stop-entry contrast failed earlier same day → limit-retest demoted from
  demo path; kept as frozen research signal only.
- CFD replication (frozen NQ decision box, no CHOP20): driver
  `live/cfd_wick_reject_range_seed_retest.py` →
  `live/state/cfd_wick_reject_range_seed_retest/`.
  - NAS100 mirrors NQ (dev avgR +0.09 / holdout −0.23) — portability only.
  - SPX500/US30 holdout+ is thin/inconsistent vs failed development — not
    broader-index confirmation. **Demo blocked.**
- V2B causal state label (not hybrid): driver
  `live/nq_v2b_wick_range_alignment.py` →
  `live/state/nq_v2b_wick_range_alignment/`.
  - Prior-opposed resting-limit NQ: OPPOSED_BREAK not harmful (avg $/trade
    above ALIGNED); skip-opposed CF not run. Sparse coverage (53/439 under
    active resolved seed).

## 2026-08-30 — NQ WICK_REJECT range-seed breakout–retest (Phases 0–3)

- Reframe: 4h WICK_REJECT as **range seed**, not fade (Prototype B follow-on).
- Driver: `live/nq_wick_reject_range_seed_retest.py`
- Hub: `live/state/nq_wick_reject_range_seed_retest/` (MODEL_CONTRACT.yaml frozen).
- Census: 91/122 eligible seeds; 67 primary limit-retest fills (74% of seeds).
- Locked primary: **dev** +$23.9k PF 1.90 avgR +0.18 (53 fills); **holdout** avgR −0.04 (14 fills).
- Controls: retest > immediate chase on dev; synthetic boundary fill stronger than retest — edge may be break+box, not pullback.
- Stance: **RESEARCH** (not promote). Phase 4 / StrategyPlugin blocked.

## 2026-08-29 — US30 continuation campaign audit (post A/B/C)

- A/B/C matrix complete: A/B rejected; C 2R→10R N/S 1.84 (5207u / **1736 campaigns**).
- Frozen contract `us30_st_pmc_completed_hour_continuation_v1` +
  `CONTINUATION_AUDIT.md` before further path-C variation.
- One-entry/signal PASS on preferred tape; profit-cap 2R/3R → N/S deeply
  negative (runner/tail). Engine slippage stress running (DSR `TRL-2026-00188`).
- PMC failed-break fade Phase 1/2 also complete (`us30_pmc_failed_break_fade/`,
  `TRL-2026-00187`) — RESEARCH_WEAK_POSITIVE, no promote.

## 2026-08-29 — US30 ST+PMC fair-3R invalidated; causal revival A/B/C

- Signal-hour attribution on retired fair-3R (578 campaigns): 12.8% same-hour
  fills; 90% post-close ST-limit retest opportunity; 54% post-close H/L
  continuation. Hub: `live/state/us30_st_pmc_signal_hour_attribution/`.
- Demo decision: `demo_us30_hourly_st_pmc` **alpha_status=invalidated**
  (prefer stop; lifecycle/reconcile only if retained). Do not cite N/S 29.39.
- New plugin `hourly_st_pmc_causal_revival` + driver
  `live/us30_st_pmc_causal_revival_abc.py` (paths A pre-posted PMC, B one-shot
  PMC retest 240m, C H/L continuation; locked 2R→10R cell; DSR `TRL-2026-00186`).
- Completed-hour control remains N/S 1.47 (2R→10R) / −0.21 (fair 3R) under
  `live/state/us30_st_pmc_runner_variants/`.

## 2026-08-28 — W1+8h v1 cross-market portability (NQ/MNQ/YM/MYM)

- Overnight stress/port left futures xmarket at 0 trades (`KeyError: ts_event` on
  front-month 4h `time`/`date` CSVs). Added `_load_4h_any` in
  `live/weekly_open_day_breakout_w1_add8h_stress_portability.py`.
- Re-ran `--stages xmarket` broker-like Engine + 1m fill. All five books positive
  net; decision → **broader index structural effect — locked OOS/forward next;
  still NO demo** (paper gate unchanged). Hub:
  `live/state/weekly_open_day_breakout_w1_add8h_v1_stress_port` · DSR `TRL-2026-00168`.

## 2026-08-21 — OPEN_ORDER_STATUSES + US30 ST+PMC stale-arm cancel

- **Bug:** `StrategyContext.strategy_open_orders` (and RiskManager open-order
  counts) only treated `submitted` / `partially_filled` as open. OANDA rests
  land as `working`, so ST+PMC hourly refresh saw zero priors and stacked a new
  LIMIT each hour (`orders=1→5` on `us30_…_3r_oanda` / `-003`).
- **Fix:** shared `OPEN_ORDER_STATUSES` in `live/models.py` includes
  `working` / `pendingnew` / `accepted` / `pending`; wired into
  `StrategyContext`, `RiskManager`, ST+PMC `_open_entry_limits`, and London
  prior-opposed gate audit helpers. Unit test covers `working`.
- **Ops:** stopped daemon; cancelled remote LIMITs **5/6/7/8**; kept **11**
  (`ord_0fc075855acd` @ 52945.2). Local CSV aligned. Restarted
  `demo-us30-hourly-st-pmc-oanda` → heartbeat `orders=1`. Artifacts:
  `live/demo/oanda_practice_snapshot/STALE_ARM_DEDUPE_R3.{md,json}`.

## 2026-08-19 — Gmail potions-prompt poll TLS rebuild

- Poll loop rebuilt Gmail client after transient `Broken pipe` / SSL unexpected
  EOF (stale httplib2 after long agent runs). These were the user-visible
  "timeouts" — not Cursor `AGENT_TIMEOUT_SEC` (no agent TimeoutExpired in log).

## 2026-08-19 — OANDA containment false-positive fix + cross-book entry gate

- Classifier: flat + intentional `bracket_role=entry` → `armed_entry` (ok), not
  `orphan_protective`. True SL/TP leftovers stay orphans. Flat + entry arms while
  account already holds the focus instrument → `cross_book_entry` (shadow detect).
- Sweep: do not cancel local entry arms when flat; shadow no longer would-cancel
  on healthy armed books.
- **Always-on** `OandaBroker` gate blocks entry submits when sibling/account qty
  is open and local strategy is flat (`cross_book_instrument_open`); manager
  records `routing_blocked`. Containment remains **shadow**.
- Ops: cancelled NAS100 orphans 1719/1756/1758/1760 (+ restart re-arm 1767).
  Restarted `nas100_…_3r_oanda` + `nas100_v2b_ungated_oanda`.
- Tests/fixtures: armed_entry + orphan_SL cases; Aug 14 entry-STOP fixtures
  reclassified to `armed_entry`.

## 2026-08-19 — RTH first-hour follow broker variants (NQ + NAS100) RETAIN

- Plugin `first_hour_follow` extended: `entry_mode` (market_close / retrace_limit),
  `sl_mode` (open / body_frac / extreme), `tp_mode` (body_mult / r_mult),
  `tp_ladder_r` (1R/2R/3R scale-out).
- Drivers: `live/nq_1h_first_hour_broker_variants.py` (also `--instrument NAS100`),
  wrapper `live/nas100_1h_first_hour_broker_variants.py`.
- **NQ hub** `live/state/nq_1h_first_hour_broker_variants/`:
  baseline SL=open TP=3×body **N/S 5.57** (+$177k); half-body 3R 4.74;
  0.75-body ladder 3.95; retrace72 **0.33 reject**.
- **NAS100 hub** `live/state/nas100_1h_first_hour_broker_variants/`:
  same rank order — baseline **N/S 4.09**; ladder dollars; retrace 0.33 reject.
- Mechanics / why (open continuation, 3×body efficiency):
  `…/nq_1h_first_hour_broker_variants/MECHANICS.md`.
- Tracker: **RETAIN** sleeve under STRATEGY_TRACKER “RTH first-hour follow”
  (below prior-opposed / ST+PMC / Asia-range; good capital-efficient daily book).
  Emails sent.

## 2026-08-18 — NQ 15m + first-hour large-candle p99 (fallback p95)

- Same 3R follow contract as the p90 books, causal expanding **p99** range
  (fallback **p95** if p99 days <8% or events <80).
- **15m kept p99** (35.9% of days, 5,051 bars). Hub
  `live/state/nq_15m_large_candle_p99/`. Follow-3R n=2290 WR **34.5%** /
  N/S **1.52** vs p90 WR 29.2% / N/S 2.96. **p95** 15m n=6738 WR 31.1% /
  N/S **4.46** is the better N/S sleeve. ATR-norm p99 WR 39.0% / N/S 3.61.
  217 charts. **Do not promote.**
- 15m HA mill hub `live/state/nq_15m_large_candle_ha_p99/`. Fade/1R still
  lose. During-PO fade-ST 3R n=71 WR **52.1%** / N/S 4.67 (p90 analogue
  n=574 WR 34.1% / N/S 7.41). **Do not promote.**
- First-hour: p99 **too rare** (5.9% of days, n=238, N/S 0.20) → **p95**
  sleeve. Hub `live/state/nq_1h_first_hour_ha_p99/`. Follow-3R p95 n=879
  WR **43.8%** / N/S **2.56** (p90 was WR 43.6% / N/S 6.64). Fade dies.
  154 charts. Diagnostic — **do not promote.** Emails sent.

## 2026-08-18 — NQ 15m large-candle + first-hour 1h follow/fade HA

- 15m analogue of the 5m p90 large-candle 3R study (resampled from
  `nq/nq_5min_rth.csv`). Hub: `live/state/nq_15m_large_candle/`. p90 follow-3R
  n=9853 WR **29.2%** / N/S **2.96** / PF 1.05 vs non-large control WR 22.7%
  N/S −0.76; ATR-norm p90 WR 32.7% / N/S 3.90. 214 charts. **Do not promote.**
- 15m HA mill (fade, 1R, futures HP + prior-opposed overlay). Hub:
  `live/state/nq_15m_large_candle_ha/`. Unconditional fade/1R still lose.
  During-PO fade-ST 3R n=574 WR 34.1% / N/S **7.41**. PO HP buckets do not
  transfer. **Do not promote.**
- First-hour only (09:30–10:30) follow vs fade, 1R/3R, p90 first-hour range,
  first-hour-native conditions, HP mill. Hub: `live/state/nq_1h_first_hour_ha/`.
  **Follow** 3R all first hours n=3968 WR **38.2%** / N/S **9.32**; fade 3R
  N/S −0.92. Strong-body first hour WR lift +14.4pp; p90 first-hour follow-3R
  WR 43.6% / N/S 6.64. PO overlay at 10:30 is thin (n≤26). 151 charts.
  Diagnostic — large stop (first-hour open); **do not promote.**
  Emails sent.

## 2026-08-18 — Prior-opposed Heikin Ashi overlay + NQ 5m large-candle 3R

- Diagnostic HA (Heikin Ashi) overlay on NQ/YM prior-opposed RL vs current HP
  buckets. Hub: `live/state/prior_opposed_ha/`. NQ: HA-with-prior-trend (n=105)
  WR 71.4% / avg $4.4k vs HA-with-fade n=327 WR 64.2% / avg $2.7k — not stronger
  than existing OR-norm HP. YM: HA-with-fade is the better bucket (tiny n on
  trend-HA). Post-exit 3R (candle-direction match): continuation and re-fade
  both WR ~18–22% (≤ fair 3R). **Do not promote.**
- NQ RTH 5m large-candle study (causal expanding p90 range, follow close / SL
  open / 3R). Hub: `live/state/nq_5m_large_candle/`. Raw p90 WR 25.6% (fair 3R
  ~25%); ATR-norm p90 WR 29.2% / N/S 2.75 / PF 1.07 vs all-candle baseline WR
  22.4% net-negative. Charts: 211-day stratified sample. **Do not promote.**
  Emails sent.

## 2026-08-18 — OANDA orphan LIMIT mass-cancel (logged)

- **Ops:** Practice account flat; cancelled **53** pending broker orders (US30/NAS100
  ST+PMC-style entry LIMITs + MonOR bare STOP/LIMIT 1610/1611). Pending left **0**.
- Local working rests cleared on US30/NAS100 ST+PMC runners + US30 MonOR CSVs.
- **Audit hub:** `live/demo/oanda_practice_snapshot/ORPHAN_LIMIT_CANCEL.md`
  (+ `.json` / `_META.json` / `_LOCAL.json`, `INCIDENT_LOG.md`, demo `PROGRESS.log` +
  `reconciliation_events.jsonl` markers). Email: `live/demo/EMAIL_ORPHAN_LIMIT_CANCEL_2026-08-18.txt`.
- Same-day related: remote-ack-before-local `cancel_order`; containment email → NY EOD digest.
  Containment still **shadow** (would-cancel only) — mass-cancel was manual ops.


## 2026-08-17 — Yearly ORB HP + bucket charts on causal broker-like fills

- Re-ran the NQ/ES/YM HP pipeline **throughout** on the next-open range-close
  tape (same L_4_1_1 / L_4_2_1 / L_4_1_1 cells). Drivers:
  `python -m live.yearly_orb_hp_sizeup --causal-close --email` and
  `python -m live.yearly_orb_bucket_charts --causal-close --email`.
- Hubs: `yearly_daily_condition_profile_futures_causal_close/`,
  `yearly_orb_hp_live_plan_causal_close/`, `yearly_orb_hp_charts_causal_close/`.
- Book WR: NQ **20/68 = 29.4%**, ES **15/73 = 20.5%**, YM **18/81 = 22.2%**.
  All six HP pairs **NOT VALIDATED** at 1.25× and 2× — stay 1.0×.
- NQ bucket charts (every campaign, PNG not zip): mixed MA 18 @ **33.3%**
  (6/12), wide OR 20 @ **40%** (8/12), ATR q4 24 @ **41.7%** (10/14).
  Union 41 campaigns / 26 losses. Pre-causal 86–100% WRs were scratches.

## 2026-08-17 — Futures yearly ORB causal close (same pass as FX/metals)

- Replayed NQ/ES/YM default 19-cell grid with next-open range-close
  (`live_after_ts=decision_bar.ts`). Hub
  `live/state/yearly_orb_sizing_sweep_futures_causal_close/` + `COMPARISON.md`.
- Pre-causal NQ `L_4_1_1` 86.8% WR / N/S 11.01 was same-bar-open scratches
  (28/68 campaigns). Causal: **29.4% WR**, net $765k, N/S **4.80**.
- Mixed MA 100%→33%; wide OR 95%→40%; ATR q4 96%→42%. Still lift vs 29%
  book WR; not 95–100% sleeves. ES `L_4_2_1` **9.90→0.40** (died). YM
  `L_4_1_1` 7.64→1.78. NQ OCO `4/2/1` rc20 held **6.74→5.82**.
- Stance: do not promote from pre-causal futures yearly-ORB N/S or WR.
  Analog to FX metals (AUDJPY died; XAU/XAG survived weak).

## 2026-08-17 — NQ yearly ORB bucket charts (mixed MA / wide OR / ATR q4)

- Emailed **every** NQ L_4_1_1 campaign in the three HP notables as PNG
  attachments (not zip): mixed MA stack n=18 100% WR; wide OR n=20 95%;
  ATR q4 n=24 95.8%. Driver `python -m live.yearly_orb_bucket_charts --email`.
- Hub `live/state/yearly_orb_hp_charts/nq_buckets/`. 5 chart emails
  (18+18+2+18+6). Overlaps repeated on purpose. Diagnostic only.

## 2026-08-17 — Yearly ORB HP size-up (NQ/ES/YM) — not validated

- Added **YM L_4_1_1** to `yearly_daily_condition_profile` (was NQ+ES only).
- Ran matched-added-exposure **1.25× and 2×** + LIVE_PLAN:
  `live/state/yearly_orb_hp_live_plan/` (nulls hubs `yearly_orb_hp_sizeup_nulls/` + `_2x/`).
- **NQ 86% WR recount HOLDS:** 59/68 = **86.8%** (Wilson 95% CI 76.7–92.9%).
  ES 56/73 = 76.7%; YM 73/81 = **90.1%**. Baseline tape, not a size-up claim.
- HP pairs (coverage <35%): NQ mixed-MA, ES ATR-q4 / shorts, YM shorts / ATR-q4.
  All **NOT VALIDATED** (selection-aware master fails; NQ mixed-MA placebo p_ΔNS=0.053).
- Stance: keep **1.0×** yearly ORB ladders; do not HP-size. Driver
  `python -m live.yearly_orb_hp_sizeup --email`. Best-outcome PNG charts emailed
  per instrument (not zipped) under `live/state/yearly_orb_hp_charts/`.

## 2026-08-17 — HP research capital LOCK v1 (EURUSD @40×)

- Locked research capital package: **NQ OR-norm @4×**, **ES ST-age @4×**,
  **EURUSD ST+PMC Thursday @40×**. Hub `live/state/hp_size_lock_v1/`
  (`LOCKED_PLAN.md`, `LOCKED_SLEEVES.csv`).
- EURUSD @40×: net **$1.43M** / stress **$168k** / N/S **8.50**; $250k→**$1.68M**;
  ≈IM ~$100k; tick participation negligible.
- US30 high-size **not** locked (YM-proxy liquidity binds by ~80×).
- Does **not** change deploy auth: NQ provisional ≤2×; FX VALIDATED @1.25× only.

## 2026-08-17 — NQ OR-norm 5×/10× size sensitivity + liquidity

- Best HP sleeve from `futures_intraday_hp_sizeup_v1`: **NQ prior-opposed OR-norm**
  (provisional @1.25× / @2×). Extreme linear scale hub
  `live/state/futures_intraday_hp_nq_or_norm_extreme_size/`.
- N/S: 1× 24.06 → **2× 36.26 (peak)** → 5× 33.45 → 10× 31.48 (entry_qty 5→25→50).
- Liquidity vs NQ 1m: med entry-bar share **0.9% / 1.8%** at 5×/10×; >25% bar days ≈0.
  Capital/IM (~$0.5M / $1M) grows; tape thinness is **not** the veto.
- Stance: **sit on 5×/10×**; keep controlled paper at ≤2× until dedicated nulls.

## 2026-08-17 — Yearly ORB FX/metals causal close + exit variants (research sit)

- **Causal close:** range-close / year-change market exits use
  `live_after_ts=decision_bar.ts` (next daily open). Hub
  `live/state/yearly_orb_sizing_sweep_fx_metals_causal_close/` — pre-causal
  FX metals top-4 N/S (tracker 24.87 / 15.32 / 8.58) **not promotion-safe**.
- **Exit variants** on `yearly_orb_scaleout3`: `exit_mode=mid_close` (YOR mid)
  and `inside_swing_take` (trail SL to latest inside-range swing). Pack hub
  `live/state/yearly_orb_exit_variants_fx_metals/` + `PNL_ATTRIBUTION.md`.
- **Attribution-shaped sizing:** XAU mid TP/runner
  `live/state/yearly_orb_xauusd_mid_tprunner/` best **`L_0_3_3_mid` N/S 4.75**
  (vs mid 1/1/1 4.31); XAG range front-load
  `live/state/yearly_orb_xagusd_range_frontload/` best **`L_6_2_1` N/S 1.37**
  (vs `L_4_2_1` 1.29). AUDJPY still stop-dominated — sit out.
- Stance: **mild / research**; do not promote causal metals ORB from these hubs.
  Plugin also allows explicit `tp25_qty=0`.

## 2026-08-16 — FX/metals yearly ORB sizing + deep-checks

- Extended `live/yearly_orb_sizing_sweep.py` to AUDJPY/XAUUSD/XAGUSD; hub
  `live/state/yearly_orb_sizing_sweep_fx_metals/` (19 cells × 3 markets).
- Best N/S: AUDJPY **`4/1/1` 24.87**, XAU **`4/2/1` 15.32**, XAG **`5/2/1` 8.58**
  (vs `1/1/1` baselines 15.26 / 11.30 / 6.21). Front-heavy again; RC20/OCO lose.
- Instrument deep-checks + win/loss charts emailed for those three books.
- Docs: STRATEGY_TRACKER metals top-4 + sizing section; TOP_STRATS FX note;
  `YEARLY_ORB_RESEARCH_NOTES.md` path; hub one-pagers; fx_metals_top4 SUMMARY.

## 2026-08-15 — OANDA daemon containment + curated fault fixtures

- **Containment:** `live/demo/oanda_daemon_reconcile.py` — bracket invariant watchdog
  (~2m), 15m hard reconcile, daemon state machine, `FLAT_FOR_DAY.json`. Default
  `POTIONS_OANDA_CONTAINMENT=shadow` (would-actions only); `live` freezes / flattens.
  Foreign-bleed check reads the **unscoped** store (scope-filtered broker mirrors
  were hiding sibling-instrument rows).
- **Stream staleness:** ≥180s without tick/heartbeat → `stream_stale` DISARM + entry
  freeze; reconnect path REST-reconciles then rearms. Covers Aug 14 hung-stream
  missed-entry class. Wired on v2b / Monday OR / ST+PMC / asia-range / London
  prior-opposed OANDA stream loops.
- **Wire:** v2b OANDA common + Monday OR OANDA + hourly ST+PMC OANDA + asia-range
  London + US30 London prior-opposed (`install_containment` /
  `oanda_broker_with_supervisor`).
- **Broker:** `sweep_orphan_protectives_when_flat` cancels lingering SL/TP when flat
  (Aug 14 orphan class). Supervisor sticky modes survive `mark_reconciled`.
- **Backoff:** `next_stream_backoff` adds ±20% jitter (429 floor unchanged).
- **Curated fault env:** `live/tests/fixtures/oanda_faults/` with Aug 13–14 **real
  OANDA demo 1m bar slices** + frozen books (incl. `2026-08-14_stream_hung_missed_entry`);
  harness `python -m potions.live.demo.oanda_fault_replay`
  (`--also-plugin-replay --hub live/state/oanda_fault_replay_curated --email`).
  Tests: `test_oanda_daemon_containment.py`, `test_oanda_fault_day_replay.py`.
- Spec: `live/specs/OANDA_DAEMON_RECONCILE_FLAT_FOR_DAY_TODO.md`.

## 2026-08-15 — MAE percentile sweep (p80/85/90/95) + OANDA reconcile TODO

- **MAE study:** `live/oanda_winner_mae_carry.py` now sweeps winner-MAE carry at
  **p80 / p85 / p90 / p95**; hub `live/state/oanda_winner_mae_carry/`. Favorable
  **2/15**: EURUSD ST+PMC 3R → `p80_winner_mae` (Δ+$16k); NAS100 ST+PMC runners
  → `p95_winner_mae` (Δ+$3.2k). Risk-guard overlay accepts any `pXX_winner_mae`.
- **TODO:** was plan-only; superseded by containment implementation above.


## 2026-08-15 — Risk-guard shadow + winner MAE / p80 carry

- **Daemon:** `live/risk_guard_shadow.py` + `scripts/risk_guard_shadow.sh` —
  shadow (log-only) through **2026-08-28**, avg-loss pts threshold; would-actions
  to `live/state/risk_guard_shadow/actions.csv`. No freeze/close/stop.
- **MAE study:** `live/oanda_winner_mae_carry.py` →
  `live/state/oanda_winner_mae_carry/` — winner path MAE + p80-carry vs hard stops
  on 15 OANDA practice books. **1/15 favorable** (`eurusd_hourly_st_pmc_sl50_tp150_3r`);
  daemon overlays p80 MAE thr for that book only.
- HTML multipart emails sent (armed / MAE complete / overnight digest).

## 2026-08-14 — OANDA stream hung-fix + 429 backoff

- **Ops:** Cleared orphan NAS100/SPX500 v2b protective STOPs (broker STOP=0).
  Cooldown + stagger-restart recovered USDJPY/US30 Monday OR OANDA after
  post-429 zombies. NAS100/SPX500 v2b OANDA left stopped overnight (cash
  closed) to protect rate limit — restart before Mon RTH.
- **Code:** `live/demo.next_stream_backoff` — 429 reconnects use ≥120s / ≤300s
  ceiling (Monday OR OANDA + `oanda_v2b_ungated_common`). Ledger:
  `live/demo/ADHERENCE_ISSUES.md` remediation section.

## 2026-08-13 — Futures HP ΔN/S Phase-3 repair + portfolio N/S

- **Phase-3 @1.25× rerun** (`--phase3`): ES ST-age + YM overnight-middle →
  **NOT VALIDATED** under ΔN/S (`p_master_ΔNS`≈0.77 / 0.99). Sole survivor:
  NQ OR-norm **PROVISIONAL PAPER** (`p_master_ΔNS`≈0.074, ΔN/S +4.70).
  Tier A empty. Hardened `_progress` against `BrokenPipeError`.
- **Deployment:** `DEPLOYMENT_PLAN.md` / `LIVE_PLAN.md` / skill /
  STRATEGY_TRACKER aligned to ΔN/S labels (Aug-12 “two validated 1.25×”
  superseded). NQ OR-norm @2× remains highest-conviction controlled paper.
- **Boards:** `canonical_ns_research` finite core excludes prior-opposed 10R
  addon + indefinite; US30 market harvest fixed (`market=?` → US30);
  overlay board dedupes null hubs over sensitivity ladder.
- **Phase 4:** `python -m live.canonical_ns_portfolio --email` →
  `live/state/canonical_ns_research/portfolio/` (HOLD_ONE + ≤1 prior-opposed
  HP; additive joint-stress upper bound). Best legal Portfolio N/S ≈ **11.55**
  with NQ OR-norm @2× + EURUSD Thu @1.50× provisional.

## 2026-08-13 — Canonical N/S selection + NQ OR-norm @2× high-priority paper

- **Policy:** whole-book **N/S** is the canonical higher-is-better score for
  finite comparable strategies; overlays/size-ups rank by **ΔN/S**. Raw Δnet
  remains viability/reporting only. Master/placebo/shift nulls select and
  decide on ΔN/S (`p_master_delta_NS`). Labels: SIZE-UP VALIDATED /
  PROVISIONAL PAPER / RISK THROTTLE / SENSITIVITY ONLY / NOT VALIDATED.
- **Code:** `live/intraday_hp_sizeup_nulls.py` `_select_score` + classify;
  futures driver aliases RISK THROTTLE; sleeve pick uses ΔN/S.
- **Phase 1 hub:** `live/state/canonical_ns_research/`
  (`POLICY.md`, `CANDIDATE_LEDGER.csv`, `ELIGIBILITY_AUDIT.csv`,
  `BASELINE_REGISTRY.csv`, `ECONOMIC_SLEEVE_MAP.csv`, `BOARDS.md`,
  `ALL_RESULTS.md` / `ALL_RESULTS_WITH_COUPONS.csv` — ledger-order table with
  net/stress/N/S coupons vs baseline, no sorting) via
  `python -m live.canonical_ns_research --email`.
- **NQ prior-opposed RL · OR-normal @2×:** economic conviction **HIGHEST** in
  current HP sizing research. Δnet ≈ +$582k; N/S 24.06→36.26 (Δ+12.20);
  MTM DD −$55.3k→−$52.8k; matched + shift pass; master p≈0.064
  (**SELECTION-AWARE BORDERLINE**). Ops: **HIGH-PRIORITY CONTROLLED PAPER**
  (not funded-production). Hub `futures_intraday_hp_sizeup_nulls_2x/`.

## 2026-08-12 — Futures HP size-up v1: Tier A/B/C deployment plan

- Study `futures_intraday_hp_sizeup_v1`: two **SIZE-UP VALIDATED** @1.25×
  (ES prior-opposed ST-age>180m; YM prior-opposed overnight middle) + NQ
  prior-opposed OR-norm **PROVISIONAL PAPER**; Tier C shadow-only risk-budget
  rows. NOT VALIDATED = no action.
- Compare driver `live/futures_intraday_hp_sizeup_compare.py`: baseline vs
  1.25/2/3/4× (net, MTM DD, N/S, yearly best/worst/bad) + prior-opposed
  incremental-sleeve overlap (hold ≤1 HP/session until joint gate clears).
- Hubs: `live/state/futures_intraday_hp_live_plan/{DEPLOYMENT_PLAN,LIVE_PLAN,COMPARISON}.md`
  · skill `potions-futures-intraday-hp-sizeup`.
- Tier A/B bookkeeping: retain 1.0× baseline + book incremental 0.25× separately;
  do not stack yet. 2–4× = sensitivity only (not validation).

## 2026-08-12 — HP size-up classifier tightened + 1.25× shadow rollout

- Immutable decision tiers in `live/intraday_hp_sizeup_nulls.py`:
  **SIZE-UP VALIDATED** (`p_placebo/p_shift/p_master ≤ 0.05` + WF + stress),
  **BORDERLINE PAPER** (`0.05 < p_master ≤ 0.10`),
  **RISK-BUDGET PROFILE** (`p_master > 0.10` or WF fail / broad coverage).
- Reclassified banked pairs (`--reclassify-existing`): EURUSD Thu + US30 h11
  stay validated **only at 1.25×**; 1.5× → borderline; 2× US30 h11 demoted from
  false VALIDATED → risk-budget (`p_master=0.106`).
- Expected book N/S lift @1.25×: EURUSD Thu **3.18→3.52 (Δ+0.34)**; US30 h11
  **1.96→2.16 (Δ+0.20)**; incremental sleeve N/S stays 8.39 / 6.69 across mults.
- Rollout started in **shadow** on paper demos (no size change; qty=1):
  `python -m live.hp_size_shadow --once` → `state/hp_shadow.csv`.
- Docs: hub `ROLLOUT.md` / `SUMMARY.md`, overlay `LIVE_PLAN.md`, tracker callout.

## 2026-08-12 — OANDA fill matching: no instrument fallback

- Root cause of orphan US30 +2 @ 54071.5: `on_fill` attached untagged shared-account
  fills to the active v2b `runner_stop` (false local fill @ 53783.8 on Aug 11) while
  the real OANDA buy-stop stayed pending and filled next day unprotected.
- `on_fill` now requires `clientExtensions.id` / `clientOrderID` / mapped remote
  `orderID`; rejects instrument-level guessing; ignores fills on terminal local orders.
- Ops: closed unprotected trades 1256 (US30) + 1280 (NAS100); left ST+PMC US30 ±1
  lots with SL/TP; practice-sync repaired demo position CSVs.
- Tests: `test_oanda_on_fill_rejects_untagged_instrument_fallback` (+ resolve / terminal).

## 2026-08-12 — OANDA remote order authority + cancel/resubmit refresh (A+B)

- Root cause: plugin `regime_off` / `_cancel_entry_limits` only cancelled what
  local `reconcile_orders()` knew; `modify_order` → `replace_order` left ghost
  OANDA rests (0 cancel events) that kept filling after the gate flipped.
- **A:** `OandaBroker.sweep_remote_order_authority` on startup reconcile + timer
  (`poll_account_changes`): cancel tagged entry orphans not in
  `_active_order_ids`; never touch trade-linked SL/TP; alert when
  `pending_remote > local_open`.
- **B:** `modify_order(refresh_entry)` prefers cancel + resubmit with audited
  cancel events and remapped `_oanda_order_ids` (Paper unchanged).
- Tests: `live/tests/test_oanda_adapter.py` orphan sweep + cancel/resubmit.
- Docs: Platform §6 + known concerns. Restart OANDA demos to pick up patch;
  practice sync repairs local positions.

## 2026-08-11 — US30 London prior-opposed ¼-size demos (live ST gate)

- Wired `demo-us30-london-prior-opposed-{paper,oanda}` — London OR 03:00–03:15 →
  flatten 11:59, `prior_opposite_only`, **`size_mult=0.25`** (book `S_1_0_0`).
- Live ST+PMC events from sibling `us30_hourly_st_pmc_sl50_tp150_3r_{paper,oanda}`
  fills merged into `dynamic_sizing_events` (+ research resting-limit seed).
- Price source default `st_feed_bars` (sibling 1m tape) to avoid US30 stream caps.
- Gate audit CSV: session / prior ST ts+side / arm decision / OCO / fill / skip.
- Plugin: empty `dynamic_sizing_events` now blocks when `prior_opposite_only`.
- Hub: `live/state/fx_v2b_london_prior_opposed`. Half/full size still gated on live
  ST parity + concentration clarity (not yet promoted).

## 2026-08-11 — EURUSD/US30 ungated dropped + missed promote demos

- Stopped live **EURUSD/US30 v2b ungated** paper+OANDA (sleeve review losers; broker ungated reject).
- Offline screen `live/eurusd_us30_missed_promote_screen.py` → hub
  `live/state/eurusd_us30_missed_promote_screen/` (month blackout + roll WR/PF;
  ST+PMC WR floor 22%; deep-checks emailed HTML multipart).
- **Promoted demos (UP):**
  - EURUSD ST+PMC 50/150 fair 3R full — `demo-eurusd-hourly-st-pmc-{paper,oanda}`
  - EURUSD ST+PMC 2R→10R **½** — `demo-eurusd-hourly-st-pmc-2r10r-{paper,oanda}`
  - US30 Monday OR `M3_S3_R2` **½** + Sep skip — `demo-us30-monday-or-{paper,oanda}`
  - EURUSD Monday OR `M1_S2_R2` **½ paper-only** + Aug skip — `demo-eurusd-monday-or-paper`
- **Later same day:** US30 London prior-opposed wired at ¼ size (see entry above).
  London 4h + Monday `M3_S3_R3` remain reject.
- NAS100/SPX500 ungated v2b left running.

## 2026-08-11 — USDJPY Asia-range three-book hierarchy LOCKED (C capital-efficient)

- Locked deployability hierarchy in `THREE_BOOK_FORWARD.md` + tracker:
  **C** primary capital-efficient demo · **B** alpha/return control · **A** unfiltered shadow.
- Verdict code **`C_PRIMARY_CAPITAL_EFFICIENT_B_ALPHA_CONTROL`** (supersedes
  `B_WINS_FORWARD_C_RISK_THROTTLE` for portfolio implementation ranking; OOS facts unchanged —
  B still wins frozen shadow OOS N/S 6.56).
- Broker matched-net note: C ≈ **1.025×** base capital matches B’s $182.6k net at ~−$25.2k
  stress (~54% below B); 1.3× C linear projection ~$231.6k / −$32.0k. Validate lot/margin/OCO.
- Driver stance string updated so regenerations keep the lock.
- Practice demos stay on **C**; funded sleeve still **NO**.

## 2026-08-11 — USDJPY Asia-range funded-sleeve gates confirmation check-in

- Re-confirmed frozen-rule checklist before any funded-sleeve claim:
  OOS / walk-forward / attribution / path-aware offline **PASS**; filter nulls =
  risk throttle; three-book = `B_WINS_FORWARD_C_RISK_THROTTLE`.
- **50-campaign warmup** called out again: cold research replays pass through
  first 50 on roll gate; live demos keep last-50 seed (`shadow_campaigns.json`
  nets=50) so paper/OANDA are warm from day one. Proof windows may shrink only
  when history/shadow seed already covers the window.
- Path-aware fills/OCO/slippage/exposure stay in promoted hub logs +
  `validation_path_aware.json` for daily/weekly post-process (not retune).
- Live-parity still **pending_first_campaigns** (Asia OR collect → London inject;
  `campaign_parity.csv` not written yet). Paper+OANDA demos UP on book C.
- Stance unchanged: research/practice **PROMOTE**; **funded sleeve NO**.

## 2026-08-11 — USDJPY Asia-range sit-out candle-sim + three-book check-in

- Sit-out candle-sim wired on Asia-range demos (`candle_sim_unfiltered_campaign_net`):
  skip days advance shadow via unfiltered PaperBroker replay on stored 1m bars.
- Three-book forward driver + hub (`THREE_BOOK_FORWARD.md`) checked in:
  verdict `B_WINS_FORWARD_C_RISK_THROTTLE` (Jan-only wins frozen OOS).
- Funded-sleeve open item reduced to **live parity row-compare** after first London campaigns.
- Stance unchanged: research/practice **PROMOTE** on C; **funded sleeve NO**.

## 2026-08-11 — USDJPY Asia-range frozen three-book forward

- Driver: `live/fx_v2b_asia_range_london_usdjpy_three_book_forward.py` → `THREE_BOOK_FORWARD.md`.
- Locked books: **A** unfiltered `S_3_1_3` · **B** January-only · **C** Jan + roll50 WR40/PF1.
- Shadow OOS (years > 2021): **B wins** N/S 6.56 / net≈+$169k vs C 4.23 / +$102k vs A 5.35 / +$150k.
- Full-sample shadow N/S still **C** 6.07 (stress −$24k vs B −$54k); broker N/S C 7.23 / B 3.35 / A 2.14.
- Jan-only PaperBroker state: `…/states/usdjpy_v2b_asia_range_london_S_3_1_3_jan/` (N/S 3.35, +$183k).
- Verdict **`B_WINS_FORWARD_C_RISK_THROTTLE`**: aligns with FILTER_NULLS; practice demos stay on C; funded sleeve still **NO**.

## 2026-08-11 — USDJPY Asia-range validation gates + filter nulls check-in

- Offline funded-sleeve gates already green (OOS / walk-forward / attribution / path-aware); **funded sleeve still NO**.
- Filter nulls driver `live/fx_v2b_asia_range_london_usdjpy_filter_nulls.py` → `FILTER_NULLS.md`: **RETAIN AS RISK THROTTLE** (matched-exposure + selection-aware fail; circular-shift timing pass; Jan #1/12).
- Validation driver now scrapes live-parity status + OANDA margin ops snapshot into `VALIDATION_GATES.md`.
- `oanda-practice-sync` records `marginUsed` / `marginAvailable` / closeout %; DEMO_FOCUS includes `usdjpy_asia_range_london_oanda`.
- Practice account (shared): NAV≈$102k, marginUsed≈$16.5k, marginAvail≈$85.5k; USDJPY flat until London inject. Demos UP with **50-campaign** shadow seed.
- Open: live `campaign_parity.csv` row-compare after first London campaigns (sit-out candle-sim now wired).

## 2026-08-11 — USDJPY Asia-range funded-sleeve validation gates

- Driver: `live/fx_v2b_asia_range_london_usdjpy_validation.py` → hub `VALIDATION_GATES.md` + attribution/OOS/yearly/decision-tape CSVs.
- Frozen rules locked: `S_3_1_3` + Jan + roll50 WR40/PF1 (no retune).
- Attribution (shadow tape): Jan Δ≈+$29k; PF dominant sit-outs (681); combined not Jan-only (629 extra roll skips).
- Frozen OOS after 2021: taken net≈+$102k **PASS**; yearly stability **PASS** (2022 31% abs share, 7 green years).
- Live-parity: paper/OANDA demos append `campaign_parity.csv`; plugin `session_gate_decision`; research tape `validation_decision_tape.csv`.
- **50-campaign warmup** documented; demos seed last-50 so live is not cold-start.
- Path-aware scrape (promoted hub fills/orders): OCO cancelled/filled counts, fill reasons, adverse-vs-mid, max exposure — weekly post-process source, not retune.
- Stance unchanged: research/practice **PROMOTE**; **funded sleeve NOT YET**.

## 2026-08-11 — USDJPY Asia-range London filtered promote

- **Family:** Asia OR **19:00–03:00** NY → arm v2b OCO at London **03:00** → flatten **11:59** (`session_or_ranges` on `v2b_scaleout`).
- Multi-pair majors hub: only USDJPY green (`live/state/fx_v2b_asia_range_london/`).
- USDJPY sizing sweep (`…/fx_v2b_asia_range_london_usdjpy_sizing/`): unfiltered leaders `S_0_5_0` N/S 2.18, `S_3_1_3` 2.14.
- **Filters** (`…/fx_v2b_asia_range_london_usdjpy_filters/`): January blackout + shadow roll50 WR≥40%/PF≥1 on **unfiltered** campaign book → filtered `S_3_1_3` N/S **7.23** (+$178k / −$25k). See `FILTERS.md`.
- Plugin: `skip_entry_months` + `shadow_roll_*` / `shadow_campaigns_path` on `v2b_scaleout`; helper `live/asia_range_shadow.py`.
- **Live demos:** `demo-usdjpy-asia-range-{paper,oanda}` → `live/demo/usdjpy_asia_range_london_{paper,oanda}/` (running).
- Tracker + skills: month + shadow WR/PF filters are default decision tools for similar sleeves.
- Ranking note: daily London Asia-OR sleeve (USDJPY); not interchangeable with Monday OR weekly `M2_S3_R1` (N/S 8.20) — both promoted, different clocks.

## 2026-08-10/11 — London FX exploration (mostly REJECT)

Broker-like majors/CFD/metals screens under `live/state/`. **Promote path emerged only from Asia-range USDJPY + filters.**

| Hub | Stance | Top line |
|-----|--------|----------|
| `fx_v2b_london_ungated` | REJECT | FX red; indices soft-negative |
| `fx_v2b_london_prior_opposed` | RESEARCH / not promote | NAS100 N/S **8.38**, US30 **6.23** (thin sample); FX red |
| `fx_v2b_london_prior_aligned` | REJECT | All red |
| `fx_v2b_london_2h_or` (03–05) | REJECT FX; CFD soft | NAS100 1.38 / US30 1.19; majors ≤−0.9 |
| `fx_v2b_london_4h_or` (03–07) | REJECT FX; US30 soft | US30 1.57 / 1.34; majors red |
| `fx_v2d_london` | REJECT | All red |
| `fx_v2b_london_fbo` | REJECT | All red |
| `fx_ny_liquidity_grab_london` | REJECT | All red |
| `fx_london_sweep_reversal` | REJECT | USDJPY N/S 0.05; EUR/GBP red |
| `fx_v2b_asia_range_london` | → sizing → filters | USDJPY only green (S_1_1_3 N/S 2.03) → **promote filtered S_3_1_3** |

Deep-check / win-loss charts on asia `S_1_1_3` and sweep USDJPY under those hubs’ `deep_check/` / `winloss_charts/`.

## 2026-08-08 — ST+PMC live demos: promote 3R + 2R→10R

- Updated fair-control tracker notes (US30 N/S 29.4, NAS100 N/S 19.6 lot-correct).
- New demos for **2R→10R runners** (max 3; TP1 + runner@2R + runner@10R; BE after TP1):
  `demo-us30-hourly-st-pmc-2r10r-{paper,oanda}`,
  `demo-nas100-hourly-st-pmc-2r10r-{paper,oanda}`.
- Commons: `us30_hourly_st_pmc_common.py` / `nas100_hourly_st_pmc_common.py` book registry.
- Indefinite not demoed (inventory sleeve). Sync map + demo README updated.
- US30 indef portfolio risk profile: `live/state/us30_st_pmc_runner_variants/INDEF_PORTFOLIO_PROFILE/`
  (stress DD −$31.2k as sleeve risk unit; scale = budget / |stress|).
- FX/index/metals runner hub in flight: `live/state/fx_index_metals_st_pmc_runner_variants/`
  (NAS100 done; EUR/GBP/USDJPY mid-run; metals queued; SPX500 skipped).

## 2026-08-08 — Lot-correct multi-campaign accounting (BUGFIX)

Indefinite ST+PMC runner books (45–137 concurrent same-direction units) had **contaminated** FIFO nets/stress: `units_from_live_fills` paired exits across `trade_id`s, inventing multi-thousand-point “losses” on BE runners and a false NQ indef +$4.57M / N/S 2.35.

- `units_from_live_fills`: match **within `trade_id`**; optional hard-stop / BE-after-TP1 metadata.
- `audit_units`: **reachable** intrabar stress (clip to live stop; gap-open fill).
- StrategyPlugin ST+PMC audit path: force-mark leftover open lots at final sample close.
- Post-process: `live/indefinite_lot_accounting.py` → continuous + forced-flat + reachable vs raw stress (`LOT_CORRECT_ACCOUNTING.md`).
- **Rankable:** fair 3R and 2R→10R. **Not rankable yet:** indefinite (separate inventory sleeve until forced-flat figures reviewed).

## 2026-08-07 — HTF lookahead fill on 1m-tape replays (BUGFIX)

- Bug: `_replay_hourly_with_1m` (and EURUSD day-bias DCA broker) called
  `Engine.process_bar` on **1h** bars before the 1m tape, so PaperBroker matched
  resting limits against the **full hour OHLC at the hour timestamp** — fills
  appeared before price touched on 1m (same-bar entry+target common).
- Fix: `Engine.process_bar(..., broker_fills=False)` for HTF signal bars; 1m tape
  owns fills. Paper ST+PMC demos use the same rule on completed 1h bars.
- Platform §6 note + `test_htf_signal_bar_does_not_lookahead_fill_when_broker_fills_disabled`.
- Re-run required for US30/NAS100 `*_1mfill*` hubs and runner variants.

## 2026-08-04 — structure VWAP scale-in (FAIL)

- Plan `vwap_scalein`: spaced session-VWAP slices inside structure (5×3ct,
  ≤1/15m); SL at structure extreme; 15m reclaim re-arm after stop-out; ladder
  +25→±12 / +50 / +200; fav_be; RTH EOD flatten.
- Analytic NQ 2020+: **−$6.44M PF 0.171** (13898; avg 1.14 slices).
- PaperBroker: **−$1.11M PF 0.044** (267 camps / 909 units). DSR **TRL-2026-00086**.
- Hubs: `structure_program_st/vwap_scalein/`, `structure_program_st_broker_vwap_scalein/`.
  Family still PARKED.

## 2026-08-04 — touch_st_align invalidity + fade20 (FAIL)

- Invalidity audit: ~37% of touch_align broker fills still/deep through structure
  at entry (through −$651k). Hub: `…/invalid_audit/`.
- fade20 (through≥20m → fade limit @ key ±25): analytic +$670k PF1.34 → broker
  **−$871k PF0.75** (fade legs −$593k WR10%). DSR TRL-2026-00085. Still PARKED.

## 2026-08-03 — touch_st_align (analytic promise → broker FAIL)

- New plan: structure touch+through → ST flip aligned → market; SL=ST trail;
  +25 scale→±12 SL; then +50/+200; fav_be. Analytic NQ +$1.37M PF 1.30 WR 58%.
- PaperBroker: **−$1.25M PF 0.84** (1391 camps). Hold≤1 ~1% (entry timing fixed)
  but managed path still loses. DSR TRL-2026-00084. Charts 100W/100L under
  `live/state/structure_program_st_broker_touch_align/trade_charts/`.

## 2026-08-03 — Structure-only resting + v2b level align (FAIL)

- Plugin: `signal_source=structure_only` resting limit @ structure (no ST arm);
  guards one-shot submit / non-marketable / consume-key after fill|blow.
- PaperBroker NQ scale_run r8 fav_be: **−$2.13M PF 0.185** (493 camps) —
  worse than ST-gated −$103k. DSR TRL-2026-00083 (00082 invalid churn).
- v2b align: keys **against** first break 77.6%; ~7% in 0–2R when aligned.
  Hubs: `structure_program_st_broker_struct_v2/`, `structure_program_st/v2b_align/`.

## 2026-08-03 — Structure-program ST `scale_run` broker gate (FAIL)

- **Analytic** `structure_sl_scale_run` (NQ): 15ct ladder 5@+22/+50/+200, fav ST→BE;
  +$2.03M PF 9.6; winners hit 25/100/200 at 96%/61%/40%. Gate evidence that fav
  ST-flips truncate runners: `live/state/structure_program_st/structure_sl_scale_run/GATE.md`.
  Path writeup: `live/state/structure_program_st/RESEARCH_PATH.md`.
- **Plugin** `structure_program_st` plan `scale_run` + `st_flip_mode=fav_be`
  (no EOD flatten). Replay: `live/structure_program_st_replay.py --plan scale_run --risk-pts 8`.
- **PaperBroker NQ** (`live/state/structure_program_st_broker_scale_run/`):
  **−$102.6k PF 0.70** (228 trades) — fails promotion. Adverse `st_flip` + risk
  stops dominate; only 20 runner units. Split15 broker variants also failed earlier
  (always −$130k / adverse −$204k / after_n10 −$232k / off −$247k).
- DSR **TRL-2026-00079** pre-registered then COMPLETE. Family parked / research-only.

## 2026-08-02 — FX turtle soup + Plan C OR profiles (2026H2fx)

- **FX turtle soup** (`live/fx_turtle_soup_study.py`, clocks in `live/fx_or_markets.py`):
  same R/5 soup geometry on US30/NAS100 RTH, EURUSD London+NY OR, USDJPY NY,
  XAU NY. Index CFD OR books dead; EURUSD London OR+wick25 +$20.3k / PF 1.25
  (9/24 neg years) kept as research lead only — not promote. Hub:
  `live/state/fx_turtle_soup/`.
- **Plan C OR profile tables** (`--asof 2026H2fx`): US30/NAS100 match NQ
  headline chains within ~2–4 pts; EURUSD/USDJPY/XAU show much higher
  P(1R|break) / P(2R|1R). Join to ST+PMC 1mfill (`live/fx_or_profile_join.py`):
  US30/NAS100 flat-gap and q4 edges are *positive* vs all — **do not import**
  NQ P1/P3 overlays onto those CFD books. Hub:
  `live/state/or_profile_engine/2026H2fx_PLAN_C.md`.

## 2026-08-02 — HTF turtle soup parked; P8 runner ladder rejected; P9 reverse≤12:00 promoted

- **HTF turtle soup** (`live/htf_turtle_soup_study.py`): same close5 OUT→IN →
  soup-the-swing geometry, but level = prior 3d / 4w / 2m high-low; risk from
  that day's OR. Daily & monthly books negative; weekly_4 + wick≥0.25R nets
  +$31.5k / PF 2.24 but 10/17 neg years (2026-dominated) — parked.
- **Plugin knobs:** `runner_target_r_mult` (runner TP at NR) and
  `reverse_only_when` + `session_or_width_q` on `v2b_scaleout`.
- **P8 runner ladder** (chain≥0.30 → 3R runner; chain<0.18 → no runner):
  REJECTED on NQ validation ($316k vs $389k baseline). DSR TRL-2026-00066/70.
- **P9 reverse_only_when time≤12:00:** PROMOTED overlay — NQ +$29.6k net vs
  baseline, MNQ +$3.2k; both improve N/S slightly. q1-only rejected.
  Next natural stack: P5 (flat-gap skip + q4 no-runner) + P9_time_1200.
  Validation hub: `live/state/or_profile_engine/v2b_join/2026H2/validation/`.

## 2026-08-02 — Q1 fakeout satellite + v2b time gate: both causally REJECTED; plans queued

- **New StrategyPlugin** `q1_fakeout_reversal` (`live/strategies/q1_fakeout_reversal.py`,
  registered in `live/registry.py`): on q1-OR-width days (trailing-250 causal
  in-plugin history), a morning touch break failing on a 5m close inside
  within 2 candles is reversed at market; stop at the failed extreme, TPs at
  opposite boundary / opposite 1R. All thresholds a priori from the stable
  cells; DSR TRL-2026-00062..65 registered pre-review.
- **Verdict** (driver `live/q1_fakeout_satellite_replay.py`, NQ 2010–2026 +
  MNQ, hardened realism): NOT promotable — NQ split $9.9k/447 trades
  (PF 1.089, N/S 0.59, 8 negative years), MNQ flat/negative. The 0.92 flip
  cell is real but stop-clipped (32–41% win) and already harvested by v2b's
  reverse leg. Hub: `live/state/q1_fakeout_satellite/`.
- **New v2b config flag** `entry_cutoff_time` (`v2b_scaleout`): entry stops
  expire at the cutoff (NY) and arming stops after it; exits unchanged;
  default unset = legacy. Causal validation as P6 (alone) and P7 (stacked on
  P5) in `or_profile_v2b_join validate`: **REJECTED** on both markets
  (NQ $359.6k vs $389.4k baseline; P7 $252.3k vs P5 $366.8k) — the reverse
  leg monetises late weak breaks. P5 stays the promoted overlay.
- **Loss autopsy** (`live/q1_fakeout_loss_autopsy.py`, 447 NQ trades,
  1m-tape what-ifs + 100/100 loser/winner charts): 57.7% of stops are
  directional invalidation (orig break resumes to its own 1R), 35.7%
  shakeouts, median 6 min to stop. Deep invalidation stops raise TP rate to
  62.6% but 2.6× risk halves net (PF 1.04); retest entries PF 1.02–1.17
  (pennies); limit-at-failed-extreme and London/5m-swing entries negative
  (adverse selection). **Satellite binned per protocol** — majority of
  stops are true invalidation. `live/state/q1_fakeout_satellite/autopsy/`.
- **Structure follow-up** (`live/q1_fakeout_structure_followup.py`): the
  close5-confirmed boundary fade (touch break → 5m close outside → 5m close
  back inside → limit at the boundary) lifts PF to 1.74 (187 fills) but is
  regime-concentrated — >100% of 16-yr net from 2021/23/24, 6/16 negative
  years, 2010–2020 flat — fails the stability bar. The invalidation add-on
  at OR mid is REJECTED with a conditioning correction: unconditional
  first-touch after failure is 62.9% opposite boundary vs 34.0% orig 1R
  (the 57.7% figure was losers-only), so adding with the break fights the
  majority path (PF 0.95). Satellite stays binned.
- **Queued frozen plans** (`live/specs/OR_PROFILE_NEXT_PLANS.md`): runner
  ladder from the extension chain, asymmetric reverse leg
  (`reverse_only_when`), FX/CFD rollout of the OR-profile stats.
- Combined book + these verdicts promoted in `STRATEGY_TRACKER.md`
  ("Combined book + OR-profile follow-ups").

## 2026-08-02 — Combined book: prior-opposed RL core + non-gate v2b satellite (causal)

- **Driver** (`live/v2b_combined_book_replay.py`): core = promoted
  prior-opposed resting-limit S_1_1_3 book (own Engine+PaperBroker fills);
  satellite = all-days v2b S_1_1_3 **re-replayed** via Engine+PaperBroker,
  `regime_dates` restricted to days with **no gate limit resting at 09:45**
  (`available_at_ts` from the core's `dynamic_sizing_events`) plus the
  OR-profile flat-gap skip. Merged units audited on one union 1m bar tape.
- **NQ** (2021-03→2026-03): core $1.331M / −$68.6k stress / **N/S 19.4**;
  naive stack N/S 13.1; **core + complement satellite + flat-gap skip
  $1.921M / −$85.3k / N/S 22.5** — +44% net AND better ratio than the core.
- **MNQ**: identical ordering — core 18.4 → combo+skipflat **21.3**
  ($183.0k / −$8.6k). Hubs: `live/state/{nq,mnq}_v2b_combined_book_causal/`.

## 2026-08-02 — OR Profile Probability Engine → v2b policies (NQ/MNQ/YM/MYM)

- **Engine** (`live/or_profile_engine.py`): batch replay of 1m RTH tapes;
  per session builds the 09:30–09:45 OR (same defs as `v2b_scaleout`: R = OR
  width, targets = boundary ±1R/2R/3R), walks a causal event state machine
  under dual break triggers (`touch` = 1m pierce matching v2b stop fills,
  `close5` = 5m close outside), labels terminal day profiles and emits
  conditional probability tables (Wilson 95% CI, yearly stability slices).
  Sessions walked: NQ 3,987 (2010–2026), YM 3,963, MYM 1,698, MNQ 1,245.
  Refresh is one command: `python -m live.or_profile_engine --markets nq mnq
  ym mym --asof <tag>`. Hub: `live/state/or_profile_engine/<mkt>/2026H2/`.
- **Cross-market invariants:** P(1R|touch break) 0.54–0.56, P(2R|1R) ≈0.49,
  P(re-enter OR|break) 0.88–0.91 on all four markets. Stable NQ edges (sign
  holds ≥70% of years): late breaks 10:30–12:00 hit 1R only **0.29** vs 0.54
  pooled (16 yrs); wide-OR q4 P(2R|1R) **0.37** vs 0.50 (16 yrs); narrow-OR
  q1 failed breaks flip to opposite break **0.92**.
- **v2b join + policies** (`live/or_profile_v2b_join.py join`): joined touch
  sessions to `S_1_1_3` tapes. Fit ≤2024-12-31: flat-gap sessions (|gap| <
  0.1× prior range, knowable 09:45) −$211/session NQ, negative every year;
  MNQ agrees. Frozen policies: **P1** skip flat-gap, **P3** no-runner (1/1/0)
  on q4 OR-width, **P4** early-cut analytic (failed breaks re-enter ≤2×5m,
  −$4.8k/session NQ), **P5** = P1+P3. Size-up (P2) found no stable cell.
- **Causal validation** (`validate`, Engine+PaperBroker, hardened realism,
  2025-01→2026-06): NQ P1 **$414.0k** vs baseline $389.4k on 38 fewer
  sessions (net/session +27%); P3 net flat with stress DD −24%; P5 best PF
  1.446 / net-stress 5.3 vs 3.6. MNQ same ordering. Rolling refit
  (≤2025-06-30 → validate 2025-07+): NQ P1 again beats baseline (+$19.5k);
  policies structurally stable ⇒ semi-annual refresh cadence confirmed.
  Hub: `live/state/or_profile_engine/v2b_join{,_refit}/2026H2/validation/`.

## 2026-07-30 — ST+PMC 1mfill causality + live demos (US30 + NAS100)

- **Causality:** Hourly OHLC fill resolution overstates ST+PMC 50/150 on US30
  (same-bar entry+target when H/L both touch). Fair control with StrategyPlugin
  + 1m fill tape: N/S **10.34** (+$20.4k / −$2.0k) vs hourly **3.91**. Retest
  adds modest; BB-add ×3 (N/S 6.18) **worse than 1mfill**. Artifacts:
  `live/state/us30_st_pmc_retest_add_experiment/`.
- **Cross-market 1mfill** (`live/st_pmc_1mfill_cross_market.py`): YM/MYM/NQ/MNQ
  strong; **NAS100 +$9.5k N/S 4.59** (only profitable FX/index CFD); EURUSD /
  USDJPY negative on 50/150 pips. Metals on same 50/150 pts: XAU N/S **0.16**
  (not live); XAG 0 closed units (stop scale unusable) — keep metals on yearly
  ORB / ST+PMC MA-bull.
- **Live demos:** US30 paper+OANDA restarted on fair-control config
  (`fill_tape=1m`, no BB/retest). NAS100 paper+OANDA added — seed 1h from
  `fx/nas100_1h.csv`, inherit 1m bars from running `nas100_v2b_*` demos.
  CLI: `demo-nas100-hourly-st-pmc-{paper,oanda}`.

## 2026-07-21 — Monday OR Phase 2 extended (GBP/AUD/XAU; ex-silver)

- Ran Phase 2 robustness on **GBPUSD `M1_S1_R2`**, **AUDJPY `M1_S2_R2`**,
  **XAUUSD `M2_S2_R3`**. Silver excluded.
- Sub-periods: AUDJPY **PASS** 3/3; XAU **PASS** 2/3; GBPUSD **FAIL** 1/3
  (same post-2019 softness as EURUSD).
- DD sensitivity: all three tags **PASS** (±30% N/S band).
- Specs + deployment rules updated; AUDJPY optional satellite; XAU heat caution;
  GBP paper-only. Hub: `live/state/monday_or_phase2/`.

## 2026-07-21 — Monday OR Phase 2 hardening complete

- Locked pair tags (`live/monday_or_phase2_tags.py`): EURUSD `M1_S2_R2`,
  USDJPY `M2_S3_R1` / alt `M2_S3_R2`. Wired into `fx_monday_or_breakout_broker`.
- Robustness (`live/monday_or_phase2_robustness.py`): sub-periods, clustering,
  DD sensitivity (25/45, 35/55). Hub: `live/state/monday_or_phase2/`.
- **USDJPY PASS** (3/3 slices, sensitivity OK) → live/paper eligible under 3–5M.
- **EURUSD paper-only** (2020–22 / 2023+ slices negative) despite full-sample N/S 1.74.
- Specs + deployment rules + STRATEGY_TRACKER report checklist closed.
  Phase 3 = USDJPY-first track-record.

## 2026-07-21 — Monday OR sizing sweep all FX + metals

- Extended broker Phase 1 to **GBPUSD, AUDJPY, XAUUSD, XAGUSD** (27 cells each).
  Hub: `live/state/monday_or_sizing_sweep_broker/SUMMARY_ALL.md`.
- Cross-pair #1 by N/S: USDJPY `M2_S3_R1` **8.20** · GBPUSD `M1_S1_R2` **2.67** ·
  XAUUSD `M2_S2_R3` **1.90** (high heat) · AUDJPY `M1_S2_R2` **1.83** ·
  EURUSD `M1_S2_R2` **1.74** · XAGUSD fail (−0.97).

## 2026-07-21 — Monday OR sizing sweep through broker

- Ran all 27 Phase 1 cells × EURUSD + USDJPY via Engine + PaperBroker
  (`live/monday_or_sizing_sweep_broker.py`). Ranked by ≈USD Net/Stress.
- **EURUSD #1 `M1_S2_R2`**: N/S **1.74** (+$123k / −$71k) — confirms pandas winner;
  **beats ST+PMC 1.49**. Baseline `M1_S1_R1` was 0.83.
- **USDJPY #1 `M2_S3_R1`**: N/S **8.20** (+$219k / −$27k); near-tie `M2_S3_R2` at 8.19.
  Pandas pick `M3_S3_R2` is broker #3 (7.54). EURUSD light-sidecar is weak on USDJPY.
- Hub: `live/state/monday_or_sizing_sweep_broker/INDEX.md`. Docs: MONDAY_ORB_FAMILY,
  RESEARCH, STRATEGY_TRACKER Forex leaderboard.

## 2026-07-20 — Monday OR sizing sweep Phase 1

- Adapted generic sizing plan to **shifted-primary** sidecar (not same-direction
  SL re-entry). Dimensions: main DD-split (M*), shifted size (S*), max primary
  trades/week (R*). Driver: `live/monday_or_sizing_sweep.py`.
- Phase 1 (27 cells): EURUSD winner **`M1_S2_R2`** CE **3.28** (vs 2.21 baseline);
  USDJPY winner **`M3_S3_R2`** CE **13.37** (vs 8.90). Theme: max primary/week
  2→3 helps; EURUSD prefers lighter shifted, USDJPY smaller main + heavier shifted.
- Artifacts: `live/state/monday_or_sizing_sweep/`, `…_usdjpy/`, `PHASE1_RESULTS.md`.

## 2026-07-20 — FX Monday OR breakout (research → StrategyPlugin → cross-pair)

- Built **Monday opening-range breakout** family on EURUSD 15m: Mon H/L → Tue–Fri
  close breakout → **3** lots, drop **2**@30% DD, cut **1**@50% (no runner), SL=1R
  TP=2R, max 2 primary/week. HTF skip when 1h MA50/150 **and** OBV×SMA20 both opposed.
- Sidecar path: reverse fades tested; **parallel shifted primary** (failed MonH →
  same structure at MonL, and mirror) is research CE leader at **2.21** Net/|DD|
  (+$124.6k / −$56.4k closed). Exclusive-wait shifted rejected (1.89).
- New plugin `monday_or_breakout` + driver `live/fx_monday_or_breakout_broker.py`.
  Broker-like (1-tick slip, $1.50/unit) across `fx/raw`: **USDJPY 4.27**, **GBPUSD 1.87**,
  AUDJPY 1.07, XAU 1.04, **EURUSD 0.83**, XAG −1.00 (≈USD N/S). EURUSD does **not**
  beat promoted ST+PMC intraday (1.49); USDJPY/GBPUSD are the viability story.
- Docs: `live/state/eurusd_monday_or_breakout_15m/{MONDAY_ORB_FAMILY,RESEARCH}.md`,
  `live/state/fx_monday_or_breakout_broker/{SUMMARY,PROGRESS}.md`, STRATEGY_TRACKER
  Forex section. USDJPY W/L charts: `…/charts_usdjpy/{winners,losers}/`.

## 2026-07-16 — Cross-market resting-limit hour-complete + lookahead re-review

- NQ hour-complete baseline re-reviewed: **SOLID** for minute-by-minute execution
  (`LOOKAHEAD_REVIEW.md`). No remaining gate lookahead; residual risks are OHLC
  path ambiguity and cancelled-ST gate semantics.
- Re-ran MNQ / YM / MYM with the same gate. ES blocked (missing 1m DBN).
  Cross-market: `live/state/v2b_prior_opposed_resting_limit_cross_market/`.
  | Market | Trades | Net | Stress | Net/Stress |
  |---|---:|---:|---:|---:|
  | NQ | 432 | $1,330,920 | -$68,610 | 19.40 |
  | MNQ | 428 | $128,360 | -$6,960 | 18.44 |
  | YM | 436 | $289,225 | -$33,894 | 8.53 |
  | MYM | 423 | $22,101 | -$3,417 | 6.47 |

## 2026-07-16 — Resting-limit hour-complete baseline (remove left-label lookahead)

- Gate availability for `resting_limit` is now `live_after_ts + 1h` (ST hour
  complete), matching when ST+PMC would actually post. Left-label mode kept as
  `resting_limit_left_label` diagnostic.
- NQ causal baseline: **432** / **$1,330,920** / **-$68,610** stress / **19.40**
  Net/Stress — slightly beats left-label **$1,321,745 / 19.26**.
- Early-sleeve recovery: **103/104** former early sessions kept via delayed arm
  (median arm +60m, median entry +0). Post-hoc “drop early → $753k” was the wrong
  counterfactual. Provisional confirm-60m does not beat the gated baseline.
- Artifacts: `live/state/nq_v2b_prior_opposed_causal_proxies/resting_limit/`,
  `.../early_pnl_recovery/`, `.../resting_limit_left_label_diagnostic/`.

## 2026-07-15 — NQ prior-opposed gate-timestamp correction

- Timing autopsy showed ~76–78% of the banked NQ prior-opposed net came from
  v2b entries before the true 1m ST fill was knowable (hourly left-label fill
  stamps). Artifacts under `live/state/nq_v2b_prior_opposed_timing_study/` and
  `live/state/nq_v2b_prior_opposed_causal_proxies/`.
- **NQ promotion candidate:** `gate_mode=resting_limit` — arm after opposite ST
  entry limit is posted (`live_after_ts`). **434** campaigns / **$1,321,745** /
  **-$68,610** MTM stress / **19.26** Net/Stress. Still filters causally
  (**434 / 1164** regime days).
- Strict 1m-touch fill gate: **$225,825** / **-$153,087** MTM / **1.48** Net/Stress.
- Provisional + invalidate 60m: **$467,748** / **-$131,315** MTM / **3.56** Net/Stress.
- Legacy hourly fill-stamp banked folder demoted to diagnostic. Docs updated in
  `STRATEGY_TRACKER.md`, `README.md`, and related INDEX/pitch artifacts.

## 2026-05-20 — Broker realism + risk projection fixes (run #1)

Scope: paper broker fill realism, risk OCO collapse, audit fee support, and
plumbing through the existing replay drivers. The Tradovate live adapter is
still inert (no live routing). All edits keep test parity (`pytest -q
potions/live/tests` → `6 passed`).

### Broker (`potions/live/broker.py`)

- Added `slippage_ticks`, `tick_size`, and `strict_moc` parameters to
  `PaperBroker.__init__`. Default `slippage_ticks=0` preserves legacy tests; the
  replay drivers (`broker_like_replays.py`, `monthly_orb_overlap_st_retest_replay.py`,
  `v2b_strategy_replay.py`, `v2b_strategy_cross_market_replay.py`,
  `v2b_clean_break_replays.py`) now default to **1 tick** of adverse slippage
  on market and stop fills.
- Per-instrument tick sizes live in `DEFAULT_TICK_SIZE` (NQ/MNQ/ES/MES = 0.25,
  YM/MYM = 1.0); per-call overrides are merged on top.
- **Stop gap-through fix.** `_base_fill_price` now returns
  `max(stop_price, bar.open)` for buy-stops and `min(stop_price, bar.open)` for
  sell-stops, so a stop that gaps through fills at the open instead of the
  trigger price. This was the largest single source of optimism in the prior
  implementation. Slippage is layered on top of the gap-adjusted price.
- **Stop-first same-bar ordering.** `_priority_sorted_active_ids()` enforces
  deterministic intra-bar order: `market` → `stop` → `limit` → `market_close`.
  This makes same-bar stop+target races pessimistic for protective exits, and
  replaces the previous implicit dict-insertion order.
- **Tighter `market_close` semantics.** When `strict_moc=True`, `market_close`
  orders only fill on a bar whose timestamp exactly matches
  `order.live_after_ts`, preventing accidental lookahead from intraday
  strategies that misuse MOC. Daily strategies (where bar.ts is the date)
  behave identically because they set `live_after_ts=bar.ts`.

### Risk manager (`potions/live/risk.py`)

- Replaced the signed-quantity projection with `_projected_exposure_with_intent`,
  which groups submitted entry orders by `oco_group` (or per-order id when
  there is no OCO) and counts only the **largest** leg per group. This fixes
  two real bugs:
  1. Same-side OCO peers (e.g., two `buy stop` legs sharing an OCO group) used
     to be double-counted and could falsely trip `max_contracts_exceeded`.
  2. Opposite-side OCO peers (long + short on the same range) only passed
     before because their signed quantities happened to cancel — a fragile
     coincidence that broke as soon as both legs had the same side or
     different sizes.
- The new projection is conservative: `open_position_abs + sum(max-per-group)`.

### Replay audit (`potions/live/replay_audit.py`)

- `audit_units(..., fee_per_unit: float = 0.0)` now subtracts a per-unit
  round-trip fee from realized P/L every time a unit closes. Drawdowns and
  Net/Stress-DD ratios reflect fee drag, not just the headline net. Default
  remains `0.0` so other callers keep their existing semantics until they
  opt in.

### Engine (`potions/live/engine.py`)

- `Engine(..., slippage_ticks, tick_size, strict_moc)` threads the broker
  realism knobs through default `PaperBroker` construction. Callers that pass
  an explicit `broker=` keep full control.

### Drivers

- `broker_like_replays.py`
  - New module constants `DEFAULT_SLIPPAGE_TICKS=1.0` and
    `DEFAULT_FEE_PER_UNIT=1.50`.
  - `run_broker_like_replays` and `_write_summary` thread both knobs through
    to the engine and the audit, and record them in `SUMMARY.md`.
- `monthly_orb_overlap_st_retest_replay.py`
  - Same realism defaults; engine constructed with `slippage_ticks=1.0`; audit
    now passes `fee_per_unit=1.50`.
- `v2b_strategy_replay.py`, `v2b_strategy_cross_market_replay.py`,
  `v2b_clean_break_replays.py`
  - `Engine(..., slippage_ticks=1.0)`. Their bespoke
    `fast_intraday_audit` already deducts `FEE_PER_UNIT`, so no audit change
    needed.

### Strategy hardening

- `strategies/monthly_orb_overlap_st_retest.py` raises an `Alert` of level
  `warning` at construction if `daily_close_4h_ts` is empty. This is a no-op
  when the replay driver populates the list, but surfaces the missing
  scheduler input the moment the strategy is enabled live without it.

### Not yet addressed (documented, deferred)

- Tradovate live adapter is still inert.
- Bar-timestamp comparisons in `_ts_after` / `_ts_before` still use string
  ordering; safe within a single timeframe, fragile across mixed daily +
  intraday + timezone formats. Acceptable for the current configurations and
  flagged for a future datetime-based rewrite.
- Partial fills for parent entry orders are not modeled; first touch fills
  100% of size. Material for large-size ES/YM only.
- No bid/ask spread, no exchange halt or LULD handling.
- Margin / day-trade-buying-power / daily loss cap not in the risk manager.

## Re-runs after the realism fixes (run #1)

### `broker_like_replays` (daily ORB / yearly ORB / ATR Supertrend)

Re-ran the full daily cross-market matrix end-to-end with `slippage_ticks=1`
and `fee_per_unit=1.50`. Top of post-fix ranking
(`potions/live/state/broker_like_replays/SUMMARY.md`):

| Rank | Candidate | Instrument | Units | Net | Stress DD | Net/Stress |
|---:|---|---|---:|---:|---:|---:|
| 1 | Yearly ORB scaleout3 | ES | 219 | $328,727.75 | $-40,403.00 | 8.14 |
| 2 | Yearly ORB scaleout3 | NQ | 204 | $850,314.00 | $-106,720.00 | 7.97 |
| 3 | Yearly ORB scaleout3 | YM | 243 | $288,756.75 | $-39,810.00 | 7.25 |
| 4 | Yearly ORB scaleout3 | MNQ | 72 | $67,942.12 | $-10,669.00 | 6.37 |
| 5 | ATR daily ladder 1/1/2/2/2 10-max | NQ | 402 | $1,572,142.00 | $-255,950.00 | 6.14 |
| 6 | ATR daily ladder 1/1/2/2/2 10-max | MNQ | 162 | $146,875.00 | $-25,610.00 | 5.74 |
| 7 | ATR daily 3-initial 10-max | NQ | 623 | $1,717,280.50 | $-309,068.50 | 5.56 |
| 8 | ATR daily 3-initial 10-max | MNQ | 233 | $159,819.00 | $-29,350.50 | 5.45 |
| 9 | Yearly ORB 20% range-close | NQ | 138 | $741,289.25 | $-141,210.00 | 5.25 |
| 10 | Yearly ORB 20% range-close | MNQ | 30 | $66,845.25 | $-14,141.00 | 4.73 |

Snapshots of the pre-fix table are preserved alongside as
`summary_before_realism_fixes.csv` and `SUMMARY_before_realism_fixes.md` for
audit. Note: the snapshot pre-dates *this* commit's realism fixes but
post-dates the earlier OCO/range-close strategy edits from this session, so
slug-level deltas mix the strategy hardening with the realism effects.

### `monthly_orb_overlap_st_retest_broker_like` (4h, all six markets)

Re-ran with `slippage_ticks=1`, `fee_per_unit=1.50`. The MNQ+NQ pass was
re-run alongside the daily replays; ES/MES/YM/MYM were re-run next; finally
all six audits were combined into a single `SUMMARY.md`.

| Market | Net (before) | Net (after) | Δ Net | Stress DD (before) | Stress DD (after) |
|---|---:|---:|---:|---:|---:|
| MNQ | $73,523 | **$60,325** | -$13,198 (-18.0%) | -$18,348 | -$20,428 |
| NQ  | $787,811 | **$549,976** | -$237,835 (-30.2%) | -$108,655 | -$127,455 |
| ES  | $322,847 | **$135,734** | -$187,113 (-57.9%) | -$76,882 | -$101,515 |
| YM  | $247,382 | **$15,090** | **-$232,292 (-93.9%)** | -$54,030 | -$46,115 |
| MYM | $14,043 | **$9,813** | -$4,231 (-30.1%) | -$5,053 | -$5,325 |
| MES | $8,744 | **$2,613** | -$6,131 (-70.1%) | -$7,828 | -$10,344 |

That ~94% YM and ~58% ES erosion is dominated by stop gap-through; both
markets see frequent 4h-bar gaps that the old broker masked. NQ/MNQ stay
materially positive but lose ~18-30% of net.

### `v2b_clean_break_broker_like` (5m, MNQ + NQ, four variants each)

| Market | Variant | Net (before) | Net (after) | Δ Net |
|---|---|---:|---:|---:|
| MNQ | Bullish 2R/RL | $9,498 | **$8,878** | -$621 |
| MNQ | 09:45 fourth RL | $5,110 | **$4,712** | -$399 |
| MNQ | 09:45 fourth boundary | $1,554 | **$1,128** | -$425 |
| MNQ | 09:45 fourth ladder3 | $2,363 | **$1,086** | -$1,276 |
| NQ  | Bullish 2R/RL | $112,026 | **$93,097** | -$18,930 (-17%) |
| NQ  | 09:45 fourth RL | $85,804 | **$75,125** | -$10,680 |
| NQ  | 09:45 fourth boundary | $31,334 | **$20,054** | -$11,280 |
| NQ  | 09:45 fourth ladder3 | $62,206 | **$28,406** | -$33,800 (-54%) |

Net read: the 09:45 ladder-3 runner gets the worst realism cost because it
holds the most contracts through stop gap-through events. Broad bullish
2R/RL still survives with attractive Net/Stress (MNQ 4.40, NQ 3.79).

### `v2b_strategy_plugin_replay` (1m MNQ, two modes)

| Mode | Net (before) | Net (after) | Δ Net | Net/Stress before → after |
|---|---:|---:|---:|---|
| oco_then_reverse | $34,444 | **$24,770** | -$9,675 (-28%) | 5.87 → 3.92 |
| strict_long_then_short | $18,927 | **$12,688** | -$6,239 (-33%) | 3.07 → 1.73 |

### `v2b_strategy_plugin_cross_market_requested` (1m all six markets, start 2021-03-04)

| Market | Net (before) | Net (after) | Δ Net | Net/Stress before → after |
|---|---:|---:|---:|---|
| NQ  | $389,026 | **$299,477** | -$89,549 (-23%) | 6.61 → 4.69 |
| MNQ | $34,444 | **$25,053** | -$9,392 (-27%) | 5.87 → 3.97 |
| YM  | $76,271 | **$26,930** | -$49,341 (-65%) | 1.47 → 0.38 |
| ES  | $63,239 | **-$27,929** | -$91,169 (flips losing) | 0.87 → -0.24 |
| MYM | $4,092 | **-$198** | -$4,290 (flips losing) | 0.60 → -0.02 |
| MES | $1,466 | **-$2,797** | -$4,263 (flips losing) | 0.27 → -0.38 |

Net read: under realism, only **NQ and MNQ** keep meaningful V2B edge. ES,
MYM, and MES flip to net-negative; YM goes from "weak positive" to
"essentially flat with 35% more stress DD".

### Strategy tracker

`potions/mnq/case_studies/STRATEGY_TRACKER.md` has been updated end-to-end
with the new numbers and a banner pointing to this changelog. Pre-fix copy
preserved at
`potions/mnq/case_studies/STRATEGY_TRACKER_before_realism_fixes.md`.

### Pre-fix artifacts preserved

Every replay state directory now has `*_before_realism_fixes.csv` and
`*_before_realism_fixes.md` alongside the new `summary.csv` /
`SUMMARY.md` so the impact is auditable per row.

### Chart regeneration (2026-05-21)

All chart builders gained a `REALISM_CAPTION` footnote that is rendered on
every PNG and prepended to every INDEX.md, so the realism baseline is
visually obvious. Regenerated packs:

- `live/state/broker_like_replays/charts/detail/` — 1,940 charts across all
  42 candidate slugs (yearly ORB, monthly ORB, ATR variants × 6 markets);
  plus the two SUMMARY ATR comparison PNGs (theoretical vs broker-like and
  weekly 2/3/6 broker-like).
- `live/state/monthly_overlap_st_retest_broker_like/charts/detail/` — 229
  charts across MNQ/NQ/ES/MES/YM/MYM (all six markets).
- `live/state/v2b_strategy_plugin_replay/charts/oco_then_reverse/` and
  `.../strict_long_then_short/` — 101 charts each, including the
  equity-overview PNG.
- `live/state/v2b_strategy_plugin_cross_market_requested/charts/<market>_v2b_scaleout_oco_then_reverse/`
  for NQ/ES/YM/MYM/MES — 101 charts each.

Legacy targeted dirs preserved but tagged:

- `live/state/broker_like_replays_monthly_boundary_stop_test/charts/INDEX.md`
  and `live/state/yearly_orb_range_close_20pct_test/charts/detail/INDEX.md`
  now carry a `> PRE-REALISM-FIX SNAPSHOT (2026-05-19 or earlier)` banner at
  the top with a pointer to the equivalent broker_like_replays detail packs.
  The PNGs themselves are left in place for diff/audit.

Not regenerated:

- `v2b_clean_break_broker_like` has no chart pack of its own
  (`build_v2b_strategy_charts.py` is OCO-specific). The replay state now
  has post-fix fills + audits with realism deltas in `CHANGE_LOG.md`.

### 2026-12-16 — V2B family validation runbook and MNQ decay attribution

- Added `live/v2b_family_validation.py` and Cursor skill
  `potions-v2b-family-validator` for plain/prior-opposed `S_1_0_0` and
  `S_0_1_0` validation across MNQ/NQ/YM/MYM/ES/MES.
- The validator checks exact book config, complete-session declaration,
  causal contract selector, strict post-`live_after_ts` entries, guard output,
  and completed-hour resting-limit semantics for prior-opposed states.
- MNQ known answer: post-cutoff average trade decays `$39.75` (TP1) and
  `$53.17` (TP2). OR-width composition explains only `+$0.59` / `-$7.55`;
  most loss is within-bucket deterioration. Median OR width roughly doubles,
  target rates fall, and average stop losses roughly double.
- Legacy full-day-volume v2b loaders are explicitly disallowed for causal
  family validation unless input was already causally reduced to one contract
  per session with a manifest. Focused tests: `8 passed`.

### 2026-12-17 - Fixed V2B full-history winners and MYM timing correction

- Added `live/v2b_full_history_winners.py` and Cursor skill
  `potions-v2b-full-history-winners` for resumable full-local-history plain and
  frozen sizing-winner validation, OR-normal variants, matched/shift nulls,
  exact 1m stress, yearly rows, ledgers, compact reports, and recovery.
- Extended NQ's causal pre-open-selected tape through 2026-11-13 from two
  non-overlapping hashed Databento sources. Other complete coverage ends:
  ES/MES 2026-11-23, YM 2026-05-06, MYM 2026-03-06.
- Frozen prior-opposed winners survive full history: NQ `S_3_1_3` N/S `14.29`,
  ES `S_0_5_0` `10.33`, MES `S_0_5_0` `7.38`, YM `S_0_5_0` `21.06`, MYM
  `S_5_0_0` `11.58`. Every eligible legacy slice is positive.
- Refresh is positive for ES/MES, negative for NQ, negative and thin for YM,
  and unavailable for MYM. OR-normal lowers N/S in all five winners and no
  matched/shift null survives BH. Plain V2B fails broadly. All 15 preregistered
  combined gates fail; no strategy/filter promotion was made.
- Corrected the fixed replay's MYM gate from `completed_hour` to `left_label`
  plus the loader's one-hour availability shift. Withdrew the earlier fixed
  MYM `S_0_5_0` row and marked its two broker-ledger rows failed. Added a
  mapping regression test; focused suite `33 passed`.
