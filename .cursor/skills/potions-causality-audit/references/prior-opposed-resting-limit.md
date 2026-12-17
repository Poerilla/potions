# Prior-opposed resting-limit audit reference

Use this reference for NQ/MNQ/YM/MYM v2b books gated by an opposite hourly
ST+PMC event. Treat it as a reusable checklist, not a waiver for a fresh audit.

## Required live sequence

1. Finish the hourly ST+PMC source bar.
2. Create the source resting-limit event no earlier than hour completion.
3. Observe an opposite-side source event from the same session.
4. Finish the 09:30-09:44 opening range before arming v2b.
5. Submit the v2b stop/limit with `live_after_ts` at the decision timestamp.
6. Permit fills only on later market data; prove ambiguous touches with tick or quote ordering.
7. Submit exits after their deciding bar and fill them only on later executable data.

For every dependency, record `event_ts`, `available_at_ts`, `decision_ts`,
`submitted_ts`, and `fill_ts`. Require:

`event_ts <= available_at_ts <= decision_ts <= submitted_ts < fill_ts`

The last strict inequality may be relaxed only when event-level broker data
proves the order was live before the fill event. A one-minute OHLC bar alone
does not prove that ordering.

## MNQ banked-book findings (2026-11-25 independent review)

The banked hour-complete resting-limit row is 428 campaigns, 2,140 units,
$128,360.50 net, -$6,960 intrabar stress, N/S 18.44. The Nov-14 refresh is 493
campaigns, $127,152.50 net, -$13,550.50 stress, N/S 9.38.

Confirmed causal structure:

- All 428 banked entries had an opposite ST event before arm; minimum event-to-arm and arm-to-fill gaps were one minute.
- All 416 traded sessions with an opening range had 15 genuine 09:30-09:44 bars.
- Stops matched the opening-range boundary plus/minus one tick.
- All trade dates passed the prior-row MA50 > MA150 regime gate.

Open execution issues that prevent calling 18.44 fully audit-clean:

- Front-contract choice uses full-session volume. Nine of 1,292 dates changed under a pre-open choice; four trade dates / six campaigns were affected. Their current contribution was -$2,011.50, so this did not inflate this sample, but the alternate replay is still required.
- The EOD market-close intent is submitted after the completed 15:59 bar and filled at that same close. This affects 232 campaigns / 928 units. Repricing 230 ordinary cases to the next 16:00 open changed net by only -$54.50, but the event order is not live-executable as modeled.
- Two synthetic early-close exits (July 3/4 handling) contributed -$83 and need an exchange-calendar path.
- One 2024-09-20 campaign filled a one-unit TP2 twice through a callback race.
- The Nov-14 refresh contains one 15:59 entry and same-bar exit (-$25).
- Cancelled ST source orders are latched as historical events: 73 of 428 matched source orders ended cancelled. This is causal only if the intended rule is "an opposite resting event occurred," not "it remains live."

One-minute execution scrutiny:

- 300 / 428 entries were safe at one-minute resolution.
- 76 / 428 had an ambiguous same-minute sequence.
- 52 / 428 had a pre-arm touch; 128 campaigns ($33,505.50 current net) need tick/quote proof.
- Of those 128, 117 later retouched the exact level, seven had only a trigger-side touch, and four had no later one-minute touch.

Do not infer that paper trading automatically repairs these items. Paper parity
can measure live order timing and rejects, but backtest code must still model
contract selection, order availability, early closes, and callbacks correctly.

## Reusable condition deep-check

Build the official event calendar once:

```bash
cd /home/tester/hsm/potions
export PYTHONPATH=/home/tester/hsm/potions:/home/tester/hsm/potions/v20-python/src
python -m live.us_macro_event_calendar \
  --start-year 2010 --end-year 2026 \
  --output data/validation/us_macro_event_calendar_2010_2026.csv
```

Run `live.prior_opposed_causal_deep_check` on an exact `unit_trades.csv` tape.
Prefer `--daily-rth` from a prior run; use `--minute-bars` once to build it.
Pass the original boundary with `--split-date` on every refresh. A moving 70/30
split contaminates the holdout by recycling older holdout trades into discovery.

The driver must emit zero `causality_violations.csv` rows. Treat
`VALIDATED_HYPOTHESIS` as permission for a frozen replay/null suite only, not
as a live rule. `FED_CHAIR_*` rows are diagnostic until a point-in-time
announcement calendar is available. `entry_near_ma*` is also diagnostic until
the submitted order level and its timestamp replace the realized fill price.

The official-calendar builder excludes historical FOMC headings marked
unscheduled, cancelled, or notation vote. CPI/NFP/FOMC deployment tags are read
only from rows marked `scheduled_calendar`.

## Frozen condition results (2026-11-25)

Artifacts: `live/state/prior_opposed_causal_deep_check/COMPARISON.md` and the
four sibling run directories.

- MNQ banked (428), MNQ Nov-14 (493), NQ banked (432), and NQ extended (1,049)
  all produced zero availability violations and zero validated hypotheses.
- Prior-session SMA150 retest is the strongest rare lead, but MNQ has only
  14/15 observations and extended NQ is raw p=0.026 / BH q=0.616. Research only.
- Trade-side alignment with completed-session SMA200 is negative in every
  discovery and holdout, but best BH q=0.616. Monitor; do not sit out yet.
- RSI 55-70 is also negative across books but fails correction. Calendar and
  completed-loss/streak effects do not replicate across MNQ and NQ.
- Extended NQ produced 1,049 campaigns, $1,831,675 net, -$68,610 intrabar
  stress, and 26.70 N/S. All 432 banked campaign entries reproduce; seven
  overlapping units differ only in 15:59 runner-stop/EOD tie handling (+$175).
- The streaming RTH builder matched the prior implementation exactly on all
  1,471 MNQ sessions and every OHLCV/bar-count field.

## Promotion hold

Before demo sizing beyond minimal paper exposure, require:

- pre-session contract selection or a fixed roll calendar replay;
- next-event EOD/early-close handling;
- callback idempotency for scale-out fills;
- tick/quote capture for ambiguous entry ordering;
- restart/reconnect and duplicate-order paper tests;
- refreshed post-2026-03 performance called out separately from the banked row.

## Rare prior-session SMA150 paper experiment (2026-11-25)

Canonical model: `live/rare_prior_session_sma150_retest_prior_opposed.py`.
Paper experiment: `live/rare_prior_session_sma150_sizeup_experiment.py`.

The session-D SMA150 level is formed through D-1. Session D must retest that
fixed level, then the flag becomes available only after D completes. Only D+1
may use it, and the ordinary same-session prior-opposed resting-limit event must
still occur before the V2B stop arms. `session_sizing_overrides` carries the
feature `available_at_ts`; future, missing, or malformed rows fall back to the
five-contract book.

Known-answer execution audit: 1,607/1,607 campaign comparisons match entry,
final exit, and quantity; all four broker replays and both nested deep-checks
have zero causality violations. The experimental schedule is MNQ 16 contracts
(3/3/10) and NQ 8 (2/2/4). It is historical stress matching only.

The q<=0.65 gate is deliberately post-hoc and exists only to run the requested
paper experiment. Canonical q<=0.10 remains NOT_VALIDATED. Never describe this
as an FDR pass or funded/demo-live approval. Full artifacts and input hashes:
`live/state/rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment/`.
