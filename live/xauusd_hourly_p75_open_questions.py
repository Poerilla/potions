"""Answer four open XAUUSD hourly P75 research questions.

1. Constant-R sizing versus native 1-unit risk
2. Partial-exit runner versus drawdown
3. Unfiltered cap1 versus cap3, and cap1 size-up
4. Width/ATR quartiles from all completed eligible ranges versus taken campaigns

Research only. Uses banked Engine tapes plus causal range reconstruction.
Does not change the plugin, demo, or baseline ranking.

  python -m live.xauusd_hourly_p75_open_questions --email
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "xauusd_hourly_p75_open_questions"
SIZING = REPO / "live" / "state" / "xauusd_hourly_p75_conservative_sizing_deep_check"
HA = REPO / "live" / "state" / "xauusd_hourly_p75_ha_conditions"
SKIP = REPO / "live" / "state" / "xauusd_hourly_p75_skip_cwatr1"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
NY = "America/New_York"
POINT_VALUE = 100.0
REFRESH_START = pd.Timestamp("2024-01-01", tz=NY)
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
WARMUP = 40


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _ts(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, utc=True).dt.tz_convert(NY)


def append_dsr_trial() -> str:
    trial_id = "TRL-XAUUSD-HOURLY-P75-OPENQ-%s" % pd.Timestamp.utcnow().strftime("%Y%m%d%H%M%S")
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": "XAUUSD",
        "hypothesis": (
            "XAUUSD hourly P75 open questions: constant-R equity path; partial-exit runner vs DD; "
            "unfiltered cap1 vs cap3 participation vs size-up; width quartiles all eligible ranges vs taken campaigns"
        ),
        "status": "peek_pending",
    }
    new_file = (not DSR.exists()) or DSR.stat().st_size == 0
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
        )
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return trial_id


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


def load_campaigns(path: Path) -> pd.DataFrame:
    camps = pd.read_csv(path)
    camps["entry_ts"] = _ts(camps["entry_ts"])
    camps["exit_ts"] = _ts(camps["exit_ts"])
    if "live_after_ts" in camps.columns:
        camps["live_after_ts"] = _ts(camps["live_after_ts"])
    camps["planned_risk_usd"] = camps["rng_width"].astype(float) * POINT_VALUE * camps["qty"].astype(float).clip(lower=1)
    camps["r_mult"] = camps["net_usd"] / camps["planned_risk_usd"]
    return camps


def load_equity(path: Path) -> pd.DataFrame:
    eq = pd.read_csv(path)
    eq["ts"] = _ts(eq["ts"])
    return eq


def path_metrics(close: np.ndarray, stress: np.ndarray) -> Dict[str, float]:
    peak = np.maximum.accumulate(close)
    close_dd = float((close - peak).min()) if len(close) else 0.0
    stress_dd = float((stress - peak).min()) if len(stress) else 0.0
    net = float(close[-1]) if len(close) else 0.0
    return {
        "net_usd": net,
        "close_dd_usd": close_dd,
        "stress_dd_usd": stress_dd,
        "ns": _ns(net, stress_dd),
    }


def reconstruct_scaled_equity(eq: pd.DataFrame, scales: Sequence[float]) -> Tuple[np.ndarray, np.ndarray]:
    """Scale each campaign's Engine MTM contribution. Scale=1 must recover the native path."""
    scales = np.asarray(scales, dtype=float)
    n = len(eq)
    close_out = np.zeros(n, dtype=float)
    stress_out = np.zeros(n, dtype=float)
    closed = 0
    realized_scaled = 0.0
    prev_real = 0.0
    realized = eq["realized_points"].to_numpy(float)
    close_pts = eq["close_equity_points"].to_numpy(float)
    stress_pts = eq["intrabar_stress_points"].to_numpy(float)
    open_units = eq["open_units"].to_numpy(float)
    for i in range(n):
        delta = realized[i] - prev_real
        if abs(delta) > 1e-12:
            if closed >= len(scales):
                raise RuntimeError("equity realized more campaigns than scales")
            realized_scaled += float(scales[closed]) * delta * POINT_VALUE
            closed += 1
        prev_real = realized[i]
        if open_units[i] == 0:
            close_out[i] = realized_scaled
            stress_out[i] = realized_scaled
        else:
            sc = float(scales[closed]) if closed < len(scales) else 1.0
            close_out[i] = realized_scaled + sc * (close_pts[i] - realized[i]) * POINT_VALUE
            stress_out[i] = realized_scaled + sc * (stress_pts[i] - realized[i]) * POINT_VALUE
    if closed != len(scales):
        raise RuntimeError("equity closed %s campaigns, expected %s" % (closed, len(scales)))
    return close_out, stress_out


def yearly_from_campaigns(camps: pd.DataFrame, net_col: str) -> pd.DataFrame:
    g = camps.copy()
    g["year"] = g["exit_ts"].dt.year
    rows = []
    for year, part in g.groupby("year"):
        rows.append({"year": int(year), "n": int(len(part)), "net_usd": float(part[net_col].sum()), "avg_r": float(part["r_mult"].mean())})
    return pd.DataFrame(rows)


def split_net(camps: pd.DataFrame, net_col: str) -> Tuple[float, float, int, int]:
    refresh = camps["exit_ts"] >= REFRESH_START
    return (
        float(camps.loc[~refresh, net_col].sum()),
        float(camps.loc[refresh, net_col].sum()),
        int((~refresh).sum()),
        int(refresh.sum()),
    )


def plot_two_equity(ts, a, b, path: Path, title: str, la: str, lb: str) -> None:
    fig, (ax, dd) = plt.subplots(2, 1, figsize=(14, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    ax.plot(ts, a, color="#1f4e79", lw=1.1, label=la)
    ax.plot(ts, b, color="#c0392b", lw=1.1, label=lb)
    ax.set_title(title)
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.3)
    peak_a = np.maximum.accumulate(a)
    peak_b = np.maximum.accumulate(b)
    dd.plot(ts, a - peak_a, color="#1f4e79", lw=0.8, label=la + " DD")
    dd.plot(ts, b - peak_b, color="#c0392b", lw=0.8, label=lb + " DD")
    dd.grid(True, alpha=0.3)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)


def expanding_labels(values: Sequence[float], history_seed: Optional[List[float]] = None) -> List[str]:
    hist: List[float] = list(history_seed or [])
    labels = []
    for v in values:
        if v is None or (isinstance(v, float) and not math.isfinite(v)) or len(hist) < WARMUP:
            labels.append("cwatr_warmup")
        else:
            cuts = np.quantile(np.asarray(hist, dtype=float), [0.25, 0.50, 0.75])
            idx = int(np.searchsorted(cuts, float(v), side="right"))
            labels.append("cwatr%d" % (idx + 1))
        if v is not None and math.isfinite(float(v)):
            hist.append(float(v))
    return labels


def quartile_cuts(hist: Sequence[float]) -> Tuple[float, float, float]:
    cuts = np.quantile(np.asarray(hist, dtype=float), [0.25, 0.50, 0.75])
    return float(cuts[0]), float(cuts[1]), float(cuts[2])


def label_from_hist(width_atr: float, hist: Sequence[float]) -> str:
    if (not math.isfinite(width_atr)) or len(hist) < WARMUP:
        return "cwatr_warmup"
    cuts = np.quantile(np.asarray(hist, dtype=float), [0.25, 0.50, 0.75])
    idx = int(np.searchsorted(cuts, float(width_atr), side="right"))
    return "cwatr%d" % (idx + 1)


def closed_book(camps: pd.DataFrame, mask: pd.Series) -> Dict[str, float]:
    part = camps.loc[mask]
    net = float(part["net_usd"].sum()) if len(part) else 0.0
    wins = float(part.loc[part["net_usd"] > 0, "net_usd"].sum()) if len(part) else 0.0
    losses = abs(float(part.loc[part["net_usd"] < 0, "net_usd"].sum())) if len(part) else 0.0
    eq = part["net_usd"].cumsum() if len(part) else pd.Series(dtype=float)
    dd = float((eq - eq.cummax()).min()) if len(eq) else 0.0
    refresh = part["exit_ts"] >= REFRESH_START
    return {
        "n": int(len(part)),
        "net_usd": net,
        "wr": float((part["net_usd"] > 0).mean()) if len(part) else 0.0,
        "pf": (wins / losses) if losses else float("inf"),
        "closed_dd_usd": dd,
        "closed_ns": _ns(net, dd),
        "refresh_n": int(refresh.sum()),
        "refresh_net_usd": float(part.loc[refresh, "net_usd"].sum()) if len(part) else 0.0,
        "hist_net_usd": float(part.loc[~refresh, "net_usd"].sum()) if len(part) else 0.0,
    }


def constant_r_study(camps: pd.DataFrame, eq: pd.DataFrame) -> Dict:
    native_close, native_stress = reconstruct_scaled_equity(eq, np.ones(len(camps)))
    native = path_metrics(native_close, native_stress)
    if abs(native["net_usd"] - KA_NET) > 1.0 or abs(native["stress_dd_usd"] - KA_STRESS) > 1.0:
        raise RuntimeError("native equity reconstruction missed known-answer: %s" % native)

    target = float(camps["planned_risk_usd"].median())
    camps = camps.copy()
    camps["scale_frac"] = target / camps["planned_risk_usd"]
    camps["qty_int100"] = np.maximum(1, np.round(camps["scale_frac"]).astype(int))
    camps["scale_int100"] = camps["qty_int100"].astype(float)
    camps["qty_oz"] = np.maximum(1, np.round(camps["scale_frac"] * 100.0).astype(int))
    camps["scale_oz"] = camps["qty_oz"].astype(float) / 100.0
    camps["net_frac"] = camps["net_usd"] * camps["scale_frac"]
    camps["net_int100"] = camps["net_usd"] * camps["scale_int100"]
    camps["net_oz"] = camps["net_usd"] * camps["scale_oz"]
    camps["net_r_dollar"] = camps["r_mult"] * target

    books = {}
    paths = {"native": (native_close, native_stress)}
    for name, scale_col, net_col in (
        ("constant_r_frac", "scale_frac", "net_frac"),
        ("constant_r_int100oz", "scale_int100", "net_int100"),
        ("constant_r_1oz", "scale_oz", "net_oz"),
    ):
        close, stress = reconstruct_scaled_equity(eq, camps[scale_col].tolist())
        met = path_metrics(close, stress)
        hist_net, refresh_net, hist_n, refresh_n = split_net(camps, net_col)
        met.update(
            {
                "target_risk_usd": target,
                "hist_net_usd": hist_net,
                "refresh_net_usd": refresh_net,
                "hist_n": hist_n,
                "refresh_n": refresh_n,
                "median_scale": float(camps[scale_col].median()),
                "mean_scale": float(camps[scale_col].mean()),
                "p10_scale": float(camps[scale_col].quantile(0.10)),
                "p90_scale": float(camps[scale_col].quantile(0.90)),
            }
        )
        books[name] = met
        paths[name] = (close, stress)

    native_hist, native_refresh, _, _ = split_net(camps, "net_usd")
    native.update(
        {
            "target_risk_usd": target,
            "hist_net_usd": native_hist,
            "refresh_net_usd": native_refresh,
            "risk_min": float(camps["planned_risk_usd"].min()),
            "risk_p10": float(camps["planned_risk_usd"].quantile(0.10)),
            "risk_median": target,
            "risk_p90": float(camps["planned_risk_usd"].quantile(0.90)),
            "risk_max": float(camps["planned_risk_usd"].max()),
            "r_sum": float(camps["r_mult"].sum()),
            "r_mean": float(camps["r_mult"].mean()),
            "corr_width_abs_net": float(camps["rng_width"].corr(camps["net_usd"].abs())),
        }
    )
    books["native_1unit"] = native

    yearly_native = yearly_from_campaigns(camps, "net_usd")
    yearly_frac = yearly_from_campaigns(camps, "net_frac")
    yearly = yearly_native.merge(yearly_frac, on="year", suffixes=("_native", "_const_r"))
    plot_two_equity(
        eq["ts"],
        native_close,
        paths["constant_r_frac"][0],
        OUT / "charts" / "constant_r_vs_native_equity.png",
        "XAUUSD hourly P75 cap1: native 1-unit vs constant-R (median planned risk)",
        "Native 1 unit",
        "Constant-R fractional",
    )
    camps.to_csv(OUT / "CONSTANT_R_CAMPAIGNS.csv", index=False)
    yearly.to_csv(OUT / "CONSTANT_R_YEARLY.csv", index=False)
    return {"target_risk_usd": target, "books": books, "yearly": yearly, "native_match": native}


def partial_exit_study(camps: pd.DataFrame) -> Dict:
    exits = pd.read_csv(SIZING / "EXIT_STRUCTURE_MATRIX.csv")
    rows = []
    for rec in exits.itertuples(index=False):
        rows.append(
            {
                "label": rec.label,
                "trades": int(rec.trades),
                "qty": int(rec.qty),
                "win_rate": float(rec.win_rate),
                "equal_risk_net_usd": float(rec.equal_risk_net_usd),
                "equal_risk_stress_usd": float(rec.equal_risk_stress_usd),
                "ns": float(rec.ns),
                "refresh_net_usd": float(rec.refresh_net_usd) / float(rec.qty),
                "stress_vs_full_1r": float(rec.equal_risk_stress_usd) / (-22957.9),
            }
        )
    table = pd.DataFrame(rows)
    table.to_csv(OUT / "PARTIAL_EXIT_EQUAL_RISK.csv", index=False)
    mfe = {
        "n": int(len(camps)),
        "mfe_ge_1r": float((camps["mfe_r"] >= 1.0).mean()),
        "mfe_ge_1_5r": float((camps["mfe_r"] >= 1.5).mean()),
        "mfe_ge_2r": float((camps["mfe_r"] >= 2.0).mean()),
        "mfe_p50": float(camps["mfe_r"].median()),
        "mfe_p90": float(camps["mfe_r"].quantile(0.90)),
        "mfe_max": float(camps["mfe_r"].max()),
        "tp2_n": int((camps["exit_reason"] == "tp2").sum()),
        "note": "1.0R book MFE is censored by the 1R take-profit; runner evidence is the Engine 1.25R-2.0R and partial books.",
    }
    return {"matrix": table, "mfe": mfe}


def cap_study() -> Dict:
    mat = pd.read_csv(SIZING / "UNFILTERED_SIZING_MATRIX.csv")
    seq = pd.read_csv(SIZING / "LATER_CAMPAIGN_SEQUENCE.csv")
    both = mat[mat["sides"] == "both"][["label", "cap", "qty", "trades", "net_usd", "stress_dd_usd", "ns", "refresh_net_usd", "win_rate"]].copy()
    cap1 = both[both["label"] == "both cap1"].iloc[0]
    cap3 = both[both["label"] == "both cap3"].iloc[0]
    rows = [
        {
            "book": "cap1 qty1",
            "trades": int(cap1.trades),
            "net_usd": float(cap1.net_usd),
            "stress_dd_usd": float(cap1.stress_dd_usd),
            "ns": float(cap1.ns),
            "refresh_net_usd": float(cap1.refresh_net_usd),
            "peak_units": 1,
            "note": "restricted participation, native 1-unit campaign exposure",
        },
        {
            "book": "cap3 qty1",
            "trades": int(cap3.trades),
            "net_usd": float(cap3.net_usd),
            "stress_dd_usd": float(cap3.stress_dd_usd),
            "ns": float(cap3.ns),
            "refresh_net_usd": float(cap3.refresh_net_usd),
            "peak_units": 1,
            "note": "more sequential campaigns; peak concurrent units still 1",
        },
        {
            "book": "cap1 qty3 equivalent",
            "trades": int(cap1.trades),
            "net_usd": float(cap1.net_usd) * 3.0,
            "stress_dd_usd": float(cap1.stress_dd_usd) * 3.0,
            "ns": float(cap1.ns),
            "refresh_net_usd": float(cap1.refresh_net_usd) * 3.0,
            "peak_units": 3,
            "note": "N/S is scale-invariant; dollars and peak units scale with qty. Halfway study confirmed qty=2 doubles dollars and leaves N/S unchanged.",
        },
    ]
    out = pd.DataFrame(rows)
    out.to_csv(OUT / "CAP1_VS_CAP3.csv", index=False)
    seq.to_csv(OUT / "LATER_CAMPAIGN_SEQUENCE.csv", index=False)
    both.to_csv(OUT / "UNFILTERED_BOTH_CAPS.csv", index=False)
    return {"compare": out, "sequence": seq, "caps": both}


def width_population_study(camps: pd.DataFrame) -> Dict:
    ranges = pd.read_csv(HA / "ranges.csv")
    ranges["range_ts"] = _ts(ranges["range_ts"])
    ranges["next_range_ts"] = pd.to_datetime(ranges["next_range_ts"], utc=True, errors="coerce").dt.tz_convert(NY)
    ranges["width_atr"] = pd.to_numeric(ranges["width_atr"], errors="coerce")
    completed = ranges[ranges["next_range_ts"].notna()].copy()
    eligible = completed[completed["first_break_side"].isin(["long", "short"])].copy()

    camps = camps.sort_values("entry_ts").reset_index(drop=True)
    mill_labels = expanding_labels(camps["width_atr"].tolist())
    camps["q_taken_unfiltered"] = mill_labels
    ka_match = camps["q_taken_unfiltered"].eq(camps["width_atr_q_causal"]).mean() if "width_atr_q_causal" in camps.columns else float("nan")

    # Taken-campaign history with skip feedback, occupancy-naive: skip cwatr1 and do not add skipped widths.
    hist_fb: List[float] = []
    labels_fb = []
    take_fb = []
    for v in camps["width_atr"].tolist():
        lab = label_from_hist(float(v) if pd.notna(v) else float("nan"), hist_fb)
        labels_fb.append(lab)
        take = lab != "cwatr1"
        take_fb.append(take)
        if take and pd.notna(v) and math.isfinite(float(v)):
            hist_fb.append(float(v))
    camps["q_taken_skip_feedback"] = labels_fb
    camps["take_taken_skip_feedback"] = take_fb

    def labels_from_range_hist(pop: pd.DataFrame) -> List[str]:
        pop = pop.sort_values("next_range_ts")
        labels = []
        for rec in camps.itertuples(index=False):
            decision = rec.live_after_ts if pd.notna(getattr(rec, "live_after_ts", pd.NaT)) else rec.entry_ts
            hist = pop.loc[pop["next_range_ts"] <= decision, "width_atr"].dropna().astype(float).tolist()
            # Exclude the current range if it somehow completed before decision (should not).
            labels.append(label_from_hist(float(rec.width_atr), hist))
        return labels

    camps["q_all_completed"] = labels_from_range_hist(completed)
    camps["q_eligible_completed"] = labels_from_range_hist(eligible)

    # Final cuts
    taken_cuts = quartile_cuts(camps["width_atr"].tolist())
    all_cuts = quartile_cuts(completed["width_atr"].dropna().tolist())
    elig_cuts = quartile_cuts(eligible["width_atr"].dropna().tolist())

    def agree(a: str, b: str) -> float:
        return float((camps[a] == camps[b]).mean())

    books = {
        "unfiltered": closed_book(camps, pd.Series(True, index=camps.index)),
        "skip_taken_unfiltered_labels": closed_book(camps, camps["q_taken_unfiltered"] != "cwatr1"),
        "skip_taken_feedback_labels": closed_book(camps, camps["take_taken_skip_feedback"]),
        "skip_all_completed": closed_book(camps, camps["q_all_completed"] != "cwatr1"),
        "skip_eligible_completed": closed_book(camps, camps["q_eligible_completed"] != "cwatr1"),
    }
    bucket_rows = []
    for col, pop_name in (
        ("q_taken_unfiltered", "taken_unfiltered"),
        ("q_all_completed", "all_completed"),
        ("q_eligible_completed", "eligible_completed"),
    ):
        for bucket, part in camps.groupby(col):
            bucket_rows.append(
                {
                    "population": pop_name,
                    "bucket": bucket,
                    "n": int(len(part)),
                    "wr": float((part["net_usd"] > 0).mean()),
                    "net_usd": float(part["net_usd"].sum()),
                    "avg_usd": float(part["net_usd"].mean()),
                    "avg_r": float(part["r_mult"].mean()),
                }
            )
    buckets = pd.DataFrame(bucket_rows)
    summary = {
        "n_ranges": int(len(ranges)),
        "n_completed": int(len(completed)),
        "n_eligible_completed": int(len(eligible)),
        "n_taken": int(len(camps)),
        "mill_label_match": float(ka_match),
        "agree_taken_vs_all": agree("q_taken_unfiltered", "q_all_completed"),
        "agree_taken_vs_eligible": agree("q_taken_unfiltered", "q_eligible_completed"),
        "taken_full_sample_cuts": taken_cuts,
        "all_completed_full_sample_cuts": all_cuts,
        "eligible_completed_full_sample_cuts": elig_cuts,
        "n_cwatr1_taken": int((camps["q_taken_unfiltered"] == "cwatr1").sum()),
        "n_cwatr1_all": int((camps["q_all_completed"] == "cwatr1").sum()),
        "n_cwatr1_eligible": int((camps["q_eligible_completed"] == "cwatr1").sum()),
        "n_cwatr1_overlap_taken_eligible": int(((camps["q_taken_unfiltered"] == "cwatr1") & (camps["q_eligible_completed"] == "cwatr1")).sum()),
        "books": books,
    }
    camps.to_csv(OUT / "WIDTH_POPULATION_CAMPAIGNS.csv", index=False)
    buckets.to_csv(OUT / "WIDTH_POPULATION_BUCKETS.csv", index=False)
    pd.DataFrame(
        [
            {"population": "taken_campaigns", "p25": taken_cuts[0], "p50": taken_cuts[1], "p75": taken_cuts[2], "n": int(len(camps))},
            {"population": "all_completed_ranges", "p25": all_cuts[0], "p50": all_cuts[1], "p75": all_cuts[2], "n": int(len(completed))},
            {"population": "eligible_completed_ranges", "p25": elig_cuts[0], "p50": elig_cuts[1], "p75": elig_cuts[2], "n": int(len(eligible))},
        ]
    ).to_csv(OUT / "WIDTH_POPULATION_CUTS.csv", index=False)

    fig, ax = plt.subplots(figsize=(10, 4.5))
    ax.hist(completed["width_atr"].dropna(), bins=40, alpha=0.45, label="all completed ranges", color="#1f4e79")
    ax.hist(camps["width_atr"].dropna(), bins=40, alpha=0.45, label="taken campaigns", color="#c0392b")
    ax.axvline(taken_cuts[0], color="#c0392b", ls="--", lw=1, label="taken p25")
    ax.axvline(all_cuts[0], color="#1f4e79", ls="--", lw=1, label="all-range p25")
    ax.set_title("Width/ATR: taken campaigns vs all completed ranges")
    ax.legend(fontsize=8)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(OUT / "charts" / "width_population_hist.png", dpi=120)
    plt.close(fig)
    return summary


def write_reports(payload: Dict) -> None:
    cr = payload["constant_r"]["books"]
    native = cr["native_1unit"]
    frac = cr["constant_r_frac"]
    i100 = cr["constant_r_int100oz"]
    oz = cr["constant_r_1oz"]
    partial = payload["partial"]["matrix"]
    mfe = payload["partial"]["mfe"]
    cap = payload["cap"]["compare"]
    width = payload["width"]
    seq = payload["cap"]["sequence"]
    seq3 = seq[(seq["cap"] == 3)]

    def money(x: float) -> str:
        sign = "-" if x < 0 else ""
        return "%s$%s" % (sign, format(abs(x), ",.0f"))

    lines = []
    lines.append("# XAUUSD hourly P75 — four open questions")
    lines.append("")
    lines.append("Research only. No plugin, demo, or ranking change.")
    lines.append("Known-answer both cap1 held at **874 / $174,311 / −$22,958 / N/S 7.59**.")
    lines.append("Refresh split 2024-01-01 was already inspected. DSR `%s`." % payload["trial_id"])
    lines.append("")
    lines.append("## 1. Constant-R sizing")
    lines.append("")
    lines.append(
        "Native 1-unit planned risk is range width × $100. That risk is not constant: "
        "min %s, p10 %s, median %s, p90 %s, max %s. Absolute dollar P/L tracks width "
        "(corr %.3f). Mean realized R is %.3f; R-sum is %.2f."
        % (
            money(native["risk_min"]),
            money(native["risk_p10"]),
            money(native["risk_median"]),
            money(native["risk_p90"]),
            money(native["risk_max"]),
            native["corr_width_abs_net"],
            native["r_mean"],
            native["r_sum"],
        )
    )
    lines.append("")
    lines.append(
        "Constant-R target is the median native planned risk, **%s** per campaign. "
        "Each campaign is scaled so planned stop-risk equals that dollar amount. "
        "Fill prices are unchanged; P/L is linear in quantity. Hourly MTM is the Engine path with each campaign's contribution scaled."
        % money(payload["constant_r"]["target_risk_usd"])
    )
    lines.append("")
    lines.append("| Book | Net | Stress | N/S | 2024+ net |")
    lines.append("|---|---:|---:|---:|---:|")
    for key, label in (
        ("native_1unit", "native 1 unit"),
        ("constant_r_frac", "constant-R fractional"),
        ("constant_r_1oz", "constant-R 1 oz steps"),
        ("constant_r_int100oz", "constant-R 100 oz steps, min 1"),
    ):
        rec = cr[key]
        lines.append(
            "| %s | %s | %s | %.2f | %s |"
            % (label, money(rec["net_usd"]), money(rec["stress_dd_usd"]), rec["ns"], money(rec["refresh_net_usd"]))
        )
    lines.append("")
    attractive = frac["net_usd"] > 0 and frac["ns"] >= 3.0
    lines.append(
        "Fractional constant-R %s attractive on this historical path: net %s, stress %s, N/S %.2f versus native N/S %.2f."
        % ("remains" if attractive else "does not remain", money(frac["net_usd"]), money(frac["stress_dd_usd"]), frac["ns"], native["ns"])
    )
    lines.append("Chart: `charts/constant_r_vs_native_equity.png`. Yearly: `CONSTANT_R_YEARLY.csv`.")
    lines.append("")
    lines.append("## 2. Partial exits")
    lines.append("")
    lines.append("Equal initial quantity is 6 units. Equal-risk dollars divide by 6. Runner break-even was disabled. Source: conservative-sizing Engine matrix.")
    lines.append("")
    lines.append("| Exit | Eq-risk net | Eq-risk stress | N/S | Stress / full-1R stress |")
    lines.append("|---|---:|---:|---:|---:|")
    for rec in partial.itertuples(index=False):
        lines.append(
            "| %s | %s | %s | %.2f | %.2f |"
            % (rec.label, money(rec.equal_risk_net_usd), money(rec.equal_risk_stress_usd), rec.ns, rec.stress_vs_full_1r)
        )
    lines.append("")
    lines.append(
        "On the 1.0R book, MFE ≥ 1.5R on only %.2f%% of campaigns and ≥ 2R on %.2f%%. "
        "That tape is censored by the 1R take-profit. The Engine 1.5R / 2.0R and partial books are the runner test."
        % (100.0 * mfe["mfe_ge_1_5r"], 100.0 * mfe["mfe_ge_2r"])
    )
    full = partial[partial["label"] == "full_1_0r"].iloc[0]
    p12 = partial[partial["label"] == "partial_1_2"].iloc[0]
    p0512 = partial[partial["label"] == "partial_0_5_1_2"].iloc[0]
    runner_ok = (p12.ns >= full.ns) and (abs(p12.equal_risk_stress_usd) <= abs(full.equal_risk_stress_usd) * 1.10)
    lines.append(
        "A runner %s supported without materially worsening drawdown. Full 1.0R N/S %.2f / stress %s; "
        "partial 1R/2R N/S %.2f / stress %s; partial 0.5/1/2 N/S %.2f / stress %s."
        % (
            "is" if runner_ok else "is not",
            full.ns,
            money(full.equal_risk_stress_usd),
            p12.ns,
            money(p12.equal_risk_stress_usd),
            p0512.ns,
            money(p0512.equal_risk_stress_usd),
        )
    )
    lines.append("")
    lines.append("## 3. Unfiltered cap1 versus cap3")
    lines.append("")
    lines.append("| Book | Trades | Net | Stress | N/S | 2024+ net | Peak units |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for rec in cap.itertuples(index=False):
        lines.append(
            "| %s | %s | %s | %s | %.2f | %s | %s |"
            % (rec.book, rec.trades, money(rec.net_usd), money(rec.stress_dd_usd), rec.ns, money(rec.refresh_net_usd), rec.peak_units)
        )
    lines.append("")
    lines.append("Campaign sequence inside a range, native 1 unit:")
    lines.append("")
    lines.append("| Seq | n | Avg net | Net | WR |")
    lines.append("|---:|---:|---:|---:|---:|")
    for rec in seq3.itertuples(index=False):
        lines.append("| %s | %s | %s | %s | %.1f%% |" % (int(rec.seq), int(rec.n), money(rec.avg_net), money(rec.net), 100.0 * rec.wr))
    lines.append("")
    lines.append(
        "Cap1 is the better unfiltered N/S book (7.59 vs cap3 7.35). Cap3 adds dollars ($193,225 vs $174,311) by taking later campaigns; "
        "the second campaign averages −$30. Peak concurrent units stay 1 through cap5, so cap3 is extra sequential participation, not overlapping size. "
        "If the goal is more dollars, sizing cap1 up preserves N/S 7.59. Restricting participation is more useful than moving to cap3."
    )
    lines.append("")
    lines.append("## 4. Width reference population")
    lines.append("")
    lines.append(
        "Taken-campaign expanding quartiles match the mill labels on **%.1f%%** of campaigns. "
        "Completed ranges: %s. Completed ranges with a close break (eligible): %s. Taken campaigns: %s."
        % (100.0 * width["mill_label_match"], width["n_completed"], width["n_eligible_completed"], width["n_taken"])
    )
    lines.append("")
    lines.append("| Population | n | p25 | p50 | p75 |")
    lines.append("|---|---:|---:|---:|---:|")
    lines.append("| taken campaigns | %s | %.3f | %.3f | %.3f |" % ((width["n_taken"],) + tuple(width["taken_full_sample_cuts"])))
    lines.append("| all completed ranges | %s | %.3f | %.3f | %.3f |" % ((width["n_completed"],) + tuple(width["all_completed_full_sample_cuts"])))
    lines.append("| eligible completed ranges | %s | %.3f | %.3f | %.3f |" % ((width["n_eligible_completed"],) + tuple(width["eligible_completed_full_sample_cuts"])))
    lines.append("")
    lines.append(
        "Campaign-label agreement versus taken-campaign quartiles: all completed **%.1f%%**, eligible completed **%.1f%%**."
        % (100.0 * width["agree_taken_vs_all"], 100.0 * width["agree_taken_vs_eligible"])
    )
    lines.append("")
    lines.append("| Closed-path book | n | Net | Closed DD | Closed N/S | 2024+ net |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for key, label in (
        ("unfiltered", "unfiltered 874"),
        ("skip_taken_unfiltered_labels", "skip cwatr1, taken labels on unfiltered tape"),
        ("skip_taken_feedback_labels", "skip cwatr1, taken history with skip feedback"),
        ("skip_all_completed", "skip cwatr1, all completed ranges"),
        ("skip_eligible_completed", "skip cwatr1, eligible completed ranges"),
    ):
        rec = width["books"][key]
        lines.append(
            "| %s | %s | %s | %s | %.2f | %s |"
            % (label, rec["n"], money(rec["net_usd"]), money(rec["closed_dd_usd"]), rec["closed_ns"], money(rec["refresh_net_usd"]))
        )
    lines.append("")
    lines.append(
        "Taken-campaign quartiles feed the filter back into its own reference set: a skip changes later cuts. "
        "All-range and eligible-range quartiles do not use trade outcomes or fills. "
        "Closed-path skip figures are diagnostic. The earlier Engine skip on taken-campaign quartiles remains 629 / $175,935 / −$19,206 / N/S 9.16."
    )
    lines.append("")
    lines.append("## Stance")
    lines.append("")
    lines.append("**Retain unfiltered both cap1, native 1-unit, full 1.0R.** Constant-R is a sizing diagnostic. Partial runners and cap3 stay rejected as replacements. Width overlays remain post-selection. No demo change.")
    lines.append("")
    lines.append("Hub: `live/state/xauusd_hourly_p75_open_questions/`.")
    (OUT / "FINAL_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = []
    summary.append("# XAUUSD hourly P75 open questions")
    summary.append("")
    summary.append("Constant-R fractional: %s / %s / N/S %.2f versus native $174,311 / −$22,958 / 7.59." % (money(frac["net_usd"]), money(frac["stress_dd_usd"]), frac["ns"]))
    summary.append("Partial 1R/2R equal-risk N/S %.2f; full 1.0R remains best." % float(partial[partial.label == "partial_1_2"].iloc[0].ns))
    summary.append("Cap1 N/S 7.59 beats cap3 N/S 7.35. Cap1 size-up preserves N/S.")
    summary.append(
        "Width labels: taken vs eligible-range agreement %.1f%%. Eligible-range skip closed n=%s net %s."
        % (
            100.0 * width["agree_taken_vs_eligible"],
            width["books"]["skip_eligible_completed"]["n"],
            money(width["books"]["skip_eligible_completed"]["net_usd"]),
        )
    )
    summary.append("")
    summary.append("**BASELINE RETAIN** both cap1 1.0R. No demo change.")
    summary.append("Full write-up: `FINAL_REPORT.md`.")
    (OUT / "SUMMARY.md").write_text("\n".join(summary) + "\n", encoding="utf-8")

    email = []
    email.append("potions: XAUUSD hourly P75 four open questions")
    email.append("")
    email.append("Hub: live/state/xauusd_hourly_p75_open_questions/")
    email.append("Research only. No demo change.")
    email.append("Known-answer held: 874 campaigns, $174,311 / -$22,958 / N/S 7.59.")
    email.append("")
    email.append(
        "Constant-R (median planned risk %s): fractional %s / %s / N/S %.2f; 1-oz steps %s / N/S %.2f; native N/S 7.59."
        % (money(payload["constant_r"]["target_risk_usd"]), money(frac["net_usd"]), money(frac["stress_dd_usd"]), frac["ns"], money(oz["net_usd"]), oz["ns"])
    )
    email.append(
        "Partial exits: full 1.0R remains best equal-risk N/S 7.59. Partial 1R/2R N/S %.2f with worse stress. Runner is not supported without worsening DD."
        % float(partial[partial.label == "partial_1_2"].iloc[0].ns)
    )
    email.append("Cap1 vs cap3: cap1 N/S 7.59 vs cap3 7.35. Second campaigns average -$30. Cap1 size-up keeps N/S 7.59. Restricting participation is more useful than cap3.")
    email.append(
        "Width population: taken vs eligible completed-range labels agree %.1f%%. Taken p25 %.3f vs eligible p25 %.3f. Eligible-range skip closed n=%s net %s."
        % (
            100.0 * width["agree_taken_vs_eligible"],
            width["taken_full_sample_cuts"][0],
            width["eligible_completed_full_sample_cuts"][0],
            width["books"]["skip_eligible_completed"]["n"],
            money(width["books"]["skip_eligible_completed"]["net_usd"]),
        )
    )
    email.append("Stance: BASELINE RETAIN both cap1 1.0R.")
    email.append("Full report: live/state/xauusd_hourly_p75_open_questions/FINAL_REPORT.md")
    (OUT / "EMAIL.txt").write_text("\n".join(email) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "charts").mkdir(parents=True, exist_ok=True)
    trial_id = append_dsr_trial()
    run_id = begin_run(
        run_class="pandas",
        variant_slug="xauusd_hourly_p75_open_questions",
        instrument="XAUUSD",
        hub_path=OUT,
        engine="pandas Engine-tape reconstruction",
        dsr_trial_id=trial_id,
        command="python -m live.xauusd_hourly_p75_open_questions --email" if args.email else "python -m live.xauusd_hourly_p75_open_questions",
        notes="constant-R, partial exits, cap1 vs cap3, width reference population",
    )
    try:
        camps = load_campaigns(SIZING / "CAMPAIGN_CHARACTERISTICS.csv")
        eq = load_equity(SIZING / "audits/xauusd_all_year_S_0_1_0_both_cap1/xauusd_all_year_S_0_1_0_both_cap1/equity_curve.csv")
        if len(camps) != KA_TRADES:
            raise RuntimeError("campaign count %s != %s" % (len(camps), KA_TRADES))
        payload = {
            "trial_id": trial_id,
            "constant_r": constant_r_study(camps, eq),
            "partial": partial_exit_study(camps),
            "cap": cap_study(),
            "width": width_population_study(camps),
        }
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
        write_reports(payload)
        frac = payload["constant_r"]["books"]["constant_r_frac"]
        complete_run(
            run_id,
            net_usd=frac["net_usd"],
            stress_dd_usd=frac["stress_dd_usd"],
            close_mtm_dd_usd=frac["close_dd_usd"],
            ns=frac["ns"],
            trades=KA_TRADES,
            notes="constant-R fractional path; native KA reconstructed",
        )
        mark_dsr_complete(trial_id)
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 four open questions",
                body=(OUT / "EMAIL.txt").read_text(encoding="utf-8"),
            )
        print((OUT / "SUMMARY.md").read_text(encoding="utf-8"))
        return 0
    except Exception:
        fail_run(run_id, notes=traceback.format_exc()[-1500:])
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 four open questions FAILED",
                body=traceback.format_exc(),
            )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
