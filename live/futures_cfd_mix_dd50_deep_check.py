"""Deep-check the frozen $50k+$50k futures/CFD adaptive-DD50 mix.

This module consumes the date-aligned $100k comparison tapes. It does not
optimize a strategy, resize a demo, or change a live book.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live import futures_cfd_equities_adaptive_regime_study as core
from live import futures_cfd_equities_allocation_extension as ext
from live import futures_cfd_equities_final_100k_comparison as cmp
from live.format_email import plain_to_html
from live.notify_email import send_email
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
PARENT = cmp.HUB
HUB = PARENT / "deep_check_mix_dd50"
CHARTS = HUB / "charts"
TRIAL_ID = "TRL-MULTIASSET-MIX-DD50-DEEPCHECK-20261219"
CAPITAL = 100_000.0
START = pd.Timestamp("2021-03-04")
END = pd.Timestamp("2025-07-15")


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")
    print(message, flush=True)


def _money(v: float) -> str:
    return "$%s%s" % ("-" if v < 0 else "", f"{abs(v):,.0f}")


def _pct(v: float) -> str:
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "n/a"
    return "%.1f%%" % (100.0 * v)


def _load_aligned(name: str) -> pd.DataFrame:
    d = pd.read_csv(PARENT / "DATE_ALIGNED_EQUITY.csv", parse_dates=["date"])
    g = d.loc[d.portfolio.eq(name)].sort_values("date").drop_duplicates("date")
    if g.empty:
        raise RuntimeError(f"DATE_ALIGNED_EQUITY.csv has no rows for {name}")
    return g.reset_index(drop=True)


def _as_indexed(path: pd.DataFrame) -> pd.DataFrame:
    g = path.copy()
    g["date"] = pd.to_datetime(g["date"])
    return g.sort_values("date").drop_duplicates("date").set_index("date")


def _full_metrics(path: pd.DataFrame, capital: float) -> Dict[str, float]:
    g = _as_indexed(path)
    met = core._metrics(g["equity"], capital, g["stress_equity"])
    under = g["equity"] < g["equity"].cummax()
    groups = under.groupby((~under).cumsum()).sum()
    cagr = float(met["cagr_pct"]) / 100.0
    mtm = abs(float(met["mtm_dd_pct"])) / 100.0
    met.update(
        {
            "terminal_equity": float(g["equity"].iloc[-1]),
            "time_underwater_days": int(under.sum()),
            "max_underwater_run_days": int(groups.max()) if len(groups) else 0,
            "calmar": (cagr / mtm) if mtm > 1e-12 else float("nan"),
        }
    )
    return met


def _year_board(path: pd.DataFrame, label: str) -> pd.DataFrame:
    g = _as_indexed(path)
    rows: List[Dict[str, object]] = []
    years = sorted(g.index.year.unique())
    prev_end = float(g["equity"].iloc[0])
    for i, year in enumerate(years):
        sub = g.loc[g.index.year == year]
        start_eq = float(sub["equity"].iloc[0]) if i == 0 else prev_end
        # Use prior year-end when available so the year return is a continuation.
        if i > 0:
            prev = g.loc[g.index.year == years[i - 1]]
            start_eq = float(prev["equity"].iloc[-1])
            window = pd.concat([prev.iloc[[-1]], sub])
        else:
            window = sub
        end_eq = float(sub["equity"].iloc[-1])
        net = end_eq - start_eq
        peak = window["equity"].cummax()
        stress_dd = float((window["stress_equity"] - peak).min())
        mtm_pct = 100.0 * abs(float((window["stress_equity"] / peak - 1.0).min()))
        ret = end_eq / start_eq - 1.0 if start_eq else float("nan")
        rows.append(
            {
                "label": label,
                "year": int(year),
                "partial": int((year == years[0]) or (year == years[-1])),
                "start_equity": start_eq,
                "end_equity": end_eq,
                "net_usd": net,
                "return_pct": 100.0 * ret,
                "stress_dd_usd": stress_dd,
                "mtm_dd_pct": mtm_pct,
                "net_over_stress": (net / abs(stress_dd)) if stress_dd else float("nan"),
            }
        )
        prev_end = end_eq
    return pd.DataFrame(rows)


def _drawdown_episodes(path: pd.DataFrame, top_n: int = 5) -> pd.DataFrame:
    g = _as_indexed(path)
    peak = g["equity"].cummax()
    dd = g["stress_equity"] / peak - 1.0
    underwater = g["equity"] < peak
    episode_id = (~underwater).cumsum()
    rows: List[Dict[str, object]] = []
    for _, sub in g.loc[underwater].groupby(episode_id[underwater]):
        trough_idx = (sub["stress_equity"] / peak.loc[sub.index] - 1.0).idxmin()
        start = sub.index[0]
        peak_date = g.loc[:start, "equity"].idxmax()
        recover = g.loc[trough_idx:]
        recovered = recover.loc[recover["equity"] >= float(peak.loc[trough_idx])]
        rows.append(
            {
                "peak_date": str(peak_date.date()),
                "start_date": str(start.date()),
                "trough_date": str(trough_idx.date()),
                "recover_date": str(recovered.index[0].date()) if len(recovered) else "",
                "days": int((sub.index[-1] - start).days) + 1,
                "dd_pct": 100.0 * abs(float(dd.loc[trough_idx])),
                "dd_usd": float(g.loc[trough_idx, "stress_equity"] - peak.loc[trough_idx]),
            }
        )
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    return out.sort_values("dd_pct", ascending=False).head(top_n).reset_index(drop=True)


def _rolling(path: pd.DataFrame, window: int = 252) -> pd.DataFrame:
    g = _as_indexed(path)
    eq = g["equity"]
    ret = eq / eq.shift(window) - 1.0
    rows = []
    for dt, value in ret.dropna().items():
        sl = g.loc[:dt].iloc[-window:]
        peak = sl["equity"].cummax()
        mtm = 100.0 * abs(float((sl["stress_equity"] / peak - 1.0).min()))
        rows.append({"end_date": dt, "window_days": window, "return_pct": 100.0 * float(value), "mtm_dd_pct": mtm})
    return pd.DataFrame(rows)


def _best_year_removal(yearly: pd.DataFrame, terminal: float, capital: float) -> Dict[str, float]:
    best = yearly.sort_values("net_usd", ascending=False).iloc[0]
    remaining_net = float(yearly["net_usd"].sum() - best["net_usd"])
    # Reconstruct a simple additive path: terminal without the best year's dollar gain.
    stripped = terminal - float(best["net_usd"])
    years = max((END - START).days / 365.25, 1e-9)
    cagr = (stripped / capital) ** (1.0 / years) - 1.0 if stripped > 0 else float("nan")
    return {
        "best_year": int(best["year"]),
        "best_year_net_usd": float(best["net_usd"]),
        "terminal_without_best_year_usd": stripped,
        "cagr_without_best_year_pct": 100.0 * cagr,
        "remaining_net_usd": remaining_net,
    }


def _compound_100k(yearly: pd.DataFrame) -> pd.DataFrame:
    eq = CAPITAL
    rows = []
    for rec in yearly.itertuples(index=False):
        start = eq
        eq = eq * (1.0 + float(rec.return_pct) / 100.0)
        rows.append(
            {
                "year": int(rec.year),
                "start_equity_100k": start,
                "return_pct": float(rec.return_pct),
                "end_equity_100k": eq,
            }
        )
    return pd.DataFrame(rows)


def _rebuild_sleeves() -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    futures, cfd = ext._load_sleeves()
    fut_base = ext._basket(futures, ext.PRIMARY_WEIGHTS, "futures_primary")
    cfd_base = ext._basket(cfd, {k: 1 for k in cfd}, "cfd_primary")
    fut50, _ = ext._simulate(
        fut_base,
        portfolio="futures_primary",
        policy="A50",
        capital=50_000.0,
        start=START,
        end=END,
        futures=True,
        semantics="buffered_actual_open",
        target=0.50,
    )
    cfd50, _ = ext._simulate(
        cfd_base,
        portfolio="cfd_primary",
        policy="A50",
        capital=50_000.0,
        start=START,
        end=END,
        futures=False,
        semantics="buffered_actual_open",
        target=0.50,
    )
    mix = cmp._combine_independent(fut50, cfd50, START, END)
    return cmp._calendar_path(fut50, START, END), cmp._calendar_path(cfd50, START, END), mix


def _plots(mix: pd.DataFrame, fut: pd.DataFrame, cfd: pd.DataFrame, ref: pd.DataFrame, yearly: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(13.2, 6.2))
    ax.plot(pd.to_datetime(mix["date"]), mix["equity"], lw=1.3, label="Futures + CFD DD50")
    ax.plot(pd.to_datetime(ref["date"]), ref["equity"], lw=1.1, label="S3 annually rebalanced")
    ax.plot(pd.to_datetime(mix["date"]), mix["stress_equity"], lw=0.9, alpha=0.7, label="Mix stress equity")
    ax.set_title("Futures + CFD DD50 versus annually rebalanced S3")
    ax.set_ylabel("equity (USD)")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity_vs_rebalanced_s3.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13.2, 6.2))
    for frame, name in ((mix, "mix"), (ref, "S3 rebalanced"), (fut, "$50k futures"), (cfd, "$50k CFD")):
        g = _as_indexed(frame)
        peak = g["equity"].cummax()
        ax.plot(g.index, 100.0 * (g["stress_equity"] / peak - 1.0), lw=1.05, label=name)
    ax.set_title("Peak-relative MTM drawdown")
    ax.set_ylabel("percent")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(CHARTS / "drawdown.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(11.5, 5.4))
    ax.bar(yearly["year"].astype(str), yearly["return_pct"], color="#2a6f62")
    ax.axhline(0.0, color="black", lw=0.8)
    ax.set_title("Futures + CFD DD50 calendar-year return")
    ax.set_ylabel("percent")
    ax.grid(axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "yearly_return.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13.2, 5.8))
    ax.plot(pd.to_datetime(fut["date"]), fut["equity"], lw=1.1, label="$50k primary futures A50")
    ax.plot(pd.to_datetime(cfd["date"]), cfd["equity"], lw=1.1, label="$50k CFD A50")
    ax.set_title("Independent mix sleeves")
    ax.set_ylabel("equity (USD)")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(CHARTS / "sleeves.png", dpi=140)
    plt.close(fig)


def _md_table(df: pd.DataFrame, cols: Sequence[str]) -> List[str]:
    header = "| " + " | ".join(cols) + " |"
    sep = "|" + "|".join(["---:" if c != cols[0] else "---" for c in cols]) + "|"
    lines = [header, sep]
    for rec in df.itertuples(index=False):
        vals = []
        mapping = rec._asdict() if hasattr(rec, "_asdict") else dict(zip(df.columns, rec))
        for col in cols:
            v = mapping[col]
            if isinstance(v, float):
                vals.append(f"{v:.2f}")
            else:
                vals.append(str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return lines


def run(*, email: bool, run_id: Optional[str] = None) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    rid = run_id or begin_run(
        run_class="deep_check",
        variant_slug="futures_cfd_mix_dd50_deep_check",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=TRIAL_ID,
        meta={"research_only": True, "capital_usd": CAPITAL},
    )
    try:
        _progress("loading date-aligned mix and rebuilding $50k sleeves")
        mix = _load_aligned("mix_50k_futures_50k_cfd_A50")
        ref = _load_aligned("REF_S3_rotation")
        s3 = _load_aligned("S3_retain_0")
        fut50, cfd50, mix_rebuilt = _rebuild_sleeves()

        mix_met = _full_metrics(mix, CAPITAL)
        ref_met = _full_metrics(ref, CAPITAL)
        fut_met = _full_metrics(fut50, 50_000.0)
        cfd_met = _full_metrics(cfd50, 50_000.0)
        rebuilt_met = _full_metrics(mix_rebuilt, CAPITAL)

        if abs(float(mix_met["terminal_equity"]) - 741985.4777251731) > 2.0:
            raise RuntimeError(f"mix terminal drifted: {mix_met['terminal_equity']}")
        if abs(float(rebuilt_met["terminal_equity"]) - float(mix_met["terminal_equity"])) > 2.0:
            raise RuntimeError("rebuilt mix does not match DATE_ALIGNED_EQUITY")

        mix_year = _year_board(mix, "mix")
        ref_year = _year_board(ref, "REF_S3_rotation")
        s3_year = _year_board(s3, "S3_retain_0")
        fut_year = _year_board(fut50, "futures_50k")
        cfd_year = _year_board(cfd50, "cfd_50k")
        episodes = _drawdown_episodes(mix)
        rolling = _rolling(mix)
        removal = _best_year_removal(mix_year, float(mix_met["terminal_equity"]), CAPITAL)
        compound = _compound_100k(mix_year)

        fut_i = _as_indexed(fut50)
        cfd_i = _as_indexed(cfd50)
        mix_i = _as_indexed(mix)
        sleeve = pd.DataFrame(
            {
                "date": mix_i.index,
                "mix_equity": mix_i["equity"].to_numpy(),
                "futures_equity": fut_i["equity"].reindex(mix_i.index).ffill().to_numpy(),
                "cfd_equity": cfd_i["equity"].reindex(mix_i.index).ffill().to_numpy(),
            }
        )
        sleeve["futures_pnl"] = sleeve["futures_equity"].diff().fillna(0.0)
        sleeve["cfd_pnl"] = sleeve["cfd_equity"].diff().fillna(0.0)
        corr = float(sleeve["futures_pnl"].corr(sleeve["cfd_pnl"]))
        fut_net = float(sleeve["futures_equity"].iloc[-1] - 50_000.0)
        cfd_net = float(sleeve["cfd_equity"].iloc[-1] - 50_000.0)
        mix_net = float(mix_met["net_usd"])

        mix_year.to_csv(HUB / "yearly_breakdown.csv", index=False)
        ref_year.to_csv(HUB / "yearly_rebalanced_s3.csv", index=False)
        s3_year.to_csv(HUB / "yearly_s3_retain0.csv", index=False)
        fut_year.to_csv(HUB / "yearly_futures_50k.csv", index=False)
        cfd_year.to_csv(HUB / "yearly_cfd_50k.csv", index=False)
        episodes.to_csv(HUB / "drawdown_episodes.csv", index=False)
        rolling.to_csv(HUB / "rolling_252d.csv", index=False)
        compound.to_csv(HUB / "compound_100k.csv", index=False)
        sleeve.to_csv(HUB / "sleeve_daily.csv", index=False)
        pd.DataFrame([mix_met]).to_csv(HUB / "full_sample_metrics.csv", index=False)
        pd.DataFrame([removal]).to_csv(HUB / "best_year_removal.csv", index=False)

        _plots(mix, fut50, cfd50, ref, mix_year)

        mix_wins = int((mix_year["return_pct"].to_numpy() > ref_year["return_pct"].to_numpy()).sum())
        neg_years = mix_year.loc[mix_year["return_pct"] < 0, "year"].tolist()
        weakest = mix_year.sort_values("return_pct").iloc[0]
        best = mix_year.sort_values("return_pct", ascending=False).iloc[0]
        worst_roll = rolling.sort_values("return_pct").iloc[0] if not rolling.empty else None
        max_ep = episodes.iloc[0] if not episodes.empty else None

        yearly_lines = [
            "# YEARLY — Futures + CFD DD50",
            "",
            "Window **2021-03-04 → 2025-07-15**. 2021 and 2025 are partial years.",
            "Year return uses prior year-end equity. Stress is year-local peak-relative MTM.",
            "",
            "| Year | Mix return | Mix net | Mix stress | Mix N/S | REF 60/40 return | Mix − REF |",
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for mix_row, ref_row in zip(mix_year.itertuples(index=False), ref_year.itertuples(index=False)):
            yearly_lines.append(
                "| %d | %.1f%% | %s | %s | %.2f | %.1f%% | %+.1f pp |"
                % (
                    int(mix_row.year),
                    float(mix_row.return_pct),
                    _money(float(mix_row.net_usd)),
                    _money(float(mix_row.stress_dd_usd)),
                    float(mix_row.net_over_stress),
                    float(ref_row.return_pct),
                    float(mix_row.return_pct) - float(ref_row.return_pct),
                )
            )
        yearly_lines += [
            "",
            "## Sleeve yearly returns",
            "",
            "| Year | $50k futures | $50k CFD |",
            "|---:|---:|---:|",
        ]
        for fut_row, cfd_row in zip(fut_year.itertuples(index=False), cfd_year.itertuples(index=False)):
            yearly_lines.append(
                "| %d | %.1f%% | %.1f%% |"
                % (int(fut_row.year), float(fut_row.return_pct), float(cfd_row.return_pct))
            )
        yearly_md = "\n".join(yearly_lines) + "\n"
        (HUB / "YEARLY.md").write_text(yearly_md, encoding="utf-8")

        robust = [
            "# ROBUSTNESS_AUDIT — Futures + CFD DD50",
            "",
            "Adapted from the instrument deep-check for a two-pool leveraged portfolio.",
            "",
            "## Full sample",
            "",
            "| Metric | Mix | Rebalanced S3 |",
            "|---|---:|---:|",
            f"| Terminal equity | {_money(float(mix_met['terminal_equity']))} | {_money(float(ref_met['terminal_equity']))} |",
            f"| CAGR | {mix_met['cagr_pct']:.1f}% | {ref_met['cagr_pct']:.1f}% |",
            f"| Max MTM DD | {mix_met['mtm_dd_pct']:.1f}% | {ref_met['mtm_dd_pct']:.1f}% |",
            f"| Stress DD | {_money(float(mix_met['stress_dd_usd']))} | {_money(float(ref_met['stress_dd_usd']))} |",
            f"| Sharpe | {mix_met['sharpe']:.2f} | {ref_met['sharpe']:.2f} |",
            f"| Calmar | {mix_met['calmar']:.2f} | {ref_met['calmar']:.2f} |",
            f"| Time underwater | {int(mix_met['time_underwater_days'])}d | {int(ref_met['time_underwater_days'])}d |",
            "",
            "## Yearly consistency",
            "",
            f"- Negative mix years: **{len(neg_years)} / {len(mix_year)}**" + (f" ({', '.join(str(y) for y in neg_years)})" if neg_years else ""),
            f"- Best year: **{int(best.year)}** {best.return_pct:.1f}% (net {_money(float(best.net_usd))})",
            f"- Weakest year: **{int(weakest.year)}** {weakest.return_pct:.1f}% (net {_money(float(weakest.net_usd))}, year MTM {weakest.mtm_dd_pct:.1f}%)",
            f"- Mix beat rebalanced S3 on calendar return in **{mix_wins} / {len(mix_year)}** years.",
            "",
            "## Diversification",
            "",
            f"- $50k primary futures A50 ends at {_money(float(fut_met['terminal_equity']))} with {fut_met['mtm_dd_pct']:.1f}% MTM DD.",
            f"- $50k CFD A50 ends at {_money(float(cfd_met['terminal_equity']))} with {cfd_met['mtm_dd_pct']:.1f}% MTM DD.",
            f"- Combined mix MTM DD is {mix_met['mtm_dd_pct']:.1f}%.",
            f"- Daily P&L correlation between the two $50k pools: **{corr:.2f}**.",
            f"- Futures pool net {_money(fut_net)} ({100.0 * fut_net / mix_net:.1f}% of mix net); CFD pool net {_money(cfd_net)} ({100.0 * cfd_net / mix_net:.1f}%).",
            "",
            "## Drawdown episodes",
            "",
        ]
        if episodes.empty:
            robust.append("_No underwater episodes._")
        else:
            robust += [
                "| Peak | Trough | Recover | Days | DD |",
                "|---|---|---|---:|---:|",
            ]
            for rec in episodes.itertuples(index=False):
                robust.append(
                    f"| {rec.peak_date} | {rec.trough_date} | {rec.recover_date or 'open'} | {int(rec.days)} | {rec.dd_pct:.1f}% |"
                )
        robust += ["", "## Rolling 252-session windows", ""]
        if worst_roll is None:
            robust.append("_Insufficient history for a 252-session window._")
        else:
            robust.append(
                f"- Worst 252-session return: **{worst_roll.return_pct:.1f}%** ending {pd.Timestamp(worst_roll.end_date).date()} with {worst_roll.mtm_dd_pct:.1f}% window MTM DD."
            )
            robust.append(
                f"- Best 252-session return: **{rolling['return_pct'].max():.1f}%**."
            )
        robust += [
            "",
            "## Best-year removal",
            "",
            f"- Removing **{removal['best_year']}** ({_money(removal['best_year_net_usd'])}) leaves terminal equity {_money(removal['terminal_without_best_year_usd'])} and CAGR {removal['cagr_without_best_year_pct']:.1f}%.",
            "",
            "## Limits",
            "",
            "- CFD results remain provisional because US30 monthly/Monday accounting gaps are unchanged.",
            "- Historical point-in-time margin schedules remain unavailable.",
            "- The mix uses independent $50k pools and is not rebalanced between futures and CFDs.",
            "- $50k MNQ-weekly adaptive DD50 cannot open under the 25% buffer, so this mix uses the primary futures basket.",
            "- This is a historical deep-check of a frozen book, not an independent promotion.",
            "",
            "## Stance",
            "",
            "- Research only. Keep frozen demo strategies running for forward evidence.",
            "- Comparative configuration search on this window is complete.",
            "",
        ]
        robust_md = "\n".join(robust)
        (HUB / "ROBUSTNESS_AUDIT.md").write_text(robust_md, encoding="utf-8")

        summary = "\n".join(
            [
                "# Futures + CFD DD50 deep-check",
                "",
                "## Decision",
                "",
                "**RESEARCH ONLY / PROVISIONAL.** Frozen $50k primary-futures A50 + $50k CFD A50 mix on 2021-03-04 → 2025-07-15.",
                "",
                f"The mix ends at **{_money(float(mix_met['terminal_equity']))} / {mix_met['cagr_pct']:.1f}% CAGR / {mix_met['mtm_dd_pct']:.1f}% max MTM DD / Sharpe {mix_met['sharpe']:.2f} / Calmar {mix_met['calmar']:.2f}**.",
                f"Annually rebalanced S3 ends at **{_money(float(ref_met['terminal_equity']))} / {ref_met['cagr_pct']:.1f}% / {ref_met['mtm_dd_pct']:.1f}% / {ref_met['sharpe']:.2f} / {ref_met['calmar']:.2f}**.",
                "",
                yearly_md,
                robust_md,
            ]
        )
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")

        email_body = "\n".join(
            [
                "potions: Futures + CFD DD50 deep-check",
                "",
                f"Hub: {HUB.relative_to(REPO)}",
                "Book: independent $50k primary futures A50 + $50k CFD A50",
                "Window: 2021-03-04 → 2025-07-15, start $100,000",
                "",
                f"Mix: {_money(float(mix_met['terminal_equity']))} / {mix_met['cagr_pct']:.1f}% CAGR / {mix_met['mtm_dd_pct']:.1f}% DD / Sharpe {mix_met['sharpe']:.2f} / Calmar {mix_met['calmar']:.2f}",
                f"Rebalanced S3: {_money(float(ref_met['terminal_equity']))} / {ref_met['cagr_pct']:.1f}% / {ref_met['mtm_dd_pct']:.1f}% / {ref_met['sharpe']:.2f} / {ref_met['calmar']:.2f}",
                "",
                yearly_md.strip(),
                "",
                "## Robustness snapshot",
                "",
                f"- Negative mix years: {len(neg_years)} / {len(mix_year)}",
                f"- Weakest year: {int(weakest.year)} {weakest.return_pct:.1f}% (year MTM {weakest.mtm_dd_pct:.1f}%)",
                f"- Best year: {int(best.year)} {best.return_pct:.1f}%",
                f"- Mix beat rebalanced S3 on calendar return in {mix_wins}/{len(mix_year)} years",
                f"- $50k futures ends {_money(float(fut_met['terminal_equity']))} / {fut_met['mtm_dd_pct']:.1f}% DD; $50k CFD ends {_money(float(cfd_met['terminal_equity']))} / {cfd_met['mtm_dd_pct']:.1f}% DD",
                f"- Sleeve daily P&L correlation: {corr:.2f}",
                f"- Futures share of mix net: {100.0 * fut_net / mix_net:.1f}%; CFD share: {100.0 * cfd_net / mix_net:.1f}%",
                f"- Max drawdown episode: {max_ep.dd_pct:.1f}% trough {max_ep.trough_date}, recovered {max_ep.recover_date or 'still open'}" if max_ep is not None else "- Max drawdown episode: n/a",
                f"- Worst 252-session return: {worst_roll.return_pct:.1f}% ending {pd.Timestamp(worst_roll.end_date).date()}" if worst_roll is not None else "- Worst 252-session return: n/a",
                f"- Removing {removal['best_year']} leaves terminal {_money(removal['terminal_without_best_year_usd'])} and CAGR {removal['cagr_without_best_year_pct']:.1f}%",
                "",
                "Stance: research only / provisional. Comparative configuration search is closed; frozen demos should collect forward evidence.",
                "Limits: CFD accounting gaps, missing point-in-time margins, selection conditioning.",
                "",
                "S3 Retain 0 and annually rebalanced S3 remain the passive wealth books. Futures and CFD baskets remain the active wealth books.",
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        html = plain_to_html(email_body, title="Futures + CFD DD50 deep-check")
        (HUB / "EMAIL.html").write_text(html, encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "research_only": True,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "mix": mix_met,
                    "rebalanced_s3": ref_met,
                    "hub": str(HUB.relative_to(REPO)),
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

        complete_run(
            rid,
            net_usd=float(mix_met["net_usd"]),
            stress_dd_usd=float(mix_met["stress_dd_usd"]),
            close_mtm_dd_usd=float(mix_met["stress_dd_usd"]),
            ns=float(mix_met["ns"]),
            sharpe=float(mix_met["sharpe"]),
            sortino=float(mix_met["sortino"]),
            calmar=float(mix_met["calmar"]),
            parmar=float(mix_met["calmar"]),
            trades=int(len(mix_year)),
            n_years=int(len(mix_year)),
            avg_yearly_net=float(mix_year["net_usd"].mean()),
            avg_yearly_ns=float(mix_year["net_over_stress"].mean()),
            yearly_csv_path=HUB / "yearly_breakdown.csv",
            equity_curve_path=PARENT / "DATE_ALIGNED_EQUITY.csv",
            notes="Futures + CFD DD50 mix deep-check",
        )

        if email:
            send_email(
                subject="potions: Futures + CFD DD50 deep-check",
                body=email_body,
                html=html,
                attachments=[
                    HUB / "SUMMARY.md",
                    HUB / "YEARLY.md",
                    HUB / "ROBUSTNESS_AUDIT.md",
                    HUB / "yearly_breakdown.csv",
                    CHARTS / "equity_vs_rebalanced_s3.png",
                    CHARTS / "drawdown.png",
                    CHARTS / "yearly_return.png",
                    CHARTS / "sleeves.png",
                ],
            )
            print("email sent", flush=True)
        _progress("deep-check complete")
        return HUB
    except Exception:
        fail_run(rid, traceback.format_exc())
        (HUB / "ERROR.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    run(email=bool(args.email) and not args.no_email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
