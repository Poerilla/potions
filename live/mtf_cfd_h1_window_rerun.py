"""Rerun CFD daily P75 lookback entries on completed H1 windows.

Research only. Period counts stay the Pass-1 counts. The indicator is
computed on completed H1 bars, stamped on the M1 bar that completes the
hour, and filled on a later M1 bar.

  python -m live.mtf_cfd_h1_window_rerun --email --workers 2
"""

from __future__ import annotations

import argparse
import json
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .mtf_entry.cache import load_m1_csv, save_pattern_block
from .mtf_entry.patterns import detect_pass1_events
from .mtf_entry_research import UNIVERSE, _run_m1_config
from .notify_email import send_email
from .run_ledger import complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research" / "daily_p75" / "cfd_h1_windows"
M1_HUB = REPO / "live" / "state" / "mtf_entry_research" / "daily_p75" / "cfd"
DSR_ID = "TRL-MTF-CFD-D1P75-H1-WINDOWS-20261226"
LEDGER_ID = "brl_519af4564d8f"
SYMBOLS = ("NAS100", "SPX500", "US30")
H1_WINDOW_PATTERNS = (
    "supertrend_flip",
    "donchian_breakout",
    "rsi_reclaim",
    "rsi2_reversion",
    "stoch_reclaim",
    "willr_reclaim",
    "macd_cross",
    "roc_zero",
    "cci_reclaim",
    "nr7_breakout",
    "bb_squeeze",
    "ttm_squeeze",
    "bb_rejection",
    "zscore_reversal",
    "obv_confirm",
    "mfi_reclaim",
    "cmf_cross",
    "failed_breakout",
    "spring_upthrust",
    "flag_pennant",
    "rectangle_breakout",
    "fisher_turn",
)


def build_h1(m1: pd.DataFrame) -> pd.DataFrame:
    """Completed clock-hour bars. The completing M1 index is stored as complete_i."""
    idx = m1.index
    hour = idx.floor("h")
    minute = idx.minute
    next_hour = np.empty(len(m1), dtype=bool)
    next_hour[:-1] = hour[1:] != hour[:-1]
    next_hour[-1] = False
    complete = (minute == 59) | next_hour
    # Drop a trailing hour that never completed.
    rows = []
    start = 0
    for i in range(len(m1)):
        if not complete[i]:
            continue
        block = m1.iloc[start : i + 1]
        rows.append(
            {
                "ts": hour[i],
                "open": float(block["open"].iloc[0]),
                "high": float(block["high"].max()),
                "low": float(block["low"].min()),
                "close": float(block["close"].iloc[-1]),
                "volume": float(block["volume"].fillna(0.0).sum()),
                "complete_i": int(i),
            }
        )
        start = i + 1
    return pd.DataFrame(rows)


def write_h1_cache(symbol: str, m1: pd.DataFrame, metal: bool) -> Path:
    cache = HUB / "pattern_cache" / ("%s_h1" % symbol.lower())
    cache.mkdir(parents=True, exist_ok=True)
    h1 = build_h1(m1)
    h1_df = h1.set_index("ts")[["open", "high", "low", "close", "volume"]]
    print(symbol, "H1 bars", len(h1_df), "from M1", len(m1), flush=True)
    events = detect_pass1_events(h1_df, metal=metal, progress=lambda msg: print(symbol, msg, flush=True))
    n = len(m1)
    complete_i = h1["complete_i"].to_numpy(int)
    for pid in H1_WINDOW_PATTERNS:
        src = events[pid]
        block = {
            "long": np.zeros(n, dtype=bool),
            "short": np.zeros(n, dtype=bool),
            "long_stop": np.full(n, np.nan),
            "short_stop": np.full(n, np.nan),
            "long_retest": np.full(n, np.nan),
            "short_retest": np.full(n, np.nan),
            "long_trigger": np.full(n, np.nan),
            "short_trigger": np.full(n, np.nan),
        }
        for key in block:
            values = np.asarray(src[key])
            block[key][complete_i] = values
        save_pattern_block(cache, pid, block)
    (cache / "META.json").write_text(json.dumps({"n": n, "h1_bars": int(len(h1)), "patterns": list(H1_WINDOW_PATTERNS)}, indent=2), encoding="utf-8")
    return cache


def _m1_metrics(symbol: str, pattern_id: str) -> Dict:
    sid = "%s_d1p75_E1_R0_%s" % (symbol.lower(), pattern_id)
    path = M1_HUB / symbol.lower() / "states" / sid / "metrics.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _payload(symbol: str, pattern_id: str, cache: Path, tick: float, m1_path: Path) -> Dict:
    sid = "%s_d1p75_E1_R0_%s_h1win" % (symbol.lower(), pattern_id)
    hub = HUB / symbol.lower()
    return {
        "symbol": symbol,
        "sid": sid,
        "state_root": str(hub / "states" / sid),
        "m1": str(m1_path),
        "tick": tick,
        "fee": 0.0,
        "audit_root": str(hub / "audits"),
        "config": {
            "parent": "daily_p75",
            "exec_timeframe": "1m",
            "pattern_id": pattern_id,
            "entry_model": "E1",
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": 1,
            "qty": 1,
            "tick": tick,
            "pattern_cache": str(cache),
            "opportunity_log": str(hub / "opps" / ("%s.csv" % sid)),
        },
    }


def _differs(m1: Dict, h1: Dict) -> bool:
    keys = ("trades", "net_usd", "exp_per_opp", "ns")
    return any(abs(float(h1.get(k) or 0) - float(m1.get(k) or 0)) > 1e-6 for k in keys)


def _beats_m1(m1: Dict, h1: Dict) -> bool:
    return float(h1.get("exp_per_opp") or 0) > float(m1.get("exp_per_opp") or 0) and float(h1.get("ns") or 0) > float(m1.get("ns") or 0)


def write_report(rows: List[Dict]) -> str:
    differed = [r for r in rows if r["differs"]]
    beat = [r for r in rows if r["h1_beats_m1"]]
    lines = [
        "CFD daily P75 lookback entries on H1 windows",
        "",
        "Research only. Hub: %s" % HUB,
        "Same daily P75 parent, E1/R0, and Pass-1 period counts. Indicators are computed on completed H1 bars.",
        "Baseline is the banked M1-window book for the same instrument and pattern.",
        "Rows: %d. Different from M1: %d. H1 beats its M1 book on both opportunity expectancy and N/S: %d."
        % (len(rows), len(differed), len(beat)),
        "",
        "Symbol | Pattern | M1 trades | M1 net | M1 N/S | M1 exp/opp | H1 trades | H1 net | H1 N/S | H1 exp/opp | Differs | H1 beats M1",
    ]
    for row in rows:
        lines.append(
            "%s | %s | %s | $%.1f | %.2f | $%.2f | %s | $%.1f | %.2f | $%.2f | %s | %s"
            % (
                row["symbol"],
                row["pattern_id"],
                row["m1_trades"],
                row["m1_net"],
                row["m1_ns"],
                row["m1_exp"],
                row["h1_trades"],
                row["h1_net"],
                row["h1_ns"],
                row["h1_exp"],
                "yes" if row["differs"] else "no",
                "yes" if row["h1_beats_m1"] else "no",
            )
        )
    stance = "RESEARCH ONLY. H1 windows change the lookback books; no promotion from this comparison."
    if not differed:
        stance = "RESEARCH ONLY. H1 windows did not change trades, net, expectancy, or N/S versus the M1 books."
    lines.extend(["", "2024+ refresh is selection-conditioned.", "Stance: %s" % stance, "DSR %s" % DSR_ID, "Ledger %s" % LEDGER_ID])
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    pd.DataFrame(rows).to_csv(HUB / "summary.csv", index=False)
    return report


def _mark_dsr(status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def run(email: bool = False, workers: int = 2) -> List[Dict]:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "run_manifest.json").write_text(
        json.dumps(
            {
                "family": "mtf_cfd_h1_window_rerun",
                "dsr": DSR_ID,
                "ledger": LEDGER_ID,
                "patterns": list(H1_WINDOW_PATTERNS),
                "preflight": str(HUB / "PREFLIGHT.md"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    payloads = []
    for symbol in SYMBOLS:
        spec = next(row for row in UNIVERSE if row["symbol"] == symbol)
        m1_path = Path(spec["m1"])
        cache = HUB / "pattern_cache" / ("%s_h1" % symbol.lower())
        meta = cache / "META.json"
        if not meta.exists():
            m1 = load_m1_csv(m1_path)
            cache = write_h1_cache(symbol, m1, metal=bool(spec["metal"]))
            del m1
        for pattern_id in H1_WINDOW_PATTERNS:
            payloads.append(_payload(symbol, pattern_id, cache, float(spec["tick"]), m1_path))
    results = []
    if workers <= 1:
        for payload in payloads:
            row = _run_m1_config(payload)
            results.append(row)
            print("done", row.get("strategy_id"), row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_m1_config, payload): payload["sid"] for payload in payloads}
            for fut in as_completed(futs):
                row = fut.result()
                results.append(row)
                print("done", row.get("strategy_id"), row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
    by_sid = {r["strategy_id"]: r for r in results}
    rows = []
    for symbol in SYMBOLS:
        for pattern_id in H1_WINDOW_PATTERNS:
            m1 = _m1_metrics(symbol, pattern_id)
            h1 = by_sid["%s_d1p75_E1_R0_%s_h1win" % (symbol.lower(), pattern_id)]
            rows.append(
                {
                    "symbol": symbol,
                    "pattern_id": pattern_id,
                    "m1_trades": m1.get("trades"),
                    "m1_net": float(m1.get("net_usd") or 0),
                    "m1_ns": float(m1.get("ns") or 0),
                    "m1_exp": float(m1.get("exp_per_opp") or 0),
                    "h1_trades": h1.get("trades"),
                    "h1_net": float(h1.get("net_usd") or 0),
                    "h1_ns": float(h1.get("ns") or 0),
                    "h1_exp": float(h1.get("exp_per_opp") or 0),
                    "h1_causality": h1.get("causality_violations"),
                    "differs": _differs(m1, h1),
                    "h1_beats_m1": _beats_m1(m1, h1),
                }
            )
    report = write_report(rows)
    _mark_dsr("peek_complete")
    if email:
        send_email(subject="potions: CFD daily P75 H1-window lookback rerun", body=report)
    return rows


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--cache-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.cache_only:
            for symbol in SYMBOLS:
                spec = next(row for row in UNIVERSE if row["symbol"] == symbol)
                cache = HUB / "pattern_cache" / ("%s_h1" % symbol.lower())
                if (cache / "META.json").exists():
                    print("cache ready", cache, flush=True)
                    continue
                m1 = load_m1_csv(Path(spec["m1"]))
                write_h1_cache(symbol, m1, metal=bool(spec["metal"]))
            return
        rows = run(email=args.email, workers=args.workers)
        best = max(rows, key=lambda r: r["h1_ns"])
        complete_run(
            LEDGER_ID,
            net_usd=best["h1_net"],
            ns=best["h1_ns"],
            trades=best["h1_trades"],
            notes="CFD daily P75 H1-window lookback rerun versus banked M1 books",
        )
        print("wrote", HUB, flush=True)
    except Exception:
        fail_run(LEDGER_ID, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: CFD daily P75 H1-window rerun crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
