"""Deep-check the equal-start futures A50 + CFD A50 + S3 Retain 0 combined book.

Frozen tapes only. Each sleeve starts with the same capital: the largest
sleeve minimum start, rounded to the nearest thousand. Two history passes:

1. Longest unshared history. Sleeves keep their own native start/end. Capital
   reserved for a sleeve that is not yet live sits in cash; a sleeve whose
   tape has ended is frozen at its terminal equity.
2. Longest shared history. Every sleeve starts and ends on the common window.

This module does not optimize a strategy, resize a demo, or change a live book.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live import futures_cfd_equities_adaptive_regime_study as core
from live import futures_cfd_equities_allocation_extension as ext
from live import futures_cfd_equities_final_100k_comparison as cmp
from live.format_email import plain_to_html
from live.notify_email import send_email
from live.run_ledger import begin_run, complete_run, fail_run, log_run

REPO = Path(__file__).resolve().parents[1]
HUB = core.HUB / "combined_dd50_s3_deep_check"
CHARTS = HUB / "charts"
TRIAL_ID = "TRL-MULTIASSET-COMBINED-DD50-S3-DEEPCHECK-20261220"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
REF_PATH = cmp.REF_PATH
BUFFER = ext.BUFFER
SLEEVE_ORDER = ("futures_primary_A50", "cfd_primary_A50", "S3_retain_0")
# Frozen mix known answers on 2021-03-04 → 2025-07-15.
KNOWN_MIX_TERMINAL = 741985.4777251731
KNOWN_S3_100K_TERMINAL = 1112550.1995627054


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")
    print(message, flush=True)


def _money(v: float) -> str:
    return "$%s%s" % ("-" if v < 0 else "", f"{abs(v):,.0f}")


def _pct(v: float) -> str:
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "n/a"
    return "%.1f%%" % v


def _round_thousand(value: float) -> float:
    return float(int(round(value / 1000.0) * 1000))


def _append_dsr() -> None:
    text = DSR_LEDGER.read_text(encoding="utf-8")
    if TRIAL_ID in text:
        return
    row = (
        f"{TRIAL_ID},{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')},"
        "PORTFOLIO_ALLOCATION,MNQ_MES_MYM_CFD_S3_FROZEN,"
        "Equal-start frozen primary-futures A50 + CFD A50 + S3 Retain 0 improves "
        "risk-adjusted results versus equal-capital S3 Retain 0 on the longest shared "
        "window and remains descriptive on the longest unshared window,"
        "peek_pending\n"
    )
    DSR_LEDGER.write_text(text + row, encoding="utf-8")


def _update_dsr(status: str) -> None:
    lines = []
    for line in DSR_LEDGER.read_text(encoding="utf-8").splitlines():
        if line.startswith(TRIAL_ID + ","):
            line = line.rpartition(",")[0] + "," + status
        lines.append(line)
    DSR_LEDGER.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _as_indexed(path: pd.DataFrame) -> pd.DataFrame:
    g = path.copy()
    g["date"] = pd.to_datetime(g["date"])
    return g.sort_values("date").drop_duplicates("date").set_index("date")


def _native_window(base: pd.DataFrame) -> Tuple[pd.Timestamp, pd.Timestamp]:
    live = base.loc[base["all_live"]]
    return pd.Timestamp(live.index.min()), pd.Timestamp(live.index.max())


def _simulate_a50(base: pd.DataFrame, *, name: str, capital: float, start: pd.Timestamp, end: pd.Timestamp, futures: bool) -> pd.DataFrame:
    ledger, _ = ext._simulate(
        base,
        portfolio=name,
        policy="A50",
        capital=capital,
        start=start,
        end=end,
        futures=futures,
        semantics="buffered_actual_open",
        target=0.50,
    )
    if ledger.empty:
        raise RuntimeError(f"{name} A50 produced an empty ledger for {start.date()} → {end.date()} at {_money(capital)}")
    return ledger


def _unit_nav_path(nav: pd.DataFrame, name: str, capital: float, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    return ext._benchmark(nav, name, capital, start, end)


def _calendarize(ledger: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, capital: float) -> pd.DataFrame:
    """Place a sleeve on a calendar, holding cash before start and freezing after end."""
    idx = pd.date_range(start, end, freq="D")
    g = ledger.copy()
    g["date"] = pd.to_datetime(g["date"])
    g = g.sort_values("date").drop_duplicates("date").set_index("date")
    native_start = pd.Timestamp(g.index.min())
    native_end = pd.Timestamp(g.index.max())
    out = pd.DataFrame(index=idx)
    aligned = g.reindex(idx)
    live = (idx >= native_start) & (idx <= native_end)
    out["equity"] = aligned["equity"].ffill()
    out["stress_equity"] = aligned["stress_equity"].ffill()
    out.loc[idx < native_start, "equity"] = capital
    out.loc[idx < native_start, "stress_equity"] = capital
    if native_end < end:
        terminal_eq = float(g["equity"].iloc[-1])
        terminal_st = float(g["stress_equity"].iloc[-1])
        out.loc[idx > native_end, "equity"] = terminal_eq
        out.loc[idx > native_end, "stress_equity"] = terminal_st
    out["equity"] = out["equity"].ffill().bfill()
    out["stress_equity"] = out["stress_equity"].ffill().bfill()
    out["pnl_usd"] = out["equity"].diff().fillna(0.0)
    for col, fill in (
        ("margin_im_usd", 0.0),
        ("filled_multiplier", 0.0),
        ("alive", 1),
        ("operational", 0),
    ):
        if col in aligned:
            series = aligned[col].ffill()
            series.loc[idx < native_start] = fill if col != "alive" else 1
            if native_end < end:
                last = float(g[col].iloc[-1]) if col in g else fill
                series.loc[idx > native_end] = 0.0 if col in {"margin_im_usd", "filled_multiplier"} else last
            out[col] = series.fillna(fill)
        else:
            out[col] = fill
    out["live"] = live.astype(int)
    out["reserved_cash"] = (idx < native_start).astype(int)
    out["frozen"] = (idx > native_end).astype(int)
    out.index.name = "date"
    return out.reset_index()


def _combine(sleeves: Dict[str, pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp, capital_each: float, label: str) -> pd.DataFrame:
    frames = {name: _as_indexed(path) for name, path in sleeves.items()}
    idx = pd.date_range(start, end, freq="D")
    equity = pd.Series(0.0, index=idx)
    stress = pd.Series(0.0, index=idx)
    margin = pd.Series(0.0, index=idx)
    out = pd.DataFrame({"date": idx})
    for name, frame in frames.items():
        eq = frame["equity"].reindex(idx).ffill().bfill()
        st = frame["stress_equity"].reindex(idx).ffill().bfill()
        mg = frame.get("margin_im_usd", pd.Series(0.0, index=frame.index)).reindex(idx).ffill().fillna(0.0)
        equity = equity + eq
        stress = stress + st
        margin = margin + mg
        out[f"{name}_equity"] = eq.to_numpy()
        out[f"{name}_stress"] = st.to_numpy()
        out[f"{name}_pnl"] = eq.diff().fillna(0.0).to_numpy()
    total = capital_each * len(frames)
    out["portfolio"] = label
    out["capital_usd"] = total
    out["equity"] = equity.to_numpy()
    out["stress_equity"] = stress.to_numpy()
    out["pnl_usd"] = equity.diff().fillna(0.0).to_numpy()
    out["margin_im_usd"] = margin.to_numpy()
    out["margin_utilization"] = (margin / equity.clip(lower=1e-9)).to_numpy()
    out["alive"] = 1
    out["operational"] = 1
    out["forced_liquidation"] = 0
    return out


def _full_metrics(path: pd.DataFrame, capital: float) -> Dict[str, float]:
    g = _as_indexed(path)
    met = core._metrics(g["equity"], capital, g["stress_equity"])
    under = g["equity"] < g["equity"].cummax()
    groups = under.groupby((~under).cumsum()).sum()
    cagr = float(met["cagr_pct"]) / 100.0
    mtm = abs(float(met["mtm_dd_pct"])) / 100.0
    years = max((g.index[-1] - g.index[0]).days / 365.25, 1e-9)
    met.update(
        {
            "capital_usd": capital,
            "start": str(g.index[0].date()),
            "end": str(g.index[-1].date()),
            "years": years,
            "terminal_equity": float(g["equity"].iloc[-1]),
            "terminal_per_dollar": float(g["equity"].iloc[-1]) / capital,
            "net_per_dollar": float(met["net_usd"]) / capital,
            "time_underwater_days": int(under.sum()),
            "max_underwater_run_days": int(groups.max()) if len(groups) else 0,
            "calmar": (cagr / mtm) if mtm > 1e-12 else float("nan"),
        }
    )
    return met


def _year_board(path: pd.DataFrame, label: str) -> pd.DataFrame:
    g = _as_indexed(path)
    rows: List[Dict[str, object]] = []
    years = sorted(g.index.year.unique())
    prev_end = float(g["equity"].iloc[0])
    for i, year in enumerate(years):
        sub = g.loc[g.index.year == year]
        if i > 0:
            prev = g.loc[g.index.year == years[i - 1]]
            start_eq = float(prev["equity"].iloc[-1])
            window = pd.concat([prev.iloc[[-1]], sub])
        else:
            start_eq = float(sub["equity"].iloc[0])
            window = sub
        end_eq = float(sub["equity"].iloc[-1])
        net = end_eq - start_eq
        peak = window["equity"].cummax()
        stress_dd = float((window["stress_equity"] - peak).min())
        mtm_pct = 100.0 * abs(float((window["stress_equity"] / peak - 1.0).min()))
        ret = end_eq / start_eq - 1.0 if start_eq else float("nan")
        rows.append(
            {
                "label": label,
                "year": int(year),
                "partial": int((year == years[0]) or (year == years[-1])),
                "start_equity": start_eq,
                "end_equity": end_eq,
                "net_usd": net,
                "return_pct": 100.0 * ret,
                "stress_dd_usd": stress_dd,
                "mtm_dd_pct": mtm_pct,
                "net_over_stress": (net / abs(stress_dd)) if stress_dd else float("nan"),
            }
        )
        prev_end = end_eq
    _ = prev_end
    return pd.DataFrame(rows)


def _drawdown_episodes(path: pd.DataFrame, top_n: int = 5) -> pd.DataFrame:
    g = _as_indexed(path)
    peak = g["equity"].cummax()
    dd = g["stress_equity"] / peak - 1.0
    underwater = g["equity"] < peak
    episode_id = (~underwater).cumsum()
    rows: List[Dict[str, object]] = []
    for _, sub in g.loc[underwater].groupby(episode_id[underwater]):
        trough_idx = (sub["stress_equity"] / peak.loc[sub.index] - 1.0).idxmin()
        start = sub.index[0]
        peak_date = g.loc[:start, "equity"].idxmax()
        recover = g.loc[trough_idx:]
        recovered = recover.loc[recover["equity"] >= float(peak.loc[trough_idx])]
        rows.append(
            {
                "peak_date": str(peak_date.date()),
                "start_date": str(start.date()),
                "trough_date": str(trough_idx.date()),
                "recover_date": str(recovered.index[0].date()) if len(recovered) else "",
                "days": int((sub.index[-1] - start).days) + 1,
                "dd_pct": 100.0 * abs(float(dd.loc[trough_idx])),
                "dd_usd": float(g.loc[trough_idx, "stress_equity"] - peak.loc[trough_idx]),
            }
        )
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    return out.sort_values("dd_pct", ascending=False).head(top_n).reset_index(drop=True)


def _rolling(path: pd.DataFrame, window: int = 252) -> pd.DataFrame:
    g = _as_indexed(path)
    eq = g["equity"]
    ret = eq / eq.shift(window) - 1.0
    rows = []
    for dt, value in ret.dropna().items():
        sl = g.loc[:dt].iloc[-window:]
        peak = sl["equity"].cummax()
        mtm = 100.0 * abs(float((sl["stress_equity"] / peak - 1.0).min()))
        rows.append({"end_date": dt, "window_days": window, "return_pct": 100.0 * float(value), "mtm_dd_pct": mtm})
    return pd.DataFrame(rows)


def _best_year_removal(yearly: pd.DataFrame, terminal: float, capital: float, start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, float]:
    best = yearly.sort_values("net_usd", ascending=False).iloc[0]
    stripped = terminal - float(best["net_usd"])
    years = max((end - start).days / 365.25, 1e-9)
    cagr = (stripped / capital) ** (1.0 / years) - 1.0 if stripped > 0 else float("nan")
    return {
        "best_year": int(best["year"]),
        "best_year_net_usd": float(best["net_usd"]),
        "terminal_without_best_year_usd": stripped,
        "cagr_without_best_year_pct": 100.0 * cagr,
        "remaining_net_usd": float(yearly["net_usd"].sum() - best["net_usd"]),
    }


def _compound(yearly: pd.DataFrame, capital: float) -> pd.DataFrame:
    eq = capital
    rows = []
    for rec in yearly.itertuples(index=False):
        start = eq
        eq = eq * (1.0 + float(rec.return_pct) / 100.0)
        rows.append({"year": int(rec.year), "start_equity": start, "return_pct": float(rec.return_pct), "end_equity": eq})
    return pd.DataFrame(rows)


def _corr_table(combined: pd.DataFrame) -> pd.DataFrame:
    g = combined.copy()
    cols = [f"{name}_pnl" for name in SLEEVE_ORDER]
    live = g[cols].copy()
    return live.corr()


def _per_dollar_row(name: str, path: pd.DataFrame, capital: float, family: str) -> Dict[str, object]:
    met = _full_metrics(path, capital)
    return {
        "book": name,
        "family": family,
        "capital_usd": capital,
        "start": met["start"],
        "end": met["end"],
        "years": met["years"],
        "terminal_equity": met["terminal_equity"],
        "terminal_per_dollar": met["terminal_per_dollar"],
        "net_per_dollar": met["net_per_dollar"],
        "cagr_pct": met["cagr_pct"],
        "mtm_dd_pct": met["mtm_dd_pct"],
        "sharpe": met["sharpe"],
        "calmar": met["calmar"],
        "ns": met["ns"],
        "stress_dd_usd": met["stress_dd_usd"],
    }


def _md_metrics_table(rows: pd.DataFrame) -> List[str]:
    lines = [
        "| Book | Start | End | Capital | Terminal | Per $1 | CAGR | Max DD | Sharpe | Calmar |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for rec in rows.itertuples(index=False):
        lines.append(
            "| %s | %s | %s | %s | %s | %.2f | %.1f%% | %.1f%% | %.2f | %.2f |"
            % (
                rec.book,
                rec.start,
                rec.end,
                _money(float(rec.capital_usd)),
                _money(float(rec.terminal_equity)),
                float(rec.terminal_per_dollar),
                float(rec.cagr_pct),
                float(rec.mtm_dd_pct),
                float(rec.sharpe),
                float(rec.calmar),
            )
        )
    return lines


def _plots(pass_dir: Path, combined: pd.DataFrame, sleeves: Dict[str, pd.DataFrame], refs: Dict[str, pd.DataFrame], yearly: pd.DataFrame, title: str) -> None:
    charts = pass_dir / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(13.2, 6.2))
    ax.plot(pd.to_datetime(combined["date"]), combined["equity"], lw=1.4, label="Combined")
    for name, frame in sleeves.items():
        ax.plot(pd.to_datetime(frame["date"]), frame["equity"], lw=1.0, label=name)
    for name, frame in refs.items():
        ax.plot(pd.to_datetime(frame["date"]), frame["equity"], lw=1.0, ls="--", label=name)
    ax.set_title(title)
    ax.set_ylabel("equity (USD)")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(charts / "equity.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13.2, 6.2))
    start_cap = float(combined["capital_usd"].iloc[0])
    ax.plot(pd.to_datetime(combined["date"]), combined["equity"] / start_cap, lw=1.4, label="Combined")
    for name, frame in list(sleeves.items()) + list(refs.items()):
        cap = float(frame["capital_usd"].iloc[0]) if "capital_usd" in frame.columns else float(frame["equity"].iloc[0])
        ax.plot(pd.to_datetime(frame["date"]), frame["equity"] / cap, lw=1.0, label=name)
    ax.set_title(title + " — per-dollar NAV")
    ax.set_ylabel("equity / start capital")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(charts / "per_dollar.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13.2, 6.2))
    g = _as_indexed(combined)
    peak = g["equity"].cummax()
    ax.plot(g.index, 100.0 * (g["stress_equity"] / peak - 1.0), lw=1.15, label="Combined")
    for name, frame in sleeves.items():
        s = _as_indexed(frame)
        p = s["equity"].cummax()
        ax.plot(s.index, 100.0 * (s["stress_equity"] / p - 1.0), lw=0.95, label=name)
    ax.set_title(title + " — peak-relative MTM drawdown")
    ax.set_ylabel("percent")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(charts / "drawdown.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(11.5, 5.4))
    ax.bar(yearly["year"].astype(str), yearly["return_pct"], color="#2a6f62")
    ax.axhline(0.0, color="black", lw=0.8)
    ax.set_title(title + " — calendar-year return")
    ax.set_ylabel("percent")
    ax.grid(axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(charts / "yearly_return.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13.2, 5.8))
    for name in SLEEVE_ORDER:
        ax.plot(pd.to_datetime(combined["date"]), combined[f"{name}_equity"], lw=1.1, label=name)
    ax.set_title(title + " — independent sleeves")
    ax.set_ylabel("equity (USD)")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(charts / "sleeves.png", dpi=140)
    plt.close(fig)


def _yearly_md(yearly: pd.DataFrame, s3_year: pd.DataFrame, mix_year: Optional[pd.DataFrame], window: str) -> str:
    lines = [
        f"# YEARLY — combined futures + CFD DD50 + S3 Retain 0",
        "",
        f"Window **{window}**. First and last years may be partial.",
        "Year return uses prior year-end equity. Stress is year-local peak-relative MTM.",
        "",
        "| Year | Combined return | Combined net | Combined stress | Combined N/S | S3 return | Mix DD50 return |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    s3_map = {int(r.year): r for r in s3_year.itertuples(index=False)}
    mix_map = {int(r.year): r for r in mix_year.itertuples(index=False)} if mix_year is not None and not mix_year.empty else {}
    for rec in yearly.itertuples(index=False):
        s3 = s3_map.get(int(rec.year))
        mix = mix_map.get(int(rec.year))
        lines.append(
            "| %d | %.1f%% | %s | %s | %.2f | %s | %s |"
            % (
                int(rec.year),
                float(rec.return_pct),
                _money(float(rec.net_usd)),
                _money(float(rec.stress_dd_usd)),
                float(rec.net_over_stress) if pd.notna(rec.net_over_stress) else float("nan"),
                ("%.1f%%" % float(s3.return_pct)) if s3 is not None else "n/a",
                ("%.1f%%" % float(mix.return_pct)) if mix is not None else "n/a",
            )
        )
    return "\n".join(lines) + "\n"


def _run_pass(
    *,
    pass_name: str,
    shared: bool,
    capital_each: float,
    fut_base: pd.DataFrame,
    cfd_base: pd.DataFrame,
    s3_nav: pd.DataFrame,
    ref_nav: pd.DataFrame,
    fut_native: Tuple[pd.Timestamp, pd.Timestamp],
    cfd_native: Tuple[pd.Timestamp, pd.Timestamp],
    s3_native: Tuple[pd.Timestamp, pd.Timestamp],
) -> Dict[str, object]:
    pass_dir = HUB / pass_name
    pass_dir.mkdir(parents=True, exist_ok=True)
    if shared:
        start = max(fut_native[0], cfd_native[0], s3_native[0])
        end = min(fut_native[1], cfd_native[1], s3_native[1])
        fut_start, fut_end = start, end
        cfd_start, cfd_end = start, end
        s3_start, s3_end = start, end
        rule = "longest shared history; every sleeve starts and ends together"
    else:
        start = min(fut_native[0], cfd_native[0], s3_native[0])
        end = max(fut_native[1], cfd_native[1], s3_native[1])
        fut_start, fut_end = fut_native
        cfd_start, cfd_end = cfd_native
        s3_start, s3_end = s3_native
        rule = "longest unshared history; reserved cash before a sleeve starts; freeze after a sleeve tape ends"

    _progress(f"{pass_name}: {rule}; window {start.date()} → {end.date()}")
    fut_led = _simulate_a50(fut_base, name="futures_primary", capital=capital_each, start=fut_start, end=fut_end, futures=True)
    cfd_led = _simulate_a50(cfd_base, name="cfd_primary", capital=capital_each, start=cfd_start, end=cfd_end, futures=False)
    s3_led = _unit_nav_path(s3_nav, "S3_retain_0", capital_each, s3_start, s3_end)
    ref_led = _unit_nav_path(ref_nav, "REF_S3_rotation", capital_each * 3.0, start, end)
    all_s3 = _unit_nav_path(s3_nav, "S3_retain_0", capital_each * 3.0, start, end)

    sleeves = {
        "futures_primary_A50": _calendarize(fut_led, start, end, capital_each),
        "cfd_primary_A50": _calendarize(cfd_led, start, end, capital_each),
        "S3_retain_0": _calendarize(s3_led, start, end, capital_each),
    }
    for frame in sleeves.values():
        frame["capital_usd"] = capital_each
    combined = _combine(sleeves, start, end, capital_each, "combined_dd50_s3")
    mix = _combine(
        {k: sleeves[k] for k in ("futures_primary_A50", "cfd_primary_A50")},
        start,
        end,
        capital_each,
        "mix_dd50",
    )
    # Mix capital is 2 * capital_each; _combine uses len(frames)*capital_each. Good.

    total = capital_each * 3.0
    combined_met = _full_metrics(combined, total)
    s3_met = _full_metrics(all_s3, total)
    ref_met = _full_metrics(ref_led, total)
    mix_met = _full_metrics(mix, capital_each * 2.0)
    sleeve_mets = {name: _full_metrics(path, capital_each) for name, path in sleeves.items()}

    if shared:
        mix_native = _combine(
            {
                "futures_primary_A50": cmp._calendar_path(fut_led, start, end),
                "cfd_primary_A50": cmp._calendar_path(cfd_led, start, end),
            },
            start,
            end,
            capital_each,
            "mix_native",
        )
        if abs(float(mix_native["equity"].iloc[-1]) - KNOWN_MIX_TERMINAL) > 2.0:
            raise RuntimeError(f"shared mix terminal drifted: {mix_native['equity'].iloc[-1]}")
        s3_100 = _unit_nav_path(s3_nav, "S3_retain_0", 100_000.0, start, end)
        if abs(float(s3_100["equity"].iloc[-1]) - KNOWN_S3_100K_TERMINAL) > 2.0:
            raise RuntimeError(f"shared S3 $100k terminal drifted: {s3_100['equity'].iloc[-1]}")

    yearly = _year_board(combined, "combined")
    s3_year = _year_board(all_s3, "S3_retain_0_equal_capital")
    mix_year = _year_board(mix, "mix_dd50")
    sleeve_years = {name: _year_board(path, name) for name, path in sleeves.items()}
    episodes = _drawdown_episodes(combined)
    rolling = _rolling(combined)
    removal = _best_year_removal(yearly, float(combined_met["terminal_equity"]), total, start, end)
    compound = _compound(yearly, total)
    corr = _corr_table(combined)

    per_dollar_rows = [
        _per_dollar_row("combined_dd50_s3", combined, total, "combined"),
        _per_dollar_row("S3_retain_0_equal_capital", all_s3, total, "benchmark"),
        _per_dollar_row("REF_S3_rotation_equal_capital", ref_led, total, "benchmark"),
        _per_dollar_row("mix_dd50", mix, capital_each * 2.0, "mix"),
    ]
    for name, path in sleeves.items():
        per_dollar_rows.append(_per_dollar_row(name, path, capital_each, "sleeve"))
    if not shared:
        native_fut = cmp._calendar_path(fut_led, fut_start, fut_end)
        native_cfd = cmp._calendar_path(cfd_led, cfd_start, cfd_end)
        native_s3 = cmp._calendar_path(s3_led, s3_start, s3_end)
        per_dollar_rows.extend(
            [
                _per_dollar_row("futures_primary_A50_native", native_fut, capital_each, "native"),
                _per_dollar_row("cfd_primary_A50_native", native_cfd, capital_each, "native"),
                _per_dollar_row("S3_retain_0_native", native_s3, capital_each, "native"),
            ]
        )
    per_dollar = pd.DataFrame(per_dollar_rows)

    yearly.to_csv(pass_dir / "yearly_breakdown.csv", index=False)
    s3_year.to_csv(pass_dir / "yearly_s3_equal_capital.csv", index=False)
    mix_year.to_csv(pass_dir / "yearly_mix_dd50.csv", index=False)
    for name, frame in sleeve_years.items():
        frame.to_csv(pass_dir / f"yearly_{name}.csv", index=False)
    episodes.to_csv(pass_dir / "drawdown_episodes.csv", index=False)
    rolling.to_csv(pass_dir / "rolling_252d.csv", index=False)
    compound.to_csv(pass_dir / "compound.csv", index=False)
    combined.to_csv(pass_dir / "combined_daily.csv", index=False)
    mix.to_csv(pass_dir / "mix_daily.csv", index=False)
    all_s3.to_csv(pass_dir / "s3_equal_capital_daily.csv", index=False)
    per_dollar.to_csv(pass_dir / "per_dollar.csv", index=False)
    pd.DataFrame([combined_met]).to_csv(pass_dir / "full_sample_metrics.csv", index=False)
    pd.DataFrame([removal]).to_csv(pass_dir / "best_year_removal.csv", index=False)
    corr.to_csv(pass_dir / "sleeve_pnl_correlation.csv")
    for name, path in sleeves.items():
        path.to_csv(pass_dir / f"{name}_daily.csv", index=False)

    refs = {
        "S3 Retain 0 equal capital": all_s3.assign(capital_usd=total),
        "S3 annually rebalanced equal capital": ref_led.assign(capital_usd=total),
    }
    plot_sleeves = {name: path for name, path in sleeves.items()}
    _plots(pass_dir, combined, plot_sleeves, refs, yearly, f"{pass_name}: combined DD50 + S3")

    window = f"{start.date()} → {end.date()}"
    yearly_md = _yearly_md(yearly, s3_year, mix_year, window)
    (pass_dir / "YEARLY.md").write_text(yearly_md, encoding="utf-8")

    neg_years = yearly.loc[yearly["return_pct"] < 0, "year"].tolist()
    weakest = yearly.sort_values("return_pct").iloc[0]
    best = yearly.sort_values("return_pct", ascending=False).iloc[0]
    worst_roll = rolling.sort_values("return_pct").iloc[0] if not rolling.empty else None
    max_ep = episodes.iloc[0] if not episodes.empty else None
    beat_s3 = int((yearly["return_pct"].to_numpy() > s3_year["return_pct"].to_numpy()).sum()) if len(yearly) == len(s3_year) else None

    fut_net = float(sleeves["futures_primary_A50"]["equity"].iloc[-1] - capital_each)
    cfd_net = float(sleeves["cfd_primary_A50"]["equity"].iloc[-1] - capital_each)
    s3_net = float(sleeves["S3_retain_0"]["equity"].iloc[-1] - capital_each)
    comb_net = float(combined_met["net_usd"])

    robust = [
        f"# ROBUSTNESS_AUDIT — {pass_name}",
        "",
        rule + ".",
        "",
        "## Full sample",
        "",
        "| Metric | Combined | Equal-capital S3 Retain 0 | Equal-capital rebalanced S3 | Mix DD50 |",
        "|---|---:|---:|---:|---:|",
        f"| Terminal equity | {_money(float(combined_met['terminal_equity']))} | {_money(float(s3_met['terminal_equity']))} | {_money(float(ref_met['terminal_equity']))} | {_money(float(mix_met['terminal_equity']))} |",
        f"| Per start dollar | {combined_met['terminal_per_dollar']:.2f} | {s3_met['terminal_per_dollar']:.2f} | {ref_met['terminal_per_dollar']:.2f} | {mix_met['terminal_per_dollar']:.2f} |",
        f"| CAGR | {combined_met['cagr_pct']:.1f}% | {s3_met['cagr_pct']:.1f}% | {ref_met['cagr_pct']:.1f}% | {mix_met['cagr_pct']:.1f}% |",
        f"| Max MTM DD | {combined_met['mtm_dd_pct']:.1f}% | {s3_met['mtm_dd_pct']:.1f}% | {ref_met['mtm_dd_pct']:.1f}% | {mix_met['mtm_dd_pct']:.1f}% |",
        f"| Sharpe | {combined_met['sharpe']:.2f} | {s3_met['sharpe']:.2f} | {ref_met['sharpe']:.2f} | {mix_met['sharpe']:.2f} |",
        f"| Calmar | {combined_met['calmar']:.2f} | {s3_met['calmar']:.2f} | {ref_met['calmar']:.2f} | {mix_met['calmar']:.2f} |",
        f"| Time underwater | {int(combined_met['time_underwater_days'])}d | {int(s3_met['time_underwater_days'])}d | {int(ref_met['time_underwater_days'])}d | {int(mix_met['time_underwater_days'])}d |",
        "",
        "## Yearly consistency",
        "",
        f"- Negative combined years: **{len(neg_years)} / {len(yearly)}**" + (f" ({', '.join(str(y) for y in neg_years)})" if neg_years else ""),
        f"- Best year: **{int(best.year)}** {best.return_pct:.1f}% (net {_money(float(best.net_usd))})",
        f"- Weakest year: **{int(weakest.year)}** {weakest.return_pct:.1f}% (net {_money(float(weakest.net_usd))}, year MTM {weakest.mtm_dd_pct:.1f}%)",
    ]
    if beat_s3 is not None:
        robust.append(f"- Combined beat equal-capital S3 Retain 0 on calendar return in **{beat_s3} / {len(yearly)}** years.")
    robust += [
        "",
        "## Sleeve attribution",
        "",
        f"- Futures pool ends at {_money(float(sleeve_mets['futures_primary_A50']['terminal_equity']))} with {sleeve_mets['futures_primary_A50']['mtm_dd_pct']:.1f}% MTM DD.",
        f"- CFD pool ends at {_money(float(sleeve_mets['cfd_primary_A50']['terminal_equity']))} with {sleeve_mets['cfd_primary_A50']['mtm_dd_pct']:.1f}% MTM DD.",
        f"- S3 pool ends at {_money(float(sleeve_mets['S3_retain_0']['terminal_equity']))} with {sleeve_mets['S3_retain_0']['mtm_dd_pct']:.1f}% MTM DD.",
        f"- Combined MTM DD is {combined_met['mtm_dd_pct']:.1f}%.",
        f"- Futures net {_money(fut_net)} ({100.0 * fut_net / comb_net:.1f}% of combined net); CFD net {_money(cfd_net)} ({100.0 * cfd_net / comb_net:.1f}%); S3 net {_money(s3_net)} ({100.0 * s3_net / comb_net:.1f}%).",
        "",
        "Daily P&L correlation:",
        "",
        corr.to_string(),
        "",
        "## Drawdown episodes",
        "",
    ]
    if episodes.empty:
        robust.append("_No underwater episodes._")
    else:
        robust += ["| Peak | Trough | Recover | Days | DD |", "|---|---|---|---:|---:|"]
        for rec in episodes.itertuples(index=False):
            robust.append(f"| {rec.peak_date} | {rec.trough_date} | {rec.recover_date or 'open'} | {int(rec.days)} | {rec.dd_pct:.1f}% |")
    robust += ["", "## Rolling 252-session windows", ""]
    if worst_roll is None:
        robust.append("_Insufficient history for a 252-session window._")
    else:
        robust.append(f"- Worst 252-session return: **{worst_roll.return_pct:.1f}%** ending {pd.Timestamp(worst_roll.end_date).date()} with {worst_roll.mtm_dd_pct:.1f}% window MTM DD.")
        robust.append(f"- Best 252-session return: **{rolling['return_pct'].max():.1f}%**.")
    robust += [
        "",
        "## Best-year removal",
        "",
        f"- Removing **{removal['best_year']}** ({_money(removal['best_year_net_usd'])}) leaves terminal equity {_money(removal['terminal_without_best_year_usd'])} and CAGR {removal['cagr_without_best_year_pct']:.1f}%.",
        "",
        "## Per-dollar comparison",
        "",
    ]
    robust += _md_metrics_table(per_dollar)
    robust += [
        "",
        "## Limits",
        "",
        "- CFD results remain provisional because US30 monthly/Monday accounting gaps are unchanged.",
        "- Historical point-in-time margin schedules remain unavailable.",
        "- Sleeves are independent pools and are not rebalanced into each other.",
        "- $50k MNQ-weekly adaptive DD50 cannot open under the 25% buffer, so the futures sleeve uses the primary basket.",
        "- Unshared history holds reserved cash before a sleeve starts and freezes a sleeve after its tape ends.",
        "- This is a historical deep-check of frozen books, not an independent promotion.",
        "",
    ]
    robust_md = "\n".join(robust)
    (pass_dir / "ROBUSTNESS_AUDIT.md").write_text(robust_md, encoding="utf-8")

    summary = "\n".join(
        [
            f"# Combined DD50 + S3 deep-check — {pass_name}",
            "",
            "## Decision",
            "",
            f"**RESEARCH ONLY / PROVISIONAL.** Equal {_money(capital_each)} starts. {rule}. Window {window}. Total start {_money(total)}.",
            "",
            f"The combined book ends at **{_money(float(combined_met['terminal_equity']))} / {combined_met['cagr_pct']:.1f}% CAGR / {combined_met['mtm_dd_pct']:.1f}% max MTM DD / Sharpe {combined_met['sharpe']:.2f} / Calmar {combined_met['calmar']:.2f} / {combined_met['terminal_per_dollar']:.2f} per start dollar**.",
            f"Equal-capital S3 Retain 0 ends at **{_money(float(s3_met['terminal_equity']))} / {s3_met['cagr_pct']:.1f}% / {s3_met['mtm_dd_pct']:.1f}% / {s3_met['sharpe']:.2f} / {s3_met['calmar']:.2f} / {s3_met['terminal_per_dollar']:.2f} per dollar**.",
            f"Equal-capital annually rebalanced S3 ends at **{_money(float(ref_met['terminal_equity']))} / {ref_met['cagr_pct']:.1f}% / {ref_met['mtm_dd_pct']:.1f}% / {ref_met['sharpe']:.2f} / {ref_met['calmar']:.2f}**.",
            "",
            yearly_md,
            robust_md,
        ]
    )
    (pass_dir / "SUMMARY.md").write_text(summary, encoding="utf-8")

    return {
        "pass_name": pass_name,
        "shared": shared,
        "rule": rule,
        "start": start,
        "end": end,
        "capital_each": capital_each,
        "total": total,
        "combined": combined_met,
        "s3": s3_met,
        "ref": ref_met,
        "mix": mix_met,
        "sleeves": sleeve_mets,
        "yearly": yearly,
        "per_dollar": per_dollar,
        "episodes": episodes,
        "rolling": rolling,
        "removal": removal,
        "neg_years": neg_years,
        "weakest": weakest,
        "best": best,
        "worst_roll": worst_roll,
        "max_ep": max_ep,
        "corr": corr,
        "pass_dir": pass_dir,
        "yearly_md": yearly_md,
        "robust_md": robust_md,
        "fut_net": fut_net,
        "cfd_net": cfd_net,
        "s3_net": s3_net,
        "native": {
            "futures": (fut_start, fut_end),
            "cfd": (cfd_start, cfd_end),
            "s3": (s3_start, s3_end),
        },
    }


def _capital_rule(fut_base: pd.DataFrame, cfd_base: pd.DataFrame) -> Dict[str, float]:
    fut_im = float(fut_base.loc[fut_base["all_live"], "capacity_im"].iloc[0])
    cfd_im = float(cfd_base.loc[cfd_base["all_live"], "capacity_im"].iloc[0])
    fut_min = fut_im / (1.0 - BUFFER)
    cfd_full = cfd_im / (1.0 - BUFFER)
    # CFD A50 is operational at any positive capital because exposure is fractional.
    # The frozen DD50 mix funded CFD at the same $50k used by the futures open-minimum.
    cfd_operational = 1.0
    s3_min = 1.0
    mins = {
        "futures_primary_A50": fut_min,
        "cfd_primary_A50_operational": cfd_operational,
        "cfd_primary_A50_full_factor": cfd_full,
        "S3_retain_0": s3_min,
    }
    binding = max(fut_min, cfd_operational, s3_min)
    start_each = _round_thousand(binding)
    return {
        "futures_capacity_im": fut_im,
        "cfd_capacity_im": cfd_im,
        "futures_min_start": fut_min,
        "cfd_full_factor_min_start": cfd_full,
        "binding_min_start": binding,
        "start_each": start_each,
        **{f"min_{k}": v for k, v in mins.items()},
    }


def run(*, email: bool, run_id: Optional[str] = None) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    _append_dsr()
    rid = run_id or begin_run(
        run_class="deep_check",
        variant_slug="futures_cfd_s3_dd50_combined_deep_check",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=TRIAL_ID,
        meta={"research_only": True},
    )
    try:
        _progress("loading frozen futures, CFD, and S3 tapes")
        futures, cfd = ext._load_sleeves()
        fut_base = ext._basket(futures, ext.PRIMARY_WEIGHTS, "futures_primary")
        cfd_base = ext._basket(cfd, {k: 1 for k in cfd}, "cfd_primary")
        s3_nav = core._equity_nav(core.S3_PATH, "S3_retain_0")
        ref_nav = core._equity_nav(REF_PATH, "REF_S3_rotation")
        capital = _capital_rule(fut_base, cfd_base)
        capital_each = float(capital["start_each"])
        if abs(capital_each - 50_000.0) > 1e-9:
            raise RuntimeError(f"unexpected equal start capital {capital_each}")
        # Feasibility: futures must open one buffered book; CFD must be operational.
        fut_native = _native_window(fut_base)
        cfd_native = _native_window(cfd_base)
        s3_native = (pd.Timestamp(s3_nav.index.min()), pd.Timestamp(s3_nav.index.max()))
        probe_fut = _simulate_a50(fut_base, name="futures_primary", capital=capital_each, start=fut_native[0], end=fut_native[1], futures=True)
        probe_cfd = _simulate_a50(cfd_base, name="cfd_primary", capital=capital_each, start=cfd_native[0], end=cfd_native[1], futures=False)
        if int(probe_fut["operational"].max()) != 1:
            raise RuntimeError("futures A50 is not operational at the equal start capital")
        if int(probe_cfd["operational"].max()) != 1:
            raise RuntimeError("CFD A50 is not operational at the equal start capital")
        (HUB / "CAPITAL_RULE.json").write_text(json.dumps({**capital, "total_start": capital_each * 3.0, "futures_native": [str(fut_native[0].date()), str(fut_native[1].date())], "cfd_native": [str(cfd_native[0].date()), str(cfd_native[1].date())], "s3_native": [str(s3_native[0].date()), str(s3_native[1].date())]}, indent=2), encoding="utf-8")

        unshared = _run_pass(
            pass_name="pass_longest_unshared",
            shared=False,
            capital_each=capital_each,
            fut_base=fut_base,
            cfd_base=cfd_base,
            s3_nav=s3_nav,
            ref_nav=ref_nav,
            fut_native=fut_native,
            cfd_native=cfd_native,
            s3_native=s3_native,
        )
        shared = _run_pass(
            pass_name="pass_longest_shared",
            shared=True,
            capital_each=capital_each,
            fut_base=fut_base,
            cfd_base=cfd_base,
            s3_nav=s3_nav,
            ref_nav=ref_nav,
            fut_native=fut_native,
            cfd_native=cfd_native,
            s3_native=s3_native,
        )

        def _pass_block(result: Dict[str, object]) -> List[str]:
            c = result["combined"]
            s = result["s3"]
            r = result["ref"]
            m = result["mix"]
            return [
                f"## {result['pass_name']}",
                "",
                f"{result['rule']}. Window **{result['start'].date()} → {result['end'].date()}**.",
                "",
                f"| Book | Terminal | Per $1 | CAGR | Max DD | Sharpe | Calmar |",
                f"|---|---:|---:|---:|---:|---:|---:|",
                f"| Combined $50k×3 | {_money(float(c['terminal_equity']))} | {c['terminal_per_dollar']:.2f} | {c['cagr_pct']:.1f}% | {c['mtm_dd_pct']:.1f}% | {c['sharpe']:.2f} | {c['calmar']:.2f} |",
                f"| S3 Retain 0 equal capital | {_money(float(s['terminal_equity']))} | {s['terminal_per_dollar']:.2f} | {s['cagr_pct']:.1f}% | {s['mtm_dd_pct']:.1f}% | {s['sharpe']:.2f} | {s['calmar']:.2f} |",
                f"| Rebalanced S3 equal capital | {_money(float(r['terminal_equity']))} | {r['terminal_per_dollar']:.2f} | {r['cagr_pct']:.1f}% | {r['mtm_dd_pct']:.1f}% | {r['sharpe']:.2f} | {r['calmar']:.2f} |",
                f"| Mix DD50 $50k+$50k | {_money(float(m['terminal_equity']))} | {m['terminal_per_dollar']:.2f} | {m['cagr_pct']:.1f}% | {m['mtm_dd_pct']:.1f}% | {m['sharpe']:.2f} | {m['calmar']:.2f} |",
                "",
                f"Hub: [`{result['pass_name']}/SUMMARY.md`]({result['pass_name']}/SUMMARY.md).",
                "",
            ]

        summary_lines = [
            "# Combined futures + CFD DD50 + S3 Retain 0 deep-check",
            "",
            "## Decision",
            "",
            "**RESEARCH ONLY / PROVISIONAL.** Frozen books only. No strategy, demo, or production change.",
            "",
            "Each sleeve starts with **$50,000**. That is the primary-futures A50 minimum start of **$49,560** (one buffered integer book at $37,170 CME-proxy initial margin and a 25% free-equity buffer), rounded to the nearest thousand. CFD A50 and S3 Retain 0 are funded at the same amount. Total start capital is **$150,000**. Pools are independent and are not rebalanced into each other.",
            "",
            "Pass 1 uses the longest unshared history. Pass 2 uses the longest shared history. Per-dollar terminal wealth is reported so unequal windows can still be compared.",
            "",
        ]
        summary_lines += _pass_block(unshared)
        summary_lines += _pass_block(shared)
        summary_lines += [
            "## Interpretation",
            "",
            f"On the shared window the combined book trails S3 Retain 0 terminal wealth ({_money(float(shared['combined']['terminal_equity']))} versus {_money(float(shared['s3']['terminal_equity']))}) and wins on drawdown, Sharpe, and Calmar ({shared['combined']['mtm_dd_pct']:.1f}% / {shared['combined']['sharpe']:.2f} / {shared['combined']['calmar']:.2f} versus {shared['s3']['mtm_dd_pct']:.1f}% / {shared['s3']['sharpe']:.2f} / {shared['s3']['calmar']:.2f}). It also beats annually rebalanced S3 on terminal wealth, CAGR, drawdown, Sharpe, and Calmar.",
            f"On the unshared window S3 Retain 0 still has the most terminal wealth. The combined book's {unshared['combined']['mtm_dd_pct']:.1f}% max MTM DD is the still-open 2026 drawdown from the 2026-06-18 peak, driven by the S3 sleeve after the CFD tape ends on 2025-07-15.",
            "Unshared sleeve CAGRs on the union calendar are diluted by reserved cash before a sleeve starts. Use the native-window rows in `pass_longest_unshared/per_dollar.csv` for sleeve-only compounding.",
            "Research only. The shared-window risk reduction is historical and selection-conditioned; it is not a promotion.",
            "",
        ]
        summary_lines += [
            "## Capital rule",
            "",
            f"- Futures capacity IM: {_money(capital['futures_capacity_im'])}; buffered min start {_money(capital['futures_min_start'])}.",
            f"- CFD capacity IM: {_money(capital['cfd_capacity_im'])}; full 1.0 inception factor would need {_money(capital['cfd_full_factor_min_start'])}, but A50 CFD is fractional and was already run at $50k in the frozen mix.",
            f"- Equal start used: {_money(capital_each)} per sleeve.",
            "",
            "## Native coverage",
            "",
            f"- Futures primary all-live: {fut_native[0].date()} → {fut_native[1].date()}",
            f"- CFD primary all-live: {cfd_native[0].date()} → {cfd_native[1].date()}",
            f"- S3 Retain 0: {s3_native[0].date()} → {s3_native[1].date()}",
            "",
            "## Reproduction",
            "",
            "```bash",
            "export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src",
            "python -m live.futures_cfd_s3_dd50_combined_deep_check --email",
            "```",
            "",
        ]
        (HUB / "SUMMARY.md").write_text("\n".join(summary_lines), encoding="utf-8")
        pd.concat(
            [
                unshared["per_dollar"].assign(pass_name="pass_longest_unshared"),
                shared["per_dollar"].assign(pass_name="pass_longest_shared"),
            ],
            ignore_index=True,
        ).to_csv(HUB / "per_dollar_both_passes.csv", index=False)

        def _email_pass(result: Dict[str, object]) -> List[str]:
            c = result["combined"]
            s = result["s3"]
            r = result["ref"]
            weakest = result["weakest"]
            best = result["best"]
            worst_roll = result["worst_roll"]
            max_ep = result["max_ep"]
            removal = result["removal"]
            return [
                f"## {result['pass_name']}",
                f"Window: {result['start'].date()} → {result['end'].date()}",
                result["rule"],
                f"Combined: {_money(float(c['terminal_equity']))} / {c['cagr_pct']:.1f}% CAGR / {c['mtm_dd_pct']:.1f}% DD / Sharpe {c['sharpe']:.2f} / Calmar {c['calmar']:.2f} / {c['terminal_per_dollar']:.2f} per $1",
                f"S3 Retain 0 equal capital: {_money(float(s['terminal_equity']))} / {s['cagr_pct']:.1f}% / {s['mtm_dd_pct']:.1f}% / {s['sharpe']:.2f} / {s['calmar']:.2f} / {s['terminal_per_dollar']:.2f} per $1",
                f"Rebalanced S3 equal capital: {_money(float(r['terminal_equity']))} / {r['cagr_pct']:.1f}% / {r['mtm_dd_pct']:.1f}% / {r['sharpe']:.2f} / {r['calmar']:.2f}",
                f"Negative combined years: {len(result['neg_years'])} / {len(result['yearly'])}",
                f"Weakest year: {int(weakest.year)} {weakest.return_pct:.1f}% (year MTM {weakest.mtm_dd_pct:.1f}%)",
                f"Best year: {int(best.year)} {best.return_pct:.1f}%",
                f"Sleeve nets: futures {_money(result['fut_net'])}, CFD {_money(result['cfd_net'])}, S3 {_money(result['s3_net'])}",
                f"Max DD episode: {max_ep.dd_pct:.1f}% trough {max_ep.trough_date}" if max_ep is not None else "Max DD episode: n/a",
                f"Worst 252-session return: {worst_roll.return_pct:.1f}% ending {pd.Timestamp(worst_roll.end_date).date()}" if worst_roll is not None else "Worst 252-session return: n/a",
                f"Removing {removal['best_year']} leaves terminal {_money(removal['terminal_without_best_year_usd'])} and CAGR {removal['cagr_without_best_year_pct']:.1f}%",
                "",
                result["yearly_md"].strip(),
                "",
            ]

        email_body = "\n".join(
            [
                "potions: combined futures + CFD DD50 + S3 Retain 0 deep-check",
                "",
                f"Hub: {HUB.relative_to(REPO)}",
                "Book: independent $50k primary futures A50 + $50k CFD A50 + $50k S3 Retain 0",
                "Capital rule: futures A50 min start $49,560 rounded to $50,000; CFD and S3 funded equally",
                "Total start: $150,000",
                "",
                *_email_pass(unshared),
                *_email_pass(shared),
                "Shared window: combined trails S3 Retain 0 terminal wealth and leads on drawdown, Sharpe, and Calmar. Combined also beats annually rebalanced S3 on terminal wealth, CAGR, drawdown, Sharpe, and Calmar.",
                "Unshared window: S3 Retain 0 still has the most terminal wealth. Combined max DD is the still-open 2026 S3-driven drawdown from the 2026-06-18 peak.",
                "Stance: research only / provisional. CFD accounting gaps, missing point-in-time margins, and selection conditioning remain.",
                "S3 Retain 0 remains the passive wealth book with the highest terminal wealth on the shared $100k window; this combined book is a diversification check, not a promotion.",
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        html = plain_to_html(email_body, title="Combined DD50 + S3 deep-check")
        (HUB / "EMAIL.html").write_text(html, encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "research_only": True,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "capital_each": capital_each,
                    "unshared": unshared["combined"],
                    "shared": shared["combined"],
                    "hub": str(HUB.relative_to(REPO)),
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

        shared_year = shared["yearly"]
        complete_run(
            rid,
            net_usd=float(shared["combined"]["net_usd"]),
            stress_dd_usd=float(shared["combined"]["stress_dd_usd"]),
            close_mtm_dd_usd=float(shared["combined"]["stress_dd_usd"]),
            ns=float(shared["combined"]["ns"]),
            sharpe=float(shared["combined"]["sharpe"]),
            sortino=float(shared["combined"]["sortino"]),
            calmar=float(shared["combined"]["calmar"]),
            parmar=float(shared["combined"]["calmar"]),
            trades=int(len(shared_year)),
            n_years=int(len(shared_year)),
            avg_yearly_net=float(shared_year["net_usd"].mean()),
            avg_yearly_ns=float(shared_year["net_over_stress"].mean()),
            yearly_csv_path=shared["pass_dir"] / "yearly_breakdown.csv",
            equity_curve_path=shared["pass_dir"] / "combined_daily.csv",
            replay_start=str(shared["start"].date()),
            replay_end=str(shared["end"].date()),
            notes="Combined $50k futures A50 + $50k CFD A50 + $50k S3 Retain 0 deep-check; shared-window metrics",
        )
        log_run(
            run_class="deep_check",
            variant_slug="futures_cfd_s3_dd50_combined_deep_check_unshared",
            instrument="MULTI",
            hub_path=str(HUB.relative_to(REPO)),
            dsr_trial_id=TRIAL_ID,
            net_usd=float(unshared["combined"]["net_usd"]),
            stress_dd_usd=float(unshared["combined"]["stress_dd_usd"]),
            close_mtm_dd_usd=float(unshared["combined"]["stress_dd_usd"]),
            ns=float(unshared["combined"]["ns"]),
            sharpe=float(unshared["combined"]["sharpe"]),
            sortino=float(unshared["combined"]["sortino"]),
            calmar=float(unshared["combined"]["calmar"]),
            parmar=float(unshared["combined"]["calmar"]),
            trades=int(len(unshared["yearly"])),
            n_years=int(len(unshared["yearly"])),
            avg_yearly_net=float(unshared["yearly"]["net_usd"].mean()),
            avg_yearly_ns=float(unshared["yearly"]["net_over_stress"].mean()),
            yearly_csv_path=unshared["pass_dir"] / "yearly_breakdown.csv",
            equity_curve_path=unshared["pass_dir"] / "combined_daily.csv",
            replay_start=str(unshared["start"].date()),
            replay_end=str(unshared["end"].date()),
            notes="Combined $50k futures A50 + $50k CFD A50 + $50k S3 Retain 0 deep-check; unshared-window metrics",
        )
        _update_dsr("peek_complete")

        if email:
            send_email(
                subject="potions: combined futures + CFD DD50 + S3 Retain 0 deep-check",
                body=email_body,
                html=html,
                attachments=[
                    HUB / "SUMMARY.md",
                    unshared["pass_dir"] / "SUMMARY.md",
                    shared["pass_dir"] / "SUMMARY.md",
                    HUB / "per_dollar_both_passes.csv",
                    unshared["pass_dir"] / "charts" / "equity.png",
                    unshared["pass_dir"] / "charts" / "per_dollar.png",
                    shared["pass_dir"] / "charts" / "equity.png",
                    shared["pass_dir"] / "charts" / "per_dollar.png",
                    shared["pass_dir"] / "charts" / "drawdown.png",
                ],
            )
            print("email sent", flush=True)
        _progress("deep-check complete")
        return HUB
    except Exception:
        fail_run(rid, traceback.format_exc())
        (HUB / "ERROR.txt").write_text(traceback.format_exc(), encoding="utf-8")
        _update_dsr("peek_fail")
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    run(email=bool(args.email) and not args.no_email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
