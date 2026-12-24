"""MNQ v2b 1m P75-open session filter on causal Engine books.

Filter (known at 09:45, before any v2b entry): keep a complete 09:30-09:44
opening-range session only when at least one opening 1-minute candle is a
causal 1m P75 range bar.

  python -m live.mnq_v2b_p75_open_filter --email
"""

from __future__ import annotations

import argparse
import csv
import json
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .mnq_v2b_plain_or_width_filter import _bh, null_tests
from .mtf_entry.p75 import P75Book
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mnq_v2b_p75_open_filter"
RAW = REPO / "mnq" / "raw" / "mnq_1m_20210304_20261124.csv"
SELECTIONS = REPO / "live" / "state" / "v2b_fixed_cross_market_or_width" / "tapes" / "mnq_contract_selections.csv"
NY = "America/New_York"
CUTOFF = "2026-03-06"
TICK = 0.25
POINT_VALUE = 2.0
FEE = 1.50
DSR_ID = "TRL-MNQ-V2B-P75OPEN-20261223"
SEED = 20261223
N_CHARTS = 30

BOOKS = (
    {
        "id": "prior_opposed_S_1_1_3",
        "role": "primary",
        "label": "MNQ prior-opposed resting-limit S_1_1_3",
        "state": REPO
        / "live/state/v2b_fixed_cross_market_or_width/prior_runs/mnq_s_1_1_3/states/mnq_v2b_fixed_prior_opposed_s_1_1_3",
    },
    {
        "id": "plain_S_1_0_0",
        "role": "analog",
        "label": "MNQ plain S_1_0_0 TP1-only",
        "state": REPO
        / "live/state/mnq_v2b_plain_ablation_review/states/tp1_preopen_market1600_stop_after_tp1",
    },
    {
        "id": "plain_S_0_1_0",
        "role": "analog",
        "label": "MNQ plain S_0_1_0 TP2-only",
        "state": REPO
        / "live/state/mnq_v2b_plain_ablation_review/states/tp2_preopen_market1600_reverse",
    },
    {
        "id": "plain_S_1_1_0",
        "role": "analog",
        "label": "MNQ plain S_1_1_0",
        "state": REPO
        / "live/state/prior_opposed_causal_deep_check/plain_v2b_1_1_0_hp_overlay_broker_validate/states/mnq_S_1_1_0_baseline",
    },
)


def append_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    rows = path.read_text(encoding="utf-8").splitlines()
    if any(line.startswith(DSR_ID + ",") for line in rows):
        return
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        writer.writerow(
            {
                "trial_id": DSR_ID,
                "ts": datetime.now(timezone.utc).isoformat(),
                "family": "v2b_p75_open_filter",
                "instrument": "MNQ",
                "hypothesis": (
                    "Keeping only complete-OR MNQ sessions with at least one 09:30-09:44 "
                    "causal 1m P75 candle lifts prior-opposed S_1_1_3 and plain S_1_0_0/"
                    "S_0_1_0/S_1_1_0 net and MTM N/S; refresh after 2026-03-06 reported separately"
                ),
                "status": "peek_pending",
            }
        )


def mark_dsr(status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and "peek_pending" in line:
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def write_preflight() -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    text = """# MNQ v2b P75-open filter preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Family: MNQ v2b session sit-out.
- Primary book: prior-opposed resting-limit `S_1_1_3`.
- Analog books: repaired plain `S_1_0_0` and `S_0_1_0`, plus plain `S_1_1_0` baseline.
- Filter: keep a complete 15-bar 09:30-09:44 OR session only if at least one opening 1-minute candle is a causal 1m P75 range bar.
- Gate is known at 09:45 and drops the whole session before either OCO side can fill.
- Lift rule, frozen before peek: P75-open net and MTM N/S must both strictly beat the unfiltered book.
- Refresh: sessions after 2026-03-06 reported separately. Positive history with a negative refresh is not a promotion.

## Data contract

- Source: `mnq/raw/mnq_1m_20210304_20261124.csv`.
- Contract: pre-open volume from prior Globex open through 09:29:59 ET.
- Overnight P75 warmup uses the previous session's already-known selected contract; RTH uses that day's pre-open contract.
- Tick 0.25, point value $2, fee $1.50 per closed unit, existing Engine+PaperBroker states.
- Complete session requires 15 OR bars, 09:30 present, and a last RTH clock at or after 15:54.

## Dependency timeline

```text
1m bar complete -> P75Book update -> available at bar close
09:44 OR bar complete -> 09:45 wall clock -> P75-open decision -> earliest v2b fill after 09:45
```

## Method

The sit-out is applied to already-causal Engine+PaperBroker session tapes. Because the books are session-flat and the gate is known before entry, dropping a session cannot change another session's fills.
"""
    (HUB / "README.md").write_text(text, encoding="utf-8")
    manifest = {
        "family": "v2b_p75_open_filter",
        "instrument": "MNQ",
        "filter": "complete OR and at least one 09:30-09:44 causal 1m P75 candle",
        "available_at": "09:45 America/New_York",
        "primary_book": "prior_opposed_S_1_1_3",
        "analog_books": ["plain_S_1_0_0", "plain_S_0_1_0", "plain_S_1_1_0"],
        "lift_rule": "P75-open net and MTM N/S both strictly beat unfiltered book",
        "cutoff": CUTOFF,
        "contract_selector": "preopen",
        "dsr_trial_id": DSR_ID,
        "research_only": True,
    }
    (HUB / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _next_weekday(day: datetime.date) -> datetime.date:
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def globex_session_date(ts: pd.Timestamp) -> str:
    local = ts.tz_convert(NY) if ts.tzinfo else ts.tz_localize(NY)
    day = local.date()
    if local.time() >= time(18, 0):
        day = _next_weekday(day)
    elif day.weekday() >= 5:
        day = _next_weekday(day)
    return day.isoformat()


def load_selections() -> pd.DataFrame:
    frame = pd.read_csv(SELECTIONS)
    frame["session_date"] = frame["session_date"].astype(str)
    return frame.sort_values("session_date").reset_index(drop=True)


def build_causal_tape(selections: pd.DataFrame) -> pd.DataFrame:
    print("load raw MNQ 1m", flush=True)
    raw = pd.read_csv(RAW, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw[~raw["symbol"].astype(str).str.contains("-", na=False)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    for col in ("open", "high", "low", "close", "volume"):
        raw[col] = pd.to_numeric(raw[col], errors="coerce")
    raw = raw.dropna(subset=["ts", "open", "high", "low", "close"])
    raw["globex_session"] = [globex_session_date(ts) for ts in raw["ts"]]
    sel = dict(zip(selections["session_date"], selections["preopen_symbol"].astype(str)))
    dates = list(selections["session_date"])
    prev = {dates[i]: dates[i - 1] for i in range(1, len(dates))}
    clocks = raw["ts"].dt.strftime("%H:%M")
    use_prev = clocks < "09:30"
    contract = []
    for session, overnight in zip(raw["globex_session"], use_prev):
        if overnight:
            prior = prev.get(session)
            contract.append(sel.get(prior, sel.get(session, "")))
        else:
            contract.append(sel.get(session, ""))
    raw["wanted"] = contract
    kept = raw[raw["symbol"].astype(str) == raw["wanted"]].copy()
    kept = kept.sort_values("ts").drop_duplicates("ts", keep="last")
    tape = kept.set_index("ts")[["open", "high", "low", "close", "volume", "symbol"]].sort_index()
    print("causal tape %s -> %s n=%d" % (tape.index[0], tape.index[-1], len(tape)), flush=True)
    return tape


def annotate_p75(frame: pd.DataFrame) -> pd.DataFrame:
    book = P75Book()
    new_range = np.zeros(len(frame), dtype=bool)
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    closes = frame["close"].to_numpy(dtype=float)
    for i in range(len(frame)):
        out = book.update(float(highs[i]), float(lows[i]), float(closes[i]))
        new_range[i] = bool(out["new_range"])
        if i and i % 250000 == 0:
            print("  p75 %d/%d" % (i, len(frame)), flush=True)
    out = frame.copy()
    out["p75_new"] = new_range
    return out


def complete_or_sessions(frame: pd.DataFrame) -> pd.DataFrame:
    local = frame.copy()
    local["session_date"] = local.index.strftime("%Y-%m-%d")
    local["clock"] = local.index.strftime("%H:%M")
    rth = local.loc[local["clock"].between("09:30", "16:00")]
    rows = []
    for day, group in rth.groupby("session_date", sort=True):
        clocks = set(group["clock"].astype(str))
        opening = group[group["clock"].between("09:30", "09:44")]
        last_clock = max(clocks) if clocks else ""
        if len(opening) != 15 or "09:30" not in clocks or last_clock < "15:54":
            continue
        p75 = opening[opening["p75_new"]]
        rows.append(
            {
                "session_date": str(day),
                "or_bars": int(len(opening)),
                "p75_open": bool(len(p75) > 0),
                "n_p75": int(len(p75)),
                "p75_clocks": ",".join(p75.index.strftime("%H:%M")),
                "or_high": float(opening["high"].max()),
                "or_low": float(opening["low"].min()),
                "or_width": float(opening["high"].max() - opening["low"].min()),
            }
        )
    return pd.DataFrame(rows)


def _ns(net: float, stress: float) -> float:
    if stress == 0:
        return 0.0
    return float(net) / abs(float(stress))


def load_units(state: Path) -> pd.DataFrame:
    units = pd.read_csv(state / "unit_trades.csv")
    units["entry_ts"] = pd.to_datetime(units["entry_ts"], utc=True, errors="coerce").dt.tz_convert(NY)
    units["session_date"] = units["entry_ts"].dt.strftime("%Y-%m-%d")
    units["net_usd"] = pd.to_numeric(units["net_usd"], errors="coerce").fillna(0.0)
    return units


def load_fills(state: Path) -> pd.DataFrame:
    fills = pd.read_csv(state / "fills.csv")
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True, errors="coerce").dt.tz_convert(NY)
    fills["session_date"] = fills["ts"].dt.strftime("%Y-%m-%d")
    return fills


def subset_mtm(equity: pd.DataFrame, keep: Sequence[str]) -> Tuple[float, float, float]:
    keep_set = set(keep)
    eq = equity.copy()
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True, errors="coerce").dt.tz_convert(NY)
    eq["session_date"] = eq["ts"].dt.strftime("%Y-%m-%d")
    running = 0.0
    peak = 0.0
    min_stress_dd = 0.0
    min_close_dd = 0.0
    for day, group in eq.groupby("session_date", sort=True):
        if day not in keep_set:
            continue
        start = float(group["close_equity_usd"].iloc[0])
        for close_eq, stress_eq in zip(group["close_equity_usd"], group["intrabar_stress_equity_usd"]):
            close = running + (float(close_eq) - start)
            stress = running + (float(stress_eq) - start)
            peak = max(peak, close)
            min_close_dd = min(min_close_dd, close - peak)
            min_stress_dd = min(min_stress_dd, stress - peak)
        running += float(group["close_equity_usd"].iloc[-1]) - start
    return running, min_stress_dd, min_close_dd


def slice_metrics(units: pd.DataFrame, equity: pd.DataFrame, days: Sequence[str], label: str) -> Dict[str, object]:
    dayset = set(days)
    sub = units[units["session_date"].isin(dayset)].copy()
    session_net = sub.groupby("session_date")["net_usd"].sum() if not sub.empty else pd.Series(dtype=float)
    campaign_net = sub.groupby("trade_id")["net_usd"].sum() if not sub.empty else pd.Series(dtype=float)
    traded = [d for d in days if d in session_net.index]
    net = float(sub["net_usd"].sum()) if not sub.empty else 0.0
    recon_net, stress, close_dd = subset_mtm(equity, days)
    refresh_days = [d for d in days if d > CUTOFF]
    refresh_net = float(units[units["session_date"].isin(refresh_days)]["net_usd"].sum()) if refresh_days else 0.0
    pre_days = [d for d in days if d <= CUTOFF]
    pre_net = float(units[units["session_date"].isin(pre_days)]["net_usd"].sum()) if pre_days else 0.0
    return {
        "slice": label,
        "sessions": len(days),
        "traded_sessions": len(traded),
        "campaigns": int(campaign_net.shape[0]),
        "units": int(len(sub)),
        "session_hit": float((session_net > 0).mean()) if len(session_net) else 0.0,
        "campaign_hit": float((campaign_net > 0).mean()) if len(campaign_net) else 0.0,
        "net_usd": net,
        "equity_end_usd": recon_net,
        "avg_traded_session": float(session_net.mean()) if len(session_net) else 0.0,
        "median_traded_session": float(session_net.median()) if len(session_net) else 0.0,
        "stress_dd_usd": stress,
        "close_mtm_dd_usd": close_dd,
        "ns": _ns(net, stress),
        "pre_cutoff_net": pre_net,
        "refresh_net": refresh_net,
    }


def session_frame_for_nulls(units: pd.DataFrame, days: Sequence[str]) -> pd.DataFrame:
    nets = units.groupby("session_date")["net_usd"].sum()
    trades = units.groupby("session_date")["trade_id"].nunique()
    rows = []
    for day in days:
        rows.append(
            {
                "session_date": day,
                "net_usd": float(nets.get(day, 0.0)),
                "trades": int(trades.get(day, 0)),
            }
        )
    return pd.DataFrame(rows)


def plot_session(path: Path, day: str, bars: pd.DataFrame, fills: pd.DataFrame, units: pd.DataFrame, book_label: str) -> Dict[str, object]:
    rth = bars.between_time("09:30", "16:00")
    opening = rth.between_time("09:30", "09:44")
    high = float(opening["high"].max())
    low = float(opening["low"].min())
    width = high - low
    p75_or = opening[opening["p75_new"]]
    fig, (ax, vol_ax) = plt.subplots(2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04})
    plot_candles(ax, rth, width_days=(1 / (24 * 60)) * 0.72)
    ax.axvspan(opening.index[0], opening.index[-1], color="#f4c95d", alpha=0.14, label="09:30-09:45 OR")
    for ts, row in p75_or.iterrows():
        ax.axvspan(ts - pd.Timedelta(seconds=20), ts + pd.Timedelta(seconds=40), color="#f5b041", alpha=0.35, zorder=1)
        ax.hlines(float(row.high), ts - pd.Timedelta(minutes=8), ts + pd.Timedelta(minutes=25), colors="#d68910", linewidth=1.1, label="1m P75 range")
        ax.hlines(float(row.low), ts - pd.Timedelta(minutes=8), ts + pd.Timedelta(minutes=25), colors="#d68910", linewidth=1.1)
        ax.scatter([ts], [float(row.high)], marker="D", s=36, color="#b9770e", zorder=9, label="1m P75 candle")
    ax.axhline(high, color="#2563eb", linewidth=1.2, label="OR high")
    ax.axhline(low, color="#7c3aed", linewidth=1.2, label="OR low")
    ax.axhline(high + TICK, color="#16a34a", linestyle="--", linewidth=1.0, label="Long stop")
    ax.axhline(low - TICK, color="#dc2626", linestyle="--", linewidth=1.0, label="Short stop")
    ax.axhline(high + width, color="#16a34a", linestyle=":", linewidth=0.9, label="Long TP1")
    ax.axhline(high + 2 * width, color="#15803d", linestyle=":", linewidth=0.9, label="Long TP2")
    ax.axhline(low - width, color="#dc2626", linestyle=":", linewidth=0.9, label="Short TP1")
    ax.axhline(low - 2 * width, color="#991b1b", linestyle=":", linewidth=0.9, label="Short TP2")
    day_fills = fills[fills["session_date"] == day].sort_values("ts") if not fills.empty else fills
    day_units = units[units["session_date"] == day] if not units.empty else units
    net = float(day_units["net_usd"].sum()) if day_units is not None and not day_units.empty else 0.0
    entries = int((day_fills["reason"] == "entry").sum()) if day_fills is not None and not day_fills.empty else 0
    seen = set()
    if day_fills is not None and not day_fills.empty:
        for row in day_fills.itertuples(index=False):
            if row.reason == "entry":
                side_long = row.side == "buy"
                marker, color, label = ("^", "#006dce", "Long entry") if side_long else ("v", "#7b3fb2", "Short entry")
                ax.scatter(row.ts, float(row.price), marker=marker, s=115, color=color, zorder=11, label=None if label in seen else label)
                seen.add(label)
            else:
                ax.scatter(row.ts, float(row.price), marker="x", s=90, color="#333333", zorder=11, label=None if "Exit" in seen else "Exit")
                seen.add("Exit")
        if entries:
            first = day_fills[day_fills["reason"] == "entry"].iloc[0]
            ax.annotate(
                "%s  net $%.0f" % (day, net),
                xy=(first.ts, float(first.price)),
                xytext=(8, 22 if first.side == "buy" else -28),
                textcoords="offset points",
                fontsize=8,
                weight="bold",
                arrowprops={"arrowstyle": "->", "color": "#333333", "lw": 0.8},
            )
    clocks = ",".join(ts.strftime("%H:%M") for ts in p75_or.index)
    ax.set_title("%s | %s\n1m P75 opening candle(s) %s  OR width %.2f  campaigns=%d" % (book_label, day, clocks, width, entries))
    ax.set_ylabel("MNQ")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    uniq = dict(zip(labels, handles))
    ax.legend(uniq.values(), uniq.keys(), loc="lower right", fontsize=8)
    colors = np.where(rth["close"] >= rth["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(rth.index, rth["volume"], width=(1.0 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.set_ylabel("Volume")
    vol_ax.grid(True, axis="y", color="#e2e2e2", linewidth=0.5)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 30], tz=rth.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=rth.index.tz))
    plt.setp(vol_ax.get_xticklabels(), rotation=90, fontsize=7)
    ax.set_xlim(rth.index[0], rth.index[-1])
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"session": day, "p75_clocks": clocks, "or_width": width, "entries": entries, "net_usd": net, "n_p75": int(len(p75_or))}


def choose_chart_days(sessions: pd.DataFrame, units: pd.DataFrame) -> List[str]:
    p75_days = sessions.loc[sessions["p75_open"], "session_date"].tolist()
    nets = units.groupby("session_date")["net_usd"].sum()
    traded = [d for d in p75_days if d in nets.index]
    wins = [d for d in traded if float(nets.get(d, 0.0)) > 0]
    losses = [d for d in traded if float(nets.get(d, 0.0)) <= 0]
    rng = np.random.default_rng(SEED)
    n_win = min(15, len(wins))
    n_loss = min(15, len(losses))
    chosen = []
    if n_win:
        chosen.extend(list(rng.choice(wins, n_win, replace=False)))
    if n_loss:
        chosen.extend(list(rng.choice(losses, n_loss, replace=False)))
    leftover = [d for d in p75_days if d not in chosen]
    while len(chosen) < min(N_CHARTS, len(p75_days)) and leftover:
        pick = str(rng.choice(leftover))
        chosen.append(pick)
        leftover.remove(pick)
    return sorted(chosen)[:N_CHARTS]


def email_charts(body: str, charts: Sequence[Path]) -> None:
    extras = [HUB / "SUMMARY.md", HUB / "INDEX.md", HUB / "chart_manifest.csv", HUB / "summary.csv"]
    extras = [p for p in extras if p.exists()]
    if not charts:
        send_email(subject="potions: MNQ v2b P75-open filter result", body=body, attachments=extras)
        return
    batch = 10
    for i in range(0, len(charts), batch):
        part = list(charts[i : i + batch])
        n = i // batch + 1
        total = (len(charts) + batch - 1) // batch
        send_email(
            subject="potions: MNQ v2b P75-open filter charts (%d/%d)" % (n, total),
            body=body + "\n\nAttachment batch %d/%d (%d charts)." % (n, total, len(part)),
            attachments=extras + part,
        )


def run(email: bool = False) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    write_preflight()
    append_dsr()
    run_id = begin_run(
        run_class="ha",
        variant_slug="mnq_v2b_p75_open_filter",
        instrument="MNQ",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR_ID,
        notes="MNQ v2b P75-open session filter on causal Engine books",
    )
    try:
        selections = load_selections()
        cache = HUB / "cache" / "mnq_causal_p75.parquet"
        cache.parent.mkdir(parents=True, exist_ok=True)
        if cache.exists():
            annotated = pd.read_parquet(cache)
            if not isinstance(annotated.index, pd.DatetimeIndex):
                annotated.index = pd.to_datetime(annotated.index, utc=True).tz_convert(NY)
            elif annotated.index.tz is None:
                annotated.index = annotated.index.tz_localize("UTC").tz_convert(NY)
            else:
                annotated.index = annotated.index.tz_convert(NY)
            print("cache", annotated.index[0], annotated.index[-1], len(annotated), flush=True)
        else:
            tape = build_causal_tape(selections)
            print("annotate p75", flush=True)
            annotated = annotate_p75(tape)
            annotated.to_parquet(cache)
        sessions = complete_or_sessions(annotated)
        sessions.to_csv(HUB / "session_p75_open.csv", index=False)
        print("complete OR", len(sessions), "p75-open", int(sessions["p75_open"].sum()), flush=True)

        metric_rows = []
        null_rows = []
        book_days = {}
        primary_units = None
        primary_fills = None
        for book in BOOKS:
            print("slice", book["id"], flush=True)
            units = load_units(Path(book["state"]))
            equity = pd.read_csv(Path(book["state"]) / "equity_curve.csv")
            fills = load_fills(Path(book["state"]))
            eq_days = set(pd.to_datetime(equity["ts"], utc=True, errors="coerce").dt.tz_convert(NY).dt.strftime("%Y-%m-%d"))
            days = [d for d in sessions["session_date"] if d in eq_days]
            p75_days = [d for d in days if bool(sessions.loc[sessions["session_date"] == d, "p75_open"].iloc[0])]
            other_days = [d for d in days if d not in set(p75_days)]
            book_days[book["id"]] = {"all": days, "p75": p75_days, "other": other_days}
            for label, subset in (("all_complete_or", days), ("p75_open", p75_days), ("not_p75_open", other_days)):
                row = slice_metrics(units, equity, subset, label)
                row["book"] = book["id"]
                row["role"] = book["role"]
                row["label"] = book["label"]
                metric_rows.append(row)
            sf = session_frame_for_nulls(units, days)
            taken = np.array([d in set(p75_days) for d in days], dtype=bool)
            null = null_tests(sf, taken, seed=SEED, n_matched=2000, n_shift=500)
            null_rows.append(
                {
                    "book": book["id"],
                    "observed_delta_closed_ns": null["observed_delta_closed_ns"],
                    "matched_p": null["matched_p"],
                    "shift_p": null["shift_p"],
                    "matched_median": null["matched_median"],
                    "shift_median": null["shift_median"],
                }
            )
            if book["role"] == "primary":
                primary_units = units
                primary_fills = fills

        metrics = pd.DataFrame(metric_rows)
        nulls = pd.DataFrame(null_rows)
        if not nulls.empty:
            nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy())
            nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy())
        metrics.to_csv(HUB / "summary.csv", index=False)
        nulls.to_csv(HUB / "null_summary.csv", index=False)

        lifts = []
        for book in BOOKS:
            base = metrics[(metrics["book"] == book["id"]) & (metrics["slice"] == "all_complete_or")].iloc[0]
            filt = metrics[(metrics["book"] == book["id"]) & (metrics["slice"] == "p75_open")].iloc[0]
            lifted = bool(filt["net_usd"] > base["net_usd"] and filt["ns"] > base["ns"])
            lifts.append(
                {
                    "book": book["id"],
                    "lifted": lifted,
                    "base_net": float(base["net_usd"]),
                    "filter_net": float(filt["net_usd"]),
                    "base_ns": float(base["ns"]),
                    "filter_ns": float(filt["ns"]),
                    "refresh_net": float(filt["refresh_net"]),
                }
            )
        lift_frame = pd.DataFrame(lifts)
        lift_frame.to_csv(HUB / "lift.csv", index=False)

        chart_days = choose_chart_days(sessions, primary_units)
        chart_dir = HUB / "charts"
        chart_dir.mkdir(parents=True, exist_ok=True)
        manifest = []
        chart_paths = []
        rth_map = {}
        local = annotated.copy()
        local["session_date"] = local.index.strftime("%Y-%m-%d")
        for i, day in enumerate(chart_days, start=1):
            bars = local[local["session_date"] == day]
            path = chart_dir / ("%03d_%s_mnq_v2b_p75_open.png" % (i, day))
            info = plot_session(path, day, bars, primary_fills, primary_units, "MNQ prior-opposed S_1_1_3")
            info["idx"] = i
            info["chart"] = str(path.relative_to(HUB))
            manifest.append(info)
            chart_paths.append(path)
            print("chart", path.name, flush=True)
        man = pd.DataFrame(manifest)
        man.to_csv(HUB / "chart_manifest.csv", index=False)

        lines = [
            "# MNQ v2b P75-open filter",
            "",
            "Research only. P75-open = complete 09:30-09:44 OR with at least one causal 1m P75 candle.",
            "Lift rule: P75-open net and MTM N/S both strictly beat the unfiltered book.",
            "",
            "| Book | Slice | Sessions | Traded | Session hit | Campaign hit | Net | Avg session | MTM stress | N/S | Refresh net |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for row in metric_rows:
            lines.append(
                "| %s | %s | %d | %d | %.1f%% | %.1f%% | $%.0f | $%.0f | $%.0f | %.2f | $%.0f |"
                % (
                    row["book"],
                    row["slice"],
                    row["sessions"],
                    row["traded_sessions"],
                    100.0 * row["session_hit"],
                    100.0 * row["campaign_hit"],
                    row["net_usd"],
                    row["avg_traded_session"],
                    row["stress_dd_usd"],
                    row["ns"],
                    row["refresh_net"],
                )
            )
        lines.extend(["", "## Lift", ""])
        for row in lifts:
            lines.append(
                "- %s: %s (net $%.0f -> $%.0f, N/S %.2f -> %.2f, refresh $%.0f)"
                % (row["book"], "LIFT" if row["lifted"] else "NO LIFT", row["base_net"], row["filter_net"], row["base_ns"], row["filter_ns"], row["refresh_net"])
            )
        lines.extend(["", "## Nulls", ""])
        for row in nulls.to_dict("records"):
            lines.append(
                "- %s: delta closed N/S %.3f, matched p %.3f / q %.3f, shift p %.3f / q %.3f"
                % (row["book"], row["observed_delta_closed_ns"], row["matched_p"], row["matched_q"], row["shift_p"], row["shift_q"])
            )
        lines.extend(["", "Charts: `charts/`. Hub: `live/state/mnq_v2b_p75_open_filter/`."])
        (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        index = ["# MNQ v2b P75-open sample charts", "", "Primary book fills: prior-opposed S_1_1_3.", ""]
        for row in manifest:
            index.append("- [%03d %s](%s) net $%.0f P75 %s" % (row["idx"], row["session"], row["chart"], row["net_usd"], row["p75_clocks"]))
        (HUB / "INDEX.md").write_text("\n".join(index) + "\n", encoding="utf-8")

        primary_base = metrics[(metrics["book"] == "prior_opposed_S_1_1_3") & (metrics["slice"] == "all_complete_or")].iloc[0]
        primary_filt = metrics[(metrics["book"] == "prior_opposed_S_1_1_3") & (metrics["slice"] == "p75_open")].iloc[0]
        email_body = "\n".join(
            [
                "MNQ v2b P75-open filter",
                "Hub: live/state/mnq_v2b_p75_open_filter/",
                "Primary MNQ prior-opposed S_1_1_3:",
                "  baseline sessions %d net $%.0f stress $%.0f N/S %.2f"
                % (primary_base["sessions"], primary_base["net_usd"], primary_base["stress_dd_usd"], primary_base["ns"]),
                "  P75-open sessions %d net $%.0f stress $%.0f N/S %.2f refresh $%.0f"
                % (primary_filt["sessions"], primary_filt["net_usd"], primary_filt["stress_dd_usd"], primary_filt["ns"], primary_filt["refresh_net"]),
                "",
                (HUB / "SUMMARY.md").read_text(encoding="utf-8"),
                "Research only. No demo change.",
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        complete_run(
            run_id,
            net_usd=float(primary_filt["net_usd"]),
            stress_dd_usd=float(primary_filt["stress_dd_usd"]),
            close_mtm_dd_usd=float(primary_filt["close_mtm_dd_usd"]),
            ns=float(primary_filt["ns"]),
            trades=int(primary_filt["campaigns"]),
        )
        mark_dsr("complete")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"status": "complete", "primary_lift": bool(lift_frame.loc[lift_frame["book"] == "prior_opposed_S_1_1_3", "lifted"].iloc[0])}, indent=2),
            encoding="utf-8",
        )
        if email:
            email_charts(email_body, chart_paths)
        return HUB
    except Exception:
        fail_run(run_id, notes=traceback.format_exc()[-1500:])
        mark_dsr("failed")
        if email:
            send_email(subject="potions: MNQ v2b P75-open filter crashed", body=traceback.format_exc()[-3000:])
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args()
    run(email=args.email)


if __name__ == "__main__":
    main()
