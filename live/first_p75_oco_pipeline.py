"""Hands-off first-P75 pipeline: 100d suite → HA → 300d candidates → extra markets.

Stages
------
1. Wait for an optional in-flight core 100d suite PID (or run core if missing).
2. Record that latch + RTH-end bugs are **live-realistic** → keep FIXED books only.
3. HA mill on best-per-market 100d books → promote_candidate list.
4. 300d broker replay of promote tags (no charts).
5. Extra markets YM/MYM/NAS100/SPX500: 100d → HA → 300d promotes.
6. Email at every stage (and on crash).

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.first_p75_oco_pipeline --email \\
      --wait-pid <suite_pid> \\
      --core-markets MNQ,NQ,ES,MES \\
      --extra-markets YM,MYM,NAS100,SPX500
"""

from __future__ import annotations

import argparse
import os
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .first_p75_oco_data import REPO, ensure_market_csv, load_1m_front_rth
from .first_p75_oco_ha_conditions import run as run_ha
from .first_p75_oco_suite import VARIANT_SPECS, run_market
from .notify_email import send_email

SUITE_100 = REPO / "live" / "state" / "first_p75_oco_suite"
SUITE_300 = REPO / "live" / "state" / "first_p75_oco_suite_300d"
HA_HUB = REPO / "live" / "state" / "first_p75_oco_ha_conditions"
HA_CORE = HA_HUB / "core"
HA_EXTRA = HA_HUB / "extra"
PIPE_HUB = REPO / "live" / "state" / "first_p75_oco_pipeline"
NY = "America/New_York"


def _log(msg: str) -> None:
    print(msg, flush=True)
    PIPE_HUB.mkdir(parents=True, exist_ok=True)
    with (PIPE_HUB / "PROGRESS.log").open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def _email(subject: str, body: str, to: str, enabled: bool) -> None:
    PIPE_HUB.mkdir(parents=True, exist_ok=True)
    (PIPE_HUB / "LAST_EMAIL.txt").write_text(body, encoding="utf-8")
    if enabled:
        try:
            send_email(subject=subject, body=body, to=to)
        except Exception as e:
            _log(f"email failed: {e}")


def wait_pid(pid: int, label: str) -> None:
    if pid <= 0:
        return
    _log(f"waiting for {label} pid={pid}")
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            _log(f"{label} pid={pid} exited")
            return
        except PermissionError:
            # Process exists but we can't signal — still wait via /proc
            if not Path(f"/proc/{pid}").exists():
                _log(f"{label} pid={pid} gone")
                return
        time.sleep(30)


def suite_ready(markets: Sequence[str], root: Path) -> bool:
    for m in markets:
        if not (root / m.lower() / "summary.csv").exists():
            return False
    return True


def run_suite_batch(
    markets: Sequence[str],
    *,
    days: int,
    root: Path,
    tags: Optional[Sequence[str]],
    charts: bool,
    email: bool,
    to: str,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for sym in markets:
        _log(f"suite {sym} days={days} tags={tags or 'ALL'} root={root.name}")
        # Pre-materialize tape (YM/MYM DBN decode can be slow)
        try:
            ensure_market_csv(sym)
            load_1m_front_rth(sym, 60, min(days, 50))  # smoke eligibility
        except Exception as e:
            _log(f"  tape smoke warn {sym}: {e}")
        run_market(
            sym,
            days,
            60,
            email,
            to,
            tags=tags,
            root=root,
            charts=charts,
        )


def promote_tags_from_ha(ha_root: Path, markets: Sequence[str]) -> Dict[str, str]:
    """Return {SYMBOL: tag} for promote_candidate rows; fallback retain if ns>=1.5."""
    path = ha_root / "CANDIDATES.csv"
    if not path.exists():
        return {}
    df = pd.read_csv(path)
    out: Dict[str, str] = {}
    for sym in markets:
        sub = df[df["symbol"].astype(str).str.upper() == sym.upper()]
        if sub.empty:
            continue
        row = sub.iloc[0]
        stance = str(row.get("stance", ""))
        ns = float(row.get("ns", 0))
        if stance == "promote_candidate" or ns >= 1.5:
            out[sym.upper()] = str(row["tag"])
    return out


def run_300d_promotes(
    promotes: Dict[str, str],
    *,
    email: bool,
    to: str,
    root: Path = SUITE_300,
) -> None:
    if not promotes:
        _log("no 300d promotes")
        _email(
            "potions: first-P75 300d — no promote candidates",
            "No symbols cleared promote/retain≥1.5 after HA.\n",
            to,
            email,
        )
        return
    for sym, tag in promotes.items():
        _log(f"300d {sym} tag={tag}")
        try:
            run_market(
                sym,
                300,
                60,
                email,
                to,
                tags=[tag],
                root=root,
                charts=False,
            )
        except Exception:
            err = traceback.format_exc()
            (root / f"FAILED_{sym}.txt").write_text(err, encoding="utf-8")
            _log(err[-1500:])
            _email(f"potions: first-P75 300d {sym} FAILED", err[-4000:], to, email)


def write_bug_stance(email: bool, to: str) -> None:
    body = """First-P75 bug stance (live realism)

Bugs fixed in first_p75_oco_1r:
1) Session reset of `_leg_triggered` re-armed P75 on a continuing overnight ST leg
   (~8–17% of fills before chart's first same-day P75).
2) P75 arm at 15:59: same-bar RTH cancel only saw already-open orders, so the new
   OCO survived overnight and filled at next open (and could double-trade after
   session-flag reset).

Both are **live-realistic** if the buggy plugin were deployed (Engine/PaperBroker
matches that control flow). We therefore:
- KEEP the FIXED plugin behavior for all research / HA / 300d / promotion.
- DUMP pre-fix inflated metrics (especially ES/MES overnight leftovers).
- Do NOT promote any book that only looked good under the buggy fill path.

Hub notes: live/state/first_p75_oco_suite/LATCH_FIX_AUDIT.md
"""
    PIPE_HUB.mkdir(parents=True, exist_ok=True)
    (PIPE_HUB / "BUG_STANCE.md").write_text(body, encoding="utf-8")
    _email("potions: first-P75 bug stance — keep FIXED (live-real)", body, to, email)


def final_rollup(core: Sequence[str], extra: Sequence[str], email: bool, to: str) -> None:
    lines = ["# First-P75 pipeline rollup", "", "## 100d best (core+extra)", ""]
    for root_name, markets in (("first_p75_oco_suite", list(core) + list(extra)),):
        root = REPO / "live" / "state" / root_name
        for sym in markets:
            p = root / sym.lower() / "SUMMARY.md"
            if p.exists():
                head = p.read_text().split("## All variants")[0].strip()
                lines.append(head)
                lines.append("")
    lines += ["## 300d promotes", ""]
    root300 = SUITE_300
    if root300.exists():
        for p in sorted(root300.glob("*/SUMMARY.md")):
            lines.append(p.read_text().split("## All variants")[0].strip())
            lines.append("")
    ha = HA_HUB / "SUMMARY.md"
    if ha.exists():
        lines += ["## HA candidates", "", ha.read_text()]
    # Also merge extra HA if written under suite sub-hubs — same HA hub overwrites;
    # append CANDIDATES if present
    cand = HA_HUB / "CANDIDATES.csv"
    if cand.exists():
        lines += ["", "## CANDIDATES.csv", "", cand.read_text()]
    text = "\n".join(lines) + "\n"
    (PIPE_HUB / "FINAL_ROLLUP.md").write_text(text, encoding="utf-8")
    _email("potions: first-P75 pipeline COMPLETE", text[-12000:], to, email)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait-pid", type=int, default=0)
    ap.add_argument("--core-markets", default="MNQ,NQ,ES,MES")
    ap.add_argument("--extra-markets", default="YM,MYM,NAS100,SPX500")
    ap.add_argument("--skip-core-100", action="store_true")
    ap.add_argument("--skip-extra", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    core = [m.strip().upper() for m in args.core_markets.split(",") if m.strip()]
    extra = [m.strip().upper() for m in args.extra_markets.split(",") if m.strip()]
    PIPE_HUB.mkdir(parents=True, exist_ok=True)
    _log("pipeline start")
    _email(
        "potions: first-P75 pipeline STARTED (hands-off)",
        f"wait_pid={args.wait_pid}\ncore={core}\nextra={extra}\n"
        f"suite100={SUITE_100}\nsuite300={SUITE_300}\nha={HA_HUB}\n",
        args.to,
        args.email,
    )

    try:
        wait_pid(args.wait_pid, "core-100d-suite")
        write_bug_stance(args.email, args.to)

        if not args.skip_core_100:
            if not suite_ready(core, SUITE_100):
                _log("core 100d suite missing — running now")
                run_suite_batch(
                    core, days=100, root=SUITE_100, tags=None, charts=True, email=args.email, to=args.to
                )
            else:
                _log("core 100d suite already present")

        _log("HA mill (core)")
        run_ha(core, args.email, args.to, SUITE_100, HA_CORE)
        promotes = promote_tags_from_ha(HA_CORE, core)
        _log(f"core promotes: {promotes}")
        run_300d_promotes(promotes, email=args.email, to=args.to)

        if not args.skip_extra and extra:
            _log(f"extra 100d: {extra}")
            for sym in extra:
                try:
                    ensure_market_csv(sym)
                    _log(f"  tape ok {sym}")
                except Exception:
                    err = traceback.format_exc()
                    _log(f"  tape FAIL {sym}: {err[-800:]}")
                    _email(f"potions: first-P75 tape FAIL {sym}", err[-4000:], args.to, args.email)
            ok_extra = []
            for sym in extra:
                try:
                    load_1m_front_rth(sym, 60, 100)
                    ok_extra.append(sym)
                except Exception as e:
                    _log(f"  skip {sym} (100d): {e}")
                    _email(f"potions: first-P75 skip {sym} 100d", str(e), args.to, args.email)
            if ok_extra:
                run_suite_batch(
                    ok_extra,
                    days=100,
                    root=SUITE_100,
                    tags=None,
                    charts=True,
                    email=args.email,
                    to=args.to,
                )
                _log("HA mill (extra)")
                run_ha(ok_extra, args.email, args.to, SUITE_100, HA_EXTRA)
                extra_prom = promote_tags_from_ha(HA_EXTRA, ok_extra)
                _log(f"extra promotes: {extra_prom}")
                run_300d_promotes(extra_prom, email=args.email, to=args.to)
            # Merge candidate CSVs for rollup
            frames = []
            for p in (HA_CORE / "CANDIDATES.csv", HA_EXTRA / "CANDIDATES.csv"):
                if p.exists():
                    frames.append(pd.read_csv(p))
            if frames:
                HA_HUB.mkdir(parents=True, exist_ok=True)
                pd.concat(frames, ignore_index=True).to_csv(HA_HUB / "CANDIDATES.csv", index=False)

        final_rollup(core, extra, args.email, args.to)
        _log("pipeline complete")
        return 0
    except Exception:
        err = traceback.format_exc()
        (PIPE_HUB / "FAILED.txt").write_text(err, encoding="utf-8")
        _log(err)
        _email("potions: first-P75 pipeline FAILED", err[-4000:], args.to, args.email)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
