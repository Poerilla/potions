"""Causal indicator, pattern, and entry-method computations on completed bars."""

from __future__ import annotations

from typing import Dict, Tuple

import numpy as np
import pandas as pd

NY = "America/New_York"


def _s(x) -> pd.Series:
    return x if isinstance(x, pd.Series) else pd.Series(x)


def sma(x: pd.Series, n: int) -> pd.Series:
    return x.rolling(n, min_periods=n).mean()


def ema(x: pd.Series, n: int) -> pd.Series:
    return x.ewm(span=n, adjust=False, min_periods=n).mean()


def rma(x: pd.Series, n: int) -> pd.Series:
    return x.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def wma(x: pd.Series, n: int) -> pd.Series:
    w = np.arange(1, n + 1, dtype=float)

    def _w(a: np.ndarray) -> float:
        return float(np.dot(a, w) / w.sum())

    return x.rolling(n, min_periods=n).apply(_w, raw=True)


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev = close.shift(1)
    return pd.concat([(high - low), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = rma(d.clip(lower=0.0), n)
    dn = rma((-d).clip(lower=0.0), n)
    rs = up / dn.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def atr(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.Series:
    return rma(true_range(high, low, close), n)


def rolling_pct_rank(x: pd.Series, n: int) -> pd.Series:
    def _rank(a: np.ndarray) -> float:
        last = a[-1]
        if not np.isfinite(last):
            return np.nan
        prev = a[np.isfinite(a)]
        if prev.size == 0:
            return np.nan
        return float((prev <= last).mean())

    return x.rolling(n, min_periods=max(10, n // 3)).apply(_rank, raw=True)


def linreg_slope_r2(close: pd.Series, n: int) -> Tuple[pd.Series, pd.Series, pd.Series]:
    x = np.arange(n, dtype=float)
    x = x - x.mean()
    denom = float((x ** 2).sum())

    def _fit(a: np.ndarray) -> float:
        if np.any(~np.isfinite(a)):
            return np.nan
        y = a - a.mean()
        return float((x * y).sum() / denom)

    slope = close.rolling(n, min_periods=n).apply(_fit, raw=True)
    tsf = sma(close, n) + slope * ((n - 1) / 2.0 + 1.0)

    def _r2(a: np.ndarray) -> float:
        if np.any(~np.isfinite(a)):
            return np.nan
        if np.std(a) < 1e-12:
            return 0.0
        yhat_x = np.arange(n, dtype=float)
        corr = np.corrcoef(yhat_x, a)[0, 1]
        return float(corr * corr) if np.isfinite(corr) else np.nan

    r2 = close.rolling(n, min_periods=n).apply(_r2, raw=True)
    return slope, r2, tsf


def kama(close: pd.Series, n: int = 10, fast: int = 2, slow: int = 30) -> pd.Series:
    change = (close - close.shift(n)).abs()
    vol = close.diff().abs().rolling(n, min_periods=n).sum()
    er = change / vol.replace(0.0, np.nan)
    fast_sc = 2.0 / (fast + 1.0)
    slow_sc = 2.0 / (slow + 1.0)
    sc = (er * (fast_sc - slow_sc) + slow_sc) ** 2
    out = np.full(len(close), np.nan)
    vals = close.to_numpy(float)
    scv = sc.to_numpy(float)
    start = n
    if start < len(vals):
        out[start] = vals[start]
        for i in range(start + 1, len(vals)):
            prev = out[i - 1]
            if not np.isfinite(prev) or not np.isfinite(scv[i]) or not np.isfinite(vals[i]):
                out[i] = prev if np.isfinite(prev) else vals[i]
            else:
                out[i] = prev + scv[i] * (vals[i] - prev)
    return pd.Series(out, index=close.index)


def vidya(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    su = d.clip(lower=0.0).rolling(n, min_periods=n).sum()
    sd = (-d).clip(lower=0.0).rolling(n, min_periods=n).sum()
    cmo = 100.0 * (su - sd) / (su + sd).replace(0.0, np.nan)
    alpha0 = 2.0 / (n + 1.0)
    alpha = alpha0 * (cmo.abs() / 100.0)
    out = np.full(len(close), np.nan)
    vals = close.to_numpy(float)
    av = alpha.to_numpy(float)
    started = False
    for i in range(len(vals)):
        if not started:
            if np.isfinite(vals[i]) and np.isfinite(av[i]):
                out[i] = vals[i]
                started = True
            continue
        a = av[i] if np.isfinite(av[i]) else 0.0
        out[i] = out[i - 1] + a * (vals[i] - out[i - 1])
    return pd.Series(out, index=close.index)


def hma(close: pd.Series, n: int = 16) -> pd.Series:
    half = max(1, n // 2)
    sqrt_n = max(1, int(np.sqrt(n)))
    return wma(2.0 * wma(close, half) - wma(close, n), sqrt_n)


def zlema(close: pd.Series, n: int = 20) -> pd.Series:
    lag = max(1, (n - 1) // 2)
    return ema(close + (close - close.shift(lag)), n)


def dema(close: pd.Series, n: int) -> pd.Series:
    e1 = ema(close, n)
    return 2.0 * e1 - ema(e1, n)


def tema(close: pd.Series, n: int) -> pd.Series:
    e1 = ema(close, n)
    e2 = ema(e1, n)
    e3 = ema(e2, n)
    return 3.0 * e1 - 3.0 * e2 + e3


def trima(close: pd.Series, n: int) -> pd.Series:
    n1 = int(np.ceil(n / 2.0))
    n2 = int(np.floor(n / 2.0) + 1)
    return sma(sma(close, n1), n2)


def super_smoother(close: pd.Series, n: int = 10) -> pd.Series:
    a1 = np.exp(-1.414 * np.pi / n)
    b1 = 2.0 * a1 * np.cos(1.414 * np.pi / n)
    c2 = b1
    c3 = -a1 * a1
    c1 = 1.0 - c2 - c3
    x = close.to_numpy(float)
    f = np.full(len(x), np.nan)
    for i in range(len(x)):
        if i < 2 or not np.isfinite(x[i]):
            f[i] = x[i]
            continue
        x1 = x[i - 1] if np.isfinite(x[i - 1]) else x[i]
        f1 = f[i - 1] if np.isfinite(f[i - 1]) else x[i]
        f2 = f[i - 2] if np.isfinite(f[i - 2]) else x[i]
        f[i] = c1 * (x[i] + x1) / 2.0 + c2 * f1 + c3 * f2
    return pd.Series(f, index=close.index)


def parabolic_sar(high: pd.Series, low: pd.Series, af0: float = 0.02, af_max: float = 0.2) -> pd.Series:
    h = high.to_numpy(float)
    l = low.to_numpy(float)
    n = len(h)
    sar = np.full(n, np.nan)
    if n < 3:
        return pd.Series(sar, index=high.index)
    bull = True
    af = af0
    ep = h[0]
    sar[0] = l[0]
    for i in range(1, n):
        prev = sar[i - 1]
        sar[i] = prev + af * (ep - prev)
        if bull:
            sar[i] = min(sar[i], l[i - 1], l[i - 2] if i >= 2 else l[i - 1])
            if l[i] < sar[i]:
                bull = False
                sar[i] = ep
                ep = l[i]
                af = af0
            else:
                if h[i] > ep:
                    ep = h[i]
                    af = min(af + af0, af_max)
        else:
            sar[i] = max(sar[i], h[i - 1], h[i - 2] if i >= 2 else h[i - 1])
            if h[i] > sar[i]:
                bull = True
                sar[i] = ep
                ep = h[i]
                af = af0
            else:
                if l[i] < ep:
                    ep = l[i]
                    af = min(af + af0, af_max)
    return pd.Series(sar, index=high.index)


def supertrend(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 10, mult: float = 3.0) -> Tuple[pd.Series, pd.Series]:
    atr_n = atr(high, low, close, n)
    hl2 = (high + low) / 2.0
    ub = (hl2 + mult * atr_n).to_numpy(float)
    lb = (hl2 - mult * atr_n).to_numpy(float)
    c = close.to_numpy(float)
    nbar = len(c)
    fu = ub.copy()
    fl = lb.copy()
    st = np.full(nbar, np.nan)
    direction = np.full(nbar, np.nan)
    for i in range(nbar):
        if i == 0 or not np.isfinite(ub[i]):
            continue
        fu[i] = ub[i] if (not np.isfinite(fu[i - 1]) or ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (not np.isfinite(fl[i - 1]) or lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1]) else fl[i - 1]
        prev_dir = direction[i - 1] if np.isfinite(direction[i - 1]) else 1.0
        if prev_dir >= 0:
            direction[i] = -1.0 if c[i] < fl[i] else 1.0
        else:
            direction[i] = 1.0 if c[i] > fu[i] else -1.0
        st[i] = fl[i] if direction[i] > 0 else fu[i]
    return pd.Series(st, index=close.index), pd.Series(direction, index=close.index)


def adx_di(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> Tuple[pd.Series, pd.Series, pd.Series]:
    up = high.diff()
    dn = -low.diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = true_range(high, low, close)
    atr_n = rma(tr, n)
    plus_di = 100.0 * rma(pd.Series(plus_dm, index=high.index), n) / atr_n.replace(0.0, np.nan)
    minus_di = 100.0 * rma(pd.Series(minus_dm, index=high.index), n) / atr_n.replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    adx = rma(dx, n)
    return adx, plus_di, minus_di


def ichimoku(high: pd.Series, low: pd.Series, close: pd.Series) -> Dict[str, pd.Series]:
    tenkan = (high.rolling(9).max() + low.rolling(9).min()) / 2.0
    kijun = (high.rolling(26).max() + low.rolling(26).min()) / 2.0
    span_a_raw = (tenkan + kijun) / 2.0
    span_b_raw = (high.rolling(52).max() + low.rolling(52).min()) / 2.0
    # Cloud visible at t was computed 26 bars earlier.
    return {
        "tenkan": tenkan,
        "kijun": kijun,
        "span_a": span_a_raw.shift(26),
        "span_b": span_b_raw.shift(26),
        "chikou_vs_close": close - close.shift(26),
    }


def alligator(high: pd.Series, low: pd.Series) -> Dict[str, pd.Series]:
    hl2 = (high + low) / 2.0
    jaw = rma(hl2, 13).shift(8)
    teeth = rma(hl2, 8).shift(5)
    lips = rma(hl2, 5).shift(3)
    return {"jaw": jaw, "teeth": teeth, "lips": lips}


def fisher_transform(high: pd.Series, low: pd.Series, n: int = 10) -> pd.Series:
    hl2 = (high + low) / 2.0
    hh = hl2.rolling(n).max()
    ll = hl2.rolling(n).min()
    raw = 2.0 * ((hl2 - ll) / (hh - ll).replace(0.0, np.nan) - 0.5)
    x = np.zeros(len(hl2))
    f = np.zeros(len(hl2))
    rv = raw.to_numpy(float)
    for i in range(len(hl2)):
        v = 0.0 if not np.isfinite(rv[i]) else rv[i]
        prev_x = x[i - 1] if i else 0.0
        xv = 0.33 * v + 0.67 * prev_x
        xv = max(min(xv, 0.999), -0.999)
        x[i] = xv
        prev_f = f[i - 1] if i else 0.0
        f[i] = 0.5 * np.log((1.0 + xv) / (1.0 - xv)) + 0.5 * prev_f
    return pd.Series(f, index=high.index)


def laguerre_rsi(close: pd.Series, gamma: float = 0.5) -> pd.Series:
    c = close.to_numpy(float)
    l0 = l1 = l2 = l3 = 0.0
    out = np.full(len(c), np.nan)
    started = False
    for i, px in enumerate(c):
        if not np.isfinite(px):
            continue
        if not started:
            l0 = l1 = l2 = l3 = px
            started = True
            out[i] = 0.5
            continue
        l0_n = (1.0 - gamma) * px + gamma * l0
        l1_n = -gamma * l0_n + l0 + gamma * l1
        l2_n = -gamma * l1_n + l1 + gamma * l2
        l3_n = -gamma * l2_n + l2 + gamma * l3
        cu = 0.0
        cd = 0.0
        if l0_n >= l1_n:
            cu += l0_n - l1_n
        else:
            cd += l1_n - l0_n
        if l1_n >= l2_n:
            cu += l1_n - l2_n
        else:
            cd += l2_n - l1_n
        if l2_n >= l3_n:
            cu += l2_n - l3_n
        else:
            cd += l3_n - l2_n
        out[i] = cu / (cu + cd) if (cu + cd) else 0.0
        l0, l1, l2, l3 = l0_n, l1_n, l2_n, l3_n
    return pd.Series(out, index=close.index)


def confirmed_swings(high: pd.Series, low: pd.Series, k: int = 2) -> Tuple[pd.Series, pd.Series]:
    """Swing known at i+k. Value is the pivot price, else NaN, stamped at confirm bar."""
    h = high.to_numpy(float)
    l = low.to_numpy(float)
    n = len(h)
    sh = np.full(n, np.nan)
    sl = np.full(n, np.nan)
    win = 2 * k + 1
    for i in range(k, n - k):
        if h[i] >= np.nanmax(h[i - k : i + k + 1]) and np.isfinite(h[i]):
            sh[i + k] = h[i]
        if l[i] <= np.nanmin(l[i - k : i + k + 1]) and np.isfinite(l[i]):
            sl[i + k] = l[i]
    _ = win
    return pd.Series(sh, index=high.index), pd.Series(sl, index=low.index)


def last_confirmed_level(pivots: pd.Series) -> pd.Series:
    return pivots.ffill()


def bars_since_extreme(x: pd.Series, n: int, how: str) -> pd.Series:
    def _ago(a: np.ndarray) -> float:
        if how == "high":
            idx = int(np.nanargmax(a))
        else:
            idx = int(np.nanargmin(a))
        return float(len(a) - 1 - idx)

    return x.rolling(n, min_periods=n).apply(_ago, raw=True)


def session_vwap(df: pd.DataFrame) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].fillna(0.0)
    day = df["ts"].dt.tz_convert(NY).dt.normalize()
    pv = (tp * vol).groupby(day).cumsum()
    vv = vol.groupby(day).cumsum().replace(0.0, np.nan)
    return pv / vv


def compute_raw(df: pd.DataFrame) -> pd.DataFrame:
    """Return raw causal columns aligned to completed bars in ``df``."""
    out = df.copy()
    o, h, l, c, v = out["open"], out["high"], out["low"], out["close"], out["volume"].fillna(0.0)
    hl2 = (h + l) / 2.0
    tp = (h + l + c) / 3.0
    rng = (h - l).replace(0.0, np.nan)

    out["sma20"] = sma(c, 20)
    out["sma50"] = sma(c, 50)
    out["sma200"] = sma(c, 200)
    out["ema12"] = ema(c, 12)
    out["ema20"] = ema(c, 20)
    out["ema26"] = ema(c, 26)
    out["ema50"] = ema(c, 50)
    out["wma20"] = wma(c, 20)
    out["dema20"] = dema(c, 20)
    out["tema20"] = tema(c, 20)
    out["trima20"] = trima(c, 20)
    out["hma16"] = hma(c, 16)
    out["zlema20"] = zlema(c, 20)
    out["kama10"] = kama(c, 10)
    out["vidya14"] = vidya(c, 14)
    out["vwma20"] = (c * v).rolling(20).sum() / v.rolling(20).sum().replace(0.0, np.nan)
    out["rma14"] = rma(c, 14)
    slope, r2, tsf = linreg_slope_r2(c, 20)
    out["linreg_slope"] = slope
    out["linreg_r2"] = r2
    out["tsf20"] = tsf
    out["psar"] = parabolic_sar(h, l)
    st, st_dir = supertrend(h, l, c, 10, 3.0)
    out["supertrend"] = st
    out["supertrend_dir"] = st_dir
    out["donchian_hh20"] = h.rolling(20).max().shift(1)
    out["donchian_ll20"] = l.rolling(20).min().shift(1)
    out["donchian_hh55"] = h.rolling(55).max().shift(1)
    out["donchian_ll55"] = l.rolling(55).min().shift(1)
    ichi = ichimoku(h, l, c)
    out["ichi_tenkan"] = ichi["tenkan"]
    out["ichi_kijun"] = ichi["kijun"]
    out["ichi_span_a"] = ichi["span_a"]
    out["ichi_span_b"] = ichi["span_b"]
    adx, pdi, mdi = adx_di(h, l, c, 14)
    out["adx"] = adx
    out["plus_di"] = pdi
    out["minus_di"] = mdi
    out["adxr"] = (adx + adx.shift(14)) / 2.0
    out["aroon_up"] = 100.0 * (25 - bars_since_extreme(h, 25, "high")) / 25.0
    out["aroon_dn"] = 100.0 * (25 - bars_since_extreme(l, 25, "low")) / 25.0
    out["aroon_osc"] = out["aroon_up"] - out["aroon_dn"]
    vm_plus = (h - l.shift(1)).abs()
    vm_minus = (l - h.shift(1)).abs()
    tr = true_range(h, l, c)
    out["vortex_plus"] = vm_plus.rolling(14).sum() / tr.rolling(14).sum().replace(0.0, np.nan)
    out["vortex_minus"] = vm_minus.rolling(14).sum() / tr.rolling(14).sum().replace(0.0, np.nan)
    al = alligator(h, l)
    out["alli_jaw"] = al["jaw"]
    out["alli_teeth"] = al["teeth"]
    out["alli_lips"] = al["lips"]
    hh14 = h.rolling(14).max()
    ll14 = l.rolling(14).min()
    out["chop14"] = 100.0 * np.log10(tr.rolling(14).sum() / (hh14 - ll14).replace(0.0, np.nan)) / np.log10(14)
    out["vhf28"] = (c.rolling(28).max() - c.rolling(28).min()) / c.diff().abs().rolling(28).sum().replace(0.0, np.nan)
    out["er10"] = (c - c.shift(10)).abs() / c.diff().abs().rolling(10).sum().replace(0.0, np.nan)
    ret = c.pct_change()
    var1 = ret.rolling(20).var()
    ret5 = c.pct_change(5)
    var5 = ret5.rolling(20).var()
    out["var_ratio"] = var5 / (5.0 * var1.replace(0.0, np.nan))
    out["hurst_proxy"] = 0.5 * np.log(out["var_ratio"].clip(lower=1e-9)) / np.log(5.0) + 0.5
    out["sma_cross_regime"] = np.where(out["sma50"] > out["sma200"], "golden", np.where(out["sma50"] < out["sma200"], "death", "flat"))
    e8, e13, e21, e34, e55 = ema(c, 8), ema(c, 13), ema(c, 21), ema(c, 34), ema(c, 55)
    bull_rib = (e8 > e13) & (e13 > e21) & (e21 > e34) & (e34 > e55)
    bear_rib = (e8 < e13) & (e13 < e21) & (e21 < e34) & (e34 < e55)
    out["ribbon"] = np.where(bull_rib, "ribbon_bull", np.where(bear_rib, "ribbon_bear", "ribbon_mixed"))
    out["tsmom_50"] = np.sign(c / c.shift(50) - 1.0)
    out["ssmooth10"] = super_smoother(c, 10)
    ha_close = (o + h + l + c) / 4.0
    ha_open = ((ha_close.shift(1) + ((o.shift(1) + h.shift(1) + l.shift(1) + c.shift(1)) / 4.0)) / 2.0)
    # causal HA open uses prior HA values
    ha_o = np.full(len(c), np.nan)
    ha_c = ha_close.to_numpy(float)
    o0 = o.to_numpy(float)
    for i in range(len(c)):
        if i == 0:
            ha_o[i] = (o0[i] + ha_c[i]) / 2.0
        else:
            ha_o[i] = (ha_o[i - 1] + ha_c[i - 1]) / 2.0
    out["ha_close"] = ha_close
    out["ha_open"] = pd.Series(ha_o, index=c.index)
    _ = ha_open

    out["ema20_k"] = ema(c, 20)
    out["atr10"] = atr(h, l, c, 10)
    out["atr14"] = atr(h, l, c, 14)
    out["keltner_up"] = out["ema20_k"] + 2.0 * out["atr10"]
    out["keltner_dn"] = out["ema20_k"] - 2.0 * out["atr10"]
    mid = sma(c, 20)
    sd = c.rolling(20, min_periods=20).std(ddof=0)
    out["bb_mid"] = mid
    out["bb_up"] = mid + 2.0 * sd
    out["bb_dn"] = mid - 2.0 * sd
    out["bb_pctb"] = (c - out["bb_dn"]) / (out["bb_up"] - out["bb_dn"]).replace(0.0, np.nan)
    out["bb_bw"] = (out["bb_up"] - out["bb_dn"]) / mid.replace(0.0, np.nan)
    out["bb_bw_pct"] = rolling_pct_rank(out["bb_bw"], 100)
    out["tr"] = tr
    out["natr"] = 100.0 * out["atr14"] / c.replace(0.0, np.nan)
    out["natr_pct"] = rolling_pct_rank(out["natr"], 100)
    logret = np.log(c).diff()
    out["hv20"] = logret.rolling(20).std() * np.sqrt(252.0)
    hl = (h / l).replace(0.0, np.nan)
    out["parkinson20"] = np.sqrt((1.0 / (4.0 * 20 * np.log(2.0))) * (np.log(hl) ** 2).rolling(20).sum())
    gk = 0.5 * (np.log(h / l) ** 2) - (2.0 * np.log(2.0) - 1.0) * (np.log(c / o) ** 2)
    out["garman_klass20"] = np.sqrt(gk.rolling(20).mean().clip(lower=0.0))
    out["chaikin_vol"] = 100.0 * (ema(h - l, 10) / ema(h - l, 10).shift(10) - 1.0)
    ema_hl = ema(h - l, 9)
    out["mass_index"] = (ema_hl / ema(ema_hl, 9)).rolling(25).sum()
    rollmax = c.rolling(14).max()
    dd_pct = (c - rollmax) / rollmax.replace(0.0, np.nan) * 100.0
    out["ulcer14"] = np.sqrt((dd_pct ** 2).rolling(14).mean())
    out["stdev20"] = sd
    out["zscore20"] = (c - mid) / sd.replace(0.0, np.nan)
    out["pct_rank20"] = rolling_pct_rank(c, 20)
    out["ibs"] = (c - l) / rng
    bar_rng = h - l
    out["nr4"] = bar_rng == bar_rng.rolling(4).min()
    out["nr7"] = bar_rng == bar_rng.rolling(7).min()
    out["inside_bar"] = (h < h.shift(1)) & (l > l.shift(1))
    out["outside_bar"] = (h > h.shift(1)) & (l < l.shift(1))
    out["chandelier_long"] = h.rolling(22).max() - 3.0 * atr(h, l, c, 22)
    out["chandelier_short"] = l.rolling(22).min() + 3.0 * atr(h, l, c, 22)
    out["adr14"] = (h - l).rolling(14).mean()
    daily_range = (h - l)
    out["p75_range"] = daily_range.rolling(20).quantile(0.75).shift(1)
    out["ttm_squeeze"] = (out["bb_up"] < out["keltner_up"]) & (out["bb_dn"] > out["keltner_dn"])

    out["roc12"] = 100.0 * (c / c.shift(12) - 1.0)
    out["mom10"] = c - c.shift(10)
    out["rsi14"] = rsi(c, 14)
    out["rsi2"] = rsi(c, 2)
    streak = np.zeros(len(c))
    cv = c.to_numpy(float)
    for i in range(1, len(c)):
        if cv[i] > cv[i - 1]:
            streak[i] = streak[i - 1] + 1 if streak[i - 1] > 0 else 1
        elif cv[i] < cv[i - 1]:
            streak[i] = streak[i - 1] - 1 if streak[i - 1] < 0 else -1
        else:
            streak[i] = 0
    out["rsi_streak2"] = rsi(pd.Series(streak, index=c.index), 2)
    out["pctrank_roc100"] = rolling_pct_rank(c.pct_change(), 100) * 100.0
    out["connors_rsi"] = (out["rsi2"] + out["rsi_streak2"] + out["pctrank_roc100"]) / 3.0
    ll14s = l.rolling(14).min()
    hh14s = h.rolling(14).max()
    out["stoch_k"] = 100.0 * (c - ll14s) / (hh14s - ll14s).replace(0.0, np.nan)
    out["stoch_d"] = sma(out["stoch_k"], 3)
    rsi_min = out["rsi14"].rolling(14).min()
    rsi_max = out["rsi14"].rolling(14).max()
    out["stoch_rsi"] = (out["rsi14"] - rsi_min) / (rsi_max - rsi_min).replace(0.0, np.nan)
    out["willr"] = -100.0 * (hh14s - c) / (hh14s - ll14s).replace(0.0, np.nan)
    out["macd"] = out["ema12"] - out["ema26"]
    out["macd_signal"] = ema(out["macd"], 9)
    out["macd_hist"] = out["macd"] - out["macd_signal"]
    out["ppo"] = 100.0 * (out["ema12"] - out["ema26"]) / out["ema26"].replace(0.0, np.nan)
    out["apo"] = out["ema12"] - out["ema26"]
    out["trix"] = ema(ema(ema(c, 15), 15), 15).pct_change() * 100.0
    mad = (tp - sma(tp, 20)).abs().rolling(20).mean()
    out["cci20"] = (tp - sma(tp, 20)) / (0.015 * mad.replace(0.0, np.nan))
    su = c.diff().clip(lower=0.0).rolling(14).sum()
    sdn = (-c.diff()).clip(lower=0.0).rolling(14).sum()
    out["cmo14"] = 100.0 * (su - sdn) / (su + sdn).replace(0.0, np.nan)
    out["ao"] = sma(hl2, 5) - sma(hl2, 34)
    out["ac"] = out["ao"] - sma(out["ao"], 5)
    bp = c - l
    tr_uo = true_range(h, l, c)
    a7 = bp.rolling(7).sum() / tr_uo.rolling(7).sum().replace(0.0, np.nan)
    a14 = bp.rolling(14).sum() / tr_uo.rolling(14).sum().replace(0.0, np.nan)
    a28 = bp.rolling(28).sum() / tr_uo.rolling(28).sum().replace(0.0, np.nan)
    out["uo"] = 100.0 * (4.0 * a7 + 2.0 * a14 + a28) / 7.0
    out["fisher"] = fisher_transform(h, l, 10)
    out["dpo20"] = c - sma(c, 20).shift(20 // 2 + 1)
    roc_a = sma(100.0 * (c / c.shift(10) - 1.0), 10)
    roc_b = sma(100.0 * (c / c.shift(15) - 1.0), 10)
    roc_c = sma(100.0 * (c / c.shift(20) - 1.0), 10)
    roc_d = sma(100.0 * (c / c.shift(30) - 1.0), 15)
    out["kst"] = roc_a + 2 * roc_b + 3 * roc_c + 4 * roc_d
    out["coppock"] = wma(100.0 * (c / c.shift(14) - 1.0) + 100.0 * (c / c.shift(11) - 1.0), 10)
    out["bop"] = (c - o) / rng
    out["qstick"] = sma(c - o, 8)
    out["forecast_osc"] = 100.0 * (c - out["tsf20"]) / c.replace(0.0, np.nan)
    out["elder_bull"] = h - out["ema20"].where(out["ema20"].notna(), ema(c, 13))
    ema13 = ema(c, 13)
    out["elder_bull"] = h - ema13
    out["elder_bear"] = l - ema13
    macd_stoch_src = out["macd"]
    ll_m = macd_stoch_src.rolling(10).min()
    hh_m = macd_stoch_src.rolling(10).max()
    st1 = 100.0 * (macd_stoch_src - ll_m) / (hh_m - ll_m).replace(0.0, np.nan)
    ll2 = st1.rolling(10).min()
    hh2 = st1.rolling(10).max()
    out["schaff"] = 100.0 * (st1 - ll2) / (hh2 - ll2).replace(0.0, np.nan)
    out["laguerre_rsi"] = laguerre_rsi(c)
    rvi_num = sma(((c - o) + 2 * (c.shift(1) - o.shift(1)) + 2 * (c.shift(2) - o.shift(2)) + (c.shift(3) - o.shift(3))) / 6.0, 4)
    rvi_den = sma(((h - l) + 2 * (h.shift(1) - l.shift(1)) + 2 * (h.shift(2) - l.shift(2)) + (h.shift(3) - l.shift(3))) / 6.0, 4)
    out["rvi"] = rvi_num / rvi_den.replace(0.0, np.nan)
    out["rvi_signal"] = (out["rvi"] + 2 * out["rvi"].shift(1) + 2 * out["rvi"].shift(2) + out["rvi"].shift(3)) / 6.0
    ema13_slope = ema13.diff()
    hist_slope = out["macd_hist"].diff()
    out["elder_impulse"] = np.where(
        (ema13_slope > 0) & (hist_slope > 0),
        "impulse_green",
        np.where((ema13_slope < 0) & (hist_slope < 0), "impulse_red", "impulse_blue"),
    )
    out["cardwell"] = np.where(out["rsi14"] >= 40, np.where(out["rsi14"] <= 80, "rsi_bull_range", "rsi_above_80"), np.where(out["rsi14"] >= 20, "rsi_bear_range", "rsi_below_20"))

    # Volume
    direction = np.sign(c.diff()).fillna(0.0)
    out["obv"] = (direction * v).cumsum()
    clv = (((c - l) - (h - c)) / rng).fillna(0.0)
    out["ad_line"] = (clv * v).cumsum()
    out["chaikin_osc"] = ema(out["ad_line"], 3) - ema(out["ad_line"], 10)
    out["cmf20"] = (clv * v).rolling(20).sum() / v.rolling(20).sum().replace(0.0, np.nan)
    raw_mf = tp * v
    pos_mf = raw_mf.where(tp > tp.shift(1), 0.0)
    neg_mf = raw_mf.where(tp < tp.shift(1), 0.0)
    out["mfi14"] = 100.0 - 100.0 / (1.0 + pos_mf.rolling(14).sum() / neg_mf.rolling(14).sum().replace(0.0, np.nan))
    out["session_vwap"] = session_vwap(out)
    vwap_dev = tp - out["session_vwap"]
    out["vwap_std"] = vwap_dev.groupby(out["ts"].dt.tz_convert(NY).dt.normalize()).transform(lambda s: s.expanding().std())
    out["rel_volume"] = v / v.rolling(20).mean().replace(0.0, np.nan)
    out["force13"] = ema((c - c.shift(1)) * v, 13)
    mid_move = hl2 - hl2.shift(1)
    box = (v / rng).replace(0.0, np.nan)
    out["eom"] = sma(mid_move / box, 14)
    trend = np.sign(tp.diff()).fillna(0.0)
    vf = v * trend * (2.0 * ((h - l) / ((h + l) / 2.0).replace(0.0, np.nan)) * 100.0).abs()
    out["klinger"] = ema(vf, 34) - ema(vf, 55)
    out["vol_osc"] = (ema(v, 5) - ema(v, 20)) / ema(v, 20).replace(0.0, np.nan)
    nvi = np.ones(len(c))
    pvi = np.ones(len(c))
    vv = v.to_numpy(float)
    rets = c.pct_change().fillna(0.0).to_numpy(float)
    for i in range(1, len(c)):
        nvi[i] = nvi[i - 1] * (1.0 + rets[i]) if vv[i] < vv[i - 1] else nvi[i - 1]
        pvi[i] = pvi[i - 1] * (1.0 + rets[i]) if vv[i] > vv[i - 1] else pvi[i - 1]
    out["nvi"] = nvi
    out["pvi"] = pvi
    out["mfi_williams"] = (h - l) / v.replace(0.0, np.nan)
    th = np.maximum(h, c.shift(1))
    tl = np.minimum(l, c.shift(1))
    wad = np.where(c > c.shift(1), c - tl, np.where(c < c.shift(1), c - th, 0.0))
    out["williams_ad"] = pd.Series(wad, index=c.index).cumsum()

    # Session / levels from completed prior day on this clock
    day = out["ts"].dt.tz_convert(NY).dt.normalize()
    daily = out.groupby(day, sort=True).agg(d_high=("high", "max"), d_low=("low", "min"), d_close=("close", "last"), d_open=("open", "first"))
    daily["prev_high"] = daily["d_high"].shift(1)
    daily["prev_low"] = daily["d_low"].shift(1)
    daily["prev_close"] = daily["d_close"].shift(1)
    daily["prev_open"] = daily["d_open"].shift(1)
    out = out.join(daily[["prev_high", "prev_low", "prev_close", "prev_open", "d_open"]], on=day)
    out["pivot_p"] = (out["prev_high"] + out["prev_low"] + out["prev_close"]) / 3.0
    out["pivot_r1"] = 2.0 * out["pivot_p"] - out["prev_low"]
    out["pivot_s1"] = 2.0 * out["pivot_p"] - out["prev_high"]
    out["camarilla_r3"] = out["prev_close"] + 1.1 * (out["prev_high"] - out["prev_low"]) / 4.0
    out["camarilla_s3"] = out["prev_close"] - 1.1 * (out["prev_high"] - out["prev_low"]) / 4.0
    out["woodie_p"] = (out["prev_high"] + out["prev_low"] + 2.0 * out["d_open"]) / 4.0
    out["gap"] = out["d_open"] - out["prev_close"]
    out["gap_atr"] = out["gap"] / out["atr14"].replace(0.0, np.nan)
    out["dist_sma_atr"] = (c - out["sma20"]) / out["atr14"].replace(0.0, np.nan)
    week = out["ts"].dt.tz_convert(NY).dt.to_period("W-SUN")
    weekly = out.groupby(week, sort=True).agg(w_high=("high", "max"), w_low=("low", "min"), w_close=("close", "last"))
    weekly["prev_w_high"] = weekly["w_high"].shift(1)
    weekly["prev_w_low"] = weekly["w_low"].shift(1)
    weekly["prev_w_close"] = weekly["w_close"].shift(1)
    out = out.join(weekly[["prev_w_high", "prev_w_low", "prev_w_close"]], on=week)
    month = out["ts"].dt.tz_convert(NY).dt.to_period("M")
    monthly = out.groupby(month, sort=True).agg(m_high=("high", "max"), m_low=("low", "min"), m_close=("close", "last"))
    monthly["prev_m_high"] = monthly["m_high"].shift(1)
    monthly["prev_m_low"] = monthly["m_low"].shift(1)
    monthly["prev_m_close"] = monthly["m_close"].shift(1)
    out = out.join(monthly[["prev_m_high", "prev_m_low", "prev_m_close"]], on=month)

    # Opening range / IB / Asia using NY clock on this bar series
    ts = out["ts"].dt.tz_convert(NY)
    minutes = ts.dt.hour * 60 + ts.dt.minute
    sess = ts.dt.normalize()
    hourly = _looks_hourly(out)
    if hourly:
        # Left-labeled 1h bars: 09:00 bar covers the cash open hour.
        or_mask = (minutes >= 9 * 60) & (minutes < 10 * 60)
        ib_mask = (minutes >= 9 * 60) & (minutes < 11 * 60)
        or_done_min = 10 * 60
        ib_done_min = 11 * 60
    else:
        or_mask = (minutes >= 9 * 60 + 30) & (minutes < 10 * 60)
        ib_mask = (minutes >= 9 * 60 + 30) & (minutes < 10 * 60 + 30)
        or_done_min = 10 * 60
        ib_done_min = 10 * 60 + 30
    asia_mask = minutes >= 19 * 60
    or_hi = out["high"].where(or_mask).groupby(sess).transform("max")
    or_lo = out["low"].where(or_mask).groupby(sess).transform("min")
    ib_hi = out["high"].where(ib_mask).groupby(sess).transform("max")
    ib_lo = out["low"].where(ib_mask).groupby(sess).transform("min")
    asia_hi = out["high"].where(asia_mask).groupby(sess).transform("max")
    asia_lo = out["low"].where(asia_mask).groupby(sess).transform("min")
    # Known only after the window completes: freeze expanding values until window end, then hold.
    or_done = minutes >= or_done_min
    ib_done = minutes >= ib_done_min
    asia_done = (minutes >= 0) & (minutes < 19 * 60)
    out["or_high"] = or_hi.where(or_done).groupby(sess).ffill()
    out["or_low"] = or_lo.where(or_done).groupby(sess).ffill()
    out["ib_high"] = ib_hi.where(ib_done).groupby(sess).ffill()
    out["ib_low"] = ib_lo.where(ib_done).groupby(sess).ffill()
    # Asia 19:00-24:00 is known next calendar morning; map prior session asia onto next day via shift of daily asia.
    asia_day = out.loc[asia_mask].groupby(sess).agg(asia_high=("high", "max"), asia_low=("low", "min"))
    asia_day["asia_high_next"] = asia_day["asia_high"]
    asia_day["asia_low_next"] = asia_day["asia_low"]
    # available next session date
    asia_next = asia_day.copy()
    asia_next.index = asia_next.index + pd.Timedelta(days=1)
    out = out.join(asia_next[["asia_high_next", "asia_low_next"]].rename(columns={"asia_high_next": "asia_high", "asia_low_next": "asia_low"}), on=sess)
    _ = (asia_hi, asia_lo, asia_done)

    out["ipda20_high"] = h.rolling(20 * 24 if _looks_hourly(out) else 20).max().shift(1)
    out["ipda20_low"] = l.rolling(20 * 24 if _looks_hourly(out) else 20).min().shift(1)
    out["true_day_open"] = out.groupby(sess)["open"].transform("first")

    sh, sl = confirmed_swings(h, l, k=2)
    out["swing_high_px"] = sh
    out["swing_low_px"] = sl
    out["last_swing_high"] = last_confirmed_level(sh)
    out["last_swing_low"] = last_confirmed_level(sl)
    prev_sh = out["last_swing_high"].shift(1)
    prev_sl = out["last_swing_low"].shift(1)
    hh = out["last_swing_high"] > prev_sh
    hl_s = out["last_swing_low"] > prev_sl
    lh = out["last_swing_high"] < prev_sh
    ll = out["last_swing_low"] < prev_sl
    out["swing_structure"] = np.where(hh & hl_s, "hh_hl", np.where(lh & ll, "lh_ll", "structure_mixed"))
    out["bos_up"] = c > out["last_swing_high"].shift(1)
    out["bos_dn"] = c < out["last_swing_low"].shift(1)
    out["choch_dn"] = (out["swing_structure"] == "hh_hl") & (c < out["last_swing_low"])
    out["choch_up"] = (out["swing_structure"] == "lh_ll") & (c > out["last_swing_high"])
    body = (c - o).abs()
    out["displacement"] = (body >= 1.5 * out["atr14"]) & ((body / rng) >= 0.7)
    out["mss_up"] = out["choch_up"] & out["displacement"]
    out["mss_dn"] = out["choch_dn"] & out["displacement"]

    out["fvg_bull"] = l > h.shift(2)
    out["fvg_bear"] = h < l.shift(2)
    out["fvg_bull_low"] = np.where(out["fvg_bull"], h.shift(2), np.nan)
    out["fvg_bull_high"] = np.where(out["fvg_bull"], l, np.nan)
    out["fvg_bear_low"] = np.where(out["fvg_bear"], h, np.nan)
    out["fvg_bear_high"] = np.where(out["fvg_bear"], l.shift(2), np.nan)
    out["ifvg_bear"] = out["fvg_bull"].shift(1).fillna(False) & (c < out["fvg_bull_low"].shift(1))
    out["ifvg_bull"] = out["fvg_bear"].shift(1).fillna(False) & (c > out["fvg_bear_high"].shift(1))

    # Order block: last opposite candle before displacement that also breaks structure
    bull_ob = (c.shift(1) < o.shift(1)) & out["displacement"] & (c > o) & out["bos_up"]
    bear_ob = (c.shift(1) > o.shift(1)) & out["displacement"] & (c < o) & out["bos_dn"]
    out["ob_bull_high"] = np.where(bull_ob, h.shift(1), np.nan)
    out["ob_bull_low"] = np.where(bull_ob, l.shift(1), np.nan)
    out["ob_bear_high"] = np.where(bear_ob, h.shift(1), np.nan)
    out["ob_bear_low"] = np.where(bear_ob, l.shift(1), np.nan)
    out["ob_bull_high"] = pd.Series(out["ob_bull_high"], index=out.index).ffill()
    out["ob_bull_low"] = pd.Series(out["ob_bull_low"], index=out.index).ffill()
    out["ob_bear_high"] = pd.Series(out["ob_bear_high"], index=out.index).ffill()
    out["ob_bear_low"] = pd.Series(out["ob_bear_low"], index=out.index).ffill()
    out["rejection_bull"] = ((o.combine(c, min) - l) >= 2.0 * body) & (l <= out["last_swing_low"] + 0.1 * out["atr14"])
    out["rejection_bear"] = ((h - o.combine(c, max)) >= 2.0 * body) & (h >= out["last_swing_high"] - 0.1 * out["atr14"])
    out["vacuum_gap"] = out["gap"].abs() > 0.5 * out["atr14"]

    tol = 0.15 * out["atr14"]
    out["eqh"] = (out["last_swing_high"] - out["last_swing_high"].shift(1)).abs() <= tol
    out["eql"] = (out["last_swing_low"] - out["last_swing_low"].shift(1)).abs() <= tol
    out["sweep_high"] = (h > out["last_swing_high"].shift(1)) & (c < out["last_swing_high"].shift(1))
    out["sweep_low"] = (l < out["last_swing_low"].shift(1)) & (c > out["last_swing_low"].shift(1))
    dealing_hi = out["last_swing_high"]
    dealing_lo = out["last_swing_low"]
    eq = (dealing_hi + dealing_lo) / 2.0
    out["dealing_eq"] = eq
    out["premium"] = c > eq
    out["discount"] = c < eq
    rng_sw = (dealing_hi - dealing_lo).replace(0.0, np.nan)
    out["ote_long"] = (c <= dealing_hi - 0.618 * rng_sw) & (c >= dealing_hi - 0.786 * rng_sw)
    out["ote_short"] = (c >= dealing_lo + 0.618 * rng_sw) & (c <= dealing_lo + 0.786 * rng_sw)
    out["fib_382"] = dealing_lo + 0.382 * rng_sw
    out["fib_618"] = dealing_lo + 0.618 * rng_sw
    hour = ts.dt.hour
    out["killzone"] = np.where(
        (hour >= 2) & (hour < 5),
        "london_kz",
        np.where((hour >= 7) & (hour < 10), "ny_kz", np.where((hour >= 10) & (hour < 11), "silver_bullet", "kz_none")),
    )
    out["judas_up"] = (hour < 10) & out["sweep_high"]
    out["judas_dn"] = (hour < 10) & out["sweep_low"]

    # Candles
    body_frac = body / rng
    upper = h - o.combine(c, max)
    lower = o.combine(c, min) - l
    out["doji"] = body_frac <= 0.1
    out["hammer"] = (lower >= 2.0 * body) & (upper <= 0.3 * rng) & (c.shift(5) > c)
    out["shooting_star"] = (upper >= 2.0 * body) & (lower <= 0.3 * rng) & (c.shift(5) < c)
    out["marubozu"] = body_frac >= 0.95
    out["spinning_top"] = (body_frac <= 0.3) & (upper > 0.2 * rng) & (lower > 0.2 * rng)
    out["engulf_bull"] = (c.shift(1) < o.shift(1)) & (c > o) & (c >= o.shift(1)) & (o <= c.shift(1))
    out["engulf_bear"] = (c.shift(1) > o.shift(1)) & (c < o) & (c <= o.shift(1)) & (o >= c.shift(1))
    out["harami_bull"] = (c.shift(1) < o.shift(1)) & (c > o) & (o >= c.shift(1)) & (c <= o.shift(1))
    out["harami_bear"] = (c.shift(1) > o.shift(1)) & (c < o) & (o <= c.shift(1)) & (c >= o.shift(1))
    mid1 = (o.shift(1) + c.shift(1)) / 2.0
    out["piercing"] = (c.shift(1) < o.shift(1)) & (c > o) & (c > mid1) & (c < o.shift(1))
    out["dark_cloud"] = (c.shift(1) > o.shift(1)) & (c < o) & (c < mid1) & (c > o.shift(1))
    out["morning_star"] = (c.shift(2) < o.shift(2)) & (body.shift(1) <= 0.3 * rng.shift(1)) & (c > o) & (c > (o.shift(2) + c.shift(2)) / 2.0)
    out["evening_star"] = (c.shift(2) > o.shift(2)) & (body.shift(1) <= 0.3 * rng.shift(1)) & (c < o) & (c < (o.shift(2) + c.shift(2)) / 2.0)
    out["three_soldiers"] = (c > o) & (c.shift(1) > o.shift(1)) & (c.shift(2) > o.shift(2)) & (c > c.shift(1)) & (c.shift(1) > c.shift(2))
    out["three_crows"] = (c < o) & (c.shift(1) < o.shift(1)) & (c.shift(2) < o.shift(2)) & (c < c.shift(1)) & (c.shift(1) < c.shift(2))
    out["tweezer_top"] = (h - h.shift(1)).abs() <= 0.05 * out["atr14"]
    out["tweezer_bot"] = (l - l.shift(1)).abs() <= 0.05 * out["atr14"]
    out["pin_bull"] = lower >= (2.0 / 3.0) * rng
    out["pin_bear"] = upper >= (2.0 / 3.0) * rng
    out["key_rev_up"] = (l < l.shift(1)) & (c > c.shift(1))
    out["key_rev_dn"] = (h > h.shift(1)) & (c < c.shift(1))
    out["kicker_bull"] = (c.shift(1) < o.shift(1)) & (o > h.shift(1))
    out["kicker_bear"] = (c.shift(1) > o.shift(1)) & (o < l.shift(1))
    out["belt_bull"] = (o <= l + 0.05 * rng) & (c >= o) & (body_frac >= 0.6)
    out["belt_bear"] = (o >= h - 0.05 * rng) & (c <= o) & (body_frac >= 0.6)

    # Chart-pattern proxies from confirmed swings
    out["double_top"] = out["eqh"] & (c < out["last_swing_low"])
    out["double_bottom"] = out["eql"] & (c > out["last_swing_high"])
    out["failed_bo_up"] = (h > h.rolling(20).max().shift(1)) & (c < h.rolling(20).max().shift(1))
    out["failed_bo_dn"] = (l < l.rolling(20).min().shift(1)) & (c > l.rolling(20).min().shift(1))
    out["turtle_soup_long"] = (l < l.rolling(20).min().shift(1)) & (c > l.rolling(20).min().shift(1))
    out["turtle_soup_short"] = (h > h.rolling(20).max().shift(1)) & (c < h.rolling(20).max().shift(1))
    out["two_b_high"] = (h > out["last_swing_high"].shift(1)) & (c < out["last_swing_high"].shift(1))
    out["two_b_low"] = (l < out["last_swing_low"].shift(1)) & (c > out["last_swing_low"].shift(1))
    range20 = h.rolling(20).max() - l.rolling(20).min()
    out["wyckoff_spring"] = (l < l.rolling(20).min().shift(1)) & (c > l.rolling(20).min().shift(1)) & (range20 < 4.0 * out["atr14"])
    out["wyckoff_upthrust"] = (h > h.rolling(20).max().shift(1)) & (c < h.rolling(20).max().shift(1)) & (range20 < 4.0 * out["atr14"])
    # 1-2-3: new swing low, bounce, fail to remake low
    out["one_two_three_bull"] = out["last_swing_low"].notna() & (c > out["last_swing_high"]) & (out["swing_structure"] != "lh_ll")

    # Raschke 3-10
    out["osc_3_10"] = sma(c, 3) - sma(c, 10)
    out["osc_3_10_sig"] = sma(out["osc_3_10"], 16)
    hook_up = (out["osc_3_10"] > out["osc_3_10_sig"]) & (out["osc_3_10"].shift(1) <= out["osc_3_10_sig"].shift(1))
    hook_dn = (out["osc_3_10"] < out["osc_3_10_sig"]) & (out["osc_3_10"].shift(1) >= out["osc_3_10_sig"].shift(1))
    out["anti_long"] = hook_up & (out["osc_3_10"] < 0)
    out["anti_short"] = hook_dn & (out["osc_3_10"] > 0)

    return out.copy()


def _looks_hourly(df: pd.DataFrame) -> bool:
    if len(df) < 5:
        return False
    dt = df["ts"].diff().median()
    return pd.Timedelta(minutes=45) <= dt <= pd.Timedelta(minutes=75)
