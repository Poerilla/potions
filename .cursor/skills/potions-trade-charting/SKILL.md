---
name: potions-trade-charting
description: >-
  Generates standardized potions intraday trade/session charts modeled on
  nq/case_studies/nq_1m_st_wick_retest_next_open_sample_100 (wide 18x8.5
  price+volume layout, 1m candles via plot_candles, step SuperTrend, NY
  DatetimeIndex axis, color-coded trade markers + callouts, INDEX.md +
  chart_manifest.csv). Use whenever generating trade, losing-trade, win/loss,
  or session review charts for futures or FX strategies.
---

# Potions trade charting (sample-100 canonical style)

Reference implementation:
- `live/nq_1m_supertrend_wick_retest_study.py` (`plot_day`)
- `live/build_nq_1m_10am_open_sample_charts.py` (`plot_candles`, `ten_am_open`)
- Reference hub: `nq/case_studies/nq_1m_st_wick_retest_next_open_sample_100/`

## Required visual layout

1. **Figure & panels**
   - 2-row shared-x figure: `figsize=(18, 8.5)`, `gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}`.
   - Top panel (`ax`): price + indicators + trade overlays.
   - Bottom panel (`vol_ax`): volume bars colored `#168a5a` (up) / `#c43d3d` (down), `alpha=0.45`.
   - Save with `dpi=135, bbox_inches="tight"`.

2. **Candlesticks**
   - Prefer **1-minute candles** even when the signal timeframe is higher (e.g. 3m/5m/15m), so intrabar wicks and fills are visible.
   - Reuse `plot_candles(ax, df, width_days=(1 / (24 * 60)) * 0.72)` from `live/build_nq_1m_10am_open_sample_charts.py`.

3. **SuperTrend / signal-TF overlays**
   - Plot higher-TF SuperTrend as a **post-step** line on the real `DatetimeIndex`:
     - Bull: `color="#009c5b"`, `linewidth=1.35`
     - Bear: `color="#d62728"`, `linewidth=1.35`
     - `ax.step(signal_df.index, bull, where="post", ...)`

4. **Session / clock reference lines**
   - Entry-window / open reference: `color="#0057b8"`, horizontal `lw=1.0, alpha=0.65`, vertical dashed `lw=0.9, alpha=0.55`.
   - Entry cutoff (e.g. `15:45` ET): vertical dashed `color="#333333"`, `lw=0.9, alpha=0.55`.

5. **Trade markers & annotations**
   - Side palette: long `#006dce`, short `#7b3fb2`.
   - Signal point (if applicable): diamond `marker="D"`, `s=70, zorder=10`.
   - Entry: `marker="^"` (long) / `"v"` (short), `s=115, zorder=11`.
   - Exit: `marker="x"`, `s=90, zorder=11`.
   - Entry→exit connector: `ax.plot([entry_ts, exit_ts], [entry, exit], color=color, linewidth=1.2, alpha=0.8)`.
   - Bold callout with arrow: `ax.annotate("%d %s $%.0f\n%s", xy=(entry_ts, entry), xytext=(8, 22 if long else -28), textcoords="offset points", fontsize=8, weight="bold", arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8})`.

6. **Axes, grid, legend**
   - Real `America/New_York` `DatetimeIndex` x-axis (never integer bar indices).
   - `vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=df.index.tz))` (or hourly for full-Globex windows).
   - `vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=df.index.tz))`, tick labels rotated `90°`, `fontsize=7`.
   - `ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)`.
   - `ax.legend(loc="upper left", fontsize=8)`.

## Required hub artifacts

Write under the study's output root:
- `charts/<nnn>_<session-or-trade>.png`
- `chart_manifest.csv` (`idx, session, trades, net_usd, chart`)
- `INDEX.md` (rule summary + metrics table + markdown links to every chart)
- Optional `index.html` gallery linking the PNGs.

## When NOT to use compact integer-index charts

Never default to narrow single-panel integer-index charts without volume when the user asks for trade/session charts — always use this two-panel `plot_candles` + `DatetimeIndex` template.
