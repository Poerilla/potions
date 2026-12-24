from __future__ import annotations

import json
from pathlib import Path

from live.demo.nas100_v2b_normal_width_oanda import SPEC
from live.demo.oanda_v2b_ungated_common import bootstrap_store, strategy_config_payload


def test_normal_width_oanda_spec_loads_causal_seed_and_base_sizing(tmp_path: Path) -> None:
    config = strategy_config_payload(SPEC)
    seed = config["or_width_history_seed"]
    assert config["use_or_width_normal_filter"] is True
    assert config["entry_qty"] == 3
    assert config["tp1_qty"] == 1
    assert config["tp2_qty"] == 1
    assert len(seed) == 59
    assert seed == sorted(seed, key=lambda row: row["session_date"])
    assert len({row["session_date"] for row in seed}) == 59
    assert all(float(row["width"]) > 0 for row in seed)

    store = bootstrap_store(tmp_path, SPEC)
    instances = store.read_table("strategy_instances")
    assert len(instances) == 1
    payload = json.loads(instances[0]["config_json"])
    assert payload["use_or_width_normal_filter"] is True
    assert len(payload["or_width_history_seed"]) == 59
