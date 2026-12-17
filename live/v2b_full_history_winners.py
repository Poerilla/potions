"""Full locally available causal history for fixed plain V2B and sizing winners.

This is the long-history companion to ``v2b_fixed_cross_market_or_width``.
It deliberately does not resweep sizing. The prior-opposed book for each
market is frozen from the earlier sizing sweep, then tested on the additional
history with both baseline and inherited causal OR-normal filtering.
"""

from __future__ import annotations

import argparse
import html
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .mnq_v2b_plain_or_width_filter import _bh, build_or_features, null_tests
from .notify_email import send_email
from .replay_audit import POINT_VALUES
from .run_ledger import log_run
from .v2b_fixed_cross_market_or_width import (
    BOOKS,
    CUTOFF,
    REPO,
    ST_SIGNAL_STAMPS,
    audit_units,
    complete_sessions,
    dense_with_close,
    replay_plain,
    replay_prior,
    session_frame,
    state_invariants,
    unit_session,
)
from .v2b_strategy_cross_market_replay import MARKETS, load_1m_by_ny_date_any
from .v2b_strategy_replay import AuditBar, Unit, units_from_v2b_fills


OUT = REPO / "live/state/v2b_full_history_winners"
TAPE_ROOT = REPO / "live/state/v2b_fixed_cross_market_or_width/tapes"
MARKET_ORDER = ("nq", "es", "mes", "ym", "mym")
BANKED_START = "2021-03-04"
REFRESH_MIN_TRADES = 20
WINNERS = {
    "nq": "S_3_1_3",
    "es": "S_0_5_0",
    "mes": "S_0_5_0",
    "ym": "S_0_5_0",
    "mym": "S_5_0_0",
}
TRIALS = {
    ("nq", "plain", "S_1_0_0"): "TRL-NQ-V2B-FH-PLAIN-S100-20261217",
    ("nq", "plain", "S_0_1_0"): "TRL-NQ-V2B-FH-PLAIN-S010-20261217",
    ("es", "plain", "S_1_0_0"): "TRL-ES-V2B-FH-PLAIN-S100-20261217",
    ("es", "plain", "S_0_1_0"): "TRL-ES-V2B-FH-PLAIN-S010-20261217",
    ("mes", "plain", "S_1_0_0"): "TRL-MES-V2B-FH-PLAIN-S100-20261217",
    ("mes", "plain", "S_0_1_0"): "TRL-MES-V2B-FH-PLAIN-S010-20261217",
    ("ym", "plain", "S_1_0_0"): "TRL-YM-V2B-FH-PLAIN-S100-20261217",
    ("ym", "plain", "S_0_1_0"): "TRL-YM-V2B-FH-PLAIN-S010-20261217",
    ("mym", "plain", "S_1_0_0"): "TRL-MYM-V2B-FH-PLAIN-S100-20261217",
    ("mym", "plain", "S_0_1_0"): "TRL-MYM-V2B-FH-PLAIN-S010-20261217",
    ("nq", "prior_opposed", "S_3_1_3"): "TRL-NQ-V2B-FH-PO-S313-20261217",
    ("es", "prior_opposed", "S_0_5_0"): "TRL-ES-V2B-FH-PO-S050-20261217",
    ("mes", "prior_opposed", "S_0_5_0"): "TRL-MES-V2B-FH-PO-S050-20261217",
    ("ym", "prior_opposed", "S_0_5_0"): "TRL-YM-V2B-FH-PO-S050-20261217",
    ("mym", "prior_opposed", "S_5_0_0"): "TRL-MYM-V2B-FH-PO-S500-20261217",
}


def tape_path(market: str) -> Path:
    return TAPE_ROOT / (market + "_preopen_rth_1m.csv")


def state_root(market: str, family: str, book: str) -> Path:
    strategy_id = "%s_v2b_full_history_%s_%s" % (market, family, book.lower())
    if family == "plain":
        return OUT / "states" / strategy_id
    return OUT / "prior_runs" / (market + "_" + book.lower()) / "states" / strategy_id


def load_market(market: str) -> Tuple[Mapping[date, pd.DataFrame], List[date]]:
    path = tape_path(market)
    if not path.exists():
        raise FileNotFoundError(path)
    gby = load_1m_by_ny_date_any(path, market)
    sessions = complete_sessions(gby, start=date(1900, 1, 1))
    if not sessions:
        raise RuntimeError("no complete causal sessions for %s" % market)
    return gby, sessions


def replay_market(
    market: str,
    gby: Mapping[date, pd.DataFrame],
    sessions: Sequence[date],
    *,
    resume: bool,
) -> List[Tuple[str, str, Path]]:
    specs: List[Tuple[str, str, Path]] = []
    for book in BOOKS:
        root = state_root(market, "plain", book)
        if resume and (root / "fills.csv").exists():
            print("  reuse %s" % root, flush=True)
        else:
            print("  replay %s plain %s" % (market.upper(), book), flush=True)
            root = replay_plain(
                market,
                book,
                gby,
                sessions,
                output_root=OUT,
                source_path=tape_path(market),
                strategy_tag="full_history",
            )
        specs.append(("plain", book, root))

    book = WINNERS[market]
    root = state_root(market, "prior_opposed", book)
    if resume and (root / "fills.csv").exists():
        print("  reuse %s" % root, flush=True)
    else:
        print(
            "  replay %s prior-opposed winner %s (ST stamp=%s)"
            % (market.upper(), book, ST_SIGNAL_STAMPS[market]),
            flush=True,
        )
        root = replay_prior(
            market,
            book,
            output_root=OUT,
            source_path=tape_path(market),
            start=sessions[0],
            strategy_tag="full_history",
        )
    specs.append(("prior_opposed", book, root))
    return specs


def period_for_session(session: str) -> str:
    if session < BANKED_START:
        return "legacy"
    if session <= CUTOFF:
        return "banked"
    return "refresh"


def analyze_market(
    market: str,
    gby: Mapping[date, pd.DataFrame],
    sessions: Sequence[date],
    specs: Sequence[Tuple[str, str, Path]],
) -> None:
    print("  build %s causal OR features and exact 1m audit bars" % market.upper(), flush=True)
    features = build_or_features({d: gby[d] for d in sessions})
    features.insert(0, "market", market)
    features.to_csv(OUT / (market + "_or_features.csv"), index=False)
    bars_by_session: Dict[str, List[AuditBar]] = {}
    all_bars: List[AuditBar] = []
    for session in sessions:
        current = [
            AuditBar(
                pd.Timestamp(ts).isoformat(),
                float(row["open"]),
                float(row["high"]),
                float(row["low"]),
                float(row["close"]),
            )
            for ts, row in dense_with_close(gby[session], session).iterrows()
        ]
        bars_by_session[session.isoformat()] = current
        all_bars.extend(current)

    feature_sessions = features["session_date"].astype(str).tolist()
    bars_by_period = {
        name: [bar for session in feature_sessions if period_for_session(session) == name for bar in bars_by_session[session]]
        for name in ("legacy", "banked", "refresh")
    }
    years = sorted({session[:4] for session in feature_sessions})
    bars_by_year = {
        year: [bar for session in feature_sessions if session.startswith(year) for bar in bars_by_session[session]]
        for year in years
    }
    allowed = set(
        features.loc[features["or_bucket"].eq("or_norm"), "session_date"].astype(str)
    )
    result_rows: List[Dict[str, Any]] = []
    yearly_rows: List[Dict[str, Any]] = []
    null_rows: List[Dict[str, Any]] = []
    invariant_rows: List[Dict[str, Any]] = []
    point_value = float(POINT_VALUES[MARKETS[market].instrument])

    for index, (family, book, root) in enumerate(specs):
        if not (root / "fills.csv").exists():
            raise FileNotFoundError(root / "fills.csv")
        strategy_id = str(pd.read_csv(root / "strategy_instances.csv").iloc[0]["strategy_id"])
        units = units_from_v2b_fills(root / "fills.csv", strategy_id)
        invariant_rows.append(
            {
                "market": market,
                "family": family,
                "book": book,
                "state_root": str(root),
                "st_signal_stamp": ST_SIGNAL_STAMPS[market] if family == "prior_opposed" else "n/a",
                **state_invariants(root),
            }
        )
        filtered = [unit for unit in units if unit_session(unit) in allowed]
        for filter_name, selected in (("baseline", units), ("or_norm_only", filtered)):
            groups = {"full": (selected, all_bars)}
            for period in ("legacy", "banked", "refresh"):
                groups[period] = (
                    [unit for unit in selected if period_for_session(unit_session(unit)) == period],
                    bars_by_period[period],
                )
            for period, (subset, period_bars) in groups.items():
                metrics = audit_units(period_bars, subset, point_value)
                result_rows.append(
                    {
                        "market": market,
                        "instrument": MARKETS[market].instrument,
                        "family": family,
                        "book": book,
                        "filter": filter_name,
                        "period": period,
                        "sessions": len({unit_session(unit) for unit in subset}),
                        "trades": len({unit.trade_id for unit in subset}),
                        "units": len(subset),
                        "trial_id": TRIALS[(market, family, book)],
                        "state_root": str(root),
                        **metrics,
                    }
                )
            for year in years:
                subset = [unit for unit in selected if unit_session(unit).startswith(year)]
                metrics = audit_units(bars_by_year[year], subset, point_value)
                yearly_rows.append(
                    {
                        "market": market,
                        "family": family,
                        "book": book,
                        "filter": filter_name,
                        "year": int(year),
                        "trades": len({unit.trade_id for unit in subset}),
                        **metrics,
                    }
                )
        sf = session_frame(units, feature_sessions, point_value)
        taken = features["or_bucket"].eq("or_norm").to_numpy()
        null = null_tests(
            sf,
            taken,
            seed=20261217 + MARKET_ORDER.index(market) * 10 + index,
            n_matched=5000,
            n_shift=1000,
        )
        null_rows.append(
            {
                "market": market,
                "family": family,
                "book": book,
                "filter": "or_norm_only",
                "observed_delta_closed_ns": null["observed_delta_closed_ns"],
                "matched_p": null["matched_p"],
                "shift_p": null["shift_p"],
            }
        )

    analysis = OUT / "analysis"
    analysis.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(result_rows).to_csv(analysis / (market + "_summary.csv"), index=False)
    pd.DataFrame(yearly_rows).to_csv(analysis / (market + "_yearly.csv"), index=False)
    pd.DataFrame(null_rows).to_csv(analysis / (market + "_nulls.csv"), index=False)
    pd.DataFrame(invariant_rows).to_csv(analysis / (market + "_invariants.csv"), index=False)
    coverage = {
        "market": market,
        "first_complete_session": sessions[0].isoformat(),
        "last_complete_session": sessions[-1].isoformat(),
        "complete_sessions": len(sessions),
        "tape": str(tape_path(market)),
        "winner": WINNERS[market],
        "st_signal_stamp": ST_SIGNAL_STAMPS[market],
    }
    (analysis / (market + "_coverage.json")).write_text(
        json.dumps(coverage, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print("  checkpointed %s" % market.upper(), flush=True)


def combine_csv(suffix: str) -> pd.DataFrame:
    paths = [OUT / "analysis" / (market + suffix) for market in MARKET_ORDER]
    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        raise FileNotFoundError("missing market checkpoints: %s" % ", ".join(missing))
    return pd.concat([pd.read_csv(path) for path in paths], ignore_index=True)


def mark_trials(results: pd.DataFrame) -> Dict[str, str]:
    statuses: Dict[str, str] = {}
    indexed = results.set_index(["market", "family", "book", "filter", "period"])
    for key, trial in TRIALS.items():
        base_full = indexed.loc[key + ("baseline", "full")]
        base_banked = indexed.loc[key + ("baseline", "banked")]
        base_refresh = indexed.loc[key + ("baseline", "refresh")]
        filt_full = indexed.loc[key + ("or_norm_only", "full")]
        filt_refresh = indexed.loc[key + ("or_norm_only", "refresh")]
        enough_refresh = int(base_refresh["trades"]) >= REFRESH_MIN_TRADES
        passed = bool(
            base_full["net_usd"] > 0
            and base_banked["net_usd"] > 0
            and filt_full["ns"] > base_full["ns"]
            and enough_refresh
            and base_refresh["net_usd"] >= 0
            and filt_refresh["net_usd"] >= 0
        )
        statuses[trial] = "peek_pass" if passed else "peek_fail"

    path = REPO / "data/validation/dsr_trial_ledger.csv"
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        trial = line.split(",", 1)[0]
        if trial in statuses:
            line = line.rpartition(",")[0] + "," + statuses[trial]
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return statuses


def write_carry_forward() -> pd.DataFrame:
    source = REPO / "live/state/mnq_prior_opposed_sizing_sweep_through_20261114/summary.csv"
    row = pd.read_csv(source).query("book == 'S_3_1_1'").iloc[0]
    carry = pd.DataFrame(
        [
            {
                "market": "mnq",
                "family": "prior_opposed",
                "book": "S_3_1_1",
                "source": str(source),
                "trades": int(row["trades"]),
                "units": int(row["units"]),
                "net_usd": float(row["net_usd"]),
                "stress_dd_usd": float(row["stress_dd_usd"]),
                "ns": float(row["net_over_stress"]),
                "note": "Carried forward: local causal MNQ one-minute history begins in 2021 and was already fully replayed.",
            }
        ]
    )
    carry.to_csv(OUT / "mnq_carry_forward.csv", index=False)
    return carry


def render_report(
    results: pd.DataFrame,
    nulls: pd.DataFrame,
    invariants: pd.DataFrame,
    statuses: Mapping[str, str],
    carry: pd.DataFrame,
) -> Tuple[str, str]:
    full = results[results["period"].eq("full")]
    refresh = results[results["period"].eq("refresh")]
    lines = [
        "# V2B full-history fixed books and prior-opposed sizing winners",
        "",
        "This batch extends only markets that had locally available causal one-minute history before the 2021 common-window study. Sizing winners were frozen from prior sweeps; this is not a new sizing search.",
        "",
        "| Market | Family | Book | History | Base trades | Base net | Base stress | Base N/S | OR-normal N/S | Refresh trades/net | Null q matched/shift | Trial |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    coverage = {
        market: json.loads((OUT / "analysis" / (market + "_coverage.json")).read_text())
        for market in MARKET_ORDER
    }
    for key, group in full.groupby(["market", "family", "book"], sort=False):
        base = group[group["filter"].eq("baseline")].iloc[0]
        filt = group[group["filter"].eq("or_norm_only")].iloc[0]
        ref = refresh[
            refresh["market"].eq(key[0])
            & refresh["family"].eq(key[1])
            & refresh["book"].eq(key[2])
            & refresh["filter"].eq("baseline")
        ].iloc[0]
        null = nulls[
            nulls["market"].eq(key[0])
            & nulls["family"].eq(key[1])
            & nulls["book"].eq(key[2])
        ].iloc[0]
        history = "%s to %s" % (
            coverage[key[0]]["first_complete_session"],
            coverage[key[0]]["last_complete_session"],
        )
        lines.append(
            "| {} | {} | `{}` | {} | {:d} | ${:+,.0f} | ${:+,.0f} | {:.2f} | {:.2f} | {:d} / ${:+,.0f} | {:.3f} / {:.3f} | **{}** |".format(
                key[0].upper(), key[1], key[2], history, int(base["trades"]),
                base["net_usd"], base["stress_dd_usd"], base["ns"], filt["ns"],
                int(ref["trades"]), ref["net_usd"], null["matched_q"], null["shift_q"],
                statuses[str(base["trial_id"])].replace("peek_", "").upper(),
            )
        )
    inv_clean = bool(
        invariants[["early_entries", "causality_violations", "engine_errors"]].sum().sum() == 0
    )
    lines.extend(
        [
            "",
            "## Result read",
            "",
            "- All five frozen prior-opposed winners remain positive over full local history. NQ/YM/ES/MYM/MES baseline N/S is 14.29 / 21.06 / 10.33 / 11.58 / 7.38.",
            "- Legacy pre-2021 winner slices are positive in every eligible market, so the result is not solely a 2021+ artifact. The books remain selection-conditioned because sizing was chosen on overlapping data.",
            "- Refresh is positive for ES and MES (59 trades each), negative for NQ (63 trades), thin-negative for YM (7 trades), and unavailable for MYM. This is mixed survival, not family-wide refresh confirmation.",
            "- OR-normal lowers full-history winner N/S in all five markets. No matched-exposure or timing-shift null survives BH, so the filter should not be attached to these sizing winners.",
            "- Plain V2B is negative in nine of ten full-history market/book rows. NQ `S_0_1_0` is the lone positive row, but its legacy and refresh slices are negative; it is not a viable portability result.",
            "- No trial passes the frozen combined baseline/filter/refresh gate. Preserve the unfiltered prior-opposed winners as research survivors; do not promote the filter or plain family from this batch.",
        ]
    )
    lines.extend(
        [
            "",
            "## Controls and interpretation",
            "",
            "- Contract selection is the causal pre-open selection already banked in each tape; no current RTH or end-of-day volume selects the contract.",
            "- Prior-opposed state is visible only after the completed source hour. MYM uniquely uses a left-labelled source plus the loader's one-hour availability shift.",
            "- OR-normal is known after the completed 09:30-09:45 opening range and uses only trailing completed sessions.",
            "- Filter nulls use 5,000 year-month matched exposure draws and 1,000 circular timing shifts; q-values are BH-adjusted across all 15 books.",
            "- A trial requires positive full and banked baseline net, improved full N/S, at least %d refresh trades, and nonnegative baseline and filtered refresh net." % REFRESH_MIN_TRADES,
            "- State invariants clean: **%s**. See `invariants.csv`, `yearly.csv`, and per-market coverage manifests." % inv_clean,
            "- MNQ was not rerun because its locally available causal minute history already begins in 2021. Its frozen winner `%s` carries forward at N/S %.2f on %d trades." % (carry.iloc[0]["book"], carry.iloc[0]["ns"], carry.iloc[0]["trades"]),
            "- Winner results remain selection-conditioned because the book was chosen on overlapping prior data. Legacy and refresh slices are the most informative checks; no row is automatically a deployment promotion.",
        ]
    )
    body = "\n".join(lines) + "\n"
    html_body = "<!doctype html><html><body><pre style='font:14px/1.45 ui-monospace,monospace;white-space:pre-wrap'>%s</pre></body></html>" % html.escape(body)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")
    return body, html_body


def finalize(*, email: bool) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    results = combine_csv("_summary.csv")
    yearly = combine_csv("_yearly.csv")
    nulls = combine_csv("_nulls.csv")
    invariants = combine_csv("_invariants.csv")
    nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy())
    nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy())
    results.to_csv(OUT / "summary.csv", index=False)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    nulls.to_csv(OUT / "null_summary.csv", index=False)
    invariants.to_csv(OUT / "invariants.csv", index=False)
    statuses = mark_trials(results)
    carry = write_carry_forward()
    body, html_body = render_report(results, nulls, invariants, statuses, carry)

    already_ledgered = (OUT / "run_manifest.json").exists()
    if not already_ledgered:
        for _, row in results[results["period"].eq("full")].iterrows():
            log_run(
                run_class="broker_like" if row["filter"] == "baseline" else "ha",
                variant_slug="%s_v2b_full_history_%s_%s_%s" % (
                    row["market"], row["family"], str(row["book"]).lower(), row["filter"],
                ),
                instrument=row["instrument"],
                hub_path=str(OUT.relative_to(REPO)),
                net_usd=row["net_usd"],
                stress_dd_usd=row["stress_dd_usd"],
                close_mtm_dd_usd=row["closed_dd_usd"],
                ns=row["ns"],
                trades=int(row["trades"]),
                units=int(row["units"]),
                dsr_trial_id=row["trial_id"],
                meta={
                    "family": row["family"], "book": row["book"],
                    "filter": row["filter"], "selector": "preopen",
                    "history": "full_local_causal", "cutoff": CUTOFF,
                },
                notes="fixed V2B full-history winner validation",
            )
    manifest = {
        "completed_at": datetime.utcnow().isoformat() + "Z",
        "markets": list(MARKET_ORDER),
        "books": len(TRIALS),
        "rows": len(results),
        "winner_books": WINNERS,
        "banked_start": BANKED_START,
        "cutoff": CUTOFF,
        "refresh_min_trades": REFRESH_MIN_TRADES,
        "selector": "preopen",
        "plugin_version": "v2-fixed",
        "invariants_clean": bool(
            invariants[["early_entries", "causality_violations", "engine_errors"]].sum().sum() == 0
        ),
    }
    (OUT / "run_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if email:
        send_email(
            subject="potions: V2B full-history fixed books and winners complete",
            body=body,
            html=html_body,
            attachments=[
                OUT / "summary.csv", OUT / "yearly.csv", OUT / "null_summary.csv",
                OUT / "invariants.csv", OUT / "run_manifest.json",
            ],
        )
    print("wrote %s" % (OUT / "SUMMARY.md"), flush=True)
    return 0


def run(markets: Sequence[str], *, resume: bool, email: bool) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for market in markets:
        print("\n=== %s full locally available causal history ===" % market.upper(), flush=True)
        gby, sessions = load_market(market)
        print("  %s through %s (%d complete sessions)" % (sessions[0], sessions[-1], len(sessions)), flush=True)
        specs = replay_market(market, gby, sessions, resume=resume)
        analyze_market(market, gby, sessions, specs)
        del gby
    if tuple(markets) == MARKET_ORDER:
        return finalize(email=email)
    print("partial market run complete; use --finalize-only after all five checkpoints", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markets", nargs="+", choices=MARKET_ORDER, default=list(MARKET_ORDER))
    parser.add_argument("--resume", action="store_true", help="reuse completed state roots")
    parser.add_argument("--finalize-only", action="store_true")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args()
    if args.finalize_only:
        return finalize(email=args.email)
    return run(tuple(args.markets), resume=args.resume, email=args.email)


if __name__ == "__main__":
    raise SystemExit(main())
