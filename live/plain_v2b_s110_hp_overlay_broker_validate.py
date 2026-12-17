"""Broker-like Engine+PaperBroker validation of plain v2b S_1_1_0 HP overlays.

The earlier overlay screen zeroed campaign nets on annotated tapes. This driver
re-runs ``v2b_scaleout`` S_1_1_0 through Engine with ``regime_dates`` restricted
to the causal take/skip sessions derived from those annotations.

Non-causal fill-price proximity gates are either skipped or run as a labeled
proxy (``prior_close_near_ma*``) so the report stays honest.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.plain_v2b_s110_hp_overlay_broker_validate --email
  python -m live.plain_v2b_s110_hp_overlay_broker_validate --set rest --email
  python -m live.plain_v2b_s110_hp_overlay_broker_validate --set all --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notify_email import send_email
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import log_run
from .store import FlatFileStore
from .v2b_sizing_sweep import V2BSizingScenario
from .v2b_strategy_cross_market_replay import (
    MARKETS as V2B_MARKETS,
    _regime_dates,
    load_1m_by_ny_date_any,
)
from .v2b_strategy_cross_market_replay import _rth_bars  # type: ignore
from .v2b_strategy_replay import AuditBar, fast_intraday_audit, units_from_v2b_fills

try:
    from .bars import rth_bars as _rth_bars_dense
except Exception:  # pragma: no cover
    _rth_bars_dense = None

REPO = Path(__file__).resolve().parents[1]
CHECK_HUB = REPO / "live" / "state" / "prior_opposed_causal_deep_check"
OUT_BEST = CHECK_HUB / "plain_v2b_1_1_0_hp_overlay_broker_validate"
OUT_REST = CHECK_HUB / "plain_v2b_1_1_0_hp_overlay_broker_validate_rest"
OUT_ALL = CHECK_HUB / "plain_v2b_1_1_0_hp_overlay_broker_validate_all"
FEE = 1.50
SLIP = 1.0

S110 = V2BSizingScenario(
    slug="S_1_1_0",
    label="1/1/0 (entry 2, no runner)",
    entry_qty=2,
    tp1_qty=1,
    tp2_qty=1,
    notes="Production baseline book.",
)

# Prefer CSV front tapes (DBN v3 / zstd issues on some hosts).
BAR_OVERRIDES = {
    "nq": REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv",
    "mnq": REPO / "mnq" / "raw" / "mnq_1m_20210304_20261114.csv",
    "ym": REPO / "ym" / "raw" / "ym_front_1m_latest.csv",
    "mym": REPO / "mym" / "raw" / "mym_front_1m_latest.csv",
    "es": REPO / "es" / "raw" / "es_front_1m_20100606_20261124.csv",
    "mes": REPO / "mes" / "raw" / "mes_front_1m_20190505_20261124.csv",
}


@dataclass(frozen=True)
class OverlaySpec:
    market: str
    overlay: str
    mode: str  # filter | sitout | filter+sitout
    causal: bool
    note: str


BEST: List[OverlaySpec] = [
    OverlaySpec("nq", "trailing10_weak", "filter", True, "unfiltered shadow trailing-10 avg<0 or PF<1"),
    OverlaySpec("mnq", "pack_streak_OR_trail10", "filter", True, "loss streak≥3 OR trailing10_weak"),
    OverlaySpec("ym", "week_of_month_2", "filter", True, "calendar WoM2"),
    OverlaySpec("mym", "week_of_month_2", "filter", True, "calendar WoM2"),
    OverlaySpec(
        "es",
        "prior_close_near_ma50",
        "filter",
        True,
        "causal proxy for entry_near_ma50: |prior close−SMA50|/ATR14 ≤ 0.25",
    ),
    OverlaySpec(
        "es",
        "entry_near_ma50",
        "filter",
        False,
        "DIAGNOSTIC fill-price proximity — not live-orderable as stated",
    ),
    OverlaySpec(
        "mes",
        "sitout_retest_ma150_or_200",
        "sitout",
        True,
        "skip prior-session MA150/MA200 retest days",
    ),
    OverlaySpec(
        "mes",
        "sitout_near_ma20_OR_retest150_200",
        "sitout",
        False,
        "includes fill-price near-MA20; broker run still useful as upper bound",
    ),
]


def _nq_mnq_rest(market: str) -> List[OverlaySpec]:
    return [
        OverlaySpec(market, "retest_ma150", "filter", True, "prior-session MA150 retest prefer"),
        OverlaySpec(market, "event_nfp", "filter", True, "NFP calendar prefer"),
        OverlaySpec(market, "loss_streak_ge3", "filter", True, "prior completed loss streak ≥3"),
        OverlaySpec(market, "trailing10_weak", "filter", True, "unfiltered shadow trailing-10 avg<0 or PF<1"),
        OverlaySpec(
            market,
            "pack_OR_all_prefers",
            "filter",
            True,
            "OR of retest_ma150 / NFP / streak≥3 / trailing10_weak",
        ),
        OverlaySpec(market, "pack_retest_OR_nfp", "filter", True, "retest_ma150 OR NFP"),
        OverlaySpec(market, "pack_streak_OR_trail10", "filter", True, "loss streak≥3 OR trailing10_weak"),
    ]


def _ym_mym_rest(market: str) -> List[OverlaySpec]:
    return [
        OverlaySpec(market, "event_cpi", "filter", True, "CPI calendar prefer"),
        OverlaySpec(market, "week_of_month_2", "filter", True, "calendar WoM2"),
        OverlaySpec(market, "trailing5_weak", "filter", True, "unfiltered shadow trailing-5 avg<0"),
        OverlaySpec(market, "trailing10_weak", "filter", True, "unfiltered shadow trailing-10 avg<0 or PF<1"),
        OverlaySpec(market, "trailing5_or_10_weak", "filter", True, "trailing5_weak OR trailing10_weak"),
        OverlaySpec(
            market,
            "pack_OR_all_prefers",
            "filter",
            True,
            "OR of CPI / WoM2 / trailing5_or_10_weak",
        ),
        OverlaySpec(market, "pack_cpi_OR_wom2", "filter", True, "CPI OR WoM2"),
    ]


def _es_mes_rest(market: str) -> List[OverlaySpec]:
    return [
        OverlaySpec(
            market,
            "entry_near_ma50",
            "filter",
            False,
            "DIAGNOSTIC fill-price proximity — not live-orderable as stated",
        ),
        OverlaySpec(market, "daily_rsi_30_45", "filter", True, "prior daily RSI bucket 30–45"),
        OverlaySpec(
            market,
            "pack_near_ma50_OR_rsi3045",
            "filter",
            False,
            "entry_near_ma50 (non-causal) OR daily RSI 30–45",
        ),
        OverlaySpec(
            market,
            "sitout_near_ma20",
            "sitout",
            False,
            "DIAGNOSTIC fill-price near-MA20 sit-out",
        ),
        OverlaySpec(
            market,
            "sitout_retest_ma150_or_200",
            "sitout",
            True,
            "skip prior-session MA150/MA200 retest days",
        ),
        OverlaySpec(
            market,
            "sitout_near_ma20_OR_retest150_200",
            "sitout",
            False,
            "near-MA20 sit-out OR retest150/200 sit-out",
        ),
        OverlaySpec(
            market,
            "filter_rsi3045_AND_sitout_near_ma20",
            "filter+sitout",
            False,
            "prefer RSI 30–45 then sit out fill-price near-MA20",
        ),
    ]


def _all_screen_specs() -> List[OverlaySpec]:
    out: List[OverlaySpec] = []
    out.extend(_nq_mnq_rest("nq"))
    out.extend(_nq_mnq_rest("mnq"))
    out.extend(_ym_mym_rest("ym"))
    out.extend(_ym_mym_rest("mym"))
    out.extend(_es_mes_rest("es"))
    out.extend(_es_mes_rest("mes"))
    # Keep the ES causal proxy from the first validate pass.
    out.append(
        OverlaySpec(
            "es",
            "prior_close_near_ma50",
            "filter",
            True,
            "causal proxy for entry_near_ma50: |prior close−SMA50|/ATR14 ≤ 0.25",
        )
    )
    return out


def _done_keys(specs: Sequence[OverlaySpec]) -> Set[Tuple[str, str]]:
    return {(s.market, s.overlay) for s in specs}


def remaining_specs() -> List[OverlaySpec]:
    """Screen overlays not already covered by the first BEST broker validate."""
    done = _done_keys(BEST)
    rest: List[OverlaySpec] = []
    seen: Set[Tuple[str, str]] = set()
    for spec in _all_screen_specs():
        key = (spec.market, spec.overlay)
        if key in done or key in seen:
            continue
        seen.add(key)
        rest.append(spec)
    return rest


def select_specs(which: str) -> List[OverlaySpec]:
    which = which.lower().strip()
    if which == "best":
        return list(BEST)
    if which == "rest":
        return remaining_specs()
    if which == "all":
        # Prefer BEST notes/causal flags when both define the same key.
        by_key = {(s.market, s.overlay): s for s in _all_screen_specs()}
        for s in BEST:
            by_key[(s.market, s.overlay)] = s
        return list(by_key.values())
    raise ValueError(f"unknown set: {which}")


def out_for_set(which: str) -> Path:
    which = which.lower().strip()
    if which == "best":
        return OUT_BEST
    if which == "rest":
        return OUT_REST
    if which == "all":
        return OUT_ALL
    raise ValueError(which)


def _mask(df: pd.DataFrame, overlay: str) -> pd.Series:
    if overlay == "retest_ma150":
        return df["prior_session_retest_ma150"].fillna(False)
    if overlay == "event_nfp":
        return df["is_nfp"].fillna(False)
    if overlay == "loss_streak_ge3":
        return (df["prior_loss_streak"] >= 3).fillna(False)
    if overlay == "trailing10_weak":
        return ((df["trailing10_avg_net"] < 0) | (df["trailing10_pf"] < 1.0)).fillna(False)
    if overlay == "trailing5_weak":
        return (df["trailing5_avg_net"] < 0).fillna(False)
    if overlay == "trailing5_or_10_weak":
        return _mask(df, "trailing5_weak") | _mask(df, "trailing10_weak")
    if overlay == "event_cpi":
        return df["is_cpi"].fillna(False)
    if overlay == "week_of_month_2":
        return (df["week_of_month"] == 2).fillna(False)
    if overlay == "entry_near_ma50":
        return df["entry_near_ma50"].fillna(False)
    if overlay == "entry_near_ma20":
        return df["entry_near_ma20"].fillna(False)
    if overlay == "prior_close_near_ma50":
        dist = (df["prior_rth_close"] - df["sma50"]).abs() / df["atr14"]
        return (dist <= 0.25).fillna(False)
    if overlay == "daily_rsi_30_45":
        return (df["rsi_bucket"] == "rsi_30_45").fillna(False)
    if overlay == "pack_streak_OR_trail10":
        return _mask(df, "loss_streak_ge3") | _mask(df, "trailing10_weak")
    if overlay == "pack_retest_OR_nfp":
        return _mask(df, "retest_ma150") | _mask(df, "event_nfp")
    if overlay == "pack_cpi_OR_wom2":
        return _mask(df, "event_cpi") | _mask(df, "week_of_month_2")
    if overlay == "pack_near_ma50_OR_rsi3045":
        return _mask(df, "entry_near_ma50") | _mask(df, "daily_rsi_30_45")
    if overlay == "sitout_retest_ma150_or_200":
        return (
            df["prior_session_retest_ma150"].fillna(False)
            | df["prior_session_retest_ma200"].fillna(False)
        )
    if overlay == "sitout_near_ma20":
        return _mask(df, "entry_near_ma20")
    if overlay == "sitout_near_ma20_OR_retest150_200":
        return _mask(df, "sitout_near_ma20") | _mask(df, "sitout_retest_ma150_or_200")
    if overlay == "filter_rsi3045_AND_sitout_near_ma20":
        # Prefer mask only; sitout applied in _select_dates for combo mode.
        return _mask(df, "daily_rsi_30_45")
    raise KeyError(overlay)


def _mask_for(market: str, df: pd.DataFrame, overlay: str) -> pd.Series:
    if overlay == "pack_OR_all_prefers":
        if market in ("nq", "mnq"):
            return (
                _mask(df, "retest_ma150")
                | _mask(df, "event_nfp")
                | _mask(df, "loss_streak_ge3")
                | _mask(df, "trailing10_weak")
            )
        if market in ("ym", "mym"):
            return (
                _mask(df, "event_cpi")
                | _mask(df, "week_of_month_2")
                | _mask(df, "trailing5_or_10_weak")
            )
        raise KeyError(f"pack_OR_all_prefers unsupported for {market}")
    return _mask(df, overlay)


def _session_set(df: pd.DataFrame, mask: pd.Series) -> Set[str]:
    return set(df.loc[mask, "session_date"].astype(str))


def _load_annotated(market: str) -> pd.DataFrame:
    path = CHECK_HUB / f"{market}_plain_v2b_1_1_0_ungated" / "annotated_campaigns.csv"
    df = pd.read_csv(path)
    df["session_date"] = df["session_date"].astype(str)
    return df


def _rth(day_df, day: date) -> pd.DataFrame:
    if _rth_bars_dense is not None:
        try:
            return _rth_bars_dense(day_df, day, dense=True)
        except TypeError:
            return _rth_bars_dense(day_df, day)
    return _rth_bars(day_df, day)


def replay(
    *,
    market: str,
    slug: str,
    regime_dates: Sequence[date],
    gby: Dict,
    out: Path,
    start: Optional[date] = None,
    force: bool = True,
) -> Dict[str, float]:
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
        max_contracts=int(S110.entry_qty),
        max_open_orders=64,
        config_json=json.dumps(
            S110.to_config(market, regime_iso, start or cfg.start),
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


def _select_dates(
    *,
    market: str,
    overlay: str,
    mode: str,
    full_regime: Sequence[date],
) -> Tuple[List[date], int]:
    ann = _load_annotated(market)
    if mode == "filter+sitout":
        prefer = _mask_for(market, ann, "daily_rsi_30_45")
        sit = _mask_for(market, ann, "entry_near_ma20")
        take_mask = prefer & ~sit
        hit_sessions = _session_set(ann, prefer)
        take_sessions = _session_set(ann, take_mask)
        take = [d for d in full_regime if d.isoformat() in take_sessions]
        return take, len(hit_sessions)

    m = _mask_for(market, ann, overlay)
    hit_sessions = _session_set(ann, m)
    if mode == "filter":
        take = [d for d in full_regime if d.isoformat() in hit_sessions]
    elif mode == "sitout":
        take = [d for d in full_regime if d.isoformat() not in hit_sessions]
    else:
        raise ValueError(mode)
    return take, len(hit_sessions)


def _load_baseline_cache(path: Path) -> Dict[str, Dict]:
    if not path.exists():
        return {}
    df = pd.read_csv(path)
    out: Dict[str, Dict] = {}
    for _, r in df[df["overlay"] == "baseline"].iterrows():
        out[str(r["market"]).lower()] = {
            "regime_days": int(r["regime_days"]),
            "units": int(r["units"]),
            "trades": int(r["trades"]),
            "net_usd": float(r["net_usd"]),
            "closed_dd_usd": float(r["closed_dd_usd"]),
            "intrabar_stress_dd_usd": float(r["intrabar_stress_dd_usd"]),
            "ns": float(r["ns"]),
            "win_rate": float(r["win_rate"]),
            "profit_factor": float(r["profit_factor"]),
            "max_open_units": int(r["max_open_units"]),
            "state_root": str(r["state_root"]),
        }
    return out


def run(
    *,
    which: str = "best",
    email: bool = False,
    to: Optional[str] = None,
    force: bool = True,
    reuse_baseline: bool = True,
) -> pd.DataFrame:
    out = out_for_set(which)
    specs = select_specs(which)
    out.mkdir(parents=True, exist_ok=True)
    (out / "states").mkdir(parents=True, exist_ok=True)

    baseline_cache = _load_baseline_cache(OUT_BEST / "broker_overlay_results.csv") if reuse_baseline else {}

    by_market: Dict[str, List[OverlaySpec]] = {}
    for spec in specs:
        by_market.setdefault(spec.market, []).append(spec)

    rows: List[Dict] = []
    for market, market_specs in by_market.items():
        cfg = V2B_MARKETS[market]
        bars_path = BAR_OVERRIDES.get(market, cfg.dbn_path)
        print(f"Loading {cfg.instrument} 1m from {bars_path.name}…", flush=True)
        gby = load_1m_by_ny_date_any(bars_path.resolve(), market)
        # Match annotated S_1_1_0 tape / sizing-sweep common window (2021-03-04+).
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

        base_slug = f"{market}_S_1_1_0_baseline"
        if reuse_baseline and market in baseline_cache:
            print(f"=== {market.upper()} baseline (reused from prior validate) ===", flush=True)
            base = dict(baseline_cache[market])
        else:
            print(f"=== {market.upper()} baseline ===", flush=True)
            base = replay(
                market=market,
                slug=base_slug,
                regime_dates=full_regime,
                gby=gby,
                out=out,
                start=start,
                force=force,
            )
        rows.append({
            "market": market.upper(),
            "overlay": "baseline",
            "mode": "raw",
            "causal": True,
            "note": "full regime S_1_1_0",
            "hit_sessions": 0,
            **base,
            "d_ns": 0.0,
            "d_net": 0.0,
        })
        print(
            f"  baseline net=${base['net_usd']:.0f} stress=${base['intrabar_stress_dd_usd']:.0f} "
            f"N/S={base['ns']:.2f} trades={base['trades']}",
            flush=True,
        )

        for spec in market_specs:
            take, n_hit = _select_dates(
                market=market,
                overlay=spec.overlay,
                mode=spec.mode,
                full_regime=full_regime,
            )
            slug = f"{market}_S_1_1_0_{spec.overlay}"
            print(
                f"=== {market.upper()} {spec.overlay} ({spec.mode}, "
                f"causal={spec.causal}, take_days={len(take)}, hit_sessions={n_hit}) ===",
                flush=True,
            )
            if not take:
                print("  SKIP empty take set", flush=True)
                continue
            res = replay(
                market=market,
                slug=slug,
                regime_dates=take,
                gby=gby,
                out=out,
                start=start,
                force=force,
            )
            rows.append({
                "market": market.upper(),
                "overlay": spec.overlay,
                "mode": spec.mode,
                "causal": spec.causal,
                "note": spec.note,
                "hit_sessions": int(n_hit),
                **res,
                "d_ns": res["ns"] - base["ns"],
                "d_net": res["net_usd"] - base["net_usd"],
            })
            print(
                f"  overlay net=${res['net_usd']:.0f} stress=${res['intrabar_stress_dd_usd']:.0f} "
                f"N/S={res['ns']:.2f} (ΔN/S={res['ns']-base['ns']:+.2f}) trades={res['trades']}",
                flush=True,
            )

    df = pd.DataFrame(rows)
    df.to_csv(out / "broker_overlay_results.csv", index=False)
    _write_report(df, out=out, which=which)
    log_run(
        run_class="broker_like",
        variant_slug=f"plain_v2b_s110_hp_overlay_broker_validate_{which}",
        instrument="NQ,MNQ,YM,MYM,ES,MES",
        hub_path=str(out.relative_to(REPO)),
        engine="Engine+PaperBroker(v2b_scaleout S_1_1_0)",
        meta={"rows": int(len(df)), "set": which, "overlays": int((df.overlay != "baseline").sum())},
        notes=f"Broker-like HP overlay validation set={which}",
        command=f"python -m live.plain_v2b_s110_hp_overlay_broker_validate --set {which}",
        net_usd=float(df[df.overlay != "baseline"]["net_usd"].sum()) if len(df) else 0.0,
    )
    if email:
        body = (out / "EMAIL.txt").read_text()
        send_email(
            subject=f"potions: plain v2b S_1_1_0 HP overlays — broker-like validate ({which})",
            body=body,
            html=(
                f"<html><body><h2>broker-like HP overlay validate ({which})</h2>"
                f"<pre>{html_lib.escape(body)}</pre></body></html>"
            ),
            to=to,
        )
        print("EMAIL SENT", flush=True)
    return df


def _write_report(df: pd.DataFrame, *, out: Path, which: str) -> None:
    lines = [
        f"# Plain ungated v2b S_1_1_0 — broker-like HP overlay validation ({which})",
        "",
        "Engine + PaperBroker (`hardened_replay_engine_kwargs`, 1-tick slip, $1.50/unit).",
        "Take/skip sessions derived from annotated features; fills re-simulated.",
        "",
        "| Market | Overlay | Mode | Causal? | Days | Trades | Net | Stress | N/S | ΔN/S | ΔNet |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    email = [
        f"potions: plain v2b S_1_1_0 HP overlays — broker-like validate ({which})",
        f"Hub: {out}",
        "",
    ]
    for _, r in df.iterrows():
        causal = "yes" if r["causal"] else "NO"
        lines.append(
            f"| {r['market']} | `{r['overlay']}` | {r['mode']} | {causal} | "
            f"{int(r['regime_days'])} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
            f"${r['intrabar_stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['d_ns']:+.2f} | "
            f"${r['d_net']:+,.0f} |"
        )
        if r["overlay"] != "baseline":
            email.append(
                f"{r['market']} {r['overlay']}: N/S {r['ns']:.2f} (Δ{r['d_ns']:+.2f}) "
                f"net ${r['net_usd']:,.0f} causal={causal}"
            )
    lines += [
        "",
        "## Notes",
        "",
        "- `entry_near_ma50` / near-MA20 sit-outs use fill-price distance → **not** promotion-ready.",
        "- `prior_close_near_ma50` is the causal stand-in for ES.",
        "- Trailing/streak gates advance on the **unfiltered** annotated shadow (precomputed take days).",
        "- Packs that mix fill-price proximity are labeled causal=NO even if other legs are causal.",
        "",
    ]
    for market, g in df.groupby("market", sort=False):
        lines.append(f"### {market}")
        lines.append("")
        for _, r in g.iterrows():
            if r["overlay"] == "baseline":
                continue
            lines.append(f"- `{r['overlay']}`: {r['note']}")
        lines.append("")
    (out / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email += ["", "Full table: SUMMARY.md / broker_overlay_results.csv"]
    (out / "EMAIL.txt").write_text("\n".join(email) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--set",
        dest="which",
        choices=("best", "rest", "all"),
        default="best",
        help="best=first pass; rest=remaining screen overlays; all=full screen+proxy",
    )
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default=None)
    ap.add_argument("--no-force", action="store_true")
    ap.add_argument(
        "--no-reuse-baseline",
        action="store_true",
        help="Re-sim full-regime baselines instead of reusing prior validate CSV",
    )
    args = ap.parse_args(argv)
    specs = select_specs(args.which)
    print(
        f"Running set={args.which} with {len(specs)} overlays "
        f"→ {out_for_set(args.which)}",
        flush=True,
    )
    for s in specs:
        print(f"  - {s.market.upper()} {s.overlay} ({s.mode}, causal={s.causal})", flush=True)
    run(
        which=args.which,
        email=args.email,
        to=args.to,
        force=not args.no_force,
        reuse_baseline=not args.no_reuse_baseline,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
