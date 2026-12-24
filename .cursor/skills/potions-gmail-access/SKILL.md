---
name: potions-gmail-access
description: >-
  Sets up and validates Gmail API OAuth for potions (Desktop client, token
  health, gmail.modify + gmail.send scopes). Use when configuring .env.google,
  running gmail_prompt_agent auth, fixing expired/revoked .gmail_token.json,
  reading or sending via the Google client, or when SMTP is blocked and HTTPS
  Gmail API is required — foundational for potions-gmail-agent.
---

# Potions Gmail access (OAuth)

Foundational Gmail API setup. SMTP is blocked on this host; use HTTPS Gmail API.

**Never commit or print** client secrets, tokens, or app passwords
(`.env.google`, `.gmail_token.json`, etc.).

## Setup

1. Copy `.env.google.example` → `.env.google` (gitignored); fill IDs/secrets.
2. Google Cloud: enable **Gmail API**; create OAuth client type **Desktop**.
3. Redirect URI: `http://localhost` (`GOOGLE_REDIRECT_URI`).
4. Install deps:

```bash
pip install google-auth google-auth-oauthlib google-api-python-client
```

Keys (see example file): `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`,
`GOOGLE_PROJECT_ID`, `GOOGLE_REDIRECT_URI`, `GMAIL_USER`,
`GMAIL_TOKEN_PATH` (default `.gmail_token.json`).

## One-time auth

Remote hosts: use the **manual paste** flow (default — browser need not run here):

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
python -m live.gmail_prompt_agent auth
```

1. Open the printed URL on any device.
2. Approve; browser may say localhost refused — ignore.
3. Paste the **full** address-bar URL (`http://localhost/?code=...`) into the terminal.

Local browser on this machine only: add `--local-server`.

Token is written to `GMAIL_TOKEN_PATH` (default repo-root `.gmail_token.json`,
mode `0600`, gitignored). Scopes:

- `https://www.googleapis.com/auth/gmail.modify`
- `https://www.googleapis.com/auth/gmail.send`

Env load order for the agent: `.env.google` → `.env.cursor` → `.env.resend`.

## Token health / re-auth

Agents should:

1. Confirm `.env.google` exists (do **not** cat secrets).
2. Confirm token file exists at `GMAIL_TOKEN_PATH` (default `.gmail_token.json`).
3. Smoke via auth or a poll that builds credentials:

```bash
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
python -m live.gmail_prompt_agent auth   # interactive if token missing/invalid
# or non-interactive use — fails with:
#   No valid Gmail token. Run: python -m live.gmail_prompt_agent auth
python -m live.gmail_prompt_agent poll --once
```

On refresh failure (revoked/expired refresh token), the agent clears the token
file and requires interactive re-auth. Tell the user to re-run `auth` and paste
the redirect URL; do not invent alternate OAuth flows.

## Outbound alternatives

- Prefer **Resend / webhook** for research job mail → `potions-resend-mailer`,
  `potions-job-email`.
- Gmail API send is used for agent replies (`GMAIL_REPLY_VIA=gmail`) and as a
  path inside `notify_email` for `potions-prompt agent reply` bodies.

## Related

- `potions-gmail-agent` — inbound prompt poll / daemon
- `potions-resend-mailer` — HTTPS outbound notify
- Sources: `live/gmail_prompt_agent.py`, `.env.google.example`
