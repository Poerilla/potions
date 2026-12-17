"""Broker-like rare SMA150 prior-opposed: always risk 20% of capital, no caps.

Takes **all** frozen rare campaigns (not first-two/year). Each session is sized so
prior-session OR-width × PV ≈ 20% of running capital. No max-qty / annual limits.
Qty schedule compounds with a frozen linear P&L proxy; Engine+PaperBroker then
replays the sized rare sleeve. Capital path is walked from *actual* broker nets.

Paper/research only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from .notify_email import send_email
from .nq_v2b_prior_opposed_replay import run as run_prior_opposed_replay
from .prior_opposed_causal_deep_check import load_campaigns, load_rth_daily, score
from .rare_prior_session_sma150_retest_prior_opposed import (
    CONDITION,
    DATASETS,
    REPLAY_CONFIG,
    REPO,
    build_session_feature_gate,
)
from .run_ledger import begin_run, complete_run, fail_run

HUB_PARENT = REPO / "live" / "state" / "rare_prior_session_sma150_retest_prior_opposed"
OUT = HUB_PARENT / "always_20pct_of_capital_broker"
STAKE_PCT = 20.0
START_CAPITAL = {"MNQ": 20_000.0, "NQ": 200_000.0}
POINT_VALUE = {"MNQ": 2.0, "NQ": 20.0}
SELECTED = {
    "MNQ": HUB_PARENT / "selected_campaigns_mnq_refresh_20261114.csv",
    "NQ": HUB_PARENT / "selected_campaigns_nq_extended_2010_2026.csv",
}


@dataclass
class Plan:
    market: str
    seq: int
    year: int
    campaign_id: str
    session_date: str
    entry_ts: str
    frozen_net_usd: float
    frozen_units: int
    capital_before: float
    stake_pct: float
    stake_usd: float
    or_width_pts: float
    risk_per_contract_usd: float
    entry_qty: int
    tp1_qty: int
    tp2_qty: int
    runner_qty: int
    planned_net_proxy_usd: float
    capital_after_proxy: float
    available_at_ts: str
    feature_session_date: str


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _book_shape(entry_qty: int) -> Tuple[int, int, int]:
    entry_qty = max(1, int(entry_qty))
    scale_qty = max(1, int(math.floor(entry_qty / 5.0 + 0.5)))
    while 2 * scale_qty > entry_qty and scale_qty > 1:
        scale_qty -= 1
    if 2 * scale_qty > entry_qty:
        return 0, 0, entry_qty
    return scale_qty, scale_qty, entry_qty - 2 * scale_qty


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _load_selected(market: str) -> pd.DataFrame:
    df = pd.read_csv(SELECTED[market])
    df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True)
    df["session_date"] = pd.to_datetime(df["session_date"]).dt.strftime("%Y-%m-%d")
    df["year"] = df["entry_ts"].dt.tz_convert("America/New_York").dt.year
    df["net_usd"] = pd.to_numeric(df["net_usd"], errors="coerce").fillna(0.0)
    df["units"] = pd.to_numeric(df["units"], errors="coerce").fillna(5).astype(int)
    df["or_width_pts"] = (
        pd.to_numeric(df["prior_rth_high"], errors="coerce")
        - pd.to_numeric(df["prior_rth_low"], errors="coerce")
    ).abs().clip(lower=1e-6)
    return df.sort_values("entry_ts").reset_index(drop=True)


def build_plans(market: str, campaigns: pd.DataFrame, gate: pd.DataFrame) -> List[Plan]:
    gate = gate.copy()
    gate["session_date"] = gate["session_date"].astype(str)
    gate_by = gate.set_index("session_date")
    capital = float(START_CAPITAL[market])
    pv = float(POINT_VALUE[market])
    plans: List[Plan] = []
    for seq, row in enumerate(campaigns.itertuples(index=False), start=1):
        stake = capital * STAKE_PCT / 100.0
        risk_1 = float(row.or_width_pts) * pv
        entry_qty = max(1, int(math.floor(stake / risk_1 + 1e-12)))
        tp1, tp2, runner = _book_shape(entry_qty)
        # Linear proxy from frozen 5u tape for next-stake compounding only.
        planned_net = float(row.net_usd) * (entry_qty / float(max(int(row.units), 1)))
        session = str(row.session_date)
        avail = getattr(row, "daily_available_at", None)
        feat = getattr(row, "feature_session_date", "")
        if session in gate_by.index:
            g = gate_by.loc[session]
            if isinstance(g, pd.DataFrame):
                g = g.iloc[0]
            avail = g.get("feature_available_at") or avail
            feat = g.get("feature_session_date") or feat
        if pd.isna(avail) or avail is None or str(avail) in ("", "NaT", "nan"):
            raise KeyError("%s missing available_at for %s" % (market, session))
        plan = Plan(
            market=market,
            seq=seq,
            year=int(row.year),
            campaign_id=str(row.campaign_id),
            session_date=session,
            entry_ts=pd.Timestamp(row.entry_ts).isoformat(),
            frozen_net_usd=float(row.net_usd),
            frozen_units=int(row.units),
            capital_before=capital,
            stake_pct=STAKE_PCT,
            stake_usd=stake,
            or_width_pts=float(row.or_width_pts),
            risk_per_contract_usd=risk_1,
            entry_qty=entry_qty,
            tp1_qty=int(tp1),
            tp2_qty=int(tp2),
            runner_qty=int(runner),
            planned_net_proxy_usd=planned_net,
            capital_after_proxy=capital + planned_net,
            available_at_ts=str(pd.Timestamp(avail)),
            feature_session_date=str(feat or ""),
        )
        plans.append(plan)
        capital = plan.capital_after_proxy
        if capital <= 0:
            # Flatten remaining sizes to 1 lot if ruined under proxy — still record.
            capital = max(capital, 1.0)
    return plans


def plans_to_overrides(plans: Sequence[Plan]) -> Dict[str, Dict[str, object]]:
    out: Dict[str, Dict[str, object]] = {}
    for p in plans:
        out[p.session_date] = {
            "entry_qty": p.entry_qty,
            "tp1_qty": p.tp1_qty,
            "tp2_qty": p.tp2_qty,
            "available_at_ts": p.available_at_ts,
            "feature_session_date": p.feature_session_date,
            "feature": CONDITION,
            "policy": "always_20pct_of_capital_uncapped",
            "stake_pct": STAKE_PCT,
            "seq": p.seq,
        }
    return out


def replay_market(market: str, plans: Sequence[Plan], *, force: bool) -> Dict[str, object]:
    cfg = REPLAY_CONFIG[market.lower()]
    overrides = plans_to_overrides(plans)
    (OUT / ("session_sizing_overrides_%s.json" % market.lower())).write_text(
        json.dumps(overrides, indent=2) + "\n", encoding="utf-8"
    )
    pd.DataFrame([asdict(p) for p in plans]).to_csv(
        OUT / ("attempt_plan_%s.csv" % market.lower()), index=False
    )
    root = OUT / "replays" / market.lower()
    rid = begin_run(
        run_class="broker_like",
        variant_slug="rare_sma150_always_20pct_of_capital_%s" % market.lower(),
        instrument=market,
        hub_path=str(OUT),
        notes="Always 20%% of capital; all rare campaigns; uncapped qty.",
        meta={
            "n_campaigns": len(plans),
            "start_capital": START_CAPITAL[market],
            "max_entry_qty_planned": max(p.entry_qty for p in plans),
            "stake_pct": STAKE_PCT,
        },
    )
    try:
        result = run_prior_opposed_replay(
            root,
            force=force,
            market=market.lower(),
            start=cfg["start"],
            dbn_path=Path(cfg["minute_bars"]),
            daily_path=Path(cfg["daily"]),
            st_fills_path=Path(cfg["st_fills"]),
            st_orders_path=Path(cfg["st_orders"]),
            gate_mode="resting_limit",
            prior_opposite_only=True,
            book="S_1_1_3",
            session_gate_dates=sorted(overrides),
            session_sizing_overrides=overrides,
            strategy_id_override="%s_rare_sma150_always_20pct" % market.lower(),
        )
        complete_run(
            rid,
            net_usd=result.net_usd,
            stress_dd_usd=result.stress_dd_usd,
            close_mtm_dd_usd=result.closed_dd_usd,
            ns=result.net_stress,
            trades=result.trades,
            units=result.units,
        )
        return {
            "market": market,
            "campaigns": result.trades,
            "units": result.units,
            "net_usd": result.net_usd,
            "stress_dd_usd": result.stress_dd_usd,
            "closed_dd_usd": result.closed_dd_usd,
            "ns": result.net_stress,
            "win_rate_pct": result.win_rate_pct,
            "profit_factor": result.profit_factor,
            "causality_violations": result.causality_violations,
            "state_root": str(result.state_root),
            "run_id": rid,
            "max_entry_qty": max(p.entry_qty for p in plans),
        }
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def walk_and_score(market: str, plans: Sequence[Plan], state_root: Path) -> Tuple[pd.DataFrame, Dict[str, object]]:
    camps = load_campaigns(Path(state_root) / "unit_trades.csv").copy()
    camps["session_date"] = pd.to_datetime(camps["entry_ts"], utc=True).dt.tz_convert(
        "America/New_York"
    ).dt.strftime("%Y-%m-%d")
    by_session = {str(r.session_date): r for r in camps.itertuples(index=False)}
    metrics = score(camps["net_usd"])
    capital = float(START_CAPITAL[market])
    peak = capital
    max_dd = 0.0
    rows: List[Dict[str, object]] = []
    for p in plans:
        if p.session_date not in by_session:
            raise KeyError("missing broker campaign %s %s" % (market, p.session_date))
        br = by_session[p.session_date]
        net = float(br.net_usd)
        capital_before = capital
        capital += net
        peak = max(peak, capital)
        dd = (capital - peak) / peak if peak else 0.0
        max_dd = min(max_dd, dd)
        rows.append(
            {
                "market": market,
                "seq": p.seq,
                "year": p.year,
                "session_date": p.session_date,
                "campaign_id": p.campaign_id,
                "entry_qty": p.entry_qty,
                "stake_usd": p.stake_usd,
                "risk_per_contract_usd": p.risk_per_contract_usd,
                "capital_before_plan": p.capital_before,
                "capital_before_actual": capital_before,
                "broker_net_usd": net,
                "broker_units": int(br.units),
                "outcome": "W" if net > 0 else "L",
                "net_over_stake": net / p.stake_usd if p.stake_usd else 0.0,
                "hit_20pct_or_more": bool(net >= 0.20 * capital_before),
                "capital_after": capital,
            }
        )
    path = pd.DataFrame(rows)
    wins = path[path["broker_net_usd"] > 0]
    losses = path[path["broker_net_usd"] <= 0]
    hit20 = int(path["hit_20pct_or_more"].sum())
    extra = {
        "ending_capital": capital,
        "max_dd_pct": 100.0 * max_dd,
        "n": len(path),
        "wins": int((path["broker_net_usd"] > 0).sum()),
        "losses": int((path["broker_net_usd"] <= 0).sum()),
        "win_rate_pct": 100.0 * float(metrics["wr"]),
        "profit_factor": float(metrics["pf"]) if math.isfinite(float(metrics["pf"])) else None,
        "avg_win": float(wins["broker_net_usd"].mean()) if len(wins) else 0.0,
        "avg_loss": float(losses["broker_net_usd"].mean()) if len(losses) else 0.0,
        "median_net_over_stake": float(path["net_over_stake"].median()),
        "mean_net_over_stake": float(path["net_over_stake"].mean()),
        "pct_trades_ge_20pct_capital": 100.0 * hit20 / len(path) if len(path) else 0.0,
        "n_trades_ge_20pct_capital": hit20,
        "total_return_pct": 100.0 * (capital / START_CAPITAL[market] - 1.0),
        "score_net": float(metrics["net"]),
        "score_closed_dd": float(metrics["closed_dd"]),
    }
    return path, extra


def render_report(summaries: Sequence[Mapping[str, object]], paths: pd.DataFrame) -> str:
    lines = [
        "# Rare SMA150 — always 20% of capital (uncapped) broker-like",
        "",
        "All rare prior-session SMA150 retest / prior-opposed campaigns. Each trade sized so "
        "prior-session OR-width × point-value ≈ **20% of running capital**. No annual trade "
        "limit and **no contract cap**.",
        "",
        "Qty schedule compounds with a frozen linear P&L proxy; metrics below use Engine+"
        "PaperBroker fills. Paper/research only.",
        "",
        "## Headlines",
        "",
        "| Market | Start | End | Total return | Camps | WR | PF | Net | Stress | N/S | Max DD | ≥20% of capital hits | Median net/stake | Max qty |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in summaries:
        pf = s.get("profit_factor")
        pf_s = ("%.2f" % float(pf)) if pf is not None and math.isfinite(float(pf)) else "inf"
        lines.append(
            "| %s | $%.0f | $%.0f | **%.1f%%** | %d | **%.1f%%** | **%s** | $%.0f | $%.0f | **%.2f** | %.1f%% | %d/%d (%.0f%%) | %.2f | %d |"
            % (
                s["market"],
                float(START_CAPITAL[str(s["market"])]),
                float(s["ending_capital"]),
                float(s["total_return_pct"]),
                int(s["campaigns"]),
                float(s["win_rate_pct"]),
                pf_s,
                float(s["net_usd"]),
                float(s["stress_dd_usd"]),
                float(s["ns"]),
                float(s["max_dd_pct"]),
                int(s["n_trades_ge_20pct_capital"]),
                int(s["campaigns"]),
                float(s["pct_trades_ge_20pct_capital"]),
                float(s["median_net_over_stake"]),
                int(s["max_entry_qty"]),
            )
        )
    lines += [
        "",
        "## Readout",
        "",
        "- **Win rate / PF** are on the sized broker sleeve (all rare campaigns).",
        "- **≥20% of capital hits** counts trades whose broker net ≥ 20% of capital *before* that trade — "
        "i.e. whether the sized book actually delivered a ≥20% capital step.",
        "- Median net/stake ≪ 1 means stop-risk sizing does **not** typically monetize a full +20% win.",
        "",
        "## Per-trade path (abbrev)",
        "",
        "| Market | # | Year | Qty | Stake | Net | Net/stake | ≥20%? | Capital after |",
        "|---|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for r in paths.itertuples(index=False):
        lines.append(
            "| %s | %d | %d | %d | $%.0f | $%.0f | %.2f | %s | $%.0f |"
            % (
                r.market,
                int(r.seq),
                int(r.year),
                int(r.entry_qty),
                float(r.stake_usd),
                float(r.broker_net_usd),
                float(r.net_over_stake),
                "Y" if r.hit_20pct_or_more else "n",
                float(r.capital_after),
            )
        )
    lines += [
        "",
        "## Stance",
        "",
        "- RESEARCH ONLY. Uncapped 20%-of-capital sizing is a stress/sensitivity study, not a demo rule.",
        "- Compare to capped annual ladder hub `annual_two_trade_20pct_broker/` and stress-matched "
        "size-up experiment.",
        "",
        "Hub: `%s`" % OUT,
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, force: bool = False, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("START always-20%%-of-capital uncapped broker (MNQ+NQ)")
    summaries: List[Dict[str, object]] = []
    path_frames: List[pd.DataFrame] = []
    try:
        for market in ("MNQ", "NQ"):
            _progress("Planning %s" % market)
            campaigns = _load_selected(market)
            dataset_key = REPLAY_CONFIG[market.lower()]["source_dataset"]
            dataset = next(d for d in DATASETS if d.key == dataset_key)
            gate = build_session_feature_gate(load_rth_daily(dataset.rth_daily_path))
            plans = build_plans(market, campaigns, gate)
            _progress(
                "%s n=%d max_qty=%d proxy_end=$%.0f"
                % (
                    market,
                    len(plans),
                    max(p.entry_qty for p in plans),
                    plans[-1].capital_after_proxy,
                )
            )
            _progress("REPLAY %s" % market)
            summary = replay_market(market, plans, force=force)
            path, extra = walk_and_score(market, plans, Path(summary["state_root"]))
            path.to_csv(OUT / ("capital_path_%s.csv" % market.lower()), index=False)
            summary.update(extra)
            summaries.append(summary)
            path_frames.append(path)
            _progress(
                "DONE %s WR=%.1f%% PF=%s net=$%.0f end=$%.0f (≥20%% hits %d/%d)"
                % (
                    market,
                    float(summary["win_rate_pct"]),
                    summary.get("profit_factor"),
                    float(summary["net_usd"]),
                    float(summary["ending_capital"]),
                    int(summary["n_trades_ge_20pct_capital"]),
                    int(summary["campaigns"]),
                )
            )

        paths = pd.concat(path_frames, ignore_index=True)
        paths.to_csv(OUT / "capital_paths_all.csv", index=False)
        pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)
        report = render_report(summaries, paths)
        (OUT / "SUMMARY.md").write_text(report)
        (OUT / "EMAIL.txt").write_text(report)
        (OUT / "META.json").write_text(
            json.dumps(
                {
                    "stake_pct": STAKE_PCT,
                    "uncapped": True,
                    "all_rare_campaigns": True,
                    "source_sha256": {m: _sha256(SELECTED[m]) for m in SELECTED},
                    "summaries": summaries,
                },
                indent=2,
                default=str,
            )
            + "\n"
        )
        if do_email:
            send_email(
                subject="potions: rare SMA150 ALWAYS 20%% of capital (uncapped) — MNQ+NQ broker",
                body=report,
                attachments=[
                    OUT / "SUMMARY.md",
                    OUT / "summary.csv",
                    OUT / "capital_paths_all.csv",
                ],
            )
            _progress("email sent")
        return OUT / "SUMMARY.md"
    except Exception as exc:
        _progress("FAIL %s\n%s" % (exc, traceback.format_exc()))
        if do_email:
            send_email(
                subject="potions: rare SMA150 always 20%% of capital BROKER FAILED",
                body="Hub: %s\n\n%s\n\n%s" % (OUT, exc, traceback.format_exc()[-4000:]),
            )
        raise


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(argv)
    run(force=a.force, do_email=a.email or not a.no_email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
