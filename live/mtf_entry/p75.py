"""Local causal expanding P75 book, independent of Engine imports."""

from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np


class P75Book:
    def __init__(self, min_legs: int = 10, atr_len: int = 14, atr_mult: float = 3.0):
        self.min_legs = min_legs
        self.atr_len = atr_len
        self.atr_mult = atr_mult
        self.prev_close: Optional[float] = None
        self.atr: Optional[float] = None
        self.fu: Optional[float] = None
        self.fl: Optional[float] = None
        self.trend = 1
        self.st: Optional[float] = None
        self.bar_count = 0
        self.leg_peaks: List[float] = []
        self.cur_leg_max = 0.0
        self.p75: Optional[float] = None
        self.rng_lo: Optional[float] = None
        self.rng_hi: Optional[float] = None
        self.range_seq = 0

    def update(self, high: float, low: float, close: float) -> Dict[str, object]:
        prev_trend = self.trend
        if self.prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
        alpha = 1.0 / float(self.atr_len)
        self.atr = tr if self.atr is None else alpha * tr + (1.0 - alpha) * self.atr
        hl2 = 0.5 * (high + low)
        bu = hl2 + self.atr_mult * self.atr
        bl = hl2 - self.atr_mult * self.atr
        if self.fu is None or self.fl is None:
            self.fu = bu
            self.fl = bl
            self.trend = 1
        else:
            pc = float(self.prev_close)
            if bu < self.fu or pc > self.fu:
                self.fu = bu
            if bl > self.fl or pc < self.fl:
                self.fl = bl
            if self.trend == 1 and close < self.fl:
                self.trend = -1
            elif self.trend == -1 and close > self.fu:
                self.trend = 1
        self.prev_close = close
        self.bar_count += 1
        self.st = self.fl if self.trend == 1 else self.fu
        new_range = False
        dev_atr = None
        if self.bar_count >= self.atr_len and self.atr and self.atr > 0:
            dev_pts = (close - self.st) if self.trend == 1 else (self.st - close)
            dev_atr = dev_pts / self.atr
            if self.trend != prev_trend and self.bar_count > self.atr_len:
                if self.cur_leg_max > 0:
                    self.leg_peaks.append(self.cur_leg_max)
                    if len(self.leg_peaks) >= self.min_legs:
                        self.p75 = float(np.quantile(self.leg_peaks, 0.75))
                self.cur_leg_max = max(0.0, dev_atr)
            else:
                self.cur_leg_max = max(self.cur_leg_max, dev_atr)
            if self.p75 is not None:
                p75 = float(self.p75)
                if dev_atr > p75 and high > low:
                    self.rng_lo = float(low)
                    self.rng_hi = float(high)
                    self.range_seq += 1
                    new_range = True
        long_bo = self.rng_hi is not None and close > float(self.rng_hi)
        short_bo = self.rng_lo is not None and close < float(self.rng_lo)
        return {
            "new_range": new_range,
            "rng_lo": self.rng_lo,
            "rng_hi": self.rng_hi,
            "range_seq": self.range_seq,
            "long_bo": bool(long_bo and not new_range),
            "short_bo": bool(short_bo and not new_range),
            "dev_atr": dev_atr,
        }
