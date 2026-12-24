"""H1-H8 hourly-P75 basket add-on to the certified CFD/FX/metals study.

Uses the same frozen-tape, $50k / 1.5× native MTM DD sleeve sizing as A1-A8.
Hourly P75 sleeves are the sweep-best Engine+PaperBroker books:

- XAUUSD all_year S_0_1_0 both cap1
- SPX500 all_year S_0_1_0 long cap2

  python -m live.hourly_p75_h_basket_study --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List

from .certified_cfd_fx_basket_study import (
    CAP_TO_DD,
    CAPITAL,
    HUB,
    REPO,
    Book,
    _books,
    _corr_matrix,
    _fmt,
    _plot,
    combine_books,
    load_book,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

P75_HUB = REPO / "live/state/hourly_p75_retest_limit_fx_cfd_metals"
XAU_SID = "xauusd_all_year_S_0_1_0_both_cap1"
SPX_SID = "spx500_all_year_S_0_1_0_long_cap2"

H_BASKETS: Dict[str, Dict[str, object]] = {
    "H1": {
        "keys": ["nas100_monday_or", "xauusd_hourly_p75"],
        "note": "Weekly breakout and metals exposure",
    },
    "H2": {
        "keys": ["nas100_v2b_width", "xauusd_hourly_p75"],
        "note": "Intraday and hourly diversification",
    },
    "H3": {
        "keys": ["usdjpy_asia_range", "xauusd_hourly_p75"],
        "note": "Currency and metals diversification",
    },
    "H4": {
        "keys": ["nas100_monday_or", "spx500_hourly_p75"],
        "note": "Higher-frequency A8-5 alternative",
    },
    "H5": {
        "keys": ["nas100_monday_or", "spx500_hourly_p75", "xauusd_hourly_p75"],
        "note": "Three distinct sleeves",
    },
    "H6": {
        "keys": ["nas100_clean_break", "nas100_v2b_width", "xauusd_hourly_p75"],
        "note": "Alternative to A1",
    },
    "H7": {
        "keys": ["usdjpy_monday_or", "xauusd_hourly_p75", "nas100_v2b_width"],
        "note": "Established research families across asset classes",
    },
    "H8": {
        "keys": ["xauusd_daily_p75", "xauusd_hourly_p75"],
        "note": "Same-instrument, different-timeframe diversification",
    },
}


def _hourly_books() -> List[Book]:
    return [
        Book(
            "xauusd_hourly_p75",
            "XAUUSD hourly P75 retest-limit both cap1",
            "metals",
            "XAUUSD",
            "USD",
            P75_HUB / "audits" / XAU_SID / XAU_SID / "equity_curve.csv",
            "hourly P75 sweep-best N/S 7.59",
        ),
        Book(
            "spx500_hourly_p75",
            "SPX500 hourly P75 retest-limit long cap2",
            "cfd",
            "SPX500",
            "USD",
            P75_HUB / "audits" / SPX_SID / SPX_SID / "equity_curve.csv",
            "hourly P75 sweep-best N/S 3.01",
        ),
    ]


def _pair_corr(corr) -> float:
    if corr is None or corr.empty or len(corr.columns) < 2:
        return float("nan")
    cols = list(corr.columns)
    return float(corr.loc[cols[0], cols[1]])


def _write_summary(
    native_rows: List[Dict[str, object]],
    basket_summaries: Dict[str, Dict[str, object]],
    books: Dict[str, Book],
) -> str:
    lines = [
        "# H1-H8 hourly P75 basket add-on",
        "",
        "Research only. Frozen broker tapes. Each sleeve is sized to $50,000 with",
        "capital = 1.5 × native max MTM stress DD, matching A1-A8.",
        "Hourly P75 books are the completed Engine+PaperBroker sweep-best variants:",
        "XAUUSD `all_year S_0_1_0` both cap1 (874 trades, native $174,311 / −$22,958 / N/S 7.59);",
        "SPX500 `all_year S_0_1_0` long cap2 (501 trades, native $1,404 / −$466 / N/S 3.01).",
        "Combined stress DD is the additive same-day sleeve stress path after that sizing.",
        "JPY books converted at 110. Shared-account joint broker replay is unverified.",
        "",
        "## Hourly P75 native books",
        "",
        "| Book | Class | Net | Native stress | N/S | Window |",
        "|---|---|---:|---:|---:|---|",
    ]
    for row in native_rows:
        if row["key"] not in {"xauusd_hourly_p75", "spx500_hourly_p75"}:
            continue
        lines.append(
            "| %s | %s | $%s | $%s | %.2f | %s → %s |"
            % (
                row["label"],
                row["asset_class"],
                format(row["net_usd"], ",.0f"),
                format(row["stress_dd_usd"], ",.0f"),
                row["ns"],
                row["start"],
                row["end"],
            )
        )
    lines += ["", "## Baskets", ""]
    for name, spec in H_BASKETS.items():
        row = basket_summaries[name]
        keys = list(spec["keys"])  # type: ignore[arg-type]
        lines.append("### %s" % name)
        lines.append("- Intent: %s" % spec["note"])
        lines.append("- Books: %s" % ", ".join(books[k].label if k in books else k for k in keys))
        if "error" in row:
            lines.append("- %s" % row["error"])
        else:
            lines.append("- Combined: %s" % _fmt(row))  # type: ignore[arg-type]
            lines.append("- Capital: $%s" % format(row["capital_usd"], ",.0f"))
            if row.get("pair_corr") is not None and len(keys) == 2:
                lines.append("- Sleeve daily P&L corr: %.3f" % float(row["pair_corr"]))
        lines.append("")
    lines += [
        "Research only. No demo resize. A1-A8 rankings are unchanged.",
        "Hub: %s" % HUB,
        "",
    ]
    text = "\n".join(lines)
    (HUB / "H_SUMMARY.md").write_text(text, encoding="utf-8")
    (HUB / "H_EMAIL.txt").write_text(text, encoding="utf-8")
    return text


def _append_certified_summary(text: str) -> None:
    summary_path = HUB / "SUMMARY.md"
    existing = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    marker = "## H1-H8 hourly P75 baskets"
    if marker in existing:
        existing = existing.split(marker)[0].rstrip() + "\n"
    appendix = [
        "",
        marker,
        "",
        "Research only. Same $50k / 1.5× native MTM DD sizing as A1-A8.",
        "Hourly P75 sleeves are the sweep-best books: XAUUSD both cap1 and SPX500 long cap2.",
        "Details: [`H_SUMMARY.md`](H_SUMMARY.md).",
        "",
    ]
    # Drop the H_SUMMARY header; keep the basket body.
    body = text.split("## Baskets", 1)[-1].strip()
    appendix.append(body)
    appendix.append("")
    summary_path.write_text(existing.rstrip() + "\n" + "\n".join(appendix) + "\n", encoding="utf-8")


def run() -> Dict[str, object]:
    HUB.mkdir(parents=True, exist_ok=True)
    books = {book.key: book for book in list(_books()) + _hourly_books()}
    needed: List[str] = []
    for spec in H_BASKETS.values():
        for key in spec["keys"]:  # type: ignore[union-attr]
            if key not in needed:
                needed.append(str(key))
    dailies = {}
    natives: Dict[str, Dict[str, float]] = {}
    native_rows: List[Dict[str, object]] = []
    missing: List[str] = []
    for key in needed:
        book = books[key]
        try:
            daily, met = load_book(book)
        except FileNotFoundError:
            missing.append(key)
            continue
        dailies[key] = daily
        natives[key] = met
        native_rows.append(
            {
                "key": book.key,
                "label": book.label,
                "asset_class": book.asset_class,
                "certified": book.certified,
                **met,
                "independently_profitable": bool(met["net_usd"] > 0),
            }
        )
        print(
            "loaded %s net=$%.0f stress=$%.0f N/S=%.2f %s→%s"
            % (key, met["net_usd"], met["stress_dd_usd"], met["ns"], met["start"], met["end"]),
            flush=True,
        )

    basket_summaries: Dict[str, Dict[str, object]] = {}
    for name, spec in H_BASKETS.items():
        keys = [str(k) for k in spec["keys"]]  # type: ignore[union-attr]
        missing_keys = [k for k in keys if k not in dailies]
        if missing_keys:
            basket_summaries[name] = {"error": "missing " + ",".join(missing_keys), "keys": keys}
            continue
        comb, metrics, scales = combine_books(
            dailies, keys, capital_each=CAPITAL, cap_to_dd=CAP_TO_DD, natives=natives
        )
        slug = name.lower()
        comb.to_csv(HUB / ("%s_combined_daily.csv" % slug))
        _plot(HUB / ("%s_equity.png" % slug), comb, "%s %s" % (name, spec["note"]))
        corr = _corr_matrix(dailies, keys)
        corr.to_csv(HUB / ("%s_corr.csv" % slug))
        row: Dict[str, object] = {**metrics, "scales": scales, "keys": keys, "note": spec["note"]}
        row["corr"] = corr.round(4).to_dict()
        if len(keys) == 2:
            row["pair_corr"] = _pair_corr(corr)
        basket_summaries[name] = row
        print("%s %s" % (name, _fmt(metrics)), flush=True)

    summary = {
        "missing": missing,
        "native": native_rows,
        "baskets": basket_summaries,
        "xauusd_sid": XAU_SID,
        "spx500_sid": SPX_SID,
    }
    (HUB / "H_SUMMARY.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    text = _write_summary(native_rows, basket_summaries, books)
    _append_certified_summary(text)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    rid = begin_run(
        run_class="sidecar",
        variant_slug="hourly_p75_h_baskets",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        notes="H1-H8 hourly P75 basket add-on to certified A1-A8 study",
        meta={"baskets": list(H_BASKETS), "xauusd": XAU_SID, "spx500": SPX_SID},
    )
    try:
        summary = run()
        baskets = summary.get("baskets") or {}
        h1 = baskets.get("H1") or {}
        complete_run(
            rid,
            net_usd=h1.get("net_usd"),
            stress_dd_usd=h1.get("stress_dd_usd"),
            close_mtm_dd_usd=h1.get("close_dd_usd"),
            ns=h1.get("ns"),
            sharpe=h1.get("sharpe"),
            notes="H1-H8 hourly P75 baskets",
            meta={
                "h_ns": {name: (baskets.get(name) or {}).get("ns") for name in H_BASKETS},
                "missing": summary.get("missing"),
            },
        )
        print((HUB / "H_SUMMARY.md").read_text(encoding="utf-8"))
        if args.email:
            send_email(
                subject="potions: H1-H8 hourly P75 baskets complete",
                body=(HUB / "H_EMAIL.txt").read_text(encoding="utf-8"),
            )
    except Exception:
        fail_run(rid, error=traceback.format_exc()[-1500:])
        if args.email:
            send_email(
                subject="potions: H1-H8 hourly P75 baskets FAILED",
                body=traceback.format_exc(),
            )
        raise


if __name__ == "__main__":
    main()
