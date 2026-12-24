"""Priority follow-ups for the four Regime Atlas raw leads.

The study has one Engine component (NAS100 quarter-start) and three read-only
causal attribution components. It never changes a live/demo strategy.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live.notify_email import send_email
from live.regime_atlas import _read_daily_bars, _read_spy
from live.regime_atlas_lead_followup import (
    attach_daily,
    effect,
    max_t_shift,
    standardized_effect,
)
from live.run_ledger import begin_run, complete_run, fail_run


REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/regime_atlas_priority_followups"
CHARTS = HUB / "charts"
DSR = REPO / "data/validation/dsr_trial_ledger.csv"
NY = "America/New_York"
REFRESH = pd.Timestamp("2024-01-01", tz="UTC")
RNG_SEED = 2026122303
ITERATIONS = 1999

TRIALS = (
    (
        "TRL-NAS100-QSTART-ENGINE-20261223",
        "regime_lead_nas100_quarter_start_engine",
        "NAS100",
        "Frozen clean-break trail06_m4_e2_out_be baseline versus first-five-SPY-quarter-session Engine replay; identical sizing, risk, spread, slippage and fee; 1m stress and retained-fill parity.",
    ),
    (
        "TRL-MNQ-WEEKDAY-SEQUENCE-20261223",
        "regime_lead_mnq_weekday_sequence",
        "MNQ",
        "Frozen Monday-OR campaign tape: quantify Wednesday/Thursday difference before and after causal within-week sequence, side and era standardization; week-cluster bootstrap.",
    ),
    (
        "TRL-USDJPY-ASIA-ADX-DECOMP-20261223",
        "regime_lead_asia_adx_decomposition",
        "USDJPY",
        "Frozen Asia-range tape: decompose prior-session ADX>=25 lift into long/short composition, within-side strength and D-1 directional-index alignment; year bootstrap.",
    ),
    (
        "TRL-USDJPY-ATR-RNORM-20261223",
        "regime_lead_usdjpy_atr_rnorm",
        "USDJPY",
        "Frozen Monday-OR tape: reconstruct planned initial risk from entry fills and original DD30/DD50 stop intents, then test causal ATR percentile thresholds in R with max-T and year stability.",
    ),
)


def freeze_trials() -> None:
    existing = list(csv.DictReader(DSR.open(encoding="utf-8"))) if DSR.exists() else []
    ids = {r.get("trial_id") for r in existing}
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"]
        )
        for trial_id, family, instrument, hypothesis in TRIALS:
            if trial_id in ids:
                continue
            writer.writerow(
                {
                    "trial_id": trial_id,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "family": family,
                    "instrument": instrument,
                    "hypothesis": hypothesis,
                    "status": "peek_pending",
                }
            )


def finish_trials() -> None:
    rows = list(csv.DictReader(DSR.open(encoding="utf-8")))
    trial_ids = {x[0] for x in TRIALS}
    for row in rows:
        if row.get("trial_id") in trial_ids:
            row["status"] = "peek_complete"
    with DSR.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"]
        )
        writer.writeheader()
        writer.writerows(rows)


def _closed_dd(values: pd.Series) -> float:
    eq = values.cumsum()
    return float((eq - eq.cummax()).min()) if len(eq) else np.nan


def quarter_start_dates() -> set:
    spy = _read_spy()
    q = pd.DataFrame(index=spy.index)
    q["quarter"] = q.index.to_period("Q")
    q["pos"] = q.groupby("quarter").cumcount() + 1
    return set(q.index[q.pos <= 5].strftime("%Y-%m-%d"))


def aggregate_units(path: Path, pnl_col: str = "net_usd") -> pd.DataFrame:
    d = pd.read_csv(path)
    d["entry_ts"] = pd.to_datetime(d.entry_ts, utc=True)
    d["exit_ts"] = pd.to_datetime(d.exit_ts, utc=True)
    if pnl_col not in d and "usd" in d:
        pnl_col = "usd"
    out = d.groupby("trade_id", sort=False).agg(
        entry_ts=("entry_ts", "min"), exit_ts=("exit_ts", "max"),
        side=("direction", "first"), entry_price=("entry_price", "first"),
        net_usd=(pnl_col, "sum"), units=("unit_id", "nunique"),
    ).reset_index()
    out["entry_date"] = out.entry_ts.dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    return out.sort_values(["entry_ts", "trade_id"]).reset_index(drop=True)


def run_nas_engine() -> Tuple[dict, pd.DataFrame]:
    from live import nas100_clean_break_best_1mfill_quote_validation as nas

    root = HUB / "nas100_quarter_start_engine"
    rid = begin_run(
        run_class="broker_like", variant_slug="nas100_clean_break_quarter_start_unchanged_risk",
        instrument="NAS100", hub_path=root, dsr_trial_id=TRIALS[0][0],
        meta={"baseline_and_filter": True, "risk_changed": False, "filter": "first_5_SPY_quarter_sessions"},
    )
    try:
        dates = quarter_start_dates()
        nas.HUB = root / "baseline"
        baseline = nas.run_validation(None, 0.5, safety_stop=False, or_width_filter=False)
        baseline_state = nas.HUB / "states" / nas.STRATEGY_ID
        nas.HUB = root / "quarter_start"
        filtered = nas.run_validation(
            None, 0.5, safety_stop=False, or_width_filter=False, allowed_session_dates=dates
        )
        filtered_state = nas.HUB / "states" / nas.STRATEGY_ID

        base_units = pd.read_csv(baseline_state / "unit_trades.csv")
        filt_units = pd.read_csv(filtered_state / "unit_trades.csv")
        base_units["entry_date"] = pd.to_datetime(base_units.entry_ts, utc=True).dt.tz_convert(NY).dt.strftime("%Y-%m-%d")
        retained = base_units[base_units.entry_date.isin(dates)].copy()
        keys = ["entry_ts", "exit_ts", "direction", "entry_price", "exit_price", "exit_reason", "net_usd"]
        left = retained[keys].sort_values(keys[:4]).reset_index(drop=True)
        right = filt_units[keys].sort_values(keys[:4]).reset_index(drop=True)
        parity_rows = len(left) == len(right)
        max_delta = np.nan
        if parity_rows and len(left):
            numeric = ["entry_price", "exit_price", "net_usd"]
            max_delta = float(np.nanmax(np.abs(left[numeric].to_numpy(float) - right[numeric].to_numpy(float))))
            parity = bool((left[["entry_ts", "exit_ts", "direction", "exit_reason"]].astype(str).to_numpy() == right[["entry_ts", "exit_ts", "direction", "exit_reason"]].astype(str).to_numpy()).all() and max_delta < 1e-8)
        else:
            parity = False
        rows = pd.DataFrame(
            [
                {"book": "baseline", **baseline.__dict__, "ns": baseline.net_over_stress},
                {"book": "quarter_start", **filtered.__dict__, "ns": filtered.net_over_stress},
            ]
        )
        rows.to_csv(root / "ENGINE_RESULTS.csv", index=False)
        pd.DataFrame(
            [{
                "retained_baseline_units": len(left), "filtered_units": len(right),
                "row_count_match": parity_rows, "exact_fill_and_pnl_parity": parity,
                "max_numeric_delta": max_delta, "risk_parameters_changed": False,
                "only_intended_difference": "input sessions restricted to calendar-known first five SPY sessions per quarter",
            }]
        ).to_csv(root / "RETAINED_FILL_PARITY.csv", index=False)
        baseline_dict = {**baseline.__dict__, "net_over_stress": baseline.net_over_stress}
        filtered_dict = {**filtered.__dict__, "net_over_stress": filtered.net_over_stress}
        result = {
            "baseline": baseline_dict, "filtered": filtered_dict, "retained_parity": parity,
            "retained_units": len(right), "max_parity_delta": max_delta,
            "trade_retention": filtered.trades / baseline.trades if baseline.trades else np.nan,
            "net_retention": filtered.net_usd / baseline.net_usd if baseline.net_usd else np.nan,
            "ns_delta": filtered.net_over_stress - baseline.net_over_stress,
        }
        (root / "RESULT.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        complete_run(
            rid, net_usd=filtered.net_usd, stress_dd_usd=filtered.intrabar_stress_dd_usd,
            close_mtm_dd_usd=filtered.closed_dd_usd, ns=filtered.net_over_stress,
            trades=filtered.trades, units=filtered.units, replay_start=filtered.replay_start,
            replay_end=filtered.replay_end, hub_path=root,
            equity_curve_path=filtered_state / "equity_curve.csv",
            notes="Matched unchanged-risk NAS100 clean-break baseline and first-five-quarter-session Engine replays.",
            meta=result,
        )
        result["run_id"] = rid
        return result, rows
    except Exception as exc:
        fail_run(rid, notes=f"{type(exc).__name__}: {exc}")
        raise


def _weighted_stratum_difference(d: pd.DataFrame, strata: Sequence[str]) -> Tuple[float, int]:
    diffs, weights = [], []
    for _key, g in d.groupby(list(strata), dropna=False):
        wed = g.loc[g.weekday.eq("Wednesday"), "net_usd"]
        thu = g.loc[g.weekday.eq("Thursday"), "net_usd"]
        if len(wed) and len(thu):
            diffs.append(float(thu.mean() - wed.mean()))
            weights.append(float(min(len(wed), len(thu))))
    if not weights:
        return np.nan, 0
    return float(np.average(diffs, weights=weights)), int(sum(weights))


def _week_cluster_bootstrap_difference(
    d: pd.DataFrame, strata: Sequence[str], iterations: int, rng: np.random.Generator
) -> np.ndarray:
    """Vectorized cluster bootstrap using multinomial week multiplicities."""
    work = d.copy()
    work["stratum"] = work[list(strata)].astype(str).agg("|".join, axis=1)
    weeks = sorted(work.week.unique())
    levels = sorted(work.stratum.unique())
    wmap = {x: i for i, x in enumerate(weeks)}
    smap = {x: i for i, x in enumerate(levels)}
    counts = np.zeros((len(weeks), len(levels), 2), dtype=float)
    sums = np.zeros_like(counts)
    for _, row in work.iterrows():
        day = 1 if row.weekday == "Thursday" else 0
        wi, si = wmap[row.week], smap[row.stratum]
        counts[wi, si, day] += 1
        sums[wi, si, day] += float(row.net_usd)
    draws = rng.multinomial(len(weeks), np.full(len(weeks), 1 / len(weeks)), size=iterations)
    c = np.einsum("bw,wsd->bsd", draws, counts)
    s = np.einsum("bw,wsd->bsd", draws, sums)
    valid = (c[:, :, 0] > 0) & (c[:, :, 1] > 0)
    diff = np.divide(s[:, :, 1], c[:, :, 1], out=np.zeros_like(s[:, :, 1]), where=c[:, :, 1] > 0) - np.divide(
        s[:, :, 0], c[:, :, 0], out=np.zeros_like(s[:, :, 0]), where=c[:, :, 0] > 0
    )
    weight = np.minimum(c[:, :, 0], c[:, :, 1]) * valid
    return np.divide((diff * weight).sum(axis=1), weight.sum(axis=1), out=np.full(iterations, np.nan), where=weight.sum(axis=1) > 0)


def mnq_sequence_study(iterations: int) -> Tuple[dict, pd.DataFrame]:
    root = HUB / "mnq_weekday_sequence"
    root.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="ha", variant_slug="mnq_monday_or_weekday_sequence_attribution",
        instrument="MNQ", hub_path=root, dsr_trial_id=TRIALS[1][0],
    )
    try:
        source = REPO / "live/state/mnq_monday_or_m3_s3_r2_optimized/audits/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/unit_fills.csv"
        d = aggregate_units(source, pnl_col="usd")
        local = d.entry_ts.dt.tz_convert(NY)
        d["weekday"] = local.dt.day_name()
        d["week"] = (local.dt.tz_localize(None).dt.normalize() - pd.to_timedelta(local.dt.weekday, unit="D")).dt.strftime("%Y-%m-%d")
        d["sequence"] = d.groupby("week").cumcount() + 1
        d["sequence_bucket"] = np.where(d.sequence == 1, "SEQ1", np.where(d.sequence == 2, "SEQ2", "SEQ3_PLUS"))
        d["era"] = np.where(d.entry_ts < REFRESH, "PRE_2024", "2024_PLUS")
        completed_count, completed_net = [], []
        for _, row in d.iterrows():
            prior = d[(d.week == row.week) & (d.exit_ts <= row.entry_ts) & (d.entry_ts < row.entry_ts)]
            completed_count.append(len(prior))
            completed_net.append(float(prior.net_usd.sum()))
        d["prior_completed_count"] = completed_count
        d["prior_completed_net"] = completed_net
        d.to_csv(root / "CAMPAIGNS_WITH_SEQUENCE.csv", index=False)
        wed_thu = d[d.weekday.isin(["Wednesday", "Thursday"])].copy()
        raw = float(wed_thu.loc[wed_thu.weekday.eq("Thursday"), "net_usd"].mean() - wed_thu.loc[wed_thu.weekday.eq("Wednesday"), "net_usd"].mean())
        seq_adj, seq_overlap = _weighted_stratum_difference(wed_thu, ["sequence_bucket"])
        full_adj, full_overlap = _weighted_stratum_difference(wed_thu, ["sequence_bucket", "side", "era"])
        rng = np.random.default_rng(RNG_SEED + 1)
        boot = _week_cluster_bootstrap_difference(
            wed_thu, ["sequence_bucket", "side", "era"], iterations, rng
        )
        seq_table = d.groupby(["weekday", "sequence_bucket"]).agg(
            campaigns=("trade_id", "count"), net_usd=("net_usd", "sum"), expectancy_usd=("net_usd", "mean"),
            win_rate=("net_usd", lambda x: float((x > 0).mean())),
        ).reset_index()
        seq_table.to_csv(root / "WEEKDAY_SEQUENCE_TABLE.csv", index=False)
        result = {
            "campaigns": len(d), "weeks": d.week.nunique(), "raw_thursday_minus_wednesday_usd": raw,
            "sequence_adjusted_difference_usd": seq_adj, "sequence_overlap_weight": seq_overlap,
            "sequence_side_era_adjusted_difference_usd": full_adj, "full_overlap_weight": full_overlap,
            "adjusted_bootstrap_ci_low": float(np.nanquantile(boot, .025)),
            "adjusted_bootstrap_ci_high": float(np.nanquantile(boot, .975)),
            "sequence_explained_fraction": float(1 - seq_adj / raw) if raw else np.nan,
            "full_adjustment_explained_fraction": float(1 - full_adj / raw) if raw else np.nan,
        }
        (root / "RESULT.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        complete_run(
            rid, trades=len(d), replay_start=str(d.entry_ts.min()), replay_end=str(d.exit_ts.max()),
            hub_path=root, notes="Causal MNQ weekday sequence/side/era attribution on frozen campaigns.", meta=result,
        )
        result["run_id"] = rid
        return result, seq_table
    except Exception as exc:
        fail_run(rid, notes=f"{type(exc).__name__}: {exc}")
        raise


def dmi_features(instrument: str) -> pd.DataFrame:
    d = _read_daily_bars(instrument)
    up = d.high.diff()
    down = -d.low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = pd.concat([(d.high - d.low), (d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    plus = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / atr
    minus = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / atr
    dx = 100 * (plus - minus).abs() / (plus + minus)
    adx = dx.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    out = pd.DataFrame({"adx_d1": adx.shift(1), "plus_di_d1": plus.shift(1), "minus_di_d1": minus.shift(1)}, index=d.index)
    out["effective_ts"] = pd.to_datetime(out.index).tz_localize(NY).tz_convert("UTC")
    return out.reset_index(drop=True).sort_values("effective_ts")


def asia_adx_decomposition(iterations: int) -> Tuple[dict, pd.DataFrame]:
    root = HUB / "usdjpy_asia_adx_decomposition"
    root.mkdir(parents=True, exist_ok=True)
    rid = begin_run(run_class="ha", variant_slug="usdjpy_asia_adx_strength_direction_decomposition", instrument="USDJPY", hub_path=root, dsr_trial_id=TRIALS[2][0])
    try:
        source = REPO / "live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/unit_trades.csv"
        d = aggregate_units(source)
        # This legacy USDJPY tape labels quote-currency P/L as net_usd.
        d["net_usd"] = d.net_usd / 110.0
        feat = dmi_features("USDJPY")
        d = pd.merge_asof(d.sort_values("entry_ts"), feat, left_on="entry_ts", right_on="effective_ts", direction="backward")
        if not d.effective_ts.le(d.entry_ts).all():
            raise RuntimeError("DMI feature timing failure")
        d = d.dropna(subset=["adx_d1", "plus_di_d1", "minus_di_d1"]).copy()
        d["high_adx"] = d.adx_d1 >= 25
        d["side"] = d.side.astype(str).str.lower()
        d["dmi_direction"] = np.where(d.plus_di_d1 > d.minus_di_d1, "long", "short")
        d["dmi_aligned"] = d.side.eq(d.dmi_direction)
        raw = effect(d.net_usd.to_numpy(float), d.high_adx.to_numpy(bool))
        weights = d.side.value_counts(normalize=True)
        within = []
        detail = []
        for side in sorted(d.side.unique()):
            g = d[d.side.eq(side)]
            e = effect(g.net_usd.to_numpy(float), g.high_adx.to_numpy(bool))
            within.append(weights.get(side, 0) * e)
            for high, x in g.groupby("high_adx"):
                detail.append({"side": side, "high_adx": bool(high), "campaigns": len(x), "net_usd": x.net_usd.sum(), "expectancy_usd": x.net_usd.mean(), "win_rate": (x.net_usd > 0).mean()})
        standardized = float(np.nansum(within))
        high = d[d.high_adx]
        aligned_effect = effect(high.net_usd.to_numpy(float), high.dmi_aligned.to_numpy(bool))
        rng = np.random.default_rng(RNG_SEED + 2)
        years = np.asarray(sorted(d.entry_ts.dt.year.unique()))
        boot = []
        for _ in range(iterations):
            draw = rng.choice(years, size=len(years), replace=True)
            sample = pd.concat([d[d.entry_ts.dt.year.eq(y)] for y in draw], ignore_index=True)
            sw = sample.side.value_counts(normalize=True)
            val = 0.0
            for side in sample.side.unique():
                g = sample[sample.side.eq(side)]
                val += sw.get(side, 0) * effect(g.net_usd.to_numpy(float), g.high_adx.to_numpy(bool))
            boot.append(val)
        detail_df = pd.DataFrame(detail)
        detail_df.to_csv(root / "ADX_SIDE_CELLS.csv", index=False)
        d.to_csv(root / "CAMPAIGNS_WITH_DMI.csv", index=False)
        result = {
            "campaigns": len(d), "raw_high_adx_lift_usd": raw,
            "side_standardized_high_adx_lift_usd": standardized,
            "composition_component_usd": raw - standardized,
            "composition_share_of_raw": (raw - standardized) / raw if raw else np.nan,
            "high_adx_short_share": float(high.side.eq("short").mean()),
            "other_short_share": float(d.loc[~d.high_adx, "side"].eq("short").mean()),
            "high_adx_dmi_aligned_lift_usd": aligned_effect,
            "side_standardized_bootstrap_ci_low": float(np.nanquantile(boot, .025)),
            "side_standardized_bootstrap_ci_high": float(np.nanquantile(boot, .975)),
            "high_adx_aligned_n": int(high.dmi_aligned.sum()), "high_adx_opposed_n": int((~high.dmi_aligned).sum()),
        }
        (root / "RESULT.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        complete_run(rid, trades=len(d), replay_start=str(d.entry_ts.min()), replay_end=str(d.exit_ts.max()), hub_path=root, notes="D-1 ADX/DMI side-composition decomposition.", meta=result)
        result["run_id"] = rid
        return result, detail_df
    except Exception as exc:
        fail_run(rid, notes=f"{type(exc).__name__}: {exc}")
        raise


def usdjpy_atr_risk_normalization(iterations: int) -> Tuple[dict, pd.DataFrame]:
    root = HUB / "usdjpy_atr_risk_normalization"
    root.mkdir(parents=True, exist_ok=True)
    rid = begin_run(run_class="ha", variant_slug="usdjpy_monday_or_atr_initial_risk_normalized", instrument="USDJPY", hub_path=root, dsr_trial_id=TRIALS[3][0])
    try:
        audit = REPO / "live/state/monday_or_phase2/tuneup_broker/audits/usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/unit_fills.csv"
        state = REPO / "live/state/monday_or_phase2/tuneup_broker/states/usdjpy_m2_s3_r1_skip_augsep"
        d = aggregate_units(audit, pnl_col="usd")
        d["net_usd"] = d.net_usd / 110.0
        fills = pd.read_csv(state / "fills.csv")
        fills = fills[fills.reason.eq("entry")].copy()
        fills["weighted"] = pd.to_numeric(fills.price) * pd.to_numeric(fills.quantity)
        entries = fills.groupby("trade_id").agg(entry_qty=("quantity", "sum"), weighted=("weighted", "sum")).reset_index()
        entries["actual_entry_price"] = entries.weighted / entries.entry_qty
        intents = pd.read_csv(state / "order_intents.csv")
        stops = intents[intents.reason.isin(["dd30", "dd50"])].copy()
        stops["quantity"] = pd.to_numeric(stops.quantity)
        stops["stop_price"] = pd.to_numeric(stops.stop_price)
        risk_rows = []
        entry_map = entries.set_index("trade_id")
        for tid, g in stops.groupby("trade_id"):
            if tid not in entry_map.index:
                continue
            ep = float(entry_map.loc[tid, "actual_entry_price"])
            risk = float((g.quantity * (ep - g.stop_price).abs() * 100000.0 / 110.0).sum())
            risk_rows.append({"trade_id": tid, "initial_risk_usd": risk, "risk_stop_legs": len(g), "risk_stop_qty": g.quantity.sum(), "entry_qty": float(entry_map.loc[tid, "entry_qty"])})
        risk = pd.DataFrame(risk_rows)
        d = d.merge(risk, on="trade_id", how="left")
        d = attach_daily(d, "USDJPY")
        d["r_multiple"] = d.net_usd / d.initial_risk_usd
        d["risk_complete"] = d.initial_risk_usd.gt(0) & d.risk_stop_qty.eq(d.entry_qty)
        complete = d[d.risk_complete & d.atr_pct_d1.notna()].copy().reset_index(drop=True)
        thresholds = [.65, .70, .75, .80, .85]
        candidates = [(f"atr_pct_ge_{int(t*100)}", complete.atr_pct_d1.to_numpy(float) >= t, 1) for t in thresholds]
        pnl_r = complete.r_multiple.to_numpy(float)
        rng = np.random.default_rng(RNG_SEED + 3)
        max_p = max_t_shift(pnl_r, candidates, iterations, rng)
        rows = []
        for name, mask, _sign in candidates:
            years = np.asarray(sorted(complete.entry_ts.dt.year.unique()))
            boot = []
            for _ in range(iterations):
                draw = rng.choice(years, size=len(years), replace=True)
                ix = np.concatenate([np.flatnonzero(complete.entry_ts.dt.year.to_numpy() == y) for y in draw])
                boot.append(effect(pnl_r[ix], mask[ix]))
            pre = complete.entry_ts.lt(REFRESH).to_numpy()
            rows.append({
                "candidate": name, "campaigns": len(complete), "condition_n": int(mask.sum()),
                "condition_mean_r": float(pnl_r[mask].mean()), "complement_mean_r": float(pnl_r[~mask].mean()),
                "r_lift": effect(pnl_r, mask), "max_t_fwer_p": max_p[name],
                "year_bootstrap_ci_low": float(np.nanquantile(boot, .025)),
                "year_bootstrap_ci_high": float(np.nanquantile(boot, .975)),
                "pre2024_r_lift": effect(pnl_r[pre], mask[pre]), "refresh_r_lift": effect(pnl_r[~pre], mask[~pre]),
                "condition_median_risk_usd": float(complete.loc[mask, "initial_risk_usd"].median()),
                "complement_median_risk_usd": float(complete.loc[~mask, "initial_risk_usd"].median()),
            })
        results = pd.DataFrame(rows)
        results.to_csv(root / "ATR_R_NORMALIZED_RESULTS.csv", index=False)
        complete.to_csv(root / "CAMPAIGNS_WITH_INITIAL_RISK.csv", index=False)
        primary = results[results.candidate.eq("atr_pct_ge_75")].iloc[0]
        result = {
            "source_campaigns": len(d), "risk_complete_campaigns": int(d.risk_complete.sum()),
            "risk_complete_rate": float(d.risk_complete.mean()), "tested_campaigns": len(complete),
            "primary_condition_n": int(primary.condition_n), "primary_r_lift": float(primary.r_lift),
            "primary_max_t_fwer_p": float(primary.max_t_fwer_p),
            "primary_ci_low": float(primary.year_bootstrap_ci_low), "primary_ci_high": float(primary.year_bootstrap_ci_high),
            "primary_pre2024_r_lift": float(primary.pre2024_r_lift), "primary_refresh_r_lift": float(primary.refresh_r_lift),
        }
        (root / "RESULT.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        complete_run(rid, trades=len(complete), replay_start=str(complete.entry_ts.min()), replay_end=str(complete.exit_ts.max()), hub_path=root, notes="Exact DD30/DD50 planned-stop initial-risk normalization of ATR lead.", meta=result)
        result["run_id"] = rid
        return result, results
    except Exception as exc:
        fail_run(rid, notes=f"{type(exc).__name__}: {exc}")
        raise


def make_charts(nas: pd.DataFrame, mnq: pd.DataFrame, asia: pd.DataFrame, atr: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.family": "DejaVu Sans", "axes.spines.top": False, "axes.spines.right": False})
    fig, axes = plt.subplots(2, 2, figsize=(13, 9))
    axes[0, 0].bar(nas.book, nas.ns, color=["#64748b", "#0f766e"])
    axes[0, 0].set_title("NAS100 Engine N/S")
    x = mnq[mnq.weekday.isin(["Wednesday", "Thursday"])]
    pivot = x.pivot(index="sequence_bucket", columns="weekday", values="expectancy_usd").fillna(0)
    pivot.plot(kind="bar", ax=axes[0, 1], color=["#c2410c", "#0f766e"])
    axes[0, 1].set_title("MNQ expectancy by weekday and sequence")
    asia.assign(cell=asia.side + " / " + np.where(asia.high_adx, "ADX>=25", "ADX<25")).plot.bar(x="cell", y="expectancy_usd", ax=axes[1, 0], legend=False, color="#0369a1")
    axes[1, 0].set_title("Asia ADX x direction")
    axes[1, 0].tick_params(axis="x", rotation=35)
    axes[1, 1].plot(atr.candidate, atr.r_lift, marker="o", color="#0f766e")
    axes[1, 1].axhline(0, color="#334155", lw=.8)
    axes[1, 1].set_title("USDJPY ATR expectancy lift in R")
    axes[1, 1].tick_params(axis="x", rotation=35)
    fig.suptitle("Regime Atlas priority follow-ups", fontsize=16, fontweight="bold")
    fig.tight_layout()
    fig.savefig(CHARTS / "priority_followups.png", dpi=170, bbox_inches="tight")
    plt.close(fig)


def write_reports(nas: dict, mnq: dict, asia: dict, atr: dict) -> None:
    nas_f = nas["filtered"]
    nas_b = nas["baseline"]
    nas_pass = bool(nas["retained_parity"] and nas_f["net_usd"] > 0 and nas_f["net_over_stress"] > nas_b["net_over_stress"])
    mnq_sequence_explains = bool(abs(mnq["sequence_adjusted_difference_usd"]) < .5 * abs(mnq["raw_thursday_minus_wednesday_usd"]))
    asia_strength = abs(asia["side_standardized_high_adx_lift_usd"]) > .5 * abs(asia["raw_high_adx_lift_usd"])
    atr_pass = bool(atr["primary_ci_low"] > 0 and atr["primary_max_t_fwer_p"] <= .10)
    lines = [
        "# Regime Atlas priority follow-ups", "",
        "Research only. One matched Engine study plus three causal attribution studies; no live/demo/funding change.", "",
        "## Decisions", "",
        f"1. **NAS100 quarter-start — {'SURVIVES MATCHED ENGINE' if nas_pass else 'DOES NOT SURVIVE MATCHED ENGINE'}.** Baseline {nas_b['trades']} trades / ${nas_b['net_usd']:,.0f} / N/S {nas_b['net_over_stress']:.2f}; first-five quarter sessions {nas_f['trades']} / ${nas_f['net_usd']:,.0f} / N/S {nas_f['net_over_stress']:.2f}. Retained unit parity: {nas['retained_parity']}; risk parameters unchanged.",
        f"2. **MNQ weekday — sequence {'EXPLAINS MOST' if mnq_sequence_explains else 'DOES NOT EXPLAIN MOST'} of the difference.** Raw Thursday-Wednesday expectancy gap ${mnq['raw_thursday_minus_wednesday_usd']:,.0f}; sequence-adjusted ${mnq['sequence_adjusted_difference_usd']:,.0f}; sequence+side+era adjusted ${mnq['sequence_side_era_adjusted_difference_usd']:,.0f}, week-bootstrap 95% CI [${mnq['adjusted_bootstrap_ci_low']:,.0f}, ${mnq['adjusted_bootstrap_ci_high']:,.0f}].",
        f"3. **USDJPY Asia ADX — {'WITHIN-SIDE STRENGTH DOMINATES' if asia_strength else 'DIRECTIONAL COMPOSITION DOMINATES'}.** Raw ADX>=25 lift ${asia['raw_high_adx_lift_usd']:,.0f}; side-standardized lift ${asia['side_standardized_high_adx_lift_usd']:,.0f}; composition component ${asia['composition_component_usd']:,.0f}; high-ADX DMI-aligned minus opposed ${asia['high_adx_dmi_aligned_lift_usd']:,.0f}.",
        f"4. **USDJPY ATR — {'SURVIVES' if atr_pass else 'DOES NOT SURVIVE'} exact initial-risk normalization.** {atr['risk_complete_campaigns']}/{atr['source_campaigns']} campaigns have complete entry/DD30/DD50 risk; top-quartile lift {atr['primary_r_lift']:.3f}R, max-T p={atr['primary_max_t_fwer_p']:.4f}, year-bootstrap 95% CI [{atr['primary_ci_low']:.3f}, {atr['primary_ci_high']:.3f}]R.",
        "", "## Guardrails", "",
        "- NAS100 uses the same Engine, plugin, sizing, stops, targets, 0.5-tick synthetic half-spread, one-tick slippage and fees. Only the predeclared session set changes.",
        "- MNQ sequence fields use only entries already observed and prior campaigns whose exits were complete by the current entry.",
        "- Asia ADX/+DI/-DI are calculated on completed daily bars and shifted one session.",
        "- USDJPY initial risk uses original submitted DD30/DD50 quantities and stop prices against actual entry fills. Realized loss is never used as risk.",
        "- These results can justify prospective shadowing or a separately approved gate experiment, not automatic deployment.",
        "", "## Artifacts", "",
        f"Hub: `{HUB.relative_to(REPO)}/`", "",
        "DSR trials: " + ", ".join(f"`{x[0]}`" for x in TRIALS) + ".", "",
    ]
    summary = "\n".join(lines)
    (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
    body = "\n".join([x.replace("**", "") for x in lines[:12]]) + f"\n\nHub: {HUB.relative_to(REPO)}/\n"
    (HUB / "EMAIL.txt").write_text(body, encoding="utf-8")
    html = "<!doctype html><html><body style='font-family:Arial,sans-serif;color:#172033'><h2>Regime Atlas priority follow-ups</h2>" + "".join(f"<p>{x}</p>" for x in lines[6:10]) + "<p>No live or demo change. Full report and evidence tables attached.</p></body></html>"
    (HUB / "EMAIL.html").write_text(html, encoding="utf-8")
    verdicts = pd.DataFrame([
        {"priority": 1, "candidate": "NAS100 quarter-start", "answer": "survives unchanged-risk Engine" if nas_pass else "fails unchanged-risk Engine", "promotion": "research only"},
        {"priority": 2, "candidate": "MNQ weekday", "answer": "sequence explains most" if mnq_sequence_explains else "sequence does not explain most", "promotion": "research only"},
        {"priority": 3, "candidate": "USDJPY Asia ADX", "answer": "within-side strength" if asia_strength else "directional composition", "promotion": "research only"},
        {"priority": 4, "candidate": "USDJPY ATR", "answer": "survives R normalization" if atr_pass else "fails R normalization", "promotion": "research only"},
    ])
    verdicts.to_csv(HUB / "VERDICTS.csv", index=False)


def run(iterations: int = ITERATIONS, email: bool = False, reuse_nas: bool = False) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    freeze_trials()
    (HUB / "PREREGISTRATION.json").write_text(json.dumps({"frozen_at": datetime.now(timezone.utc).isoformat(), "trials": TRIALS, "iterations": iterations}, indent=2) + "\n", encoding="utf-8")
    nas_root = HUB / "nas100_quarter_start_engine"
    if reuse_nas and (nas_root / "RESULT.json").exists():
        nas = json.loads((nas_root / "RESULT.json").read_text(encoding="utf-8"))
        nas_table = pd.read_csv(nas_root / "ENGINE_RESULTS.csv")
    else:
        nas, nas_table = run_nas_engine()
    mnq, mnq_table = mnq_sequence_study(iterations)
    asia, asia_table = asia_adx_decomposition(iterations)
    atr, atr_table = usdjpy_atr_risk_normalization(iterations)
    make_charts(nas_table, mnq_table, asia_table, atr_table)
    write_reports(nas, mnq, asia, atr)
    finish_trials()
    meta = {"completed_at": datetime.now(timezone.utc).isoformat(), "iterations": iterations, "engine_replays": 2, "live_changes": 0, "results": {"nas": nas, "mnq": mnq, "asia": asia, "atr": atr}}
    (HUB / "RUN_COMPLETE.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if email:
        attachments = [HUB / "SUMMARY.md", HUB / "VERDICTS.csv", CHARTS / "priority_followups.png"]
        attachments += [
            HUB / "nas100_quarter_start_engine/ENGINE_RESULTS.csv",
            HUB / "mnq_weekday_sequence/WEEKDAY_SEQUENCE_TABLE.csv",
            HUB / "usdjpy_asia_adx_decomposition/ADX_SIDE_CELLS.csv",
            HUB / "usdjpy_atr_risk_normalization/ATR_R_NORMALIZED_RESULTS.csv",
        ]
        send_email(subject="potions: Regime Atlas priority follow-ups", body=(HUB / "EMAIL.txt").read_text(), html=(HUB / "EMAIL.html").read_text(), attachments=attachments)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=ITERATIONS)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--reuse-nas", action="store_true", help="reuse completed matched NAS Engine artifacts")
    args = ap.parse_args()
    run(args.iterations, args.email, args.reuse_nas)


if __name__ == "__main__":
    main()
