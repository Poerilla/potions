---
name: potions-job-email
description: >-
  Always email the user when potions market replays, backtests, sweeps, audits,
  or long-running jobs finish (or crash). Use whenever starting or completing
  a research/replay/test job, or when the user asks for completion notifications.
---

# Potions job email (always notify)

**Rule:** Any market replay, broker-like backtest, sweep, causality audit, plugin
batch, or other multi-minute job **must** email a completion (or failure) summary
to the configured notify address. Do not wait for the user to ask.

## How to send

Prefer Resend (works under corp TLS):

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
python -m live.notify_email --subject "potions: <job> complete" --body-file <hub>/EMAIL.txt
# or
python - <<'PY'
from live.notify_email import send_email
send_email(subject="potions: <job> complete", body=open("EMAIL.txt").read())
PY
```

Drivers should accept `--email` and write `EMAIL.txt` + call `send_email` on finish.

## What to include

- Job name + hub path (`live/state/<slug>/`)
- Markets / book / gate
- Key metrics (net, stress, N/S, trades) or crash traceback tip
- Promote / reject stance when applicable

## Run ledger (always)

Also append/complete a row in `data/validation/broker_run_ledger.csv` via skill
`potions-run-ledger` (`live.run_ledger`). Covers Engine, pandas, deep-check, sweeps.
Do this even when the driver already emailed.

## Arming watchers

For background batches already running without `--email`:

```bash
scripts/arm_completion_watchers.sh   # if present for that hub family
# or
python -m live.notify_when_done --hub live/state/<slug> --pid <pid>
```

## Related mail skills (not job-completion policy)

Outbound job mail stays Resend / `live.notify_email` (this skill). For other mail paths:

- `potions-resend-mailer` — arbitrary send / `--test` / attachments / hard alarms
- `potions-gmail-access` — Gmail API OAuth + token health
- `potions-gmail-agent` — inbound `potions-prompt` / `Re: potions-prompt` poll daemon

## Related

- `live/notify_email.py` — send path
- `strategy-completion-report` — richer completion reports
- `potions-demo-status` — live/demo heartbeats (different from research jobs)
