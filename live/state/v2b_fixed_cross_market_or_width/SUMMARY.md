# Fixed V2B cross-market and OR-width filter

Canonical semantics: pre-open contract selection, complete 390-minute sessions plus causal 16:00 market fill, preserved OCO direction sizing, explicit full-TP1 state policy, one-tick slippage, instrument tick spread, and $1.50 per closed unit.

The inherited filter takes only the middle third of the completed OR width's trailing 60-session percentile (`min_periods=20`).

> **Correction (2026-12-16):** withdraw the MYM prior-opposed `S_0_5_0`
> row below. Its banked ST source is hour-left-labelled, but this batch passed
> it as `completed_hour`, exposing the resting gate one hour early. Plain MYM
> and every non-MYM row are unaffected. The full-history winner workflow uses
> `left_label` and the loader's required +1h availability shift.

| Market | Family | Book | Base trades | Base net | Base stress | Base N/S | Norm trades | Norm net | Norm stress | Norm N/S | Post base | Post norm | Matched/shift q | Decision |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| ES | plain | `S_0_1_0` | 2261 | $-39,804 | $-75,064 | -0.53 | 697 | $+4,523 | $-24,421 | 0.19 | $-20,956 | $-14,492 | 0.604 / 0.650 | **FAIL** |
| ES | plain | `S_1_0_0` | 2080 | $-64,245 | $-93,275 | -0.69 | 644 | $-16,860 | $-28,129 | -0.60 | $-22,254 | $-16,790 | 0.604 / 0.726 | **FAIL** |
| MES | plain | `S_0_1_0` | 2261 | $-7,454 | $-10,217 | -0.73 | 710 | $-1,439 | $-3,260 | -0.44 | $-2,169 | $-1,367 | 0.604 / 0.726 | **FAIL** |
| MES | plain | `S_1_0_0` | 2080 | $-10,457 | $-12,850 | -0.81 | 659 | $-3,966 | $-4,903 | -0.81 | $-2,614 | $-1,480 | 0.679 / 0.777 | **FAIL** |
| MNQ | prior_opposed | `S_1_1_3` | 495 | $+120,672 | $-16,262 | 7.42 | 131 | $+58,010 | $-3,790 | 15.31 | $-6,986 | $+1,389 | 0.076 / 0.016 | **FAIL** |
| MYM | plain | `S_0_1_0` | 1868 | $-2,714 | $-6,891 | -0.39 | 579 | $-907 | $-2,338 | -0.39 | $+0 | $+0 | 0.604 / 0.726 | **FAIL** |
| MYM | plain | `S_1_0_0` | 1758 | $-5,457 | $-8,186 | -0.67 | 542 | $-1,968 | $-3,160 | -0.62 | $+0 | $+0 | 0.677 / 0.726 | **FAIL** |
| MYM | prior_opposed | `S_0_5_0` | 435 | $+30,626 | $-3,639 | 8.42 | 111 | $+7,529 | $-2,035 | 3.70 | $+0 | $+0 | 0.604 / 0.719 | **INVALID / WITHDRAWN** |
| NQ | plain | `S_0_1_0` | 1998 | $+200,928 | $-49,132 | 4.09 | 579 | $+143,599 | $-24,190 | 5.94 | $-16,100 | $+9,094 | 0.098 / 0.107 | **FAIL** |
| NQ | plain | `S_1_0_0` | 1874 | $+61,404 | $-49,626 | 1.24 | 546 | $+63,126 | $-27,250 | 2.32 | $-33,434 | $+4,460 | 0.283 / 0.311 | **FAIL** |
| NQ | prior_opposed | `S_1_1_3` | 449 | $+1,285,792 | $-111,494 | 11.53 | 123 | $+564,558 | $-35,201 | 16.04 | $-34,348 | $+24,660 | 0.067 / 0.016 | **FAIL** |
| YM | plain | `S_0_1_0` | 1929 | $+1,736 | $-54,599 | 0.03 | 608 | $+286 | $-16,488 | 0.02 | $-2,816 | $-6,582 | 0.604 / 0.726 | **FAIL** |
| YM | plain | `S_1_0_0` | 1819 | $-34,778 | $-73,376 | -0.47 | 574 | $-18,216 | $-27,928 | -0.65 | $-7,582 | $-6,732 | 0.729 / 0.807 | **FAIL** |
| YM | prior_opposed | `S_0_5_0` | 449 | $+367,176 | $-33,988 | 10.80 | 128 | $+109,402 | $-22,055 | 4.96 | $-7,852 | $-15,472 | 0.604 / 0.650 | **FAIL** |

## Interpretation

- A fixed implementation pass means the replay is mechanically valid; it does not promote a strategy whose economics fail.
- MYM has only one causal all-contract session after the frozen cutoff, so its refresh is insufficient regardless of sign.
- Filter significance is based on year-month matched exposure and circular timing shifts, with BH correction across all 14 requested books.
- See `summary.csv`, `null_summary.csv`, `yearly.csv`, `invariants.csv`, and per-market tape manifests.

## Coverage and controls

- Common analysis start: 2021-03-04. Frozen refresh cutoff: 2026-03-06.
- Source tails differ: ES/MES/MNQ end 2026-11-24; NQ ends 2026-06-16; YM ends 2026-05-06; MYM ends 2026-03-08. Cross-market dollar totals are therefore not equal-horizon comparisons, and MYM has no traded post-cutoff refresh.
- Contract selection uses only volume from the prior Globex open through 09:29:59 ET. Current-session RTH volume is never used.
- The filter is known at 09:45 from the completed 15-minute OR and trailing prior sessions; it excludes the whole campaign before any eligible post-09:45 entry.
- Mechanical state guards show zero fills at/before each supplied
  `live_after_ts`, zero causality-violation rows, and zero engine errors. That
  does not rescue the MYM prior row because its supplied availability timestamp
  was itself one hour early.
- Verification: 24 focused V2B/broker tests passed; modules compile and the Cursor validator skill passes `quick_validate.py`.

## Decision

The repaired implementation is the canonical replay path. No strategy or OR-width filter is promoted by this batch: all 14 pre-registered gates fail on baseline refresh or missing refresh coverage. NQ/MNQ prior-opposed and the normal-width overlay remain research leads, not demo sizing changes.
