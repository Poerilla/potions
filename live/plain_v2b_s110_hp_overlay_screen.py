"""Screen proposed causal HP overlays on plain ungated v2b S_1_1_0 tapes.

Uses annotated campaigns from ``prior_opposed_causal_deep_check/<m>_plain_v2b_1_1_0_ungated``.
Does not re-simulate fills. Policies:

- **filter**: take only when condition is true (prefer)
- **sitout**: zero nets when condition is true (avoid)

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.plain_v2b_s110_hp_overlay_screen --email
"""

from __future__ import annotations

import argparse
import html as html_lib
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
CHECK_HUB = REPO / "live" / "state" / "prior_opposed_causal_deep_check"
OUT = CHECK_HUB / "plain_v2b_1_1_0_hp_overlay_screen"

MaskFn = Callable[[pd.DataFrame], pd.Series]


def _metrics(nets: np.ndarray) -> Dict[str, float]:
    nets = np.asarray(nets, dtype=float)
    if nets.size == 0:
        return {"n": 0, "net": 0.0, "stress": 0.0, "ns": 0.0, "wr": 0.0, "avg": 0.0, "pf": 0.0}
    eq = np.cumsum(nets)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    stress = abs(dd) if dd < 0 else 0.0
    net = float(nets.sum())
    ns = (net / stress) if stress > 0 else (net if net > 0 else 0.0)
    wins = float((nets > 0).sum())
    gains = float(nets[nets > 0].sum())
    losses = float((-nets[nets < 0]).sum())
    pf = (gains / losses) if losses > 0 else (99.0 if gains > 0 else 0.0)
    return {
        "n": int(nets.size),
        "net": net,
        "stress": -stress if stress > 0 else 0.0,
        "ns": ns,
        "wr": wins / nets.size,
        "avg": float(nets.mean()),
        "pf": pf,
    }


def _apply(nets: np.ndarray, mask: np.ndarray, mode: str) -> np.ndarray:
    out = nets.copy()
    if mode == "filter":
        out[~mask] = 0.0
    elif mode == "sitout":
        out[mask] = 0.0
    else:
        raise ValueError(mode)
    return out


def _trailing10_weak(df: pd.DataFrame) -> pd.Series:
    avg_neg = df["trailing10_avg_net"] < 0
    pf_low = df["trailing10_pf"] < 1.0
    return (avg_neg | pf_low).fillna(False)


def _trailing5_weak(df: pd.DataFrame) -> pd.Series:
    return (df["trailing5_avg_net"] < 0).fillna(False)


def _trailing5_or_10_weak(df: pd.DataFrame) -> pd.Series:
    return _trailing5_weak(df) | _trailing10_weak(df)


def _masks() -> Dict[str, MaskFn]:
    return {
        "prior_session_retest_ma150": lambda d: d["prior_session_retest_ma150"].fillna(False),
        "event_nfp": lambda d: d["is_nfp"].fillna(False),
        "prior_loss_streak_ge3": lambda d: (d["prior_loss_streak"] >= 3).fillna(False),
        "trailing10_weak": _trailing10_weak,
        "event_cpi": lambda d: d["is_cpi"].fillna(False),
        "week_of_month_2": lambda d: (d["week_of_month"] == 2).fillna(False),
        "trailing5_weak": _trailing5_weak,
        "trailing5_or_10_weak": _trailing5_or_10_weak,
        "entry_near_ma50": lambda d: d["entry_near_ma50"].fillna(False),
        "daily_rsi_30_45": lambda d: (d["rsi_bucket"] == "rsi_30_45").fillna(False),
        "entry_near_ma20": lambda d: d["entry_near_ma20"].fillna(False),
        "prior_session_retest_ma150_or_200": lambda d: (
            d["prior_session_retest_ma150"].fillna(False) | d["prior_session_retest_ma200"].fillna(False)
        ),
    }


# Market → list of (name, mode, mask_key or callable combining keys)
def _specs() -> Dict[str, List[Tuple[str, str, object]]]:
    """Return per-market overlay specs: (label, mode, mask_key | list[keys for OR])."""
    nq_mnq = [
        ("retest_ma150", "filter", "prior_session_retest_ma150"),
        ("event_nfp", "filter", "event_nfp"),
        ("loss_streak_ge3", "filter", "prior_loss_streak_ge3"),
        ("trailing10_weak", "filter", "trailing10_weak"),
        ("pack_OR_all_prefers", "filter", [
            "prior_session_retest_ma150",
            "event_nfp",
            "prior_loss_streak_ge3",
            "trailing10_weak",
        ]),
        ("pack_retest_OR_nfp", "filter", ["prior_session_retest_ma150", "event_nfp"]),
        ("pack_streak_OR_trail10", "filter", ["prior_loss_streak_ge3", "trailing10_weak"]),
    ]
    ym_mym = [
        ("event_cpi", "filter", "event_cpi"),
        ("week_of_month_2", "filter", "week_of_month_2"),
        ("trailing5_weak", "filter", "trailing5_weak"),
        ("trailing10_weak", "filter", "trailing10_weak"),
        ("trailing5_or_10_weak", "filter", "trailing5_or_10_weak"),
        ("pack_OR_all_prefers", "filter", [
            "event_cpi",
            "week_of_month_2",
            "trailing5_or_10_weak",
        ]),
        ("pack_cpi_OR_wom2", "filter", ["event_cpi", "week_of_month_2"]),
    ]
    es_mes = [
        ("entry_near_ma50", "filter", "entry_near_ma50"),
        ("daily_rsi_30_45", "filter", "daily_rsi_30_45"),
        ("pack_near_ma50_OR_rsi3045", "filter", ["entry_near_ma50", "daily_rsi_30_45"]),
        ("sitout_near_ma20", "sitout", "entry_near_ma20"),
        ("sitout_retest_ma150_or_200", "sitout", "prior_session_retest_ma150_or_200"),
        ("sitout_near_ma20_OR_retest150_200", "sitout", [
            "entry_near_ma20",
            "prior_session_retest_ma150_or_200",
        ]),
        ("filter_rsi3045_AND_sitout_near_ma20", "combo", ("daily_rsi_30_45", "entry_near_ma20")),
    ]
    return {
        "nq": nq_mnq,
        "mnq": nq_mnq,
        "ym": ym_mym,
        "mym": ym_mym,
        "es": es_mes,
        "mes": es_mes,
    }


def _resolve_mask(df: pd.DataFrame, spec: object, masks: Dict[str, MaskFn]) -> np.ndarray:
    if isinstance(spec, str):
        return masks[spec](df).astype(bool).to_numpy()
    if isinstance(spec, list):
        m = np.zeros(len(df), dtype=bool)
        for key in spec:
            m |= masks[key](df).astype(bool).to_numpy()
        return m
    raise TypeError(spec)


def run_market(market: str) -> pd.DataFrame:
    path = CHECK_HUB / f"{market}_plain_v2b_1_1_0_ungated" / "annotated_campaigns.csv"
    if not path.exists():
        raise FileNotFoundError(path)
    df = pd.read_csv(path)
    df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True, errors="coerce")
    df = df.sort_values("entry_ts").reset_index(drop=True)
    nets = df["net_usd"].to_numpy(dtype=float)
    base = _metrics(nets)
    masks = _masks()
    rows: List[Dict] = []
    rows.append({
        "market": market.upper(),
        "overlay": "baseline",
        "mode": "raw",
        "n_hit": int(len(nets)),
        "n_taken": int(len(nets)),
        "hit_rate": 1.0,
        **{f"base_{k}": base[k] for k in ("n", "net", "stress", "ns", "wr", "avg", "pf")},
        **{k: base[k] for k in ("net", "stress", "ns", "wr", "avg", "pf")},
        "d_ns": 0.0,
        "d_net": 0.0,
    })

    for label, mode, spec in _specs()[market]:
        if mode == "combo":
            prefer_key, sit_key = spec  # type: ignore[misc]
            prefer = masks[prefer_key](df).astype(bool).to_numpy()
            sit = masks[sit_key](df).astype(bool).to_numpy()
            applied = nets.copy()
            applied[~prefer] = 0.0
            applied[sit] = 0.0
            n_hit = int(prefer.sum())
            n_taken = int((prefer & ~sit).sum())
            mode_label = "filter+sitout"
        else:
            mask = _resolve_mask(df, spec, masks)
            applied = _apply(nets, mask, mode)
            if mode == "filter":
                n_hit = int(mask.sum())
                n_taken = n_hit
            else:
                n_hit = int(mask.sum())
                n_taken = int((~mask).sum())
            mode_label = mode
        # Path-aware N/S keeps calendar zeros; WR/avg/PF on taken (non-zero) only.
        path_m = _metrics(applied)
        taken_nets = applied[applied != 0.0]
        taken_m = _metrics(taken_nets) if taken_nets.size else _metrics(np.array([]))
        rows.append({
            "market": market.upper(),
            "overlay": label,
            "mode": mode_label,
            "n_hit": n_hit,
            "n_taken": n_taken,
            "hit_rate": float(n_hit) / len(nets) if len(nets) else 0.0,
            **{f"base_{k}": base[k] for k in ("n", "net", "stress", "ns", "wr", "avg", "pf")},
            "net": path_m["net"],
            "stress": path_m["stress"],
            "ns": path_m["ns"],
            "wr": taken_m["wr"],
            "avg": taken_m["avg"],
            "pf": taken_m["pf"],
            "d_ns": path_m["ns"] - base["ns"],
            "d_net": path_m["net"] - base["net"],
        })
    return pd.DataFrame(rows)


def _stance(df: pd.DataFrame) -> str:
    bits = []
    for market, g in df.groupby("market"):
        base = g[g["overlay"] == "baseline"].iloc[0]
        cand = g[g["overlay"] != "baseline"].copy()
        if cand.empty:
            continue
        # require some hits and positive ΔN/S
        cand = cand[cand["n_hit"] >= 20]
        if cand.empty:
            bits.append(f"{market}: no overlay with n_hit≥20")
            continue
        best = cand.sort_values(["d_ns", "d_net"], ascending=False).iloc[0]
        verb = "HELPS" if best["d_ns"] > 0.05 else ("FLAT" if best["d_ns"] > -0.05 else "HURTS")
        bits.append(
            f"{market} {verb}: best {best['overlay']} ({best['mode']}) "
            f"N/S {base['ns']:.2f}→{best['ns']:.2f} (Δ{best['d_ns']:+.2f}) "
            f"net ${base['net']:.0f}→${best['net']:.0f} taken {int(best['n_taken'])}/{int(base['base_n'])}"
        )
    return " | ".join(bits)


def write_report(df: pd.DataFrame) -> Tuple[Path, Path]:
    OUT.mkdir(parents=True, exist_ok=True)
    csv_path = OUT / "overlay_lift.csv"
    df.to_csv(csv_path, index=False)

    lines = [
        "# Plain ungated v2b S_1_1_0 — proposed HP overlay screen",
        "",
        "Campaign-tape overlays on causal annotated features (no fill re-sim).",
        "**filter** = take only hits; **sitout** = skip hits; closed-equity DD used as stress.",
        "",
        f"Stance: {_stance(df)}",
        "",
    ]
    for market, g in df.groupby("market", sort=False):
        base = g[g["overlay"] == "baseline"].iloc[0]
        lines += [
            f"## {market}",
            "",
            f"Baseline: n={int(base['base_n'])} net=${base['net']:,.0f} "
            f"stress=${base['stress']:,.0f} N/S **{base['ns']:.2f}** WR={100*base['wr']:.1f}%",
            "",
            "| Overlay | Mode | Hits | Taken | Net | Stress | N/S | ΔN/S | WR | ΔNet |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in g.iterrows():
            if r["overlay"] == "baseline":
                continue
            lines.append(
                f"| `{r['overlay']}` | {r['mode']} | {int(r['n_hit'])} | {int(r['n_taken'])} | "
                f"${r['net']:,.0f} | ${r['stress']:,.0f} | **{r['ns']:.2f}** | {r['d_ns']:+.2f} | "
                f"{100*r['wr']:.1f}% | ${r['d_net']:+,.0f} |"
            )
        lines.append("")

    md_path = OUT / "SUMMARY.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    email = [
        "potions: plain v2b S_1_1_0 HP overlay screen",
        f"Hub: {OUT}",
        "",
        _stance(df),
        "",
        "See SUMMARY.md / overlay_lift.csv for full per-overlay table.",
    ]
    email_path = OUT / "EMAIL.txt"
    email_path.write_text("\n".join(email) + "\n", encoding="utf-8")
    return md_path, email_path


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default=None)
    args = ap.parse_args(argv)

    frames = []
    for market in ("nq", "mnq", "ym", "mym", "es", "mes"):
        print(f"[{market}] scoring overlays…", flush=True)
        frames.append(run_market(market))
    df = pd.concat(frames, ignore_index=True)
    md_path, email_path = write_report(df)
    print(md_path.read_text()[:4000], flush=True)

    meta = {"stance": _stance(df), "rows": int(len(df))}
    log_run(
        run_class="other",
        variant_slug="plain_v2b_s110_hp_overlay_screen",
        instrument="NQ,MNQ,YM,MYM,ES,MES",
        hub_path=str(OUT.relative_to(REPO)),
        engine="annotated_campaign_overlay",
        meta=meta,
        notes="Proposed prefer/sit-out overlays on S_1_1_0 plain ungated",
        command="python -m live.plain_v2b_s110_hp_overlay_screen",
    )

    if args.email:
        body = email_path.read_text()
        html = (
            "<html><body><h2>plain v2b S_1_1_0 HP overlay screen</h2>"
            f"<p>{html_lib.escape(_stance(df))}</p>"
            f"<pre>{html_lib.escape(df[df.overlay!='baseline'][['market','overlay','mode','n_hit','n_taken','net','stress','ns','d_ns']].to_string(index=False))}</pre>"
            "</body></html>"
        )
        send_email(
            subject="potions: plain v2b S_1_1_0 HP overlay screen",
            body=body,
            html=html,
            to=args.to,
        )
        print("EMAIL SENT", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
