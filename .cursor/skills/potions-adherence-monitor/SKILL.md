---
name: potions-adherence-monitor
description: >-
  Runs and maintains the private OANDA daemon health/adherence check, live-vs-plugin
  replay coverage, and Cursor-composed multipart daily email. Use when adding or
  rotating a live practice daemon, checking daily adherence, changing the noon/4pm
  cron, diagnosing a MATCH/FUZZY/DRIFT/MISMATCH, or updating adherence recipients.
---

# OANDA adherence monitor

The mechanical report is authoritative; the agent only explains it.

## Coverage contract

- Registry: `live/demo/monitoring_registry.py`
- Runtime inventory: `live/demo/RUNNING_DAEMONS.json`
- Mechanical check: `scripts/headless_adherence.py`
- Scheduled agent email: `scripts/daily_adherence.sh`
- Replay: `.cursor/skills/potions-oanda-live-sim-reconcile/scripts/reconcile_oanda_demos.py`

When adding or rotating an OANDA routing daemon:

1. Sync PIDs with `python3 -m potions.live.cli demo-sync-pids`.
2. Add the daemon and private label to `ADHERENCE_BOOKS`.
3. Add a fresh-payload loader to `FRESH_PAYLOAD` when the daemon exposes one.
4. Run the mechanical check with `--no-email`; investigate `MISMATCH`, `ERROR`, or `SKIP`.
5. If it has a public tear sheet, update `PUBLIC_TAB_BY_DEMO` and use `potions-public-track-record`.

The check emits `coverage MISSING` when an alive routing daemon is absent. Never
silence that alarm by marking a daemon monitored before its broker and replay rows work.

## Commands

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"

# Mechanical evidence only, no mail
python3 scripts/headless_adherence.py --since today --label manual --no-email

# Cursor-composed plain + HTML multipart email with mechanical report attached
scripts/daily_adherence.sh noon

# Retry only agent composition/delivery from the latest mechanical artifact
scripts/daily_adherence.sh compose

# Install idempotent noon and 16:00 ET weekday schedules
scripts/daily_adherence.sh --install-cron
```

## Email rules

- Cursor writes `ADHERENCE_AGENT_EMAIL.txt` and `ADHERENCE_AGENT_EMAIL.html`.
- HTML is self-contained with inline CSS; no scripts or external assets.
- Every monitored book appears, including quiet `0/0` books.
- Exact replay statuses and counts come from the mechanical artifact; do not infer fills.
- If Cursor is unavailable, deterministic HTML is rendered from the raw report.
- Delivery uses `live.notify_email` and attaches the source Markdown report.

## Related

- `potions-demo-status` for process/heartbeat checks
- `potions-oanda-live-sim-reconcile` for replay interpretation
- `potions-public-track-record` for sanitized public sleeve exports
