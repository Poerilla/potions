"""Daily BTC Fear & Greed signal daemon (gated).

Refuses to emit BUY/SELL unless ``BEST_RULE.json`` has ``daemon_ok: true``
from ``btc_fear_greed_timing_study``. Otherwise emails HOLD/REJECT only.

  python -m live.btc_fear_greed_daemon --once --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, timezone
from pathlib import Path

from .crypto_sentiment import fetch_fear_greed
from .notify_email import send_email

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "btc_fear_greed_timing"
RULE = OUT / "BEST_RULE.json"
STATE = OUT / "daemon_state.json"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = (args.email or not args.no_email) and not args.no_email

    rule = {}
    if RULE.exists():
        rule = json.loads(RULE.read_text(encoding="utf-8"))
    daemon_ok = bool(rule.get("daemon_ok"))
    buy_th = int(rule.get("buy_th", 10))
    sell_th = int(rule.get("sell_th", 90))

    fg = fetch_fear_greed()
    now = datetime.now(timezone.utc).isoformat()
    if not fg:
        signal = "ERROR"
        detail = "Could not fetch alternative.me F&G"
        value = None
    else:
        value = int(fg["value"])
        if not daemon_ok:
            signal = "HOLD_NO_DAEMON"
            detail = (
                f"F&G={value} ({fg.get('classification')}). "
                "Study gate daemon_ok=false — no trade signal authorized. "
                "Re-run live.btc_fear_greed_timing_study."
            )
        elif value <= buy_th:
            signal = "BUY"
            detail = f"F&G={value} ≤ buy_th={buy_th}"
        elif value >= sell_th:
            signal = "SELL"
            detail = f"F&G={value} ≥ sell_th={sell_th}"
        else:
            signal = "HOLD"
            detail = f"F&G={value} between {buy_th} and {sell_th}"

    payload = {"ts": now, "signal": signal, "fng": value, "detail": detail, "daemon_ok": daemon_ok,
               "buy_th": buy_th, "sell_th": sell_th}
    OUT.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload), flush=True)

    if email:
        send_email(
            subject=f"potions: BTC F&G daemon — {signal}",
            body=json.dumps(payload, indent=2),
            to=args.to,
        )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(traceback.format_exc())
        raise
