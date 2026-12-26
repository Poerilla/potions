NAS100 4-hour P75 28/60 split-stop high-probability mill

Research only. Hub: /home/tester/hsm/potions/live/state/nas100_h4_p75_split_stop_ha
Book: nas100_h4p75_sl28_sl60_qty2_re2. Campaigns 111. Net $10599.1. WR 44.1%. Avg $95.49.
Holdout from 2024-01-01: 28 campaigns, net $6702.3.
Ranked lookbacks are completed H4, daily, and H1 EMA400. Short 5m/hourly/M1 windows and RSI2 are not ranked.

Notables:
Catalog SMA50/200 regime | death | n=17 | WR 64.7% | avg $485.2 | lift $389.7 | z 1.59
Catalog Alligator state | alli_bear | n=19 | WR 57.9% | avg $386.5 | lift $291.1 | z 1.12
Catalog last candle signal vs trade | candle_opposed | n=23 | WR 52.2% | avg $311.8 | lift $216.3 | z 0.71
Catalog Elder Impulse vs trade | impulse_opposed | n=18 | WR 77.8% | avg $309.2 | lift $213.7 | z 2.67
Day of week | Thursday | n=30 | WR 53.3% | avg $284.0 | lift $188.5 | z 0.90
Entry ICT OTE | setup_against_side | n=21 | WR 52.4% | avg $255.5 | lift $160.0 | z 0.70
Week of month | 4 | n=29 | WR 48.3% | avg $236.5 | lift $141.0 | z 0.40
H4 RSI14 vs trade | h4_rsi_against | n=13 | WR 61.5% | avg $223.4 | lift $127.9 | z 1.19
H4 RSI14 bucket | rsi_55_70 | n=26 | WR 50.0% | avg $210.8 | lift $115.4 | z 0.54
Catalog Aroon vs trade | aroon_neutral | n=37 | WR 51.4% | avg $208.2 | lift $112.7 | z 0.76
Catalog Parabolic SAR vs trade | psar_opposed | n=30 | WR 63.3% | avg $189.7 | lift $94.2 | z 1.88
H4 ATR14 causal quartile | atr_q4 | n=46 | WR 54.3% | avg $189.7 | lift $94.2 | z 1.17

Best overlay delta N/S:
Catalog Elder Impulse vs trade | impulse_opposed | filter | dN/S 7.31 | holdout dN/S -4.17 | HP n=18
Day of week | Thursday | filter | dN/S 6.81 | holdout dN/S 4.86 | HP n=30
Catalog last candle signal vs trade | candle_opposed | filter | dN/S 6.75 | holdout dN/S 2.53 | HP n=23
Catalog SMA50/200 regime | death | filter | dN/S 4.78 | holdout dN/S 93.54 | HP n=17
Week of month | 4 | filter | dN/S 2.71 | holdout dN/S 7.21 | HP n=29
Catalog SMA50/200 regime | death | size_1.5 | dN/S 2.24 | holdout dN/S 1.52 | HP n=17
H4 ATR14 causal quartile | atr_q4 | size_1.5 | dN/S 2.16 | holdout dN/S -0.30 | HP n=46
Catalog Elder Impulse vs trade | impulse_opposed | size_1.5 | dN/S 1.99 | holdout dN/S 0.24 | HP n=18

Nulls:
Catalog Elder Impulse vs trade | impulse_opposed | filter | dN/S 7.31 | shift p 0.010 | placebo p 0.034 | holdout dN/S -4.17 | null_pass
Day of week | Thursday | filter | dN/S 6.81 | shift p 0.010 | placebo p 0.015 | holdout dN/S 4.86 | null_pass
Catalog last candle signal vs trade | candle_opposed | filter | dN/S 6.75 | shift p 0.028 | placebo p 0.027 | holdout dN/S 2.53 | null_pass
Catalog SMA50/200 regime | death | filter | dN/S 4.78 | shift p 0.028 | placebo p 0.046 | holdout dN/S 93.54 | null_pass
Week of month | 4 | filter | dN/S 2.71 | shift p 0.064 | placebo p 0.097 | holdout dN/S 7.21 | keep_research
Catalog SMA50/200 regime | death | size_1.5 | dN/S 2.24 | shift p 0.010 | placebo p 0.016 | holdout dN/S 1.52 | null_pass
H4 ATR14 causal quartile | atr_q4 | size_1.5 | dN/S 2.16 | shift p 0.037 | placebo p 0.037 | holdout dN/S -0.30 | null_pass
Catalog Elder Impulse vs trade | impulse_opposed | size_1.5 | dN/S 1.99 | shift p 0.055 | placebo p 0.080 | holdout dN/S 0.24 | keep_research

Null passes: 6. Diagnostic only. No filter or size-up is promoted.
Holdout sample check: Thursday filter has 9 holdout campaigns. Death-cross filter has 1 holdout campaign, and its holdout delta N/S of 93.54 is the zero-drawdown sentinel. Candle-opposed filter has 7 holdout campaigns. Elder-impulse filter holdout N/S is 1.28 versus holdout baseline 5.46. H4 ATR q4 size-up holdout delta N/S is negative. No FDR correction was applied across the ranked buckets. Overlays are campaign-tape scores, not Engine replays.
2024+ holdout is selection-conditioned.
Stance: RESEARCH ONLY.
DSR TRL-NAS100-H4P75-SPLIT-STOP-HA-20261226
Ledger brl_c8577ec85991
