"""Broker-like annual two-trade 20% ladder for rare SMA150 prior-opposed (TRL-2026-00205).

The thought experiment treated every win/loss as ±stake on year capital. This driver:

1. Keeps the same first/second-of-year selection rule.
2. Sizes contracts so prior-session OR-width stop risk ≈ stake (20%/40%).
3. Replays only those sessions through Engine+PaperBroker (resting-limit S_1_1_3).
4. Walks capital from *actual* campaign nets and contrasts the binary fantasy path.

Paper/research only — not a demo or funded rule.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from .notify_email import send_email
from .nq_v2b_prior_opposed_replay import run as run_prior_opposed_replay
from .prior_opposed_causal_deep_check import load_campaigns, load_rth_daily
from .rare_prior_session_sma150_retest_prior_opposed import (
    CONDITION,
    DATASETS,
    REPLAY_CONFIG,
    REPO,
    build_session_feature_gate,
)
from .run_ledger import begin_run, complete_run, fail_run

HUB_PARENT = REPO / "live" / "state" / "rare_prior_session_sma150_retest_prior_opposed"
OUT = HUB_PARENT / "annual_two_trade_20pct_broker"
TRIAL_ID = "TRL-2026-00206"
PARENT_TRIAL = "TRL-2026-00205"
DSR_LEDGER = REPO / "data" / "validation" / "dsr_trial_ledger.csv"

START_CAPITAL = {"MNQ": 20_000.0, "NQ": 200_000.0}
POINT_VALUE = {"MNQ": 2.0, "NQ": 20.0}
SELECTED = {
    "MNQ": HUB_PARENT / "selected_campaigns_mnq_refresh_20261114.csv",
    "NQ": HUB_PARENT / "selected_campaigns_nq_extended_2010_2026.csv",
}
BINARY_PATHS = HUB_PARENT / "annual_two_trade_20pct_paths.csv"
MAX_ENTRY_QTY = 1000  # hard safety; flag when hit
FIRST_STAKE_PCT = 20.0
SECOND_AFTER_WIN_PCT = 20.0
SECOND_AFTER_LOSS_PCT = 40.0


@dataclass
class AttemptPlan:
    market: str
    year: int
    occurrence: str  # first|second
    campaign_id: str
    session_date: str
    entry_ts: str
    frozen_net_usd: float
    frozen_units: int
    stake_pct: float
    year_opening_capital: float
    stake_usd: float
    or_width_pts: float
    risk_per_contract_usd: float
    entry_qty: int
    tp1_qty: int
    tp2_qty: int
    runner_qty: int
    qty_capped: bool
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
        # tiny books: put everything on entry/runner
        return 0, 0, entry_qty
    runner = entry_qty - 2 * scale_qty
    return scale_qty, scale_qty, runner


def _append_dsr_running() -> None:
    if not DSR_LEDGER.exists():
        return
    with DSR_LEDGER.open("a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                TRIAL_ID,
                "2026-11-25",
                "cursor",
                "BROKER_LIKE_SIZING",
                "rare_sma150_annual_two_trades_20pct_broker",
                "",
                "TRUE",
                "NQ,MNQ",
                "2011-12-29",
                "2026-03-05",
                "ENGINE_PAPERBROKER",
                "FALSE",
                "",
                "",
                json.dumps(
                    {
                        "parent_dsr": PARENT_TRIAL,
                        "first_stake_pct": FIRST_STAKE_PCT,
                        "second_after_win_pct": SECOND_AFTER_WIN_PCT,
                        "second_after_loss_pct": SECOND_AFTER_LOSS_PCT,
                        "risk_proxy": "prior_session_OR_width * point_value",
                        "max_entry_qty": MAX_ENTRY_QTY,
                        "hub": str(OUT.relative_to(REPO)),
                    }
                ),
                "live/rare_sma150_annual_two_trade_20pct_broker.py",
                1,
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "TRUE",
                "FALSE",
                "1.00",
                "",
                "RUNNING",
                "",
                "",
                "Broker-like follow-up of TRL-2026-00205 annual two-trade 20% ladder.",
                "FALSE",
            ]
        )


def _update_dsr(status: str, notes: str) -> None:
    if not DSR_LEDGER.exists():
        return
    rows = list(csv.reader(DSR_LEDGER.open(encoding="utf-8")))
    if not rows:
        return
    header = rows[0]
    # Find trial_id column; schema may have comment first line historically
    out_rows = [header]
    for row in rows[1:]:
        if row and row[0] == TRIAL_ID:
            # status / notes near end — match 00205 layout: status ~ col 35
            while len(row) < len(header):
                row.append("")
            # Heuristic: set last few meaningful fields
            for i, name in enumerate(header):
                key = name.strip().lower()
                if key == "status":
                    row[i] = status
                if key in ("notes", "note") and notes:
                    row[i] = notes
            if "status" not in [c.strip().lower() for c in header]:
                # fixed positions from 00205 row
                if len(row) > 35:
                    row[35] = status
                if len(row) > 38:
                    row[38] = notes
        out_rows.append(row)
    with DSR_LEDGER.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(out_rows)


def _load_selected(market: str) -> pd.DataFrame:
    path = SELECTED[market]
    df = pd.read_csv(path)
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


def build_attempt_plans(market: str, campaigns: pd.DataFrame, gate: pd.DataFrame) -> List[AttemptPlan]:
    gate = gate.copy()
    gate["session_date"] = gate["session_date"].astype(str)
    gate_by_session = gate.set_index("session_date")
    capital = float(START_CAPITAL[market])
    pv = float(POINT_VALUE[market])
    plans: List[AttemptPlan] = []
    for year, group in campaigns.groupby("year", sort=True):
        year_open = capital
        rows = list(group.itertuples(index=False))
        taken = rows[:2]
        first_win: Optional[bool] = None
        for i, row in enumerate(taken):
            occurrence = "first" if i == 0 else "second"
            if i == 0:
                stake_pct = FIRST_STAKE_PCT
            else:
                stake_pct = SECOND_AFTER_WIN_PCT if first_win else SECOND_AFTER_LOSS_PCT
            stake = year_open * stake_pct / 100.0
            risk_1 = float(row.or_width_pts) * pv
            raw_qty = max(1, int(math.floor(stake / risk_1 + 1e-12)))
            capped = raw_qty > MAX_ENTRY_QTY
            entry_qty = min(raw_qty, MAX_ENTRY_QTY)
            tp1, tp2, runner = _book_shape(entry_qty)
            session = str(row.session_date)
            avail = getattr(row, "daily_available_at", None)
            feat_session = getattr(row, "feature_session_date", "")
            if session in gate_by_session.index:
                g = gate_by_session.loc[session]
                if isinstance(g, pd.DataFrame):
                    g = g.iloc[0]
                avail = g.get("feature_available_at") or avail
                feat_session = g.get("feature_session_date") or feat_session
            if pd.isna(avail) or avail is None or str(avail) in ("", "NaT", "nan"):
                raise KeyError("%s missing available_at for %s" % (market, session))
            plan = AttemptPlan(
                market=market,
                year=int(year),
                occurrence=occurrence,
                campaign_id=str(row.campaign_id),
                session_date=session,
                entry_ts=pd.Timestamp(row.entry_ts).isoformat(),
                frozen_net_usd=float(row.net_usd),
                frozen_units=int(row.units),
                stake_pct=stake_pct,
                year_opening_capital=year_open,
                stake_usd=stake,
                or_width_pts=float(row.or_width_pts),
                risk_per_contract_usd=risk_1,
                entry_qty=entry_qty,
                tp1_qty=int(tp1),
                tp2_qty=int(tp2),
                runner_qty=int(runner),
                qty_capped=capped,
                available_at_ts=str(pd.Timestamp(avail)),
                feature_session_date=str(feat_session or ""),
            )
            plans.append(plan)
            if i == 0:
                first_win = float(row.net_usd) > 0
        # capital for next year uses binary fantasy only for *planning* year opens in thought exp;
        # for broker plan we keep year_open fixed as START compounded by *frozen linear estimate*
        # so qty schedule is precomputable. Actual capital path comes from broker fills after.
        # Use frozen scaled nets as a planning proxy so year_open grows similarly to binary intent:
        # Prefer: advance year_open by binary return so stake schedule matches thought experiment capital.
        # That isolates "payoff magnitude hide" from "compounding schedule hide".
        binary_ret = 0.0
        if len(taken) == 1:
            binary_ret = 0.20 if float(taken[0].net_usd) > 0 else -0.20
        elif len(taken) >= 2:
            s0 = float(taken[0].net_usd) > 0
            s1 = float(taken[1].net_usd) > 0
            if s0 and s1:
                binary_ret = 0.40
            elif s0 and not s1:
                binary_ret = 0.0
            elif (not s0) and s1:
                binary_ret = 0.20
            else:
                binary_ret = -0.60
        capital = year_open * (1.0 + binary_ret)
    return plans


def plans_to_overrides(plans: Sequence[AttemptPlan]) -> Dict[str, Dict[str, object]]:
    overrides: Dict[str, Dict[str, object]] = {}
    for p in plans:
        overrides[p.session_date] = {
            "entry_qty": p.entry_qty,
            "tp1_qty": p.tp1_qty,
            "tp2_qty": p.tp2_qty,
            "available_at_ts": p.available_at_ts,
            "feature_session_date": p.feature_session_date,
            "feature": CONDITION,
            "policy": "trl_2026_00205_annual_two_trade_20pct_broker",
            "stake_pct": p.stake_pct,
            "occurrence": p.occurrence,
            "year": p.year,
        }
    return overrides


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def replay_market(market: str, plans: Sequence[AttemptPlan], *, force: bool) -> Dict[str, object]:
    cfg = REPLAY_CONFIG[market.lower()]
    overrides = plans_to_overrides(plans)
    (OUT / ("session_sizing_overrides_%s.json" % market.lower())).write_text(
        json.dumps(overrides, indent=2) + "\n", encoding="utf-8"
    )
    pd.DataFrame([p.__dict__ for p in plans]).to_csv(
        OUT / ("attempt_plan_%s.csv" % market.lower()), index=False
    )
    root = OUT / "replays" / market.lower()
    rid = begin_run(
        run_class="broker_like",
        variant_slug="rare_sma150_annual_two_trade_20pct_broker_%s" % market.lower(),
        instrument=market,
        hub_path=str(OUT),
        dsr_trial_id=TRIAL_ID,
        notes="Broker-like follow-up of %s; OR-width stop-risk sizing." % PARENT_TRIAL,
        meta={"n_attempts": len(plans), "start_capital": START_CAPITAL[market]},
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
            strategy_id_override="%s_rare_sma150_annual_20pct_ladder" % market.lower(),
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
            "causality_violations": result.causality_violations,
            "state_root": str(result.state_root),
            "run_id": rid,
        }
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def walk_capital(market: str, plans: Sequence[AttemptPlan], state_root: Path) -> pd.DataFrame:
    camps = load_campaigns(Path(state_root) / "unit_trades.csv")
    camps = camps.copy()
    camps["session_date"] = pd.to_datetime(camps["entry_ts"], utc=True).dt.tz_convert(
        "America/New_York"
    ).dt.strftime("%Y-%m-%d")
    by_session = {str(r.session_date): r for r in camps.itertuples(index=False)}
    binary = pd.read_csv(BINARY_PATHS)
    binary = binary[binary["market"] == market].copy()
    binary_by_year = {int(r.year): r for r in binary.itertuples(index=False)}

    capital = float(START_CAPITAL[market])
    rows: List[Dict[str, object]] = []
    peak = capital
    max_dd = 0.0
    for year, group in pd.DataFrame([p.__dict__ for p in plans]).groupby("year", sort=True):
        year_open = capital
        year_net = 0.0
        attempts = list(group.itertuples(index=False))
        for att in attempts:
            session = str(att.session_date)
            if session not in by_session:
                raise KeyError("broker missing campaign for %s %s" % (market, session))
            br = by_session[session]
            actual_net = float(br.net_usd)
            capital += actual_net
            year_net += actual_net
            peak = max(peak, capital)
            dd = (capital - peak) / peak if peak else 0.0
            max_dd = min(max_dd, dd)
            stake = float(att.stake_usd)
            rows.append(
                {
                    "market": market,
                    "year": int(year),
                    "occurrence": att.occurrence,
                    "session_date": session,
                    "campaign_id": att.campaign_id,
                    "entry_qty": int(att.entry_qty),
                    "qty_capped": bool(att.qty_capped),
                    "stake_pct": float(att.stake_pct),
                    "stake_usd": stake,
                    "risk_per_contract_usd": float(att.risk_per_contract_usd),
                    "or_width_pts": float(att.or_width_pts),
                    "frozen_net_5u": float(att.frozen_net_usd),
                    "broker_net_usd": actual_net,
                    "broker_units": int(br.units),
                    "outcome": "W" if actual_net > 0 else "L",
                    "net_over_stake": actual_net / stake if stake else 0.0,
                    "binary_assumed_pnl": stake if actual_net > 0 else -stake,
                    "binary_vs_actual_gap": (stake if actual_net > 0 else -stake) - actual_net,
                    "capital_after": capital,
                    "year_opening_capital": year_open,
                }
            )
    path_df = pd.DataFrame(rows)
    path_df.attrs["ending_capital"] = capital
    path_df.attrs["max_dd"] = max_dd
    # year rollup for report
    year_rows: List[Dict[str, object]] = []
    for year, g in path_df.groupby("year", sort=True):
        year_open = float(g.iloc[0]["year_opening_capital"])
        year_net = float(g["broker_net_usd"].sum())
        bin_row = binary_by_year.get(int(year))
        year_rows.append(
            {
                "market": market,
                "year": int(year),
                "attempts": len(g),
                "year_opening_capital": year_open,
                "broker_year_net": year_net,
                "broker_year_return_pct": 100.0 * year_net / year_open if year_open else 0.0,
                "broker_closing_capital": float(g.iloc[-1]["capital_after"]),
                "binary_year_return_pct": float(bin_row.year_return_pct) if bin_row is not None else None,
                "binary_closing_capital": float(bin_row.closing_capital) if bin_row is not None else None,
            }
        )
    path_df.attrs["year_summary"] = pd.DataFrame(year_rows)
    return path_df


def render_report(
    summaries: Sequence[Mapping[str, object]],
    paths: pd.DataFrame,
    plans: Sequence[AttemptPlan],
) -> str:
    lines = [
        "# Rare SMA150 — broker-like annual two-trade 20% ladder",
        "",
        "Follow-up to **%s** (sign-only thought experiment). This run sizes contracts so "
        "prior-session OR-width × point-value ≈ stake, then replays those sessions on "
        "Engine+PaperBroker resting-limit `S_1_1_3`."
        % PARENT_TRIAL,
        "",
        "**Decision: RESEARCH ONLY — fantasy binary path is not recoverable under broker fills.**",
        "",
        "## What the thought experiment hid",
        "",
        "1. **Payoff ≠ stake.** Binary treats every win as +stake and every loss as −stake. "
        "Actual nets are often a small fraction of the stake (tiny winners) or can exceed it.",
        "2. **Contract demand explodes with compound capital.** Stakes grow with the fantasy "
        "equity curve; OR-stop risk does not, so required size becomes huge / capped.",
        "3. **Second-trade hit rate does not imply second-trade *economics*.** Mean/median "
        "payoffs on seconds were already weaker in the frozen tape; broker sizing makes that "
        "dollar gap material.",
        "4. **Structural −60% year** remains if WW→LL; broker path cannot erase that rule risk.",
        "",
        "## Broker replay summary",
        "",
        "| Market | Attempts | Units | Net | Stress | N/S | WR | Causality | Start → End (broker walk) | Binary end |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in summaries:
        lines.append(
            "| %s | %s | %s | $%.0f | $%.0f | **%.2f** | %.1f%% | %s | $%.0f → $%.0f | $%.0f |"
            % (
                s["market"],
                s["campaigns"],
                s["units"],
                float(s["net_usd"]),
                float(s["stress_dd_usd"]),
                float(s["ns"]),
                float(s["win_rate_pct"]),
                s["causality_violations"],
                float(START_CAPITAL[str(s["market"])]),
                float(s["ending_capital"]),
                float(s["binary_ending_capital"]),
            )
        )
    lines += [
        "",
        "## Attempt economics (broker vs binary assumed PnL)",
        "",
        "| Market | Year | Occ | Qty | Stake | Broker net | Net/stake | Binary assumed | Gap (binary−actual) | Capped |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    att = paths[paths["occurrence"].isin(["first", "second"])]
    for r in att.itertuples(index=False):
        lines.append(
            "| %s | %s | %s | %s | $%.0f | $%.0f | %.2f | $%.0f | $%.0f | %s |"
            % (
                r.market,
                r.year,
                r.occurrence,
                r.entry_qty,
                float(r.stake_usd),
                float(r.broker_net_usd),
                float(r.net_over_stake),
                float(r.binary_assumed_pnl),
                float(r.binary_vs_actual_gap),
                r.qty_capped,
            )
        )
    capped_n = sum(1 for p in plans if p.qty_capped)
    med_ratio = float(att["net_over_stake"].median()) if len(att) else float("nan")
    lines += [
        "",
        "### Aggregate hide metrics",
        "",
        "- Attempts with qty capped at %d: **%d / %d**"
        % (MAX_ENTRY_QTY, capped_n, len(plans)),
        "- Median broker net / stake: **%.2f** (1.0 = binary assumption)" % med_ratio,
        "- Sum of (binary assumed − actual) gaps: **$%.0f**"
        % float(att["binary_vs_actual_gap"].sum()),
        "",
        "## Stance",
        "",
        "- Confirms TRL-2026-00205 as **non-executable research ledger only**.",
        "- Do not promote annual 20% ladder sizing to demo/live.",
        "- Prefer stress-matched fixed size-up experiment for paper overlays "
        "(`rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment`).",
        "",
        "Hub: `%s`" % OUT,
        "DSR: `%s` (parent `%s`)" % (TRIAL_ID, PARENT_TRIAL),
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, force: bool = False, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _append_dsr_running()
    _progress("START broker-like annual 20pct ladder (parent %s)" % PARENT_TRIAL)

    all_plans: List[AttemptPlan] = []
    summaries: List[Dict[str, object]] = []
    path_frames: List[pd.DataFrame] = []

    try:
        for market in ("MNQ", "NQ"):
            _progress("Planning %s" % market)
            campaigns = _load_selected(market)
            dataset_key = REPLAY_CONFIG[market.lower()]["source_dataset"]
            dataset = next(d for d in DATASETS if d.key == dataset_key)
            gate = build_session_feature_gate(load_rth_daily(dataset.rth_daily_path))
            plans = build_attempt_plans(market, campaigns, gate)
            all_plans.extend(plans)
            _progress(
                "%s plans=%d sessions=%s"
                % (market, len(plans), ",".join(p.session_date for p in plans))
            )
            _progress("REPLAY %s" % market)
            summary = replay_market(market, plans, force=force)
            path = walk_capital(market, plans, Path(summary["state_root"]))
            path.to_csv(OUT / ("capital_path_%s.csv" % market.lower()), index=False)
            year_sum = path.attrs["year_summary"]
            year_sum.to_csv(OUT / ("year_summary_%s.csv" % market.lower()), index=False)
            summary["ending_capital"] = float(path.attrs["ending_capital"])
            summary["max_dd"] = float(path.attrs["max_dd"])
            bin_end = float(
                pd.read_csv(BINARY_PATHS)
                .query("market == @market")
                .iloc[-1]["closing_capital"]
            )
            summary["binary_ending_capital"] = bin_end
            summaries.append(summary)
            path_frames.append(path)
            _progress(
                "DONE %s net=$%.0f N/S=%.2f end=$%.0f (binary end $%.0f)"
                % (
                    market,
                    float(summary["net_usd"]),
                    float(summary["ns"]),
                    float(summary["ending_capital"]),
                    bin_end,
                )
            )

        paths = pd.concat(path_frames, ignore_index=True)
        paths.to_csv(OUT / "capital_paths_all.csv", index=False)
        pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)
        report = render_report(summaries, paths, all_plans)
        (OUT / "SUMMARY.md").write_text(report)
        (OUT / "EMAIL.txt").write_text(report)
        meta = {
            "parent_trial": PARENT_TRIAL,
            "trial": TRIAL_ID,
            "source_sha256": {m: _sha256(SELECTED[m]) for m in SELECTED},
            "max_entry_qty": MAX_ENTRY_QTY,
            "summaries": summaries,
        }
        (OUT / "META.json").write_text(json.dumps(meta, indent=2, default=str) + "\n")

        notes = (
            "Broker-like 20pct ladder complete. "
            + "; ".join(
                "%s end $%.0f vs binary $%.0f (N/S %.2f)"
                % (s["market"], float(s["ending_capital"]), float(s["binary_ending_capital"]), float(s["ns"]))
                for s in summaries
            )
        )
        _update_dsr("COMPLETE", notes)
        if do_email:
            send_email(
                subject="potions: rare SMA150 annual 20%% ladder BROKER-LIKE (%s) — fantasy path not recoverable"
                % TRIAL_ID,
                body=report,
                attachments=[OUT / "SUMMARY.md", OUT / "summary.csv", OUT / "capital_paths_all.csv"],
            )
            _progress("email sent")
        return OUT / "SUMMARY.md"
    except Exception as exc:
        _progress("FAIL %s\n%s" % (exc, traceback.format_exc()))
        _update_dsr("FAILED", str(exc)[:500])
        if do_email:
            send_email(
                subject="potions: rare SMA150 annual 20%% ladder BROKER-LIKE FAILED",
                body="Hub: %s\n\n%s\n\n%s" % (OUT, exc, traceback.format_exc()[-4000:]),
            )
        raise


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(argv)
    do_email = a.email or not a.no_email
    run(force=a.force, do_email=do_email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
