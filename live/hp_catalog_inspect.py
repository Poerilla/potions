"""Retrospective causal catalog inspection of replayed fills / campaigns.

Annotates each campaign with completed-bar catalog features as of entry and,
optionally, runs a diagnostic mill profile on the expanded condition list.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.hp_catalog_inspect --fills PATH --symbol XAUUSD --email
  python -m live.hp_catalog_inspect --campaigns PATH --symbol NQ --tf 1h --profile --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Optional

import pandas as pd

from .hp_catalog.features import CATALOG_CONDITION_COLS, annotate_catalog, extend_condition_cols
from .hp_catalog.registry import catalog_inventory
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
DEFAULT_HUB = REPO / "live" / "state" / "hp_catalog"


def _campaigns_from_fills(path: Path, symbol: str, fee: float) -> pd.DataFrame:
    fills = pd.read_csv(path)
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills.get("quantity", 1), errors="coerce").fillna(1.0)
    rows = []
    key = "trade_id" if "trade_id" in fills.columns else None
    groups = fills.sort_values("ts").groupby(key) if key else [(i, fills.iloc[[i]]) for i in range(len(fills))]
    for trade_id, group in groups:
        if "reason" in group.columns:
            entries = group[group["reason"].astype(str) == "entry"]
            exits = group[group["reason"].astype(str) != "entry"]
        else:
            entries = group.iloc[:1]
            exits = group.iloc[1:]
        if entries.empty:
            continue
        entry = entries.iloc[0]
        side_raw = str(entry.get("side", "buy")).lower()
        side = "long" if side_raw in {"buy", "long", "1"} else "short"
        entry_px = float(entry["price"])
        net = 0.0
        for _, ex in exits.iterrows():
            qty = float(ex["quantity"])
            px = float(ex["price"])
            pts = px - entry_px if side == "long" else entry_px - px
            net += pts * qty - fee * qty
        rows.append(
            {
                "campaign_id": str(trade_id),
                "symbol": symbol.upper(),
                "side": side,
                "entry_ts": pd.Timestamp(entry["ts"]),
                "exit_ts": pd.Timestamp(exits["ts"].max()) if len(exits) else pd.NaT,
                "entry_price": entry_px,
                "net_usd": float(net),
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def _load_campaigns(path: Path, symbol: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    if "entry_ts" not in df.columns:
        raise ValueError("campaigns csv needs entry_ts")
    df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True).dt.tz_convert(NY)
    if "symbol" not in df.columns:
        df["symbol"] = symbol.upper()
    if "side" not in df.columns:
        df["side"] = "long"
    if "net_usd" not in df.columns:
        df["net_usd"] = 0.0
    return df


def _profile(ann: pd.DataFrame, min_n: int) -> pd.DataFrame:
    rows = []
    base_wr = float((ann["net_usd"] > 0).mean()) if len(ann) else 0.0
    base_avg = float(ann["net_usd"].mean()) if len(ann) else 0.0
    for col, title in CATALOG_CONDITION_COLS:
        if col not in ann.columns:
            continue
        for val, g in ann.groupby(col, dropna=False):
            n = int(len(g))
            if n < min_n:
                continue
            wr = float((g["net_usd"] > 0).mean())
            avg = float(g["net_usd"].mean())
            rows.append(
                {
                    "condition": title,
                    "bucket": str(val),
                    "n": n,
                    "wr": wr,
                    "avg_net": avg,
                    "net": float(g["net_usd"].sum()),
                    "wr_lift_pp": 100.0 * (wr - base_wr),
                    "avg_lift": avg - base_avg,
                    "coverage": n / max(len(ann), 1),
                }
            )
    out = pd.DataFrame(rows)
    if not out.empty:
        out = out.sort_values(["avg_lift", "wr_lift_pp"], ascending=False).reset_index(drop=True)
    return out


def run(
    *,
    fills: Optional[Path],
    campaigns: Optional[Path],
    symbol: str,
    tf: str,
    hub: Path,
    fee: float,
    min_n: int,
    profile: bool,
    include_raw: bool,
    rebuild: bool,
    email: bool,
    limit: int,
) -> Path:
    hub.mkdir(parents=True, exist_ok=True)
    inv = pd.DataFrame(catalog_inventory())
    inv.to_csv(hub / "catalog_inventory.csv", index=False)
    if fills is not None:
        camp = _campaigns_from_fills(fills, symbol, fee)
        src = str(fills)
    elif campaigns is not None:
        camp = _load_campaigns(campaigns, symbol)
        src = str(campaigns)
    else:
        raise ValueError("need --fills or --campaigns")
    if limit > 0:
        camp = camp.iloc[:limit].copy()
    ann = annotate_catalog(camp, symbol, tf=tf, include_raw=include_raw, rebuild=rebuild)
    n_bad = int((~ann["catalog_causality_ok"]).sum()) if "catalog_causality_ok" in ann.columns else 0
    ann.to_csv(hub / "annotated_campaigns.csv", index=False)
    cov_rows = []
    for col, title in CATALOG_CONDITION_COLS:
        if col not in ann.columns:
            cov_rows.append({"column": col, "title": title, "present": False, "non_na": 0})
            continue
        s = ann[col].astype(str)
        non_na = int((~s.str.endswith("_na") & (s != "nan") & (s != "None")).sum())
        cov_rows.append({"column": col, "title": title, "present": True, "non_na": non_na, "coverage": non_na / max(len(ann), 1)})
    cov = pd.DataFrame(cov_rows)
    cov.to_csv(hub / "mill_column_coverage.csv", index=False)
    profile_df = pd.DataFrame()
    if profile:
        profile_df = _profile(ann, min_n=min_n)
        profile_df.to_csv(hub / "catalog_profile.csv", index=False)
    summary = [
        "# HP catalog inspect",
        "",
        "Retrospective causal annotation of replayed campaigns. Diagnostic only.",
        "",
        "- Source: `%s`" % src,
        "- Symbol / clock: **%s** / **%s**" % (symbol.upper(), tf),
        "- Campaigns: **%d**" % len(ann),
        "- Catalog mill columns: **%d**" % len(CATALOG_CONDITION_COLS),
        "- Causality violations (`available_ts > entry_ts`): **%d**" % n_bad,
        "- Inventory rows: **%d**" % len(inv),
        "",
        "Features use completed bars only. Swing labels are confirmation-stamped.",
        "Do not promote filters from this inspect or from a catalog mill profile",
        "without nulls / holdout.",
        "",
        "Artifacts: `annotated_campaigns.csv`, `mill_column_coverage.csv`,",
        "`catalog_inventory.csv`" + (", `catalog_profile.csv`" if profile else "") + ".",
    ]
    if profile and not profile_df.empty:
        summary += ["", "## Top catalog buckets by avg lift (diagnostic)", ""]
        head = profile_df.head(12)
        summary.append("| condition | bucket | n | WR | avg lift |")
        summary.append("|---|---|---:|---:|---:|")
        for _, r in head.iterrows():
            summary.append(
                "| %s | %s | %d | %.1f%% | %.2f |"
                % (r["condition"], r["bucket"], int(r["n"]), 100.0 * r["wr"], r["avg_lift"])
            )
    (hub / "SUMMARY.md").write_text("\n".join(summary) + "\n", encoding="utf-8")
    email_txt = "\n".join(
        [
            "HP catalog inspect complete.",
            "Hub: %s" % hub,
            "Symbol %s tf=%s campaigns=%d causality_violations=%d" % (symbol.upper(), tf, len(ann), n_bad),
            "Mill columns %d. Diagnostic only; no filter promoted." % len(CATALOG_CONDITION_COLS),
        ]
    )
    (hub / "EMAIL.txt").write_text(email_txt + "\n", encoding="utf-8")
    (hub / "run_manifest.json").write_text(
        json.dumps(
            {
                "source": src,
                "symbol": symbol.upper(),
                "tf": tf,
                "campaigns": int(len(ann)),
                "causality_violations": n_bad,
                "profile": profile,
                "preflight": "live/state/hp_catalog/PREFLIGHT.md",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if email:
        send_email(subject="potions: HP catalog inspect %s" % symbol.upper(), body=email_txt)
    return hub


def main(argv: Optional[list] = None) -> None:
    p = argparse.ArgumentParser(description="Causal catalog inspect of replayed campaigns")
    p.add_argument("--fills", type=Path)
    p.add_argument("--campaigns", type=Path)
    p.add_argument("--symbol", required=True)
    p.add_argument("--tf", default="1h", choices=["5m", "1h", "1d"])
    p.add_argument("--hub", type=Path, default=None)
    p.add_argument("--fee", type=float, default=0.0)
    p.add_argument("--min-n", type=int, default=40)
    p.add_argument("--profile", action="store_true")
    p.add_argument("--raw", action="store_true")
    p.add_argument("--rebuild", action="store_true")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--email", action="store_true")
    args = p.parse_args(argv)
    hub = args.hub or (DEFAULT_HUB / ("inspect_%s_%s" % (args.symbol.lower(), args.tf)))
    rid = begin_run(
        run_class="ha",
        variant_slug="hp_catalog_inspect",
        instrument=args.symbol.upper(),
        hub_path=str(hub.relative_to(REPO) if hub.is_absolute() else hub),
        notes="causal catalog inspect of replayed campaigns",
    )
    try:
        if args.email:
            send_email(
                subject="potions: HP catalog inspect started %s" % args.symbol.upper(),
                body="Hub %s\nSymbol %s\n" % (hub, args.symbol),
            )
        run(
            fills=args.fills,
            campaigns=args.campaigns,
            symbol=args.symbol,
            tf=args.tf,
            hub=hub,
            fee=args.fee,
            min_n=args.min_n,
            profile=args.profile,
            include_raw=args.raw,
            rebuild=args.rebuild,
            email=args.email,
            limit=args.limit,
        )
        man = json.loads((hub / "run_manifest.json").read_text(encoding="utf-8"))
        complete_run(rid, trades=man.get("campaigns"), notes="catalog inspect; causality_violations=%s" % man.get("causality_violations"))
    except Exception as exc:
        fail_run(rid, error=str(exc))
        if args.email:
            send_email(subject="potions: HP catalog inspect FAILED", body=traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
