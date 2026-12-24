"""Catalog inventory: CSV indicators plus pattern / ICT / entry methods."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parents[2]
CSV_PATH = REPO / "data" / "docs" / "hp_catalog" / "indicator_catalog.csv"

# Mill-ready buckets attached to HP profiles. Titles are mill condition names.
CATALOG_CONDITION_COLS: List[Tuple[str, str]] = [
    ("cat_sma200_align", "Catalog SMA200 vs trade"),
    ("cat_ema_stack_align", "Catalog EMA20/50 stack vs trade"),
    ("cat_sma_cross_regime", "Catalog SMA50/200 regime"),
    ("cat_hma_slope_align", "Catalog HMA slope vs trade"),
    ("cat_kama_slope_align", "Catalog KAMA slope vs trade"),
    ("cat_supertrend_align", "Catalog SuperTrend vs trade"),
    ("cat_psar_align", "Catalog Parabolic SAR vs trade"),
    ("cat_ichimoku_align", "Catalog Ichimoku cloud vs trade"),
    ("cat_adx_regime", "Catalog ADX regime"),
    ("cat_di_align", "Catalog DI vs trade"),
    ("cat_aroon_align", "Catalog Aroon vs trade"),
    ("cat_vortex_align", "Catalog Vortex vs trade"),
    ("cat_chop_regime", "Catalog choppiness regime"),
    ("cat_er_bucket", "Catalog efficiency ratio"),
    ("cat_donchian_break", "Catalog Donchian break vs trade"),
    ("cat_ribbon_align", "Catalog MA ribbon vs trade"),
    ("cat_tsmom_align", "Catalog time-series momentum vs trade"),
    ("cat_alligator_state", "Catalog Alligator state"),
    ("cat_rsi2_bucket", "Catalog RSI2 bucket"),
    ("cat_stoch_bucket", "Catalog Stochastic bucket"),
    ("cat_macd_align", "Catalog MACD hist vs trade"),
    ("cat_cci_bucket", "Catalog CCI bucket"),
    ("cat_willr_bucket", "Catalog Williams %R bucket"),
    ("cat_roc_align", "Catalog ROC vs trade"),
    ("cat_fisher_bucket", "Catalog Fisher bucket"),
    ("cat_impulse_align", "Catalog Elder Impulse vs trade"),
    ("cat_cardwell_align", "Catalog Cardwell RSI vs trade"),
    ("cat_connors_bucket", "Catalog Connors RSI bucket"),
    ("cat_ao_align", "Catalog Awesome Oscillator vs trade"),
    ("cat_bb_pctb", "Catalog Bollinger %B"),
    ("cat_bb_squeeze", "Catalog Bollinger squeeze"),
    ("cat_keltner_state", "Catalog Keltner state"),
    ("cat_ttm_squeeze", "Catalog TTM squeeze"),
    ("cat_nr7", "Catalog NR7"),
    ("cat_inside_bar", "Catalog inside bar"),
    ("cat_ibs_bucket", "Catalog IBS bucket"),
    ("cat_zscore_bucket", "Catalog close z-score"),
    ("cat_natr_bucket", "Catalog NATR rolling percentile"),
    ("cat_cmf_align", "Catalog CMF vs trade"),
    ("cat_mfi_bucket", "Catalog MFI bucket"),
    ("cat_vwap_align", "Catalog session VWAP vs trade"),
    ("cat_relvol_bucket", "Catalog relative volume"),
    ("cat_force_align", "Catalog Force Index vs trade"),
    ("cat_pivot_zone", "Catalog classic pivot zone"),
    ("cat_prior_day_break", "Catalog prior-day high/low break"),
    ("cat_orb30_break", "Catalog opening-range break vs trade"),
    ("cat_ib_break", "Catalog initial-balance break vs trade"),
    ("cat_fib_zone", "Catalog swing Fibonacci zone"),
    ("cat_round_prox", "Catalog round-number proximity"),
    ("cat_swing_structure", "Catalog swing structure"),
    ("cat_bos_align", "Catalog BOS vs trade"),
    ("cat_choch_align", "Catalog CHoCH vs trade"),
    ("cat_fvg_state", "Catalog FVG state vs trade"),
    ("cat_sweep_align", "Catalog liquidity sweep vs trade"),
    ("cat_premium_discount", "Catalog premium/discount vs trade"),
    ("cat_ote_zone", "Catalog OTE zone vs trade"),
    ("cat_eqh_eql", "Catalog equal highs/lows"),
    ("cat_asia_loc", "Catalog Asian range location"),
    ("cat_killzone", "Catalog kill zone"),
    ("cat_candle_signal", "Catalog last candle signal vs trade"),
    ("cat_entry_donchian", "Entry Donchian/Turtle breakout"),
    ("cat_entry_ma_pullback", "Entry MA trend pullback"),
    ("cat_entry_ma_cross", "Entry MA crossover"),
    ("cat_entry_tsmom", "Entry time-series momentum"),
    ("cat_entry_orb", "Entry opening-range breakout"),
    ("cat_entry_p75_break", "Entry P75 range breakout"),
    ("cat_entry_nr_squeeze", "Entry NR/squeeze breakout"),
    ("cat_entry_rsi2_mr", "Entry RSI2 mean reversion"),
    ("cat_entry_ibs_mr", "Entry IBS mean reversion"),
    ("cat_entry_bb_rev", "Entry Bollinger reversion"),
    ("cat_entry_vwap", "Entry VWAP reversion/trend"),
    ("cat_entry_holy_grail", "Entry Raschke Holy Grail"),
    ("cat_entry_failed_bo", "Entry failed breakout"),
    ("cat_entry_turtle_soup", "Entry Turtle Soup"),
    ("cat_entry_2b", "Entry 2B failed break"),
    ("cat_entry_ict_sweep", "Entry ICT sweep+MSS+FVG"),
    ("cat_entry_ote", "Entry ICT OTE"),
    ("cat_entry_ob_retest", "Entry order-block retest"),
    ("cat_entry_gap", "Entry gap and go / fill"),
    ("cat_entry_pullback_value", "Entry pullback to value"),
    ("cat_entry_wyckoff_spring", "Entry Wyckoff spring/upthrust"),
    ("cat_entry_anti", "Entry Raschke 3-10 Anti"),
]

CATALOG_FAMILY: Dict[str, str] = {
    "Catalog SMA200 vs trade": "catalog_trend",
    "Catalog EMA20/50 stack vs trade": "catalog_trend",
    "Catalog SMA50/200 regime": "catalog_trend",
    "Catalog HMA slope vs trade": "catalog_trend",
    "Catalog KAMA slope vs trade": "catalog_trend",
    "Catalog SuperTrend vs trade": "catalog_trend",
    "Catalog Parabolic SAR vs trade": "catalog_trend",
    "Catalog Ichimoku cloud vs trade": "catalog_trend",
    "Catalog ADX regime": "catalog_trend",
    "Catalog DI vs trade": "catalog_trend",
    "Catalog Aroon vs trade": "catalog_trend",
    "Catalog Vortex vs trade": "catalog_trend",
    "Catalog choppiness regime": "catalog_trend",
    "Catalog efficiency ratio": "catalog_trend",
    "Catalog Donchian break vs trade": "catalog_trend",
    "Catalog MA ribbon vs trade": "catalog_trend",
    "Catalog time-series momentum vs trade": "catalog_trend",
    "Catalog Alligator state": "catalog_trend",
    "Catalog RSI2 bucket": "catalog_momentum",
    "Catalog Stochastic bucket": "catalog_momentum",
    "Catalog MACD hist vs trade": "catalog_momentum",
    "Catalog CCI bucket": "catalog_momentum",
    "Catalog Williams %R bucket": "catalog_momentum",
    "Catalog ROC vs trade": "catalog_momentum",
    "Catalog Fisher bucket": "catalog_momentum",
    "Catalog Elder Impulse vs trade": "catalog_momentum",
    "Catalog Cardwell RSI vs trade": "catalog_momentum",
    "Catalog Connors RSI bucket": "catalog_momentum",
    "Catalog Awesome Oscillator vs trade": "catalog_momentum",
    "Catalog Bollinger %B": "catalog_volatility",
    "Catalog Bollinger squeeze": "catalog_volatility",
    "Catalog Keltner state": "catalog_volatility",
    "Catalog TTM squeeze": "catalog_volatility",
    "Catalog NR7": "catalog_volatility",
    "Catalog inside bar": "catalog_volatility",
    "Catalog IBS bucket": "catalog_volatility",
    "Catalog close z-score": "catalog_volatility",
    "Catalog NATR rolling percentile": "catalog_volatility",
    "Catalog CMF vs trade": "catalog_volume",
    "Catalog MFI bucket": "catalog_volume",
    "Catalog session VWAP vs trade": "catalog_volume",
    "Catalog relative volume": "catalog_volume",
    "Catalog Force Index vs trade": "catalog_volume",
    "Catalog classic pivot zone": "catalog_levels",
    "Catalog prior-day high/low break": "catalog_levels",
    "Catalog opening-range break vs trade": "catalog_levels",
    "Catalog initial-balance break vs trade": "catalog_levels",
    "Catalog swing Fibonacci zone": "catalog_levels",
    "Catalog round-number proximity": "catalog_levels",
    "Catalog swing structure": "catalog_structure",
    "Catalog BOS vs trade": "catalog_structure",
    "Catalog CHoCH vs trade": "catalog_structure",
    "Catalog FVG state vs trade": "catalog_ict",
    "Catalog liquidity sweep vs trade": "catalog_ict",
    "Catalog premium/discount vs trade": "catalog_ict",
    "Catalog OTE zone vs trade": "catalog_ict",
    "Catalog equal highs/lows": "catalog_ict",
    "Catalog Asian range location": "catalog_ict",
    "Catalog kill zone": "catalog_time",
    "Catalog last candle signal vs trade": "catalog_candle",
}

for _col, title in CATALOG_CONDITION_COLS:
    if title.startswith("Entry "):
        CATALOG_FAMILY[title] = "catalog_entry"

# Extra catalog rows from the pattern PDF that are not in the 123-row CSV.
PDF_EXTRAS: List[Dict[str, str]] = [
    {"name": "Swing high / low", "family": "Structure", "status": "mill_ready", "notes": "Confirmed k bars late"},
    {"name": "Market structure HH/HL/LH/LL", "family": "Structure", "status": "mill_ready", "notes": "Confirmed swings only"},
    {"name": "BOS", "family": "Structure", "status": "mill_ready", "notes": "Close beyond last confirmed swing"},
    {"name": "CHoCH / MSS", "family": "Structure", "status": "mill_ready", "notes": "MSS requires displacement"},
    {"name": "Displacement", "family": "Structure", "status": "inspect_raw", "notes": "Body vs ATR"},
    {"name": "Fair Value Gap", "family": "ICT", "status": "mill_ready", "notes": "Known at candle 3 close"},
    {"name": "Inverse FVG", "family": "ICT", "status": "inspect_raw", "notes": "Close through FVG"},
    {"name": "Order block", "family": "ICT", "status": "mill_ready", "notes": "Last opposite candle before displacement+BOS"},
    {"name": "Breaker / mitigation / rejection / propulsion / vacuum", "family": "ICT", "status": "proxy", "notes": "Causal proxies on confirmed structure"},
    {"name": "Liquidity pools / EQH / EQL", "family": "ICT", "status": "mill_ready", "notes": "Confirmed swings within ATR tolerance"},
    {"name": "Liquidity sweep", "family": "ICT", "status": "mill_ready", "notes": "Trade through pool, close back"},
    {"name": "Premium / discount / OTE / dealing range", "family": "ICT", "status": "mill_ready", "notes": "Last confirmed swing range"},
    {"name": "Kill zones / Silver Bullet / Judas / AMD / Asian range", "family": "ICT", "status": "mill_ready", "notes": "Clock + range; Silver Bullet is inspect flag"},
    {"name": "NDOG / NWOG / true day open / IPDA", "family": "ICT", "status": "inspect_raw", "notes": "Prior close vs open; 20/40/60d extremes"},
    {"name": "SMT divergence", "family": "ICT", "status": "needs_pair", "notes": "Needs a correlated second series"},
    {"name": "Turtle soup / 2B / failed breakout", "family": "Price action", "status": "mill_ready", "notes": "Causal failed-break flags"},
    {"name": "Chart patterns (H&S, triangles, flags, cup, harmonics, Elliott, Wolfe)", "family": "Chart patterns", "status": "proxy", "notes": "Confirmed-swing proxies; full discretionary labels stay inspect-only"},
    {"name": "Wyckoff spring / upthrust", "family": "Chart patterns", "status": "mill_ready", "notes": "Range break that closes back inside"},
    {"name": "Candlestick patterns", "family": "Candles", "status": "mill_ready", "notes": "Known at candle close"},
    {"name": "Entry systems in catalog PDF", "family": "Entries", "status": "mill_ready", "notes": "Setup-present flags vs trade side"},
    {"name": "Pairs / spread mean reversion", "family": "Entries", "status": "needs_pair", "notes": "Needs second series"},
    {"name": "Cross-sectional momentum / dollar-cost ladder / triple barrier", "family": "Entries", "status": "inspect_only", "notes": "Portfolio or labeling tools, not entry-asof buckets"},
    {"name": "Delta / cumulative delta", "family": "Volume", "status": "needs_data", "notes": "Needs bid/ask volume"},
    {"name": "Open interest change", "family": "Volume", "status": "needs_data", "notes": "Needs OI series"},
    {"name": "Renko / Range bars / Point & Figure", "family": "Trend", "status": "inspect_only", "notes": "Alternate chart types, not mill clocks"},
]


def _csv_rows() -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    if not CSV_PATH.exists():
        return rows
    with CSV_PATH.open(newline="", encoding="utf-8") as fh:
        for rec in csv.DictReader(fh):
            name = (rec.get("name") or "").strip()
            family = (rec.get("family") or "").strip()
            status = "mill_ready"
            notes = (rec.get("typical_use") or "").strip()
            if name in {"Delta / cumulative delta", "Open interest change"}:
                status = "needs_data"
            elif name in {"Renko / Range bars", "Point & Figure", "ZigZag"}:
                status = "inspect_only"
            elif name in {"Hurst exponent", "Mesa Sine Wave (Ehlers)", "Volume profile / POC / VAH / VAL", "Anchored VWAP"}:
                status = "proxy"
            rows.append(
                {
                    "name": name,
                    "family": family,
                    "status": status,
                    "notes": notes,
                    "source": "indicator_catalog.csv",
                }
            )
    return rows


def catalog_inventory() -> List[Dict[str, str]]:
    items = _csv_rows()
    for extra in PDF_EXTRAS:
        row = dict(extra)
        row["source"] = "indicator_pattern_catalog.pdf"
        items.append(row)
    return items


CATALOG_ITEMS = catalog_inventory()
