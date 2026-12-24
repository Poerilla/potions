# Dedicated OANDA practice accounts

Primary `101-002-39860312-001` stays **dormant** (no daemons).
Yearly ORB book uses `-002` except that the US30 route is assigned to the
Monday OR fib70 continuation demo. Monthly FBO uses `-006`.

| Strategy | Demo dir | Account | Config |
|---|---|---|---|
| NAS100 clean-break trail06_m4_e2_out_be | `nas100_v2b_clean_break_trail06_m4_e2_out_be_oanda` | `101-002-39860312-003` | `nas100_clean_break_trail_003.json` |
| USDJPY Asia Range `S_3_1_3` | `usdjpy_asia_range_london_oanda` | `101-002-39860312-004` | `usdjpy_asia_range_004.json` |
| USDJPY Monday OR M2_S3_R1 | `usdjpy_monday_or_ungated_oanda` | `101-002-39860312-005` | `usdjpy_monday_or_005.json` |
| USDJPY Monthly FBO 1/1/3 atr80 | `usdjpy_monthly_orb_fbo_oanda` | `101-002-39860312-006` | `usdjpy_monthly_fbo_006.json` |
| NAS100 base V2B S_1_1_1 + causal normal-width gate | `nas100_v2b_normal_width_oanda` | `101-002-39860312-006` | `nas100_v2b_normal_width_006.json` |
| US30 Monday OR fib70 continuation | `us30_monday_fib70_cont_oanda` | `101-002-39860312-002` | `us30_monday_fib70_002.json` |

**Order-routing ownership is enforced** by `live/demo/oanda_account_ownership.json`. A runner whose strategy_id is not the listed owner of its account + instrument refuses to start (exit 3). Update the registry together with this table on any rotation. Restart only with `python3 -m potions.live.cli demo-restart <demo dir>` (see `live/demo/README.md` → singleton).

Start (after token can access accounts):

```bash
set -a && source live/demo/.env && set +a
export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
CFG=/home/tester/hsm/potions/live/demo/oanda_account_configs
# Prefer absolute --oanda-config paths (Monday OR spawn cwd is hsm/, not potions/).
python3 -m potions.live.cli demo-nas100-clean-break-trail-oanda --daemon \
  --oanda-config "$CFG/nas100_clean_break_trail_003.json"
python3 -m potions.live.cli demo-usdjpy-asia-range-oanda --daemon \
  --oanda-config "$CFG/usdjpy_asia_range_004.json"
python3 -m potions.live.cli demo-usdjpy-monday-or-oanda --daemon \
  --oanda-config "$CFG/usdjpy_monday_or_005.json"
python3 -m potions.live.cli demo-usdjpy-monthly-fbo-oanda --daemon \
  --oanda-config "$CFG/usdjpy_monthly_fbo_006.json"
python3 -m potions.live.cli demo-nas100-v2b-normal-width-oanda --daemon \
  --oanda-config "$CFG/nas100_v2b_normal_width_006.json"
```

**2026-08-20 15:22Z:** token OK; original three UP on dedicated accounts (streams 200).

**2026-08-24 rotation:** account `-004` replaced NAS100 ST+PMC 2R->10R with
USDJPY Asia Range `S_3_1_3` after the USDJPY StrategyPlugin causality review
passed at 1m bar resolution. See `usdjpy_asia_range_004_META.json`.

**2026-08-26:** account `-006` reserved for USDJPY Monthly ORB FBO 1/1/3 atr80
(best monthly FX/metal/CFD broker book, N/S 4.25). Wire-up ready; token listed
the account but `/v3/accounts/…-006` returned **403 Forbidden** until practice
API access is granted for the new sub-account. See `usdjpy_monthly_fbo_006_META.json`.

**2026-08-31 rotation:** account `-003` replaced Fair US30 ST+PMC 3R with
NAS100 clean-break `trail06_m4_e2_out_be` (best NAS100 N/S in CFD top-3;
1m-fill validation `brl_21741b260a28`). See `nas100_clean_break_trail_003_META.json`.
OANDA alias updated the same day: `Fair US30` → `NAS100 Clean Break Trail06`.

**2026-12-17 NAS100 normal-width + token rotate:** account `-006` was 403 under
the old practice token. New token restored summary/pricing/stream **200**. Running
pids (also in `live/demo/RUNNING_DAEMONS.json` + each `*_META.json`):

| Book | Account | Pid | Previous |
|---|---|---:|---:|
| NAS100 clean-break | `-003` | 463390 | 211459 |
| USDJPY Asia | `-004` | 464602 | 2104029 |
| USDJPY Monday OR | `-005` | 464056 | 2067559 |
| NAS100 normal-width | `-006` | 466641 | (first start) |

See `nas100_v2b_normal_width_006_META.json`. Refresh with
`python3 -m potions.live.cli demo-sync-pids`.

**2026-12-18 US30 fib70 route transfer:** the stopped and flat
`us30_yearly_orb_oanda` relinquished the account-002 US30 route. The corrected
integrated fib70 plugin matched all 2,051 audited fills (744 entries) with zero
causality violations before ownership moved to `us30_monday_fib70_cont_oanda`.
The token returned account/pricing 200 and the broker had zero US30 positions,
trades, and pending orders. This is a paper experiment, not statistical
promotion: integrated candidate BH q remains 0.999.
