"""Apply equity-style regime overlays as HP sit-outs on plain v2b OCO books.

Books:
  - S_1_0_0 (1/0/0 entry 1, TP1 only) — replayed if missing
  - S_1_1_3 (1/1/3 entry 5) — uses existing sizing-sweep states

Overlays (causal, from equity gap plan winners):
  - SPY > SMA200 (lag 1d)
  - SPY > SMA150
  - panel breadth % > 200DMA ≥ 50%
  - low vol: SPY 20d realized vol below median (lag 1d)

Metric: campaign net, stress proxy (min cumulative), N/S, win rate vs baseline.

  python -m live.v2b_equity_overlay_hp --email
  python -m live.v2b_equity_overlay_hp --email --skip-replay   # use existing states only
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import traceback
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from ._equity_gap_common import ensure_etf, load_md
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_sizing_sweep import V2BSizingScenario, run_sweep

REPO = Path(__file__).resolve().parents[1]
SWEEP = REPO / "live" / "state" / "v2b_sizing_sweep"
OUT = REPO / "live" / "state" / "v2b_equity_overlay_hp"
S100_ROOT = OUT / "s100_replay"  # keep apart from full sizing-sweep summary.csv
CHARTS = OUT / "charts"

SCENARIOS = [
    V2BSizingScenario(
        slug="S_1_0_0",
        label="1/0/0 (entry 1, TP1 only — plain)",
        entry_qty=1,
        tp1_qty=1,
        tp2_qty=0,
        notes="Plain single-unit OCO scaleout; no TP2/runner.",
    ),
]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _state_root(market: str, slug: str) -> Path:
    if slug == "S_1_0_0":
        return S100_ROOT / "states" / f"{market}_v2b_sizing_{slug}"
    return SWEEP / "states" / f"{market}_v2b_sizing_{slug}"


def ensure_s100(*, force: bool = False) -> None:
    S100_ROOT.mkdir(parents=True, exist_ok=True)
    for mkt in ("mnq", "nq"):
        state = _state_root(mkt, "S_1_0_0")
        if state.exists() and (state / "unit_trades.csv").exists() and not force:
            _progress(f"reuse {state}")
            continue
        _progress(f"replaying {mkt} S_1_0_0 → {S100_ROOT} …")
        run_sweep(
            output_root=S100_ROOT,
            market_names=[mkt],
            scenarios=SCENARIOS,
            force=True,
        )


def load_campaigns(market: str, slug: str) -> pd.DataFrame:
    root = _state_root(market, slug)
    ut = root / "unit_trades.csv"
    if not ut.exists():
        raise FileNotFoundError(ut)
    df = pd.read_csv(ut)
    df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True, errors="coerce")
    df["entry_date"] = df["entry_ts"].dt.tz_convert("America/New_York").dt.normalize().dt.tz_localize(None)
    g = (
        df.groupby("trade_id", as_index=False)
        .agg(
            net_usd=("net_usd", "sum"),
            entry_date=("entry_date", "min"),
            direction=("direction", "first"),
            n_units=("unit_id", "count"),
        )
        .sort_values("entry_date")
        .reset_index(drop=True)
    )
    g["market"] = market
    g["slug"] = slug
    return g


def build_regimes(md, dates: pd.DatetimeIndex) -> Dict[str, pd.Series]:
    spy = md.etf.get("SPY", md.close["SPY"]).dropna().sort_index()
    spy = spy.reindex(spy.index.union(dates)).ffill()
    sma200 = spy.rolling(200, min_periods=150).mean()
    sma150 = spy.rolling(150, min_periods=100).mean()
    r = spy.pct_change()
    vol20 = r.rolling(20).std() * np.sqrt(252)
    vol_med = vol20.rolling(252, min_periods=60).median()

    # breadth on equity panel
    px = md.close.copy()
    ok = px.columns[px.notna().mean() > 0.7]
    px = px[ok]
    above = (px > px.rolling(200, min_periods=150).mean()).astype(float)
    breadth = above.mean(axis=1)

    regs = {
        "spy_sma200": (spy > sma200).astype(float).shift(1),
        "spy_sma150": (spy > sma150).astype(float).shift(1),
        "breadth50": (breadth > 0.50).astype(float).shift(1),
        "low_vol": (vol20 < vol_med).astype(float).shift(1),
        "sma200_and_breadth50": (
            ((spy > sma200) & (breadth > 0.50)).astype(float).shift(1)
        ),
    }
    out = {}
    for k, s in regs.items():
        out[k] = s.reindex(dates).ffill().fillna(0.0)
    return out


def metrics(nets: np.ndarray) -> Dict:
    if len(nets) == 0:
        return {"n": 0, "net": 0.0, "stress": 0.0, "ns": 0.0, "wr": 0.0, "avg": 0.0}
    eq = np.cumsum(nets)
    peak = np.maximum.accumulate(eq)
    dd = eq - peak
    stress = float(dd.min()) if len(dd) else 0.0
    net = float(nets.sum())
    ns = net / abs(stress) if stress < 0 else (net if net > 0 else 0.0)
    wr = float((nets > 0).mean())
    return {"n": int(len(nets)), "net": net, "stress": stress, "ns": ns, "wr": wr, "avg": float(nets.mean())}


def apply_overlay(camp: pd.DataFrame, regime: pd.Series, mode: str = "sitout") -> np.ndarray:
    """mode=sitout → 0 net on risk-off; mode=half → 0.5×."""
    nets = camp["net_usd"].to_numpy(dtype=float)
    on = []
    for dt in camp["entry_date"]:
        v = regime.get(pd.Timestamp(dt), np.nan)
        if not np.isfinite(v):
            # look backward
            hist = regime.loc[: pd.Timestamp(dt)]
            v = float(hist.iloc[-1]) if len(hist) else 0.0
        on.append(float(v) >= 0.5)
    on = np.array(on, dtype=bool)
    out = nets.copy()
    if mode == "sitout":
        out[~on] = 0.0
    else:
        out[~on] = out[~on] * 0.5
    return out


def run(*, skip_replay: bool = False, force_replay: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    if not skip_replay:
        ensure_s100(force=force_replay)

    md = load_md(["SPY"], OUT)
    ensure_etf(md, "SPY")

    books = []
    for market in ("mnq", "nq"):
        for slug in ("S_1_0_0", "S_1_1_3"):
            path = _state_root(market, slug) / "unit_trades.csv"
            if not path.exists():
                _progress(f"MISSING {market} {slug} — skip")
                continue
            camp = load_campaigns(market, slug)
            books.append(camp)
            _progress(f"loaded {market} {slug}: {len(camp)} campaigns")

    if not books:
        raise RuntimeError("No v2b books loaded")

    all_camp = pd.concat(books, ignore_index=True)
    dates = pd.DatetimeIndex(sorted(all_camp["entry_date"].dropna().unique()))
    # extend calendar for SMA warmup
    spy = md.etf["SPY"]
    cal = spy.index.union(dates).sort_values()
    regimes = build_regimes(md, cal)

    rows = []
    for (market, slug), camp in all_camp.groupby(["market", "slug"]):
        camp = camp.sort_values("entry_date").reset_index(drop=True)
        base = metrics(camp["net_usd"].to_numpy(dtype=float))
        rows.append({"market": market, "slug": slug, "overlay": "baseline", "mode": "raw", **base})
        for oname, reg in regimes.items():
            for mode in ("sitout", "half"):
                nets = apply_overlay(camp, reg, mode=mode)
                m = metrics(nets)
                rows.append({"market": market, "slug": slug, "overlay": oname, "mode": mode, **m})

    summary = pd.DataFrame(rows)
    # lift vs baseline
    out_rows = []
    for (market, slug), g in summary.groupby(["market", "slug"]):
        base = g[g["overlay"] == "baseline"].iloc[0]
        for _, r in g.iterrows():
            d = r.to_dict()
            d["d_net"] = r["net"] - base["net"]
            d["d_ns"] = r["ns"] - base["ns"]
            d["d_stress"] = r["stress"] - base["stress"]  # less negative = improve
            out_rows.append(d)
    summary = pd.DataFrame(out_rows)
    summary = summary.sort_values(["market", "slug", "d_ns"], ascending=[True, True, False]).reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)
    all_camp.to_csv(OUT / "campaigns.csv", index=False)

    # best overlay per book by ΔN/S among sitout
    best_lines = []
    for (market, slug), g in summary.groupby(["market", "slug"]):
        base = g[g["overlay"] == "baseline"].iloc[0]
        sit = g[(g["mode"] == "sitout") & (g["overlay"] != "baseline")]
        if sit.empty:
            continue
        best = sit.sort_values("d_ns", ascending=False).iloc[0]
        best_lines.append(
            f"{market.upper()} {slug}: best sit-out **{best['overlay']}** "
            f"N/S {base['ns']:.2f}→{best['ns']:.2f} (Δ{best['d_ns']:+.2f}); "
            f"net ${base['net']:.0f}→${best['net']:.0f}; stress ${base['stress']:.0f}→${best['stress']:.0f}; "
            f"n {int(base['n'])}→{int(best['n'])} kept-ish (zeros still counted)"
        )

    # For n kept: count non-zero after sitout
    refined = []
    for (market, slug), camp in all_camp.groupby(["market", "slug"]):
        camp = camp.sort_values("entry_date")
        base = metrics(camp["net_usd"].to_numpy(float))
        for oname, reg in regimes.items():
            nets = apply_overlay(camp, reg, mode="sitout")
            kept = int((np.abs(nets) > 1e-9).sum())  # imperfect if true zero PnL
            # better: count risk-on days
            on = []
            for dt in camp["entry_date"]:
                hist = reg.loc[: pd.Timestamp(dt)]
                v = float(hist.iloc[-1]) if len(hist) else 0.0
                on.append(v >= 0.5)
            n_taken = int(np.sum(on))
            m = metrics(nets)
            refined.append(
                {
                    "market": market,
                    "slug": slug,
                    "overlay": oname,
                    "n_base": base["n"],
                    "n_taken": n_taken,
                    "net_base": base["net"],
                    "net": m["net"],
                    "stress_base": base["stress"],
                    "stress": m["stress"],
                    "ns_base": base["ns"],
                    "ns": m["ns"],
                    "d_ns": m["ns"] - base["ns"],
                    "wr": m["wr"],
                }
            )
    ref = pd.DataFrame(refined).sort_values(["market", "slug", "d_ns"], ascending=[True, True, False])
    ref.to_csv(OUT / "overlay_lift.csv", index=False)

    stance_bits = []
    for (market, slug), g in ref.groupby(["market", "slug"]):
        best = g.iloc[0]
        helped = best["d_ns"] > 0.05 and best["ns"] > best["ns_base"]
        stance_bits.append(
            f"{market.upper()} {slug}: {'HELPS' if helped else 'no clear help'} — "
            f"best {best['overlay']} N/S {best['ns_base']:.2f}→{best['ns']:.2f} "
            f"(net ${best['net_base']:.0f}→${best['net']:.0f}, taken {int(best['n_taken'])}/{int(best['n_base'])})"
        )
    stance = "Equity-style overlays on plain v2b OCO. " + " | ".join(stance_bits)

    # chart ΔN/S
    fig, ax = plt.subplots(figsize=(11, 5.5))
    plot_df = ref.copy()
    plot_df["label"] = plot_df["market"] + " " + plot_df["slug"] + " / " + plot_df["overlay"]
    top = plot_df.sort_values("d_ns", ascending=False).head(16)
    ax.barh(top["label"][::-1], top["d_ns"][::-1], color="#0969da")
    ax.axvline(0, color="#666", lw=0.8)
    ax.set_xlabel("Δ N/S vs baseline")
    ax.set_title("v2b equity-overlay HP lift")
    fig.tight_layout()
    fig.savefig(CHARTS / "dns_bars.png", dpi=140)
    plt.close(fig)

    robustness_lines = []
    if (OUT / "robustness_20261208" / "ROBUSTNESS.md").exists():
        robustness_lines = [
            "",
            "## Robustness decision (2026-12-08 frozen tape)",
            "",
            "- **Do not deploy either overlay from this screen.** PIT-membership/available-price breadth remains positive in 4/4 books, but matched and shift BH q-values pass `q <= 0.10` in 0/4.",
            "- NQ `S_1_0_0` low-vol has ΔN/S +3.03, but matched-exposure p=0.5189 and selection-aware p=0.0640; retain only as a research lead.",
            "- The original breadth universe uses future full-sample coverage. The causal replacement has 0 D-1 timing violations, but historical constituent-price coverage is incomplete.",
            "- Full report: [`robustness_20261208/ROBUSTNESS.md`](robustness_20261208/ROBUSTNESS.md).",
        ]

    lines = [
        "# v2b equity-overlay HP",
        "",
        "Sit-out campaigns when equity-style regime is risk-off (lagged 1 day).",
        "Books: plain OCO `S_1_0_0` (1/0/0) and `S_1_1_3` (1/1/3) on MNQ + NQ.",
        "",
        "## Original screen result (post-selected)",
        "",
        f"- {stance}",
    ] + robustness_lines + [
        "",
        "## Lift table (sit-out)",
        "",
        "| Market | Book | Overlay | N taken | Net base→ov | Stress base→ov | N/S base→ov | ΔN/S |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in ref.iterrows():
        lines.append(
            f"| {r.market} | {r.slug} | {r.overlay} | {int(r.n_taken)}/{int(r.n_base)} | "
            f"${r.net_base:.0f}→${r.net:.0f} | ${r.stress_base:.0f}→${r.stress:.0f} | "
            f"{r.ns_base:.2f}→{r.ns:.2f} | {r.d_ns:+.2f} |"
        )
    (OUT / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")

    body = f"v2b equity-overlay HP\nHub: live/state/v2b_equity_overlay_hp/\n\n{stance}\n\n" + ref.to_string(index=False)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    html = f"<html><body><h2>v2b equity-overlay HP</h2><p>{html_lib.escape(stance)}</p><pre>{html_lib.escape(ref.to_string(index=False))}</pre></body></html>"
    (OUT / "EMAIL.html").write_text(html, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "stance": stance, "best_lines": best_lines}, indent=2), encoding="utf-8"
    )
    return {"summary": summary, "lift": ref, "body": body, "html": html, "stance": stance}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--skip-replay", action="store_true")
    ap.add_argument("--force-replay", action="store_true")
    args = ap.parse_args()
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="ha_profile",
        variant_slug="v2b_equity_overlay_hp",
        instrument="MNQ_NQ",
        hub_path=str(OUT),
        engine="v2b_sizing_sweep+equity_overlays",
    )
    try:
        payload = run(skip_replay=args.skip_replay, force_replay=args.force_replay)
        complete_run(run_id, meta={"stance": payload["stance"]})
        if email:
            rid = send_email(
                subject="potions: v2b equity-overlay HP — research",
                body=payload["body"],
                html=payload["html"],
                to=args.to,
                attachments=[CHARTS / "dns_bars.png"] if (CHARTS / "dns_bars.png").exists() else None,
            )
            _progress(f"email sent: {rid}")
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: v2b equity-overlay HP FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
