"""Holiday Checklist research backlog driver.

This module manages the persistent research hub for the December 2026 onward
Holiday Checklist. It is intentionally orchestration-only: it creates and
validates backlog/register files, inspects local readiness, and refuses to
launch Engine studies or touch live/demo daemon configuration.

Usage:

  python -m live.holiday_checklist init
  python -m live.holiday_checklist status
  python -m live.holiday_checklist check
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


REPO = Path(__file__).resolve().parents[1]
DEFAULT_HUB = REPO / "live" / "state" / "holiday_checklist"
MTF_HUB = REPO / "live" / "state" / "mtf_entry_research"

ALLOWED_STATUSES = {
    "QUEUED",
    "READY",
    "RUNNING",
    "COMPLETE",
    "BLOCKED",
    "FAILED_RETRYABLE",
    "FAILED_FINAL",
    "BANKED",
    "NOT_WARRANTED",
}

ALLOWED_VERDICTS = {
    "",
    "DUAL_LIFT",
    "DEFENSIVE_LIFT",
    "EXPECTANCY_LIFT_ONLY",
    "FRAGILE_LIFT",
    "NO_LIFT",
    "REJECT",
    "MECHANICAL_DISCREPANCY",
    "INSUFFICIENT_EVIDENCE",
    "PROSPECTIVE_WATCHLIST",
    "BLOCKED",
}

REQUIRED_FILES = [
    "HOLIDAY_CHECKLIST.md",
    "STATUS.csv",
    "RESEARCH_REGISTER.csv",
    "DEPENDENCIES.csv",
    "FINDINGS.md",
    "BLOCKERS.md",
    "ARTIFACT_INDEX.csv",
    "PROGRESS.log",
    "EMAIL_LEDGER.csv",
    "FINAL_SUMMARY.md",
]

STATUS_FIELDS = [
    "task_id",
    "status",
    "research_objective",
    "referenced_incumbent_books",
    "frozen_hypothesis_or_question",
    "dependencies",
    "start_ts",
    "completion_ts",
    "dsr_refs",
    "research_ledger_refs",
    "engine_manifest_paths",
    "artifact_paths",
    "known_answer_reconciliation_status",
    "findings",
    "final_research_verdict",
    "recommended_future_action",
    "last_updated_ts",
]

REGISTER_FIELDS = [
    "register_id",
    "task_id",
    "source_family",
    "source_path",
    "configuration_identity",
    "execution_resolution",
    "native_results",
    "known_limitations",
    "current_research_stance",
]

DEPENDENCY_FIELDS = [
    "task_id",
    "depends_on",
    "dependency_type",
    "required_state",
    "notes",
]

ARTIFACT_FIELDS = [
    "artifact_id",
    "task_id",
    "artifact_type",
    "path",
    "exists",
    "provenance_status",
    "notes",
]

EMAIL_FIELDS = [
    "ts",
    "task_id",
    "subject",
    "recipient",
    "status",
    "artifact_path",
    "notes",
]


@dataclass(frozen=True)
class ChecklistTask:
    task_id: str
    title: str
    objective: str
    books: str
    hypothesis: str
    dependencies: Tuple[str, ...] = ()
    initial_status: str = "QUEUED"
    recommended_future_action: str = ""


TASKS: Tuple[ChecklistTask, ...] = (
    ChecklistTask(
        "HC-01",
        "Consolidate the research universe",
        "Collect and reconcile completed certified baskets, exhaustive baskets, P75 baskets, capital studies, MTF studies, Regime Atlas, USDJPY/MNQ validations, and gold capital work into a unified inventory.",
        "A1-A8, A9-AP, F9-FP, H1-H8, half-size Cap1, M1 gold replacements, non-PO P75/Monday OR, gold hourly P75, gold MTF, futures hourly P75 transfers, Regime Atlas, USDJPY Asia ADX, MNQ Wednesday, gold rolling DD/capital",
        "A durable source-of-truth register can identify exact configurations, tapes, limitations, superseded artifacts, and dependency order without collapsing mechanically different books.",
        initial_status="READY",
        recommended_future_action="Build consolidated strategy inventory and dependency map before expensive follow-up studies.",
    ),
    ChecklistTask(
        "HC-02",
        "USDJPY Asia-range baseline reconciliation",
        "Preserve archived/corrected manifests, isolate exit-allocation versus EOD execution effects, inspect current demo configuration read-only, and identify rankings that reference the archived tape.",
        "USDJPY Asia-range London archived baseline and corrected A0",
        "Archived 861-campaign tape and corrected 3/1/3 later-bar A0 are mechanically distinct baselines whose downstream references must be classified before future comparison.",
        ("HC-01",),
        recommended_future_action="Document archived versus corrected comparison baselines; no demo changes.",
    ),
    ChecklistTask(
        "HC-03",
        "USDJPY ADX directional participation",
        "Freeze A0/A1/A2/A3, explain transitional-ADX short weakness, verify A2 executable size reduction, and bank A1/A3 as prospective research candidates.",
        "USDJPY Asia-range A0 corrected, A1 ADX>=25 shorts, A2 reduced low-ADX shorts, A3 exclude ADX 18-25 shorts",
        "Transitional ADX short participation may be a directional false-breakout mechanism, not a threshold-optimization artifact.",
        ("HC-02",),
        recommended_future_action="Prepare frozen prospective paper manifests only if isolated infrastructure supports them without daemon edits.",
    ),
    ChecklistTask(
        "HC-04",
        "Transferability of transitional ADX hypothesis",
        "Use lightweight campaign-tape attribution across a small preregistered breakout set before any Engine transfer replay.",
        "USDJPY Monday OR, NAS100 Monday OR, NAS100 V2B, US30 Monday OR, Gold hourly P75, MNQ Monday OR",
        "ADX 18-25 may be a general breakout-regime weakness only if direction-separated attribution transfers across markets with independent observations.",
        ("HC-03",),
        recommended_future_action="Advance to Engine replay only after coherent directional evidence; report negative transfers.",
    ),
    ChecklistTask(
        "HC-05",
        "MNQ Wednesday shifted-entry attribution",
        "Run controlled Engine attribution for B0/B1/B2/B2 ordinary quantities/B2 matched-risk where supported, and reconcile sequence, fills, sizing, and shift eligibility.",
        "MNQ Monday OR Wednesday B0/B1/B2/B5 and B3 reduced-size configuration",
        "Most B2 lift may come from altered position quantities rather than superior shifted entry prices.",
        ("HC-01",),
        recommended_future_action="State explicitly whether sizing explains the historical improvement.",
    ),
    ChecklistTask(
        "HC-06",
        "Monday OR weekday hypothesis transfer",
        "Transfer the frozen Wednesday first-campaign hypothesis to NQ Monday OR and NAS100 Monday OR, then optionally ES/MES/YM/MYM/US30.",
        "NQ Monday OR, NAS100 Monday OR, optionally ES/MES/YM/MYM/US30 Monday OR",
        "The Wednesday effect should survive shared history, direction, sequence, year/era, risk normalization, and week-block uncertainty to be considered transferable.",
        ("HC-05",),
        recommended_future_action="Bank transfer results regardless of whether the MNQ effect transfers.",
    ),
    ChecklistTask(
        "HC-07",
        "Complete the gold MTF Pass-1 programme",
        "Allow the existing 50-pattern XAUUSD hourly P75 M1 programme to finish, rank Pass-1, reconcile duplicate opportunity logs, deduplicate equivalent signals, and report weak/zero-trade configurations.",
        "XAUUSD hourly P75 M1 Pass-1 catalog, separately verified EMA lag books",
        "Equivalent M1 signals must not inflate distinct discovery count; representative entries should be selected after full Pass-1 reconciliation.",
        initial_status="RUNNING",
        recommended_future_action="Do not duplicate active MTF work; monitor existing hub and consume completion artifacts.",
    ),
    ChecklistTask(
        "HC-08",
        "Gold entry-delay control experiment",
        "Compare original E0, fixed waits, random empirical-delay controls, EMA400, BB squeeze, RSI, MFI, and VWAP under causal delay estimation.",
        "XAUUSD hourly P75 M1 E0, EMA400 lag, BB squeeze, RSI reclaim, MFI reclaim, VWAP reclaim",
        "Successful M1 indicators may add information beyond patience only if they outperform causal fixed/random delay controls on matched parent opportunities.",
        ("HC-07", "HC-09"),
        recommended_future_action="Separate resting-entry delay from time-matched market confirmation controls.",
    ),
    ChecklistTask(
        "HC-09",
        "Gold MTF mechanical integrity",
        "Resolve restart persistence, parent/indicator/H1 state restoration, order persistence, cache identity, tape hashes, missing/duplicate bars, snapshots, bracket parity, and opportunity accounting.",
        "XAUUSD hourly P75 MTF research infrastructure",
        "Zero fill-after-activation violations is insufficient; restart/truncation/cache/missing-bar equivalence is required before downstream MTF conclusions are durable.",
        ("HC-07",),
        initial_status="READY",
        recommended_future_action="Use isolated research-only implementations; do not modify production plugins or daemons.",
    ),
    ChecklistTask(
        "HC-10",
        "Gold width and sequence revalidation on M1",
        "Reconcile original M1 E0, EMA400 cap1, frozen narrow-width throttle/exclusion, and cap3 skip2 sequence individually against matched M1 baselines.",
        "Gold M1 E0, EMA400 cap1, H1 width/sequence findings",
        "H1 width/sequence improvements are not interchangeable with corrected M1 tapes and must be retested individually, not combined into an optimized book.",
        ("HC-07", "HC-09"),
        recommended_future_action="Preserve banked shifted-second-campaign result; rerun only if mechanical discrepancy warrants it.",
    ),
    ChecklistTask(
        "HC-11",
        "Gold financing and realistic execution",
        "Estimate spread, financing, weekend, gap, stop slippage, entry-minute brackets, latency, and lot-increment effects for priority gold books.",
        "Original M1 E0, EMA400, BB squeeze, VWAP reclaim",
        "Gold MTF edge must be friction-adjusted with real broker quote/financing data when available, or clearly labelled sensitivities when unavailable.",
        ("HC-07", "HC-09"),
        recommended_future_action="Do not fabricate broker quotes or financing schedules.",
    ),
    ChecklistTask(
        "HC-12",
        "Daily P75 lower-timeframe entries",
        "Investigate representative M5 entries for existing daily P75 books while counting independent daily parent campaigns.",
        "Certified profitable daily P75 CFD, FX, metals, and futures books with original exits",
        "M5 confirmation is useful only if it improves entry quality without abandoning profitable daily campaigns; sparse daily books remain sparse.",
        ("HC-01", "HC-07", "HC-09"),
        recommended_future_action="Document parameter conventions before execution and retain original entry as matched baseline.",
    ),
    ChecklistTask(
        "HC-13",
        "Hourly P75 cross-instrument entry transfer",
        "Transfer selected representative M1 entry families to available hourly P75 instruments without acquiring unapproved data.",
        "XAUUSD, XAGUSD, GBPUSD, EURUSD, USDJPY, AUDJPY, NAS100, SPX500, US30, NQ/MNQ, ES/MES, YM/MYM, and supported peers",
        "Gold M1 entry families become transferable principles only if common definitions survive cross-instrument Engine+PaperBroker comparison on matched hourly parent opportunities.",
        ("HC-07", "HC-09"),
        recommended_future_action="Use identical representative definitions where mechanically appropriate; record negative transfers.",
    ),
)


REGISTER_SEEDS: Tuple[Mapping[str, str], ...] = (
    {
        "register_id": "SRC-MTF-ENTRY",
        "task_id": "HC-07",
        "source_family": "Gold MTF entry research",
        "source_path": "live/state/mtf_entry_research",
        "configuration_identity": "xauusd_hourly_p75 Pass-1 50-pattern M1 catalog",
        "execution_resolution": "Engine+PaperBroker where completed; active programme source-of-truth",
        "native_results": "See PROGRESS.json, states/*/metrics.json, SUMMARY.md, RUN_COMPLETE.json when present",
        "known_limitations": "2024+ refresh is selection-conditioned; equivalent signals require deduplication",
        "current_research_stance": "Continue existing programme without duplication",
    },
    {
        "register_id": "SRC-USDJPY-ASIA-ADX",
        "task_id": "HC-02;HC-03;HC-04",
        "source_family": "USDJPY Asia-range baseline and ADX directional participation",
        "source_path": "live/state; live/demo/usdjpy_asia_range_london_*",
        "configuration_identity": "Archived 1/1/5 same-bar EOD tape and corrected A0/A1/A2/A3 definitions",
        "execution_resolution": "Engine+PaperBroker required for executable results; demo inspection is read-only",
        "native_results": "A0 861 campaigns net 162535 N/S 6.60; A1/A2/A3 frozen in checklist text",
        "known_limitations": "Archived tape mechanically differs from corrected allocation and EOD execution",
        "current_research_stance": "Reconcile and bank prospective hypotheses; no demo changes",
    },
    {
        "register_id": "SRC-MNQ-WED-SHIFT",
        "task_id": "HC-05;HC-06",
        "source_family": "MNQ Wednesday shifted-entry attribution",
        "source_path": "live/state; live/strategies/monday_or_breakout.py",
        "configuration_identity": "B0/B1/B2/B5 Wednesday first/all shifted campaign controls",
        "execution_resolution": "Controlled Engine attribution only; no new shift distances",
        "native_results": "B0 552 net 57172 N/S 4.54; B2 326 net 73546 N/S 9.01; B5 222 net 68578 N/S 9.22",
        "known_limitations": "Observed lift may be sizing-led; B3 opportunity collapse unresolved",
        "current_research_stance": "Attribute before transferring",
    },
    {
        "register_id": "SRC-REGIME-ATLAS",
        "task_id": "HC-01",
        "source_family": "Regime Atlas and follow-ups",
        "source_path": "live/state/regime_atlas*",
        "configuration_identity": "Causal regime attribution framework",
        "execution_resolution": "Diagnostics/attribution; Engine references required for executable strategy results",
        "native_results": "See completed hub manifests and follow-up summaries",
        "known_limitations": "Framework labels explanatory regimes; not deployment authorization",
        "current_research_stance": "Inventory and cross-reference",
    },
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _task_by_id() -> Dict[str, ChecklistTask]:
    return {task.task_id: task for task in TASKS}


def _write_csv(path: Path, fieldnames: Sequence[str], rows: Iterable[Mapping[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fieldnames})


def _read_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _write_text_if_missing(path: Path, text: str, refresh: bool = False) -> bool:
    if path.exists() and not refresh:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def _append_progress(hub: Path, message: str, now: Optional[str] = None) -> None:
    hub.mkdir(parents=True, exist_ok=True)
    stamp = now or utc_now()
    with (hub / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")


def holiday_checklist_markdown() -> str:
    lines = [
        "# Holiday Checklist",
        "",
        "Potions Autonomous Research, Validation and Discovery Programme",
        "",
        "- Research period: December 2026 onwards",
        "- Stance: RESEARCH ONLY / CONTINUE PAPER",
        "- Workspace: `/home/tester/hsm/potions`",
        "",
        "## Non-negotiable restrictions",
        "",
        "- No live trading, funding, demo order/sizing/configuration changes, production changes, incumbent promotions, or automatic deployment selection.",
        "- No destructive modification of existing research.",
        "- All executable strategy results must originate from Engine+PaperBroker.",
        "- Pandas/NumPy/frozen-tape overlays are diagnostics only and must not be represented as executable Engine strategy results.",
        "- Preserve incumbent, archived, retired, and superseded books.",
        "- Do not duplicate the active MTF programme.",
        "",
        "## Standard research contract",
        "",
        "Each Engine experiment must freeze baseline, hypothesis, configuration, known-answer reconciliation, causal feature availability, execution timing, realistic economics, timeframe, losses, sizing basis, and manifest paths before execution.",
        "",
        "The 2024+ refresh is selection-conditioned and must not be labelled untouched forward validation.",
        "",
        "## Tasks",
        "",
    ]
    for task in TASKS:
        deps = ", ".join(task.dependencies) if task.dependencies else "None"
        lines.extend(
            [
                f"### {task.task_id} - {task.title}",
                "",
                f"- Objective: {task.objective}",
                f"- Referenced books: {task.books}",
                f"- Frozen question: {task.hypothesis}",
                f"- Dependencies: {deps}",
                f"- Initial status: {task.initial_status}",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def default_status_rows(now: Optional[str] = None) -> List[Dict[str, str]]:
    stamp = now or utc_now()
    rows: List[Dict[str, str]] = []
    for task in TASKS:
        rows.append(
            {
                "task_id": task.task_id,
                "status": task.initial_status,
                "research_objective": task.objective,
                "referenced_incumbent_books": task.books,
                "frozen_hypothesis_or_question": task.hypothesis,
                "dependencies": ";".join(task.dependencies),
                "start_ts": stamp if task.initial_status == "RUNNING" else "",
                "completion_ts": "",
                "dsr_refs": "",
                "research_ledger_refs": "",
                "engine_manifest_paths": "",
                "artifact_paths": "",
                "known_answer_reconciliation_status": "PENDING",
                "findings": "",
                "final_research_verdict": "",
                "recommended_future_action": task.recommended_future_action,
                "last_updated_ts": stamp,
            }
        )
    return rows


def merge_status_rows(existing: Sequence[Mapping[str, str]], now: Optional[str] = None) -> List[Dict[str, str]]:
    stamp = now or utc_now()
    default = {row["task_id"]: row for row in default_status_rows(stamp)}
    merged: Dict[str, Dict[str, str]] = {}
    for raw in existing:
        task_id = raw.get("task_id", "")
        if task_id not in default:
            continue
        row = dict(default[task_id])
        for field in STATUS_FIELDS:
            if raw.get(field, "") != "":
                row[field] = raw.get(field, "")
        merged[task_id] = row
    for task_id, row in default.items():
        merged.setdefault(task_id, row)
    return [merged[task.task_id] for task in TASKS]


def dependency_rows() -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for task in TASKS:
        for dep in task.dependencies:
            rows.append(
                {
                    "task_id": task.task_id,
                    "depends_on": dep,
                    "dependency_type": "research_prerequisite",
                    "required_state": "COMPLETE_OR_BANKED",
                    "notes": "Dependency must be reconciled or explicitly banked before this task launches Engine work.",
                }
            )
    return rows


def register_rows() -> List[Dict[str, str]]:
    return [dict(row) for row in REGISTER_SEEDS]


def artifact_rows(repo: Path = REPO, mtf_hub: Path = MTF_HUB) -> List[Dict[str, str]]:
    seeds = [
        ("ART-MTF-PROGRESS", "HC-07", "progress", mtf_hub / "PROGRESS.json", "Active MTF progress counter"),
        ("ART-MTF-RUN-COMPLETE", "HC-07", "completion_marker", mtf_hub / "RUN_COMPLETE.json", "Pass-1 completion marker"),
        ("ART-MTF-PROGRAMME", "HC-07", "programme", mtf_hub / "PROGRAMME.md", "Programme order and remaining families"),
        ("ART-MTF-JOB-LEDGER", "HC-07", "ledger", mtf_hub / "JOB_LEDGER.csv", "Registered MTF jobs"),
        ("ART-PLATFORM", "HC-01", "platform_doc", repo / "live" / "Platform.md", "Research execution contract reference"),
        ("ART-AUDIT-TRACKER", "HC-01", "audit_doc", repo / "data" / "docs" / "AUDIT_TRACKER.md", "Audit and known-answer tracker"),
        ("ART-DSR", "HC-01", "ledger", repo / "data" / "validation" / "dsr_trial_ledger.csv", "DSR trial ledger"),
        ("ART-BROKER-RUN-LEDGER", "HC-01", "ledger", repo / "data" / "validation" / "broker_run_ledger.csv", "Broker-like run ledger"),
    ]
    rows: List[Dict[str, str]] = []
    for artifact_id, task_id, artifact_type, path, notes in seeds:
        exists = path.exists()
        rows.append(
            {
                "artifact_id": artifact_id,
                "task_id": task_id,
                "artifact_type": artifact_type,
                "path": str(path.relative_to(repo) if path.is_absolute() and repo in path.parents else path),
                "exists": "yes" if exists else "no",
                "provenance_status": "present_unverified" if exists else "missing",
                "notes": notes,
            }
        )
    return rows


def findings_markdown() -> str:
    return """# Holiday Checklist Findings

Findings are appended as tasks complete. Rejected hypotheses are successful
research outcomes when the baseline, hypothesis, and evidence are preserved.
"""


def blockers_markdown(repo: Path = REPO, mtf_hub: Path = MTF_HUB) -> str:
    blockers: List[str] = []
    if not (mtf_hub / "RUN_COMPLETE.json").exists():
        blockers.append("- HC-07: MTF Pass-1 completion marker is not present yet; keep monitoring existing programme, do not duplicate it.")
    if not (repo / "data" / "validation" / "dsr_trial_ledger.csv").exists():
        blockers.append("- HC-01: DSR trial ledger path is missing; register can be seeded but DSR reconciliation remains pending.")
    if not blockers:
        blockers.append("- No hub-level blockers detected by the read-only driver inspection.")
    return "# Holiday Checklist Blockers\n\n" + "\n".join(blockers) + "\n"


def final_summary_markdown() -> str:
    return """# Holiday Checklist Final Summary

The Holiday Checklist is an open research backlog. This summary remains pending
until registered tasks are complete, banked, blocked, or marked not warranted.
"""


def email_ledger_rows() -> List[Dict[str, str]]:
    return []


def initialize_hub(hub: Path = DEFAULT_HUB, refresh: bool = False, now: Optional[str] = None) -> Dict[str, object]:
    """Create or refresh checklist hub files without launching research jobs."""
    stamp = now or utc_now()
    hub.mkdir(parents=True, exist_ok=True)

    written: List[str] = []
    if _write_text_if_missing(hub / "HOLIDAY_CHECKLIST.md", holiday_checklist_markdown(), refresh=refresh):
        written.append("HOLIDAY_CHECKLIST.md")

    status_path = hub / "STATUS.csv"
    existing_status = [] if refresh else _read_csv(status_path)
    status = merge_status_rows(existing_status, stamp)
    _write_csv(status_path, STATUS_FIELDS, status)
    written.append("STATUS.csv")

    register_path = hub / "RESEARCH_REGISTER.csv"
    if refresh or not register_path.exists():
        _write_csv(register_path, REGISTER_FIELDS, register_rows())
        written.append("RESEARCH_REGISTER.csv")

    deps_path = hub / "DEPENDENCIES.csv"
    if refresh or not deps_path.exists():
        _write_csv(deps_path, DEPENDENCY_FIELDS, dependency_rows())
        written.append("DEPENDENCIES.csv")

    artifacts_path = hub / "ARTIFACT_INDEX.csv"
    _write_csv(artifacts_path, ARTIFACT_FIELDS, artifact_rows())
    written.append("ARTIFACT_INDEX.csv")

    if _write_text_if_missing(hub / "FINDINGS.md", findings_markdown(), refresh=refresh):
        written.append("FINDINGS.md")
    if _write_text_if_missing(hub / "BLOCKERS.md", blockers_markdown(), refresh=refresh):
        written.append("BLOCKERS.md")
    if _write_text_if_missing(hub / "FINAL_SUMMARY.md", final_summary_markdown(), refresh=refresh):
        written.append("FINAL_SUMMARY.md")

    email_path = hub / "EMAIL_LEDGER.csv"
    if refresh or not email_path.exists():
        _write_csv(email_path, EMAIL_FIELDS, email_ledger_rows())
        written.append("EMAIL_LEDGER.csv")

    _append_progress(hub, "initialized_or_refreshed holiday checklist hub (research-only, no jobs launched)", stamp)
    return {
        "hub": str(hub),
        "written": written,
        "task_count": len(TASKS),
        "status_counts": status_counts(status),
        "research_only": True,
        "jobs_launched": 0,
    }


def status_counts(rows: Sequence[Mapping[str, str]]) -> Dict[str, int]:
    counts = {status: 0 for status in sorted(ALLOWED_STATUSES)}
    for row in rows:
        status = row.get("status", "")
        counts[status] = counts.get(status, 0) + 1
    return {status: count for status, count in counts.items() if count}


def _pgrep(pattern: str) -> List[str]:
    proc = subprocess.run(["pgrep", "-af", pattern], check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return [line for line in proc.stdout.splitlines() if line.strip()]


def inspect_runtime(hub: Path = DEFAULT_HUB, mtf_hub: Path = MTF_HUB) -> Dict[str, object]:
    status_rows = _read_csv(hub / "STATUS.csv")
    mtf_progress: Dict[str, object] = {}
    progress_path = mtf_hub / "PROGRESS.json"
    if progress_path.exists():
        try:
            mtf_progress = json.loads(progress_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            mtf_progress = {"error": f"invalid json: {exc}"}
    return {
        "hub": str(hub),
        "required_files": {name: (hub / name).exists() for name in REQUIRED_FILES},
        "status_counts": status_counts(status_rows),
        "mtf_driver_processes": _pgrep("live.mtf_entry_research"),
        "mtf_monitor_processes": _pgrep("AGENT_LOOP_TICK_mtf_entry_run"),
        "mtf_run_complete": (mtf_hub / "RUN_COMPLETE.json").exists(),
        "mtf_progress": mtf_progress,
        "jobs_launched": 0,
        "research_only": True,
    }


def validate_hub(hub: Path = DEFAULT_HUB) -> Tuple[bool, List[str]]:
    errors: List[str] = []
    for name in REQUIRED_FILES:
        if not (hub / name).exists():
            errors.append(f"missing required file: {name}")

    status_rows = _read_csv(hub / "STATUS.csv")
    seen = set()
    for row in status_rows:
        task_id = row.get("task_id", "")
        seen.add(task_id)
        status = row.get("status", "")
        verdict = row.get("final_research_verdict", "")
        if status not in ALLOWED_STATUSES:
            errors.append(f"{task_id}: invalid status {status!r}")
        if verdict not in ALLOWED_VERDICTS:
            errors.append(f"{task_id}: invalid verdict {verdict!r}")
        if task_id not in _task_by_id():
            errors.append(f"{task_id}: unknown task id")
    for task in TASKS:
        if task.task_id not in seen:
            errors.append(f"missing status row: {task.task_id}")

    deps = _read_csv(hub / "DEPENDENCIES.csv")
    known = set(_task_by_id())
    for row in deps:
        task_id = row.get("task_id", "")
        dep = row.get("depends_on", "")
        if task_id not in known:
            errors.append(f"dependency row has unknown task: {task_id}")
        if dep not in known:
            errors.append(f"dependency row has unknown dependency: {dep}")
    return (not errors, errors)


def refuse_run() -> None:
    raise SystemExit(
        "holiday_checklist is a research-backlog driver only. It will not launch Engine studies, live/demo daemons, orders, or configuration changes."
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub", default=str(DEFAULT_HUB), help="Checklist hub path")
    sub = parser.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="Create or refresh the checklist hub files")
    init.add_argument("--refresh", action="store_true", help="Rewrite seeded files while preserving no runtime jobs")

    sub.add_parser("status", help="Print read-only checklist and MTF status")
    sub.add_parser("check", help="Validate required hub files and enum values")
    sub.add_parser("run", help="Refuse actual research execution; placeholder guard")

    args = parser.parse_args(argv)
    hub = Path(args.hub)
    if args.cmd == "init":
        print(json.dumps(initialize_hub(hub=hub, refresh=args.refresh), indent=2, sort_keys=True))
        return 0
    if args.cmd == "status":
        print(json.dumps(inspect_runtime(hub=hub), indent=2, sort_keys=True))
        return 0
    if args.cmd == "check":
        ok, errors = validate_hub(hub=hub)
        print(json.dumps({"ok": ok, "errors": errors}, indent=2, sort_keys=True))
        return 0 if ok else 1
    if args.cmd == "run":
        refuse_run()
    parser.error("unhandled command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
