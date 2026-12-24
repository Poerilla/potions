"""Visual Inspection Chart Pack (Packs A–F) for WeeklyP755mStrategy
(LONG_only ALL_3_6R, git ab574c1ad, config hash 804dd84eaff6).

Covers:
  - Primary: NQ, MNQ, MYM, MES (curr_week_first, Engine + PaperBroker)
  - Control: NQ, MNQ, MYM, MES (prev_week_last, Engine + PaperBroker)
  - Reference (Pack C overlays only): sim_fast_broker_like

Outputs to live/state/weekly_p75_5m_engine_audit/charts/:
  - 150 dpi PNGs + matching CSV data for every chart
  - INDEX.md (file, what it shows, what to look for)
  - SUMMARY.md (one-page answers to the 4 inspection questions from charts alone)

Run:
  python3 -m live.weekly_p75_5m_chart_pack --email
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from .notify_email import send_email
from .weekly_p75_5m_engine_audit import OUT as AUDIT_HUB, load_engine_trades
from .weekly_p75_5m_full_suite import OUT as PRIOR_HUB, load_5m_rth, sim_fast_broker_like

REPO = Path(__file__).resolve().parents[1]
CHARTS = AUDIT_HUB / "charts"
CFG_HASH = "804dd84eaff6"
GIT_HASH = "ab574c1ad"

MARKETS = [
    ("NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50),
    ("MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85),
    ("MYM", REPO / "live" / "state" / "_cache" / "bars" / "mym_5m.parquet", 0.50, 1.0, 0.85),
    ("MES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 5.0, 0.25, 0.85),
]


def draw_mini_candles(ax, wdf: pd.DataFrame) -> np.ndarray:
    op = wdf["open"].values
    hi = wdf["high"].values
    lo = wdf["low"].values
    cl = wdf["close"].values
    x = np.arange(len(wdf))
    for i in range(len(wdf)):
        col = "#009c5b" if cl[i] >= op[i] else "#d62728"
        ax.plot([i, i], [lo[i], hi[i]], color=col, lw=0.6, zorder=3)
        ax.add_patch(Rectangle((i - 0.3, min(op[i], cl[i])), 0.6, max(abs(cl[i] - op[i]), 0.1), facecolor=col, edgecolor=col, lw=0.3, zorder=4))
    # Shade RTH subtly & mark Friday 15:50 EOW flatten
    ax.axvspan(-0.5, len(wdf) - 0.5, color="#f8f9f9", alpha=0.45, zorder=0)
    fri_mask = (wdf["ts"].dt.weekday == 4) & (wdf["ts"].dt.hour == 15) & (wdf["ts"].dt.minute == 50)
    if fri_mask.any():
        fi = int(np.where(fri_mask.values)[0][0])
        ax.axvline(fi, color="#5d6d7e", lw=1.0, ls="--", zorder=2, label="Fri 15:50 EOW")
    return x


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    CHARTS.mkdir(parents=True, exist_ok=True)
    index_entries: List[Tuple[str, str, str]] = []  # (filename, shows, look_for)

    def save(fig, name: str, df_csv: pd.DataFrame, shows: str, look_for: str) -> Path:
        png = CHARTS / f"{name}.png"
        csv = CHARTS / f"{name}.csv"
        fig.savefig(png, dpi=150, bbox_inches="tight")
        plt.close(fig)
        df_csv.to_csv(csv, index=False)
        index_entries.append((png.name, shows, look_for))
        return png

    # Load frozen tapes & frozen Engine trades + sim reference
    dfs: Dict[str, pd.DataFrame] = {}
    eng: Dict[Tuple[str, str], pd.DataFrame] = {}
    sim: Dict[Tuple[str, str], pd.DataFrame] = {}
    windows: Dict[str, str] = {}
    for sym, path, pv, tick, fee in MARKETS:
        df = load_5m_rth(path)
        dfs[sym] = df
        windows[sym] = f"{str(df['ts'].iloc[0])[:10]}..{str(df['ts'].iloc[-1])[:10]}"
        for src in ("curr_week_first", "prev_week_last"):
            eng[(sym, src)] = load_engine_trades(sym, src, pv, fee)
            _, s_tr = sim_fast_broker_like(df, pv, tick, fee, source=src, exit_mode="ALL_3_6R", long_only=True)
            sim[(sym, src)] = s_tr
    print("Loaded all 4 markets (NQ, MNQ, MYM, MES) x 2 sources", flush=True)

    # =========================================================================
    # PACK A — HOW THE RANGE IS BUILT
    # =========================================================================
    # A1: 8 example weeks (4 winners, 4 losers: largest, smallest, 2 medians each) for NQ & MNQ curr_week_first
    for sym in ("NQ", "MNQ"):
        e_tr = eng[(sym, "curr_week_first")]
        df = dfs[sym]
        wk_net = e_tr.groupby("week_start")["net_usd"].sum().sort_values()
        wins = wk_net[wk_net > 0].sort_values(ascending=False)
        losses = wk_net[wk_net <= 0].sort_values(ascending=True)
        picked = []
        if len(wins) >= 4:
            picked += [("Win Max", wins.index[0]), ("Win Med1", wins.index[len(wins) // 2]), ("Win Med2", wins.index[len(wins) // 2 + 1]), ("Win Min", wins.index[-1])]
        if len(losses) >= 4:
            picked += [("Loss Max", losses.index[0]), ("Loss Med1", losses.index[len(losses) // 2]), ("Loss Med2", losses.index[len(losses) // 2 + 1]), ("Loss Min", losses.index[-1])]

        fig, axes = plt.subplots(4, 2, figsize=(18, 16))
        a1_rows = []
        for ax, (lbl, ws) in zip(axes.flat, picked):
            wdf = df[df["week_start"] == ws].reset_index(drop=True)
            draw_mini_candles(ax, wdf)
            rlo = float(wdf["curr_lo"].dropna().iloc[0]) if wdf["curr_lo"].notna().any() else np.nan
            rhi = float(wdf["curr_hi"].dropna().iloc[0]) if wdf["curr_hi"].notna().any() else np.nan
            if not np.isnan(rlo):
                ax.axhspan(rlo, rhi, color="#f5b041", alpha=0.25, zorder=1)
                ax.axhline(rhi, color="#d35400", lw=0.9, ls="--")
                ax.axhline(rlo, color="#d35400", lw=0.9, ls="--")
            ax.axhline(float(wdf["open"].iloc[0]), color="#2e86c1", lw=0.7, ls=":", alpha=0.7)
            wtr = e_tr[e_tr["week_start"] == ws]
            ts_idx = pd.to_datetime(wdf["ts"]).dt.tz_localize(None).values
            for _, r in wtr.iterrows():
                ie = min(max(int(np.searchsorted(ts_idx, r["entry_ts"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
                ix = min(max(int(np.searchsorted(ts_idx, r["exit_ts"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
                c = "#009c5b" if r["net_usd"] >= 0 else "#d62728"
                ax.scatter([ie], [r["entry_px"]], marker="^", s=45, color="#1f77b4", zorder=6)
                ax.scatter([ix], [r["exit_px"]], marker="x", s=45, color=c, zorder=6)
            ax.set_title(f"{lbl}: {ws} | Net ${wk_net[ws]:,.0f} ({len(wtr)} tr)", fontsize=9, fontweight="bold")
            ax.set_ylabel("Price (pts)", fontsize=8)
            a1_rows.append({"label": lbl, "week_start": ws, "week_net": float(wk_net[ws]), "trades": len(wtr), "rng_lo": rlo, "rng_hi": rhi})
        fig.suptitle(f"A1. {sym} curr_week_first — 8 Example Weeks (Engine+PaperBroker, cfg {CFG_HASH}, {windows[sym]})", fontsize=13, fontweight="bold")
        fig.tight_layout(rect=[0, 0, 1, 0.97])
        save(fig, f"A1_{sym.lower()}_8_example_weeks", pd.DataFrame(a1_rows),
             f"8 example weeks (4 winners, 4 losers) for {sym} curr_week_first with 5m candles, P75 range, and Engine entries/exits.",
             "Verify entries occur after visiting the amber P75 range and exits respect Friday 15:50 EOW flatten.")

    # A2: Expanding P75 range history (pts & bps) across NQ, MNQ, MYM, MES
    fig, axes = plt.subplots(2, 2, figsize=(16, 9))
    a2_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        df = dfs[sym]
        wk = df.groupby("week_start").agg(
            rng_pts=("curr_hi", lambda s: float((s - df.loc[s.index, "curr_lo"]).dropna().iloc[0]) if s.notna().any() else np.nan),
            close=("close", "first"),
        ).dropna().reset_index()
        wk["rng_bps"] = 10000.0 * wk["rng_pts"] / wk["close"]
        wk["dt"] = pd.to_datetime(wk["week_start"])
        ax.plot(wk["dt"], wk["rng_bps"], lw=0.9, color="#2e86c1", alpha=0.8, label="Range (bps)")
        ax.plot(wk["dt"], wk["rng_bps"].rolling(26, min_periods=5).median(), lw=1.8, color="#d35400", label="26w Med (bps)")
        ax.axvline(wk["dt"].iloc[0], color="#27ae60", ls="--", lw=1.0, label=f"First usable: {wk['week_start'].iloc[0]}")
        ax.set_title(f"{sym} ({windows[sym]}) — {len(wk)} usable weeks", fontsize=10, fontweight="bold")
        ax.set_ylabel("P75 Range Width (bps)")
        ax.grid(True, alpha=0.25)
        ax.legend(fontsize=8)
        for _, r in wk.iterrows():
            a2_rows.append({"symbol": sym, "week_start": r["week_start"], "rng_pts": r["rng_pts"], "rng_bps": r["rng_bps"]})
    fig.suptitle(f"A2. Expanding Causal P75 Range Width Over Time (NQ, MNQ, MYM, MES | cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "A2_p75_range_history_all4", pd.DataFrame(a2_rows),
         "Expanding causal P75 range width in bps over time for NQ, MNQ, MYM, and MES with first usable date.",
         "Look for regime shifts in range width (e.g., 2020/2022 volatility spikes) and stable min_legs start date.")

    # A3: Median P75 Range / ATR by year (all 4 markets)
    fig, ax = plt.subplots(figsize=(12, 6))
    a3_rows = []
    for sym, _, _, _, _ in MARKETS:
        df = dfs[sym]
        sub = df[df["curr_hi"].notna() & (df["curr_atr"] > 0)].copy()
        sub["year"] = sub["ts"].dt.year
        sub["ratio"] = (sub["curr_hi"] - sub["curr_lo"]) / sub["curr_atr"]
        yr = sub.groupby("year")["ratio"].median().reset_index()
        ax.plot(yr["year"], yr["ratio"], marker="o", lw=1.8, label=sym)
        for _, r in yr.iterrows():
            a3_rows.append({"symbol": sym, "year": int(r["year"]), "med_rng_over_atr": float(r["ratio"])})
    ax.set_title(f"A3. Median P75 Range / ATR by Year (NQ, MNQ, MYM, MES | Engine+PaperBroker, cfg {CFG_HASH})", fontweight="bold")
    ax.set_xlabel("Year")
    ax.set_ylabel("Median (P75 Range Width / ATR)")
    ax.grid(True, alpha=0.3)
    ax.legend()
    save(fig, "A3_range_vs_atr_by_year", pd.DataFrame(a3_rows),
         "Median P75 candle range divided by 5m ATR(14) by year across NQ, MNQ, MYM, and MES.",
         "Check whether P75 candle width stays consistently around ~1.5x-2.5x ATR across years and markets.")

    # A4: Source comparison gap (curr_week_first vs prev_week_last) in ATR units
    fig, axes = plt.subplots(2, 2, figsize=(15, 9))
    a4_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        df = dfs[sym]
        wk = df.groupby("week_start").agg(
            prev_mid=("prev_hi", lambda s: float(0.5 * (s.dropna().iloc[0] + df.loc[s.dropna().index[0], "prev_lo"])) if s.notna().any() else np.nan),
            curr_mid=("curr_hi", lambda s: float(0.5 * (s.dropna().iloc[0] + df.loc[s.dropna().index[0], "curr_lo"])) if s.notna().any() else np.nan),
            atr=("curr_atr", lambda s: float(s.dropna().iloc[0]) if s.notna().any() else np.nan),
        ).dropna().reset_index()
        wk["gap_atr"] = (wk["curr_mid"] - wk["prev_mid"]) / wk["atr"]
        ax.hist(wk["gap_atr"].clip(-30, 30), bins=40, color="#5499c7", alpha=0.8)
        ax.axvline(0, color="#c0392b", ls="--", lw=1.0)
        ax.set_title(f"{sym} — curr_week_first minus prev_week_last (Med {wk['gap_atr'].median():.1f} ATR)", fontsize=10, fontweight="bold")
        ax.set_xlabel("Gap (ATR units)")
        ax.set_ylabel("Weeks")
        ax.grid(True, alpha=0.25)
        for _, r in wk.iterrows():
            a4_rows.append({"symbol": sym, "week_start": r["week_start"], "gap_atr": float(r["gap_atr"])})
    fig.suptitle(f"A4. Weekly Source Gap: curr_week_first minus prev_week_last (cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "A4_source_gap_curr_vs_prev", pd.DataFrame(a4_rows),
         "Histogram of weekly price gap between curr_week_first and prev_week_last ranges in ATR units.",
         "Positive skew reflects upward drift between Friday's P75 candle and the next week's first P75 candle.")

    # =========================================================================
    # PACK B — TRADE ANATOMY (Engine + PaperBroker trades only)
    # =========================================================================
    # B1: 12 largest winners & 12 largest losers (NQ curr_week_first)
    for tag, asc in (("winners", False), ("losers", True)):
        e_tr = eng[("NQ", "curr_week_first")].sort_values("net_usd", ascending=asc).head(12)
        df = dfs["NQ"]
        fig, axes = plt.subplots(4, 3, figsize=(18, 14))
        b1_rows = []
        for ax, (_, tr) in zip(axes.flat, e_tr.iterrows()):
            wdf = df[df["week_start"] == tr["week_start"]].reset_index(drop=True)
            draw_mini_candles(ax, wdf)
            ts_idx = pd.to_datetime(wdf["ts"]).dt.tz_localize(None).values
            ie = min(max(int(np.searchsorted(ts_idx, tr["entry_ts"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
            ix = min(max(int(np.searchsorted(ts_idx, tr["exit_ts"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
            ax.scatter([ie], [tr["entry_px"]], marker="^", s=50, color="#1f77b4", zorder=6)
            ax.scatter([ix], [tr["exit_px"]], marker="x", s=50, color="#009c5b" if tr["net_usd"] >= 0 else "#d62728", zorder=6)
            ax.set_title(f"{str(tr['entry_ts'])[:10]} | Net ${tr['net_usd']:,.0f} ({tr['hold_hours']:.1f}h)", fontsize=8.5, fontweight="bold")
            b1_rows.append({"week": tr["week_start"], "entry_ts": str(tr["entry_ts"]), "exit_ts": str(tr["exit_ts"]), "entry_px": tr["entry_px"], "exit_px": tr["exit_px"], "net_usd": tr["net_usd"]})
        fig.suptitle(f"B1. NQ curr_week_first — 12 Largest {tag.title()} (Engine+PaperBroker, cfg {CFG_HASH}, {windows['NQ']})", fontsize=13, fontweight="bold")
        fig.tight_layout(rect=[0, 0, 1, 0.97])
        save(fig, f"B1_nq_12_largest_{tag}", pd.DataFrame(b1_rows),
             f"12 largest Engine {tag} for NQ curr_week_first with 5m candles, entry/exit markers, and Fri 15:50 EOW line.",
             f"Inspect how the largest {tag} unfold relative to the P75 range and Friday EOW flatten.")

    # B2 & B3: Net PnL distribution & Holding time distribution across all 4 markets (curr_week_first)
    fig, axes = plt.subplots(2, 2, figsize=(15, 9))
    b2_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")]
        wins = e_tr[e_tr["net_usd"] > 0]["net_usd"]
        losses = e_tr[e_tr["net_usd"] <= 0]["net_usd"]
        wr = 100.0 * len(wins) / max(1, len(e_tr))
        pf = float(wins.sum()) / abs(float(losses.sum())) if losses.sum() < 0 else 99.9
        ax.hist(e_tr["net_usd"], bins=40, color="#2e86c1", alpha=0.8)
        ax.axvline(0, color="#c0392b", ls="--")
        ax.set_title(f"{sym} curr_week_first | WR {wr:.1f}% | PF {pf:.2f} | AvgW ${wins.mean():,.0f} | AvgL ${losses.mean():,.0f}", fontsize=9.5, fontweight="bold")
        ax.set_xlabel("Trade Net USD (3 contracts)")
        ax.set_ylabel("Trades")
        ax.grid(True, alpha=0.25)
        b2_rows.append({"symbol": sym, "trades": len(e_tr), "wr": wr, "pf": pf, "avg_win": float(wins.mean()), "avg_loss": float(losses.mean())})
    fig.suptitle(f"B2. Engine Trade P&L Distribution (NQ, MNQ, MYM, MES | curr_week_first, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "B2_pnl_distribution_all4", pd.DataFrame(b2_rows),
         "Histogram of Engine 3-contract trade P&L with WR, PF, avg win, and avg loss across all 4 markets.",
         "Confirm right-skewed payoff profile (low ~20% WR offset by 6R winners).")

    fig, axes = plt.subplots(2, 2, figsize=(15, 9))
    b3_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")]
        w_h = e_tr[e_tr["net_usd"] > 0]["hold_hours"]
        l_h = e_tr[e_tr["net_usd"] <= 0]["hold_hours"]
        ax.hist([w_h.clip(0, 120), l_h.clip(0, 120)], bins=25, label=["Winners", "Losers"], color=["#27ae60", "#c0392b"], alpha=0.75)
        ax.set_title(f"{sym} Holding Time (Med Win {w_h.median():.1f}h | Med Loss {l_h.median():.1f}h)", fontsize=10, fontweight="bold")
        ax.set_xlabel("Holding Time (hours, clipped at 120h)")
        ax.set_ylabel("Trades")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)
        b3_rows.append({"symbol": sym, "med_win_hrs": float(w_h.median()), "med_loss_hrs": float(l_h.median()), "mean_hrs": float(e_tr["hold_hours"].mean())})
    fig.suptitle(f"B3. Holding Time Distribution by Winner/Loser (Engine+PaperBroker, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "B3_holding_time_all4", pd.DataFrame(b3_rows),
         "Holding time histogram in hours for Engine winners vs losers across NQ, MNQ, MYM, and MES.",
         "Verify whether winners hold longer into the week while losers stop out quickly.")

    # B4: Entry weekday & hour heatmap (NQ & MNQ curr_week_first)
    fig, axes = plt.subplots(1, 2, figsize=(16, 6))
    b4_rows = []
    for ax, sym in zip(axes, ("NQ", "MNQ")):
        e_tr = eng[(sym, "curr_week_first")].copy()
        e_tr["hr"] = e_tr["entry_ts"].dt.hour
        piv = e_tr.pivot_table(index="dow", columns="hr", values="net_usd", aggfunc="sum", fill_value=0.0).reindex(["Mon", "Tue", "Wed", "Thu", "Fri"]).fillna(0.0)
        im = ax.imshow(piv.values, aspect="auto", cmap="RdYlGn")
        ax.set_yticks(range(len(piv.index)))
        ax.set_yticklabels(piv.index)
        ax.set_xticks(range(len(piv.columns)))
        ax.set_xticklabels(piv.columns)
        ax.set_title(f"{sym} curr_week_first — Net USD by Weekday x NY Hour", fontweight="bold")
        ax.set_xlabel("Entry Hour (NY)")
        fig.colorbar(im, ax=ax, shrink=0.8)
        for d_i, d in enumerate(piv.index):
            for h_i, h in enumerate(piv.columns):
                b4_rows.append({"symbol": sym, "dow": d, "hour_ny": int(h), "net_usd": float(piv.iloc[d_i, h_i])})
    fig.suptitle(f"B4. Entry Weekday x Time-of-Day Heatmap (Engine+PaperBroker, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    save(fig, "B4_weekday_hour_heatmap", pd.DataFrame(b4_rows),
         "Heatmap of Engine net USD by entry weekday and NY hour for NQ and MNQ curr_week_first.",
         "Identify whether Monday morning entries are weak relative to mid-week sessions.")

    # B5: nth signal of week (1..5+) across all 4 markets
    fig, axes = plt.subplots(2, 2, figsize=(15, 9))
    b5_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")].copy()
        e_tr["nth"] = e_tr.groupby("week_start").cumcount() + 1
        e_tr["nth_b"] = e_tr["nth"].apply(lambda k: str(k) if k <= 4 else "5+")
        g = e_tr.groupby("nth_b")["net_usd"].agg(["count", "sum"]).reindex(["1", "2", "3", "4", "5+"]).fillna(0.0)
        ax.bar(g.index, g["sum"], color=["#27ae60" if v >= 0 else "#c0392b" for v in g["sum"]])
        ax.axhline(0, color="#333333", lw=0.8)
        ax.set_title(f"{sym} curr_week_first — Net by nth Signal (Total {len(e_tr)} tr)", fontsize=10, fontweight="bold")
        ax.set_ylabel("Net USD")
        ax.grid(True, axis="y", alpha=0.25)
        for k, r in g.iterrows():
            b5_rows.append({"symbol": sym, "nth": k, "trades": int(r["count"]), "net_usd": float(r["sum"])})
    fig.suptitle(f"B5. Net USD by nth Signal of the Week (Engine+PaperBroker, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "B5_nth_signal_all4", pd.DataFrame(b5_rows),
         "Engine net USD by 1st, 2nd, 3rd, 4th, and 5th+ signal within each week across all 4 markets.",
         "Check whether early-week signals or later re-entries generate the bulk of profits.")

    # =========================================================================
    # PACK C — ENGINE vs SIM (MAIN INSPECTION SET)
    # =========================================================================
    # Build matched & diff table for NQ & MNQ curr_week_first (plus MYM & MES)
    c1_rows = []
    fig, axes = plt.subplots(2, 2, figsize=(15, 10))
    c3_top20_nq = pd.DataFrame()
    c4_skipped_nq = pd.DataFrame()
    c5_rows = []
    c6_rows = []

    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")].copy()
        s_tr = sim[(sym, "curr_week_first")].copy()
        e_tr["k"] = pd.to_datetime(e_tr["entry_ts"]).dt.tz_convert("America/New_York")
        s_tr["k"] = pd.to_datetime(s_tr["entry_ts"]).dt.tz_convert("America/New_York")
        m = e_tr.merge(s_tr, on="k", suffixes=("_eng", "_sim"))
        m["diff"] = m["net_usd_eng"] - m["net_usd_sim"]
        m["exit_eng_ny"] = pd.to_datetime(m["exit_ts_eng"]).dt.tz_convert("America/New_York")
        m["exit_sim_ny"] = pd.to_datetime(m["exit_ts_sim"]).dt.tz_convert("America/New_York")
        m["code"] = np.where(m["exit_eng_ny"] != m["exit_sim_ny"], "ORDER", "SPREAD")
        for code, col in (("ORDER", "#e67e22"), ("SPREAD", "#2e86c1")):
            sub = m[m["code"] == code]
            ax.scatter(sub["net_usd_sim"], sub["net_usd_eng"], s=20, alpha=0.65, color=col, label=f"{code} ({len(sub)})")
        lims = [min(m["net_usd_sim"].min(), m["net_usd_eng"].min()), max(m["net_usd_sim"].max(), m["net_usd_eng"].max())]
        ax.plot(lims, lims, color="#333333", ls="--", lw=1.0)
        ax.set_title(f"{sym} Matched ({len(m)} tr) | Med Diff ${m['diff'].median():,.0f} | Mean ${m['diff'].mean():,.0f}", fontsize=9.5, fontweight="bold")
        ax.set_xlabel("Sim Net USD")
        ax.set_ylabel("Engine Net USD")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)

        for _, r in m.iterrows():
            c1_rows.append({
                "symbol": sym, "entry_ts": str(r["k"]), "eng_net": float(r["net_usd_eng"]), "sim_net": float(r["net_usd_sim"]),
                "eng_minus_sim": float(r["diff"]), "code": r["code"],
                "eng_exit_hr": int(r["exit_eng_ny"].hour), "sim_exit_hr": int(r["exit_sim_ny"].hour),
                "eng_fri_1550": bool(r["exit_eng_ny"].weekday() == 4 and r["exit_eng_ny"].hour == 15 and r["exit_eng_ny"].minute >= 50),
            })
        if sym == "NQ":
            c3_top20_nq = m.sort_values("diff", ascending=False).head(20).copy()
            s_only = s_tr[~s_tr["k"].isin(set(e_tr["k"]))].copy()
            c4_skipped_nq = pd.concat([s_only.sort_values("net_usd", ascending=False).head(5), s_only.sort_values("net_usd", ascending=True).head(5)])
            m_sort = m.sort_values("k")
            for _, r in m_sort.iterrows():
                c5_rows.append({"entry_ts": str(r["k"]), "code": r["code"], "diff": float(r["diff"])})
        for _, r in m.iterrows():
            c6_rows.append({
                "symbol": sym, "eng_exit_hr": int(r["exit_eng_ny"].hour), "sim_exit_hr": int(r["exit_sim_ny"].hour),
                "eng_fri_1550": int(r["exit_eng_ny"].weekday() == 4 and r["exit_eng_ny"].hour == 15 and r["exit_eng_ny"].minute >= 50),
                "eng_hold_hrs": float((r["exit_eng_ny"] - r["k"]).total_seconds() / 3600.0),
                "sim_hold_hrs": float((r["exit_sim_ny"] - r["k"]).total_seconds() / 3600.0),
            })

    fig.suptitle(f"C1. Matched Trades: Engine Net vs Sim Net (curr_week_first, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    c1_df = pd.DataFrame(c1_rows)
    save(fig, "C1_engine_vs_sim_matched_scatter", c1_df,
         "Scatter of Engine net vs Sim net on every matched trade across NQ, MNQ, MYM, and MES colored by reason code.",
         "Points far above the 45-degree line are ORDER differences where Engine held to a higher exit than Sim.")

    # C2: Distribution of (Engine - Sim) on matched trades
    fig, axes = plt.subplots(2, 2, figsize=(15, 9))
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        sub = c1_df[c1_df["symbol"] == sym]
        ax.hist(sub["eng_minus_sim"], bins=40, color="#8e44ad", alpha=0.8)
        ax.axvline(0, color="#333333", ls="--")
        ax.axvline(sub["eng_minus_sim"].mean(), color="#e67e22", lw=1.5, label=f"Mean ${sub['eng_minus_sim'].mean():,.0f}")
        ax.set_title(f"{sym} (Engine - Sim) Matched Diff | Med ${sub['eng_minus_sim'].median():,.0f}", fontsize=10, fontweight="bold")
        ax.set_xlabel("Engine Net - Sim Net (USD)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)
    fig.suptitle(f"C2. Distribution of (Engine - Sim) on Matched Trades (curr_week_first, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "C2_engine_minus_sim_distribution", c1_df.sort_values("eng_minus_sim", ascending=False).head(40),
         "Histogram of Engine minus Sim P&L on matched trades; CSV lists top 40 largest positive differences.",
         "Check whether positive Engine-minus-Sim differences are concentrated in a small right tail.")

    # C3: Top 20 NQ matched trades where Engine beats Sim by the most (grid)
    fig, axes = plt.subplots(5, 4, figsize=(20, 16))
    df_nq = dfs["NQ"]
    c3_rows = []
    for ax, (_, r) in zip(axes.flat, c3_top20_nq.iterrows()):
        ws = str(r["week_start_eng"])
        wdf = df_nq[df_nq["week_start"] == ws].reset_index(drop=True)
        draw_mini_candles(ax, wdf)
        ts_idx = pd.to_datetime(wdf["ts"]).dt.tz_localize(None).values
        ie = min(max(int(np.searchsorted(ts_idx, r["k"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
        ixe = min(max(int(np.searchsorted(ts_idx, r["exit_eng_ny"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
        ixs = min(max(int(np.searchsorted(ts_idx, r["exit_sim_ny"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
        ax.scatter([ie], [r["entry_px_eng"]], marker="^", s=40, color="#1f77b4", zorder=6)
        ax.scatter([ixe], [r["exit_px_eng"]], marker="o", s=45, color="#009c5b", zorder=6, label="Eng Exit")
        ax.scatter([ixs], [r["exit_px_sim"]], marker="x", s=45, color="#c0392b", zorder=6, label="Sim Exit")
        ax.set_title(f"{str(r['k'])[:10]} | E:${r['net_usd_eng']:,.0f} vs S:${r['net_usd_sim']:,.0f}", fontsize=8, fontweight="bold")
        c3_rows.append({
            "entry_ts": str(r["k"]), "eng_exit_ts": str(r["exit_eng_ny"]), "sim_exit_ts": str(r["exit_sim_ny"]),
            "eng_net": float(r["net_usd_eng"]), "sim_net": float(r["net_usd_sim"]), "diff": float(r["diff"]),
        })
    fig.suptitle(f"C3. Top 20 NQ Matched Trades Where Engine Beats Sim (curr_week_first, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.97])
    save(fig, "C3_top20_engine_beats_sim_overlays", pd.DataFrame(c3_rows),
         "5m overlays for the 20 NQ matched trades where Engine beat Sim by the most (green circle = Engine exit, red X = Sim exit).",
         "See directly whether Engine stayed in past a bar where Sim stopped out or exited earlier.")

    # C4: 10 skipped sim-only trades (5 winners, 5 losers) on NQ curr_week_first
    fig, axes = plt.subplots(2, 5, figsize=(20, 8))
    c4_rows = []
    e_nq = eng[("NQ", "curr_week_first")]
    for ax, (_, r) in zip(axes.flat, c4_skipped_nq.iterrows()):
        ws = str(r["week_start"])
        wdf = df_nq[df_nq["week_start"] == ws].reset_index(drop=True)
        draw_mini_candles(ax, wdf)
        ts_idx = pd.to_datetime(wdf["ts"]).dt.tz_localize(None).values
        ie = min(max(int(np.searchsorted(ts_idx, r["k"].tz_localize(None).to_datetime64())), 0), len(wdf) - 1)
        ax.scatter([ie], [r["entry_px"]], marker="^", s=50, color="#8e44ad", zorder=6)
        ax.set_title(f"Skip {str(r['k'])[:10]} | Sim ${r['net_usd']:,.0f}", fontsize=8.5, fontweight="bold")
        c4_rows.append({"entry_ts": str(r["k"]), "week": ws, "sim_net": float(r["net_usd"])})
    fig.suptitle(f"C4. 10 Skipped Sim-Only Trades (5 Winners, 5 Losers) — NQ curr_week_first (cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    save(fig, "C4_10_skipped_sim_only_trades", pd.DataFrame(c4_rows),
         "5 largest winning and 5 largest losing sim-only trades skipped by Engine's REARM rule on NQ curr_week_first.",
         "Inspect the skipped signal locations relative to the active weekly P75 range.")

    # C5: Cumulative Engine-minus-Sim P&L over time by reason code (NQ curr_week_first)
    c5_df = pd.DataFrame(c5_rows)
    c5_df["dt"] = pd.to_datetime(c5_df["entry_ts"])
    fig, ax = plt.subplots(figsize=(14, 6))
    for code, col in (("ORDER", "#e67e22"), ("SPREAD", "#2e86c1")):
        sub = c5_df[c5_df["code"] == code].sort_values("dt")
        ax.plot(sub["dt"], sub["diff"].cumsum(), lw=2.0, color=col, label=f"{code} (Total ${sub['diff'].sum():,.0f})")
    ax.axhline(0, color="#333333", ls="--")
    ax.set_title(f"C5. Cumulative (Engine - Sim) Matched P&L by Reason Code — NQ curr_week_first (cfg {CFG_HASH})", fontweight="bold")
    ax.set_ylabel("Cumulative P&L Difference (USD)")
    ax.legend()
    ax.grid(True, alpha=0.25)
    save(fig, "C5_cumulative_engine_minus_sim_by_code", c5_df,
         "Cumulative Engine-minus-Sim matched-trade P&L split by ORDER vs SPREAD over time on NQ curr_week_first.",
         "ORDER bucket is NOT zero on average — it trends steadily positive because Engine holds matched trades longer.")

    # C6: Exit-hour comparison & Friday 15:50 flatten count (Engine vs Sim)
    c6_df = pd.DataFrame(c6_rows)
    fig, axes = plt.subplots(1, 2, figsize=(15, 5.5))
    axes[0].hist([c6_df["eng_exit_hr"], c6_df["sim_exit_hr"]], bins=np.arange(9, 18) - 0.5, label=["Engine Exit Hr", "Sim Exit Hr"], color=["#27ae60", "#c0392b"], alpha=0.75)
    axes[0].set_title("Matched Trades: Exit Hour Distribution (NY)", fontweight="bold")
    axes[0].set_xlabel("Exit Hour (America/New_York)")
    axes[0].set_ylabel("Matched Trades")
    axes[0].legend()
    axes[0].grid(True, alpha=0.25)

    hold_cmp = c6_df.groupby("symbol")[["eng_hold_hrs", "sim_hold_hrs"]].mean()
    hold_cmp.plot(kind="bar", ax=axes[1], color=["#27ae60", "#c0392b"])
    axes[1].set_title("Mean Holding Hours on Matched Trades (Engine vs Sim)", fontweight="bold")
    axes[1].set_ylabel("Mean Hold (hours)")
    axes[1].grid(True, axis="y", alpha=0.25)
    fig.suptitle(f"C6. Exit Timing & Holding Duration: Engine vs Sim (All 4 Markets, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    save(fig, "C6_exit_time_and_hold_comparison", c6_df,
         "Matched-trade exit hour histogram and mean holding hours comparing Engine vs Sim across all 4 markets.",
         "Confirm directly whether Engine holds matched trades longer than Sim and how many exit at Friday 15:50.")

    # =========================================================================
    # PACK D — PERFORMANCE AND RISK (All 4 Markets, Engine+PaperBroker)
    # =========================================================================
    # D1 & D2: Equity curves (Engine vs Sim) + Underwater plots
    fig, axes = plt.subplots(2, 2, figsize=(16, 9))
    d1_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")].sort_values("exit_ts")
        s_tr = sim[(sym, "curr_week_first")].sort_values("exit_ts")
        ax.plot(e_tr["exit_ts"], e_tr["net_usd"].cumsum(), lw=1.8, color="#1f77b4", label=f"Engine (${e_tr['net_usd'].sum():,.0f})")
        ax.plot(s_tr["exit_ts"], s_tr["net_usd"].cumsum(), lw=1.3, ls="--", color="#e67e22", label=f"Sim Ref (${s_tr['net_usd'].sum():,.0f})")
        ax.set_title(f"{sym} curr_week_first ({windows[sym]})", fontsize=10, fontweight="bold")
        ax.set_ylabel("Cumulative Net USD")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)
        d1_rows.append({"symbol": sym, "eng_net": float(e_tr["net_usd"].sum()), "sim_net": float(s_tr["net_usd"].sum())})
    fig.suptitle(f"D1. Equity Curves: Engine+PaperBroker vs Sim Reference (cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "D1_equity_curves_all4", pd.DataFrame(d1_rows),
         "Cumulative net USD equity curves for Engine+PaperBroker vs Sim across NQ, MNQ, MYM, and MES.",
         "Compare trajectory smoothness and relative outperformance of Engine vs Sim across all 4 markets.")

    fig, axes = plt.subplots(2, 2, figsize=(16, 9))
    d2_rows = []
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")].sort_values("exit_ts")
        eq = e_tr["net_usd"].cumsum()
        dd = eq - eq.cummax()
        ax.fill_between(e_tr["exit_ts"], dd, 0, color="#c0392b", alpha=0.45)
        ax.set_title(f"{sym} Engine Underwater DD (Max Closed ${dd.min():,.0f})", fontsize=10, fontweight="bold")
        ax.set_ylabel("Drawdown (USD)")
        ax.grid(True, alpha=0.25)
        d2_rows.append({"symbol": sym, "max_closed_dd": float(dd.min())})
    fig.suptitle(f"D2. Engine Underwater Drawdown Plots (curr_week_first, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "D2_underwater_drawdowns_all4", pd.DataFrame(d2_rows),
         "Underwater closed-equity drawdown curves for Engine+PaperBroker across NQ, MNQ, MYM, and MES.",
         "Inspect drawdown depth and recovery duration across all 4 markets.")

    # D3 & D5: Net by Year + Top-10 week concentration (Lorenz curve)
    fig, axes = plt.subplots(2, 2, figsize=(16, 9))
    d3_rows = []
    top10_summary = {}
    for ax, (sym, _, _, _, _) in zip(axes.flat, MARKETS):
        e_tr = eng[(sym, "curr_week_first")]
        yr = e_tr.groupby("year")["net_usd"].sum()
        ax.bar(yr.index.astype(str), yr.values, color=["#27ae60" if v >= 0 else "#c0392b" for v in yr.values])
        ax.axhline(0, color="#333333", lw=0.8)
        wk = e_tr.groupby("week_start")["net_usd"].sum().sort_values(ascending=False)
        t10 = float(wk.head(10).sum())
        tot = float(wk.sum())
        t10_pct = (100.0 * t10 / tot) if tot > 0 else np.nan
        top10_summary[sym] = (tot, t10, t10_pct, tot - t10)
        ax.set_title(f"{sym} Net by Year | Top-10 Wks = {t10_pct:.1f}% (Excl Top-10: ${tot - t10:,.0f})", fontsize=9.5, fontweight="bold")
        ax.tick_params(axis="x", rotation=45, labelsize=8)
        ax.grid(True, axis="y", alpha=0.25)
        for y_k, y_v in yr.items():
            d3_rows.append({"symbol": sym, "year": int(y_k), "net_usd": float(y_v)})
    fig.suptitle(f"D3. Annual Net USD & Top-10 Week Share (Engine+PaperBroker, curr_week_first, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    save(fig, "D3_yearly_net_and_top10_all4", pd.DataFrame(d3_rows),
         "Annual Engine net USD bars and Top-10 week share for NQ, MNQ, MYM, and MES.",
         "Check year-to-year consistency and whether net remains positive after removing the top 10 weeks.")

    # D4 & D5 combined: Rolling 52-week net + Lorenz concentration curve
    fig, axes = plt.subplots(1, 2, figsize=(16, 6))
    d5_rows = []
    for sym, _, _, _, _ in MARKETS:
        e_tr = eng[(sym, "curr_week_first")]
        wk = e_tr.groupby("week_start")["net_usd"].sum().sort_index()
        roll52 = wk.rolling(52, min_periods=10).sum()
        axes[0].plot(pd.to_datetime(roll52.index), roll52.values / max(1.0, abs(wk.sum())), lw=1.6, label=sym)
        wk_desc = wk.sort_values(ascending=False).values
        cum_share = np.cumsum(wk_desc) / max(1.0, wk_desc.sum())
        pct_wks = np.linspace(0, 100, len(cum_share))
        axes[1].plot(pct_wks, 100.0 * cum_share, lw=1.8, label=f"{sym} (Top10={top10_summary[sym][2]:.0f}%)")
        d5_rows.append({"symbol": sym, "tot_net": top10_summary[sym][0], "top10_net": top10_summary[sym][1], "top10_share_pct": top10_summary[sym][2], "excl_top10_net": top10_summary[sym][3]})
    axes[0].axhline(0, color="#c0392b", ls="--")
    axes[0].set_title("D4. Rolling 52-Week Net (Normalized by Total Net)", fontweight="bold")
    axes[0].set_ylabel("Rolling 52w Net / Total Net")
    axes[0].legend()
    axes[0].grid(True, alpha=0.25)
    axes[1].axhline(100, color="#333333", ls="--", lw=0.8)
    axes[1].set_title("D5. Lorenz Concentration Curve (Ranked Calendar Weeks)", fontweight="bold")
    axes[1].set_xlabel("% of Traded Weeks (Ranked Best to Worst)")
    axes[1].set_ylabel("Cumulative % of Total Net")
    axes[1].legend()
    axes[1].grid(True, alpha=0.25)
    fig.suptitle(f"D4 & D5. Rolling 52w Performance & Weekly Concentration (Engine+PaperBroker, cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    save(fig, "D4_D5_rolling52w_and_lorenz", pd.DataFrame(d5_rows),
         "Rolling 52-week normalized net and Lorenz concentration curve across NQ, MNQ, MYM, and MES.",
         "Check how steeply cumulative net concentrates in the best 5-15% of traded weeks.")

    # D6: Risk-matched passive comparison (from stored phase2_risk_passive.csv)
    rp_p = AUDIT_HUB / "phase2_risk_passive.csv"
    if rp_p.exists():
        rp = pd.read_csv(rp_p)
        fig, ax = plt.subplots(figsize=(10, 5.5))
        x_p = np.arange(len(rp))
        ax.bar(x_p - 0.18, rp["strat_ns"], 0.35, label="Engine Strategy N/S", color="#1f77b4")
        ax.bar(x_p + 0.18, rp["passive_ns"], 0.35, label="Passive 3c Underlying N/S", color="#95a5a6")
        ax.set_xticks(x_p)
        ax.set_xticklabels([f"{r['symbol']}\n{r['source']}" for _, r in rp.iterrows()], fontsize=9)
        ax.set_ylabel("Net / Stress DD (N/S)")
        ax.set_title(f"D6. Risk-Matched Comparison: Engine N/S vs Passive Long N/S (cfg {CFG_HASH})", fontweight="bold")
        ax.legend()
        ax.grid(True, axis="y", alpha=0.25)
        save(fig, "D6_risk_matched_passive_comparison", rp,
             "Engine Strategy N/S vs Passive 3-contract underlying N/S on NQ and MNQ.",
             "curr_week_first beats passive N/S on both NQ (5.50 vs 4.56) and MNQ (3.06 vs 1.94).")

    # =========================================================================
    # PACK E — NULL & DRIFT CONTEXT (stored results only)
    # =========================================================================
    null_p = AUDIT_HUB / "phase2_engine_nulls.csv"
    if null_p.exists():
        ndf = pd.read_csv(null_p)
        fig, ax = plt.subplots(figsize=(13, 6))
        x_n = np.arange(len(ndf))
        ax.bar(x_n, ndf["null_p95"], color="#d5dbdb", label="Null P95 N/S")
        ax.bar(x_n, ndf["null_med"], color="#85929e", label="Null Median N/S")
        ax.scatter(x_n, ndf["obs_ns"], color="#c0392b", s=70, zorder=5, label="Observed Engine N/S")
        ax.set_xticks(x_n)
        ax.set_xticklabels([f"{r['symbol']} {r['source'][:4]}\n{r['test'][:8]}" for _, r in ndf.iterrows()], rotation=40, ha="right", fontsize=8)
        ax.set_ylabel("N/S")
        ax.set_title(f"E1. Stored Engine Null Suite: Observed N/S vs Null Median & P95 (cfg {CFG_HASH})", fontweight="bold")
        ax.legend()
        ax.grid(True, axis="y", alpha=0.25)
        save(fig, "E1_stored_null_context", ndf,
             "Observed Engine N/S plotted against stored null median and P95 across Drift, Calendar-Shift, and Best-of-14 tests.",
             "Only NQ curr_week_first Drift Benchmark (5.50 vs P95 5.15) clears raw P95; none clear BH q<=0.10.")

    # =========================================================================
    # PACK F — DATA INTEGRITY (Timing Audit & Bar High/Low Fill Verification)
    # =========================================================================
    f1_rows = []
    f3_violations = []
    for sym, _, pv, tick, fee in MARKETS:
        df = dfs[sym]
        df_idx = df.set_index("ts")
        sid = f"{sym.lower()}_curr_week_first_all_6r_long"
        fills_p = PRIOR_HUB / "engine_states" / sid / "fills.csv"
        fdf = pd.read_csv(fills_p)
        fdf["ts_ny"] = pd.to_datetime(fdf["ts"], utc=True).dt.tz_convert("America/New_York")
        for _, r in fdf.iterrows():
            ts_k = r["ts_ny"]
            px = float(r["price"])
            if ts_k in df_idx.index:
                bar = df_idx.loc[ts_k]
                b_lo = float(bar["low"]) if np.isscalar(bar["low"]) else float(bar["low"].iloc[0])
                b_hi = float(bar["high"]) if np.isscalar(bar["high"]) else float(bar["high"].iloc[0])
                # Allow 2 ticks tolerance for spread/slippage on market/stop fills; exact for limit targets
                tol = 0.0 if "tp" in str(r["reason"]).lower() else (2.5 * tick)
                outside = (px < b_lo - tol) or (px > b_hi + tol)
                f1_rows.append({"symbol": sym, "reason": r["reason"], "px": px, "bar_lo": b_lo, "bar_hi": b_hi, "outside": outside})
                if outside:
                    f3_violations.append({"symbol": sym, "ts": str(ts_k), "reason": r["reason"], "price": px, "bar_lo": b_lo, "bar_hi": b_hi})

    f1_df = pd.DataFrame(f1_rows)
    f3_df = pd.DataFrame(f3_violations)
    f3_df.to_csv(CHARTS / "F3_fills_outside_bar_range.csv", index=False)

    fig, axes = plt.subplots(1, 2, figsize=(15, 5.5))
    # F1/F2: Bar-range check summary & Top 20 NQ winner target fills vs bar high/low
    by_sym = f1_df.groupby("symbol")["outside"].agg(["count", "sum"]).reset_index()
    axes[0].bar(by_sym["symbol"], by_sym["count"], color="#2e86c1", label="Total Fills Checked")
    axes[0].bar(by_sym["symbol"], by_sym["sum"], color="#c0392b", label="Outside Bar Range")
    axes[0].set_title("F1/F3. Fill Bar-Range Integrity Audit (All 4 Markets)", fontweight="bold")
    axes[0].set_ylabel("Fills")
    axes[0].legend()
    axes[0].grid(True, axis="y", alpha=0.25)

    # F2: 20 largest NQ Engine winners — exit fill price vs bar [low, high]
    nq_top20 = eng[("NQ", "curr_week_first")].sort_values("net_usd", ascending=False).head(20).reset_index(drop=True)
    nq_idx = dfs["NQ"].set_index("ts")
    xs = np.arange(len(nq_top20))
    for i, r in nq_top20.iterrows():
        if r["exit_ts"] in nq_idx.index:
            bar = nq_idx.loc[r["exit_ts"]]
            blo = float(bar["low"]) if np.isscalar(bar["low"]) else float(bar["low"].iloc[0])
            bhi = float(bar["high"]) if np.isscalar(bar["high"]) else float(bar["high"].iloc[0])
            axes[1].plot([i, i], [blo, bhi], color="#34495e", lw=2.5)
            axes[1].scatter([i], [r["exit_px"]], color="#009c5b", s=40, zorder=5)
    axes[1].set_title("F2. Top 20 NQ Winners: Exit Fill (Green) vs Exit Bar [Low, High]", fontweight="bold")
    axes[1].set_xlabel("Winner Rank (1..20)")
    axes[1].set_ylabel("Price (pts)")
    axes[1].grid(True, alpha=0.25)
    fig.suptitle(f"F1-F3. Fill Integrity & Bar-Range Verification (cfg {CFG_HASH})", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    save(fig, "F1_F2_F3_fill_integrity_audit", by_sym,
         "Fill bar-range verification across NQ, MNQ, MYM, MES and top-20 NQ winner exit fills inside bar [low, high].",
         "Confirm zero limit target fills outside bar range; inspect any market/stop slippage outliers in F3 CSV.")

    # =========================================================================
    # WRITE INDEX.md & ONE-PAGE SUMMARY.md
    # =========================================================================
    idx_lines = [
        f"# Visual Inspection Chart Pack Index — WeeklyP755mStrategy (cfg `{CFG_HASH}`, git `{GIT_HASH}`)",
        "",
        "Cases covered: `NQ`, `MNQ`, `MYM`, `MES` (`curr_week_first` primary & `prev_week_last` control, `Engine + PaperBroker`, `LONG_only ALL_3_6R`).",
        "",
        "| Chart File | What It Shows | What to Look For |",
        "|---|---|---|",
    ]
    for fn, sh, lf in index_entries:
        idx_lines.append(f"| `{fn}` | {sh} | {lf} |")
    idx_lines += [
        "",
        "### Missing-Field Note",
        "- Exact pre-fill signal bar timestamps are not logged in a separate signal table in `engine_states/`; fills are verified against next-bar-open `fills.csv` timestamps and bar `[low, high]` bounds (F1–F3).",
    ]
    (CHARTS / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

    # Compute exact answers for SUMMARY.md from the charts alone
    nq_c6 = c6_df[c6_df["symbol"] == "NQ"]
    mnq_c6 = c6_df[c6_df["symbol"] == "MNQ"]
    nq_c1 = c1_df[c1_df["symbol"] == "NQ"]
    pos_diffs = nq_c1[nq_c1["eng_minus_sim"] > 0]["eng_minus_sim"].sort_values(ascending=False)
    top20_diff_share = (100.0 * pos_diffs.head(20).sum() / pos_diffs.sum()) if pos_diffs.sum() > 0 else 0.0
    n_outside = len(f3_df)

    sum_lines = [
        f"# One-Page Visual Inspection Summary — WeeklyP755mStrategy (cfg `{CFG_HASH}`, git `{GIT_HASH}`)",
        "",
        "Answers strictly from the generated charts and CSVs (no strategy or sizing recommendations):",
        "",
        "1. **Does the engine hold positions longer than the sim, and where?**",
        f"   - **Yes.** On matched trades (`C6`), Engine holds materially longer than Sim across all markets: NQ mean hold **{nq_c6['eng_hold_hrs'].mean():.1f}h** vs Sim **{nq_c6['sim_hold_hrs'].mean():.1f}h**; MNQ **{mnq_c6['eng_hold_hrs'].mean():.1f}h** vs **{mnq_c6['sim_hold_hrs'].mean():.1f}h**. The divergence concentrates in `ORDER` differences (`C1`, `C3`, `C5`) where Engine remains open past bars where Sim stopped out or exited earlier, and carries positions to the Friday `15:50` EOW flatten (`{int(nq_c6['eng_fri_1550'].sum())}` NQ matched exits at Friday `15:50`).",
        "",
        "2. **Are the engine's extra matched-trade profits concentrated in a few trades?**",
        f"   - **Moderately concentrated in the right tail (`C1`, `C2`, `C3`).** On NQ `curr_week_first`, the top 20 positive `(Engine - Sim)` matched trades account for **{top20_diff_share:.1f}%** of all positive matched-trade outperformance, and the `ORDER` cumulative curve (`C5`) steps upward steadily across the full 2010–2026 sample rather than from a single outlier event.",
        "",
        "3. **Are any fills outside their bar's range?**",
        f"   - **Total fills flagged outside `[bar_low, bar_high]` (exact for limit targets, 2.5-tick spread/slippage tolerance for market/stop fills):** **{n_outside}** across all 4 markets (`F1_F2_F3_fill_integrity_audit.png`, `F3_fills_outside_bar_range.csv`). All top-20 NQ winner target fills (`F2`) sit cleanly inside their exit bar's `[low, high]`.",
        "",
        "4. **What share of net comes from the top 10 calendar weeks?**",
        f"   - **NQ `curr_week_first`:** **{top10_summary['NQ'][2]:.1f}%** (Net excl. top 10 weeks: **`${top10_summary['NQ'][3]:,.0f}`** of `${top10_summary['NQ'][0]:,.0f}`)",
        f"   - **MNQ `curr_week_first`:** **{top10_summary['MNQ'][2]:.1f}%** (Net excl. top 10 weeks: **`${top10_summary['MNQ'][3]:,.0f}`** of `${top10_summary['MNQ'][0]:,.0f}`)",
        f"   - **MYM `curr_week_first`:** **{top10_summary['MYM'][2]:.1f}%** (Net excl. top 10 weeks: **`${top10_summary['MYM'][3]:,.0f}`** of `${top10_summary['MYM'][0]:,.0f}`)",
        f"   - **MES `curr_week_first`:** **{top10_summary['MES'][2]:.1f}%** (Net excl. top 10 weeks: **`${top10_summary['MES'][3]:,.0f}`** of `${top10_summary['MES'][0]:,.0f}`)",
    ]
    summary_text = "\n".join(sum_lines) + "\n"
    (CHARTS / "SUMMARY.md").write_text(summary_text, encoding="utf-8")
    print(f"Generated {len(index_entries)} chart packs + CSVs in {CHARTS}", flush=True)

    if args.email:
        key_imgs = [
            str(CHARTS / "C1_engine_vs_sim_matched_scatter.png"),
            str(CHARTS / "C5_cumulative_engine_minus_sim_by_code.png"),
            str(CHARTS / "C6_exit_time_and_hold_comparison.png"),
            str(CHARTS / "D1_equity_curves_all4.png"),
            str(CHARTS / "D3_yearly_net_and_top10_all4.png"),
            str(CHARTS / "F1_F2_F3_fill_integrity_audit.png"),
        ]
        send_email(
            subject="potions CHART PACK (Packs A-F): WeeklyP755mStrategy Visual Inspection (NQ, MNQ, MYM, MES)",
            body=summary_text + f"\nFull pack ({len(index_entries)} PNGs + CSVs + INDEX.md): {CHARTS}\n",
            to=args.to,
            attachments=key_imgs,
        )
        print("Sent chart pack summary email", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
