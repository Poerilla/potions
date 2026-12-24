---
name: potions-gmail-agent
description: >-
  Operates the inbound Gmail → Cursor agent → email reply loop for subject
  potions-prompt / Re: potions-prompt. Use when starting, stopping, or checking
  the gmail_prompt_agent poll daemon, running poll --once, debugging inbound
  email prompts, or configuring GMAIL_REPLY_VIA — not for outbound research job
  completion mail (potions-job-email / potions-resend-mailer).
---

# Potions Gmail prompt agent

Inbound loop: unread/recent mail with subject `potions-prompt` (or
`Re:`/`Fwd:` variants) → Cursor CLI `agent -p` → threaded email reply.

Requires Gmail OAuth first → skill `potions-gmail-access`.

## Distinction

| Direction | Skill |
|-----------|-------|
| Outbound research job / crash notify | `potions-job-email` + Resend |
| Arbitrary outbound / alarms | `potions-resend-mailer` |
| Inbound email prompts → agent | **this skill** |

## Trigger

- Subject filter: `GMAIL_PROMPT_SUBJECT` (default `potions-prompt`)
- Matches exact base subject after stripping `Re:` / `Fw:` / `Fwd:`
- Body = agent prompt; messages claimed under `.gmail_processed/` and marked
  read before the (possibly long) agent run

## Env

- `.env.google` — OAuth + `GMAIL_*` (see `potions-gmail-access`)
- `.env.cursor` — `CURSOR_API_KEY` for headless agent
- Optional: `.env.resend` if `GMAIL_REPLY_VIA=resend`

`GMAIL_REPLY_VIA=gmail` (default) = threaded Gmail API reply;
`resend` / `notify` / `email` = `live.notify_email.send_email`.

Poll script unsets corp MITM override vars so Cursor CLI TLS works:

`OPENSSL_CONF`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `NODE_EXTRA_CA_CERTS`,
`NODE_OPTIONS`, `AGENT_CLI_CREDENTIAL_STORE`.

## Commands

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"

# One-shot poll
python -m live.gmail_prompt_agent poll --once

# Wrapper (loads .env.cursor + .env.google, unsets SSL overrides)
scripts/gmail_prompt_agent_poll.sh --once
scripts/gmail_prompt_agent_poll.sh              # foreground loop
scripts/gmail_prompt_agent_poll.sh --daemon     # background
scripts/gmail_prompt_agent_poll.sh --stop
```

Dry-run agent without Gmail: `python -m live.gmail_prompt_agent dry-run-agent "prompt text"`.

## Pid / log

| Path | Role |
|------|------|
| `live/state/job_notify/gmail_prompt_agent.pid` | Daemon PID (`GMAIL_AGENT_PIDFILE`) |
| `live/state/job_notify/gmail_prompt_agent.log` | stdout/stderr (`GMAIL_AGENT_LOG`) |

## Status check

```bash
PIDFILE=live/state/job_notify/gmail_prompt_agent.pid
LOG=live/state/job_notify/gmail_prompt_agent.log
if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "alive pid=$(cat "$PIDFILE")"
else
  echo "not running"
fi
tail -n 40 "$LOG"
```

Auth failures → re-run `python -m live.gmail_prompt_agent auth` (see
`potions-gmail-access`). Do not print secrets from env/token files.

## Related

- `potions-gmail-access` — OAuth / token
- `potions-resend-mailer` / `potions-job-email` — outbound research mail
- Sources: `live/gmail_prompt_agent.py`, `scripts/gmail_prompt_agent_poll.sh`,
  `.env.google.example`
