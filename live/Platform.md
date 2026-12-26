# Potions Live Platform — External Scrutiny Reference

**Version:** 0.4.12
**Date:** 2026-12-21
**Audience:** External quants, developers, allocator diligence reviewers  
**Scope:** Platform machinery only — not strategy rule definitions. Promotion status, rule-family names, and proprietary signal definitions are intentionally kept in internal research trackers. For validation design see [`live/specs/CAUSAL_VALIDATION_MASTER_SPEC.md`](specs/CAUSAL_VALIDATION_MASTER_SPEC.md). For audit pass/fail see [`data/docs/AUDIT_TRACKER.md`](../data/docs/AUDIT_TRACKER.md).

---

## 1. Executive map

```mermaid
flowchart LR
  Raw[Raw 1m DBN/CSV or daily CSV] --> Bars[bars.py dense RTH]
  Bars --> Engine[Engine.process_bar]
  Engine --> Plugin[StrategyPlugin]
  Plugin --> Intent[OrderIntent]
  Intent --> Broker[PaperBroker]
  Broker --> Store[FlatFileStore]
  Store --> Audit[replay_audit / drivers]
  Audit --> Metrics[institutional_strategy_metrics]
  Metrics --> Score[generate_strategy_validation_scorecard]
```

**Paper-first v0:** Strategies default to paper mode. `TradovateBroker` / `CQGBroker` are boundary shells; live routing is not production-ready. State persists under `live/state/` as flat CSV/JSON.

---

## 2. Assumptions and non-goals

| Assumption | Implication |
|---|---|
| OHLC bars hide intra-bar path | Multiple valid fill outcomes per bar; broker picks one deterministically (stop-first, gap-through) |
| Completed bar before signal | Daily plugins evaluate only closed bars; intraday uses 1m bar close |
| `live_after_ts` on orders | Fills cannot occur on or before activation timestamp |
| Conservative replay defaults | 1-tick slippage, fees, spread model in hardened replays (`replay_realism.py`) |

**Not guaranteed:** Sub-minute execution ordering from 1m bars alone; live/paper parity; peer-benchmark DSR without sourced factsheets.

---

## 3. Candle and bar construction

**Module:** [`live/bars.py`](bars.py)

Dense RTH 1m grid (09:30–15:59 America/New_York). Missing minutes forward-fill `open=high=low=close=prev_close`, `volume=0`:

```python
def dense_rth_1m_bars(df, session_day):
  grid = rth_minute_index(session_day)  # 390 minutes
  # ... reindex sparse Databento rows onto grid, forward-fill ...
```

**Causality:** Indicators and plugins must only use bars with `ts <= current_bar.ts`. Replay drivers load history up to session date; no future-day bars in the bar loop.

**Instrument selection:** A replay may not select the current session's futures
contract using that session's completed volume. Freeze an outright from
information available at the decision time (`preopen`, `prior_day`,
`broker_resolved`, or an explicitly fixed contract), and persist the selection
plus availability timestamp. Continuous/vendor-resolved files still need a
source manifest describing how their daily contract was chosen.

**Session completeness:** Dense bars may fill isolated missing minutes inside a
declared session, but may not extend a genuinely early close or truncated data
tail into a synthetic full session. Validation manifests record the required
minute count and excluded dates.

**Timezone:** Session logic uses `America/New_York`. Stored timestamps are ISO with offset.

---

## 4. Engine orchestration

**Module:** [`live/engine.py`](engine.py)

Per-bar loop:

1. Optionally persist bar to store.
2. `PaperBroker.process_bar(bar)` — may produce fills (up to 20 inner iterations for cascading fills).
3. `StrategyManager.on_fills(fills)` — strategy reactions.
4. `StrategyManager.on_bar_close(bar)` — signal generation, new intents.
5. Repeat broker pass for intents submitted on bar close.
6. Optional `process_market_close_bar` for scheduled MOC flattens.

```python
def process_bar(self, bar: Bar) -> None:
    for _ in range(20):
        fills = self.broker.process_bar(bar)
        if not fills:
            break
        self.manager.on_fills(fills)
    self.manager.on_bar_close(bar)
```

---

## 5. Strategy plugin contract

**Modules:** [`live/registry.py`](registry.py), [`live/models.py`](models.py), [`live/strategies/*.py`](strategies/)

Plugins implement bar-close callbacks and emit `OrderIntent` objects (side, type, qty, prices, `live_after_ts`, brackets). The engine does **not** embed strategy rules — only routing, persistence, risk, verification.

**`mtf_parent_entry` daily parent (2026-12-24):** optional research `parent=daily_p75` rebuilds NY-calendar daily OHLC from completed M1 bars. A day is known at 23:59 NY or on the next calendar-date jump. Default remains `hourly_p75` (complete at :59 or hour jump). Fills still require a later bar after `live_after_ts`.

**`mtf_parent_entry` 4-hour parent (2026-12-25):** optional research `parent=h4_p75` rebuilds the banked NAS100 4-hour grid from completed M1 bars. Buckets start at 01/05/09/13/17/21 UTC and are known at the bucket's last minute or on the next bucket jump. Fills still require a later bar after `live_after_ts`.

**`mtf_parent_entry` H1 lookback windows (2026-12-26):** research reruns can compute a Pass-1 lookback on completed H1 bars and stamp that event on the M1 bar that completes the hour. The hour is known at its :59 bar or on the next hour jump. Fills still require a later bar after `live_after_ts`.

**`mtf_parent_entry` delayed entry (2026-12-26):** optional research `delay_mode=penetration` waits for a later bar to retrace a frozen fraction of the P75 range, and `delay_mode=time` waits a frozen number of minutes. Either wait ends with no entry if the original stop or target prints first. The confirming bar sets `live_after_ts`, and the fill must be on a later bar. Optional `risk_budget_units` resizes quantity so stop distance uses that budget.

**`mtf_parent_entry` risk-neutral scale-in (2026-12-26):** optional research `scale_adds` can add on a later retrace while the first entry is open. Each leg is sized so the combined stop loss stays inside `scale_budget_units`. An add fill replaces the stop and target for the combined quantity. The confirming bar sets `live_after_ts`, and the fill must be on a later bar. A delayed entry uses that same budget and the trade stop when `scale_budget_units` is set. The delay wait ends if that trade stop or the original target prints before entry.

**`mtf_parent_entry` split stops (2026-12-26):** optional research `split_stop_fracs` places one contract on each listed stop fraction after the entry fill. Each contract has its own stop and the original target, in its own OCO group. A later re-entry is allowed only after that attempt is flat and at least one contract stopped.

**`mtf_parent_entry` target cancel and breakout OCO (2026-12-26):** optional research `cancel_if_target_before_entry` cancels a pending first entry when the original target prints before that entry. Optional `entry_model=OCO` rests a buy stop at the range high and a sell stop at the range low once the range is known. One fill cancels the other. Both orders are live only after the range-completing bar, and fills still require a later bar.

**`mtf_parent_entry` stop fraction and stop reentry (2026-12-25):** optional research `stop_frac` places an R0 stop that fraction of the P75 range in from the broken boundary, while the original 1R target stays fixed. Optional `reentry_after_stop` allows one later same-side boundary reclaim after a stop exit. Ordinary arms stay capped by `max_trades_per_range`; the stop reentry is the only extra trade. Fills still require a later bar after `live_after_ts`.

**`mtf_parent_entry` longer MA catalog (2026-12-25):** research pattern ids `ema_pullback_long` (M1 EMA 100/400) and `kama_flip_long` (M1 KAMA 50) load from the same causal pattern-cache contract as the Pass-1 ids. Lag entries still use completed M1 or completed H1 closes only. Fills still require a later bar after `live_after_ts`.

**`v2b_scaleout` runner TP split (2026-08-09):** optional `targeted_runner_qty` with `runner_target_r_mult` applies the runner limit to only N of the runner block; the remainder stay EOD/BE. Used for prior-opposed `S_1_1_3_plus_1x10R` (3 EOD + 1@10R). Legacy unset `targeted_runner_qty` still targets the whole runner block.

**`v2b_scaleout` sit-out filters (2026-08-11):** optional `skip_entry_months` (NY calendar) and shadow rolling WR/PF gate (`shadow_roll_window`, `shadow_min_wr`, `shadow_min_pf`, `shadow_campaigns_path` / seed). The rolling window must advance on **unfiltered** campaign nets (see `live/asia_range_shadow.py`) — taken-only books freeze after the first PF dip. Research uses the full offline tape as the shadow book; live demos seed from research and append EOD nets (taken = live unit_trades; sit-out = unfiltered candle-sim on stored 1m so the gate cannot freeze). First **50** campaigns are roll-gate warmup unless the shadow book is pre-seeded. `session_gate_decision` exposes skip/take + reason + shadow WR/PF for live-parity rows (`campaign_parity.csv`). Used by USDJPY Asia-range London demos; funded-sleeve checklist in hub `VALIDATION_GATES.md` (driver also scrapes promoted fills/orders for OCO/exposure path-aware logs and OANDA margin snapshot — weekly post-process, not retune). Filter timing nulls live in hub `FILTER_NULLS.md` (risk-throttle stance).

**`v2b_scaleout` causal session sizing (2026-11-25):** optional
`session_sizing_overrides` maps a NY session date to `entry_qty`, `tp1_qty`,
`tp2_qty`, and required `available_at_ts`. The strategy applies it only after
ordinary entry gates pass and only when the sizing row is already available.
Missing, future, non-positive, or over-allocated rows fail safe to base sizing;
they never bypass `prior_opposite_only`. Entry-gate feature snapshots retain
the sizing availability metadata and use the latest prerequisite timestamp.
Replay drivers must raise `StrategyInstance.max_contracts` to the largest
declared override. Current use is the separate rare-SMA150 paper experiment,
not a production default.

**`v2b_scaleout` directional session participation (2026-12-24):** optional
`session_direction_sizing_overrides` maps a completed session feature to a
specific `Long` or `Short` arm. The plugin resolves side eligibility and
sizing before constructing the entry OCO, so disabling one arm produces a
single resting stop rather than an OCO whose absent sibling changes sizing.
An explicitly mapped malformed, missing-availability, or future row fails
closed for that side; an unmapped side retains the ordinary book. Directional
rows remain subordinate to prior-opposed/aligned gates and are persisted in
entry feature snapshots. The default is empty/off.

**`v2b_scaleout` fixed OCO/state contract (2026-12-16):** Initial long and
short OCO orders share one campaign id but retain separate
`sizing_by_direction` rows; arming one side may not overwrite the sibling's
TP allocation. A full-position TP1 fill always closes the trade record,
increments the leg, cancels campaign orders, and then follows the explicit
`full_tp1_policy`: `reverse` or `stop_after_tp1`. End-of-day replay callbacks
submit a market order after the completed 15:59 bar and require a later broker
pass (the canonical futures replay supplies the actual 16:00 bar). The legacy
same-completed-bar `market_close` path is opt-in compatibility behavior, not a
causal validation default. Regression coverage:
`live/tests/test_v2b_fixed_oco_state.py`.

The optional `oco_long_runner_only` flag is an explicit compatibility model,
not an OCO overwrite side effect. It changes only the Long arm of an actual
two-sided OCO campaign to `tp1_qty=0`, `tp2_qty=0`; Shorts and single-arm Longs
retain configured sizing. The USDJPY Asia-range demo enables it to preserve
the archived highest-N/S `0/0/7` OCO-Long behavior across restarts. It defaults
off for every other strategy.

**`monday_or_breakout` Wednesday shadow research controls (2026-12-24):**
default-off `research_wednesday_first_treatment` and
`research_all_wednesday_treatment` support frozen skip/shift diagnostics.
After a completed breakout signal, a skipped campaign receives a causal shadow
fill on a later bar; the weekly campaign sequence advances exactly once. The
shadow remains active until target, DD50, or Friday expiry under stop-first
same-bar ordering. Only a completed DD50 can arm the incumbent opposite-range
shift, and that shifted order still requires a later completed close and a
later broker fill. The `half` treatment uses explicit executable integer
quantities. These controls do not change default or deployed Monday-OR books.

**`daily_p75_retest_limit` campaign sequence shadow (2026-12-21):** optional `campaign_take_seqs` (for example `1,3`). Empty leaves the unfiltered per-range cap unchanged. Skipped filled-campaign opportunities keep a virtual entry/stop/target/range-replacement lifecycle so later sequences stay aligned with the unfiltered cap. Opportunity sequence and executed campaign count both reset on a new P75 range. Default off. Research use only.

**`daily_p75_retest_limit` shifted campaign 2 (2026-12-21):** optional research `shifted_campaign2` (default off). After campaign 1 fails to reach TP2, campaign 2 is armed only on the opposite P75 extreme, mapping the Monday OR shifted-primary second chance onto the hourly P75 range. `shifted_lifecycle` is `matched` or `independent`. `shifted_risk` is `S1` (original planned 1R target) or `S2` (1R from actual fill). Campaigns 1 and 3 keep the original retest-limit geometry. Default off leaves every banked book unchanged.

**Tier-1 plugin classes (validation focus):**

| Plugin class | Bar frequency | Validation focus |
|---|---|---|
| Intraday opening-range engine | 1m | Order timing, OCO/bracket lifecycle, delayed arming |
| Higher-timeframe breakout engine | Daily | Daily bar causality, resting order lifecycle |
| Trend-following accumulation engine | Daily / weekly per config | Multi-bar feature availability, stack state, exits |

---

## 6. Broker and fill semantics

**Module:** [`live/broker.py`](broker.py)

### `live_after_ts`

Non-market orders do not fill until `bar.ts` is strictly after `order.live_after_ts`:

```python
if order.live_after_ts and not _ts_after(bar.ts, order.live_after_ts):
    continue  # skip fill this bar
```

### Stop-first OCO ambiguity

Active orders sorted so **stops evaluate before ordinary limits** within the same bar — pessimistic for protective exits. A scale-in limit whose `bracket_role` starts with `dip_add` is filled **before** the stop on that bar, because the stop price is beyond the add and the path has to trade the add to reach it. Market orders stay first. Books that do not rest a `dip_add` keep the previous stop-then-limit order.

```python
# market=0, dip_add=1, then stop before limit (rank = 2 + _FILL_PRIORITY)
self._fill_sort_key(oid)
```

### Gap-through stops

Stop fills can use bar open when price gaps through the stop (validated in `broker_realism_validation.py`).

### HTF signal bars vs finer fill tape

When signals come from a higher timeframe (e.g. 1h) but resting orders fill on a finer tape (e.g. 1m), **do not** run PaperBroker matching on the HTF bar. The HTF OHLC spans the whole period, so filling at the HTF timestamp would lookahead before the fine tape trades through the level.

Use `Engine.process_bar(bar, broker_fills=False)` for signal-only HTF bars, then `process_bar(1m)` for fills. For left-labeled HTF resamples, the signal timestamp must be shifted to the bar completion time before the strategy sees the bar; otherwise the strategy can consume the hour's high/low/close at the start of the hour. Replay helper: `_replay_hourly_with_1m` in `hourly_st_pmc_strategyplugin_variants.py`.

### Slippage and spread

Market/stop fills apply `slippage_ticks` adverse; optional `SpreadModel` widens fills in RTH open / low volume.

**Validation:** [`live/broker_realism_validation.py`](broker_realism_validation.py) — 10+ known-answer cases with chart artifacts under `live/state/broker_realism_validation/`.

### OANDA remote order authority (2026-08-12)

`OandaBroker` is authoritative for practice rests tagged with this demo’s `strategy_id` (`clientExtensions.tag`):

- **Startup + timer sweep** (`reconcile_from_account_details`, `maybe_sweep_remote_order_authority` via `poll_account_changes`): pull pending OANDA orders; map `clientExtensions.id` → local broker ids; **cancel orphans** (entry `LIMIT`/`STOP`/`MIT` whose client id is not in local `_active_order_ids`). Trade-linked `STOP_LOSS` / `TAKE_PROFIT` are never swept.
- **Gate-off**: local `cancel_order` resolves remote ids from the pending snapshot when `_oanda_order_ids` is cold after restart; defers a strategy-scoped orphan sweep so remote rests survive a forgotten local open set.
- **Entry refresh**: `modify_order(..., reason=refresh_entry)` prefers **cancel + resubmit** over `replace_order` so every cancel is audited and the old remote id cannot remain mapped. PaperBroker keeps in-place modify.
- Alert event `pending_remote_gt_local_open` when tagged remote pending exceeds local open.
- **Fill matching:** `on_fill` resolves only via `clientExtensions.id` / `clientOrderID` / mapped remote `orderID`. It does **not** attach untagged fills to “any active order on the instrument” (that false-filled a v2b `runner_stop` on a shared account and left the real OANDA STOP live until it opened an unprotected long). `apply_account_changes` first maps each sibling `ordersFilled` remote id to its `clientExtensions.id`, so a transaction carrying only OANDA's `orderID` still reaches Engine and strategy state. A filled status always has zero remaining quantity. If OANDA marks a local order filled but supplies no recoverable fill transaction, the adapter emits `filled_order_without_local_fill` and freezes new entries rather than fabricating fill price or P/L; reduce-only exits remain allowed. Fills against already-terminal local orders are ignored unless they are the recoverable first fill for that order.
- **Open-order status set (2026-08-21):** plugins / RiskManager treat
  `OPEN_ORDER_STATUSES` = `submitted|partially_filled|working|pendingnew|accepted|pending`
  as open. OANDA marks accepted rests `working`; omitting that status made
  ST+PMC hourly refresh stack duplicate entry LIMITs.
### OANDA daemon containment (2026-08-15)

Strategy-local containment around the flat-file OANDA demos (`live/demo/oanda_daemon_reconcile.py`):

- **Bracket invariant** (~2m): open focus qty must have stop coverage; full-size v2b without TP → `stop_only` → entry freeze; flat + **true** SL/TP / reduce-only leftovers → `orphan_protective`; flat + intentional `bracket_role=entry` rests → `armed_entry` (ok); flat + entry arms while **another tag** already holds the focus instrument → `cross_book_entry`; foreign-instrument bleed → flat-for-day.
- **Cross-book entry gate (2026-08-19, always-on):** `OandaBroker` blocks non-reduce entry submits when the shared account already has open units on the instrument and this strategy’s local qty is flat (`cross_book_instrument_open`). Independent of containment shadow/live. Soft-fails in `StrategyManager` as `routing_blocked`.
- **15m hard reconcile:** owned broker qty vs local; soft one-sided drift adopts account details; opposite-side / both-nonzero unexplained delta → `FLAT_FOR_DAY`.
- **State:** `daemon_strategy_state.json` transitions + `FLAT_FOR_DAY.json`; `RuntimeSupervisor` modes `entry_frozen` / `flat_for_day` are sticky across `mark_reconciled`.
- **Default shadow:** `POTIONS_OANDA_CONTAINMENT=shadow` logs would-actions; set `live` to enforce freeze/flatten. Wired on v2b, Monday OR, ST+PMC, asia-range, and London prior-opposed OANDA runners. Shadow no longer spams would-cancel on healthy `armed_entry` books.
- **Stream staleness (Aug 14 hung-stream class):** no price/heartbeat for ≥180s → `stream_stale` → `DISARMED` + entry freeze; reconnect runs REST hard-reconcile before rearm.
- **Curated fault env:** `live/tests/fixtures/oanda_faults/` (Aug 13–14 stop-only / stream-hung / no-bracket books; Aug 19 armed-entry / orphan-SL; real demo 1m bar slices). Offline harness: `python -m potions.live.demo.oanda_fault_replay` (`--also-plugin-replay --hub live/state/oanda_fault_replay_curated --email`).

---

## 7. Causal ordering

### Feature-level point-in-time audit

- **`live_after_ts`** — activation time on every intent/order.
- **Plugin gates** — prerequisite event maps must list required same-session events before arming.
- **`FeatureSnapshot` rows** — opt-in Tier-1 plugins persist the feature facts used at decision time with `event_ts`, `available_at_ts`, and `current_bar_ts`.
- **`CausalityGuard`** — validates `event_ts <= available_at_ts <= current_bar_ts`; in `strict` mode it blocks new non-reduce orders on violation while allowing protective reduce-only exits.

### Rolling normalization and filter availability (2026-12-16)

- Regime ranks, percentiles, quantiles, z-scores, ATR-normalized widths, and
  similar gates must be computed from a backward-only rolling or expanding
  window with an explicit warm-up. Full-sample thresholds are research-only.
- A completed opening range is available only after its final constituent bar.
  For a 09:30-09:45 range on left-labeled 1m bars, the 09:44 bar is the
  confirming label, wall-clock availability is 09:45, and fills must occur on
  a later broker pass than the confirming bar.
- Persist the raw value, normalized value/bucket, lookback, warm-up state,
  `event_ts`, and `available_at_ts`. Human-facing labels must match the
  implementation. A rolling percentile must not be described as ATR
  normalization merely because both are scale-aware.
- Session filters are evaluated before any entry in that session. Research may
  filter saved fills only when the strategy is session-isolated and the result
  is rebuilt on the original intrabar MTM bar path; otherwise rerun Engine.
- A filter is not alpha merely because full-sample N/S rises. Require a frozen
  refresh/holdout, matched-exposure null, timing/shift null, and FDR correction.
  If it reduces losses but the refresh remains negative, classify it as a risk
  throttle or sit-out lead, not a promoted strategy.

The NAS100 normal-width demo is the reference implementation: its persisted
history excludes same/future session rows before ranking, keeps only the final
60 completed observations, and requires 20 observations. Offline parity tests
compare every banked row to the research table. Seed refresh must use completed
OANDA M15 09:30 candles only; a missing/short seed blocks entries rather than
falling back to full-sample thresholds.

Current Tier-1 emitters: selected intraday, hourly, higher-timeframe breakout, and trend-following plugins. Regenerated replay states now include `feature_snapshots.csv` and header-only `causality_violations.csv` when no violations occurred.

### Campaign-level gate audit

**Module:** internal delayed-arming replay driver — `validate_prior_condition_entries()`:

After replay, for each entry fill, checks that the required same-calendar-day prerequisite event existed with `event_ts < entry_ts`. Increments `causality_violations` if missing. This sits beside the `FeatureSnapshot` audit: the campaign audit proves the delayed gate existed before the campaign fill; the feature audit proves each recorded decision feature was available when consumed.

### Delayed-arming availability timestamps (2026-07-16)

For gates driven by higher-timeframe prerequisite strategies (e.g. hourly ST+PMC → intraday v2b):

- Prerequisite strategies decide only on **completed** HTF bars.
- Left-labeled HTF bar timestamps are **labels**, not wall-clock post times.
- Gate maps must expose `available_at_ts` at HTF **bar completion** (for left-labeled hours: `live_after_ts + 1h`).
- When the ST tape itself is **completed-hour causal** (`live_after_ts` already stamped at hour complete via `_replay_hourly_with_1m`), do **not** add a second hour — use `--st-signal-stamp completed_hour` on `nq_v2b_prior_opposed_replay` (availability = `live_after_ts`).
- When a banked ST tape is genuinely **hour-left-labelled**, use
  `--st-signal-stamp left_label`; the loader adds one hour before exposing the
  resting order. Passing that source as `completed_hour` arms the gate one hour
  early. MYM's banked cross-market state is the current explicit exception;
  NQ, MNQ, ES, MES, and YM validation states are completed-hour sources.
- Plugins prefer `available_at_ts` over raw `ts` when matching `event < current_1m_bar`.
- Raw left-label or fill-stamp availability without the completion shift is
  diagnostic only and can arm early relative to true HTF confirmation.

Promotion standard for this family: **resting-limit hour-complete** (`gate_mode=resting_limit`). Lookahead re-review on NQ: SOLID for minute-by-minute execution. Cross-market outputs: `live/state/v2b_prior_opposed_resting_limit_cross_market/`.

**NQ-lead NAS100 coupled stream (2026-10-03):** `v2b_nq_lead_nas100` with `coupled_stream` does not preload the finished NQ book. The driver (`nq_lead_nas100_prior_opposed_replay.py --coupled`) reads the hour-complete resting-limit NQ state and calls `ingest_coupled_event` only when `available_at_ts` (left-labeled 1m fill `+ 1m`) is strictly before the NAS bar. Campaign events carry entry side, price, and OR only. TP1, stop, and EOD are later milestone events. Mapped OR is frozen from the prior completed NAS close at reveal time. The legacy `--coupled` off path still injects `config.nq_lead_campaigns` from the left-label book, including future exit times, and is diagnostic only.

Live ST+PMC demos (`HourlyBarAggregator`) emit the left-labeled 1h bar only after the `:59` 1m bar, so the live loop is structurally hour-complete for fills even when `bar.ts` remains left-labeled. Research seed paths that load completed-hour ST orders must use `st_signal_stamp=completed_hour` (see US30 London prior-opposed demo).

### Current regeneration status

2026-06-29 regeneration produced **57** `feature_snapshots.csv` files under `live/state/` and **0 actual causality violation rows**. Coverage includes:

- Delayed-arming intraday replay states.
- Ungated intraday OCO replay states.
- Hourly prerequisite-event replay states.
- All **42** generated broker-like daily replay states, including higher-timeframe breakout and trend-following rows.

2026-07-16: NQ/MNQ/YM/MYM delayed-arming books regenerated under resting-limit hour-complete. ES remains blocked (missing local 1m DBN).

### Execution ambiguity (1m limits)

**Module:** internal execution-scrutiny driver

Classifies `ambiguous_same_1m_bar` and `pre_arm_breakout_touch`. Routes rows to `tick_replay_manifest.csv` per market. Tick reconstruction not complete at scale.

---

## 8. Replay modes

| Mode | Entry | Use |
|---|---|---|
| Broker-like | [`live/broker_like_replays.py`](broker_like_replays.py) | Cross-strategy leaderboard |
| Delayed-arming strict | internal replay driver | Promotion standard for delayed-entry gates |
| Random gate null | internal null-replay driver | Empirical null — randomize prerequisite events only |
| Hardened realism | [`live/replay_realism.py`](replay_realism.py) | `hardened_replay_engine_kwargs()` |
| Signal-only | [`live/signal_replays.py`](signal_replays.py) | Ranking without full broker (weaker) |

**Primary null (2026-06-26):** 200-seed `stratified_fine_buckets` — year, side, time bucket, range-width quartile matched. Results are kept in internal replay output folders.

---

## 9. Metric calculation

### Unit / campaign audit

**Module:** [`live/replay_audit.py`](replay_audit.py)

- Campaign = grouped fills → units with entry/exit prices.
- **Lot matching:** `units_from_live_fills(..., match_within_trade_id=True)` pairs closes **within `trade_id`**. Cross-trade FIFO by direction alone is invalid when many same-direction lots are open (indefinite runners) and must not be used for ranking.
- **Net USD**, closed drawdown, **reachable intrabar stress DD**:
  - If a protective stop is live (hard SL, or BE after TP1 when configured): gap-open beyond stop → gap fill; stop touched → stop-fill value; else raw adverse mark.
  - Unclipped extremes past a live stop are **not** economic stress.
- **Terminal inventory:** leftover open lots are force-marked at the final sample close (`forced_flat_eod`) so net is a forced-flat book. Continuous mark (no flatten friction) is reported separately via [`live/indefinite_lot_accounting.py`](indefinite_lot_accounting.py).
- **Net/Stress** = forced-flat net / |reachable stress DD|.
- **Indefinite / large multi-lot books** are **not rankable** against flat 3R/10R until lot-correct forced-flat + reachable stress are published (`LOT_CORRECT_ACCOUNTING.md` in the study hub).

### Institutional metrics

**Script:** [`scripts/institutional_strategy_metrics.py`](../scripts/institutional_strategy_metrics.py)

Daily equity curve → Sharpe, Sortino, Calmar, QQQ correlation. Output: `live/state/institutional_strategy_metrics/metrics.csv`.

### Inference convention (target)

| Series | Use | Status |
|---|---|---|
| **Campaign P&L** (`unit_trades.csv` by `trade_id`) | Primary PSR/DSR, HAC, MinBTL | Phase 1a |
| Daily equity returns | Secondary exhibit | Current scorecard default |

Point values per instrument in `replay_audit.POINT_VALUES`.

---

## 10. Report generation

**Scorecard:** [`scripts/generate_strategy_validation_scorecard.py`](../scripts/generate_strategy_validation_scorecard.py) → `live/state/strategy_validation_scorecard/`

Outputs: `SCORECARD_REPORT.md`, `index.html`, `scorecard_data.json`, one-page validation pitch drafts, and `IMPLEMENTATION_STATUS.md`.

**Replay artifacts:** Major drivers write `SUMMARY.md`, `summary.csv`, `run_manifest.json`, `run_manifest.sha256`, and per-strategy `states/<id>/` folders. Hardened/Tier-1 states include fills, orders, equity/audit outputs, `feature_snapshots.csv`, and `causality_violations.csv`.

**Hub snapshots (banked reporting):** [`live/hub_snapshot.py`](hub_snapshot.py) (+ `python -m live.run_complete_status --write`) emits deterministic:

- `LATEST_SNAPSHOT.json` / `snapshots/SNAPSHOT_*.json` — machine status (`COMPLETE|IN_PROGRESS|PARTIAL|FAILED`)
- `COMPLETION_EMAIL.txt` — decision-first plain text (**INTERIM / IN PROGRESS** unless `complete=true`)
- `COMPLETION_REPORT.md` — Comparable Core Board / Tested / Pending / Indefinite Inventory sections
- `SNAPSHOT_CHANGELOG.txt` — change since prior snapshot

Comparable Core Board rows must pass: variant complete, USD-normalized (JPY), reachable stress, lot-correct where applicable, sufficient sample, flat EOY for flat-book comparisons, no unresolved accounting warning. Indefinite books stay in a separate **NOT RANKABLE** panel with forced-flat / reachable full-stack stress / max inventory / EOY lots / margin. Lot-correct reachable metrics supersede raw/archive stress when both exist.

**Portfolio margin evidence:** keep maximum complete-book initial margin (prospective entry capacity) separate from timestamped maintenance margin on contracts actually open. Charging every potential tranche's maximum margin whenever any sleeve has exposure is a conservative arithmetic stress diagnostic, not evidence of broker liquidation. A liquidation claim requires synchronized open quantity, marked equity, applicable maintenance schedule, and deficit at the same timestamp. Annual portfolio resizes must preserve carried positions or defer until flat; requested, permitted, rejected, and filled exposure remain separate. Historical survivability stays provisional when point-in-time broker schedules are unavailable. Known-answer reconstruction: `live/state/futures_cfd_equities_adaptive_regime_study/allocation_extension/MARGIN_FAILURE_RECONSTRUCTION.csv`.

**Portfolio result equivalence:** summing standalone tapes is discovery arithmetic, not a broker-executable portfolio. A forward-equivalent result requires sizes frozen from information available before each decision, executable integer quantities where the venue requires them, synchronized MTM, and one shared-account replay covering order reservation, same-instrument netting/ownership, OCO cancellation, financing, point-in-time margin/liquidation, and restart reconciliation. Retrospective DD normalization may compare signal shapes, but its dollars, CAGR, margin, and rank are not prospective. A chronological slice consulted during family/config selection is selection-conditioned, not untouched out-of-sample evidence. Known-answer audit: `live/state/frozen_portfolio_research_shortlists/codex_realism_causality_review_20261220/`.

**Regime overlap:** [`live/regime_overlap.py`](regime_overlap.py) classifies pairs as `SEPARATE_REGIMES | CONDITIONAL_OVERLAP | SAME_SLEEVE | UNRESOLVED` (NY session date + direction joins; exact strategy/version/book identity required). The legacy OR rule `Jaccard < t OR |ρ| < t ⇒ separable` is removed.

**Exit attribution (10R / EOD-survivor):** [`live/exit_attribution.py`](exit_attribution.py) attributes P&L by exit mechanism and refuses a “10R moonshot” label when BE-protected EOD-survivor P&L dominates.

---

## 11. Validation hooks

| Hook | Path |
|---|---|
| DSR trial ledger | [`data/validation/dsr_trial_ledger.csv`](../data/validation/dsr_trial_ledger.csv) |
| Broker / research run ledger | [`data/validation/broker_run_ledger.csv`](../data/validation/broker_run_ledger.csv) — every Engine / pandas / deep-check / HA mill run (`live/run_ledger.py`, skill `potions-run-ledger`; `run_class` includes `ha`) |
| DSR spec | [`data/docs/DSR_PEER_TECHNICAL_SPEC.md`](../data/docs/DSR_PEER_TECHNICAL_SPEC.md) |
| Causal graph | [`live/specs/CAUSAL_GRAPH.md`](specs/CAUSAL_GRAPH.md) |
| Audit tracker | [`data/docs/AUDIT_TRACKER.md`](../data/docs/AUDIT_TRACKER.md) |
| Execution scrutiny | internal execution-scrutiny output folder |
| Strategy build preflight | Cursor skill `potions-strategy-build-preflight` |
| V2B family state validator | [`live/v2b_family_validation.py`](v2b_family_validation.py) |
| Causal pre-open futures tape builder | [`live/causal_preopen_futures_tape.py`](causal_preopen_futures_tape.py) |
| Fixed V2B cross-market/OR-width batch | [`live/v2b_fixed_cross_market_or_width.py`](v2b_fixed_cross_market_or_width.py) |
| Fixed V2B full-history books/winners | [`live/v2b_full_history_winners.py`](v2b_full_history_winners.py) |

---

## 12. Known concerns register

| Concern | Mitigation | Code / artifact | Residual risk | Audit ID |
|---|---|---|---|---|
| OHLC fill non-uniqueness | Stop-first, gap-through, realism tests | `broker.py`, `broker_realism_validation.py` | Model-candle proof missing | 1.1 |
| OANDA ghost resting limits after gate-off / replace | Remote authority sweep + cancel/resubmit refresh | `oanda.py`, `oanda_v2b_ungated_common.poll_account_changes` | Shared practice account still allows sibling stacking (isolation = ops) | OANDA1 |
| Lookahead / causality | `live_after_ts`, gate events, `FeatureSnapshot`, `CausalityGuard` | `broker.py`, `manager.py`, `causality.py`, Tier-1 plugins | Feature snapshots are opt-in; older/non-Tier-1 plugins may only have order-time checks | CO1/CO2 |
| Same-minute ambiguity | Scrutiny + tick manifest | execution-scrutiny driver | Tick recon incomplete | 1.4 |
| Multiple testing | DSR N_eff, gate null | scorecard, random gate replay | Scorecard not yet wired to null | FD3 |
| Daily vs campaign inference | Campaign PSR primary (Phase 1a) | scorecard | Daily SR still in metrics CSV | P2 |
| Stratified bucket definition | `stratified_fine_buckets` documented | AUDIT_TRACKER FD5 | Spec coarse buckets not yet run | FD5 |
| Peer benchmark | Suppress if NA | `peer_comparison_table.csv` | No sourced peer data | P5 |
| Market-specific validation gap | Exclude until source restored | internal output index | Missing null row for one market | Parity table |
| Future-dependent contract roll | Freeze pre-open/prior-day/broker-resolved contract and persist manifest | family replay manifest + `contract_selections.csv` | Historical continuous files may hide vendor roll rules | CO8 |
| Full-sample normalized filters | Backward-only windows, warm-up, frozen refresh, matched/shift nulls | condition profile + family validator | Regime drift can leave a strong historical filter negative in refresh | CO9 |
| Feature label/code drift | Report code formula, clock, window, and bucket edges beside display label | `run_manifest.json`, `feature_snapshots.csv` | Legacy artifacts may retain stale labels | CO9 |

---

## 13. Extension guide

**New StrategyPlugin**

1. Complete Cursor skill `potions-strategy-build-preflight`: fixed rule/book,
   source and contract-selection policy, event dependency timeline, state
   transitions, execution assumptions, refresh split, and falsification tests.
2. Add class under `live/strategies/`, register in `registry.py`.
3. Emit intents with `live_after_ts` = confirming bar timestamp and persist
   decision features with availability timestamps.
4. Add broker-like row to `broker_like_replays.py` or dedicated driver.
5. Log DSR ledger row **before** reviewing results.
6. Validate baseline first. Any filter/size-up is a separately predeclared
   overlay with matched-exposure and timing nulls plus a frozen refresh.
7. Update this doc §5 table and `CAUSAL_GRAPH.md` falsification row if Tier-1.

**New null family**

1. Copy the internal null-replay pattern — randomize only the hypothesized edge input; keep engine + broker fixed.
2. Freeze strata metadata JSON before seeds run.
3. Set `counts_toward_permutation_test` in summary CSV.
4. Wire into scorecard empirical p-value block.

---

## Maintenance

Any change to fill semantics, causality guards, or reported metrics **must update this file** in the same PR as code/tests.

**2026-12-24 (v0.4.14):** Added default-off direction-specific V2B session sizing and causal Monday-OR Wednesday research shadows. Direction eligibility is resolved before OCO creation; malformed/future mapped sides fail closed. Skipped Wednesday campaigns fill only after a completed signal, advance sequence once, and can arm the incumbent opposite-range shift only after a later DD50 completion. The frozen Regime Atlas Engine study records zero causal violations. Asia's archived N/S 7.23 is retained only as a historical tape because it used effective 1/1/5 exits and same-completed-bar EOD fills; corrected 3/1/3 results use a real later broker bar. No deployed defaults changed.

**2026-12-21 (v0.4.12):** Documented optional `daily_p75_retest_limit` `campaign_take_seqs` shadow lifecycle for skipped range campaigns. Default off; unfiltered cap books unchanged (§5).

**2026-12-21 (v0.4.13):** Documented optional `daily_p75_retest_limit` `shifted_campaign2` research mapping of Monday OR shifted-primary onto campaign 2. Default off; unfiltered books unchanged (§5).

**2026-12-16:** Added causal futures-contract selection, session-completeness,
rolling-normalization/filter availability, label/code parity, refresh/null/FDR
requirements, and mandatory strategy-build preflight. These controls follow the
reusable V2B family validation and OR-width filter audit; they apply to every
new strategy family, not only opening-range systems.

**2026-12-16 (v0.4.3):** Canonicalized fixed V2B direction-specific OCO sizing,
full-position TP1 state transitions, and next-pass EOD market execution. Added
pre-open all-contract tape selection and a memory-safe cross-market batch with
`--analyze-only` / `--finalize-only` recovery. The 14-book run has zero early
entries, causality violations, or engine errors; implementation promotion does
not override the separately failed economic refresh gates.

**2026-12-17 (v0.4.4):** Added the resumable full-local-history V2B runner for
plain `S_1_0_0` / `S_0_1_0` and frozen prior-opposed sizing winners. The
15-book extension has zero early entries, causality violations, or engine
errors. All five unfiltered winners remain positive over full local history,
but the inherited OR-normal filter lowers winner N/S in all five and no null
survives BH. Refresh is positive only for ES/MES, negative for NQ, too thin for
YM, and absent for MYM. The MYM gate convention is now locked to left-label
plus one-hour availability; the earlier fixed-batch MYM prior row is withdrawn.

**2026-12-17 (v0.4.5):** Made the Asia-range OCO-Long runner-only ladder an
explicit restart-stable strategy option and hardened OANDA account changes so
sibling `ordersFilled` rows can identify remote-only fill transactions. Missing
fill details now freeze entries and leave an audit event. Added a causal native
range-width study: only NAS100 base V2B passes the preregistered null gates;
clean-break and prior-opposed remain research leads, while Asia and Monday OR
reject the width filter. No running demo configuration was changed.

**2026-12-17 (v0.4.6):** Added a live-parity normal-width gate to
`v2b_scaleout`: after the 09:44 left-labelled bar completes, the current OR is
ranked with at most 59 strictly earlier completed sessions using pandas-average
tie ranks. Warm-up, missing seed, narrow, and wide states fail closed before
entry arms; state and `FeatureSnapshot` persist width/rank/bucket/n and
availability. The NAS100 base `S_1_1_1` OANDA wrapper, account-006 ownership,
fresh 59-session seed, and deterministic 40-session chart pack are wired and
tested, but the daemon is not running because OANDA pricing/instrument endpoints
return 403 for account 006.

**2026-12-17 (v0.4.7):** Added a causal NAS100 normal-width V2B sizing sweep.
Sizing comparisons must replay every distinct TP1/TP2/runner presence class;
quantity scaling is allowed only within an unchanged class and must pass an
independent full Engine parity cell. The reference run uses 679 sessions with
a complete 15-bar OR and real 16:00 next-pass close, quarantines 34 incomplete
sessions, and freezes a 2023-02-16 chronological holdout. `S_0_0_3` and
`S_0_3_0` improve same-stress N/S versus `S_1_1_1`, but remain paper-only

**2026-12-20:** `v2b_clean_break` accepts optional `use_or_width_normal_filter` (default off). After the native 09:30–09:45 opening range completes, the session width is ranked against the trailing 60 strictly earlier completed widths. Warm-up and non-normal buckets fail closed and skip the whole session. Width history persists across flatten. The running clean-break demo leaves the gate off. Reference: `live/state/certified_cfd_fx_basket_study/a2_clean_break_width/`.

**2026-12-18 (v0.4.8):** Audited US30 Monday OR `M3_S3_R2` plus the fib70
campaign sit-out. Monday OR replays must distinguish RTH-only broker matching
from a CFD's 24-hour protective-order path: on an RTH-only tape, a market
flatten submitted after processing the completed Friday 15:45-16:00 bar can
defer to Monday rather than exit Friday. Left-labelled 15m feature snapshots
must also disclose physical availability at label +15m; strict next-label
fills preserve economic sequencing but do not make the recorded start label a
true completion timestamp. Campaign reports must charge the declared
completed-unit fee exactly once, and generic fill loaders may not infer entry
direction from `buy` versus `sell` because that reverses short campaigns.
Post-hoc campaign filters are descriptive until an integrated Engine replay
confirms weekly quotas, shifted-leg state, and 24h exits. Reference:
`live/state/us30_monday_fib70_cont_improvement_20261218/`.

**2026-12-18 (v0.4.9):** Added a production
`monday_or_fib_continuation` plugin and OANDA practice wiring. Full-session
completed M15 bars maintain prior-week and WTD extrema, but the inherited
Monday OR and entry decisions execute only during RTH. Missing prior-week state
fails closed. A midweek OANDA warm start fetches 45 days of completed M15
candles, requires a completed-hour MA150, seeds
features without replaying historical orders, and marks the current week done.
Production replay matches the audited integrated fib70 tape exactly (2,051
fills, 744 entries, zero guard rows). Corrected charts derive direction only
from `reason=entry`, plot every fill, and shade the completed Monday OR. Account
ownership is one strategy per account+instrument; account-002 US30 moved from
the stopped yearly-ORB sleeve to the fib70 demo only after broker-flat and token
checks. This paper deployment does not override the failed BH promotion gate.

**2026-12-18 (v0.4.10):** Active OANDA monitoring now has a single private
coverage registry (`live/demo/monitoring_registry.py`) checked against the PID-
synchronized `RUNNING_DAEMONS.json`. Daily adherence covers every alive routing
book, replays both current and fresh spawn configuration, and raises an explicit
coverage alarm rather than silently omitting a new daemon. Scheduled adherence
mail is Cursor-composed from the mechanical report into checked plain-text and
self-contained HTML alternatives; deterministic HTML is the fallback, and the
raw report is attached. Public tear-sheet export has the same active-book
coverage gate but crosses only generic public tab ids. Payload and pre-push scans
reject instrument codes, account ids, internal strategy/plugin names, gate/width
terms, sizing language, and repository paths. Public performance remains local
strategy-sleeve P/L only, never account NAV.

**2026-11-25:** Added fail-safe, point-in-time `v2b_scaleout`
`session_sizing_overrides` and replay `max_contracts` wiring for the isolated
rare prior-session SMA150 paper experiment (§5). Canonical sizing and FDR
policy are unchanged.

**2026-10-01:** USDJPY Monday OR practice `-005` orders research book qty ×
100,000 OANDA units. `week_sitout_after_pts` is scaled by the same factor
(sitout is qty-weighted lot-points). Research ranking stays the unit book.
See CHANGE_LOG.

**2026-09-12:** Index Momentum / practice `-003` **default base size** is
`size_mult=10` (entry 10 / max 40). Research unit book stays the N/S ranking
tape; public tear sheet exports the 10× flat base (legacy qty=1 practice
renormalized). See CHANGE_LOG.

**2026-09-11:** `v2b_clean_break` maps OANDA wall-clock entry fills to the left-label
5m signal bucket (`fill_to_signal_minutes`, timezone-preserving floor) before
`pending_clean_validation`; missed entry-bar unblocks soft-exit
(`close_back_into_range`). Pyramid adds size with `pyramid_add_qty` / `entry_qty`
(§5 plugin contract). Practice `-003` runs `size_mult=10` vs research unit book.

**2026-08-21:** `OPEN_ORDER_STATUSES` includes OANDA `working` so plugin refresh /
RiskManager see resting arms (§6).

**2026-08-19:** Containment `armed_entry` / `cross_book_entry` classes + always-on shared-account entry gate (§6).
**2026-08-15:** Documented OANDA daemon containment / FLAT_FOR_DAY / stream-staleness / fault fixtures (§6).

**2026-08-12:** Documented OANDA remote order authority + cancel/resubmit entry refresh (§6).

**2026-08-11:** Documented `v2b_scaleout` `skip_entry_months` + shadow WR/PF sit-out knobs (§5).

---

## Appendix — Promoted FX intraday sleeve (research pointer)

As of **2026-07-17**, the internal EURUSD **forex intraday baseline** is Hourly ST+PMC **25/75 3R + MA bull prior** (`eurusd_hourly_st_pmc_sl25_tp75_3r_ma_bull_prior`). Causal fill/feature check **PASS**. Artifacts: `live/state/eurusd_forex_intraday_baseline/`. Platform machinery for this sleeve is the standard `HourlyStPmcRetestStrategy` plugin + `PaperBroker` path (§5–§6).

As of **2026-08-11**, USDJPY **Asia-range London** filtered `S_3_1_3` (Jan blackout + shadow roll50) is a promoted London sleeve — research hub `live/state/fx_v2b_asia_range_london_usdjpy_filters/`, demos `demo-usdjpy-asia-range-{paper,oanda}`.
