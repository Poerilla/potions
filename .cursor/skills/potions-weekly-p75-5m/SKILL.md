---
name: potions-weekly-p75-5m
description: Runs and reproduces the Weekly 5m P75 SuperTrend Range Breakout strategy (`weekly_p75_5m` StrategyPlugin) for both `prev_week_last` and `curr_week_first` range sources across NQ, MNQ, YM, MYM, MES, ES, and SPX500, including Engine+PaperBroker verification, trade-cap sweeps (1-4), P75-ATR/kR exit sweeps, causal HP condition profiles, traded-week 5m charting, ledger logging, and Resend email delivery. Use when asked to run, re-test, chart, or extend the weekly 5m P75 range breakout strategy.
---

# Weekly 5m P75 SuperTrend Range Breakout (`potions-weekly-p75-5m`)

## Strategy Definition (Strictly Causal, 5m RTH `09:30–16:00 NY`)

1. **P75 Trigger Candles:** Incremental EWM `ATR(14)` + `SuperTrend(14, 3.0)` on 5m RTH bars. Once `min_legs=10` completed ST legs have accumulated, `p75` is the expanding 75th percentile of prior completed leg max deviations (`(high - ST)/ATR` for uptrends, `(ST - low)/ATR` for downtrends). The first bar in a leg with `dev >= p75` is a P75 trigger candle.
2. **Range Source (`range_source`):**
   - `prev_week_last`: Active range `[rng_lo, rng_hi]` for week `W` is week `W-1`'s **last** P75 trigger candle's `[low, high]`.
   - `curr_week_first`: Active range `[rng_lo, rng_hi]` for week `W` is week `W`'s **first** P75 trigger candle's `[low, high]` (arms/trades only on bars strictly after that bar closes).
3. **Arming & Entry:** Price must visit inside `[rng_lo, rng_hi]` (`low <= rng_hi and high >= rng_lo`) to arm. The first 5m close outside the range submits a market entry (`live_after_ts = bar.ts` → next bar open fill with 1-tick slip + spread + fee).
4. **Stop Loss & Exits:**
   - SL = opposite range boundary (`rng_lo` for long, `rng_hi` for short).
   - `exit_mode="all_6r"`: 3 contracts all targeting `6R` (recommended winner on NQ/MNQ when paired with `long_only=True`).
   - `exit_mode="ladder_be_tp1"` / `"ladder_be_tp2"`: 3 contracts (`1R` / `3R` / Friday EOW runner), moving remaining SL(s) to BE when TP1 or TP2 fills.
   - Friday EOW flatten at `15:50 NY` (no weekend carry).

## Key Files

- **Plugin:** `live/strategies/weekly_p75_5m.py` (`WeeklyP755mStrategy`, registered as `weekly_p75_5m` in `live/registry.py`)
- **Full Broker-Like Basket & Deep-Check Suite:** `live/weekly_p75_5m_full_suite.py` → `live/state/weekly_p75_5m_broker/`
- **Deep-Check / Trade-Cap / P75-ATR Exit Study (`prev_week_last`):** `live/weekly_last_p75_5m_deepcheck_hp.py` → `live/state/weekly_last_p75_5m/deep_check_hp/`
- **HP Filter Test (LONG + Mon/Thu + Session Windows):** `live/weekly_last_p75_5m_hp_filter_test.py` → `live/state/weekly_last_p75_5m/hp_filter_test/`
- **MNQ Visual Weekly P75 Charts (no trades):** `live/mnq_5m_p75_weekly_charts.py` → `live/state/mnq_5m_p75_weekly_charts/`
- **MNQ Traded-Week Charts (with TP1/TP2):** `live/mnq_weekly_last_p75_200_charts.py` → `live/state/weekly_last_p75_5m/mnq_traded_week_charts/`

## Standard Reproduction Commands

```bash
# 1. Full 7-market broker-like suite (prev_week_last + curr_week_first + Engine+PaperBroker + NQ ALL_3_6R charts + email)
python3 -m live.weekly_p75_5m_full_suite --email

# 2. prev_week_last trade-cap (1..4) + 3/4/6/10 P75-ATR exit study + HP profile (MNQ & NQ)
python3 -m live.weekly_last_p75_5m_deepcheck_hp --email

# 3. LONG-only + Mon/Thu + session window causal replay
python3 -m live.weekly_last_p75_5m_hp_filter_test --email

# 4. Regenerate MNQ traded-week charts with TP1/TP2 dashed levels & email 40 PNGs (no zips)
python3 -m live.mnq_weekly_last_p75_200_charts --limit 200 --email-count 40
```

## Charting & Delivery Standards

- Always convert `trades.csv` UTC timestamps to `America/New_York` before aligning markers to NY-indexed 5m bars.
- Never zip email chart attachments — send batches of 10 PNGs via `live.notify_email.send_email`.
- Always log runs to `data/validation/broker_run_ledger.csv` via `live.run_ledger` and update `live/CHANGE_LOG.md` and `mnq/case_studies/STRATEGY_TRACKER.md`.
