---
name: potions-sector-trend-signals
description: >-
  Issues BUY (trending), SELL (trending down), or ACCUMULATE (bottoming)
  signals across sector universes — technology, SaaS, petroleum, motor
  industry, AI-specific SaaS, AI/crypto infrastructure, Canadian top-5, and
  Canadian oil & mining — with per-name, equal-weight basket, and Top-1/Top-3
  calls, supporting charts, and an end-of-trading-day AI-formatted Resend email.
  Use when the user asks for sector buy/sell/accumulate calls, a sector trend
  dashboard, or the daily sector signal email.
---

# Sector trend signals (BUY / SELL / ACCUMULATE)

Hub: [`live/state/sector_trend_signals/`](../../../live/state/sector_trend_signals/)
Engine: `live/sector_trend_signals.py`
Daemon: `live/sector_signals_daemon.py`

Reuses the biotech trend-cycle indicators (SMA150 · Yearly ORB · EMA 8/21/55 ·
ATR SuperTrend 14/3.0) and the same BUY/SELL/ACCUMULATE classifier, applied to
Expanded basket catalog (`live/sector_baskets_catalog.py`, ~38 baskets after
ticker dedupe) covering legacy thematic sleeves plus US GICS / Canada / ETF /
FX books. The daily email highlights the **Top-10** non-crypto baskets by
action score and **always keeps crypto** (sentiment + halving). Research only —
not live orders. Always email (`potions-job-email`) and ledger
(`potions-run-ledger`).

## Environment

```bash
cd /home/tester/hsm/potions
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
```

## Run

```bash
# all sectors + email (default recipient NOTIFY_TO)
python -m live.sector_trend_signals --email

# a subset of sectors
python -m live.sector_trend_signals --sector tech --sector ai_saas --email

# force a Yahoo refetch, no email
python -m live.sector_trend_signals --refresh --no-email

# send to a specific address
python -m live.sector_trend_signals --email --to tshepok13@gmail.com
```

## Sectors (keys)

| Key | Universe |
|-----|----------|
| `tech` | Technology mega/large cap |
| `saas` | SaaS / cloud software |
| `petroleum` | Oil & gas |
| `auto` | Motor industry (auto OEMs) |
| `ai_saas` | AI-specific SaaS |
| `crypto` | Spot crypto. Bitcoin and Ethereum are required. The email carries a price-sentiment card, the halving-cycle table, and a BTC/ETH log chart |
| `ai_crypto_infra` | AI / crypto infrastructure |
| `ca_top5` | Canadian top-5 by market cap (TSX) |
| `ca_resources` | Canadian oil & mining (TSX) |

Universe lists live in `SECTORS` inside `live/sector_trend_signals.py`. TSX
names use the `.TO` suffix. Edit that dict to add or swap tickers.

## Actions

| Action | Meaning | Rule (pillars: SMA150 · ST · EMA stack · YORB) |
|--------|---------|--------------------------------------------------|
| **BUY** | Trending up | ≥3 bull votes (soft ≥2) **and** above SMA150 **and** ST long |
| **SELL** | Trending down | ≥3 bear votes (soft ≥2) **and** below SMA150 **and** ST short |
| **ACCUMULATE** | Bottoming | Below / deep-below SMA150 **and** ST/EMA reclaim or recent flip/cross |
| HOLD | Mixed | No clear trend or bottom |

Each sector emits a per-name action, an equal-weight basket action, and Top-1 /
Top-3 rows (highest market cap in the universe).

## End-of-trading-day email daemon

```bash
# one cycle now, send to the configured address
python -m live.sector_signals_daemon --once --to tshepok13@gmail.com

# run as a daemon: sends at 16:05 ET on every trading day
nohup python -m live.sector_signals_daemon --to tshepok13@gmail.com \
  > live/state/sector_trend_signals/daemon/nohup.out 2>&1 &
```

- Sends an **AI-formatted HTML** email via Resend (`live.notify_email`), with
  colored BUY/ACCUMULATE/SELL badges per sector, the dashboard PNG attached,
  and an inline last-18-months chart (close, SMA150, EMA 8/21/55, SuperTrend)
  for every name flagged ACCUMULATE.
- Default recipient `tshepok13@gmail.com`; override with `--to`.
- Skips weekends and NYSE holidays (`MARKET_HOLIDAYS` in the daemon, 2026–2027).
- Tracks `daemon/state.json` `last_sent_date` so a restart does not double-send.
- PID in `daemon/daemon.pid`, log in `daemon/daemon.log`. This is a research
  notifier — it touches no broker, demo lock, or live order path, so the
  `potions-demo-start-stop` rules do not apply.

## Crypto price sentiment

The crypto card carries a sentiment snapshot (`live/crypto_sentiment.py`), two parts:

- **Fear & Greed index** (`api.alternative.me/fng`) — fetched live every run with
  `curl` (works through this host's proxy). This is the automated, always-fresh gauge.
- **Social / analyst read** — a curated note in
  `crypto/sentiment_notes.md` (`as_of:` + `headline:` front lines, then `-` bullets).
  X's API is not available to this account and Reddit JSON is blocked by the host
  proxy, so this narrative is refreshed by the agent (web + X search of Reddit
  aggregators, Willy Woo / PlanB / Cowen / Pomp / podcasters) and the email flags
  it stale after 4 days. Writes `crypto/SENTIMENT.md` + `crypto/sentiment.json`.

It is a sentiment snapshot, never advice, and is not a signal pillar.

## Artifacts

| File | Content |
|------|---------|
| `signals.csv` | All sectors × scopes + action + pillar fields |
| `<sector>/signals.csv` | Per-sector rows |
| `<sector>/charts/overview.png` | Basket + members + cycle returns |
| `crypto/sentiment_notes.md` | Agent-curated social / analyst read (`as_of:`) |
| `crypto/SENTIMENT.md` / `crypto/sentiment.json` | Rendered sentiment snapshot |
| `dashboard.png` | One panel per sector (basket regime), emailed |
| `EMAIL.html` / `EMAIL.txt` | The sent email bodies |
| `RUN_COMPLETE.json` | Machine findings |

## Procedure

1. Run the engine (or `--once`). Reuse cached `prices_*.csv` unless `--refresh`.
2. Open hub `signals.csv` / `EMAIL.html` / `dashboard.png`.
3. Lead the user reply with each sector's **basket action**, then BUY /
   ACCUMULATE / SELL bucket lists.
4. Do not promote to live/demo from these labels alone.

## Related

- Biotech twin: `potions-biotech-trend-signals`
- `potions-job-email` — always notify on complete/crash
- `potions-run-ledger` — the run catalog
- Router: `potions-repo-router`
