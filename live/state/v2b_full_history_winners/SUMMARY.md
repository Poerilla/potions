# V2B full-history fixed books and prior-opposed sizing winners

This batch extends only markets that had locally available causal one-minute history before the 2021 common-window study. Sizing winners were frozen from prior sweeps; this is not a new sizing search.

| Market | Family | Book | History | Base trades | Base net | Base stress | Base N/S | OR-normal N/S | Refresh trades/net | Null q matched/shift | Trial |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| NQ | plain | `S_1_0_0` | 2010-06-07 to 2026-11-13 | 5851 | $-39,364 | $-130,142 | -0.30 | 1.48 | 257 / $-35,500 | 0.409 / 0.344 | **FAIL** |
| NQ | plain | `S_0_1_0` | 2010-06-07 to 2026-11-13 | 6211 | $+81,184 | $-128,254 | 0.63 | 3.60 | 270 / $-88,222 | 0.393 / 0.330 | **FAIL** |
| NQ | prior_opposed | `S_3_1_3` | 2010-06-07 to 2026-11-13 | 1121 | $+2,426,822 | $-169,852 | 14.29 | 14.00 | 63 / $-24,619 | 0.563 / 0.344 | **FAIL** |
| ES | plain | `S_1_0_0` | 2010-06-07 to 2026-11-23 | 5982 | $-238,617 | $-251,868 | -0.95 | -0.99 | 261 / $-22,254 | 0.857 / 0.974 | **FAIL** |
| ES | plain | `S_0_1_0` | 2010-06-07 to 2026-11-23 | 6468 | $-235,083 | $-255,607 | -0.92 | -0.87 | 279 / $-20,956 | 0.857 / 0.950 | **FAIL** |
| ES | prior_opposed | `S_0_5_0` | 2010-06-07 to 2026-11-23 | 598 | $+717,390 | $-69,436 | 10.33 | 2.56 | 59 / $+57,808 | 0.857 / 0.950 | **FAIL** |
| MES | plain | `S_1_0_0` | 2019-05-06 to 2026-11-23 | 2724 | $-12,055 | $-13,892 | -0.87 | -0.90 | 260 / $-2,614 | 0.857 / 0.950 | **FAIL** |
| MES | plain | `S_0_1_0` | 2019-05-06 to 2026-11-23 | 2957 | $-8,996 | $-11,570 | -0.78 | -0.75 | 280 / $-2,169 | 0.857 / 0.950 | **FAIL** |
| MES | prior_opposed | `S_0_5_0` | 2019-05-06 to 2026-11-23 | 409 | $+54,923 | $-7,438 | 7.38 | 2.25 | 59 / $+5,104 | 0.857 / 0.950 | **FAIL** |
| YM | plain | `S_1_0_0` | 2010-06-07 to 2026-05-06 | 5572 | $-71,106 | $-93,926 | -0.76 | -0.88 | 61 / $-7,582 | 0.857 / 0.950 | **FAIL** |
| YM | plain | `S_0_1_0` | 2010-06-07 to 2026-05-06 | 5976 | $-42,345 | $-86,594 | -0.49 | -0.62 | 62 / $-2,816 | 0.857 / 0.950 | **FAIL** |
| YM | prior_opposed | `S_0_5_0` | 2010-06-07 to 2026-05-06 | 1337 | $+715,872 | $-33,988 | 21.06 | 9.09 | 7 / $-7,852 | 0.672 / 0.728 | **FAIL** |
| MYM | plain | `S_1_0_0` | 2019-05-07 to 2026-03-06 | 2354 | $-5,802 | $-8,186 | -0.71 | -0.72 | 0 / $+0 | 0.857 / 0.950 | **FAIL** |
| MYM | plain | `S_0_1_0` | 2019-05-07 to 2026-03-06 | 2509 | $-1,690 | $-6,891 | -0.25 | -0.62 | 0 / $+0 | 0.857 / 0.950 | **FAIL** |
| MYM | prior_opposed | `S_5_0_0` | 2019-05-07 to 2026-03-06 | 542 | $+33,032 | $-2,852 | 11.58 | 7.04 | 0 / $+0 | 0.636 / 0.344 | **FAIL** |

## Result read

- All five frozen prior-opposed winners remain positive over full local history. NQ/YM/ES/MYM/MES baseline N/S is 14.29 / 21.06 / 10.33 / 11.58 / 7.38.
- Legacy pre-2021 winner slices are positive in every eligible market, so the result is not solely a 2021+ artifact. The books remain selection-conditioned because sizing was chosen on overlapping data.
- Refresh is positive for ES and MES (59 trades each), negative for NQ (63 trades), thin-negative for YM (7 trades), and unavailable for MYM. This is mixed survival, not family-wide refresh confirmation.
- OR-normal lowers full-history winner N/S in all five markets. No matched-exposure or timing-shift null survives BH, so the filter should not be attached to these sizing winners.
- Plain V2B is negative in nine of ten full-history market/book rows. NQ `S_0_1_0` is the lone positive row, but its legacy and refresh slices are negative; it is not a viable portability result.
- No trial passes the frozen combined baseline/filter/refresh gate. Preserve the unfiltered prior-opposed winners as research survivors; do not promote the filter or plain family from this batch.

## Controls and interpretation

- Contract selection is the causal pre-open selection already banked in each tape; no current RTH or end-of-day volume selects the contract.
- Prior-opposed state is visible only after the completed source hour. MYM uniquely uses a left-labelled source plus the loader's one-hour availability shift.
- OR-normal is known after the completed 09:30-09:45 opening range and uses only trailing completed sessions.
- Filter nulls use 5,000 year-month matched exposure draws and 1,000 circular timing shifts; q-values are BH-adjusted across all 15 books.
- A trial requires positive full and banked baseline net, improved full N/S, at least 20 refresh trades, and nonnegative baseline and filtered refresh net.
- State invariants clean: **True**. See `invariants.csv`, `yearly.csv`, and per-market coverage manifests.
- MNQ was not rerun because its locally available causal minute history already begins in 2021. Its frozen winner `S_3_1_1` carries forward at N/S 12.07 on 493 trades.
- Winner results remain selection-conditioned because the book was chosen on overlapping prior data. Legacy and refresh slices are the most informative checks; no row is automatically a deployment promotion.
