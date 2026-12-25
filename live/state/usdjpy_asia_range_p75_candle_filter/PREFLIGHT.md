# USDJPY Asia-range P75-candle filter preflight

Research only. Frozen before results. No live, demo, daemon, or funding changes.

## Fixed economic contract

- Family: USDJPY Asia-range London V2B sit-out overlay.
- Book: `S_3_1_3`. Asia range `[D-1 19:00, D 03:00)` America/New_York. London arm 03:00. Flatten 11:59.
- Baseline tapes, already Engine+PaperBroker:
  - Unfiltered `S_3_1_3` sizing tape
  - January-only `S_3_1_3`
  - Live combined January + roll50 WR40/PF1
- Overlay: keep a frozen campaign only when the Asia window that completed at 03:00 contains the preregistered P75-candle count. No resize and no new entries.
- Primary filter: Asia window contains **1 or 2** causal hourly P75 candles.
- Analog filters, reported separately: hourly count `>=1`, `==1`, `==2`; 1m count `1 or 2`; 1m count `>=1`.
- January question: apply the same keep rule to January campaigns, and to the January-only book.
- Whole-book question: apply the same keep rule to the unfiltered book and to the live combined book.
- Primary metric: closed-path campaign net and closed-path N/S after JPY/110.
- Lift rule, frozen before peek: filtered net **and** closed-path N/S must both strictly beat that book's baseline.
- Refresh: calendar years after 2021, reported separately. A full-sample lift with a weaker refresh is a risk-throttle lead, not validated alpha.

## Data contract

- Campaigns: frozen `unit_trades.csv` grouped by `trade_id`. `net_usd` on these tapes is JPY ranking units; divide by 110.
- Hourly bars: `fx/usdjpy_1h.csv`, left-labeled UTC, complete at label+1h.
- 1m bars: `fx/usdjpy_1m.csv`, left-labeled UTC, complete at label+1m.
- P75 candle: `live.mtf_entry.p75.P75Book` `new_range` after the completed bar. ATR(14), SuperTrend 3.0, `min_legs=10`. Threshold uses only prior completed SuperTrend legs.
- Asia bar membership: hourly bar start in `[19:00, 03:00)` NY and bar complete `<=` session 03:00. Same rule on 1m.

## Dependency timeline

```text
hourly/1m bar complete -> P75Book update -> available at bar close
Asia window ends 03:00 -> P75 count known -> London arm decision -> earliest fill after 03:00
```

The 02:00 hourly bar and the 02:59 1m bar complete at 03:00 and are included. No London bar enters the count.

## Validation

Baseline first. Then each frozen filter on each book, plus the January-campaign slice of the unfiltered tape.
Circular session-shift null, 999 draws, seed 20261225.
Year-month matched-count null, 999 draws, same seed family.
No promotion from this overlay alone. A lift still needs a later broker-like replay before any config change.
