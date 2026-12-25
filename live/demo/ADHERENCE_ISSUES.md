# Live/demo adherence issues ledger

Append-only record for month-end adherence audits. Scope: process health,
brackets, fill-reason mix, stream/recovery, OANDA bleed — **not** PnL.

Artifacts per check often also live as:
- `EMAIL_ADHERENCE_YYYY-MM-DD*.txt`
- `ADHERENCE_INVENTORY_YYYY-MM-DD.csv` (and/or `ADHERENCE_INVENTORY_TODAY.csv`)

---

## 2026-11-19 — noon cron CRASH (OANDA read timeout) → hardened

- Noon headless crashed in `broker_lines` / `broker_flat` on `V20Timeout` (poll_timeout=2s) for Asia `-004`; adherence reconcile never ran.
- Fix: `broker_flat` poll_timeout=15 + 3 retries; `headless_adherence` per-book try/except and health isolated from reconcile so a broker blip cannot abort adherence.
- Re-run 12:02 ET succeeded (see `ADHERENCE_HEADLESS_20261119_1202.md`).


## 2026-11-17 — 3-book adherence + daily cron

- Gmail OAuth re-established; `gmail_prompt_agent` poller restarted.
- Weekday cron installed: **12:00 ET** mechanical (`daily_adherence.sh noon`), **16:00 ET** agent-composed (`daily_adherence.sh agent`).
- Since 2026-11-17 (agent 16:43 ET run):

  | Book | Result |
  |---|---|
  | NAS100 clean-break | MATCH 0/0 |
  | Asia | FUZZY 1/1 |
  | Monday OR | MATCH 1/1 |

- All three UP/flat; Asia shadow take (n=155 WR 0.50 PF 1.014). Agent email sent.
- Report: `live/state/_oanda_live_sim_reconcile/ADHERENCE_HEADLESS_20261117_1643.md`.

## 2026-11-16 — 3-book adherence (today)

- All three OANDA books UP, flat, singleton ok (STALE_CODE notes only).
- Since 2026-11-16:

  | Book | Result |
  |---|---|
  | NAS100 clean-break | MISMATCH 1/0 |
  | Asia | FUZZY 1/1 |
  | Monday OR | MATCH 0/0 |

- **NAS MISMATCH = tick false-break, not a daemon bug.** Live buy 10 @ 27652.1 (14:45:16Z) then `failed_clean_close` @ 27574.6 (14:50Z, ~−$775). Completed 1m 14:45 high 27647.8 never cleared OR high 27650.6, so plugin replay correctly has 0 entries. Clean-validation exit worked as designed.
- Asia shadow gate: n=154 roll50 WR 0.50 PF 1.036 → take.
- Report: `live/state/_oanda_live_sim_reconcile/ADHERENCE_HEADLESS_20261116_1604.md`.

## 2026-11-09 — 3-book health + adherence

- All three books are up with a single locked runner each. Stream drops were OANDA-wide and every one recovered.
- Adherence since Nov 6:

  | Book | Result |
  |---|---|
  | NAS100 clean-break | MATCH 2/2 |
  | Asia | FUZZY 2/2 |
  | Monday OR | MATCH 0/0 |

- **NAS clean-break verified rule by rule** on Nov 9: entry, clean close, adds on the 2nd and 4th outside bars, cap 30, trail not armed (trigger 28,004.4 vs high 27,919.65). The open long 30 matches the broker. Until the trail arms there is no broker stop, by design.
- **Reconciler defect (fixed):** the Asia replay read the live shadow book, so today's roll-50 PF 0.988 blocked every replayed session (false 0-sim MISMATCH). It now pins the shadow book as of `--since`.
- **Asia gate sits out from Nov 10.** Roll-50 PF went 1.008 → 0.988 after today's −57,400 JPY candle-sim campaign. This is expected filter behaviour, not a defect.
- **README fix:** NAS max is 30 (since Nov 2), not 40.
- Report: `live/state/_oanda_live_sim_reconcile/ADHERENCE_20261109.md`.

## 2026-11-06 — 3-book health + adherence

Source: `live/state/_oanda_live_sim_reconcile/ADHERENCE_20261106.md`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| FLAG | Asia long take-profits sized **1 unit** when both sides are armed (OCO). `v2b_scaleout` overwrites the Long `sizing_by_direction`, then falls back to the legacy 1-unit default. 24 longs since Sep 4; 4 hit TP1 (net ≈ +$227 vs intended). Research has the same bug in lots (1/1/5 vs 3/1/3) | Fix A/B (`live/state/asia_tp_sizing_fix_20261106/`): fixed 3/1/3 longs N/S 6.72 vs 7.23, net −$12.7k → **fix rejected, reverted**. Residual gap tested: live's effective 0/0/7 long ladder N/S **7.76** vs research 1/1/5 7.23 → **closed, live kept as is** (de facto book; in-sample choice) |
| NOTE | Asia: 4 sim-only entries Nov 3–5 inside the double-daemon window (duplicate 1m bar rows, double heartbeats); shadow said take | explained; fixed by singleton |
| NOTE | NAS MATCH 1/1 since Nov 5 (entry + exit); Monday OR MATCH 4/4 since Oct 30 | pass |
| NOTE | All 3 locked, flat; singleton audit 328 runs / 0 alarms; overnight OANDA stream blips recovered | pass |

---

## 2026-11-05 — NAS clean-break adherence; duplicate daemons

Source: `live/state/_oanda_live_sim_reconcile/ADHERENCE_NAS100_20261105.md`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| FLAG | Two NAS clean-break daemons on `-003` since Nov 2 16:59; Nov 4 exit (09:50) and EOD (15:55) missed, 00:05 double `eod_close` → stray short 10. Cost vs rules ≈ −$5,572 | **fixed**; short closed (tx 301), single daemon pid 2042476 |
| FLAG | Two Asia-range daemons on `-004` (Oct 22 old-code orphan + Nov 2) | **fixed**; single daemon pid 2042569 |
| FLAG | `_remove_pidfile` deleted another live process's pidfile, bypassing spawn's alive-check | **fixed**; flock `daemon.lock` + pid-aware removal |
| NOTE | NAS entries since Oct 30: 4/4 (2 exact, 2 same 5m bar); exits match Oct 30, Nov 2, Nov 3 | pass |
| NOTE | Monday OR single instance; lock applies on next restart | **closed** 09:54 NY: `demo-restart` → pid 2067559 holding the output, strategy and route locks |
| FIX | Singleton runtime: one runner per output folder, per strategy, and per OANDA account+instrument (ownership registry); `demo-restart`, 5-min audit cron + watchdog alarms | live; Asia restart deferred to 12:05 NY when flat |

---

## 2026-11-02 — Asia shadow repair and NAS execution controls

Source: `live/state/_oanda_live_sim_reconcile/REMEDIATION_20261102.md`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| FLAG | Asia roll-50 stayed at 107 because taken days waited for a research `unit_trades.csv` the OANDA daemon never writes | **fixed + backfilled**; 145 observations through Nov 2, WR 56%, PF 1.142 |
| FLAG | No hard notification when the Asia shadow count failed to advance | **fixed**; session-idempotent state + immediate Resend hard alarm and reconciliation event |
| FLAG | NAS max 40 exceeded demonstrated account margin capacity; two fourth-add rejects were previously observed | **fixed**; entry/add 10, hard max 30 |
| FLAG | Broker reject responses were logged but not immediately emailed | **fixed**; all rejects use Resend, `INSUFFICIENT_MARGIN` is a hard alarm |
| NOTE | Quote-backed resting targets received completed bar-close improvement | **fixed**; reduce-only targets fill at the resting limit after touch |
| NOTE | First NAS restart used a relative config path, then exposed a missing-token launcher dependency | **fixed during deployment**; config resolved absolute and demo env loaded; final stream connected |
| NOTE | Focused runtime regression | **pass**; 65 passed / 1 skipped |

---

## 2026-10-30 — health + adherence (3 live OANDA books)

Source: `live/state/_oanda_live_sim_reconcile/ADHERENCE_20261030.md`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| NOTE | USDJPY Monday OR: 9/9 exact; tick parity 40/40 | pass |
| NOTE | USDJPY Asia-range: 6/6 within 2m since Oct 22 restart; tick parity 124/124, identical P&L; live ≈ $50–190/trade better than replay | pass |
| NOTE | NAS100 clean-break: 14/14 same 5m bar; Oct 29 live ask trigger one bar earlier (−7.5 vs sim −65 pts); tick parity 34/34 (archive Jul 24–Aug 19 only) | pass |
| NOTE | NAS100 long open with no broker-side stop (by design for `pyramid_outside` until trail arms) | by design |
| NOTE | Asia −$15.9k realized from peak: ≈ 5.5% tail of unfiltered research 40-campaign windows; not an execution issue | watch |

---

## 2026-10-22 — live-rule adherence (3 live OANDA books)

Source: `live/state/_oanda_live_sim_reconcile/ADHERENCE_20261022.md`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| NOTE | USDJPY Monday OR: 8/8 live entries exact vs replay; tick parity 36/36 | pass |
| NOTE | NAS100 clean-break: 10/10 in the same 5m signal bar; exits identical; tick parity 34/34 (archive Jul 24–Aug 19 only) | pass |
| NOTE | USDJPY Asia-range: 20/24 within 2m; 3 earlier bid/ask triggers at the same price; Oct 1 extra same-bar stop-and-reverse (causal, ≈ −193k JPY); tick parity 113/113 | pass (explained) |
| FLAG | Asia-range 1m bars persisted twice since 2026-08-11 (runner + Engine) | **fixed**; restarted flat on `-004` pid 643631 |
| FLAG | Asia-range shadow roll50 frozen open since 2026-09-02 `clear_roll50` reseed (take days never append; `unit_trades.csv` not written live). Would have sat out 14/15 sessions from Oct 2 | **accepted by operator — leave frozen** |
| NOTE | `take_await_unit_trades` logged on every post-EOD tick (25k–67k rows/day in PROGRESS + `campaign_parity.csv`) | **fixed** — once per session, 300s recheck; history deduped (backups in `log_archive/`) |
| NOTE | Paper twins (`us30_hourly_st_pmc_3r_paper`, `usdjpy_asia_range_london_paper`, `usdjpy_monday_or_ungated_paper`) down since 2026-09-20 | not audited |
| NOTE | Restart without `--oanda-config` attached shared `-001` for ~4 min (0 orders/fills); README launch line updated | closed |

---

## 2026-08-24 — account `-004` rotation

Source: `oanda_account_configs/ACCOUNT_004_ROTATION_2026-08-24.md`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| NOTE | Dedicated OANDA account `-004` removed from NAS100 ST+PMC 2R->10R active rotation | replaced |
| NOTE | Account `-004` now maps to USDJPY Asia-range London filtered `S_3_1_3` | active map updated |
| NOTE | Replacement causality review: 3,772 feature snapshots, 0 causality violations, 0 entry fills at/before activation | pass at 1m bar resolution |
| NOTE | OANDA alias update and `--max-ticks=3` smoke test on account `-004` | pass; stopped cleanly |

Operator note: historical NAS100 ST+PMC logs remain for audit, but do **not**
restart `demo-nas100-hourly-st-pmc-2r10r-oanda` on account `-004`. Use
`demo-usdjpy-asia-range-oanda --oanda-config .../usdjpy_asia_range_004.json`.

---

## 2026-08-13 — midday email (~17:27 UTC / 13:27 EDT)

Source: `EMAIL_ADHERENCE_2026-08-13.txt`

| Severity | Issue | Status at write |
|----------|-------|-----------------|
| FLAG | `us30_hourly_st_pmc_sl50_tp150_3r_oanda`: open US30 qty=2, local orders empty / no working stop+target vs 3R design | open (midday) |
| FLAG | Shared OANDA practice bleed: non-US30/NAS100 demos showing NAS100+US30 rows in `positions.csv` with `strategy_id=oanda` while heartbeat qty may be 0 | open (midday) |
| NOTE | Overnight OANDA stream: V20Timeout / disconnect / HTTP 429; heartbeats recovered | recovered |
| NOTE | `us30_london_prior_opposed_oanda`: ticks=0, bars advancing | intentional? |

Verdict then: paper books healthy; OANDA shared-account state needs careful reading.

---

## 2026-08-13 — as_of 18:35 UTC (14:35 EDT)

Sources: `EMAIL_ADHERENCE_TODAY.txt`, `ADHERENCE_INVENTORY_TODAY.csv`
(also archived as `ADHERENCE_INVENTORY_2026-08-13.csv`, `EMAIL_ADHERENCE_2026-08-13_1835Z.txt`)

### Inventory
- demos with pidfile: 35 — alive 35 / dead 0
- PROGRESS stale >20m: none
- open without any working order: none

### FLAGs (execution / brackets)
| Demo | Observation | Contrast |
|------|-------------|----------|
| `nas100_v2b_ungated_oanda` | open NAS100 qty=3 with only working protective stop (`bracket_role=entry`); tp1/tp2/wide_stop not resting after latest entry | paper twin has runner_stop+tp2 |
| `spx500_v2b_ungated_oanda` | open SPX500 qty=3 with only working protective stop (`bracket_role=entry`); tp1/tp2 not resting after latest entry | — |

### Expected opens (not flags)
- `nas100_hourly_st_pmc_sl50_tp150_runners_2r_10r_paper`: qty=1, runner_stop+target (post scale-out)
- `nas100_v2b_ungated_paper`: qty=2, runner_stop+tp2 (post-tp1)

### Fill-reason mix (today, adherence only)
Reason vocabulary matched contracts (no unexpected reasons):
- us30 ST+PMC runners paper: entry / runner_entry / runner_entry_2 / stop / runner_stop
- us30 ST+PMC 3R paper: entry / stop
- us30 london prior-opposed paper: entry / eod_close
- nas100 v2b paper: entry / tp1
- spx500 v2b paper: entry / tp1 / runner_stop

### Stream / bleed
- Several OANDA + paper demos: HTTP 429 / timeout / stream ERROR — heartbeats advancing → recovered reconnect noise
- Open OANDA locals match demo instrument (NAS100 / SPX500) — **no foreign-symbol bleed in open rows** at this check (midday bleed concern not reproduced)

### Verdict
Daemons up. Paper v2b / ST+PMC / prior-opposed fill paths look adherent.
**Watch:** NAS100 + SPX500 v2b OANDA stop-only (missing resting TPs) after re-entry.

### Midday → evening delta
- Midday US30 3R OANDA open-without-brackets: **not present** at 18:35 (all other demos flat locally; no open-without-working-order)
- Midday instrument bleed in open rows: **cleared** at 18:35
- New: v2b OANDA NAS100 + SPX500 stop-only after re-entry


---

## 2026-08-14 — morning (~2026-08-14 11:47 UTC)

Sources: `EMAIL_ADHERENCE_2026-08-14.txt`, `ADHERENCE_INVENTORY_TODAY.csv`,
`live/state/_oanda_live_sim_reconcile/summary.json`

### Inventory
- demos with pidfile: 35 — alive 35 / dead 0
- PROGRESS stale >20m: none
- open without any working order: none
- stop-only opens: none
- foreign-symbol bleed in open rows: none
- fills today: none (quiet pre-cash)

### Expected opens (not flags)
- `nas100_hourly_st_pmc_sl50_tp150_runners_2r_10r_paper`: qty=1, runner_stop+target (post scale-out)

### Prior flags closed
- Aug 13 NAS100/SPX500 v2b OANDA stop-only: **cleared** (flat after Aug 13 eod_close)
- Aug 13 midday US30 3R OANDA open-without-brackets: still **cleared**

### Notes
- `usdjpy_monday_or_ungated_oanda`: heartbeat `open_positions=1` vs empty local positions/orders — counter drift; live↔sim MATCH
- `eurusd_v2b_ungated_oanda` / `us30_v2b_ungated_oanda`: intentionally stopped (no pidfile)
- Overnight 429/timeout stream noise — recovered

### Live↔sim
- 18/19 MATCH on OANDA inventory
- MISMATCH only on stopped `eurusd_v2b_ungated_oanda` (historical latency/smoke class)

### Verdict
Adherence good. Active books executing as expected; Aug 13 watch items cleared.


---

## 2026-08-14 — evening post-close (~01:35 UTC / 21:35 EDT)

Sources: `EMAIL_ADHERENCE_2026-08-14_evening.txt`, `ADHERENCE_INVENTORY_2026-08-14_evening.csv`,
`live/state/_oanda_live_sim_reconcile/summary.json`

### Inventory
- demos with pidfile: 35 — alive 35 / dead 0
- open without any working order: none
- stop-only opens: none
- foreign-symbol bleed in open rows: none
- PROGRESS stale >20m: 6 (4 OANDA hung + 2 paper v2b post-cash)

### FLAGs
| Severity | Issue | Status at write |
|----------|-------|-----------------|
| FLAG | Four OANDA streams hung ~4h after 429 reconnect (US30 MonOR, USDJPY MonOR, NAS100 v2b, SPX500 v2b) — pid alive, logs frozen ~17:16 EDT | open |
| FLAG | live↔sim: `nas100_v2b_ungated_oanda` / `spx500_v2b_ungated_oanda` missed today's sim entries (live fills stuck at Aug 13 eod) | open |
| FLAG | live↔sim: `nas100_hourly_st_pmc_sl50_tp150_3r_oanda` missed sim/paper entry (~15:00–15:14); paper filled entry+stop | open |
| FLAG | Orphan protective stops qty=3 on flat NAS100/SPX500 v2b OANDA | open |

### Expected opens (not flags)
- `nas100_hourly_st_pmc_sl50_tp150_runners_2r_10r_paper`: qty=1, runner_stop+target

### Fill-reason mix (paper today)
- nas100 v2b: entry / wide_stop / tp1 / eod_close
- spx500 v2b: entry / wide_stop / tp1 / tp2 / eod_close
- nas100 ST+PMC 3R: entry / stop

### Live↔sim
- 15/19 MATCH; MISMATCH: stopped eurusd_v2b + three active books above
- Morning 18/19 MATCH → evening regression on today's cash session

### Verdict
Paper adherent post-close. OANDA weaker: hung streams + missed NAS/SPX v2b and NAS100 3R signals.


---

## 2026-08-14 — remediation (~02:15 UTC / 22:15 EDT)

Sources: this section; `EMAIL_ADHERENCE_2026-08-14_remediation.txt`;
`live/demo/__init__.py` (`next_stream_backoff`)

### Actions taken
1. **Cancelled orphan protective STOPs** on flat NAS100/SPX500 v2b OANDA (broker + local `orders.csv`). Broker now: **0 open trades, 0 pending STOP**.
2. **Stopped 429-hammering hung streams**, cooled ~3m, then **stagger-restarted**:
   - `usdjpy_monday_or_ungated_oanda` → STREAM connected + heartbeat (weekend FX quiet after 1 tick — expected)
   - `us30_monday_or_m3_s3_r2_half_oanda` → STREAM connected + heartbeat
3. **NAS100/SPX500 v2b OANDA left STOPPED overnight** (cash closed; reconnect 429 risked knocking Monday OR offline again). **Restart before Mon RTH.**
4. **Code:** `next_stream_backoff()` — HTTP 429 uses ≥120s step and ≤300s ceiling (wired into Monday OR OANDA + v2b OANDA common). Prevents 60s reconnect stampede.

### FLAG status
| Issue | Status |
|-------|--------|
| Four hung OANDA streams | **closed** for Monday OR; v2b OANDA intentionally stopped overnight |
| Orphan v2b protective stops | **closed** (broker STOP=0) |
| live↔sim missed today's NAS/SPX v2b + NAS100 3R entries | **acknowledged historical** — cannot replay; streams healthy going forward |

### Inventory after fix
- pidfile demos: **33 alive** (was 35; −2 v2b OANDA overnight stop)
- Broker: flat, no orphan STOPs
- Core FX overnight: USDJPY Monday OR + Asia-range OANDA up

### Verdict
Ops remediation complete. Monday OR OANDA recovered; orphans cleared; 429 backoff hardened. Restart NAS/SPX v2b OANDA Monday before cash open.

---

## 2026-08-14 — post-remediation recheck (~02:22 UTC / 22:22 EDT)

Sources: `ADHERENCE_INVENTORY_2026-08-14_post_remediation.csv`;
`EMAIL_ADHERENCE_2026-08-14_recheck.txt`; broker practice API

### Recheck
| Check | Result |
|-------|--------|
| Broker open trades | **0** |
| Broker pending STOP | **0** (75 pending LIMIT = ST+PMC runner/3R resting entries — expected) |
| Monday OR OANDA (USDJPY + US30) | alive, heartbeats ~8m after restart; weekend quiet ticks expected |
| NAS/SPX v2b OANDA | **no pidfile** (intentional overnight stop) |
| NAS/SPX v2b OANDA local working orders | **0** |
| Asia-range OANDA | heartbeat fresh |
| pidfile demos | **33 alive / 0 dead**; stale>20m = 2 paper v2b post-cash (expected quiet) |
| `next_stream_backoff` | present in `live/demo/__init__.py` (≥120s / ≤300s on 429) |

### FLAG closure (evening → now)
| Evening FLAG | Status |
|--------------|--------|
| Four hung OANDA streams | **closed** (Mon OR recovered; v2b OANDA stopped overnight) |
| Orphan v2b protective STOPs | **closed** |
| live↔sim missed cash entries | **historical only** — not replayable |

### Verdict
Remediation holding. No further ops action tonight. **Monday AM:** restart NAS100 + SPX500 v2b OANDA before cash open.

## 2026-08-17 19:30Z — OANDA adherence + performance email

- Alive 15/20; flagged 10; local opens 0.
- broker snapshot skipped: ModuleNotFoundError
- Email: EMAIL_ADHERENCE_TODAY.txt + PL attribution hub.

## 2026-08-17 19:35Z — strategy adherence + reconcile

- Repaired US30 2r10r local positions to +3 (owned).
- Broker TP/SL present (SL~-50; TP +150/+300/+1500). 63 orphan LIMITs remain.
- Live↔sim: mostly MATCH; MISMATCH eurusd_v2b (down) + nas100 ST+PMC 3r missed entries.
- Email: EMAIL_ADHERENCE_STRATEGY_RECONCILE_TODAY.txt

---

## 2026-08-19 ~17:25Z — OANDA adherence + orphan / containment check

Sources: `oanda-practice-sync` REPORT, `ADHERENCE_INVENTORY_TODAY.csv`,
`EMAIL_ADHERENCE_TODAY.txt`, per-demo `containment_email_digest.json` + PROGRESS.

### Inventory
- OANDA demos: **17/19 alive**
- DOWN: `eurusd_v2b_ungated_oanda`, `us30_v2b_ungated_oanda` (no pid; stopped Aug 11–12)
- Local↔owned positions: **all ok** (no foreign bleed)
- LIVE: **NAS100 +2** @ 29335.4 owned by `nas100_hourly_st_pmc_sl50_tp150_runners_2r_10r_oanda`

### Open-book brackets
| Check | Result |
|-------|--------|
| Broker SL/TP on open NAS100 trades | **OK** — SL −50 ×2; TP +300 and +1500 (2R/10R) |
| Local `orders.csv` working rows | **0** → FLAG `OPEN_NO_BRACKET` (local drift; broker has protectives) |
| Containment | shadow `open_without_brackets` ×102 (would freeze entries only) |

### Broker orphans (pending=19)
| Class | Count | Notes |
|-------|------:|-------|
| Trade-linked SL/TP | 4 | Keep — covers open NAS100 |
| US30 orphan entry LIMIT (+onFill 50/150–1500) | 11 | Flat US30 — **cancel candidates** |
| NAS100 entry LIMIT @ fill price (+onFill 50/150) | 3 | While already +2 — add-on risk |
| NAS100 bare STOP qty=3 @ 29672.5 | 1 | Stray |
| **Entry-style orphans total** | **15** | Regrown after 2026-08-18 mass-cancel of 53 |

### Containment “prevented” orphans (shadow — detect only)
`POTIONS_OANDA_CONTAINMENT=shadow`: **would-cancel / would-freeze logged, not executed**.

| Demo | Digest highlights |
|------|-------------------|
| `us30_monday_or_m3_s3_r2_half_oanda` | `orphan_protective` **369** |
| `us30_…_3r_oanda` | `orphan_protective` 141 |
| `nas100_…_3r_oanda` | `orphan_protective` 115 |
| `nas100_v2b_ungated_oanda` | `orphan_protective` 105; `stop_only` 13 |
| `us30_…_runners` | `orphan_protective` 63 |
| `nas100_…_runners` | `open_without_brackets` 102; `orphan_protective` 39 |
| `spx500_v2b_ungated_oanda` | `stop_only` 26; `orphan_protective` 2 |
| EURUSD ST+PMC | prior `stream_stale` 34 |

Reconnect paths also log `shadow_would_cancel_orphan_protectives` + `stream_reconciled_ok`
(USDJPY MonOR / Asia / US30 MonOR) — intent only while shadow.

### Local flat demos with resting entry orders
`nas100_…_3r` rest=3; `nas100_v2b` rest=1; `us30_…_3r` rest=5; `us30_…_runners` rest=6 —
repeatedly flagged `orphan_protective` in shadow.

### Verdict
Ownership OK; open NAS100 runners **broker brackets adherent**.
**Main risk:** 15 live broker orphan entry LIMITs/STOP (esp. US30 + NAS100 add-ons).
Containment is **watching, not cancelling**. Ops options (ask first): mass-cancel orphans again,
or set `POTIONS_OANDA_CONTAINMENT=live` for cancel-on-detect.


## 2026-08-19 — containment FP fix + cross-book gate

- Classifier no longer treats intentional entry arms as `orphan_protective` (`armed_entry`).
- `cross_book_entry` when flat+entries while account holds focus instrument (shadow detect).
- Always-on broker gate suppresses 3r/v2b re-arms while NAS100 open.
- Cancelled 1719/1756/1758/1760 and restart re-arm 1767. Containment stays shadow.

## 2026-08-19 — root cause narrative (orphans + false positives)

### Where the orphans came from

Shared **practice** account (`101-002-39860312-001`) feeds many `*_oanda` demos.
Each strategy only mirrors **its own** tag, so books that are locally flat still
see a quiet account and **re-arm** entries while another book already holds the
instrument.

| OANDA id | Source | Why it was hazardous |
|---|---|---|
| **1719** | `nas100_v2b_ungated_oanda` entry STOP @29672.5 (13:45Z OCO arm) | Still working while runners held NAS100 +2 |
| **1756/1758/1760** | `nas100_…_3r_oanda` hourly LIMIT re-arms @29335.4 (15/16/17Z) | Same price as open trades 1737/1740; duplicate-entry risk |
| **1767** | 3r re-arm on restart (18:00Z bar, pre-gate process) | Cancelled after new gate landed |

Valid non-orphans that were **mis-labeled** by containment: 11× US30 ST+PMC
resting entry LIMITs (intentional arms) + trade-linked NAS100 SL/TP on runners.

### Classifier false positive

`_STOP_ROLES` included **`entry`**, so flat + working entry → `orphan_protective`.
Fix: intentional entry → `armed_entry` (ok); true SL/TP → orphan; flat+entries
while account qty ≠ 0 → `cross_book_entry` (shadow detect). Always-on broker
gate: `cross_book_instrument_open`. Containment remains **shadow**.

Artifacts: `ORPHAN_4_CANCEL.md`, `CHANGE_LOG` 2026-08-19, Platform §6.


## 2026-11-10 — NAS clean-break: no broker stop before trail arms (fixed)

The Nov 10 trade followed the rules. Live lost −$5,185 against −$4,957 in the replay. The review found that up to 30 lots rested with no OANDA stop until the trail armed. A daemon or stream outage would have left the book unprotected.

Fix: `pyramid_safety_stop` puts a reduce-only stop at the OR low, sent to OANDA with `positionFill REDUCE_ONLY`. The A/B was neutral (N/S 6.18 → 6.17). Deployed 16:14 NY via `demo-restart`.

The reconciler's false MISMATCH (intrabar stop fill against the bar-start stamp) is fixed with a 4-minute window for clean-break.


## 2026-11-15 — Weekend adherence (since 2026-11-11)

| Status | Detail |
|---|---|
| NAS FUZZY | Nov 12 entry + failed_clean_close; safety stop @ OR low accepted by OANDA with `positionFill=REDUCE_ONLY`, cancelled on exit |
| Asia MISMATCH | Nov 12 same-bar stop-and-reverse (oco_then_reverse); live short after wide_stop; mid-OHLC replay misses reverse — same class as Oct 1 |
| Monday MATCH | Nov 10 entry → Nov 11 target; no new entry in window |

## 2026-12-18 - US30 fib70 first-start warm-up parser (fixed)

The first account-002 start stopped before stream open or order creation when
an OANDA M15 timestamp with nine fractional digits reached a direct
`datetime.fromisoformat` call. The broker was flat and no order was routed.
The production plugin now reuses the repository's nanosecond-safe parser; a
regression test covers the exact timestamp shape.

The first successful 24-day seed also exposed an incomplete hourly MA150
warm-up. The daemon now fetches 45 days, requires non-null MA150 before stream
operation, and fails closed otherwise. Flat `demo-restart` moved PID
`1160713 -> 1161623`; the final seed has 3,005 completed M15 bars, MA50
`48918.924`, MA150 `49885.589`, `done_week=true`, stream HTTP 200, and a clean
singleton audit.


## 2026-12-22 — host reboot left OANDA daemons down

The host shut down at 11:40 ET and booted at 11:41 ET (kernel 5.15.0-208). All five routing daemons died with the reboot and were not auto-started. Noon adherence at 12:00 ET reported stale heartbeats (~22–25 min) and then crashed before the live-vs-plugin tape was written.

At 12:16 ET the books were broker-flat with zero pending orders. `demo-restart` could not relaunch because no runner or held lock remained, so each book was started with its `--daemon` command and absolute `--oanda-config`. PIDs: NAS100 clean-break 463390→37833, USDJPY Asia 464602→37907, USDJPY Monday OR 464056→38003, NAS100 normal-width 466641→38104, US30 fib70 1161623→38174. Singleton audit clean, streams HTTP 200, pid registry synced.

A second start blocker was the MTF research import `from live.hp_catalog` inside `live/mtf_entry/patterns.py`, which broke `python3 -m potions.live.cli` under the standard PYTHONPATH. The import is now relative.

## 2026-12-25 — Christmas Eve early halt left same-day books open

Learning: on Christmas Eve, close at 13:00 America/New_York, or do not trade at all.

NAS100 normal-width entered 24 Dec 09:51 ET. Index CFD bars stopped at 13:13 ET after the early halt, so the ordinary 15:59 bar-driven flatten never ran and the long 3 carried overnight. US30 fib70 and USDJPY Monday OR hold through Thursday by weekly rule; Christmas Day then halted the market. The 25 Dec practice flatten was rejected `MARKET_HALTED`. Protectives were restored. Full note: `live/demo/LEARNINGS.md`. No daemon restart or config change.
