"""Last N MNQ RTH sessions as 1-minute candles with causal P75 over-extension.

Loads front-month MNQ 1m, filters RTH 09:30–16:00 NY, computes SuperTrend(14, 3.0)
+ expanding P75 of completed ST-leg peak ``dev_atr`` (min_legs=10), and writes one
day chart per session under ``live/state/mnq_1m_rth_p75_day_charts/``.

Visual only — **first same-day P75 only**: amber band = that candle ``[low, high]``
projected to the close; faint grey horizontals at ``+R = high+R`` and ``−R = low−R``.

Run:
  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mnq_1m_rth_p75_day_charts --days 100 --email
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import List, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
BARS = REPO / "mnq" / "raw" / "mnq_1m_latest.csv"
OUT = REPO / "live" / "state" / "mnq_1m_rth_p75_day_charts"
NY = "America/New_York"


def load_mnq_1m_front_rth(warmup_days: int, chart_days: int) -> tuple[pd.DataFrame, list[str]]:
    """Return RTH 1m frame with ST/P75 columns + list of last ``chart_days`` session dates."""
    raw = pd.read_csv(BARS, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw[~raw["symbol"].astype(str).str.contains("-", na=False)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = (
        raw.groupby(["symbol", "ts"], as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
    )
    raw["session"] = raw["ts"].dt.strftime("%Y-%m-%d")
    # Daily volume-leader contract (front month)
    leader = (
        raw.groupby(["session", "symbol"], as_index=False)["volume"]
        .sum()
        .sort_values("volume", ascending=False)
        .groupby("session", as_index=False)
        .first()[["session", "symbol"]]
    )
    raw = raw.merge(leader, on=["session", "symbol"], how="inner")

    hm = raw["ts"].dt.hour * 60 + raw["ts"].dt.minute
    rth = raw[(hm >= 9 * 60 + 30) & (hm < 16 * 60)].sort_values("ts").reset_index(drop=True)

    # Eligible full-ish RTH days
    day_counts = rth.groupby("session")["close"].count()
    elig = day_counts[day_counts >= 300].index.tolist()
    elig.sort()
    if len(elig) < chart_days:
        raise RuntimeError(f"Only {len(elig)} RTH days with >=300 bars; need {chart_days}")

    chart_sessions = elig[-chart_days:]
    keep_from = max(0, len(elig) - chart_days - warmup_days)
    keep_sessions = set(elig[keep_from:])
    df = rth[rth["session"].isin(keep_sessions)].copy().reset_index(drop=True)
    return df, chart_sessions


def attach_st_p75(df: pd.DataFrame, atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
    st_df = compute_supertrend(df.copy(), atr_len=atr_len, multiplier=mult)
    df = df.copy()
    df["st"] = st_df["supertrend"].values
    df["st_dir"] = st_df["supertrend_trend"].values

    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1.0 / atr_len, adjust=False).mean()

    n = len(df)
    rng_lo = np.full(n, np.nan)
    rng_hi = np.full(n, np.nan)
    in_range = np.zeros(n, dtype=bool)
    p75_trigger = np.zeros(n, dtype=bool)
    p75_series = np.full(n, np.nan)

    st_dir_arr = df["st_dir"].to_numpy(dtype=float)
    st_arr = df["st"].to_numpy(dtype=float)
    atr_arr = df["atr"].to_numpy(dtype=float)
    hi_arr = df["high"].to_numpy(dtype=float)
    lo_arr = df["low"].to_numpy(dtype=float)

    leg_max_dev: List[float] = []
    cur_dir = 0
    cur_leg_max = 0.0
    active = False
    leg_triggered = False
    r_lo = np.nan
    r_hi = np.nan
    p75_val = np.nan

    for i in range(n):
        d = int(st_dir_arr[i]) if not np.isnan(st_dir_arr[i]) else 0
        st_v = st_arr[i]
        atr_v = atr_arr[i]
        hi_v = hi_arr[i]
        lo_v = lo_arr[i]

        if d != 0 and cur_dir != 0 and d != cur_dir:
            if cur_leg_max > 0:
                leg_max_dev.append(cur_leg_max)
                if len(leg_max_dev) >= min_legs:
                    p75_val = float(np.percentile(leg_max_dev, 75))
            cur_leg_max = 0.0
            leg_triggered = False
        if d != 0:
            cur_dir = d

        if not np.isnan(st_v) and not np.isnan(atr_v) and atr_v > 0 and cur_dir != 0:
            dev = (hi_v - st_v) / atr_v if cur_dir == 1 else (st_v - lo_v) / atr_v
            if dev > cur_leg_max:
                cur_leg_max = float(dev)
            if not np.isnan(p75_val) and dev >= p75_val and not leg_triggered:
                active = True
                leg_triggered = True
                p75_trigger[i] = True
                r_lo = float(lo_v)
                r_hi = float(hi_v)

        if active:
            in_range[i] = True
            rng_lo[i] = r_lo
            rng_hi[i] = r_hi
        if not np.isnan(p75_val):
            p75_series[i] = p75_val

    df["rng_lo"] = rng_lo
    df["rng_hi"] = rng_hi
    df["in_range"] = in_range
    df["p75_trigger"] = p75_trigger
    df["p75_thresh"] = p75_series
    return df


def plot_day(day_df: pd.DataFrame, session: str, out_png: Path) -> dict:
    """Plot one RTH day; only the *first* same-day P75 range + faint ±R lines.

    Returns a small stats dict for the manifest (first-range only).
    """
    day = day_df.set_index("ts").sort_index()
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )

    # First P75 trigger *of this session only* (ignore overnight carry / later triggers).
    trigs = day[day["p75_trigger"].astype(bool)]
    first_ts = trigs.index[0] if len(trigs) else None
    rng_hi = rng_lo = r_width = None
    if first_ts is not None:
        row = day.loc[first_ts]
        rng_lo = float(row["low"])
        rng_hi = float(row["high"])
        r_width = rng_hi - rng_lo
        after = day.index >= first_ts
        ax.fill_between(
            day.index,
            rng_lo,
            rng_hi,
            where=after,
            step="post",
            color="#f5b041",
            alpha=0.28,
            zorder=1,
            label="First P75 [L,H]",
        )
        ax.axhline(rng_hi, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
        ax.axhline(rng_lo, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)

        # ±R from the first P75 candle: +R = high + R, −R = low − R
        if r_width > 0:
            plus_r = rng_hi + r_width
            minus_r = rng_lo - r_width
            ax.axhline(
                plus_r,
                color="#9a9a9a",
                lw=1.0,
                ls="-",
                alpha=0.45,
                zorder=2,
                label=f"+R ({plus_r:.2f})",
            )
            ax.axhline(
                minus_r,
                color="#9a9a9a",
                lw=1.0,
                ls="-",
                alpha=0.45,
                zorder=2,
                label=f"−R ({minus_r:.2f})",
            )

        pad = (day["high"].max() - day["low"].min()) * 0.012
        ax.scatter(
            [first_ts],
            [rng_hi + pad],
            marker="v",
            s=70,
            color="#d35400",
            zorder=10,
            label="First P75 trigger",
        )

    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)

    bull = day["st"].where(day["st_dir"] == 1)
    bear = day["st"].where(day["st_dir"] == -1)
    ax.step(day.index, bull, where="post", color="#009c5b", lw=1.35, label="ST bull", zorder=5)
    ax.step(day.index, bear, where="post", color="#d62728", lw=1.35, label="ST bear", zorder=5)

    # Session open / close references
    ax.axvline(day.index[0], color="#0057b8", ls="--", lw=0.9, alpha=0.55)
    ax.axvline(day.index[-1], color="#333333", ls="--", lw=0.9, alpha=0.55)

    colors = np.where(day["close"] >= day["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)

    n_all = int(day["p75_trigger"].sum())
    p75 = day["p75_thresh"].dropna()
    p75_txt = f"{float(p75.iloc[-1]):.2f}" if len(p75) else "n/a"
    first_txt = (
        f"first P75 @ {first_ts.strftime('%H:%M')}  R={r_width:.2f}"
        if first_ts is not None and r_width is not None
        else "no same-day P75"
    )
    ax.set_title(
        f"MNQ 1m RTH — {session} | First P75 only ({first_txt}; thresh={p75_txt} ATR, {n_all} day trigs)",
        fontsize=12,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_xlim(day.index[0], day.index[-1])
    vol_ax.set_ylabel("Volume")
    vol_ax.grid(True, color="#e2e2e2", linewidth=0.45, alpha=0.6)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)

    return {
        "has_first_p75": first_ts is not None,
        "first_p75_ts": first_ts.isoformat() if first_ts is not None else "",
        "rng_lo": rng_lo if rng_lo is not None else np.nan,
        "rng_hi": rng_hi if rng_hi is not None else np.nan,
        "r_width": r_width if r_width is not None else np.nan,
        "day_triggers": n_all,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--warmup-days", type=int, default=60)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--attach", type=int, default=12, help="Most-recent day charts to attach")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    charts_dir = OUT / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    print("Loading MNQ 1m front-month RTH …", flush=True)
    df, chart_sessions = load_mnq_1m_front_rth(warmup_days=args.warmup_days, chart_days=args.days)
    print(f"  warmup+chart bars={len(df):,}  chart sessions={len(chart_sessions)}  "
          f"{chart_sessions[0]} → {chart_sessions[-1]}", flush=True)

    print("Computing SuperTrend + causal expanding P75 …", flush=True)
    df = attach_st_p75(df)

    manifest = []
    for i, sess in enumerate(chart_sessions, start=1):
        day = df[df["session"] == sess]
        png = charts_dir / f"{i:03d}_{sess}_mnq_1m_rth_p75.png"
        stats = plot_day(day, sess, png)
        manifest.append(
            {
                "idx": i,
                "session": sess,
                "bars": int(len(day)),
                "has_first_p75": bool(stats["has_first_p75"]),
                "first_p75_ts": stats["first_p75_ts"],
                "rng_lo": stats["rng_lo"],
                "rng_hi": stats["rng_hi"],
                "r_width": stats["r_width"],
                "day_triggers": int(stats["day_triggers"]),
                "p75_thresh_eod": float(day["p75_thresh"].dropna().iloc[-1])
                if day["p75_thresh"].notna().any()
                else np.nan,
                "chart": str(png.relative_to(OUT)),
            }
        )
        if i % 10 == 0 or i == len(chart_sessions):
            print(f"  charted {i}/{len(chart_sessions)}", flush=True)

    man = pd.DataFrame(manifest)
    man.to_csv(OUT / "chart_manifest.csv", index=False)

    first_days = int(man["has_first_p75"].sum())
    total_day_trig = int(man["day_triggers"].sum())
    lines = [
        "# MNQ 1m RTH — First P75 of Day (+/−R)",
        "",
        f"- Window: **{chart_sessions[0]} → {chart_sessions[-1]}** ({len(chart_sessions)} RTH sessions)",
        "- Tape: front-month MNQ 1m, RTH 09:30–16:00 America/New_York",
        "- Overlay: SuperTrend ATR(14)×3.0 + causal expanding P75 (`min_legs=10`)",
        "- **Only the first same-day P75** candle `[low, high]` is shaded (projected to the close)",
        "- Faint grey horizontals: **+R = high+R**, **−R = low−R** where `R = high−low` of that first P75 candle",
        f"- Days with a first P75: **{first_days}/{len(chart_sessions)}** (same-day triggers total across all legs: {total_day_trig})",
        "- Visual only (no trades)",
        "",
        "| idx | session | first P75 | R | day trigs | chart |",
        "|---:|---|---|---:|---:|---|",
    ]
    for m in manifest:
        first = m["first_p75_ts"][11:16] if m["has_first_p75"] and m["first_p75_ts"] else "—"
        rtxt = f"{m['r_width']:.2f}" if m["has_first_p75"] and pd.notna(m["r_width"]) else "—"
        lines.append(
            f"| {m['idx']} | {m['session']} | {first} | {rtxt} | {m['day_triggers']} | [{Path(m['chart']).name}]({m['chart']}) |"
        )
    (OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    html = [
        "<!doctype html><html><head><meta charset='utf-8'><title>MNQ 1m RTH first P75</title>",
        "<style>body{font-family:system-ui,sans-serif;margin:1.5rem} img{max-width:100%;margin:0 0 1.5rem;border:1px solid #ddd}</style>",
        "</head><body>",
        f"<h1>MNQ 1m RTH — first P75 + ±R — {chart_sessions[0]} → {chart_sessions[-1]}</h1>",
        f"<p>{first_days}/{len(chart_sessions)} days with a first P75; later same-day P75s hidden; grey = +R / −R.</p>",
    ]
    for m in reversed(manifest):
        tag = f"R={m['r_width']:.2f}" if m["has_first_p75"] and pd.notna(m["r_width"]) else "no P75"
        html.append(f"<h3>{m['session']} — {tag}</h3>")
        html.append(f"<img src='{m['chart']}' alt='{m['session']}' loading='lazy'/>")
    html.append("</body></html>")
    (OUT / "index.html").write_text("\n".join(html), encoding="utf-8")

    med_r = float(man.loc[man["has_first_p75"], "r_width"].median()) if first_days else float("nan")
    body = (
        f"MNQ 1m RTH — first P75 of day + faint ±R lines — last {len(chart_sessions)} sessions\n\n"
        f"Window: {chart_sessions[0]} → {chart_sessions[-1]}\n"
        f"Days with a first same-day P75: {first_days}/{len(chart_sessions)}\n"
        f"Median first-P75 R (pts): {med_r:.2f}\n"
        f"Same-day P75 triggers (all legs, for context): {total_day_trig}\n\n"
        "Chart rule change vs prior pack:\n"
        "  - Only the FIRST same-day P75 [low, high] is shaded to the close\n"
        "  - Later P75 triggers that day are not drawn\n"
        "  - Faint grey horizontals: +R = high+R, −R = low−R (R = high−low)\n\n"
        f"Hub: {OUT}\n"
        f"INDEX: {OUT / 'INDEX.md'}\n"
        f"Gallery: {OUT / 'index.html'}\n"
        f"Manifest: {OUT / 'chart_manifest.csv'}\n"
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")

    log_run(
        run_class="other",
        variant_slug="mnq_1m_rth_p75_day_charts_first_only",
        instrument="MNQ",
        hub_path="live/state/mnq_1m_rth_p75_day_charts",
        trades=total_day_trig,
        units=len(chart_sessions),
        notes=f"First-P75-only + ±R redraw {chart_sessions[0]}→{chart_sessions[-1]}; {first_days} days with first P75",
        meta={"chart_days": len(chart_sessions), "first_p75_days": first_days, "median_r": med_r},
    )

    if args.email:
        attach_n = max(0, min(args.attach, len(manifest)))
        attach_paths = [OUT / m["chart"] for m in manifest[-attach_n:]]
        send_email(
            subject=f"potions charts: MNQ 1m RTH first P75 + ±R — {len(chart_sessions)} days (+{attach_n} PNGs)",
            body=body + f"\nAttached: most recent {attach_n} day charts.\n",
            to=args.to,
            attachments=[str(p) for p in attach_paths] if attach_paths else None,
        )
        print(f"Emailed summary + {attach_n} attachments", flush=True)

    print(f"Done — {len(manifest)} charts in {charts_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
