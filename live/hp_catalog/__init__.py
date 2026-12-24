"""Causal indicator / pattern / entry catalog for the high-probability mill.

Features are computed on completed bars only. Swing and chart-pattern labels
become known at confirmation time. Mill buckets use fixed or backward-only
thresholds. See ``live/state/hp_catalog/SUMMARY.md``.
"""

from .features import (
    annotate_catalog,
    build_catalog_frame,
    extend_condition_cols,
    load_ohlcv,
)
from .registry import CATALOG_CONDITION_COLS, CATALOG_ITEMS, catalog_inventory

__all__ = [
    "CATALOG_CONDITION_COLS",
    "CATALOG_ITEMS",
    "annotate_catalog",
    "build_catalog_frame",
    "catalog_inventory",
    "extend_condition_cols",
    "load_ohlcv",
]
