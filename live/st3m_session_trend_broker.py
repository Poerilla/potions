"""Broker-like 3m SuperTrend session-trend sweep (entry clocks × MNQ/NQ).

Entry clocks (America/New_York): 08:00, 10:00, 03:00, 00:00.
Rules: ride current ST at window open; re-enter on ST flip; resting SL at ST;
flatten on flip or cash EOD.

Then PIT sit-out filters + simple 1.25× HP ΔN/S screen on campaign tapes.

  python -m live.st3m_session_trend_broker --email
  python -m live.st3m_session_trend_broker --email --markets mnq --entries 08:00
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import shutil
import traceback
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .v2b_strategy_cross_market_replay import MARKETS, load_1m_by_ny_date_any
from .verification import QuietPaperVerificationProvider

try:
    from ._equity_gap_common import ensure_etf, load_md
except Exception:  # pragma: no cover
    ensure_etf = None  # type: ignore
    load_md = None  # type: ignore

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "st3m_session_trend"
CHARTS = OUT / "charts"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"

DEFAULT_ENTRIES = ("08:00", "10:00", "03:00", "00:00")
DEFAULT_MARKETS = ("mnq", "nq")
FEE_PER_UNIT = 1.50
SLIPPAGE_TICKS = 1.0


@dataclass(frozen=True)
class RunRow:
    market: str
    instrument: str
    entry_start: str
    strategy_id: str
    state_root: Path
    trades: int
    units: int
    net_usd: float
    stress_usd: float
    closed_dd_usd: float
    win_rate: float
    ns: float


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _slug_entry(entry: str) -> str:
    return entry.replace(":", "")


def resample_3m(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    return (
        df.resample("3min", label="right", closed="right")
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .dropna(subset=["open", "high", "low", "close"])
    )


def load_globex_3m_bars(
    *,
    market: str,
    instrument: str,
    max_days: Optional[int] = None,
    start: Optional[date] = None,
) -> List[Bar]:
    """Continuous Globex 1m → 3m (ETH+RTH) so midnight/3am clocks are valid."""
    cfg = MARKETS[market]
    by_day = load_1m_by_ny_date_any(cfg.dbn_path.resolve(), cfg.market)
    sessions = sorted(by_day.keys())
    if start is not None:
        sessions = [s for s in sessions if s >= start]
    if max_days is not None:
        sessions = sessions[:max_days]

    frames: List[pd.DataFrame] = []
    for session in sessions:
        raw = by_day.get(session)
        if raw is None or raw.empty:
            continue
        df = raw.copy()
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index, utc=True)
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC").tz_convert("America/New_York")
        else:
            df.index = df.index.tz_convert("America/New_York")
        keep = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
        frames.append(df[keep])

    if not frames:
        return []
    tape = pd.concat(frames)
    tape = tape[~tape.index.duplicated(keep="last")].sort_index()
    sig = resample_3m(tape)
    bars: List[Bar] = []
    for ts, row in sig.iterrows():
        bars.append(
            Bar(
                instrument=instrument,
                timeframe="3m",
                ts=pd.Timestamp(ts).isoformat(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0) or 0.0),
                complete=True,
                source=str(cfg.dbn_path),
            )
        )
    return bars


def _audit_bars(bars: List[Bar]):
    from .replay_audit import Bar as AuditBar

    return [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]


def run_one(
    *,
    market: str,
    entry_start: str,
    bars: List[Bar],
    force: bool = True,
    quiet: bool = True,
) -> RunRow:
    cfg = MARKETS[market]
    instrument = cfg.instrument
    strategy_id = "%s_st3m_entry%s" % (market, _slug_entry(entry_start))
    state_root = OUT / "states" / strategy_id
    if force and state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="st3m_session_trend",
        version="v1",
        instrument=instrument,
        broker_instrument=instrument,
        account_mode="paper",
        enabled=True,
        timeframes="3m",
        max_contracts=1,
        max_open_orders=8,
        config_json=json.dumps(
            {
                "timeframe": "3m",
                "atr_len": 14,
                "atr_mult": 3.0,
                "tick_size": 0.25,
                "entry_qty": 1,
                "entry_start": entry_start,
                "entry_cutoff": "15:45",
                "eod_cutoff": "15:57",
                "max_trades_per_day": 8,
                "ride_at_open": True,
                "allow_flip_reentry": True,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=SLIPPAGE_TICKS)
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        tick_size={instrument: 0.25},
        notification_sink=NullNotificationSink() if quiet else None,
        verification_provider=QuietPaperVerificationProvider() if quiet else None,
        emit_order_alerts=not quiet,
        broker_log_events=not quiet,
        broker_persist_modifications=not quiet,
        **eng_kwargs,
    )
    n = len(bars)
    for idx, bar in enumerate(bars, start=1):
        engine.process_bar(bar)
        if idx % 100000 == 0:
            _progress("  %s %s replayed %d/%d" % (market, entry_start, idx, n))
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, strategy_id)
    audit = audit_units(
        name="%s 3m ST session trend entry≥%s" % (instrument, entry_start),
        slug=strategy_id,
        source=fills_path,
        bar_source=Path(cfg.dbn_path),
        bars=_audit_bars(bars),
        units=units,
        instrument=instrument,
        notes=(
            "Engine+PaperBroker; 3m ST ATR14x3; ride at entry_start then flip re-entry; "
            "resting ST stop; EOD 15:57; slip=%g fee=$%.2f"
            % (SLIPPAGE_TICKS, FEE_PER_UNIT)
        ),
        output_root=OUT / "audits" / strategy_id,
        fee_per_unit=FEE_PER_UNIT,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = float(audit.net_usd) / abs(stress) if stress else 0.0
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    return RunRow(
        market=market,
        instrument=instrument,
        entry_start=entry_start,
        strategy_id=strategy_id,
        state_root=state_root,
        trades=int(audit.trades),
        units=int(audit.units),
        net_usd=float(audit.net_usd),
        stress_usd=stress,
        closed_dd_usd=float(audit.close_mtm_dd_usd),
        win_rate=wr,
        ns=ns,
    )


def campaigns_from_fills(state_root: Path, strategy_id: str, instrument: str) -> pd.DataFrame:
    fills = state_root / "fills.csv"
    units = units_from_live_fills(fills, strategy_id)
    if not units:
        return pd.DataFrame()
    pv = float(POINT_VALUES.get(instrument, 20.0))
    rows = []
    by_trade: Dict[str, list] = {}
    for u in units:
        by_trade.setdefault(u.trade_id, []).append(u)
    for tid, us in by_trade.items():
        us = sorted(us, key=lambda x: str(x.entry_ts))
        net = sum(float(u.points) * pv - FEE_PER_UNIT for u in us)
        entry_ts = pd.Timestamp(us[0].entry_ts)
        if entry_ts.tzinfo is None:
            entry_ts = entry_ts.tz_localize("UTC")
        entry_ny = entry_ts.tz_convert("America/New_York")
        # stress proxy: worst running unit pnl path within trade (points→usd)
        path = np.cumsum([float(u.points) * pv - FEE_PER_UNIT for u in us])
        stress = float(abs(min(0.0, float(path.min())))) if len(path) else 0.0
        rows.append(
            {
                "trade_id": tid,
                "strategy_id": strategy_id,
                "instrument": instrument,
                "entry_ts": entry_ts.isoformat(),
                "entry_date": entry_ny.normalize().tz_localize(None),
                "entry_dow": int(entry_ny.dayofweek),
                "entry_month": int(entry_ny.month),
                "entry_hour": int(entry_ny.hour),
                "net_usd": net,
                "stress_usd": stress,
                "n_units": len(us),
                "side": getattr(us[0], "direction", "") or "",
            }
        )
    return pd.DataFrame(rows)


def score_nets(nets: np.ndarray) -> Dict[str, float]:
    nets = np.asarray(nets, dtype=float)
    if nets.size == 0:
        return {"n": 0, "net": 0.0, "stress": 0.0, "ns": 0.0, "wr": 0.0, "avg": 0.0}
    eq = np.cumsum(nets)
    peak = np.maximum.accumulate(eq)
    dd = eq - peak
    stress = float(abs(dd.min())) if len(dd) else 0.0
    net = float(nets.sum())
    return {
        "n": int(nets.size),
        "net": net,
        "stress": stress,
        "ns": (net / stress) if stress > 1e-9 else (99.0 if net > 0 else 0.0),
        "wr": float((nets > 0).mean()),
        "avg": float(nets.mean()),
    }


def build_pit_masks(camp: pd.DataFrame) -> Dict[str, pd.Series]:
    """Causal / as-of sit-out masks (True = TAKE trade)."""
    masks: Dict[str, pd.Series] = {}
    if camp.empty:
        return masks
    d = camp.copy()
    d["entry_date"] = pd.to_datetime(d["entry_date"])
    # Calendar
    for dow, name in enumerate(["Mon", "Tue", "Wed", "Thu", "Fri"]):
        masks["skip_%s" % name] = d["entry_dow"] != dow
    for m in range(1, 13):
        masks["skip_month_%02d" % m] = d["entry_month"] != m
    # Keep only Mon-Thu / Tue-Thu style
    masks["dow_TueThu"] = d["entry_dow"].isin([1, 2, 3])
    masks["dow_MonWedFri"] = d["entry_dow"].isin([0, 2, 4])
    masks["skip_Fri"] = d["entry_dow"] != 4

    # Equity regime overlays if panel loader available
    if load_md is not None:
        try:
            etf_dir = OUT / "etf_cache"
            etf_dir.mkdir(parents=True, exist_ok=True)
            md = load_md(["SPY"], etf_dir)
            spy_s = None
            if hasattr(md, "etf") and "SPY" in md.etf:
                spy_s = md.etf["SPY"].dropna()
            elif hasattr(md, "close") and "SPY" in getattr(md.close, "columns", []):
                spy_s = md.close["SPY"].dropna()
            if spy_s is not None and len(spy_s) >= 200:
                spy = spy_s.rename("close").to_frame()
                spy.index = pd.to_datetime(spy.index).tz_localize(None)
                spy = spy.sort_index()
                spy["sma150"] = spy["close"].rolling(150).mean()
                spy["sma200"] = spy["close"].rolling(200).mean()
                ret = spy["close"].pct_change()
                spy["vol20"] = ret.rolling(20).std() * math.sqrt(252)
                spy["vol_med"] = spy["vol20"].rolling(252).median()
                feat = spy.reset_index().rename(columns={spy.index.name or "index": "date"})
                if "date" not in feat.columns:
                    feat = spy.copy()
                    feat["date"] = spy.index
                    feat = feat.reset_index(drop=True)
                feat["date"] = pd.to_datetime(feat["date"]).dt.tz_localize(None)
                # Causal: features known end-of-day t available for entries on t+1
                feat["date"] = feat["date"] + pd.Timedelta(days=1)
                merged = d.merge(
                    feat[["date", "close", "sma150", "sma200", "vol20", "vol_med"]],
                    left_on="entry_date",
                    right_on="date",
                    how="left",
                )
                masks["spy_above_sma150"] = (merged["close"] > merged["sma150"]).fillna(False)
                masks["spy_above_sma200"] = (merged["close"] > merged["sma200"]).fillna(False)
                masks["low_vol"] = (merged["vol20"] <= merged["vol_med"]).fillna(False)
        except Exception as exc:
            _progress("PIT equity overlays skipped: %s" % exc)
    return masks


def run_pit_and_hp(campaigns: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    rows = []
    hp_rows = []
    if campaigns.empty:
        return pd.DataFrame(), pd.DataFrame()
    for sid, g in campaigns.groupby("strategy_id"):
        g = g.sort_values("entry_date").reset_index(drop=True)
        base = score_nets(g["net_usd"].to_numpy(float))
        masks = build_pit_masks(g)
        for name, take in masks.items():
            take = take.reindex(g.index).fillna(False).astype(bool)
            sub = g.loc[take]
            sc = score_nets(sub["net_usd"].to_numpy(float))
            cov = float(take.mean()) if len(take) else 0.0
            rows.append(
                {
                    "strategy_id": sid,
                    "filter": name,
                    "n_base": base["n"],
                    "n_taken": sc["n"],
                    "cov": cov,
                    "net_base": base["net"],
                    "net": sc["net"],
                    "stress_base": base["stress"],
                    "stress": sc["stress"],
                    "ns_base": base["ns"],
                    "ns": sc["ns"],
                    "d_ns": sc["ns"] - base["ns"],
                    "wr_base": base["wr"],
                    "wr": sc["wr"],
                }
            )
            # HP 1.25× on taken sleeve (sit-in size-up, not sit-out)
            if 0.05 <= cov <= 0.50 and sc["n"] >= 40:
                sized = g["net_usd"].to_numpy(float).copy()
                sized[take.to_numpy()] *= 1.25
                full = score_nets(sized)
                hp_rows.append(
                    {
                        "strategy_id": sid,
                        "condition": name,
                        "cov": cov,
                        "n_hp": int(take.sum()),
                        "ns_base": base["ns"],
                        "ns_sized": full["ns"],
                        "d_ns": full["ns"] - base["ns"],
                        "net_base": base["net"],
                        "net_sized": full["net"],
                    }
                )
        # also baseline row
        rows.append(
            {
                "strategy_id": sid,
                "filter": "baseline",
                "n_base": base["n"],
                "n_taken": base["n"],
                "cov": 1.0,
                "net_base": base["net"],
                "net": base["net"],
                "stress_base": base["stress"],
                "stress": base["stress"],
                "ns_base": base["ns"],
                "ns": base["ns"],
                "d_ns": 0.0,
                "wr_base": base["wr"],
                "wr": base["wr"],
            }
        )
    pit = pd.DataFrame(rows)
    hp = pd.DataFrame(hp_rows)
    if not pit.empty:
        pit = pit.sort_values(["strategy_id", "d_ns"], ascending=[True, False])
    if not hp.empty:
        hp = hp.sort_values(["d_ns"], ascending=False)
    return pit, hp


def append_dsr_trial() -> None:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    if not DSR.exists():
        return
    # next id
    last = 214
    with DSR.open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("TRL-"):
                try:
                    last = max(last, int(line.split(",")[0].split("-")[-1]))
                except Exception:
                    pass
    tid = "TRL-2026-%05d" % (last + 1)
    meta = json.dumps(
        {
            "strategy": "st3m_session_trend",
            "entries": list(DEFAULT_ENTRIES),
            "markets": list(DEFAULT_MARKETS),
            "atr": "14x3",
            "exit": "st_stop_wick+flip+eod",
        }
    )
    row = (
        f'{tid},2026-12-08,composer,THRESHOLD_SWEEP,st3m_session_trend_entry_clocks,,FALSE,'
        f'"MNQ,NQ",2021-03-04,2026-03-03,ENGINE_PAPERBROKER,FALSE,,,{meta},'
        f"live/state/st3m_session_trend,0,,,,,,,TRUE,FALSE,0.50,"
        f"pre_result_registration,RUNNING,,,"
        f'"3m ST ride/break entry clocks 08/10/03/00 + PIT + HP",TRUE\n'
    )
    # Only append if not already present for this study today
    text = DSR.read_text(encoding="utf-8")
    if "st3m_session_trend_entry_clocks" not in text:
        with DSR.open("a", encoding="utf-8") as fh:
            fh.write(row)
        _progress("DSR trial registered: %s" % tid)


def run(
    *,
    markets: Sequence[str] = DEFAULT_MARKETS,
    entries: Sequence[str] = DEFAULT_ENTRIES,
    max_days: Optional[int] = None,
    start: Optional[date] = None,
    force: bool = True,
    post_only: bool = False,
) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    if not post_only:
        (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    append_dsr_trial()

    results: List[RunRow] = []
    all_camps: List[pd.DataFrame] = []

    if post_only and (OUT / "summary.csv").exists():
        s_prev = pd.read_csv(OUT / "summary.csv")
        for _, r in s_prev.iterrows():
            results.append(
                RunRow(
                    market=str(r["market"]),
                    instrument=str(r["instrument"]),
                    entry_start=str(r["entry_start"]),
                    strategy_id=str(r["strategy_id"]),
                    state_root=Path(str(r["state_root"])),
                    trades=int(r["trades"]),
                    units=int(r["units"]),
                    net_usd=float(r["net_usd"]),
                    stress_usd=float(r["stress_usd"]),
                    closed_dd_usd=float(r["closed_dd_usd"]),
                    win_rate=float(r["win_rate"]),
                    ns=float(r["ns"]),
                )
            )
        if (OUT / "campaigns.csv").exists():
            all_camps.append(pd.read_csv(OUT / "campaigns.csv"))
    else:
        for market in markets:
            _progress("Loading %s Globex→3m bars…" % market.upper())
            bars = load_globex_3m_bars(market=market, instrument=MARKETS[market].instrument, max_days=max_days, start=start)
            _progress("  %s: %s 3m bars" % (market.upper(), f"{len(bars):,}"))
            for entry in entries:
                _progress("=== %s entry≥%s ===" % (market.upper(), entry))
                row = run_one(market=market, entry_start=entry, bars=bars, force=force)
                results.append(row)
                _progress(
                    "  %s net=$%s stress=$%s N/S=%.2f trades=%d wr=%.1f%%"
                    % (
                        row.strategy_id,
                        f"{row.net_usd:,.0f}",
                        f"{row.stress_usd:,.0f}",
                        row.ns,
                        row.trades,
                        row.win_rate,
                    )
                )
                camp = campaigns_from_fills(row.state_root, row.strategy_id, row.instrument)
                if not camp.empty:
                    camp["market"] = market
                    camp["entry_start"] = entry
                    all_camps.append(camp)

    summary = pd.DataFrame([r.__dict__ for r in results])
    if not summary.empty:
        summary = summary.sort_values("ns", ascending=False)
    summary.to_csv(OUT / "summary.csv", index=False)

    campaigns = pd.concat(all_camps, ignore_index=True) if all_camps else pd.DataFrame()
    if not campaigns.empty:
        campaigns.to_csv(OUT / "campaigns.csv", index=False)
    pit, hp = run_pit_and_hp(campaigns)
    if not pit.empty:
        pit.to_csv(OUT / "pit_filters.csv", index=False)
    if not hp.empty:
        hp.to_csv(OUT / "hp_sizeup.csv", index=False)

    # Charts
    if not summary.empty:
        fig, ax = plt.subplots(figsize=(10, 4.5))
        labels = ["%s@%s" % (r.market.upper(), r.entry_start) for r in results]
        vals = [r.ns for r in results]
        ax.bar(range(len(vals)), vals, color="#4C78A8")
        ax.set_xticks(range(len(labels)))
        ax.set_xticklabels(labels, rotation=30, ha="right")
        ax.set_ylabel("N/S")
        ax.set_title("3m ST session-trend — Net / Stress by entry clock")
        ax.axhline(0, color="black", lw=0.8)
        ax.grid(True, axis="y", alpha=0.25)
        fig.tight_layout()
        fig.savefig(CHARTS / "ns_by_entry.png", dpi=140)
        plt.close(fig)

    best = results[0] if results else None
    if results:
        best = max(results, key=lambda r: r.ns)
    pit_best = ""
    if not pit.empty:
        cand = pit[pit["filter"] != "baseline"].sort_values("d_ns", ascending=False)
        if len(cand):
            r0 = cand.iloc[0]
            pit_best = (
                "Best PIT sit-out: %s / %s ΔN/S %+.2f (N/S %.2f→%.2f, take %d/%d)"
                % (
                    r0["strategy_id"],
                    r0["filter"],
                    r0["d_ns"],
                    r0["ns_base"],
                    r0["ns"],
                    int(r0["n_taken"]),
                    int(r0["n_base"]),
                )
            )
    hp_best = ""
    if not hp.empty:
        r0 = hp.iloc[0]
        hp_best = (
            "Best HP 1.25×: %s / %s ΔN/S %+.2f (%.2f→%.2f, cov %.0f%%)"
            % (r0["strategy_id"], r0["condition"], r0["d_ns"], r0["ns_base"], r0["ns_sized"], 100 * r0["cov"])
        )

    stance_parts = []
    if best:
        stance_parts.append(
            "Best baseline N/S: %s entry≥%s → N/S %.2f net $%s stress $%s (%d trades)."
            % (
                best.instrument,
                best.entry_start,
                best.ns,
                f"{best.net_usd:,.0f}",
                f"{best.stress_usd:,.0f}",
                best.trades,
            )
        )
    if pit_best:
        stance_parts.append(pit_best)
    if hp_best:
        stance_parts.append(hp_best)
    if best and best.ns < 1.0:
        stance_parts.append("RESEARCH — no entry clock clears N/S≥1 without filters.")
    elif best and best.ns >= 2.0:
        stance_parts.append("PROMISING baseline — deepen causality + HP nulls before promote.")
    else:
        stance_parts.append("RETAIN research — continue PIT/HP; not a promote.")
    stance = " ".join(stance_parts)

    lines = [
        "# 3m SuperTrend session trend (broker-like)",
        "",
        "Plugin: `st3m_session_trend` — ATR14×3, ride at `entry_start`, flip re-entry,",
        "resting ST stop, EOD 15:57 NY. Globex continuous 3m tape.",
        "",
        "## Stance",
        "",
        f"- {stance}",
        "",
        "## Entry-clock baselines",
        "",
        "| Market | Entry | Trades | Net | Stress | N/S | WR |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in sorted(results, key=lambda x: (-x.ns, x.market, x.entry_start)):
        lines.append(
            "| %s | %s | %d | $%s | $%s | %.2f | %.1f%% |"
            % (
                r.instrument,
                r.entry_start,
                r.trades,
                f"{r.net_usd:,.0f}",
                f"{r.stress_usd:,.0f}",
                r.ns,
                r.win_rate,
            )
        )
    if pit_best:
        lines += ["", "## PIT", "", pit_best, ""]
        top = pit[pit["filter"] != "baseline"].sort_values("d_ns", ascending=False).head(12)
        lines += ["| Book | Filter | n | N/S base→ov | ΔN/S |", "|---|---|---:|---:|---:|"]
        for _, r in top.iterrows():
            lines.append(
                "| %s | %s | %d/%d | %.2f→%.2f | %+.2f |"
                % (r.strategy_id, r["filter"], int(r.n_taken), int(r.n_base), r.ns_base, r.ns, r.d_ns)
            )
    if hp_best:
        lines += ["", "## HP 1.25×", "", hp_best, ""]
        for _, r in hp.head(8).iterrows():
            lines.append(
                "- `%s` / `%s`: ΔN/S %+.2f (cov %.0f%%, n=%d)"
                % (r["strategy_id"], r["condition"], float(r["d_ns"]), 100 * float(r["cov"]), int(r["n_hp"]))
            )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    body = f"""3m SuperTrend session trend (broker-like)
Hub: live/state/st3m_session_trend/

{stance}

Baselines:
""" + "\n".join(
        f"  {r.instrument} @{r.entry_start}: N/S {r.ns:.2f} net ${r.net_usd:,.0f} stress ${r.stress_usd:,.0f} n={r.trades}"
        for r in sorted(results, key=lambda x: -x.ns)
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    html = f"""<!doctype html><html><body>
    <h2>3m ST session trend</h2>
    <p>{html_lib.escape(stance)}</p>
    <pre>{html_lib.escape(body)}</pre>
    </body></html>"""
    (OUT / "EMAIL.html").write_text(html, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "stance": stance,
                "best": best.__dict__ if best else None,
                "n_runs": len(results),
                "pit_best": pit_best,
                "hp_best": hp_best,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return {
        "results": results,
        "summary": summary,
        "stance": stance,
        "body": body,
        "html": html,
        "best": best,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--markets", default="mnq,nq")
    ap.add_argument("--entries", default=",".join(DEFAULT_ENTRIES))
    ap.add_argument("--max-days", type=int, default=None)
    ap.add_argument("--start", default="")
    ap.add_argument("--no-force", action="store_true")
    ap.add_argument("--post-only", action="store_true")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email
    markets = tuple(x.strip().lower() for x in args.markets.split(",") if x.strip())
    entries = tuple(x.strip() for x in args.entries.split(",") if x.strip())
    start = pd.Timestamp(args.start).date() if args.start else None

    run_id = begin_run(
        run_class="backtest",
        variant_slug="st3m_session_trend",
        instrument=",".join(m.upper() for m in markets),
        hub_path=str(OUT),
        engine="st3m_session_trend_broker",
    )
    try:
        payload = run(
            markets=markets,
            entries=entries,
            max_days=args.max_days,
            start=start,
            force=not args.no_force,
            post_only=args.post_only,
        )
        best = payload["best"]
        complete_run(
            run_id,
            net_usd=best.net_usd if best else None,
            meta={"stance": payload["stance"], "n_runs": len(payload["results"])},
        )
        if email:
            atts = [CHARTS / "ns_by_entry.png", OUT / "SUMMARY.md"]
            rid = send_email(
                subject="potions: 3m ST session trend — entry clocks + PIT/HP",
                body=payload["body"],
                html=payload["html"],
                to=args.to,
                attachments=[p for p in atts if p.exists()],
            )
            _progress("email sent: %s" % rid)
        _progress("done")
        return 0
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: 3m ST session trend FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
