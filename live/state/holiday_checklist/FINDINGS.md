# Holiday Checklist Findings

Findings are appended as tasks complete. Rejected hypotheses are successful
research outcomes when the baseline, hypothesis, and evidence are preserved.

## 2026-12-24 — NAS100 clean-break unfiltered retrace-runner sidecar

- Objective: check whether the 70% OR-retrace sidecar found during the Body-P75 <=8m MTW exploration has broad expectancy value when applied to the entire unfiltered NAS100 clean-break `trail06_m4_e2_out_be` campaign tape.
- Process: parent campaigns came from the frozen Engine `unit_trades.csv`; OR high/low came from causal 09:30-09:44 NY 1m bars; the sidecar started only after the main campaign's first Engine entry. Leg A used fixed 3 contracts to +1R/-1R. Leg B added fixed 3 runner contracts to +3R with stop to breakeven after +1R. Same-bar stop/target ambiguity was resolved stop-first.
- Result: 716/1,166 campaigns filled the sidecar. Main-only net/expectancy was $9,449 / $8.10 per campaign; main+sidecar was $27,500 / $23.59 per campaign. Sidecar-only net was $18,051, but closed DD was -$11,880, so the lift comes with materially larger exposure and remains pandas attribution, not an executable Engine result.
- Verdict: research lead / expectancy lift only. Preserve as a candidate mechanism for later Engine/risk/margin validation; no deployment, demo, order, sizing, funding, or incumbent strategy change.

## 2026-12-25 — NAS100 clean-break retrace sidecar broker-like ranking

- Objective: rerun the unfiltered, weekday-filtered, and Body-P75 filtered NAS100 clean-break retrace sidecar variants as Engine+PaperBroker broker-like validations.
- Process: added an isolated research-only `nas100_clean_break_retrace_sidecar` StrategyPlugin and broker driver. The incumbent clean-break campaign tape supplies only the main-break signal schedule. The sidecar submits fixed 3 contracts to +1R and fixed 3 runner contracts to +3R, moving the runner stop to breakeven after +1R. The final run used high validation-only caps (`max_contracts=120`, `max_open_orders=480`) to avoid artificial overlap suppression and finished with zero `risk_block` alerts.
- Result: all four books showed positive sidecar lift. Ranking by combo expectancy was Tue/Fri: 457 campaigns, 278 sidecar fills, $23,983 combo net, $52.48 expectancy, N/DD 3.67; Body-P75<=8m no Thu/Fri: 205, 120, $7,972, $38.89, N/DD 0.98; no-Thursday: 947, 576, $29,907, $31.58, N/DD 1.82; unfiltered: 1,166, 712, $30,093, $25.81, N/DD 1.59.
- Normal-width follow-up: applying the prior causal trailing-60 normal OR-width gate to the sidecar variants materially improved quality. Best balance was normal-width + no-Thursday: 289 campaigns, 164 fills, $29,540 combo net, $102.21 expectancy, closed N/DD 6.20. Highest expectancy was normal-width + Body-P75<=8m no Thu/Fri: 77 campaigns, 42 fills, $14,165 combo net, $183.96 expectancy, closed N/DD 2.74. Plain normal-width maps to the old clean-break normal-width main leg ($6,157) and sidecar lifts it to $24,789 combo net, but closed N/DD is 3.12.
- Verdict: broker-like validation confirms expectancy lift and shows the normal-width gate is useful on the sidecar, but intrabar stress, margin survival, and filter robustness remain open. No deployment, demo, order, sizing, funding, or incumbent strategy change.

## 2026-12-25 — Christmas Eve session learning

- Objective: record the Christmas Eve / Christmas Day practice-demo incident as an operating rule.
- Finding: on Christmas Eve, close at 13:00 America/New_York, or do not trade at all. Same-day books that wait for a 15:59 bar can miss the flatten when quotes stop after the early halt. Christmas Day closes can be rejected `MARKET_HALTED`.
- Evidence: NAS100 normal-width `-006` held long 3 after 24 Dec; last 1m bar 13:13 ET. Weekly Monday OR / fib70 Thursday holds were in-rule, then Christmas Day blocked flatten.
- Verdict: standing session learning. Documented in `live/demo/LEARNINGS.md`. No daemon, order, sizing, funding, or incumbent configuration change.
