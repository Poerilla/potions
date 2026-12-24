from __future__ import annotations

import numpy as np
import pandas as pd

from live.hp_catalog.compute import compute_raw, confirmed_swings, ichimoku
from live.hp_catalog.features import add_mill_buckets, annotate_catalog, build_catalog_frame
from live.hp_catalog.registry import CATALOG_CONDITION_COLS, catalog_inventory


NY = "America/New_York"


def _bars(n: int = 400, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2024-01-02 00:00", periods=n, freq="h", tz=NY)
    close = 2000 + np.cumsum(rng.normal(0, 1.5, size=n))
    high = close + rng.uniform(0.2, 2.0, size=n)
    low = close - rng.uniform(0.2, 2.0, size=n)
    open_ = close + rng.normal(0, 0.4, size=n)
    high = np.maximum(high, np.maximum(open_, close))
    low = np.minimum(low, np.minimum(open_, close))
    vol = rng.uniform(100, 500, size=n)
    return pd.DataFrame({"ts": ts, "open": open_, "high": high, "low": low, "close": close, "volume": vol})


def test_inventory_covers_csv_and_entries():
    inv = catalog_inventory()
    names = {r["name"] for r in inv}
    assert "SMA" in names
    assert "RSI" in names
    assert "Fair Value Gap" in names
    assert len(CATALOG_CONDITION_COLS) >= 70


def test_truncation_invariance_rsi_and_sma():
    bars = _bars()
    full = compute_raw(bars)
    cut = 250
    partial = compute_raw(bars.iloc[: cut + 1].copy())
    for col in ("sma20", "rsi14", "macd_hist", "atr14", "adx"):
        a = float(full[col].iloc[cut])
        b = float(partial[col].iloc[cut])
        if np.isnan(a) and np.isnan(b):
            continue
        assert abs(a - b) < 1e-9, col


def test_swing_confirmed_k_bars_late():
    high = pd.Series([1, 2, 3, 10, 3, 2, 1, 2, 3], dtype=float)
    low = high - 0.5
    sh, sl = confirmed_swings(high, low, k=2)
    # Pivot high at index 3 is known at index 5.
    assert np.isnan(sh.iloc[3])
    assert np.isnan(sh.iloc[4])
    assert sh.iloc[5] == 10.0


def test_ichimoku_cloud_uses_lagged_span():
    bars = _bars(120)
    ichi = ichimoku(bars["high"], bars["low"], bars["close"])
    tenkan = (bars["high"].rolling(9).max() + bars["low"].rolling(9).min()) / 2.0
    kijun = (bars["high"].rolling(26).max() + bars["low"].rolling(26).min()) / 2.0
    raw = (tenkan + kijun) / 2.0
    t = 80
    assert abs(float(ichi["span_a"].iloc[t]) - float(raw.iloc[t - 26])) < 1e-12


def test_mill_buckets_and_asof_causality(tmp_path, monkeypatch):
    bars = _bars(360)
    feat = build_catalog_frame(bars, tf="1h")
    assert "available_ts" in feat.columns
    bucketed = add_mill_buckets(feat, side=pd.Series(["long"] * len(feat)))
    for col, _title in CATALOG_CONDITION_COLS:
        assert col in bucketed.columns, col

    cache = tmp_path / "hp_catalog"
    cache.mkdir()
    monkeypatch.setattr("live.hp_catalog.features.CACHE", cache)
    monkeypatch.setattr("live.hp_catalog.features.load_ohlcv", lambda symbol, tf="1h": bars)

    entry = bars["ts"].iloc[300] + pd.Timedelta(hours=1)
    camp = pd.DataFrame(
        {
            "entry_ts": [entry],
            "side": ["short"],
            "symbol": ["TEST"],
            "net_usd": [1.0],
        }
    )
    ann = annotate_catalog(camp, "TEST", tf="1h", rebuild=True)
    assert bool(ann["catalog_causality_ok"].iloc[0])
    assert pd.Timestamp(ann["catalog_available_ts"].iloc[0]) <= pd.Timestamp(ann["entry_ts"].iloc[0])
    assert str(ann["cat_sma200_align"].iloc[0]).startswith("sma200_")
