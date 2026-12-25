from __future__ import annotations

import numpy as np
import pandas as pd

from live.mtf_entry.cache import cache_ready, load_pattern_block, long_ma_ready, write_long_ma_cache, write_pattern_cache
from live.mtf_entry.patterns import confirmed_swings_fast, detect_long_ma_events, detect_pass1_events
from live.mtf_entry.registry import build_entry_registry
from live.registry import StrategyRegistry

NY = "America/New_York"


def _bars(n: int = 240, seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2024-01-02 00:00", periods=n, freq="min", tz=NY)
    close = 2000 + np.cumsum(rng.normal(0, 0.4, size=n))
    high = close + rng.uniform(0.05, 0.8, size=n)
    low = close - rng.uniform(0.05, 0.8, size=n)
    open_ = close + rng.normal(0, 0.1, size=n)
    high = np.maximum(high, np.maximum(open_, close))
    low = np.minimum(low, np.minimum(open_, close))
    vol = rng.uniform(100, 500, size=n)
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": vol}, index=ts)


def test_registry_covers_csv_and_does_not_invent_sma_entry():
    rows = build_entry_registry()
    csv_rows = [r for r in rows if r["source"] == "indicator_catalog.csv"]
    assert len(csv_rows) == 123
    sma = next(r for r in csv_rows if r["name"] == "SMA")
    assert sma["role"] == "measurement"
    assert sma["entry_order_types"] == ""
    rsi = next(r for r in csv_rows if r["name"] == "RSI")
    assert rsi["role"] == "trigger"
    pdf = [r for r in rows if r["source"].endswith(".pdf")]
    assert any(r["name"] == "Fair Value Gap" for r in pdf)
    elliott = next(r for r in pdf if r["name"] == "Elliott waves")
    assert elliott["implementation_status"] == "rejected_ambiguous"


def test_plugin_registered():
    assert "mtf_parent_entry" in StrategyRegistry().available()


def test_engulfing_known_answer_and_symmetry():
    ts = pd.date_range("2024-01-02 10:00", periods=4, freq="min", tz=NY)
    df = pd.DataFrame(
        {
            "open": [10.0, 9.0, 8.5, 10.2],
            "high": [10.2, 9.2, 10.4, 10.3],
            "low": [9.4, 8.4, 8.4, 9.0],
            "close": [9.5, 8.6, 10.3, 9.1],
            "volume": [100, 100, 100, 100],
        },
        index=ts,
    )
    cache = detect_pass1_events(df, metal=True)
    assert bool(cache["engulfing"]["long"][2])
    # Mirror prices around 10 for a bearish engulfing known-answer.
    mirror = df.copy()
    for col in ("open", "high", "low", "close"):
        mirror[col] = 20.0 - df[col]
    mirror["high"] = np.maximum(mirror["high"], np.maximum(mirror["open"], mirror["close"]))
    mirror["low"] = np.minimum(mirror["low"], np.minimum(mirror["open"], mirror["close"]))
    cache_m = detect_pass1_events(mirror, metal=True)
    assert bool(cache_m["engulfing"]["short"][2])


def test_swing_confirmation_delay():
    high = np.array([1, 2, 3, 10, 3, 2, 1, 2, 3], dtype=float)
    low = high - 0.5
    sh, sl = confirmed_swings_fast(high, low, k=2)
    assert np.isnan(sh[3])
    assert np.isnan(sh[4])
    assert sh[5] == 10.0


def test_vectorized_swings_match_bruteforce():
    rng = np.random.default_rng(7)
    high = 100 + np.cumsum(rng.normal(0, 0.4, size=400))
    low = high - rng.uniform(0.05, 0.8, size=400)
    sh, sl = confirmed_swings_fast(high, low, k=2)
    brute_sh = np.full(len(high), np.nan)
    brute_sl = np.full(len(low), np.nan)
    k = 2
    for i in range(k, len(high) - k):
        if high[i] >= np.nanmax(high[i - k : i + k + 1]):
            brute_sh[i + k] = high[i]
        if low[i] <= np.nanmin(low[i - k : i + k + 1]):
            brute_sl[i + k] = low[i]
    np.testing.assert_allclose(sh, brute_sh, equal_nan=True)
    np.testing.assert_allclose(sl, brute_sl, equal_nan=True)


def test_truncation_invariance_rsi_reclaim_inputs():
    bars = _bars(180)
    full = detect_pass1_events(bars, metal=True)
    cut = 120
    partial = detect_pass1_events(bars.iloc[: cut + 1].copy(), metal=True)
    for pid in ("rsi_reclaim", "engulfing", "donchian_breakout", "macd_cross"):
        assert bool(full[pid]["long"][cut]) == bool(partial[pid]["long"][cut])
        assert bool(full[pid]["short"][cut]) == bool(partial[pid]["short"][cut])


def test_volume_tools_silent_without_volume():
    bars = _bars(80)
    bars["volume"] = 0.0
    cache = detect_pass1_events(bars, metal=True)
    assert not cache["vwap_reclaim"]["long"].any()
    assert not cache["obv_confirm"]["long"].any()
    assert not cache["mfi_reclaim"]["short"].any()


def test_pattern_cache_roundtrip(tmp_path):
    bars = _bars(180)
    cache_dir = tmp_path / "xauusd_1m_pass1"
    write_pattern_cache(cache_dir, bars, metal=True)
    assert cache_ready(cache_dir, n_bars=len(bars))
    live = detect_pass1_events(bars, metal=True)
    loaded = load_pattern_block(cache_dir, "engulfing")
    assert loaded["long"].tolist() == live["engulfing"]["long"].tolist()
    assert loaded["short"].tolist() == live["engulfing"]["short"].tolist()


def test_long_ma_events_roundtrip_and_truncation(tmp_path):
    bars = _bars(520)
    live = detect_long_ma_events(bars)
    cut = 480
    partial = detect_long_ma_events(bars.iloc[: cut + 1].copy())
    for pid in ("ema_pullback_long", "kama_flip_long"):
        assert live[pid]["long"].shape == (len(bars),)
        assert bool(live[pid]["long"][cut]) == bool(partial[pid]["long"][cut])
        assert bool(live[pid]["short"][cut]) == bool(partial[pid]["short"][cut])
    cache_dir = tmp_path / "nas100_1m_pass1"
    write_long_ma_cache(cache_dir, bars)
    assert long_ma_ready(cache_dir)
    loaded = load_pattern_block(cache_dir, "ema_pullback_long")
    assert loaded["long"].tolist() == live["ema_pullback_long"]["long"].tolist()
