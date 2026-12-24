# Holiday Checklist

Potions Autonomous Research, Validation and Discovery Programme

- Research period: December 2026 onwards
- Stance: RESEARCH ONLY / CONTINUE PAPER
- Workspace: `/home/tester/hsm/potions`

## Non-negotiable restrictions

- No live trading, funding, demo order/sizing/configuration changes, production changes, incumbent promotions, or automatic deployment selection.
- No destructive modification of existing research.
- All executable strategy results must originate from Engine+PaperBroker.
- Pandas/NumPy/frozen-tape overlays are diagnostics only and must not be represented as executable Engine strategy results.
- Preserve incumbent, archived, retired, and superseded books.
- Do not duplicate the active MTF programme.

## Standard research contract

Each Engine experiment must freeze baseline, hypothesis, configuration, known-answer reconciliation, causal feature availability, execution timing, realistic economics, timeframe, losses, sizing basis, and manifest paths before execution.

The 2024+ refresh is selection-conditioned and must not be labelled untouched forward validation.

## Tasks

### HC-01 - Consolidate the research universe

- Objective: Collect and reconcile completed certified baskets, exhaustive baskets, P75 baskets, capital studies, MTF studies, Regime Atlas, USDJPY/MNQ validations, and gold capital work into a unified inventory.
- Referenced books: A1-A8, A9-AP, F9-FP, H1-H8, half-size Cap1, M1 gold replacements, non-PO P75/Monday OR, gold hourly P75, gold MTF, futures hourly P75 transfers, Regime Atlas, USDJPY Asia ADX, MNQ Wednesday, gold rolling DD/capital
- Frozen question: A durable source-of-truth register can identify exact configurations, tapes, limitations, superseded artifacts, and dependency order without collapsing mechanically different books.
- Dependencies: None
- Initial status: READY

### HC-02 - USDJPY Asia-range baseline reconciliation

- Objective: Preserve archived/corrected manifests, isolate exit-allocation versus EOD execution effects, inspect current demo configuration read-only, and identify rankings that reference the archived tape.
- Referenced books: USDJPY Asia-range London archived baseline and corrected A0
- Frozen question: Archived 861-campaign tape and corrected 3/1/3 later-bar A0 are mechanically distinct baselines whose downstream references must be classified before future comparison.
- Dependencies: HC-01
- Initial status: QUEUED

### HC-03 - USDJPY ADX directional participation

- Objective: Freeze A0/A1/A2/A3, explain transitional-ADX short weakness, verify A2 executable size reduction, and bank A1/A3 as prospective research candidates.
- Referenced books: USDJPY Asia-range A0 corrected, A1 ADX>=25 shorts, A2 reduced low-ADX shorts, A3 exclude ADX 18-25 shorts
- Frozen question: Transitional ADX short participation may be a directional false-breakout mechanism, not a threshold-optimization artifact.
- Dependencies: HC-02
- Initial status: QUEUED

### HC-04 - Transferability of transitional ADX hypothesis

- Objective: Use lightweight campaign-tape attribution across a small preregistered breakout set before any Engine transfer replay.
- Referenced books: USDJPY Monday OR, NAS100 Monday OR, NAS100 V2B, US30 Monday OR, Gold hourly P75, MNQ Monday OR
- Frozen question: ADX 18-25 may be a general breakout-regime weakness only if direction-separated attribution transfers across markets with independent observations.
- Dependencies: HC-03
- Initial status: QUEUED

### HC-05 - MNQ Wednesday shifted-entry attribution

- Objective: Run controlled Engine attribution for B0/B1/B2/B2 ordinary quantities/B2 matched-risk where supported, and reconcile sequence, fills, sizing, and shift eligibility.
- Referenced books: MNQ Monday OR Wednesday B0/B1/B2/B5 and B3 reduced-size configuration
- Frozen question: Most B2 lift may come from altered position quantities rather than superior shifted entry prices.
- Dependencies: HC-01
- Initial status: QUEUED

### HC-06 - Monday OR weekday hypothesis transfer

- Objective: Transfer the frozen Wednesday first-campaign hypothesis to NQ Monday OR and NAS100 Monday OR, then optionally ES/MES/YM/MYM/US30.
- Referenced books: NQ Monday OR, NAS100 Monday OR, optionally ES/MES/YM/MYM/US30 Monday OR
- Frozen question: The Wednesday effect should survive shared history, direction, sequence, year/era, risk normalization, and week-block uncertainty to be considered transferable.
- Dependencies: HC-05
- Initial status: QUEUED

### HC-07 - Complete the gold MTF Pass-1 programme

- Objective: Allow the existing 50-pattern XAUUSD hourly P75 M1 programme to finish, rank Pass-1, reconcile duplicate opportunity logs, deduplicate equivalent signals, and report weak/zero-trade configurations.
- Referenced books: XAUUSD hourly P75 M1 Pass-1 catalog, separately verified EMA lag books
- Frozen question: Equivalent M1 signals must not inflate distinct discovery count; representative entries should be selected after full Pass-1 reconciliation.
- Dependencies: None
- Initial status: RUNNING

### HC-08 - Gold entry-delay control experiment

- Objective: Compare original E0, fixed waits, random empirical-delay controls, EMA400, BB squeeze, RSI, MFI, and VWAP under causal delay estimation.
- Referenced books: XAUUSD hourly P75 M1 E0, EMA400 lag, BB squeeze, RSI reclaim, MFI reclaim, VWAP reclaim
- Frozen question: Successful M1 indicators may add information beyond patience only if they outperform causal fixed/random delay controls on matched parent opportunities.
- Dependencies: HC-07, HC-09
- Initial status: QUEUED

### HC-09 - Gold MTF mechanical integrity

- Objective: Resolve restart persistence, parent/indicator/H1 state restoration, order persistence, cache identity, tape hashes, missing/duplicate bars, snapshots, bracket parity, and opportunity accounting.
- Referenced books: XAUUSD hourly P75 MTF research infrastructure
- Frozen question: Zero fill-after-activation violations is insufficient; restart/truncation/cache/missing-bar equivalence is required before downstream MTF conclusions are durable.
- Dependencies: HC-07
- Initial status: READY

### HC-10 - Gold width and sequence revalidation on M1

- Objective: Reconcile original M1 E0, EMA400 cap1, frozen narrow-width throttle/exclusion, and cap3 skip2 sequence individually against matched M1 baselines.
- Referenced books: Gold M1 E0, EMA400 cap1, H1 width/sequence findings
- Frozen question: H1 width/sequence improvements are not interchangeable with corrected M1 tapes and must be retested individually, not combined into an optimized book.
- Dependencies: HC-07, HC-09
- Initial status: QUEUED

### HC-11 - Gold financing and realistic execution

- Objective: Estimate spread, financing, weekend, gap, stop slippage, entry-minute brackets, latency, and lot-increment effects for priority gold books.
- Referenced books: Original M1 E0, EMA400, BB squeeze, VWAP reclaim
- Frozen question: Gold MTF edge must be friction-adjusted with real broker quote/financing data when available, or clearly labelled sensitivities when unavailable.
- Dependencies: HC-07, HC-09
- Initial status: QUEUED

### HC-12 - Daily P75 lower-timeframe entries

- Objective: Investigate representative M5 entries for existing daily P75 books while counting independent daily parent campaigns.
- Referenced books: Certified profitable daily P75 CFD, FX, metals, and futures books with original exits
- Frozen question: M5 confirmation is useful only if it improves entry quality without abandoning profitable daily campaigns; sparse daily books remain sparse.
- Dependencies: HC-01, HC-07, HC-09
- Initial status: QUEUED

### HC-13 - Hourly P75 cross-instrument entry transfer

- Objective: Transfer selected representative M1 entry families to available hourly P75 instruments without acquiring unapproved data.
- Referenced books: XAUUSD, XAGUSD, GBPUSD, EURUSD, USDJPY, AUDJPY, NAS100, SPX500, US30, NQ/MNQ, ES/MES, YM/MYM, and supported peers
- Frozen question: Gold M1 entry families become transferable principles only if common definitions survive cross-instrument Engine+PaperBroker comparison on matched hourly parent opportunities.
- Dependencies: HC-07, HC-09
- Initial status: QUEUED
