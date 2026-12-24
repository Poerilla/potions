"""1) Render ALL MNQ GLOBEX_24H LADDER_BE1R traded-week charts (826 trades, 0 errors,
      01_mnq_5m_week_2025-10-13.png style, NO SuperTrend lines, showing TP1 1R & TP2 3R).
   2) Run strictly causal, point-in-time High-Probability (HP) filter & trade-count-reduction
      analysis on NQ GLOBEX_24H LADDER_BE1R (3,042 trades, 0 errors) with IS (<=2018) vs
      OOS (>=2019) validation.

Outputs:
  live/state/weekly_p75_5m_exit_sweep_updated/mnq_globex_24h_ladder_be1r_charts/
    001_mnq_week_YYYY-MM-DD.png ... + INDEX.md + chart_manifest.csv + index.html
  live/state/weekly_p75_5m_exit_sweep_updated/nq_globex_hp/
    nq_globex_hp_conditions.csv
    nq_globex_hp_combos.csv
    NQ_GLOBEX_HP_REPORT.md
    nq_globex_hp_summary.png

Run:
  python3 -m live.weekly_p75_5m_globex_mnq_charts_and_nq_hp --workers 8 --email
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from .notify_email import send_email
from .weekly_p75_5m_exit_sweep_updated import load_5m_features

REPO = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO / "live" / "state" / "weekly_p75_5m_four_experiments" / "engine_states"
OUT_ROOT = REPO / "live" / "state" / "weekly_p75_5m_exit_sweep_updated"
MNQ_CHARTS_DIR = OUT_ROOT / "mnq_globex_24h_ladder_be1r_charts"
NQ_HP_DIR = OUT_ROOT / "nq_globex_hp"

MNQ_PQ = REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet"
NQ_PQ = REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet"
MNQ_FILLS = ENGINE_ROOT / "mnq_top_globex_24h_ladder_be1r" / "fills.csv"
NQ_FILLS = ENGINE_ROOT / "nq_top_globex_24h_ladder_be1r" / "fills.csv"


def reconstruct_trades(fills_path: Path, pv: float, fee: float) -> pd.DataFrame:
    fdf = pd.read_csv(fills_path)
    fdf["ts_ny"] = pd.to_datetime(fdf["ts"], utc=True).dt.tz_convert("America/New_York")
    rows = []
    for tid, grp in fdf.groupby("trade_id", sort=False):
        ent = grp[grp["reason"] == "entry"]
        ex = grp[grp["reason"] != "entry"]
        if ent.empty or ex.empty:
            continue
        ep = float(ent["price"].iloc[0])
        ets = ent["ts_ny"].iloc[0]
        xts = ex["ts_ny"].iloc[-1]
        qty_tot = int(ex["quantity"].sum())
        xp = float((ex["price"] * ex["quantity"]).sum() / max(1, qty_tot))
        net = (xp - ep) * pv * qty_tot - 2.0 * fee * qty_tot
        ws = (ets.tz_localize(None) - pd.Timedelta(days=ets.weekday())).strftime("%Y-%m-%d")
        rows.append({
            "trade_id": tid,
            "entry_ts": ets,
            "exit_ts": xts,
            "entry_px": ep,
            "exit_px": xp,
            "qty": qty_tot,
            "net_usd": round(net, 2),
            "hold_hrs": round((xts - ets).total_seconds() / 3600.0, 2),
            "week_start": ws,
        })
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def _render_mnq_week(task: Tuple) -> Dict:
    ws, wdf_dict, tr_rows, out_png_str, rank = task
    out_png = Path(out_png_str)
    wdf = pd.DataFrame(wdf_dict).reset_index(drop=True)
    x = np.arange(len(wdf))

    fig, (ax, axv) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]}
    )

    # Shaded causal P75 reference range (curr_week_first)
    has_rng = wdf["curr_lo"].notna() & wdf["curr_hi"].notna()
    rlo_first = float(wdf.loc[has_rng, "curr_lo"].iloc[0]) if has_rng.any() else np.nan
    rhi_first = float(wdf.loc[has_rng, "curr_hi"].iloc[0]) if has_rng.any() else np.nan
    if has_rng.any():
        ax.fill_between(
            x, wdf["curr_lo"].values, wdf["curr_hi"].values,
            where=has_rng.values, step="post", color="#f5b041", alpha=0.28, zorder=1,
            label=f"P75 Reference Range [{rlo_first:.2f}, {rhi_first:.2f}]",
        )
        ax.plot(x, wdf["curr_hi"].where(has_rng).values, drawstyle="steps-post", color="#d35400", lw=1.1, ls="--", alpha=0.85, zorder=2)
        ax.plot(x, wdf["curr_lo"].where(has_rng).values, drawstyle="steps-post", color="#d35400", lw=1.1, ls="--", alpha=0.85, zorder=2)

    # 5m candlesticks (NO SuperTrend lines)
    op = wdf["open"].values
    hi = wdf["high"].values
    lo = wdf["low"].values
    cl = wdf["close"].values
    for i in range(len(wdf)):
        up = cl[i] >= op[i]
        col = "#009c5b" if up else "#d62728"
        ax.plot([i, i], [lo[i], hi[i]], color=col, lw=0.6, zorder=3)
        body_lo = min(op[i], cl[i])
        body_h = max(abs(cl[i] - op[i]), 0.25)
        ax.add_patch(Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, lw=0.35, zorder=4))

    ts_arr = pd.to_datetime(wdf["ts_naive"]).values
    labeled = {"entry": False, "win": False, "loss": False, "tp1": False, "tp2": False}
    for tr in tr_rows:
        ie = min(max(int(np.searchsorted(ts_arr, np.datetime64(tr["entry_ts_naive"]))), 0), len(wdf) - 1)
        ix = min(max(int(np.searchsorted(ts_arr, np.datetime64(tr["exit_ts_naive"]))), 0), len(wdf) - 1)
        ep = float(tr["entry_px"])
        xp = float(tr["exit_px"])
        net = float(tr["net_usd"])
        rlo_e = float(wdf["curr_lo"].iloc[ie]) if not pd.isna(wdf["curr_lo"].iloc[ie]) else rlo_first
        if not np.isnan(rlo_e) and ep > rlo_e:
            R = ep - rlo_e
            tp1 = ep + 1.0 * R
            tp2 = ep + 3.0 * R
            span_end = max(ix, min(ie + 12, len(wdf) - 1))
            ax.plot([ie, span_end], [tp1, tp1], color="#1e8449", lw=1.0, ls="--", alpha=0.85, zorder=5,
                    label="TP1 (1R -> BE)" if not labeled["tp1"] else None)
            ax.plot([ie, span_end], [tp2, tp2], color="#0b5345", lw=1.1, ls="-.", alpha=0.85, zorder=5,
                    label="TP2 (3R)" if not labeled["tp2"] else None)
            labeled["tp1"] = True
            labeled["tp2"] = True

        col = "#009c5b" if net >= 0 else "#d62728"
        ax.scatter([ie], [ep], marker="^", s=85, color="#1f77b4", edgecolors="white", lw=0.5, zorder=7,
                   label="LONG Entry" if not labeled["entry"] else None)
        labeled["entry"] = True
        ex_lbl = None
        if net >= 0 and not labeled["win"]:
            ex_lbl = "Exit (Win)"
            labeled["win"] = True
        elif net < 0 and not labeled["loss"]:
            ex_lbl = "Exit (Loss)"
            labeled["loss"] = True
        ax.scatter([ix], [xp], marker="X", s=75, color=col, edgecolors="white", lw=0.45, zorder=7, label=ex_lbl)
        ax.plot([ie, ix], [ep, xp], color=col, lw=1.0, ls=":", alpha=0.8, zorder=6)

    # Friday 15:50 EOW dashed line
    fri_idx = np.where(((wdf["weekday"] == 4) & (wdf["hm"] == 15 * 60 + 50)).values)[0]
    if len(fri_idx):
        ax.axvline(fri_idx[0], color="#444444", lw=1.0, ls="--", alpha=0.75, label="Fri 15:50 EOW")
        axv.axvline(fri_idx[0], color="#444444", lw=1.0, ls="--", alpha=0.75)

    dates = wdf["date_lbl"].values
    day_starts = [0] + [i for i in range(1, len(wdf)) if dates[i] != dates[i - 1]]
    for ds in day_starts[1:]:
        ax.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)
        axv.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)

    axv.bar(x, wdf["volume"].values, width=0.65, color="#7f8c8d", alpha=0.55)
    axv.set_xticks(day_starts)
    axv.set_xticklabels([dates[i] for i in day_starts], fontsize=9.5)
    axv.set_ylabel("Volume")
    axv.grid(True, alpha=0.2)

    wk_net = sum(float(t["net_usd"]) for t in tr_rows)
    ax.set_title(
        f"MNQ 5m GLOBEX 24H — Week of {ws} | WeeklyP755mStrategy LONG_only LADDER_BE1R (curr_week_first) | "
        f"Trades: {len(tr_rows)} | Net: ${wk_net:,.0f}",
        fontsize=12.5, fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.2)
    ax.legend(loc="upper left", fontsize=8.5)
    ax.set_xlim(-1, len(wdf) + 1)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=110)
    plt.close(fig)
    return {"rank": rank, "week_start": ws, "trades": len(tr_rows), "week_net_usd": round(wk_net, 2), "file": out_png.name}


def build_mnq_globex_charts(workers: int) -> List[Dict]:
    if MNQ_CHARTS_DIR.exists():
        for old in MNQ_CHARTS_DIR.glob("*.png"):
            old.unlink()
    MNQ_CHARTS_DIR.mkdir(parents=True, exist_ok=True)

    df = load_5m_features(MNQ_PQ, full_24h=True)
    df["ts_naive"] = df["ts"].dt.tz_localize(None)
    df["date_lbl"] = df["ts"].dt.strftime("%a %m-%d")
    df["weekday"] = df["ts"].dt.weekday
    df["hm"] = df["ts"].dt.hour * 60 + df["ts"].dt.minute

    tr = reconstruct_trades(MNQ_FILLS, pv=2.0, fee=0.85)
    tr["entry_ts_naive"] = tr["entry_ts"].dt.tz_localize(None)
    tr["exit_ts_naive"] = tr["exit_ts"].dt.tz_localize(None)

    cols = ["ts_naive", "date_lbl", "weekday", "hm", "open", "high", "low", "close", "volume", "curr_lo", "curr_hi"]
    tasks = []
    for rank, ws in enumerate(sorted(tr["week_start"].unique()), start=1):
        wdf = df.loc[df["week_start"] == ws, cols]
        if wdf.empty:
            continue
        wtr = tr[tr["week_start"] == ws].sort_values("entry_ts")
        tr_rows = wtr[["entry_ts_naive", "exit_ts_naive", "entry_px", "exit_px", "net_usd"]].to_dict("records")
        png = MNQ_CHARTS_DIR / f"{rank:03d}_mnq_week_{ws}.png"
        tasks.append((ws, wdf.to_dict("list"), tr_rows, str(png), rank))

    manifest: List[Dict] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_render_mnq_week, tasks, chunksize=8):
            manifest.append(res)
    manifest.sort(key=lambda r: r["rank"])
    pd.DataFrame(manifest).to_csv(MNQ_CHARTS_DIR / "chart_manifest.csv", index=False)

    tot_tr = sum(m["trades"] for m in manifest)
    tot_net = sum(m["week_net_usd"] for m in manifest)
    idx_lines = [
        f"# MNQ 5m GLOBEX 24H Trade Charts — WeeklyP755mStrategy LONG_only `LADDER_BE1R` (`curr_week_first`)",
        "",
        f"Total traded weeks: **{len(manifest)}** | Total trades: **{tot_tr}** | Total Net: **${tot_net:,.0f}**",
        "",
    ]
    for m in manifest:
        idx_lines.append(f"- `{m['file']}` — Week of {m['week_start']} | {m['trades']} trades | `${m['week_net_usd']:,.0f}`")
    (MNQ_CHARTS_DIR / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

    html = [
        "<!doctype html><html><head><meta charset='utf-8'><title>MNQ GLOBEX 24H LADDER_BE1R Trade Charts</title></head><body>",
        f"<h1>MNQ GLOBEX 24H LADDER_BE1R ({len(manifest)} weeks, {tot_tr} trades, ${tot_net:,.0f})</h1>",
    ]
    for m in manifest:
        html.append(f"<h3>{m['week_start']} — {m['trades']} trades — ${m['week_net_usd']:,.0f}</h3>")
        html.append(f"<img src='{m['file']}' style='max-width:100%;'><hr>")
    html.append("</body></html>")
    (MNQ_CHARTS_DIR / "index.html").write_text("\n".join(html) + "\n", encoding="utf-8")
    print(f"Rendered {len(manifest)} MNQ GLOBEX_24H LADDER_BE1R weeks ({tot_tr} trades) -> {MNQ_CHARTS_DIR}", flush=True)
    return manifest


def _metrics(sub: pd.DataFrame) -> Dict:
    if sub.empty:
        return {"trades": 0, "net": 0.0, "dd": 0.0, "ns": 0.0, "wr": 0.0, "pf": 0.0, "avg_tr": 0.0}
    eq = sub["net_usd"].cumsum()
    dd = float((eq - eq.cummax()).min())
    net = float(sub["net_usd"].sum())
    ns = (net / abs(dd)) if dd < 0 else (99.0 if net > 0 else 0.0)
    wins = sub[sub["net_usd"] > 0]["net_usd"]
    losses = sub[sub["net_usd"] < 0]["net_usd"]
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() < 0 else (99.0 if net > 0 else 0.0)
    return {
        "trades": int(len(sub)),
        "net": round(net, 2),
        "dd": round(dd, 2),
        "ns": round(ns, 3),
        "wr": round(100.0 * len(wins) / len(sub), 2),
        "pf": round(pf, 3),
        "avg_tr": round(net / len(sub), 2),
    }


def run_nq_globex_causal_hp() -> Tuple[pd.DataFrame, pd.DataFrame, str, Path]:
    """Strictly causal point-in-time HP analysis on NQ GLOBEX_24H LADDER_BE1R (3,042 trades)."""
    NQ_HP_DIR.mkdir(parents=True, exist_ok=True)
    df = load_5m_features(NQ_PQ, full_24h=True)
    tr = reconstruct_trades(NQ_FILLS, pv=20.0, fee=2.50)

    # Strictly causal daily features (computed from PRIOR completed calendar day D-1)
    df["ny_date"] = df["ts"].dt.strftime("%Y-%m-%d")
    daily = df.groupby("ny_date").agg(d_close=("close", "last"), d_high=("high", "max"), d_low=("low", "min"))
    daily["sma20_d1"] = daily["d_close"].rolling(20, min_periods=20).mean().shift(1)
    daily["sma50_d1"] = daily["d_close"].rolling(50, min_periods=50).mean().shift(1)
    daily["close_d1"] = daily["d_close"].shift(1)
    daily["above_sma20_d1"] = daily["close_d1"] > daily["sma20_d1"]
    daily["above_sma50_d1"] = daily["close_d1"] > daily["sma50_d1"]

    # Strictly causal 1H RSI(14) shifted by 1 completed hour
    df_1h = df.set_index("ts")[["close"]].resample("1h").last().dropna()
    delta = df_1h["close"].diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    df_1h["rsi14_prev_1h"] = (100.0 - 100.0 / (1.0 + rs)).shift(1)

    # Strictly causal 5m signal-bar features (bar strictly BEFORE entry_ts fill bar)
    df["rng_width_atr"] = (df["curr_hi"] - df["curr_lo"]) / df["atr"].replace(0.0, np.nan)
    df["atr_expanding_med"] = df["atr"].expanding(min_periods=200).median()
    df["atr_above_med"] = df["atr"] > df["atr_expanding_med"]

    ts_idx = df["ts"].values
    ts_1h = df_1h.index.values

    # Attach strictly causal point-in-time features to each trade
    tr["year"] = tr["entry_ts"].dt.year
    tr["dow"] = tr["entry_ts"].dt.day_name().str[:3]
    tr["hour_ny"] = tr["entry_ts"].dt.hour
    tr["ny_date"] = tr["entry_ts"].dt.strftime("%Y-%m-%d")
    tr["nth_in_week"] = tr.groupby("week_start").cumcount() + 1

    def _sess(h: int) -> str:
        if 18 <= h <= 23 or 0 <= h < 3:
            return "ASIA"
        if 3 <= h < 9:
            return "LONDON"
        if 9 <= h < 12:
            return "NY_AM"
        return "NY_PM"

    tr["session"] = tr["hour_ny"].map(_sess)
    tr["above_sma20_d1"] = tr["ny_date"].map(daily["above_sma20_d1"]).fillna(False)
    tr["above_sma50_d1"] = tr["ny_date"].map(daily["above_sma50_d1"]).fillna(False)

    # Signal bar = bar strictly preceding entry_ts (index - 1)
    sig_idx = np.clip(np.searchsorted(ts_idx, tr["entry_ts"].values) - 1, 0, len(df) - 1)
    tr["sig_rng_width_atr"] = df["rng_width_atr"].values[sig_idx]
    tr["sig_atr_above_med"] = df["atr_above_med"].values[sig_idx]

    h_idx = np.clip(np.searchsorted(ts_1h, tr["entry_ts"].values) - 1, 0, len(df_1h) - 1)
    tr["rsi14_prev_1h"] = df_1h["rsi14_prev_1h"].values[h_idx]

    # Expanding causal median of sig_rng_width_atr across prior trades
    tr["rng_width_le_med"] = tr["sig_rng_width_atr"] <= tr["sig_rng_width_atr"].expanding(min_periods=30).median().shift(1)

    base = _metrics(tr)
    is_mask = tr["year"] <= 2018
    oos_mask = tr["year"] >= 2019

    # Candidate strictly causal point-in-time filters
    filters: List[Tuple[str, pd.Series]] = [
        ("ALL_BASELINE", pd.Series(True, index=tr.index)),
        ("nth_in_week <= 1 (1st trade/wk)", tr["nth_in_week"] <= 1),
        ("nth_in_week <= 2 (max 2/wk)", tr["nth_in_week"] <= 2),
        ("nth_in_week <= 3 (max 3/wk)", tr["nth_in_week"] <= 3),
        ("nth_in_week <= 4 (max 4/wk)", tr["nth_in_week"] <= 4),
        ("Exclude ASIA (London+NY only)", tr["session"] != "ASIA"),
        ("Exclude NY_PM (Asia+Lon+NY_AM)", tr["session"] != "NY_PM"),
        ("Exclude LONDON", tr["session"] != "LONDON"),
        ("NY_AM + LONDON only", tr["session"].isin(["LONDON", "NY_AM"])),
        ("ASIA + LONDON only", tr["session"].isin(["ASIA", "LONDON"])),
        ("Skip Monday", tr["dow"] != "Mon"),
        ("Skip Friday", tr["dow"] != "Fri"),
        ("Tue-Thu only", tr["dow"].isin(["Tue", "Wed", "Thu"])),
        ("D-1 Close > SMA20 (causal)", tr["above_sma20_d1"]),
        ("D-1 Close > SMA50 (causal)", tr["above_sma50_d1"]),
        ("1H RSI(14) t-1 >= 50", tr["rsi14_prev_1h"] >= 50.0),
        ("1H RSI(14) t-1 <= 70", tr["rsi14_prev_1h"] <= 70.0),
        ("1H RSI(14) t-1 in [45, 70]", (tr["rsi14_prev_1h"] >= 45.0) & (tr["rsi14_prev_1h"] <= 70.0)),
        ("5m ATR > expanding median", tr["sig_atr_above_med"]),
        ("Range width <= expanding med", tr["rng_width_le_med"].fillna(True)),
    ]

    cond_rows = []
    for name, mask in filters:
        m_all = _metrics(tr[mask])
        m_is = _metrics(tr[mask & is_mask])
        m_oos = _metrics(tr[mask & oos_mask])
        cond_rows.append({
            "filter": name,
            "trades": m_all["trades"],
            "pct_kept": round(100.0 * m_all["trades"] / max(1, base["trades"]), 1),
            "net_usd": m_all["net"],
            "dd_usd": m_all["dd"],
            "ns_all": m_all["ns"],
            "pf_all": m_all["pf"],
            "avg_tr": m_all["avg_tr"],
            "ns_is_10_18": m_is["ns"],
            "ns_oos_19_26": m_oos["ns"],
            "oos_net": m_oos["net"],
        })
    cdf = pd.DataFrame(cond_rows).sort_values("ns_all", ascending=False)
    cdf.to_csv(NQ_HP_DIR / "nq_globex_hp_conditions.csv", index=False)

    # Test clean causal 2-filter combinations that cut trade count meaningfully
    combos = [
        ("ALL_BASELINE", pd.Series(True, index=tr.index)),
        ("max 2/wk + D-1 > SMA20", (tr["nth_in_week"] <= 2) & tr["above_sma20_d1"]),
        ("max 3/wk + D-1 > SMA20", (tr["nth_in_week"] <= 3) & tr["above_sma20_d1"]),
        ("max 3/wk + D-1 > SMA50", (tr["nth_in_week"] <= 3) & tr["above_sma50_d1"]),
        ("max 2/wk + 1H RSI>=50", (tr["nth_in_week"] <= 2) & (tr["rsi14_prev_1h"] >= 50.0)),
        ("max 3/wk + 1H RSI>=50", (tr["nth_in_week"] <= 3) & (tr["rsi14_prev_1h"] >= 50.0)),
        ("max 3/wk + Skip Fri", (tr["nth_in_week"] <= 3) & (tr["dow"] != "Fri")),
        ("max 3/wk + Excl NY_PM", (tr["nth_in_week"] <= 3) & (tr["session"] != "NY_PM")),
        ("Excl NY_PM + D-1 > SMA50", (tr["session"] != "NY_PM") & tr["above_sma50_d1"]),
        ("Excl ASIA + max 3/wk", (tr["session"] != "ASIA") & (tr["nth_in_week"] <= 3)),
        ("D-1 > SMA50 + 1H RSI>=50", tr["above_sma50_d1"] & (tr["rsi14_prev_1h"] >= 50.0)),
    ]
    combo_rows = []
    for name, mask in combos:
        m_all = _metrics(tr[mask])
        m_is = _metrics(tr[mask & is_mask])
        m_oos = _metrics(tr[mask & oos_mask])
        combo_rows.append({
            "combo": name,
            "trades": m_all["trades"],
            "pct_kept": round(100.0 * m_all["trades"] / max(1, base["trades"]), 1),
            "net_usd": m_all["net"],
            "dd_usd": m_all["dd"],
            "ns_all": m_all["ns"],
            "pf_all": m_all["pf"],
            "avg_tr": m_all["avg_tr"],
            "ns_is_10_18": m_is["ns"],
            "ns_oos_19_26": m_oos["ns"],
            "oos_net": m_oos["net"],
        })
    kdf = pd.DataFrame(combo_rows).sort_values("ns_all", ascending=False)
    kdf.to_csv(NQ_HP_DIR / "nq_globex_hp_combos.csv", index=False)

    # Summary chart: Trade Count vs N/S (IS vs OOS) for top single filters & combos
    fig, axes = plt.subplots(1, 2, figsize=(16, 6.5))
    top_s = cdf.head(12).iloc[::-1]
    y = np.arange(len(top_s))
    axes[0].barh(y - 0.18, top_s["ns_is_10_18"], height=0.35, color="#2e86c1", label="IS (2010-2018) N/S")
    axes[0].barh(y + 0.18, top_s["ns_oos_19_26"], height=0.35, color="#009c5b", label="OOS (2019-2026) N/S")
    axes[0].set_yticks(y)
    axes[0].set_yticklabels([f"{r['filter']} ({r['trades']}tr)" for _, r in top_s.iterrows()], fontsize=8.5)
    axes[0].set_xlabel("Closed N/S")
    axes[0].set_title("NQ GLOBEX_24H LADDER_BE1R — Single Causal Filters (IS vs OOS)", fontweight="bold")
    axes[0].legend(fontsize=8.5)
    axes[0].grid(True, axis="x", alpha=0.25)

    top_k = kdf.iloc[::-1]
    yk = np.arange(len(top_k))
    axes[1].barh(yk - 0.18, top_k["ns_is_10_18"], height=0.35, color="#2e86c1", label="IS (2010-2018) N/S")
    axes[1].barh(yk + 0.18, top_k["ns_oos_19_26"], height=0.35, color="#009c5b", label="OOS (2019-2026) N/S")
    axes[1].set_yticks(yk)
    axes[1].set_yticklabels([f"{r['combo']} ({r['trades']}tr)" for _, r in top_k.iterrows()], fontsize=8.5)
    axes[1].set_xlabel("Closed N/S")
    axes[1].set_title("NQ GLOBEX_24H LADDER_BE1R — Causal 2-Filter Combos (IS vs OOS)", fontweight="bold")
    axes[1].legend(fontsize=8.5)
    axes[1].grid(True, axis="x", alpha=0.25)

    fig.suptitle("Strictly Causal Point-in-Time HP Trade-Count Reduction — NQ GLOBEX_24H LADDER_BE1R", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    png = NQ_HP_DIR / "nq_globex_hp_summary.png"
    fig.savefig(png, dpi=150)
    plt.close(fig)

    lines = [
        "# NQ `GLOBEX_24H` `LADDER_BE1R` — Strictly Causal Point-in-Time HP Analysis",
        "",
        f"Baseline (fixed `Engine + PaperBroker`, 0 errors): **{base['trades']} trades | Net ${base['net']:,.0f} | DD ${base['dd']:,.0f} | N/S {base['ns']:.2f} | PF {base['pf']:.2f} | Avg/tr ${base['avg_tr']:,.2f}**",
        "",
        "All filters use strictly causal point-in-time information available at or before the signal bar close (D-1 daily SMA, t-1 1H RSI, expanding median, causal nth-trade counter, session/weekday).",
        "",
        "## Single Causal Filters (Ranked by Full-Sample N/S, with IS 2010–2018 vs OOS 2019–2026)",
        "| Filter | Trades | % Kept | Net USD | DD USD | N/S All | PF | Avg/Tr | IS N/S | OOS N/S |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in cdf.iterrows():
        lines.append(
            f"| {r['filter']} | {r['trades']} | {r['pct_kept']:.1f}% | ${r['net_usd']:,.0f} | ${r['dd_usd']:,.0f} | "
            f"{r['ns_all']:.2f} | {r['pf_all']:.2f} | ${r['avg_tr']:,.0f} | {r['ns_is_10_18']:.2f} | {r['ns_oos_19_26']:.2f} |"
        )
    lines += [
        "",
        "## Causal 2-Filter Combinations (Trade-Count Reduction)",
        "| Combo | Trades | % Kept | Net USD | DD USD | N/S All | PF | Avg/Tr | IS N/S | OOS N/S |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in kdf.iterrows():
        lines.append(
            f"| {r['combo']} | {r['trades']} | {r['pct_kept']:.1f}% | ${r['net_usd']:,.0f} | ${r['dd_usd']:,.0f} | "
            f"{r['ns_all']:.2f} | {r['pf_all']:.2f} | ${r['avg_tr']:,.0f} | {r['ns_is_10_18']:.2f} | {r['ns_oos_19_26']:.2f} |"
        )
    report = "\n".join(lines) + "\n"
    (NQ_HP_DIR / "NQ_GLOBEX_HP_REPORT.md").write_text(report, encoding="utf-8")
    print(f"Completed NQ GLOBEX_24H causal HP analysis -> {NQ_HP_DIR}", flush=True)
    return cdf, kdf, report, png


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    manifest = build_mnq_globex_charts(args.workers)
    _, _, hp_report, hp_png = run_nq_globex_causal_hp()

    if args.email:
        by_net = sorted(manifest, key=lambda r: r["week_net_usd"], reverse=True)
        picks = [by_net[0], by_net[1]] + manifest[-4:]
        atts = [str(hp_png)]
        seen = set()
        for p in picks:
            fp = str(MNQ_CHARTS_DIR / p["file"])
            if fp not in seen:
                seen.add(fp)
                atts.append(fp)
        send_email(
            subject="potions MNQ GLOBEX_24H Trade Charts + NQ Causal HP Trade-Count Reduction",
            body=f"MNQ GLOBEX_24H LADDER_BE1R Charts: {len(manifest)} weeks -> {MNQ_CHARTS_DIR}\n\n" + hp_report,
            to=args.to,
            attachments=atts,
        )
        print("Sent MNQ charts + NQ HP email", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
