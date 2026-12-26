# NAS100 4-hour P75 split-stop high-probability mill

Research only. No live, demo, daemon, or funding changes.

## Book

- Source: `live/state/nas100_h4_p75_split_stop/states/nas100_h4p75_sl28_sl60_qty2_re2/`
- NAS100 4-hour P75 boundary reclaim, E1, next bar.
- Each entry is 2 contracts. One stop is 28% of the range, the other is 60%. Both target the original 1R.
- One re-entry uses the same two-contract mechanics.
- Campaign net is the sum of both contracts. Replay fee is 0. Deep-check applies the NAS100 $1.50 per unit fee.

## High-probability contract

- Features are entry-asof from completed bars only. A bar is usable only after it completes.
- Parent is 4-hour. Ranked lookbacks must be significant for that parent.
- Ranked: completed H4 EMA 50/200, H4 RSI 14, H4 ATR 14 causal quartile, completed H1 EMA 400, completed daily EMA 50, daily ATR 14 causal quartile, prior day/week/month range half, calendar, side, and first versus second reclaim.
- Catalog features use completed daily bars. RSI2 and Connors RSI are excluded.
- Not ranked: 5-minute SMA 9/21, hourly RSI 14, hourly OBV 20, M1 windows, and catalog RSI2.
- Bucket floor: n >= 12. Notable requires positive win-rate lift and positive average-net lift, plus |z_WR| >= 1.64 or average lift at least 35% of the baseline average.
- Holdout starts 2024-01-01 and is frozen.
- Overlays on the campaign tape: filter, 1.25x, and 1.5x. These are diagnostic. They are not a new Engine replay.
- Nulls: 999 circular shifts and 2000 same-N year-matched placebos. A row passes only if delta N/S is positive and both p-values are <= 0.05.
- No filter or size-up is promoted from this screen.

## Deep check

- Yearly net, stress, N/S, robustness, timing, and 50/50 win/loss charts on the same state root.
- Stance stays research only.
