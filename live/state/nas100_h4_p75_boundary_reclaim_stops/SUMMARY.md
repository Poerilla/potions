NAS100 4-hour P75 boundary reclaim stop and reentry screen

Research only. Hub: /home/tester/hsm/potions/live/state/nas100_h4_p75_boundary_reclaim_stops
Baseline full-range stop, one trade: 86 trades, net $3907.8, stress $-1621.3, N/S 2.41, exp/opp $42.02, refresh $3728.6.
Stop fraction is measured from the broken boundary. Target stays the original 1R.
Second reclaim is allowed only after a stop, same range, same side, later bar.

Variant | Stop | Reentry | Trades | Net | Stress | N/S | Exp/opp | Refresh | Causality
nas100_h4p75_E1_R0_boundary_reclaim_sl50 | 0.50 | no | 88 | $3759.3 | $-1217.7 | 3.09 | $39.57 | $3111.2 | 0
nas100_h4p75_E1_R0_boundary_reclaim_sl60 | 0.60 | no | 87 | $4491.6 | $-1183.9 | 3.79 | $47.78 | $3397.5 | 0
nas100_h4p75_E1_R0_boundary_reclaim_re2 | 1.00 | yes | 89 | $3578.1 | $-1806.0 | 1.98 | $37.27 | $3425.3 | 0
nas100_h4p75_E1_R0_boundary_reclaim_sl50_re2 | 0.50 | yes | 114 | $4220.4 | $-1545.6 | 2.73 | $34.88 | $3710.1 | 0
nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2 | 0.60 | yes | 104 | $5138.4 | $-1232.4 | 4.17 | $46.29 | $3662.2 | 0

2024+ refresh is selection-conditioned.
Stance: RESEARCH CANDIDATE only. nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2 raises both net and N/S versus the full-range one-trade book; unpromoted.
Ledger brl_131356cc5c8f. DSR TRL-NAS100-H4P75-STOP-REENTRY-20261226
