# NAS100 clean-break retrace sidecar broker-like ranking

Research-only Engine + PaperBroker validation of the retrace sidecar. The frozen clean-break Engine campaign tape supplies the main-break signal schedule; the sidecar itself is executed through PaperBroker on NAS100 1m bars.

The validation cap is intentionally above observed overlap (`max_contracts=120`, `max_open_orders=480`) so fixed-size sidecar campaigns are not suppressed by an arbitrary research harness limit. Final rerun had zero `risk_block` alerts.

Variants: unfiltered, no Thursday, Tuesday/Friday only, and Body-P75<=8m with Thursday/Friday excluded.

| rank | variant | campaigns | sidecar fills | main net | sidecar net | sidecar exp | sidecar PF | combo net | combo exp | combo PF | combo DD | combo N/DD |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | tue_fri | 457 | 278 | $2721.55 | $21261.00 | $46.52 | 1.37 | $23982.55 | $52.48 | 1.39 | $-6528.05 | 3.67 |
| 2 | bodyp75_le8_no_thu_fri | 205 | 120 | $5112.45 | $2859.66 | $13.95 | 1.08 | $7972.11 | $38.89 | 1.21 | $-8108.26 | 0.98 |
| 3 | no_thursday | 947 | 576 | $8184.25 | $21723.24 | $22.94 | 1.15 | $29907.49 | $31.58 | 1.20 | $-16422.85 | 1.82 |
| 4 | unfiltered | 1166 | 712 | $9449.35 | $20643.54 | $17.70 | 1.12 | $30092.89 | $25.81 | 1.16 | $-18909.28 | 1.59 |

Verdict: broker-like validation confirms the sidecar can lift expectancy, but this remains research-only. No live/demo/order/config change.
