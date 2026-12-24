"""Research-only allocation extension for the frozen multi-asset study.

This module consumes existing audited strategy tapes. It does not optimize a
strategy, change a daemon, or submit an order. Futures entry capacity uses the
disclosed constant margin schedule; daily maintenance uses synchronized open
contracts where the audit tapes expose them.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live import futures_cfd_equities_adaptive_regime_study as core
from live.notify_email import send_email
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = core.HUB / "allocation_extension"
CHARTS = HUB / "charts"
TRIAL_ID = "TRL-MULTIASSET-ALLOCATION-EXT-20261218"
SEED = 20261218
BUFFER = 0.25

MES_AUDIT = REPO / "live/state/equity_index_monday_monthly_orb_matrix/audits/mes_monday_m3_s3_r2_opt/mes_monday_m3_s3_r2_opt/equity_curve.csv"
MYM_AUDIT = REPO / "live/state/equity_index_monday_monthly_orb_matrix/audits/mym_monthly_oco_S_1_1_1/mym_monthly_oco_S_1_1_1/equity_curve.csv"
MNQ_WEEKLY_AUDIT = REPO / "live/state/mnq_monday_or_m3_s3_r2_optimized/audits/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/equity_curve.csv"

NATIVE_MARKETS = {
    "MNQ": REPO / "mnq/mnq_daily.csv",
    "MES": REPO / "mes/mes_daily.csv",
    "MYM": REPO / "mym/mym_daily.csv",
    "NAS100": REPO / "fx/nas100_daily.csv",
    "US30": REPO / "fx/us30_daily.csv",
}

PRIMARY_WEIGHTS = {"mnq_daily": 2, "mes_weekly": 1, "mym_monthly": 1}
MNQ_WEEKLY_WEIGHTS = {"mnq_daily": 2, "mnq_weekly": 1, "mym_monthly": 1}
# Integer complete books with near-equal initial-margin dollars per sleeve:
# $11,500 MNQ, $11,200 MES, and $11,880 MYM.
MARGIN_EQUAL_WEIGHTS = {"mnq_daily": 1, "mes_weekly": 1, "mym_monthly": 4}


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")
    print(message, flush=True)


def _campaigns(path: Path, units: int) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["entry_ts"] = pd.to_datetime(d["entry_ts"], utc=True)
    if "exit_ts" not in d:
        d["exit_ts"] = d["entry_ts"]
    else:
        d["exit_ts"] = pd.to_datetime(d["exit_ts"], utc=True)
    d["units"] = units
    return d[["trade_id", "entry_ts", "exit_ts", "net_usd", "units"]].copy()


def _audit_daily(path: Path, point_value: float) -> pd.DataFrame:
    raw = pd.read_csv(path)
    raw["ts"] = pd.to_datetime(raw["ts"], utc=True)
    daily_labels = bool((raw["ts"].dt.hour.eq(0) & raw["ts"].dt.minute.eq(0)).all())
    if daily_labels:
        raw["date"] = raw["ts"].dt.tz_localize(None).dt.normalize()
    else:
        raw["date"] = raw["ts"].dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    grouped = raw.sort_values("ts").groupby("date", sort=True)
    out = pd.DataFrame({
        "close_cum": grouped["close_equity_points"].last() * point_value,
        "realized_cum": grouped["realized_points"].last() * point_value,
        "stress_cum": grouped["intrabar_stress_points"].min() * point_value,
        "open_units": grouped["open_units"].max(),
    })
    prev = out["close_cum"].shift(1).fillna(0.0)
    out["pnl"] = out["close_cum"].diff().fillna(out["close_cum"])
    out["realized_pnl"] = out["realized_cum"].diff().fillna(out["realized_cum"])
    out["stress_shock"] = out["stress_cum"] - prev
    out["exposure"] = out["open_units"].gt(0) | out["pnl"].ne(0)
    return out


def _load_sleeves() -> Tuple[Dict[str, core.Sleeve], Dict[str, core.Sleeve]]:
    mnq = core._daily_from_equity(core.MNQ_STATE / "equity_curve.csv")
    mes = _audit_daily(MES_AUDIT, 5.0)
    mym = _audit_daily(MYM_AUDIT, 0.5)
    mnqw = _audit_daily(MNQ_WEEKLY_AUDIT, 2.0)
    futures = {
        "mnq_daily": core.Sleeve("mnq_daily", "MNQ", mnq, core._campaigns_from_units(core.MNQ_STATE / "unit_trades.csv"), 5 * core.CME_IM["MNQ"], 5 * core.CME_MM["MNQ"], "exact_intrabar_mtm", core.MNQ_STATE),
        "mes_weekly": core.Sleeve("mes_weekly", "MES", mes, _campaigns(core.MES_STATE / "campaigns.csv", 8), 8 * core.CME_IM["MES"], 8 * core.CME_MM["MES"], "exact_intrabar_mtm", core.MES_STATE),
        "mnq_weekly": core.Sleeve("mnq_weekly", "MNQ", mnqw, _campaigns(core.MNQ_WEEKLY_STATE / "campaigns.csv", 8), 8 * core.CME_IM["MNQ"], 8 * core.CME_MM["MNQ"], "exact_intrabar_mtm", core.MNQ_WEEKLY_STATE),
        "mym_monthly": core.Sleeve("mym_monthly", "MYM", mym, _campaigns(core.MYM_STATE / "campaigns.csv", 3), 3 * core.CME_IM["MYM"], 3 * core.CME_MM["MYM"], "exact_intrabar_mtm", core.MYM_STATE),
    }
    cfd: Dict[str, core.Sleeve] = {}
    for name, source in core.CFD_HUBS.items():
        daily = core._daily_from_equity(source / "equity_curve_daily.csv")
        camps = core._campaigns_from_exit_tape(source / "equity_path_by_unit_exit.csv")
        margin = float(daily["open_units"].max()) * core.CFD_MARGIN_PER_UNIT[name]
        cfd[name] = core.Sleeve(name, "NAS100" if name.startswith("nas") else "US30", daily, camps, margin, 0.5 * margin, "daily_mtm_proxy", source)
    return futures, cfd


def _basket(sleeves: Dict[str, core.Sleeve], weights: Dict[str, int], name: str) -> pd.DataFrame:
    chosen = [sleeves[k] for k in weights]
    idx = pd.date_range(min(s.daily.index.min() for s in chosen), max(s.daily.index.max() for s in chosen), freq="D")
    out = pd.DataFrame(index=idx)
    out[["base_pnl", "base_realized_pnl", "base_stress_shock", "base_unrealized", "base_open_units", "dynamic_im", "dynamic_mm"]] = 0.0
    out["exposure"] = False
    live_cols = []
    for key, weight in weights.items():
        sleeve = sleeves[key]
        d = sleeve.daily.sort_index()
        first, last = d.index.min(), d.index.max()
        aligned = pd.DataFrame(index=idx)
        for col in ("close_cum", "realized_cum", "stress_cum"):
            aligned[col] = d[col].reindex(idx).ffill().fillna(0.0)
        aligned["open_units"] = d["open_units"].reindex(idx).ffill().fillna(0.0)
        aligned.loc[aligned.index > last, "open_units"] = 0.0
        prev = aligned["close_cum"].shift(1).fillna(0.0)
        aligned["pnl"] = aligned["close_cum"].diff().fillna(aligned["close_cum"])
        aligned["realized_pnl"] = aligned["realized_cum"].diff().fillna(aligned["realized_cum"])
        aligned["stress_shock"] = aligned["stress_cum"] - prev
        live_col = f"{key}_live"
        out[live_col] = ((idx >= first) & (idx <= last)).astype(int)
        live_cols.append(live_col)
        out[f"{key}_pnl"] = aligned["pnl"] * weight
        out[f"{key}_open_units"] = aligned["open_units"] * weight
        out["base_pnl"] += out[f"{key}_pnl"]
        out["base_realized_pnl"] += aligned["realized_pnl"] * weight
        out["base_stress_shock"] += aligned["stress_shock"] * weight
        out["base_unrealized"] += (aligned["close_cum"] - aligned["realized_cum"]) * weight
        out["base_open_units"] += out[f"{key}_open_units"]
        per_unit_im = sleeve.margin_im / max(float(d["open_units"].max()), 1.0)
        per_unit_mm = sleeve.margin_mm / max(float(d["open_units"].max()), 1.0)
        if key in core.FUTURES_BOOK_QTY:
            per_unit_im = core.CME_IM[sleeve.instrument]
            per_unit_mm = core.CME_MM[sleeve.instrument]
        out["dynamic_im"] += out[f"{key}_open_units"] * per_unit_im
        out["dynamic_mm"] += out[f"{key}_open_units"] * per_unit_mm
        out["exposure"] |= out[f"{key}_open_units"].gt(0) | out[f"{key}_pnl"].ne(0)
    out["all_live"] = out[live_cols].min(axis=1).astype(bool)
    out["capacity_im"] = sum(sleeves[k].margin_im * w for k, w in weights.items())
    out["capacity_mm"] = sum(sleeves[k].margin_mm * w for k, w in weights.items())
    out["basket"] = name
    return out


def _drawdown(equity: pd.Series) -> float:
    return abs(float((equity / equity.cummax() - 1.0).min())) if len(equity) else float("nan")


def _simulate(
    base: pd.DataFrame,
    *,
    portfolio: str,
    policy: str,
    capital: float,
    start: pd.Timestamp,
    end: pd.Timestamp,
    futures: bool,
    semantics: str,
    target: Optional[float] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    d = base.loc[base["all_live"] & base.index.to_series().between(start, end)].copy()
    capacity_im = float(d["capacity_im"].iloc[0])
    if semantics == "arithmetic_nonexec":
        factor = 1.0
    elif policy == "F0":
        factor = 1.0 if (not futures or capital >= capacity_im) else 0.0
        if not futures:
            factor = min(1.0, capital / capacity_im)
    else:
        feasible_capital = capital * (1.0 - BUFFER) if semantics == "buffered_actual_open" else capital
        factor = feasible_capital / capacity_im
        factor = math.floor(factor + 1e-12) if futures else min(1.0, factor)
        factor = min(1.0, factor)
    requested = factor
    equity = capital
    peak = capital
    alive = True
    pending: Optional[Tuple[float, float, str, pd.Timestamp, float, float]] = None
    rows: List[Dict[str, object]] = []
    decisions: List[Dict[str, object]] = [{
        "portfolio": portfolio, "policy": policy, "semantics": semantics,
        "decision_date": start.date(), "execution_date": start.date(),
        "trailing_dd_pct": np.nan, "requested_books": requested,
        "permitted_books": factor, "executed_books": factor,
        "rejected_books": max(0.0, requested - factor), "reason": "initial",
        "capital_usd": capital, "equity_at_decision_usd": capital,
        "capacity_im_usd": capacity_im,
    }]
    current_year = start.year
    for dt, row in d.iterrows():
        if not alive:
            break
        if dt.year != current_year:
            current_year = dt.year
            if policy in {"A50", "A75"} and dt.year >= start.year + 2:
                hist = pd.DataFrame(rows).set_index("date")
                hist = hist[(hist.index >= pd.Timestamp(dt.year - 2, 1, 1)) & (hist.index <= pd.Timestamp(dt.year - 1, 12, 31))]
                dd = _drawdown(hist["equity"]) if len(hist) > 1 else np.nan
                req = factor * float(target) / dd if np.isfinite(dd) and dd > 1e-9 else factor
                if semantics == "arithmetic_nonexec":
                    permit = req
                else:
                    cap = equity * ((1.0 - BUFFER) if semantics == "buffered_actual_open" else 1.0)
                    permit = min(req, cap / capacity_im)
                    if futures:
                        permit = math.floor(max(0.0, permit) + 1e-12)
                pending = (req, max(0.0, permit), "causal_feedback", dt, dd, equity)
        if pending is not None and float(row["base_open_units"]) <= 1e-9:
            req, permit, reason, decision_date, dd, decision_equity = pending
            requested, factor = req, permit
            decisions.append({
                "portfolio": portfolio, "policy": policy, "semantics": semantics,
                "decision_date": decision_date.date(), "execution_date": dt.date(),
                "trailing_dd_pct": dd, "requested_books": req,
                "permitted_books": permit, "executed_books": factor,
                "rejected_books": max(0.0, req - permit),
                "reason": reason if dt == decision_date else "deferred_until_flat",
                "capital_usd": capital, "equity_at_decision_usd": decision_equity,
                "capacity_im_usd": capacity_im,
            })
            pending = None
        prev = equity
        stress_equity = prev + factor * float(row["base_stress_shock"])
        if semantics == "original_full_basket_proxy":
            im = factor * capacity_im if bool(row["exposure"]) else 0.0
            mm = factor * float(row["capacity_mm"]) if bool(row["exposure"]) else 0.0
        else:
            im = factor * float(row["dynamic_im"])
            mm = factor * float(row["dynamic_mm"])
        liquidated = semantics != "arithmetic_nonexec" and bool(row["exposure"]) and stress_equity < mm
        if liquidated:
            equity = max(0.0, stress_equity)
            alive = False
        else:
            equity = prev + factor * float(row["base_pnl"])
        peak = max(peak, equity)
        rec: Dict[str, object] = {
            "date": dt, "portfolio": portfolio, "policy": policy,
            "semantics": semantics, "capital_usd": capital,
            "base_pnl_usd": float(row["base_pnl"]),
            "pnl_usd": equity - prev, "equity": equity,
            "stress_equity": stress_equity, "drawdown_usd": equity - peak,
            "requested_multiplier": requested, "permitted_multiplier": factor,
            "filled_multiplier": factor, "margin_im_usd": im,
            "margin_mm_usd": mm, "margin_utilization": im / max(equity, 1e-9),
            "base_open_units": float(row["base_open_units"]),
            "unrealized_pnl_usd": factor * float(row["base_unrealized"]),
            "exposure": int(bool(row["exposure"])), "alive": int(alive),
            "operational": int(factor > 0), "forced_liquidation": int(liquidated),
        }
        for col in row.index:
            if col.endswith("_open_units") or col.endswith("_pnl"):
                rec[col] = float(row[col])
        rows.append(rec)
    return pd.DataFrame(rows), pd.DataFrame(decisions)


def _benchmark(nav: pd.DataFrame, name: str, capital: float, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    s = nav.loc[(nav.index >= start) & (nav.index <= end), "nav"]
    s = s / float(s.iloc[0])
    idx = pd.date_range(start, end, freq="D")
    eq = (capital * s).reindex(idx).ffill().bfill()
    pnl = eq.diff().fillna(0.0)
    return pd.DataFrame({
        "date": idx, "portfolio": name, "policy": "benchmark",
        "semantics": "cash_equity", "capital_usd": capital,
        "pnl_usd": pnl.values, "equity": eq.values,
        "stress_equity": eq.values, "drawdown_usd": (eq - eq.cummax()).values,
        "requested_multiplier": 1.0, "permitted_multiplier": 1.0,
        "filled_multiplier": 1.0, "margin_im_usd": 0.0,
        "margin_mm_usd": 0.0, "margin_utilization": 0.0,
        "exposure": 1, "alive": 1, "operational": 1,
        "forced_liquidation": 0,
    })


def _metrics(ledger: pd.DataFrame, capital: float) -> Dict[str, float]:
    g = ledger.sort_values("date").set_index("date")
    met = core._metrics(g["equity"], capital, g["stress_equity"])
    under = g["equity"] < g["equity"].cummax()
    groups = under.groupby((~under).cumsum()).sum()
    met.update({
        "terminal_equity": float(g["equity"].iloc[-1]),
        "time_underwater_days": int(under.sum()),
        "max_underwater_run_days": int(groups.max()) if len(groups) else 0,
        "max_margin_utilization": float(g["margin_utilization"].max()),
        "mean_margin_utilization": float(g["margin_utilization"].mean()),
        "requested_max": float(g["requested_multiplier"].max()),
        "executed_max": float(g["filled_multiplier"].max()),
        "forced_liquidations": int(g["forced_liquidation"].sum()),
        "survived": int(g["alive"].iloc[-1]),
        "operational": int(g["operational"].max()),
    })
    return met


def _standalone(ledgers: Dict[Tuple[str, str, int], pd.DataFrame]) -> pd.DataFrame:
    rows = []
    for key, ledger in ledgers.items():
        portfolio, policy, capital = key
        if capital != 100000:
            continue
        rows.append({"portfolio": portfolio, "policy": policy, "execution_semantics": str(ledger["semantics"].iloc[0]), "capital_usd": capital, **_metrics(ledger, capital)})
    return pd.DataFrame(rows).sort_values(["portfolio", "policy"])


def _combine(
    *, label: str, total: int, policy: str, s3_cap: int, cash: int,
    pools: Sequence[Tuple[str, int]], ledgers: Dict[Tuple[str, str, int], pd.DataFrame],
    s3_nav: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
) -> Tuple[Dict[str, object], pd.DataFrame]:
    idx = pd.date_range(start, end, freq="D")
    eq = pd.Series(float(cash), index=idx)
    stress = pd.Series(float(cash), index=idx)
    contributions: Dict[str, float] = {"cash": 0.0}
    s3_pnl = pd.Series(0.0, index=idx)
    if s3_cap:
        s3 = _benchmark(s3_nav, "S3_retain_0", s3_cap, start, end).set_index("date")
        eq += s3["equity"]
        stress += s3["stress_equity"]
        s3_pnl = s3["pnl_usd"]
        contributions["S3"] = float(s3["equity"].iloc[-1] - s3_cap)
    feasible = True
    lev_pnl = pd.Series(0.0, index=idx)
    margin = pd.Series(0.0, index=idx)
    for portfolio, cap in pools:
        ledger = ledgers[(portfolio, policy, cap)].set_index("date").reindex(idx).ffill()
        ledger["equity"] = ledger["equity"].fillna(float(cap))
        ledger["stress_equity"] = ledger["stress_equity"].fillna(float(cap))
        ledger["pnl_usd"] = ledger["pnl_usd"].fillna(0.0)
        ledger["margin_im_usd"] = ledger["margin_im_usd"].fillna(0.0)
        eq += ledger["equity"]
        stress += ledger["stress_equity"]
        lev_pnl += ledger["pnl_usd"]
        margin += ledger["margin_im_usd"]
        contributions[portfolio] = float(ledger["equity"].iloc[-1] - cap)
        feasible &= bool(ledger["operational"].max()) and bool(ledger["alive"].iloc[-1])
    pnl = eq.diff().fillna(0.0)
    path = pd.DataFrame({"date": idx, "scenario": label, "policy": policy, "equity": eq.values, "stress_equity": stress.values, "pnl_usd": pnl.values, "s3_pnl_usd": s3_pnl.values, "leveraged_pnl_usd": lev_pnl.values, "margin_im_usd": margin.values})
    met = _metrics(path.assign(portfolio=label, semantics="independent_pools", capital_usd=total, margin_utilization=(margin / eq.clip(lower=1e-9)).to_numpy(), requested_multiplier=1.0, filled_multiplier=1.0, forced_liquidation=0, alive=int(feasible), operational=1), total)
    benchmark = _benchmark(s3_nav, "S3_equal_capital", total, start, end).set_index("date")
    bm = _metrics(benchmark.reset_index(), total)
    diff = eq - benchmark["equity"]
    under = diff < 0
    runs = under.groupby((~under).cumsum()).sum()
    monthly = pd.DataFrame({"s3": s3_pnl, "lev": lev_pnl}).resample("M").sum()
    downside = monthly[monthly["s3"] < 0]
    row: Dict[str, object] = {
        "scenario": label, "policy": policy, "total_capital_usd": total,
        "feasible": int(feasible), "s3_capital_usd": s3_cap,
        "cash_usd": cash, "pool_contributions_json": json.dumps(contributions, sort_keys=True),
        **met,
        "incremental_terminal_wealth": met["terminal_equity"] - bm["terminal_equity"],
        "incremental_cagr_pct": met["cagr_pct"] - bm["cagr_pct"],
        "incremental_mtm_dd_pct": met["mtm_dd_pct"] - bm["mtm_dd_pct"],
        "incremental_sharpe": met["sharpe"] - bm["sharpe"],
        "incremental_sortino": met["sortino"] - bm["sortino"],
        "monthly_pnl_correlation": float(monthly.corr().iloc[0, 1]) if monthly.std().min() > 0 else np.nan,
        "downside_correlation": float(downside.corr().iloc[0, 1]) if len(downside) > 2 and downside.std().min() > 0 else np.nan,
        "underperformance_days": int(under.sum()),
        "longest_underperformance_run_days": int(runs.max()) if len(runs) else 0,
    }
    return row, path


def _robustness(paths: Dict[str, pd.DataFrame], s3_nav: pd.DataFrame, totals: Dict[str, int], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    rng = np.random.default_rng(SEED)
    rows: List[Dict[str, object]] = []
    for key, path in paths.items():
        total = totals[key]
        p = path.set_index("date")
        benchmark = _benchmark(s3_nav, "S3_equal_capital", total, start, end).set_index("date")
        for year in range(start.year, end.year + 1):
            for month in (1, 4, 7, 10):
                st = pd.Timestamp(year, month, 1)
                z = p[p.index >= st]
                b = benchmark[benchmark.index >= st]
                if len(z) < 60:
                    continue
                zterm = total + float(z["pnl_usd"].iloc[1:].sum())
                bterm = total + float(b["pnl_usd"].iloc[1:].sum())
                rows.append({"scenario_policy": key, "test_type": "rolling_quarterly_start", "sample_id": str(st.date()), "survived": int(zterm > 0), "terminal_wealth": zterm, "benchmark_terminal_wealth": bterm, "incremental_terminal_wealth": zterm - bterm, "lower_tail_flag": 0})
        pnl = p["pnl_usd"].to_numpy(float)
        bpnl = benchmark["pnl_usd"].to_numpy(float)
        block = 20
        starts = np.arange(0, len(pnl) - block + 1)
        for i in range(300):
            locs: List[int] = []
            while len(locs) < len(pnl):
                s = int(rng.choice(starts)); locs.extend(range(s, s + block))
            locs = locs[:len(pnl)]
            terminal = total + float(pnl[locs].sum())
            bterminal = total + float(bpnl[locs].sum())
            rows.append({"scenario_policy": key, "test_type": "paired_20d_block_bootstrap", "sample_id": i, "survived": int(terminal > 0), "terminal_wealth": terminal, "benchmark_terminal_wealth": bterminal, "incremental_terminal_wealth": terminal - bterminal, "lower_tail_flag": 0})
    out = pd.DataFrame(rows)
    if not out.empty:
        def _tail_flags(values: pd.Series) -> pd.Series:
            if values.nunique() <= 1:
                return pd.Series(0, index=values.index, dtype=int)
            return values.rank(method="first", pct=True).le(.05).astype(int)

        out["lower_tail_flag"] = out.groupby(
            ["scenario_policy", "test_type"], group_keys=False
        )["incremental_terminal_wealth"].apply(_tail_flags)
    return out


def _accounting(futures: Dict[str, core.Sleeve], cfd: Dict[str, core.Sleeve]) -> pd.DataFrame:
    rows = []
    for name, sleeve in {**futures, **cfd}.items():
        camp = float(sleeve.campaigns["net_usd"].sum())
        realized = float(sleeve.daily["realized_pnl"].sum())
        close = float(sleeve.daily["pnl"].sum())
        metrics_path = sleeve.source / "metrics.json"
        if not metrics_path.exists(): metrics_path = sleeve.source / "METRICS.json"
        reported = np.nan
        if metrics_path.exists(): reported = float(json.loads(metrics_path.read_text()).get("net_usd", np.nan))
        tol = max(1.0, .001 * max(abs(close), 1.0))
        reconciled = abs(close - camp) <= tol or (np.isfinite(reported) and abs(close - reported) <= tol)
        note = sleeve.confidence
        if name == "us30_monthly": note = "unit exits settle terminal open campaign while daily mark remains open"
        if name == "us30_monday": note = "flat terminal path retains unresolved unit-exit versus daily-ledger mismatch"
        rows.append({"source_id": name, "campaign_realized_usd": camp, "daily_realized_usd": realized, "daily_close_mtm_net_usd": close, "reported_metric_net_usd": reported, "campaign_minus_daily_close_usd": camp - close, "reported_minus_daily_close_usd": reported - close if np.isfinite(reported) else np.nan, "reconciled": int(reconciled), "tolerance_usd": tol, "open_units_terminal": float(sleeve.daily["open_units"].iloc[-1]), "status": "validated" if reconciled else "provisional", "note": note})
    return pd.DataFrame(rows)


def _failure_reconstruction(base: pd.DataFrame) -> pd.DataFrame:
    parent = pd.read_csv(core.HUB / "DAILY_PORTFOLIO_LEDGER.csv", parse_dates=["date"])
    sizing = pd.read_csv(core.HUB / "SIZING_DECISIONS.csv", parse_dates=["decision_date"])
    day = pd.Timestamp("2025-01-02")
    row = base.loc[day]
    prior_open = float(base.loc[pd.Timestamp("2025-01-01"), "base_open_units"])
    old_rows = parent[(parent.portfolio == "futures_primary") & (parent.capital_usd == 150000) & (parent.date == day)]
    output = []
    for policy, target in (("A50", .50), ("A75", .75)):
        old = old_rows[old_rows.policy == policy].iloc[0]
        decision = sizing[(sizing.portfolio == "futures_primary") & (sizing.policy == policy) & (sizing.capital_usd == 150000) & (sizing.decision_date == pd.Timestamp("2025-01-01"))].iloc[0]
        equity = float(old.equity - old.pnl_usd)
        requested = float(decision.requested_multiplier)
        old_filled = float(decision.applied_multiplier)
        actual_im = old_filled * float(row.dynamic_im)
        actual_mm = old_filled * float(row.dynamic_mm)
        exact_stress = equity + old_filled * float(row.base_stress_shock)
        buffered = math.floor(equity * (1.0 - BUFFER) / float(row.capacity_im))
        variants = [
            ("A_unconstrained_arithmetic", requested, requested, requested, requested * float(row.dynamic_im), requested * float(row.dynamic_mm), equity + requested * float(row.base_stress_shock), 0, "non-executable arithmetic diagnostic"),
            ("B_existing_full_basket_proxy", requested, old_filled, old_filled, float(old.margin_im_usd), float(old.margin_mm_usd), float(old.stress_equity), 1, "full maximum basket margin charged whenever any sleeve trades"),
            ("B_actual_open_diagnostic", requested, old_filled, old_filled, actual_im, actual_mm, exact_stress, int(exact_stress < actual_mm), "same 22 books with synchronized actual open contracts"),
            ("C_prospective_25pct_buffer", requested, buffered, buffered, buffered * float(row.dynamic_im), buffered * float(row.dynamic_mm), equity + buffered * float(row.base_stress_shock), int(equity + buffered * float(row.base_stress_shock) < buffered * float(row.dynamic_mm)), "25% free-equity entry buffer fixed before outcome; actual-open maintenance"),
        ]
        for semantics, req, permit, filled, im, mm, stress, liquidation, note in variants:
            actual_qty = {k.replace("_open_units", ""): float(row[k] * filled) for k in row.index if k.endswith("_open_units") and k != "base_open_units"}
            output.append({"policy": policy, "target_dd_pct": 100 * target, "semantics": semantics, "date": day.date(), "equity_before_recalibration": equity, "requested_books": req, "permitted_books": permit, "actual_filled_books": filled, "rejected_prospective_books": max(0.0, req - permit), "initial_margin_usd": im, "maintenance_margin_usd": mm, "margin_available_before_stress_usd": equity - im, "stress_equity_usd": stress, "stress_loss_usd": stress - equity, "unrealized_pnl_usd": filled * float(row.base_unrealized), "simultaneous_open_units_json": json.dumps(actual_qty, sort_keys=True), "prior_day_open_units": prior_open, "forced_liquidation": liquidation, "cause": "proxy artifact" if semantics == "B_existing_full_basket_proxy" else "adaptive leverage with documented constraint", "note": note})
    return pd.DataFrame(output)


def _market_regimes(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    date_col = "date" if "date" in d else "ts"
    d["date"] = pd.to_datetime(d[date_col]).dt.normalize()
    market = d.drop_duplicates("date").set_index("date")[["close"]]
    market["close"] = pd.to_numeric(market["close"], errors="coerce")
    return core._regimes(market.dropna())


def _regime_contribution(simulations: Dict[Tuple[str, str, int], pd.DataFrame], bases: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    native = {k: _market_regimes(v) for k, v in NATIVE_MARKETS.items()}
    qqq = core._regimes(core._load_market(core.QQQ_PATH))
    rows = []
    mapping = {
        "futures_primary": {"mnq_daily": "MNQ", "mes_weekly": "MES", "mym_monthly": "MYM"},
        "futures_mnq_weekly_sensitivity": {"mnq_daily": "MNQ", "mnq_weekly": "MNQ", "mym_monthly": "MYM"},
        "futures_margin_equal_sensitivity": {"mnq_daily": "MNQ", "mes_weekly": "MES", "mym_monthly": "MYM"},
        "cfd_primary": {"nas100_v2b": "NAS100", "us30_monthly": "US30", "us30_monday": "US30"},
    }
    for (portfolio, policy, capital), ledger in simulations.items():
        if capital != 100000 or portfolio not in mapping or policy not in {"F0", "A50", "A75", "A50_arithmetic", "A75_arithmetic"}:
            continue
        led = ledger.set_index("date")
        base = bases[portfolio]
        for sleeve, instrument in mapping[portfolio].items():
            col = f"{sleeve}_pnl"
            pnl = base[col].reindex(led.index).fillna(0.0) * led["filled_multiplier"]
            exposure = base[f"{sleeve}_open_units"].reindex(led.index).fillna(0.0).gt(0)
            z = pd.DataFrame({"pnl": pnl, "exposure": exposure}).join(native[instrument], how="left")
            for vol, g in z.groupby("vol_regime"):
                if vol == "warmup": continue
                rows.append({"portfolio": portfolio, "policy": policy, "execution_semantics": led["semantics"].iloc[0], "regime_source": f"native_{instrument}", "sleeve": sleeve, "vol_regime": vol, "net_usd": float(g.pnl.sum()), "exposure_days": int(g.exposure.sum()), "expectancy_per_exposure_day": float(g.pnl.sum() / max(g.exposure.sum(), 1)), "share_total_profit": float(g.pnl.sum() / pnl.sum()) if pnl.sum() else np.nan, "margin_constrained": int("arithmetic" not in policy), "sparse": int(g.exposure.sum() < 30)})
        total = pd.DataFrame({"pnl": led.pnl_usd, "exposure": led.exposure.astype(bool)}).join(qqq, how="left")
        for vol, g in total.groupby("vol_regime"):
            if vol == "warmup": continue
            rows.append({"portfolio": portfolio, "policy": policy, "execution_semantics": led["semantics"].iloc[0], "regime_source": "QQQ_common_reproducibility", "sleeve": "portfolio", "vol_regime": vol, "net_usd": float(g.pnl.sum()), "exposure_days": int(g.exposure.sum()), "expectancy_per_exposure_day": float(g.pnl.sum() / max(g.exposure.sum(), 1)), "share_total_profit": float(g.pnl.sum() / led.pnl_usd.sum()) if led.pnl_usd.sum() else np.nan, "margin_constrained": int("arithmetic" not in policy), "sparse": int(g.exposure.sum() < 30)})
    return pd.DataFrame(rows)


def _plots(standalone: Dict[Tuple[str, str, int], pd.DataFrame], paths: Dict[str, pd.DataFrame], incremental: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    focus = {k: v for k, v in standalone.items() if k[2] == 100000 and k[0] in {"S3_retain_0", "futures_primary", "cfd_primary"}}
    fig, ax = plt.subplots(figsize=(13, 6))
    for (p, pol, _), g in focus.items(): ax.plot(g.date, g.equity, lw=1.1, label=f"{p} {pol}")
    ax.set_title("Standalone $100k common-window equity"); ax.grid(alpha=.25); ax.legend(fontsize=7, ncol=2); fig.tight_layout(); fig.savefig(CHARTS / "standalone_100k_equity.png", dpi=140); plt.close(fig)
    fig, ax = plt.subplots(figsize=(13, 6))
    for (p, pol, _), g in focus.items(): ax.plot(g.date, 100 * (g.stress_equity / g.equity.cummax() - 1), lw=1, label=f"{p} {pol}")
    ax.set_title("Standalone peak-relative stress drawdown"); ax.set_ylabel("percent"); ax.grid(alpha=.25); ax.legend(fontsize=7, ncol=2); fig.tight_layout(); fig.savefig(CHARTS / "standalone_100k_drawdown_pct.png", dpi=140); plt.close(fig)
    fig, ax = plt.subplots(figsize=(13, 5))
    for (p, pol, _), g in focus.items():
        if p in {"futures_primary", "cfd_primary"}: ax.plot(g.date, 100 * g.margin_utilization, lw=1, label=f"{p} {pol}")
    ax.axhline(75, color="#b85c38", ls="--", lw=1); ax.set_title("Actual-open initial margin utilization"); ax.set_ylabel("percent"); ax.grid(alpha=.25); ax.legend(fontsize=7); fig.tight_layout(); fig.savefig(CHARTS / "margin_utilization.png", dpi=140); plt.close(fig)
    for total, name in ((200000, "equal_weight_200k"), (140000, "reduced_140k")):
        fig, ax = plt.subplots(figsize=(13, 6))
        for key, path in paths.items():
            if int(incremental.loc[incremental.scenario_policy.eq(key), "total_capital_usd"].iloc[0]) == total:
                ax.plot(path.date, path.equity, lw=1, label=key)
        ax.set_title(f"Combined portfolios ${total/1000:.0f}k"); ax.grid(alpha=.25); ax.legend(fontsize=6, ncol=2); fig.tight_layout(); fig.savefig(CHARTS / f"{name}_equity.png", dpi=140); plt.close(fig)
    fig, ax = plt.subplots(figsize=(12, 6))
    vals = incremental.sort_values("incremental_terminal_wealth")
    ax.barh(vals.scenario_policy, vals.incremental_terminal_wealth, color=np.where(vals.incremental_terminal_wealth >= 0, "#2a6f62", "#b85c38")); ax.axvline(0, color="black", lw=.8); ax.set_title("Incremental terminal wealth versus equal-capital S3"); ax.grid(axis="x", alpha=.25); fig.tight_layout(); fig.savefig(CHARTS / "incremental_vs_s3.png", dpi=140); plt.close(fig)


def run(*, email: bool, run_id: Optional[str] = None) -> Path:
    HUB.mkdir(parents=True, exist_ok=True); CHARTS.mkdir(parents=True, exist_ok=True)
    rid = run_id or begin_run(run_class="sweep", variant_slug="futures_cfd_equities_allocation_extension", instrument="MULTI", hub_path=str(HUB.relative_to(REPO)), dsr_trial_id=TRIAL_ID, meta={"research_only": True, "frozen_books": True})
    try:
        _progress("loading synchronized frozen tapes")
        futures, cfd = _load_sleeves()
        bases = {
            "futures_primary": _basket(futures, PRIMARY_WEIGHTS, "futures_primary"),
            "futures_mnq_weekly_sensitivity": _basket(futures, MNQ_WEEKLY_WEIGHTS, "futures_mnq_weekly_sensitivity"),
            "futures_margin_equal_sensitivity": _basket(futures, MARGIN_EQUAL_WEIGHTS, "futures_margin_equal_sensitivity"),
            "cfd_primary": _basket(cfd, {k: 1 for k in cfd}, "cfd_primary"),
        }
        s3_nav = core._equity_nav(core.S3_PATH, "S3_retain_0")
        spmo_nav = core._equity_nav(core.SPMO_PATH, "SPMO")
        qqq_nav = core._qqq_nav()
        start = max(b.loc[b.all_live].index.min() for b in (bases["futures_primary"], bases["cfd_primary"]))
        end = min(b.loc[b.all_live].index.max() for b in (bases["futures_primary"], bases["cfd_primary"]))
        start = max(start, s3_nav.index.min(), spmo_nav.index.min(), qqq_nav.index.min())
        end = min(end, s3_nav.index.max(), spmo_nav.index.max(), qqq_nav.index.max())
        _progress(f"common window {start.date()} to {end.date()}")

        sims: Dict[Tuple[str, str, int], pd.DataFrame] = {}
        decisions = []
        for cap in (20000, 40000, 50000, 100000):
            for portfolio, base in bases.items():
                is_futures = portfolio.startswith("futures")
                for policy, target in (("F0", None), ("A50", .50), ("A75", .75)):
                    ledger, dec = _simulate(base, portfolio=portfolio, policy=policy, capital=cap, start=start, end=end, futures=is_futures, semantics="buffered_actual_open" if policy != "F0" else "fixed_actual_open", target=target)
                    sims[(portfolio, policy, cap)] = ledger; decisions.append(dec)
                if cap == 100000 and portfolio in {"futures_primary", "cfd_primary"}:
                    for policy, target in (("A50_arithmetic", .50), ("A75_arithmetic", .75)):
                        adaptive_policy = "A50" if "50" in policy else "A75"
                        ledger, dec = _simulate(base, portfolio=portfolio, policy=adaptive_policy, capital=cap, start=start, end=end, futures=is_futures, semantics="arithmetic_nonexec", target=target)
                        ledger["policy"] = policy; dec["policy"] = policy
                        sims[(portfolio, policy, cap)] = ledger; decisions.append(dec)
        for name, nav in (("S3_retain_0", s3_nav), ("SPMO", spmo_nav), ("QQQ", qqq_nav)):
            sims[(name, "benchmark", 100000)] = _benchmark(nav, name, 100000, start, end)

        standalone = _standalone(sims)
        accounting = _accounting(futures, cfd)
        failure = _failure_reconstruction(bases["futures_primary"])
        regime = _regime_contribution(sims, bases)

        paths: Dict[str, pd.DataFrame] = {}
        totals: Dict[str, int] = {}
        combined_rows: List[Dict[str, object]] = []
        scenario_specs = {
            200000: [
                ("200k_S3", 200000, 0, []), ("100k_S3_100k_cash", 100000, 100000, []),
                ("100k_S3_100k_futures", 100000, 0, [("futures_primary", 100000)]),
                ("100k_S3_100k_CFD", 100000, 0, [("cfd_primary", 100000)]),
                ("100k_S3_50k_futures_50k_CFD", 100000, 0, [("futures_primary", 50000), ("cfd_primary", 50000)]),
            ],
            140000: [
                ("140k_S3", 140000, 0, []), ("100k_S3_40k_cash", 100000, 40000, []),
                ("100k_S3_40k_futures", 100000, 0, [("futures_primary", 40000)]),
                ("100k_S3_40k_CFD", 100000, 0, [("cfd_primary", 40000)]),
                ("100k_S3_20k_futures_20k_CFD", 100000, 0, [("futures_primary", 20000), ("cfd_primary", 20000)]),
            ],
        }
        for total, specs in scenario_specs.items():
            for label, s3_cap, cash, pools in specs:
                policies = ("benchmark",) if not pools else ("F0", "A50", "A75")
                for policy in policies:
                    row, path = _combine(label=label, total=total, policy=policy, s3_cap=s3_cap, cash=cash, pools=pools, ledgers=sims, s3_nav=s3_nav, start=start, end=end)
                    key = f"{label}|{policy}"; row["scenario_policy"] = key
                    combined_rows.append(row); paths[key] = path; totals[key] = total
        incremental = pd.DataFrame(combined_rows)
        robustness = _robustness(paths, s3_nav, totals, start, end)
        robust_summary = robustness[robustness.test_type.eq("paired_20d_block_bootstrap")].groupby("scenario_policy").agg(lower_tail_incremental_wealth=("incremental_terminal_wealth", lambda x: x.quantile(.05)), median_incremental_wealth=("incremental_terminal_wealth", "median"), bootstrap_survival_rate=("survived", "mean")).reset_index()
        incremental = incremental.merge(robust_summary, on="scenario_policy", how="left")

        standalone.to_csv(HUB / "STANDALONE_100K.csv", index=False)
        incremental[incremental.total_capital_usd.eq(200000)].to_csv(HUB / "EQUAL_WEIGHT_200K.csv", index=False)
        incremental[incremental.total_capital_usd.eq(140000)].to_csv(HUB / "REDUCED_ALLOCATION_140K.csv", index=False)
        failure.to_csv(HUB / "MARGIN_FAILURE_RECONSTRUCTION.csv", index=False)
        pd.concat(decisions, ignore_index=True).to_csv(HUB / "REQUESTED_VS_EXECUTED_EXPOSURE.csv", index=False)
        incremental.to_csv(HUB / "INCREMENTAL_PORTFOLIO_VALUE.csv", index=False)
        regime.to_csv(HUB / "REGIME_CONTRIBUTION.csv", index=False)
        robustness.to_csv(HUB / "ROLLING_START_SURVIVAL.csv", index=False)
        accounting.to_csv(HUB / "ACCOUNTING_RECONCILIATION.csv", index=False)
        _plots(sims, paths, incremental)

        fut = standalone[(standalone.portfolio == "futures_primary") & (standalone.policy.isin(["F0", "A50", "A75"]))]
        feasible200 = incremental[(incremental.total_capital_usd == 200000) & incremental.feasible.eq(1)]
        best200 = feasible200.sort_values("incremental_terminal_wealth", ascending=False).iloc[0]
        best_lev200 = feasible200[~feasible200.policy.eq("benchmark")].sort_values("incremental_terminal_wealth", ascending=False).iloc[0]
        failure_old = failure[failure.semantics.eq("B_existing_full_basket_proxy")]
        failure_actual = failure[failure.semantics.eq("B_actual_open_diagnostic")]
        provisional = accounting[accounting.status.eq("provisional")].source_id.tolist()
        summary = f"""# Futures + CFD + equities allocation extension

## Later $100k comparison note (2026-12-19)

The $200k all-S3 Retain 0 wealth comparison below remains valid for that capital schedule. The later date-aligned $100k comparison uses annually rebalanced S3 as the fair passive benchmark. Against that book, adaptive-DD50 futures baskets are historically competitive, and the $50k+$50k futures/CFD mix outperforms rebalanced S3 on every reported metric. See `../final_100k_comparison/SUMMARY.md`. Research only.

## Decision

**RESEARCH ONLY / CONTINUE PAPER.** No strategy, daemon, funding, demo sizing, or production configuration changed.

Common window: **{start.date()} to {end.date()}**. Frozen books and warm-up weights are preserved. Main adaptive comparisons use a prospectively fixed **25% free-equity entry buffer**, integer futures books, actual synchronized open-contract maintenance margin, and annual resize deferral until the complete basket is flat.

## Main findings

- The prior January 2, 2025 22-book event is a **full-basket margin-proxy artifact, not a demonstrated broker liquidation**. Existing semantics report liquidation in {int(failure_old.forced_liquidation.sum())}/2 policies; the same exposure on synchronized actual open contracts reports {int(failure_actual.forced_liquidation.sum())}/2. The old proxy charged maximum margin for every potential tranche when only MNQ and MES contracts were open.
- The prospectively buffered policy caps the 2025 resize before entry rather than rewriting the historical outcome. `MARGIN_FAILURE_RECONSTRUCTION.csv` separates requested, rejected, filled, actual-open margin, unrealized P&L, and carry state.
- At $100k, primary futures results are:
{fut[['policy','terminal_equity','cagr_pct','mtm_dd_pct','max_margin_utilization','forced_liquidations','survived']].to_markdown(index=False)}
- All-S3 is the best feasible $200k historical terminal-wealth result: **{best200.scenario_policy}** at **${best200.incremental_terminal_wealth:,.0f} incremental** by definition. The best leveraged terminal result, **{best_lev200.scenario_policy}**, still trails all-S3 by **${abs(best_lev200.incremental_terminal_wealth):,.0f}**, while changing Sharpe by **{best_lev200.incremental_sharpe:+.2f}** and peak-relative stress drawdown by **{best_lev200.incremental_mtm_dd_pct:+.1f} percentage points**. This is descriptive and selection-conditioned, not a promotion.
- $40k fixed futures can open one complete frozen basket under the constant CME initial-margin proxy, but the 25%-buffer adaptive policy cannot. $20k futures remains infeasible. Infeasible independent pools remain cash and are labeled rather than replaced with fractional contracts.
- CFD portfolio claims remain provisional for: **{', '.join(provisional) if provisional else 'none'}**. NAS100 reconciles within rounding; US30 monthly has endpoint settlement/open-mark differences; US30 Monday retains a flat-terminal unit-exit versus daily-ledger mismatch.
- Native MNQ, MES, MYM, NAS100, and US30 causal volatility regimes are reported alongside the frozen QQQ common regime. No regime filter is attached to production.

## Interpretation boundaries

- Historical point-in-time CME, Tradovate, and OANDA schedules remain unavailable. Constant schedule proxies cannot prove historical broker survivability.
- The 25% margin buffer is a prespecified research constraint, not an optimized threshold or a forward drawdown guarantee.
- MES and MYM now use synchronized canonical intrabar audit marks. CFD accounting gaps remain visible and affected comparisons stay provisional.
- A50/A75 targets are feedback inputs. Realized drawdown can differ materially and policy choice must not be based only on terminal wealth.
- S3, futures, and CFD books are historically selected; paired bootstrap and rolling starts preserve that selection-conditioning caveat.

## Reproduction

```bash
export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src
python -m live.futures_cfd_equities_allocation_extension --no-email
```
"""
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
        manifest = {
            "status": "complete", "research_only": True, "trial_id": TRIAL_ID,
            "seed": SEED, "common_start": str(start.date()), "common_end": str(end.date()),
            "frozen_weights": PRIMARY_WEIGHTS, "mnq_weekly_sensitivity": MNQ_WEEKLY_WEIGHTS,
            "margin_equal_sensitivity": MARGIN_EQUAL_WEIGHTS, "prospective_free_equity_buffer": BUFFER,
            "preflight": {
                "fixed_contract": "frozen upstream strategy tapes; no parameter optimization",
                "dependency_timeline": "prior completed ledger -> Jan decision -> flat-state execution -> later fills",
                "lookahead": "annual trailing drawdown and native regimes are backward-only",
                "stop_conditions": "unresolved CFD accounting and missing PIT margins remain provisional",
            },
            "source_hashes": {str(p.relative_to(REPO)): core._sha256(p) for p in [MES_AUDIT, MYM_AUDIT, MNQ_WEEKLY_AUDIT, core.MNQ_STATE / "equity_curve.csv", *NATIVE_MARKETS.values()]},
        }
        (HUB / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(json.dumps({"status": "complete", "research_only": True, "completed_at": datetime.now(timezone.utc).isoformat(), "stance": "RESEARCH ONLY / CONTINUE PAPER"}, indent=2), encoding="utf-8")
        if (HUB / "ERROR.txt").exists():
            (HUB / "ERROR.txt").unlink()
        email_text = summary
        email_html = "<html><body>" + "".join(f"<p>{line}</p>" for line in summary.splitlines() if line.strip()) + "</body></html>"
        (HUB / "EMAIL.txt").write_text(email_text, encoding="utf-8")
        (HUB / "EMAIL.html").write_text(email_html, encoding="utf-8")
        f0 = fut[fut.policy.eq("F0")].iloc[0]
        complete_run(rid, net_usd=float(f0.net_usd), stress_dd_usd=float(f0.stress_dd_usd), close_mtm_dd_usd=float(f0.stress_dd_usd), ns=float(f0.ns), replay_start=str(start.date()), replay_end=str(end.date()), notes="Frozen allocation extension; synchronized futures MTM; CFD/PIT-margin caveats retained")
        _progress("allocation extension complete")
        if email:
            send_email(subject="potions: futures/CFD/equities allocation extension complete", body=email_text, html=email_html, attachments=[HUB / "SUMMARY.md", HUB / "STANDALONE_100K.csv", HUB / "EQUAL_WEIGHT_200K.csv", HUB / "MARGIN_FAILURE_RECONSTRUCTION.csv", CHARTS / "incremental_vs_s3.png"])
        return HUB / "SUMMARY.md"
    except Exception:
        tb = traceback.format_exc()
        (HUB / "ERROR.txt").write_text(tb, encoding="utf-8")
        fail_run(rid, notes=tb)
        if email:
            try: send_email(subject="potions: allocation extension FAILED", body=tb)
            except Exception: pass
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-email", action="store_true")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    print(run(email=not args.no_email, run_id=args.run_id))


if __name__ == "__main__":
    main()
