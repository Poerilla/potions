"""Load bars, bucket catalog features, and annotate replayed campaigns."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .compute import compute_raw
from .registry import CATALOG_CONDITION_COLS, CATALOG_FAMILY

REPO = Path(__file__).resolve().parents[2]
CACHE = REPO / "live" / "state" / "_cache" / "hp_catalog"
NY = "America/New_York"
TF_DELTA = {
    "5m": pd.Timedelta(minutes=5),
    "1h": pd.Timedelta(hours=1),
    "1d": pd.Timedelta(days=1),
}


def extend_condition_cols(base: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
    seen = {col for col, _ in base}
    out = list(base)
    for col, title in CATALOG_CONDITION_COLS:
        if col not in seen:
            out.append((col, title))
            seen.add(col)
    return out


def _read_ohlcv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    ts_col = "ts_event" if "ts_event" in df.columns else ("date" if "date" in df.columns else ("ts" if "ts" in df.columns else None))
    if ts_col is None:
        raise ValueError("no timestamp column in %s" % path)
    if ts_col == "date":
        ts = pd.to_datetime(df["date"])
        if getattr(ts.dt, "tz", None) is None:
            ts = ts.dt.tz_localize(NY)
        else:
            ts = ts.dt.tz_convert(NY)
    else:
        ts = pd.to_datetime(df[ts_col], utc=True).dt.tz_convert(NY)
    out = pd.DataFrame(
        {
            "ts": ts,
            "open": pd.to_numeric(df["open"], errors="coerce"),
            "high": pd.to_numeric(df["high"], errors="coerce"),
            "low": pd.to_numeric(df["low"], errors="coerce"),
            "close": pd.to_numeric(df["close"], errors="coerce"),
            "volume": pd.to_numeric(df["volume"], errors="coerce").fillna(0.0) if "volume" in df.columns else 0.0,
        }
    ).dropna(subset=["ts", "close"])
    return out.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)


def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    g = df.set_index("ts").sort_index()
    ohlc = g.resample(rule, label="left", closed="left").agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    return ohlc.dropna(subset=["close"]).reset_index()


def load_ohlcv(symbol: str, tf: str = "1h") -> pd.DataFrame:
    """Load NY-tz OHLCV for catalog clocks {5m,1h,1d}."""
    if tf not in TF_DELTA:
        raise ValueError("tf must be 5m, 1h, or 1d")
    sym = symbol.upper()
    cache_bar = REPO / "live" / "state" / "_cache" / "bars" / ("%s_%s.parquet" % (sym.lower(), tf))
    if cache_bar.exists():
        df = pd.read_parquet(cache_bar)
        df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(NY)
        if len(df) >= 100:
            return df[["ts", "open", "high", "low", "close", "volume"]].copy()

    native = {
        "5m": REPO / "fx" / ("%s_5m.csv" % sym.lower()),
        "1h": REPO / "fx" / ("%s_1h.csv" % sym.lower()),
        "1d": REPO / "fx" / ("%s_daily.csv" % sym.lower()),
    }[tf]
    if native.exists():
        return _read_ohlcv(native)

    one_m = REPO / "fx" / ("%s_1m.csv" % sym.lower())
    if one_m.exists():
        raw = _read_ohlcv(one_m)
        rule = {"5m": "5min", "1h": "1h", "1d": "1D"}[tf]
        return _resample(raw, rule)

    try:
        from live.futures_intraday_hp_sizeup_lib import ensure_tf_bars as fut_bars

        got = fut_bars(sym, tf)
        if got is not None and len(got) >= 100:
            return got
    except Exception:
        pass
    try:
        from live.intraday_condition_profile import ensure_tf_bars as fx_bars

        return fx_bars(sym, tf)
    except Exception as exc:
        raise FileNotFoundError("no OHLCV for %s %s" % (sym, tf)) from exc


def _align(side: pd.Series, bull: pd.Series, bear: pd.Series, prefix: str) -> pd.Series:
    return np.where(
        bull & (side == "long") | bear & (side == "short"),
        "%s_aligned" % prefix,
        np.where(
            bull & (side == "short") | bear & (side == "long"),
            "%s_opposed" % prefix,
            "%s_neutral" % prefix,
        ),
    )


def _setup_vs_side(side: pd.Series, long_setup: pd.Series, short_setup: pd.Series) -> pd.Series:
    return np.where(
        (side == "long") & long_setup,
        "setup_with_side",
        np.where(
            (side == "short") & short_setup,
            "setup_with_side",
            np.where(
                (side == "long") & short_setup,
                "setup_against_side",
                np.where((side == "short") & long_setup, "setup_against_side", "setup_none"),
            ),
        ),
    )


def _bucket_num(x: pd.Series, edges: Sequence[float], labels: Sequence[str], na: str) -> pd.Series:
    cat = pd.cut(x, bins=list(edges), labels=list(labels), include_lowest=True)
    return cat.astype(str).replace({"nan": na, "None": na})


def add_mill_buckets(raw: pd.DataFrame, side: Optional[pd.Series] = None) -> pd.DataFrame:
    df = raw.copy()
    if side is None:
        side = pd.Series(["long"] * len(df), index=df.index)
    c = df["close"]
    df["cat_sma200_align"] = _align(side, c > df["sma200"], c < df["sma200"], "sma200")
    stack_bull = (df["ema20"] > df["ema50"]) & (c > df["ema20"])
    stack_bear = (df["ema20"] < df["ema50"]) & (c < df["ema20"])
    df["cat_ema_stack_align"] = _align(side, stack_bull, stack_bear, "ema_stack")
    df["cat_sma_cross_regime"] = df["sma_cross_regime"].fillna("flat")
    df["cat_hma_slope_align"] = _align(side, df["hma16"] > df["hma16"].shift(1), df["hma16"] < df["hma16"].shift(1), "hma")
    df["cat_kama_slope_align"] = _align(side, df["kama10"] > df["kama10"].shift(1), df["kama10"] < df["kama10"].shift(1), "kama")
    df["cat_supertrend_align"] = _align(side, df["supertrend_dir"] > 0, df["supertrend_dir"] < 0, "st")
    df["cat_psar_align"] = _align(side, c > df["psar"], c < df["psar"], "psar")
    cloud_top = df[["ichi_span_a", "ichi_span_b"]].max(axis=1)
    cloud_bot = df[["ichi_span_a", "ichi_span_b"]].min(axis=1)
    df["cat_ichimoku_align"] = _align(side, c > cloud_top, c < cloud_bot, "ichi")
    df["cat_adx_regime"] = np.where(df["adx"] >= 25, "adx_trend", np.where(df["adx"] < 20, "adx_chop", "adx_mid"))
    df["cat_di_align"] = _align(side, df["plus_di"] > df["minus_di"], df["plus_di"] < df["minus_di"], "di")
    df["cat_aroon_align"] = _align(side, df["aroon_osc"] > 50, df["aroon_osc"] < -50, "aroon")
    df["cat_vortex_align"] = _align(side, df["vortex_plus"] > df["vortex_minus"], df["vortex_plus"] < df["vortex_minus"], "vortex")
    df["cat_chop_regime"] = np.where(df["chop14"] >= 61.8, "chop_high", np.where(df["chop14"] <= 38.2, "chop_low", "chop_mid"))
    df["cat_er_bucket"] = _bucket_num(df["er10"], [-0.01, 0.3, 0.6, 1.01], ["er_low", "er_mid", "er_high"], "er_na")
    don_up = c > df["donchian_hh20"]
    don_dn = c < df["donchian_ll20"]
    df["cat_donchian_break"] = _align(side, don_up, don_dn, "donchian")
    df["cat_ribbon_align"] = _align(side, df["ribbon"] == "ribbon_bull", df["ribbon"] == "ribbon_bear", "ribbon")
    df["cat_tsmom_align"] = _align(side, df["tsmom_50"] > 0, df["tsmom_50"] < 0, "tsmom")
    lips, teeth, jaw = df["alli_lips"], df["alli_teeth"], df["alli_jaw"]
    df["cat_alligator_state"] = np.where(
        (lips > teeth) & (teeth > jaw),
        "alli_bull",
        np.where((lips < teeth) & (teeth < jaw), "alli_bear", "alli_sleep"),
    )
    df["cat_rsi2_bucket"] = _bucket_num(df["rsi2"], [-0.1, 10, 30, 70, 90, 100.1], ["rsi2_le10", "rsi2_10_30", "rsi2_mid", "rsi2_70_90", "rsi2_ge90"], "rsi2_na")
    df["cat_stoch_bucket"] = _bucket_num(df["stoch_k"], [-0.1, 20, 80, 100.1], ["stoch_le20", "stoch_mid", "stoch_ge80"], "stoch_na")
    df["cat_macd_align"] = _align(side, df["macd_hist"] > 0, df["macd_hist"] < 0, "macd")
    df["cat_cci_bucket"] = _bucket_num(df["cci20"], [-1e9, -100, 100, 1e9], ["cci_le_m100", "cci_mid", "cci_ge_100"], "cci_na")
    df["cat_willr_bucket"] = _bucket_num(df["willr"], [-100.1, -80, -20, 0.1], ["willr_le_m80", "willr_mid", "willr_ge_m20"], "willr_na")
    df["cat_roc_align"] = _align(side, df["roc12"] > 0, df["roc12"] < 0, "roc")
    df["cat_fisher_bucket"] = _bucket_num(df["fisher"], [-1e9, -1.5, 1.5, 1e9], ["fisher_low", "fisher_mid", "fisher_high"], "fisher_na")
    df["cat_impulse_align"] = _align(side, df["elder_impulse"] == "impulse_green", df["elder_impulse"] == "impulse_red", "impulse")
    card_bull = df["rsi14"].between(40, 80)
    card_bear = df["rsi14"].between(20, 60)
    df["cat_cardwell_align"] = np.where(
        (side == "long") & card_bull,
        "cardwell_with_side",
        np.where((side == "short") & card_bear, "cardwell_with_side", "cardwell_other"),
    )
    df["cat_connors_bucket"] = _bucket_num(df["connors_rsi"], [-0.1, 10, 90, 100.1], ["crsi_le10", "crsi_mid", "crsi_ge90"], "crsi_na")
    df["cat_ao_align"] = _align(side, df["ao"] > 0, df["ao"] < 0, "ao")
    df["cat_bb_pctb"] = _bucket_num(df["bb_pctb"], [-1e9, 0.0, 0.5, 1.0, 1e9], ["pctb_below", "pctb_low", "pctb_high", "pctb_above"], "pctb_na")
    df["cat_bb_squeeze"] = np.where(df["bb_bw_pct"] <= 0.2, "bb_squeeze", "bb_normal")
    df["cat_keltner_state"] = np.where(c > df["keltner_up"], "kc_above", np.where(c < df["keltner_dn"], "kc_below", "kc_inside"))
    df["cat_ttm_squeeze"] = np.where(df["ttm_squeeze"], "ttm_on", "ttm_off")
    df["cat_nr7"] = np.where(df["nr7"], "nr7_yes", "nr7_no")
    df["cat_inside_bar"] = np.where(df["inside_bar"], "inside_yes", np.where(df["outside_bar"], "outside_yes", "inside_no"))
    df["cat_ibs_bucket"] = _bucket_num(df["ibs"], [-0.01, 0.2, 0.8, 1.01], ["ibs_low", "ibs_mid", "ibs_high"], "ibs_na")
    df["cat_zscore_bucket"] = _bucket_num(df["zscore20"], [-1e9, -2, 2, 1e9], ["z_le_m2", "z_mid", "z_ge_2"], "z_na")
    df["cat_natr_bucket"] = _bucket_num(df["natr_pct"], [-0.01, 0.25, 0.75, 1.01], ["natr_low", "natr_mid", "natr_high"], "natr_na")
    vol_ok = df["volume"].fillna(0.0) > 0
    df["cat_cmf_align"] = np.where(~vol_ok, "cmf_na", _align(side, df["cmf20"] > 0, df["cmf20"] < 0, "cmf"))
    df["cat_mfi_bucket"] = np.where(~vol_ok, "mfi_na", _bucket_num(df["mfi14"], [-0.1, 20, 80, 100.1], ["mfi_le20", "mfi_mid", "mfi_ge80"], "mfi_na"))
    df["cat_vwap_align"] = np.where(df["session_vwap"].isna(), "vwap_na", _align(side, c > df["session_vwap"], c < df["session_vwap"], "vwap"))
    df["cat_relvol_bucket"] = np.where(~vol_ok, "relvol_na", _bucket_num(df["rel_volume"], [-0.01, 0.7, 1.5, 1e9], ["relvol_low", "relvol_norm", "relvol_high"], "relvol_na"))
    df["cat_force_align"] = np.where(~vol_ok, "force_na", _align(side, df["force13"] > 0, df["force13"] < 0, "force"))
    df["cat_pivot_zone"] = np.where(
        c < df["pivot_s1"],
        "below_s1",
        np.where(c > df["pivot_r1"], "above_r1", "pivot_mid"),
    )
    df["cat_prior_day_break"] = np.where(c > df["prev_high"], "break_pdh", np.where(c < df["prev_low"], "break_pdl", "inside_prior_day"))
    or_up = df["or_high"].notna() & (c > df["or_high"])
    or_dn = df["or_low"].notna() & (c < df["or_low"])
    df["cat_orb30_break"] = np.where(df["or_high"].isna(), "orb_na", _align(side, or_up, or_dn, "orb"))
    ib_up = df["ib_high"].notna() & (c > df["ib_high"])
    ib_dn = df["ib_low"].notna() & (c < df["ib_low"])
    df["cat_ib_break"] = np.where(df["ib_high"].isna(), "ib_na", _align(side, ib_up, ib_dn, "ib"))
    rng_sw = (df["last_swing_high"] - df["last_swing_low"]).replace(0.0, np.nan)
    fib_pos = (c - df["last_swing_low"]) / rng_sw
    df["cat_fib_zone"] = _bucket_num(fib_pos, [-1e9, 0.382, 0.618, 1e9], ["fib_discount", "fib_mid", "fib_premium"], "fib_na")
    px = c.abs()
    step = np.where(px >= 1000, 100.0, np.where(px >= 100, 10.0, np.where(px >= 10, 1.0, 0.1)))
    dist_round = np.minimum(c % step, step - (c % step))
    df["cat_round_prox"] = np.where(dist_round <= 0.15 * df["atr14"], "near_round", "away_round")
    df["cat_swing_structure"] = df["swing_structure"].fillna("structure_mixed")
    df["cat_bos_align"] = _align(side, df["bos_up"], df["bos_dn"], "bos")
    df["cat_choch_align"] = _align(side, df["choch_up"], df["choch_dn"], "choch")
    df["cat_fvg_state"] = np.where(
        df["fvg_bull"] & (side == "long") | df["fvg_bear"] & (side == "short"),
        "fvg_with_side",
        np.where(df["fvg_bull"] | df["fvg_bear"], "fvg_against_side", "fvg_none"),
    )
    df["cat_sweep_align"] = _align(side, df["sweep_low"], df["sweep_high"], "sweep")
    df["cat_premium_discount"] = np.where(
        (side == "long") & df["discount"] | (side == "short") & df["premium"],
        "pd_favorable",
        np.where(df["dealing_eq"].isna(), "pd_na", "pd_unfavorable"),
    )
    df["cat_ote_zone"] = np.where(
        (side == "long") & df["ote_long"] | (side == "short") & df["ote_short"],
        "ote_yes",
        "ote_no",
    )
    df["cat_eqh_eql"] = np.where(df["eqh"], "eqh", np.where(df["eql"], "eql", "eq_none"))
    asia_mid = (df["asia_high"] + df["asia_low"]) / 2.0
    df["cat_asia_loc"] = np.where(
        df["asia_high"].isna(),
        "asia_na",
        np.where(c > df["asia_high"], "asia_above", np.where(c < df["asia_low"], "asia_below", np.where(c >= asia_mid, "asia_upper", "asia_lower"))),
    )
    df["cat_killzone"] = df["killzone"].fillna("kz_none")
    bull_candle = df["engulf_bull"] | df["hammer"] | df["pin_bull"] | df["morning_star"] | df["piercing"] | df["three_soldiers"]
    bear_candle = df["engulf_bear"] | df["shooting_star"] | df["pin_bear"] | df["evening_star"] | df["dark_cloud"] | df["three_crows"]
    df["cat_candle_signal"] = _align(side, bull_candle, bear_candle, "candle")

    # Entry-method flags: setup true on last completed bar
    df["cat_entry_donchian"] = _setup_vs_side(side, don_up, don_dn)
    ma_pb_long = (c > df["sma200"]) & (df["ema20"] > df["ema50"]) & (df["low"] <= df["ema20"]) & (c > df["ema20"])
    ma_pb_short = (c < df["sma200"]) & (df["ema20"] < df["ema50"]) & (df["high"] >= df["ema20"]) & (c < df["ema20"])
    df["cat_entry_ma_pullback"] = _setup_vs_side(side, ma_pb_long, ma_pb_short)
    cross_up = (df["ema20"] > df["ema50"]) & (df["ema20"].shift(1) <= df["ema50"].shift(1)) & (df["adx"] > 20)
    cross_dn = (df["ema20"] < df["ema50"]) & (df["ema20"].shift(1) >= df["ema50"].shift(1)) & (df["adx"] > 20)
    df["cat_entry_ma_cross"] = _setup_vs_side(side, cross_up, cross_dn)
    df["cat_entry_tsmom"] = _setup_vs_side(side, df["tsmom_50"] > 0, df["tsmom_50"] < 0)
    df["cat_entry_orb"] = _setup_vs_side(side, or_up, or_dn)
    p75_up = c > (df["prev_high"] + df["p75_range"])
    # project-style: break of prior close +/- P75 of trailing ranges; use prior close ref
    p75_up = c > (df["prev_close"] + df["p75_range"])
    p75_dn = c < (df["prev_close"] - df["p75_range"])
    df["cat_entry_p75_break"] = _setup_vs_side(side, p75_up, p75_dn)
    nr_long = df["nr7"].shift(1).fillna(False) & (c > df["high"].shift(1))
    nr_short = df["nr7"].shift(1).fillna(False) & (c < df["low"].shift(1))
    sq_long = df["ttm_squeeze"].shift(1).fillna(False) & ~df["ttm_squeeze"] & (c > df["high"].shift(1))
    sq_short = df["ttm_squeeze"].shift(1).fillna(False) & ~df["ttm_squeeze"] & (c < df["low"].shift(1))
    df["cat_entry_nr_squeeze"] = _setup_vs_side(side, nr_long | sq_long, nr_short | sq_short)
    rsi2_long = (c > df["sma200"]) & (df["rsi2"] < 10)
    rsi2_short = (c < df["sma200"]) & (df["rsi2"] > 90)
    df["cat_entry_rsi2_mr"] = _setup_vs_side(side, rsi2_long, rsi2_short)
    ibs_long = (df["ibs"] < 0.2) & (c > df["sma200"])
    ibs_short = (df["ibs"] > 0.8) & (c < df["sma200"])
    df["cat_entry_ibs_mr"] = _setup_vs_side(side, ibs_long, ibs_short)
    bb_long = (c < df["bb_dn"]) & (df["zscore20"] < -2) & (df["adx"] < 20)
    bb_short = (c > df["bb_up"]) & (df["zscore20"] > 2) & (df["adx"] < 20)
    df["cat_entry_bb_rev"] = _setup_vs_side(side, bb_long, bb_short)
    vwap_long = (df["adx"] < 20) & (c < df["session_vwap"] - 2.0 * df["vwap_std"]) | (df["adx"] >= 25) & (df["low"] <= df["session_vwap"]) & (c > df["session_vwap"])
    vwap_short = (df["adx"] < 20) & (c > df["session_vwap"] + 2.0 * df["vwap_std"]) | (df["adx"] >= 25) & (df["high"] >= df["session_vwap"]) & (c < df["session_vwap"])
    df["cat_entry_vwap"] = _setup_vs_side(side, vwap_long.fillna(False), vwap_short.fillna(False))
    hg_long = (df["adx"] > 30) & (df["low"] <= df["ema20"]) & (c > df["high"].shift(1))
    hg_short = (df["adx"] > 30) & (df["high"] >= df["ema20"]) & (c < df["low"].shift(1))
    df["cat_entry_holy_grail"] = _setup_vs_side(side, hg_long, hg_short)
    df["cat_entry_failed_bo"] = _setup_vs_side(side, df["failed_bo_dn"], df["failed_bo_up"])
    df["cat_entry_turtle_soup"] = _setup_vs_side(side, df["turtle_soup_long"], df["turtle_soup_short"])
    df["cat_entry_2b"] = _setup_vs_side(side, df["two_b_low"], df["two_b_high"])
    ict_long = df["sweep_low"] & df["mss_up"] & df["fvg_bull"] & df["discount"]
    ict_short = df["sweep_high"] & df["mss_dn"] & df["fvg_bear"] & df["premium"]
    # allow recent sweep/MSS within 3 completed bars
    ict_long = ict_long | (df["sweep_low"].rolling(3).max().fillna(0).astype(bool) & df["mss_up"] & df["fvg_bull"])
    ict_short = ict_short | (df["sweep_high"].rolling(3).max().fillna(0).astype(bool) & df["mss_dn"] & df["fvg_bear"])
    df["cat_entry_ict_sweep"] = _setup_vs_side(side, ict_long.fillna(False), ict_short.fillna(False))
    df["cat_entry_ote"] = _setup_vs_side(side, df["ote_long"].fillna(False), df["ote_short"].fillna(False))
    ob_long = df["ob_bull_low"].notna() & (df["low"] <= df["ob_bull_high"]) & (c >= df["ob_bull_low"]) & df["bos_up"].rolling(10).max().fillna(0).astype(bool)
    ob_short = df["ob_bear_high"].notna() & (df["high"] >= df["ob_bear_low"]) & (c <= df["ob_bear_high"]) & df["bos_dn"].rolling(10).max().fillna(0).astype(bool)
    df["cat_entry_ob_retest"] = _setup_vs_side(side, ob_long.fillna(False), ob_short.fillna(False))
    gap_go_long = (df["gap_atr"] > 0.5) & (df["rel_volume"] > 1.5) & (c > df["d_open"])
    gap_go_short = (df["gap_atr"] < -0.5) & (df["rel_volume"] > 1.5) & (c < df["d_open"])
    gap_fill_long = (df["gap_atr"] < -0.5) & (c > df["prev_close"])
    gap_fill_short = (df["gap_atr"] > 0.5) & (c < df["prev_close"])
    df["cat_entry_gap"] = _setup_vs_side(side, gap_go_long.fillna(False) | gap_fill_long.fillna(False), gap_go_short.fillna(False) | gap_fill_short.fillna(False))
    pv_long = (df["ema20"] > df["ema50"]) & (df["low"] <= df["keltner_dn"] + 0.25 * df["atr14"]) & (c > df["ema20"])
    pv_short = (df["ema20"] < df["ema50"]) & (df["high"] >= df["keltner_up"] - 0.25 * df["atr14"]) & (c < df["ema20"])
    df["cat_entry_pullback_value"] = _setup_vs_side(side, pv_long.fillna(False), pv_short.fillna(False))
    df["cat_entry_wyckoff_spring"] = _setup_vs_side(side, df["wyckoff_spring"].fillna(False), df["wyckoff_upthrust"].fillna(False))
    df["cat_entry_anti"] = _setup_vs_side(side, df["anti_long"].fillna(False), df["anti_short"].fillna(False))
    return df.copy()


def build_catalog_frame(bars: pd.DataFrame, tf: str = "1h") -> pd.DataFrame:
    raw = compute_raw(bars)
    feat = add_mill_buckets(raw)
    feat["available_ts"] = feat["ts"] + TF_DELTA[tf]
    return feat


def _asof(left: pd.DataFrame, right: pd.DataFrame, cols: Sequence[str]) -> pd.DataFrame:
    base = left.copy()
    base["_ord"] = np.arange(len(base))
    l = base.sort_values("entry_ts")
    r = right.sort_values("available_ts").copy()
    keep = ["available_ts"] + [c for c in cols if c in r.columns and c != "available_ts"]
    # Avoid colliding with campaign columns of the same name.
    rename = {}
    right_keep = r[keep].copy()
    for c in cols:
        if c in l.columns and c in right_keep.columns:
            rename[c] = "_cat_%s" % c
    if rename:
        right_keep = right_keep.rename(columns=rename)
    merged = pd.merge_asof(
        l,
        right_keep,
        left_on="entry_ts",
        right_on="available_ts",
        direction="backward",
    )
    merged = merged.sort_values("_ord")
    out = left.copy()
    for c in cols:
        src = rename.get(c, c)
        if src in merged.columns:
            out[c] = merged[src].to_numpy()
    out["catalog_available_ts"] = merged["available_ts"].to_numpy()
    return out


def cached_catalog_frame(symbol: str, tf: str = "1h", *, rebuild: bool = False) -> pd.DataFrame:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / ("%s_%s_catalog.parquet" % (symbol.lower(), tf))
    if path.exists() and not rebuild:
        df = pd.read_parquet(path)
        df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(NY)
        df["available_ts"] = pd.to_datetime(df["available_ts"], utc=True).dt.tz_convert(NY)
        return df
    bars = load_ohlcv(symbol, tf)
    feat = build_catalog_frame(bars, tf=tf)
    # parquet cannot store some object mixes; stringify buckets already str
    feat.to_parquet(path, index=False)
    return feat


def annotate_catalog(
    campaigns: pd.DataFrame,
    symbol: Optional[str] = None,
    *,
    tf: str = "1h",
    include_raw: bool = False,
    rebuild: bool = False,
) -> pd.DataFrame:
    """Attach catalog mill buckets (and optional raw values) as-of entry_ts."""
    df = campaigns.copy()
    if "entry_ts" not in df.columns:
        raise ValueError("campaigns need entry_ts")
    if not pd.api.types.is_datetime64_any_dtype(df["entry_ts"]):
        df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True).dt.tz_convert(NY)
    elif df["entry_ts"].dt.tz is None:
        df["entry_ts"] = df["entry_ts"].dt.tz_localize(NY)
    else:
        df["entry_ts"] = df["entry_ts"].dt.tz_convert(NY)
    if "side" not in df.columns:
        df["side"] = "long"
    sym = (symbol or (str(df["symbol"].iloc[0]) if "symbol" in df.columns else "")).upper()
    if not sym:
        raise ValueError("symbol required for catalog annotate")
    feat = cached_catalog_frame(sym, tf=tf, rebuild=rebuild)
    # Re-bucket with each campaign side after asof of side-independent raw fields.
    raw_cols = [c for c in feat.columns if c not in {"ts", "available_ts"}]
    mill_cols = [c for c, _ in CATALOG_CONDITION_COLS]
    attach_cols = mill_cols + (raw_cols if include_raw else [])
    # First asof mill cols computed with dummy long side is wrong for directional buckets.
    # Asof raw values, then bucket with campaign side.
    raw_keep = [c for c in feat.columns if not str(c).startswith("cat_")]
    tmp = _asof(df, feat, [c for c in raw_keep if c not in {"open", "high", "low", "close", "volume"}] + ["open", "high", "low", "close", "volume"])
    # Rebuild buckets on the asof snapshot using campaign side.
    snap = tmp.copy()
    # add_mill_buckets expects indicator columns on bar rows
    bucketed = add_mill_buckets(snap, side=snap["side"])
    extra = {col: bucketed[col].to_numpy() for col in mill_cols}
    extra["catalog_tf"] = tf
    extra["catalog_symbol"] = sym
    tmp = pd.concat([tmp, pd.DataFrame(extra, index=tmp.index)], axis=1)
    if include_raw:
        missing = [c for c in raw_cols if c not in tmp.columns and c in feat.columns]
        if missing:
            raw_ann = _asof(df, feat, missing)
            tmp = pd.concat([tmp, raw_ann[missing]], axis=1)
    bad = tmp["catalog_available_ts"].notna() & (tmp["catalog_available_ts"] > tmp["entry_ts"])
    tmp["catalog_causality_ok"] = ~bad
    return tmp.copy()


def mill_family(title: str) -> str:
    return CATALOG_FAMILY.get(title, "catalog_other")
