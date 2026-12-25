# Holiday Checklist Findings

Findings are appended as tasks complete. Rejected hypotheses are successful
research outcomes when the baseline, hypothesis, and evidence are preserved.

## 2026-12-24 — NAS100 clean-break unfiltered retrace-runner sidecar

- Objective: check whether the 70% OR-retrace sidecar found during the Body-P75 <=8m MTW exploration has broad expectancy value when applied to the entire unfiltered NAS100 clean-break `trail06_m4_e2_out_be` campaign tape.
- Process: parent campaigns came from the frozen Engine `unit_trades.csv`; OR high/low came from causal 09:30-09:44 NY 1m bars; the sidecar started only after the main campaign's first Engine entry. Leg A used fixed 3 contracts to +1R/-1R. Leg B added fixed 3 runner contracts to +3R with stop to breakeven after +1R. Same-bar stop/target ambiguity was resolved stop-first.
- Result: 716/1,166 campaigns filled the sidecar. Main-only net/expectancy was $9,449 / $8.10 per campaign; main+sidecar was $27,500 / $23.59 per campaign. Sidecar-only net was $18,051, but closed DD was -$11,880, so the lift comes with materially larger exposure and remains pandas attribution, not an executable Engine result.
- Verdict: research lead / expectancy lift only. Preserve as a candidate mechanism for later Engine/risk/margin validation; no deployment, demo, order, sizing, funding, or incumbent strategy change.
