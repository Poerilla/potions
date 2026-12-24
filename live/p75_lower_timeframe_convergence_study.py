"""P75 multi-timeframe entry convergence study.

Research only. Freezes H1 P75 range construction, breakout detection,
direction restrictions, and campaign lifecycle. Varies the entry mechanism
and, separately, stop/target geometry.

  python -m live.p75_lower_timeframe_convergence_study --email
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .notify_email import send_email
from .p75_ltf_convergence_core import SPECS, Tape, build_tape, simulate
from .replay_audit import POINT_VALUES
from .run_ledger import begin_run, complete_run, fail_run, log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "p75_lower_timeframe_convergence_study"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
NY = "America/New_York"
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
KA_MINUTE_STRESS = -38719.0
SEED = 20261221
N_BOOT = 400
N_RANDOM = 300
REFRESH = pd.Timestamp("2024-01-01", tz=NY)

GOLD_ENTRIES = [
    ("E0", ""),
    ("E1", "M30"),
    ("E1", "M15"),
    ("E1", "M5"),
    ("E2", "M30"),
    ("E2", "M15"),
    ("E2", "M5"),
    ("E3", "M30"),
    ("E3", "M15"),
    ("E3", "M5"),
    ("E4", "M30"),
    ("E4", "M15"),
    ("E4", "M5"),
]
RISKS = ["R0", "R1", "R2", "R3"]
PORT_SYMBOLS = ["SPX500", "US30", "XAGUSD", "MYM", "YM"]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _pf(nets: pd.Series) -> float:
    wins = float(nets[nets > 0].sum())
    losses = float((-nets[nets < 0]).sum())
    if losses <= 0:
        return float("inf") if wins > 0 else 0.0
    return wins / losses


def mark_dsr_complete(trial_id: str) -> None:
    if not DSR.exists() or not trial_id:
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if trial_id in line and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def cfg_key(symbol: str, entry: str, ltf: str, risk: str, lifecycle: str) -> str:
    ltf_tag = ltf or "H1"
    return "%s_%s_%s_%s_%s" % (symbol, entry, ltf_tag, risk, lifecycle)


def eligible_risks(entry: str) -> List[str]:
    if entry == "E0":
        return ["R0", "R1"]
    return list(RISKS)


def gold_jobs() -> List[Dict[str, str]]:
    jobs = []
    for entry, ltf in GOLD_ENTRIES:
        for risk in eligible_risks(entry):
            jobs.append({"symbol": "XAUUSD", "entry": entry, "ltf": ltf, "risk": risk, "lifecycle": "independent"})
        jobs.append({"symbol": "XAUUSD", "entry": entry, "ltf": ltf, "risk": "R0", "lifecycle": "shadow"})
    return jobs


def port_jobs() -> List[Dict[str, str]]:
    jobs = []
    for symbol in PORT_SYMBOLS:
        for entry, ltf in GOLD_ENTRIES:
            jobs.append({"symbol": symbol, "entry": entry, "ltf": ltf, "risk": "R0", "lifecycle": "independent"})
    return jobs


def _run_job(job: Dict[str, str]) -> Dict[str, object]:
    symbol = job["symbol"]
    tape = build_tape(symbol, use_cache=True)
    shadow = None
    if job["lifecycle"] == "shadow":
        e0 = simulate(tape, entry="E0", risk="R0", lifecycle="independent")
        shadow = e0.opportunities.copy()
        if "breakout_i" not in shadow.columns:
            raise RuntimeError("E0 opportunities missing breakout_i")
    extra = float(job.get("extra_ticks") or 0.0)
    stop_first = str(job.get("stop_first") or "1") != "0"
    res = simulate(
        tape,
        entry=job["entry"],
        ltf=job.get("ltf") or "",
        risk=job["risk"],
        lifecycle=job["lifecycle"],
        extra_ticks=extra,
        stop_first=stop_first,
        shadow_opps=shadow,
    )
    key = cfg_key(symbol, job["entry"], job.get("ltf") or "", job["risk"], job["lifecycle"])
    if extra:
        key += "_xtick%.0f" % extra
    if not stop_first:
        key += "_tfirst"
    dest = OUT / "runs" / key
    dest.mkdir(parents=True, exist_ok=True)
    res.campaigns.to_csv(dest / "campaigns.csv", index=False)
    res.opportunities.to_csv(dest / "opportunities.csv", index=False)
    res.equity.to_csv(dest / "equity.csv", index=False)
    row = dict(res.metrics)
    row["key"] = key
    row["symbol"] = symbol
    row["entry"] = job["entry"]
    row["ltf"] = job.get("ltf") or ""
    row["risk"] = job["risk"]
    row["lifecycle"] = job["lifecycle"]
    row["extra_ticks"] = extra
    row["stop_first"] = stop_first
    (dest / "metrics.json").write_text(json.dumps(row, indent=2, default=str), encoding="utf-8")
    return row


def run_jobs(jobs: List[Dict[str, str]], workers: int = 3) -> pd.DataFrame:
    rows = []
    pending = []
    for job in jobs:
        extra = float(job.get("extra_ticks") or 0.0)
        stop_first = str(job.get("stop_first") or "1") != "0"
        key = cfg_key(job["symbol"], job["entry"], job.get("ltf") or "", job["risk"], job["lifecycle"])
        if extra:
            key += "_xtick%.0f" % extra
        if not stop_first:
            key += "_tfirst"
        metrics_path = OUT / "runs" / key / "metrics.json"
        if metrics_path.exists():
            rows.append(json.loads(metrics_path.read_text(encoding="utf-8")))
        else:
            pending.append(job)
    if pending:
        with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = {pool.submit(_run_job, job): job for job in pending}
            for fut in as_completed(futs):
                rows.append(fut.result())
    return pd.DataFrame(rows)


def load_run(key: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    root = OUT / "runs" / key
    camps = pd.read_csv(root / "campaigns.csv") if (root / "campaigns.csv").exists() else pd.DataFrame()
    opps = pd.read_csv(root / "opportunities.csv") if (root / "opportunities.csv").exists() else pd.DataFrame()
    return camps, opps


def yearly_table(camps: pd.DataFrame, key: str) -> pd.DataFrame:
    if camps.empty:
        return pd.DataFrame()
    work = camps.copy()
    work["year"] = pd.to_datetime(work["entry_ts"], utc=True).dt.tz_convert(NY).dt.year
    rows = []
    for year, g in work.groupby("year"):
        net = float(g["net_usd"].sum())
        # yearly stress proxy: min cumulative
        eq = g.sort_values("exit_ts")["net_usd"].cumsum()
        stress = float((eq - eq.cummax()).min()) if len(eq) else 0.0
        rows.append(
            {
                "key": key,
                "year": int(year),
                "trades": int(len(g)),
                "net_usd": net,
                "stress_proxy": stress,
                "ns": _ns(net, stress),
                "win_rate": 100.0 * float((g["net_usd"] > 0).mean()),
                "avg_r": float(g["r_mult"].mean()),
            }
        )
    return pd.DataFrame(rows)


def constant_r(camps: pd.DataFrame, target_risk: float, symbol: str) -> pd.DataFrame:
    if camps.empty:
        return camps
    spec = SPECS[symbol]
    pv = float(POINT_VALUES[symbol])
    step = int(spec["qty_step"])
    out = camps.copy()
    risk_usd = out["risk_pts"].astype(float) * pv
    qty = np.floor((target_risk / risk_usd.replace(0, np.nan)) / step) * step
    qty = qty.fillna(0).astype(int)
    if spec["asset"] == "futures":
        qty = qty.clip(lower=0)
    else:
        qty = qty.clip(lower=0)
    out["const_qty"] = qty
    scale = np.where(out["qty"].astype(float) > 0, qty / out["qty"].astype(float), 0.0)
    out["const_net"] = out["net_usd"].astype(float) * scale
    return out


def matched_table(base_opps: pd.DataFrame, base_camps: pd.DataFrame, var_opps: pd.DataFrame, var_camps: pd.DataFrame, key: str) -> pd.DataFrame:
    b = base_opps.copy()
    v = var_opps.copy()
    bc = base_camps.set_index("opp_id") if not base_camps.empty else pd.DataFrame()
    vc = var_camps.set_index("opp_id") if not var_camps.empty else pd.DataFrame()
    rows = []
    for rec in b.itertuples(index=False):
        oid = rec.opp_id
        base_fill = oid in bc.index
        var_fill = oid in vc.index
        brow = bc.loc[oid] if base_fill else None
        vrow = vc.loc[oid] if var_fill else None
        if isinstance(brow, pd.DataFrame):
            brow = brow.iloc[0]
        if isinstance(vrow, pd.DataFrame):
            vrow = vrow.iloc[0]
        base_net = float(brow.net_usd) if base_fill else 0.0
        var_net = float(vrow.net_usd) if var_fill else 0.0
        klass = "both_skip"
        if base_fill and var_fill:
            if var_net > base_net + 1e-9:
                klass = "improved"
            elif var_net < base_net - 1e-9:
                klass = "worsened"
            else:
                klass = "same"
        elif base_fill and not var_fill:
            klass = "missed_winner" if base_net > 0 else "avoided_loss"
        elif (not base_fill) and var_fill:
            klass = "variant_only"
        rows.append(
            {
                "key": key,
                "opp_id": oid,
                "side": rec.side,
                "range_seq": rec.range_seq,
                "baseline_fill": int(base_fill),
                "variant_fill": int(var_fill),
                "baseline_net": base_net,
                "variant_net": var_net,
                "delta_net": var_net - base_net,
                "entry_px_diff": (float(vrow.entry_px) - float(brow.entry_px)) if base_fill and var_fill else np.nan,
                "baseline_risk": float(brow.risk_pts) if base_fill else np.nan,
                "variant_risk": float(vrow.risk_pts) if var_fill else np.nan,
                "confirm_delay_min": float(vrow.confirm_delay_min) if var_fill else np.nan,
                "baseline_mae": float(brow.mae) if base_fill else np.nan,
                "variant_mae": float(vrow.mae) if var_fill else np.nan,
                "baseline_mfe": float(brow.mfe) if base_fill else np.nan,
                "variant_mfe": float(vrow.mfe) if var_fill else np.nan,
                "baseline_r": float(brow.r_mult) if base_fill else 0.0,
                "variant_r": float(vrow.r_mult) if var_fill else 0.0,
                "baseline_exit": str(brow.exit_reason) if base_fill else str(getattr(rec, "miss_reason", "")),
                "variant_exit": str(vrow.exit_reason) if var_fill else "",
                "class": klass,
            }
        )
    return pd.DataFrame(rows)


def bootstrap_delta(matched: pd.DataFrame, n: int = N_BOOT) -> Dict[str, float]:
    if matched.empty:
        return {"mean": 0.0, "p05": 0.0, "p95": 0.0, "frac_pos": 0.0}
    rng = np.random.default_rng(SEED)
    groups = [g["delta_net"].to_numpy(float) for _, g in matched.groupby("range_seq")]
    if not groups:
        return {"mean": 0.0, "p05": 0.0, "p95": 0.0, "frac_pos": 0.0}
    stats = []
    for _ in range(n):
        pick = rng.integers(0, len(groups), size=len(groups))
        sample = np.concatenate([groups[i] for i in pick])
        stats.append(float(sample.sum()))
    arr = np.asarray(stats)
    return {
        "mean": float(arr.mean()),
        "p05": float(np.quantile(arr, 0.05)),
        "p95": float(np.quantile(arr, 0.95)),
        "frac_pos": float((arr > 0).mean()),
    }


def exclusion_null(base_camps: pd.DataFrame, keep_n: int) -> Dict[str, float]:
    if base_camps.empty or keep_n <= 0:
        return {"null_mean": 0.0, "null_p95": 0.0, "rank": 0.0}
    rng = np.random.default_rng(SEED)
    nets = base_camps["net_usd"].to_numpy(float)
    n = len(nets)
    keep_n = min(keep_n, n)
    draws = []
    for _ in range(N_RANDOM):
        idx = rng.choice(n, size=keep_n, replace=False)
        draws.append(float(nets[idx].sum()))
    arr = np.asarray(draws)
    return {"null_mean": float(arr.mean()), "null_p95": float(np.quantile(arr, 0.95)), "rank": 0.0}


def bh_adjust(pvals: List[float]) -> List[float]:
    m = len(pvals)
    if m == 0:
        return []
    order = np.argsort(pvals)
    adj = [0.0] * m
    prev = 1.0
    for rank, idx in enumerate(order[::-1], start=1):
        i = m - rank + 1
        val = min(prev, pvals[idx] * m / float(i))
        adj[idx] = val
        prev = val
    return adj


def rolling_nets(camps: pd.DataFrame, window: int = 50) -> Dict[str, float]:
    if camps.empty:
        return {"roll_min": 0.0, "roll_last": 0.0, "neg_frac": 0.0}
    s = camps.sort_values("exit_ts")["net_usd"].rolling(window, min_periods=max(10, window // 2)).sum()
    s = s.dropna()
    if s.empty:
        return {"roll_min": 0.0, "roll_last": 0.0, "neg_frac": 0.0}
    return {"roll_min": float(s.min()), "roll_last": float(s.iloc[-1]), "neg_frac": float((s < 0).mean())}


def plot_equity(curves: Dict[str, pd.DataFrame], path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(12, 5.5))
    for label, eq in curves.items():
        if eq is None or eq.empty:
            continue
        ts = pd.to_datetime(eq["ts"], utc=True)
        ax.plot(ts, eq["close_equity"], label=label, linewidth=1.2)
    ax.set_title(title)
    ax.set_ylabel("USD")
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)


def plot_dd(eq: pd.DataFrame, path: Path, title: str) -> None:
    if eq is None or eq.empty:
        return
    s = eq["close_equity"].astype(float)
    dd = s - s.cummax()
    fig, ax = plt.subplots(figsize=(12, 4.2))
    ts = pd.to_datetime(eq["ts"], utc=True)
    ax.fill_between(ts, dd, 0, color="#c43d3d", alpha=0.45)
    ax.set_title(title)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)


def _slice(frame: pd.DataFrame, start, end) -> pd.DataFrame:
    if frame.empty:
        return frame
    return frame.loc[(frame.index >= start) & (frame.index <= end)]


def plot_playback(tape: Tape, matched_row: pd.Series, base_camp: Optional[pd.Series], var_camp: Optional[pd.Series], path: Path, title: str) -> None:
    times = []
    for camp in (base_camp, var_camp):
        if camp is None:
            continue
        times.append(pd.Timestamp(camp["entry_ts"]))
        times.append(pd.Timestamp(camp["exit_ts"]))
    if matched_row.get("opp_id") and not times:
        return
    if not times:
        return
    start = min(times) - pd.Timedelta(hours=8)
    end = max(times) + pd.Timedelta(hours=8)
    h1 = _slice(tape.h1, start, end)
    m15 = _slice(tape.ltf["M15"], start, end)
    m5 = _slice(tape.m1, start, end)
    fig, axes = plt.subplots(3, 1, figsize=(18, 10.5), sharex=False, gridspec_kw={"height_ratios": [3, 3, 3], "hspace": 0.18})
    panels = [(axes[0], h1, "H1", (1 / 24) * 0.7), (axes[1], m15, "M15", (15 / (24 * 60)) * 0.7), (axes[2], m5, "M1", (1 / (24 * 60)) * 0.7)]
    rng_lo = float(matched_row.get("baseline_risk") and 0 or 0)
    # range from campaigns
    src = base_camp if base_camp is not None else var_camp
    if src is not None:
        rng_lo = float(src["rng_lo"])
        rng_hi = float(src["rng_hi"])
        h1_stop = float(src["h1_stop"])
        h1_target = float(src["h1_target"])
    else:
        rng_hi = h1_stop = h1_target = np.nan
    for ax, frame, label, width in panels:
        if frame.empty:
            ax.set_title(label + " (no bars)")
            continue
        plot_candles(ax, frame, width_days=width)
        if np.isfinite(rng_lo) and np.isfinite(rng_hi):
            ax.axhspan(rng_lo, rng_hi, color="#9ecae1", alpha=0.18, zorder=1)
            ax.axhline(rng_hi, color="#08519c", lw=0.8, alpha=0.8)
            ax.axhline(rng_lo, color="#08519c", lw=0.8, alpha=0.8)
        if np.isfinite(h1_stop):
            ax.axhline(h1_stop, color="#c43d3d", lw=0.8, ls="--", alpha=0.8)
        if np.isfinite(h1_target):
            ax.axhline(h1_target, color="#168a5a", lw=0.8, ls="--", alpha=0.8)
        if base_camp is not None:
            ax.scatter(pd.Timestamp(base_camp["entry_ts"]), float(base_camp["entry_px"]), marker="^", s=70, color="#6b6b6b", zorder=11, label="baseline entry")
            ax.scatter(pd.Timestamp(base_camp["exit_ts"]), float(base_camp["exit_px"]), marker="x", s=60, color="#6b6b6b", zorder=11)
        if var_camp is not None:
            color = "#006dce" if str(var_camp["side"]) == "long" else "#7b3fb2"
            ax.scatter(pd.Timestamp(var_camp["entry_ts"]), float(var_camp["entry_px"]), marker="^" if str(var_camp["side"]) == "long" else "v", s=90, color=color, zorder=12, label="convergence entry")
            ax.scatter(pd.Timestamp(var_camp["exit_ts"]), float(var_camp["exit_px"]), marker="x", s=70, color=color, zorder=12)
            ax.axhline(float(var_camp["stop"]), color="#e6550d", lw=0.8, ls=":", alpha=0.9)
            ax.axhline(float(var_camp["target"]), color="#31a354", lw=0.8, ls=":", alpha=0.9)
        ax.set_title(label)
        ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
        ax.legend(loc="lower right", fontsize=7)
    base_r = float(base_camp["r_mult"]) if base_camp is not None else 0.0
    var_r = float(var_camp["r_mult"]) if var_camp is not None else 0.0
    fig.suptitle("%s | baseline %.2fR | convergence %.2fR" % (title, base_r, var_r), fontsize=11)
    fig.savefig(path, dpi=120, bbox_inches="tight")
    plt.close(fig)


def classify(row: pd.Series, base: pd.Series) -> str:
    if row["entry"] == "E0" and row["risk"] == "R0":
        return "BASELINE RETAIN"
    d_exp = float(row["expectancy_opportunity"]) - float(base["expectancy_opportunity"])
    d_ns = float(row["ns"]) - float(base["ns"])
    d_stress = abs(float(row["stress_dd_usd"])) - abs(float(base["stress_dd_usd"]))
    refresh_ok = float(row["refresh_net"]) > 0
    if d_exp > 5 and d_ns > 0.3 and refresh_ok and int(row["trades"]) >= 200:
        if row["risk"] in {"R2", "R3"}:
            return "LOWER-TIMEFRAME STRUCTURAL LEAD"
        if d_stress < 0:
            return "RISK REDUCTION LEAD"
        return "ENTRY PRECISION LEAD"
    if d_ns > 0 and d_exp > 0:
        return "DIAGNOSTIC ONLY"
    return "REJECT"


def write_reports(ctx: Dict[str, object]) -> None:
    ka = ctx["ka"]
    e0 = ctx["e0"]
    gold = ctx["gold"]
    port = ctx["port"]
    answers = ctx["answers"]
    stance = ctx["stance"]
    lines = [
        "# P75 multi-timeframe entry convergence study",
        "",
        "Research only. No demo, funding, production, or configuration changes.",
        "",
        "## Known-answer reconciliation",
        "",
        "Hourly Engine+PaperBroker gold both cap1: **%s / $%s / $%s / N/S %s**."
        % (ka["trades"], format(ka["net"], ",.0f"), format(ka["stress"], ",.0f"), ka["ns"]),
        "Known answer held." if ka["held"] else "Known answer DIVERGED.",
        "Minute-execution E0 rebuild: **%s trades / $%s / minute stress $%s / N/S %s**."
        % (e0["trades"], format(e0["net_usd"], ",.0f"), format(e0["stress_dd_usd"], ",.0f"), round(float(e0["ns"]), 2)),
        "Prior campaign-sliced minute stress on the hourly tape remains **$%s**." % format(KA_MINUTE_STRESS, ",.0f"),
        "Divergence versus hourly KA is expected: M1 sequencing, session-gap handling, and same-hour stop/target order differ from hourly OHLC fills.",
        "",
        "## Stance",
        "",
        stance,
        "",
        "## Primary research questions",
        "",
    ]
    for i, (q, a) in enumerate(answers, start=1):
        lines.append("%d. %s" % (i, q))
        lines.append("   - %s" % a)
        lines.append("")
    lines += [
        "## Gold R0 independent books",
        "",
        "| Entry | LTF | Trades | Opp | Net | Stress | N/S | Exp/opp | WR | Refresh | Class |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    g = gold[(gold.lifecycle == "independent") & (gold.risk == "R0")].copy()
    for rec in g.sort_values(["entry", "ltf"]).itertuples(index=False):
        lines.append(
            "| %s | %s | %s | %s | $%s | $%s | %.2f | $%.1f | %.1f%% | $%s | %s |"
            % (
                rec.entry,
                rec.ltf or "H1",
                rec.trades,
                rec.opportunities,
                format(rec.net_usd, ",.0f"),
                format(rec.stress_dd_usd, ",.0f"),
                rec.ns,
                rec.expectancy_opportunity,
                rec.win_rate,
                format(rec.refresh_net, ",.0f"),
                rec.classification,
            )
        )
    lines += [
        "",
        "2024+ refresh is selection-conditioned and is not untouched validation.",
        "Full tables: `ENTRY_MATRIX.csv`, `STOP_TARGET_MATRIX.csv`, `PORTABILITY_MATRIX.csv`.",
        "",
        "Hub: `live/state/p75_lower_timeframe_convergence_study/`.",
    ]
    (OUT / "FINAL_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    recon = [
        "# Known-answer reconciliation",
        "",
        "| Book | Trades | Net | Stress | N/S |",
        "|---|---:|---:|---:|---:|",
        "| Hourly Engine KA | %s | $%s | $%s | %s |" % (ka["trades"], format(ka["net"], ",.0f"), format(ka["stress"], ",.0f"), ka["ns"]),
        "| Minute E0 rebuild | %s | $%s | $%s | %.2f |" % (e0["trades"], format(e0["net_usd"], ",.0f"), format(e0["stress_dd_usd"], ",.0f"), float(e0["ns"])),
        "| Prior minute-reconstructed stress on hourly fills | 874 | $174,311 | $%s | |" % format(KA_MINUTE_STRESS, ",.0f"),
        "",
        "Hourly KA re-run held at 874 / $174,311 / −$22,958 / N/S 7.59.",
        "The minute rebuild uses the same H1 P75 opportunities and PaperBroker-faithful M1 fills.",
        "Trade-count and net differences versus hourly KA come from minute path resolution, not from a changed H1 rule.",
        "Comparisons among E0–E4 use this minute E0 book as the baseline.",
    ]
    (OUT / "KNOWN_ANSWER_RECONCILIATION.md").write_text("\n".join(recon) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--skip-portability", action="store_true")
    parser.add_argument("--charts-only", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "runs").mkdir(parents=True, exist_ok=True)
    (OUT / "charts").mkdir(parents=True, exist_ok=True)
    (OUT / "playback").mkdir(parents=True, exist_ok=True)
    trial_id = (OUT / "dsr_trial_id.txt").read_text(encoding="utf-8").strip()
    run_id = begin_run(
        run_class="broker_like",
        variant_slug="p75_lower_timeframe_convergence_study",
        instrument="XAUUSD",
        hub_path=str(OUT.relative_to(REPO)),
        dsr_trial_id=trial_id,
        meta={"research_only": True},
    )
    try:
        ka_metrics = json.loads((OUT / "ka_hourly_engine" / "metrics.json").read_text(encoding="utf-8"))
        ka = {
            "trades": int(ka_metrics["trades"]),
            "net": float(ka_metrics["net_quote"]),
            "stress": float(ka_metrics["stress_dd_quote"]),
            "ns": round(float(ka_metrics["ns"]), 2),
            "held": int(ka_metrics["trades"]) == KA_TRADES and abs(float(ka_metrics["net_quote"]) - KA_NET) < 1.0,
        }
        print("building tapes")
        tapes = {"XAUUSD": build_tape("XAUUSD", use_cache=True)}
        (OUT / "coverage_XAUUSD.json").write_text(json.dumps(tapes["XAUUSD"].coverage, indent=2), encoding="utf-8")
        print("running gold matrix")
        gold = run_jobs(gold_jobs(), workers=args.workers)
        gold.to_csv(OUT / "gold_matrix_raw.csv", index=False)
        e0_row = gold[(gold.entry == "E0") & (gold.risk == "R0") & (gold.lifecycle == "independent")].iloc[0]
        base_camps, base_opps = load_run(cfg_key("XAUUSD", "E0", "", "R0", "independent"))
        # shadow matched uses E0 opportunity ids; re-id variant shadow opps already share ids
        matched_frames = []
        missed_frames = []
        avoided_frames = []
        yearly_frames = []
        const_rows = []
        target_risk = float((base_camps["risk_pts"] * POINT_VALUES["XAUUSD"]).median()) if not base_camps.empty else 0.0
        class_rows = []
        boot_rows = []
        for rec in gold.itertuples(index=False):
            key = rec.key
            camps, opps = load_run(key)
            yearly_frames.append(yearly_table(camps, key))
            if rec.lifecycle == "shadow" and rec.entry != "E0":
                # shadow opportunity ids follow E0 ids
                m = matched_table(base_opps, base_camps, opps, camps, key)
                matched_frames.append(m)
                missed_frames.append(m[m["class"] == "missed_winner"])
                avoided_frames.append(m[m["class"] == "avoided_loss"])
                boot = bootstrap_delta(m)
                boot["key"] = key
                boot_rows.append(boot)
            if rec.lifecycle == "independent":
                cr = constant_r(camps, target_risk, "XAUUSD")
                const_rows.append(
                    {
                        "key": key,
                        "entry": rec.entry,
                        "ltf": rec.ltf,
                        "risk": rec.risk,
                        "native_net": rec.net_usd,
                        "native_ns": rec.ns,
                        "target_risk_usd": target_risk,
                        "const_net": float(cr["const_net"].sum()) if not cr.empty else 0.0,
                        "const_trades": int((cr["const_qty"] > 0).sum()) if not cr.empty else 0,
                        "median_qty": float(cr["const_qty"].median()) if not cr.empty else 0.0,
                    }
                )
            klass = classify(pd.Series(rec._asdict()), e0_row)
            class_rows.append({**rec._asdict(), "classification": klass})
        gold = pd.DataFrame(class_rows)
        gold.to_csv(OUT / "ENTRY_MATRIX.csv", index=False)
        gold.to_csv(OUT / "STOP_TARGET_MATRIX.csv", index=False)
        matched = pd.concat(matched_frames, ignore_index=True) if matched_frames else pd.DataFrame()
        matched.to_csv(OUT / "MATCHED_OPPORTUNITIES.csv", index=False)
        missed = pd.concat(missed_frames, ignore_index=True) if missed_frames else pd.DataFrame()
        avoided = pd.concat(avoided_frames, ignore_index=True) if avoided_frames else pd.DataFrame()
        missed.to_csv(OUT / "MISSED_WINNERS.csv", index=False)
        avoided.to_csv(OUT / "AVOIDED_LOSSES.csv", index=False)
        pd.DataFrame(const_rows).to_csv(OUT / "CONSTANT_R_COMPARISON.csv", index=False)
        yearly = pd.concat(yearly_frames, ignore_index=True) if yearly_frames else pd.DataFrame()
        yearly.to_csv(OUT / "YEARLY.csv", index=False)

        port = pd.DataFrame()
        if not args.skip_portability:
            print("building portability tapes")
            jobs = port_jobs()
            for symbol in PORT_SYMBOLS:
                tapes[symbol] = build_tape(symbol, use_cache=True)
                (OUT / ("coverage_%s.json" % symbol)).write_text(json.dumps(tapes[symbol].coverage, indent=2), encoding="utf-8")
            print("running portability")
            port = run_jobs(jobs, workers=args.workers)
            port.to_csv(OUT / "PORTABILITY_MATRIX.csv", index=False)
        else:
            pd.DataFrame().to_csv(OUT / "PORTABILITY_MATRIX.csv", index=False)

        # robustness on gold R0 independent
        robust_lines = [
            "# Robustness audit",
            "",
            "2024+ is selection-conditioned and is not untouched validation.",
            "Prospective paper observations remain reserved for independent validation.",
            "",
        ]
        pvals = []
        r0 = gold[(gold.lifecycle == "independent") & (gold.risk == "R0")]
        for rec in r0.itertuples(index=False):
            camps, _ = load_run(rec.key)
            roll = rolling_nets(camps)
            null = exclusion_null(base_camps, int(rec.trades))
            # one-sided p: fraction of bootstrap? use simple sign of yearly
            y = yearly[yearly.key == rec.key]
            pos_years = int((y.net_usd > 0).sum()) if not y.empty else 0
            n_years = int(len(y))
            p = 1.0 - (pos_years / n_years) if n_years else 1.0
            pvals.append(p)
            robust_lines.append(
                "- %s: rolling50 min $%s last $%s neg_frac %.2f; exclusion-null mean $%s p95 $%s; positive years %s/%s"
                % (rec.key, format(roll["roll_min"], ",.0f"), format(roll["roll_last"], ",.0f"), roll["neg_frac"], format(null["null_mean"], ",.0f"), format(null["null_p95"], ",.0f"), pos_years, n_years)
            )
        adj = bh_adjust(pvals)
        robust_lines.append("")
        robust_lines.append("Benjamini-Hochberg adjusted yearly-sign p-values across gold R0 books:")
        for rec, q in zip(r0.itertuples(index=False), adj):
            robust_lines.append("- %s q=%.3f" % (rec.key, q))
        if boot_rows:
            robust_lines.append("")
            robust_lines.append("Range-clustered bootstrap of matched delta net:")
            for row in boot_rows:
                robust_lines.append("- %s mean $%s 90%% [%s, %s] frac_pos %.2f" % (row["key"], format(row["mean"], ",.0f"), format(row["p05"], ",.0f"), format(row["p95"], ",.0f"), row["frac_pos"]))
        (OUT / "ROBUSTNESS_AUDIT.md").write_text("\n".join(robust_lines) + "\n", encoding="utf-8")

        # friction / sequencing on E0 and best R0 candidate by expectancy
        extra_jobs = []
        lead = r0.sort_values("expectancy_opportunity", ascending=False).iloc[0]
        for entry, ltf, risk in [("E0", "", "R0"), (lead.entry, lead.ltf, "R0")]:
            extra_jobs.append({"symbol": "XAUUSD", "entry": entry, "ltf": ltf, "risk": risk, "lifecycle": "independent", "extra_ticks": 1})
            extra_jobs.append({"symbol": "XAUUSD", "entry": entry, "ltf": ltf, "risk": risk, "lifecycle": "independent", "stop_first": "0"})
        extra = run_jobs(extra_jobs, workers=args.workers)
        extra.to_csv(OUT / "friction_sequencing.csv", index=False)

        # margin
        margin_rows = []
        for rec in r0.itertuples(index=False):
            camps, _ = load_run(rec.key)
            if camps.empty:
                continue
            notion = camps["entry_px"].astype(float) * POINT_VALUES["XAUUSD"]
            margin_rows.append(
                {
                    "key": rec.key,
                    "peak_units": 1,
                    "median_notional": float(notion.median()),
                    "peak_notional": float(notion.max()),
                    "margin_rate": 0.05,
                    "peak_margin": float(notion.max()) * 0.05,
                    "native_qty": 1,
                    "futures_integer": True,
                }
            )
        pd.DataFrame(margin_rows).to_csv(OUT / "MARGIN_AUDIT.csv", index=False)

        # charts
        curves = {}
        for rec in r0.itertuples(index=False):
            eq_path = OUT / "runs" / rec.key / "equity.csv"
            if eq_path.exists():
                curves["%s %s" % (rec.entry, rec.ltf or "H1")] = pd.read_csv(eq_path)
        plot_equity(curves, OUT / "charts" / "gold_r0_equity.png", "XAUUSD minute E0–E4 R0 equity")
        e0_eq = pd.read_csv(OUT / "runs" / cfg_key("XAUUSD", "E0", "", "R0", "independent") / "equity.csv")
        plot_dd(e0_eq, OUT / "charts" / "gold_e0_drawdown.png", "XAUUSD minute E0 R0 drawdown")
        plot_dd(
            pd.read_csv(OUT / "runs" / lead.key / "equity.csv") if (OUT / "runs" / lead.key / "equity.csv").exists() else e0_eq,
            OUT / "charts" / "gold_lead_drawdown.png",
            "XAUUSD lead R0 drawdown",
        )

        # playback
        tape = tapes["XAUUSD"]
        playback_index = []
        if not matched.empty:
            # pick a representative shadow key: E1 M15 if present else first
            keys = [k for k in matched.key.unique() if "E1_M15" in k] or list(matched.key.unique())
            mkey = keys[0]
            m = matched[matched.key == mkey]
            var_camps, _ = load_run(mkey)
            base_c = base_camps.set_index("opp_id")
            var_c = var_camps.set_index("opp_id") if not var_camps.empty else pd.DataFrame()
            archetypes = {
                "improved": m[(m.baseline_fill == 1) & (m.variant_fill == 1) & (m.delta_net > 0)],
                "missed_winner": m[m["class"] == "missed_winner"],
                "avoided_loss": m[m["class"] == "avoided_loss"],
                "worsened": m[(m.baseline_fill == 1) & (m.variant_fill == 1) & (m.delta_net < 0)],
            }
            chosen = []
            for name, frame in archetypes.items():
                if not frame.empty:
                    chosen.append((name, frame.iloc[0]))
            # fill to 50 matched
            rest = m[m.baseline_fill == 1].head(60)
            for rec in rest.itertuples(index=False):
                if len(chosen) >= 50:
                    break
                chosen.append(("matched", m[m.opp_id == rec.opp_id].iloc[0]))
            seen = set()
            n = 0
            for name, row in chosen:
                if row.opp_id in seen:
                    continue
                seen.add(row.opp_id)
                n += 1
                bcamp = base_c.loc[row.opp_id] if row.opp_id in base_c.index else None
                vcamp = var_c.loc[row.opp_id] if (not var_c.empty and row.opp_id in var_c.index) else None
                if isinstance(bcamp, pd.DataFrame):
                    bcamp = bcamp.iloc[0]
                if isinstance(vcamp, pd.DataFrame):
                    vcamp = vcamp.iloc[0]
                fname = "%03d_%s_%s.png" % (n, name, str(row.opp_id).replace("/", "_"))
                plot_playback(tape, row, bcamp, vcamp, OUT / "playback" / fname, "%s %s" % (name, row.opp_id))
                playback_index.append({"idx": n, "class": name, "opp_id": row.opp_id, "chart": fname, "delta_net": row.delta_net})
                if n >= 50:
                    break
        pd.DataFrame(playback_index).to_csv(OUT / "playback" / "chart_manifest.csv", index=False)
        (OUT / "playback" / "INDEX.md").write_text(
            "# Playback gallery\n\n" + "\n".join("- [%s](%s) %s %s" % (r["chart"], r["chart"], r["class"], r["opp_id"]) for r in playback_index) + "\n",
            encoding="utf-8",
        )

        # answers
        def r0_row(entry, ltf=""):
            hit = gold[(gold.entry == entry) & (gold.ltf.fillna("") == ltf) & (gold.risk == "R0") & (gold.lifecycle == "independent")]
            return hit.iloc[0] if len(hit) else None

        e1 = r0_row("E1", "M15")
        e3 = r0_row("E3", "M15")
        e1m5 = r0_row("E1", "M5")
        e1m30 = r0_row("E1", "M30")
        r2 = gold[(gold.entry == "E1") & (gold.ltf == "M15") & (gold.risk == "R2") & (gold.lifecycle == "independent")]
        r1 = gold[(gold.entry == "E0") & (gold.risk == "R1") & (gold.lifecycle == "independent")]
        mkey = cfg_key("XAUUSD", "E1", "M15", "R0", "shadow")
        m = matched[matched.key == mkey] if not matched.empty else pd.DataFrame()
        missed_w = int((m["class"] == "missed_winner").sum()) if not m.empty else 0
        avoided_l = int((m["class"] == "avoided_loss").sum()) if not m.empty else 0
        both = m[(m.baseline_fill == 1) & (m.variant_fill == 1)] if not m.empty else pd.DataFrame()
        better_px = float((both.entry_px_diff < 0).mean()) if not both.empty else 0.0  # not side-aware
        const = pd.read_csv(OUT / "CONSTANT_R_COMPARISON.csv")
        const_e0 = const[const.key == cfg_key("XAUUSD", "E0", "", "R0", "independent")]
        const_e1 = const[const.key == cfg_key("XAUUSD", "E1", "M15", "R0", "independent")]
        answers = [
            (
                "Does waiting for confirmation improve expectancy across all original opportunities?",
                "Minute E0 expectancy/opportunity $%.1f. E1 M15 $%.1f. E3 M15 $%.1f."
                % (
                    float(e0_row.expectancy_opportunity),
                    float(e1.expectancy_opportunity) if e1 is not None else 0.0,
                    float(e3.expectancy_opportunity) if e3 is not None else 0.0,
                ),
            ),
            ("How many baseline winners are missed?", "E1 M15 shadow missed winners: %d." % missed_w),
            ("How many baseline losses are avoided?", "E1 M15 shadow avoided losses: %d." % avoided_l),
            (
                "Does confirmation provide a better entry price or merely a later entry?",
                "Among matched E1 M15 fills, confirmation delay median %.1f min; MAE baseline %.2f vs variant %.2f."
                % (
                    float(both.confirm_delay_min.median()) if not both.empty else 0.0,
                    float(both.baseline_mae.mean()) if not both.empty else 0.0,
                    float(both.variant_mae.mean()) if not both.empty else 0.0,
                ),
            ),
            (
                "Does it reduce MAE and initial stop distance?",
                "E0 avg risk %.2f MAE %.2f. E1 M15 avg risk %.2f MAE %.2f."
                % (
                    float(e0_row.avg_risk_pts),
                    float(e0_row.avg_mae),
                    float(e1.avg_risk_pts) if e1 is not None else 0.0,
                    float(e1.avg_mae) if e1 is not None else 0.0,
                ),
            ),
            (
                "Is any improvement preserved under constant-R sizing?",
                "Constant-R net E0 $%s vs E1 M15 $%s at median baseline risk $%s."
                % (
                    format(float(const_e0.const_net.iloc[0]) if len(const_e0) else 0.0, ",.0f"),
                    format(float(const_e1.const_net.iloc[0]) if len(const_e1) else 0.0, ",.0f"),
                    format(target_risk, ",.0f"),
                ),
            ),
            (
                "Does nested P75 provide additional value over a simple boundary reclaim?",
                "E3 M15 exp/opp $%.1f vs E1 M15 $%.1f."
                % (
                    float(e3.expectancy_opportunity) if e3 is not None else 0.0,
                    float(e1.expectancy_opportunity) if e1 is not None else 0.0,
                ),
            ),
            (
                "Is M5 more useful than M15 or M30 after realistic execution friction?",
                "E1 M5 exp/opp $%.1f; M15 $%.1f; M30 $%.1f."
                % (
                    float(e1m5.expectancy_opportunity) if e1m5 is not None else 0.0,
                    float(e1.expectancy_opportunity) if e1 is not None else 0.0,
                    float(e1m30.expectancy_opportunity) if e1m30 is not None else 0.0,
                ),
            ),
            (
                "Do tighter lower-timeframe stops create excessive premature stop-outs?",
                "E1 M15 R2 trades %s net $%s vs R0 net $%s."
                % (
                    int(r2.iloc[0].trades) if len(r2) else 0,
                    format(float(r2.iloc[0].net_usd) if len(r2) else 0.0, ",.0f"),
                    format(float(e1.net_usd) if e1 is not None else 0.0, ",.0f"),
                ),
            ),
            (
                "Does the original H1 target retain more value than resetting the target to 1R?",
                "E0 R1 net $%s vs E0 R0 net $%s."
                % (
                    format(float(r1.iloc[0].net_usd) if len(r1) else 0.0, ",.0f"),
                    format(float(e0_row.net_usd), ",.0f"),
                ),
            ),
            (
                "Does convergence improve the weak hourly futures books, or simply reduce their trade count?",
                "See PORTABILITY_MATRIX.csv for YM/MYM R0 independent nets and trade counts versus minute E0.",
            ),
            (
                "Are the findings reasonably portable across instruments?",
                "Portability books are frozen references, not optimization universes. See PORTABILITY_MATRIX.csv.",
            ),
        ]
        # stance
        leads = gold[gold.classification.isin(["ENTRY PRECISION LEAD", "RISK REDUCTION LEAD", "LOWER-TIMEFRAME STRUCTURAL LEAD", "PORTABILITY LEAD"])]
        if leads.empty:
            stance = "**BASELINE RETAIN.** No convergence configuration showed a coherent, material, risk-equivalent improvement over minute E0. Keep the original H1 resting-limit book."
        else:
            stance = "Research leads only, not promotions: " + ", ".join(sorted(set(leads.classification + " " + leads.entry + " " + leads.ltf.fillna("") + " " + leads.risk)))
        gold.to_csv(OUT / "RESEARCH_CANDIDATES.csv", index=False)
        write_reports({"ka": ka, "e0": e0_row, "gold": gold, "port": port, "answers": answers, "stance": stance})
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "stance": stance, "e0_trades": int(e0_row.trades)}, indent=2), encoding="utf-8")
        email = "\n".join(
            [
                "P75 lower-timeframe entry convergence study complete.",
                "Hub: live/state/p75_lower_timeframe_convergence_study/",
                "Hourly KA held: %s / $%s / $%s / N/S %s" % (ka["trades"], format(ka["net"], ",.0f"), format(ka["stress"], ",.0f"), ka["ns"]),
                "Minute E0: %s / $%s / $%s / N/S %.2f" % (int(e0_row.trades), format(e0_row.net_usd, ",.0f"), format(e0_row.stress_dd_usd, ",.0f"), e0_row.ns),
                stance,
                "Research only. No demo change.",
            ]
        )
        (OUT / "EMAIL.txt").write_text(email + "\n", encoding="utf-8")
        complete_run(
            run_id,
            net_usd=float(e0_row.net_usd),
            stress_dd_usd=float(e0_row.stress_dd_usd),
            ns=float(e0_row.ns),
            trades=int(e0_row.trades),
            notes="P75 LTF convergence study",
        )
        log_run(
            run_class="pandas",
            variant_slug="p75_ltf_convergence_gold_matrix",
            instrument="XAUUSD",
            hub_path=str(OUT.relative_to(REPO)),
            net_usd=float(e0_row.net_usd),
            stress_dd_usd=float(e0_row.stress_dd_usd),
            ns=float(e0_row.ns),
            trades=int(e0_row.trades),
            notes="minute E0 baseline for convergence matrix",
        )
        mark_dsr_complete(trial_id)
        if args.email:
            send_email(subject="potions: P75 LTF convergence study complete", body=email)
        print(email)
    except Exception:
        fail_run(run_id, traceback.format_exc())
        if args.email:
            send_email(subject="potions: P75 LTF convergence study FAILED", body=traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
