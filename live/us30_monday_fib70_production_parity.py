"""Replay the production fib70 plugin and compare it with the audited tape."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

import pandas as pd

from .broker import DEFAULT_TICK_SIZE, PaperBroker
from .causality import AUDIT, CausalityGuard
from .engine import Engine
from .manager import StrategyManager
from .models import StrategyInstance, as_row
from .notifications import NullNotificationSink
from .registry import StrategyRegistry
from .risk import RiskManager
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .strategies.monday_or_fib_continuation import MondayOrFibContinuationStrategy
from .us30_monday_fib70_cont_improvement import HUB, _load_full_bars
from .verification import QuietPaperVerificationProvider


REPO = Path(__file__).resolve().parents[1]
OUT = HUB / "production_plugin_parity"
SOURCE = HUB / "states/fib700_touch"
STRATEGY_ID = "fib700_production_parity"


def _config() -> Dict[str, Any]:
    return {
        "tick_size": 0.1,
        "entry_qty": 2,
        "dd30_qty": 1,
        "dd50_qty": 1,
        "shifted_entry_qty": 4,
        "shifted_dd30_qty": 2,
        "shifted_dd50_qty": 2,
        "reward_R": 2.0,
        "dd30_frac": 0.30,
        "dd50_frac": 0.50,
        "max_trades_per_week": 3,
        "skip_both_opposed": True,
        "shifted_primary": True,
        "obv_ma": 20,
        "skip_entry_months": [7, 10],
        "skip_entry_weekdays": [1],
        "fib_fraction": 0.70,
        "fib_gate_mode": "touch",
        "full_session_features": True,
    }


def _engine(store: FlatFileStore) -> Engine:
    broker = PaperBroker(
        store,
        slippage_ticks=1.0,
        tick_size={"US30": 0.1},
        directional_adverse_path=True,
        log_events=False,
        persist_modifications=False,
    )
    registry = StrategyRegistry()
    registry._types[MondayOrFibContinuationStrategy.strategy_type] = MondayOrFibContinuationStrategy
    guard = CausalityGuard(store, mode=AUDIT)
    notifications = NullNotificationSink()
    verification = QuietPaperVerificationProvider()
    manager = StrategyManager(
        store=store,
        broker=broker,
        risk=RiskManager(store),
        verification=verification,
        notifications=notifications,
        registry=registry,
        emit_order_alerts=False,
        causality_guard=guard,
    )
    DEFAULT_TICK_SIZE.setdefault("US30", 0.1)
    return Engine(
        store=store,
        broker=broker,
        manager=manager,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        tick_size={"US30": 0.1},
        notification_sink=notifications,
        verification_provider=verification,
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
        causality_guard=guard,
    )


def _canonical(path: Path) -> List[Tuple[str, str, int, float, str]]:
    frame = pd.read_csv(path)
    if frame.empty:
        return []
    rows = [
        (
            str(row.ts),
            str(row.side),
            int(float(row.quantity)),
            round(float(row.price), 6),
            str(row.reason),
        )
        for row in frame.itertuples(index=False)
    ]
    return sorted(rows)


def run(force: bool = False) -> Dict[str, Any]:
    run_id = begin_run(
        run_class="audit",
        variant_slug="us30_monday_fib70_production_plugin_parity",
        instrument="US30",
        hub_path=str(OUT.relative_to(REPO)),
        meta={"reference": str(SOURCE.relative_to(REPO))},
    )
    try:
        if force and OUT.exists():
            shutil.rmtree(OUT)
        state = OUT / "state"
        store = FlatFileStore(state, defer_table_writes=True)
        store.ensure()
        instance = StrategyInstance(
            strategy_id=STRATEGY_ID,
            strategy_type=MondayOrFibContinuationStrategy.strategy_type,
            version="v1",
            instrument="US30",
            broker_instrument="US30",
            account_mode="paper",
            enabled=True,
            timeframes="15m",
            max_contracts=6,
            max_open_orders=32,
            config_json=json.dumps(_config(), sort_keys=True),
        )
        store.write_table("strategy_instances", [as_row(instance)])
        engine = _engine(store)
        bars = _load_full_bars()
        for idx, bar in enumerate(bars, start=1):
            engine.process_bar(bar, broker_fills=True)
            if idx % 50000 == 0:
                print("production parity %d/%d" % (idx, len(bars)), flush=True)
        if hasattr(engine.broker, "flush_state"):
            engine.broker.flush_state()
        store.flush_tables()

        expected = _canonical(SOURCE / "fills.csv")
        observed = _canonical(state / "fills.csv")
        mismatch = None
        for idx, (left, right) in enumerate(zip(expected, observed)):
            if left != right:
                mismatch = {"index": idx, "expected": left, "observed": right}
                break
        if mismatch is None and len(expected) != len(observed):
            mismatch = {"index": min(len(expected), len(observed)), "expected_count": len(expected), "observed_count": len(observed)}
        violations_path = state / "causality_violations.csv"
        violations = len(pd.read_csv(violations_path)) if violations_path.exists() else 0
        result = {
            "match": mismatch is None,
            "expected_fills": len(expected),
            "observed_fills": len(observed),
            "entry_fills": sum(1 for row in observed if row[-1] == "entry"),
            "causality_violations": violations,
            "first_mismatch": mismatch,
            "reference": str((SOURCE / "fills.csv").relative_to(REPO)),
            "observed": str((state / "fills.csv").relative_to(REPO)),
        }
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "PARITY.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (OUT / "SUMMARY.md").write_text(
            "# US30 fib70 production-plugin parity\n\n"
            "- Verdict: **%s**\n- Reference fills: **%d**\n- Production fills: **%d**\n"
            "- Entry fills: **%d**\n- Causality violations: **%d**\n"
            % (
                "MATCH" if result["match"] else "MISMATCH",
                result["expected_fills"],
                result["observed_fills"],
                result["entry_fills"],
                result["causality_violations"],
            ),
            encoding="utf-8",
        )
        source_metrics = json.loads((SOURCE / "metrics.json").read_text(encoding="utf-8"))
        complete_run(
            run_id,
            net_usd=source_metrics.get("net_usd"),
            stress_dd_usd=source_metrics.get("stress_dd_usd"),
            close_mtm_dd_usd=source_metrics.get("close_mtm_dd_usd"),
            ns=source_metrics.get("ns"),
            trades=result["entry_fills"],
            notes="production parity %s" % ("MATCH" if result["match"] else "MISMATCH"),
        )
        if not result["match"] or violations:
            raise RuntimeError("production plugin parity failed: %s" % result)
        return result
    except Exception as exc:
        fail_run(run_id, notes=str(exc))
        raise


def main(argv: Iterable[str] = ()) -> int:
    result = run(force="--force" in set(argv))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
