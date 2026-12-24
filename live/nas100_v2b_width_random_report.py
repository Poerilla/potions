"""Build and optionally email a reproducible random NAS100 V2B width sample."""

from __future__ import annotations

import argparse
import html
import json
from datetime import datetime
from pathlib import Path
from typing import Dict, List

import matplotlib.pyplot as plt
import pandas as pd

from .intraday_native_or_width_filter import BOOKS, _campaigns, _nas_widths, _session_frame
from .notify_email import send_email
from .run_ledger import log_run


REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / "live/state/intraday_native_or_width_filter/random_40_email_20261217"


def _money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return "%s$%.2f" % (sign, abs(value))


def _sample(frame: pd.DataFrame, seed: int) -> pd.DataFrame:
    normal = frame[frame["width_bucket"] == "normal"].sample(n=20, random_state=seed)
    narrow = frame[frame["width_bucket"] == "narrow"].sample(n=10, random_state=seed + 1)
    wide = frame[frame["width_bucket"] == "wide"].sample(n=10, random_state=seed + 2)
    out = pd.concat([normal, narrow, wide], ignore_index=True).sort_values("session_date").reset_index(drop=True)
    out.insert(0, "sample_id", range(1, len(out) + 1))
    out["decision"] = out["width_bucket"].map(
        {"normal": "RETAINED", "narrow": "FILTERED_OUT", "wide": "FILTERED_OUT"}
    )
    out["width_rank_pct"] = out["width_rank_60"] * 100.0
    out["avg_per_trade_usd"] = out["net_usd"] / out["trades"]
    return out[
        [
            "sample_id",
            "session_date",
            "decision",
            "width_bucket",
            "width",
            "width_rank_pct",
            "trades",
            "net_usd",
            "avg_per_trade_usd",
            "available_at_ts",
        ]
    ]


def _full_stats(frame: pd.DataFrame) -> Dict[str, float]:
    retained = frame[frame["width_bucket"] == "normal"]
    filtered = frame[frame["width_bucket"] != "normal"]
    return {
        "sessions": int(len(frame)),
        "trades": int(frame["trades"].sum()),
        "net": float(frame["net_usd"].sum()),
        "retained_sessions": int(len(retained)),
        "retained_trades": int(retained["trades"].sum()),
        "retained_net": float(retained["net_usd"].sum()),
        "filtered_sessions": int(len(filtered)),
        "filtered_trades": int(filtered["trades"].sum()),
        "filtered_net": float(filtered["net_usd"].sum()),
    }


def _chart(sample: pd.DataFrame, path: Path) -> None:
    colors = sample["width_bucket"].map(
        {"normal": "#168a5a", "narrow": "#d59a20", "wide": "#c43d3d"}
    )
    labels = sample["session_date"].str[2:]
    x = range(len(sample))
    fig, (ax1, ax2) = plt.subplots(
        2,
        1,
        figsize=(16, 9),
        sharex=True,
        gridspec_kw={"height_ratios": [3, 2], "hspace": 0.08},
    )
    ax1.bar(x, sample["net_usd"], color=colors, width=0.78)
    ax1.axhline(0, color="#242424", linewidth=0.8)
    ax1.set_ylabel("Session net USD")
    ax1.set_title("NAS100 base V2B: reproducible 40-session native-width sample")
    ax1.grid(axis="y", color="#dddddd", linewidth=0.6)

    ax2.scatter(x, sample["width_rank_pct"], c=colors, s=50, zorder=3)
    ax2.axhspan(33, 66, color="#168a5a", alpha=0.10, label="Retained normal-width band")
    ax2.axhline(33, color="#777777", linestyle="--", linewidth=0.8)
    ax2.axhline(66, color="#777777", linestyle="--", linewidth=0.8)
    ax2.set_ylabel("Trailing-60 width percentile")
    ax2.set_ylim(0, 102)
    ax2.set_xticks(list(x))
    ax2.set_xticklabels(labels, rotation=90, fontsize=7)
    ax2.grid(axis="y", color="#dddddd", linewidth=0.6)
    ax2.legend(loc="lower right", fontsize=8)
    fig.text(
        0.01,
        0.01,
        "Green = retained normal width; gold/red = filtered narrow/wide. Outcomes are banked historical results, not a fresh replay.",
        fontsize=9,
        color="#555555",
    )
    fig.savefig(path, dpi=135, bbox_inches="tight")
    plt.close(fig)


def _table_html(sample: pd.DataFrame) -> str:
    rows: List[str] = []
    for row in sample.itertuples(index=False):
        decision_color = "#146c43" if row.decision == "RETAINED" else "#9a3412"
        rows.append(
            "<tr>"
            "<td>%d</td><td>%s</td><td style='color:%s;font-weight:700'>%s</td>"
            "<td>%s</td><td>%.2f</td><td>%.1f%%</td><td>%d</td><td>%s</td><td>%s</td>"
            "</tr>"
            % (
                row.sample_id,
                html.escape(row.session_date),
                decision_color,
                html.escape(row.decision),
                html.escape(row.width_bucket),
                row.width,
                row.width_rank_pct,
                row.trades,
                _money(row.net_usd),
                _money(row.avg_per_trade_usd),
            )
        )
    return "\n".join(rows)


def build_report(output: Path, seed: int) -> Dict[str, Path]:
    output.mkdir(parents=True, exist_ok=True)
    book = BOOKS[0]
    frame = _session_frame(_campaigns(book), _nas_widths())
    sample = _sample(frame, seed)
    stats = _full_stats(frame)
    sample_csv = output / "random_40_sessions.csv"
    chart = output / "sample_outcomes.png"
    summary = output / "SUMMARY.md"
    email_txt = output / "EMAIL.txt"
    email_html = output / "EMAIL.html"
    sample.to_csv(sample_csv, index=False)
    _chart(sample, chart)

    retained_pct = 100.0 * stats["retained_trades"] / stats["trades"]
    filtered_pct = 100.0 * stats["filtered_trades"] / stats["trades"]
    sample_retained = sample[sample["decision"] == "RETAINED"]
    sample_filtered = sample[sample["decision"] == "FILTERED_OUT"]
    text = "\n".join(
        [
            "NAS100 base V2B native-width random sample",
            "",
            "Source: banked historical V2B outcomes; no broker replay or daemon change.",
            "Random seed: %d (20 retained normal, 10 filtered narrow, 10 filtered wide)." % seed,
            "",
            "Full eligible book",
            "- Baseline: %d sessions, %d trades, %s net." % (stats["sessions"], stats["trades"], _money(stats["net"])),
            "- Retained normal width: %d sessions, %d trades (%.1f%%), %s net; path N/S 5.73."
            % (stats["retained_sessions"], stats["retained_trades"], retained_pct, _money(stats["retained_net"])),
            "- Filtered out: %d sessions, %d trades (%.1f%%), %s combined net."
            % (stats["filtered_sessions"], stats["filtered_trades"], filtered_pct, _money(stats["filtered_net"])),
            "- Baseline path N/S was 0.84. The retained result is a historical paper/research candidate through 2025-09-30, not live authority.",
            "",
            "40-session sample",
            "- Retained: %d sessions, %d trades, %s net."
            % (len(sample_retained), sample_retained["trades"].sum(), _money(sample_retained["net_usd"].sum())),
            "- Filtered: %d sessions, %d trades, %s net."
            % (len(sample_filtered), sample_filtered["trades"].sum(), _money(sample_filtered["net_usd"].sum())),
            "",
            "The attached CSV contains all 40 dates, width values, trailing-60 percentiles, trade counts, session net, and average net per trade.",
        ]
    )
    summary.write_text("# " + text.replace("\n", "\n\n", 1) + "\n", encoding="utf-8")
    email_txt.write_text(text + "\n", encoding="utf-8")

    body = """<!doctype html>
<html><body style="font-family:Arial,sans-serif;color:#1f2933;max-width:1100px;margin:auto">
<h1 style="color:#16324f">NAS100 V2B native-width: 40 random sessions</h1>
<p><strong>Reproducible seed:</strong> %d. This is a banked historical sample, not a fresh broker replay and not a daemon launch.</p>
<div style="display:flex;gap:12px;flex-wrap:wrap">
  <div style="padding:14px;background:#edf7f2;border-left:5px solid #168a5a"><strong>Retained</strong><br>%d sessions / %d trades (%.1f%%)<br>%s net / path N/S 5.73</div>
  <div style="padding:14px;background:#fff4e8;border-left:5px solid #c46b1b"><strong>Filtered out</strong><br>%d sessions / %d trades (%.1f%%)<br>%s combined net</div>
  <div style="padding:14px;background:#edf2f7;border-left:5px solid #315b7d"><strong>Baseline</strong><br>%d sessions / %d trades<br>%s net / path N/S 0.84</div>
</div>
<p><img src="cid:sample_outcomes" alt="40-session sample chart" style="max-width:100%%;height:auto"></p>
<h2>40 sampled sessions</h2>
<table style="border-collapse:collapse;width:100%%;font-size:12px">
<thead><tr style="background:#16324f;color:white"><th>#</th><th>Date</th><th>Decision</th><th>Bucket</th><th>Width</th><th>Rank</th><th>Trades</th><th>Net</th><th>Avg/trade</th></tr></thead>
<tbody>%s</tbody></table>
<p style="color:#555">Normal-width means the trailing-60 percentile is in the middle third after the 09:30-09:45 range completes. The full study ends 2025-09-30 and remains paper/research evidence.</p>
</body></html>""" % (
        seed,
        stats["retained_sessions"], stats["retained_trades"], retained_pct, _money(stats["retained_net"]),
        stats["filtered_sessions"], stats["filtered_trades"], filtered_pct, _money(stats["filtered_net"]),
        stats["sessions"], stats["trades"], _money(stats["net"]),
        _table_html(sample),
    )
    email_html.write_text(body + "\n", encoding="utf-8")
    return {
        "sample": sample_csv,
        "chart": chart,
        "summary": summary,
        "email_txt": email_txt,
        "email_html": email_html,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--seed", type=int, default=20261217)
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--to", default="")
    args = parser.parse_args()
    artifacts = build_report(args.output, args.seed)
    frame = pd.read_csv(artifacts["sample"])
    run_id = log_run(
        run_class="audit",
        variant_slug="nas100_base_v2b_native_width_random_40",
        instrument="NAS100",
        hub_path=args.output,
        engine="banked_session_sample",
        trades=int(frame["trades"].sum()),
        net_usd=float(frame["net_usd"].sum()),
        replay_start=str(frame["session_date"].min()),
        replay_end=str(frame["session_date"].max()),
        command=["python", "-m", "live.nas100_v2b_width_random_report", "--email"],
        meta={"seed": args.seed, "sessions": 40, "strata": {"normal": 20, "narrow": 10, "wide": 10}},
        notes="Reproducible 40-session report from banked NAS100 base V2B native-width study",
    )
    if args.email:
        body = artifacts["email_txt"].read_text(encoding="utf-8")
        html_body = artifacts["email_html"].read_text(encoding="utf-8")
        recipient = send_email(
            subject="potions: NAS100 V2B width - 40 random sessions",
            body=body,
            html=html_body,
            to=args.to or None,
            attachments=[artifacts["sample"], artifacts["chart"], artifacts["summary"]],
        )
        (args.output / "EMAIL_SENT.json").write_text(
            json.dumps(
                {
                    "sent_at": datetime.now().astimezone().isoformat(),
                    "recipient": recipient,
                    "subject": "potions: NAS100 V2B width - 40 random sessions",
                    "multipart": True,
                    "attachments": 3,
                    "run_id": run_id,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    print(json.dumps({"output": str(args.output), "run_id": run_id, "email": bool(args.email)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
