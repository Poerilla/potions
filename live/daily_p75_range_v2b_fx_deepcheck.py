"""Deep-check + shaded-range trade charts for FX/CFD/Metals (top 5) & Futures (ES/MES).

Computes the exact causal expanding P75 over-extension range (``rng_lo``..``rng_hi``)
matching ``DailyP75RangeV2bStrategy`` and shades it on every trade chart.

Run:
  python3 -m live.daily_p75_range_v2b_fx_deepcheck --spx-email
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_range_v2b_fx_cfd_metals_sweep import UNIVERSE, load_bars, run_one
from .daily_p75_range_v2b_sizing_sweep import LADDERS
from .daily_st_deviation_study import compute_supertrend
from .notify_email import send_email
from .nq_1m_supertrend_wick_retest_study import plot_candles
from .replay_audit import Bar as AuditBar, POINT_VALUES, units_from_live_fills

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "daily_p75_range_v2b_fx_cfd_metals"
FUT_HUB = REPO / "live" / "state" / "daily_p75_range_v2b_sizing_sweep"

TOP5_FX: List[Tuple[str, str, str, str, Path]] = [
    ("xagusd_apr_dec_S_1_2_2", "XAGUSD", "apr_dec", "S_1_2_2", REPO / "fx" / "xagusd_daily.csv"),
    ("spx500_all_year_S_1_1_1", "SPX500", "all_year", "S_1_1_1", REPO / "fx" / "spx500_daily.csv"),
    ("xauusd_all_year_S_3R", "XAUUSD", "all_year", "S_3R", REPO / "fx" / "xauusd_daily.csv"),
    ("gbpusd_apr_dec_S_0_1_0", "GBPUSD", "apr_dec", "S_0_1_0", REPO / "fx" / "gbpusd_daily.csv"),
    ("nas100_all_year_S_0_1_0", "NAS100", "all_year", "S_0_1_0", REPO / "fx" / "nas100_daily.csv"),
]

TOP_FUTURES: List[Tuple[str, str, Path]] = [
    ("es_apr_dec_S_2R", "ES", REPO / "es" / "es_daily.csv"),
    ("mes_apr_dec_S_2R", "MES", REPO / "mes" / "mes_daily.csv"),
]


def load_daily_df_with_range(path: Path, atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    if "volume" not in df.columns:
        df["volume"] = 0.0

    st_df = compute_supertrend(df.copy(), atr_len=atr_len, multiplier=mult)
    df["st"] = st_df["supertrend"].values
    df["st_dir"] = st_df["supertrend_trend"].values

    # EWM ATR matching compute_supertrend
    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1.0 / atr_len, adjust=False).mean()

    # Strictly causal expanding P75 over-extension range (matching DailyP75RangeV2bStrategy)
    n = len(df)
    rng_lo = np.full(n, np.nan)
    rng_hi = np.full(n, np.nan)
    in_range = np.zeros(n, dtype=bool)

    leg_max_dev: List[float] = []
    cur_dir = 0
    cur_leg_max = 0.0
    active = False
    r_lo = np.nan
    r_hi = np.nan

    for i in range(n):
        d = int(df["st_dir"].iat[i]) if pd.notna(df["st_dir"].iat[i]) else 0
        st_v = float(df["st"].iat[i]) if pd.notna(df["st"].iat[i]) else np.nan
        atr_v = float(df["atr"].iat[i]) if pd.notna(df["atr"].iat[i]) else np.nan
        hi_v = float(df["high"].iat[i])
        lo_v = float(df["low"].iat[i])
        cl_v = float(df["close"].iat[i])

        if d != 0 and cur_dir != 0 and d != cur_dir:
            if cur_leg_max > 0:
                leg_max_dev.append(cur_leg_max)
            cur_leg_max = 0.0
            active = False
            r_lo = r_hi = np.nan
        if d != 0:
            cur_dir = d

        if pd.notna(st_v) and pd.notna(atr_v) and atr_v > 0 and cur_dir != 0:
            dev = (hi_v - st_v) / atr_v if cur_dir == 1 else (st_v - lo_v) / atr_v
            if dev > cur_leg_max:
                cur_leg_max = dev

            if active:
                in_range[i] = True
                rng_lo[i] = r_lo
                rng_hi[i] = r_hi
                if cl_v > r_hi or cl_v < r_lo:
                    active = False
            elif len(leg_max_dev) >= min_legs:
                p75 = float(np.percentile(leg_max_dev, 75))
                if dev >= p75:
                    active = True
                    r_lo = min(lo_v, st_v) if cur_dir == 1 else lo_v
                    r_hi = hi_v if cur_dir == 1 else max(hi_v, st_v)
                    in_range[i] = True
                    rng_lo[i] = r_lo
                    rng_hi[i] = r_hi

    df["rng_lo"] = rng_lo
    df["rng_hi"] = rng_hi
    df["in_range"] = in_range
    return df


def plot_equity_curve(units: pd.DataFrame, sid: str, symbol: str, out_png: Path) -> None:
    u = units.sort_values("exit_ts").copy()
    u["exit_dt"] = pd.to_datetime(u["exit_ts"], utc=True)
    u["cum_net"] = u["net_usd"].cumsum()
    u["peak"] = u["cum_net"].cummax()
    u["dd"] = u["cum_net"] - u["peak"]

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(14, 7.5), sharex=True, gridspec_kw={"height_ratios": [3, 1]}
    )
    ax1.plot(u["exit_dt"], u["cum_net"], color="#1f77b4", lw=2.0, label="Cumulative Net ($)")
    ax1.fill_between(u["exit_dt"], u["cum_net"], u["peak"], color="#d62728", alpha=0.18, label="Closed DD")
    ax1.axhline(0, color="#666666", lw=0.8, ls="--")
    ax1.set_title(f"{symbol} — {sid} Equity Curve & Drawdown", fontsize=13, fontweight="bold")
    ax1.set_ylabel("Net USD")
    ax1.grid(True, alpha=0.25)
    ax1.legend(loc="upper left")

    ax2.fill_between(u["exit_dt"], u["dd"], 0, color="#d62728", alpha=0.5)
    ax2.set_ylabel("DD ($)")
    ax2.grid(True, alpha=0.25)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=130)
    plt.close(fig)


def plot_trade_chart(df: pd.DataFrame, trade: Dict, sid: str, symbol: str, out_png: Path) -> None:
    entry_d = pd.Timestamp(trade["entry_ts"]).tz_localize(None).normalize()
    exit_d = pd.Timestamp(trade["exit_ts"]).tz_localize(None).normalize()
    idx_e = int(df["date"].searchsorted(entry_d))
    idx_x = int(df["date"].searchsorted(exit_d))
    lo = max(0, idx_e - 30)
    hi = min(len(df), idx_x + 16)
    win = df.iloc[lo:hi].copy().set_index("date")
    if win.empty:
        return

    fig, (ax, axv) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]}
    )

    # Shaded causal P75 over-extension range
    if win["in_range"].any():
        ax.fill_between(
            win.index,
            win["rng_lo"],
            win["rng_hi"],
            where=win["in_range"].values,
            step="post",
            color="#f5b041",
            alpha=0.24,
            zorder=1,
            label="P75 Over-Ext Range",
        )
        ax.plot(
            win.index,
            win["rng_hi"].where(win["in_range"]),
            drawstyle="steps-post",
            color="#d35400",
            lw=1.1,
            ls="--",
            alpha=0.8,
            zorder=2,
        )
        ax.plot(
            win.index,
            win["rng_lo"].where(win["in_range"]),
            drawstyle="steps-post",
            color="#d35400",
            lw=1.1,
            ls="--",
            alpha=0.8,
            zorder=2,
        )

    plot_candles(ax, win, 0.6)

    up = win["st"].where(win["st_dir"] == 1)
    dn = win["st"].where(win["st_dir"] == -1)
    ax.plot(win.index, up, drawstyle="steps-post", color="#009c5b", lw=1.6, label="SuperTrend Up")
    ax.plot(win.index, dn, drawstyle="steps-post", color="#d62728", lw=1.6, label="SuperTrend Dn")

    ep = float(trade["entry_price"])
    xp = float(trade["exit_price"])
    net = float(trade["net_usd"])
    col = "#009c5b" if net >= 0 else "#d62728"

    ax.scatter([entry_d], [ep], marker="^", s=160, color="#1f77b4", zorder=6, label=f"Entry {ep:.4g}")
    ax.scatter([exit_d], [xp], marker="v", s=160, color=col, zorder=6, label=f"Exit {xp:.4g}")
    ax.plot([entry_d, exit_d], [ep, xp], color=col, lw=1.5, ls="--", alpha=0.85)

    ax.annotate(
        f"ENTRY {entry_d.strftime('%Y-%m-%d')}\n@{ep:.4g}",
        xy=(entry_d, ep),
        xytext=(10, -28),
        textcoords="offset points",
        fontsize=9,
        bbox=dict(boxstyle="round,pad=0.3", fc="#e8f1fa", ec="#1f77b4", alpha=0.92),
    )
    ax.annotate(
        f"EXIT {exit_d.strftime('%Y-%m-%d')}\n@{xp:.4g} | Net ${net:,.0f}",
        xy=(exit_d, xp),
        xytext=(10, 16),
        textcoords="offset points",
        fontsize=9,
        bbox=dict(boxstyle="round,pad=0.3", fc="#eafaf1" if net >= 0 else "#fdecea", ec=col, alpha=0.92),
    )

    ax.set_title(
        f"{symbol} ({sid}) | Trade #{trade['rank']} | {entry_d.strftime('%Y-%m-%d')} → {exit_d.strftime('%Y-%m-%d')} | Net ${net:,.0f}",
        fontsize=13,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.22)
    ax.legend(loc="upper left", fontsize=9)

    axv.bar(win.index, win["volume"].fillna(0.0), width=0.6, color="#888888", alpha=0.5)
    axv.set_ylabel("Volume")
    axv.grid(True, alpha=0.22)

    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def render_charts_for_book(hub: Path, sid: str, symbol: str, csv_path: Path) -> Tuple[Path, List[Path]]:
    fills_path = hub / "states" / sid / "fills.csv"
    raw_units = units_from_live_fills(fills_path, sid)
    pv = float(POINT_VALUES[symbol])
    units = pd.DataFrame(
        [
            {
                "entry_ts": u.entry_ts,
                "exit_ts": u.exit_ts,
                "entry_price": float(u.entry_price),
                "exit_price": float(u.exit_price),
                "net_usd": (float(u.exit_price) - float(u.entry_price))
                * (1.0 if str(getattr(u, "direction", "LONG")).upper() in ("LONG", "BUY", "1", "+1") else -1.0)
                * pv,
            }
            for u in raw_units
        ]
    )
    trades = (
        units.groupby("entry_ts", as_index=False)
        .agg(
            exit_ts=("exit_ts", "max"),
            entry_price=("entry_price", "first"),
            exit_price=("exit_price", "mean"),
            net_usd=("net_usd", "sum"),
        )
        .sort_values("entry_ts")
        .reset_index(drop=True)
    )

    dc_dir = hub / "deep_checks" / sid
    charts_dir = dc_dir / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    # Remove old PNGs so manifest is exact
    for old in charts_dir.glob("*.png"):
        old.unlink()

    eq_png = dc_dir / f"{sid}_equity.png"
    plot_equity_curve(units, sid, symbol, eq_png)

    df_daily = load_daily_df_with_range(csv_path)
    if len(trades) <= 25:
        sel = trades.copy()
    else:
        top_w = trades.sort_values("net_usd", ascending=False).head(10)
        top_l = trades.sort_values("net_usd", ascending=True).head(10)
        sel = pd.concat([top_w, top_l]).drop_duplicates(subset=["entry_ts"]).sort_values("entry_ts")

    chart_paths: List[Path] = []
    manifest_rows = []
    for idx, (_, tr) in enumerate(sel.iterrows(), start=1):
        d = tr.to_dict()
        d["rank"] = idx
        tag = "win" if d["net_usd"] >= 0 else "loss"
        ed = pd.Timestamp(d["entry_ts"]).strftime("%Y%m%d")
        png = charts_dir / f"{idx:02d}_{ed}_{tag}.png"
        plot_trade_chart(df_daily, d, sid, symbol, png)
        chart_paths.append(png)
        manifest_rows.append(
            {
                "rank": idx,
                "entry_ts": d["entry_ts"],
                "exit_ts": d["exit_ts"],
                "net_usd": round(float(d["net_usd"]), 2),
                "tag": tag,
                "file": png.name,
            }
        )

    pd.DataFrame(manifest_rows).to_csv(charts_dir / "chart_manifest.csv", index=False)
    idx_lines = [f"# {symbol} ({sid}) Trade Charts (with Shaded P75 Range)", ""]
    for m in manifest_rows:
        idx_lines.append(
            f"- `{m['file']}` — {m['entry_ts'][:10]} → {m['exit_ts'][:10]} | {m['tag'].upper()} | `${m['net_usd']:,.0f}`"
        )
    (charts_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
    print(f"Rendered {symbol} ({sid}): {len(chart_paths)} shaded-range charts", flush=True)
    return eq_png, chart_paths


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spx-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    uni_map = {u[0]: u for u in UNIVERSE}
    lad_map = {l[0]: l for l in LADDERS}

    # 1. Re-run top 5 FX/CFD/Metals on updated OANDA data + render shaded-range charts
    spx_eq = None
    spx_charts: List[Path] = []
    spx_metrics: Dict = {}
    for sid, sym, window, lslug, path in TOP5_FX:
        _, aclass, _, tick, fee = uni_map[sym]
        bars = load_bars(sym, path)
        abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
        res = run_one(sym, aclass, path, tick, fee, window, window == "apr_dec", lad_map[lslug], bars, abars)
        eq_png, cpaths = render_charts_for_book(HUB, sid, sym, path)
        if sym == "SPX500":
            spx_eq = eq_png
            spx_charts = cpaths
            spx_metrics = res

    # 2. Render shaded-range charts for Futures top books (ES & MES)
    for sid, sym, path in TOP_FUTURES:
        if (FUT_HUB / "states" / sid / "fills.csv").exists():
            render_charts_for_book(FUT_HUB, sid, sym, path)

    # 3. Email all SPX500 shaded-range charts
    if args.spx_email and spx_eq is not None:
        attachments = [str(spx_eq)] + [str(p) for p in spx_charts]
        body = (
            f"SPX500 Daily P75 Range V2B (`spx500_all_year_S_1_1_1`) — Updated OANDA data through 2026-12-08\n\n"
            f"- Trades: {spx_metrics['trades']} ({spx_metrics['units']} units)\n"
            f"- Net USD: ${spx_metrics['net_usd']:,.0f}\n"
            f"- Intrabar Stress DD: ${spx_metrics['stress_dd_usd']:,.0f}\n"
            f"- Net / Stress (N/S): {spx_metrics['ns']:.2f}\n"
            f"- Unit Win Rate: {spx_metrics['win_rate']:.1f}%\n"
            f"- Attached: equity curve + all {len(spx_charts)} trade charts with shaded causal P75 range.\n"
        )
        rid = send_email(
            subject=f"potions charts: SPX500 ({spx_metrics['trades']} trades, N/S {spx_metrics['ns']:.2f}) — Shaded P75 Range",
            body=body,
            to=args.to,
            attachments=attachments,
        )
        print(f"Sent SPX500 charts email ({len(attachments)} attachments) -> {rid}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
