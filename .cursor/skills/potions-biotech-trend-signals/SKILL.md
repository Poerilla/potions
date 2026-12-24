---
name: potions-biotech-trend-signals
description: >-
  Issues BUY (trending), SELL (trending down), or ACCUMULATE (bottoming)
  signals for biotech Top-1, Top-3, Top-20, the EW20 basket, and any extra
  ticker available via Yahoo. Use when the user asks for biotech buy/sell/
  accumulate calls, trend vs bottoming labels, or signals from the biotech
  trend-cycle study (SMA150, yearly ORB, EMA 8/21/55, ATR SuperTrend).
---

# Biotech trend signals (BUY / SELL / ACCUMULATE)

Hub: [`live/state/biotech_trend_signals/`](../../../live/state/biotech_trend_signals/)  
Driver: `live/biotech_trend_signals.py`  
Study (indicators + universe): `live/biotech_trend_cycle_study.py` →
[`live/state/biotech_trend_cycle_study/`](../../../live/state/biotech_trend_cycle_study/)

Research only — not live orders. Always email (`potions-job-email`) and ledger
(`potions-run-ledger`).

## Environment

```bash
cd /home/tester/hsm/potions
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
```

## Run

```bash
# Top-1 + Top-3 + Top-20 members + EW20 basket
python -m live.biotech_trend_signals --email

# Refetch Yahoo (ignore study price cache)
python -m live.biotech_trend_signals --refresh --email

# Any extra biotech / ETF available on Yahoo
python -m live.biotech_trend_signals --ticker MRNA --ticker XBI --ticker IBB --email
```

Default `--email` on if neither flag is passed. Prefer explicit `--email`.

## Actions

| Action | Meaning | Rule (pillars: SMA150 · ST · EMA stack · YORB) |
|--------|---------|--------------------------------------------------|
| **BUY** | Trending | ≥3 bull votes (soft: ≥2) **and** above SMA150 **and** ST long |
| **SELL** | Trending down | ≥3 bear votes (soft: ≥2) **and** below SMA150 **and** ST short |
| **ACCUMULATE** | Bottoming | Below / deep-below SMA150 **and** ST/EMA reclaim or recent flip/cross |
| HOLD | Mixed | No clear trend or bottom |

Pillars match the biotech trend-cycle study: SMA150 regime, ATR SuperTrend
(14, 3.0), EMA 8/21/55 stack, Yearly ORB (Jan–Mar → Apr–Dec regime).

## Scopes emitted

| Scope | Coverage |
|-------|----------|
| `top1` | Market-cap #1 (AMGN) |
| `top3` | Market-cap #1–#3 |
| `top20_member` | Each of the 20 pure-play names |
| `top20_basket` | Equal-weight Top-20 (`EW20`) |
| `extra` | `--ticker` names (any available Yahoo symbol) |

Universe list lives in `TOP20` inside `live/biotech_trend_cycle_study.py`.

## Procedure

1. Run the driver (above). Reuse study `prices_*.csv` unless `--refresh`.
2. Open hub `SIGNALS.md` / `signals.csv` / `EMAIL.txt`.
3. Lead the user reply with **Top 1 → Top 3 → EW20 → bucket lists** (BUY / ACCUMULATE / SELL).
4. For a named ticker: report its `action`, `reason`, pillar votes, and `dist_sma150_pct`.
5. Do not promote to live/demo from these labels alone.

## Artifacts

| File | Content |
|------|---------|
| `signals.csv` | All scopes + action + pillar fields |
| `SIGNALS.md` / `SUMMARY.md` | Tables for top1 / top3 / EW20 / members / extras |
| `EMAIL.txt` | Phone-friendly summary |
| `RUN_COMPLETE.json` | Machine findings |
| `ew20_basket.csv` | Synthetic EW index used for basket signal |

## Related

- Study charts / YoY: `python -m live.biotech_trend_cycle_study --email`
- Sector basket regimes: `live/sector_rotation_engine.py`
- Router: `potions-repo-router`
