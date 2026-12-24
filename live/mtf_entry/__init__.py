"""Causal multi-timeframe entry registry and pattern detectors.

Research library for the MTF entry programme. Patterns emit events only on
completed bars. Measurement-only indicators are inventoried and do not
receive invented standalone entries.
"""

from .patterns import PASS1_PATTERNS, PatternEvent, detect_pass1_events
from .registry import REGISTRY_COLUMNS, build_entry_registry, write_entry_registry

__all__ = [
    "PASS1_PATTERNS",
    "PatternEvent",
    "REGISTRY_COLUMNS",
    "build_entry_registry",
    "detect_pass1_events",
    "write_entry_registry",
]
