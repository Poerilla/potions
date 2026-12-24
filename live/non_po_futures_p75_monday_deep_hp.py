"""Deep-check + HP mill for Non-PO futures pair/trio books.

Pair: MES daily P75 apr_dec S_2R + MNQ Monday OR M3_S3_R2 opt
Trio: ES daily P75 apr_dec S_2R + MNQ Monday OR + MYM daily P75 apr_dec S_1_1_3

Frozen Engine+PaperBroker tapes. Portfolio path is additive DD50, matching
the exhaustive-basket protocol. HP is diagnostic only.

  python -m live.non_po_futures_p75_monday_deep_hp --email
"""

from __future__ import annotations

import argparse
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

from live.certified_exhaustive_baskets import (
    HOLDOUT_START,
    SLEEVE_CAPITAL,
    _align_intersection,
    _combine,
    _metrics_from_path,
    _pair_diag,
    _scale_for,
    _sleeve_arrays,
    futures_catalog,
    load_book,
)
from live.hourly_p75_retest_limit_futures import load_hourly_frame
from live.intraday_condition_profile import obv, rsi
from live.notify_email import send_email
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "non_po_futures_p75_monday_deep_hp"
NY = "America/New_York"
COHORT_START = pd.Timestamp("2021-03-04")
COHORT_END = pd.Timestamp("2026-03-03")
REFRESH_START = pd.Timestamp("2024-01-01")
DSR_PATH = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
EVENT_CAL = REPO / "data" / "validation" / "us_macro_event_calendar_2010_2026.csv"
N_SHIFT = 499
RNG_SEED = 20261221

BOOKS = {
    "mes_daily_p75": {
        "label": "MES daily P75 apr_dec S_2R",
        "symbol": "MES",
        "family": "daily_p75",
        "campaigns": HUB / "deep_check" / "mes_daily_p75" / "campaigns_robustness.csv",
        "snapshots": REPO / "live/state/daily_p75_range_v2b_broker/states/mes_p75_v2b_long_apr_dec_2R/feature_snapshots.csv",
        "min_n": 4,
    },
    "mnq_monday_opt": {
        "label": "MNQ Monday OR M3_S3_R2 opt",
        "symbol": "MNQ",
        "family": "monday_or",
        "campaigns": HUB / "deep_check" / "mnq_monday_opt" / "campaigns_robustness.csv",
        "snapshots": REPO
        / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/feature_snapshots.csv",
        "min_n": 40,
    },
    "es_daily_p75": {
        "label": "ES daily P75 apr_dec S_2R",
        "symbol": "ES",
        "family": "daily_p75",
        "campaigns": HUB / "deep_check" / "es_daily_p75" / "campaigns_robustness.csv",
        "snapshots": REPO / "live/state/daily_p75_range_v2b_broker/states/es_p75_v2b_long_apr_dec_2R/feature_snapshots.csv",
        "min_n": 5,
    },
    "mym_daily_p75": {
        "label": "MYM daily P75 apr_dec S_1_1_3",
        "symbol": "MYM",
        "family": "daily_p75",
        "campaigns": HUB / "deep_check" / "mym_daily_p75" / "campaigns_robustness.csv",
        "snapshots": REPO / "live/state/daily_p75_range_v2b_sizing_sweep/states/mym_apr_dec_S_1_1_3/feature_snapshots.csv",
        "min_n": 4,
    },
}

PORTFOLIOS = {
    "pair_mes_p75_mnq_monday": {
        "label": "Non-PO pair MES daily P75 + MNQ Monday OR",
        "keys": ["mes_daily_p75", "mnq_monday_opt"],
        "published_cohort_ns": 9.081028520889555,
        "published_max_ns": 9.670597744353177,
        "shortlist": "not in List D top-10; exhaustive pair FD",
    },
    "trio_es_p75_mnq_monday_mym_p75": {
        "label": "Non-PO trio ES daily P75 + MNQ Monday OR + MYM daily P75",
        "keys": ["es_daily_p75", "mnq_monday_opt", "mym_daily_p75"],
        "published_cohort_ns": 10.03178521961148,
        "published_max_ns": 12.465754074797271,
        "shortlist": "List D rank 4",
    },
}

HP_COLS = [
    ("dow", "Day of week"),
    ("week_of_month", "Week of month"),
    ("month_name", "Entry month"),
    ("hour_ny", "Entry hour (NY)"),
    ("side", "Side"),
    ("ma5_align", "5m MA vs trade"),
    ("rsi_bucket", "Hourly RSI bucket"),
    ("rsi_align", "Hourly RSI vs trade"),
    ("obv_align", "Hourly OBV vs trade"),
    ("atr_q_causal", "ATR14 causal quartile"),
    ("day_half_align", "Prior-day range half"),
    ("week_half_align", "Prior-week range half"),
    ("month_half_align", "Prior-month range half"),
    ("sma50_align", "Daily SMA50 vs trade"),
    ("sma150_align", "Daily SMA150 vs trade"),
    ("prior_outcome", "Prior campaign outcome"),
    ("macro_day", "Macro event day"),
    ("or_width_atr_q", "Monday OR width/ATR quartile"),
    ("p75_occupancy", "P75 sleeve in position"),
]


def _dsr_id() -> str:
    path = Path("/tmp/nonpo_dsr_id.txt")
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return ""


def _mark_dsr(status: str) -> None:
    trial = _dsr_id()
    if not trial or not DSR_PATH.exists():
        return
    lines = DSR_PATH.read_text(encoding="utf-8").splitlines()
    out = []
    for ln in lines:
        if ln.startswith(trial + ","):
            parts = ln.split(",")
            if parts:
                parts[-1] = status
                ln = ",".join(parts)
        out.append(ln)
    DSR_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def _progress(msg: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    line = msg.rstrip() + "\n"
    print(line, end="", flush=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(line)


def _money(x: float) -> str:
    return "%s$%s" % ("-" if x < 0 else "", format(abs(x), ",.0f"))


def _score(nets: np.ndarray) -> Dict[str, float]:
    nets = np.asarray(nets, dtype=float)
    if nets.size == 0:
        return {"n": 0, "net": 0.0, "stress": 0.0, "ns": 0.0, "wr": 0.0, "avg": 0.0, "pf": 0.0}
    eq = np.cumsum(nets)
    peak = np.maximum.accumulate(eq)
    stress = float((eq - peak).min())
    net = float(nets.sum())
    wins = float(nets[nets > 0].sum())
    losses = abs(float(nets[nets < 0].sum()))
    pf = (wins / losses) if losses > 1e-12 else (math.inf if wins > 0 else 0.0)
    return {
        "n": int(nets.size),
        "net": net,
        "stress": stress,
        "ns": (net / abs(stress)) if abs(stress) > 1e-9 else (99.0 if net > 0 else 0.0),
        "wr": float((nets > 0).mean()),
        "avg": float(nets.mean()),
        "pf": pf,
    }


def _to_ny(series: pd.Series) -> pd.Series:
    ts = pd.to_datetime(series, utc=True, errors="coerce")
    return ts.dt.tz_convert(NY)


def load_campaigns(book_id: str) -> pd.DataFrame:
    spec = BOOKS[book_id]
    df = pd.read_csv(spec["campaigns"])
    df["entry_ts"] = _to_ny(df["entry_ts"])
    df["exit_ts"] = _to_ny(df["exit_ts"])
    df["net_usd"] = pd.to_numeric(df["net_usd"], errors="coerce")
    df["entry_price"] = pd.to_numeric(df["entry_price"], errors="coerce")
    df["side"] = df["side"].astype(str).str.lower()
    df["book"] = book_id
    df["symbol"] = spec["symbol"]
    return df.sort_values("entry_ts").reset_index(drop=True)


def _daily_from_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    d = hourly.resample("1D", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    return d.dropna(subset=["open", "high", "low", "close"])


def build_feature_frames(symbol: str) -> Dict[str, pd.DataFrame]:
    hourly, _src = load_hourly_frame(symbol)
    h = hourly.copy()
    h["rsi14"] = rsi(h["close"], 14)
    h["obv"] = obv(h["close"], h["volume"])
    h["obv_ma20"] = h["obv"].rolling(20).mean()
    h["obv_cross"] = np.where(
        h["obv"] > h["obv_ma20"],
        "obv_above_ma",
        np.where(h["obv"] < h["obv_ma20"], "obv_below_ma", "obv_flat"),
    )
    h["rsi_bucket"] = pd.cut(
        h["rsi14"],
        bins=[-0.1, 30, 45, 55, 70, 100.1],
        labels=["rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_gt70"],
    ).astype(str)
    h_feat = h[["rsi14", "rsi_bucket", "obv_cross", "close"]].copy()
    h_feat.index = h_feat.index + pd.Timedelta(hours=1)
    h_feat = h_feat.reset_index().rename(columns={"ts": "ts"})
    if "ts" not in h_feat.columns:
        h_feat = h_feat.rename(columns={h_feat.columns[0]: "ts"})

    daily = _daily_from_hourly(hourly)
    d = daily.copy()
    prev = d[["high", "low", "close"]].shift(1)
    d["prev_day_high"] = prev["high"]
    d["prev_day_low"] = prev["low"]
    d["prev_day_mid"] = (prev["high"] + prev["low"]) / 2.0
    d["prev_close"] = prev["close"]
    tr = pd.concat(
        [(d["high"] - d["low"]), (d["high"] - d["close"].shift(1)).abs(), (d["low"] - d["close"].shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    d["atr14"] = tr.rolling(14).mean().shift(1)
    d["sma50"] = d["close"].rolling(50).mean().shift(1)
    d["sma150"] = d["close"].rolling(150).mean().shift(1)
    d["week"] = d.index.to_period("W-SUN")
    d["month"] = d.index.to_period("M")
    week_hl = d.groupby("week", sort=False).agg(w_high=("high", "max"), w_low=("low", "min"))
    month_hl = d.groupby("month", sort=False).agg(m_high=("high", "max"), m_low=("low", "min"))
    d = d.join(week_hl.shift(1), on="week")
    d = d.join(month_hl.shift(1), on="month")
    d["prev_week_mid"] = (d["w_high"] + d["w_low"]) / 2.0
    d["prev_month_mid"] = (d["m_high"] + d["m_low"]) / 2.0
    d_feat = d[
        [
            "prev_day_mid",
            "prev_week_mid",
            "prev_month_mid",
            "atr14",
            "sma50",
            "sma150",
            "prev_close",
            "w_high",
            "w_low",
            "m_high",
            "m_low",
        ]
    ].copy()
    d_feat.index = d_feat.index.normalize() + pd.Timedelta(days=1)
    d_feat = d_feat.reset_index().rename(columns={"ts": "ts"})
    if "ts" not in d_feat.columns:
        d_feat = d_feat.rename(columns={d_feat.columns[0]: "ts"})

    m5 = hourly.resample("5min").ffill().dropna(subset=["close"])
    # 5m from 1h cache is too coarse; rebuild from 1m when needed below.
    return {"h1": h_feat.sort_values("ts"), "d1": d_feat.sort_values("ts"), "hourly": hourly, "daily": daily}


def _load_5m(symbol: str) -> pd.DataFrame:
    from live.hourly_p75_retest_limit_futures import UNIVERSE_MAP, _needs_prior_day_front, _read_1m, _select_prior_day_front
    from live.hourly_p75_retest_limit_fx_cfd_metals import _to_ny_index

    _sym, _tick, src, min_price = UNIVERSE_MAP[symbol]
    cache = HUB / "feature_bars" / ("%s_5m.parquet" % symbol.lower())
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists() and cache.stat().st_mtime >= src.stat().st_mtime:
        df = pd.read_parquet(cache)
        df["ts"] = pd.to_datetime(df["ts"])
        if df["ts"].dt.tz is None:
            df["ts"] = df["ts"].dt.tz_localize(NY)
        else:
            df["ts"] = df["ts"].dt.tz_convert(NY)
        return df
    raw = _read_1m(src)
    raw["ts"] = _to_ny_index(raw["ts_event"])
    raw = raw.dropna(subset=["ts"]).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        raw[col] = pd.to_numeric(raw[col], errors="coerce")
    raw = raw.dropna(subset=["open", "high", "low", "close"])
    raw = raw.loc[
        (raw["open"] >= min_price)
        & (raw["high"] >= min_price)
        & (raw["low"] >= min_price)
        & (raw["close"] >= min_price)
    ]
    if _needs_prior_day_front(raw):
        raw = _select_prior_day_front(raw)
    raw = raw.set_index("ts").sort_index()
    m5 = raw.resample("5min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    m5 = m5.dropna(subset=["open", "high", "low", "close"]).reset_index()
    m5.to_parquet(cache, index=False)
    return m5


def _asof(left: pd.DataFrame, right: pd.DataFrame, cols: Sequence[str]) -> pd.DataFrame:
    l = left.sort_values("entry_ts").copy()
    r = right.sort_values("ts").copy()
    merged = pd.merge_asof(l, r, left_on="entry_ts", right_on="ts", direction="backward")
    out = left.copy()
    for col in cols:
        if col in merged.columns:
            out[col] = merged[col].values
    return out


def _causal_quartile(values: pd.Series) -> pd.Series:
    out = []
    hist: List[float] = []
    for val in values.tolist():
        if pd.isna(val) or len(hist) < 20:
            out.append("q_na")
        else:
            arr = np.asarray(hist, dtype=float)
            q = float(np.searchsorted(np.quantile(arr, [0.25, 0.5, 0.75]), float(val), side="right") + 1)
            out.append("atr_q%d" % int(min(max(q, 1), 4)))
        if pd.notna(val):
            hist.append(float(val))
    return pd.Series(out, index=values.index)


def _macro_flags(entry_ts: pd.Series) -> pd.Series:
    if not EVENT_CAL.exists():
        return pd.Series(["macro_na"] * len(entry_ts), index=entry_ts.index)
    cal = pd.read_csv(EVENT_CAL)
    cal["date"] = pd.to_datetime(cal["date"]).dt.date
    keep = cal["event_type"].astype(str).isin(["NFP", "CPI", "FOMC"])
    if "actionable_pre_session" in cal.columns:
        keep = keep & cal["actionable_pre_session"].astype(str).str.lower().isin(["true", "1"])
    days = set(cal.loc[keep, "date"])
    dates = entry_ts.dt.tz_convert(NY).dt.date
    return pd.Series(np.where(dates.isin(days), "macro_event", "macro_none"), index=entry_ts.index)


def annotate(book_id: str, campaigns: pd.DataFrame, feats: Dict[str, pd.DataFrame], m5: pd.DataFrame) -> pd.DataFrame:
    df = campaigns.copy()
    df = _asof(df, feats["h1"], ["rsi14", "rsi_bucket", "obv_cross"])
    df = _asof(
        df,
        feats["d1"],
        ["prev_day_mid", "prev_week_mid", "prev_month_mid", "atr14", "sma50", "sma150", "prev_close"],
    )
    m = m5.copy()
    m["sma9"] = m["close"].rolling(9).mean()
    m["sma21"] = m["close"].rolling(21).mean()
    m["ma_state"] = np.where(m["sma9"] > m["sma21"], "ma_bull", np.where(m["sma9"] < m["sma21"], "ma_bear", "ma_flat"))
    m_feat = m[["ts", "ma_state"]].copy()
    m_feat["ts"] = m_feat["ts"] + pd.Timedelta(minutes=5)
    df = _asof(df, m_feat, ["ma_state"])

    df["dow"] = df["entry_ts"].dt.day_name()
    df["week_of_month"] = ((df["entry_ts"].dt.day - 1) // 7 + 1).astype(int).astype(str)
    df["month_name"] = df["entry_ts"].dt.month_name()
    df["hour_ny"] = df["entry_ts"].dt.hour.astype(str)
    df["atr_q_causal"] = _causal_quartile(df["atr14"])
    df["macro_day"] = _macro_flags(df["entry_ts"])

    def half(px, mid):
        return np.where(px.isna() | mid.isna(), "range_na", np.where(px < mid, "lower_half", "upper_half"))

    df["day_half"] = half(df["entry_price"], df["prev_day_mid"])
    df["week_half"] = half(df["entry_price"], df["prev_week_mid"])
    df["month_half"] = half(df["entry_price"], df["prev_month_mid"])

    def align(side, half_col, name):
        good = ((side == "long") & (half_col == "lower_half")) | ((side == "short") & (half_col == "upper_half"))
        bad = ((side == "long") & (half_col == "upper_half")) | ((side == "short") & (half_col == "lower_half"))
        return np.where(half_col == "range_na", "%s_na" % name, np.where(good, "%s_aligned" % name, np.where(bad, "%s_opposed" % name, "%s_na" % name)))

    df["day_half_align"] = align(df["side"], df["day_half"], "day")
    df["week_half_align"] = align(df["side"], df["week_half"], "week")
    df["month_half_align"] = align(df["side"], df["month_half"], "month")
    df["ma5_align"] = np.where(
        df["ma_state"].isna(),
        "ma_na",
        np.where(
            ((df["side"] == "long") & (df["ma_state"] == "ma_bull")) | ((df["side"] == "short") & (df["ma_state"] == "ma_bear")),
            "ma_aligned",
            np.where(
                ((df["side"] == "long") & (df["ma_state"] == "ma_bear")) | ((df["side"] == "short") & (df["ma_state"] == "ma_bull")),
                "ma_opposed",
                "ma_flat",
            ),
        ),
    )
    df["rsi_align"] = np.where(
        df["rsi14"].isna(),
        "rsi_na",
        np.where(
            ((df["side"] == "long") & (df["rsi14"] >= 55)) | ((df["side"] == "short") & (df["rsi14"] <= 45)),
            "rsi_with",
            np.where(
                ((df["side"] == "long") & (df["rsi14"] <= 45)) | ((df["side"] == "short") & (df["rsi14"] >= 55)),
                "rsi_against",
                "rsi_neutral",
            ),
        ),
    )
    df["obv_align"] = np.where(
        df["obv_cross"].isna(),
        "obv_na",
        np.where(
            ((df["side"] == "long") & (df["obv_cross"] == "obv_above_ma"))
            | ((df["side"] == "short") & (df["obv_cross"] == "obv_below_ma")),
            "obv_aligned",
            np.where(
                ((df["side"] == "long") & (df["obv_cross"] == "obv_below_ma"))
                | ((df["side"] == "short") & (df["obv_cross"] == "obv_above_ma")),
                "obv_opposed",
                "obv_flat",
            ),
        ),
    )
    df["sma50_align"] = np.where(
        df["sma50"].isna() | df["prev_close"].isna(),
        "sma50_na",
        np.where(
            ((df["side"] == "long") & (df["prev_close"] >= df["sma50"]))
            | ((df["side"] == "short") & (df["prev_close"] < df["sma50"])),
            "sma50_aligned",
            "sma50_opposed",
        ),
    )
    df["sma150_align"] = np.where(
        df["sma150"].isna() | df["prev_close"].isna(),
        "sma150_na",
        np.where(
            ((df["side"] == "long") & (df["prev_close"] >= df["sma150"]))
            | ((df["side"] == "short") & (df["prev_close"] < df["sma150"])),
            "sma150_aligned",
            "sma150_opposed",
        ),
    )
    prior = df["net_usd"].shift(1)
    df["prior_outcome"] = np.where(prior.isna(), "prior_na", np.where(prior > 0, "prior_win", "prior_loss"))
    df["or_width_atr_q"] = "or_na"
    df["p75_occupancy"] = "p75_na"
    return df


def attach_monday_or_width(df: pd.DataFrame, snapshots: Path) -> pd.DataFrame:
    if not snapshots.exists():
        return df
    snap = pd.read_csv(snapshots)
    rng = snap[snap["feature_name"].astype(str) == "monday_or_range"].copy()
    if rng.empty:
        return df
    meta = rng["metadata_json"].apply(lambda s: json.loads(s) if isinstance(s, str) and s else {})
    rng["R"] = meta.apply(lambda m: float(m.get("R")) if m.get("R") is not None else np.nan)
    rng["week_monday"] = meta.apply(lambda m: str(m.get("week_monday") or ""))
    rng = rng.dropna(subset=["R"])
    out = df.copy()
    out["week_monday"] = (out["entry_ts"] - pd.to_timedelta(out["entry_ts"].dt.dayofweek, unit="D")).dt.strftime("%Y-%m-%d")
    by_week = rng.drop_duplicates("week_monday").set_index("week_monday")["R"]
    out["or_width"] = out["week_monday"].map(by_week)
    out["or_width_atr"] = out["or_width"] / out["atr14"]
    q = _causal_quartile(out["or_width_atr"])
    out["or_width_atr_q"] = q.str.replace("atr_", "or_")
    return out


def attach_p75_occupancy(monday: pd.DataFrame, p75: pd.DataFrame) -> pd.DataFrame:
    out = monday.copy()
    flags = []
    entries = p75["entry_ts"].tolist()
    exits = p75["exit_ts"].tolist()
    for ts in out["entry_ts"]:
        live = any((e <= ts) and (ts < x) for e, x in zip(entries, exits))
        flags.append("p75_in_position" if live else "p75_flat")
    out["p75_occupancy"] = flags
    return out


def profile_book(
    df: pd.DataFrame,
    min_n: int,
    cols: Optional[Sequence[Tuple[str, str]]] = None,
) -> Tuple[pd.DataFrame, Dict[str, float]]:
    baseline = _score(df["net_usd"].to_numpy(float))
    rows = []
    for col, title in (cols or HP_COLS):
        if col not in df.columns:
            continue
        for bucket, sub in df.groupby(df[col].astype(str), dropna=False):
            if str(bucket) in ("nan", "None", "q_na", "or_na", "p75_na", "macro_na", "sma50_na", "sma150_na", "rsi_na", "obv_na", "ma_na"):
                continue
            sc = _score(sub["net_usd"].to_numpy(float))
            if sc["n"] == 0:
                continue
            p0 = baseline["wr"]
            n0 = max(baseline["n"], 1)
            se = math.sqrt(max(p0 * (1 - p0) * (1 / sc["n"] + 1 / n0), 1e-12))
            z = (sc["wr"] - p0) / se if se > 0 else 0.0
            hold = sub[sub["entry_ts"] >= pd.Timestamp(HOLDOUT_START, tz=NY)]
            refresh = sub[sub["entry_ts"] >= pd.Timestamp(REFRESH_START, tz=NY)]
            hsc = _score(hold["net_usd"].to_numpy(float))
            rsc = _score(refresh["net_usd"].to_numpy(float))
            rows.append(
                {
                    "condition": title,
                    "col": col,
                    "bucket": str(bucket),
                    "n": sc["n"],
                    "wr": sc["wr"],
                    "avg_net": sc["avg"],
                    "net": sc["net"],
                    "ns": sc["ns"],
                    "wr_lift_pp": 100.0 * (sc["wr"] - baseline["wr"]),
                    "avg_lift": sc["avg"] - baseline["avg"],
                    "z_wr": z,
                    "holdout_n": hsc["n"],
                    "holdout_avg": hsc["avg"],
                    "holdout_wr": hsc["wr"],
                    "refresh_n": rsc["n"],
                    "refresh_avg": rsc["avg"],
                    "refresh_net": rsc["net"],
                    "min_n": min_n,
                    "eligible": sc["n"] >= min_n,
                    "dual_lift": (sc["wr"] > baseline["wr"]) and (sc["avg"] > baseline["avg"]),
                }
            )
    board = pd.DataFrame(rows)
    return board, baseline


def notable_mask(board: pd.DataFrame, baseline: Dict[str, float]) -> pd.Series:
    if board.empty:
        return pd.Series(dtype=bool)
    lift_bar = 0.35 * abs(baseline["avg"]) if baseline["avg"] != 0 else 0.0
    return (
        board["eligible"]
        & board["dual_lift"]
        & ((board["z_wr"].abs() >= 1.64) | (board["avg_lift"] >= lift_bar))
    )


def _closed_ns(nets: np.ndarray) -> float:
    return float(_score(nets)["ns"])


def null_candidate(df: pd.DataFrame, col: str, bucket: str, policy: str) -> Dict[str, float]:
    nets = df["net_usd"].to_numpy(float)
    mask = df[col].astype(str).to_numpy() == str(bucket)
    if policy == "skip":
        taken = nets.copy()
        taken[mask] = 0.0
    else:
        taken = nets.copy()
        taken[mask] = taken[mask] * 1.25
    obs = _closed_ns(taken) - _closed_ns(nets)
    rng = np.random.default_rng(RNG_SEED)
    ge = 0
    labels = df[col].astype(str).to_numpy()
    n = len(labels)
    for _ in range(N_SHIFT):
        shift = int(rng.integers(1, n)) if n > 1 else 0
        smask = np.roll(mask, shift)
        trial = nets.copy()
        if policy == "skip":
            trial[smask] = 0.0
        else:
            trial[smask] = trial[smask] * 1.25
        delta = _closed_ns(trial) - _closed_ns(nets)
        if delta >= obs - 1e-12:
            ge += 1
    p_shift = (1.0 + ge) / (1.0 + N_SHIFT)
    return {"obs_dns": obs, "p_shift": p_shift, "n_flag": int(mask.sum()), "n_shift": N_SHIFT}


def reconstruct_portfolio(pid: str, loaded: Dict[str, object], start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, object]:
    spec = PORTFOLIOS[pid]
    keys = spec["keys"]
    cal = _align_intersection(loaded, keys, start, end)
    scales = {k: _scale_for(loaded[k].native.get("stress_dd_usd") or 0.0, "dd50") for k in keys}
    arrays = [_sleeve_arrays(loaded[k], cal, scales[k]) for k in keys]
    comb = _combine(arrays)
    capital = SLEEVE_CAPITAL * len(keys)
    met = _metrics_from_path(comb["close"], comb["stress"], comb["realized"], capital, cal)
    hold_cal = cal[cal >= HOLDOUT_START]
    hold = {}
    if len(hold_cal) >= 40:
        h_arrays = [_sleeve_arrays(loaded[k], hold_cal, scales[k]) for k in keys]
        h_comb = _combine(h_arrays)
        hold = _metrics_from_path(h_comb["close"], h_comb["stress"], h_comb["realized"], capital, hold_cal)
    pair_rows = []
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a = arrays[i]
            b = arrays[j]
            a_pnl = np.diff(a["close"], prepend=a["close"][0])
            b_pnl = np.diff(b["close"], prepend=b["close"][0])
            diag = _pair_diag(a_pnl, b_pnl, a["units"], b["units"])
            pair_rows.append({"a": keys[i], "b": keys[j], **diag})
    integer_scales = {k: float(max(1, math.floor(scales[k]))) for k in keys}
    i_arrays = [_sleeve_arrays(loaded[k], cal, integer_scales[k]) for k in keys]
    i_comb = _combine(i_arrays)
    i_met = _metrics_from_path(i_comb["close"], i_comb["stress"], i_comb["realized"], capital, cal)
    native_arrays = [_sleeve_arrays(loaded[k], cal, 1.0) for k in keys]
    n_comb = _combine(native_arrays)
    n_met = _metrics_from_path(n_comb["close"], n_comb["stress"], n_comb["realized"], capital, cal)
    yearly = []
    close_pnl = comb["close"] - comb["close"][0]
    stress_pnl = comb["stress"] - comb["stress"][0]
    tmp_close = pd.Series(close_pnl, index=cal)
    tmp_stress = pd.Series(stress_pnl, index=cal)
    start_eq = capital
    for year, grp in tmp_close.groupby(tmp_close.index.year):
        idx = grp.index
        net = float(grp.iloc[-1] - grp.iloc[0]) if len(grp) else 0.0
        st = tmp_stress.loc[idx]
        eq = start_eq + (grp - grp.iloc[0])
        peak = eq.cummax()
        # year-local stress vs year start peak path is approximate; use min stress vs running year peak of close
        stress_eq = start_eq + (st - st.iloc[0])
        stress_dd = float((stress_eq - np.maximum.accumulate(np.maximum(eq.to_numpy(), stress_eq.to_numpy()))).min())
        yearly.append(
            {
                "year": int(year),
                "net_usd": net,
                "stress_dd_usd": stress_dd,
                "ns": (net / abs(stress_dd)) if abs(stress_dd) > 1e-9 else 0.0,
                "start_equity": start_eq,
                "end_equity": float(eq.iloc[-1]),
                "return": (float(eq.iloc[-1]) / start_eq - 1.0) if start_eq else 0.0,
            }
        )
        start_eq = float(eq.iloc[-1])
    sleeve_nets = {}
    for k, arr in zip(keys, arrays):
        sleeve_nets[k] = float((arr["close"] - arr["close"][0])[-1]) if len(arr["close"]) else 0.0
    return {
        "pid": pid,
        "keys": keys,
        "calendar": cal,
        "scales": scales,
        "integer_scales": integer_scales,
        "metrics": met,
        "holdout": hold,
        "integer_metrics": i_met,
        "native_metrics": n_met,
        "pairs": pair_rows,
        "yearly": yearly,
        "sleeve_nets": sleeve_nets,
        "close": comb["close"],
        "stress": comb["stress"],
        "capital": capital,
        "start": str(cal[0].date()) if len(cal) else "",
        "end": str(cal[-1].date()) if len(cal) else "",
    }


def _plot_portfolio(pid: str, rec: Dict[str, object]) -> None:
    cal = rec["calendar"]
    capital = rec["capital"]
    eq = capital + (rec["close"] - rec["close"][0])
    st = capital + (rec["stress"] - rec["stress"][0])
    fig, axes = plt.subplots(2, 1, figsize=(12, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    axes[0].plot(cal, eq, color="#1f4e79", lw=1.3, label="close")
    axes[0].plot(cal, st, color="#c0392b", lw=0.8, alpha=0.7, label="intrabar stress")
    axes[0].set_title(PORTFOLIOS[pid]["label"])
    axes[0].legend(loc="upper left")
    axes[0].grid(True, alpha=0.25)
    peak = np.maximum.accumulate(eq)
    axes[1].fill_between(cal, eq - peak, 0.0, color="#c0392b", alpha=0.35)
    axes[1].set_ylabel("close DD")
    axes[1].grid(True, alpha=0.25)
    fig.tight_layout()
    out = HUB / "charts"
    out.mkdir(parents=True, exist_ok=True)
    fig.savefig(out / ("%s_equity_dd.png" % pid), dpi=130)
    plt.close(fig)


def _fmt_metrics(met: Dict[str, float]) -> str:
    if not met:
        return "n/a"
    return "%s / %s / N/S %.2f / CAGR %.1f%% / Sharpe %.2f" % (
        _money(met.get("net_usd") or 0.0),
        _money(met.get("stress_dd_usd") or 0.0),
        float(met.get("ns") or 0.0),
        100.0 * float(met.get("cagr") or 0.0),
        float(met.get("sharpe") or 0.0),
    )


def run(email: bool) -> int:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "charts").mkdir(parents=True, exist_ok=True)
    dsr = _dsr_id()
    rid = begin_run(
        run_class="ha",
        variant_slug="non_po_futures_p75_monday_deep_hp",
        instrument="FUTURES",
        hub_path=str(HUB),
        dsr_trial_id=dsr,
        notes="Non-PO MES/ES/MYM daily P75 + MNQ Monday deep-check and HP mill",
        meta={"dsr": dsr, "holdout": "2023-01-01"},
    )
    try:
        catalog = {spec.book_id: spec for spec in futures_catalog()}
        loaded = {}
        for book_id in BOOKS:
            loaded[book_id] = load_book(catalog[book_id])
            _progress("loaded %s %s → %s campaigns=%s" % (book_id, loaded[book_id].coverage_start, loaded[book_id].coverage_end, loaded[book_id].campaigns))

        port_rows = []
        port_payload = {}
        for pid, spec in PORTFOLIOS.items():
            for window, start, end in (
                ("cohort", COHORT_START, COHORT_END),
                ("max_shared", pd.Timestamp("2021-03-04"), pd.Timestamp("2026-11-23")),
            ):
                rec = reconstruct_portfolio(pid, loaded, start, end)
                rec["window"] = window
                port_payload["%s__%s" % (pid, window)] = rec
                met = rec["metrics"]
                published = spec["published_cohort_ns"] if window == "cohort" else spec["published_max_ns"]
                match = abs(float(met.get("ns") or 0.0) - published) < 0.05
                port_rows.append(
                    {
                        "portfolio": pid,
                        "window": window,
                        "start": rec["start"],
                        "end": rec["end"],
                        "net_usd": met.get("net_usd"),
                        "stress_dd_usd": met.get("stress_dd_usd"),
                        "ns": met.get("ns"),
                        "cagr": met.get("cagr"),
                        "sharpe": met.get("sharpe"),
                        "published_ns": published,
                        "ns_match": match,
                        "holdout_ns": (rec["holdout"] or {}).get("ns"),
                        "integer_ns": rec["integer_metrics"].get("ns"),
                        "native_ns": rec["native_metrics"].get("ns"),
                        "scales": json.dumps({k: round(v, 6) for k, v in rec["scales"].items()}),
                    }
                )
                _progress(
                    "%s %s N/S %.2f published %.2f match=%s"
                    % (pid, window, float(met.get("ns") or 0.0), published, match)
                )
                if window == "max_shared":
                    _plot_portfolio(pid, rec)
                    pd.DataFrame(rec["yearly"]).to_csv(HUB / ("%s_yearly.csv" % pid), index=False)
                    pd.DataFrame(rec["pairs"]).to_csv(HUB / ("%s_pair_diag.csv" % pid), index=False)
        pd.DataFrame(port_rows).to_csv(HUB / "portfolio_metrics.csv", index=False)

        feat_cache: Dict[str, Dict[str, pd.DataFrame]] = {}
        m5_cache: Dict[str, pd.DataFrame] = {}
        annotated = {}
        for book_id, spec in BOOKS.items():
            symbol = spec["symbol"]
            if symbol not in feat_cache:
                _progress("features %s" % symbol)
                feat_cache[symbol] = build_feature_frames(symbol)
                m5_cache[symbol] = _load_5m(symbol)
            camps = load_campaigns(book_id)
            ann = annotate(book_id, camps, feat_cache[symbol], m5_cache[symbol])
            if spec["family"] == "monday_or":
                ann = attach_monday_or_width(ann, spec["snapshots"])
            annotated[book_id] = ann

        annotated["mnq_monday_opt"] = attach_p75_occupancy(annotated["mnq_monday_opt"], annotated["mes_daily_p75"])
        annotated["mnq_monday_opt"]["p75_occupancy_mes"] = annotated["mnq_monday_opt"]["p75_occupancy"]
        tmp = attach_p75_occupancy(annotated["mnq_monday_opt"], annotated["es_daily_p75"])
        annotated["mnq_monday_opt"]["p75_occupancy_es"] = tmp["p75_occupancy"]

        hp_summaries = {}
        notables_all = []
        null_rows = []
        for book_id, spec in BOOKS.items():
            df = annotated[book_id]
            extra_cols = list(HP_COLS)
            if book_id == "mnq_monday_opt":
                extra_cols = extra_cols + [("p75_occupancy_mes", "MES P75 in position"), ("p75_occupancy_es", "ES P75 in position")]
            board, baseline = profile_book(df, spec["min_n"], extra_cols)
            board.to_csv(HUB / ("%s_buckets.csv" % book_id), index=False)
            df.to_csv(HUB / ("%s_campaigns.csv" % book_id), index=False)
            notes = board[notable_mask(board, baseline)].sort_values(["avg_lift", "z_wr"], ascending=False)
            notes.to_csv(HUB / ("%s_notables.csv" % book_id), index=False)
            hp_summaries[book_id] = {"baseline": baseline, "n_notables": int(len(notes)), "min_n": spec["min_n"]}
            worst = board[board["eligible"] & (board["avg_net"] < 0) & (board["holdout_avg"] < 0)].sort_values("avg_net")
            worst.to_csv(HUB / ("%s_worst.csv" % book_id), index=False)
            candidates = pd.concat([notes.head(8), worst.head(6)], ignore_index=True).drop_duplicates(["col", "bucket"])
            for rec in notes.head(8).itertuples(index=False):
                notables_all.append({"book": book_id, **rec._asdict()})
            for rec in candidates.itertuples(index=False):
                for policy in ("skip", "size125"):
                    nul = null_candidate(df, rec.col, rec.bucket, policy)
                    hold = df[df["entry_ts"] >= pd.Timestamp(HOLDOUT_START, tz=NY)]
                    hold_base = _closed_ns(hold["net_usd"].to_numpy(float))
                    hmask = hold[rec.col].astype(str) == str(rec.bucket)
                    hnets = hold["net_usd"].to_numpy(float).copy()
                    if policy == "skip":
                        hnets[hmask.to_numpy()] = 0.0
                    else:
                        hnets[hmask.to_numpy()] = hnets[hmask.to_numpy()] * 1.25
                    hold_dns = _closed_ns(hnets) - hold_base
                    decision = "NOT_VALIDATED"
                    if policy == "size125":
                        decision = "MECHANICAL_SIZEUP" if nul["obs_dns"] > 0 else "NOT_VALIDATED"
                    elif nul["obs_dns"] > 0 and nul["p_shift"] <= 0.10 and hold_dns > 0 and rec.holdout_n >= max(2, spec["min_n"] // 4):
                        decision = "RESEARCH_LEAD"
                    null_rows.append(
                        {
                            "book": book_id,
                            "condition": rec.condition,
                            "bucket": rec.bucket,
                            "policy": policy,
                            "n": rec.n,
                            "obs_dns": nul["obs_dns"],
                            "p_shift": nul["p_shift"],
                            "holdout_dns": hold_dns,
                            "holdout_n": rec.holdout_n,
                            "decision": decision,
                        }
                    )
                    _progress(
                        "null %s %s=%s %s ΔN/S=%+.3f p=%.3f holdΔ=%+.3f %s"
                        % (book_id, rec.col, rec.bucket, policy, nul["obs_dns"], nul["p_shift"], hold_dns, decision)
                    )
        if notables_all:
            pd.DataFrame(notables_all).to_csv(HUB / "notables.csv", index=False)
        else:
            pd.DataFrame(columns=["book"]).to_csv(HUB / "notables.csv", index=False)
        pd.DataFrame(null_rows).to_csv(HUB / "nulls.csv", index=False)

        # write SUMMARY / EMAIL
        lines = [
            "# Non-PO futures P75 + Monday OR — deep-check and HP",
            "",
            "**Stance: RESEARCH ONLY / CONTINUE PAPER.** Frozen additive DD50 tapes. Shared-account joint broker unverified. HP is diagnostic; no filter is promoted.",
            "",
            "DSR `%s`. Holdout frozen **2023-01-01**. Coverage cohort **2021-03-04 → 2026-03-03**." % dsr,
            "",
            "## Portfolio reconstruction",
            "",
        ]
        metrics_df = pd.DataFrame(port_rows)
        for pid, spec in PORTFOLIOS.items():
            lines.append("### %s" % spec["label"])
            lines.append("")
            lines.append("- Members: %s" % " + ".join(spec["keys"]))
            lines.append("- Shortlist: %s" % spec["shortlist"])
            for window in ("cohort", "max_shared"):
                rec = port_payload["%s__%s" % (pid, window)]
                met = rec["metrics"]
                lines.append(
                    "- %s %s → %s: %s. Integer-floor N/S %.2f. Native 1-copy N/S %.2f. Holdout N/S %s."
                    % (
                        window,
                        rec["start"],
                        rec["end"],
                        _fmt_metrics(met),
                        float(rec["integer_metrics"].get("ns") or 0.0),
                        float(rec["native_metrics"].get("ns") or 0.0),
                        ("%.2f" % rec["holdout"]["ns"]) if rec["holdout"] else "n/a",
                    )
                )
                pub = spec["published_cohort_ns"] if window == "cohort" else spec["published_max_ns"]
                lines.append("  Published N/S %.2f; reconstruction match within 0.05: **%s**." % (pub, abs(float(met.get("ns") or 0) - pub) < 0.05))
            rec = port_payload["%s__max_shared" % pid]
            lines.append("- DD50 scales: %s" % json.dumps({k: round(v, 4) for k, v in rec["scales"].items()}))
            lines.append("- Integer-floor scales: %s" % json.dumps(rec["integer_scales"]))
            lines.append("- Sleeve contribution (max shared, scaled $): %s" % json.dumps({k: round(v, 0) for k, v in rec["sleeve_nets"].items()}))
            if rec["pairs"]:
                for prow in rec["pairs"]:
                    lines.append(
                        "- Pair %s/%s daily PnL corr %.3f, overlap %.1f%%, joint-negative days %.1f%%."
                        % (
                            prow["a"],
                            prow["b"],
                            float(prow["corr_daily_pnl"]) if pd.notna(prow["corr_daily_pnl"]) else float("nan"),
                            100.0 * float(prow["overlap_position_frac"]),
                            100.0 * float(prow["joint_negative_day_frac"]),
                        )
                    )
            lines.append("")
            ydf = pd.DataFrame(rec["yearly"])
            if not ydf.empty:
                lines.append("| Year | Net | Stress | N/S | Return |")
                lines.append("|---:|---:|---:|---:|---:|")
                for row in ydf.to_dict("records"):
                    lines.append(
                        "| %d | %s | %s | %.2f | %.1f%% |"
                        % (row["year"], _money(row["net_usd"]), _money(row["stress_dd_usd"]), row["ns"], 100.0 * row["return"])
                    )
                lines.append("")

        lines += ["## Sleeve deep-check headlines", ""]
        for book_id, spec in BOOKS.items():
            ypath = HUB / "deep_check" / book_id / "YEARLY.md"
            rpath = HUB / "deep_check" / book_id / "ROBUSTNESS_AUDIT.md"
            camps = annotated[book_id]
            sc = _score(camps["net_usd"].to_numpy(float))
            lines.append(
                "- **%s**: %d campaigns, campaign net %s, WR %.1f%%, PF %.2f. Deep-check: `%s` / `%s`."
                % (spec["label"], sc["n"], _money(sc["net"]), 100.0 * sc["wr"], sc["pf"] if math.isfinite(sc["pf"]) else 99.0, ypath.relative_to(REPO), rpath.relative_to(REPO))
            )
        lines += ["", "## High-probability profile", ""]
        lines.append("Monday min-n **40**. Daily P75 min-n is small because those books have 11–26 campaigns; those rows are hypotheses only.")
        lines.append("")
        if notables_all:
            lines.append("### Dual-lift notables")
            lines.append("")
            lines.append("| Book | Condition | Bucket | n | WR lift pp | Avg lift | z_WR | Holdout n | Holdout avg |")
            lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|")
            for rec in notables_all:
                lines.append(
                    "| %s | %s | %s | %d | %+.1f | %s | %.2f | %d | %s |"
                    % (
                        rec["book"],
                        rec["condition"],
                        rec["bucket"],
                        rec["n"],
                        rec["wr_lift_pp"],
                        _money(rec["avg_lift"]),
                        rec["z_wr"],
                        rec["holdout_n"],
                        _money(rec["holdout_avg"]),
                    )
                )
            lines.append("")
        else:
            lines.append("No dual-lift notable cleared the heuristic bar.")
            lines.append("")
        lines.append("### Weak eligible buckets (negative avg and negative holdout avg)")
        lines.append("")
        weak_any = False
        for book_id in BOOKS:
            wpath = HUB / ("%s_worst.csv" % book_id)
            if not wpath.exists():
                continue
            wdf = pd.read_csv(wpath)
            if wdf.empty:
                continue
            weak_any = True
            lines.append("**%s**" % BOOKS[book_id]["label"])
            lines.append("")
            lines.append("| Condition | Bucket | n | WR | Avg | Net | Holdout n | Holdout avg |")
            lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
            for rec in wdf.head(8).itertuples(index=False):
                lines.append(
                    "| %s | %s | %d | %.1f%% | %s | %s | %d | %s |"
                    % (rec.condition, rec.bucket, rec.n, 100.0 * rec.wr, _money(rec.avg_net), _money(rec.net), rec.holdout_n, _money(rec.holdout_avg))
                )
            lines.append("")
        if not weak_any:
            lines.append("No eligible bucket had negative full-sample and holdout average.")
            lines.append("")
        if null_rows:
            lines.append("### Nulls on notable buckets (skip and 1.25×)")
            lines.append("")
            lines.append("| Book | Condition=bucket | Policy | ΔN/S | p_shift | Holdout ΔN/S | Decision |")
            lines.append("|---|---|---|---:|---:|---:|---|")
            for rec in null_rows:
                lines.append(
                    "| %s | %s=%s | %s | %+.2f | %.3f | %+.2f | %s |"
                    % (rec["book"], rec["condition"], rec["bucket"], rec["policy"], rec["obs_dns"], rec["p_shift"], rec["holdout_dns"], rec["decision"])
                )
            lines.append("")
        leads = [r for r in null_rows if r["decision"] == "RESEARCH_LEAD"]
        lines += [
            "## HP stance",
            "",
            "- Skip-policy research leads clearing circular-shift p≤0.10 and positive holdout ΔN/S: **%d**." % len(leads),
            "- 1.25× lifts on already-profitable buckets are labeled MECHANICAL_SIZEUP; they are not HP size-up validation (no matched-exposure / master / walk-forward).",
            "- None of these is a promotion gate. Daily P75 samples are too small for a live sit-out.",
            "- Monday OR already skips Jul/Oct and Tuesday; remaining calendar lifts stay hypotheses.",
            "- Portfolio diversification is the main robustness finding: P75 swing vs Monday intraday, low overlap.",
            "- MNQ Monday Wednesday campaigns are the main weak calendar bucket; sit-out remains a hypothesis until a frozen broker replay.",
            "",
            "Hub: `live/state/non_po_futures_p75_monday_deep_hp/`",
        ]
        summary = "\n".join(lines) + "\n"
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")

        email_lines = [
            "potions: Non-PO futures P75 + Monday OR deep-check / HP",
            "Hub: live/state/non_po_futures_p75_monday_deep_hp/",
            "DSR: %s" % dsr,
            "Stance: RESEARCH ONLY / CONTINUE PAPER. No demo change.",
            "",
        ]
        for pid, spec in PORTFOLIOS.items():
            rec = port_payload["%s__cohort" % pid]
            email_lines.append("%s cohort: %s" % (spec["label"], _fmt_metrics(rec["metrics"])))
            recm = port_payload["%s__max_shared" % pid]
            email_lines.append("  max-shared: %s; holdout N/S %s" % (_fmt_metrics(recm["metrics"]), ("%.2f" % recm["holdout"]["ns"]) if recm["holdout"] else "n/a"))
        email_lines.append("HP research leads: %d. See SUMMARY.md." % len(leads))
        email_body = "\n".join(email_lines) + "\n"
        (HUB / "EMAIL.txt").write_text(email_body, encoding="utf-8")

        pair_c = port_payload["pair_mes_p75_mnq_monday__cohort"]["metrics"]
        complete_run(
            rid,
            net_usd=pair_c.get("net_usd"),
            stress_dd_usd=pair_c.get("stress_dd_usd"),
            ns=pair_c.get("ns"),
            trades=int(sum(hp_summaries[k]["baseline"]["n"] for k in BOOKS)),
            notes="deep-check+HP pair/trio",
        )
        _mark_dsr("peek_complete")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"ok": True, "dsr": dsr, "leads": len(leads), "portfolios": list(PORTFOLIOS)}, indent=2),
            encoding="utf-8",
        )
        if email:
            send_email(subject="potions: Non-PO futures P75+Monday deep-check/HP complete", body=email_body)
            _progress("email sent")
        _progress("done")
        return 0
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-1500:])
        _mark_dsr("peek_failed")
        if email:
            try:
                send_email(
                    subject="potions: Non-PO futures P75+Monday deep-check/HP FAILED",
                    body=traceback.format_exc()[-2500:],
                )
            except Exception:
                pass
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    return run(email=args.email)


if __name__ == "__main__":
    raise SystemExit(main())
