"""Crypto price sentiment for the daily signal email.

Two parts:

1. Fear & Greed index (alternative.me) — fetched live every run with curl, which
   works through this host's TLS proxy. This is the automated, always-fresh gauge.

2. A curated social / analyst read (X / Reddit / named analysts and podcasters)
   kept in ``live/state/sector_trend_signals/crypto/sentiment_notes.md`` with a
   dated ``as_of:`` front line. X's API is not available to this account and
   Reddit's JSON is blocked by the host proxy, so that narrative is gathered by
   the agent (web + X search) and refreshed into the notes file. The email shows
   it with its date and flags it when it is more than a few days old.

The email never treats any of this as advice — it is a sentiment snapshot.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
CRYPTO_DIR = REPO / "live" / "state" / "sector_trend_signals" / "crypto"
NOTES_FILE = CRYPTO_DIR / "sentiment_notes.md"
# Full daily history (Date, Price USD, F&G) for timing studies — see skill potions-btc-fear-greed.
FNG_HISTORY = CRYPTO_DIR / "fear_greed_btc_history.json"
FNG_URL = "https://api.alternative.me/fng/?limit=8"
STALE_DAYS = 4


def _curl_json(url: str, timeout: int = 20) -> Optional[dict]:
    try:
        proc = subprocess.run(
            ["curl", "-sS", "--fail-with-body", "--max-time", str(timeout), "-A", "potions-sentiment/1.0", url],
            capture_output=True,
        )
        if proc.returncode != 0:
            return None
        return json.loads(proc.stdout.decode("utf-8", "replace"))
    except Exception:
        return None


def fetch_fear_greed() -> Optional[Dict]:
    data = _curl_json(FNG_URL)
    if not data or not data.get("data"):
        return None
    rows = data["data"]
    try:
        values = [int(r["value"]) for r in rows]
    except Exception:
        return None
    current = values[0]
    week = values[:7]
    avg7 = sum(week) / float(len(week))
    delta = current - values[1] if len(values) > 1 else 0
    return {
        "value": current,
        "classification": str(rows[0].get("value_classification") or ""),
        "avg7": round(avg7, 1),
        "delta_1d": delta,
        "week": week,
    }


def _parse_notes() -> Optional[Dict]:
    if not NOTES_FILE.exists():
        return None
    text = NOTES_FILE.read_text(encoding="utf-8")
    m = re.search(r"as_of:\s*(\d{4}-\d{2}-\d{2})", text)
    as_of = m.group(1) if m else None
    headline = ""
    hm = re.search(r"headline:\s*(.+)", text)
    if hm:
        headline = hm.group(1).strip()
    body = re.sub(r"^(as_of|headline):.*$", "", text, flags=re.MULTILINE).strip()
    stale = False
    if as_of:
        try:
            stale = (date.today() - datetime.strptime(as_of, "%Y-%m-%d").date()).days > STALE_DAYS
        except Exception:
            stale = False
    return {"as_of": as_of, "headline": headline, "body": body, "stale": stale}


def _md_lines_to_items(body: str) -> List[str]:
    out = []
    for line in body.splitlines():
        s = line.strip()
        if s.startswith(("- ", "* ")):
            out.append(s[2:].strip())
    return out


def build_sentiment() -> Dict:
    fng = fetch_fear_greed()
    notes = _parse_notes()
    read = ""
    if fng:
        trend = "steady"
        if fng["value"] - fng["avg7"] >= 3:
            trend = "rising"
        elif fng["value"] - fng["avg7"] <= -3:
            trend = "falling"
        read = "%s (%d/100), 7-day avg %.0f, %s" % (fng["classification"], fng["value"], fng["avg7"], trend)
    result = {
        "fear_greed": fng,
        "read": read,
        "notes": notes,
    }
    CRYPTO_DIR.mkdir(parents=True, exist_ok=True)
    (CRYPTO_DIR / "sentiment.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    _write_markdown(result)
    return result


def _write_markdown(s: Dict) -> None:
    lines = ["# Crypto price sentiment", ""]
    fng = s.get("fear_greed")
    if fng:
        lines.append("- **Fear & Greed:** %s (%d/100). 7-day average %.0f, 1-day change %+d. Week: %s."
                     % (fng["classification"], fng["value"], fng["avg7"], fng["delta_1d"], ", ".join(str(v) for v in fng["week"])))
    notes = s.get("notes")
    if notes:
        if notes.get("headline"):
            lines.append("- **Social / analyst read (as of %s):** %s" % (notes.get("as_of") or "n/a", notes["headline"]))
        for item in _md_lines_to_items(notes.get("body") or ""):
            lines.append("  - %s" % item)
        if notes.get("stale"):
            lines.append("- _Social / analyst notes are older than %d days; refresh via the agent._" % STALE_DAYS)
    else:
        lines.append("- Social / analyst notes file not present. Fear & Greed only.")
    lines.append("")
    lines.append("Sentiment snapshot, not advice.")
    (CRYPTO_DIR / "SENTIMENT.md").write_text("\n".join(lines), encoding="utf-8")


def _fng_color(value: int) -> str:
    if value <= 25:
        return "#cf222e"  # extreme/fear → red
    if value <= 45:
        return "#9a6700"
    if value < 55:
        return "#57606a"
    if value < 75:
        return "#1a7f37"
    return "#116329"


def sentiment_html(s: Dict) -> str:
    fng = s.get("fear_greed")
    notes = s.get("notes")
    blocks = ["<div class='card'><h2>Crypto price sentiment</h2>"]
    if fng:
        blocks.append(
            "<p><span style=\"display:inline-block;padding:2px 10px;border-radius:10px;background:%s;color:#fff;font-weight:600;\">"
            "Fear &amp; Greed %d — %s</span> &nbsp;<span class='muted'>7-day avg %.0f, 1-day %+d</span></p>"
            % (_fng_color(fng["value"]), fng["value"], fng["classification"], fng["avg7"], fng["delta_1d"])
        )
    if notes and (notes.get("headline") or notes.get("body")):
        if notes.get("headline"):
            blocks.append("<p><b>%s</b> <span class='muted'>(social / analyst read as of %s)</span></p>" % (notes["headline"], notes.get("as_of") or "n/a"))
        items = _md_lines_to_items(notes.get("body") or "")
        if items:
            blocks.append("<ul>" + "".join("<li>%s</li>" % it for it in items) + "</ul>")
        if notes.get("stale"):
            blocks.append("<p class='muted'>Social / analyst notes are older than %d days; treat as stale.</p>" % STALE_DAYS)
    else:
        blocks.append("<p class='muted'>Fear &amp; Greed only this run; no social / analyst notes present.</p>")
    blocks.append("<p class='muted'>Sentiment snapshot gathered from the Fear &amp; Greed index and from X / Reddit / named analysts and podcasters. Not advice.</p></div>")
    return "".join(blocks)


def sentiment_text(s: Dict) -> List[str]:
    out = []
    fng = s.get("fear_greed")
    if fng:
        out.append("Crypto Fear & Greed: %d/100 (%s), 7-day avg %.0f." % (fng["value"], fng["classification"], fng["avg7"]))
    notes = s.get("notes")
    if notes and notes.get("headline"):
        out.append("Social/analyst (as of %s): %s" % (notes.get("as_of") or "n/a", notes["headline"]))
        for item in _md_lines_to_items(notes.get("body") or ""):
            out.append("  - " + item)
    return out


if __name__ == "__main__":
    print(json.dumps(build_sentiment(), indent=2, default=str))
