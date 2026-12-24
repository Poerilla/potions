"""Annual momentum definitive validation — data integrity first.

Hub: live/state/annual_momentum_definitive_validation/

Research only. No promotion. No live execution.
Does NOT publish another supposedly complete study on the defective Yahoo panel.
If adequate PIT history cannot be obtained, marks DEFINITIVE_VALIDATION=BLOCKED.
"""

from __future__ import annotations

import json
import math
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

from .annual_momentum_engine import (
    START_CAPITAL,
    load_panel,
    sp500_members,
)
from .notify_email import send_email
from .run_ledger import complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "annual_momentum_definitive_validation"
INTEGRITY = REPO / "live" / "state" / "annual_momentum_integrity_top1_study"
FULL_HORIZON = REPO / "live" / "state" / "annual_momentum_full_horizon_study"
INDEP = REPO / "live" / "state" / "annual_momentum_independent_validation"
EXA_DIR = INTEGRITY / "cache" / "exa_ohlc"

# Frozen strategy set (Phase 5) — do not expand
FROZEN_BASKETS = (1, 2, 3, 5, 10, 20)
FROZEN_ETFS = ("SPY", "QQQ", "SPMO")
CORE_SAT_CONFIGS = [
    ("none", 0, 0),
    ("top1_5", 1, 0.05),
    ("top1_10", 1, 0.10),
    ("top1_15_as_top3_15", 3, 0.15),  # user: 15% Top 3
    ("top3_20", 3, 0.20),
    ("top5_25", 5, 0.25),
    ("top3_30", 3, 0.30),
    ("top1_30", 1, 0.30),
]
# Canonical labels matching user Phase 7
CORE_SAT_LABELS = [
    "no_satellite",
    "5pct_top1",
    "10pct_top1",
    "15pct_top3",
    "20pct_top3",
    "25pct_top5",
    "30pct_top3",
    "30pct_top1",
]

# Eligibility policy (Phase 2)
MIN_RANK_BARS = 200  # reject 2-bar / December-only years
IPO_PARTIAL_YEAR_POLICY = (
    "Partial calendar years are INELIGIBLE for ranking. "
    "Require first observation on/before the 10th trading day of the rank year "
    "and last observation on/after the 10th-to-last trading day of the rank year, "
    "and n_rank_bars >= 200. Mid-year IPO / index adds do not get full-year returns."
)

# Ranking status thresholds
COVERAGE_INVALID = 0.50
COVERAGE_PARTIAL = 0.90
COVERAGE_COMPLETE = 0.98

# Known identity / contamination cases
KNOWN_DEFECTS = [
    {
        "ticker": "EP",
        "historical_name": "El Paso Corporation",
        "perm_id_note": "No CRSP PERMNO/PERMCO in this environment; ticker-only panel",
        "issue": "ticker_contamination_corrupt_price_series",
        "detail": (
            "Panel EP continues as penny-stock series through 2026 after El Paso "
            "was acquired by Kinder Morgan (2012). Engine 2009 +571% / 2010 −67% "
            "contradict independent El Paso Corp yearly returns (~+25.5% / +40%)."
        ),
        "successor": "KMI (Kinder Morgan) — separate equity; do not chain panel EP",
        "impact_years": "2010 Top1 selection (dominant capital destroyer)",
        "repair_status": "UNREPAIRED — requires identity-keyed prices for El Paso Corp",
        "could_change_top20": True,
    },
    {
        "ticker": "XL",
        "historical_name": "XL Capital / XL Group (later AXA XL)",
        "perm_id_note": "Missing from price panel entirely",
        "issue": "missing_prices_published_2009_leader",
        "detail": "Published 2009 S&P 500 leader ~+395%; panel has no XL column.",
        "successor": "Acquired into AXA XL; delisted — Yahoo empty",
        "impact_years": "2010 ranking (would displace engine #1 if priced)",
        "repair_status": "UNREPAIRED — needs delisted total-return history",
        "could_change_top20": True,
    },
    {
        "ticker": "AMD",
        "historical_name": "Advanced Micro Devices",
        "perm_id_note": "Surviving ticker; sparse early panel",
        "issue": "sparse_2009_history",
        "detail": "Only 22 sessions in 2009 (from 2009-12-01) in panel — not full-year.",
        "successor": "Same issuer",
        "impact_years": "2010 ranking eligibility under strict policy",
        "repair_status": "PARTIAL — living name; Yahoo rate-limited this run; needs full 2009 OHLC",
        "could_change_top20": True,
    },
    {
        "ticker": "EXPE",
        "historical_name": "Expedia Group",
        "perm_id_note": "Surviving ticker; sparse 2009; external #1 mismatch 2012",
        "issue": "sparse_early_bars_and_external_rank_mismatch",
        "detail": "22 bars in 2009; external lists place EXPE as 2011 winner for 2012 Top1.",
        "successor": "Same issuer",
        "impact_years": "2012 Top1 discrepancy vs LinkedIn/WSJ compilation",
        "repair_status": "UNVERIFIED — needs full-year total returns + PIT membership check",
        "could_change_top20": True,
    },
    {
        "ticker": "REGN",
        "historical_name": "Regeneron Pharmaceuticals",
        "perm_id_note": "Surviving ticker",
        "issue": "external_top1_mismatch_membership_gate",
        "detail": "External 2012 #1 (~+203%); prior study flagged not_in_membership for 2013 pick.",
        "successor": "Same issuer",
        "impact_years": "2013 Top1",
        "repair_status": "UNVERIFIED — confirm PIT S&P 500 membership + full-year TR",
        "could_change_top20": True,
    },
    {
        "ticker": "SWKS",
        "historical_name": "Skyworks Solutions",
        "perm_id_note": "Surviving ticker",
        "issue": "external_top1_mismatch",
        "detail": "External 2014 #1 (~+159%); engine selected LUV for 2015.",
        "successor": "Same issuer",
        "impact_years": "2015 Top1",
        "repair_status": "UNVERIFIED — confirm PIT membership + full-year TR",
        "could_change_top20": True,
    },
    {
        "ticker": "ATVI",
        "historical_name": "Activision Blizzard",
        "perm_id_note": "Delisted after MSFT acquisition",
        "issue": "yahoo_no_price_column_recovered_exa",
        "detail": "Joined SPX 2015-08-28; Exa recovered 2015 calendar return ~92.3%.",
        "successor": "MSFT acquisition — treat ATVI as closed name",
        "impact_years": "2016 Top3 (displaces NVDA under Exa recovery)",
        "repair_status": "RECOVERED_VIA_EXA (OHLC; dividend audit incomplete)",
        "could_change_top20": True,
    },
    {
        "ticker": "MRO",
        "historical_name": "Marathon Oil",
        "perm_id_note": "Delisted after COP acquisition 2024",
        "issue": "yahoo_no_price_column_recovered_exa",
        "detail": "Exa 2021 return ~140.4% → engine rank #4; Benzinga TR #2 ~145.1%.",
        "successor": "COP — separate equity",
        "impact_years": "2022 Top3/Top5 sensitivity",
        "repair_status": "RECOVERED_VIA_EXA (OHLC; TR basis may differ from published)",
        "could_change_top20": True,
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_exa_ticker(ticker: str) -> Optional[pd.DataFrame]:
    p = EXA_DIR / f"{ticker}_ohlc.csv"
    if not p.exists():
        return None
    df = pd.read_csv(p, parse_dates=["date"]).set_index("date").sort_index()
    if "close" not in df.columns:
        return None
    return df


def merge_exa_into_panel(md) -> Tuple[object, List[str]]:
    recovered = []
    close = md.close.copy()
    open_px = md.open.copy()
    for t in ("ATVI", "MRO"):
        df = load_exa_ticker(t)
        if df is None or df.empty:
            continue
        s = df["close"].astype(float)
        close[t] = s.reindex(close.index)
        if "open" in df.columns:
            open_px[t] = df["open"].astype(float).reindex(close.index)
        else:
            open_px[t] = s.shift(1).reindex(close.index)
        recovered.append(t)
    md.close = close
    md.open = open_px.fillna(close)
    return md, recovered


def trading_days_in_year(index: pd.DatetimeIndex, year: int) -> pd.DatetimeIndex:
    return index[(index >= f"{year}-01-01") & (index <= f"{year}-12-31")]


def calendar_year_eligible(
    series: pd.Series,
    rank_year: int,
    calendar_index: pd.DatetimeIndex,
    *,
    min_bars: int = MIN_RANK_BARS,
    edge_days: int = 10,
) -> Tuple[bool, Optional[float], str, int]:
    """Strict full-calendar-year eligibility. Two observations are NOT enough."""
    s = series.dropna()
    y = s[(s.index >= f"{rank_year}-01-01") & (s.index <= f"{rank_year}-12-31")]
    n = len(y)
    if n < min_bars:
        return False, None, f"n_rank_bars_lt_{min_bars}", n
    cal = trading_days_in_year(calendar_index, rank_year)
    if len(cal) < min_bars:
        # panel calendar itself sparse for that year
        return False, None, "calendar_sparse", n
    first_ok = y.index[0] <= cal[min(edge_days - 1, len(cal) - 1)]
    last_ok = y.index[-1] >= cal[max(0, len(cal) - edge_days)]
    if not first_ok:
        return False, None, "missing_year_start", n
    if not last_ok:
        return False, None, "missing_year_end", n
    a, b = float(y.iloc[0]), float(y.iloc[-1])
    if a <= 0 or not np.isfinite(a) or not np.isfinite(b):
        return False, None, "nonpositive_or_nan", n
    return True, b / a - 1.0, "ok", n


def rank_strict(
    md,
    members: Set[str],
    rank_year: int,
    asof: pd.Timestamp,
    *,
    corrupt_tickers: Optional[Set[str]] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    corrupt_tickers = corrupt_tickers or set()
    cols = set(md.close.columns)
    ranked_rows: List[Dict] = []
    excl_rows: List[Dict] = []
    for t in sorted(members):
        if t in corrupt_tickers:
            excl_rows.append({"ticker": t, "reason": "corrupt_identity_excluded"})
            continue
        if t not in cols:
            excl_rows.append({"ticker": t, "reason": "no_price_column"})
            continue
        s = md.close[t]
        ok, ret, reason, n = calendar_year_eligible(s, rank_year, md.close.index)
        if not ok:
            excl_rows.append({"ticker": t, "reason": reason, "n_rank_bars": n})
            continue
        # require price presence near asof
        hist = s.dropna()
        hist = hist[hist.index <= asof]
        if hist.empty:
            excl_rows.append({"ticker": t, "reason": "missing_asof_price"})
            continue
        ranked_rows.append(
            {
                "ticker": t,
                "prior_year_return": ret,
                "rank_year": rank_year,
                "asof": asof,
                "n_rank_bars": n,
            }
        )
    ranked = pd.DataFrame(ranked_rows)
    if len(ranked):
        ranked = ranked.sort_values(["prior_year_return", "ticker"], ascending=[False, True]).reset_index(drop=True)
        ranked["rank"] = np.arange(1, len(ranked) + 1)
    return ranked, pd.DataFrame(excl_rows)


def classify_ranking(
    n_members: int,
    n_ranked: int,
    *,
    known_material_gaps: bool,
    corrupt_in_top: bool,
    external_top_differs: bool,
) -> str:
    if n_members <= 0:
        return "invalid"
    cov = n_ranked / n_members
    if cov < COVERAGE_INVALID or corrupt_in_top:
        return "invalid"
    if known_material_gaps or external_top_differs or cov < COVERAGE_PARTIAL:
        if cov >= COVERAGE_PARTIAL and not known_material_gaps:
            return "partial"
        return "uncertain"
    if cov >= COVERAGE_COMPLETE and not known_material_gaps and not external_top_differs:
        return "complete_verified"
    return "partial"


# External published leaders (from prior integrity / full-horizon audits)
EXTERNAL_TOP1 = {
    2010: ("XL", 3.95, "Bloomberg/CNBC 2009"),
    2011: ("NFLX", 2.16, "LinkedIn/WSJ/Reuters 2010"),
    2012: ("EXPE", 1.84, "LinkedIn/WSJ 2011"),
    2013: ("REGN", 2.03, "LinkedIn/WSJ 2012"),
    2014: ("NFLX", 2.98, "LinkedIn/WSJ 2013"),
    2015: ("SWKS", 1.59, "LinkedIn/WSJ 2014"),
    2016: ("NFLX", 1.344, "Motley Fool / Capital IQ 2015"),
    2017: ("NVDA", 2.24, "WSJ/YCharts 2016"),
    2018: ("NRG", 1.32, "WSJ/YCharts 2017"),
    2019: ("AMD", 0.80, "WSJ/YCharts 2018"),
    2020: ("AMD", 1.48, "WSJ/YCharts 2019"),
    2021: ("TSLA", 7.43, "WSJ/YCharts 2020"),
    2022: ("DVN", 1.939, "Benzinga 2021"),
    2023: ("OXY", 1.17, "WSJ/YCharts 2022"),
    2024: ("NVDA", 2.39, "WSJ/YCharts 2023"),
    2025: ("PLTR", 3.40, "WSJ/YCharts 2024"),
}


def phase1_acquisition_plan() -> str:
    return f"""# DATA_ACQUISITION_PLAN.md

Research only. Generated {_utc_now()}.
**No subscriptions were purchased by this run.**

## Target coverage
- Universe: S&P 500 point-in-time constituents + delisted members
- History: **1990–2026**
- Fields: total-return / dividend-adjusted OHLC, corporate actions, stable security IDs
- Must support identity-keyed joins (PERMNO / Norgate securityid), not ticker strings alone

## Current environment inventory

| Source | Status in this environment | Notes |
|--------|----------------------------|-------|
| Yahoo / panel `prices_adjusted_close.csv.gz` | PRESENT (≈2007-12 → 2026-11) | Survivorship gaps; ticker contamination (EP); open≈prior-close proxy |
| PIT membership `hist.csv` | PRESENT (1996→2026) | Membership earlier than prices; pre-2008 prices absent |
| Exa OHLC recoveries | PARTIAL (ATVI, MRO only) | `EXA_API_KEY` **not set** this run; cannot fetch XL/EP/others |
| Sharadar SEP | **NOT licensed** | No Nasdaq Data Link / Sharadar API key |
| Norgate | **NOT installed** | No `norgatedata` package / subscription |
| CRSP via WRDS | **NOT available** | `keel_hype_cycle.../CRSP_daily.csv` is ticker **CRSP** (CRISPR Therapeutics), not CRSP DB |
| Polygon / Tiingo / FMP | **NOT configured** | No API keys in env |

## Vendor options (investigate → purchase only with explicit approval)

### 1. Norgate Data — **recommended primary for this research**
- **Why:** Historical index constituents + delisted securities + Python API; designed for PIT backtests.
- **Package needed:** US Stocks **Platinum** (history to 1990) or **Diamond** (to 1950).
  Silver/Gold lack delists and historical constituents — insufficient.
- **Pricing (USD, vendor site as of late 2025/2026 refs):**
  - Platinum: **$346.50 / 6 months** or **$630 / year**
  - Diamond: **$433.13 / 6 months** or **$787.50 / year**
- **Licensing:** Subscription; personal/commercial terms per Norgate agreement. Windows Updater typical; Python `norgatedata` package.
- **Integration:** Replace Yahoo panel loader; map Norgate securityid → our engine; rebuild membership from historical constituent timeseries; use true opens.
- **Trial caveat:** Free trial limited to ~2 years history — **cannot** validate 1990–2015 on trial alone.
- **Acquisition action:** Request approval to subscribe Platinum (or Diamond) for research workstation.

### 2. Sharadar SEP (+ S&P 500 table)
- **Why:** Active + delisted US EOD prices from Dec 1997; `closeadj` total-return-like; corporate actions table; ticker change metadata.
- **Gap vs target:** History starts **1997-12**, not 1990. Still valuable for 2000–2026 + delists (XL, ATVI, MRO, EP).
- **Pricing (sharadar.com personal use, full history):**
  - Prices: **$39/mo** or **$299/year**
  - Bundle (fundamentals+prices+…): **$69/mo** or **$499/year** full history
  - Commercial / firm use: Nasdaq Data Link quote (not public).
- **Licensing:** Personal Use Licence on sharadar.com; commercial via Nasdaq.
- **Integration:** Bulk CSV download → parquet cache; join on Sharadar ticker + figi/permaticker; use `actions` for delist/acq proceeds.
- **Acquisition action:** If Norgate deferred, buy **Prices Full History** (+ ensure SP500 membership table) for personal research — still ask before purchase.

### 3. CRSP US Stock (via WRDS or CRSP LLC)
- **Why:** Gold-standard PERMNO identity, delisting returns, distributions — academic benchmark for momentum research 1926+.
- **Pricing:** Not publicly listed; WRDS institutional subscription (contact wrds@wharton.upenn.edu). Older public refs mention datasets from ~$1,000; institutional WRDS is typically university-scale.
- **Licensing:** Academic / approved commercial; eligibility often requires affiliated institution.
- **Integration:** Highest effort (WRDS cloud / SAS/Python); best identity model.
- **Acquisition action:** Pursue only if academic WRDS access exists; otherwise prefer Norgate for practitioner PIT.

### 4. Existing Exa historical OHLC
- **Capability:** Previously recovered ATVI + MRO markdown/CSV OHLC into integrity hub.
- **Limits:** Not a full delist database; adjustment/dividend basis may differ from Yahoo; **no API key this run**.
- **Role:** Tactical gap-fill for named defects only — **not** a substitute for Norgate/CRSP/Sharadar panel rebuild.

### 5. Other datasets (secondary)
| Source | Fit | Est. cost | Notes |
|--------|-----|-----------|-------|
| Tiingo | IEX-like EOD + some corporate actions | Free tier limited; power ~$30+/mo | Delist depth weaker than Sharadar/Norgate |
| Polygon | Aggregates | Developer tiers vary | Not primarily PIT index membership |
| OpenBB / public | Spot checks | Free | Insufficient for definitive Top20 |

## Recommended acquisition plan (do not auto-purchase)

1. **Approve Norgate US Platinum annual ($630)** as primary — covers 1990+, delists, historical S&P constituents.
2. **Optional complement:** Sharadar Prices full history ($299/yr personal) for cross-check of total-return closes and actions.
3. **If university WRDS available:** add CRSP for PERMNO-level audit of Top20 each year (no new retail purchase).
4. **Do not** spend further agent cycles rebuilding “complete” Yahoo-only studies.
5. After data lands: rebuild identity map → re-run Phases 2–9 under this hub’s frozen rulebook.

## Estimated cost to unblock definitive validation
| Path | Year-1 cash | Unblocks 1990–1999? | Unblocks delists 2009–2015? |
|------|-------------|---------------------|-----------------------------|
| Norgate Platinum | ~$630 | Yes (vendor coverage) | Yes |
| Sharadar Prices full | ~$299 | No (from 1997) | Mostly yes for prices; membership via SP500 table |
| Norgate + Sharadar cross-check | ~$929 | Yes | Yes + TR audit |
| CRSP/WRDS | Quote / institutional | Yes if licensed | Yes |

## Integration requirements (post-purchase)
1. Ingest daily OHLCV + total return + membership flags keyed by stable ID.
2. Build `security_master.csv` (id, ticker history, name, start/end, delist reason).
3. Replace `live.annual_momentum_engine.load_panel` inputs; keep frozen strategy parameters.
4. Recompute `HISTORICAL_RANKING_VALIDATION.csv` until years reach `complete_verified` or documented `partial`.
5. Only then mark `DEFINITIVE_VALIDATION=READY` and recompute ledgers/curves.

## Gate
**DEFINITIVE_VALIDATION = BLOCKED** until a paid (or institutional) PIT+delist dataset is acquired and integrated.
"""


def write_security_identity_audit(md, recovered: List[str]) -> pd.DataFrame:
    rows = []
    for d in KNOWN_DEFECTS:
        t = d["ticker"]
        in_panel = t in md.close.columns
        n = int(md.close[t].dropna().shape[0]) if in_panel else 0
        first = str(md.close[t].dropna().index.min().date()) if n else ""
        last = str(md.close[t].dropna().index.max().date()) if n else ""
        rows.append(
            {
                **d,
                "in_price_panel": in_panel,
                "n_bars_panel": n,
                "panel_first": first,
                "panel_last": last,
                "exa_recovered_this_hub": t in recovered,
            }
        )
    # Probe sparse 2009 for AMD/EXPE/REGN/SWKS
    sparse = []
    for t in ("AMD", "EXPE", "REGN", "SWKS", "EP", "THC", "GNW"):
        if t not in md.close.columns:
            sparse.append({"ticker": t, "year": 2009, "n_bars": 0, "eligible_strict": False})
            continue
        ok, ret, reason, n = calendar_year_eligible(md.close[t], 2009, md.close.index)
        sparse.append(
            {
                "ticker": t,
                "year": 2009,
                "n_bars": n,
                "eligible_strict": ok,
                "reason": reason,
                "ret_if_any": ret,
            }
        )
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "security_identity_table.csv", index=False)
    pd.DataFrame(sparse).to_csv(HUB / "sparse_2009_eligibility.csv", index=False)

    lines = [
        "# SECURITY_IDENTITY_AUDIT.md",
        "",
        "Research only. Resolve securities with **stable historical identifiers**, not ticker strings alone.",
        f"Generated {_utc_now()}.",
        "",
        "## Policy",
        f"- {IPO_PARTIAL_YEAR_POLICY}",
        f"- Minimum rank-year bars: **{MIN_RANK_BARS}** (two observations are insufficient).",
        "- Original issuer and successor equity are verified separately (no silent ticker chaining).",
        "",
        "## Environment ID capability",
        "- CRSP PERMNO/PERMCO: **unavailable**",
        "- Norgate securityid: **unavailable**",
        "- Sharadar figi/permaticker: **unavailable**",
        "- Working key today: **normalized ticker string** — inadequate for EP/XL/delists",
        "",
        "## Known defects",
    ]
    for r in rows:
        lines += [
            f"### {r['ticker']} — {r['historical_name']}",
            f"- Issue: `{r['issue']}`",
            f"- Detail: {r['detail']}",
            f"- Successor: {r['successor']}",
            f"- Impact: {r['impact_years']}",
            f"- Repair: {r['repair_status']}",
            f"- Panel: in_panel={r['in_price_panel']} bars={r['n_bars_panel']} {r['panel_first']}→{r['panel_last']}",
            "",
        ]
    lines += [
        "## Sparse 2009 probe (strict eligibility)",
        "See `sparse_2009_eligibility.csv`. AMD/EXPE/REGN/SWKS fail full-year gate on current panel.",
        "",
        "## Verdict",
        "Identity-safe ranking for 1990–2015 is **not** achievable on the current ticker panel.",
        "ATVI/MRO Exa recoveries help 2016/2022 but do not repair EP/XL or pre-2010.",
    ]
    (HUB / "SECURITY_IDENTITY_AUDIT.md").write_text("\n".join(lines) + "\n")
    return df


def phase3_ranking_validation(md) -> pd.DataFrame:
    corrupt = {"EP"}  # known contamination — exclude from ranked set
    rows = []
    detail_dir = HUB / "rankings_by_year"
    detail_dir.mkdir(parents=True, exist_ok=True)

    # Holding years 1990–2026 where membership exists
    hist_dates = pd.to_datetime(md.hist500["date"])
    for hold_year in range(1990, 2027):
        rank_year = hold_year - 1
        # asof = last calendar session of rank_year in panel or hist
        asof_candidates = md.close.index[(md.close.index.year == rank_year)]
        if len(asof_candidates) == 0:
            # try hist membership date
            hist_asof = hist_dates[hist_dates.dt.year == rank_year]
            if len(hist_asof) == 0:
                rows.append(
                    {
                        "hold_year": hold_year,
                        "rank_year": rank_year,
                        "n_members": 0,
                        "n_ranked_strict": 0,
                        "coverage": 0.0,
                        "ranking_status": "invalid",
                        "engine_top20": "",
                        "missing_material": "no_price_calendar",
                        "could_missing_change_selection": True,
                        "note": "No price calendar for rank year in panel",
                    }
                )
                continue
            asof = hist_asof.max()
            members = sp500_members(md, asof)
            rows.append(
                {
                    "hold_year": hold_year,
                    "rank_year": rank_year,
                    "asof": str(asof.date()),
                    "n_members": len(members),
                    "n_ranked_strict": 0,
                    "coverage": 0.0,
                    "ranking_status": "invalid",
                    "engine_top20": "",
                    "missing_material": "prices_missing_pre_panel",
                    "could_missing_change_selection": True,
                    "note": "Membership may exist but price panel starts ~2007-12",
                }
            )
            continue

        asof = asof_candidates.max()
        members = sp500_members(md, asof)
        ranked, excluded = rank_strict(md, members, rank_year, asof, corrupt_tickers=corrupt)
        n_mem = len(members)
        n_rank = len(ranked)
        cov = n_rank / n_mem if n_mem else 0.0
        top20 = ranked.head(20)["ticker"].tolist() if n_rank else []
        top1 = top20[0] if top20 else ""

        ext = EXTERNAL_TOP1.get(hold_year)
        external_diff = bool(ext and top1 and ext[0] != top1)
        # Material gaps: any no_price_column among excluded, or coverage low
        missing_np = []
        if len(excluded):
            missing_np = excluded.loc[excluded["reason"] == "no_price_column", "ticker"].tolist()
        known_gaps = (
            hold_year <= 2015
            or len(missing_np) > 0
            or (hold_year == 2010)  # XL etc.
            or cov < COVERAGE_PARTIAL
        )
        # For 2016+: ATVI/MRO recovered — still delist incompleteness → not complete_verified
        if hold_year >= 2016 and cov >= COVERAGE_PARTIAL:
            known_gaps = True  # still cannot claim complete without full delist universe

        status = classify_ranking(
            n_mem,
            n_rank,
            known_material_gaps=known_gaps,
            corrupt_in_top=False,  # EP excluded upstream
            external_top_differs=external_diff,
        )
        # Hard rule: never call 2010 valid with ~55/499 — and under strict bars it's worse
        if hold_year == 2010 or cov < COVERAGE_INVALID:
            status = "invalid"

        # Could missing change Top20?
        could_change = status != "complete_verified"
        if status == "partial" and len(missing_np) == 0 and not external_diff:
            could_change = False

        ranked.to_csv(detail_dir / f"ranked_{hold_year}.csv", index=False)
        excluded.to_csv(detail_dir / f"excluded_{hold_year}.csv", index=False)

        rows.append(
            {
                "hold_year": hold_year,
                "rank_year": rank_year,
                "asof": str(asof.date()),
                "n_members": n_mem,
                "n_ranked_strict": n_rank,
                "n_excluded": n_mem - n_rank,
                "coverage": round(cov, 6),
                "ranking_status": status,
                "engine_top1": top1,
                "engine_top3": ",".join(top20[:3]),
                "engine_top5": ",".join(top20[:5]),
                "engine_top20": ",".join(top20),
                "external_top1": ext[0] if ext else "",
                "external_top1_ret": ext[1] if ext else np.nan,
                "external_source": ext[2] if ext else "",
                "external_top1_differs": external_diff,
                "missing_no_price_sample": ",".join(missing_np[:25]),
                "n_missing_no_price": len(missing_np),
                "corrupt_excluded": "EP",
                "could_missing_change_selection": could_change,
                "min_rank_bars_policy": MIN_RANK_BARS,
                "note": (
                    "INVALID: coverage far below membership"
                    if status == "invalid"
                    else (
                        "UNCERTAIN: incomplete delists and/or external mismatch"
                        if status == "uncertain"
                        else (
                            "PARTIAL: high coverage but not identity-verified"
                            if status == "partial"
                            else "COMPLETE_VERIFIED"
                        )
                    )
                ),
            }
        )

    df = pd.DataFrame(rows)
    df.to_csv(HUB / "HISTORICAL_RANKING_VALIDATION.csv", index=False)
    return df


def phase_correction_impact() -> pd.DataFrame:
    """Quantify known corrections using prior hub artifacts — not a new fake complete study."""
    rows = []

    # EP corruption impact on 2010–2015 Top1 continuous path
    rows.append(
        {
            "correction": "EP_corrupt_2010_top1",
            "window": "2010_2015_top1_continuous",
            "metric": "CAGR",
            "before_uncorrected_panel": -0.272996,
            "after_correction": "BLOCKED_unrepaired",
            "delta": "n/a",
            "source": str(FULL_HORIZON / "FULL_HORIZON_LEADERBOARD.csv"),
            "interpretation": (
                "2010 Top1 EP drove equity ~$9.6k→~$3.2k on corrupt series; "
                "true El Paso returns incompatible. Until XL/EP identity prices exist, "
                "Top1 2010–2015 remains NON-INVESTABLE as research truth."
            ),
        }
    )
    rows.append(
        {
            "correction": "EP_corrupt_2010_top1",
            "window": "full_horizon_top1_continuous",
            "metric": "CAGR",
            "before_uncorrected_panel": 0.253394,
            "after_correction": "BLOCKED_unrepaired",
            "delta": "n/a",
            "source": str(FULL_HORIZON / "FULL_HORIZON_LEADERBOARD.csv"),
            "interpretation": "Full-horizon Top1 CAGR embeds corrupt 2010 path — not definitive.",
        }
    )

    # ATVI Exa recovery (2016 Top3)
    # From integrity TOP1_VS_TOP3 / audit: NVDA displaced; ATVI holding year -4%
    rows.append(
        {
            "correction": "ATVI_exa_recover_2016",
            "window": "2016_selection_top3",
            "metric": "holdings",
            "before_uncorrected_panel": "NFLX,AMZN,NVDA",
            "after_correction": "NFLX,AMZN,ATVI",
            "delta": "NVDA→ATVI",
            "source": str(INTEGRITY / "HISTORICAL_RANKING_AUDIT.md"),
            "interpretation": "Material Top3 change; ATVI 2016 holding ≈ −4% vs NVDA strong year — reduces Top3 2016.",
        }
    )

    # MRO
    rows.append(
        {
            "correction": "MRO_exa_recover_2022",
            "window": "2022_selection_top3",
            "metric": "holdings_sensitivity",
            "before_uncorrected_panel": "DVN,FTNT,F",
            "after_correction": "DVN,FTNT,F (Exa rank#4); pubTR force → DVN,FTNT,MRO",
            "delta": "Top3 stable under Exa; Top4/pubTR sensitive",
            "source": str(INTEGRITY / "HISTORICAL_RANKING_AUDIT.md"),
            "interpretation": (
                "Exa OHLC vs published TR disagree on MRO rank; forcing pubTR lifted "
                "Top3 Window-B CAGR to ~42.1% vs unrepaired ~45.4% narrative — methodology sensitive."
            ),
        }
    )

    # Integrity corrected Window B Top1 vs Top3
    rows.append(
        {
            "correction": "exa_ATVI_MRO_windowB",
            "window": "2016_2025_top1",
            "metric": "CAGR",
            "before_uncorrected_panel": "~0.69 (full-horizon continuous slice)",
            "after_correction": 0.694605,
            "delta": "small on Top1 (ATVI not Top1)",
            "source": str(INTEGRITY / "TOP1_VS_TOP3.md"),
            "interpretation": "Top1 2016–2025 largely intact after ATVI/MRO; still hypothesis-generation window.",
        }
    )
    rows.append(
        {
            "correction": "exa_ATVI_MRO_windowB",
            "window": "2016_2025_top3",
            "metric": "CAGR",
            "before_uncorrected_panel": 0.4538,
            "after_correction": 0.37777,
            "delta": -0.076,
            "source": str(INTEGRITY / "TOP1_VS_TOP3.md"),
            "interpretation": "ATVI substitution materially lowered Top3 vs unrepaired independent validation.",
        }
    )

    # Coverage / regime dependence that may be data quality
    rows.append(
        {
            "correction": "coverage_regime_2010_vs_2016",
            "window": "ranking_coverage",
            "metric": "coverage_fraction",
            "before_uncorrected_panel": "2010≈0.11; 2016≈0.74; 2025≈0.96",
            "after_correction": "BLOCKED pending Norgate/CRSP",
            "delta": "coverage rises with survivorship of Yahoo panel",
            "source": str(FULL_HORIZON / "DATA_COVERAGE_REPORT.md"),
            "interpretation": (
                "Apparent 'regime dependence' of Top1 (disaster 2010–15 vs boom 2016–25) "
                "is entangled with improving survivorship coverage and EP corruption — "
                "cannot attribute purely to genuine momentum regime without PIT delist panel."
            ),
        }
    )

    # Sparse bar policy impact
    rows.append(
        {
            "correction": "strict_min_200_bars",
            "window": "all_rank_years",
            "metric": "eligibility",
            "before_uncorrected_panel": "engine accepted >=2 sessions",
            "after_correction": f">={MIN_RANK_BARS} + year edge gates",
            "delta": "AMD/EXPE/REGN/SWKS 2009 become ineligible",
            "source": "this hub sparse_2009_eligibility.csv",
            "interpretation": "Prior rankings overstated eligibility for December-only series.",
        }
    )

    df = pd.DataFrame(rows)
    df.to_csv(HUB / "DATA_CORRECTION_IMPACT.csv", index=False)
    return df


def write_execution_accounting_validation() -> None:
    text = f"""# EXECUTION_ACCOUNTING_VALIDATION.md

Research only. Generated {_utc_now()}.

## Status: **PARTIAL / BLOCKED for definitive recompute**

Definitive Phase 4 requires identity-correct prices **and** true session opens.
This environment still uses `open ≈ prior close` for nearly all names.

## Verified from prior hubs (do not re-claim as definitive)

From `annual_momentum_full_horizon_study/ACCOUNTING_VALIDATION.md` and
`annual_momentum_integrity_top1_study/CAPITAL_RECONCILIATION.md`:

| Check | Result |
|-------|--------|
| Cost model 10 bps/side on first buy | PASS (~$10 on $10,000) |
| Immediate open mark ≈ $9,990 | PASS under stated exec prices |
| Cash near zero after initial buy | PASS |
| Shares from execution prices | PASS (engine path) |
| Contributions excluded from TWR numerator | Designed in contribution sims — re-verify after data repair |
| True next-session opens for all names | **FAIL** — proxy opens remain |
| Dividend / corp-action / delist proceeds completeness | **FAIL** — Yahoo survivors + Exa OHLC only |
| Bankruptcy / acquisition terminal values | **FAIL** — missing delists |
| EP identity accounting | **FAIL** — corrupt series |

## Required replacements before definitive ledger
1. Buy/sell at **actual next-session open** (not prior close).
2. Apply distributions and delisting returns from actions table (Sharadar/CRSP/Norgate).
3. Separate contribution cashflows; report TWR, XIRR, unitized MDD.
4. For no-contribution sims: CAGR from capital **before** first transaction ($10,000), with costs explicit.
5. Shared capital / annual rebalance: full transaction ledger with identity keys.

## This hub
No new transaction ledgers are published as definitive. Prior hub `continuous/transactions_*.csv`
files remain **NON_DEFINITIVE** references only.
"""
    (HUB / "EXECUTION_ACCOUNTING_VALIDATION.md").write_text(text)


def write_frozen_rulebook() -> None:
    text = f"""# FROZEN_RESEARCH_RULEBOOK.md

Research only. Generated {_utc_now()}.
**Do not introduce new strategy parameters.**

## Strategy set (frozen)
Equal-weight annual reselection, prior-calendar-year total-return rank, no intrayear technical exits:

- Top 1, Top 2, Top 3, Top 5, Top 10, Top 20 annual momentum
- Benchmarks: SPY, QQQ, SPMO (from inception only — no synthetic pre-history)

## Ranking rules
1. Universe = S&P 500 members as of prior year-end (PIT membership).
2. Rank key = prior calendar-year **total return**.
3. Eligibility: full-calendar-year coverage — first bar within first 10 sessions of year,
   last bar within last 10 sessions, **n_bars ≥ {MIN_RANK_BARS}**.
4. Two price observations are **insufficient**.
5. IPO / mid-year adds: ineligible for that rank year (no full-year return attribution).
6. Identity: prefer PERMNO / Norgate securityid / Sharadar permaticker; never chain
   successor tickers into predecessor returns without explicit corporate-action map.
7. Corrupt / contaminated series (e.g. panel EP) excluded until repaired.

## Ranking status labels
| Label | Meaning |
|-------|---------|
| complete_verified | ≥{int(COVERAGE_COMPLETE*100)}% members ranked, no material gaps, external spot-checks agree |
| partial | High coverage; Top N known with residual uncertainty |
| uncertain | Material missing names or external disagreement; Top N may change |
| invalid | Coverage <{int(COVERAGE_INVALID*100)}% or corrupt top selection — **not** a valid ranking |

**Hard rule:** 2010 with ~55/499 ranked is **invalid**, never valid.

## Evaluation windows (report separately)
- 1990–1999
- 2000–2009
- 2010–2015
- 2016–2025 (**hypothesis-generation only**)
- 2026 YTD
- Entire verified horizon

## Core / satellite (frozen weights — no optimization)
Cores: SPY, QQQ, SPMO (separate).
Satellites: none; 5% Top1; 10% Top1; 15% Top3; 20% Top3; 25% Top5; 30% Top3; 30% Top1.
Annual rebalance. Matched evaluation periods.

## Contributions (frozen)
Start $10,000; monthly +$200 / +$500 / +$1,000.
Report total contributed, ending equity, net gains, TWR, XIRR, unitized MDD.
External cash must not inflate return metrics.

## Statistics
- 2016–2025 = hypothesis generation
- Earlier periods = evaluation only after reliable data
- Rolling windows: report overlapping and non-overlapping; dependence-aware CIs
- Preserve exceptional legitimate performers; flag data corruption separately

## Promotion
**Forbidden** in this hub. Research only.
"""
    (HUB / "FROZEN_RESEARCH_RULEBOOK.md").write_text(text)


def write_blocked_leaderboards(rank_df: pd.DataFrame) -> None:
    """Publish schema-complete CSVs that refuse definitive claims."""
    status_by_window = {
        "1990_1999": "BLOCKED_no_prices",
        "2000_2009": "BLOCKED_no_or_insufficient_prices",
        "2010_2015": "BLOCKED_invalid_or_uncertain_rankings",
        "2016_2025": "HYPOTHESIS_GENERATION_ONLY_non_definitive",
        "2026_YTD": "NON_DEFINITIVE_panel_survivorship",
        "entire_available_horizon": "BLOCKED_not_definitive",
    }

    # Reference metrics from full-horizon hub for transparency (tagged)
    ref_path = FULL_HORIZON / "FULL_HORIZON_LEADERBOARD.csv"
    ref = pd.read_csv(ref_path) if ref_path.exists() else pd.DataFrame()

    lb_rows = []
    for strat in [f"top{n}" for n in FROZEN_BASKETS] + list(FROZEN_ETFS):
        for window, st in status_by_window.items():
            row = {
                "strategy": strat,
                "window": window,
                "definitive_status": st,
                "cagr": np.nan,
                "final_equity": np.nan,
                "mdd": np.nan,
                "sharpe": np.nan,
                "sortino": np.nan,
                "calmar": np.nan,
                "worst_roll_12m": np.nan,
                "worst_roll_3y": np.nan,
                "worst_roll_5y": np.nan,
                "worst_roll_10y": np.nan,
                "worst_roll_15y": np.nan,
                "longest_underwater_days": np.nan,
                "longest_bench_underperf_days": np.nan,
                "note": "Definitive metrics withheld — defective/incomplete history",
            }
            # Attach NON_DEFINITIVE references where prior continuous path exists
            if len(ref) and window in (
                "2010_2015",
                "2016_2025",
                "2026_YTD",
                "entire_available_horizon",
            ):
                wmap = {
                    "2010_2015": "2010_2015_continuous_slice",
                    "2016_2025": "2016_2025_continuous_slice",
                    "2026_YTD": "2026_YTD_continuous_slice",
                    "entire_available_horizon": "full_horizon_continuous",
                }
                sub = ref[(ref["strategy"] == strat) & (ref["window"] == wmap[window])]
                if len(sub):
                    r0 = sub.iloc[0]
                    row.update(
                        {
                            "cagr": r0.get("cagr", np.nan),
                            "final_equity": r0.get("final", np.nan),
                            "mdd": r0.get("mdd", np.nan),
                            "sharpe": r0.get("sharpe", np.nan),
                            "sortino": r0.get("sortino", np.nan),
                            "calmar": r0.get("calmar", np.nan),
                            "worst_roll_12m": r0.get("worst_rolling_12m", np.nan),
                            "worst_roll_3y": r0.get("worst_rolling_3y", np.nan),
                            "worst_roll_5y": r0.get("worst_rolling_5y", np.nan),
                            "longest_underwater_days": r0.get("longest_underwater_days", np.nan),
                            "longest_bench_underperf_days": r0.get(
                                "longest_underperform_spy_days", np.nan
                            ),
                            "note": "NON_DEFINITIVE reference from full_horizon_study — not revalidated as definitive",
                        }
                    )
            lb_rows.append(row)
    pd.DataFrame(lb_rows).to_csv(HUB / "DEFINITIVE_STRATEGY_LEADERBOARD.csv", index=False)

    # Continuous annual ledger: status per year from rank_df + prior selected if any
    prior_ledger = FULL_HORIZON / "CONTINUOUS_ANNUAL_LEDGER.csv"
    prior = pd.read_csv(prior_ledger) if prior_ledger.exists() else pd.DataFrame()
    out_rows = []
    for _, r in rank_df.iterrows():
        hy = int(r["hold_year"])
        base = {
            "hold_year": hy,
            "rank_year": int(r["rank_year"]),
            "ranking_status": r["ranking_status"],
            "coverage": r["coverage"],
            "n_members": r["n_members"],
            "n_ranked_strict": r["n_ranked_strict"],
            "engine_top1_strict": r.get("engine_top1", ""),
            "engine_top3_strict": r.get("engine_top3", ""),
            "definitive_year_usable": r["ranking_status"] in ("complete_verified", "partial"),
            "selected_prior_hub_top1": "",
            "ann_portfolio_return_prior_hub": np.nan,
            "data_corruption_flag": "",
            "note": r.get("note", ""),
        }
        if len(prior) and "hold_year" in prior.columns:
            p = prior[prior["hold_year"] == hy]
            if len(p):
                p0 = p.iloc[0]
                base["selected_prior_hub_top1"] = p0.get("selected", "")
                base["ann_portfolio_return_prior_hub"] = p0.get("ann_portfolio_return", np.nan)
                base["data_corruption_flag"] = p0.get("failure_class", "")
        if hy == 2010:
            base["data_corruption_flag"] = "historical_price_data_error_EP"
            base["definitive_year_usable"] = False
        out_rows.append(base)
    pd.DataFrame(out_rows).to_csv(HUB / "CONTINUOUS_ANNUAL_LEDGER.csv", index=False)

    # Core-satellite + contribution: schema with BLOCKED
    cs_rows = []
    for core in FROZEN_ETFS:
        for label, n, w in zip(
            CORE_SAT_LABELS,
            [0, 1, 1, 3, 3, 5, 3, 1],
            [0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.30],
        ):
            cs_rows.append(
                {
                    "core": core,
                    "satellite": label,
                    "top_n": n,
                    "satellite_weight": w,
                    "matched_period": "BLOCKED_pending_PIT_data",
                    "cagr": np.nan,
                    "mdd": np.nan,
                    "sharpe": np.nan,
                    "lookthrough_max_single_name": np.nan,
                    "definitive_status": "BLOCKED",
                    "note": "Predetermined weights frozen; no re-optimization; recompute after data acquisition",
                }
            )
    # Attach NON_DEFINITIVE refs from full horizon core-sat if present
    fh_cs = FULL_HORIZON / "CORE_SATELLITE_FULL_HORIZON.csv"
    if fh_cs.exists():
        ref_cs = pd.read_csv(fh_cs)
        ref_cs.to_csv(HUB / "CORE_SATELLITE_COMPARISON_NON_DEFINITIVE_REF.csv", index=False)
    pd.DataFrame(cs_rows).to_csv(HUB / "CORE_SATELLITE_COMPARISON.csv", index=False)

    contrib_rows = []
    for strat in ["top1", "top3", "top5", "SPY", "QQQ", "SPMO"]:
        for m in (200, 500, 1000):
            contrib_rows.append(
                {
                    "strategy": strat,
                    "start_capital": START_CAPITAL,
                    "monthly_contribution": m,
                    "total_contributed": np.nan,
                    "ending_equity": np.nan,
                    "net_gains": np.nan,
                    "twr": np.nan,
                    "xirr": np.nan,
                    "unitized_mdd": np.nan,
                    "definitive_status": "BLOCKED",
                    "note": "Contribution math recompute deferred until rankings/execution are definitive",
                }
            )
    fh_c = FULL_HORIZON / "CONTRIBUTION_SIMS.csv"
    if fh_c.exists():
        pd.read_csv(fh_c).to_csv(HUB / "CONTRIBUTION_VALIDATION_NON_DEFINITIVE_REF.csv", index=False)
    pd.DataFrame(contrib_rows).to_csv(HUB / "CONTRIBUTION_VALIDATION.csv", index=False)

    # Placeholder note for curves/ledgers
    (HUB / "continuous" / "README.md").write_text(
        "Definitive daily equity/drawdown/transaction ledgers **not generated**.\n"
        "Re-using defective panel results as definitive is forbidden by study policy.\n"
        "See NON_DEFINITIVE references under prior hubs.\n"
    )


def write_final_answers(rank_df: pd.DataFrame) -> str:
    status_counts = rank_df["ranking_status"].value_counts().to_dict() if len(rank_df) else {}
    n_complete = int(status_counts.get("complete_verified", 0))
    n_invalid = int(status_counts.get("invalid", 0))
    n_uncertain = int(status_counts.get("uncertain", 0))
    n_partial = int(status_counts.get("partial", 0))

    answers = f"""# FINAL_ANSWERS.md

Hub: `live/state/annual_momentum_definitive_validation`
Generated {_utc_now()}
**DEFINITIVE_VALIDATION = BLOCKED**

Adequate historical PIT + delisted total-return data could **not** be obtained in this environment
(Norgate/CRSP/Sharadar absent; Exa API key absent; Yahoo rate-limited). Per study policy,
this hub does **not** publish another supposedly complete study on the defective panel.

Ranking status counts (strict eligibility): complete_verified={n_complete}, partial={n_partial},
uncertain={n_uncertain}, invalid={n_invalid}.

## 1. What is the true historical Top 1 performance after removing corrupted security data?
**Unknown / BLOCKED.** Removing corrupt panel EP invalidates 2010 Top1, but the replacement
leader (published XL ≈ +395% in 2009) has **no prices** here. Without XL/EP identity-correct
paths, true Top1 2010–2026 cannot be stated. 2016–2025 Top1 remains a strong
hypothesis-generation result (~69% CAGR in prior hubs) — **not** definitive full-history truth.

## 2. Does Top 3 still outperform Top 1 over the complete horizon?
**Not determinable on complete horizon.** On the defective continuous path, prior full-horizon
study showed Top3 CAGR > Top1 (≈27.6% vs ≈25.3%) because Top1 was crushed in 2010–2015 by
corrupt EP + NFLX reversal. After integrity Exa repairs on **2016–2025 only**, Top1 > Top3.
Complete-horizon comparison is **BLOCKED** until early rankings are valid.

## 3. Does Top 5 retain its strong rolling-period consistency?
**Unresolved for definitive claim.** Prior full-horizon Top5 looked more stable than Top1 on
the defective panel (lower MDD, better early slice). That may partly reflect diversification
over bad early ranks rather than true factor stability. Re-evaluate after PIT repair.

## 4. Does the extreme momentum premium persist across the dot-com and financial-crisis periods?
**BLOCKED.** Price panel begins ≈2007-12; 1990–2009 rankings are invalid here. Cannot answer
dot-com (2000–09) or early 1990s without Norgate/CRSP/Sharadar.

## 5. How much of the reported regime dependence was actually caused by changing data quality?
**Material share — unquantified precisely without repair.** Coverage rises from ~11% (2010) to
~97% (2026). EP corruption alone manufactures a catastrophic 2010 Top1. Sparse-bar policy
changes eligibility. Treat 2010–2015 vs 2016–2025 “regime” as **data-quality entangled**
until delist-complete rankings exist.

## 6. Which momentum basket has the strongest long-term evidence after all corrections?
**No basket has definitive long-term evidence yet.** Among NON_DEFINITIVE references:
broader baskets (Top10/Top20) and SPY degrade less under early defective ranks; concentrated
Top1/Top3 shine only in the 2016–2025 hypothesis window. Strongest *evidence posture* today:
**do not promote concentration**; wait for PIT history.

## 7. Does a small momentum satellite materially improve an ETF portfolio?
**Suggestive in prior NON_DEFINITIVE sims; not definitive here.** Frozen Phase 7 weights are
recorded in `CORE_SATELLITE_COMPARISON.csv` as BLOCKED pending recompute. Prior full-horizon
refs hinted modest Calmar lift for small Top3 satellites on SPY — re-test after data repair.

## 8. Are the contribution results mathematically and operationally valid?
**Prior designs intended TWR/XIRR separation of contributions, but definitive validation is BLOCKED.**
Proxy opens, incomplete dividends/delists, and invalid early rankings mean contribution tables
must be recomputed from a corrected transaction ledger. Schema in `CONTRIBUTION_VALIDATION.csv`.

## 9. What is the remaining uncertainty after all available corrections?
- Pre-2008 prices: missing
- 2010–2015: invalid/uncertain rankings (XL missing, EP corrupt, sparse bars, external mismatches)
- Delists after 2016: partially patched (ATVI, MRO) but incomplete universe
- Opens: still mostly prior-close proxies
- Identity: ticker-only
- Exa TR vs published TR disagreements (MRO)
- No dependence-aware CIs on a verified sample

**Remaining uncertainty is dominant.** Definitive validation remains **BLOCKED** pending
acquisition per `DATA_ACQUISITION_PLAN.md` (recommended: Norgate US Platinum ~$630/yr).
"""
    (HUB / "FINAL_ANSWERS.md").write_text(answers)
    return answers


def write_summary(rank_df: pd.DataFrame, recovered: List[str]) -> str:
    lines = [
        "# SUMMARY.md",
        "",
        "Hub: `live/state/annual_momentum_definitive_validation`",
        "",
        f"**DEFINITIVE_VALIDATION = BLOCKED** ({_utc_now()})",
        "",
        "Research only. No promotion. No live execution. No new strategy parameters.",
        "",
        "## Why blocked",
        "- Required PIT delisted history (Norgate Platinum / CRSP / Sharadar SEP) **not available**.",
        "- Exa API key absent; only prior ATVI/MRO OHLC recoveries on disk.",
        "- Yahoo panel remains survivorship-biased with EP ticker contamination.",
        "- Policy forbids another supposedly complete study on this defective data.",
        "",
        f"## Exa recoveries present: {recovered or 'none newly fetched'}",
        "",
        "## Ranking validation (strict ≥200 bars)",
    ]
    if len(rank_df):
        show = rank_df[rank_df["hold_year"] >= 2008][
            ["hold_year", "n_members", "n_ranked_strict", "coverage", "ranking_status", "engine_top1", "external_top1"]
        ]
        lines.append(show.to_markdown(index=False))
    lines += [
        "",
        "## Deliverables",
        "- DATA_ACQUISITION_PLAN.md",
        "- SECURITY_IDENTITY_AUDIT.md",
        "- HISTORICAL_RANKING_VALIDATION.csv",
        "- DATA_CORRECTION_IMPACT.csv",
        "- EXECUTION_ACCOUNTING_VALIDATION.md",
        "- DEFINITIVE_STRATEGY_LEADERBOARD.csv (metrics withheld / NON_DEFINITIVE refs tagged)",
        "- CONTINUOUS_ANNUAL_LEDGER.csv",
        "- CORE_SATELLITE_COMPARISON.csv",
        "- CONTRIBUTION_VALIDATION.csv",
        "- FROZEN_RESEARCH_RULEBOOK.md",
        "- FINAL_ANSWERS.md",
        "",
        "## Next step",
        "Obtain approval to purchase Norgate US Platinum (or institutional CRSP/WRDS), "
        "then re-run Phases 2–9 under the frozen rulebook without expanding strategies.",
    ]
    text = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(text)
    return text


def main(run_id: Optional[str] = None) -> int:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "continuous").mkdir(exist_ok=True)
    (HUB / "charts").mkdir(exist_ok=True)
    (HUB / "cache").mkdir(exist_ok=True)
    log = open(HUB / "PROGRESS.log", "a")
    try:
        log.write(f"{_utc_now()} start definitive validation\n")
        (HUB / "DATA_ACQUISITION_PLAN.md").write_text(phase1_acquisition_plan())
        log.write("phase1 acquisition plan written\n")

        md = load_panel(etf_extra=list(FROZEN_ETFS))
        md, recovered = merge_exa_into_panel(md)
        # copy exa cache into hub
        exa_out = HUB / "cache" / "exa_ohlc"
        exa_out.mkdir(parents=True, exist_ok=True)
        for t in recovered:
            src = EXA_DIR / f"{t}_ohlc.csv"
            if src.exists():
                shutil.copy2(src, exa_out / src.name)

        write_security_identity_audit(md, recovered)
        log.write("phase2 identity audit written\n")

        rank_df = phase3_ranking_validation(md)
        log.write(f"phase3 ranking rows={len(rank_df)}\n")

        phase_correction_impact()
        write_execution_accounting_validation()
        write_frozen_rulebook()
        write_blocked_leaderboards(rank_df)
        answers = write_final_answers(rank_df)
        summary = write_summary(rank_df, recovered)

        # Gate file
        gate = {
            "definitive_validation": "BLOCKED",
            "reason": "Adequate PIT delisted historical data not available (Norgate/CRSP/Sharadar)",
            "ts": _utc_now(),
            "recovered_exa": recovered,
            "forbidden": "Do not treat prior Yahoo-panel studies as definitive",
            "recommended_acquisition": "Norgate US Platinum ~$630/year (approval required)",
        }
        (HUB / "DEFINITIVE_VALIDATION_GATE.json").write_text(json.dumps(gate, indent=2) + "\n")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "hub": str(HUB),
                    "ts": _utc_now(),
                    "run_id": run_id,
                    "gate": gate,
                },
                indent=2,
            )
            + "\n"
        )

        # Snapshot engine sources
        eng = HUB / "engine_src"
        eng.mkdir(exist_ok=True)
        shutil.copy2(Path(__file__), eng / Path(__file__).name)
        shutil.copy2(REPO / "live" / "annual_momentum_engine.py", eng / "annual_momentum_engine.py")

        email_body = "\n".join(
            [
                "potions: annual_momentum_definitive_validation COMPLETE — BLOCKED",
                "",
                f"Hub: {HUB}",
                "Research only. No promotion.",
                "",
                "DEFINITIVE_VALIDATION = BLOCKED",
                "Reason: Norgate/CRSP/Sharadar PIT+delist data not available; refusing another complete study on defective Yahoo panel.",
                "",
                "Recommended acquisition (approval required, not purchased):",
                "  Norgate US Platinum ~$630/year (1990+, delists, historical constituents)",
                "  Optional: Sharadar Prices full history ~$299/year personal",
                "",
                "Key artifacts:",
                "  DATA_ACQUISITION_PLAN.md",
                "  SECURITY_IDENTITY_AUDIT.md",
                "  HISTORICAL_RANKING_VALIDATION.csv",
                "  DATA_CORRECTION_IMPACT.csv",
                "  FROZEN_RESEARCH_RULEBOOK.md",
                "  FINAL_ANSWERS.md",
                "",
                "2010 ranking: INVALID under strict policy (not a valid S&P 500 ranking).",
                "EP contamination + missing XL remain unrepaired.",
                "ATVI/MRO Exa recoveries retained but insufficient for definitive horizon.",
                "",
                answers[:2500],
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_body)
        send_email(
            subject="potions: annual_momentum_definitive_validation COMPLETE — BLOCKED",
            body=email_body,
        )
        log.write("emailed completion BLOCKED\n")

        if run_id:
            complete_run(
                run_id,
                net_usd=None,
                stress_dd_usd=None,
                trades=0,
                meta={
                    "definitive_validation": "BLOCKED",
                    "recovered_exa": recovered,
                    "n_rank_years": int(len(rank_df)),
                },
                notes="Definitive validation BLOCKED — data acquisition required",
                hub_path=str(HUB.relative_to(REPO)),
            )
        log.write(f"{_utc_now()} done\n")
        print(summary)
        print("DEFINITIVE_VALIDATION=BLOCKED")
        return 0
    except Exception as e:
        log.write(f"FAIL {e}\n")
        if run_id:
            fail_run(run_id, notes=str(e))
        try:
            send_email(
                subject="potions: annual_momentum_definitive_validation FAILED",
                body=f"Hub: {HUB}\nError: {e}\n",
            )
        except Exception:
            pass
        raise
    finally:
        log.close()


if __name__ == "__main__":
    import sys

    rid = sys.argv[1] if len(sys.argv) > 1 else None
    raise SystemExit(main(rid))
