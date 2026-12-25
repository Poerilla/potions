# NAS100 clean-break retrace sidecar broker-like ranking

Research-only Engine + PaperBroker validation of the retrace sidecar. The frozen clean-break Engine campaign tape supplies the main-break signal schedule; the sidecar itself is executed through PaperBroker on NAS100 1m bars.

The validation cap is intentionally above observed overlap (`max_contracts=120`, `max_open_orders=480`) so fixed-size sidecar campaigns are not suppressed by an arbitrary research harness limit. Final rerun had zero `risk_block` alerts.

Variants: unfiltered, no Thursday, Tuesday/Friday only, Body-P75<=8m with Thursday/Friday excluded, and each of those four intersected with the prior normal-width gate (`width_bucket == normal` from `live/state/intraday_native_or_width_filter/nas_rth_widths.csv`).

| rank | variant | campaigns | sidecar fills | main net | sidecar net | sidecar exp | sidecar PF | combo net | combo exp | combo PF | combo DD | combo N/DD |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | normal_width_bodyp75_le8_no_thu_fri | 77 | 42 | $3051.55 | $11113.14 | $144.33 | 2.14 | $14164.69 | $183.96 | 2.34 | $-5160.66 | 2.74 |
| 2 | normal_width_no_thursday | 289 | 164 | $6193.60 | $23346.18 | $80.78 | 1.77 | $29539.78 | $102.21 | 1.89 | $-4761.65 | 6.20 |
| 3 | normal_width | 366 | 216 | $6157.40 | $18631.38 | $50.91 | 1.43 | $24788.78 | $67.73 | 1.52 | $-7957.35 | 3.12 |
| 4 | normal_width_tue_fri | 136 | 73 | $2556.75 | $5144.94 | $37.83 | 1.39 | $7701.69 | $56.63 | 1.52 | $-3385.71 | 2.27 |
| 5 | tue_fri | 457 | 278 | $2721.55 | $21261.00 | $46.52 | 1.37 | $23982.55 | $52.48 | 1.39 | $-6528.05 | 3.67 |
| 6 | bodyp75_le8_no_thu_fri | 205 | 120 | $5112.45 | $2859.66 | $13.95 | 1.08 | $7972.11 | $38.89 | 1.21 | $-8108.26 | 0.98 |
| 7 | no_thursday | 947 | 576 | $8184.25 | $21723.24 | $22.94 | 1.15 | $29907.49 | $31.58 | 1.20 | $-16422.85 | 1.82 |
| 8 | unfiltered | 1166 | 712 | $9449.35 | $20643.54 | $17.70 | 1.12 | $30092.89 | $25.81 | 1.16 | $-18909.28 | 1.59 |

Interpretation:

- The normal-width gate materially improves sidecar quality: unfiltered combo expectancy/N-DD was $25.81 / 1.59, while normal-width improved to $67.73 / 3.12.
- Best balance is `normal_width_no_thursday`: $29,539.78 combo net, $102.21 combo expectancy, and 6.20 closed N/DD. This is the closest sidecar result to the prior normal-width clean-break quality while retaining much larger dollars.
- Highest expectancy is `normal_width_bodyp75_le8_no_thu_fri`: $183.96 per campaign, but only 77 campaigns and 2.74 closed N/DD, so it is sparse and more selection-conditioned.

Verdict: broker-like validation confirms the normal-width gate is useful on the sidecar, but this remains research-only until intrabar stress, margin survival, and filter robustness are checked. No live/demo/order/config change.
