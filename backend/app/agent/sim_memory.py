"""Self-Improvement Memory (SIM) for Software Steve's harness optimizer.

Implements the structured optimizer memory record M_t = {(c_i, [(a_ij, o_ij, p_ij)]_j)}
from *Self-Improvement Memory Enables Continual Recursive Self-Improvement*
(arXiv:2611.18856v1, Yu et al., 2026, §3.2 & Appendix D).

SIM belongs to the harness optimizer (Proposer P and Selector S), separate from
task-execution context, and accompanies an evolved HarnessSpec across policy
model transitions (e.g. Gemma/Qwen <-> DeepSeek <-> Gemini/Claude) and task
domain shifts while strictly excluding held-out evaluation feedback.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.config import get_runtime

logger = logging.getLogger(__name__)

TransferCondition = Literal[
    "cold_start",
    "harness_transfer",
    "problem_only",
    "full_sim",
]

DEFAULT_SIM_PATH = "/data/steve_sim.json"

# Appendix D.2 prompt instructions for Proposer and Selector
SIM_OPTIMIZER_GUIDANCE = (
    "Self-Improvement Memory (SIM) Usage Guidelines:\n"
    "1. Treat SIM entries as prior engineering experience, retaining flexibility to choose a different edit.\n"
    "2. Check the domain, benchmark, and policy_model provenance behind each recorded attempt.\n"
    "3. Start with an existing diagnosis (cite its P# ID) when it explains the current evolve-set failure.\n"
    "4. Reuse the underlying rationale and explicitly reassess the concrete edit after a benchmark or policy-model change.\n"
    "5. Revise, replace, or override an inherited harness modification when new evolve-set evidence warrants it.\n"
    "6. Revisit a previously tested direction whose predictions missed ONLY when new trajectory evidence justifies it.\n"
    "7. Create a new problem entry when existing diagnoses in SIM do not explain the observed failure.\n"
    "8. Give task-specific evidence more weight in matching model/domain settings and less when both benchmark and model change."
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SIMAttempt(BaseModel):
    """One selected harness-modification attempt under a root-cause problem."""

    round: int
    sample: str = "s1"
    accepted: bool = True
    backfilled: bool = False
    what: str
    rationale: str = ""
    files: str = "steve_harness.json"
    predicted: list[str] = Field(default_factory=list)
    fixed: list[str] = Field(default_factory=list)
    missed: list[str] = Field(default_factory=list)
    passed: int = 0
    total: int = 0
    domain: str = "strata_coding"
    policy_model: str = ""
    benchmark: str = "strata_evolve"
    timestamp: str = Field(default_factory=_utc_now_iso)


class SIMProblemEntry(BaseModel):
    """Recurring harness problem c_i and its ordered attempt history."""

    id: str
    name: str
    opened_round: int
    attempts: list[SIMAttempt] = Field(default_factory=list)


class SIMRecord(BaseModel):
    """Complete SIM record stored on disk (Appendix D.3)."""

    next_id: int = 1
    carried_from: dict[str, Any] | None = None
    aliases: dict[str, str] = Field(default_factory=dict)
    problems: list[SIMProblemEntry] = Field(default_factory=list)


def normalize_root_cause(text: str) -> str:
    """Deterministic text normalization for root-cause matching (Appendix D.1)."""
    return re.sub(r"\s+", " ", (text or "").strip().lower()).rstrip(".")


def resolve_problem_id(record: SIMRecord, problem_id: str) -> str:
    """Follow alias chains (e.g. P6 -> P5) without cycling."""
    curr = str(problem_id or "").strip()
    seen: set[str] = set()
    while curr in record.aliases and curr not in seen:
        seen.add(curr)
        curr = record.aliases[curr]
    return curr


def find_problem_entry(
    record: SIMRecord, problem_id: str
) -> SIMProblemEntry | None:
    resolved = resolve_problem_id(record, problem_id)
    for entry in record.problems:
        if entry.id == resolved:
            return entry
    return None


def update_sim(
    record: SIMRecord,
    *,
    cited_problem_id: str = "",
    root_cause: str,
    attempt: SIMAttempt | None,
    condition: TransferCondition = "full_sim",
) -> SIMRecord:
    """Apply U(M_t, e_t) after candidate selection (§3.2 & Appendix D.1).

    - Under ``cold_start`` or ``harness_transfer``, SIM remains empty.
    - If ``attempt`` is None (no candidate accepted in round t), M_{t+1} = M_t.
    - Entries with identical normalized root-cause text are merged deterministically
      via ``aliases`` without dropping attempt histories.
    """
    updated = record.model_copy(deep=True)
    if condition in {"cold_start", "harness_transfer"}:
        return SIMRecord()
    if attempt is None:
        return updated

    cleaned_cause = str(root_cause or "").strip() or "unspecified harness deficiency"
    norm_cause = normalize_root_cause(cleaned_cause)

    target_entry: SIMProblemEntry | None = None
    if cited_problem_id.strip():
        target_entry = find_problem_entry(updated, cited_problem_id)

    if target_entry is None:
        # Deterministic merge when root-cause text matches an existing problem
        for existing in updated.problems:
            if normalize_root_cause(existing.name) == norm_cause:
                alias_id = f"P{updated.next_id}"
                updated.next_id += 1
                updated.aliases[alias_id] = existing.id
                target_entry = existing
                break

    if target_entry is None:
        new_id = f"P{updated.next_id}"
        updated.next_id += 1
        target_entry = SIMProblemEntry(
            id=new_id,
            name=cleaned_cause,
            opened_round=attempt.round,
            attempts=[],
        )
        updated.problems.append(target_entry)

    if condition == "full_sim":
        target_entry.attempts.append(attempt)
    return updated


def carry_to_target(
    record: SIMRecord,
    *,
    source_arm: str,
    source_domain: str,
    source_policy_model: str,
    target_arm: str,
    condition: TransferCondition = "full_sim",
) -> SIMRecord:
    """Carry source SIM into a target CRSI stage across model or dataset shift (§3.3)."""
    if condition in {"cold_start", "harness_transfer"}:
        return SIMRecord()

    carried = record.model_copy(deep=True)
    carried.carried_from = {
        "arm": source_arm,
        "domain": source_domain,
        "policy_model": source_policy_model,
        "into": target_arm,
    }
    if condition == "problem_only":
        for problem in carried.problems:
            problem.attempts = []
    return carried


def render_for_optimizer(
    record: SIMRecord,
    *,
    condition: TransferCondition = "full_sim",
) -> str:
    """Render complete SIM without retrieval or truncation (§3.2 & Appendix D.2)."""
    if condition in {"cold_start", "harness_transfer"}:
        return "Self-Improvement Memory: (disabled in this condition)"

    if condition == "problem_only":
        problems_only = [{"id": p.id, "name": p.name} for p in record.problems]
        return (
            "Self-Improvement Memory (Root-Cause Diagnoses Only):\n"
            + json.dumps({"problems": problems_only}, indent=2)
        )

    payload = record.model_dump()
    return (
        f"{SIM_OPTIMIZER_GUIDANCE}\n\n"
        "Complete Self-Improvement Memory Record (untruncated):\n"
        f"{json.dumps(payload, indent=2)}"
    )


def sim_summary(record: SIMRecord) -> dict[str, Any]:
    """Structured summary for GET /api/agent/steve/harness and Settings UI."""
    attempt_count = sum(len(p.attempts) for p in record.problems)
    accepted_count = sum(
        1 for p in record.problems for a in p.attempts if a.accepted
    )
    return {
        "problem_count": len(record.problems),
        "attempt_count": attempt_count,
        "accepted_count": accepted_count,
        "carried_from": record.carried_from,
        "aliases": dict(record.aliases),
        "problems": [p.model_dump() for p in record.problems],
    }


# ---------------------------------------------------------------------------
# Persistence with read-only /data fallback
# ---------------------------------------------------------------------------

def _fallback_storage_dir() -> Path:
    base = Path(tempfile.gettempdir()) / "lagent-steve"
    base.mkdir(parents=True, exist_ok=True)
    return base


def configured_sim_path() -> Path:
    raw = str(get_runtime("steve_sim_path") or DEFAULT_SIM_PATH).strip() or DEFAULT_SIM_PATH
    return Path(raw)


def load_sim_record(path: str | Path | None = None) -> SIMRecord:
    candidate = Path(path) if path is not None else configured_sim_path()
    for target in (candidate, _fallback_storage_dir() / candidate.name):
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                return SIMRecord.model_validate(data)
            except Exception as exc:
                logger.warning("Failed to parse SIM record at %s: %s", target, exc)
    return SIMRecord()


def save_sim_record(record: SIMRecord, path: str | Path | None = None) -> Path:
    candidate = Path(path) if path is not None else configured_sim_path()
    serialized = json.dumps(record.model_dump(), indent=2)
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text(serialized, encoding="utf-8")
        return candidate
    except OSError:
        if path is not None and str(candidate) != DEFAULT_SIM_PATH:
            raise
        fallback = _fallback_storage_dir() / candidate.name
        logger.debug("SIM path %s not writable; falling back to %s", candidate, fallback)
        fallback.write_text(serialized, encoding="utf-8")
        return fallback


# ---------------------------------------------------------------------------
# Lightweight Runtime Telemetry Counters (separate from benchmark SIM)
# ---------------------------------------------------------------------------

_runtime_counters: dict[str, Any] = {
    "turns_total": 0,
    "quote_repairs_succeeded": 0,
    "gate_rejections_by_kind": {},
    "verify_runs": 0,
    "verify_failures_caught": 0,
    "by_model": {},
}


def _model_bucket(model: str) -> dict[str, int]:
    key = (model or "unknown").strip() or "unknown"
    bucket = _runtime_counters["by_model"].setdefault(
        key,
        {"turns": 0, "quote_repairs": 0, "gate_rejections": 0, "verify_failures": 0},
    )
    return bucket


def record_turn_telemetry(model: str) -> None:
    _runtime_counters["turns_total"] += 1
    _model_bucket(model)["turns"] += 1


def record_quote_repair_telemetry(model: str, count: int = 1) -> None:
    _runtime_counters["quote_repairs_succeeded"] += count
    _model_bucket(model)["quote_repairs"] += count


def record_gate_rejection_telemetry(model: str, gate_kind: str) -> None:
    by_kind = _runtime_counters["gate_rejections_by_kind"]
    by_kind[gate_kind] = int(by_kind.get(gate_kind, 0)) + 1
    _model_bucket(model)["gate_rejections"] += 1


def record_verify_telemetry(model: str, *, failed: bool) -> None:
    _runtime_counters["verify_runs"] += 1
    if failed:
        _runtime_counters["verify_failures_caught"] += 1
        _model_bucket(model)["verify_failures"] += 1


def get_runtime_telemetry_snapshot() -> dict[str, Any]:
    return {
        "turns_total": _runtime_counters["turns_total"],
        "quote_repairs_succeeded": _runtime_counters["quote_repairs_succeeded"],
        "gate_rejections_by_kind": dict(_runtime_counters["gate_rejections_by_kind"]),
        "verify_runs": _runtime_counters["verify_runs"],
        "verify_failures_caught": _runtime_counters["verify_failures_caught"],
        "by_model": {k: dict(v) for k, v in _runtime_counters["by_model"].items()},
    }


def reset_runtime_telemetry() -> None:
    _runtime_counters["turns_total"] = 0
    _runtime_counters["quote_repairs_succeeded"] = 0
    _runtime_counters["gate_rejections_by_kind"] = {}
    _runtime_counters["verify_runs"] = 0
    _runtime_counters["verify_failures_caught"] = 0
    _runtime_counters["by_model"] = {}
