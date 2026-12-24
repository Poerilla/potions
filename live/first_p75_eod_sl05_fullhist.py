"""Full-history first-P75 ``0_0_1_eod_sl05`` (base EOD @ 0.5R SL) + Thursday filter.

Uses every eligible RTH day on the local 1m tapes for MES/ES/MNQ/NQ, then
re-audits Thursday-only entry units from the same fills (calendar sit-out).

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.first_p75_eod_sl05_fullhist --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .first_p75_oco_data import (
    MARKET_PATHS,
    MIN_RTH_BARS,
    PREFIX,
    REPO,
    ensure_market_csv,
    load_1m_front_rth,
)
from .first_p75_oco_suite import VARIANT_SPECS, hub, run_broker_variant
from .mnq_1m_rth_p75_day_charts import attach_st_p75
from .mnq_first_p75_oco_1r_broker import df_to_bars
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run

NY = "America/New_York"
TAG = "0_0_1_eod_sl05"
SPEC = next(s for s in VARIANT_SPECS if s["tag"] == TAG)
ROOT = REPO / "live" / "state" / "first_p75_oco_eod_sl05_fullhist"
FEE = 1.50
# Thursday = weekday 3 (Mon=0)
THU = 3


def count_elig_rth_days(symbol: str) -> int:
    sym = symbol.upper()
    path = ensure_market_csv(sym)
    prefix = PREFIX[sym]
    raw = pd.read_csv(path, usecols=["ts_event", "symbol", "volume"])
    raw = raw[~raw["symbol"].astype(str).str.contains("-", na=False)].copy()
    raw = raw[raw["symbol"].astype(str).str.startswith(prefix)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw["session"] = raw["ts"].dt.strftime("%Y-%m-%d")
    if sym not in {"NAS100", "SPX500"}:
        leader = (
            raw.groupby(["session", "symbol"], as_index=False)["volume"]
            .sum()
            .sort_values("volume", ascending=False)
            .groupby("session", as_index=False)
            .first()[["session", "symbol"]]
        )
        raw = raw.merge(leader, on=["session", "symbol"], how="inner")
    hm = raw["ts"].dt.hour * 60 + raw["ts"].dt.minute
    rth = raw[(hm >= 9 * 60 + 30) & (hm < 16 * 60)]
    day_counts = rth.groupby("session")["ts"].count()
    min_bars = int(MIN_RTH_BARS.get(sym, 300))
    return int((day_counts >= min_bars).sum())


def thursday_filter_audit(
    *,
    symbol: str,
    base_result: Dict,
    audit_bars: Sequence[AuditBar],
    root: Path,
) -> Dict:
    """Re-audit units whose NY entry weekday is Thursday."""
    sid = str(base_result["strategy_id"])
    fills_path = Path(base_result["fills_path"])
    units = units_from_live_fills(fills_path, sid)
    kept = []
    for u in units:
        et = pd.Timestamp(u.entry_ts)
        if et.tzinfo is None:
            try:
                et = et.tz_localize(NY)
            except Exception:
                pass
        else:
            et = et.tz_convert(NY)
        if int(et.weekday()) != THU:
            continue
        day = et.strftime("%Y-%m-%d")
        if base_result["trade_start"] <= day <= base_result["trade_end"]:
            kept.append(u)

    out_slug = f"{sid}_thu_only"
    trial_meta = {"filter": "Thursday", "base_tag": TAG, "base_run_id": base_result.get("run_id")}
    run_id = begin_run(
        run_class="broker_like",
        variant_slug=out_slug,
        instrument=symbol,
        hub_path=str(hub(symbol, root).relative_to(REPO)),
        engine="Engine+PaperBroker(first_p75_oco_1r)+ThuFilter",
        meta=trial_meta,
    )
    try:
        audit = audit_units(
            name=f"{symbol} first-P75 OCO {TAG} Thursday-only",
            slug=out_slug,
            source=fills_path,
            bar_source="suite_thu_filter",
            bars=list(audit_bars),
            units=kept,
            instrument=symbol,
            notes="post-filter entry weekday=Thursday (NY)",
            output_root=hub(symbol, root) / "audits" / out_slug,
            fee_per_unit=FEE,
        )
        stress = float(audit.intrabar_mtm_dd_usd)
        ns = float(audit.net_usd) / abs(stress) if stress else 0.0
        wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
        result = {
            "symbol": symbol,
            "tag": f"{TAG}_thu",
            "filter": "Thursday",
            "strategy_id": out_slug,
            "trade_start": base_result["trade_start"],
            "trade_end": base_result["trade_end"],
            "days": base_result["days"],
            "trades": int(audit.trades),
            "units": int(audit.units),
            "win_rate": wr,
            "net_usd": float(audit.net_usd),
            "closed_dd_usd": float(audit.close_mtm_dd_usd),
            "stress_dd_usd": stress,
            "ns": ns,
            "base_ns": float(base_result["ns"]),
            "base_net_usd": float(base_result["net_usd"]),
            "base_trades": int(base_result["trades"]),
            "run_id": run_id,
        }
        complete_run(
            run_id,
            net_usd=result["net_usd"],
            stress_dd_usd=result["stress_dd_usd"],
            close_mtm_dd_usd=result["closed_dd_usd"],
            ns=result["ns"],
            trades=result["trades"],
            units=result["units"],
            replay_start=result["trade_start"],
            replay_end=result["trade_end"],
            notes="first_p75_oco 0_0_1_eod_sl05 Thursday-only filter",
            meta=trial_meta,
        )
        return result
    except Exception as e:
        fail_run(run_id, notes=str(e)[:500])
        raise


def run_symbol(symbol: str, *, warmup: int, root: Path, email: bool, to: str) -> Dict:
    days = count_elig_rth_days(symbol)
    if days < 20:
        raise RuntimeError(f"{symbol}: only {days} eligible RTH days")
    print(f"\n===== {symbol} full-hist days={days} tag={TAG} =====", flush=True)
    h = hub(symbol, root)
    h.mkdir(parents=True, exist_ok=True)

    df, chart_sessions = load_1m_front_rth(symbol, warmup, days)
    trade_start, trade_end = chart_sessions[0], chart_sessions[-1]
    print(f"  window {trade_start}→{trade_end} bars={len(df):,}", flush=True)
    print("  ST/P75 …", flush=True)
    df = attach_st_p75(df)
    bars = df_to_bars(df, symbol)
    audit_bars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]

    base_row = run_broker_variant(
        symbol=symbol,
        bars=bars,
        audit_bars=audit_bars,
        trade_start=trade_start,
        trade_end=trade_end,
        days=days,
        spec=SPEC,
        root=root,
    )
    pd.DataFrame([{k: v for k, v in base_row.items() if k != "fill_reasons"}]).to_csv(
        h / "summary.csv", index=False
    )

    thu = thursday_filter_audit(symbol=symbol, base_result=base_row, audit_bars=audit_bars, root=root)

    compare = pd.DataFrame(
        [
            {
                "book": "all_days",
                "trades": base_row["trades"],
                "win_rate": base_row["win_rate"],
                "net_usd": base_row["net_usd"],
                "stress_dd_usd": base_row["stress_dd_usd"],
                "ns": base_row["ns"],
            },
            {
                "book": "thursday_only",
                "trades": thu["trades"],
                "win_rate": thu["win_rate"],
                "net_usd": thu["net_usd"],
                "stress_dd_usd": thu["stress_dd_usd"],
                "ns": thu["ns"],
            },
        ]
    )
    compare.to_csv(h / "thu_filter_compare.csv", index=False)

    md = [
        f"# {symbol} first-P75 `{TAG}` full history",
        "",
        f"- Window: **{trade_start} → {trade_end}** ({days} RTH days)",
        f"- Tape: `{MARKET_PATHS[symbol].name}`",
        "",
        "## All days",
        "",
        f"- Trades **{int(base_row['trades'])}** | WR {float(base_row['win_rate']):.1f}% | "
        f"Net **${float(base_row['net_usd']):,.0f}** | Stress ${float(base_row['stress_dd_usd']):,.0f} | "
        f"N/S **{float(base_row['ns']):.2f}**",
        "",
        "## Thursday-only filter",
        "",
        f"- Trades **{thu['trades']}** | WR {thu['win_rate']:.1f}% | "
        f"Net **${thu['net_usd']:,.0f}** | Stress ${thu['stress_dd_usd']:,.0f} | "
        f"N/S **{thu['ns']:.2f}**",
        "",
        "_Research only. Thursday = NY entry weekday filter on broker fills._",
        "",
    ]
    (h / "SUMMARY.md").write_text("\n".join(md), encoding="utf-8")
    body = "\n".join(md) + f"\nHub: {h}\n"
    (h / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        send_email(
            subject=(
                f"potions: {symbol} {TAG} fullhist N/S {float(base_row['ns']):.2f} "
                f"| Thu N/S {thu['ns']:.2f}"
            ),
            body=body,
            to=to,
        )
    print("\n".join(md), flush=True)
    return {"symbol": symbol, "days": days, "base": base_row, "thu": thu}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="MES,ES,MNQ,NQ")
    ap.add_argument("--warmup-days", type=int, default=60)
    ap.add_argument("--root", default=str(ROOT.relative_to(REPO)))
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    root = Path(args.root)
    if not root.is_absolute():
        root = REPO / root
    root.mkdir(parents=True, exist_ok=True)
    markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]

    results: List[Dict] = []
    failures: List[tuple] = []
    for sym in markets:
        try:
            results.append(
                run_symbol(sym, warmup=args.warmup_days, root=root, email=args.email, to=args.to)
            )
        except Exception:
            err = traceback.format_exc()
            failures.append((sym, err))
            (root / f"FAILED_{sym}.txt").write_text(err, encoding="utf-8")
            print(err, flush=True)
            if args.email:
                try:
                    send_email(subject=f"potions: {sym} {TAG} fullhist FAILED", body=err[-4000:], to=args.to)
                except Exception:
                    pass

    lines = [
        f"# First-P75 `{TAG}` full history + Thursday filter",
        "",
        "| Symbol | Days | All N | All Net | All N/S | Thu N | Thu Net | Thu N/S |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        b, t = r["base"], r["thu"]
        lines.append(
            f"| {r['symbol']} | {r['days']} | {int(b['trades'])} | ${float(b['net_usd']):,.0f} | "
            f"**{float(b['ns']):.2f}** | {t['trades']} | ${t['net_usd']:,.0f} | **{t['ns']:.2f}** |"
        )
    lines += ["", f"Hub: `{root}`", ""]
    rollup = "\n".join(lines)
    (root / "SUMMARY.md").write_text(rollup, encoding="utf-8")
    (root / "EMAIL.txt").write_text(rollup, encoding="utf-8")
    print(rollup, flush=True)
    if args.email and results:
        send_email(
            subject=f"potions: {TAG} fullhist+Thu ({','.join(r['symbol'] for r in results)})",
            body=rollup,
            to=args.to,
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
