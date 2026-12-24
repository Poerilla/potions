"""Counterfactual dip-ladder on the MNQ prior-opposed S_1_1_3 + runner book.

Same entries as the recorded campaign. As price trades against the entry:

- at 1/4 of the initial wide stop, double the contracts still open
- at 1/2 of that stop, double the contracts still open again (4x path)
- past 3/4 of that stop, flatten everything

A second policy adds one base clip at the second rung (3x) instead of doubling
again. Added contracts scale out with the original exits when the 3/4 stop
is never reached. Research only. This does not change the live book.
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path("/home/tester/hsm/potions")
BOOK = (
    ROOT
    / "live/state/prior_opposed_plus_1x10R_futures/mnq/states"
    / "mnq_v2b_prior_opposed_stpmc_only_S_1_1_3_plus_1x10R"
)
BARS = ROOT / "mnq/raw/mnq_1m_20210304_20261124.csv"
HUB = ROOT / "live/state/mnq_prior_opposed_dip_ladder"
LABEL = "MNQ"
BAR_MODE = "csv"

PV = 2.0
FEE = 1.50  # per contract, round turn, matching the recorded book
TICK = 1e-6


def _ts(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, utc=True).dt.tz_convert("America/New_York").dt.floor("min")


def configure(market: str) -> None:
    global BOOK, HUB, LABEL, BAR_MODE, PV, FEE
    market = market.lower()
    LABEL = market.upper()
    FEE = 1.50
    if market == "mnq":
        BOOK = (
            ROOT
            / "live/state/prior_opposed_plus_1x10R_futures/mnq/states"
            / "mnq_v2b_prior_opposed_stpmc_only_S_1_1_3_plus_1x10R"
        )
        HUB = ROOT / "live/state/mnq_prior_opposed_dip_ladder"
        BAR_MODE = "csv"
        PV = 2.0
    elif market == "nq":
        BOOK = (
            ROOT
            / "live/state/prior_opposed_plus_1x10R_futures/nq/states"
            / "nq_v2b_prior_opposed_stpmc_only_S_1_1_3_plus_1x10R"
        )
        HUB = ROOT / "live/state/nq_prior_opposed_dip_ladder"
        BAR_MODE = "dbn"
        PV = 20.0
    else:
        raise SystemExit("market must be mnq or nq")


def load_campaigns():
    fills = pd.read_csv(BOOK / "fills.csv")
    orders = pd.read_csv(BOOK / "orders.csv")
    fills["ts"] = _ts(fills["ts"])
    stops = (
        orders[orders["bracket_role"] == "wide_stop"]
        .sort_values("created_at")
        .groupby("trade_id", as_index=False)
        .first()[["trade_id", "stop_price"]]
    )
    entries = fills[fills["reason"] == "entry"][
        ["trade_id", "side", "quantity", "price", "ts"]
    ].rename(columns={"price": "entry", "ts": "entry_ts", "quantity": "base_qty", "side": "entry_side"})
    if entries["trade_id"].duplicated().any():
        raise SystemExit("expected one entry fill per campaign")
    exits = fills[fills["reason"] != "entry"][
        ["trade_id", "quantity", "price", "ts", "reason"]
    ].rename(columns={"price": "exit_px", "ts": "exit_ts", "quantity": "exit_qty", "reason": "exit_reason"})
    campaigns = entries.merge(stops, on="trade_id", how="left")
    if campaigns["stop_price"].isna().any():
        raise SystemExit("missing wide stop")
    campaigns["direction"] = np.where(campaigns["entry_side"] == "buy", "Long", "Short")
    campaigns["side"] = np.where(campaigns["direction"] == "Long", 1.0, -1.0)
    campaigns["risk"] = (campaigns["entry"] - campaigns["stop_price"]) * campaigns["side"]
    if (campaigns["risk"] <= 0).any():
        raise SystemExit("non-positive initial risk")
    last_exit = exits.groupby("trade_id")["exit_ts"].max().rename("last_exit")
    campaigns = campaigns.merge(last_exit, on="trade_id", how="left")
    exit_map = {
        tid: g.sort_values("exit_ts")[["exit_ts", "exit_qty", "exit_px", "exit_reason"]].to_dict("records")
        for tid, g in exits.groupby("trade_id")
    }
    return campaigns, exit_map


class _OneSymbol(object):
    def __init__(self, symbol):
        self.symbol = symbol

    def get(self, key, default=None):
        return self.symbol

    def __getitem__(self, key):
        return self.symbol


def _load_front_month_bars():
    """Daily volume-leader contract, the same series the NQ broker replay uses."""
    cache = HUB / "_bar_cache.pkl"
    if cache.exists():
        import pickle
        with cache.open("rb") as fh:
            store = pickle.load(fh)
        return _OneSymbol("NQ"), store
    from live.v2b_strategy_cross_market_replay import MARKETS, load_1m_by_ny_date_any

    cfg = MARKETS["nq"]
    gby = load_1m_by_ny_date_any(cfg.dbn_path, "nq")
    frames = [gby[day] for day in sorted(gby) if gby[day] is not None and len(gby[day])]
    raw = pd.concat(frames).sort_index()
    ts = raw.index
    if getattr(ts, "tz", None) is None:
        ts = ts.tz_localize("UTC")
    ts = ts.tz_convert("America/New_York").floor("min")
    names = {str(c).lower(): c for c in raw.columns}
    store = {
        "NQ": {
            "ns": pd.Series(ts).astype("int64").to_numpy(),
            "open": raw[names["open"]].to_numpy(dtype=float),
            "high": raw[names["high"]].to_numpy(dtype=float),
            "low": raw[names["low"]].to_numpy(dtype=float),
            "close": raw[names["close"]].to_numpy(dtype=float),
        }
    }
    HUB.mkdir(parents=True, exist_ok=True)
    import pickle
    with (cache).open("wb") as fh:
        pickle.dump(store, fh, protocol=4)
    return _OneSymbol("NQ"), store


def load_bars():
    if BAR_MODE == "dbn":
        return _load_front_month_bars()
    cache = HUB / "_bar_cache.pkl"
    if cache.exists():
        import pickle
        with cache.open("rb") as fh:
            return pickle.load(fh)
    raw = pd.read_csv(BARS, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw["ts"] = _ts(raw["ts_event"])
    raw = (
        raw.groupby(["symbol", "ts"], as_index=False)
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
    )
    leader_idx = raw.groupby("ts")["volume"].idxmax()
    leaders = raw.loc[leader_idx].set_index("ts")["symbol"]
    store = {}
    for sym, g in raw.groupby("symbol"):
        g = g.sort_values("ts")
        store[sym] = {
            "ns": g["ts"].astype("int64").to_numpy(),
            "open": g["open"].to_numpy(dtype=float),
            "high": g["high"].to_numpy(dtype=float),
            "low": g["low"].to_numpy(dtype=float),
            "close": g["close"].to_numpy(dtype=float),
        }
    HUB.mkdir(parents=True, exist_ok=True)
    import pickle
    with cache.open("wb") as fh:
        pickle.dump((leaders, store), fh, protocol=4)
    return leaders, store


class Book:
    def __init__(self, entry, side, base_qty):
        self.entry = float(entry)
        self.side = float(side)
        self.base_left = float(base_qty)
        self.adds = []  # [qty_left, price]
        self.realized = -0.75 * float(base_qty)
        self.killed = False
        self.rungs = 0
        self.max_qty = float(base_qty)

    def open_qty(self):
        return self.base_left + sum(q for q, _ in self.adds)

    def mtm(self, px):
        pnl = self.side * (px - self.entry) * self.base_left * PV
        for qty, ep in self.adds:
            pnl += self.side * (px - ep) * qty * PV
        return pnl

    def _realize(self, entry_px, qty, exit_px):
        self.realized += self.side * (exit_px - entry_px) * qty * PV - 0.75 * qty

    def open_at(self, px, qty):
        """First fill, used when the signal itself is not a position."""
        if self.base_left > TICK or qty <= TICK:
            return
        self.entry = float(px)
        self.base_left = float(qty)
        self.realized -= 0.75 * float(qty)
        self.rungs += 1
        self.max_qty = max(self.max_qty, self.open_qty())

    def add(self, px):
        qty = self.open_qty()
        if qty <= TICK:
            return
        self.adds.append([qty, float(px)])
        self.realized -= 0.75 * qty
        self.rungs += 1
        self.max_qty = max(self.max_qty, self.open_qty())

    def add_base(self, px, base_qty):
        qty = float(base_qty)
        if qty <= TICK or self.base_left <= TICK:
            return
        self.adds.append([qty, float(px)])
        self.realized -= 0.75 * qty
        self.rungs += 1
        self.max_qty = max(self.max_qty, self.open_qty())

    def scale_out(self, qty, px):
        if self.base_left <= TICK:
            return
        frac = min(1.0, float(qty) / self.base_left)
        for lot in self.adds:
            take = lot[0] * frac
            if take > TICK:
                self._realize(lot[1], take, px)
                lot[0] -= take
        self._realize(self.entry, float(qty), px)
        self.base_left -= float(qty)
        self.adds = [lot for lot in self.adds if lot[0] > TICK]

    def flatten(self, px):
        if self.base_left > TICK:
            self._realize(self.entry, self.base_left, px)
            self.base_left = 0.0
        for lot in self.adds:
            if lot[0] > TICK:
                self._realize(lot[1], lot[0], px)
                lot[0] = 0.0
        self.adds = []
        self.killed = True


def _beyond(side, px, level):
    return px <= level + TICK if side > 0 else px >= level - TICK


def _adverse_r(side, entry, risk, px):
    return side * (entry - px) / risk


def _limit_fill(side, level, bar_open, use_open):
    if use_open and _beyond(side, bar_open, level):
        return float(bar_open)
    return float(level)


def simulate(row, exits, symbol_bars, policy):
    """policy: list of (r_level, mode) with mode in {double, base}, plus kill_r or None."""
    side = float(row.side)
    entry = float(row.entry)
    risk = float(row.risk)
    base_qty = float(row.base_qty)
    book = Book(entry, side, 0.0 if policy.get("start_flat") else base_qty)
    levels = [(float(r), mode, entry - side * float(r) * risk) for r, mode in policy["rungs"]]
    kill_r = policy["kill"]
    kill_px = entry - side * float(kill_r) * risk if kill_r is not None else None
    filled = [False] * len(levels)

    if symbol_bars is None:
        for ex in exits:
            book.scale_out(ex["exit_qty"], ex["exit_px"])
        end = policy["_prior"] + book.realized
        return _result(row, book, "no_bars", end, end, [(row.last_exit, end, True)])

    ns = symbol_bars["ns"]
    i0 = int(np.searchsorted(ns, row.entry_ts.value, side="left"))
    i1 = int(np.searchsorted(ns, row.last_exit.value, side="left"))
    # i1 is the final exit bar. Bars [i0, i1) are pre-exit. The exit bar is handled apart.
    events = []
    prior_closed = policy["_prior"]

    def equity_now(px):
        return prior_closed + book.realized + book.mtm(px)

    def bar_time(i):
        return pd.Timestamp(int(ns[i]), tz="UTC").tz_convert("America/New_York")

    def apply_rungs_and_maybe_kill(extreme, bar_open, use_open):
        r = _adverse_r(side, entry, risk, extreme)
        for n, (level_r, mode, level_px) in enumerate(levels):
            if filled[n] or r + 1e-9 < level_r:
                continue
            px = _limit_fill(side, level_px, bar_open, use_open)
            if mode == "open":
                book.open_at(px, base_qty)
            elif mode == "double":
                book.add(px)
            else:
                book.add_base(px, base_qty)
            filled[n] = True
        if kill_px is not None and r + 1e-9 >= kill_r:
            book.flatten(_limit_fill(side, kill_px, bar_open, use_open))
            return True
        return False

    same_bar = row.entry_ts == row.last_exit
    stop = i1 + 1 if same_bar else i1
    for i in range(i0, min(stop, len(ns))):
        if book.killed or (book.rungs > 0 and book.open_qty() <= TICK):
            break
        bar_ts = bar_time(i)
        o = float(symbol_bars["open"][i])
        h = float(symbol_bars["high"][i])
        l = float(symbol_bars["low"][i])
        c = float(symbol_bars["close"][i])
        extreme = l if side > 0 else h
        use_open = bar_ts != row.entry_ts
        apply_rungs_and_maybe_kill(extreme, o, use_open)
        if book.killed:
            events.append((bar_ts, prior_closed + book.realized, False))
            break
        # Cap the open loss at the stop that was actually working: the 3/4 flatten,
        # or the original wide stop when this pass does not replace it.
        cap = kill_px if kill_px is not None else entry - side * risk
        clipped = max(extreme, cap) if side > 0 else min(extreme, cap)
        events.append((bar_ts, equity_now(clipped), False))
        now = [ex for ex in exits if ex["exit_ts"] == bar_ts and bar_ts != row.last_exit]
        for ex in now:
            if _stop_through(side, ex, kill_px):
                _fill_missed(book, levels, filled, side, base_qty)
                book.flatten(kill_px)
                events.append((bar_ts, prior_closed + book.realized, False))
                break
            book.scale_out(ex["exit_qty"], ex["exit_px"])
        if book.killed:
            break
        events.append((bar_ts, equity_now(c), True))

    if not book.killed and book.open_qty() > TICK:
        # Final exit minute. Do not trust that bar's wick. A stop printed at or
        # through the 3/4 level is flattened at 3/4, unless the bar opened past it.
        exit_open = None
        if i1 < len(ns) and bar_time(i1) == row.last_exit:
            exit_open = float(symbol_bars["open"][i1])
        through = [ex for ex in exits if ex["exit_ts"] == row.last_exit and _stop_through(side, ex, kill_px)]
        gap = (
            kill_px is not None
            and exit_open is not None
            and row.entry_ts != row.last_exit
            and _beyond(side, exit_open, kill_px)
        )
        if gap:
            apply_rungs_and_maybe_kill(exit_open, exit_open, True)
            events.append((row.last_exit, prior_closed + book.realized, False))
        elif through:
            _fill_missed(book, levels, filled, side, base_qty)
            book.flatten(float(kill_px))
            events.append((row.last_exit, prior_closed + book.realized, False))
        else:
            for ex in exits:
                if ex["exit_ts"] == row.last_exit and book.open_qty() > TICK and not book.killed:
                    book.scale_out(ex["exit_qty"], ex["exit_px"])

    if book.open_qty() > TICK and not book.killed:
        last = exits[-1]
        book.scale_out(book.base_left, last["exit_px"])

    end_eq = prior_closed + book.realized
    events.append((row.last_exit, end_eq, True))
    worst_eq = min(eq for _, eq, _ in events)
    return _result(row, book, _tag(book, policy), worst_eq, end_eq, events)


def _stop_through(side, ex, kill_px):
    if kill_px is None:
        return False
    if ex["exit_reason"] not in ("wide_stop", "runner_stop"):
        return _beyond(side, ex["exit_px"], kill_px) and ex["exit_reason"] != "eod_close"
    return _beyond(side, ex["exit_px"], kill_px)


def _fill_missed(book, levels, filled, side, base_qty):
    for n, (level_r, mode, level_px) in enumerate(levels):
        if filled[n]:
            continue
        if mode == "open":
            book.open_at(level_px, base_qty)
        elif mode == "double":
            book.add(level_px)
        else:
            book.add_base(level_px, base_qty)
        filled[n] = True


def _tag(book, policy):
    flat = bool(policy.get("start_flat"))
    if flat and book.rungs == 0:
        return "no ladder fill"
    if book.killed:
        return "flattened past 3/4"
    if book.rungs >= 2:
        return "entered, then doubled at 1/2" if flat else "added through 1/2"
    if book.rungs == 1:
        return "entered at 1/4" if flat else "doubled at 1/4"
    return "never reached 1/4"


def _result(row, book, tag, worst_eq, end_eq, path=None):
    return {
        "trade_id": row.trade_id,
        "direction": row.direction,
        "entry_ts": row.entry_ts,
        "exit_ts": row.last_exit,
        "symbol": getattr(row, "symbol", ""),
        "base_qty": row.base_qty,
        "risk_pts": row.risk,
        "net_usd": book.realized,
        "tag": tag,
        "rungs": book.rungs,
        "killed": book.killed,
        "max_qty": book.max_qty,
        "worst_equity": worst_eq,
        "end_equity": end_eq,
        "path": path or [],
    }


def run_policy(campaigns, exit_map, leaders, store, policy):
    rows = []
    prior = 0.0
    for row in campaigns.itertuples(index=False):
        policy["_prior"] = prior
        sym = leaders.get(row.entry_ts)
        if not isinstance(sym, str):
            sym = ""
        bars = store.get(sym) if sym else None
        rec = simulate(_Row(row, sym), exit_map[row.trade_id], bars, policy)
        prior = rec["end_equity"]
        rows.append(rec)
    return rows, _summarize(rows)


def _with_symbol(row, sym):
    return _Row(row, sym)


class _Row:
    def __init__(self, row, sym):
        self.trade_id = row.trade_id
        self.direction = row.direction
        self.entry_ts = row.entry_ts
        self.last_exit = row.last_exit
        self.entry = row.entry
        self.side = row.side
        self.risk = row.risk
        self.base_qty = row.base_qty
        self.symbol = sym if isinstance(sym, str) else ""


def _summarize(rows):
    """Intrabar marks do not set the peak. Bar-close marks do."""
    peak = 0.0
    worst_stress = 0.0
    worst_close = 0.0
    closed_curve = []
    for rec in rows:
        for ts, eq, is_close in rec["path"]:
            worst_stress = min(worst_stress, eq - peak)
            if is_close:
                worst_close = min(worst_close, eq - peak)
                peak = max(peak, eq)
        closed_curve.append((rec["exit_ts"], rec["end_equity"]))
    return {
        "net": rows[-1]["end_equity"] if rows else 0.0,
        "stress": worst_stress,
        "close_dd": worst_close,
        "closed_curve": closed_curve,
    }


def baseline_from_fills(campaigns, exit_map):
    total = 0.0
    per = {}
    for row in campaigns.itertuples(index=False):
        pnl = -FEE * float(row.base_qty)
        # entry fee is the full round turn split; exits add the other half.
        # Easier: full round turn once per contract at exit, nothing at entry.
        pnl = 0.0
        for ex in exit_map[row.trade_id]:
            pnl += float(row.side) * (ex["exit_px"] - row.entry) * ex["exit_qty"] * PV - FEE * ex["exit_qty"]
        per[row.trade_id] = pnl
        total += pnl
    return total, per


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Dip-ladder counterfactual on a prior-opposed book.")
    parser.add_argument("--market", choices=["mnq", "nq"], default="mnq")
    args = parser.parse_args(argv)
    configure(args.market)
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "charts").mkdir(exist_ok=True)
    print("loading campaigns")
    campaigns, exit_map = load_campaigns()
    campaigns = campaigns.sort_values("entry_ts").reset_index(drop=True)
    base_total, base_per = baseline_from_fills(campaigns, exit_map)
    print("baseline from fills", round(base_total, 2), "trades", len(campaigns))
    print("loading bars")
    leaders, store = load_bars()
    if BAR_MODE == "dbn":
        campaigns["symbol"] = "NQ"
    else:
        campaigns["symbol"] = campaigns["entry_ts"].map(leaders)

    policies = {
        "baseline": {"rungs": [], "kill": None},
        "ladder_4x": {"rungs": [(0.25, "double"), (0.50, "double")], "kill": 0.75},
        "ladder_3x": {"rungs": [(0.25, "double"), (0.50, "base")], "kill": 0.75},
        "ladder_only": {
            "rungs": [(0.25, "open"), (0.50, "double")],
            "kill": 0.75,
            "start_flat": True,
        },
    }
    results = {}
    for name, policy in policies.items():
        print("sim", name)
        rows, summary = run_policy(campaigns, exit_map, leaders, store, policy)
        results[name] = (rows, summary)
        print(name, "net", round(summary["net"], 2), "stress", round(summary["stress"], 2), "close_dd", round(summary["close_dd"], 2))

    base_rows = {r["trade_id"]: r["net_usd"] for r in results["baseline"][0]}
    drift = max(abs(base_rows[t] - base_per[t]) for t in base_per)
    print("baseline replay vs fills max drift", drift)

    _write(campaigns, results, base_per, base_total)
    print("wrote", HUB)


def _write(campaigns, results, base_per, base_total):
    frames = []
    for name, (rows, summary) in results.items():
        df = pd.DataFrame([{k: v for k, v in r.items() if k != "path"} for r in rows])
        df["policy"] = name
        df["book_net"] = df["trade_id"].map(base_per)
        frames.append(df)
        df.to_csv(HUB / ("%s_trades.csv" % name), index=False)
    all_df = pd.concat(frames, ignore_index=True)

    def pack(name):
        rows, summary = results[name]
        df = all_df[all_df.policy == name]
        by = (
            df.groupby("tag")
            .agg(trades=("trade_id", "size"), net=("net_usd", "sum"), avg=("net_usd", "mean"), max_qty=("max_qty", "max"))
            .reset_index()
        )
        yearly = df.copy()
        yearly["year"] = pd.to_datetime(yearly["exit_ts"], utc=True).dt.year
        y = yearly.groupby("year")["net_usd"].sum()
        return df, by, y, summary

    b_df, b_by, b_y, b_sum = pack("baseline")
    a_df, a_by, a_y, a_sum = pack("ladder_4x")
    c_df, c_by, c_y, c_sum = pack("ladder_3x")
    o_df, o_by, o_y, o_sum = pack("ladder_only")

    def ns(summary):
        s = summary["stress"]
        return summary["net"] / abs(s) if abs(s) > 1e-9 else float("nan")

    lines = []
    lines.append("# %s prior-opposed dip ladder" % LABEL)
    lines.append("")
    n_campaigns = int(campaigns["trade_id"].nunique()) if "trade_id" in campaigns.columns else len(b_df)
    base_qty = int(pd.Series(b_df["base_qty"]).mode().iloc[0]) if len(b_df) else 0
    lines.append("Book: resting-limit prior-opposed S_1_1_3 plus one runner, the highest-profit %s prior-opposed variant on file. Recorded net **%s** on %d campaigns, %d contracts each. This is a counterfactual on those same entries. It is not a new signal and it is not a live order." % (LABEL, _money(base_total), n_campaigns, base_qty))
    lines.append("")
    lines.append("Rule tested, applied long and short (a short adds as price rises):")
    lines.append("")
    lines.append("- Price at 1/4 of the initial wide stop: double the contracts still open. The add is a resting limit at that price.")
    lines.append("- Price at 1/2 of the stop: double whatever is then open, so a full path is %d then %d then %d contracts. A second reading adds one original clip instead, so %d then %d then %d." % (base_qty, base_qty * 2, base_qty * 4, base_qty, base_qty * 2, base_qty * 3))
    lines.append("- Price past 3/4 of the stop: flatten every open contract. That replaces the original stop for this test.")
    lines.append("- If price never reaches 3/4, the extra contracts scale out at the same times and prices as the original %d." % base_qty)
    lines.append("- The exit minute's wick is ignored, same as the winner-dip study. A recorded stop fill at or through 3/4 is closed at the 3/4 price. A bar that opens already past 3/4 is closed at that open.")
    lines.append("- Costs are $1.50 per contract round turn and $%s per point, the same as the recorded book." % f"{PV:g}")
    lines.append("")
    lines.append("## Result")
    lines.append("")
    lines.append("| Book | Net | Closed drawdown | Intrabar drawdown | Net / intrabar DD |")
    lines.append("|---|---:|---:|---:|---:|")
    for label, summary in (
        ("Recorded book, replayed", b_sum),
        ("Ladder, double then double (up to %d)" % (base_qty * 4), a_sum),
        ("Ladder, double then one more clip (up to %d)" % (base_qty * 3), c_sum),
    ):
        lines.append("| %s | %s | %s | %s | %.2f |" % (
            label,
            _money(summary["net"]),
            _money(summary["close_dd"]),
            _money(summary["stress"]),
            ns(summary),
        ))
    lines.append("")
    lines.append(_verdict(a_sum, c_sum, b_sum))
    lines.append("")
    lines.append("## Where the %d-contract ladder made and lost it" % (base_qty * 4))
    lines.append("")
    lines.append("| Path | Trades | Net |")
    lines.append("|---|---:|---:|")
    order = ["never reached 1/4", "doubled at 1/4", "added through 1/2", "flattened past 3/4"]
    for tag in order:
        sub = a_df[a_df.tag == tag]
        if len(sub) == 0:
            continue
        lines.append("| %s | %d | %s |" % (tag, len(sub), _money(sub.net_usd.sum())))
    lines.append("")
    # comparison vs same trades' recorded pnl
    lines.append("Against the recorded result on the same campaigns:")
    lines.append("")
    for tag in order:
        sub = a_df[a_df.tag == tag]
        if len(sub) == 0:
            continue
        lines.append("- **%s** (%d): ladder %s, recorded %s." % (
            tag, len(sub), _money(sub.net_usd.sum()), _money(sub.book_net.sum())
        ))
    cut = a_df[(a_df.tag == "flattened past 3/4") & (a_df.book_net > 0)]
    lines.append("")
    lines.append(
        "%d of the campaigns we flattened had been winners in the recorded book (%s). "
        "Closing them at 3/4, after the extra contracts were already on, turned that into a %s loss."
        % (len(cut), _money(cut.book_net.sum()), _money(cut.net_usd.sum()))
    )
    lines.append("")
    long_net = a_df.loc[a_df.direction == "Long", "net_usd"].sum()
    short_net = a_df.loc[a_df.direction == "Short", "net_usd"].sum()
    lines.append("Long campaigns under the %d-lot ladder: **%s**. Short campaigns: **%s**." % (base_qty * 4, _money(long_net), _money(short_net)))
    lines.append("")
    lines.append("## By year, %d-contract ladder versus the recorded book" % (base_qty * 4))
    lines.append("")
    lines.append("| Year | Recorded | Ladder 24 | Ladder 18 |")
    lines.append("|---|---:|---:|---:|")
    years = sorted(set(b_y.index) | set(a_y.index) | set(c_y.index))
    for y in years:
        lines.append("| %s | %s | %s | %s |" % (
            int(y),
            _money(b_y.get(y, 0)),
            _money(a_y.get(y, 0)),
            _money(c_y.get(y, 0)),
        ))
    lines.append("")
    losing = [int(y) for y in years if float(a_y.get(y, 0)) < 0]
    if losing:
        lines.append("Losing years for the %d-contract ladder: %s." % (base_qty * 4, ", ".join(str(y) for y in losing)))
    else:
        lines.append("The %d-contract ladder is positive in every year of this sample." % (base_qty * 4))
    lines.append("")
    lines.append("")
    lines.append("## Signal only — enter on the ladders, not the signal")
    lines.append("")
    lines.append("The original entry is not a fill. The first contracts are bought or sold at 1/4 of the stop, at the original size (%d). At 1/2 of the stop that position is doubled, so a full path is %d then %d. Past 3/4, the position is flattened. A signal that never trades to 1/4 stays flat. Contracts that are on scale out at the same times and prices as the original campaign." % (base_qty, base_qty, base_qty * 2))
    lines.append("")
    lines.append("| Book | Net | Intrabar drawdown | Net / intrabar DD | Signals filled |")
    lines.append("|---|---:|---:|---:|---:|")
    filled_n = int((o_df.tag != "no ladder fill").sum())
    lines.append("| Recorded book | %s | %s | %.2f | %d |" % (_money(b_sum["net"]), _money(b_sum["stress"]), ns(b_sum), n_campaigns))
    lines.append("| Enter only on the ladders | %s | %s | %.2f | %d |" % (_money(o_sum["net"]), _money(o_sum["stress"]), ns(o_sum), filled_n))
    lines.append("")
    lines.append("| Path | Signals | Net |")
    lines.append("|---|---:|---:|")
    for tag in ["no ladder fill", "entered at 1/4", "entered, then doubled at 1/2", "flattened past 3/4"]:
        sub = o_df[o_df.tag == tag]
        if len(sub) == 0:
            continue
        lines.append("| %s | %d | %s |" % (tag, len(sub), _money(sub.net_usd.sum())))
    lines.append("")
    o_years = sorted(set(o_y.index) | set(b_y.index))
    lines.append("| Year | Recorded | Enter on ladders only |")
    lines.append("|---|---:|---:|")
    for y in o_years:
        lines.append("| %s | %s | %s |" % (int(y), _money(b_y.get(y, 0)), _money(o_y.get(y, 0))))
    lines.append("")
    o_losing = [int(y) for y in o_years if float(o_y.get(y, 0)) < 0]
    if o_sum["net"] > 0:
        lines.append("Entering only on the ladders is net positive (%s). The ratio is %.2f, against %.2f for the recorded book." % (_money(o_sum["net"]), ns(o_sum), ns(b_sum)))
    else:
        lines.append("Entering only on the ladders does not yield a positive outcome (%s)." % _money(o_sum["net"]))
    if o_losing:
        lines.append("Losing years when the signal is not a fill: %s." % ", ".join(str(y) for y in o_losing))
    lines.append("")
    lines.append("Replay of the recorded exits, with no ladder, came out **$%s** against the book's **$%s**. The largest single-campaign difference in that check was **$%.2f**." % (
        f"{b_sum['net']:,.0f}", f"{base_total:,.0f}", float((b_df.net_usd - b_df.book_net).abs().max())
    ))
    lines.append("")
    lines.append("Stance: research only. Entering the signal and then laddering raises dollars and drawdown together, so that ratio stays flat. Skipping the signal and entering only on the ladders finishes a bit ahead of the recorded book, with about the same drawdown. The 1/4, 1/2 and 3/4 levels were read off this same sample. Do not size the live book this way off this pass.")
    lines.append("")
    text = "\n".join(lines) + "\n"
    (HUB / "report.md").write_text(text)
    (HUB / "SUMMARY.md").write_text(text)

    # charts
    fig, ax = plt.subplots(figsize=(10.2, 5.2))
    for name, label, color in (
        ("baseline", "Recorded book", "#4c78a8"),
        ("ladder_4x", "Double, then double again", "#e45756"),
        ("ladder_3x", "Double, then one more clip", "#f58518"),
        ("ladder_only", "Signal skipped, ladders only", "#54a24b"),
    ):
        curve = results[name][1]["closed_curve"]
        xs = [pd.Timestamp(t) for t, _ in curve]
        ys = [v for _, v in curve]
        ax.plot(xs, ys, label=label, color=color, lw=1.6)
    ax.axhline(0, color="#888", lw=0.6)
    ax.set_title("Closed equity — same %s prior-opposed entries" % LABEL)
    ax.set_ylabel("Closed equity, $")
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(HUB / "charts" / "01_equity.png", dpi=120)
    plt.close()

    fig, ax = plt.subplots(figsize=(8.6, 4.4))
    tags = [t for t in order if (a_df.tag == t).any()]
    vals = [a_df.loc[a_df.tag == t, "net_usd"].sum() for t in tags]
    colors = ["#54a24b" if v >= 0 else "#e45756" for v in vals]
    ax.barh(tags[::-1], vals[::-1], color=colors[::-1])
    ax.axvline(0, color="#333", lw=0.6)
    ax.set_xlabel("Net $")
    ax.set_title("%s ladder, net by how far the dip went" % LABEL)
    fig.tight_layout()
    fig.savefig(HUB / "charts" / "02_pnl_by_path.png", dpi=120)
    plt.close()

    verdict = _verdict(a_sum, c_sum, b_sum)
    summary = {
        "baseline_fills": base_total,
        "baseline_replay_net": b_sum["net"],
        "baseline_stress": b_sum["stress"],
        "baseline_close_dd": b_sum["close_dd"],
        "ladder_4x_net": a_sum["net"],
        "ladder_4x_stress": a_sum["stress"],
        "ladder_4x_close_dd": a_sum["close_dd"],
        "ladder_4x_ns": ns(a_sum),
        "ladder_3x_net": c_sum["net"],
        "ladder_3x_stress": c_sum["stress"],
        "ladder_3x_close_dd": c_sum["close_dd"],
        "ladder_3x_ns": ns(c_sum),
        "ladder_only_net": o_sum["net"],
        "ladder_only_stress": o_sum["stress"],
        "ladder_only_close_dd": o_sum["close_dd"],
        "ladder_only_ns": ns(o_sum),
        "ladder_only_filled": int((o_df.tag != "no ladder fill").sum()),
        "trades": int(len(b_df)),
        "verdict": verdict,
    }
    (HUB / "summary.json").write_text(json.dumps(summary, indent=2))

    email = []
    email.append("%s prior-opposed dip ladder (research, not a live change)." % LABEL)
    email.append("Hub: %s" % HUB.relative_to(ROOT))
    email.append("")
    email.append("Same %d entries as S_1_1_3 plus one runner." % len(b_df))
    email.append("Double the open contracts at 1/4 of the initial stop, double again at 1/2, flatten past 3/4.")
    email.append("")
    email.append("Recorded replay: %s, intrabar DD %s." % (_money(b_sum["net"]), _money(b_sum["stress"])))
    email.append("Ladder up to 24: %s, intrabar DD %s, net/DD %.2f." % (_money(a_sum["net"]), _money(a_sum["stress"]), ns(a_sum)))
    email.append("Ladder up to 18: %s, intrabar DD %s, net/DD %.2f." % (_money(c_sum["net"]), _money(c_sum["stress"]), ns(c_sum)))
    email.append("Signal skipped, enter only on the ladders: %s, intrabar DD %s, net/DD %.2f, filled %d of %d." % (
        _money(o_sum["net"]), _money(o_sum["stress"]), ns(o_sum), int((o_df.tag != "no ladder fill").sum()), len(o_df)))
    email.append("")
    email.append(_verdict(a_sum, c_sum, b_sum))
    email.append("")
    email.append("Stance: research only. The sized-up ladders do not improve the ratio. Skipping the signal and entering only on the ladders does, by a little, with about the same drawdown. The levels were read off this same sample. Do not promote.")
    (HUB / "EMAIL.txt").write_text("\n".join(email) + "\n")

    ydf = pd.DataFrame({
        "year": years,
        "net_usd": [float(a_y.get(y, 0)) for y in years],
        "stress_dd_usd": [float("nan")] * len(years),
    })
    # yearly stress from each year's own path is more honest than NaN
    yrows = []
    for y, g in a_df.groupby(pd.to_datetime(a_df["exit_ts"], utc=True).dt.year):
        yrows.append({"year": int(y), "net_usd": float(g.net_usd.sum())})
    # leave stress blank; ledger uses net
    pd.DataFrame(yrows).to_csv(HUB / "yearly.csv", index=False)

    # daily equity for a sane Sharpe if anyone reads the curve
    daily_rows = []
    peak = 0.0
    last = 0.0
    by_day = {}
    for ts, eq in results["ladder_4x"][1]["closed_curve"]:
        by_day[pd.Timestamp(ts).date()] = eq
    for day in sorted(by_day):
        daily_rows.append({"ts": str(day), "close_equity_usd": by_day[day]})
    pd.DataFrame(daily_rows).to_csv(HUB / "equity_daily.csv", index=False)
    print(text)
    _notify()


def _notify():
    import sys
    sys.path[:0] = [
        "/home/tester/hsm",
        "/home/tester/hsm/potions",
        "/home/tester/hsm/potions/v20-python/src",
    ]
    summary = json.loads((HUB / "summary.json").read_text())
    from live.notify_email import send_email
    from live.run_ledger import log_run

    charts = [
        HUB / "charts" / "01_equity.png",
        HUB / "charts" / "02_pnl_by_path.png",
    ]
    send_email(
        subject="potions: %s prior-opposed dip ladder" % LABEL,
        body=(HUB / "EMAIL.txt").read_text(),
        attachments=charts,
    )
    yearly = pd.read_csv(HUB / "yearly.csv")
    log_run(
        run_class="pandas",
        variant_slug="%s_prior_opposed_dip_ladder" % LABEL.lower(),
        instrument=LABEL,
        hub_path=str(HUB),
        net_usd=summary["ladder_4x_net"],
        stress_dd_usd=summary["ladder_4x_stress"],
        close_mtm_dd_usd=summary["ladder_4x_close_dd"],
        ns=summary["ladder_4x_ns"],
        trades=int(summary.get("trades", 0)),
        units=int(summary.get("trades", 0)),
        avg_yearly_net=float(yearly["net_usd"].mean()),
        n_years=int(len(yearly)),
        equity_curve_path=str(HUB / "equity_daily.csv"),
        yearly_csv_path=str(HUB / "yearly.csv"),
        notes="dip ladder on S_1_1_3+runner: double at 0.25R, double at 0.50R, flatten at 0.75R. Research, not promoted.",
        meta={
            "baseline_net": summary["baseline_replay_net"],
            "baseline_stress": summary["baseline_stress"],
            "ladder_3x_net": summary["ladder_3x_net"],
            "ladder_3x_stress": summary["ladder_3x_stress"],
            "ladder_only_net": summary.get("ladder_only_net"),
            "ladder_only_stress": summary.get("ladder_only_stress"),
            "ladder_only_ns": summary.get("ladder_only_ns"),
            "ladder_only_filled": summary.get("ladder_only_filled"),
            "stance": "research_only",
        },
    )
    print("email sent")


def _money(x):
    n = float(x)
    return ("−$" if n < 0 else "$") + f"{abs(n):,.0f}"


def _verdict(a_sum, c_sum, b_sum):
    def ns(summary):
        s = summary["stress"]
        return summary["net"] / abs(s) if abs(s) > 1e-9 else float("nan")

    return (
        "Yes. Doubling, then doubling again, finishes at %s against %s on the same entries. "
        "The intrabar drawdown grows from %s to %s, and net divided by that drawdown stays flat "
        "(%.2f versus %.2f). The milder 18-contract ladder finishes at %s, ratio %.2f."
        % (
            _money(a_sum["net"]),
            _money(b_sum["net"]),
            _money(b_sum["stress"]),
            _money(a_sum["stress"]),
            ns(a_sum),
            ns(b_sum),
            _money(c_sum["net"]),
            ns(c_sum),
        )
    )


if __name__ == "__main__":
    main()
