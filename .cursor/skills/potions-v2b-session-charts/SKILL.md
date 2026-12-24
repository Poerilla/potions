---
name: potions-v2b-session-charts
description: >-
  Builds v2b-style session charts (OR band, stop entries, TO/TP measured-move
  levels, trade markers) with legend in the bottom right. Use for plain/ungated
  v2b, HP overlays, weekly Mon–Fri packs, or any StrategyPlugin v2b_scaleout
  review charts.
---

# Potions v2b session charts

Canonical OR / TO layout lives in `live/build_v2b_strategy_charts.py`
(`_plot_or_levels`). Prefer the DatetimeIndex + volume shell from
`potions-trade-charting` when building new packs; keep the **v2b level set**
and **legend bottom-right**.

## When to use

- Plain / ungated `v2b_scaleout` session reviews
- Causal HP overlays on basic v2b (e.g. MNQ `S_1_1_0` `pack_retest_OR_nfp`)
- Weekly folders `weeks/YYYY-Www/` with Mon–Fri day charts
- Any ask for “v2b style” opening-range + target charts

Drivers:
- MNQ S_1_1_0 best HP weekly pack: `python -m live.mnq_plain_v2b_hp_weekly_charts --email`
- MNQ S_0_1_0 (TP2-only): validate then charts —
  `python -m live.mnq_plain_v2b_s010_hp_overlay_broker_validate --email` then
  `python -m live.mnq_plain_v2b_hp_weekly_charts --book S_0_1_0 --email`
  (Note: screened HPs do **not** lift S_0_1_0 N/S; baseline wins.)

## Required visual layout

1. **Figure & panels** (trade-charting shell)
   - `figsize=(18, 8.5)`, `gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}`
   - Top: price + OR/TO + fills; bottom: volume `#168a5a` / `#c43d3d`, `alpha=0.45`
   - Save `dpi=135, bbox_inches="tight"`

2. **Candles**
   - Prefer **1-minute** RTH bars via `plot_candles` from
     `live/build_nq_1m_10am_open_sample_charts.py`
   - Real `America/New_York` `DatetimeIndex` (never integer bar indices)

3. **Opening range (09:30–09:45 ET)**
   - Shade first 15 RTH minutes: yellow/gold band, `alpha≈0.14`, label `09:30-09:45 OR`
   - `OR high` / `OR low` horizontal lines (`#2563eb` / `#7c3aed`)

4. **Entry stops + TO (take-out / measured-move) levels**
   - Tick size for MNQ/NQ: **0.25** (use market tick if known)
   - Long stop entry: `OR high + tick`; short stop: `OR low − tick` (dashed)
   - Long TO1 / TO2: `OR high + 1R`, `OR high + 2R` (dotted greens)
   - Short TO1 / TO2: `OR low − 1R`, `OR low − 2R` (dotted reds)
   - `R = OR high − OR low`

5. **Trade markers**
   - Long `#006dce` / short `#7b3fb2`
   - Entry `^` / `v` (`s=115`); exit `x` (`s=90`); connector line `lw=1.2`
   - Bold callout with arrow (units, side, net, exit reason)

6. **Legend (required)**
   - **`ax.legend(loc="lower right", fontsize=8)`** — bottom right, not upper left
   - Deduplicate labels; keep OR / stops / TO / entries readable

7. **Axes**
   - Volume axis: minute locator at `:00`/`:30`, `%H:%M`, labels rotated 90°, fontsize 7
   - Grid: `#e2e2e2`, `lw=0.55`, `alpha=0.75`

## Weekly pack layout

Under `live/state/<hub>/`:

| Artifact | Role |
|----------|------|
| `equity_overview.png` | Main hub equity + stress DD |
| `week_metrics.csv` | Per-week net, DD, return/risk, streaks inputs |
| `EXPECTANCY.md` / `risk_summary.csv` | Median/min/max/mean return & DD |
| `HP_SKIP.md` | Days skipped vs baseline, PnL sacrificed vs protection |
| `SURVIVAL.md` | $5k year / 6-mo survival + underfunded blowout |
| `weeks/YYYY-Www/` | `WEEK.md`, `day_manifest.csv`, `01_Mon_….png` … `05_Fri_….png`, `index.html` |
| `INDEX.md` / `SUMMARY.md` / `EMAIL.txt` | Hub summary + notify body |

## Related

- `potions-trade-charting` — sample-100 two-panel shell
- `live/build_v2b_strategy_charts.py` — original OR/TP helper
- `live/prior_opposed_best_ns_weekly_charts.py` — weekly folder / expectancy pattern
- `potions-job-email` / `potions-run-ledger` — always email + ledger on finish
