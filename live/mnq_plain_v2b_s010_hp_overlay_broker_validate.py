"""Broker-like Engine+PaperBroker HP overlay validate for MNQ plain v2b S_0_1_0.

TP2-only book (entry 1, tp1=0, tp2=1, no runner). Take/skip sessions reuse the
S_1_1_0 annotated day features (calendar / HTF / unfiltered streak shadow) so
calendar overlays stay apples-to-apples with the S_1_1_0 study.

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.mnq_plain_v2b_s010_hp_overlay_broker_validate --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import shutil
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notify_email import send_email
from .plain_v2b_s110_hp_overlay_broker_validate import (
    BAR_OVERRIDES,
    FEE,
    OverlaySpec,
    SLIP,
    _load_annotated,
    _nq_mnq_rest,
    _rth,
    _select_dates,
)
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import log_run
from .store import FlatFileStore
from .v2b_sizing_sweep import V2BSizingScenario
from .v2b_strategy_cross_market_replay import (
    MARKETS as V2B_MARKETS,
    _regime_dates,
    load_1m_by_ny_date_any,
)
from .v2b_strategy_replay import AuditBar, fast_intraday_audit, units_from_v2b_fills

REPO = Path(__file__).resolve().parents[1]
CHECK_HUB = REPO / "live" / "state" / "prior_opposed_causal_deep_check"
OUT = CHECK_HUB / "plain_v2b_0_1_0_hp_overlay_broker_validate_mnq"

S010 = V2BSizingScenario(
    slug="S_0_1_0",
    label="0/1/0 (entry 1, TP2 only)",
    entry_qty=1,
    tp1_qty=0,
    tp2_qty=1,
    notes="TP2-only plain v2b book (no TP1, no runner).",
)


def replay(
    *,
    slug: str,
    regime_dates: Sequence[date],
    gby: Dict,
    out: Path,
    start: Optional[date] = None,
    force: bool = True,
) -> Dict[str, float]:
    market = "mnq"
    cfg = V2B_MARKETS[market]
    state_root = out / "states" / slug
    if force and state_root.exists():
        shutil.rmtree(state_root)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    regime_iso = [d.isoformat() for d in regime_dates]
    instance = StrategyInstance(
        strategy_id=slug,
        strategy_type="v2b_scaleout",
        version="v1",
        instrument=cfg.instrument,
        broker_instrument=cfg.instrument,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=int(S010.entry_qty),
        max_open_orders=64,
        config_json=json.dumps(
            S010.to_config(market, regime_iso, start or cfg.start),
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        **hardened_replay_engine_kwargs(slippage_ticks=SLIP),
    )
    audit_bars: List[AuditBar] = []
    for idx, day in enumerate(regime_dates, start=1):
        df = _rth(gby.get(day), day)
        if df is None or getattr(df, "empty", True):
            continue
        for ts, row in df.iterrows():
            ts_s = pd.Timestamp(ts).isoformat()
            bar = Bar(
                instrument=cfg.instrument,
                timeframe="1m",
                ts=ts_s,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0)),
                complete=True,
                source=str(BAR_OVERRIDES.get(market, cfg.dbn_path)),
            )
            engine.process_bar(bar)
            audit_bars.append(AuditBar(ts_s, bar.open, bar.high, bar.low, bar.close))
        if idx % 250 == 0:
            print(f"  {slug}: {idx}/{len(regime_dates)} sessions", flush=True)
    store.flush_tables()
    fills = state_root / "fills.csv"
    units = units_from_v2b_fills(fills, slug) if fills.exists() else []
    audit = fast_intraday_audit(
        strategy_id=slug,
        state_root=state_root,
        bars=audit_bars,
        units=units,
        instrument=cfg.instrument,
        fee_per_unit=FEE,
    )
    net = float(audit["net_usd"])
    stress = float(audit["intrabar_stress_dd_usd"])
    closed = float(audit["closed_dd_usd"])
    ns = net / abs(stress) if stress else 0.0
    return {
        "regime_days": int(len(regime_dates)),
        "units": int(len(units)),
        "trades": int(len({u.trade_id for u in units})),
        "net_usd": net,
        "closed_dd_usd": closed,
        "intrabar_stress_dd_usd": stress,
        "ns": ns,
        "win_rate": float(audit["win_rate"]),
        "profit_factor": float(audit["profit_factor"]),
        "max_open_units": int(audit["max_open_units"]),
        "state_root": str(state_root),
    }


def run(*, email: bool = False, to: Optional[str] = None, force: bool = True) -> pd.DataFrame:
    market = "mnq"
    specs: List[OverlaySpec] = _nq_mnq_rest(market)
    out = OUT
    out.mkdir(parents=True, exist_ok=True)
    (out / "states").mkdir(parents=True, exist_ok=True)

    cfg = V2B_MARKETS[market]
    bars_path = BAR_OVERRIDES.get(market, cfg.dbn_path)
    print(f"Loading {cfg.instrument} 1m from {bars_path.name}…", flush=True)
    gby = load_1m_by_ny_date_any(bars_path.resolve(), market)
    ann = _load_annotated(market)
    tape_start = pd.Timestamp(ann["entry_ts"].min()).tz_convert("America/New_York").date()
    start = max(cfg.start or tape_start, tape_start, date(2021, 3, 4))
    full_regime = _regime_dates(cfg, gby, start=start)
    tape_end = pd.Timestamp(ann["entry_ts"].max()).tz_convert("America/New_York").date()
    full_regime = [d for d in full_regime if d <= tape_end]
    print(
        f"  baseline regime sessions: {len(full_regime)} "
        f"({start.isoformat()} → {tape_end.isoformat()})",
        flush=True,
    )

    rows: List[Dict] = []
    base_slug = f"{market}_S_0_1_0_baseline"
    print(f"=== {market.upper()} baseline S_0_1_0 ===", flush=True)
    base = replay(
        slug=base_slug,
        regime_dates=full_regime,
        gby=gby,
        out=out,
        start=start,
        force=force,
    )
    rows.append(
        {
            "market": "MNQ",
            "overlay": "baseline",
            "mode": "raw",
            "causal": True,
            "note": "full regime S_0_1_0",
            "hit_sessions": 0,
            **base,
            "d_ns": 0.0,
            "d_net": 0.0,
        }
    )
    print(
        f"  baseline net=${base['net_usd']:.0f} stress=${base['intrabar_stress_dd_usd']:.0f} "
        f"N/S={base['ns']:.2f} trades={base['trades']}",
        flush=True,
    )

    for spec in specs:
        take, n_hit = _select_dates(
            market=market,
            overlay=spec.overlay,
            mode=spec.mode,
            full_regime=full_regime,
        )
        slug = f"{market}_S_0_1_0_{spec.overlay}"
        print(
            f"=== {market.upper()} {spec.overlay} ({spec.mode}, "
            f"causal={spec.causal}, take_days={len(take)}, hit_sessions={n_hit}) ===",
            flush=True,
        )
        if not take:
            print("  SKIP empty take set", flush=True)
            continue
        res = replay(
            slug=slug,
            regime_dates=take,
            gby=gby,
            out=out,
            start=start,
            force=force,
        )
        rows.append(
            {
                "market": "MNQ",
                "overlay": spec.overlay,
                "mode": spec.mode,
                "causal": spec.causal,
                "note": spec.note,
                "hit_sessions": int(n_hit),
                **res,
                "d_ns": res["ns"] - base["ns"],
                "d_net": res["net_usd"] - base["net_usd"],
            }
        )
        print(
            f"  overlay net=${res['net_usd']:.0f} stress=${res['intrabar_stress_dd_usd']:.0f} "
            f"N/S={res['ns']:.2f} (ΔN/S={res['ns']-base['ns']:+.2f}) trades={res['trades']}",
            flush=True,
        )

    df = pd.DataFrame(rows)
    df.to_csv(out / "broker_overlay_results.csv", index=False)

    causal = df[(df["overlay"] != "baseline") & (df["causal"] == True)].copy()  # noqa: E712
    causal = causal.sort_values("d_ns", ascending=False)
    best = causal.iloc[0] if len(causal) else None

    lines = [
        "# MNQ plain ungated v2b S_0_1_0 — broker-like HP overlay validation",
        "",
        "Engine + PaperBroker (`hardened_replay_engine_kwargs`, 1-tick slip, $1.50/unit).",
        "Book: **S_0_1_0** (entry 1, TP2 only). Take/skip from S_1_1_0 annotated day features.",
        "",
        "| Overlay | Mode | Causal? | Days | Trades | Net | Stress | N/S | ΔN/S | ΔNet |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    email_lines = [
        "potions: MNQ plain v2b S_0_1_0 HP overlays — broker-like validate",
        f"Hub: {out}",
        "",
    ]
    for _, r in df.iterrows():
        causal_s = "yes" if r["causal"] else "NO"
        lines.append(
            f"| `{r['overlay']}` | {r['mode']} | {causal_s} | "
            f"{int(r['regime_days'])} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
            f"${r['intrabar_stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['d_ns']:+.2f} | "
            f"${r['d_net']:+,.0f} |"
        )
        if r["overlay"] != "baseline":
            email_lines.append(
                f"{r['overlay']}: N/S {r['ns']:.2f} (Δ{r['d_ns']:+.2f}) "
                f"net ${r['net_usd']:,.0f} causal={causal_s}"
            )
    if best is not None:
        helps = float(best["d_ns"]) > 0
        stance = "HELPS" if helps else "DOES NOT HELP (baseline wins)"
        lines += [
            "",
            "## Best causal by ΔN/S",
            "",
            f"- Stance: **{stance}**",
            f"- **`{best['overlay']}`**: N/S {base['ns']:.2f}→{best['ns']:.2f} "
            f"(Δ{best['d_ns']:+.2f}) net ${base['net_usd']:,.0f}→${best['net_usd']:,.0f}",
            f"- State: `{Path(best['state_root']).relative_to(REPO)}`",
            "",
        ]
        if not helps:
            lines += [
                "All screened causal overlays have **negative** ΔN/S vs ungated S_0_1_0. "
                "Prefer the baseline book; chart the least-harmful overlay only for "
                "apples-to-apples comparison with S_1_1_0.",
                "",
            ]
        email_lines += [
            "",
            f"Stance: {stance}",
            f"BEST causal by ΔN/S: {best['overlay']} N/S {base['ns']:.2f}→{best['ns']:.2f} "
            f"(Δ{best['d_ns']:+.2f}) net ${base['net_usd']:,.0f}→${best['net_usd']:,.0f}",
        ]
    (out / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "EMAIL.txt").write_text("\n".join(email_lines) + "\n", encoding="utf-8")
    if best is not None:
        (out / "BEST.json").write_text(
            json.dumps(
                {
                    "book": "S_0_1_0",
                    "overlay": str(best["overlay"]),
                    "ns": float(best["ns"]),
                    "d_ns": float(best["d_ns"]),
                    "net_usd": float(best["net_usd"]),
                    "baseline_ns": float(base["ns"]),
                    "baseline_net_usd": float(base["net_usd"]),
                    "state_root": str(best["state_root"]),
                    "baseline_state_root": str(base["state_root"]),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    log_run(
        run_class="broker_like",
        variant_slug="plain_v2b_0_1_0_hp_overlay_broker_validate_mnq",
        instrument="MNQ",
        hub_path=str(out.relative_to(REPO)),
        engine="Engine+PaperBroker(v2b_scaleout S_0_1_0)",
        meta={"rows": int(len(df)), "overlays": int((df.overlay != "baseline").sum())},
        notes="MNQ S_0_1_0 HP overlay broker validate",
        command="python -m live.mnq_plain_v2b_s010_hp_overlay_broker_validate",
        net_usd=float(best["net_usd"]) if best is not None else float(base["net_usd"]),
        stress_dd_usd=float(best["intrabar_stress_dd_usd"]) if best is not None else float(base["intrabar_stress_dd_usd"]),
        ns=float(best["ns"]) if best is not None else float(base["ns"]),
        trades=int(best["trades"]) if best is not None else int(base["trades"]),
    )
    if email:
        body = (out / "EMAIL.txt").read_text()
        send_email(
            subject="potions: MNQ plain v2b S_0_1_0 HP overlays — broker validate",
            body=body,
            html=(
                "<html><body><h2>MNQ S_0_1_0 HP overlay validate</h2>"
                f"<pre>{html_lib.escape(body)}</pre></body></html>"
            ),
            to=to,
        )
        print("EMAIL SENT", flush=True)
    return df


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default=None)
    ap.add_argument("--no-force", action="store_true")
    args = ap.parse_args(argv)
    specs = _nq_mnq_rest("mnq")
    print(f"Running MNQ S_0_1_0 with {len(specs)} overlays → {OUT}", flush=True)
    for s in specs:
        print(f"  - {s.overlay} ({s.mode}, causal={s.causal})", flush=True)
    run(email=bool(args.email), to=args.to, force=not args.no_force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
