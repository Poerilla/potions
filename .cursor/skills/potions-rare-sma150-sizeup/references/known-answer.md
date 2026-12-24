# Rare SMA150 size-up known answer

Frozen 2026-11-25 output hub:
`live/state/rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment/`.
Use `EXPERIMENT_SPEC.json` for exact input hashes.

| Market | Variant | Campaigns | Net | Broker stress | N/S |
|---|---|---:|---:|---:|---:|
| MNQ | base reference | 493 | $127,152.50 | -$13,550.50 | 9.38 |
| MNQ | normalized sleeve, 16 contracts | 15 | $57,295 | -$13,733.25 | 4.17 |
| MNQ | base + size-up overlay | 493 | $166,401.50 | -$15,495 | 10.74 |
| NQ | extended base reference | 1,049 | $1,831,675 | -$68,610 | 26.70 |
| NQ | normalized sleeve, 8 contracts | 50 | $341,410 | -$65,764 | 5.19 |
| NQ | base + size-up overlay | 1,049 | $1,958,840 | -$68,610 | 28.55 |

Execution audit: 1,607/1,607 comparisons pass. Overlay quantities are 478 MNQ
base days at 5 plus 15 at 16, and 999 NQ base days at 5 plus 50 at 8. Entries
and final exits exactly match the frozen source tapes. All replay and nested
deep-check causality files are header-only.

Stress matching rounds `5 * abs(base stress) / abs(rare stress)`. Frequency
equalization would imply MNQ/NQ 164/105 contracts; loss-frequency adjustment
would imply 905/164. Both are explicitly non-executable small-sample
sensitivities.

Nested deep-check known answer: no validated hypothesis. The only positive
same-sign descriptive leads are NQ RSI 30-45, MNQ bullish SMA stack, and MNQ
MA200-side alignment; all have BH q=1.0 and are not deployable.

Daily charts: `charts/mnq_daily_rare_sma150_prior_opposed.png` and
`charts/nq_daily_rare_sma150_prior_opposed.png`. Their red dots mark actual
D+1 model entries, while the plotted SMA150 is known at the session open.

Annual binary ladder thought experiment: read
`live/state/rare_prior_session_sma150_retest_prior_opposed/ANNUAL_FIRST_TWO_20PCT_THOUGHT_EXPERIMENT.md`
and `annual_first_two_20pct_paths.csv` (`TRL-2026-00204`). It is sign-only,
post-selected, and non-executable; never translate its normalized returns into
contracts or expected return.

Two-trades/year sign-only sensitivity: `ANNUAL_TWO_TRADE_20PCT_THOUGHT_EXPERIMENT.md`
(`TRL-2026-00205`). Broker-like follow-up (`TRL-2026-00206`): hub
`annual_two_trade_20pct_broker/` — MNQ $20k→$32.5k (binary $65.9k), NQ
$200k→$1.69M (binary $5.71M); median broker net/stake ≪ 1. Fantasy path not
recoverable.
