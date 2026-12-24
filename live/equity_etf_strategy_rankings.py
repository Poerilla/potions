"""Compile equity / ETF strategy rankings and email attention vs SPMO/Top1 split.

Pulls metrics from existing research hubs (SPMO/Top1 baseline, hybrid retention,
S3 retain0 deep-check, definitive momentum validation, passive allocation,
equity yearly ORB, sector accumulation, recent F&G BTC timing). Ranks sleeves that
could replace or sit beside the locked **SPMO 60 / Top1 40** split.

Research only. Not promotion.
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "equity_etf_strategy_rankings"
STATE = REPO / "live" / "state"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _row(
    rank: int,
    name: str,
    family: str,
    window: str,
    cagr: Optional[float],
    sharpe: Optional[float],
    mdd: Optional[float],
    final_note: str,
    attention: str,
    stance: str,
    hub: str,
) -> Dict:
    return {
        "rank": rank,
        "name": name,
        "family": family,
        "window": window,
        "cagr": cagr,
        "sharpe": sharpe,
        "mdd": mdd,
        "final_note": final_note,
        "attention": attention,  # REPLACE / AUGMENT / WATCH / PASSIVE_CORE / REJECT
        "stance": stance,
        "hub": hub,
    }


def compile_rankings() -> List[Dict]:
    """Attention lens: what warrants attention relative to SPMO/Top1 60/40."""
    rows: List[Dict] = []

    # Locked baseline + peers from cross-compare (2016-2025 lump)
    lb = STATE / "spmo_top1_baseline_cross_compare" / "comparison_leaderboard.csv"
    if lb.exists():
        df = pd.read_csv(lb)
        want = {
            "Baseline SPMO60/Top1 40 (lump $10k)": ("LOCKED_BASELINE", "Keep as reference split"),
            "Top1 pure (satellite)": ("AUGMENT", "Highest CAGR sleeve; concentration + non-definitive pre-2016"),
            "Causal Top3 (C_mom_sp500_n3)": ("WATCH", "Beats baseline CAGR; fragile NVDA concentration"),
            "SPMO buy&hold": ("PASSIVE_CORE", "Low-effort momentum ETF floor"),
            "QQQ": ("PASSIVE_CORE", "Process-quality passive growth"),
            "SPY": ("PASSIVE_CORE", "Broad market floor"),
        }
        for _, r in df.iterrows():
            label = str(r["label"])
            if label not in want:
                continue
            att, stance = want[label]
            rows.append(
                _row(
                    0,
                    label,
                    str(r.get("family") or "equities"),
                    "2016-01→2025-12 lump $10k",
                    float(r["cagr"]) if pd.notna(r.get("cagr")) else None,
                    float(r["sharpe"]) if pd.notna(r.get("sharpe")) else None,
                    float(r["mdd_pct"]) if pd.notna(r.get("mdd_pct")) else None,
                    "final $%s (%.1fx)" % (f"{float(r['final']):,.0f}", float(r["growth_mult"])),
                    att,
                    stance,
                    "live/state/spmo_top1_baseline_cross_compare",
                )
            )

    # S3 retain0 — pure rotation winner vs rebalanced 60/40
    rows.append(
        _row(
            0,
            "S3_retain_0 — SPMO60 + Top1 annual rotation (0% retain)",
            "spmo_top1",
            "2016→2026-11, $10k/yr Jan adds",
            0.545,
            None,
            -0.641,
            "final $4.23M on $110k contrib; unit TWR +54.5%; CF-MDD -64%",
            "REPLACE",
            "Paper-best SPMO/Top1 expression; concentration → single name (~95%). Deep-check + paper monitor live. Highest attention for the split.",
            "live/state/spmo_top1_s3_retain0_deep_check",
        )
    )
    rows.append(
        _row(
            0,
            "REF_60_40_rebal — SPMO60 / Top1 40 annual rebalance",
            "spmo_top1",
            "2016→2026-11, $10k/yr Jan adds",
            0.397,
            1.17,
            -0.521,
            "final $1.50M on $110k; TWR +39.7%; CF-MDD -52%",
            "LOCKED_BASELINE",
            "Prior locked entry mix with annual rebalance; milder than S3_retain_0",
            "live/state/spmo_top1_hybrid_retention_study",
        )
    )
    rows.append(
        _row(
            0,
            "S3 retain 25% position (diversified rotation)",
            "spmo_top1",
            "2016→2026-11, $10k/yr",
            0.367,
            None,
            -0.487,
            "final $1.22M; Calmar 0.75; largest co 42%",
            "AUGMENT",
            "If concentration of retain_0 is unacceptable — still beats plain SPMO",
            "live/state/spmo_top1_hybrid_retention_study",
        )
    )
    rows.append(
        _row(
            0,
            "REF_100_SPMO (pure momentum ETF)",
            "etf",
            "2016→2026-11, $10k/yr",
            0.168,
            0.85,
            -0.309,
            "final $328k on $110k; CF-MDD -31%",
            "PASSIVE_CORE",
            "Floor for the core sleeve; anything claiming attention must beat this risk-adjusted",
            "live/state/spmo_top1_hybrid_retention_study",
        )
    )

    # Passive allocation recommendation
    rows.append(
        _row(
            0,
            "QQQ/QQQM monthly DCA (passive recommendation)",
            "etf_dca",
            "2011-01→2026-11, $500/mo",
            0.182,
            None,
            -0.35,
            "final ~$481k on $95.5k; IRR ~18%",
            "PASSIVE_CORE",
            "Recommended process-quality core when Top3 ops risk is unwanted",
            "live/state/passive_allocation_recommendation",
        )
    )
    rows.append(
        _row(
            0,
            "Top3 large momentum DCA",
            "equities",
            "2011-01→2026-11, $500/mo",
            0.227,
            None,
            -0.44,
            "final ~$738k on $95.5k; NVDA ~53% of holdings",
            "WATCH",
            "Higher IRR than QQQ DCA but fragile; prefer SPMO proxy for low-effort",
            "live/state/passive_allocation_recommendation",
        )
    )

    # Equity yearly ORB
    rows.append(
        _row(
            0,
            "Equity/ETF yearly ORB (close-breakout screen)",
            "timing",
            "Yahoo full windows, $10k",
            None,
            None,
            None,
            "beats B&H Net/DD on 6/14 names; dollars often trail (cash ~60%)",
            "REJECT",
            "Not a SPMO/Top1 replacement; timing curiosity only",
            "live/state/equity_yearly_orb_screen",
        )
    )

    # Sector accumulation
    rows.append(
        _row(
            0,
            "Sector accumulation engine (dip vs DCA)",
            "sector_dca",
            "multi-sector vehicle A",
            None,
            None,
            None,
            "dip≈DCA (1.51–1.52x); never-sell + sector choice dominate",
            "WATCH",
            "No edge over plain DCA for timing; sector selection matters more",
            "live/state/sector_accumulation_engine",
        )
    )

    # Sector / biotech signal systems (qualitative)
    rows.append(
        _row(
            0,
            "Biotech BUY/SELL/ACCUMULATE signals",
            "signal",
            "cycle 2022-10→2026-10",
            None,
            None,
            None,
            "daily labels from SMA150/ST/EMA/YORB; daemon/email",
            "WATCH",
            "Signal layer — not a funded sleeve until exit study completes",
            "live/state/biotech_trend_signals",
        )
    )
    rows.append(
        _row(
            0,
            "Multi-sector trend signals (+ crypto F&G)",
            "signal",
            "daily EOD email",
            None,
            None,
            None,
            "9 sectors + Fear&Greed sentiment; research labels",
            "WATCH",
            "Companion to biotech signals; not sized capital",
            "live/state/sector_trend_signals",
        )
    )

    # F&G BTC timing (recent)
    rows.append(
        _row(
            0,
            "BTC F&G buy<10 / sell≥90 (lump $3k recycle)",
            "crypto_timing",
            "2018-02→2026-12",
            0.150,
            None,
            None,
            "+242% / ~$10.3k final; trails SPMO B&H same window",
            "REJECT",
            "Does not beat SPMO or BTC B&H; 75 sell worse",
            "live/state/sector_trend_signals/crypto",
        )
    )

    # Sort: attention priority then CAGR desc
    att_order = {
        "REPLACE": 0,
        "LOCKED_BASELINE": 1,
        "AUGMENT": 2,
        "PASSIVE_CORE": 3,
        "WATCH": 4,
        "REJECT": 5,
    }
    rows.sort(key=lambda r: (att_order.get(r["attention"], 9), -(r["cagr"] or -1)))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def write_artifacts(rows: List[Dict]) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "RANKINGS.csv", index=False)

    lines = [
        "# Equity / ETF strategy rankings vs SPMO–Top1 split",
        "",
        "Research only. Attention = whether a sleeve warrants changing the locked",
        "**SPMO 60% / Top1 40%** book (or sitting beside it).",
        "",
        "| Rank | Attention | Strategy | CAGR | Sharpe | MDD | Note |",
        "|---:|---|---|---:|---:|---:|---|",
    ]
    for r in rows:
        cagr = "—" if r["cagr"] is None else f"{100*r['cagr']:.1f}%"
        sh = "—" if r["sharpe"] is None else f"{r['sharpe']:.2f}"
        mdd = "—" if r["mdd"] is None else f"{100*r['mdd']:.1f}%"
        lines.append(
            f"| {r['rank']} | **{r['attention']}** | {r['name']} | {cagr} | {sh} | {mdd} | {r['final_note']} |"
        )
    lines.extend(
        [
            "",
            "## Attention guide",
            "",
            "- **REPLACE** — strongest candidate to change how the Top1 satellite is run (S3 retain0)",
            "- **LOCKED_BASELINE** — current reference SPMO/Top1 mix",
            "- **AUGMENT** — optional satellite tweak (retain %, pure Top1)",
            "- **PASSIVE_CORE** — floors / process-quality cores (SPMO, QQQ, SPY)",
            "- **WATCH** — interesting, not ready to displace the split",
            "- **REJECT** — does not warrant SPMO/Top1 attention",
            "",
            "## Stance for the split",
            "",
            "1. **Keep SPMO as the core** (or QQQM DCA if you want maximum process simplicity).",
            "2. **Top1 satellite attention:** `S3_retain_0` (full annual rotation, 0% retain) is the",
            "   paper winner vs rebalanced 60/40 — but CF-MDD ≈ −64% and ends ~95% one name.",
            "   If that path risk is unacceptable, prefer retain-25% or the locked 60/40 rebalance.",
            "3. **Do not** replace the split with equity yearly ORB, F&G BTC timing, or sector dip-timing.",
            "4. Biotech / sector ACCUMULATE labels stay **WATCH** until the pump-exit study reports.",
            "",
        ]
    )
    for r in rows:
        if r["attention"] in ("REPLACE", "LOCKED_BASELINE", "AUGMENT"):
            lines.append(f"- **{r['name']}:** {r['stance']}  \n  Hub: `{r['hub']}`")
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Phone / email body
    email = [
        "Equity/ETF rankings vs SPMO 60 / Top1 40",
        f"Hub: {OUT.relative_to(REPO)}",
        "",
        "ATTENTION (what matters for the split):",
        "",
    ]
    for r in rows:
        if r["attention"] in ("REPLACE", "LOCKED_BASELINE", "AUGMENT", "PASSIVE_CORE"):
            cagr = "n/a" if r["cagr"] is None else f"{100*r['cagr']:.1f}% CAGR"
            email.append(f"[{r['attention']}] #{r['rank']} {r['name']}")
            email.append(f"  {cagr} | {r['final_note']}")
            email.append(f"  → {r['stance']}")
            email.append("")
    email.extend(
        [
            "REJECT / low attention:",
            "",
        ]
    )
    for r in rows:
        if r["attention"] in ("REJECT", "WATCH"):
            email.append(f"- [{r['attention']}] {r['name']}: {r['stance']}")
    email.extend(
        [
            "",
            "Bottom line: S3_retain_0 warrants the most attention as the Top1 satellite",
            "expression (with eyes open on -64% CF-MDD / single-name concentration).",
            "SPMO (or QQQM DCA) stays the core. Yearly ORB / F&G BTC / dip-timing do not.",
        ]
    )
    text = "\n".join(email)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")

    # HTML
    badge = {
        "REPLACE": "#8250df",
        "LOCKED_BASELINE": "#0969da",
        "AUGMENT": "#1a7f37",
        "PASSIVE_CORE": "#57606a",
        "WATCH": "#9a6700",
        "REJECT": "#cf222e",
    }
    parts = [
        "<html><body style='font-family:system-ui,sans-serif;max-width:920px;margin:24px auto;color:#1f2328'>",
        "<h1>Equity / ETF rankings vs SPMO–Top1</h1>",
        "<p>What warrants attention relative to the locked <b>SPMO 60% / Top1 40%</b> split. Research only.</p>",
        "<table style='border-collapse:collapse;width:100%;font-size:14px'>",
        "<tr style='background:#f6f8fa'><th align=left>Rank</th><th align=left>Attention</th>"
        "<th align=left>Strategy</th><th align=right>CAGR</th><th align=right>MDD</th><th align=left>Note</th></tr>",
    ]
    for r in rows:
        cagr = "—" if r["cagr"] is None else f"{100*r['cagr']:.1f}%"
        mdd = "—" if r["mdd"] is None else f"{100*r['mdd']:.1f}%"
        col = badge.get(r["attention"], "#57606a")
        parts.append(
            "<tr style='border-top:1px solid #d0d7de'>"
            f"<td>{r['rank']}</td>"
            f"<td><span style='background:{col};color:#fff;padding:2px 8px;border-radius:8px;font-size:12px'>{r['attention']}</span></td>"
            f"<td>{r['name']}</td>"
            f"<td align=right>{cagr}</td>"
            f"<td align=right>{mdd}</td>"
            f"<td style='color:#57606a'>{r['final_note']}</td></tr>"
        )
    parts.append("</table>")
    parts.append("<h2>Stance</h2><ul>")
    parts.append("<li><b>REPLACE attention:</b> S3_retain_0 (full Top1 rotation) — best paper satellite, brutal drawdown/concentration.</li>")
    parts.append("<li><b>Core:</b> keep SPMO (or QQQM DCA for process simplicity).</li>")
    parts.append("<li><b>Reject for the split:</b> equity yearly ORB, F&G BTC timing, sector dip≈DCA.</li>")
    parts.append("</ul>")
    parts.append(f"<p style='color:#57606a'>Hub: {OUT}</p></body></html>")
    html = "".join(parts)
    (OUT / "EMAIL.html").write_text(html, encoding="utf-8")

    findings = {
        "n": len(rows),
        "replace": [r["name"] for r in rows if r["attention"] == "REPLACE"],
        "augment": [r["name"] for r in rows if r["attention"] == "AUGMENT"],
        "reject": [r["name"] for r in rows if r["attention"] == "REJECT"],
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2), encoding="utf-8")
    return {"rows": rows, "findings": findings, "text": text, "html": html}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    try:
        rows = compile_rankings()
        payload = write_artifacts(rows)
        _progress("ranked %d sleeves" % len(rows))
        try:
            log_run(
                run_class="pandas",
                variant_slug="equity_etf_strategy_rankings",
                instrument="EQUITIES_ETF",
                hub_path=str(OUT.relative_to(REPO)),
                meta=payload["findings"],
                notes="equity/ETF ranking vs SPMO/Top1 attention",
            )
        except Exception as exc:  # noqa: BLE001
            _progress("ledger skip: %s" % exc)
        if email:
            rid = send_email(
                subject="potions: equity/ETF rankings vs SPMO–Top1 split",
                body=payload["text"],
                html=payload["html"],
                to=args.to,
            )
            _progress("email sent: %s" % rid)
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            send_email(subject="potions: equity/ETF rankings FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
