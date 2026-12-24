"""Write MNQ vs NQ Monday OR + monthly ORB comparison once hubs exist; email."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from .notify_email import send_email

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "nq_mnq_orb_compare"


def _metrics(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _summary_excerpt(path: Path, n: int = 40) -> str:
    if not path.exists():
        return "(missing)"
    lines = path.read_text().splitlines()
    return "\n".join(lines[:n])


def run(*, do_email: bool = False) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    mnq_mon_opt = _metrics(
        REPO
        / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/metrics.json"
    )
    mnq_mon_base = _metrics(
        REPO / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2/metrics.json"
    )
    nq_mon_opt = _metrics(
        REPO
        / "live/state/nq_monday_or_m3_s3_r2_optimized/states/nq_monday_or_m3_s3_r2_skipjuloct_skiptue/metrics.json"
    )
    nq_mon_base = _metrics(
        REPO / "live/state/nq_monday_or_m3_s3_r2_optimized/states/nq_monday_or_m3_s3_r2/metrics.json"
    )
    mnq_morb = REPO / "live/state/mnq_monthly_orb_variant_sweep_broker/SUMMARY.md"
    nq_morb = REPO / "live/state/nq_monthly_orb_variant_sweep_broker/SUMMARY.md"
    nq_phase1 = REPO / "live/state/nq_monday_or_sizing_sweep_broker/SUMMARY.md"
    mnq_phase1 = REPO / "live/state/mnq_monday_or_sizing_sweep_broker/SUMMARY.md"

    lines = [
        "# MNQ vs NQ — Monday OR + monthly ORB compare",
        "",
        "## Monday OR M3_S3_R2 (same size + same Jul/Oct+Tue sit-outs)",
        "",
        "| Book | Camps | Net | Stress | N/S | WR |",
        "|---|---:|---:|---:|---:|---:|",
    ]

    def row(label: str, m: Optional[dict]) -> str:
        if not m:
            return "| %s | — | — | — | — | — |" % label
        wr = ("%.0f%%" % (100 * float(m["win_rate"]))) if m.get("win_rate") is not None else "—"
        return "| %s | %s | $%.0f | $%.0f | **%.2f** | %s |" % (
            label,
            m.get("campaigns"),
            float(m["net_usd"]),
            float(m["stress_dd_usd"]),
            float(m["ns"]),
            wr,
        )

    lines += [
        row("MNQ baseline", mnq_mon_base),
        row("MNQ optimized", mnq_mon_opt),
        row("NQ baseline", nq_mon_base),
        row("NQ optimized (MNQ filters)", nq_mon_opt),
        "",
        "## Phase-1 Monday OR sizing (top of SUMMARY)",
        "",
        "### MNQ",
        "",
        "```",
        _summary_excerpt(mnq_phase1, 25),
        "```",
        "",
        "### NQ",
        "",
        "```",
        _summary_excerpt(nq_phase1, 25),
        "```",
        "",
        "## Monthly ORB variant sweep",
        "",
        "### MNQ",
        "",
        "```",
        _summary_excerpt(mnq_morb, 25),
        "```",
        "",
        "### NQ",
        "",
        "```",
        _summary_excerpt(nq_morb, 25),
        "```",
        "",
        "## Chart / hub paths",
        "",
        "- MNQ Monday opt deep-check charts: `live/state/mnq_monday_or_m3_s3_r2_optimized/deep_check/.../charts/`",
        "- MNQ Monday opt win/loss: `live/state/mnq_monday_or_m3_s3_r2_optimized/winloss_charts/.../charts/`",
        "- NQ Monday Phase-1: `live/state/nq_monday_or_sizing_sweep_broker/`",
        "- NQ Monday optimized: `live/state/nq_monday_or_m3_s3_r2_optimized/`",
        "- NQ monthly ORB: `live/state/nq_monthly_orb_variant_sweep_broker/`",
        "",
        "Hub: `%s`" % OUT,
        "",
    ]
    body = "\n".join(lines)
    (OUT / "COMPARE.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)
    if do_email:
        send_email(subject="potions: MNQ vs NQ Monday OR + monthly ORB compare", body=body)
    return OUT / "COMPARE.md"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    a = ap.parse_args(argv)
    run(do_email=a.email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
