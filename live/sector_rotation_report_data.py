"""Report data layer: read the sector-rotation hub CSVs and assemble one tidy
`latest.json` with per-basket + per-member fields and week-over-week deltas.

Pure consumer of the hub — it never recomputes a signal.  Supports --as-of DATE
by treating the latest weekly row <= DATE as "this week".
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import yaml

from . import sector_rotation_report_rules as R

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "sector_rotation_engine"

SIXTY_D_WEEKS = 13   # ~60 trading days in weekly bars
SPARK_WEEKS = 26


def _f(x) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _latest_run(df: pd.DataFrame) -> pd.DataFrame:
    if "run_date" in df.columns and len(df):
        return df[df["run_date"] == df["run_date"].max()].copy()
    return df.copy()


def load_hub(hub: Path = HUB) -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    for name in [
        "basket_weekly", "member_weekly", "basket_daily", "transitions",
        "early_movers", "early_mover_hitrate", "cycles", "rotation_sequence",
        "oos_forward_returns", "label_stability", "basket_corr_leadlag_1w",
    ]:
        p = hub / ("%s.csv" % name)
        out[name] = pd.read_csv(p) if p.exists() else pd.DataFrame()
    cfg_p = hub / "config.yaml"
    out["_config"] = yaml.safe_load(cfg_p.read_text()) if cfg_p.exists() else {}
    return out


def build_latest(hub: Path = HUB, as_of: Optional[str] = None) -> Dict:
    H = load_hub(hub)
    cfg = H["_config"]
    max_flip = (cfg.get("validation", {}) or {}).get("max_flip_rate", 0.15)

    bw = _latest_run(H["basket_weekly"])
    bw["date"] = pd.to_datetime(bw["date"])
    mw = _latest_run(H["member_weekly"]); 
    if len(mw):
        mw["date"] = pd.to_datetime(mw["date"])
    tr = _latest_run(H["transitions"])
    if len(tr):
        tr["date"] = pd.to_datetime(tr["date"])

    as_of_ts = pd.Timestamp(as_of) if as_of else bw["date"].max()
    bw = bw[bw["date"] <= as_of_ts]
    week = bw["date"].max()

    oos = H["oos_forward_returns"]
    stab = H["label_stability"]
    hit = H["early_mover_hitrate"]
    em = H["early_movers"]

    industries = sorted(bw["industry"].unique())
    baskets: List[Dict] = []
    all_breaks: List[Dict] = []

    for ind in industries:
        g = bw[bw["industry"] == ind].sort_values("date")
        if g.empty:
            continue
        cur = g.iloc[-1]
        prev1 = g.iloc[-2] if len(g) >= 2 else None
        prev4 = g.iloc[-5] if len(g) >= 5 else None
        hist_scores = g["trend_score"].tolist()
        spread_hist = g["leader_spread"].dropna().tolist() if "leader_spread" in g.columns else []
        spread_p80 = float(np.quantile(spread_hist, 0.80)) if spread_hist else float("nan")

        def d4(col):
            if prev4 is None:
                return float("nan")
            return _f(cur[col]) - _f(prev4[col])

        breadth = _f(cur["breadth_sma150"])
        score = _f(cur["trend_score"])
        narrow = R.is_narrow(_f(cur.get("leader_spread")), spread_p80, breadth)
        bottoming = _f(cur.get("pct_bottoming")) > 0.2 or _f(cur.get("bottom_score")) > (cfg.get("indicators", {}).get("bottom_threshold", 0.6))
        hlth = R.health(breadth, score, d4("breadth_sma150"), d4("trend_score"), bottoming, narrow)

        # 60d high/low on weekly ew_index
        ewi = g["ew_index"].astype(float) if "ew_index" in g.columns else pd.Series(dtype=float)
        new_high = bool(len(ewi) and _f(cur.get("ew_index")) >= ewi.tail(SIXTY_D_WEEKS).max() - 1e-9)
        new_low = bool(len(ewi) and _f(cur.get("ew_index")) <= ewi.tail(SIXTY_D_WEEKS).min() + 1e-9)
        cur_d = cur.to_dict(); prev_d = prev1.to_dict() if prev1 is not None else None
        brk = R.basket_breaks(cur_d, prev_d, new_high, new_low)
        for t in brk:
            all_breaks.append({"industry": ind, "tag": t, "direction": R.break_direction(t)})

        # OOS excess for current label
        oos_excess = float("nan")
        if len(oos):
            sub = oos[(oos["industry"] == ind) & (oos["label"] == cur["label"])]
            if len(sub) and "fwd_4w_vs_bench" in sub.columns:
                oos_excess = _f(sub.iloc[0]["fwd_4w_vs_bench"])

        # label confidence
        flip_rate = float("nan")
        if len(stab):
            s = stab[stab["industry"] == ind]
            if len(s):
                flip_rate = _f(s.iloc[0]["flip_rate"])
        low_conf = R.low_label_confidence(flip_rate, max_flip)

        verdict = R.verdict({
            "industry": ind, "label": cur["label"], "rs_rank": _f(cur["rs_rank"]),
            "rs_rank_delta_4w": d4("rs_rank"), "breadth": breadth, "breadth_delta_4w": d4("breadth_sma150"),
            "score": score, "score_delta_4w": d4("trend_score"), "narrow": narrow, "health": hlth,
            "oos_excess_4w": oos_excess,
        })

        # members this week
        members = []
        if len(mw):
            mg = mw[(mw["industry"] == ind) & (mw["date"] == week)]
            members = mg.to_dict("records")
        med_ret60 = float(np.nanmedian([_f(m.get("ret_60d")) for m in members])) if members else float("nan")
        lead = R.leaders(members, med_ret60, n=3)
        lag = R.laggards(members, n=5)

        def _mrow(m):
            return {
                "ticker": m.get("ticker"), "trend_score": _f(m.get("trend_score")),
                "ret_60d": _f(m.get("ret_60d")), "rsi14": _f(m.get("rsi14")),
                "dist_sma150": _f(m.get("dist_sma150")), "bottom_score": _f(m.get("bottom_score")),
                "dd_from_peak": _f(m.get("dd_from_peak")),
                "flags": [k.replace("flag_", "") for k in ("flag_early_mover", "flag_overheated", "flag_bottoming")
                          if bool(m.get(k))],
            }

        # early movers for this basket (recent)
        em_rows = []
        if len(em):
            eg = em[em["industry"] == ind].sort_values("basket_flip_date").tail(5)
            em_rows = eg.to_dict("records")
        hit_row = {}
        if len(hit):
            hr = hit[hit["industry"] == ind]
            if len(hr):
                hit_row = hr.iloc[0].to_dict()

        baskets.append({
            "industry": ind,
            "label": cur["label"],
            "low_label_confidence": bool(low_conf),
            "flip_rate": flip_rate,
            "trend_score": score,
            "trend_score_delta_4w": d4("trend_score"),
            "trend_score_pctile": R.percentile_rank(score, hist_scores),
            "rs_rank": _f(cur["rs_rank"]),
            "rs_rank_delta_4w": d4("rs_rank"),
            "rs_rank_4w_ago": _f(prev4["rs_rank"]) if prev4 is not None else float("nan"),
            "breadth_sma150": breadth,
            "breadth_st": _f(cur["breadth_st"]),
            "breadth_delta_4w": d4("breadth_sma150"),
            "basket_rsi": _f(cur["rsi"]),
            "ret_1w": _f(cur["ret_1w"]), "ret_4w": _f(cur["ret_4w"]), "ret_13w": _f(cur["ret_13w"]),
            "narrow": bool(narrow), "health": hlth, "verdict": verdict,
            "oos_excess_4w": oos_excess,
            "breaks": brk,
            "sparkline": [float(x) for x in g["trend_score"].tail(SPARK_WEEKS).fillna(method="ffill").tolist()],
            "spark_index": [float(x) for x in (ewi.tail(SPARK_WEEKS).tolist() if len(ewi) else [])],
            "leaders": [_mrow(m) for m in lead],
            "laggards": [_mrow(m) for m in lag],
            "n_members": len(members),
            "median_ret60": med_ret60,
            "early_movers": em_rows,
            "early_mover_hitrate": hit_row,
        })

    # what changed this week: top-5 breaks + label changes within last 7 days
    label_changes = []
    if len(tr):
        recent = tr[(tr["date"] > week - pd.Timedelta(days=8)) & (tr["date"] <= week + pd.Timedelta(days=1))]
        label_changes = recent.to_dict("records")

    # readings
    oos_reading = _oos_reading(oos)
    stab_reading = _stab_reading(stab, max_flip)

    out = {
        "run_date": str(bw["run_date"].iloc[0]) if "run_date" in bw.columns and len(bw) else str(week.date()),
        "as_of": str(week.date()),
        "n_industries": len(industries),
        "baskets": baskets,
        "what_changed": {
            "breaks": all_breaks[:5] if len(all_breaks) <= 5 else sorted(
                all_breaks, key=lambda b: 0 if b["direction"] == "down" else 1)[:5],
            "label_changes": [{"industry": r["industry"], "from": r["from_label"], "to": r["to_label"],
                               "date": str(pd.Timestamp(r["date"]).date())} for r in label_changes][:5],
        },
        "rotation_sequence": H["rotation_sequence"].tail(8).to_dict("records") if len(H["rotation_sequence"]) else [],
        "oos_table": oos.to_dict("records") if len(oos) else [],
        "oos_reading": oos_reading,
        "label_stability": stab.to_dict("records") if len(stab) else [],
        "label_stability_reading": stab_reading,
        "footnote": "Crypto-equities cap-weight index is a dollar-volume proxy (no shares-outstanding feed). Research only.",
    }
    return out


def _oos_reading(oos: pd.DataFrame) -> str:
    if oos.empty or "fwd_4w_vs_bench" not in oos.columns:
        return "Insufficient OOS samples."
    pooled = oos.groupby("label")["fwd_4w_vs_bench"].mean()
    oh = pooled.get("OVERHEATED", float("nan"))
    tr = pooled.get("TRENDING", float("nan"))
    et = pooled.get("EARLY_TURN", float("nan"))
    dead = pooled.get("DEAD", float("nan"))
    bits = []
    if math.isfinite(et):
        bits.append("EARLY_TURN led (%+.1f%% 4w excess)" % (100 * et))
    if math.isfinite(oh) and math.isfinite(tr):
        bits.append("OVERHEATED (%+.1f%%) %s TRENDING (%+.1f%%)" % (
            100 * oh, "lagged" if oh < tr else "did not lag", 100 * tr))
    if math.isfinite(dead):
        bits.append("DEAD excess %+.1f%% — %s a clean avoid signal" % (
            100 * dead, "not" if dead >= 0 else "a"))
    return "Out-of-sample (last 40%): " + "; ".join(bits) + "."


def _stab_reading(stab: pd.DataFrame, max_flip: float) -> str:
    if stab.empty:
        return "No label-stability table."
    fail = stab[stab["flip_rate"] >= max_flip]["industry"].tolist()
    if not fail:
        return "All baskets pass the %.0f%%/week flip-rate gate; labels are reasonably stable." % (100 * max_flip)
    return ("%s exceed the %.0f%%/week flip-rate gate -> low label confidence; read their continuous "
            "scores, not the label." % (", ".join(fail), 100 * max_flip))


def write_latest(hub: Path = HUB, as_of: Optional[str] = None) -> Path:
    data = build_latest(hub, as_of)
    p = hub / "latest.json"
    p.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    return p


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-of", default=None)
    a = ap.parse_args()
    p = write_latest(as_of=a.as_of)
    print("wrote", p)
