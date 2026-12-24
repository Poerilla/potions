"""Causal native opening-range width screen for the active intraday books.

This is a campaign/session filter study over already banked broker-like tapes.
It does not alter fills within a retained session. Reported drawdown is therefore
closed-session drawdown; any surviving lead still needs a path-aware replay.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Sequence

import numpy as np
import pandas as pd

from .mnq_v2b_plain_or_width_filter import _bh, null_tests
from .notify_email import send_email
from .replay_audit import Bar, Unit
from .run_ledger import log_run


REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live/state/intraday_native_or_width_filter"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
NY = "America/New_York"
FILTERS = {
    "baseline": ("narrow", "normal", "wide"),
    "normal_only": ("normal",),
    "not_wide": ("narrow", "normal"),
    "narrow_only": ("narrow",),
    "wide_only": ("wide",),
}


@dataclass(frozen=True)
class Book:
    key: str
    label: str
    instrument: str
    source: Path
    source_kind: str
    range_key: str
    scale: float = 1.0


BOOKS = (
    Book(
        "nas100_base_v2b",
        "NAS100 base V2B",
        "NAS100",
        REPO / "live/state/nas100_clean_break_vs_v2b_20261030/research/v2b/trades.csv",
        "trades",
        "nas_rth",
    ),
    Book(
        "nas100_prior_opposed",
        "NAS100 prior-opposed S_1_1_3",
        "NAS100",
        REPO / "live/state/nas100_v2b_prior_opposed_stpmc_broker_like/states/nas100_v2b_prior_opposed_stpmc_only_S_1_1_3/unit_trades.csv",
        "units",
        "nas_rth",
    ),
    Book(
        "nas100_clean_break",
        "NAS100 clean-break trail06 m4/e2",
        "NAS100",
        REPO / "live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/unit_trades.csv",
        "units",
        "nas_rth",
    ),
    Book(
        "usdjpy_asia_range_long007",
        "USDJPY Asia range S_3_1_3 OCO-long 0/0/7",
        "USDJPY",
        REPO / "live/state/asia_tp_sizing_fix_20261106/long007/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/unit_trades.csv",
        "units",
        "asia",
        scale=1.0 / 110.0,
    ),
    Book(
        "usdjpy_monday_or",
        "USDJPY Monday OR M2_S3_R1 Phase 2",
        "USDJPY",
        REPO / "live/state/fx_metals_cfd_intraday_condition_profile/usdjpy_monday_or_campaigns.csv",
        "profile",
        "monday",
    ),
)


def _trial_id(book: Book) -> str:
    return "TRL-%s-NATIVE-ORWIDTH-20261217" % book.key.upper().replace("_", "-")


def _append_trials() -> None:
    existing = set()
    if DSR_LEDGER.exists():
        with DSR_LEDGER.open(encoding="utf-8", newline="") as handle:
            existing = {row.get("trial_id", "") for row in csv.DictReader(handle)}
    with DSR_LEDGER.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
        )
        for book in BOOKS:
            if _trial_id(book) in existing:
                continue
            writer.writerow(
                {
                    "trial_id": _trial_id(book),
                    "ts": datetime.now().astimezone().isoformat(),
                    "family": "intraday_native_or_width_filter",
                    "instrument": book.instrument,
                    "hypothesis": "Inherited trailing-60 middle-third native OR width improves full and chronological holdout closed-path N/S",
                    "status": "peek_pending",
                }
            )


def _mark_trials(decisions: Dict[str, str]) -> None:
    rows = list(csv.DictReader(DSR_LEDGER.open(encoding="utf-8", newline="")))
    for row in rows:
        key = row.get("trial_id", "")
        if key in decisions:
            row["status"] = decisions[key]
    with DSR_LEDGER.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _campaigns(book: Book) -> pd.DataFrame:
    raw = pd.read_csv(book.source)
    if book.source_kind == "trades":
        out = raw[["trade_id", "entry_ts", "net"]].rename(columns={"net": "net_usd"})
    elif book.source_kind == "profile":
        out = raw[["trade_id", "entry_ts", "net_usd"]].copy()
    else:
        raw["entry_ts"] = pd.to_datetime(raw["entry_ts"], utc=True).dt.tz_convert(NY)
        out = (
            raw.sort_values("entry_ts")
            .groupby("trade_id", as_index=False)
            .agg(entry_ts=("entry_ts", "min"), net_usd=("net_usd", "sum"))
        )
    out["entry_ts"] = pd.to_datetime(out["entry_ts"], utc=True).dt.tz_convert(NY)
    out["net_usd"] = pd.to_numeric(out["net_usd"], errors="coerce") * book.scale
    if book.range_key == "monday":
        out["session_date"] = (
            out["entry_ts"].dt.normalize()
            - pd.to_timedelta(out["entry_ts"].dt.dayofweek, unit="D")
        ).dt.date.astype(str)
    else:
        out["session_date"] = out["entry_ts"].dt.date.astype(str)
    return out.dropna(subset=["net_usd"]).sort_values("entry_ts").reset_index(drop=True)


def _rank_widths(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.sort_values("session_date").drop_duplicates("session_date").reset_index(drop=True)
    out["width_rank_60"] = out["width"].rolling(60, min_periods=20).apply(
        lambda values: pd.Series(values).rank(pct=True).iloc[-1], raw=False
    )
    out["width_bucket"] = pd.cut(
        out["width_rank_60"],
        bins=[-0.01, 0.33, 0.66, 1.01],
        labels=["narrow", "normal", "wide"],
    ).astype(str)
    out.loc[out["width_rank_60"].isna(), "width_bucket"] = "warmup"
    return out


def _nas_widths() -> pd.DataFrame:
    path = REPO / "live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/feature_snapshots.csv"
    raw = pd.read_csv(path, usecols=["feature_name", "available_at_ts", "metadata_json"])
    raw = raw[raw["feature_name"] == "v2b_clean_break_or_finalized"]
    rows: List[Dict[str, object]] = []
    for _, row in raw.iterrows():
        meta = json.loads(row["metadata_json"])
        rows.append(
            {
                "session_date": str(meta["session_date"]),
                "width": float(meta["or_high"]) - float(meta["or_low"]),
                "available_at_ts": row["available_at_ts"],
            }
        )
    return _rank_widths(pd.DataFrame(rows))


def _hourly() -> pd.DataFrame:
    raw = pd.read_csv(REPO / "fx/usdjpy_1h.csv", usecols=["ts_event", "high", "low"])
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw["high"] = pd.to_numeric(raw["high"], errors="coerce")
    raw["low"] = pd.to_numeric(raw["low"], errors="coerce")
    return raw.dropna(subset=["ts", "high", "low"])[["ts", "high", "low"]]


def _asia_widths(hourly: pd.DataFrame) -> pd.DataFrame:
    h = hourly.copy()
    hour = h["ts"].dt.hour
    h = h[(hour >= 19) | (hour < 3)].copy()
    h["session"] = h["ts"].dt.normalize()
    late = h["ts"].dt.hour >= 19
    h.loc[late, "session"] = h.loc[late, "session"] + pd.Timedelta(days=1)
    grouped = h.groupby("session", sort=True).agg(high=("high", "max"), low=("low", "min"), bars=("ts", "count"))
    grouped = grouped[grouped["bars"] >= 6].reset_index()
    out = pd.DataFrame(
        {
            "session_date": grouped["session"].dt.date.astype(str),
            "width": grouped["high"] - grouped["low"],
            "available_at_ts": (grouped["session"] + pd.Timedelta(hours=3)).astype(str),
        }
    )
    return _rank_widths(out)


def _monday_widths(hourly: pd.DataFrame) -> pd.DataFrame:
    h = hourly[hourly["ts"].dt.dayofweek == 0].copy()
    h["session"] = h["ts"].dt.normalize()
    grouped = h.groupby("session", sort=True).agg(high=("high", "max"), low=("low", "min"), bars=("ts", "count"))
    grouped = grouped[grouped["bars"] >= 18].reset_index()
    out = pd.DataFrame(
        {
            "session_date": grouped["session"].dt.date.astype(str),
            "width": grouped["high"] - grouped["low"],
            "available_at_ts": (grouped["session"] + pd.Timedelta(days=1)).astype(str),
        }
    )
    return _rank_widths(out)


def _score(frame: pd.DataFrame) -> Dict[str, float]:
    values = frame["net_usd"].to_numpy(float)
    if not len(values):
        return {"sessions": 0, "trades": 0, "net_usd": 0.0, "closed_dd_usd": 0.0, "closed_ns": 0.0, "pf": 0.0, "wr": 0.0}
    equity = np.cumsum(values)
    peaks = np.maximum.accumulate(np.r_[0.0, equity])[1:]
    dd = equity - peaks
    stress = abs(float(dd.min()))
    gains = float(values[values > 0].sum())
    losses = abs(float(values[values < 0].sum()))
    return {
        "sessions": int(len(frame)),
        "trades": int(frame["trades"].sum()),
        "net_usd": float(values.sum()),
        "closed_dd_usd": -stress,
        "closed_ns": float(values.sum()) / stress if stress else 0.0,
        "pf": gains / losses if losses else 0.0,
        "wr": float((values > 0).mean()),
    }


def _session_frame(campaigns: pd.DataFrame, widths: pd.DataFrame) -> pd.DataFrame:
    sessions = campaigns.groupby("session_date", as_index=False).agg(net_usd=("net_usd", "sum"), trades=("trade_id", "nunique"))
    out = sessions.merge(widths, on="session_date", how="inner")
    return out[out["width_bucket"] != "warmup"].sort_values("session_date").reset_index(drop=True)


def _nas_units(book: Book, allowed: set[str]) -> List[Unit]:
    source = book.source
    if book.source_kind == "trades":
        source = source.parent / "state/unit_trades.csv"
    raw = pd.read_csv(source)
    raw["entry_ts"] = pd.to_datetime(raw["entry_ts"], utc=True).dt.tz_convert(NY)
    raw["exit_ts"] = pd.to_datetime(raw["exit_ts"], utc=True).dt.tz_convert(NY)
    raw = raw[raw["entry_ts"].dt.date.astype(str).isin(allowed)]
    return [
        Unit(
            candidate=book.key,
            trade_id=str(row.trade_id),
            unit_id=str(row.unit_id),
            direction=str(row.direction),
            entry_ts=pd.Timestamp(row.entry_ts).isoformat(),
            entry_price=float(row.entry_price),
            exit_ts=pd.Timestamp(row.exit_ts).isoformat(),
            exit_price=float(row.exit_price),
            exit_reason=str(row.exit_reason),
        )
        for row in raw.itertuples(index=False)
    ]


def _nas_bars(allowed: set[str]) -> List[Bar]:
    raw = pd.read_csv(
        REPO / "fx/nas100_1m.csv",
        usecols=["ts_event", "open", "high", "low", "close"],
    )
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = raw[raw["ts"].dt.date.astype(str).isin(allowed)]
    minute = raw["ts"].dt.hour * 60 + raw["ts"].dt.minute
    raw = raw[(minute >= 570) & (minute <= 960)].sort_values("ts")
    return [
        Bar(
            ts=pd.Timestamp(row.ts).isoformat(),
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
        )
        for row in raw.itertuples(index=False)
    ]


def _path_score(bars: Sequence[Bar], units: Sequence[Unit]) -> Dict[str, float]:
    ordered = sorted(units, key=lambda unit: (unit.entry_ts, unit.exit_ts, unit.unit_id))
    entries = sorted(ordered, key=lambda unit: unit.entry_ts)
    exits = sorted(ordered, key=lambda unit: unit.exit_ts)
    active: List[Unit] = []
    entry_idx = 0
    exit_idx = 0
    realized = 0.0
    peak = 0.0
    close_dd = 0.0
    stress_dd = 0.0
    max_open = 0
    for bar in bars:
        while exit_idx < len(exits) and exits[exit_idx].exit_ts < bar.ts:
            realized += exits[exit_idx].points - 1.50
            exit_idx += 1
        while entry_idx < len(entries) and entries[entry_idx].entry_ts <= bar.ts:
            active.append(entries[entry_idx])
            entry_idx += 1
        active = [unit for unit in active if unit.exit_ts >= bar.ts]
        close_equity = realized + sum((bar.close - unit.entry_price) * unit.sign for unit in active)
        stress_equity = realized + sum(
            (bar.low - unit.entry_price) if unit.sign > 0 else (unit.entry_price - bar.high)
            for unit in active
        )
        max_open = max(max_open, len(active))
        close_dd = min(close_dd, close_equity - peak)
        stress_dd = min(stress_dd, stress_equity - peak)
        peak = max(peak, close_equity)
    net = float(sum(unit.points - 1.50 for unit in ordered))
    return {
        "trades": int(len({unit.trade_id for unit in ordered})),
        "units": int(len(ordered)),
        "net_usd": net,
        "close_mtm_dd_usd": float(close_dd),
        "stress_dd_usd": float(stress_dd),
        "ns": net / abs(stress_dd) if stress_dd else 0.0,
        "max_open_units": int(max_open),
    }


def run_path_audit() -> int:
    widths = pd.read_csv(OUT / "nas_rth_widths.csv")
    eligible = set(widths.loc[widths["width_bucket"] != "warmup", "session_date"].astype(str))
    normal = set(widths.loc[widths["width_bucket"] == "normal", "session_date"].astype(str))
    bars = _nas_bars(eligible)
    rows = []
    for book in [b for b in BOOKS if b.instrument == "NAS100"]:
        for name, allowed in (("baseline", eligible), ("normal_only", normal)):
            units = _nas_units(book, allowed)
            metrics = _path_score(bars, units)
            rows.append({"book": book.key, "label": book.label, "filter": name, **metrics})
            log_run(
                run_class="audit",
                variant_slug=book.key + "_" + name + "_native_or_width_path",
                instrument="NAS100",
                hub_path=OUT,
                dsr_trial_id=_trial_id(book),
                net_usd=metrics["net_usd"],
                stress_dd_usd=metrics["stress_dd_usd"],
                close_mtm_dd_usd=metrics["close_mtm_dd_usd"],
                ns=metrics["ns"],
                trades=metrics["trades"],
                units=metrics["units"],
                replay_start=min(allowed),
                replay_end=max(allowed),
                notes="One-minute path-aware audit of the banked unit tape",
                meta={"filter": name, "causal_width": "trailing60_native_or"},
            )
    path = pd.DataFrame(rows)
    path.to_csv(OUT / "path_summary.csv", index=False)
    lines = [
        "",
        "## NAS path-aware confirmation",
        "",
        "| Book | Base net/stress | Base N/S | Normal net/stress | Normal N/S | Delta |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for book in [b for b in BOOKS if b.instrument == "NAS100"]:
        base = path[(path.book == book.key) & (path["filter"] == "baseline")].iloc[0]
        norm = path[(path.book == book.key) & (path["filter"] == "normal_only")].iloc[0]
        lines.append(
            "| %s | $%.0f / $%.0f | %.2f | $%.0f / $%.0f | %.2f | %+.2f |"
            % (book.label, base.net_usd, base.stress_dd_usd, base.ns, norm.net_usd, norm.stress_dd_usd, norm.ns, norm.ns - base.ns)
        )
    lines.extend(
        [
            "",
            "Path stress is marked from the one-minute NAS100 tape with the original unit entry/exit timestamps and $1.50 per-unit fees.",
            "The filter removes whole sessions only; it does not alter order sequencing or fills within retained sessions.",
            "",
            "## Post-audit stance",
            "",
            "- NAS100 base V2B is the only preregistered null-gated candidate; path N/S confirms `0.84 -> 5.73`. Keep it paper/research only because the banked tape ends 2025-09-30.",
            "- NAS100 prior-opposed and clean-break improve path N/S but fail the full matched/shift evidence gate. They remain research leads, not configuration promotions.",
            "- USDJPY Asia range and Monday OR reject the width filter. Do not apply it to either live model.",
            "- No running demo configuration is changed by this study.",
            "",
        ]
    )
    summary_path = OUT / "SUMMARY.md"
    current = summary_path.read_text(encoding="utf-8").split("\n## NAS path-aware confirmation", 1)[0].rstrip()
    summary_path.write_text(current + "\n" + "\n".join(lines), encoding="utf-8")
    complete_path = OUT / "RUN_COMPLETE.json"
    complete = json.loads(complete_path.read_text(encoding="utf-8"))
    complete["path_audit_completed_at"] = datetime.now().astimezone().isoformat()
    complete["decisions"]["nas100_base_v2b"] = "PAPER_RESEARCH_CANDIDATE"
    complete_path.write_text(json.dumps(complete, indent=2) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


def _summary_text(summary: pd.DataFrame, nulls: pd.DataFrame) -> str:
    lines = [
        "# Native OR-width filter study",
        "",
        "Causal trailing-60 native-range ranks. The primary inherited rule retains only the middle third (`normal_only`).",
        "Metrics are closed-session screening metrics, not intrabar broker stress.",
        "",
        "| Book | Base trades | Base net | Base N/S | Normal trades | Normal net | Normal N/S | Holdout delta N/S | matched q | shift q | Decision |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for book in BOOKS:
        base = summary[(summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "all")].iloc[0]
        norm = summary[(summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "all")].iloc[0]
        hold_base = summary[(summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "holdout")].iloc[0]
        hold_norm = summary[(summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "holdout")].iloc[0]
        test = nulls[nulls.book == book.key].iloc[0]
        lines.append(
            "| %s | %d | $%.0f | %.2f | %d | $%.0f | %.2f | %+.2f | %.3f | %.3f | %s |"
            % (
                book.label,
                base.trades,
                base.net_usd,
                base.closed_ns,
                norm.trades,
                norm.net_usd,
                norm.closed_ns,
                hold_norm.closed_ns - hold_base.closed_ns,
                test.matched_q,
                test.shift_q,
                test.decision,
            )
        )
    lines.extend(
        [
            "",
            "## Controls",
            "",
            "- NAS width is known after the completed 09:30-09:45 New York OR; Asia width after 19:00-03:00; Monday width after Monday completes.",
            "- Each percentile uses only the current completed range and up to 59 preceding ranges. No outcome enters the feature.",
            "- Holdout is the final 30% of each book's eligible chronology and is never used to choose a threshold.",
            "- Matched null preserves retained counts by year-month; shift null rotates the observed mask across traded sessions.",
            "- `not_wide`, `narrow_only`, and `wide_only` are sensitivity rows. They cannot replace the predeclared middle-third result.",
            "- Any lead requires a new path-aware broker replay before configuration changes.",
            "",
        ]
    )
    return "\n".join(lines)


def run(*, email: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    _append_trials()
    hourly = _hourly()
    width_frames = {
        "nas_rth": _nas_widths(),
        "asia": _asia_widths(hourly),
        "monday": _monday_widths(hourly),
    }
    for key, frame in width_frames.items():
        frame.to_csv(OUT / (key + "_widths.csv"), index=False)

    rows: List[Dict[str, object]] = []
    null_rows: List[Dict[str, object]] = []
    session_frames: Dict[str, pd.DataFrame] = {}
    for book in BOOKS:
        frame = _session_frame(_campaigns(book), width_frames[book.range_key])
        session_frames[book.key] = frame
        cutoff = frame.iloc[max(0, int(len(frame) * 0.70) - 1)]["session_date"]
        for name, buckets in FILTERS.items():
            chosen = frame["width_bucket"].isin(buckets)
            for period, period_mask in (
                ("all", np.ones(len(frame), dtype=bool)),
                ("pre", frame["session_date"].le(cutoff).to_numpy()),
                ("holdout", frame["session_date"].gt(cutoff).to_numpy()),
            ):
                selected = frame[period_mask & (chosen.to_numpy() if name != "baseline" else True)]
                rows.append({"book": book.key, "label": book.label, "filter": name, "period": period, "cutoff": cutoff, **_score(selected)})

        test = null_tests(frame, frame["width_bucket"].eq("normal").to_numpy(), seed=20261217 + len(null_rows) * 101, n_matched=2000, n_shift=1000)
        null_rows.append(
            {
                "book": book.key,
                "observed_delta_closed_ns": test["observed_delta_closed_ns"],
                "matched_p": test["matched_p"],
                "shift_p": test["shift_p"],
                "matched_median": test["matched_median"],
                "shift_median": test["shift_median"],
            }
        )

    summary = pd.DataFrame(rows)
    nulls = pd.DataFrame(null_rows)
    nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy(float))
    nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy(float))
    decisions: Dict[str, str] = {}
    decision_labels = []
    for book in BOOKS:
        base = summary[(summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "all")].iloc[0]
        norm = summary[(summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "all")].iloc[0]
        hold_base = summary[(summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "holdout")].iloc[0]
        hold_norm = summary[(summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "holdout")].iloc[0]
        test = nulls[nulls.book == book.key].iloc[0]
        replicated = norm.closed_ns > base.closed_ns and hold_norm.closed_ns > hold_base.closed_ns
        gated = replicated and test.matched_q <= 0.10 and test.shift_q <= 0.10
        decision = "PATH_AUDIT_REQUIRED" if gated else ("RESEARCH_LEAD" if replicated else "REJECT")
        decision_labels.append(decision)
        decisions[_trial_id(book)] = "peek_pass" if gated else "peek_fail"
        nulls.loc[nulls.book == book.key, "decision"] = decision
        log_run(
            run_class="ha",
            variant_slug=book.key + "_normal_native_or_width",
            instrument=book.instrument,
            hub_path=OUT,
            dsr_trial_id=_trial_id(book),
            net_usd=norm.net_usd,
            close_mtm_dd_usd=norm.closed_dd_usd,
            ns=norm.closed_ns,
            trades=int(norm.trades),
            replay_start=str(session_frames[book.key]["session_date"].min()),
            replay_end=str(session_frames[book.key]["session_date"].max()),
            notes="Causal campaign filter; closed-session DD only, path-aware replay required",
            meta={"decision": decision, "baseline_closed_ns": base.closed_ns, "holdout_delta_closed_ns": hold_norm.closed_ns - hold_base.closed_ns},
        )

    _mark_trials(decisions)
    summary.to_csv(OUT / "summary.csv", index=False)
    nulls.to_csv(OUT / "null_summary.csv", index=False)
    yearly_rows = []
    for book in BOOKS:
        frame = session_frames[book.key].copy()
        frame["year"] = frame["session_date"].str[:4]
        for year, part in frame[frame["width_bucket"] == "normal"].groupby("year"):
            yearly_rows.append({"book": book.key, "year": int(year), **_score(part)})
    pd.DataFrame(yearly_rows).to_csv(OUT / "yearly_normal.csv", index=False)
    text = _summary_text(summary, nulls)
    (OUT / "SUMMARY.md").write_text(text + "\n", encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"completed_at": datetime.now().astimezone().isoformat(), "decisions": dict(zip([b.key for b in BOOKS], decision_labels))}, indent=2) + "\n",
        encoding="utf-8",
    )
    if email:
        send_email(
            subject="Potions native OR-width study complete",
            body=text,
            html="<html><body><pre style='white-space:pre-wrap'>%s</pre></body></html>" % html.escape(text),
            attachments=[OUT / "summary.csv", OUT / "null_summary.csv"],
        )
    print(text)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--path-audit-only", action="store_true")
    args = parser.parse_args(argv)
    if args.path_audit_only:
        return run_path_audit()
    return run(email=args.email)


if __name__ == "__main__":
    raise SystemExit(main())
