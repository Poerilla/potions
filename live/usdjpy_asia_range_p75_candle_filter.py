"""USDJPY Asia-range filter: 1 or 2 causal P75 candles in the completed Asia window.

Research only. Frozen Engine campaign tapes. P75 candle = P75Book new_range on a
completed hourly or 1m bar inside [D-1 19:00, D 03:00) America/New_York.

  python -m live.usdjpy_asia_range_p75_candle_filter --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from .mtf_entry.p75 import P75Book
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "usdjpy_asia_range_p75_candle_filter"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
DSR_ID = "TRL-USDJPY-ASIA-P75-CANDLE-20261225"
NY = "America/New_York"
JPY_USD = 110.0
SEED = 20261225
N_NULL = 999
REFRESH_YEAR = 2021
ASIA_START = time(19, 0)
ASIA_END = time(3, 0)

HOURLY = REPO / "fx" / "usdjpy_1h.csv"
MINUTE = REPO / "fx" / "usdjpy_1m.csv"

BOOKS = {
    "unfiltered": REPO
    / "live/state/fx_v2b_asia_range_london_usdjpy_sizing/states"
    / "usdjpy_v2b_asia_range_london_S_3_1_3/unit_trades.csv",
    "january_only": REPO
    / "live/state/fx_v2b_asia_range_london_usdjpy_filters/states"
    / "usdjpy_v2b_asia_range_london_S_3_1_3_jan/unit_trades.csv",
    "combined": REPO
    / "live/state/fx_v2b_asia_range_london_usdjpy_filters/states"
    / "usdjpy_v2b_asia_range_london_S_3_1_3_flt/unit_trades.csv",
}

FILTERS = (
    "baseline",
    "hourly_1or2",
    "hourly_ge1",
    "hourly_eq1",
    "hourly_eq2",
    "m1_1or2",
    "m1_ge1",
)


def _mark_dsr(status: str) -> None:
    if not DSR.exists():
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def _p75_flags(frame: pd.DataFrame) -> pd.DataFrame:
    book = P75Book()
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    flags = np.empty(len(frame), dtype=bool)
    update = book.update
    n = len(frame)
    for i in range(n):
        flags[i] = bool(update(high[i], low[i], close[i])["new_range"])
        if i and i % 1000000 == 0:
            print("p75 bars %d/%d" % (i, n), flush=True)
    tagged = frame.copy()
    tagged["p75"] = flags
    return tagged


def _asia_session(ts_ny: pd.Series, bar_minutes: int) -> pd.Series:
    """London session date if the bar sits in that session's Asia window."""
    local = ts_ny.dt.tz_convert(NY)
    hour = local.dt.hour
    day = local.dt.tz_localize(None).dt.normalize()
    complete = local + pd.Timedelta(minutes=bar_minutes)
    session = pd.Series(pd.NaT, index=local.index, dtype="datetime64[ns]")
    evening = hour >= 19
    morning = hour < 3
    session.loc[evening] = day.loc[evening] + pd.Timedelta(days=1)
    session.loc[morning] = day.loc[morning]
    session_open = (session + pd.Timedelta(hours=3)).dt.tz_localize(NY)
    known = session.notna() & (complete <= session_open)
    session.loc[~known] = pd.NaT
    return session


def _load_bars(path: Path, bar_minutes: int) -> pd.DataFrame:
    raw = pd.read_csv(path, usecols=["ts_event", "high", "low", "close"])
    ts = pd.to_datetime(raw["ts_event"], utc=True)
    frame = pd.DataFrame(
        {
            "ts": ts,
            "high": pd.to_numeric(raw["high"], errors="coerce"),
            "low": pd.to_numeric(raw["low"], errors="coerce"),
            "close": pd.to_numeric(raw["close"], errors="coerce"),
        }
    ).dropna()
    frame = frame.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    frame = _p75_flags(frame)
    frame["session"] = _asia_session(frame["ts"], bar_minutes)
    return frame


def _session_counts(frame: pd.DataFrame, prefix: str) -> pd.DataFrame:
    asia = frame.loc[frame["session"].notna(), ["session", "p75"]].copy()
    grouped = asia.groupby("session", as_index=False).agg(
        bars=("p75", "size"),
        p75_n=("p75", "sum"),
    )
    grouped = grouped.rename(columns={"bars": "%s_bars" % prefix, "p75_n": "%s_p75_n" % prefix})
    grouped["session"] = pd.to_datetime(grouped["session"])
    return grouped


def _campaigns(path: Path) -> pd.DataFrame:
    raw = pd.read_csv(path)
    raw["entry_ts"] = pd.to_datetime(raw["entry_ts"], utc=True).dt.tz_convert(NY)
    raw["exit_ts"] = pd.to_datetime(raw["exit_ts"], utc=True).dt.tz_convert(NY)
    raw["net_usd"] = pd.to_numeric(raw["net_usd"], errors="coerce") / JPY_USD
    camp = (
        raw.groupby("trade_id", sort=False)
        .agg(
            entry_ts=("entry_ts", "min"),
            exit_ts=("exit_ts", "max"),
            net_usd=("net_usd", "sum"),
            direction=("direction", "first"),
        )
        .reset_index()
    )
    camp["session"] = camp["entry_ts"].dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    camp["year"] = camp["session"].dt.year
    camp["month"] = camp["session"].dt.month
    camp["win"] = camp["net_usd"] > 0
    return camp.sort_values(["entry_ts", "trade_id"]).reset_index(drop=True)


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
            "refresh_ns": 0.0,
        }
    ordered = camp.sort_values(["exit_ts", "trade_id"])
    equity = ordered["net_usd"].cumsum()
    peak = equity.cummax()
    dd = float((equity - peak).min()) if len(equity) else 0.0
    net = float(camp["net_usd"].sum())
    refresh = camp[camp["year"] > REFRESH_YEAR]
    if refresh.empty:
        refresh_dd = 0.0
        refresh_ns = 0.0
        refresh_net = 0.0
    else:
        r_ord = refresh.sort_values(["exit_ts", "trade_id"])
        r_eq = r_ord["net_usd"].cumsum()
        refresh_dd = float((r_eq - r_eq.cummax()).min())
        refresh_net = float(refresh["net_usd"].sum())
        refresh_ns = (refresh_net / abs(refresh_dd)) if refresh_dd else 0.0
    return {
        "n": int(len(camp)),
        "wins": int(camp["win"].sum()),
        "wr": float(camp["win"].mean()),
        "net_usd": net,
        "avg_usd": float(camp["net_usd"].mean()),
        "stress_dd_usd": dd,
        "ns": (net / abs(dd)) if dd else 0.0,
        "refresh_n": int(len(refresh)),
        "refresh_net_usd": refresh_net,
        "refresh_ns": refresh_ns,
    }


def _keep_mask(camp: pd.DataFrame, name: str) -> pd.Series:
    if name == "baseline":
        return pd.Series(True, index=camp.index)
    if name == "hourly_1or2":
        return camp["hourly_p75_n"].isin([1, 2])
    if name == "hourly_ge1":
        return camp["hourly_p75_n"] >= 1
    if name == "hourly_eq1":
        return camp["hourly_p75_n"] == 1
    if name == "hourly_eq2":
        return camp["hourly_p75_n"] == 2
    if name == "m1_1or2":
        return camp["m1_p75_n"].isin([1, 2])
    if name == "m1_ge1":
        return camp["m1_p75_n"] >= 1
    raise KeyError(name)


def _nulls(camp: pd.DataFrame, keep: pd.Series, observed_delta_ns: float) -> Dict[str, float]:
    sessions = camp["session"]
    uniq = pd.Index(sorted(sessions.unique()))
    session_keep = (
        pd.DataFrame({"session": sessions, "keep": keep.to_numpy()})
        .groupby("session")["keep"]
        .max()
    )
    flags = np.array([bool(session_keep.get(day, False)) for day in uniq])
    day_index = {day: i for i, day in enumerate(uniq)}
    idx = sessions.map(day_index).to_numpy()
    ym = camp["session"].dt.strftime("%Y-%m").to_numpy()
    base = _closed_metrics(camp)
    rng = np.random.default_rng(SEED)

    shift_beat = 0
    shift_deltas = []
    for _ in range(N_NULL):
        rolled = np.roll(flags, int(rng.integers(1, len(uniq))))
        met = _closed_metrics(camp.loc[rolled[idx]])
        delta = met["ns"] - base["ns"]
        shift_deltas.append(delta)
        if delta >= observed_delta_ns:
            shift_beat += 1

    matched_beat = 0
    matched_deltas = []
    groups = []
    for key in sorted(set(ym)):
        ids = np.flatnonzero(ym == key)
        groups.append((ids, int(keep.to_numpy()[ids].sum())))
    keep_arr = keep.to_numpy()
    for _ in range(N_NULL):
        mask = np.zeros(len(camp), dtype=bool)
        for ids, n_keep in groups:
            if n_keep:
                mask[rng.choice(ids, n_keep, replace=False)] = True
        met = _closed_metrics(camp.loc[mask])
        delta = met["ns"] - base["ns"]
        matched_deltas.append(delta)
        if delta >= observed_delta_ns:
            matched_beat += 1
    return {
        "n_null": N_NULL,
        "observed_delta_ns": float(observed_delta_ns),
        "shift_p": (shift_beat + 1) / (N_NULL + 1),
        "shift_median_delta_ns": float(np.median(shift_deltas)),
        "matched_p": (matched_beat + 1) / (N_NULL + 1),
        "matched_median_delta_ns": float(np.median(matched_deltas)),
        "keep_n": int(keep_arr.sum()),
    }


def _tag_book(camp: pd.DataFrame, hourly: pd.DataFrame, minute: pd.DataFrame) -> pd.DataFrame:
    out = camp.merge(hourly, on="session", how="left").merge(minute, on="session", how="left")
    out["hourly_p75_n"] = out["hourly_p75_n"].fillna(0).astype(int)
    out["m1_p75_n"] = out["m1_p75_n"].fillna(0).astype(int)
    out["hourly_bars"] = out["hourly_bars"].fillna(0).astype(int)
    out["m1_bars"] = out["m1_bars"].fillna(0).astype(int)
    return out


def _fmt_money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return "%s$%s" % (sign, format(abs(value), ",.0f"))


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="ha",
        variant_slug="usdjpy_asia_range_p75_candle_filter",
        instrument="USDJPY",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR_ID,
        notes="Asia-window hourly/1m P75 candle keep-filter on frozen S_3_1_3 tapes",
    )
    try:
        print("loading hourly P75", flush=True)
        hourly_bars = _load_bars(HOURLY, 60)
        hourly_counts = _session_counts(hourly_bars, "hourly")
        print("loading 1m P75", flush=True)
        minute_bars = _load_bars(MINUTE, 1)
        minute_counts = _session_counts(minute_bars, "m1")
        hourly_counts.to_csv(HUB / "hourly_asia_p75_counts.csv", index=False)
        minute_counts.to_csv(HUB / "m1_asia_p75_counts.csv", index=False)

        slices = []
        board_rows = []
        null_rows = {}
        count_rows = []
        for book, path in BOOKS.items():
            camp = _tag_book(_campaigns(path), hourly_counts, minute_counts)
            camp.to_csv(HUB / ("%s_campaigns.csv" % book), index=False)
            slices.append((book, camp))
            if book == "unfiltered":
                jan = camp[camp["month"] == 1].copy()
                jan.to_csv(HUB / "january_campaigns.csv", index=False)
                slices.append(("january_campaigns", jan))
            count_rows.append(
                {
                    "book": book,
                    "n": int(len(camp)),
                    "hourly_p75_mean": float(camp["hourly_p75_n"].mean()),
                    "hourly_1or2": int(camp["hourly_p75_n"].isin([1, 2]).sum()),
                    "hourly_ge1": int((camp["hourly_p75_n"] >= 1).sum()),
                    "m1_p75_mean": float(camp["m1_p75_n"].mean()),
                    "m1_1or2": int(camp["m1_p75_n"].isin([1, 2]).sum()),
                    "m1_ge1": int((camp["m1_p75_n"] >= 1).sum()),
                    "missing_hourly_asia": int((camp["hourly_bars"] == 0).sum()),
                    "missing_m1_asia": int((camp["m1_bars"] == 0).sum()),
                }
            )

        for book, camp in slices:
            base = _closed_metrics(camp)
            for name in FILTERS:
                keep = _keep_mask(camp, name)
                subset = camp.loc[keep]
                met = _closed_metrics(subset)
                lift = bool(
                    name != "baseline"
                    and met["n"] > 0
                    and met["net_usd"] > base["net_usd"]
                    and met["ns"] > base["ns"]
                )
                row = {
                    "book": book,
                    "filter": name,
                    **met,
                    "lift": lift,
                    "keep_frac": (met["n"] / base["n"]) if base["n"] else 0.0,
                }
                board_rows.append(row)
                print(
                    "%s %s n=%d net=%.0f dd=%.0f ns=%.2f refresh=%.0f lift=%s"
                    % (book, name, met["n"], met["net_usd"], met["stress_dd_usd"], met["ns"], met["refresh_net_usd"], lift),
                    flush=True,
                )
                if name == "hourly_1or2":
                    null_rows["%s:%s" % (book, name)] = _nulls(camp, keep, met["ns"] - base["ns"])

        board = pd.DataFrame(board_rows)
        board.to_csv(HUB / "board.csv", index=False)
        counts = pd.DataFrame(count_rows)
        counts.to_csv(HUB / "count_summary.csv", index=False)
        (HUB / "nulls.json").write_text(json.dumps(null_rows, indent=2) + "\n", encoding="utf-8")

        primary = board[(board["filter"] == "hourly_1or2")]
        any_lift = bool(primary["lift"].any())
        stance = (
            "Primary hourly 1-or-2 P75 keep-filter lifts at least one frozen book."
            if any_lift
            else "Reject the sit-in. No frozen book beats its baseline on both closed net and closed N/S under the primary hourly 1-or-2 P75 rule."
        )

        lines = [
            "# USDJPY Asia-range P75-candle filter",
            "",
            "Research only. Frozen `S_3_1_3` Engine campaign tapes.",
            "P75 candle = causal `P75Book` new range on a completed hourly or 1m bar.",
            "Primary filter: Asia window `[D-1 19:00, D 03:00)` contains 1 or 2 hourly P75 candles.",
            "Lift rule: filtered closed net and closed N/S both strictly beat that book's baseline.",
            "Refresh: years after 2021. Closed-path metrics, JPY/110. Not a new broker replay.",
            "DSR `%s`." % DSR_ID,
            "",
            "## Count coverage",
            "",
            "| Book | N | Hourly P75 mean | Hourly 1or2 | Hourly >=1 | 1m P75 mean | 1m 1or2 | 1m >=1 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for rec in counts.itertuples(index=False):
            lines.append(
                "| %s | %d | %.2f | %d | %d | %.2f | %d | %d |"
                % (rec.book, rec.n, rec.hourly_p75_mean, rec.hourly_1or2, rec.hourly_ge1, rec.m1_p75_mean, rec.m1_1or2, rec.m1_ge1)
            )
        lines.extend(
            [
                "",
                "## Scorecard",
                "",
                "| Book | Filter | N | Keep | WR | Net | Closed DD | Closed N/S | Refresh N | Refresh net | Refresh N/S | Lift |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
            ]
        )
        for rec in board.itertuples(index=False):
            lines.append(
                "| %s | %s | %d | %.1f%% | %.1f%% | %s | %s | %.2f | %d | %s | %.2f | %s |"
                % (
                    rec.book,
                    rec.filter,
                    rec.n,
                    100.0 * rec.keep_frac,
                    100.0 * rec.wr,
                    _fmt_money(rec.net_usd),
                    _fmt_money(rec.stress_dd_usd),
                    rec.ns,
                    rec.refresh_n,
                    _fmt_money(rec.refresh_net_usd),
                    rec.refresh_ns,
                    "yes" if rec.lift else ("baseline" if rec.filter == "baseline" else "no"),
                )
            )
        lines.extend(["", "## Primary nulls", ""])
        lines.append("| Book | Observed ΔN/S | Shift p | Matched p |")
        lines.append("|---|---:|---:|---:|")
        for key, payload in null_rows.items():
            lines.append(
                "| %s | %.2f | %.3f | %.3f |"
                % (key, payload["observed_delta_ns"], payload["shift_p"], payload["matched_p"])
            )
        lines.extend(
            [
                "",
                "## Stance",
                "",
                stance,
                "Research only. No demo, daemon, or funding change.",
                "",
                "Hub: `%s`" % HUB,
            ]
        )
        summary = "\n".join(lines) + "\n"
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
        email_body = summary
        (HUB / "EMAIL.txt").write_text(email_body, encoding="utf-8")

        primary_combined = board[(board["book"] == "combined") & (board["filter"] == "hourly_1or2")].iloc[0]
        complete_run(
            rid,
            net_usd=float(primary_combined["net_usd"]),
            stress_dd_usd=float(primary_combined["stress_dd_usd"]),
            close_mtm_dd_usd=float(primary_combined["stress_dd_usd"]),
            ns=float(primary_combined["ns"]),
            trades=int(primary_combined["n"]),
            notes=stance,
            meta={"primary_filter": "hourly_1or2", "any_primary_lift": any_lift},
        )
        _mark_dsr("peek_complete")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"complete": True, "dsr_trial_id": DSR_ID, "stance": stance}, indent=2) + "\n",
            encoding="utf-8",
        )
        if email:
            send_email(
                subject="potions: USDJPY Asia-range P75-candle filter complete",
                body=email_body,
            )
        return {"stance": stance, "any_lift": any_lift}
    except Exception:
        fail_run(rid, notes=traceback.format_exc())
        (HUB / "EMAIL.txt").write_text(traceback.format_exc(), encoding="utf-8")
        if email:
            send_email(
                subject="potions: USDJPY Asia-range P75-candle filter FAILED",
                body=traceback.format_exc(),
            )
        raise


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    run(email=args.email)


if __name__ == "__main__":
    main()
