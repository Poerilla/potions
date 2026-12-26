"""Chart every NAS100 4-hour P75 boundary-reclaim fill on the 60% stop book.

The book keeps the original 1R target, places the stop 60% of the P75 range
in from the broken boundary, and allows one same-side reclaim after a stop.

  python -m live.nas100_h4_p75_sl60_re2_charts --email
"""

from __future__ import annotations

import argparse
import traceback
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .mtf_ema_pullback_sample_charts import _range_from_r0, _ts
from .mtf_entry.cache import load_m1_csv
from .nas100_h4_p75_boundary_reclaim import plot_trade
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim_stops"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
SID = "nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2"
CHART_DIR = HUB / "charts_sl60_re2"
TITLE = "NAS100 4h P75 boundary reclaim, 60% stop, second reclaim after a stop"


def load_trades() -> pd.DataFrame:
    opps = pd.read_csv(HUB / "opps" / ("%s.csv" % SID))
    units = pd.read_csv(HUB / "audits" / SID / SID / "unit_fills.csv")
    units["trade_id"] = units["trade_id"].astype(str)
    unit_map = units.set_index("trade_id")
    rows: List[Dict] = []
    current_range_ts: Dict[int, pd.Timestamp] = {}
    last_range_seq = None
    last_range_ts = None
    arms: Dict[str, Dict] = {}
    submits: Dict[str, Dict] = {}
    entries: Dict[str, Dict] = {}
    for rec in opps.itertuples(index=False):
        event = str(rec.event)
        if event == "new_range":
            seq = int(float(rec.range_seq))
            current_range_ts[seq] = _ts(rec.ts)
            last_range_seq = seq
            last_range_ts = current_range_ts[seq]
            continue
        opp_id = str(rec.opp_id) if pd.notna(rec.opp_id) else ""
        if event == "arm" and opp_id:
            seq = int(float(rec.range_seq)) if pd.notna(rec.range_seq) else last_range_seq
            arms[opp_id] = {
                "range_seq": seq,
                "side": str(rec.side),
                "arm_ts": _ts(rec.ts),
                "range_ts": current_range_ts.get(seq, last_range_ts),
                "orig_stop": float(rec.stop),
                "orig_target": float(rec.target),
                "second": str(rec.reason) == "second_reclaim" or str(opp_id).endswith("_re2"),
            }
        elif event == "submit" and opp_id:
            submits[opp_id] = {"submit_ts": _ts(rec.ts), "submit_px": float(rec.price) if pd.notna(rec.price) else np.nan}
        elif event == "entry" and opp_id:
            entries[opp_id] = {
                "entry_ts": _ts(rec.ts),
                "entry_price": float(rec.price),
                "stop": float(rec.stop),
                "target": float(rec.target),
            }
        elif event == "exit" and opp_id and opp_id in entries:
            arm = arms.get(opp_id, {})
            submit = submits.get(opp_id, {})
            entry = entries[opp_id]
            unit = unit_map.loc[opp_id] if opp_id in unit_map.index else None
            side = str(arm.get("side") or "long")
            stop = float(entry["stop"])
            target = float(entry["target"])
            rng_lo, rng_hi = _range_from_r0(side, float(arm["orig_stop"]), float(arm["orig_target"]))
            if unit is not None:
                net = float(unit.usd)
            elif side == "long":
                net = float(rec.price) - float(entry["entry_price"])
            else:
                net = float(entry["entry_price"]) - float(rec.price)
            rows.append(
                {
                    "trade_id": opp_id,
                    "range_seq": int(arm.get("range_seq") or 0),
                    "side": side,
                    "range_ts": arm.get("range_ts"),
                    "arm_ts": arm.get("arm_ts"),
                    "submit_ts": submit.get("submit_ts"),
                    "entry_ts": entry["entry_ts"],
                    "exit_ts": _ts(rec.ts),
                    "entry_price": float(entry["entry_price"]),
                    "exit_price": float(rec.price),
                    "exit_reason": str(rec.reason),
                    "stop": stop,
                    "target": target,
                    "rng_lo": rng_lo,
                    "rng_hi": rng_hi,
                    "second_reclaim": bool(arm.get("second")),
                    "net_usd": net,
                }
            )
    trades = pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)
    if trades.empty:
        return trades
    trades["seq"] = np.arange(1, len(trades) + 1)
    trades["win"] = trades["net_usd"] >= 0
    return trades


def chart_trades(trades: pd.DataFrame) -> Path:
    CHART_DIR.mkdir(parents=True, exist_ok=True)
    print("loading NAS100 M1 for charts", flush=True)
    m1 = load_m1_csv(M1_PATH)
    rows = []
    for i, rec in trades.iterrows():
        idx = i + 1
        tag = "win" if rec["win"] else "loss"
        kind = "re2" if rec["second_reclaim"] else "first"
        fname = "%03d_%s_%s_%s_%s.png" % (idx, tag, rec["side"], kind, str(rec["trade_id"]).replace(":", "").replace("+", ""))
        rec = rec.copy()
        rec["seq"] = idx
        meta = plot_trade(m1, rec, CHART_DIR / fname, title_prefix=TITLE)
        rows.append(
            {
                "idx": idx,
                "session": str(rec["entry_ts"]),
                "trade_id": rec["trade_id"],
                "side": rec["side"],
                "second_reclaim": bool(rec["second_reclaim"]),
                "exit_reason": rec["exit_reason"],
                "trades": 1,
                "net_usd": float(rec["net_usd"]),
                "chart": fname,
                "tf_minutes": meta["tf_minutes"],
            }
        )
        print("chart", fname, flush=True)
    manifest = pd.DataFrame(rows)
    manifest.to_csv(HUB / "chart_manifest_sl60_re2.csv", index=False)
    lines = [
        "# NAS100 4-hour P75 boundary reclaim, 60% stop, second reclaim after a stop",
        "",
        "Research only. Engine+PaperBroker fills from `%s`." % SID,
        "",
        "Stop is 60% of the P75 range in from the broken boundary. Target stays the original 1R.",
        "A second same-side reclaim is allowed only after a stop, on a later bar.",
        "",
        "Book: %d trades, net $%.0f. Second-reclaim fills: %d."
        % (len(trades), float(trades["net_usd"].sum()) if len(trades) else 0.0, int(trades["second_reclaim"].sum()) if len(trades) else 0),
        "",
        "| idx | trade | side | reclaim | exit | net | chart |",
        "|---:|---|---|---|---|---:|---|",
    ]
    for rec in manifest.itertuples(index=False):
        lines.append(
            "| %d | `%s` | %s | %s | %s | %.0f | [%s](charts_sl60_re2/%s) |"
            % (int(rec.idx), rec.trade_id, rec.side, "second" if rec.second_reclaim else "first", rec.exit_reason, float(rec.net_usd), rec.chart, rec.chart)
        )
    (HUB / "INDEX_SL60_RE2.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    zip_path = HUB / "nas100_h4_sl60_re2_charts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in manifest["chart"].tolist():
            zf.write(CHART_DIR / str(name), arcname=str(name))
        zf.write(HUB / "INDEX_SL60_RE2.md", arcname="INDEX_SL60_RE2.md")
        zf.write(HUB / "chart_manifest_sl60_re2.csv", arcname="chart_manifest_sl60_re2.csv")
    return zip_path


def email_charts(trades: pd.DataFrame, zip_path: Path) -> None:
    body = (
        "NAS100 4-hour P75 boundary reclaim charts\n\n"
        "Book: 60%% stop, one same-side reclaim after a stop.\n"
        "%d trades, net $%.0f. Second-reclaim fills: %d.\n"
        "Each chart shows the 4-hour P75 range, the 60%% stop, the original 1R target, the reclaim, the fill, and the exit.\n"
        "Hub: %s\n"
        "Research only. No live, demo, daemon, or funding change.\n"
        % (len(trades), float(trades["net_usd"].sum()), int(trades["second_reclaim"].sum()), HUB)
    )
    (HUB / "EMAIL_CHARTS_SL60_RE2.txt").write_text(body, encoding="utf-8")
    pngs = sorted(CHART_DIR.glob("*.png"))
    batch: List[Path] = []
    batch_bytes = 0
    part = 1
    for png in pngs:
        size = png.stat().st_size
        if batch and (len(batch) >= 12 or batch_bytes + size > 18 * 1024 * 1024):
            send_email(subject="potions: NAS100 4h P75 60%% stop reentry charts %d" % part, body=body, attachments=batch)
            part += 1
            batch = []
            batch_bytes = 0
        batch.append(png)
        batch_bytes += size
    send_email(
        subject="potions: NAS100 4h P75 60% stop reentry trades",
        body=body,
        attachments=(batch + [zip_path, HUB / "INDEX_SL60_RE2.md"]),
    )


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="other",
        variant_slug="nas100_h4_p75_sl60_re2_charts",
        instrument="NAS100",
        hub_path=str(HUB),
        notes="chart pack for 60% stop and stop reentry",
    )
    try:
        trades = load_trades()
        if len(trades) != 104:
            raise RuntimeError("expected 104 fills, got %d" % len(trades))
        zip_path = chart_trades(trades)
        if args.email:
            email_charts(trades, zip_path)
        complete_run(rid, trades=int(len(trades)), net_usd=float(trades["net_usd"].sum()), notes="charted 60% stop reentry book")
        print("wrote", CHART_DIR, "charts", len(trades), flush=True)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 60% stop reentry charts crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
