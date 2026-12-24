from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from live import holiday_checklist as hc


def _rows(path: Path):
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_initialize_hub_writes_required_files_and_tasks(tmp_path: Path) -> None:
    result = hc.initialize_hub(hub=tmp_path, now="2026-12-24T15:00:00+00:00")

    assert result["research_only"] is True
    assert result["jobs_launched"] == 0
    for name in hc.REQUIRED_FILES:
        assert (tmp_path / name).exists(), name

    status = _rows(tmp_path / "STATUS.csv")
    assert len(status) == len(hc.TASKS)
    assert {row["task_id"] for row in status} == {task.task_id for task in hc.TASKS}
    assert {row["status"] for row in status}.issubset(hc.ALLOWED_STATUSES)
    assert next(row for row in status if row["task_id"] == "HC-07")["status"] == "RUNNING"


def test_initialize_hub_preserves_existing_status_fields(tmp_path: Path) -> None:
    hc.initialize_hub(hub=tmp_path, now="2026-12-24T15:00:00+00:00")
    status = _rows(tmp_path / "STATUS.csv")
    status[0]["status"] = "BANKED"
    status[0]["findings"] = "seed finding"
    with (tmp_path / "STATUS.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=hc.STATUS_FIELDS)
        writer.writeheader()
        writer.writerows(status)

    hc.initialize_hub(hub=tmp_path, now="2026-12-24T16:00:00+00:00")
    updated = _rows(tmp_path / "STATUS.csv")

    assert updated[0]["status"] == "BANKED"
    assert updated[0]["findings"] == "seed finding"


def test_dependency_rows_reference_known_tasks() -> None:
    known = {task.task_id for task in hc.TASKS}
    deps = hc.dependency_rows()

    assert deps
    assert {row["task_id"] for row in deps}.issubset(known)
    assert {row["depends_on"] for row in deps}.issubset(known)


def test_validate_hub_rejects_invalid_status(tmp_path: Path) -> None:
    hc.initialize_hub(hub=tmp_path, now="2026-12-24T15:00:00+00:00")
    status = _rows(tmp_path / "STATUS.csv")
    status[0]["status"] = "STARTED"
    with (tmp_path / "STATUS.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=hc.STATUS_FIELDS)
        writer.writeheader()
        writer.writerows(status)

    ok, errors = hc.validate_hub(tmp_path)

    assert not ok
    assert any("invalid status" in error for error in errors)


def test_status_command_reports_read_only_process_state(tmp_path: Path, monkeypatch) -> None:
    hc.initialize_hub(hub=tmp_path, now="2026-12-24T15:00:00+00:00")
    monkeypatch.setattr(hc, "_pgrep", lambda pattern: [f"1 {pattern}"] if "mtf" in pattern else [])

    state = hc.inspect_runtime(hub=tmp_path, mtf_hub=tmp_path / "missing_mtf")

    assert state["research_only"] is True
    assert state["jobs_launched"] == 0
    assert state["required_files"]["STATUS.csv"] is True


def test_run_command_refuses_actual_execution() -> None:
    with pytest.raises(SystemExit, match="will not launch Engine studies"):
        hc.refuse_run()


def test_cli_init_and_check_use_requested_hub(tmp_path: Path, capsys) -> None:
    assert hc.main(["--hub", str(tmp_path), "init"]) == 0
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["task_count"] == len(hc.TASKS)

    assert hc.main(["--hub", str(tmp_path), "check"]) == 0
    check_out = json.loads(capsys.readouterr().out)
    assert check_out == {"errors": [], "ok": True}
