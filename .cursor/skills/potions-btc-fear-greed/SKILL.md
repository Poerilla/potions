---
name: potions-btc-fear-greed
description: >-
  Sweeps Bitcoin Fear & Greed buy/sell thresholds against BTC buy&hold with a
  causal next-day fill, OOS gate, and optional daily signal daemon. Use when
  asked about crypto F&G timing, extreme fear buys, greed sells, or whether a
  F&G daemon should run.
---

# BTC Fear & Greed timing

## Canonical data

| Path | Role |
|------|------|
| [`live/state/sector_trend_signals/crypto/fear_greed_btc_history.json`](../../../live/state/sector_trend_signals/crypto/fear_greed_btc_history.json) | Full history (Date, Price USD, F&G) |
| [`live/state/sector_trend_signals/crypto/cache/`](../../../live/state/sector_trend_signals/crypto/cache/) | Dated source dump |
| Live API | `https://api.alternative.me/fng/` via curl (see `live/crypto_sentiment.py`) |

## Study hub

[`live/state/btc_fear_greed_timing/`](../../../live/state/btc_fear_greed_timing/)

```bash
cd /home/tester/hsm/potions
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions:/home/tester/hsm/potions/v20-python/src"
python -m live.btc_fear_greed_timing_study --email
```

**Rule:** F&G[t] → trade at close[t+1]. Buy when flat & F&G ≤ buy_th; sell when long & F&G ≥ sell_th.

**Dense grid:** buy_th `1..25` × sell_th `{40,45,…,100}` (includes buy≤5 / sell≥50 and sell≥100).

**Event study:** mean / median / max forward BTC returns after exact F&G prints `1..8` and first-touch `≤k`, horizons 1–90d vs unconditional (`event_*.csv`).

**Daemon gate (all required):** full-sample CAGR > B&H **or** (Calmar > B&H and CAGR ≥ 0.8×B&H); OOS from 2023-01-01 final × > 1 and beats B&H OOS CAGR or Calmar; ≥ 4 closed trades.

## Current stance (dense 2026-12-08)

**REJECT daemon** — **0/325** pairs passed. History never prints F&G 1–4 (min=5; only 3 days at 5). Spotlight: buy≤5/sell≥50 ≈0.9% CAGR; buy≤5/sell≥100 ≈18.7% but **0 sells** (F&G never hits 100; max observed 95) and OOS negative. Best event edge is exact **F&G=8** @ 60d (+10pp vs unc, n=15) — not enough for a timed B&H-beating book.

Do **not** start `btc_fear_greed_daemon` unless a fresh study writes `BEST_RULE.json` with `"daemon_ok": true`.

## If a future run passes

1. Confirm `live/state/btc_fear_greed_timing/BEST_RULE.json` → `daemon_ok: true`
2. Run daily (cron or loop): `python -m live.btc_fear_greed_daemon --once --email`
3. Daemon emails BUY / SELL / HOLD using live alternative.me F&G + last rule thresholds
4. Ledger + `potions-job-email` on every study refresh

## Artifacts

- `threshold_grid.csv`, `spotlight_pairs.csv`, `BEST_RULE.json`, `best_equity.csv`, `best_trades.csv`
- `event_exact_fng.csv`, `event_first_touch_le.csv`, `event_edge_ranked.csv`
- `charts/equity.png`, `charts/calmar_heatmap.png`, `charts/event_30d_exact.png`, `charts/event_edge_heatmap.png`
- `SUMMARY.md`, `EMAIL.*`
