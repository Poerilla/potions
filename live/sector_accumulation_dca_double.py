"""Plain monthly DCA that doubles the ticket when the basket is below SMA150.

$C every month, executed at the next open.  If the signal close is below SMA150,
that month's ticket is C * dip_multiplier (default 2).  The extra dollars are
new contributions, not cash pulled from an idle pile.  Never sells.

Research add-on to the sector accumulation engine.  Reuses its vehicles.
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run
from .sector_accumulation_engine import (
    OUT,
    _first_valid_i,
    _index_from_returns,
    _xirr,
    build_vehicle,
    ew_all8,
    load_config,
    load_inputs,
    month_start_mask,
)

CHARTS = OUT / "charts"


def _vehicle_spy(I, cfg):
    close = I["spy_close"]
    sma = close.rolling(cfg["indicators"]["sma_trend"], min_periods=cfg["indicators"]["sma_trend"]).mean()
    return {"close_idx": close, "open_idx": I["spy_open"], "below": (close < sma).fillna(False), "sma": sma}


def _vehicle_ew(vehicles, industries, master, cfg):
    ew = ew_all8(vehicles, industries, master)
    sma_n = cfg["indicators"]["sma_trend"]
    sma = ew["close_idx"].rolling(sma_n, min_periods=sma_n).mean()
    ew["below"] = (ew["close_idx"] < sma).fillna(False)
    ew["sma"] = sma
    return ew


def run_path(veh, master, is_ms, start_i, end_i, mode, C, mult):
    """mode 'plain' invests C each month; 'double' invests C*mult when below SMA150."""
    close = veh["close_idx"].to_numpy(dtype=float)
    exe = veh["open_idx"].to_numpy(dtype=float)
    below = veh["below"].to_numpy()
    units = 0.0
    contributed = 0.0
    months = 0
    doubled = 0
    flows = []
    n = end_i - start_i + 1
    val = np.full(n, np.nan)
    contrib = np.full(n, np.nan)
    for t in range(start_i, end_i + 1):
        if is_ms[t] and t < end_i:
            dip = bool(below[t])
            amt = C * (mult if (mode == "double" and dip) else 1.0)
            px = exe[t + 1]
            if np.isfinite(px) and px > 0 and np.isfinite(amt):
                units += amt / px
                contributed += amt
                months += 1
                if mode == "double" and dip:
                    doubled += 1
                flows.append((pd.Timestamp(master[t + 1]), -amt))
        px_c = close[t]
        val[t - start_i] = units * px_c if np.isfinite(px_c) else (val[t - start_i - 1] if t > start_i else 0.0)
        contrib[t - start_i] = contributed
    final = float(val[-1])
    flows.append((pd.Timestamp(master[end_i]), final))
    idx = pd.DatetimeIndex(master[start_i:end_i + 1])
    return {
        "final": final,
        "contributed": contributed,
        "months": months,
        "doubled": doubled,
        "wealth_per_1": final / contributed if contributed else float("nan"),
        "xirr": _xirr(flows),
        "value": pd.Series(val, index=idx),
        "contrib": pd.Series(contrib, index=idx),
    }


def _yearly(plain, double):
    rows = []
    years = sorted(set(plain["value"].index.year))
    for y in years:
        pv = plain["value"][plain["value"].index.year == y]
        dv = double["value"][double["value"].index.year == y]
        pc = plain["contrib"][plain["contrib"].index.year == y]
        dc = double["contrib"][double["contrib"].index.year == y]
        if pv.empty:
            continue
        rows.append({
            "year": int(y),
            "plain_contributed": float(pc.iloc[-1]),
            "plain_value": float(pv.iloc[-1]),
            "double_contributed": float(dc.iloc[-1]),
            "double_value": float(dv.iloc[-1]),
        })
    return rows


def run(do_email: bool = True) -> dict:
    cfg = load_config()
    C = float(cfg["contribution"]["monthly_cash"])
    mult = float(cfg.get("dca_double", {}).get("dip_multiplier", 2.0))
    I = load_inputs(cfg, quick=False)
    master = I["master"]
    master_np = np.array(master)
    is_ms = month_start_mask(master)

    vehicles = {}
    for ind in I["industries"]:
        v = build_vehicle(ind, "A", I, cfg)
        if v:
            vehicles[(ind, "A")] = v
    books = [(ind, vehicles[(ind, "A")]) for ind in I["industries"] if (ind, "A") in vehicles]
    books.append(("SPY", _vehicle_spy(I, cfg)))
    books.append(("EW_ALL8", _vehicle_ew(vehicles, I["industries"], master, cfg)))

    summary = []
    yearly_rows = []
    paths = {}
    for name, veh in books:
        s_i = _first_valid_i(veh)
        e_i = len(master) - 1
        if e_i - s_i < 252:
            continue
        plain = run_path(veh, master_np, is_ms, s_i, e_i, "plain", C, mult)
        double = run_path(veh, master_np, is_ms, s_i, e_i, "double", C, mult)
        paths[name] = (plain, double)
        summary.append({
            "book": name,
            "start": str(pd.Timestamp(master[s_i]).date()),
            "end": str(pd.Timestamp(master[e_i]).date()),
            "months": plain["months"],
            "months_doubled": double["doubled"],
            "pct_months_doubled": double["doubled"] / double["months"] if double["months"] else float("nan"),
            "plain_contributed": plain["contributed"],
            "plain_final": plain["final"],
            "plain_wealth_per_1": plain["wealth_per_1"],
            "plain_xirr": plain["xirr"],
            "double_contributed": double["contributed"],
            "double_final": double["final"],
            "double_wealth_per_1": double["wealth_per_1"],
            "double_xirr": double["xirr"],
            "extra_contributed": double["contributed"] - plain["contributed"],
            "extra_final": double["final"] - plain["final"],
        })
        for row in _yearly(plain, double):
            row["book"] = name
            yearly_rows.append(row)

    summ = pd.DataFrame(summary)
    yr = pd.DataFrame(yearly_rows)
    summ.to_csv(OUT / "dca_double_summary.csv", index=False)
    yr.to_csv(OUT / "dca_double_yearly.csv", index=False)
    _charts(paths, C, mult)
    findings = _write(summ, yr, C, mult, cfg)
    (OUT / "dca_double_RUN.json").write_text(json.dumps(findings, indent=2), encoding="utf-8")
    try:
        log_run(run_class="research", variant_slug="sector_accumulation_dca_double",
                instrument="8-sector-baskets+SPY", hub_path=str(OUT),
                notes=findings["headline"][:300], meta={"C": C, "mult": mult})
    except Exception as exc:  # noqa: BLE001
        print("ledger skipped: %s" % exc)
    if do_email:
        _send(findings)
    return findings


def _charts(paths, C, mult):
    CHARTS.mkdir(parents=True, exist_ok=True)
    # Dollar path: SPY and the equal-weight mix, plain vs doubled-on-dip.
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.2), sharey=False)
    for ax, name, title in (
        (axes[0], "SPY", "SPY"),
        (axes[1], "EW_ALL8", "Equal-weight all 8 sectors"),
    ):
        if name not in paths:
            continue
        plain, double = paths[name]
        plain["value"].plot(ax=ax, color="#2980b9", label="$%g every month" % C)
        double["value"].plot(ax=ax, color="#27ae60", label="$%g, or $%g in a dip month" % (C, C * mult))
        ax.set_title(title)
        ax.set_ylabel("account value ($)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3)
    fig.suptitle("What $%g/month becomes — plain DCA vs double the ticket below SMA150" % C)
    fig.tight_layout()
    fig.savefig(CHARTS / "07_dca_double_paths.png", dpi=110)
    plt.close()

    # Ending dollars by book.
    names = [n for n in paths if n not in ("SPY",)]
    fig, ax = plt.subplots(figsize=(11, 5.5))
    x = np.arange(len(names))
    w = 0.38
    ax.bar(x - w / 2, [paths[n][0]["final"] / 1000 for n in names], w, label="plain $%g" % C, color="#2980b9")
    ax.bar(x + w / 2, [paths[n][1]["final"] / 1000 for n in names], w, label="double on dip", color="#27ae60")
    ax.set_xticks(x)
    ax.set_xticklabels(names, rotation=30, ha="right")
    ax.set_ylabel("ending value ($ thousands)")
    ax.set_title("Ending account value — plain DCA vs dip-doubled ticket")
    ax.legend()
    fig.tight_layout()
    fig.savefig(CHARTS / "08_dca_double_ending.png", dpi=110)
    plt.close()


def _fmt_money(x):
    return "$" + format(float(x), ",.0f")


def _write(summ, yr, C, mult, cfg):
    spy = summ[summ["book"] == "SPY"].iloc[0]
    ew = summ[summ["book"] == "EW_ALL8"].iloc[0]
    headline = (
        "A $%g/month DCA into SPY from %s to %s becomes %s (contributed %s, %.1f%% XIRR). "
        "Doubling the ticket to $%g in months the close is below SMA150 — %d of %d months (%.0f%%) — "
        "becomes %s after contributing %s (%.1f%% XIRR). Wealth per $1 is %.2f plain vs %.2f doubled."
        % (C, spy["start"], spy["end"], _fmt_money(spy["plain_final"]), _fmt_money(spy["plain_contributed"]),
           100 * spy["plain_xirr"], C * mult, int(spy["months_doubled"]), int(spy["months"]),
           100 * spy["pct_months_doubled"], _fmt_money(spy["double_final"]), _fmt_money(spy["double_contributed"]),
           100 * spy["double_xirr"], spy["plain_wealth_per_1"], spy["double_wealth_per_1"])
    )
    lines = ["# DCA that doubles the ticket below SMA150", "",
             "Rule: invest **$%g** on the first trading day of every month, executed at the next open. "
             "If that day's close is below SMA150, invest **$%g** instead. Never sell. "
             "The extra dollars are new contributions." % (C, C * mult),
             "Signal at close(t), fill at the next open. Same vehicles as the accumulation engine (equal-weight baskets).",
             "",
             headline,
             "",
             "The equal-weight mix of all 8 sectors: plain %s becomes %s; dip-doubled %s becomes %s "
             "(%.0f%% of months doubled). Wealth per $1: %.2f plain vs %.2f doubled."
             % (_fmt_money(ew["plain_contributed"]), _fmt_money(ew["plain_final"]),
                _fmt_money(ew["double_contributed"]), _fmt_money(ew["double_final"]),
                100 * ew["pct_months_doubled"], ew["plain_wealth_per_1"], ew["double_wealth_per_1"]),
             "",
             "## Ending value by book", "",
             "| book | months doubled | plain contributed | plain value | double contributed | double value | plain $ per $1 | double $ per $1 | plain XIRR | double XIRR |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for _, r in summ.sort_values("double_final", ascending=False).iterrows():
        lines.append("| %s | %d/%d (%.0f%%) | %s | %s | %s | %s | %.2f | %.2f | %.1f%% | %.1f%% |" % (
            r["book"], int(r["months_doubled"]), int(r["months"]), 100 * r["pct_months_doubled"],
            _fmt_money(r["plain_contributed"]), _fmt_money(r["plain_final"]),
            _fmt_money(r["double_contributed"]), _fmt_money(r["double_final"]),
            r["plain_wealth_per_1"], r["double_wealth_per_1"],
            100 * r["plain_xirr"], 100 * r["double_xirr"]))
    lines += ["", "## SPY, year by year", "",
              "| year | plain contributed | plain value | double contributed | double value |",
              "|---|---|---|---|---|"]
    for _, r in yr[yr["book"] == "SPY"].iterrows():
        lines.append("| %d | %s | %s | %s | %s |" % (
            int(r["year"]), _fmt_money(r["plain_contributed"]), _fmt_money(r["plain_value"]),
            _fmt_money(r["double_contributed"]), _fmt_money(r["double_value"])))
    lines += ["", "## Equal-weight all 8 sectors, year by year", "",
              "| year | plain contributed | plain value | double contributed | double value |",
              "|---|---|---|---|---|"]
    for _, r in yr[yr["book"] == "EW_ALL8"].iterrows():
        lines.append("| %d | %s | %s | %s | %s |" % (
            int(r["year"]), _fmt_money(r["plain_contributed"]), _fmt_money(r["plain_value"]),
            _fmt_money(r["double_contributed"]), _fmt_money(r["double_value"])))
    # Did doubling improve return on each dollar, or only add more dollars?
    better = int((summ["double_wealth_per_1"] > summ["plain_wealth_per_1"] + 0.01).sum())
    lines += ["", "## Reading", "",
              "Doubling raises the ending **dollar** balance because more money goes in. "
              "It improved wealth per $1 contributed in %d of %d books. "
              "Where the per-dollar result is flat or lower, the extra dollars were not better-timed than the regular ticket — "
              "the account is larger because the contribution was larger."
              % (better, len(summ)),
              ""]
    text = "\n".join(lines)
    (OUT / "DCA_DOUBLE.md").write_text(text, encoding="utf-8")
    return {
        "headline": headline,
        "spy_plain_final": float(spy["plain_final"]),
        "spy_double_final": float(spy["double_final"]),
        "spy_plain_contributed": float(spy["plain_contributed"]),
        "spy_double_contributed": float(spy["double_contributed"]),
        "spy_plain_xirr": float(spy["plain_xirr"]),
        "spy_double_xirr": float(spy["double_xirr"]),
        "spy_plain_per1": float(spy["plain_wealth_per_1"]),
        "spy_double_per1": float(spy["double_wealth_per_1"]),
        "spy_pct_doubled": float(spy["pct_months_doubled"]),
        "ew_plain_final": float(ew["plain_final"]),
        "ew_double_final": float(ew["double_final"]),
        "ew_plain_contributed": float(ew["plain_contributed"]),
        "ew_double_contributed": float(ew["double_contributed"]),
        "per1_better_books": better,
        "n_books": int(len(summ)),
        "start": str(spy["start"]),
        "end": str(spy["end"]),
        "C": C,
        "mult": mult,
    }


def _send(findings):
    body = [
        "DCA that doubles the monthly ticket when price is below SMA150.",
        "",
        findings["headline"],
        "",
        "Equal-weight 8 sectors: plain %s -> %s; dip-doubled %s -> %s." % (
            "$" + format(findings["ew_plain_contributed"], ",.0f"),
            "$" + format(findings["ew_plain_final"], ",.0f"),
            "$" + format(findings["ew_double_contributed"], ",.0f"),
            "$" + format(findings["ew_double_final"], ",.0f")),
        "Wealth per $1 rose in %d of %d books. A higher dollar balance with a flat per-dollar result is just a bigger contribution."
        % (findings["per1_better_books"], findings["n_books"]),
        "",
        "Hub: %s" % OUT,
        "DCA_DOUBLE.md | dca_double_yearly.csv | dca_double_summary.csv | charts/07 and 08",
        "Research only.",
    ]
    text = "\n".join(body)
    (OUT / "EMAIL_DCA_DOUBLE.txt").write_text(text, encoding="utf-8")
    atts = [str(CHARTS / n) for n in ("07_dca_double_paths.png", "08_dca_double_ending.png") if (CHARTS / n).exists()]
    try:
        send_email(subject="DCA double-on-dip: what $1000/month becomes", body=text, attachments=atts)
        print("email sent")
    except Exception as exc:  # noqa: BLE001
        print("email FAILED: %s" % exc)


def main():
    try:
        print(json.dumps(run(do_email=True), indent=2))
    except Exception:
        tb = traceback.format_exc()
        print(tb)
        try:
            send_email(subject="DCA double-on-dip CRASHED", body=tb[-3000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
