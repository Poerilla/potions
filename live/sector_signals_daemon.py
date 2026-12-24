"""End-of-trading-day sender for the multi-sector trend signals.

Computes BUY / SELL / ACCUMULATE across all sector universes and emails an
AI-formatted HTML summary (via Resend) at the end of every trading day.

Default recipient: tshepok13@gmail.com.

Modes:
  --once         run a single cycle now and send, then exit (good for cron)
  (default)      loop forever; send at the send-time on each trading day

The daemon tracks the last date it sent so a restart on the same day does not
double-send. It is a research notifier and does not touch any broker, demo
lock, or live order path.

  python -m live.sector_signals_daemon --once
  python -m live.sector_signals_daemon --to tshepok13@gmail.com &
"""

from __future__ import annotations

import argparse
import json
import os
import time
import traceback
from datetime import date
from pathlib import Path
from typing import Optional, Set

import pandas as pd

from .sector_trend_signals import OUT, run_all, send_signal_email

DAEMON_DIR = OUT / "daemon"
PID_FILE = DAEMON_DIR / "daemon.pid"
STATE_FILE = DAEMON_DIR / "state.json"
LOG_FILE = DAEMON_DIR / "daemon.log"
DEFAULT_TO = "tshepok13@gmail.com"
NY = "America/New_York"

# NYSE full-day closes (2026 + 2027). Weekends are handled separately.
MARKET_HOLIDAYS: Set[str] = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}


def _log(msg: str) -> None:
    stamp = pd.Timestamp.now(tz=NY).strftime("%Y-%m-%d %H:%M:%S %Z")
    line = "%s  %s" % (stamp, msg)
    print(line, flush=True)
    DAEMON_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def is_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    return d.isoformat() not in MARKET_HOLIDAYS


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save_state(state: dict) -> None:
    DAEMON_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def run_cycle(to: str, refresh: bool) -> str:
    _log("running signal cycle (refresh=%s)" % refresh)
    payload = run_all(refresh=refresh)
    rid = send_signal_email(payload, to=to)
    _log("sent to %s: %s | %s" % (to, rid, json.dumps(payload["findings"]["sectors"], default=str)))
    state = _load_state()
    state["last_sent_date"] = pd.Timestamp.now(tz=NY).date().isoformat()
    state["last_sent_to"] = to
    state["last_result"] = payload["findings"]
    _save_state(state)
    return rid


def _seconds_until_send(send_hour: int, send_minute: int) -> float:
    now = pd.Timestamp.now(tz=NY)
    target = now.normalize() + pd.Timedelta(hours=send_hour, minutes=send_minute)
    if now >= target:
        target = target + pd.Timedelta(days=1)
    return float((target - now).total_seconds())


def daemon_loop(to: str, send_hour: int, send_minute: int, refresh: bool) -> None:
    DAEMON_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    _log("daemon up. send at %02d:%02d %s on trading days. recipient=%s" % (send_hour, send_minute, NY, to))
    try:
        while True:
            now = pd.Timestamp.now(tz=NY)
            today = now.date()
            state = _load_state()
            already = state.get("last_sent_date") == today.isoformat()
            target = now.normalize() + pd.Timedelta(hours=send_hour, minutes=send_minute)
            due = now >= target
            if is_trading_day(today) and due and not already:
                try:
                    run_cycle(to=to, refresh=refresh)
                except Exception:
                    _log("cycle FAILED:\n%s" % traceback.format_exc())
                    # mark attempted so we do not hammer on repeated failures
                    st = _load_state()
                    st["last_sent_date"] = today.isoformat()
                    st["last_error"] = traceback.format_exc()[-1500:]
                    _save_state(st)
                continue
            # Sleep until the next relevant moment, capped so we stay responsive.
            if already or due:
                wait = _seconds_until_send(send_hour, send_minute)
            else:
                wait = float((target - now).total_seconds())
            wait = max(30.0, min(wait, 900.0))
            time.sleep(wait)
    finally:
        try:
            PID_FILE.unlink()
        except Exception:
            pass


def main() -> None:
    ap = argparse.ArgumentParser(description="End-of-trading-day sector signal emailer")
    ap.add_argument("--once", action="store_true", help="Run one cycle now and exit")
    ap.add_argument("--to", default=DEFAULT_TO, help="Recipient (default %s)" % DEFAULT_TO)
    ap.add_argument("--send-hour", type=int, default=16, help="Send hour, NY time (default 16)")
    ap.add_argument("--send-minute", type=int, default=5, help="Send minute (default 5 → 16:05 ET)")
    ap.add_argument("--refresh", action="store_true", help="Force a Yahoo refetch each cycle")
    args = ap.parse_args()
    if args.once:
        run_cycle(to=args.to, refresh=args.refresh)
        return
    daemon_loop(to=args.to, send_hour=args.send_hour, send_minute=args.send_minute, refresh=args.refresh)


if __name__ == "__main__":
    main()
