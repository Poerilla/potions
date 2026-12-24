"""Rerun gold Cap1 pairs and H baskets on the three M1 gold tapes.

The frozen 2026-12-21 pair and H1-H8 studies used the retired hourly gold
tape. This sidecar swaps only the gold sleeve onto:

- original Cap1 M1 E0
- EMA400 lag M1
- VWAP reclaim M1 E1 R0

Partner books stay on their frozen tapes. Writes a new hub and does not
overwrite the certified or half-size hubs.

  python -m live.cfd_fx_m1_gold_basket_rerun --email
"""

from __future__ import annotations

import argparse
import gc
import json
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from . import certified_cfd_fx_basket_study as basket
from . import cfd_fx_half_size_shared_account_margin as half
from . import hourly_p75_h_basket_study as hstudy
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run, log_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "cfd_fx_m1_gold_basket_rerun"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
DSR_TRIAL = "TRL-CFD-FX-M1-GOLD-BASKET-RERUN-20261223"
OLD_PAIR_CSV = (
    REPO / "live/state/cfd_fx_half_size_shared_account_margin/PAIRS_WITH_GOLD_HOURLY_CAP1.csv"
)
OLD_H_JSON = REPO / "live/state/certified_cfd_fx_basket_study/H_SUMMARY.json"

GOLD_VARIANTS = [
    {
        "key": "m1_e0_original",
        "label": "XAUUSD original Cap1 M1 E0",
        "published_ns": 3.35,
        "equity": REPO
        / "live/state/mtf_entry_research/audits/xauusd_h1p75_E0_R0_original"
        / "xauusd_h1p75_E0_R0_original/equity_curve.csv",
        "units": REPO
        / "live/state/mtf_entry_research/audits/xauusd_h1p75_E0_R0_original"
        / "xauusd_h1p75_E0_R0_original/unit_fills.csv",
        "fills": REPO / "live/state/mtf_entry_research/states/xauusd_h1p75_E0_R0_original/fills.csv",
    },
    {
        "key": "m1_ema400_lag",
        "label": "XAUUSD EMA400 lag M1",
        "published_ns": 8.06,
        "equity": REPO
        / "live/state/mtf_entry_research/ema300_lag_sensitivity/audits"
        / "xauusd_h1p75_E1_R0_ema400_lag/xauusd_h1p75_E1_R0_ema400_lag/equity_curve.csv",
        "units": REPO
        / "live/state/mtf_entry_research/ema300_lag_sensitivity/audits"
        / "xauusd_h1p75_E1_R0_ema400_lag/xauusd_h1p75_E1_R0_ema400_lag/unit_fills.csv",
        "fills": REPO
        / "live/state/mtf_entry_research/ema300_lag_sensitivity/state"
        / "xauusd_h1p75_E1_R0_ema400_lag/fills.csv",
    },
    {
        "key": "m1_vwap_reclaim",
        "label": "XAUUSD VWAP reclaim M1 E1 R0",
        "published_ns": 4.01,
        "equity": REPO
        / "live/state/mtf_entry_research/audits/xauusd_h1p75_E1_R0_vwap_reclaim"
        / "xauusd_h1p75_E1_R0_vwap_reclaim/equity_curve.csv",
        "units": REPO
        / "live/state/mtf_entry_research/audits/xauusd_h1p75_E1_R0_vwap_reclaim"
        / "xauusd_h1p75_E1_R0_vwap_reclaim/unit_fills.csv",
        "fills": REPO / "live/state/mtf_entry_research/states/xauusd_h1p75_E1_R0_vwap_reclaim/fills.csv",
    },
]


def _log(msg: str) -> None:
    print(msg, flush=True)


def _mark_dsr_complete(trial_id: str) -> None:
    if not DSR.exists() or not trial_id:
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if trial_id in line and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def _pair_book(spec: Dict) -> half.Book:
    return half.Book(
        spec["key"],
        spec["label"],
        "XAUUSD",
        "metals",
        "USD",
        spec["equity"],
        spec["units"],
        spec["fills"],
        float(spec["published_ns"]),
        named=True,
    )


def _h_book(spec: Dict) -> basket.Book:
    return basket.Book(
        "xauusd_hourly_p75",
        spec["label"],
        "metals",
        "XAUUSD",
        "USD",
        spec["equity"],
        "M1 gold sleeve %s" % spec["key"],
    )


def _fast_equity(book: half.Book) -> pd.DataFrame:
    raw = pd.read_csv(
        book.equity_path,
        usecols=["ts", "close_equity_points", "intrabar_stress_points"],
    )
    ts = pd.to_datetime(raw["ts"], utc=True, errors="coerce").dt.tz_convert(half.NY)
    close = half._usd(pd.to_numeric(raw["close_equity_points"], errors="coerce"), book.instrument, book.quote)
    stress = half._usd(
        pd.to_numeric(raw["intrabar_stress_points"], errors="coerce"), book.instrument, book.quote
    )
    frame = pd.DataFrame({"ts": ts, "close": close, "stress": stress}).dropna()
    frame = frame.sort_values("ts")
    frame["close"] *= book.native_scale
    frame["stress"] *= book.native_scale
    return frame.reset_index(drop=True)


def _load_gold_pair(book: half.Book) -> Dict:
    if not book.equity_path.exists():
        raise FileNotFoundError(str(book.equity_path))
    eq = _fast_equity(book)
    units = half.load_units(book)
    margin = half.margin_events(book, units)
    native = half.equity_metrics(eq)
    daily = half.daily_path(eq, margin)
    peak_im = float(margin["im_usd"].max()) if len(margin) else 0.0
    half_peak = peak_im * half.HALF
    half_net = native["net_usd"] * half.HALF
    half_stress = native["stress_dd_usd"] * half.HALF
    half_daily = daily.copy()
    half_daily["close"] *= half.HALF
    half_daily["stress"] *= half.HALF
    half_daily["im_usd"] *= half.HALF
    margin_acct = half.account_walk(half_daily, half_peak if half_peak > 0 else 1.0)
    survival_cap = half_peak + abs(half_stress)
    survival_acct = half.account_walk(half_daily, survival_cap if survival_cap > 0 else 1.0)
    return {
        "book": book,
        "eq": eq,
        "units": units,
        "margin": margin,
        "daily": daily,
        "half_daily": half_daily,
        "native": native,
        "peak_im_native": peak_im,
        "peak_im_half": half_peak,
        "half_net": half_net,
        "half_stress": half_stress,
        "half_ns": half._ns(half_net, half_stress),
        "margin_account": margin_acct,
        "survival_account": survival_acct,
        "campaigns": int(len(units)),
        "peak_open_units": float(margin["open_units"].max()) if len(margin) else 0.0,
    }


def _trim(item: Dict) -> Dict:
    keep = dict(item)
    keep.pop("units", None)
    keep.pop("margin", None)
    keep.pop("daily", None)
    return keep


def _joint_row(name: str, result: Dict, members: Sequence[str]) -> Dict:
    return {
        "account_id": name,
        "members": "+".join(members),
        "start": result["start"],
        "end": result["end"],
        "half_net": result["net_usd"],
        "half_stress": result["stress_dd_usd"],
        "half_ns": result["ns"],
        "peak_im": result["peak_im_usd"],
        "margin_capital": result["margin_account"]["start_capital"],
        "margin_label": result["margin_account"]["label"],
        "margin_closeout_days": result["margin_account"]["closeout_days"],
        "margin_min_free": result["margin_account"]["min_free_equity_usd"],
        "survival_capital": result["survival_account"]["start_capital"],
        "survival_label": result["survival_account"]["label"],
        "net_xau": result["net_xau"],
    }


def _load_partners() -> tuple[List[Dict], List[Dict]]:
    loaded: List[Dict] = []
    missing: List[Dict] = []
    for book in half.catalog():
        if book.native_ns <= half.NS_MIN:
            continue
        try:
            item = half.load_book(book)
            tape_ns = float(item["native"]["ns"])
            if tape_ns <= half.NS_MIN:
                missing.append({"book_id": book.book_id, "error": "tape N/S %.2f <= %.2f" % (tape_ns, half.NS_MIN)})
                _log("INELIGIBLE %s tapeNS %.2f" % (book.book_id, tape_ns))
                continue
            loaded.append(_trim(item))
            _log(
                "loaded partner %s native %.0f / %.0f / N/S %.2f halfNS %.2f"
                % (
                    book.book_id,
                    item["native"]["net_usd"],
                    item["native"]["stress_dd_usd"],
                    tape_ns,
                    item["half_ns"],
                )
            )
        except Exception as exc:
            missing.append({"book_id": book.book_id, "error": str(exc)})
            _log("MISSING %s %s" % (book.book_id, exc))
        gc.collect()
    return loaded, missing


def _run_pairs(gold: Dict, partners: List[Dict], out_dir: Path) -> Dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    by_id = {x["book"].book_id: x for x in partners}
    gold_id = gold["book"].book_id
    named_ids = [gold_id, "xauusd_hourly_half_size_narrow", "nas100_v2b_s001"]
    named = [gold] + [by_id[i] for i in named_ids[1:] if i in by_id]
    if len(named) != 3:
        raise RuntimeError("named trio incomplete: %s" % [x["book"].book_id for x in named])
    trio = half.combine_joint(named, net_xau=False)
    trio_netted = half.combine_joint(named, net_xau=True)
    pair_gold_nas = half.combine_joint([gold, by_id["nas100_v2b_s001"]])
    joints = pd.DataFrame(
        [
            _joint_row("named_trio_independent_lots", trio, named_ids),
            _joint_row("named_trio_xau_netted", trio_netted, named_ids),
            _joint_row("%s_plus_nas100_s001" % gold_id, pair_gold_nas, [gold_id, "nas100_v2b_s001"]),
        ]
    )
    joints.to_csv(out_dir / "JOINT_ACCOUNTS.csv", index=False)
    trio["daily"].to_csv(out_dir / "named_trio_daily.csv", index=False)

    pair_rows = []
    pair_daily = out_dir / "pairs"
    pair_daily.mkdir(exist_ok=True)
    for item in partners:
        partner_id = item["book"].book_id
        if partner_id == gold_id:
            continue
        members = [gold_id, partner_id]
        independent = half.combine_joint([gold, item], net_xau=False)
        row = _joint_row("%s_plus_%s" % (gold_id, partner_id), independent, members)
        row["partner_id"] = partner_id
        row["partner_instrument"] = item["book"].instrument
        row["partner_published_ns"] = item["book"].native_ns
        row["xau_overlap"] = item["book"].instrument == "XAUUSD"
        if item["book"].instrument == "XAUUSD":
            netted = half.combine_joint([gold, item], net_xau=True)
            row["netted_peak_im"] = netted["peak_im_usd"]
            row["netted_margin_capital"] = netted["margin_account"]["start_capital"]
            row["netted_margin_label"] = netted["margin_account"]["label"]
            row["netted_margin_min_free"] = netted["margin_account"]["min_free_equity_usd"]
            row["netted_survival_capital"] = netted["survival_account"]["start_capital"]
            row["netted_survival_label"] = netted["survival_account"]["label"]
        else:
            row["netted_peak_im"] = independent["peak_im_usd"]
            row["netted_margin_capital"] = independent["margin_account"]["start_capital"]
            row["netted_margin_label"] = independent["margin_account"]["label"]
            row["netted_margin_min_free"] = independent["margin_account"]["min_free_equity_usd"]
            row["netted_survival_capital"] = independent["survival_account"]["start_capital"]
            row["netted_survival_label"] = independent["survival_account"]["label"]
        pair_rows.append(row)
        independent["daily"].to_csv(pair_daily / ("%s_daily.csv" % partner_id), index=False)
        _log(
            "pair %s %s ns %.2f net %.0f stress %.0f %s"
            % (
                gold_id,
                partner_id,
                independent["ns"],
                independent["net_usd"],
                independent["stress_dd_usd"],
                independent["margin_account"]["label"],
            )
        )
        gc.collect()
    pairs = pd.DataFrame(pair_rows).sort_values(["half_ns", "half_net"], ascending=False)
    pairs.to_csv(out_dir / "PAIRS.csv", index=False)
    return {
        "gold": {
            "book_id": gold_id,
            "label": gold["book"].label,
            "campaigns": gold["campaigns"],
            "native_net": gold["native"]["net_usd"],
            "native_stress": gold["native"]["stress_dd_usd"],
            "native_ns": gold["native"]["ns"],
            "half_net": gold["half_net"],
            "half_stress": gold["half_stress"],
            "half_ns": gold["half_ns"],
            "start": gold["native"]["start"],
            "end": gold["native"]["end"],
            "peak_open_units": gold["peak_open_units"],
        },
        "trio": {
            "net_usd": trio["net_usd"],
            "stress_dd_usd": trio["stress_dd_usd"],
            "ns": trio["ns"],
            "peak_im_usd": trio["peak_im_usd"],
            "margin_label": trio["margin_account"]["label"],
            "start": trio["start"],
            "end": trio["end"],
        },
        "pairs": pairs,
        "n_pairs": int(len(pairs)),
        "best_partner": None if pairs.empty else str(pairs.iloc[0]["partner_id"]),
        "best_ns": None if pairs.empty else float(pairs.iloc[0]["half_ns"]),
        "best_net": None if pairs.empty else float(pairs.iloc[0]["half_net"]),
        "best_stress": None if pairs.empty else float(pairs.iloc[0]["half_stress"]),
    }


def _load_h_partners() -> tuple[Dict[str, pd.DataFrame], Dict[str, Dict[str, float]], List[Dict]]:
    books = {book.key: book for book in list(basket._books()) + hstudy._hourly_books()}
    needed: List[str] = []
    for spec in hstudy.H_BASKETS.values():
        for key in spec["keys"]:  # type: ignore[union-attr]
            if key not in needed and key != "xauusd_hourly_p75":
                needed.append(str(key))
    dailies: Dict[str, pd.DataFrame] = {}
    natives: Dict[str, Dict[str, float]] = {}
    native_rows: List[Dict] = []
    for key in needed:
        daily, met = basket.load_book(books[key])
        dailies[key] = daily
        natives[key] = met
        native_rows.append({"key": key, "label": books[key].label, **met})
        _log(
            "loaded H partner %s net=$%.0f stress=$%.0f N/S=%.2f"
            % (key, met["net_usd"], met["stress_dd_usd"], met["ns"])
        )
    return dailies, natives, native_rows


def _run_h(spec: Dict, partner_dailies: Dict, partner_natives: Dict, out_dir: Path) -> Dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    gold_book = _h_book(spec)
    daily, met = basket.load_book(gold_book)
    dailies = dict(partner_dailies)
    natives = dict(partner_natives)
    dailies["xauusd_hourly_p75"] = daily
    natives["xauusd_hourly_p75"] = met
    _log(
        "loaded H gold %s net=$%.0f stress=$%.0f N/S=%.2f %s→%s"
        % (spec["key"], met["net_usd"], met["stress_dd_usd"], met["ns"], met["start"], met["end"])
    )
    basket_summaries: Dict[str, Dict] = {}
    for name, basket_spec in hstudy.H_BASKETS.items():
        keys = [str(k) for k in basket_spec["keys"]]  # type: ignore[union-attr]
        if "xauusd_hourly_p75" not in keys:
            continue
        comb, metrics, scales = basket.combine_books(
            dailies,
            keys,
            capital_each=basket.CAPITAL,
            cap_to_dd=basket.CAP_TO_DD,
            natives=natives,
        )
        slug = name.lower()
        comb.to_csv(out_dir / ("%s_combined_daily.csv" % slug))
        corr = basket._corr_matrix(dailies, keys)
        corr.to_csv(out_dir / ("%s_corr.csv" % slug))
        row: Dict[str, object] = {**metrics, "scales": scales, "keys": keys, "note": basket_spec["note"]}
        if len(keys) == 2:
            row["pair_corr"] = hstudy._pair_corr(corr)
        basket_summaries[name] = row
        _log("%s %s %s" % (spec["key"], name, basket._fmt(metrics)))
    payload = {
        "gold": {
            "key": spec["key"],
            "label": spec["label"],
            "net_usd": met["net_usd"],
            "stress_dd_usd": met["stress_dd_usd"],
            "ns": met["ns"],
            "start": met["start"],
            "end": met["end"],
        },
        "baskets": basket_summaries,
    }
    (out_dir / "H_SUMMARY.json").write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return payload


def _old_h() -> Dict[str, Dict]:
    if not OLD_H_JSON.exists():
        return {}
    raw = json.loads(OLD_H_JSON.read_text(encoding="utf-8"))
    return raw.get("baskets") or {}


def _old_pairs() -> pd.DataFrame:
    if not OLD_PAIR_CSV.exists():
        return pd.DataFrame()
    return pd.read_csv(OLD_PAIR_CSV)


def _money(x: float) -> str:
    return half.money(float(x))


def _write_summary(results: Dict) -> str:
    old_pairs = _old_pairs()
    old_best = None if old_pairs.empty else old_pairs.iloc[0]
    old_h = _old_h()
    lines = [
        "# M1 gold basket and Cap1 pair rerun",
        "",
        "Research only. Frozen partner tapes. Gold sleeve swapped from the retired H1 Cap1 tape",
        "onto the three M1 minute tapes from the gold-sleeve table: original Cap1 M1 E0,",
        "EMA400 lag M1, and VWAP reclaim M1. All three remain Cap1 (units = trades).",
        "Pair N/S uses half research size and the aligned native bar path. H baskets keep",
        "$50,000 / 1.5 × native MTM DD sleeve sizing. Frozen H1 hubs are unchanged.",
        "DSR `%s`." % DSR_TRIAL,
        "",
        "## Gold sleeves",
        "",
        "| Gold sleeve | Campaigns | Native net | Native stress | Native N/S | Half N/S | Peak open |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for spec in GOLD_VARIANTS:
        gold = results[spec["key"]]["pairs"]["gold"]
        lines.append(
            "| %s | %d | %s | %s | %.2f | %.2f | %.1f |"
            % (
                spec["label"],
                gold["campaigns"],
                _money(gold["native_net"]),
                _money(gold["native_stress"]),
                gold["native_ns"],
                gold["half_ns"],
                gold["peak_open_units"],
            )
        )
    lines += [
        "",
        "## Best half-size pair",
        "",
        "| Gold sleeve | Best partner | Half net | Half stress | N/S |",
        "|---|---|---:|---:|---:|",
    ]
    if old_best is not None:
        lines.append(
            "| Retired H1 Cap1 | %s | %s | %s | %.2f |"
            % (
                old_best["partner_id"],
                _money(old_best["half_net"]),
                _money(old_best["half_stress"]),
                old_best["half_ns"],
            )
        )
    for spec in GOLD_VARIANTS:
        pair = results[spec["key"]]["pairs"]
        lines.append(
            "| %s | %s | %s | %s | %.2f |"
            % (
                spec["label"],
                pair["best_partner"],
                _money(pair["best_net"]),
                _money(pair["best_stress"]),
                pair["best_ns"],
            )
        )
    lines += ["", "## Named trio", ""]
    lines.append("| Gold sleeve | Half net | Half stress | N/S | Peak IM | Margin | Window |")
    lines.append("|---|---:|---:|---:|---:|---|---|")
    for spec in GOLD_VARIANTS:
        trio = results[spec["key"]]["pairs"]["trio"]
        lines.append(
            "| %s | %s | %s | %.2f | %s | %s | %s → %s |"
            % (
                spec["label"],
                _money(trio["net_usd"]),
                _money(trio["stress_dd_usd"]),
                trio["ns"],
                _money(trio["peak_im_usd"]),
                trio["margin_label"],
                str(trio["start"])[:10],
                str(trio["end"])[:10],
            )
        )
    lines += ["", "## Pair boards", ""]
    for spec in GOLD_VARIANTS:
        pairs = results[spec["key"]]["pairs"]["pairs"]
        lines.append("### %s" % spec["label"])
        lines.append("")
        lines.append("| Partner | Half net | Half stress | N/S | Peak IM | Margin | vs old H1 N/S |")
        lines.append("|---|---:|---:|---:|---:|---|---:|")
        old_map = {}
        if not old_pairs.empty:
            old_map = {str(r.partner_id): float(r.half_ns) for r in old_pairs.itertuples(index=False)}
        for rec in pairs.itertuples(index=False):
            old_ns = old_map.get(str(rec.partner_id))
            delta = "" if old_ns is None else "%.2f" % (float(rec.half_ns) - old_ns)
            lines.append(
                "| %s | %s | %s | %.2f | %s | %s | %s |"
                % (
                    rec.partner_id,
                    _money(rec.half_net),
                    _money(rec.half_stress),
                    rec.half_ns,
                    _money(rec.peak_im),
                    rec.margin_label,
                    delta,
                )
            )
        lines.append("")
    lines += [
        "## H baskets",
        "",
        "H4 has no gold sleeve and is unchanged. Combined stress is the additive same-day path after sizing.",
        "",
        "| Basket | Retired H1 Cap1 | M1 E0 original | M1 EMA400 lag | M1 VWAP reclaim |",
        "|---|---|---|---|---|",
    ]
    for name in hstudy.H_BASKETS:
        cells = []
        old = old_h.get(name) or {}
        if "error" in old or not old:
            cells.append("n/a")
        else:
            cells.append(
                "%s / %s / %.2f" % (_money(old["net_usd"]), _money(old["stress_dd_usd"]), old["ns"])
            )
        for spec in GOLD_VARIANTS:
            row = (results[spec["key"]]["h"]["baskets"] or {}).get(name)
            if row is None:
                cells.append("unchanged" if name == "H4" else "n/a")
            elif "error" in row:
                cells.append(str(row["error"]))
            else:
                cells.append(
                    "%s / %s / %.2f"
                    % (_money(row["net_usd"]), _money(row["stress_dd_usd"]), row["ns"])
                )
        lines.append("| %s | %s |" % (name, " | ".join(cells)))
    lines += [
        "",
        "## Stance",
        "",
        "Research only. No demo resize or promotion. Ranking source of truth remains the",
        "1-minute Engine tape. EMA400 lag is the M1 Cap1 gold lead among these three tapes.",
        "",
        "Hub: `%s`" % HUB,
        "",
    ]
    text = "\n".join(lines)
    (HUB / "SUMMARY.md").write_text(text, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(text, encoding="utf-8")
    return text


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="sidecar",
        variant_slug="cfd_fx_m1_gold_basket_rerun",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR_TRIAL,
        notes="M1 gold Cap1/EMA400/VWAP rerun of half-size pairs and H baskets",
        meta={"gold": [x["key"] for x in GOLD_VARIANTS]},
    )
    try:
        _log("loading partner books")
        partners, missing = _load_partners()
        (HUB / "PARTNERS.json").write_text(
            json.dumps(
                {
                    "loaded": [x["book"].book_id for x in partners],
                    "missing": missing,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _log("loading H partner books")
        h_dailies, h_natives, h_native_rows = _load_h_partners()
        (HUB / "H_PARTNERS.json").write_text(json.dumps(h_native_rows, indent=2, default=str) + "\n", encoding="utf-8")
        results: Dict[str, Dict] = {}
        for spec in GOLD_VARIANTS:
            vdir = HUB / spec["key"]
            vdir.mkdir(parents=True, exist_ok=True)
            _log("loading gold pair tape %s" % spec["key"])
            gold = _load_gold_pair(_pair_book(spec))
            _log(
                "gold %s campaigns %d native %.0f / %.0f / N/S %.2f peak_open %.1f"
                % (
                    spec["key"],
                    gold["campaigns"],
                    gold["native"]["net_usd"],
                    gold["native"]["stress_dd_usd"],
                    gold["native"]["ns"],
                    gold["peak_open_units"],
                )
            )
            if gold["peak_open_units"] > 1.01:
                raise RuntimeError("%s is not Cap1: peak open %.2f" % (spec["key"], gold["peak_open_units"]))
            pair_res = _run_pairs(gold, partners, vdir / "pairs")
            gold.pop("eq", None)
            gc.collect()
            _log("running H baskets %s" % spec["key"])
            h_res = _run_h(spec, h_dailies, h_natives, vdir / "h_baskets")
            results[spec["key"]] = {"pairs": pair_res, "h": h_res}
            gc.collect()
        summary_payload = {
            spec["key"]: {
                "gold": results[spec["key"]]["pairs"]["gold"],
                "best_partner": results[spec["key"]]["pairs"]["best_partner"],
                "best_ns": results[spec["key"]]["pairs"]["best_ns"],
                "best_net": results[spec["key"]]["pairs"]["best_net"],
                "best_stress": results[spec["key"]]["pairs"]["best_stress"],
                "trio": results[spec["key"]]["pairs"]["trio"],
                "h_ns": {
                    name: (results[spec["key"]]["h"]["baskets"].get(name) or {}).get("ns")
                    for name in hstudy.H_BASKETS
                    if name != "H4"
                },
            }
            for spec in GOLD_VARIANTS
        }
        (HUB / "BOARD.json").write_text(json.dumps(summary_payload, indent=2, default=str) + "\n", encoding="utf-8")
        text = _write_summary(results)
        ema = results["m1_ema400_lag"]["pairs"]
        complete_run(
            rid,
            net_usd=ema["best_net"],
            stress_dd_usd=ema["best_stress"],
            ns=ema["best_ns"],
            notes="M1 gold basket/pair rerun complete; EMA400 best pair %s" % ema["best_partner"],
            meta=summary_payload,
        )
        for spec in GOLD_VARIANTS:
            pair = results[spec["key"]]["pairs"]
            log_run(
                run_class="sidecar",
                variant_slug="cfd_fx_m1_gold_pairs_%s" % spec["key"],
                instrument="MULTI",
                hub_path=str((HUB / spec["key"] / "pairs").relative_to(REPO)),
                net_usd=pair["best_net"],
                stress_dd_usd=pair["best_stress"],
                ns=pair["best_ns"],
                notes="half-size pairs vs %s; best %s" % (spec["key"], pair["best_partner"]),
                dsr_trial_id=DSR_TRIAL,
            )
            h6 = results[spec["key"]]["h"]["baskets"].get("H6") or {}
            log_run(
                run_class="sidecar",
                variant_slug="cfd_fx_m1_gold_h_baskets_%s" % spec["key"],
                instrument="MULTI",
                hub_path=str((HUB / spec["key"] / "h_baskets").relative_to(REPO)),
                net_usd=h6.get("net_usd"),
                stress_dd_usd=h6.get("stress_dd_usd"),
                ns=h6.get("ns"),
                notes="H baskets with gold sleeve %s" % spec["key"],
                dsr_trial_id=DSR_TRIAL,
            )
        _mark_dsr_complete(DSR_TRIAL)
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "complete": True,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "board": summary_payload,
                },
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        if email:
            send_email(subject="potions: M1 gold basket and Cap1 pair rerun complete", body=text)
        print(text)
        return results
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-1500:])
        if email:
            send_email(
                subject="potions: M1 gold basket and Cap1 pair rerun CRASH",
                body=traceback.format_exc(),
            )
        raise


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    run(email=args.email)


if __name__ == "__main__":
    main()
