"""Combine three CFD sleeves, then resize so max stress DD ≈ 75% of capital.

Base sleeve weights (each was sized so $50k capital = 1.5 × sleeve max MTM DD):

- NAS100 v2b normal-width ``S_1_1_1`` ×8.9306
- US30 monthly ORB OCO ``oco_S_1_1_1`` ×1.4930
- US30 Monday OR fib70 continuation ×4.8625

On the overlap where all three tapes are live, dollar P&L is uniformly
rescaled so combined max MTM stress DD = 75% of the $150k book capital.
Combined MTM DD sums same-day sleeve stress marks (conservative).

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.three_sleeve_cap50k_basket --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live.notify_email import send_email
from live.run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/three_sleeve_basket_dd75"
CAPITAL_PER_SLEEVE = 50_000.0
N_SLEEVES = 3
CAPITAL_USD = CAPITAL_PER_SLEEVE * N_SLEEVES
# Prior per-sleeve rule was capital = 1.5 × max MTM DD (~67% DD).
# Combined book is resized so max stress DD / capital ≈ 75%.
TARGET_STRESS_DD_FRAC = 0.75
BASE_HUB = REPO / "live/state/three_sleeve_cap50k_basket"

SLEEVES = {
    "nas100_v2b": {
        "label": "NAS100 v2b normal-width",
        "hub": REPO / "live/state/nas100_v2b_normal_width_cap50k_1p5x_mtmdd",
        "color": "#1f4e79",
        "campaigns_full": 1008,
        "wr_full": 0.5308,
    },
    "us30_monthly_oco": {
        "label": "US30 monthly ORB OCO",
        "hub": REPO / "live/state/us30_monthly_orb_oco_cap50k_1p5x_mtmdd",
        "color": "#c45c26",
        "campaigns_full": 158,
        "wr_full": 0.6203,
    },
    "us30_monday_fib70": {
        "label": "US30 Monday OR fib70 cont",
        "hub": REPO / "live/state/us30_monday_fib70_cont_cap50k_1p5x_mtmdd",
        "color": "#2e7d4f",
        "campaigns_full": 744,
        "wr_full": 0.3118,
    },
}


def _load_daily(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    # Daily hubs stamp session dates as UTC midnight; keep the calendar date.
    df["day"] = pd.to_datetime(df["ts"], utc=True).dt.tz_localize(None).dt.normalize()
    df = df.sort_values("day").drop_duplicates("day", keep="last").set_index("day")
    for col in (
        "realized_usd",
        "open_units",
        "close_equity_usd",
        "intrabar_stress_equity_usd",
        "close_dd_usd",
        "intrabar_stress_dd_usd",
    ):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _align(df: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    first, last = df.index.min(), df.index.max()
    out = pd.DataFrame(index=calendar)
    for col in ("realized_usd", "close_equity_usd", "intrabar_stress_equity_usd"):
        s = df[col].reindex(calendar).ffill()
        s.loc[s.index < first] = 0.0
        out[col] = s
    units = df["open_units"].reindex(calendar)
    # Carry last known open units across missing session days, then flatten after tape end.
    units = units.ffill().fillna(0.0)
    units.loc[units.index > last] = 0.0
    out["open_units"] = units
    out["live"] = (out.index >= first) & (out.index <= last)
    return out


def _rebase_value(series: pd.Series, start: pd.Timestamp) -> float:
    prev = series.loc[series.index < start]
    if prev.empty:
        return 0.0
    return float(prev.iloc[-1])


def _combine(
    aligned: Dict[str, pd.DataFrame],
    start: pd.Timestamp,
    end: pd.Timestamp,
    sleeve_ids: Iterable[str],
) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame]]:
    ids = list(sleeve_ids)
    idx = aligned[ids[0]].index
    idx = idx[(idx >= start) & (idx <= end)]
    parts: Dict[str, pd.DataFrame] = {}
    for sid in ids:
        src = aligned[sid]
        sub = src.loc[idx].copy()
        base_close = _rebase_value(src["close_equity_usd"], start)
        base_real = _rebase_value(src["realized_usd"], start)
        base_stress = _rebase_value(src["intrabar_stress_equity_usd"], start)
        sub["close_equity_usd"] = sub["close_equity_usd"] - base_close
        sub["realized_usd"] = sub["realized_usd"] - base_real
        sub["intrabar_stress_equity_usd"] = sub["intrabar_stress_equity_usd"] - base_stress
        parts[sid] = sub

    comb = pd.DataFrame(index=idx)
    for col in ("realized_usd", "close_equity_usd", "intrabar_stress_equity_usd", "open_units"):
        comb[col] = sum(parts[sid][col] for sid in ids)
    for sid in ids:
        comb[f"{sid}_close"] = parts[sid]["close_equity_usd"]
        comb[f"{sid}_stress"] = parts[sid]["intrabar_stress_equity_usd"]
        comb[f"{sid}_realized"] = parts[sid]["realized_usd"]
        comb[f"{sid}_live"] = parts[sid]["live"].astype(int)

    peak0 = pd.concat([pd.Series([0.0]), comb["close_equity_usd"]]).cummax().iloc[1:].to_numpy()
    comb["close_dd_usd"] = comb["close_equity_usd"].to_numpy() - peak0
    comb["intrabar_stress_dd_usd"] = comb["intrabar_stress_equity_usd"].to_numpy() - peak0
    comb["book_equity_usd"] = float(len(ids)) * CAPITAL_PER_SLEEVE + comb["close_equity_usd"]
    return comb, parts


_USD_SCALE_COLS = (
    "realized_usd",
    "close_equity_usd",
    "intrabar_stress_equity_usd",
    "close_dd_usd",
    "intrabar_stress_dd_usd",
)


def _scale_book(
    comb: pd.DataFrame,
    parts: Dict[str, pd.DataFrame],
    capital: float,
    target_stress_dd_frac: float = TARGET_STRESS_DD_FRAC,
) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame], float]:
    """Uniformly scale dollar paths so |max stress DD| / capital = target frac."""
    stress = float(comb["intrabar_stress_dd_usd"].min())
    if stress >= 0:
        raise ValueError("expected negative stress DD before resize")
    scale = (target_stress_dd_frac * capital) / abs(stress)
    out = comb.copy()
    for col in _USD_SCALE_COLS:
        if col in out.columns:
            out[col] = out[col] * scale
    scaled_parts: Dict[str, pd.DataFrame] = {}
    for sid, sub in parts.items():
        sp = sub.copy()
        for col in ("realized_usd", "close_equity_usd", "intrabar_stress_equity_usd"):
            sp[col] = sp[col] * scale
        scaled_parts[sid] = sp
        out[f"{sid}_close"] = sp["close_equity_usd"]
        out[f"{sid}_stress"] = sp["intrabar_stress_equity_usd"]
        out[f"{sid}_realized"] = sp["realized_usd"]
    if "open_units" in out.columns:
        out["open_units"] = out["open_units"] * scale
    out["book_equity_usd"] = capital + out["close_equity_usd"]
    return out, scaled_parts, float(scale)


def _year_path_stats(close: pd.Series, stress: pd.Series, start_equity: float) -> Tuple[float, float, float]:
    peak = start_equity
    min_close_dd = 0.0
    min_stress_dd = 0.0
    for c, s in zip(close.to_numpy(), stress.to_numpy()):
        peak = max(peak, float(c))
        min_close_dd = min(min_close_dd, float(c) - peak)
        min_stress_dd = min(min_stress_dd, float(s) - peak)
    return min_close_dd, min_stress_dd, float(close.iloc[-1]) - start_equity


def _yearly(comb: pd.DataFrame, parts: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    prev_close = 0.0
    prev_sleeve = {sid: 0.0 for sid in parts}
    for year in sorted(set(comb.index.year)):
        mask = comb.index.year == year
        sub = comb.loc[mask]
        close_dd, stress_dd, net = _year_path_stats(
            sub["close_equity_usd"], sub["intrabar_stress_equity_usd"], prev_close
        )
        rec = {
            "year": int(year),
            "net_usd": net,
            "stress_dd_usd": stress_dd,
            "close_dd_usd": close_dd,
            "ns": (net / abs(stress_dd)) if stress_dd else float("nan"),
            "end_equity_usd": float(sub["close_equity_usd"].iloc[-1]),
            "positive": bool(net > 0),
        }
        for sid in parts:
            end_s = float(parts[sid].loc[mask, "close_equity_usd"].iloc[-1])
            rec[f"{sid}_net_usd"] = end_s - prev_sleeve[sid]
            prev_sleeve[sid] = end_s
        rows.append(rec)
        prev_close = float(sub["close_equity_usd"].iloc[-1])
    return pd.DataFrame(rows)


def _metrics(comb: pd.DataFrame, capital: float) -> Dict[str, float]:
    net = float(comb["close_equity_usd"].iloc[-1])
    stress = float(comb["intrabar_stress_dd_usd"].min())
    close_dd = float(comb["close_dd_usd"].min())
    start = comb.index.min()
    end = comb.index.max()
    years = max((end - start).days / 365.25, 1e-9)
    book_end = capital + net
    cagr = (book_end / capital) ** (1.0 / years) - 1.0 if book_end > 0 else float("nan")
    daily_ret = comb["book_equity_usd"].pct_change().dropna()
    vol = float(daily_ret.std() * np.sqrt(252)) if len(daily_ret) else float("nan")
    sharpe = float(daily_ret.mean() / daily_ret.std() * np.sqrt(252)) if daily_ret.std() else float("nan")
    downside = daily_ret[daily_ret < 0]
    sortino = (
        float(daily_ret.mean() / downside.std() * np.sqrt(252))
        if len(downside) and downside.std()
        else float("nan")
    )
    return {
        "net_usd": net,
        "stress_dd_usd": stress,
        "close_dd_usd": close_dd,
        "stress_dd_pct": 100.0 * abs(stress) / capital if capital else float("nan"),
        "close_dd_pct": 100.0 * abs(close_dd) / capital if capital else float("nan"),
        "ns": net / abs(stress) if stress else float("nan"),
        "capital_usd": capital,
        "end_book_equity_usd": book_end,
        "total_return_pct": 100.0 * net / capital,
        "cagr_pct": 100.0 * cagr,
        "ann_vol_pct": 100.0 * vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "capital_over_mtm_dd": capital / abs(stress) if stress else float("nan"),
        "years": years,
        "start": str(start.date()),
        "end": str(end.date()),
        "n_days": int(len(comb)),
    }


def _campaigns_in_window(hub: Path, start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, float]:
    path = hub / "equity_path_by_unit_exit.csv"
    ut = pd.read_csv(path)
    ut["exit_ts"] = pd.to_datetime(ut["exit_ts"], utc=True).dt.tz_localize(None)
    # Inclusive calendar window through end-of-day.
    mask = (ut["exit_ts"] >= start) & (ut["exit_ts"] < end + pd.Timedelta(days=1))
    sub = ut.loc[mask]
    if sub.empty:
        return {"campaigns": 0, "units": 0, "campaign_wr": float("nan"), "campaign_pf": float("nan"), "net_usd": 0.0}
    camp = sub.groupby("trade_id", as_index=False)["pnl_usd"].sum()
    wins = camp.loc[camp["pnl_usd"] > 0, "pnl_usd"].sum()
    losses = camp.loc[camp["pnl_usd"] < 0, "pnl_usd"].sum()
    pf = float(wins / abs(losses)) if losses < 0 else float("nan")
    return {
        "campaigns": int(len(camp)),
        "units": int(len(sub)),
        "campaign_wr": float((camp["pnl_usd"] > 0).mean()),
        "campaign_pf": pf,
        "net_usd": float(camp["pnl_usd"].sum()),
    }


def _pairwise(
    aligned: Dict[str, pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp
) -> List[Dict[str, object]]:
    ids = list(SLEEVES)
    out = []
    combos = [
        ("all_three", ids),
        ("nas_plus_monthly", ["nas100_v2b", "us30_monthly_oco"]),
        ("nas_plus_fib70", ["nas100_v2b", "us30_monday_fib70"]),
        ("monthly_plus_fib70", ["us30_monthly_oco", "us30_monday_fib70"]),
    ]
    for name, members in combos:
        capital = CAPITAL_PER_SLEEVE * len(members)
        comb, parts = _combine(aligned, start, end, members)
        comb, parts, scale = _scale_book(comb, parts, capital)
        yearly = _yearly(comb, parts)
        met = _metrics(comb, capital)
        out.append(
            {
                "combo": name,
                "members": members,
                "n_sleeves": len(members),
                "capital_usd": capital,
                "scale_from_cap50k": scale,
                "positive_years": int(yearly["positive"].sum()),
                "n_years": int(len(yearly)),
                "neg_years": [int(y) for y in yearly.loc[~yearly["positive"], "year"]],
                **{
                    k: met[k]
                    for k in (
                        "net_usd",
                        "stress_dd_usd",
                        "close_dd_usd",
                        "stress_dd_pct",
                        "ns",
                        "cagr_pct",
                    )
                },
            }
        )
    return out


def _plot(comb: pd.DataFrame, yearly: pd.DataFrame, path: Path, title: str) -> None:
    fig, axes = plt.subplots(
        3, 1, figsize=(13.2, 10.2), sharex=False, gridspec_kw={"height_ratios": [3.0, 1.3, 1.5]}
    )
    axes[1].sharex(axes[0])
    ax = axes[0]
    ax.plot(comb.index, comb["close_equity_usd"], color="#1f4e79", lw=1.6, label="Combined close P&L")
    ax.plot(
        comb.index,
        comb["intrabar_stress_equity_usd"],
        color="#c45c26",
        lw=0.8,
        alpha=0.8,
        label="Combined same-day stress P&L",
    )
    ax.axhline(0, color="#888", lw=0.6)
    ax.set_ylabel("Combined P&L (USD)")
    ax.set_title(title)
    ax.grid(True, alpha=0.25)
    ax.legend(loc="upper left")

    ax = axes[1]
    ax.fill_between(comb.index, comb["intrabar_stress_dd_usd"], 0, color="#c45c26", alpha=0.35, label="Stress DD")
    ax.plot(comb.index, comb["close_dd_usd"], color="#1f4e79", lw=0.9, label="Close DD")
    ax.set_ylabel("Drawdown (USD)")
    ax.set_xlim(comb.index.min(), comb.index.max())
    ax.grid(True, alpha=0.25)
    ax.legend(loc="lower left")

    ax = axes[2]
    years = yearly["year"].astype(int)
    width = 0.22
    x = np.arange(len(years))
    ax.bar(x - width, yearly["nas100_v2b_net_usd"], width, color=SLEEVES["nas100_v2b"]["color"], label="NAS100 v2b")
    ax.bar(x, yearly["us30_monthly_oco_net_usd"], width, color=SLEEVES["us30_monthly_oco"]["color"], label="US30 monthly OCO")
    ax.bar(
        x + width,
        yearly["us30_monday_fib70_net_usd"],
        width,
        color=SLEEVES["us30_monday_fib70"]["color"],
        label="US30 Monday fib70",
    )
    ax.plot(x, yearly["net_usd"], color="#111", marker="o", lw=1.2, label="Combined")
    ax.axhline(0, color="#888", lw=0.6)
    ax.set_xticks(x)
    ax.set_xticklabels([str(y) for y in years])
    ax.set_ylabel("Year net (USD)")
    ax.grid(True, axis="y", alpha=0.25)
    ax.set_xlabel("Year")
    ax.legend(loc="upper left", ncol=2, fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


def _fmt_usd(x: float) -> str:
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.0f}"


def run(*, email: bool) -> Dict[str, object]:
    HUB.mkdir(parents=True, exist_ok=True)
    daily = {sid: _load_daily(meta["hub"] / "equity_curve_daily.csv") for sid, meta in SLEEVES.items()}
    starts = {sid: df.index.min() for sid, df in daily.items()}
    ends = {sid: df.index.max() for sid, df in daily.items()}
    overlap_start = max(starts.values())
    overlap_end = min(ends.values())
    union_start = min(starts.values())
    union_end = max(ends.values())
    calendar = pd.date_range(union_start, union_end, freq="D")
    aligned = {sid: _align(df, calendar) for sid, df in daily.items()}

    comb0, parts0 = _combine(aligned, overlap_start, overlap_end, SLEEVES)
    base_stress = float(comb0["intrabar_stress_dd_usd"].min())
    comb, parts, scale = _scale_book(comb0, parts0, CAPITAL_USD)
    yearly = _yearly(comb, parts)
    met = _metrics(comb, CAPITAL_USD)
    met["scale_from_cap50k"] = scale
    met["base_stress_dd_usd"] = base_stress
    met["base_capital_usd"] = CAPITAL_USD
    union_comb0, union_parts0 = _combine(aligned, union_start, union_end, SLEEVES)
    # Use the overlap-derived scale so union tape stays on the same book size.
    union_comb = union_comb0.copy()
    for col in _USD_SCALE_COLS:
        if col in union_comb.columns:
            union_comb[col] = union_comb[col] * scale
    union_parts: Dict[str, pd.DataFrame] = {}
    for sid, sub in union_parts0.items():
        sp = sub.copy()
        for col in ("realized_usd", "close_equity_usd", "intrabar_stress_equity_usd"):
            sp[col] = sp[col] * scale
        union_parts[sid] = sp
        union_comb[f"{sid}_close"] = sp["close_equity_usd"]
        union_comb[f"{sid}_stress"] = sp["intrabar_stress_equity_usd"]
        union_comb[f"{sid}_realized"] = sp["realized_usd"]
    if "open_units" in union_comb.columns:
        union_comb["open_units"] = union_comb["open_units"] * scale
    union_comb["book_equity_usd"] = CAPITAL_USD + union_comb["close_equity_usd"]
    union_yearly = _yearly(union_comb, union_parts)
    union_met = _metrics(union_comb, CAPITAL_USD)
    union_met["scale_from_cap50k"] = scale
    pairs = _pairwise(aligned, overlap_start, overlap_end)

    camp = {}
    for sid, meta in SLEEVES.items():
        camp[sid] = _campaigns_in_window(meta["hub"], overlap_start, overlap_end)

    pnl = pd.DataFrame(
        {sid: parts[sid]["close_equity_usd"].diff().fillna(parts[sid]["close_equity_usd"]) for sid in parts}
    )
    corr = pnl.corr()

    pos_years = int(yearly["positive"].sum())
    n_years = int(len(yearly))
    neg_years = [int(y) for y in yearly.loc[~yearly["positive"], "year"]]
    all_positive = pos_years == n_years

    daily_path = HUB / "equity_curve_daily.csv"
    comb_out = comb.copy()
    comb_out.index.name = "day"
    comb_out.to_csv(daily_path, float_format="%.4f")
    yearly.to_csv(HUB / "yearly.csv", index=False, float_format="%.4f")
    union_yearly.to_csv(HUB / "yearly_union.csv", index=False, float_format="%.4f")
    pd.DataFrame(pairs).to_csv(HUB / "pairwise.csv", index=False)
    corr.to_csv(HUB / "daily_pnl_corr.csv", float_format="%.4f")

    # Combined unit-exit path (overlap only)
    unit_frames = []
    for sid, meta in SLEEVES.items():
        ut = pd.read_csv(meta["hub"] / "equity_path_by_unit_exit.csv")
        ut["exit_ts"] = pd.to_datetime(ut["exit_ts"], utc=True)
        ut["sleeve"] = sid
        mask = (ut["exit_ts"] >= pd.Timestamp(overlap_start, tz="UTC")) & (
            ut["exit_ts"] < pd.Timestamp(overlap_end, tz="UTC") + pd.Timedelta(days=1)
        )
        unit_frames.append(ut.loc[mask])
    units = pd.concat(unit_frames, ignore_index=True).sort_values(["exit_ts", "sleeve", "trade_id", "unit_id"])
    units["pnl_usd"] = units["pnl_usd"] * scale
    units["cum_net_usd"] = units["pnl_usd"].cumsum()
    unit_path = HUB / "equity_path_by_unit_exit.csv"
    units.to_csv(unit_path, index=False, float_format="%.4f")

    chart_path = HUB / "equity_path.png"
    _plot(
        comb,
        yearly,
        chart_path,
        (
            f"Three-sleeve basket @ {TARGET_STRESS_DD_FRAC:.0%} max stress DD ($150k) — "
            f"overlap {overlap_start.date()} → {overlap_end.date()}\n"
            f"Net {_fmt_usd(met['net_usd'])}  |  stress DD {_fmt_usd(met['stress_dd_usd'])} "
            f"({met['stress_dd_pct']:.1f}%)  |  N/S {met['ns']:.2f}  |  "
            f"positive years {pos_years}/{n_years}  |  scale ×{scale:.3f}"
        ),
    )

    summary_rows = [
        {
            "variant": "overlap_all_three_dd75",
            "capital_usd": CAPITAL_USD,
            "net_usd": met["net_usd"],
            "stress_dd_usd": met["stress_dd_usd"],
            "stress_dd_pct": met["stress_dd_pct"],
            "close_dd_usd": met["close_dd_usd"],
            "ns": met["ns"],
            "positive_years": f"{pos_years}/{n_years}",
            "cagr_pct": met["cagr_pct"],
            "sharpe": met["sharpe"],
            "scale_from_cap50k": scale,
        }
    ]
    for sid in SLEEVES:
        y_net = float(parts[sid]["close_equity_usd"].iloc[-1])
        summary_rows.append(
            {
                "variant": sid,
                "capital_usd": float("nan"),
                "net_usd": y_net,
                "stress_dd_usd": float("nan"),
                "stress_dd_pct": float("nan"),
                "close_dd_usd": float("nan"),
                "ns": float("nan"),
                "positive_years": "",
                "cagr_pct": float("nan"),
                "sharpe": float("nan"),
                "scale_from_cap50k": scale,
            }
        )
    pd.DataFrame(summary_rows).to_csv(HUB / "summary.csv", index=False, float_format="%.6f")

    metrics = {
        "book": "three_sleeve_basket_dd75",
        "framing": (
            f"base sleeve weights = prior $50k / 1.5× MTM-DD books; "
            f"uniform scale ×{scale:.4f} so combined max stress DD = "
            f"{TARGET_STRESS_DD_FRAC:.0%} of $150k capital"
        ),
        "capital_usd": CAPITAL_USD,
        "target_stress_dd_frac": TARGET_STRESS_DD_FRAC,
        "scale_from_cap50k": scale,
        "base_stress_dd_usd_unscaled": base_stress,
        "base_hub": str(BASE_HUB.relative_to(REPO)),
        "capital_per_sleeve_usd_base": CAPITAL_PER_SLEEVE,
        "sleeves": {
            sid: {
                "label": meta["label"],
                "source_hub": str(meta["hub"].relative_to(REPO)),
                "tape_start": str(starts[sid].date()),
                "tape_end": str(ends[sid].date()),
            }
            for sid, meta in SLEEVES.items()
        },
        "overlap": {
            **met,
            "positive_years": f"{pos_years}/{n_years}",
            "all_positive_years": all_positive,
            "neg_years": neg_years,
            "campaigns": camp,
            "method": (
                "sum of independently sized $50k sleeve daily close/stress P&L, "
                f"then uniform ×{scale:.4f} resize to {TARGET_STRESS_DD_FRAC:.0%} max stress DD; "
                "combined stress DD uses same-day additive sleeve stress marks"
            ),
        },
        "union": {
            **union_met,
            "positive_years": f"{int(union_yearly['positive'].sum())}/{len(union_yearly)}",
            "neg_years": [int(y) for y in union_yearly.loc[~union_yearly["positive"], "year"]],
            "note": "sleeves contribute 0 incremental P&L outside their tape windows; same overlap scale",
        },
        "pairwise_overlap": pairs,
        "daily_pnl_corr": corr.round(4).to_dict(),
        "stance": "research basket only — do not resize demos",
    }
    (HUB / "METRICS.json").write_text(json.dumps(metrics, indent=2, default=str) + "\n")

    yearly_md = [
        "| Year | Combined net | Stress DD | N/S | NAS100 v2b | US30 monthly OCO | US30 Monday fib70 |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in yearly.iterrows():
        yearly_md.append(
            f"| {int(r['year'])} | {_fmt_usd(r['net_usd'])} | {_fmt_usd(r['stress_dd_usd'])} | "
            f"{r['ns']:.2f} | {_fmt_usd(r['nas100_v2b_net_usd'])} | "
            f"{_fmt_usd(r['us30_monthly_oco_net_usd'])} | {_fmt_usd(r['us30_monday_fib70_net_usd'])} |"
        )

    pair_md = [
        "| Combo | Capital | Net | Stress DD | DD% | CAGR | N/S | Positive years | Red years |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for p in pairs:
        pair_md.append(
            f"| {p['combo']} | {_fmt_usd(p['capital_usd'])} | {_fmt_usd(p['net_usd'])} | "
            f"{_fmt_usd(p['stress_dd_usd'])} | {p['stress_dd_pct']:.1f}% | {p['cagr_pct']:.1f}% | "
            f"{p['ns']:.2f} | {p['positive_years']}/{p['n_years']} | "
            f"{', '.join(str(y) for y in p['neg_years']) or '—'} |"
        )

    union_md = [
        "| Year | Combined net | Stress DD | N/S | Coverage note |",
        "|---:|---:|---:|---:|---|",
    ]
    for _, r in union_yearly.iterrows():
        y = int(r["year"])
        note = []
        if y == 2016:
            note.append("NAS starts 2016-12-12")
        if y == 2025:
            note.append("fib ends 2025-07-15; NAS ends 2025-09-29")
        if y == 2026:
            note.append("monthly OCO only")
        union_md.append(
            f"| {y} | {_fmt_usd(r['net_usd'])} | {_fmt_usd(r['stress_dd_usd'])} | {r['ns']:.2f} | "
            f"{'; '.join(note) or 'all available sleeves'} |"
        )

    summary_md = f"""# Three-sleeve basket resized to {TARGET_STRESS_DD_FRAC:.0%} max stress DD

## Decision

Base weights are the prior three $50k books (**capital = 1.5 × sleeve max MTM DD** each).
Those dollar paths are then **uniformly scaled ×{scale:.4f}** so the combined book
hits **max MTM stress DD = {TARGET_STRESS_DD_FRAC:.0%} of $150,000 capital**.

Unscaled overlap stress was {_fmt_usd(base_stress)} on $150k (~{100.0 * abs(base_stress) / CAPITAL_USD:.1f}% DD).
Prior unscaled hub: `{BASE_HUB.relative_to(REPO)}`.

Primary window is the overlap where all three tapes are live:
**{overlap_start.date()} → {overlap_end.date()}**.

**All positive years: {'YES' if all_positive else 'NO'}** — {pos_years}/{n_years} on the overlap.
Red years: {', '.join(str(y) for y in neg_years) if neg_years else 'none'}.

## Combined performance (overlap, DD75 resize)

- History: {overlap_start.date()} → {overlap_end.date()} ({met['years']:.2f} years)
- Combined net **{_fmt_usd(met['net_usd'])}**
- Combined MTM stress DD **{_fmt_usd(met['stress_dd_usd'])}** (**{met['stress_dd_pct']:.1f}%** of capital)
- Combined close DD **{_fmt_usd(met['close_dd_usd'])}** ({met['close_dd_pct']:.1f}% of capital)
- N/S **{met['ns']:.2f}** (unchanged by uniform scale)
- Capital / MTM DD **{met['capital_over_mtm_dd']:.2f}** (target {1.0 / TARGET_STRESS_DD_FRAC:.2f})
- End book equity **{_fmt_usd(met['end_book_equity_usd'])}** on $150k
- Total return **{met['total_return_pct']:.1f}%** | CAGR **{met['cagr_pct']:.1f}%**
- Sharpe **{met['sharpe']:.2f}** | Sortino **{met['sortino']:.2f}** | ann. vol **{met['ann_vol_pct']:.1f}%**
- Positive years: **{pos_years}/{n_years}**
- Scale from prior $50k-each basket: **×{scale:.4f}**

Sleeve overlap close-equity nets (rebased, after DD75 scale). Campaign WR/PF use exits inside the window:

| Sleeve | Overlap close net | Campaigns | WR | PF |
|---|---:|---:|---:|---:|
| NAS100 v2b | {_fmt_usd(float(parts['nas100_v2b']['close_equity_usd'].iloc[-1]))} | {camp['nas100_v2b']['campaigns']} | {camp['nas100_v2b']['campaign_wr']:.1%} | {camp['nas100_v2b']['campaign_pf']:.2f} |
| US30 monthly OCO | {_fmt_usd(float(parts['us30_monthly_oco']['close_equity_usd'].iloc[-1]))} | {camp['us30_monthly_oco']['campaigns']} | {camp['us30_monthly_oco']['campaign_wr']:.1%} | {camp['us30_monthly_oco']['campaign_pf']:.2f} |
| US30 Monday fib70 | {_fmt_usd(float(parts['us30_monday_fib70']['close_equity_usd'].iloc[-1]))} | {camp['us30_monday_fib70']['campaigns']} | {camp['us30_monday_fib70']['campaign_wr']:.1%} | {camp['us30_monday_fib70']['campaign_pf']:.2f} |

Daily close-P&L correlation on the overlap: NAS/monthly **{corr.loc['nas100_v2b','us30_monthly_oco']:.2f}**,
NAS/fib70 **{corr.loc['nas100_v2b','us30_monday_fib70']:.2f}**,
monthly/fib70 **{corr.loc['us30_monthly_oco','us30_monday_fib70']:.2f}**.

### Yearly (overlap, DD75 scale)

{chr(10).join(yearly_md)}

2017 stays red because NAS100 v2b loses more than the two US30 sleeves make.
2016 is a short stub (from 2016-12-12).

## Pairwise (same overlap, each combo independently resized to {TARGET_STRESS_DD_FRAC:.0%} DD)

{chr(10).join(pair_md)}

## Union tape (coverage not equal; same overlap scale ×{scale:.4f})

Union {union_start.date()} → {union_end.date()}: net {_fmt_usd(union_met['net_usd'])} /
stress {_fmt_usd(union_met['stress_dd_usd'])} ({union_met['stress_dd_pct']:.1f}%) / N/S {union_met['ns']:.2f} /
positive years {int(union_yearly['positive'].sum())}/{len(union_yearly)}.
Missing sleeves contribute 0 incremental P&L outside their tapes.

{chr(10).join(union_md)}

## Method

Linear combination of the frozen $50k daily equity paths in:

- `live/state/nas100_v2b_normal_width_cap50k_1p5x_mtmdd`
- `live/state/us30_monthly_orb_oco_cap50k_1p5x_mtmdd`
- `live/state/us30_monday_fib70_cont_cap50k_1p5x_mtmdd`

Then uniform scale so combined max stress DD / capital = {TARGET_STRESS_DD_FRAC:.0%}.
Each sleeve is independently mark-to-market. Combined stress DD adds the three
same-day stress marks, which is conservative versus a true simultaneous bar path.
Demo daemons are not resized.

## Artifacts

- `METRICS.json`
- `equity_curve_daily.csv`
- `equity_path_by_unit_exit.csv`
- `equity_path.png`
- `yearly.csv`
- `yearly_union.csv`
- `pairwise.csv`
- `daily_pnl_corr.csv`
"""
    (HUB / "SUMMARY.md").write_text(summary_md)

    email_body = f"""Three-sleeve basket resized to {TARGET_STRESS_DD_FRAC:.0%} max stress DD — NAS100 v2b + US30 monthly ORB OCO + US30 Monday fib70

Hub: {HUB}

FRAMING
- Base weights: prior $50k books (capital = 1.5 × sleeve max MTM DD)
- Uniform scale ×{scale:.4f} so combined max stress DD = {TARGET_STRESS_DD_FRAC:.0%} of $150,000
- Unscaled stress was {_fmt_usd(base_stress)} (~{100.0 * abs(base_stress) / CAPITAL_USD:.1f}% of $150k)
- Primary window: overlap {overlap_start.date()} → {overlap_end.date()} (all three tapes live)

COMBINED PERFORMANCE (overlap, DD75)
- Net: {_fmt_usd(met['net_usd'])}
- MTM stress DD: {_fmt_usd(met['stress_dd_usd'])} ({met['stress_dd_pct']:.1f}% of capital)
- Close DD: {_fmt_usd(met['close_dd_usd'])} ({met['close_dd_pct']:.1f}%)
- N/S: {met['ns']:.2f}
- Capital / MTM DD: {met['capital_over_mtm_dd']:.2f}
- CAGR: {met['cagr_pct']:.1f}% | Sharpe: {met['sharpe']:.2f} | Sortino: {met['sortino']:.2f} | vol {met['ann_vol_pct']:.1f}%
- End equity: {_fmt_usd(met['end_book_equity_usd'])} on $150k
- Positive years: {pos_years}/{n_years}
- All positive years? {'YES' if all_positive else 'NO'}  Red years: {', '.join(str(y) for y in neg_years) if neg_years else 'none'}

YEARLY COMBINED NET (overlap, DD75)
""" + "\n".join(
        f"- {int(r['year'])}: {_fmt_usd(r['net_usd'])} (stress {_fmt_usd(r['stress_dd_usd'])}, N/S {r['ns']:.2f}; "
        f"NAS {_fmt_usd(r['nas100_v2b_net_usd'])}, monthly {_fmt_usd(r['us30_monthly_oco_net_usd'])}, "
        f"fib70 {_fmt_usd(r['us30_monday_fib70_net_usd'])})"
        for _, r in yearly.iterrows()
    ) + f"""

PAIRWISE (overlap, each combo independently resized to {TARGET_STRESS_DD_FRAC:.0%} DD)
""" + "\n".join(
        f"- {p['combo']}: net {_fmt_usd(p['net_usd'])} / stress {_fmt_usd(p['stress_dd_usd'])} "
        f"({p['stress_dd_pct']:.1f}%) / CAGR {p['cagr_pct']:.1f}% / N/S {p['ns']:.2f} / "
        f"positive {p['positive_years']}/{p['n_years']} / red {p['neg_years'] or 'none'}"
        for p in pairs
    ) + f"""

UNION (unequal coverage {union_start.date()} → {union_end.date()}, same overlap scale)
- Net {_fmt_usd(union_met['net_usd'])} / stress {_fmt_usd(union_met['stress_dd_usd'])} ({union_met['stress_dd_pct']:.1f}%) / N/S {union_met['ns']:.2f}
- Positive years {int(union_yearly['positive'].sum())}/{len(union_yearly)}; red { [int(y) for y in union_yearly.loc[~union_yearly['positive'], 'year']] }

Stance: research basket only — do not auto-promote demo qty.
Attachments: equity chart PNG, daily equity CSV, unit-exit equity path CSV, SUMMARY.md, yearly.csv
"""
    (HUB / "EMAIL.txt").write_text(email_body)

    (HUB / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "status": "complete",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "hub": str(HUB),
                "capital_usd": CAPITAL_USD,
                "target_stress_dd_frac": TARGET_STRESS_DD_FRAC,
                "scale_from_cap50k": scale,
                "stress_dd_pct": met["stress_dd_pct"],
                "overlap_start": str(overlap_start.date()),
                "overlap_end": str(overlap_end.date()),
                "all_positive_years": all_positive,
                "positive_years": f"{pos_years}/{n_years}",
            },
            indent=2,
        )
        + "\n"
    )

    rid = log_run(
        run_class="other",
        variant_slug="three_sleeve_basket_dd75",
        instrument="NAS100+US30",
        hub_path=str(HUB.relative_to(REPO)),
        net_usd=float(met["net_usd"]),
        stress_dd_usd=float(met["stress_dd_usd"]),
        close_mtm_dd_usd=float(met["close_dd_usd"]),
        ns=float(met["ns"]),
        trades=int(sum(camp[sid]["campaigns"] for sid in camp)),
        equity_curve_path=daily_path,
        yearly_csv_path=HUB / "yearly.csv",
        notes=(
            f"three-sleeve basket resized to {TARGET_STRESS_DD_FRAC:.0%} max stress DD "
            f"(scale ×{scale:.4f} from cap50k); research only"
        ),
        meta={
            "capital_usd": CAPITAL_USD,
            "target_stress_dd_frac": TARGET_STRESS_DD_FRAC,
            "scale_from_cap50k": scale,
            "stress_dd_pct": met["stress_dd_pct"],
            "cagr_pct": met["cagr_pct"],
            "positive_years": f"{pos_years}/{n_years}",
            "all_positive_years": all_positive,
            "sleeves": list(SLEEVES),
        },
    )

    emailed = None
    if email:
        emailed = send_email(
            subject=(
                f"potions: three-sleeve basket @ {TARGET_STRESS_DD_FRAC:.0%} max stress DD — "
                + ("all years green" if all_positive else f"{pos_years}/{n_years} positive years")
            ),
            body=email_body,
            attachments=[
                chart_path,
                daily_path,
                unit_path,
                HUB / "SUMMARY.md",
                HUB / "yearly.csv",
                HUB / "METRICS.json",
            ],
        )

    return {
        "hub": str(HUB),
        "ledger": rid,
        "emailed": emailed,
        "metrics": met,
        "positive_years": f"{pos_years}/{n_years}",
        "neg_years": neg_years,
        "all_positive": all_positive,
        "yearly": yearly,
        "pairs": pairs,
        "union_met": union_met,
        "union_yearly": union_yearly,
        "camp": camp,
        "corr": corr,
        "overlap_start": overlap_start,
        "overlap_end": overlap_end,
        "parts_end": {sid: float(parts[sid]["close_equity_usd"].iloc[-1]) for sid in parts},
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args()
    try:
        result = run(email=args.email)
    except Exception:
        err = traceback.format_exc()
        HUB.mkdir(parents=True, exist_ok=True)
        (HUB / "EMAIL.txt").write_text("three_sleeve_basket_dd75 CRASHED\n\n" + err)
        if args.email:
            send_email(subject="potions: three-sleeve basket DD75 CRASHED", body=err)
        raise
    print("hub", result["hub"])
    print("ledger", result["ledger"])
    print("emailed", result["emailed"])
    print("positive_years", result["positive_years"], "neg", result["neg_years"])
    print(
        "net",
        result["metrics"]["net_usd"],
        "stress",
        result["metrics"]["stress_dd_usd"],
        "dd%",
        f"{result['metrics']['stress_dd_pct']:.1f}",
        "cagr%",
        f"{result['metrics']['cagr_pct']:.1f}",
        "ns",
        result["metrics"]["ns"],
        "scale",
        result["metrics"].get("scale_from_cap50k"),
    )


if __name__ == "__main__":
    main()
