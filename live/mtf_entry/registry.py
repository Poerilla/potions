"""Build ENTRY_PATTERN_REGISTRY from the indicator CSV and pattern PDF."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, Iterable, List

REPO = Path(__file__).resolve().parents[2]
CSV_PATH = REPO / "data" / "docs" / "hp_catalog" / "indicator_catalog.csv"
PDF_PATH = REPO / "data" / "docs" / "hp_catalog" / "indicator_pattern_catalog.pdf"

REGISTRY_COLUMNS = [
    "pattern_id",
    "name",
    "source",
    "family",
    "subfamily",
    "role",
    "causal_definition",
    "required_inputs",
    "warmup_bars",
    "directional_interpretation",
    "signal_availability",
    "entry_order_types",
    "structural_stop",
    "retest_level",
    "applicable_instruments",
    "applicable_timeframes",
    "implementation_status",
    "unit_test_status",
    "pass1_representative",
    "assumptions",
    "reject_reason",
]

# Measurement / smoothing / sizing / classification. No standalone entry invented.
MEASUREMENT = {
    "SMA",
    "EMA",
    "WMA",
    "DEMA",
    "TEMA",
    "TRIMA",
    "HMA (Hull)",
    "ZLEMA",
    "VIDYA",
    "VWMA",
    "Wilder smoothing (RMA)",
    "Linear regression / TSF",
    "Linreg slope / R-squared",
    "True Range",
    "ATR",
    "NATR / ATR%",
    "Historical volatility",
    "Parkinson / Garman-Klass / Yang-Zhang",
    "Chaikin Volatility",
    "Ulcer Index",
    "Standard deviation / variance / std error",
    "Bollinger %B",
    "Bollinger BandWidth",
    "ADX / +DI / -DI",
    "ADXR",
    "Choppiness Index",
    "Vertical Horizontal Filter",
    "Efficiency Ratio",
    "Hurst exponent",
    "Variance ratio",
    "Moving-average ribbon",
    "Average Daily Range (ADR)",
    "Relative volume",
    "Ease of Movement",
    "Volume Oscillator",
    "Market Facilitation Index",
    "Rolling beta / correlation",
    "Seasonality / time-of-day stats",
    "Distance from MA in ATRs",
    "Detrended Price Oscillator",
    "Forecast Oscillator",
    "Qstick",
    "Balance of Power",
    "Accelerator Oscillator",
    "PPO",
    "APO",
    "CMO (Chande)",
    "Stochastic RSI",
    "Aroon Up/Down/Osc",
    "Alligator (Williams)",
    "Ehlers Super Smoother",
}

RISK_TOOLS = {
    "ATR trailing stop / Chandelier",
    "Parabolic SAR",
}

CONTEXT = {
    "Ichimoku Cloud",
    "SMA crossover (golden/death)",
    "Time-series momentum",
    "Elder Impulse",
    "DMI trend strength + RSI regime (Cardwell)",
    "KAMA",
    "Supertrend",
    "Vortex Indicator",
    "Mass Index",
    "NVI / PVI",
    "Relative strength vs index",
    "Heikin-Ashi",
}

NEEDS_DATA = {
    "Delta / cumulative delta": "needs bid/ask volume",
    "Open interest change": "needs open-interest series",
}

INSPECT_ONLY = {
    "Renko / Range bars": "alternate chart type; trading synthetic brick prices is prohibited",
    "Point & Figure": "alternate chart type; not an executable bar clock",
    "ZigZag": "repaints; swings may be used only after confirmation delay",
    "Volume profile / POC / VAH / VAL": "needs a frozen causal session profile definition",
    "Heikin-Ashi": "smoothed candles; fills must use real OHLC prices",
}

# Frozen causal trigger / complete-system interpretations.
CSV_TRIGGERS: Dict[str, Dict[str, str]] = {
    "Donchian Channel": {
        "role": "complete_system",
        "def": "Long when completed close > prior 20-bar high; short when completed close < prior 20-bar low. Channel uses shift(1).",
        "orders": "E3 stop at prior extreme; E1 market after close confirmation",
        "stop": "opposite Donchian extreme or confirming-bar extreme",
        "retest": "broken Donchian edge",
        "warmup": "21",
        "pass1": "yes",
        "dir": "breakout direction",
    },
    "Keltner Channel": {
        "role": "trigger",
        "def": "Keltner squeeze release: prior bar BB inside KC, current completed close beyond KC band in parent direction.",
        "orders": "E1 market; E3 stop beyond squeeze bar",
        "stop": "squeeze-bar extreme",
        "retest": "",
        "warmup": "20",
        "pass1": "yes",
        "dir": "release direction aligned to parent",
    },
    "Bollinger Bands": {
        "role": "trigger",
        "def": "Rejection: completed close re-enters after a close beyond the 20,2 band. Squeeze: bandwidth at 100-bar low then close beyond band.",
        "orders": "E1 market after confirmation close",
        "stop": "rejection-bar extreme",
        "retest": "",
        "warmup": "20",
        "pass1": "yes",
        "dir": "re-entry toward mid for rejection; expansion direction for squeeze",
    },
    "Parabolic SAR": {
        "role": "trigger",
        "def": "SAR flip on completed bar: long when SAR moves from above price to below; short the mirror. AF 0.02/0.2.",
        "orders": "E1 market after flip close",
        "stop": "SAR value on confirming bar",
        "retest": "",
        "warmup": "5",
        "pass1": "no",
        "dir": "flip direction",
    },
    "Supertrend": {
        "role": "trigger",
        "def": "Supertrend 10,3 direction flip on completed close through the active band.",
        "orders": "E1 market after flip close",
        "stop": "active Supertrend band",
        "retest": "Supertrend band",
        "warmup": "11",
        "pass1": "yes",
        "dir": "new Supertrend direction",
    },
    "RSI": {
        "role": "trigger",
        "def": "RSI(14) reclaim: long when RSI crosses back above 30; short when RSI crosses back below 70. Completed bar.",
        "orders": "E1 market after reclaim close",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "15",
        "pass1": "yes",
        "dir": "reclaim direction; used only with parent direction",
    },
    "Connors RSI": {
        "role": "trigger",
        "def": "Connors RSI < 10 long / > 90 short on completed bar, parent-aligned.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "100",
        "pass1": "no",
        "dir": "mean-reversion toward parent if parent is trend campaign; otherwise standalone MR",
    },
    "Stochastic (%K/%D)": {
        "role": "trigger",
        "def": "Stochastic 14,3 reclaim: long %K crosses above 20; short %K crosses below 80.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "17",
        "pass1": "yes",
        "dir": "reclaim direction",
    },
    "Williams %R": {
        "role": "trigger",
        "def": "Williams %R reclaim: long crosses back above -80; short crosses back below -20.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "15",
        "pass1": "yes",
        "dir": "reclaim direction",
    },
    "MACD": {
        "role": "trigger",
        "def": "MACD 12/26/9 signal-line cross on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "35",
        "pass1": "yes",
        "dir": "cross direction",
    },
    "Rate of change (ROC)": {
        "role": "trigger",
        "def": "ROC(10) zero-line cross on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "11",
        "pass1": "yes",
        "dir": "cross direction",
    },
    "Momentum": {
        "role": "trigger",
        "def": "Momentum(10) zero-line cross on completed bar. Same mechanism family as ROC.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "11",
        "pass1": "no",
        "dir": "cross direction",
    },
    "CCI": {
        "role": "trigger",
        "def": "CCI(20) cross back through +/-100 toward zero after an extreme, completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "21",
        "pass1": "yes",
        "dir": "reclaim direction",
    },
    "TRIX": {
        "role": "trigger",
        "def": "TRIX(15) zero-line cross on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "45",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Awesome Oscillator": {
        "role": "trigger",
        "def": "AO zero-line cross on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "34",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Ultimate Oscillator": {
        "role": "trigger",
        "def": "UO crosses back above 30 / below 70 on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "28",
        "pass1": "no",
        "dir": "reclaim direction",
    },
    "Fisher Transform": {
        "role": "trigger",
        "def": "Fisher(10) turns up from below -1.5 or down from above +1.5 on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "12",
        "pass1": "yes",
        "dir": "turn direction",
    },
    "Know Sure Thing (KST)": {
        "role": "trigger",
        "def": "KST signal-line cross on completed bar. Canonical ROC 10/15/20/30 smoothed 10/10/10/15.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "45",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Coppock Curve": {
        "role": "trigger",
        "def": "Coppock zero-line cross up on completed bar. Long-horizon; sparse on M1 parent windows.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "30",
        "pass1": "no",
        "dir": "cross up = long; short not defined by original Coppock buy rule",
    },
    "Elder Ray": {
        "role": "trigger",
        "def": "Bull power crosses above 0 after being negative while parent long; bear-power mirror for shorts.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "EMA13",
        "warmup": "14",
        "pass1": "no",
        "dir": "power reclaim",
    },
    "Schaff Trend Cycle": {
        "role": "trigger",
        "def": "STC crosses above 25 / below 75 on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "50",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Mesa Sine Wave (Ehlers)": {
        "role": "trigger",
        "def": "Lead-sine cross. Hilbert period estimator frozen as a  causal proxy using even/odd  detrended price; rejected if phase cannot be reproduced.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "40",
        "pass1": "no",
        "dir": "lead cross",
        "status": "proxy",
        "assumptions": "PDF/CSV give conceptual Hilbert formulas; implementation uses a documented even-odd proxy, not discretionary cycle counts.",
    },
    "Ehlers Instantaneous Trendline": {
        "role": "context",
        "def": "Catalog cites Cybernetic Analysis formulas without a complete executable specification.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "",
        "pass1": "no",
        "dir": "",
        "status": "rejected_ambiguous",
        "reject": "incomplete specification; cannot freeze a causal trigger without inventing the missing recurrence",
    },
    "Laguerre RSI": {
        "role": "trigger",
        "def": "Laguerre RSI gamma 0.5 crosses above 0.2 / below 0.8.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "10",
        "pass1": "no",
        "dir": "reclaim direction",
    },
    "Z-score": {
        "role": "trigger",
        "def": "Z-score(20) re-enters from beyond +/-2 on completed close.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "21",
        "pass1": "yes",
        "dir": "reversion toward mean, taken only if aligned with parent",
    },
    "Percent rank / IBS": {
        "role": "trigger",
        "def": "IBS < 0.2 long / IBS > 0.8 short on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "1",
        "pass1": "yes",
        "dir": "IBS reversion, parent-aligned only",
    },
    "Narrow Range NR4/NR7": {
        "role": "complete_system",
        "def": "NR7 bar identified on completion; entry is a stop through that bar's high/low on a later bar.",
        "orders": "E3 stop-entry",
        "stop": "opposite NR7 extreme",
        "retest": "",
        "warmup": "7",
        "pass1": "yes",
        "dir": "breakout direction",
    },
    "Inside / outside bar": {
        "role": "complete_system",
        "def": "Inside bar: later stop through mother-bar high/low. Outside-bar continuation: close beyond prior extreme in parent direction.",
        "orders": "E3 inside-bar stop; E1 outside-bar market",
        "stop": "mother-bar or outside-bar extreme",
        "retest": "",
        "warmup": "2",
        "pass1": "yes",
        "dir": "break / continuation direction",
    },
    "Daily P75 range (project-style)": {
        "role": "complete_system",
        "def": "Project causal expanding SuperTrend-leg P75 range; close beyond range arms the parent campaign.",
        "orders": "E0 original retest limit; nested LTF P75 as E1/E3",
        "stop": "opposite range edge",
        "retest": "broken range edge",
        "warmup": "min_legs=10 SuperTrend legs",
        "pass1": "yes",
        "dir": "breakout direction",
    },
    "Squeeze (TTM)": {
        "role": "complete_system",
        "def": "TTM squeeze: BB inside KC, then first completed close outside KC in parent direction.",
        "orders": "E1 market; E3 stop beyond squeeze range",
        "stop": "squeeze-range extreme",
        "retest": "",
        "warmup": "20",
        "pass1": "yes",
        "dir": "release direction",
    },
    "OBV": {
        "role": "trigger",
        "def": "Parent-aligned confirmation: 10-bar OBV slope sign matches parent and close is in parent direction. Volume must be present.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "11",
        "pass1": "yes",
        "dir": "parent direction when OBV agrees",
        "assumptions": "OBV has no canonical standalone entry; frozen as a volume-confirmation trigger only.",
    },
    "A/D Line (Chaikin)": {
        "role": "context",
        "def": "Chaikin A/D slope as accumulation context. No standalone entry invented.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "2",
        "pass1": "no",
        "dir": "slope",
    },
    "Chaikin Oscillator": {
        "role": "trigger",
        "def": "Chaikin oscillator zero-line cross on completed bar when volume is present.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "10",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Chaikin Money Flow": {
        "role": "trigger",
        "def": "CMF(20) crosses above 0 for longs / below 0 for shorts.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "20",
        "pass1": "yes",
        "dir": "cross direction",
    },
    "MFI": {
        "role": "trigger",
        "def": "MFI(14) reclaim: long crosses back above 20; short crosses back below 80.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "15",
        "pass1": "yes",
        "dir": "reclaim direction",
    },
    "VWAP": {
        "role": "trigger",
        "def": "Session VWAP reclaim: completed close crosses back through session VWAP in parent direction. Session = NY calendar date.",
        "orders": "E1 market; E2 limit at VWAP",
        "stop": "confirming-bar extreme",
        "retest": "session VWAP",
        "warmup": "session start",
        "pass1": "yes",
        "dir": "reclaim direction",
    },
    "Anchored VWAP": {
        "role": "complete_system",
        "def": "VWAP anchored at the parent opportunity arm timestamp; retest is a touch of AVWAP that closes back in parent direction.",
        "orders": "E2 limit at AVWAP; E1 market on reclaim close",
        "stop": "retest-bar extreme",
        "retest": "anchored VWAP",
        "warmup": "anchor",
        "pass1": "yes",
        "dir": "parent direction",
        "assumptions": "Anchor is the parent arm event, frozen at arm time. No retrospective swing anchor.",
    },
    "VWAP bands": {
        "role": "trigger",
        "def": "Close re-enters from outside VWAP +/- 2 volume-weighted stdev.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "session start",
        "pass1": "no",
        "dir": "reversion, parent-aligned only",
    },
    "Force Index": {
        "role": "trigger",
        "def": "Force Index EMA13 zero-line cross with parent direction.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "14",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Klinger Volume Oscillator": {
        "role": "trigger",
        "def": "Klinger signal-line cross. Volume force uses completed bars only.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "55",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Williams AD": {
        "role": "context",
        "def": "Williams accumulation/distribution as context. No standalone entry invented.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "2",
        "pass1": "no",
        "dir": "",
    },
    "Pivot points (classic)": {
        "role": "trigger",
        "def": "Prior-session classic pivot reclaim: completed close back through P in parent direction.",
        "orders": "E1 market; E2 limit at P",
        "stop": "confirming-bar extreme",
        "retest": "pivot P",
        "warmup": "prior session",
        "pass1": "no",
        "dir": "reclaim direction",
    },
    "Camarilla / Woodie / Fibonacci pivots": {
        "role": "context",
        "def": "Pivot variants as levels. Pass-1 uses prior-period high/low reclaim instead of combining pivot families.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "prior session",
        "pass1": "no",
        "dir": "",
    },
    "Fibonacci retracement": {
        "role": "complete_system",
        "def": "After parent arm, freeze last confirmed impulse swing; 61.8% retrace is the retest level. Limit only after the impulse is confirmed.",
        "orders": "E2 limit at 61.8%",
        "stop": "beyond impulse origin",
        "retest": "61.8% retracement",
        "warmup": "confirmed swings k=2",
        "pass1": "yes",
        "dir": "parent / impulse direction",
        "assumptions": "Impulse anchors freeze at parent arm. No retrospective swing selection.",
    },
    "Fibonacci extension": {
        "role": "risk",
        "def": "Extension levels are targets, not entries.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "confirmed swings",
        "pass1": "no",
        "dir": "",
    },
    "Previous day/week/month H L C": {
        "role": "trigger",
        "def": "Prior-day high/low reclaim: trade through the prior extreme then close back through it in parent direction.",
        "orders": "E1 market; E2 limit at the prior level",
        "stop": "sweep extreme",
        "retest": "prior-day high/low",
        "warmup": "prior session",
        "pass1": "yes",
        "dir": "reclaim direction",
    },
    "Opening range (ORB)": {
        "role": "complete_system",
        "def": "NY opening range: indices/FX 09:30-10:00; metals 08:20-08:50. Breakout on completed close beyond OR.",
        "orders": "E3 stop at OR edge; E1 market after close",
        "stop": "opposite OR edge",
        "retest": "OR edge",
        "warmup": "OR window",
        "pass1": "yes",
        "dir": "breakout direction",
        "assumptions": "Session clocks frozen before replay. Gold uses COMEX-style 08:20-08:50 NY rather than equity RTH.",
    },
    "Initial balance": {
        "role": "complete_system",
        "def": "First cash hour high/low; close beyond IB.",
        "orders": "E1/E3",
        "stop": "opposite IB edge",
        "retest": "IB edge",
        "warmup": "60 minutes",
        "pass1": "no",
        "dir": "breakout direction",
    },
    "Round numbers / psychological levels": {
        "role": "context",
        "def": "Proximity to round numbers is a location feature, not a standalone entry.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "1",
        "pass1": "no",
        "dir": "",
    },
    "Swing high/low (pivot)": {
        "role": "context",
        "def": "k=2 swing, known only at confirmation bar i+k.",
        "orders": "",
        "stop": "confirmed swing",
        "retest": "",
        "warmup": "5",
        "pass1": "no",
        "dir": "",
    },
    "Fractals (Williams)": {
        "role": "context",
        "def": "5-bar fractal confirmed two bars later.",
        "orders": "",
        "stop": "fractal extreme",
        "retest": "",
        "warmup": "5",
        "pass1": "no",
        "dir": "",
    },
    "Gann swing": {
        "role": "context",
        "def": "Gann swing with inside-bar continuation. Used as structure context; 1-2-3 is the registered entry.",
        "orders": "",
        "stop": "",
        "retest": "",
        "warmup": "3",
        "pass1": "no",
        "dir": "",
        "status": "proxy",
    },
    "KAMA": {
        "role": "trigger",
        "def": "KAMA(10,2,30) slope sign change on completed bar, parent-aligned.",
        "orders": "E1 market",
        "stop": "KAMA value",
        "retest": "KAMA",
        "warmup": "11",
        "pass1": "yes",
        "dir": "new KAMA slope",
    },
    "Relative Vigor Index": {
        "role": "trigger",
        "def": "RVI signal-line cross on completed bar.",
        "orders": "E1 market",
        "stop": "confirming-bar extreme",
        "retest": "",
        "warmup": "14",
        "pass1": "no",
        "dir": "cross direction",
    },
    "Gap size": {
        "role": "trigger",
        "def": "Gap and go: open gap > 0.5 ATR with completed first-bar continuation. Gap fill is the opposite fade and is not mixed into the same trial.",
        "orders": "E1 market after first completed bar",
        "stop": "gap-bar extreme",
        "retest": "",
        "warmup": "15",
        "pass1": "no",
        "dir": "gap direction",
    },
}

PDF_ITEMS: List[Dict[str, str]] = [
    {"name": "Doji", "family": "Candles", "role": "context", "def": "Body <= 10% of range. Indecision context, not a standalone directional entry.", "orders": "", "stop": "", "retest": "", "warmup": "1", "pass1": "no", "dir": "none", "status": "implemented"},
    {"name": "Hammer / Hanging man", "family": "Candles", "role": "trigger", "def": "Lower wick >= 2*body, upper wick <= 30% of range, after a 5-bar decline for hammer. Hanging man is the same shape after an advance and is not treated as a long.", "orders": "E1", "stop": "hammer low", "retest": "", "warmup": "6", "pass1": "yes", "dir": "hammer=long; shooting-star mirror=short", "status": "implemented"},
    {"name": "Inverted hammer / Shooting star", "family": "Candles", "role": "trigger", "def": "Upper wick >= 2*body, lower wick <= 30% of range, after a 5-bar advance for shooting star.", "orders": "E1", "stop": "star high", "retest": "", "warmup": "6", "pass1": "yes", "dir": "shooting star=short", "status": "implemented"},
    {"name": "Marubozu", "family": "Candles", "role": "trigger", "def": "Body >= 95% of range; direction is candle colour.", "orders": "E1", "stop": "marubozu extreme", "retest": "", "warmup": "1", "pass1": "yes", "dir": "candle colour", "status": "implemented"},
    {"name": "Spinning top", "family": "Candles", "role": "context", "def": "Small body with shadows both sides. Context only.", "orders": "", "stop": "", "retest": "", "warmup": "1", "pass1": "no", "dir": "none", "status": "implemented"},
    {"name": "Bullish/bearish engulfing", "family": "Candles", "role": "trigger", "def": "Current body engulfs prior opposite body.", "orders": "E1", "stop": "engulfing extreme", "retest": "", "warmup": "2", "pass1": "yes", "dir": "engulfing direction", "status": "implemented"},
    {"name": "Harami / Harami cross", "family": "Candles", "role": "trigger", "def": "Current body inside prior body; colour opposite. Cross requires doji child.", "orders": "E1", "stop": "mother-bar extreme", "retest": "", "warmup": "2", "pass1": "no", "dir": "child colour", "status": "implemented"},
    {"name": "Piercing line / Dark cloud cover", "family": "Candles", "role": "trigger", "def": "Second candle closes past midpoint of first body, opposite colour.", "orders": "E1", "stop": "two-bar extreme", "retest": "", "warmup": "2", "pass1": "no", "dir": "second candle", "status": "implemented"},
    {"name": "Morning / Evening star", "family": "Candles", "role": "trigger", "def": "Three-bar star: long first body, small middle, third close beyond first midpoint.", "orders": "E1", "stop": "star extreme", "retest": "", "warmup": "3", "pass1": "yes", "dir": "third candle", "status": "implemented"},
    {"name": "Three white soldiers / three black crows", "family": "Candles", "role": "trigger", "def": "Three consecutive same-colour closes, each close beyond the prior close.", "orders": "E1", "stop": "first bar extreme", "retest": "", "warmup": "3", "pass1": "yes", "dir": "sequence direction", "status": "implemented"},
    {"name": "Tweezer tops/bottoms", "family": "Candles", "role": "trigger", "def": "Two bars with highs/lows within 0.05 ATR.", "orders": "E1", "stop": "tweezer extreme", "retest": "", "warmup": "15", "pass1": "no", "dir": "top=short bottom=long", "status": "implemented"},
    {"name": "Pin bar", "family": "Candles", "role": "trigger", "def": "Rejection wick >= 2/3 of range.", "orders": "E1", "stop": "pin extreme", "retest": "", "warmup": "1", "pass1": "yes", "dir": "bull pin=long; bear pin=short", "status": "implemented"},
    {"name": "Outside bar / inside bar / 2-bar reversal", "family": "Candles", "role": "trigger", "def": "Outside bar close beyond prior range in parent direction is continuation. Inside bar uses stop-entry.", "orders": "E1/E3", "stop": "signal-bar extreme", "retest": "", "warmup": "2", "pass1": "yes", "dir": "break direction", "status": "implemented"},
    {"name": "Key reversal day", "family": "Candles", "role": "trigger", "def": "New extreme versus prior bar, then close back through prior close.", "orders": "E1", "stop": "reversal extreme", "retest": "", "warmup": "2", "pass1": "no", "dir": "close direction", "status": "implemented"},
    {"name": "Kicker", "family": "Candles", "role": "trigger", "def": "Opposite-colour gap beyond prior high/low.", "orders": "E1", "stop": "kicker extreme", "retest": "", "warmup": "2", "pass1": "no", "dir": "gap direction", "status": "implemented"},
    {"name": "Belt hold", "family": "Candles", "role": "trigger", "def": "Open at extreme, body >= 60% of range, close in belt direction.", "orders": "E1", "stop": "belt extreme", "retest": "", "warmup": "1", "pass1": "no", "dir": "belt colour", "status": "implemented"},
    {"name": "Three inside/outside up/down", "family": "Candles", "role": "trigger", "def": "Harami or engulfing plus a third confirming close.", "orders": "E1", "stop": "pattern extreme", "retest": "", "warmup": "3", "pass1": "no", "dir": "confirmation direction", "status": "implemented"},
    {"name": "Rising/falling three methods", "family": "Candles", "role": "trigger", "def": "Long candle, up to three small counter candles inside its range, then continuation close.", "orders": "E1", "stop": "first candle extreme", "retest": "", "warmup": "5", "pass1": "no", "dir": "continuation", "status": "proxy"},
    {"name": "Abandoned baby", "family": "Candles", "role": "trigger", "def": "Doji gapped away from both neighbours.", "orders": "E1", "stop": "baby extreme", "retest": "", "warmup": "3", "pass1": "no", "dir": "reversal", "status": "implemented"},
    {"name": "Tasuki gap", "family": "Candles", "role": "trigger", "def": "Gap continuation with partial fill that does not close the gap.", "orders": "E1", "stop": "gap origin", "retest": "", "warmup": "3", "pass1": "no", "dir": "gap direction", "status": "implemented"},
    {"name": "Fair Value Gap", "family": "ICT", "role": "complete_system", "def": "Bullish FVG when low[t] > high[t-2]; known at candle 3 close. Retest is a later touch of the gap that holds.", "orders": "E2 limit at FVG edge; E1 on hold close", "stop": "beyond FVG", "retest": "FVG proximal edge", "warmup": "3", "pass1": "yes", "dir": "gap direction", "status": "implemented"},
    {"name": "Inverse FVG", "family": "ICT", "role": "trigger", "def": "Close through a previously open FVG; the gap inverts.", "orders": "E1", "stop": "beyond inverted gap", "retest": "inverted FVG", "warmup": "4", "pass1": "no", "dir": "close-through direction", "status": "implemented"},
    {"name": "Order block", "family": "ICT", "role": "complete_system", "def": "Last opposite candle before displacement+BOS. Retest of OB mean/threshold after the block is known.", "orders": "E2 limit at OB mean", "stop": "beyond OB", "retest": "OB mean threshold", "warmup": "displacement+BOS", "pass1": "yes", "dir": "BOS direction", "status": "implemented"},
    {"name": "Breaker / mitigation / rejection / propulsion / vacuum", "family": "ICT", "role": "trigger", "def": "Causal proxies: failed OB that flips is a breaker; vacuum is a gap > 0.5 ATR. Full discretionary labels remain inspect-only.", "orders": "E1/E2", "stop": "block extreme", "retest": "block", "warmup": "structure", "pass1": "no", "dir": "structure direction", "status": "proxy"},
    {"name": "Liquidity sweep", "family": "ICT", "role": "trigger", "def": "Trade through last confirmed swing then close back inside.", "orders": "E1", "stop": "sweep extreme", "retest": "", "warmup": "swings k=2", "pass1": "yes", "dir": "reclaim direction", "status": "implemented"},
    {"name": "MSS / CHoCH", "family": "ICT", "role": "trigger", "def": "CHoCH is a close through the last confirmed opposing swing after HH/HL or LH/LL. MSS additionally requires displacement body >= 1.5 ATR and body/range >= 0.7.", "orders": "E1", "stop": "displacement origin / last swing", "retest": "", "warmup": "structure", "pass1": "yes", "dir": "structure break", "status": "implemented"},
    {"name": "BOS", "family": "Structure", "role": "trigger", "def": "Completed close beyond last confirmed swing high/low.", "orders": "E1; E3 stop beyond swing", "stop": "opposite last swing", "retest": "broken swing", "warmup": "swings k=2", "pass1": "yes", "dir": "break direction", "status": "implemented"},
    {"name": "OTE", "family": "ICT", "role": "complete_system", "def": "After a confirmed impulse, 62-79% retrace of the dealing range. Limit at 70.5% midpoint of the OTE band.", "orders": "E2", "stop": "beyond impulse origin", "retest": "OTE zone", "warmup": "confirmed swings", "pass1": "yes", "dir": "impulse direction", "status": "implemented"},
    {"name": "Premium / discount / dealing range", "family": "ICT", "role": "context", "def": "Last confirmed swing range midpoint. Location context, not a standalone entry.", "orders": "", "stop": "", "retest": "equilibrium", "warmup": "swings", "pass1": "no", "dir": "", "status": "implemented"},
    {"name": "Equal highs / equal lows", "family": "ICT", "role": "context", "def": "Confirmed swings within 0.15 ATR. Pool context for sweeps.", "orders": "", "stop": "", "retest": "", "warmup": "swings", "pass1": "no", "dir": "", "status": "implemented"},
    {"name": "Kill zones / Silver Bullet / Judas / AMD / Asian range", "family": "ICT", "role": "context", "def": "Clock windows and Asian range location. Judas is a kill-zone sweep and is tested via the sweep trigger plus clock, not as a separate first-pass family.", "orders": "", "stop": "", "retest": "", "warmup": "session", "pass1": "no", "dir": "", "status": "implemented"},
    {"name": "SMT divergence", "family": "ICT", "role": "trigger", "def": "Requires a correlated second series. Not fabricated.", "orders": "", "stop": "", "retest": "", "warmup": "", "pass1": "yes", "dir": "", "status": "needs_pair", "reject": "needs correlated pair series aligned on the same clock"},
    {"name": "ICT liquidity sweep + MSS + FVG", "family": "ICT", "role": "complete_system", "def": "Composite: sweep of confirmed pool, then MSS with displacement, then FVG in discount/premium. Treated as one registered system, not three independent first-pass trials.", "orders": "E2 at FVG after the sequence", "stop": "beyond sweep", "retest": "FVG", "warmup": "structure", "pass1": "no", "dir": "post-sweep MSS direction", "status": "implemented", "assumptions": "Sequence order is causal and frozen. First pass tests the legs independently; the composite is a later pass."},
    {"name": "Double top / bottom", "family": "Chart patterns", "role": "complete_system", "def": "Two confirmed swings within 0.5 ATR; trigger is close through the intervening trough/peak.", "orders": "E1/E3", "stop": "beyond second peak/trough", "retest": "neckline", "warmup": "swings", "pass1": "yes", "dir": "neckline break", "status": "proxy"},
    {"name": "Head and shoulders / inverse", "family": "Chart patterns", "role": "complete_system", "def": "Three confirmed peaks, middle highest, shoulders within tolerance; trigger close through neckline from the troughs.", "orders": "E1/E3", "stop": "beyond right shoulder", "retest": "neckline", "warmup": "swings", "pass1": "yes", "dir": "neckline break", "status": "proxy"},
    {"name": "Rectangle / range", "family": "Chart patterns", "role": "complete_system", "def": "20-bar range width < 4 ATR with repeated tests; close beyond range.", "orders": "E3/E1", "stop": "opposite range edge", "retest": "broken edge", "warmup": "20", "pass1": "yes", "dir": "breakout", "status": "proxy"},
    {"name": "Triangles and wedges", "family": "Chart patterns", "role": "complete_system", "def": "Confirmed swing highs/lows slope filter over last 4 swings; close beyond the converging boundary.", "orders": "E1/E3", "stop": "opposite swing", "retest": "boundary", "warmup": "swings", "pass1": "yes", "dir": "breakout", "status": "proxy"},
    {"name": "Flags and pennants", "family": "Chart patterns", "role": "complete_system", "def": "Pole >= 3 ATR in <= 5 bars, consolidation <= 15 bars retracing < 50%, then close in pole direction.", "orders": "E1/E3", "stop": "consolidation extreme", "retest": "", "warmup": "20", "pass1": "yes", "dir": "pole direction", "status": "proxy"},
    {"name": "Wyckoff spring / upthrust", "family": "Chart patterns", "role": "trigger", "def": "Range width < 4 ATR; break of 20-bar extreme that closes back inside.", "orders": "E1", "stop": "spring/upthrust extreme", "retest": "", "warmup": "20", "pass1": "yes", "dir": "reclaim direction", "status": "implemented"},
    {"name": "1-2-3 trend change", "family": "Chart patterns", "role": "complete_system", "def": "Confirmed swing extreme, retrace, failure to remake the extreme, then close through the retrace swing.", "orders": "E1/E3", "stop": "point-3 extreme", "retest": "point-2 level", "warmup": "swings", "pass1": "yes", "dir": "point-2 break", "status": "proxy"},
    {"name": "2B / failed breakout / Turtle soup", "family": "Price action", "role": "trigger", "def": "Break of prior 20-bar or confirmed swing extreme that closes back inside within the same completed bar.", "orders": "E1", "stop": "failed-break extreme", "retest": "", "warmup": "20", "pass1": "yes", "dir": "failure direction", "status": "implemented"},
    {"name": "Harmonic patterns", "family": "Chart patterns", "role": "complete_system", "def": "XABCD Fibonacci ratios on confirmed swings. Full Gartley/Bat/Butterfly/Crab set is combinatorial and discretionary in source labeling.", "orders": "E2 at D", "stop": "beyond X or D extreme", "retest": "D completion", "warmup": "swings", "pass1": "no", "dir": "D reversal", "status": "rejected_ambiguous", "reject": "source ratios vary; a single frozen harmonic engine is deferred rather than inventing unlabeled XABCD matches"},
    {"name": "Elliott waves", "family": "Chart patterns", "role": "context", "def": "Wave counts are non-unique.", "orders": "", "stop": "", "retest": "", "warmup": "", "pass1": "no", "dir": "", "status": "rejected_ambiguous", "reject": "non-unique wave labeling cannot be made causal and testable"},
    {"name": "Cup with handle / rounding / diamond / broadening / island / bump-and-run / pipe / scallops", "family": "Chart patterns", "role": "context", "def": "Classical shapes without a unique causal detector in the source pseudocode.", "orders": "", "stop": "", "retest": "", "warmup": "", "pass1": "no", "dir": "", "status": "inspect_only", "reject": "discretionary chart labels; frozen proxies deferred to expanded pass if classical family shows value"},
    {"name": "Donchian/Turtle breakout system", "family": "Entries", "role": "complete_system", "def": "Close beyond prior N-bar extreme; canonical N=20.", "orders": "E3/E1", "stop": "N/2 opposite or 2 ATR; this programme uses opposite 20-bar extreme for structural stop only in R1", "retest": "broken extreme", "warmup": "21", "pass1": "yes", "dir": "breakout", "status": "implemented"},
    {"name": "Moving-average trend filter + pullback", "family": "Entries", "role": "complete_system", "def": "Parent supplies HTF direction. LTF: EMA20/EMA50 stack; pullback low/high tags EMA20 and close back through EMA20.", "orders": "E1; E2 limit at EMA20", "stop": "pullback-bar extreme", "retest": "EMA20", "warmup": "50", "pass1": "yes", "dir": "MA stack", "status": "implemented"},
    {"name": "MA crossover", "family": "Entries", "role": "complete_system", "def": "EMA20 crosses EMA50 with ADX>20.", "orders": "E1", "stop": "confirming-bar extreme", "retest": "", "warmup": "50", "pass1": "no", "dir": "cross", "status": "implemented"},
    {"name": "RSI(2) mean reversion", "family": "Entries", "role": "complete_system", "def": "RSI2 < 10 long / > 90 short. Parent direction required in this programme so the LTF signal is a pullback, not a fade of the parent.", "orders": "E1", "stop": "confirming-bar extreme", "retest": "", "warmup": "3", "pass1": "yes", "dir": "parent-aligned pullback", "status": "implemented"},
    {"name": "IBS mean reversion", "family": "Entries", "role": "complete_system", "def": "IBS<0.2 / >0.8, parent-aligned.", "orders": "E1", "stop": "confirming-bar extreme", "retest": "", "warmup": "1", "pass1": "yes", "dir": "parent-aligned", "status": "implemented"},
    {"name": "Bollinger reversion", "family": "Entries", "role": "complete_system", "def": "Close outside band and |z|>2, then re-entry; parent-aligned only.", "orders": "E1", "stop": "extreme bar", "retest": "", "warmup": "20", "pass1": "yes", "dir": "reversion", "status": "implemented"},
    {"name": "VWAP reversion / trend", "family": "Entries", "role": "complete_system", "def": "Trend days: pullback to VWAP with parent direction. Range-day fade is a different trial and is not mixed.", "orders": "E1/E2", "stop": "pullback extreme", "retest": "VWAP", "warmup": "session", "pass1": "yes", "dir": "parent", "status": "implemented"},
    {"name": "Holy Grail (Raschke)", "family": "Entries", "role": "complete_system", "def": "ADX>30, pullback to EMA20, then stop through prior bar extreme in trend direction.", "orders": "E3", "stop": "pullback extreme", "retest": "EMA20", "warmup": "30", "pass1": "no", "dir": "ADX trend", "status": "implemented"},
    {"name": "Anti / 3-10 oscillator", "family": "Entries", "role": "complete_system", "def": "3-10 SMA oscillator hook with 16-period signal; anti long when oscillator < 0 and hooks up.", "orders": "E1", "stop": "confirming-bar extreme", "retest": "", "warmup": "26", "pass1": "no", "dir": "hook", "status": "implemented"},
    {"name": "Nested LTF P75", "family": "Entries", "role": "complete_system", "def": "After parent arm, causal P75 range on the entry timeframe; close beyond nested range in parent direction.", "orders": "E1/E3; E2 retest of nested edge", "stop": "opposite nested edge", "retest": "nested broken edge", "warmup": "min_legs=10 on LTF", "pass1": "yes", "dir": "parent", "status": "implemented"},
    {"name": "Boundary reclaim", "family": "Entries", "role": "trigger", "def": "After parent breakout, LTF trades back to the broken parent edge and closes back in parent direction.", "orders": "E1; E2 limit at edge", "stop": "reclaim-bar extreme", "retest": "parent broken edge", "warmup": "parent range", "pass1": "yes", "dir": "parent", "status": "implemented"},
    {"name": "Pairs / spread mean reversion", "family": "Entries", "role": "complete_system", "def": "Needs second series.", "orders": "", "stop": "", "retest": "", "warmup": "", "pass1": "no", "dir": "", "status": "needs_pair", "reject": "needs pair"},
    {"name": "Cross-sectional momentum / DCA ladder / triple barrier", "family": "Entries", "role": "measurement", "def": "Portfolio, accumulation, or labeling tools, not single-instrument entry events.", "orders": "", "stop": "", "retest": "", "warmup": "", "pass1": "no", "dir": "", "status": "inspect_only", "reject": "not a single-book entry trigger"},
    {"name": "Seasonal / overnight drift", "family": "Entries", "role": "context", "def": "Calendar holds, not LTF confirmation entries.", "orders": "", "stop": "", "retest": "", "warmup": "", "pass1": "no", "dir": "", "status": "inspect_only"},
]


def _pid(name: str, source: str) -> str:
    slug = (
        name.lower()
        .replace("/", "_")
        .replace("(", "")
        .replace(")", "")
        .replace("%", "pct")
        .replace("+", "plus")
        .replace(",", "")
        .replace(" ", "_")
        .replace("-", "_")
        .replace(".", "")
    )
    while "__" in slug:
        slug = slug.replace("__", "_")
    prefix = "csv" if source.endswith(".csv") else "pdf"
    return f"{prefix}_{slug}"[:80]


def _csv_rows() -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    with CSV_PATH.open(newline="", encoding="utf-8") as fh:
        for rec in csv.DictReader(fh):
            name = (rec.get("name") or "").strip()
            family = (rec.get("family") or "").strip()
            definition = (rec.get("definition") or "").strip()
            typical = (rec.get("typical_use") or "").strip()
            trigger = CSV_TRIGGERS.get(name)
            status = "implemented"
            role = "measurement"
            reject = ""
            assumptions = "Canonical catalog parameters; no first-pass optimization."
            orders = ""
            stop = ""
            retest = ""
            warmup = "catalog lookback"
            direction = typical
            pass1 = "no"
            causal = definition
            if name in NEEDS_DATA:
                status = "needs_data"
                role = "measurement"
                reject = NEEDS_DATA[name]
            elif name in INSPECT_ONLY:
                status = "inspect_only"
                role = "context"
                reject = INSPECT_ONLY[name]
            elif trigger:
                role = trigger["role"]
                causal = trigger["def"]
                orders = trigger["orders"]
                stop = trigger["stop"]
                retest = trigger["retest"]
                warmup = trigger["warmup"]
                direction = trigger["dir"]
                pass1 = trigger["pass1"]
                status = trigger.get("status", "implemented")
                reject = trigger.get("reject", "")
                assumptions = trigger.get("assumptions", assumptions)
            elif name in RISK_TOOLS:
                role = "risk"
                causal = definition + " Used as a stop/risk tool, not a standalone entry."
            elif name in CONTEXT:
                role = "context"
                causal = definition + " Context/regime only unless a registered entry system uses it."
            elif name in MEASUREMENT:
                role = "measurement"
                causal = definition + " Measurement/smoothing/classification; no standalone entry invented."
            else:
                role = "context"
                causal = definition
                assumptions = "Catalog typical use does not define a unique causal entry; retained as context pending expanded-pass review."
            rows.append(
                {
                    "pattern_id": _pid(name, "csv"),
                    "name": name,
                    "source": "indicator_catalog.csv",
                    "family": family,
                    "subfamily": family.lower(),
                    "role": role,
                    "causal_definition": causal,
                    "required_inputs": "OHLCV" if family == "Volume" else "OHLC",
                    "warmup_bars": warmup,
                    "directional_interpretation": direction,
                    "signal_availability": "completed bar close; left-label known at ts+duration",
                    "entry_order_types": orders,
                    "structural_stop": stop,
                    "retest_level": retest,
                    "applicable_instruments": "verified local OHLCV universe",
                    "applicable_timeframes": "M1,M5,H1 as parent/entry clocks",
                    "implementation_status": status,
                    "unit_test_status": "pending",
                    "pass1_representative": pass1,
                    "assumptions": assumptions,
                    "reject_reason": reject,
                }
            )
    return rows


def _pdf_rows() -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for item in PDF_ITEMS:
        status = item.get("status", "implemented")
        rows.append(
            {
                "pattern_id": _pid(item["name"], "pdf"),
                "name": item["name"],
                "source": "indicator_pattern_catalog.pdf",
                "family": item["family"],
                "subfamily": item["family"].lower().replace(" ", "_"),
                "role": item["role"],
                "causal_definition": item["def"],
                "required_inputs": "OHLC+volume" if "VWAP" in item["name"] or "volume" in item["def"].lower() else "OHLC",
                "warmup_bars": item["warmup"],
                "directional_interpretation": item["dir"],
                "signal_availability": "completed bar close; swings known k bars late",
                "entry_order_types": item["orders"],
                "structural_stop": item["stop"],
                "retest_level": item["retest"],
                "applicable_instruments": "verified local OHLCV universe",
                "applicable_timeframes": "M1,M5,H1 as parent/entry clocks",
                "implementation_status": status,
                "unit_test_status": "pending",
                "pass1_representative": item["pass1"],
                "assumptions": item.get("assumptions", "PDF pseudocode frozen into the causal definition before replay."),
                "reject_reason": item.get("reject", ""),
            }
        )
    return rows


def build_entry_registry() -> List[Dict[str, str]]:
    return _csv_rows() + _pdf_rows()


def write_entry_registry(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = build_entry_registry()
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=REGISTRY_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def pass1_pattern_ids(rows: Iterable[Dict[str, str]] | None = None) -> List[str]:
    items = list(rows) if rows is not None else build_entry_registry()
    return [r["pattern_id"] for r in items if r.get("pass1_representative") == "yes" and r.get("implementation_status") == "implemented"]
