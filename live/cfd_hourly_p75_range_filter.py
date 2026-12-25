"""Hourly P75 keep-filter on the three-filter Asia book and CFD range books.

Research only. Frozen Engine campaign tapes. January + roll50 + short ADX>=25
stay on the Asia book. Overlay asks whether at least one causal hourly P75
candle lifts win rate or payoff.

  python -m live.cfd_hourly_p75_range_filter --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .intraday_condition_profile import DEFAULT_BOOKS, ensure_tf_bars, load_campaigns
from .mtf_entry.p75 import P75Book
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .usdjpy_asia_range_p75_candle_filter import _asia_session, _p75_flags

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "cfd_hourly_p75_range_filter"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
DSR_ID = "TRL-CFD-HOURLY-P75-RANGE-20261225"
NY = "America/New_York"
SEED = 20261225
N_NULL = 999
REFRESH_YEAR = 2021
JPY_USD = 110.0

A1_CAMPAIGNS = (
    REPO / "live/state/regime_atlas_engine_validation/states/regime_atlas_asia_a1/campaigns.csv"
)

BOOKS = (
    {
        "key": "usdjpy_asia_a1",
        "label": "USDJPY Asia-range S_3_1_3 January + roll50 + short ADX>=25",
        "symbol": "USDJPY",
        "family": "asia_range",
        "source": "a1",
        "quote": "USD",
    },
    {
        "key": "eurusd_monday_or",
        "label": "EURUSD Monday OR M1_S2_R2",
        "symbol": "EURUSD",
        "family": "monday_or",
        "source": "fills",
        "fills_key": "eurusd_monday_or",
    },
    {
        "key": "usdjpy_monday_or",
        "label": "USDJPY Monday OR M2_S3_R1 skip Aug/Sep",
        "symbol": "USDJPY",
        "family": "monday_or",
        "source": "fills",
        "fills_key": "usdjpy_monday_or",
    },
    {
        "key": "us30_monday_or",
        "label": "US30 Monday OR M3_S3_R2",
        "symbol": "US30",
        "family": "monday_or",
        "source": "fills",
        "fills_key": "us30_monday_or",
    },
    {
        "key": "eurusd_v2b_ungated",
        "label": "EURUSD NY v2b ungated S_1_1_1",
        "symbol": "EURUSD",
        "family": "v2b_ny",
        "source": "units",
        "units": REPO
        / "live/state/eurusd_v2b_ungated_S_1_1_1/states/eurusd_v2b_oco_S_1_1_1/unit_trades.csv",
        "quote": "USD",
        "range_start": time(9, 30),
        "range_end": time(9, 45),
    },
    {
        "key": "nas100_v2b_london",
        "label": "NAS100 London v2b ungated S_1_1_3",
        "symbol": "NAS100",
        "family": "v2b_london",
        "source": "units",
        "units": REPO
        / "live/state/fx_v2b_london_ungated/states/nas100_v2b_london_S_1_1_3/unit_trades.csv",
        "quote": "USD",
        "range_start": time(3, 0),
        "range_end": time(3, 15),
    },
    {
        "key": "us30_london_prior_opposed",
        "label": "US30 London prior-opposed S_1_1_3",
        "symbol": "US30",
        "family": "v2b_london",
        "source": "units",
        "units": REPO
        / "live/state/fx_v2b_london_prior_opposed/states/us30_v2b_london_prior_opposed_S_1_1_3/unit_trades.csv",
        "quote": "USD",
        "range_start": time(3, 0),
        "range_end": time(3, 15),
    },
)


def _mark_dsr(status: str) -> None:
    if not DSR.exists():
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def _append_dsr() -> None:
    if DSR.exists() and DSR_ID in DSR.read_text(encoding="utf-8"):
        return
    ts = datetime.now(timezone.utc).isoformat()
    row = (
        '%s,%s,cfd_hourly_p75_range_filter,MULTI,'
        '"On the USDJPY Asia three-filter book and CFD non-P75 range books, keeping campaigns with at least one causal hourly P75 candle lifts win rate or payoff",'
        "peek_pending\n"
    ) % (DSR_ID, ts)
    with DSR.open("a", encoding="utf-8") as fh:
        fh.write(row)


def _hourly_p75(symbol: str) -> pd.DataFrame:
    raw = ensure_tf_bars(symbol, "1h")
    frame = raw.copy()
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
    frame = frame.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    frame = _p75_flags(frame)
    frame["ts_ny"] = frame["ts"].dt.tz_convert(NY)
    frame["complete_ny"] = frame["ts_ny"] + pd.Timedelta(hours=1)
    frame["asia_session"] = _asia_session(frame["ts"], 60)
    return frame


def _campaigns_from_units(path: Path, quote: str) -> pd.DataFrame:
    raw = pd.read_csv(path)
    raw["entry_ts"] = pd.to_datetime(raw["entry_ts"], utc=True).dt.tz_convert(NY)
    raw["exit_ts"] = pd.to_datetime(raw["exit_ts"], utc=True).dt.tz_convert(NY)
    raw["net_usd"] = pd.to_numeric(raw["net_usd"], errors="coerce")
    if quote == "JPY":
        raw["net_usd"] = raw["net_usd"] / JPY_USD
    camp = (
        raw.groupby("trade_id", sort=False)
        .agg(
            entry_ts=("entry_ts", "min"),
            exit_ts=("exit_ts", "max"),
            net_usd=("net_usd", "sum"),
            direction=("direction", "first"),
        )
        .reset_index()
    )
    return camp.sort_values(["entry_ts", "trade_id"]).reset_index(drop=True)


def _load_book_campaigns(spec: Dict) -> pd.DataFrame:
    if spec["source"] == "a1":
        camp = pd.read_csv(A1_CAMPAIGNS)
        camp["entry_ts"] = pd.to_datetime(camp["entry_ts"], utc=True).dt.tz_convert(NY)
        camp["exit_ts"] = pd.to_datetime(camp["exit_ts"], utc=True).dt.tz_convert(NY)
        camp["net_usd"] = pd.to_numeric(camp["net_usd"], errors="coerce")
        camp["direction"] = camp["direction"].astype(str)
    elif spec["source"] == "units":
        camp = _campaigns_from_units(Path(spec["units"]), spec.get("quote", "USD"))
    else:
        book = next(b for b in DEFAULT_BOOKS if b.key == spec["fills_key"])
        camp = load_campaigns(book)
        camp["direction"] = camp["side"].str.title()
    camp["session"] = camp["entry_ts"].dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    if spec["family"] == "monday_or":
        camp["range_day"] = camp["session"] - pd.to_timedelta(camp["session"].dt.weekday, unit="D")
    else:
        camp["range_day"] = camp["session"]
    camp["year"] = camp["session"].dt.year
    camp["month"] = camp["session"].dt.month
    camp["win"] = camp["net_usd"] > 0
    return camp.sort_values(["entry_ts", "trade_id"]).reset_index(drop=True)


def _metrics(camp: pd.DataFrame) -> Dict[str, float]:
    if camp.empty:
        return {
            "n": 0,
            "wins": 0,
            "wr": 0.0,
            "payoff": 0.0,
            "expectancy": 0.0,
            "net_usd": 0.0,
            "stress_dd_usd": 0.0,
            "ns": 0.0,
            "refresh_n": 0,
            "refresh_wr": 0.0,
            "refresh_payoff": 0.0,
            "refresh_net_usd": 0.0,
            "refresh_ns": 0.0,
        }
    wins = camp.loc[camp["win"], "net_usd"]
    losses = camp.loc[~camp["win"], "net_usd"]
    avg_win = float(wins.mean()) if len(wins) else 0.0
    avg_loss = float(losses.mean()) if len(losses) else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_loss else 0.0
    ordered = camp.sort_values(["exit_ts", "trade_id"])
    equity = ordered["net_usd"].cumsum()
    dd = float((equity - equity.cummax()).min()) if len(equity) else 0.0
    net = float(camp["net_usd"].sum())
    refresh = camp[camp["year"] > REFRESH_YEAR]
    if refresh.empty:
        r_wr = r_pay = r_net = r_ns = 0.0
        r_n = 0
    else:
        r_wins = refresh.loc[refresh["win"], "net_usd"]
        r_losses = refresh.loc[~refresh["win"], "net_usd"]
        r_avg_win = float(r_wins.mean()) if len(r_wins) else 0.0
        r_avg_loss = float(r_losses.mean()) if len(r_losses) else 0.0
        r_pay = (r_avg_win / abs(r_avg_loss)) if r_avg_loss else 0.0
        r_ord = refresh.sort_values(["exit_ts", "trade_id"])
        r_eq = r_ord["net_usd"].cumsum()
        r_dd = float((r_eq - r_eq.cummax()).min())
        r_net = float(refresh["net_usd"].sum())
        r_ns = (r_net / abs(r_dd)) if r_dd else 0.0
        r_wr = float(refresh["win"].mean())
        r_n = int(len(refresh))
    return {
        "n": int(len(camp)),
        "wins": int(camp["win"].sum()),
        "wr": float(camp["win"].mean()),
        "payoff": payoff,
        "expectancy": float(camp["net_usd"].mean()),
        "net_usd": net,
        "stress_dd_usd": dd,
        "ns": (net / abs(dd)) if dd else 0.0,
        "refresh_n": r_n,
        "refresh_wr": r_wr,
        "refresh_payoff": r_pay,
        "refresh_net_usd": r_net,
        "refresh_ns": r_ns,
    }


def _tag_asia(camp: pd.DataFrame, hourly: pd.DataFrame) -> pd.DataFrame:
    asia = hourly.loc[hourly["asia_session"].notna(), ["asia_session", "p75"]].copy()
    asia["session"] = pd.to_datetime(asia["asia_session"]).dt.normalize()
    counts = asia.groupby("session", as_index=False).agg(hourly_p75_n=("p75", "sum"), hourly_bars=("p75", "size"))
    out = camp.merge(counts, on="session", how="left")
    out["hourly_p75_n"] = out["hourly_p75_n"].fillna(0).astype(int)
    out["hourly_bars"] = out["hourly_bars"].fillna(0).astype(int)
    out["lookback_p75_n"] = out["hourly_p75_n"]
    out["pre_range_p75"] = out["hourly_p75_n"] >= 1
    return out


def _tag_monday(camp: pd.DataFrame, hourly: pd.DataFrame) -> pd.DataFrame:
    local = hourly["ts_ny"]
    monday = local.dt.tz_localize(None).dt.normalize()
    mask = (local.dt.weekday == 0) & (hourly["complete_ny"] <= (monday.dt.tz_localize(NY) + pd.Timedelta(days=1)))
    day = hourly.loc[mask, ["p75"]].copy()
    day["range_day"] = monday.loc[mask]
    counts = day.groupby("range_day", as_index=False).agg(hourly_p75_n=("p75", "sum"), hourly_bars=("p75", "size"))
    out = camp.merge(counts, on="range_day", how="left")
    out["hourly_p75_n"] = out["hourly_p75_n"].fillna(0).astype(int)
    out["hourly_bars"] = out["hourly_bars"].fillna(0).astype(int)
    out["lookback_p75_n"] = out["hourly_p75_n"]
    out["pre_range_p75"] = out["hourly_p75_n"] >= 1
    return out


def _tag_short_or(camp: pd.DataFrame, hourly: pd.DataFrame, range_end: time) -> pd.DataFrame:
    rows = []
    hourly = hourly.sort_values("complete_ny")
    completes = hourly["complete_ny"]
    p75 = hourly["p75"].to_numpy()
    starts = hourly["ts_ny"]
    for rec in camp.itertuples(index=False):
        end = pd.Timestamp(datetime.combine(pd.Timestamp(rec.session).date(), range_end), tz=NY)
        known = completes <= end
        if not bool(known.any()):
            rows.append({"trade_id": rec.trade_id, "hourly_p75_n": 0, "hourly_bars": 0, "lookback_p75_n": 0, "pre_range_p75": False})
            continue
        last_idx = int(np.flatnonzero(known.to_numpy())[-1])
        lookback = (completes > (end - pd.Timedelta(hours=8))) & known
        # 15m OR cannot contain a completed hourly bar; count remains diagnostic.
        in_range = (starts >= (end - pd.Timedelta(minutes=15))) & (completes <= end)
        rows.append(
            {
                "trade_id": rec.trade_id,
                "hourly_p75_n": int(p75[in_range.to_numpy()].sum()) if bool(in_range.any()) else 0,
                "hourly_bars": int(in_range.sum()),
                "lookback_p75_n": int(p75[lookback.to_numpy()].sum()) if bool(lookback.any()) else 0,
                "pre_range_p75": bool(p75[last_idx]),
            }
        )
    tagged = pd.DataFrame(rows)
    return camp.merge(tagged, on="trade_id", how="left")


def _keep_mask(camp: pd.DataFrame, family: str, name: str) -> pd.Series:
    if name == "baseline":
        return pd.Series(True, index=camp.index)
    if name == "hourly_ge1":
        if family in {"asia_range", "monday_or"}:
            return camp["hourly_p75_n"] >= 1
        return camp["pre_range_p75"].astype(bool)
    if name == "lookback_ge1":
        return camp["lookback_p75_n"] >= 1
    raise KeyError(name)


def _nulls(camp: pd.DataFrame, keep: pd.Series, observed_delta_wr: float) -> Dict[str, float]:
    sessions = camp["session"]
    uniq = pd.Index(sorted(sessions.unique()))
    session_keep = pd.DataFrame({"session": sessions, "keep": keep.to_numpy()}).groupby("session")["keep"].max()
    flags = np.array([bool(session_keep.get(day, False)) for day in uniq])
    day_index = {day: i for i, day in enumerate(uniq)}
    idx = sessions.map(day_index).to_numpy()
    ym = camp["session"].dt.strftime("%Y-%m").to_numpy()
    base = _metrics(camp)
    rng = np.random.default_rng(SEED)
    shift_beat = 0
    for _ in range(N_NULL):
        rolled = np.roll(flags, int(rng.integers(1, max(len(uniq), 2))))
        met = _metrics(camp.loc[rolled[idx]])
        if (met["wr"] - base["wr"]) >= observed_delta_wr:
            shift_beat += 1
    matched_beat = 0
    groups = []
    for key in sorted(set(ym)):
        ids = np.flatnonzero(ym == key)
        groups.append((ids, int(keep.to_numpy()[ids].sum())))
    keep_arr = keep.to_numpy()
    for _ in range(N_NULL):
        mask = np.zeros(len(camp), dtype=bool)
        for ids, n_keep in groups:
            if n_keep:
                mask[rng.choice(ids, n_keep, replace=False)] = True
        met = _metrics(camp.loc[mask])
        if (met["wr"] - base["wr"]) >= observed_delta_wr:
            matched_beat += 1
    return {
        "n_null": N_NULL,
        "observed_delta_wr": float(observed_delta_wr),
        "shift_p": (shift_beat + 1) / (N_NULL + 1),
        "matched_p": (matched_beat + 1) / (N_NULL + 1),
        "keep_n": int(keep_arr.sum()),
    }


def _fmt_money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return "%s$%s" % (sign, format(abs(value), ",.0f"))


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    _append_dsr()
    rid = begin_run(
        run_class="ha",
        variant_slug="cfd_hourly_p75_range_filter",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR_ID,
        notes="Hourly P75 keep-filter on Asia three-filter book and CFD range books",
    )
    try:
        hourly_cache: Dict[str, pd.DataFrame] = {}
        board_rows = []
        null_rows = []
        campaign_frames = []
        for spec in BOOKS:
            print("book %s" % spec["key"], flush=True)
            if spec["symbol"] not in hourly_cache:
                print("  hourly P75 %s" % spec["symbol"], flush=True)
                hourly_cache[spec["symbol"]] = _hourly_p75(spec["symbol"])
            hourly = hourly_cache[spec["symbol"]]
            camp = _load_book_campaigns(spec)
            if spec["family"] == "asia_range":
                camp = _tag_asia(camp, hourly)
            elif spec["family"] == "monday_or":
                camp = _tag_monday(camp, hourly)
            else:
                camp = _tag_short_or(camp, hourly, spec["range_end"])
            camp["book"] = spec["key"]
            campaign_frames.append(camp)
            base = _metrics(camp)
            for name in ("baseline", "hourly_ge1", "lookback_ge1"):
                keep = _keep_mask(camp, spec["family"], name)
                met = _metrics(camp.loc[keep])
                lift = bool(
                    name != "baseline"
                    and met["n"] > 0
                    and (met["wr"] > base["wr"] or met["payoff"] > base["payoff"])
                )
                row = {
                    "book": spec["key"],
                    "label": spec["label"],
                    "filter": name,
                    "keep_frac": (met["n"] / base["n"]) if base["n"] else 0.0,
                    "lift": lift,
                    **met,
                }
                board_rows.append(row)
                if name != "baseline":
                    nulls = _nulls(camp, keep, met["wr"] - base["wr"])
                    nulls.update({"book": spec["key"], "filter": name})
                    null_rows.append(nulls)
                print(
                    "  %s n=%d wr=%.3f payoff=%.3f net=%.0f lift=%s"
                    % (name, met["n"], met["wr"], met["payoff"], met["net_usd"], lift),
                    flush=True,
                )
        board = pd.DataFrame(board_rows)
        board.to_csv(HUB / "board.csv", index=False)
        pd.DataFrame(null_rows).to_csv(HUB / "nulls.csv", index=False)
        pd.concat(campaign_frames, ignore_index=True).to_csv(HUB / "campaigns.csv", index=False)

        lines = [
            "# CFD hourly P75 range filter",
            "",
            "Research only. Frozen Engine campaign tapes.",
            "Asia book keeps January skip, roll50 WR40/PF1, and shorts only when D-1 ADX >= 25.",
            "Primary keep: at least one causal hourly P75 candle in the range window, or the last completed hourly bar before a 15-minute OR.",
            "Lift rule: kept set non-empty, and win rate or payoff strictly beats that book's baseline.",
            "Payoff = mean win / abs(mean loss). Refresh: years after 2021.",
            "DSR `%s`. Ledger `%s`." % (DSR_ID, rid),
            "",
            "| Book | Filter | N | Keep | WR | Payoff | Expectancy | Net | Closed N/S | Refresh WR | Refresh payoff | Lift |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for rec in board.itertuples(index=False):
            lines.append(
                "| %s | %s | %d | %.1f%% | %.1f%% | %.2f | %s | %s | %.2f | %.1f%% | %.2f | %s |"
                % (
                    rec.book,
                    rec.filter,
                    rec.n,
                    100.0 * rec.keep_frac,
                    100.0 * rec.wr,
                    rec.payoff,
                    _fmt_money(rec.expectancy),
                    _fmt_money(rec.net_usd),
                    rec.ns,
                    100.0 * rec.refresh_wr,
                    rec.refresh_payoff,
                    "baseline" if rec.filter == "baseline" else ("yes" if rec.lift else "no"),
                )
            )
        lifted = board[(board["filter"] != "baseline") & (board["lift"])]
        lines.extend(["", "## Stance", ""])
        lines.append("- January exclusion: retain.")
        lines.append("- Roll50 WR/PF: retain.")
        lines.append("- Shorts restricted to D-1 ADX >= 25: retain as the three-filter Asia baseline.")
        if lifted.empty:
            lines.append("- Hourly P75 keep-filter: reject. No book lifted win rate or payoff on a non-empty keep set.")
            stance = "REJECT hourly P75 overlay; retain three Asia filters"
        else:
            lines.append("- Hourly P75 keep-filter lifted win rate or payoff on: %s." % ", ".join(sorted(set(lifted["book"] + "/" + lifted["filter"]))))
            lines.append("- Treat any lift as a research candidate only. Net, closed N/S, refresh, and nulls decide whether it is usable.")
            stance = "RESEARCH CANDIDATE on lifted books; retain three Asia filters"
        lines.append("- Stance: **%s**." % stance)
        summary = "\n".join(lines) + "\n"
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
        (HUB / "EMAIL.txt").write_text(summary, encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"complete": True, "dsr_trial_id": DSR_ID, "stance": stance}, indent=2) + "\n",
            encoding="utf-8",
        )
        a1 = board[(board["book"] == "usdjpy_asia_a1") & (board["filter"] == "baseline")].iloc[0]
        complete_run(
            rid,
            net_usd=float(a1["net_usd"]),
            stress_dd_usd=float(a1["stress_dd_usd"]),
            ns=float(a1["ns"]),
            trades=int(a1["n"]),
            notes=stance,
        )
        _mark_dsr("peek_complete")
        if email:
            send_email(subject="potions: CFD hourly P75 range filter complete", body=summary)
        return {"stance": stance, "hub": str(HUB)}
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        _mark_dsr("peek_failed")
        if email:
            send_email(
                subject="potions: CFD hourly P75 range filter crashed",
                body="Hub: %s\n%s\n%s" % (HUB, exc, traceback.format_exc()),
            )
        raise


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    run(email=args.email)


if __name__ == "__main__":
    main()
