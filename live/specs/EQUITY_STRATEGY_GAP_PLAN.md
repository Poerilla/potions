# Equity Strategy Gap Plan

Research-only build plan for well-documented equity strategies **not yet studied**
in this repo. Each study reuses `live/annual_momentum_engine.py` where possible,
writes a hub under `live/state/<name>/`, emails on finish (`potions-job-email`),
and logs to `broker_run_ledger.csv` (`potions-run-ledger`). No promotion/commit
unless explicitly asked.

## Shared scaffolding (every driver)

```
from .annual_momentum_engine import (
    load_panel, simulate_annual, make_momentum_select, make_random_select,
    univ_sp500, univ_sp400, univ_sp600, univ_sp1500,
    metrics_from_equity, buy_hold_etf, xirr, rank_prior_year, calendar_year_return,
    START_CAPITAL,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

OUT = REPO / "live" / "state" / "<study_name>"
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true"); ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com"); ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()
    run_id = begin_run(run_class="backtest", variant_slug="<study_name>",
                       instrument="EQUITIES_US", hub_path=str(OUT), engine="annual_momentum_engine")
    try:
        md = load_panel(etf_extra=[...cash/benchmark ETFs...])
        ... build books, run sims, write summary.csv / SUMMARY.md / charts / equity/*.csv ...
        complete_run(run_id, net_usd=..., sharpe=..., calmar=..., n_years=..., meta=findings)
        if args.email and not args.no_email:
            send_email(subject="potions: <study> — <stance>", body=text, html=html, to=args.to,
                       attachments=[OUT/"charts/equity.png"])
    except Exception:
        fail_run(run_id, notes=traceback.format_exc()[-4000:]); raise
```

Two extension points cover most of the plan:

* **Selection-time wrapper** — wrap a `SelectFn` `(year, asof) -> (picks, label)`.
  Risk-off = return `["SHY"]` (cash proxy) so the engine simply holds it.
* **Daily exposure overlay** — operate on a finished daily equity/return series:
  `r_overlaid_t = w_{t-1} * r_strat_t + (1 - w_{t-1}) * r_cash_t`, with `w`
  **lagged one day** (causal). Reuse `metrics_from_equity` on the rebuilt curve.

Baseline comparators for all: Top1-alone, Top3-alone, QQQ/Top1 60/40, SPY B&H,
SPMO B&H (already produced by existing hubs — load their equity CSVs).

---

## Tier 1 — drawdown-tamers (data already loaded, run first)

### 1. `dual_momentum_cash_filter`  (absolute / dual momentum, GEM-style)
Selection-time wrapper on the existing Top1/Top3 momentum select.

```
def absolute_momentum_wrap(base_select, md, cash="BIL", lookback_m=12):
    def fn(year, asof):
        picks, label = base_select(year, asof)         # relative winner(s)
        # absolute gate: each pick's own trailing lookback return vs cash
        cash_ret = trailing_return(md, cash, asof, lookback_m)
        kept = [t for t in picks if trailing_return(md, t, asof, lookback_m) > cash_ret]
        if not kept:
            return [cash], f"{label}+abs_off"      # risk-off → hold cash proxy
        return kept, f"{label}+abs_on"
    return fn
# trailing_return: md.close[t] ratio over ~lookback_m*21 sessions ending <= asof
```
Books: Top1, Top3 × {abs filter on/off} × lookback {6,12} months, cash ∈ {BIL,SHY}.
Nulls: random winner + same gate (reuse `make_random_select`). Output per-book
CAGR/MDD/Calmar/time-in-cash, plus years the gate parked in cash.
**Hypothesis:** cuts the −80% Top1 DD by sitting out 2008/2022-style regimes with
minimal CAGR give-up.

### 2. `vol_target_overlay`  (volatility targeting + inverse-vol sleeve sizing)
Daily overlay — no engine change. Two variants:

```
# (a) whole-book vol target
rv = strat_rets.rolling(win).std() * sqrt(252)        # win in {20,60}
w  = (target_vol / rv).clip(upper=1.0).shift(1)       # causal, no leverage>1
r_overlaid = w*strat_rets + (1-w)*cash_rets           # cash = SHY daily ret
# (b) inverse-vol sleeve for Top3: weight_i ∝ 1/vol_i (trailing 60d), renormalized
```
Sweep `target_vol ∈ {10,15,20}%`. Report CAGR/MDD/Calmar/avg exposure, overlaid vs raw.
**Hypothesis:** largest repeatable MDD reducer; expect Calmar up, CAGR modestly down.

### 3. `index_regime_200dma_gate`  (GTAA / Faber trend filter on the index)
Daily exposure overlay gated by the **market**, not the name.

```
spy = md.etf["SPY"]; sma200 = spy.rolling(200).mean()
regime = (spy > sma200).shift(1).astype(float)        # 1 risk-on else 0, lagged
r_overlaid = regime*strat_rets + (1-regime)*cash_rets
```
Variants: SMA {150,200,10-month}, confirm with QQQ breadth. Compare whole-book
gate vs per-name `spy_sma150_slope` gate already in `mature_trend_gate_deep_hp`.
**Hypothesis:** simple on/off avoids the worst bear legs; measure whipsaw cost.

---

## Tier 2 — selection-time signals

### 4. `factor_composite`  (momentum × quality / value / low-vol)
Needs light fundamentals (yfinance `.info`: trailingPE, returnOnEquity, debt/equity,
profitMargins) cached to `OUT/cache/fundamentals.csv`. Composite z-score rank:
`score = z(mom12m) + z(quality) - z(value_cheap_is_better) - z(vol)`; pick Top-N.
Flag as **data-dependent / PIT-imperfect** (fundamentals are current-snapshot, not
point-in-time) — exploratory only, holdout-labelled.

### 5. `high52w_stage_breakout`  (52-week-high / Minervini / Darvas / Weinstein Stage 2)
Selection-time, price-only (fully PIT).

```
near_high = close >= 0.98 * close.rolling(252).max()
stage2 = (close > sma(150)) & (sma(50) > sma(150)) & (sma(150).diff(20) > 0)
# pick names that are near 52w high AND in stage2, rank by 12m momentum, Top-N
```
Darvas-box variant: entry on break of N-day box high, trail by box low.
Compare to relative-rank Top-N (distinct selection logic).

### 6. `breadth_internals_filter`  (% > 200DMA, advance-decline, NH-NL)
Compute daily breadth across the S&P panel (`md.close`): `pct_above_200 =
(close > close.rolling(200).mean()).mean(axis=1)`. Use as a **confirmation/risk
overlay** (risk-on when breadth > threshold or rising) and as a standalone thrust
signal (Zweig-style breadth thrust). Overlay like Tier-1 #3.

---

## Tier 3 — new engines / external data

### 7. `shortterm_mean_reversion`  (RSI-2 / Connors / Bollinger reversion)
New **daily** entry/exit engine (not the annual rotate). On a liquid universe
(S&P 100 or QQQ holdings): long when `RSI2 < 10 & close > sma200`, exit when
`close > sma5` or RSI2 > 70, time-stop N days. Equal-risk, max K concurrent.
Build a small event-style simulator; report per-trade stats, nulls (random entry
dates), and SPY-idle benchmark.

### 8. `pead_earnings_drift`  (post-earnings-announcement drift)
Needs earnings dates (yfinance `get_earnings_dates` / cached). Event study: buy
positive surprise / top-decile gap-up at next open, hold 20–60 sessions; measure
CAR vs matched non-event days. Data-dependent; exploratory.

### 9. `seasonality_calendar`  (turn-of-month, sell-in-May, day-of-week, overnight)
Price-only overlays/filters on SPY/QQQ and the Top-N book:
turn-of-month (last 1 + first 3 sessions), Halloween (Nov–Apr in / May–Oct out),
day-of-week, and **close-to-open overnight** vs intraday decomposition.
Report edge size + nulls (shuffled calendars).

### 10. `pairs_statarb`  (cointegration, market-neutral)
Engine: find cointegrated pairs within sectors (Engle-Granger / ADF on spread),
z-score the spread, enter ±2σ, exit 0σ, stop ±3.5σ. Dollar-neutral. Report
Sharpe, market beta (should be ~0), capacity caveats. New module, heavier.

### 11. `options_overlay`  (covered call / collar / PMCC on Top1)
Synthetic option pricing (Black-Scholes on realized/implied-vol proxy) layered on
the Top1 holding: monthly covered call at ~30-delta, collar (buy put / sell call),
PMCC. Measure DD shaping of the Top1 −80% path vs premium/upside give-up.
Approximate (no real option chain) — clearly labelled.

### 12. `sentiment_contrarian`  (put/call, AAII, breadth-thrust fade)
External data (AAII bull-bear, CBOE put/call). Fade sentiment extremes as a
risk-on/off overlay. Data-dependent; reuse `crypto_sentiment.py` plumbing style.

---

## Tier 4 — behavioral / analytical

### 13. `behavioral_discipline`  (disposition effect, frozen-rulebook, rebalance inertia)
Analytical comparison on existing Top-N books: (a) disciplined cut-loser/let-winner
exit rules vs discretionary-proxy; (b) cost of tinkering — frozen Jan-rotate vs
mid-year "improvements" (random re-picks); (c) rebalance-inertia (annual vs
quarterly vs monthly turnover drag). Tables + charts, no new engine.

### 14. `sizing_for_drawdown`  (Kelly / fractional-Kelly vs all-in Top1)
Overlay: size the Top1 sleeve by full / half / quarter Kelly from rolling
mean/var, park remainder in SHY; sweep a "max tolerable DD budget" and solve the
allocation that respects it. Frame around what a human can hold through −80%.

---

## Run order & handoff
1. Tier 1 (#1–#3) first — highest leverage, data already loaded. **Hand to subagent.**
2. Tier 2 (#4–#6).
3. Tier 3 (#7–#12) — each is a fresh engine / external data.
4. Tier 4 (#13–#14).

Each run: hub + `summary.csv` + `SUMMARY.md` + charts + equity CSVs + nulls where
applicable + email + ledger row. Stance = research-only unless asked to promote.
