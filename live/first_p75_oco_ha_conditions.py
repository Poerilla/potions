"""HA (high-probability conditions) mill for first-P75 OCO best books (100d).

Reads each market's suite ``summary.csv``, takes the top N/S variant, profiles
causal entry-asof conditions (futures HP feature set), shortlists dual-lift
buckets, and writes a promote/retain/reject stance.

Diagnostic only for filters — promotion of the **baseline** book is allowed
when N/S remains strong after the latch/RTH-end fixes.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.first_p75_oco_ha_conditions --email
  python -m live.first_p75_oco_ha_conditions --markets MNQ,NQ --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence  # noqa: F401 — Optional used by run()

import numpy as np
import pandas as pd

from .first_p75_oco_data import MARKET_PATHS, REPO
from .futures_intraday_condition_profile import (
    HP_COV_HI,
    HP_COV_LO,
    profile_book,
    shortlist_candidates,
)
from .futures_intraday_hp_sizeup_lib import (
    FEE_PER_UNIT,
    FuturesBook,
    annotate_campaigns,
    load_campaigns,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

SUITE = REPO / "live" / "state" / "first_p75_oco_suite"
DEFAULT_HUB = REPO / "live" / "state" / "first_p75_oco_ha_conditions"
NY = "America/New_York"
MIN_N = 12  # ~90 campaigns per 100d book


@dataclass
class BestBook:
    symbol: str
    tag: str
    ns: float
    net: float
    stress: float
    trades: int
    fills: Path
    sid: str


def _best_from_summary(symbol: str, suite_root: Path = SUITE) -> BestBook:
    h = suite_root / symbol.lower()
    summary = pd.read_csv(h / "summary.csv")
    if summary.empty:
        raise RuntimeError(f"empty summary for {symbol}")
    row = summary.sort_values("ns", ascending=False).iloc[0]
    tag = str(row["tag"])
    sid = f"{symbol.lower()}_first_p75_oco_{tag}"
    fills = h / "states" / sid / "fills.csv"
    if not fills.exists():
        raise FileNotFoundError(fills)
    return BestBook(
        symbol=symbol.upper(),
        tag=tag,
        ns=float(row["ns"]),
        net=float(row["net_usd"]),
        stress=float(row["stress_dd_usd"]),
        trades=int(row["trades"]),
        fills=fills,
        sid=sid,
    )


def _seed_feature_cache_from_front_csv(symbol: str) -> None:
    """Ensure 5m/1h/1d parquet cache exists for ES/MES (no DBN locally)."""
    from .futures_intraday_hp_sizeup_lib import CACHE, _resample

    sym = symbol.upper()
    path = MARKET_PATHS.get(sym)
    if path is None or not path.exists():
        return
    need = [CACHE / f"{sym.lower()}_{tf}.parquet" for tf in ("5m", "1h", "1d")]
    if all(p.exists() and p.stat().st_size > 1000 for p in need):
        return
    print(f"  seeding feature cache from {path.name} …", flush=True)
    raw = pd.read_csv(path, usecols=["ts_event", "open", "high", "low", "close", "volume"])
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    one = (
        raw.groupby("ts", as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .sort_values("ts")
        .reset_index(drop=True)
    )
    CACHE.mkdir(parents=True, exist_ok=True)
    for tf, rule in (("5m", "5min"), ("1h", "1h"), ("1d", "1D")):
        out = CACHE / f"{sym.lower()}_{tf}.parquet"
        if out.exists() and out.stat().st_size > 1000:
            continue
        _resample(one, rule).to_parquet(out, index=False)
        print(f"    wrote {out.name}", flush=True)


def _stance(ns: float, net: float, trades: int, shortlist_n: int) -> str:
    """Baseline promotion stance (filters remain diagnostic)."""
    if trades < 40 or ns < 1.0 or net <= 0:
        return "reject"
    if ns >= 2.0 and net > 0:
        return "promote_candidate"
    if ns >= 1.25:
        return "retain_research"
    return "reject"


def run(
    markets: Sequence[str],
    email: bool,
    to: str,
    suite_root: Path,
    hub: Optional[Path] = None,
) -> int:
    HUB = Path(hub) if hub is not None else DEFAULT_HUB
    if not HUB.is_absolute():
        HUB = (REPO / HUB).resolve()
    suite_root = Path(suite_root)
    if not suite_root.is_absolute():
        suite_root = (REPO / suite_root).resolve()
    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="ha",
        variant_slug="first_p75_oco_ha_300d" if "300d" in str(suite_root) else "first_p75_oco_ha_100d",
        instrument=",".join(markets),
        hub_path=str(HUB.relative_to(REPO)),
        meta={"markets": list(markets), "suite": str(suite_root)},
    )
    try:
        bests: List[BestBook] = []
        for sym in markets:
            b = _best_from_summary(sym, suite_root)
            bests.append(b)
            print(
                f"  {sym} best={b.tag} N/S={b.ns:.2f} net=${b.net:,.0f} N={b.trades}",
                flush=True,
            )

        all_campaigns = []
        baselines: Dict[str, dict] = {}
        all_notables: List[dict] = []
        matrices = []
        candidate_rows = []

        for b in bests:
            _seed_feature_cache_from_front_csv(b.symbol)
            book = FuturesBook(
                key=f"{b.symbol.lower()}_first_p75_{b.tag}",
                label=f"{b.symbol} first-P75 {b.tag}",
                symbol=b.symbol,
                family="first_p75_oco",
                fills=b.fills,
                tracker_ns=b.ns,
                tracker_net=b.net,
                tracker_stress=b.stress,
                campaigns_est=b.trades,
                status="research",
                fee_per_unit=FEE_PER_UNIT,
            )
            camp = load_campaigns(book)
            if camp.empty:
                print(f"  {b.symbol}: empty campaigns — skip", flush=True)
                continue
            print(f"  {b.symbol}: campaigns={len(camp)} annotating …", flush=True)
            ann = annotate_campaigns(camp, b.symbol)
            ann.to_csv(HUB / f"{book.key}_campaigns.csv", index=False)
            all_campaigns.append(ann)
            matrix, baseline, notables = profile_book(ann, min_n=MIN_N)
            baselines[book.key] = baseline
            baseline["symbol"] = b.symbol
            baseline["tag"] = b.tag
            baseline["book"] = book.key
            if not matrix.empty:
                matrix.to_csv(HUB / f"{book.key}_buckets.csv", index=False)
                matrices.append(matrix)
            all_notables.extend(notables)
            stance = _stance(b.ns, b.net, b.trades, len(notables))
            candidate_rows.append(
                {
                    "symbol": b.symbol,
                    "tag": b.tag,
                    "strategy_id": b.sid,
                    "fills": str(b.fills.relative_to(REPO)),
                    "trades": b.trades,
                    "net_usd": b.net,
                    "stress_dd_usd": b.stress,
                    "ns": b.ns,
                    "baseline_wr": baseline.get("wr"),
                    "notable_buckets": len(notables),
                    "stance": stance,
                }
            )
            print(
                f"  {b.symbol}: baseline WR={baseline.get('wr', 0):.1%} notables={len(notables)} stance={stance}",
                flush=True,
            )

        if all_campaigns:
            pd.concat(all_campaigns, ignore_index=True).to_csv(HUB / "all_campaigns.csv", index=False)
        if matrices:
            big = pd.concat(matrices, ignore_index=True)
            big.to_csv(HUB / "all_buckets.csv", index=False)
        else:
            big = pd.DataFrame()
        if all_notables:
            pd.DataFrame(all_notables).to_csv(HUB / "notables.csv", index=False)

        short, ledger = shortlist_candidates(big, baselines, max_per_book=3)
        # Lower coverage floor slightly for thin 100d books inside shortlist output note
        if not short.empty:
            short.to_csv(HUB / "shortlist.csv", index=False)
        if not ledger.empty:
            ledger.to_csv(HUB / "shortlist_ledger.csv", index=False)

        cand = pd.DataFrame(candidate_rows)
        cand.to_csv(HUB / "CANDIDATES.csv", index=False)
        (HUB / "baselines.json").write_text(json.dumps(baselines, indent=2, default=str), encoding="utf-8")

        promote = cand[cand["stance"] == "promote_candidate"]
        lines = [
            "# First-P75 OCO — HA / promotion candidates (100d)",
            "",
            "Baseline N/S after latch + RTH-end arm fixes. Condition profile is "
            "**diagnostic** (sit-out / size-up hypotheses only).",
            "",
            "## Best book per market",
            "",
            "| Symbol | Tag | N | Net | Stress | N/S | Notables | Stance |",
            "|---|---|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in cand.iterrows():
            lines.append(
                f"| {r['symbol']} | `{r['tag']}` | {int(r['trades'])} | "
                f"${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | "
                f"**{r['ns']:.2f}** | {int(r['notable_buckets'])} | **{r['stance']}** |"
            )
        lines += ["", "## Promote candidates (extend to 300d)", ""]
        if promote.empty:
            lines.append("_None cleared promote_candidate (N/S≥2, net>0, N≥40)._")
        else:
            for _, r in promote.iterrows():
                lines.append(f"- **{r['symbol']}** `{r['tag']}` N/S {r['ns']:.2f}")
        if not short.empty:
            lines += ["", "## HP shortlist (≤3/book, dual-lift)", ""]
            for _, r in short.head(12).iterrows():
                lines.append(
                    f"- `{r['book']}` · {r['condition']}={r['bucket']} · "
                    f"n={int(r['n'])} WRΔ={r['wr_lift_pp']:.1f}pp avgΔ=${r['avg_lift']:.0f} "
                    f"inc_N/S={r['inc_ns']:.2f}"
                )
        lines += ["", f"Hub: `{HUB.relative_to(REPO)}`", ""]
        md = "\n".join(lines) + "\n"
        (HUB / "SUMMARY.md").write_text(md, encoding="utf-8")
        email_body = md + "\nNext: broker-replay promote candidates at 300 RTH days.\n"
        (HUB / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        if email:
            send_email(
                subject=f"potions: first-P75 HA candidates ({len(promote)} promote / {len(cand)} books)",
                body=email_body,
                to=to,
            )
        print(md, flush=True)
        complete_run(
            rid,
            net_usd=float(cand["net_usd"].sum()) if len(cand) else 0.0,
            ns=float(cand["ns"].mean()) if len(cand) else 0.0,
            trades=int(cand["trades"].sum()) if len(cand) else 0,
            meta={"promote": promote["symbol"].tolist() if len(promote) else []},
        )
        return 0
    except Exception:
        err = traceback.format_exc()
        (HUB / "FAILED.txt").write_text(err, encoding="utf-8")
        fail_run(rid, notes=err[-2000:])
        if email:
            try:
                send_email(subject="potions: first-P75 HA FAILED", body=err[-4000:], to=to)
            except Exception:
                pass
        print(err, flush=True)
        return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="MNQ,NQ,ES,MES")
    ap.add_argument("--suite-root", default=str(SUITE))
    ap.add_argument("--hub", default=str(DEFAULT_HUB))
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]
    return run(markets, args.email, args.to, Path(args.suite_root), Path(args.hub))


if __name__ == "__main__":
    raise SystemExit(main())
