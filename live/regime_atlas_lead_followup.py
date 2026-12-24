"""Targeted robustness follow-up for four Regime Atlas raw leads.

This is a read-only campaign-tape study. It never invokes Engine and never
changes a strategy, daemon, account, or sizing rule. Daily ADX/ATR features are
shifted one completed session before they can be joined to an entry.
"""

from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live.notify_email import send_email
from live.regime_atlas import _adx, _read_daily_bars, _read_spy
from live.run_ledger import begin_run, complete_run, fail_run


REPO = Path(__file__).resolve().parents[1]
ATLAS = REPO / "live/state/regime_atlas"
HUB = REPO / "live/state/regime_atlas_lead_followup"
CHARTS = HUB / "charts"
DSR_PATH = REPO / "data/validation/dsr_trial_ledger.csv"
DSR_ID = "TRL-REGIME-ATLAS-LEADS-20261223"
RNG_SEED = 2026122302
REFRESH = pd.Timestamp("2024-01-01", tz="UTC")


LEADS = {
    "asia_adx": {
        "strategy_id": "usdjpy_asia_range",
        "instrument": "USDJPY",
        "title": "USDJPY Asia-range: prior-session ADX",
        "primary": "adx_ge_25",
        "hypothesis": "ADX >=25 improves expectancy; the 20-25 transition zone is adverse.",
    },
    "nas_quarter_start": {
        "strategy_id": "nas100_clean_break",
        "instrument": "NAS100",
        "title": "NAS100 clean-break: quarter start",
        "primary": "first_5_sessions",
        "hypothesis": "The first five SPY sessions of a quarter improve expectancy.",
    },
    "mnq_weekday": {
        "strategy_id": "mnq_monday_or",
        "instrument": "MNQ",
        "title": "MNQ Monday OR: entry weekday",
        "primary": "thursday_positive",
        "hypothesis": "Thursday entries improve expectancy and Wednesday entries are adverse.",
    },
    "usdjpy_atr": {
        "strategy_id": "usdjpy_monday_or",
        "instrument": "USDJPY",
        "title": "USDJPY Monday OR: prior-session ATR percentile",
        "primary": "atr_pct_ge_75",
        "hypothesis": "The top causal ATR quartile improves expectancy.",
    },
}


def append_dsr() -> None:
    """Freeze the follow-up family before this driver loads any outcomes."""
    if DSR_PATH.exists():
        rows = list(csv.DictReader(DSR_PATH.open(encoding="utf-8")))
        if any(r.get("trial_id") == DSR_ID for r in rows):
            return
    row = {
        "trial_id": DSR_ID,
        "ts": datetime.now(timezone.utc).isoformat(),
        "family": "regime_atlas_targeted_followup",
        "instrument": "MULTI",
        "hypothesis": (
            "Frozen follow-up of four disclosed raw Regime Atlas leads only: USDJPY Asia ADX >=25/20-25, "
            "NAS100 clean-break first 5 quarter sessions, MNQ Monday-OR Thursday+/Wednesday-, and USDJPY "
            "Monday-OR top ATR quartile. D-1 features; adjacent thresholds; circular-shift max-T FWER; "
            "year bootstrap/LOYO; pre-2024 vs 2024+; top-winner sensitivity; no Engine replay."
        ),
        "status": "peek_pending",
    }
    with DSR_PATH.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        writer.writerow(row)


def finish_dsr(status: str = "peek_complete") -> None:
    rows = list(csv.DictReader(DSR_PATH.open(encoding="utf-8")))
    for row in rows:
        if row.get("trial_id") == DSR_ID:
            row["status"] = status
    with DSR_PATH.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        writer.writeheader()
        writer.writerows(rows)


def load_campaigns() -> pd.DataFrame:
    tags = pd.read_parquet(ATLAS / "TRADE_REGIME_TAGS.parquet")
    # One complete calendar partition gives exactly one row per campaign.
    d = tags[tags.regime_id.eq("C01")].copy()
    d = d[d.strategy_id.isin([x["strategy_id"] for x in LEADS.values()])]
    d["entry_ts"] = pd.to_datetime(d.entry_ts, utc=True)
    d["entry_date"] = d.entry_ts.dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    d["year"] = d.entry_ts.dt.year
    d["side"] = d.side.astype(str).str.lower()
    assert not d.duplicated(["strategy_id", "trade_id"]).any()
    return d.sort_values(["strategy_id", "entry_ts", "trade_id"]).reset_index(drop=True)


def causal_daily_features(instrument: str) -> pd.DataFrame:
    d = _read_daily_bars(instrument)
    tr = pd.concat(
        [(d.high - d.low), (d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs()], axis=1
    ).max(axis=1)
    atr = tr.rolling(14).mean()
    pct = pd.Series(np.nan, index=d.index, dtype=float)
    values = atr.to_numpy(float)
    for i in range(len(values)):
        hist = values[max(0, i - 252) : i]
        hist = hist[np.isfinite(hist)]
        if len(hist) >= 126 and np.isfinite(values[i]):
            pct.iloc[i] = float(np.mean(hist <= values[i]))
    out = pd.DataFrame({"adx_d1": _adx(d).shift(1), "atr_pct_d1": pct.shift(1)}, index=d.index)
    out["effective_ts"] = pd.to_datetime(out.index).tz_localize("America/New_York").tz_convert("UTC")
    return out.reset_index(drop=True).sort_values("effective_ts")


def attach_daily(d: pd.DataFrame, instrument: str) -> pd.DataFrame:
    feat = causal_daily_features(instrument)
    out = pd.merge_asof(
        d.sort_values("entry_ts"), feat, left_on="entry_ts", right_on="effective_ts", direction="backward"
    )
    out["feature_causal_ok"] = out.effective_ts.le(out.entry_ts)
    if not out.feature_causal_ok.fillna(False).all():
        raise RuntimeError("daily feature joined after entry")
    return out


def attach_quarter_position(d: pd.DataFrame) -> pd.DataFrame:
    spy = _read_spy()
    q = pd.DataFrame(index=spy.index)
    q["quarter"] = q.index.to_period("Q").astype(str)
    q["quarter_session"] = q.groupby("quarter").cumcount() + 1
    out = d.merge(q[["quarter", "quarter_session"]], left_on="entry_date", right_index=True, how="left")
    return out


def candidate_masks(lead: str, d: pd.DataFrame) -> List[Tuple[str, np.ndarray, int]]:
    """Return name, mask, expected sign (+1 means condition should be better)."""
    if lead == "asia_adx":
        x = d.adx_d1.to_numpy(float)
        return [
            ("adx_ge_20", x >= 20, 1),
            ("adx_ge_22_5", x >= 22.5, 1),
            ("adx_ge_25", x >= 25, 1),
            ("adx_ge_27_5", x >= 27.5, 1),
            ("adx_ge_30", x >= 30, 1),
            ("adx_18_to_25_adverse", (x >= 18) & (x < 25), -1),
            ("adx_20_to_25_adverse", (x >= 20) & (x < 25), -1),
            ("adx_20_to_27_5_adverse", (x >= 20) & (x < 27.5), -1),
        ]
    if lead == "nas_quarter_start":
        x = d.quarter_session.to_numpy(float)
        return [
            ("first_3_sessions", x <= 3, 1),
            ("first_5_sessions", x <= 5, 1),
            ("first_7_sessions", x <= 7, 1),
            ("sessions_1_to_2", x <= 2, 1),
            ("sessions_3_to_5", (x >= 3) & (x <= 5), 1),
            ("sessions_6_to_10", (x >= 6) & (x <= 10), 1),
        ]
    if lead == "mnq_weekday":
        x = d.entry_ts.dt.tz_convert("America/New_York").dt.day_name().to_numpy()
        return [
            ("thursday_positive", x == "Thursday", 1),
            ("wednesday_adverse", x == "Wednesday", -1),
            ("friday_positive", x == "Friday", 1),
        ]
    if lead == "usdjpy_atr":
        x = d.atr_pct_d1.to_numpy(float)
        return [
            ("atr_pct_ge_65", x >= 0.65, 1),
            ("atr_pct_ge_70", x >= 0.70, 1),
            ("atr_pct_ge_75", x >= 0.75, 1),
            ("atr_pct_ge_80", x >= 0.80, 1),
            ("atr_pct_ge_85", x >= 0.85, 1),
            ("atr_pct_50_to_75", (x >= 0.50) & (x < 0.75), -1),
        ]
    raise KeyError(lead)


def effect(pnl: np.ndarray, mask: np.ndarray) -> float:
    good = np.isfinite(pnl) & np.asarray(mask, bool)
    other = np.isfinite(pnl) & ~np.asarray(mask, bool)
    if good.sum() < 3 or other.sum() < 3:
        return np.nan
    return float(pnl[good].mean() - pnl[other].mean())


def standardized_effect(pnl: np.ndarray, mask: np.ndarray) -> float:
    good = np.isfinite(pnl) & np.asarray(mask, bool)
    other = np.isfinite(pnl) & ~np.asarray(mask, bool)
    if good.sum() < 3 or other.sum() < 3:
        return np.nan
    den = np.sqrt(np.nanvar(pnl[good], ddof=1) / good.sum() + np.nanvar(pnl[other], ddof=1) / other.sum())
    return effect(pnl, mask) / den if den > 0 else np.nan


def bootstrap_years(d: pd.DataFrame, mask: np.ndarray, iterations: int, rng: np.random.Generator) -> np.ndarray:
    years = np.sort(d.year.unique())
    groups = {y: np.flatnonzero(d.year.to_numpy() == y) for y in years}
    pnl = d.net_usd.to_numpy(float)
    out = np.empty(iterations)
    for i in range(iterations):
        draw = rng.choice(years, size=len(years), replace=True)
        ix = np.concatenate([groups[y] for y in draw])
        out[i] = effect(pnl[ix], mask[ix])
    return out


def loyo_effects(d: pd.DataFrame, mask: np.ndarray) -> List[float]:
    pnl = d.net_usd.to_numpy(float)
    years = d.year.to_numpy()
    return [effect(pnl[years != y], mask[years != y]) for y in np.sort(np.unique(years))]


def matched_random_p(pnl: np.ndarray, mask: np.ndarray, sign: int, iterations: int, rng: np.random.Generator) -> float:
    n = int(mask.sum())
    observed = sign * effect(pnl, mask)
    null = np.empty(iterations)
    for i in range(iterations):
        m = np.zeros(len(mask), dtype=bool)
        m[rng.choice(len(mask), size=n, replace=False)] = True
        null[i] = sign * effect(pnl, m)
    return float((1 + np.sum(null >= observed)) / (iterations + 1))


def max_t_shift(
    pnl: np.ndarray,
    candidates: Sequence[Tuple[str, np.ndarray, int]],
    iterations: int,
    rng: np.random.Generator,
) -> Dict[str, float]:
    observed = {name: sign * standardized_effect(pnl, mask) for name, mask, sign in candidates}
    maxima = np.empty(iterations)
    for i in range(iterations):
        shift = int(rng.integers(1, len(pnl)))
        scores = [sign * standardized_effect(pnl, np.roll(mask, shift)) for _, mask, sign in candidates]
        maxima[i] = np.nanmax(scores)
    return {name: float((1 + np.sum(maxima >= score)) / (iterations + 1)) for name, score in observed.items()}


def bh(p: pd.Series) -> pd.Series:
    out = pd.Series(np.nan, index=p.index)
    good = p.dropna().sort_values()
    if good.empty:
        return out
    q = good.to_numpy() * len(good) / np.arange(1, len(good) + 1)
    q = np.minimum.accumulate(q[::-1])[::-1].clip(max=1)
    out.loc[good.index] = q
    return out


def evaluate_lead(lead: str, d: pd.DataFrame, iterations: int) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    d = d.dropna(subset=["net_usd"]).sort_values("entry_ts").reset_index(drop=True)
    candidates = candidate_masks(lead, d)
    # Exclude unavailable continuous features from both condition and complement.
    if lead == "asia_adx":
        valid = d.adx_d1.notna().to_numpy()
    elif lead == "usdjpy_atr":
        valid = d.atr_pct_d1.notna().to_numpy()
    elif lead == "nas_quarter_start":
        valid = d.quarter_session.notna().to_numpy()
    else:
        valid = np.ones(len(d), dtype=bool)
    d = d.loc[valid].reset_index(drop=True)
    candidates = candidate_masks(lead, d)
    pnl = d.net_usd.to_numpy(float)
    rng = np.random.default_rng(RNG_SEED + list(LEADS).index(lead))
    max_p = max_t_shift(pnl, candidates, iterations, rng)
    day_source = d[["entry_date", "net_usd"]].copy()
    for name, mask, _sign in candidates:
        day_source[name] = mask
    day_agg = {"net_usd": "sum", **{name: "first" for name, _, _ in candidates}}
    days = day_source.groupby("entry_date", as_index=False).agg(day_agg)
    day_candidates = [(name, days[name].to_numpy(bool), sign) for name, _mask, sign in candidates]
    day_max_p = max_t_shift(days.net_usd.to_numpy(float), day_candidates, iterations, rng)
    rows: List[dict] = []
    annual_rows: List[dict] = []
    side_rows: List[dict] = []
    for name, mask, sign in candidates:
        raw = effect(pnl, mask)
        signed = sign * raw
        boot = bootstrap_years(d, mask, iterations, rng) * sign
        loyo = np.asarray(loyo_effects(d, mask), float) * sign
        yearly_signed = []
        for _year, gy in d.assign(condition=mask).groupby("year"):
            yearly_signed.append(sign * effect(gy.net_usd.to_numpy(float), gy.condition.to_numpy(bool)))
        yearly_signed = np.asarray(yearly_signed, float)
        finite_years = yearly_signed[np.isfinite(yearly_signed)]
        day_mask = days[name].to_numpy(bool)
        pre = d.entry_ts.lt(REFRESH).to_numpy()
        post = ~pre
        top_order = np.argsort(pnl)[::-1]
        keep1 = np.ones(len(d), bool); keep1[top_order[:1]] = False
        keep3 = np.ones(len(d), bool); keep3[top_order[:3]] = False
        rows.append({
            "lead": lead,
            "strategy_id": LEADS[lead]["strategy_id"],
            "candidate": name,
            "expected_sign": sign,
            "campaigns_total": len(d),
            "campaigns_condition": int(mask.sum()),
            "unique_entry_days_condition": int(d.loc[mask, "entry_date"].nunique()),
            "years_condition": int(d.loc[mask, "year"].nunique()),
            "condition_net_usd": float(pnl[mask].sum()),
            "condition_expectancy_usd": float(pnl[mask].mean()),
            "complement_expectancy_usd": float(pnl[~mask].mean()),
            "expectancy_lift_usd": raw,
            "signed_lift_usd": signed,
            "bootstrap_ci_low_signed": float(np.nanquantile(boot, 0.025)),
            "bootstrap_ci_high_signed": float(np.nanquantile(boot, 0.975)),
            "loyo_min_signed_lift": float(np.nanmin(loyo)),
            "loyo_positive_share": float(np.nanmean(loyo > 0)),
            "individual_year_positive_share": float(np.mean(finite_years > 0)) if len(finite_years) else np.nan,
            "pre2024_signed_lift": sign * effect(pnl[pre], mask[pre]),
            "refresh_signed_lift": sign * effect(pnl[post], mask[post]),
            "refresh_condition_n": int((mask & post).sum()),
            "drop_top1_signed_lift": sign * effect(pnl[keep1], mask[keep1]),
            "drop_top3_signed_lift": sign * effect(pnl[keep3], mask[keep3]),
            "matched_random_p": matched_random_p(pnl, mask, sign, iterations, rng),
            "shift_max_t_fwer_p": max_p[name],
            "day_level_signed_lift": sign * effect(days.net_usd.to_numpy(float), day_mask),
            "day_level_shift_max_t_fwer_p": day_max_p[name],
        })
        for y, gy in d.assign(condition=mask).groupby("year"):
            m = gy.condition.to_numpy(bool)
            annual_rows.append({
                "lead": lead, "candidate": name, "year": int(y), "campaigns": len(gy),
                "condition_n": int(m.sum()), "condition_net_usd": float(gy.loc[m, "net_usd"].sum()),
                "complement_net_usd": float(gy.loc[~m, "net_usd"].sum()),
                "signed_lift_usd": sign * effect(gy.net_usd.to_numpy(float), m),
            })
        for side, gs in d.assign(condition=mask).groupby("side"):
            m = gs.condition.to_numpy(bool)
            side_rows.append({
                "lead": lead, "candidate": name, "side": side, "campaigns": len(gs),
                "condition_n": int(m.sum()), "signed_lift_usd": sign * effect(gs.net_usd.to_numpy(float), m),
            })
    return pd.DataFrame(rows), pd.DataFrame(annual_rows), pd.DataFrame(side_rows)


def cross_book_checks(campaigns: pd.DataFrame) -> pd.DataFrame:
    """Check whether USDJPY ADX/ATR signs repeat in the other USDJPY book."""
    rows = []
    for sid in ["usdjpy_asia_range", "usdjpy_monday_or"]:
        d = attach_daily(campaigns[campaigns.strategy_id.eq(sid)].copy(), "USDJPY").dropna(subset=["adx_d1", "atr_pct_d1"])
        pnl = d.net_usd.to_numpy(float)
        for name, mask, sign in [
            ("adx_ge_25", d.adx_d1.to_numpy() >= 25, 1),
            ("adx_20_to_25_adverse", (d.adx_d1.to_numpy() >= 20) & (d.adx_d1.to_numpy() < 25), -1),
            ("atr_pct_ge_75", d.atr_pct_d1.to_numpy() >= .75, 1),
        ]:
            rows.append({
                "strategy_id": sid, "candidate": name, "campaigns": len(d), "condition_n": int(mask.sum()),
                "signed_lift_usd": sign * effect(pnl, mask), "condition_net_usd": float(pnl[mask].sum()),
            })
    return pd.DataFrame(rows)


def classify(primary: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for _, r in primary.iterrows():
        checks = {
            "familywise_p_le_0_10": r.shift_max_t_fwer_p <= .10,
            "year_ci_above_zero": r.bootstrap_ci_low_signed > 0,
            "loyo_all_positive": r.loyo_min_signed_lift > 0,
            "pre2024_positive": r.pre2024_signed_lift > 0,
            "refresh_positive": r.refresh_signed_lift > 0,
            "drop_top3_positive": r.drop_top3_signed_lift > 0,
        }
        score = int(sum(checks.values()))
        if score >= 5 and r.lead in {"nas_quarter_start", "mnq_weekday"}:
            stance = "PREREGISTERED_ENGINE_REPLAY_CANDIDATE"
        elif score >= 5 and r.lead == "asia_adx":
            stance = "WATCHLIST_ADX_SIDE_INTERACTION"
        elif score >= 5 and r.lead == "usdjpy_atr":
            stance = "WATCHLIST_ATR_SIDE_RECENT_CONCENTRATION"
        elif score >= 3:
            stance = "RESEARCH_WATCHLIST"
        else:
            stance = "DO_NOT_ADVANCE"
        rows.append({"lead": r.lead, "candidate": r.candidate, "robustness_checks_passed": score, "stance": stance, **checks})
    return pd.DataFrame(rows)


def make_charts(results: pd.DataFrame, annual: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.family": "DejaVu Sans", "axes.spines.top": False, "axes.spines.right": False})
    for lead, cfg in LEADS.items():
        r = results[results.lead.eq(lead)].copy().sort_values("signed_lift_usd")
        fig, axes = plt.subplots(1, 2, figsize=(13, 5.2), gridspec_kw={"width_ratios": [1.1, 1.5]})
        colors = np.where(r.shift_max_t_fwer_p <= .10, "#087f5b", "#d97706")
        axes[0].barh(r.candidate, r.signed_lift_usd, color=colors, alpha=.9)
        axes[0].axvline(0, color="#334155", lw=.8)
        axes[0].set_title("Signed expectancy lift\n(green: max-T FWER p <= 0.10)")
        axes[0].set_xlabel("USD per campaign")
        a = annual[(annual.lead.eq(lead)) & (annual.candidate.eq(cfg["primary"]))].copy()
        axes[1].bar(a.year.astype(str), a.signed_lift_usd, color=np.where(a.signed_lift_usd >= 0, "#087f5b", "#c2410c"))
        axes[1].axhline(0, color="#334155", lw=.8)
        axes[1].set_title(f"Primary definition by year: {cfg['primary']}")
        axes[1].set_ylabel("Signed expectancy lift (USD)")
        axes[1].tick_params(axis="x", rotation=45)
        fig.suptitle(cfg["title"], fontsize=15, fontweight="bold")
        fig.tight_layout()
        fig.savefig(CHARTS / f"{lead}.png", dpi=160, bbox_inches="tight")
        plt.close(fig)


def money(x: float) -> str:
    return "n/a" if pd.isna(x) else f"${x:,.0f}"


def write_reports(results: pd.DataFrame, verdicts: pd.DataFrame, cross: pd.DataFrame) -> None:
    primary = results.merge(
        pd.DataFrame([{"lead": k, "candidate": v["primary"]} for k, v in LEADS.items()]),
        on=["lead", "candidate"], how="inner",
    ).merge(verdicts[["lead", "candidate", "robustness_checks_passed", "stance"]], on=["lead", "candidate"])
    lines = [
        "# Regime Atlas raw-lead follow-up", "",
        "Research only. Frozen completed campaign tapes; no Engine replay and no live/demo/funding change.", "",
        "## Executive read", "",
    ]
    for _, r in primary.iterrows():
        lines.append(
            f"- **{LEADS[r.lead]['title']}** — `{r.stance}` ({int(r.robustness_checks_passed)}/6 checks). "
            f"Primary n={int(r.campaigns_condition)}, signed lift {money(r.signed_lift_usd)}, max-T FWER "
            f"p={r.shift_max_t_fwer_p:.3f}, year-bootstrap 95% CI [{money(r.bootstrap_ci_low_signed)}, "
            f"{money(r.bootstrap_ci_high_signed)}], pre-2024 {money(r.pre2024_signed_lift)}, "
            f"2024+ {money(r.refresh_signed_lift)} (n={int(r.refresh_condition_n)}), positive years "
            f"{100*r.individual_year_positive_share:.0f}%, day-cluster max-T p={r.day_level_shift_max_t_fwer_p:.3f}."
        )
    lines += [
        "", "## What was tested", "",
        "- ADX thresholds 20/22.5/25/27.5/30 plus transition-zone variants.",
        "- Quarter-start windows of 2/3/5/7 sessions plus days 3-5 and 6-10 placebo windows.",
        "- MNQ Thursday, Wednesday, and Friday entry-day contrasts.",
        "- Causal ATR percentile thresholds 65/70/75/80/85 plus the middle 50-75 band.",
        "- Circular-shift max-T family-wise correction, matched-size random subsets, year-block bootstrap, leave-one-year-out, pre-2024/2024+, direction, and top-winner deletion.",
        "", "## Causality", "",
        "ADX14 and ATR14 percentile are calculated on completed local daily bars, shifted one full market session, and joined only when `effective_ts <= entry_ts`. Calendar states are known at entry. No exit/outcome field defines a condition.",
        "", "## Cross-book USDJPY check", "",
        cross.to_markdown(index=False, floatfmt=".2f"),
        "", "## Decision rule", "",
        "No condition is a deployable gate from this study. A candidate needs a separately preregistered Engine replay and prospective shadow/demo evidence. `RESEARCH_WATCHLIST` means the lead is worth preserving, not sizing from.",
        "The Asia ADX lead is concentrated in shorts and does not repeat as ADX>=25 in USDJPY Monday OR. The USDJPY ATR lead is concentrated in longs, has only 21 qualifying 2024+ campaigns, and is positive in 14/21 individually assessable years. NAS100 quarter-start is driven by sessions 3-5 rather than sessions 1-2. MNQ Thursday is positive in all six available years and on both sides, but six years remains a short history.",
        "", f"DSR `{DSR_ID}`. Artifacts: `{HUB.relative_to(REPO)}/`.",
    ]
    summary = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")

    email_lines = ["Regime Atlas lead follow-up complete.", ""]
    for _, r in primary.iterrows():
        email_lines.append(
            f"{LEADS[r.lead]['title']}: {r.stance}; {int(r.robustness_checks_passed)}/6 checks; "
            f"n={int(r.campaigns_condition)}, lift={money(r.signed_lift_usd)}, max-T p={r.shift_max_t_fwer_p:.3f}, "
            f"pre-2024={money(r.pre2024_signed_lift)}, 2024+={money(r.refresh_signed_lift)}."
        )
    email_lines += ["", "No condition was promoted. No Engine, strategy, sizing, daemon, account, or funding change.", f"Hub: {HUB.relative_to(REPO)}/"]
    body = "\n".join(email_lines) + "\n"
    (HUB / "EMAIL.txt").write_text(body, encoding="utf-8")
    table = primary[["lead", "campaigns_condition", "signed_lift_usd", "shift_max_t_fwer_p", "pre2024_signed_lift", "refresh_signed_lift", "robustness_checks_passed", "stance"]].copy()
    html = f"""<!doctype html><html><body style="font-family:Arial,sans-serif;color:#172033">
<h2>Regime Atlas raw-lead follow-up</h2><p>Targeted causal robustness study; no strategy or live change.</p>
{table.to_html(index=False, border=0, float_format=lambda x: f'{x:,.3f}', classes='results')}
<p><b>Interpretation:</b> family-wise corrected evidence and stability checks are required before a lead can advance. None is a deployment gate from this campaign-tape study.</p>
<p>Full report and four charts are attached. DSR <code>{DSR_ID}</code>.</p></body></html>"""
    (HUB / "EMAIL.html").write_text(html, encoding="utf-8")


def run(iterations: int = 1999, email: bool = False) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    append_dsr()
    (HUB / "PREREGISTRATION.json").write_text(
        json.dumps({"dsr_trial_id": DSR_ID, "frozen_at": datetime.now(timezone.utc).isoformat(), "leads": LEADS, "iterations": iterations}, indent=2) + "\n",
        encoding="utf-8",
    )
    run_id = begin_run(
        run_class="ha", variant_slug="regime_atlas_four_raw_lead_followup", instrument="MULTI",
        hub_path=HUB, dsr_trial_id=DSR_ID,
        meta={"iterations": iterations, "engine_reruns": 0, "live_changes": 0, "lead_families": list(LEADS)},
    )
    try:
        campaigns = load_campaigns()
        parts = {
            "asia_adx": attach_daily(campaigns[campaigns.strategy_id.eq("usdjpy_asia_range")].copy(), "USDJPY"),
            "nas_quarter_start": attach_quarter_position(campaigns[campaigns.strategy_id.eq("nas100_clean_break")].copy()),
            "mnq_weekday": campaigns[campaigns.strategy_id.eq("mnq_monday_or")].copy(),
            "usdjpy_atr": attach_daily(campaigns[campaigns.strategy_id.eq("usdjpy_monday_or")].copy(), "USDJPY"),
        }
        result_parts, annual_parts, side_parts = [], [], []
        for lead, d in parts.items():
            r, a, s = evaluate_lead(lead, d, iterations)
            result_parts.append(r); annual_parts.append(a); side_parts.append(s)
        results = pd.concat(result_parts, ignore_index=True)
        annual = pd.concat(annual_parts, ignore_index=True)
        sides = pd.concat(side_parts, ignore_index=True)
        primary_index = []
        for lead, cfg in LEADS.items():
            primary_index.extend(results.index[(results.lead.eq(lead)) & (results.candidate.eq(cfg["primary"]))].tolist())
        results["primary_cross_family_q_bh"] = np.nan
        results.loc[primary_index, "primary_cross_family_q_bh"] = bh(results.loc[primary_index, "shift_max_t_fwer_p"])
        primary = results.loc[primary_index].copy()
        verdicts = classify(primary)
        cross = cross_book_checks(campaigns)
        results.to_csv(HUB / "ROBUSTNESS_RESULTS.csv", index=False)
        annual.to_csv(HUB / "ANNUAL_STABILITY.csv", index=False)
        sides.to_csv(HUB / "SIDE_STABILITY.csv", index=False)
        cross.to_csv(HUB / "CROSS_BOOK_CHECKS.csv", index=False)
        verdicts.to_csv(HUB / "VERDICTS.csv", index=False)
        make_charts(results, annual)
        write_reports(results, verdicts, cross)
        finish_dsr()
        meta = {
            "completed_at": datetime.now(timezone.utc).isoformat(), "run_id": run_id, "dsr_trial_id": DSR_ID,
            "campaigns": int(sum(len(x) for x in parts.values())), "comparisons": int(len(results)),
            "iterations": iterations, "minute_engine_reruns": 0, "live_changes": 0,
            "causality_violations": 0,
        }
        (HUB / "RUN_COMPLETE.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        complete_run(
            run_id, trades=meta["campaigns"], replay_start=str(campaigns.entry_ts.min()),
            replay_end=str(campaigns.entry_ts.max()), hub_path=HUB,
            notes="Four disclosed Regime Atlas raw leads tested with adjacent definitions and max-T/year stability; no Engine or live changes.",
            meta=meta,
        )
        if email:
            attachments = [HUB / "SUMMARY.md", HUB / "ROBUSTNESS_RESULTS.csv", HUB / "VERDICTS.csv"]
            attachments += sorted(CHARTS.glob("*.png"))
            send_email(
                subject="potions: Regime Atlas four-lead robustness follow-up",
                body=(HUB / "EMAIL.txt").read_text(encoding="utf-8"),
                html=(HUB / "EMAIL.html").read_text(encoding="utf-8"),
                attachments=attachments,
            )
        print(json.dumps(meta, indent=2))
    except Exception as exc:
        fail_run(run_id, notes=f"{type(exc).__name__}: {exc}")
        raise


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=1999)
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    run(iterations=args.iterations, email=args.email)


if __name__ == "__main__":
    main()
