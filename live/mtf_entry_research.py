"""Multi-timeframe catalog entry research programme.

Research only. Engine+PaperBroker executions. No demo or funding changes.

  python -m live.mtf_entry_research --pilot xauusd_hourly_p75 --email
  python -m live.mtf_entry_research --pilot xauusd_daily_p75 --email
  python -m live.mtf_entry_research --pilot cfd_daily_p75 --email
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hourly_p75_retest_limit_fx_cfd_metals import bars_from_frame, load_hourly_frame, run_one as run_hourly_p75
from .models import Bar, StrategyInstance, as_row
from .mtf_entry.cache import cache_path, cache_ready, load_m1_csv, long_ma_ready, write_long_ma_cache, write_pattern_cache
from .mtf_entry.patterns import PASS1_PATTERNS
from .mtf_entry.registry import build_entry_registry, write_entry_registry
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research"
DAILY_HUB = HUB / "daily_p75"
CFD_DAILY_HUB = DAILY_HUB / "cfd"
CFD_DAILY_SYMBOLS = ("NAS100", "SPX500", "US30")
CFD_LONG_MA_SKIP = {"ema_pullback", "kama_flip"}
CFD_H1_EMA_LAGS = (400, 500, 800)
CFD_M1_EMA_LAGS = (400, 800)
CFD_M1_SMA_LAGS = (200, 400)
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
NY = "America/New_York"
REFRESH = "2024-01-01"
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
M1_END = "2026-03-31"
DAILY_FILES = {
    "XAUUSD": REPO / "fx" / "xauusd_daily.csv",
    "XAGUSD": REPO / "fx" / "xagusd_daily.csv",
    "NAS100": REPO / "fx" / "nas100_daily.csv",
    "SPX500": REPO / "fx" / "spx500_daily.csv",
    "US30": REPO / "fx" / "us30_daily.csv",
    "GBPUSD": REPO / "fx" / "gbpusd_daily.csv",
    "EURUSD": REPO / "fx" / "eurusd_daily.csv",
    "USDJPY": REPO / "fx" / "usdjpy_daily.csv",
    "AUDJPY": REPO / "fx" / "audjpy_daily.csv",
    "6J": REPO / "fx" / "6j_daily.csv",
    "NQ": REPO / "nq" / "nq_daily.csv",
    "MNQ": REPO / "mnq" / "mnq_daily.csv",
    "ES": REPO / "es" / "es_daily.csv",
    "MES": REPO / "mes" / "mes_daily.csv",
    "YM": REPO / "ym" / "ym_daily.csv",
    "MYM": REPO / "mym" / "mym_daily.csv",
}

E2 = {
    "fvg_retest",
    "ob_retest",
    "ote_retest",
    "fib_retrace",
    "ema_pullback",
    "vwap_reclaim",
    "nested_p75",
    "boundary_reclaim",
    "prior_day_reclaim",
}
E3 = {
    "nr7_breakout",
    "inside_bar_breakout",
    "donchian_breakout",
    "opening_range_breakout",
    "rectangle_breakout",
    "bos",
}

UNIVERSE = [
    {"symbol": "XAUUSD", "m1": REPO / "fx" / "xauusd_1m.csv", "tick": 0.05, "fee": 0.0, "metal": True, "hourly": True},
    {"symbol": "XAGUSD", "m1": REPO / "fx" / "xagusd_1m.csv", "tick": 0.005, "fee": 0.0, "metal": True, "hourly": True},
    {"symbol": "NAS100", "m1": REPO / "fx" / "nas100_1m.csv", "tick": 0.25, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "SPX500", "m1": REPO / "fx" / "spx500_1m.csv", "tick": 0.25, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "US30", "m1": REPO / "fx" / "us30_1m.csv", "tick": 1.0, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "GBPUSD", "m1": REPO / "fx" / "gbpusd_1m.csv", "tick": 0.0001, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "EURUSD", "m1": REPO / "fx" / "eurusd_1m.csv", "tick": 0.0001, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "USDJPY", "m1": REPO / "fx" / "usdjpy_1m.csv", "tick": 0.01, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "AUDJPY", "m1": REPO / "fx" / "audjpy_1m.csv", "tick": 0.01, "fee": 0.0, "metal": False, "hourly": True},
    {"symbol": "6J", "m1": REPO / "fx" / "6j_1m.csv", "tick": 0.0000005, "fee": 1.50, "metal": False, "hourly": True},
    {"symbol": "NQ", "m1": REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv", "tick": 0.25, "fee": 1.50, "metal": False, "hourly": True},
    {"symbol": "MNQ", "m1": REPO / "mnq" / "raw" / "mnq_1m_latest.csv", "tick": 0.25, "fee": 1.50, "metal": False, "hourly": True},
    {"symbol": "ES", "m1": REPO / "es" / "raw" / "es_front_1m_latest.csv", "tick": 0.25, "fee": 1.50, "metal": False, "hourly": True},
    {"symbol": "MES", "m1": REPO / "mes" / "raw" / "mes_front_1m_latest.csv", "tick": 0.25, "fee": 1.50, "metal": False, "hourly": True},
    {"symbol": "YM", "m1": REPO / "ym" / "raw" / "ym_front_1m_latest.csv", "tick": 1.0, "fee": 1.50, "metal": False, "hourly": True},
    {"symbol": "MYM", "m1": REPO / "mym" / "raw" / "mym_front_1m_latest.csv", "tick": 1.0, "fee": 1.50, "metal": False, "hourly": True},
]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def send_job_email(subject: str, body: str) -> str:
    return send_email(subject=subject, body=body)


def append_dsr(trial_id: str, hypothesis: str, instrument: str = "XAUUSD") -> None:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "mtf_entry_research",
        "instrument": instrument,
        "hypothesis": hypothesis,
        "status": "peek_pending",
    }
    new_file = (not DSR.exists()) or DSR.stat().st_size == 0
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        if new_file:
            writer.writeheader()
        writer.writerow(row)


def mark_dsr(trial_id: str) -> None:
    if not DSR.exists():
        return
    fieldnames = ["trial_id", "ts", "family", "instrument", "hypothesis", "status"]
    rows = []
    with DSR.open(encoding="utf-8", newline="") as fh:
        for raw in csv.DictReader(fh):
            row = {key: raw.get(key, "") for key in fieldnames}
            rows.append(row)
    changed = False
    for row in rows:
        if row.get("trial_id") == trial_id and row.get("status") == "peek_pending":
            row["status"] = "peek_complete"
            changed = True
    if not changed:
        return
    tmp = DSR.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(DSR)


def write_preflight() -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    text = """# MTF entry research preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Parent family for the pilot: XAUUSD hourly P75 both cap1 `S_0_1_0`.
- Parent range, breakout direction, cap, and original 1.0R target geometry stay frozen.
- LTF entries replace only the entry mechanism. No new partial exits, trailing stops, or break-even rules.
- Pass-1 uses canonical catalog parameters. No parameter optimization.
- Primary comparison: matched parent-opportunity expectancy versus minute E0, including no-entry outcomes.
- 2024+ refresh is selection-conditioned.

## Data contract

- Hourly known-answer uses the banked XAUUSD 1h file and Engine+PaperBroker hourly plugin.
- Alternative entries execute on verified XAUUSD 1m bars.
- Volume tools require non-zero session volume. SMT and pair tools stay `needs_pair`.
- GC/SI/RTY/CL directories are absent locally and are recorded unavailable.

## Dependency timeline

```text
M1 bar close -> H1 complete when :59 closes or hour jumps
-> P75 / breakout known at H1 completion M1 timestamp
-> LTF pattern known at its completed M1 close
-> order live_after_ts = confirming bar ts
-> earliest fill on a later M1 bar
```

Swings with k=2 are known two bars later. Nested P75 and fib/OTE anchors freeze from information available at decision time.

## Validation

1. Reproduce hourly KA 874 / $174,311 / -$22,958 / N/S 7.59.
2. Minute E0 is the execution baseline for LTF comparisons.
3. Causality: fills strictly after live_after_ts.
4. Record every attempted configuration, including failures.
5. Do not claim untouched validation from 2024+.
"""
    (HUB / "PREFLIGHT.md").write_text(text, encoding="utf-8")


def inventory_universe() -> pd.DataFrame:
    rows = []
    for spec in UNIVERSE:
        path = Path(spec["m1"])
        rows.append(
            {
                "symbol": spec["symbol"],
                "m1_path": str(path),
                "m1_exists": path.exists(),
                "m1_bytes": path.stat().st_size if path.exists() else 0,
                "hourly_parent_available": bool(spec["hourly"]),
            }
        )
    for missing in ("GC", "MGC", "SI", "SIL", "RTY", "M2K", "CL", "MCL"):
        rows.append(
            {
                "symbol": missing,
                "m1_path": "",
                "m1_exists": False,
                "m1_bytes": 0,
                "hourly_parent_available": False,
                "note": "no local directory/history; not fabricated",
            }
        )
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "UNIVERSE.csv", index=False)
    return df


def update_job_ledger(daily_status: str = "queued", instrument: str = "XAUUSD") -> None:
    path = HUB / "JOB_LEDGER.csv"
    if not path.exists():
        write_job_ledger_seed()
    df = pd.read_csv(path)
    df.loc[df["status"] == "pass1_xauusd_pilot", "status"] = "pass1_complete"
    df.loc[df["job"] == "daily_p75", "status"] = daily_status
    df.loc[df["job"] == "daily_p75", "instrument"] = instrument
    df.to_csv(path, index=False)


def write_daily_preflight() -> None:
    DAILY_HUB.mkdir(parents=True, exist_ok=True)
    text = """# MTF daily P75 preflight

Research only. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Parent family: XAUUSD daily P75 both cap1 `S_0_1_0`.
- Parent range, breakout direction, cap, and original 1.0R target geometry stay frozen.
- LTF entries replace only the entry mechanism. No new partial exits, trailing stops, or break-even rules.
- Canonical catalog parameters. No parameter optimization.
- Primary comparison: matched parent-opportunity expectancy versus minute E0.
- 2024+ refresh is selection-conditioned.

## Data contract

- Daily known-answer uses banked `fx/xauusd_daily.csv` clipped to the M1 tape end `2026-03-31`.
- Alternative entries execute on verified XAUUSD 1m bars through `2026-03-31 23:59 NY`.
- NY-calendar M1 aggregation matches the banked daily OHLC on the overlapping sample (high/low exact; one open/close mismatch < $0.30).
- Volume tools require non-zero session volume.

## Dependency timeline

```text
M1 bar close -> D1 complete at 23:59 NY or on NY calendar-date jump
-> P75 / breakout known at D1 completion
-> LTF pattern known at its completed M1 close
-> order live_after_ts = confirming bar ts
-> earliest fill on a later M1 bar
```

## Validation

1. Reproduce the clipped daily Engine KA before ranking catalog rows.
2. Minute E0 is the execution baseline for LTF comparisons.
3. Causality: fills strictly after live_after_ts.
4. Record every attempted configuration, including failures.
5. Do not claim untouched validation from 2024+.
"""
    (DAILY_HUB / "PREFLIGHT.md").write_text(text, encoding="utf-8")
    (DAILY_HUB / "run_manifest.json").write_text(
        json.dumps(
            {
                "family": "mtf_entry_research",
                "job": "xauusd_daily_p75",
                "parent": "daily_p75",
                "book": "S_0_1_0 both cap1",
                "m1_end": M1_END,
                "refresh": REFRESH,
                "research_only": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def write_job_ledger_seed() -> None:
    families = [
        ("hourly_p75", "pass0_registry"),
        ("hourly_p75", "pass1_xauusd_pilot"),
        ("daily_p75", "queued"),
        ("hourly_p75", "queued_remaining_instruments"),
        ("yearly_orb", "queued"),
        ("plain_v2b", "queued"),
        ("filtered_v2b", "queued"),
        ("monthly_orb_h1", "queued"),
        ("monthly_orb_m1_high_churn", "queued"),
        ("expanded_catalog", "queued"),
    ]
    rows = []
    for family, status in families:
        rows.append({"job": family, "status": status, "instrument": "XAUUSD" if "xauusd" in status or status.startswith("pass") else "universe"})
    pd.DataFrame(rows).to_csv(HUB / "JOB_LEDGER.csv", index=False)


def bars_from_m1(symbol: str, df: pd.DataFrame, source: str) -> Tuple[List[Bar], List[AuditBar]]:
    bars: List[Bar] = []
    abars: List[AuditBar] = []
    opens = df["open"].to_numpy(float)
    highs = df["high"].to_numpy(float)
    lows = df["low"].to_numpy(float)
    closes = df["close"].to_numpy(float)
    volumes = df["volume"].to_numpy(float) if "volume" in df.columns else np.zeros(len(df))
    index = df.index
    for i in range(len(df)):
        iso = pd.Timestamp(index[i]).isoformat()
        bars.append(
            Bar(
                instrument=symbol,
                timeframe="1m",
                ts=iso,
                open=float(opens[i]),
                high=float(highs[i]),
                low=float(lows[i]),
                close=float(closes[i]),
                volume=float(volumes[i] or 0.0),
                complete=True,
                source=source,
            )
        )
        abars.append(AuditBar(ts=iso, open=float(opens[i]), high=float(highs[i]), low=float(lows[i]), close=float(closes[i])))
    return bars, abars


def run_hourly_ka() -> Dict:
    frame, source = load_hourly_frame("XAUUSD")
    bars, abars = bars_from_frame("XAUUSD", frame, source)
    # Reuse the banked hourly driver into its own state tree, then copy metrics.
    metrics = run_hourly_p75("XAUUSD", "both", 1, bars, abars, source)
    (HUB / "HOURLY_KA.json").write_text(json.dumps(metrics, indent=2, default=str), encoding="utf-8")
    return metrics


def _run_m1_config(payload: Dict) -> Dict:
    symbol = payload["symbol"]
    sid = payload["sid"]
    state_root = Path(payload["state_root"])
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(Path(payload["m1"]))
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="mtf_parent_entry",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=int(payload.get("max_contracts") or 1),
        max_open_orders=16,
        config_json=json.dumps(payload["config"], sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    tick = float(payload["tick"])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=tick,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={symbol: tick},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    opens = m1["open"].to_numpy(float)
    highs = m1["high"].to_numpy(float)
    lows = m1["low"].to_numpy(float)
    closes = m1["close"].to_numpy(float)
    volumes = m1["volume"].to_numpy(float)
    index = m1.index
    abars: List[AuditBar] = []
    last_ts = ""
    last_close = 0.0
    source = payload["m1"]
    for i in range(len(m1)):
        iso = pd.Timestamp(index[i]).isoformat()
        engine.process_bar(
            Bar(
                instrument=symbol,
                timeframe="1m",
                ts=iso,
                open=float(opens[i]),
                high=float(highs[i]),
                low=float(lows[i]),
                close=float(closes[i]),
                volume=float(volumes[i] or 0.0),
                complete=True,
                source=source,
            )
        )
        abars.append(AuditBar(ts=iso, open=float(opens[i]), high=float(highs[i]), low=float(lows[i]), close=float(closes[i])))
        last_ts = iso
        last_close = float(closes[i])
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid, mark_open_ts=last_ts, mark_open_price=last_close)
    audit = audit_units(
        name=sid,
        slug=sid,
        source=fills_path,
        bar_source=Path(payload["m1"]),
        bars=abars,
        units=units,
        instrument=symbol,
        notes="MTF parent entry Engine+PaperBroker M1",
        output_root=Path(payload.get("audit_root") or (HUB / "audits")) / sid,
        fee_per_unit=float(payload["fee"]),
    )
    causal = causality_check(state_root)
    entries = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    refresh_net = 0.0
    refresh_units = 0
    point_value = float(POINT_VALUES[symbol])
    start_ts = pd.Timestamp(REFRESH).tz_localize(NY)
    for unit in units:
        ts = pd.Timestamp(unit.entry_ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        if ts >= start_ts:
            refresh_net += unit.points * point_value - float(payload["fee"])
            refresh_units += 1
    opp_log = Path(payload["config"].get("opportunity_log") or "")
    n_arm = 0
    if opp_log.exists():
        log = pd.read_csv(opp_log)
        n_arm = int((log["event"] == "arm").sum()) if not log.empty else 0
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "pattern_id": payload["config"].get("pattern_id"),
        "entry_model": payload["config"].get("entry_model"),
        "risk_model": payload["config"].get("risk_model"),
        "h1_ema_n": payload["config"].get("h1_ema_n"),
        "lag_ma_n": payload["config"].get("lag_ma_n"),
        "trades": entries,
        "units": int(audit.units),
        "net_usd": float(audit.net_usd),
        "stress_dd_usd": float(audit.intrabar_mtm_dd_usd),
        "close_mtm_dd_usd": float(audit.close_mtm_dd_usd),
        "ns": _ns(float(audit.net_usd), float(audit.intrabar_mtm_dd_usd)),
        "refresh_net_usd": refresh_net,
        "refresh_units": refresh_units,
        "parent_opportunities": n_arm,
        "exp_per_opp": (float(audit.net_usd) / n_arm) if n_arm else 0.0,
        "causality_violations": causal["violations"],
        "n_bars": int(len(m1)),
        "status": "complete",
    }
    metrics_path.write_text(json.dumps(row, indent=2), encoding="utf-8")
    log_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument=symbol,
        hub_path=str(state_root),
        net_usd=row["net_usd"],
        stress_dd_usd=row["stress_dd_usd"],
        close_mtm_dd_usd=row["close_mtm_dd_usd"],
        ns=row["ns"],
        trades=row["trades"],
        notes="mtf_entry_research M1 Engine",
        meta=row,
    )
    return row


def planned_pilot_configs(cache: Path, screen: str = "full", parent: str = "hourly_p75", tick: float = 0.05) -> List[Dict]:
    configs = []
    base = {
        "parent": parent,
        "exec_timeframe": "1m",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": tick,
        "pattern_cache": str(cache),
    }
    configs.append({**base, "pattern_id": "", "entry_model": "E0", "risk_model": "R0"})
    for pid in PASS1_PATTERNS:
        configs.append({**base, "pattern_id": pid, "entry_model": "E1", "risk_model": "R0"})
        if screen in {"full", "r1"}:
            configs.append({**base, "pattern_id": pid, "entry_model": "E1", "risk_model": "R1"})
        if screen == "full" and pid in E2:
            configs.append({**base, "pattern_id": pid, "entry_model": "E2", "risk_model": "R0"})
        if screen == "full" and pid in E3:
            configs.append({**base, "pattern_id": pid, "entry_model": "E3", "risk_model": "R0"})
    return configs


def run_pilot(workers: int = 2, screen: str = "e1r0") -> List[Dict]:
    spec = UNIVERSE[0]
    m1_path = Path(spec["m1"])
    cache = cache_path(HUB, "XAUUSD", "1m")
    m1 = load_m1_csv(m1_path)
    if not cache_ready(cache, n_bars=len(m1)):
        print("building pattern cache", cache, "bars", len(m1), flush=True)
        write_pattern_cache(cache, m1, metal=True, progress=lambda msg: print(msg, flush=True))
        print("pattern cache ready", cache, flush=True)
    del m1
    configs = planned_pilot_configs(cache, screen=screen)
    payloads = []
    for cfg in configs:
        sid = f"xauusd_h1p75_{cfg['entry_model']}_{cfg['risk_model']}_{cfg['pattern_id'] or 'original'}"
        cfg = dict(cfg)
        cfg["opportunity_log"] = str(HUB / "opps" / f"{sid}.csv")
        payloads.append(
            {
                "symbol": "XAUUSD",
                "sid": sid,
                "state_root": str(HUB / "states" / sid),
                "m1": str(m1_path),
                "tick": spec["tick"],
                "fee": spec["fee"],
                "config": cfg,
            }
        )
    pd.DataFrame(
        [{"sid": p["sid"], **p["config"], "status": "queued"} for p in payloads]
    ).to_csv(HUB / "PILOT_MATRIX.csv", index=False)
    results = []
    if workers <= 1:
        for payload in payloads:
            try:
                row = _run_m1_config(payload)
                results.append(row)
                print("done", payload["sid"], row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
            except Exception as exc:
                results.append({"strategy_id": payload["sid"], "status": "failed", "error": repr(exc)})
                print("failed", payload["sid"], repr(exc), flush=True)
            _write_progress(results, len(payloads))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_m1_config, p): p["sid"] for p in payloads}
            for fut in as_completed(futs):
                sid = futs[fut]
                try:
                    row = fut.result()
                    results.append(row)
                    print("done", sid, row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
                except Exception as exc:
                    results.append({"strategy_id": sid, "status": "failed", "error": repr(exc), "trace": traceback.format_exc()[-1500:]})
                    print("failed", sid, repr(exc), flush=True)
                _write_progress(results, len(payloads))
    pd.DataFrame(results).to_csv(HUB / "PILOT_RESULTS.csv", index=False)
    return results


def _write_progress(results: List[Dict], total: int, path: Optional[Path] = None) -> None:
    dest = path or (HUB / "PROGRESS.json")
    dest.write_text(
        json.dumps({"done": len(results), "total": total, "latest": results[-1] if results else {}}, indent=2, default=str),
        encoding="utf-8",
    )


def last_complete_ny_date(m1: pd.DataFrame) -> str:
    ny = m1.index.tz_convert(NY)
    complete = ny[(ny.hour == 23) & (ny.minute == 59)]
    if len(complete) == 0:
        return str(ny.max().date())
    return str(complete.max().date())


def load_daily_bars(symbol: str, end_date: str = M1_END) -> Tuple[List[Bar], List[AuditBar], str]:
    path = Path(DAILY_FILES[symbol])
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last")
    df = df[df["date"] <= pd.Timestamp(end_date)]
    bars: List[Bar] = []
    for _, r in df.iterrows():
        ts = pd.Timestamp(r["date"]).tz_localize(NY).isoformat()
        bars.append(
            Bar(
                instrument=symbol,
                timeframe="1d",
                ts=ts,
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume", 0.0) or 0.0),
                complete=True,
                source=str(path),
            )
        )
    abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
    return bars, abars, str(path)


def run_daily_ka(symbol: str = "XAUUSD", hub: Optional[Path] = None, end_date: str = M1_END) -> Dict:
    hub = Path(hub) if hub is not None else DAILY_HUB
    spec = next(row for row in UNIVERSE if row["symbol"] == symbol)
    bars, abars, source = load_daily_bars(symbol, end_date=end_date)
    sid = f"{symbol.lower()}_d1p75_ka_both_cap1"
    state_root = hub / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1d",
        max_contracts=1,
        max_open_orders=16,
        config_json=json.dumps(
            {
                "timeframe": "1d",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": False,
                "long_only": False,
                "sides": "both",
                "tp1_qty": 0,
                "tp2_qty": 1,
                "runner_qty": 0,
                "tp1_r": 0.5,
                "tp2_r": 1.0,
                "runner_r": 3.0,
                "max_trades_per_range": 1,
                "stop_r": 1.0,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    tick = float(spec["tick"])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=tick,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={symbol: tick},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    for b in bars:
        engine.process_bar(b)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    last = bars[-1]
    units = units_from_live_fills(fills_path, sid, mark_open_ts=last.ts, mark_open_price=last.close)
    audit = audit_units(
        name=sid,
        slug=sid,
        source=fills_path,
        bar_source=Path(source),
        bars=abars,
        units=units,
        instrument=symbol,
        notes="MTF daily P75 retest-limit KA Engine+PaperBroker",
        output_root=hub / "audits" / sid,
        fee_per_unit=float(spec["fee"]),
    )
    causal = causality_check(state_root)
    entries = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "trades": entries,
        "units": int(audit.units),
        "net_usd": float(audit.net_usd),
        "stress_dd_usd": float(audit.intrabar_mtm_dd_usd),
        "close_mtm_dd_usd": float(audit.close_mtm_dd_usd),
        "ns": _ns(float(audit.net_usd), float(audit.intrabar_mtm_dd_usd)),
        "causality_violations": causal["violations"],
        "n_bars": len(bars),
        "replay_end": last.ts,
        "source": source,
        "end_date": end_date,
        "status": "complete",
    }
    metrics_path.write_text(json.dumps(row, indent=2), encoding="utf-8")
    (hub / "DAILY_KA.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
    log_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument=symbol,
        hub_path=str(state_root),
        net_usd=row["net_usd"],
        stress_dd_usd=row["stress_dd_usd"],
        close_mtm_dd_usd=row["close_mtm_dd_usd"],
        ns=row["ns"],
        trades=row["trades"],
        notes="mtf_entry_research daily KA",
        meta=row,
    )
    return row


def run_daily_pilot(workers: int = 1, screen: str = "e1r0") -> List[Dict]:
    spec = UNIVERSE[0]
    m1_path = Path(spec["m1"])
    cache = cache_path(HUB, "XAUUSD", "1m")
    if not cache_ready(cache):
        m1 = load_m1_csv(m1_path)
        print("building pattern cache", cache, "bars", len(m1), flush=True)
        write_pattern_cache(cache, m1, metal=True, progress=lambda msg: print(msg, flush=True))
        print("pattern cache ready", cache, flush=True)
        del m1
    configs = planned_pilot_configs(cache, screen=screen, parent="daily_p75", tick=float(spec["tick"]))
    payloads = []
    for cfg in configs:
        sid = f"xauusd_d1p75_{cfg['entry_model']}_{cfg['risk_model']}_{cfg['pattern_id'] or 'original'}"
        cfg = dict(cfg)
        cfg["opportunity_log"] = str(DAILY_HUB / "opps" / f"{sid}.csv")
        payloads.append(
            {
                "symbol": "XAUUSD",
                "sid": sid,
                "state_root": str(DAILY_HUB / "states" / sid),
                "m1": str(m1_path),
                "tick": spec["tick"],
                "fee": spec["fee"],
                "config": cfg,
                "audit_root": str(DAILY_HUB / "audits"),
            }
        )
    pd.DataFrame([{"sid": p["sid"], **p["config"], "status": "queued"} for p in payloads]).to_csv(
        DAILY_HUB / "PILOT_MATRIX.csv", index=False
    )
    results = []
    progress_path = DAILY_HUB / "PROGRESS.json"
    if workers <= 1:
        for payload in payloads:
            try:
                row = _run_m1_config(payload)
                results.append(row)
                print("done", payload["sid"], row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
            except Exception as exc:
                results.append({"strategy_id": payload["sid"], "status": "failed", "error": repr(exc)})
                print("failed", payload["sid"], repr(exc), flush=True)
            _write_progress(results, len(payloads), progress_path)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_m1_config, p): p["sid"] for p in payloads}
            for fut in as_completed(futs):
                sid = futs[fut]
                try:
                    row = fut.result()
                    results.append(row)
                    print("done", sid, row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
                except Exception as exc:
                    results.append({"strategy_id": sid, "status": "failed", "error": repr(exc), "trace": traceback.format_exc()[-1500:]})
                    print("failed", sid, repr(exc), flush=True)
                _write_progress(results, len(payloads), progress_path)
    pd.DataFrame(results).to_csv(DAILY_HUB / "PILOT_RESULTS.csv", index=False)
    return results


def write_daily_reports(ka: Dict, results: List[Dict], trial_id: str) -> str:
    e0 = next((r for r in results if r.get("entry_model") == "E0"), {})
    ranked = [r for r in results if r.get("status") == "complete"]
    ranked = sorted(ranked, key=lambda r: float(r.get("exp_per_opp") or -1e18), reverse=True)
    lines = [
        "# MTF entry research — XAUUSD daily P75 M1 catalog",
        "",
        "Research only. No demo change.",
        "",
        f"Daily Engine KA: trades {ka.get('trades')} net {ka.get('net_usd')} stress {ka.get('stress_dd_usd')} N/S {ka.get('ns')}.",
        f"Minute E0: trades {e0.get('trades')} net {e0.get('net_usd')} stress {e0.get('stress_dd_usd')} N/S {e0.get('ns')} exp/opp {e0.get('exp_per_opp')}.",
        "",
        "2024+ refresh is selection-conditioned.",
        "",
        "| Config | Pattern | Entry | Risk | Trades | Opps | Net | Stress | N/S | Exp/opp | Refresh |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in ranked[:25]:
        lines.append(
            "| {strategy_id} | {pattern_id} | {entry_model} | {risk_model} | {trades} | {parent_opportunities} | {net_usd:.1f} | {stress_dd_usd:.1f} | {ns:.2f} | {exp_per_opp:.2f} | {refresh_net_usd:.1f} |".format(
                **{k: (r.get(k) if r.get(k) is not None else "") for k in r}
            )
        )
    stance = "BASELINE RETAIN until a catalog entry beats minute E0 on opportunity expectancy, N/S, and refresh."
    if e0 and ranked and ranked[0].get("entry_model") != "E0" and float(ranked[0].get("exp_per_opp") or 0) > float(e0.get("exp_per_opp") or 0) and float(ranked[0].get("ns") or 0) > float(e0.get("ns") or 0):
        stance = "RESEARCH CANDIDATE only. Best daily row beats minute E0 on exp/opp and N/S; still unpromoted pending remaining families, nulls, and frozen transfer."
    lines.extend(["", f"Stance: {stance}", f"DSR {trial_id}", f"Hub: {DAILY_HUB}"])
    report = "\n".join(lines) + "\n"
    (DAILY_HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (DAILY_HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def write_reports(ka: Dict, results: List[Dict], trial_id: str) -> str:
    ka_ok = int(ka.get("trades") or 0) == KA_TRADES and abs(float(ka.get("net_quote") or ka.get("net_usd") or 0) - KA_NET) < 2.0
    e0 = next((r for r in results if r.get("entry_model") == "E0"), {})
    ranked = [r for r in results if r.get("status") == "complete"]
    ranked = sorted(ranked, key=lambda r: float(r.get("exp_per_opp") or -1e18), reverse=True)
    lines = [
        "# MTF entry research — XAUUSD hourly P75 Pass 1 pilot",
        "",
        "Research only. No demo change.",
        "",
        f"Hourly Engine KA held: {ka_ok}. Trades {ka.get('trades')} net {ka.get('net_quote')} stress {ka.get('stress_dd_quote')} N/S {ka.get('ns')}.",
        f"Minute E0: trades {e0.get('trades')} net {e0.get('net_usd')} stress {e0.get('stress_dd_usd')} N/S {e0.get('ns')} exp/opp {e0.get('exp_per_opp')}.",
        "",
        "2024+ refresh is selection-conditioned.",
        "",
        "| Config | Pattern | Entry | Risk | Trades | Opps | Net | Stress | N/S | Exp/opp | Refresh |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in ranked[:25]:
        lines.append(
            "| {strategy_id} | {pattern_id} | {entry_model} | {risk_model} | {trades} | {parent_opportunities} | {net_usd:.1f} | {stress_dd_usd:.1f} | {ns:.2f} | {exp_per_opp:.2f} | {refresh_net_usd:.1f} |".format(
                **{k: (r.get(k) if r.get(k) is not None else "") for k in r}
            )
        )
    stance = "BASELINE RETAIN until a catalog entry beats minute E0 on opportunity expectancy, N/S, and refresh without relying on smaller-stop size inflation."
    if e0 and ranked and ranked[0].get("entry_model") != "E0" and float(ranked[0].get("exp_per_opp") or 0) > float(e0.get("exp_per_opp") or 0) and float(ranked[0].get("ns") or 0) > float(e0.get("ns") or 0):
        stance = "RESEARCH CANDIDATE only. Best Pass-1 row beats minute E0 on exp/opp and N/S; still unpromoted pending remaining families, nulls, and frozen transfer."
    lines.extend(["", f"Stance: {stance}", f"DSR {trial_id}", f"Hub: {HUB}"])
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def planned_cfd_daily_configs(cache: Path, tick: float) -> List[Dict]:
    configs = []
    base = {
        "parent": "daily_p75",
        "exec_timeframe": "1m",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": tick,
        "pattern_cache": str(cache),
    }
    configs.append({**base, "pattern_id": "", "entry_model": "E0", "risk_model": "R0", "sid_tail": "original"})
    for pid in PASS1_PATTERNS:
        if pid in CFD_LONG_MA_SKIP:
            continue
        configs.append({**base, "pattern_id": pid, "entry_model": "E1", "risk_model": "R0", "sid_tail": pid})
    configs.append({**base, "pattern_id": "ema_pullback_long", "entry_model": "E1", "risk_model": "R0", "sid_tail": "ema_pullback_long"})
    configs.append({**base, "pattern_id": "kama_flip_long", "entry_model": "E1", "risk_model": "R0", "sid_tail": "kama_flip_long"})
    for n in CFD_H1_EMA_LAGS:
        configs.append({**base, "pattern_id": "h1_ema_lag", "entry_model": "E1", "risk_model": "R0", "h1_ema_n": int(n), "sid_tail": f"h1_ema{n}_lag"})
    for n in CFD_M1_EMA_LAGS:
        configs.append({**base, "pattern_id": "ema300_lag", "entry_model": "E1", "risk_model": "R0", "lag_ma_kind": "ema", "lag_ma_n": int(n), "sid_tail": f"ema{n}_lag"})
    for n in CFD_M1_SMA_LAGS:
        configs.append({**base, "pattern_id": "ema300_lag", "entry_model": "E1", "risk_model": "R0", "lag_ma_kind": "sma", "lag_ma_n": int(n), "sid_tail": f"sma{n}_lag"})
    return configs


def ensure_cfd_pattern_cache(symbol: str, m1_path: Path, metal: bool) -> Path:
    cache = cache_path(HUB, symbol, "1m")
    m1 = load_m1_csv(m1_path)
    if not cache_ready(cache, n_bars=len(m1)):
        print("building pattern cache", cache, "bars", len(m1), flush=True)
        write_pattern_cache(cache, m1, metal=metal, progress=lambda msg: print(symbol, msg, flush=True))
        print("pattern cache ready", cache, flush=True)
    if not long_ma_ready(cache):
        print("building long MA cache", cache, flush=True)
        write_long_ma_cache(cache, m1)
        print("long MA cache ready", cache, flush=True)
    del m1
    return cache


def run_cfd_daily_symbol(symbol: str, workers: int = 1) -> Tuple[Dict, List[Dict]]:
    spec = next(row for row in UNIVERSE if row["symbol"] == symbol)
    m1_path = Path(spec["m1"])
    m1 = load_m1_csv(m1_path)
    end_date = last_complete_ny_date(m1)
    del m1
    ka = run_daily_ka(symbol, hub=CFD_DAILY_HUB / symbol.lower(), end_date=end_date)
    print(symbol, "daily KA", ka.get("trades"), ka.get("net_usd"), ka.get("stress_dd_usd"), ka.get("ns"), "end", end_date, flush=True)
    cache = ensure_cfd_pattern_cache(symbol, m1_path, metal=bool(spec["metal"]))
    configs = planned_cfd_daily_configs(cache, tick=float(spec["tick"]))
    payloads = []
    hub = CFD_DAILY_HUB / symbol.lower()
    hub.mkdir(parents=True, exist_ok=True)
    for cfg in configs:
        sid_tail = cfg.pop("sid_tail")
        sid = f"{symbol.lower()}_d1p75_{cfg['entry_model']}_{cfg['risk_model']}_{sid_tail}"
        cfg = dict(cfg)
        cfg["opportunity_log"] = str(hub / "opps" / f"{sid}.csv")
        payloads.append(
            {
                "symbol": symbol,
                "sid": sid,
                "state_root": str(hub / "states" / sid),
                "m1": str(m1_path),
                "tick": spec["tick"],
                "fee": spec["fee"],
                "config": cfg,
                "audit_root": str(hub / "audits"),
            }
        )
    pd.DataFrame([{"sid": p["sid"], **p["config"], "status": "queued"} for p in payloads]).to_csv(hub / "PILOT_MATRIX.csv", index=False)
    results = []
    progress_path = hub / "PROGRESS.json"
    if workers <= 1:
        for payload in payloads:
            try:
                row = _run_m1_config(payload)
                results.append(row)
                print("done", payload["sid"], row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
            except Exception as exc:
                results.append({"strategy_id": payload["sid"], "symbol": symbol, "status": "failed", "error": repr(exc)})
                print("failed", payload["sid"], repr(exc), flush=True)
            _write_progress(results, len(payloads), progress_path)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_m1_config, p): p["sid"] for p in payloads}
            for fut in as_completed(futs):
                sid = futs[fut]
                try:
                    row = fut.result()
                    results.append(row)
                    print("done", sid, row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
                except Exception as exc:
                    results.append({"strategy_id": sid, "symbol": symbol, "status": "failed", "error": repr(exc), "trace": traceback.format_exc()[-1500:]})
                    print("failed", sid, repr(exc), flush=True)
                _write_progress(results, len(payloads), progress_path)
    pd.DataFrame(results).to_csv(hub / "PILOT_RESULTS.csv", index=False)
    return ka, results


def write_cfd_daily_reports(kas: Dict[str, Dict], results_by_symbol: Dict[str, List[Dict]], trial_id: str) -> str:
    lines = [
        "# MTF entry research — CFD daily P75 M1 catalog",
        "",
        "Research only. No demo change.",
        "",
        "Index CFDs: NAS100, SPX500, US30. EMA/MA entries use longer periods than the M1 Pass-1 defaults.",
        "2024+ refresh is selection-conditioned.",
        "",
    ]
    any_candidate = False
    for symbol in CFD_DAILY_SYMBOLS:
        ka = kas.get(symbol) or {}
        results = results_by_symbol.get(symbol) or []
        e0 = next((r for r in results if r.get("entry_model") == "E0"), {})
        ranked = [r for r in results if r.get("status") == "complete"]
        ranked = sorted(ranked, key=lambda r: float(r.get("exp_per_opp") or -1e18), reverse=True)
        lines.extend(
            [
                f"## {symbol}",
                "",
                f"Daily Engine KA: trades {ka.get('trades')} net {ka.get('net_usd')} stress {ka.get('stress_dd_usd')} N/S {ka.get('ns')} end {ka.get('end_date')}.",
                f"Minute E0: trades {e0.get('trades')} net {e0.get('net_usd')} stress {e0.get('stress_dd_usd')} N/S {e0.get('ns')} exp/opp {e0.get('exp_per_opp')}.",
                "",
                "| Config | Pattern | Entry | Risk | Trades | Opps | Net | Stress | N/S | Exp/opp | Refresh |",
                "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in ranked[:15]:
            lines.append(
                "| {strategy_id} | {pattern_id} | {entry_model} | {risk_model} | {trades} | {parent_opportunities} | {net_usd:.1f} | {stress_dd_usd:.1f} | {ns:.2f} | {exp_per_opp:.2f} | {refresh_net_usd:.1f} |".format(
                    **{k: (r.get(k) if r.get(k) is not None else "") for k in r}
                )
            )
        if e0 and ranked and ranked[0].get("entry_model") != "E0" and float(ranked[0].get("exp_per_opp") or 0) > float(e0.get("exp_per_opp") or 0) and float(ranked[0].get("ns") or 0) > float(e0.get("ns") or 0):
            any_candidate = True
            lines.append("")
            lines.append(f"{symbol} leader beats minute E0 on exp/opp and N/S.")
        lines.append("")
    stance = "BASELINE RETAIN until a catalog entry beats minute E0 on opportunity expectancy and N/S."
    if any_candidate:
        stance = "RESEARCH CANDIDATE only. At least one CFD daily row beats minute E0 on exp/opp and N/S; still unpromoted pending remaining families, nulls, and frozen transfer."
    lines.extend([f"Stance: {stance}", f"DSR {trial_id}", f"Hub: {CFD_DAILY_HUB}"])
    report = "\n".join(lines) + "\n"
    (CFD_DAILY_HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (CFD_DAILY_HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def main_cfd_daily(args: argparse.Namespace) -> None:
    complete_path = CFD_DAILY_HUB / "RUN_COMPLETE.json"
    if complete_path.exists() and not args.ka_only and not args.cache_only:
        print("cfd daily P75 already complete; not rerunning or emailing", complete_path, flush=True)
        return
    CFD_DAILY_HUB.mkdir(parents=True, exist_ok=True)
    (CFD_DAILY_HUB / "run_manifest.json").write_text(
        json.dumps(
            {
                "family": "mtf_entry_research",
                "job": "cfd_daily_p75",
                "parent": "daily_p75",
                "book": "S_0_1_0 both cap1",
                "symbols": list(CFD_DAILY_SYMBOLS),
                "refresh": REFRESH,
                "long_ma": {
                    "ema_pullback_long": [100, 400],
                    "kama_flip_long": 50,
                    "h1_ema_lag": list(CFD_H1_EMA_LAGS),
                    "m1_ema_lag": list(CFD_M1_EMA_LAGS),
                    "m1_sma_lag": list(CFD_M1_SMA_LAGS),
                },
                "research_only": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    update_job_ledger("running_cfd", instrument="NAS100/SPX500/US30")
    trial_id = f"TRL-MTF-ENTRY-CFD-D1P75-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    append_dsr(
        trial_id,
        "CFD daily P75 both cap1 on NAS100/SPX500/US30; catalog E1/R0 with longer EMA/MA periods; daily KA clipped to last complete M1 NY date",
        instrument="NAS100/SPX500/US30",
    )
    rid = begin_run(
        run_class="sweep",
        variant_slug="mtf_entry_cfd_daily_p75",
        instrument="NAS100,SPX500,US30",
        hub_path=str(CFD_DAILY_HUB),
        dsr_trial_id=trial_id,
        meta={"pilot": args.pilot, "symbols": list(CFD_DAILY_SYMBOLS), "parent": "daily_p75"},
    )
    try:
        kas: Dict[str, Dict] = {}
        results_by_symbol: Dict[str, List[Dict]] = {}
        for symbol in CFD_DAILY_SYMBOLS:
            if args.ka_only:
                spec = next(row for row in UNIVERSE if row["symbol"] == symbol)
                m1 = load_m1_csv(Path(spec["m1"]))
                end_date = last_complete_ny_date(m1)
                del m1
                kas[symbol] = run_daily_ka(symbol, hub=CFD_DAILY_HUB / symbol.lower(), end_date=end_date)
                print(symbol, "daily KA", kas[symbol], flush=True)
                continue
            if args.cache_only:
                spec = next(row for row in UNIVERSE if row["symbol"] == symbol)
                ensure_cfd_pattern_cache(symbol, Path(spec["m1"]), metal=bool(spec["metal"]))
                continue
            ka, results = run_cfd_daily_symbol(symbol, workers=max(1, args.workers))
            kas[symbol] = ka
            results_by_symbol[symbol] = results
        if args.ka_only or args.cache_only:
            complete_run(rid, notes="cfd daily ka/cache only")
            print(json.dumps({"kas": kas, "cache_only": bool(args.cache_only)}, indent=2, default=str))
            return
        report = write_cfd_daily_reports(kas, results_by_symbol, trial_id)
        mark_dsr(trial_id)
        e0 = next((r for r in (results_by_symbol.get("NAS100") or []) if r.get("entry_model") == "E0"), {})
        complete_run(
            rid,
            net_usd=float(e0.get("net_usd") or 0),
            stress_dd_usd=float(e0.get("stress_dd_usd") or 0),
            ns=float(e0.get("ns") or 0),
            trades=int(e0.get("trades") or 0),
        )
        (CFD_DAILY_HUB / "RUN_COMPLETE.json").write_text(json.dumps({"complete": True, "symbols": list(CFD_DAILY_SYMBOLS), "trial_id": trial_id}, indent=2), encoding="utf-8")
        update_job_ledger("cfd_complete", instrument="NAS100/SPX500/US30")
        if args.email:
            send_job_email("potions: MTF entry CFD daily P75 complete", report)
        print(report)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_job_email("potions: MTF entry CFD daily P75 crashed", traceback.format_exc()[-2500:])
        raise


def main_daily(args: argparse.Namespace) -> None:
    complete_path = DAILY_HUB / "RUN_COMPLETE.json"
    if complete_path.exists() and not args.ka_only and not args.cache_only:
        print("xauusd daily P75 already complete; not rerunning or emailing", complete_path, flush=True)
        return
    DAILY_HUB.mkdir(parents=True, exist_ok=True)
    write_daily_preflight()
    update_job_ledger("running_xauusd")
    trial_id = f"TRL-MTF-ENTRY-XAUUSD-D1P75-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    append_dsr(
        trial_id,
        "XAUUSD daily P75 both cap1 catalog LTF entries on M1; E0/E1 R0; daily KA clipped to 2026-03-31; remaining instruments after XAUUSD",
    )
    rid = begin_run(
        run_class="sweep",
        variant_slug="mtf_entry_xauusd_daily_p75",
        instrument="XAUUSD",
        hub_path=str(DAILY_HUB),
        dsr_trial_id=trial_id,
        meta={"pilot": args.pilot, "patterns": PASS1_PATTERNS, "parent": "daily_p75"},
    )
    try:
        ka = run_daily_ka("XAUUSD")
        print("daily KA", ka.get("trades"), ka.get("net_usd"), ka.get("stress_dd_usd"), ka.get("ns"), flush=True)
        if args.ka_only:
            complete_run(rid, net_usd=float(ka.get("net_usd") or 0), stress_dd_usd=float(ka.get("stress_dd_usd") or 0), ns=float(ka.get("ns") or 0), trades=int(ka.get("trades") or 0))
            print(json.dumps(ka, indent=2, default=str))
            return
        results = run_daily_pilot(workers=max(1, args.workers), screen=args.screen)
        report = write_daily_reports(ka, results, trial_id)
        mark_dsr(trial_id)
        e0 = next((r for r in results if r.get("entry_model") == "E0"), {})
        complete_run(
            rid,
            net_usd=float(e0.get("net_usd") or 0),
            stress_dd_usd=float(e0.get("stress_dd_usd") or 0),
            ns=float(e0.get("ns") or 0),
            trades=int(e0.get("trades") or 0),
        )
        (DAILY_HUB / "RUN_COMPLETE.json").write_text(json.dumps({"complete": True, "n": len(results), "trial_id": trial_id}, indent=2), encoding="utf-8")
        update_job_ledger("xauusd_complete")
        if args.email:
            send_job_email("potions: MTF entry XAUUSD daily P75 complete", report)
        print(report)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_job_email("potions: MTF entry daily P75 crashed", traceback.format_exc()[-2500:])
        raise


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", default="xauusd_hourly_p75")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--registry-only", action="store_true")
    parser.add_argument("--ka-only", action="store_true")
    parser.add_argument("--cache-only", action="store_true")
    parser.add_argument("--screen", default="e1r0", choices=["e1r0", "r1", "full"])
    args = parser.parse_args(argv)

    HUB.mkdir(parents=True, exist_ok=True)
    if args.pilot == "xauusd_daily_p75":
        main_daily(args)
        return
    if args.pilot == "cfd_daily_p75":
        main_cfd_daily(args)
        return
    if args.pilot != "xauusd_hourly_p75":
        raise SystemExit(f"unknown pilot {args.pilot}")
    write_preflight()
    write_entry_registry(HUB / "ENTRY_PATTERN_REGISTRY.csv")
    write_entry_registry(REPO / "data" / "docs" / "hp_catalog" / "ENTRY_PATTERN_REGISTRY.csv")
    inventory_universe()
    write_job_ledger_seed()
    if args.registry_only:
        print("registry written", HUB / "ENTRY_PATTERN_REGISTRY.csv")
        return

    trial_id = f"TRL-MTF-ENTRY-XAUUSD-H1P75-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    append_dsr(
        trial_id,
        "Pass-1 catalog LTF entries on frozen XAUUSD hourly P75 both cap1; E0/E1/E2/E3; R0/R1; M1 Engine+PaperBroker; KA 874/174311/-22958",
    )
    rid = begin_run(
        run_class="sweep",
        variant_slug="mtf_entry_xauusd_hourly_p75_pass1",
        instrument="XAUUSD",
        hub_path=str(HUB),
        dsr_trial_id=trial_id,
        meta={"pilot": args.pilot, "patterns": PASS1_PATTERNS},
    )
    try:
        ka = run_hourly_ka()
        print("hourly KA", ka.get("trades"), ka.get("net_quote"), ka.get("stress_dd_quote"), ka.get("ns"), flush=True)
        if args.ka_only:
            complete_run(rid, net_usd=float(ka.get("net_quote") or 0), stress_dd_usd=float(ka.get("stress_dd_quote") or 0), ns=float(ka.get("ns") or 0), trades=int(ka.get("trades") or 0))
            print(json.dumps(ka, indent=2, default=str))
            return
        if args.cache_only:
            spec = UNIVERSE[0]
            m1 = load_m1_csv(Path(spec["m1"]))
            cache = cache_path(HUB, "XAUUSD", "1m")
            if not cache_ready(cache, n_bars=len(m1)):
                write_pattern_cache(cache, m1, metal=True, progress=lambda msg: print(msg, flush=True))
            complete_run(rid, notes="pattern cache only")
            print("cache ready", cache, flush=True)
            return
        results = run_pilot(workers=max(1, args.workers), screen=args.screen)
        report = write_reports(ka, results, trial_id)
        mark_dsr(trial_id)
        e0 = next((r for r in results if r.get("entry_model") == "E0"), {})
        complete_run(
            rid,
            net_usd=float(e0.get("net_usd") or 0),
            stress_dd_usd=float(e0.get("stress_dd_usd") or 0),
            ns=float(e0.get("ns") or 0),
            trades=int(e0.get("trades") or 0),
        )
        (HUB / "RUN_COMPLETE.json").write_text(json.dumps({"complete": True, "n": len(results), "trial_id": trial_id}, indent=2), encoding="utf-8")
        if args.email:
            send_job_email("potions: MTF entry XAUUSD hourly P75 Pass 1 complete", report)
        print(report)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_job_email("potions: MTF entry research crashed", traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
