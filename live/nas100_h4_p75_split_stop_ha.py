"""High-probability mill for the NAS100 4-hour P75 28/60 split-stop book.

Research only. Features are entry-asof from completed bars. Lookbacks that are
too short for the 4-hour parent are not ranked.

  python -m live.nas100_h4_p75_split_stop_ha --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .hp_catalog.features import annotate_catalog
from .hp_catalog.registry import CATALOG_CONDITION_COLS
from .intraday_condition_overlay import apply_policy, score_nets
from .intraday_condition_profile import summarize_bucket
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "live" / "state" / "nas100_h4_p75_split_stop"
SID = "nas100_h4p75_sl28_sl60_qty2_re2"
FILLS = SOURCE / "states" / SID / "fills.csv"
HUB = REPO / "live" / "state" / "nas100_h4_p75_split_stop_ha"
NY = "America/New_York"
MIN_N = 12
HOLDOUT = pd.Timestamp("2024-01-01", tz=NY)
DSR_ID = "TRL-NAS100-H4P75-SPLIT-STOP-HA-20261226"
LEDGER_ID = "brl_c8577ec85991"
N_SHIFT = 999
N_PLACEBO = 2000

SHORT_CATALOG = {"cat_rsi2_bucket", "cat_connors_bucket"}

CONDITIONS: List[Tuple[str, str]] = [
    ("dow", "Day of week"),
    ("week_of_month", "Week of month"),
    ("month_name", "Entry month"),
    ("hour_ny", "Entry hour (NY)"),
    ("side", "Side"),
    ("attempt", "Attempt"),
    ("h4_ema_align", "H4 EMA50/200 vs trade"),
    ("h4_rsi_bucket", "H4 RSI14 bucket"),
    ("h4_rsi_align", "H4 RSI14 vs trade"),
    ("h4_atr_q", "H4 ATR14 causal quartile"),
    ("h1_ema400_align", "H1 EMA400 vs trade"),
    ("d1_ema50_align", "Daily EMA50 vs trade"),
    ("d1_atr_q", "Daily ATR14 causal quartile"),
    ("day_half_align", "Prior-day range half"),
    ("week_half_align", "Prior-week range half"),
    ("month_half_align", "Prior-month range half"),
]
CONDITIONS.extend(
    (col, title)
    for col, title in CATALOG_CONDITION_COLS
    if col not in SHORT_CATALOG
)


def _read_bars(path: Path, ts_col: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    if ts_col == "date":
        df["ts"] = pd.to_datetime(df[ts_col]).dt.tz_localize(NY)
    else:
        df["ts"] = pd.to_datetime(df[ts_col], utc=True).dt.tz_convert(NY)
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.dropna(subset=["ts", "close"]).sort_values("ts").drop_duplicates("ts")


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    up = delta.clip(lower=0.0)
    down = -delta.clip(upper=0.0)
    ma_up = up.ewm(alpha=1 / period, adjust=False).mean()
    ma_down = down.ewm(alpha=1 / period, adjust=False).mean()
    rs = ma_up / ma_down.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev).abs(),
            (df["low"] - prev).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()


def _align(side: pd.Series, bull: pd.Series, bear: pd.Series, name: str) -> np.ndarray:
    return np.where(
        bull.isna() | bear.isna(),
        "%s_na" % name,
        np.where(
            ((side == "long") & bull) | ((side == "short") & bear),
            "%s_with" % name,
            np.where(
                ((side == "long") & bear) | ((side == "short") & bull),
                "%s_against" % name,
                "%s_flat" % name,
            ),
        ),
    )


def _asof(left: pd.DataFrame, right: pd.DataFrame, cols: Sequence[str]) -> pd.DataFrame:
    merged = pd.merge_asof(
        left.sort_values("entry_ts"),
        right.sort_values("available_ts"),
        left_on="entry_ts",
        right_on="available_ts",
        direction="backward",
    )
    out = left.copy()
    for col in cols:
        out[col] = merged[col].to_numpy()
    return out


def campaigns_from_fills(path: Path) -> pd.DataFrame:
    fills = pd.read_csv(path)
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce").fillna(1.0)
    rows = []
    for trade_id, group in fills.sort_values("ts").groupby("trade_id"):
        entries = group[group["reason"].astype(str) == "entry"]
        exits = group[group["reason"].astype(str) != "entry"]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        side = "long" if str(entry["side"]).lower() in {"buy", "long"} else "short"
        entry_px = float(entry["price"])
        net = 0.0
        for _, ex in exits.iterrows():
            qty = float(ex["quantity"])
            px = float(ex["price"])
            pts = px - entry_px if side == "long" else entry_px - px
            net += pts * qty
        rows.append(
            {
                "campaign_id": str(trade_id),
                "book": SID,
                "symbol": "NAS100",
                "side": side,
                "attempt": "second" if str(trade_id).endswith("_re2") else "first",
                "entry_ts": pd.Timestamp(entry["ts"]),
                "exit_ts": pd.Timestamp(exits["ts"].max()),
                "entry_price": entry_px,
                "net_usd": float(net),
                "units": float(entries["quantity"].sum()),
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def annotate(campaigns: pd.DataFrame) -> pd.DataFrame:
    df = campaigns.copy()
    df["dow"] = df["entry_ts"].dt.day_name()
    df["week_of_month"] = ((df["entry_ts"].dt.day - 1) // 7 + 1).astype(int)
    df["month_name"] = df["entry_ts"].dt.month_name()
    df["hour_ny"] = df["entry_ts"].dt.hour
    df["year"] = df["entry_ts"].dt.year

    h4 = _read_bars(REPO / "fx" / "nas100_4h.csv", "ts_event")
    h4["ema50"] = _ema(h4["close"], 50)
    h4["ema200"] = _ema(h4["close"], 200)
    h4["rsi14"] = _rsi(h4["close"], 14)
    h4["atr14"] = _atr(h4, 14)
    h4["available_ts"] = h4["ts"] + pd.Timedelta(hours=4)
    df = _asof(df, h4, ["ema50", "ema200", "rsi14", "atr14", "close"])
    df = df.rename(columns={"ema50": "h4_ema50", "ema200": "h4_ema200", "rsi14": "h4_rsi14", "atr14": "h4_atr14", "close": "h4_close"})
    df["h4_ema_align"] = _align(df["side"], df["h4_ema50"] > df["h4_ema200"], df["h4_ema50"] < df["h4_ema200"], "h4_ema")
    df["h4_rsi_bucket"] = pd.cut(
        df["h4_rsi14"],
        bins=[-0.1, 30, 45, 55, 70, 100.1],
        labels=["rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_gt70"],
    ).astype(str)
    df["h4_rsi_align"] = _align(df["side"], df["h4_rsi14"] >= 55, df["h4_rsi14"] <= 45, "h4_rsi")
    df["h4_atr_q"] = _causal_quartile(df["entry_ts"], df["h4_atr14"])

    h1 = _read_bars(REPO / "fx" / "nas100_1h.csv", "ts_event")
    h1["ema400"] = _ema(h1["close"], 400)
    h1["available_ts"] = h1["ts"] + pd.Timedelta(hours=1)
    df = _asof(df, h1, ["ema400", "close"])
    df = df.rename(columns={"ema400": "h1_ema400", "close": "h1_close"})
    df["h1_ema400_align"] = _align(df["side"], df["h1_close"] > df["h1_ema400"], df["h1_close"] < df["h1_ema400"], "h1_ema400")

    d1 = _read_bars(REPO / "fx" / "nas100_daily.csv", "date")
    d1["ema50"] = _ema(d1["close"], 50)
    d1["atr14"] = _atr(d1, 14)
    prev = d1[["high", "low"]].shift(1)
    d1["prev_day_mid"] = (prev["high"] + prev["low"]) / 2.0
    d1["week"] = d1["ts"].dt.to_period("W-SUN")
    d1["month"] = d1["ts"].dt.to_period("M")
    week_hl = d1.groupby("week", sort=False).agg(w_high=("high", "max"), w_low=("low", "min"))
    month_hl = d1.groupby("month", sort=False).agg(m_high=("high", "max"), m_low=("low", "min"))
    d1 = d1.join(week_hl.shift(1), on="week")
    d1 = d1.join(month_hl.shift(1), on="month")
    d1["prev_week_mid"] = (d1["w_high"] + d1["w_low"]) / 2.0
    d1["prev_month_mid"] = (d1["m_high"] + d1["m_low"]) / 2.0
    # Daily row is usable on the next NY date.
    d1["available_ts"] = d1["ts"].dt.normalize() + pd.Timedelta(days=1)
    df = _asof(df, d1, ["ema50", "atr14", "close", "prev_day_mid", "prev_week_mid", "prev_month_mid"])
    df = df.rename(columns={"ema50": "d1_ema50", "atr14": "d1_atr14", "close": "d1_close"})
    df["d1_ema50_align"] = _align(df["side"], df["d1_close"] > df["d1_ema50"], df["d1_close"] < df["d1_ema50"], "d1_ema50")
    df["d1_atr_q"] = _causal_quartile(df["entry_ts"], df["d1_atr14"])

    def half(px: pd.Series, mid: pd.Series) -> pd.Series:
        return pd.Series(
            np.where(px.isna() | mid.isna(), "range_na", np.where(px < mid, "lower_half", "upper_half")),
            index=px.index,
        )

    def half_align(side: pd.Series, half_col: pd.Series, name: str) -> np.ndarray:
        good = ((side == "long") & (half_col == "lower_half")) | ((side == "short") & (half_col == "upper_half"))
        bad = ((side == "long") & (half_col == "upper_half")) | ((side == "short") & (half_col == "lower_half"))
        return np.where(half_col == "range_na", "%s_na" % name, np.where(good, "%s_aligned" % name, np.where(bad, "%s_opposed" % name, "%s_na" % name)))

    df["day_half_align"] = half_align(df["side"], half(df["entry_price"], df["prev_day_mid"]), "day")
    df["week_half_align"] = half_align(df["side"], half(df["entry_price"], df["prev_week_mid"]), "week")
    df["month_half_align"] = half_align(df["side"], half(df["entry_price"], df["prev_month_mid"]), "month")

    df = annotate_catalog(df, "NAS100", tf="1d")
    return df.sort_values("entry_ts").reset_index(drop=True)


def _causal_quartile(ts: pd.Series, values: pd.Series) -> List[str]:
    labels = []
    hist: List[float] = []
    for value in values.tolist():
        if value is None or (isinstance(value, float) and not np.isfinite(value)) or len(hist) < 20:
            labels.append("atr_na")
        else:
            cuts = np.quantile(hist, [0.25, 0.5, 0.75])
            if value <= cuts[0]:
                labels.append("atr_q1")
            elif value <= cuts[1]:
                labels.append("atr_q2")
            elif value <= cuts[2]:
                labels.append("atr_q3")
            else:
                labels.append("atr_q4")
        if value is not None and isinstance(value, (int, float)) and np.isfinite(value):
            hist.append(float(value))
    _ = ts
    return labels


def profile(df: pd.DataFrame) -> Tuple[pd.DataFrame, Dict[str, float], List[dict]]:
    baseline = {
        "n": float(len(df)),
        "wr": float((df["net_usd"] > 0).mean()) if len(df) else 0.0,
        "avg_net": float(df["net_usd"].mean()) if len(df) else 0.0,
        "net": float(df["net_usd"].sum()) if len(df) else 0.0,
    }
    rows = []
    notables = []
    scale = max(abs(baseline["avg_net"]), 1.0)
    for col, title in CONDITIONS:
        if col not in df.columns:
            continue
        for val, group in df.groupby(col, dropna=False):
            stats = summarize_bucket(group, baseline)
            if stats.get("n", 0) < MIN_N:
                continue
            row = {"condition": title, "bucket": str(val), "column": col, **stats}
            rows.append(row)
            notable = (
                stats["n"] >= MIN_N
                and (abs(stats["z_wr"]) >= 1.64 or abs(stats["avg_lift"]) >= 0.35 * scale)
                and stats["avg_lift"] > 0
                and stats["wr_lift_pp"] > 0
            )
            if notable:
                notables.append(row)
    table = pd.DataFrame(rows)
    if not table.empty:
        table = table.sort_values(["avg_lift", "wr_lift_pp"], ascending=False).reset_index(drop=True)
    notables = sorted(notables, key=lambda row: (row["avg_lift"], row["wr_lift_pp"]), reverse=True)
    return table, baseline, notables


def _mask(df: pd.DataFrame, column: str, bucket: str) -> np.ndarray:
    return df[column].astype(str).to_numpy() == str(bucket)


def _delta_ns(df: pd.DataFrame, mask: np.ndarray, policy: str, mult: float) -> float:
    base = score_nets(df["net_usd"].to_numpy(dtype=float))
    scored = score_nets(apply_policy(df, mask, policy, mult))
    return float(scored["ns"] - base["ns"])


def overlays(df: pd.DataFrame, notables: List[dict]) -> pd.DataFrame:
    rows = []
    policies = [("filter", 0.0), ("size_1.25", 1.25), ("size_1.5", 1.5)]
    base = score_nets(df["net_usd"].to_numpy(dtype=float), label="baseline")
    hold = df["entry_ts"] >= HOLDOUT
    for hit in notables[:12]:
        mask = _mask(df, hit["column"], hit["bucket"])
        for policy, mult in policies:
            scored = score_nets(apply_policy(df, mask, policy, mult), label=policy)
            pre = df.loc[~hold]
            post = df.loc[hold]
            pre_mask = mask[(~hold).to_numpy()]
            post_mask = mask[hold.to_numpy()]
            pre_base = score_nets(pre["net_usd"].to_numpy(dtype=float))
            post_base = score_nets(post["net_usd"].to_numpy(dtype=float))
            pre_sc = score_nets(apply_policy(pre, pre_mask, policy, mult)) if len(pre) else pre_base
            post_sc = score_nets(apply_policy(post, post_mask, policy, mult)) if len(post) else post_base
            rows.append(
                {
                    "condition": hit["condition"],
                    "bucket": hit["bucket"],
                    "column": hit["column"],
                    "policy": policy,
                    "n_hp": int(mask.sum()),
                    "net": scored["net"],
                    "ns": scored["ns"],
                    "delta_net": scored["net"] - base["net"],
                    "delta_ns": scored["ns"] - base["ns"],
                    "pre_delta_ns": pre_sc["ns"] - pre_base["ns"],
                    "holdout_delta_ns": post_sc["ns"] - post_base["ns"],
                    "holdout_n": int(len(post)),
                    "holdout_hp": int(post_mask.sum()) if len(post) else 0,
                }
            )
    return pd.DataFrame(rows)


def nulls(df: pd.DataFrame, overlay: pd.DataFrame) -> pd.DataFrame:
    if overlay.empty:
        return pd.DataFrame()
    ranked = overlay[overlay["delta_ns"] > 0].sort_values(["delta_ns", "delta_net"], ascending=False).head(8)
    rng = np.random.default_rng(20261226)
    years = df["year"].to_numpy()
    n = len(df)
    rows = []
    for _, hit in ranked.iterrows():
        mask = _mask(df, hit["column"], hit["bucket"])
        hp_n = int(mask.sum())
        if hp_n < MIN_N or hp_n > n - MIN_N:
            continue
        policy = str(hit["policy"])
        mult = 1.25 if policy == "size_1.25" else 1.5 if policy == "size_1.5" else 0.0
        obs = _delta_ns(df, mask, policy, mult)
        shift_ge = 0
        step = max(1, n // N_SHIFT)
        for k in range(1, N_SHIFT + 1):
            rolled = np.roll(mask, int(k * step) % n)
            if _delta_ns(df, rolled, policy, mult) >= obs - 1e-12:
                shift_ge += 1
        p_shift = (1.0 + shift_ge) / (1.0 + N_SHIFT)
        placebo_ge = 0
        idx_by_year = {year: np.flatnonzero(years == year) for year in np.unique(years)}
        hp_year = {year: int(mask[years == year].sum()) for year in idx_by_year}
        for _ in range(N_PLACEBO):
            fake = np.zeros(n, dtype=bool)
            for year, ix in idx_by_year.items():
                k = min(hp_year[year], len(ix))
                if k <= 0:
                    continue
                fake[rng.choice(ix, size=k, replace=False)] = True
            if _delta_ns(df, fake, policy, mult) >= obs - 1e-12:
                placebo_ge += 1
        p_placebo = (1.0 + placebo_ge) / (1.0 + N_PLACEBO)
        decision = "null_pass" if obs > 0 and p_shift <= 0.05 and p_placebo <= 0.05 else "keep_research"
        if obs <= 0:
            decision = "no_lift"
        rows.append(
            {
                "condition": hit["condition"],
                "bucket": hit["bucket"],
                "policy": policy,
                "delta_ns": obs,
                "p_shift": p_shift,
                "p_placebo": p_placebo,
                "holdout_delta_ns": hit["holdout_delta_ns"],
                "decision": decision,
            }
        )
    return pd.DataFrame(rows)


def write_report(df: pd.DataFrame, baseline: Dict[str, float], notables: List[dict], overlay: pd.DataFrame, null_df: pd.DataFrame, ledger_id: str) -> str:
    hold = df[df["entry_ts"] >= HOLDOUT]
    lines = [
        "NAS100 4-hour P75 28/60 split-stop high-probability mill",
        "",
        "Research only. Hub: %s" % HUB,
        "Book: %s. Campaigns %d. Net $%.1f. WR %.1f%%. Avg $%.2f."
        % (SID, int(baseline["n"]), baseline["net"], 100.0 * baseline["wr"], baseline["avg_net"]),
        "Holdout from 2024-01-01: %d campaigns, net $%.1f."
        % (len(hold), float(hold["net_usd"].sum()) if len(hold) else 0.0),
        "Ranked lookbacks are completed H4, daily, and H1 EMA400. Short 5m/hourly/M1 windows and RSI2 are not ranked.",
        "",
        "Notables:",
    ]
    if not notables:
        lines.append("None cleared the frozen notable bar.")
    for row in notables[:12]:
        lines.append(
            "%s | %s | n=%d | WR %.1f%% | avg $%.1f | lift $%.1f | z %.2f"
            % (row["condition"], row["bucket"], int(row["n"]), 100.0 * row["wr"], row["avg_net"], row["avg_lift"], row["z_wr"])
        )
    lines.extend(["", "Best overlay delta N/S:"])
    if overlay.empty:
        lines.append("No overlay candidates.")
    else:
        top = overlay.sort_values(["delta_ns", "delta_net"], ascending=False).head(8)
        for _, row in top.iterrows():
            lines.append(
                "%s | %s | %s | dN/S %.2f | holdout dN/S %.2f | HP n=%d"
                % (row["condition"], row["bucket"], row["policy"], row["delta_ns"], row["holdout_delta_ns"], int(row["n_hp"]))
            )
    lines.extend(["", "Nulls:"])
    if null_df.empty:
        lines.append("No positive delta-N/S overlay was eligible for the nulls.")
    else:
        for _, row in null_df.iterrows():
            lines.append(
                "%s | %s | %s | dN/S %.2f | shift p %.3f | placebo p %.3f | holdout dN/S %.2f | %s"
                % (
                    row["condition"],
                    row["bucket"],
                    row["policy"],
                    row["delta_ns"],
                    row["p_shift"],
                    row["p_placebo"],
                    row["holdout_delta_ns"],
                    row["decision"],
                )
            )
    passed = int((null_df["decision"] == "null_pass").sum()) if not null_df.empty else 0
    lines.extend(
        [
            "",
            "Null passes: %d. Diagnostic only. No filter or size-up is promoted." % passed,
            "2024+ holdout is selection-conditioned.",
            "Stance: RESEARCH ONLY.",
            "DSR %s" % DSR_ID,
            "Ledger %s" % ledger_id,
        ]
    )
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def _append_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    text = path.read_text(encoding="utf-8")
    if DSR_ID in text:
        return
    line = (
        '%s,2026-12-26T20:30:00+00:00,nas100_h4_p75_split_stop_ha,NAS100,'
        '"High-probability mill on the NAS100 4-hour P75 28/60 split-stop second-reclaim book finds a causal entry condition that survives the 2024 holdout and both nulls",peek_pending\n'
        % DSR_ID
    )
    path.write_text(text + line, encoding="utf-8")


def _mark_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(DSR_ID + ",") and line.endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    _append_dsr()
    ledger_id = LEDGER_ID
    try:
        campaigns = campaigns_from_fills(FILLS)
        print("campaigns", len(campaigns), "net", float(campaigns["net_usd"].sum()), flush=True)
        ann = annotate(campaigns)
        bad = int((~ann["catalog_causality_ok"]).sum()) if "catalog_causality_ok" in ann.columns else -1
        print("catalog causality failures", bad, flush=True)
        if bad:
            raise RuntimeError("catalog features available after entry")
        ann.to_csv(HUB / "campaigns.csv", index=False)
        table, baseline, notables = profile(ann)
        table.to_csv(HUB / "buckets.csv", index=False)
        pd.DataFrame(notables).to_csv(HUB / "notables.csv", index=False)
        overlay = overlays(ann, notables)
        overlay.to_csv(HUB / "overlay_results.csv", index=False)
        null_df = nulls(ann, overlay)
        null_df.to_csv(HUB / "nulls.csv", index=False)
        report = write_report(ann, baseline, notables, overlay, null_df, ledger_id)
        complete_run(
            ledger_id,
            net_usd=float(baseline["net"]),
            trades=int(baseline["n"]),
            notes="NAS100 4h P75 split-stop HP mill",
        )
        _mark_dsr()
        manifest = {
            "book": SID,
            "min_n": MIN_N,
            "holdout": "2024-01-01",
            "catalog_tf": "1d",
            "excluded": sorted(SHORT_CATALOG) + ["5m SMA9/21", "hourly RSI14", "hourly OBV20", "M1"],
            "research_only": True,
        }
        (HUB / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if args.email:
            send_email(subject="potions: NAS100 4h P75 split-stop HP mill", body=report)
        print(report, flush=True)
    except Exception:
        fail_run(ledger_id, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 split-stop HP mill crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
