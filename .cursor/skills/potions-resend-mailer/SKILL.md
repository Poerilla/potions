---
name: potions-resend-mailer
description: >-
  Sends outbound email via live.notify_email (webhook → Resend → SMTP fallback)
  for arbitrary messages, tests, attachments, and hard alarms. Use when sending
  or testing Resend/notify mail, wiring NOTIFY_*/RESEND_API_KEY, attaching files,
  or when the user asks about the mailer — not for job-completion policy alone
  (that is potions-job-email) or inbound Gmail prompts (potions-gmail-agent).
---

# Potions Resend / notify mailer

General outbound mail through `live/notify_email.py`. Prefer HTTPS — this host
blocks Gmail SMTP (ports 465/587).

## When to use vs other skills

| Need | Skill |
|------|-------|
| Job/backtest/sweep **must** email on finish/crash | `potions-job-email` |
| Arbitrary send, `--test`, attachments, alarms, env debug | **this skill** |
| Inbound `potions-prompt` → agent → reply | `potions-gmail-agent` |
| Gmail OAuth / token setup | `potions-gmail-access` |

## Env (gitignored — never print secrets)

`load_notify_env()` loads candidates in order; **earlier files win** for a key:

1. `.env.cursor`
2. `.env.resend`
3. `.env.notify`
4. `live/.env.notify`
5. `~/.config/potions/notify.env`

Copy from `.env.notify.example`. Typical keys:

| Key | Role |
|-----|------|
| `RESEND_API_KEY` | Resend REST (often in `.env.resend`) |
| `NOTIFY_TO` | Recipient |
| `NOTIFY_FROM` | Verified Resend From (e.g. `Potions <onboarding@resend.dev>`) |
| `NOTIFY_WEBHOOK_URL` | Optional Apps Script webhook (tried before Resend) |

Do not fall back to `GMAIL_USER` as Resend From — unverified domains are rejected.

## Transport order (`send_email`)

1. Webhook if `NOTIFY_WEBHOOK_URL` set
2. Resend if `RESEND_API_KEY` set
3. Gmail SMTP if user+app-password (usually fails here)

Special case: bodies starting with `potions-prompt agent reply` try Gmail API first,
then fall through.

**Hard alarms:** use `send_resend_email(...)` so webhook cannot silently become
the alarm channel. Requires `RESEND_API_KEY`.

## CLI

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"

python -m live.notify_email --test
python -m live.notify_email --subject "potions: note" --body "hello"
python -m live.notify_email --subject "potions: report" --body-file EMAIL.txt
python -m live.notify_email --subject "potions: html" --body-file EMAIL.txt --html-file EMAIL.html
python -m live.notify_email --subject "potions: charts" --body-file EMAIL.txt --attach chart.png --attach summary.csv
```

`--attach` is repeatable; soft cap ~8 MiB per file. HTML omitted → auto-rendered
from plain via `live.format_email.plain_to_html`. PNG stems referenced as
`cid:<stem>` in HTML are inlined on Resend.

## Python

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
python - <<'PY'
from live.notify_email import send_email, send_resend_email

send_email(subject="potions: note", body="hello")
# Hard alarm — Resend only:
send_resend_email(subject="potions: ALARM", body="detail")
PY
```

## Related

- `potions-job-email` — completion/crash notify policy
- `strategy-completion-report` — hub completion reports + phone email
- `potions-gmail-access` / `potions-gmail-agent` — Gmail API inbound path
- Source: `live/notify_email.py`, `.env.notify.example`
