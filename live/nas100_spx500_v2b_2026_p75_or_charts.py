"""2026 NAS100 / SPX500 v2b session charts where an opening candle is a 1m P75.

A 1-minute P75 candle is a causal SuperTrend-leg expansion: deviation from the
current SuperTrend exceeds the expanding 75th percentile of completed-leg peaks,
so that candle's high/low becomes the new P75 range.

  python -m live.nas100_spx500_v2b_2026_p75_or_charts --email
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.patches import Rectangle

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .cfd_ny_v2b_ungated_broker import FEE_PER_UNIT, SLIPPAGE_TICKS, TICK_SIZE, _pad_close_minutes
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .mtf_entry.p75 import P75Book
from .notify_email import send_email
from .oanda import OandaApiClient, OandaConfig
from .replay_audit import POINT_VALUES, Bar as AuditBar
from .run_ledger import begin_run, complete_run, fail_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .v2b_strategy_replay import fast_intraday_audit, units_from_v2b_fills
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_spx500_v2b_2026_p75_or_charts"
NY = "America/New_York"
YEAR = 2026
MARKETS = (
    {
        "symbol": "NAS100",
        "oanda": "NAS100_USD",
        "research": REPO / "fx" / "nas100_1m.csv",
        "tick": 0.1,
    },
    {
        "symbol": "SPX500",
        "oanda": "SPX500_USD",
        "research": REPO / "fx" / "spx500_1m.csv",
        "tick": 0.1,
    },
)


def _load_research(path: Path) -> pd.DataFrame:
    pieces: List[pd.DataFrame] = []
    usecols = ["ts_event", "open", "high", "low", "close", "volume"]
    for chunk in pd.read_csv(path, usecols=usecols, chunksize=200_000):
        ts = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce").dt.tz_convert(NY)
        part = chunk.assign(ts=ts).dropna(subset=["ts"])
        for col in ("open", "high", "low", "close", "volume"):
            part[col] = pd.to_numeric(part[col], errors="coerce")
        part = part.dropna(subset=["open", "high", "low", "close"])
        pieces.append(part[["ts", "open", "high", "low", "close", "volume"]])
    frame = pd.concat(pieces, ignore_index=True)
    return frame.sort_values("ts").drop_duplicates("ts", keep="last").set_index("ts")


def _oanda_client() -> OandaApiClient:
    demo_env = REPO / "live" / "demo" / ".env"
    if demo_env.exists() and not os.environ.get("OANDA_TOKEN"):
        for line in demo_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return OandaApiClient(OandaConfig.from_env())


def _fetch_oanda_m1(client: OandaApiClient, instrument: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    rows: List[Dict[str, object]] = []
    cursor = start.tz_convert("UTC")
    stop = end.tz_convert("UTC")
    window = pd.Timedelta(minutes=4500)
    while cursor < stop:
        chunk_end = min(cursor + window, stop)
        payload = client.candles(
            instrument,
            granularity="M1",
            price="M",
            fromTime=cursor.strftime("%Y-%m-%dT%H:%M:%SZ"),
            toTime=chunk_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        candles = payload.get("candles") or []
        last_ts = None
        for candle in candles:
            if not candle.get("complete", False):
                continue
            ts = pd.Timestamp(candle["time"])
            if ts.tzinfo is None:
                ts = ts.tz_localize("UTC")
            else:
                ts = ts.tz_convert("UTC")
            if ts < cursor or ts > stop:
                continue
            mid = candle.get("mid") or {}
            rows.append(
                {
                    "ts": ts.tz_convert(NY),
                    "open": float(mid["o"]),
                    "high": float(mid["h"]),
                    "low": float(mid["l"]),
                    "close": float(mid["c"]),
                    "volume": float(candle.get("volume") or 0.0),
                }
            )
            last_ts = ts
        print(
            "  oanda %s %s -> %s got=%d total=%d"
            % (instrument, cursor, chunk_end, len(candles), len(rows)),
            flush=True,
        )
        nxt = chunk_end if last_ts is None else max(chunk_end, last_ts + pd.Timedelta(minutes=1))
        if nxt <= cursor:
            break
        cursor = nxt
        time.sleep(0.12)
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    frame = pd.DataFrame(rows).drop_duplicates("ts", keep="last").set_index("ts").sort_index()
    return frame


def load_stitched(market: Dict[str, object], cache_dir: Path, client: OandaApiClient) -> pd.DataFrame:
    cache = cache_dir / ("%s_1m_stitched.parquet" % str(market["symbol"]).lower())
    if cache.exists():
        frame = pd.read_parquet(cache)
        if not isinstance(frame.index, pd.DatetimeIndex):
            frame.index = pd.to_datetime(frame.index, utc=True).tz_convert(NY)
        elif frame.index.tz is None:
            frame.index = frame.index.tz_localize("UTC").tz_convert(NY)
        else:
            frame.index = frame.index.tz_convert(NY)
        print("%s cache %s -> %s n=%d" % (market["symbol"], frame.index[0], frame.index[-1], len(frame)), flush=True)
        return frame
    research = _load_research(Path(market["research"]))
    last = research.index[-1]
    now = pd.Timestamp.now(tz=NY)
    extra = _fetch_oanda_m1(client, str(market["oanda"]), last + pd.Timedelta(minutes=1), now)
    if extra.empty:
        stitched = research
    else:
        stitched = pd.concat([research, extra]).sort_index()
        stitched = stitched[~stitched.index.duplicated(keep="last")]
    cache.parent.mkdir(parents=True, exist_ok=True)
    stitched.to_parquet(cache)
    print(
        "%s stitched research_end=%s tape_end=%s n=%d added=%d"
        % (market["symbol"], last, stitched.index[-1], len(stitched), len(extra)),
        flush=True,
    )
    return stitched


def annotate_p75(frame: pd.DataFrame) -> pd.DataFrame:
    book = P75Book()
    new_range = np.zeros(len(frame), dtype=bool)
    rng_lo = np.full(len(frame), np.nan)
    rng_hi = np.full(len(frame), np.nan)
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    closes = frame["close"].to_numpy(dtype=float)
    for i in range(len(frame)):
        out = book.update(float(highs[i]), float(lows[i]), float(closes[i]))
        new_range[i] = bool(out["new_range"])
        if out["rng_lo"] is not None:
            rng_lo[i] = float(out["rng_lo"])
            rng_hi[i] = float(out["rng_hi"])
    out = frame.copy()
    out["p75_new"] = new_range
    out["p75_lo"] = rng_lo
    out["p75_hi"] = rng_hi
    return out


def rth_sessions(frame: pd.DataFrame, year: int) -> Dict[str, pd.DataFrame]:
    local = frame.copy()
    local["session_date"] = local.index.strftime("%Y-%m-%d")
    local["clock"] = local.index.strftime("%H:%M")
    year_mask = local.index.year == year
    rth = local.loc[year_mask & local["clock"].between("09:30", "16:00")]
    sessions: Dict[str, pd.DataFrame] = {}
    for day, group in rth.groupby("session_date", sort=True):
        clocks = set(group["clock"].astype(str))
        or_count = int(group["clock"].between("09:30", "09:44").sum())
        last_clock = max(clocks) if clocks else ""
        if or_count != 15 or "09:30" not in clocks or last_clock < "15:54":
            continue
        padded, _ = _pad_close_minutes(group.reset_index().rename(columns={"index": "ts"}))
        padded = padded.set_index("ts").sort_index()
        sessions[str(day)] = padded
    return sessions


def width_table(all_sessions: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    for day, bars in all_sessions.items():
        opening = bars.between_time("09:30", "09:44")
        rows.append(
            {
                "session_date": day,
                "width": float(opening["high"].max() - opening["low"].min()),
            }
        )
    frame = pd.DataFrame(rows).sort_values("session_date").reset_index(drop=True)
    frame["width_rank_60"] = frame["width"].rolling(60, min_periods=20).apply(
        lambda values: pd.Series(values).rank(pct=True).iloc[-1], raw=False
    )
    frame["width_bucket"] = pd.cut(
        frame["width_rank_60"],
        bins=[-0.01, 0.33, 0.66, 1.01],
        labels=["narrow", "normal", "wide"],
    ).astype(str)
    frame.loc[frame["width_rank_60"].isna(), "width_bucket"] = "warmup"
    return frame


def replay_2026(symbol: str, sessions: Dict[str, pd.DataFrame], state_root: Path) -> pd.DataFrame:
    if state_root.exists():
        shutil.rmtree(state_root)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    strategy_id = "%s_ny_v2b_2026_S_1_1_1" % symbol.lower()
    config = {
        "mode": "oco_then_reverse",
        "entry_qty": 3,
        "tp1_qty": 1,
        "tp2_qty": 1,
        "tick_size": TICK_SIZE,
        "rth_start": "09:30",
        "or_end": "09:45",
        "or_bars": 15,
        "eod_cutoff": "15:59",
        "eod_order_type": "market",
        "use_regime_filter": False,
        "prior_opposite_only": False,
        "use_or_width_normal_filter": False,
        "record_levels": False,
    }
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="v2b_scaleout",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=3,
        max_open_orders=24,
        config_json=json.dumps(config, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    POINT_VALUES.setdefault(symbol, 1.0)
    engine_bars: List[Bar] = []
    audit_bars: List[AuditBar] = []
    for day in sorted(sessions):
        bars = sessions[day]
        for ts, row in bars.iterrows():
            iso = pd.Timestamp(ts).isoformat()
            audit_bars.append(AuditBar(iso, float(row.open), float(row.high), float(row.low), float(row.close)))
            engine_bars.append(
                Bar(
                    instrument=symbol,
                    timeframe="1m",
                    ts=iso,
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=float(row.close),
                    volume=float(row.volume or 0.0),
                    complete=True,
                    source="stitched_2026",
                )
            )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=SLIPPAGE_TICKS,
        tick_size={symbol: TICK_SIZE},
        spread_model=SpreadModel(tick_size=TICK_SIZE),
        directional_adverse_path=True,
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
    )
    for bar in engine_bars:
        engine.process_bar(bar)
    store.flush_tables()
    units = units_from_v2b_fills(state_root / "fills.csv", strategy_id)
    audit = fast_intraday_audit(
        strategy_id=strategy_id,
        state_root=state_root,
        bars=list(audit_bars),
        units=list(units),
        instrument=symbol,
        fee_per_unit=FEE_PER_UNIT,
    )
    fills = pd.read_csv(state_root / "fills.csv")
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True, errors="coerce").dt.tz_convert(NY)
    fills["session_date"] = fills["ts"].dt.strftime("%Y-%m-%d")
    fills.attrs["audit"] = audit
    fills.attrs["strategy_id"] = strategy_id
    return fills


def _session_net(fills: pd.DataFrame, day: str) -> Tuple[int, float]:
    day_fills = fills[fills["session_date"] == day]
    entries = int((day_fills["reason"] == "entry").sum()) if not day_fills.empty else 0
    if day_fills.empty:
        return 0, 0.0
    # Reconstruct closed cash from unit pairing is already in unit_trades if present.
    return entries, float("nan")


def plot_session(
    path: Path,
    symbol: str,
    day: str,
    bars: pd.DataFrame,
    fills: pd.DataFrame,
    width_bucket: str,
    tick: float,
) -> Dict[str, object]:
    rth = bars.between_time("09:30", "16:00")
    opening = rth.between_time("09:30", "09:44")
    high = float(opening["high"].max())
    low = float(opening["low"].min())
    width = high - low
    p75_or = opening[opening["p75_new"]]
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    plot_candles(ax, rth, width_days=(1 / (24 * 60)) * 0.72)
    ax.axvspan(opening.index[0], opening.index[-1], color="#f4c95d", alpha=0.14, label="09:30-09:45 OR")
    for ts, row in p75_or.iterrows():
        ax.axvspan(ts - pd.Timedelta(seconds=20), ts + pd.Timedelta(seconds=40), color="#f5b041", alpha=0.35, zorder=1)
        ax.hlines(float(row.high), ts - pd.Timedelta(minutes=8), ts + pd.Timedelta(minutes=25), colors="#d68910", linewidth=1.1, label="1m P75 range")
        ax.hlines(float(row.low), ts - pd.Timedelta(minutes=8), ts + pd.Timedelta(minutes=25), colors="#d68910", linewidth=1.1)
        ax.scatter([ts], [float(row.high)], marker="D", s=36, color="#b9770e", zorder=9, label="1m P75 candle")
    ax.axhline(high, color="#2563eb", linewidth=1.2, label="OR high")
    ax.axhline(low, color="#7c3aed", linewidth=1.2, label="OR low")
    ax.axhline(high + tick, color="#16a34a", linestyle="--", linewidth=1.0, label="Long stop")
    ax.axhline(low - tick, color="#dc2626", linestyle="--", linewidth=1.0, label="Short stop")
    ax.axhline(high + width, color="#16a34a", linestyle=":", linewidth=0.9, label="Long TP1")
    ax.axhline(high + 2 * width, color="#15803d", linestyle=":", linewidth=0.9, label="Long TP2")
    ax.axhline(low - width, color="#dc2626", linestyle=":", linewidth=0.9, label="Short TP1")
    ax.axhline(low - 2 * width, color="#991b1b", linestyle=":", linewidth=0.9, label="Short TP2")

    day_fills = fills[fills["session_date"] == day].sort_values("ts") if not fills.empty else fills
    seen = set()
    net = 0.0
    entries = 0
    if day_fills is not None and not day_fills.empty:
        pos = 0
        avg = 0.0
        for row in day_fills.itertuples(index=False):
            qty = int(row.quantity)
            px = float(row.price)
            if row.reason == "entry":
                entries += 1
                side_long = row.side == "buy"
                marker, color, label = ("^", "#006dce", "Long entry") if side_long else ("v", "#7b3fb2", "Short entry")
                ax.scatter(row.ts, px, marker=marker, s=115, color=color, zorder=11, label=None if label in seen else label)
                seen.add(label)
                pos = qty if side_long else -qty
                avg = px
            else:
                ax.scatter(row.ts, px, marker="x", s=90, color="#333333", zorder=11, label=None if "Exit" in seen else "Exit")
                seen.add("Exit")
                if pos > 0:
                    net += (px - avg) * qty * 1.0 - FEE_PER_UNIT * qty
                    pos -= qty
                elif pos < 0:
                    net += (avg - px) * qty * 1.0 - FEE_PER_UNIT * qty
                    pos += qty
        if entries:
            first = day_fills[day_fills["reason"] == "entry"].iloc[0]
            ax.annotate(
                "%s v2b  net~$%.0f" % (day, net),
                xy=(first.ts, float(first.price)),
                xytext=(8, 22 if first.side == "buy" else -28),
                textcoords="offset points",
                fontsize=8,
                weight="bold",
                arrowprops={"arrowstyle": "->", "color": "#333333", "lw": 0.8},
            )

    clocks = ",".join(ts.strftime("%H:%M") for ts in p75_or.index)
    ax.set_title(
        "%s NY v2b %s | 1m P75 opening candle(s) %s\nOR %.2f  width=%s  campaigns=%d"
        % (symbol, day, clocks, width, width_bucket, entries)
    )
    ax.set_ylabel(symbol)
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
    return {
        "session": day,
        "p75_clocks": clocks,
        "or_width": width,
        "width_bucket": width_bucket,
        "entries": entries,
        "approx_net_usd": net,
        "n_p75": int(len(p75_or)),
    }


def email_charts(hub: Path, body: str, charts: Sequence[Path]) -> None:
    batch = 18
    extras = [hub / "INDEX.md", hub / "chart_manifest.csv"]
    if not charts:
        send_email(subject="potions: 2026 NAS100/SPX500 v2b 1m-P75 opening charts", body=body, attachments=extras)
        return
    for i in range(0, len(charts), batch):
        part = list(charts[i : i + batch])
        n = i // batch + 1
        total = (len(charts) + batch - 1) // batch
        send_email(
            subject="potions: 2026 NAS100/SPX500 v2b 1m-P75 opening charts (%d/%d)" % (n, total),
            body=body + "\n\nAttachment batch %d/%d (%d charts)." % (n, total, len(part)),
            attachments=extras + part,
        )


def build(email: bool = False) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    cache_dir = HUB / "cache"
    chart_dir = HUB / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(
        run_class="other",
        variant_slug="nas100_spx500_v2b_2026_p75_or_charts",
        instrument="NAS100,SPX500",
        hub_path=str(HUB.relative_to(REPO)),
        notes="2026 v2b sessions with a 1m P75 opening candle",
    )
    try:
        if email:
            send_email(
                subject="potions: 2026 NAS100/SPX500 v2b 1m-P75 charts started",
                body="Building 2026 NY v2b charts for NAS100 and SPX500 where at least one 09:30-09:44 candle is a 1-minute P75.\nHub: %s" % HUB,
            )
        client = _oanda_client()
        manifest_rows: List[Dict[str, object]] = []
        coverage: Dict[str, object] = {}
        idx = 0
        for market in MARKETS:
            symbol = str(market["symbol"])
            print("load", symbol, flush=True)
            tape = load_stitched(market, cache_dir, client)
            print("p75", symbol, flush=True)
            annotated = annotate_p75(tape)
            sessions = rth_sessions(annotated, YEAR)
            # Width rank needs history: rebuild widths from all complete sessions on the tape.
            hist_sessions = rth_sessions(annotated, YEAR)  # placeholder, replaced below
            all_complete = {}
            local = annotated.copy()
            local["session_date"] = local.index.strftime("%Y-%m-%d")
            local["clock"] = local.index.strftime("%H:%M")
            rth_all = local.loc[local["clock"].between("09:30", "16:00")]
            for day, group in rth_all.groupby("session_date", sort=True):
                clocks = set(group["clock"].astype(str))
                if int(group["clock"].between("09:30", "09:44").sum()) == 15 and "09:30" in clocks:
                    all_complete[str(day)] = group
            widths = width_table(all_complete).set_index("session_date")
            print("%s 2026 complete OR sessions %d" % (symbol, len(sessions)), flush=True)
            fills = replay_2026(symbol, sessions, HUB / "states" / symbol.lower())
            audit = fills.attrs.get("audit") or {}
            selected = []
            for day, bars in sessions.items():
                opening = bars.between_time("09:30", "09:44")
                if not bool(opening["p75_new"].any()):
                    continue
                selected.append(day)
            print("%s selected P75-open sessions %d" % (symbol, len(selected)), flush=True)
            coverage[symbol] = {
                "tape_start": str(tape.index[0]),
                "tape_end": str(tape.index[-1]),
                "complete_or_2026": len(sessions),
                "p75_open_sessions": len(selected),
                "replay_net_usd": float(audit.get("net_usd") or 0.0),
                "replay_stress_dd_usd": float(audit.get("intrabar_stress_dd_usd") or 0.0),
            }
            for day in selected:
                idx += 1
                bucket = str(widths.loc[day, "width_bucket"]) if day in widths.index else "na"
                fname = "%03d_%s_%s.png" % (idx, symbol.lower(), day)
                meta = plot_session(
                    chart_dir / fname,
                    symbol,
                    day,
                    sessions[day],
                    fills,
                    bucket,
                    float(market["tick"]),
                )
                meta.update({"idx": idx, "symbol": symbol, "chart": fname, "trades": meta["entries"]})
                manifest_rows.append(meta)
                print("chart", fname, flush=True)
        manifest = pd.DataFrame(manifest_rows)
        manifest.to_csv(HUB / "chart_manifest.csv", index=False)
        lines = [
            "# 2026 NAS100 / SPX500 v2b sessions with a 1-minute P75 opening candle",
            "",
            "NY v2b opening range is 09:30-09:44 ET. A session is included when at least one of those 15 one-minute candles is a causal 1m P75 range bar.",
            "P75 is the expanding SuperTrend-leg book (`min_legs=10`, ATR14 x 3). Charts use 1-minute RTH candles, OR/TO levels, and 2026 Engine+PaperBroker v2b S_1_1_1 fills.",
            "",
        ]
        for symbol, info in coverage.items():
            lines.append(
                "- **%s**: tape %s → %s; complete OR sessions %d; P75-open sessions %d; 2026 ungated replay net $%.0f / stress $%.0f"
                % (
                    symbol,
                    info["tape_start"],
                    info["tape_end"],
                    info["complete_or_2026"],
                    info["p75_open_sessions"],
                    info["replay_net_usd"],
                    info["replay_stress_dd_usd"],
                )
            )
        lines.extend(["", "| # | Symbol | Session | P75 clocks | Width | Entries | Chart |", "|---:|---|---|---|---|---:|---|"])
        for rec in manifest.itertuples(index=False):
            lines.append(
                "| %d | %s | %s | %s | %s | %d | [%s](charts/%s) |"
                % (int(rec.idx), rec.symbol, rec.session, rec.p75_clocks, rec.width_bucket, int(rec.entries), rec.chart, rec.chart)
            )
        (HUB / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        body = (
            "2026 NAS100 and SPX500 NY v2b charts where at least one opening candle is a 1-minute P75.\n\n"
            "Hub: %s\n"
            "Charts: %d\n"
            % (HUB, len(manifest))
        )
        for symbol, info in coverage.items():
            body += "%s: complete OR %d, P75-open %d, tape through %s, 2026 ungated v2b net $%.0f\n" % (
                symbol,
                info["complete_or_2026"],
                info["p75_open_sessions"],
                info["tape_end"],
                info["replay_net_usd"],
            )
        body += "\nResearch only. No demo change.\n"
        (HUB / "EMAIL.txt").write_text(body, encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"charts": int(len(manifest)), "coverage": coverage, "hub": str(HUB)}, indent=2, default=str),
            encoding="utf-8",
        )
        complete_run(run_id, trades=int(manifest["entries"].sum()) if len(manifest) else 0, notes="chart pack")
        if email:
            email_charts(HUB, body, [chart_dir / name for name in manifest["chart"].tolist()] if len(manifest) else [])
        return HUB
    except Exception:
        fail_run(run_id, notes=traceback.format_exc()[-1500:])
        if email:
            send_email(
                subject="potions: 2026 NAS100/SPX500 v2b 1m-P75 charts CRASH",
                body=traceback.format_exc()[-3000:],
            )
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args()
    build(email=args.email)


if __name__ == "__main__":
    main()
