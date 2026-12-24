"""SPMO60 / Top1 Rotation40 (S3_retain_0) prospective paper monitor.

Paper observation only — no live execution, no promotion.

Responsibilities
----------------
1. Predetermine every key date from *now* through the January 2032 five-year
   assessment (ranking / rotation / monthly contributions / quarterly snapshots /
   annual reviews / multi-year retain-check reminders).
2. Daemon: at a calm cadence (default 6h), email upcoming signals and append
   price / concentration snapshots so the frozen baseline can be executed by hand.
3. Keep monitoring inside scheduled-review boundaries (no daily P&L nagging).

Reference configuration: S3_retain_0 (hybrid retention study).
Hub: live/state/spmo_top1_s3_retain0_paper_monitor/
"""

from __future__ import annotations

import argparse
import json
import os
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run
from .top1_leader_failure_rotation_study import ranked_ticker
from .top1_protective_stop_robustness import get_store, sp500_picks_1_2

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "spmo_top1_s3_retain0_paper_monitor"
SNAP = OUT / "snapshots"
SIG = OUT / "signals"
PIDFILE = OUT / "daemon.pid"
STATE_JSON = OUT / "portfolio_state.json"
KEY_DATES = OUT / "KEY_DATES.csv"
SENT_LOG = OUT / "signals_sent.jsonl"

HORIZON_END = pd.Timestamp(2032, 1, 15)  # covers Jan 2032 assessment window
BASELINE = "S3_retain_0"
CORE_FRAC = 0.60
TOP1_FRAC = 0.40
DEFAULT_MONTHLY = 300.0

# Lead times (calendar days) for emailed reminders
LEADS = (14, 7, 1, 0)


# --------------------------------------------------------------------------- helpers
def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write("%s | %s\n" % (datetime.now(timezone.utc).isoformat(timespec="seconds"), msg))


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm → Western Easter Sunday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def nyse_holidays(start: date, end: date) -> set:
    """Approx NYSE full holidays: federal observed + Good Friday.

    Sufficient for predetermining contribution / ranking / rotation *sessions*
    years ahead. Actual session lists can be refreshed from SPY once traded.
    """
    import pandas.tseries.holiday as hol

    cal = hol.USFederalHolidayCalendar()
    fed = {pd.Timestamp(d).date() for d in cal.holidays(start=str(start), end=str(end))}
    out = set(fed)
    for y in range(start.year, end.year + 1):
        out.add(_easter_sunday(y) - timedelta(days=2))  # Good Friday
    return out


def nyse_sessions(start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    start_d = pd.Timestamp(start).date()
    end_d = pd.Timestamp(end).date()
    hols = nyse_holidays(start_d, end_d)
    days = pd.bdate_range(start=start_d, end=end_d, freq="C")
    keep = [pd.Timestamp(d) for d in days if d.date() not in hols]
    return pd.DatetimeIndex(keep)


def first_session_on_or_after(cal: pd.DatetimeIndex, ts: pd.Timestamp) -> Optional[pd.Timestamp]:
    pos = cal.searchsorted(pd.Timestamp(ts).normalize())
    if pos >= len(cal):
        return None
    return pd.Timestamp(cal[pos])


def last_session_on_or_before(cal: pd.DatetimeIndex, ts: pd.Timestamp) -> Optional[pd.Timestamp]:
    pos = cal.searchsorted(pd.Timestamp(ts).normalize(), side="right") - 1
    if pos < 0:
        return None
    return pd.Timestamp(cal[pos])


# --------------------------------------------------------------------------- state
@dataclass
class PortfolioState:
    baseline: str = BASELINE
    core_etf: str = "SPMO"
    core_frac: float = CORE_FRAC
    top1_frac: float = TOP1_FRAC
    monthly_contrib_usd: float = DEFAULT_MONTHLY
    spmo_shares: float = 0.0
    top1_ticker: str = ""
    top1_shares: float = 0.0
    cash: float = 0.0
    contributed_usd: float = 0.0
    horizon_end: str = "2032-01-02"
    notes: str = "Paper observation. New contributions 60% SPMO / 40% Top1. No sleeve rebalance."
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def default_top1() -> Tuple[str, str]:
    """Current calendar-year Top1 / Rank2 from corrected selections + rankings."""
    p1, p2 = sp500_picks_1_2()
    y = date.today().year
    t1 = p1.get(y) or ranked_ticker("sp500", y, 1) or ""
    t2 = p2.get(y) or ranked_ticker("sp500", y, 2) or ""
    return str(t1 or ""), str(t2 or "")


def load_state() -> PortfolioState:
    if STATE_JSON.exists():
        raw = json.loads(STATE_JSON.read_text(encoding="utf-8"))
        return PortfolioState(**{k: v for k, v in raw.items() if k in PortfolioState.__dataclass_fields__})
    t1, _ = default_top1()
    st = PortfolioState(top1_ticker=t1)
    save_state(st)
    return st


def save_state(st: PortfolioState) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    st.updated_at = datetime.now(timezone.utc).isoformat()
    STATE_JSON.write_text(json.dumps(asdict(st), indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- calendar
def build_key_dates(
    start: Optional[pd.Timestamp] = None,
    end: Optional[pd.Timestamp] = None,
) -> pd.DataFrame:
    """All mechanical dates for S3_retain_0 through the five-year assessment."""
    start = pd.Timestamp(start or date.today())
    end = pd.Timestamp(end or HORIZON_END)
    cal = nyse_sessions(start - pd.Timedelta(days=5), end + pd.Timedelta(days=5))

    rows: List[Dict] = []

    def add(dt: Optional[pd.Timestamp], kind: str, year: int, detail: str, priority: str = "normal"):
        if dt is None or dt < start or dt > end:
            return
        rows.append({
            "date": dt.normalize(),
            "kind": kind,
            "year": year,
            "detail": detail,
            "priority": priority,
            "baseline": BASELINE,
        })

    # Monthly contribution — first NYSE session of each month
    y0, m0 = start.year, start.month
    y1, m1 = end.year, end.month
    y, m = y0, m0
    while (y, m) <= (y1, m1):
        dt = first_session_on_or_after(cal, pd.Timestamp(y, m, 1))
        add(dt, "monthly_contribution", y,
            "Deploy new cash 60% SPMO / 40% current Top1 (monthly_contrib_usd from portfolio_state.json)",
            "normal")
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1

    # Ranking (last session of December) + rotation (first session of January)
    for rank_year in range(start.year, end.year + 1):
        # Ranking in Dec of rank_year uses calendar-year returns of rank_year;
        # rotation executes in January of rank_year+1.
        dec_end = last_session_on_or_before(cal, pd.Timestamp(rank_year, 12, 31))
        rot_year = rank_year + 1
        jan_open = first_session_on_or_after(cal, pd.Timestamp(rot_year, 1, 1))
        add(dec_end, "ranking", rank_year,
            "Rank S&P 500 by completed calendar-year %d total return; identify Rank 1" % rank_year,
            "high")
        add(jan_open, "rotation", rot_year,
            "Rotate entire Top1 sleeve into Rank 1 for year %d (retain if same winner). SPMO untouched." % rot_year,
            "critical")
        add(jan_open, "annual_review", rot_year,
            "Annual review vs 100% SPMO / 100% SPY / ann-rebal 60/40 / Top1-forever / stop+Rank2",
            "high")

    # Quarterly data snapshots (end of Mar/Jun/Sep/Dec sessions) — paper cadence
    for y in range(start.year, end.year + 1):
        for month in (3, 6, 9, 12):
            dt = last_session_on_or_before(cal, pd.Timestamp(y, month,
                                                            31 if month in (3, 12) else 30))
            add(dt, "quarterly_snapshot", y,
                "Collect SPMO / Top1 / SPY / Rank2 prices + unitized sleeve weights",
                "low")

    # Multi-year retain/rebalance *study* check reminders (not baseline actions)
    for n_years, label in ((2, "2y_retain_check"), (3, "3y_retain_check")):
        for y in range(2027, 2032, n_years):
            dt = first_session_on_or_after(cal, pd.Timestamp(y, 1, 1))
            add(dt, label, y,
                "Side-study reminder only: evaluate %d-year retain/rebalance vs frozen S3_retain_0 (do NOT alter baseline)" % n_years,
                "low")

    # Five-year assessment
    assess = first_session_on_or_after(cal, pd.Timestamp(2032, 1, 1))
    add(assess, "five_year_assessment", 2032,
        "Full five-year strategy assessment of frozen S3_retain_0 (2027–2031 observation)",
        "critical")

    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates(subset=["date", "kind"]).sort_values(["date", "kind"]).reset_index(drop=True)
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    return df


def write_calendar(df: pd.DataFrame) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    SNAP.mkdir(parents=True, exist_ok=True)
    SIG.mkdir(parents=True, exist_ok=True)
    df.to_csv(KEY_DATES, index=False)
    # Human index
    lines = [
        "# S3_retain_0 — predetermined key dates",
        "",
        "Paper observation only. Baseline frozen. Horizon through January 2032 assessment.",
        "",
        "| Date | Kind | Year | Priority | Detail |",
        "|---|---|---:|---|---|",
    ]
    for _, r in df.iterrows():
        lines.append("| %s | %s | %d | %s | %s |" % (
            r["date"], r["kind"], int(r["year"]), r["priority"], r["detail"]))
    (OUT / "KEY_DATES.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return KEY_DATES


def write_baseline_rulebook() -> Path:
    body = """# SPMO60 / Top1 Rotation40 — Frozen Baseline V1.0

**Reference configuration:** S3_retain_0
**Research horizon:** 2027–2031 (assessment January 2032)
**Status:** Frozen provisional research baseline. Paper observation only.

## Capital allocation (new contributions only)

| Monthly | SPMO 60% | Top1 40% |
|---:|---:|---:|
| $300 | $180 | $120 |
| $500 | $300 | $200 |
| $1,000 | $600 | $400 |
| $1,500 | $900 | $600 |

The 60/40 rule applies to **new capital**, not existing portfolio balances.

## Frozen rules

1. Allocate 60% of new contributions to SPMO.
2. Allocate 40% of new contributions to the annual Top1 sleeve.
3. Hold SPMO indefinitely.
4. Rank eligible S&P 500 constituents by completed prior-calendar-year total return.
5. Select the highest-ranked company.
6. Rotate the entire existing Top1 sleeve into the new winner annually.
7. Retain the existing stock if it wins again.
8. Do not retain positions in outgoing winners (retain = 0%).
9. Do not rebalance capital between SPMO and Top1.
10. Allow both sleeves to compound independently.
11. Reinvest dividends.
12. No protective stops, leverage, shorting, or discretionary intrayear intervention.
13. Review the strategy annually.
14. Conduct a comprehensive assessment after five calendar years.

## Annual mechanism

- **Ranking date:** final trading session of December.
- **Rotation date:** first trading session of January.
- SPMO untouched. No transfers between sleeves to restore 60/40.

## Monitoring discipline

- Predetermined calendar in `KEY_DATES.csv`.
- Daemon emails signals and collects quarterly/weekly snapshots.
- Do **not** modify the baseline in response to short-term performance.
- Test alternative rules (incl. 2–3y retain/rebalance) in separate side studies.
"""
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "BASELINE_RULEBOOK.md"
    path.write_text(body, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- snapshots / signals
def _last_px(tk: str, stores: Dict) -> Optional[float]:
    s = get_store(tk, stores)
    if s is None or s.empty:
        return None
    return float(s.iloc[-1]["close"])


def collect_snapshot(st: PortfolioState, reason: str = "scheduled") -> Path:
    SNAP.mkdir(parents=True, exist_ok=True)
    stores: Dict = {}
    t1 = st.top1_ticker or default_top1()[0]
    _, t2 = default_top1()
    tickers = [st.core_etf, "SPY", t1, t2]
    tickers = [t for t in tickers if t]
    px = {tk: _last_px(tk, stores) for tk in tickers}

    spmo_v = (st.spmo_shares * px.get(st.core_etf, 0.0)) if px.get(st.core_etf) else 0.0
    top1_v = (st.top1_shares * px.get(t1, 0.0)) if (t1 and px.get(t1)) else 0.0
    total = spmo_v + top1_v + st.cash
    row = {
        "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reason": reason,
        "baseline": st.baseline,
        "core_etf": st.core_etf,
        "top1_ticker": t1,
        "rank2_ticker": t2,
        "px_SPMO": px.get(st.core_etf),
        "px_SPY": px.get("SPY"),
        "px_top1": px.get(t1) if t1 else None,
        "px_rank2": px.get(t2) if t2 else None,
        "spmo_shares": st.spmo_shares,
        "top1_shares": st.top1_shares,
        "cash": st.cash,
        "spmo_value": spmo_v,
        "top1_value": top1_v,
        "total_value": total,
        "spmo_weight": (spmo_v / total) if total > 0 else None,
        "top1_weight": (top1_v / total) if total > 0 else None,
        "largest_company_weight": (top1_v / total) if total > 0 else None,
        "contributed_usd": st.contributed_usd,
        "monthly_contrib_usd": st.monthly_contrib_usd,
    }
    day = date.today().isoformat()
    path = SNAP / ("snapshot_%s.csv" % day)
    df = pd.DataFrame([row])
    if path.exists():
        prev = pd.read_csv(path)
        df = pd.concat([prev, df], ignore_index=True)
    df.to_csv(path, index=False)
    # rolling master
    master = OUT / "SNAPSHOTS.csv"
    if master.exists():
        m = pd.read_csv(master)
        m = pd.concat([m, pd.DataFrame([row])], ignore_index=True)
    else:
        m = pd.DataFrame([row])
    m.to_csv(master, index=False)
    _progress("snapshot %s reason=%s total=%s top1=%s" % (day, reason, row["total_value"], t1))
    return path


def _load_sent() -> set:
    done = set()
    if not SENT_LOG.exists():
        return done
    for line in SENT_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            done.add(rec.get("key"))
        except json.JSONDecodeError:
            continue
    return done


def _mark_sent(key: str, subject: str) -> None:
    with SENT_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "key": key,
            "subject": subject,
            "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }) + "\n")


def upcoming_signals(
    df: pd.DataFrame,
    today: Optional[date] = None,
    leads: Sequence[int] = LEADS,
) -> List[Dict]:
    today = today or date.today()
    sent = _load_sent()
    out: List[Dict] = []
    for _, r in df.iterrows():
        d = pd.Timestamp(r["date"]).date()
        delta = (d - today).days
        if delta not in leads:
            continue
        # Skip low-priority quarterly at T-14/T-7; still fire T-1/T-0
        if r["kind"] == "quarterly_snapshot" and delta > 1:
            continue
        if r["kind"] == "monthly_contribution" and delta > 1 and r["priority"] != "high":
            # monthly: only T-1 and T-0 (avoid inbox noise)
            continue
        key = "%s|%s|T-%d" % (r["date"], r["kind"], delta)
        if key in sent:
            continue
        out.append({**r.to_dict(), "lead_days": delta, "signal_key": key})
    return out


def format_signal_email(sig: Dict, st: PortfolioState) -> Tuple[str, str]:
    lead = int(sig["lead_days"])
    when = "TODAY" if lead == 0 else ("tomorrow" if lead == 1 else "in %d days" % lead)
    subject = "potions: S3_retain_0 %s %s (%s)" % (sig["kind"], sig["date"], when)
    amt = st.monthly_contrib_usd
    spmo_leg = amt * st.core_frac
    top1_leg = amt * st.top1_frac
    body = "\n".join([
        "S3_retain_0 paper signal — Frozen Baseline V1.0",
        "Hub: %s" % OUT,
        "",
        "Event: %s" % sig["kind"],
        "Date:  %s" % sig["date"],
        "Lead:  T-%d (%s)" % (lead, when),
        "Year:  %s" % sig["year"],
        "Priority: %s" % sig["priority"],
        "",
        "Detail:",
        str(sig["detail"]),
        "",
        "Execution checklist (paper / brokerage as you choose):",
        "  - Current Top1 ticker in state: %s" % (st.top1_ticker or "(unset)"),
        "  - Monthly contribution setting: $%.0f → SPMO $%.0f / Top1 $%.0f" % (amt, spmo_leg, top1_leg),
        "  - SPMO holding: indefinite; do not sell to restore 60/40",
        "  - Top1: full sleeve rotation on rotation dates only; retain=0% on replacement",
        "  - Dividends: reinvest",
        "  - No stops / leverage / shorts / intrayear discretion",
        "",
        "Comparators at annual review: 100%% SPMO, 100%% SPY, ann-rebal 60/40,",
        "SPMO60/Top1-forever 40, Top1+stop+Rank2 fallback.",
        "",
        "This is paper-research monitoring, not a live order.",
    ])
    return subject, body


def emit_signals(df: pd.DataFrame, st: PortfolioState, do_email: bool = True) -> List[str]:
    SIG.mkdir(parents=True, exist_ok=True)
    fired: List[str] = []
    for sig in upcoming_signals(df):
        subject, body = format_signal_email(sig, st)
        path = SIG / ("%s_%s_T%d.txt" % (sig["date"], sig["kind"], int(sig["lead_days"])))
        path.write_text(body + "\n", encoding="utf-8")
        if do_email:
            try:
                send_email(subject=subject, body=body)
                _progress("emailed: %s" % subject)
            except Exception as exc:
                _progress("email FAIL %s: %s" % (subject, exc))
        _mark_sent(sig["signal_key"], subject)
        fired.append(sig["signal_key"])
    return fired


# --------------------------------------------------------------------------- daemon
def ensure_calendar(force: bool = False) -> pd.DataFrame:
    if KEY_DATES.exists() and not force:
        return pd.read_csv(KEY_DATES)
    df = build_key_dates()
    write_calendar(df)
    write_baseline_rulebook()
    _progress("wrote %d key dates → %s" % (len(df), KEY_DATES))
    return df


def run_once(*, do_email: bool = True, force_snapshot: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    SNAP.mkdir(parents=True, exist_ok=True)
    st = load_state()
    df = ensure_calendar()
    today = date.today()
    # Snapshot on quarterly dates, weekly Sunday catch-up, or forced
    kinds_today = set(df.loc[df["date"] == today.isoformat(), "kind"].tolist()) if not df.empty else set()
    want_snap = force_snapshot or ("quarterly_snapshot" in kinds_today) or (today.weekday() == 6)
    snap_path = None
    if want_snap:
        reason = "quarterly" if "quarterly_snapshot" in kinds_today else ("weekly" if today.weekday() == 6 else "forced")
        snap_path = collect_snapshot(st, reason=reason)
    fired = emit_signals(df, st, do_email=do_email)
    # Next critical events
    fut = df[pd.to_datetime(df["date"]).dt.date >= today].copy()
    crit = fut[fut["priority"].isin(["critical", "high"])].head(8)
    summary = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "baseline": BASELINE,
        "signals_fired": fired,
        "snapshot": str(snap_path) if snap_path else None,
        "next_high_priority": crit[["date", "kind", "detail"]].to_dict(orient="records") if not crit.empty else [],
        "top1": st.top1_ticker,
        "monthly_contrib_usd": st.monthly_contrib_usd,
    }
    (OUT / "LAST_RUN.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def poll_loop(interval_sec: int = 6 * 3600, do_email: bool = True) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    PIDFILE.write_text(str(os.getpid()) + "\n", encoding="utf-8")
    _progress("daemon start pid=%d interval=%ds email=%s" % (os.getpid(), interval_sec, do_email))
    try:
        while True:
            try:
                summary = run_once(do_email=do_email)
                _progress("tick signals=%d next=%s" % (
                    len(summary["signals_fired"]),
                    (summary["next_high_priority"][0]["date"] if summary["next_high_priority"] else "—"),
                ))
            except Exception:
                err = traceback.format_exc()
                _progress("tick FAIL\n%s" % err)
                if do_email:
                    try:
                        send_email(subject="potions: S3_retain_0 paper monitor FAILED",
                                   body=err[-5000:])
                    except Exception:
                        pass
            time.sleep(max(interval_sec, 60))
    finally:
        if PIDFILE.exists() and PIDFILE.read_text().strip() == str(os.getpid()):
            PIDFILE.unlink(missing_ok=True)
        _progress("daemon stop pid=%d" % os.getpid())


def status_text() -> str:
    st = load_state()
    df = ensure_calendar()
    today = date.today()
    fut = df[pd.to_datetime(df["date"]).dt.date >= today]
    lines = [
        "S3_retain_0 paper monitor",
        "hub: %s" % OUT,
        "baseline: %s" % st.baseline,
        "top1: %s | spmo_shares=%.4f top1_shares=%.4f cash=%.2f" % (
            st.top1_ticker, st.spmo_shares, st.top1_shares, st.cash),
        "monthly_contrib_usd: %.0f" % st.monthly_contrib_usd,
        "daemon.pid: %s" % (PIDFILE.read_text().strip() if PIDFILE.exists() else "(not running)"),
        "key dates: %d (from %s)" % (len(df), KEY_DATES),
        "",
        "Next 12 high/critical events:",
    ]
    crit = fut[fut["priority"].isin(["high", "critical"])].head(12)
    for _, r in crit.iterrows():
        lines.append("  %s  %-22s  %s" % (r["date"], r["kind"], r["detail"][:90]))
    return "\n".join(lines)


def bootstrap_hub(*, do_email: bool = True) -> Path:
    """Build calendar, rulebook, initial snapshot, status email."""
    write_baseline_rulebook()
    df = build_key_dates()
    write_calendar(df)
    st = load_state()
    if not st.top1_ticker:
        st.top1_ticker = default_top1()[0]
        save_state(st)
    collect_snapshot(st, reason="bootstrap")
    # Summary artifact
    n_rank = int((df["kind"] == "ranking").sum())
    n_rot = int((df["kind"] == "rotation").sum())
    n_m = int((df["kind"] == "monthly_contribution").sum())
    body_lines = [
        "S3_retain_0 paper monitor armed",
        "Hub: %s" % OUT,
        "Baseline: Frozen V1.0 — SPMO 60 / Top1 Rotation 40, retain=0, no sleeve rebalance",
        "Horizon: now → January 2032 five-year assessment",
        "",
        "Predetermined dates:",
        "  ranking sessions:     %d" % n_rank,
        "  rotation sessions:    %d" % n_rot,
        "  monthly contributions:%d" % n_m,
        "  quarterly snapshots:  %d" % int((df["kind"] == "quarterly_snapshot").sum()),
        "  2y retain checks:     %d (side-study reminders only)" % int((df["kind"] == "2y_retain_check").sum()),
        "  3y retain checks:     %d (side-study reminders only)" % int((df["kind"] == "3y_retain_check").sum()),
        "",
        "Current Top1 (calendar %d): %s" % (date.today().year, st.top1_ticker or "—"),
        "Default monthly contribution: $%.0f (edit portfolio_state.json)" % st.monthly_contrib_usd,
        "",
        "Daemon emails T-14/T-7/T-1/T-0 for ranking/rotation/annual review/assessment;",
        "T-1/T-0 for monthly contributions; weekly + quarterly price snapshots.",
        "Paper research only — no live orders.",
        "",
        status_text(),
    ]
    body = "\n".join(body_lines)
    (OUT / "EMAIL.txt").write_text(body + "\n", encoding="utf-8")
    (OUT / "SUMMARY.md").write_text(body + "\n", encoding="utf-8")
    log_run(
        run_class="other",
        variant_slug="spmo_top1_s3_retain0_paper_monitor",
        instrument="SPMO_TOP1",
        hub_path=str(OUT),
        notes="Paper monitor calendar+daemon bootstrap; S3_retain_0 frozen baseline",
        meta={"n_key_dates": int(len(df)), "horizon_end": str(HORIZON_END.date())},
    )
    if do_email:
        send_email(subject="potions: S3_retain_0 paper monitor armed (→ Jan 2032)",
                   body=body, attachments=[p for p in (OUT / "EMAIL.txt", KEY_DATES, OUT / "BASELINE_RULEBOOK.md") if p.exists()])
    return OUT


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="S3_retain_0 paper monitor daemon")
    ap.add_argument("cmd", choices=[
        "bootstrap", "build-calendar", "once", "poll", "status", "snapshot", "set-contrib",
    ])
    ap.add_argument("--email", action="store_true", help="send Resend/notify emails")
    ap.add_argument("--no-email", action="store_true", help="suppress emails")
    ap.add_argument("--interval-hours", type=float, default=6.0)
    ap.add_argument("--monthly", type=float, default=None, help="set monthly_contrib_usd")
    ap.add_argument("--top1", type=str, default=None, help="set / override current Top1 ticker")
    args = ap.parse_args(argv)
    do_email = bool(args.email) and not bool(args.no_email)
    # Default: bootstrap/once/poll email when --email passed; status never.

    if args.cmd == "set-contrib" or args.monthly is not None or args.top1 is not None:
        st = load_state()
        if args.monthly is not None:
            st.monthly_contrib_usd = float(args.monthly)
        if args.top1:
            st.top1_ticker = args.top1.strip().upper()
        save_state(st)
        if args.cmd == "set-contrib":
            print(json.dumps(asdict(st), indent=2))
            return 0

    if args.cmd == "bootstrap":
        bootstrap_hub(do_email=do_email or True)  # always notify on arming
        print(status_text())
        return 0
    if args.cmd == "build-calendar":
        df = build_key_dates()
        write_calendar(df)
        write_baseline_rulebook()
        print("wrote %d rows → %s" % (len(df), KEY_DATES))
        return 0
    if args.cmd == "once":
        summary = run_once(do_email=do_email)
        print(json.dumps(summary, indent=2))
        return 0
    if args.cmd == "poll":
        poll_loop(interval_sec=int(args.interval_hours * 3600), do_email=do_email or True)
        return 0
    if args.cmd == "status":
        print(status_text())
        return 0
    if args.cmd == "snapshot":
        st = load_state()
        p = collect_snapshot(st, reason="manual")
        print(p)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
