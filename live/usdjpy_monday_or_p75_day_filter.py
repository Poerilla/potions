"""USDJPY Monday OR filter: prior-day / pre-entry hourly and daily P75 candles.

Research only. Frozen Engine campaign tape. Causal P75Book on completed
hourly and daily bars. Same-day daily P75 is lookahead and is reported only
as an invalid diagnostic.

  python -m live.usdjpy_monday_or_p75_day_filter --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from .mtf_entry.p75 import P75Book
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "usdjpy_monday_or_p75_day_filter"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
DSR_ID = "TRL-USDJPY-MONDAY-OR-P75-DAY-20261223"
NY = "America/New_York"
JPY_USD = 110.0
REFRESH = pd.Timestamp("2024-01-01", tz=NY)
N_SHIFT = 999
SEED = 20261223

UNITS = (
    REPO
    / "live/state/monday_or_phase2/tuneup_broker/audits"
    / "usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/unit_fills.csv"
)
EQUITY = (
    REPO
    / "live/state/monday_or_phase2/tuneup_broker/audits"
    / "usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/equity_curve.csv"
)
HOURLY = REPO / "fx" / "usdjpy_1h.csv"
DAILY = REPO / "fx" / "usdjpy_daily.csv"

FILTERS = [
    "baseline",
    "prior_hourly_p75",
    "prior_daily_p75",
    "prior_hourly_or_daily_p75",
    "prior_hourly_and_daily_p75",
    "preentry_hourly_p75",
    "preentry_hourly_or_prior_daily_p75",
    "preentry_hourly_and_prior_daily_p75",
]


def _mark_dsr_complete() -> None:
    if not DSR.exists():
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if DSR_ID in line and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def _preflight() -> str:
    return """# USDJPY Monday OR P75 day-filter preflight

Research only. Frozen before results.

## Economic contract

- Book: USDJPY Monday OR `M2_S3_R1` skip Aug/Sep. Native Engine tape
  **$293,966 / −$27,726 / N/S 10.60**. USDJPY is the best Monday OR instrument
  in the locked Phase 2 board (EURUSD 1.79, GBPUSD 1.60, XAUUSD 3.37).
- Overlay: keep a frozen campaign only if the causal P75 day condition is true
  at that campaign's entry. No resize, no new entries.
- Primary metric: closed-path campaign net and closed-path N/S.
- Lift rule, frozen before peek: filtered net **and** closed-path N/S must both
  strictly beat the unfiltered baseline. Refresh is reported separately from
  2024-01-01. A full-sample lift with negative refresh is a risk-throttle lead.

## Data contract

- Campaigns: `unit_fills.csv` grouped by `trade_id`. JPY P&L / 110.
- Hourly bars: `fx/usdjpy_1h.csv`, left-labeled UTC, complete at label+1h.
- Daily bars: `fx/usdjpy_daily.csv`, NY session date, complete at next session.
- P75 candle: `P75Book` `new_range` after the completed bar. Threshold uses
  only prior completed SuperTrend legs.

## Dependency timeline

```text
hourly bar complete -> P75Book update -> available at hour close
daily bar complete -> P75Book update -> available next session
campaign entry_ts -> keep/skip decision uses only flags available at entry
```

Same-day daily P75 is unknown at Tuesday-Friday entries and is not a live gate.

## Filters

- `prior_hourly_p75`: prior NY day had at least one completed hourly P75 candle
- `prior_daily_p75`: prior completed daily bar was a P75 candle
- `prior_hourly_or_daily_p75` / `prior_hourly_and_daily_p75`
- `preentry_hourly_p75`: entry NY day had a completed hourly P75 strictly before entry
- `preentry_hourly_or_prior_daily_p75` / `preentry_hourly_and_prior_daily_p75`

## Validation

Baseline first. Then each frozen filter. Refresh 2024-01-01. Circular day-shift
null, 999 draws, seed 20261223. No promotion from this overlay alone.
"""


def _p75_flags(frame: pd.DataFrame) -> pd.DataFrame:
    book = P75Book()
    rows = []
    for rec in frame.itertuples(index=False):
        out = book.update(float(rec.high), float(rec.low), float(rec.close))
        rows.append(bool(out["new_range"]))
    tagged = frame.copy()
    tagged["p75"] = rows
    return tagged


def _load_hourly() -> pd.DataFrame:
    raw = pd.read_csv(HOURLY)
    ts = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    frame = pd.DataFrame(
        {
            "ts": ts,
            "complete": ts + pd.Timedelta(hours=1),
            "high": pd.to_numeric(raw["high"], errors="coerce"),
            "low": pd.to_numeric(raw["low"], errors="coerce"),
            "close": pd.to_numeric(raw["close"], errors="coerce"),
        }
    ).dropna()
    frame = frame.sort_values("ts").drop_duplicates("ts", keep="last")
    frame = _p75_flags(frame)
    frame["day"] = frame["ts"].dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    return frame.reset_index(drop=True)


def _load_daily() -> pd.DataFrame:
    raw = pd.read_csv(DAILY)
    day = pd.to_datetime(raw["date"], errors="coerce")
    frame = pd.DataFrame(
        {
            "day": day,
            "high": pd.to_numeric(raw["high"], errors="coerce"),
            "low": pd.to_numeric(raw["low"], errors="coerce"),
            "close": pd.to_numeric(raw["close"], errors="coerce"),
        }
    ).dropna()
    frame = frame.sort_values("day").drop_duplicates("day", keep="last")
    frame = _p75_flags(frame)
    return frame.reset_index(drop=True)


def _campaigns() -> pd.DataFrame:
    raw = pd.read_csv(UNITS)
    raw["entry_ts"] = pd.to_datetime(raw["entry_ts"], utc=True).dt.tz_convert(NY)
    raw["exit_ts"] = pd.to_datetime(raw["exit_ts"], utc=True).dt.tz_convert(NY)
    raw["usd"] = pd.to_numeric(raw["usd"], errors="coerce") / JPY_USD
    camp = (
        raw.groupby("trade_id", sort=False)
        .agg(
            entry_ts=("entry_ts", "min"),
            exit_ts=("exit_ts", "max"),
            net_usd=("usd", "sum"),
            units=("unit_id", "count"),
            direction=("direction", "first"),
        )
        .reset_index()
    )
    camp["entry_day"] = camp["entry_ts"].dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    camp["win"] = camp["net_usd"] > 0
    return camp.sort_values(["entry_ts", "trade_id"]).reset_index(drop=True)


def _prior_day_map(days: pd.Series) -> Dict[pd.Timestamp, Optional[pd.Timestamp]]:
    ordered = sorted(pd.Timestamp(x) for x in days.dropna().unique())
    out: Dict[pd.Timestamp, Optional[pd.Timestamp]] = {}
    prev = None
    for day in ordered:
        out[day] = prev
        prev = day
    return out


def _tag(camp: pd.DataFrame, hourly: pd.DataFrame, daily: pd.DataFrame) -> pd.DataFrame:
    hourly_days = set(hourly.loc[hourly["p75"], "day"])
    daily_days = set(daily.loc[daily["p75"], "day"])
    prior = _prior_day_map(pd.concat([hourly["day"], daily["day"], camp["entry_day"]], ignore_index=True))
    hourly_p75 = hourly.loc[hourly["p75"], ["complete"]].sort_values("complete")
    completes = pd.DatetimeIndex(hourly_p75["complete"]).tz_convert("UTC")
    complete_ns = completes.asi8
    rows = []
    for rec in camp.itertuples(index=False):
        prev = prior.get(pd.Timestamp(rec.entry_day))
        prior_h = bool(prev is not None and prev in hourly_days)
        prior_d = bool(prev is not None and prev in daily_days)
        # Hour complete strictly before entry.
        pre = False
        if len(complete_ns):
            entry_utc = rec.entry_ts.tz_convert("UTC")
            idx = int(np.searchsorted(complete_ns, entry_utc.value, side="left"))
            if idx > 0:
                last = completes[idx - 1].tz_convert(NY)
                pre = last.tz_localize(None).normalize() == pd.Timestamp(rec.entry_day) and last < rec.entry_ts
        same_h = pd.Timestamp(rec.entry_day) in hourly_days
        same_d = pd.Timestamp(rec.entry_day) in daily_days
        rows.append(
            {
                "prior_hourly_p75": prior_h,
                "prior_daily_p75": prior_d,
                "prior_hourly_or_daily_p75": prior_h or prior_d,
                "prior_hourly_and_daily_p75": prior_h and prior_d,
                "preentry_hourly_p75": pre,
                "preentry_hourly_or_prior_daily_p75": pre or prior_d,
                "preentry_hourly_and_prior_daily_p75": pre and prior_d,
                "lookahead_same_day_hourly_p75": same_h,
                "lookahead_same_day_daily_p75": same_d,
            }
        )
    tagged = pd.concat([camp.reset_index(drop=True), pd.DataFrame(rows)], axis=1)
    return tagged


def _closed_metrics(camp: pd.DataFrame) -> Dict[str, float]:
    if camp.empty:
        return {
            "n": 0,
            "wins": 0,
            "wr": 0.0,
            "net_usd": 0.0,
            "avg_usd": 0.0,
            "stress_dd_usd": 0.0,
            "ns": 0.0,
            "refresh_n": 0,
            "refresh_net_usd": 0.0,
        }
    ordered = camp.sort_values(["exit_ts", "trade_id"])
    equity = ordered["net_usd"].cumsum()
    peak = equity.cummax()
    dd = float((equity - peak).min()) if len(equity) else 0.0
    net = float(camp["net_usd"].sum())
    refresh = camp[camp["entry_ts"] >= REFRESH]
    return {
        "n": int(len(camp)),
        "wins": int(camp["win"].sum()),
        "wr": float(camp["win"].mean()),
        "net_usd": net,
        "avg_usd": float(camp["net_usd"].mean()),
        "stress_dd_usd": dd,
        "ns": (net / abs(dd)) if dd else 0.0,
        "refresh_n": int(len(refresh)),
        "refresh_net_usd": float(refresh["net_usd"].sum()) if len(refresh) else 0.0,
        "refresh_wr": float(refresh["win"].mean()) if len(refresh) else 0.0,
    }


def _shift_null(camp: pd.DataFrame, flag: str, observed_delta_ns: float) -> Dict[str, float]:
    days = sorted(camp["entry_day"].unique())
    day_flag = camp.groupby("entry_day")[flag].max()
    flags = np.array([bool(day_flag.get(day, False)) for day in days])
    rng = np.random.default_rng(SEED)
    base = _closed_metrics(camp)
    beat = 0
    deltas = []
    day_index = {day: i for i, day in enumerate(days)}
    camp_day_idx = camp["entry_day"].map(day_index).to_numpy()
    for _ in range(N_SHIFT):
        shift = int(rng.integers(1, len(days)))
        rolled = np.roll(flags, shift)
        keep = rolled[camp_day_idx]
        met = _closed_metrics(camp.loc[keep])
        delta = met["ns"] - base["ns"]
        deltas.append(delta)
        if delta >= observed_delta_ns:
            beat += 1
    arr = np.array(deltas, dtype=float)
    return {
        "n_shift": N_SHIFT,
        "p_ge": (beat + 1) / (N_SHIFT + 1),
        "null_median_delta_ns": float(np.median(arr)),
        "observed_delta_ns": float(observed_delta_ns),
    }


def _native_baseline() -> Dict[str, float]:
    raw = pd.read_csv(EQUITY, usecols=["close_equity_points", "intrabar_stress_points"])
    close = pd.to_numeric(raw["close_equity_points"], errors="coerce") * 100000.0 / JPY_USD
    stress = pd.to_numeric(raw["intrabar_stress_points"], errors="coerce") * 100000.0 / JPY_USD
    net = float(close.iloc[-1] - close.iloc[0])
    peak = close.cummax()
    dd = float((stress - peak).min())
    return {"net_usd": net, "stress_dd_usd": dd, "ns": net / abs(dd) if dd else 0.0}


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "PREFLIGHT.md").write_text(_preflight(), encoding="utf-8")
    rid = begin_run(
        run_class="ha",
        variant_slug="usdjpy_monday_or_p75_day_filter",
        instrument="USDJPY",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR_ID,
        notes="USDJPY Monday OR hourly/daily P75 day-filter overlay on frozen campaigns",
    )
    try:
        hourly = _load_hourly()
        daily = _load_daily()
        camp = _tag(_campaigns(), hourly, daily)
        camp.to_csv(HUB / "campaigns.csv", index=False)
        native = _native_baseline()
        rows = []
        nulls = {}
        base = _closed_metrics(camp)
        for name in FILTERS:
            subset = camp if name == "baseline" else camp[camp[name]]
            met = _closed_metrics(subset)
            lift = bool(name != "baseline" and met["net_usd"] > base["net_usd"] and met["ns"] > base["ns"])
            row = {"filter": name, **met, "lift": lift, "keep_frac": met["n"] / base["n"] if base["n"] else 0.0}
            rows.append(row)
            if name != "baseline":
                nulls[name] = _shift_null(camp, name, met["ns"] - base["ns"])
            print(
                "%s n=%d wr=%.3f net=%.0f dd=%.0f ns=%.2f refresh=%.0f lift=%s"
                % (name, met["n"], met["wr"], met["net_usd"], met["stress_dd_usd"], met["ns"], met["refresh_net_usd"], lift),
                flush=True,
            )
        board = pd.DataFrame(rows)
        board.to_csv(HUB / "board.csv", index=False)
        (HUB / "nulls.json").write_text(json.dumps(nulls, indent=2) + "\n", encoding="utf-8")
        lookahead = {
            "same_day_hourly_p75": _closed_metrics(camp[camp["lookahead_same_day_hourly_p75"]]),
            "same_day_daily_p75": _closed_metrics(camp[camp["lookahead_same_day_daily_p75"]]),
            "hourly_p75_days": int(hourly["p75"].sum()),
            "daily_p75_days": int(daily["p75"].sum()),
        }
        (HUB / "lookahead_diagnostic.json").write_text(json.dumps(lookahead, indent=2, default=str) + "\n", encoding="utf-8")
        lines = [
            "# USDJPY Monday OR P75 day filter",
            "",
            "Research only. Frozen USDJPY Monday OR `M2_S3_R1` skip Aug/Sep campaigns.",
            "USDJPY is the best locked Monday OR book: Engine **$%s / $%s / N/S %.2f**."
            % (format(native["net_usd"], ",.0f"), format(native["stress_dd_usd"], ",.0f"), native["ns"]),
            "Closed-path metrics below are campaign overlays, not a new Engine replay.",
            "P75 candle = causal `P75Book` new range on a completed hourly or daily bar.",
            "Lift rule: filtered closed net and closed N/S both strictly beat baseline.",
            "Refresh starts 2024-01-01. Same-day daily P75 is lookahead and is not a gate.",
            "DSR `%s`." % DSR_ID,
            "",
            "| Filter | N | Keep | WR | Net | Closed DD | Closed N/S | Refresh N | Refresh net | Lift | Shift p |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
        ]
        for rec in board.itertuples(index=False):
            p = "" if rec.filter == "baseline" else "%.3f" % nulls[rec.filter]["p_ge"]
            lines.append(
                "| %s | %d | %.1f%% | %.1f%% | $%s | $%s | %.2f | %d | $%s | %s | %s |"
                % (
                    rec.filter,
                    rec.n,
                    100.0 * rec.keep_frac,
                    100.0 * rec.wr,
                    format(rec.net_usd, ",.0f"),
                    format(rec.stress_dd_usd, ",.0f"),
                    rec.ns,
                    rec.refresh_n,
                    format(rec.refresh_net_usd, ",.0f"),
                    "yes" if rec.lift else ("baseline" if rec.filter == "baseline" else "no"),
                    p,
                )
            )
        lines += [
            "",
            "## Lookahead diagnostic, not tradable",
            "",
            "Same-day hourly P75 campaigns: n=%d net $%s closed N/S %.2f."
            % (
                lookahead["same_day_hourly_p75"]["n"],
                format(lookahead["same_day_hourly_p75"]["net_usd"], ",.0f"),
                lookahead["same_day_hourly_p75"]["ns"],
            ),
            "Same-day daily P75 campaigns: n=%d net $%s closed N/S %.2f."
            % (
                lookahead["same_day_daily_p75"]["n"],
                format(lookahead["same_day_daily_p75"]["net_usd"], ",.0f"),
                lookahead["same_day_daily_p75"]["ns"],
            ),
            "",
            "Hourly P75 candles: %d. Daily P75 candles: %d."
            % (lookahead["hourly_p75_days"], lookahead["daily_p75_days"]),
            "",
            "## Stance",
            "",
            "Research only. No demo change. A closed-path lift still needs an Engine",
            "replay, refresh survival, and a shift-null pass before any sit-out.",
            "",
            "Hub: `%s`" % HUB,
            "",
        ]
        text = "\n".join(lines)
        (HUB / "SUMMARY.md").write_text(text, encoding="utf-8")
        (HUB / "EMAIL.txt").write_text(text, encoding="utf-8")
        best = board[board["filter"] != "baseline"].sort_values(["lift", "ns", "net_usd"], ascending=False).iloc[0]
        complete_run(
            rid,
            net_usd=float(best["net_usd"]),
            stress_dd_usd=float(best["stress_dd_usd"]),
            ns=float(best["ns"]),
            trades=int(best["n"]),
            notes="best closed overlay %s lift=%s" % (best["filter"], bool(best["lift"])),
            meta={"native": native, "baseline_closed": base, "best": best.to_dict()},
        )
        _mark_dsr_complete()
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"complete": True, "ts": datetime.now(timezone.utc).isoformat(), "best": best["filter"]}, indent=2)
            + "\n",
            encoding="utf-8",
        )
        (HUB / "run_manifest.json").write_text(
            json.dumps(
                {
                    "book": "usdjpy_m2_s3_r1_skip_augsep",
                    "filters": FILTERS,
                    "refresh": "2024-01-01",
                    "lift_rule": "filtered closed net and closed N/S both strictly beat baseline",
                    "dsr": DSR_ID,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if email:
            send_email(subject="potions: USDJPY Monday OR P75 day-filter check complete", body=text)
        print(text)
        return {"board": board, "native": native, "nulls": nulls}
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-1500:])
        if email:
            send_email(subject="potions: USDJPY Monday OR P75 day-filter check CRASH", body=traceback.format_exc())
        raise


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    run(email=args.email)


if __name__ == "__main__":
    main()
