"""Continual Recursive Self-Improvement (CRSI) Outer Loop for Software Steve.

Implements the Proposer-Screener-Evaluator-Selector-SIM optimization procedure
from arXiv:2611.18856v1 (*Self-Improvement Memory Enables Continual Recursive
Self-Improvement*, Yu et al., 2026, §3.1-§3.3 & §4.3).

Key Guarantees:
  1. Strict Held-Out Firewall: ``held_out`` (X^eval) tasks are evaluated ONLY to
     report ``score_before`` and ``score_after``. Zero held-out task prompts,
     trajectories, errors, or pass/fail labels ever reach Proposer, Selector,
     or SIMStore.
  2. Pre-Execution Screening: Candidate ``HarnessSpec`` patches are validated
     against Pydantic bounds, deduplicated against H_t, and checked so
     ``predicted_tasks`` only cites ``evolve`` task IDs.
  3. Cross-Model & Multi-Model Support: Supports single-policy RSI, cross-model
     continuation via ``carry_to_target``, and unified multi-model synthesis
     (§4.3.3 S2) pooling evolve trajectories across multiple profiles.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from app.agent import sim_memory
from app.agent import steve_benchmark as bench_mod
from app.agent import steve_harness as harness_mod
from app.llm.client import chat_completion

logger = logging.getLogger(__name__)


class CandidateManifest(BaseModel):
    """Pre-evaluation manifest emitted by Proposer P (Appendix D.1 & D.3)."""

    sample_id: str = "s1"
    cited_problem_id: str = ""
    root_cause: str
    rationale: str
    what: str
    predicted_tasks: list[str] = Field(default_factory=list)
    spec_patch: dict[str, Any] = Field(default_factory=dict)


class SelectionDecision(BaseModel):
    selected_sample: str = ""  # empty string means reject all candidates
    rationale: str = ""


@dataclass
class SplitEvaluation:
    split: bench_mod.SplitName
    score: float  # 0.0 .. 100.0 percentage pass rate
    passed_count: int
    total_count: int
    outcomes: list[bench_mod.TaskOutcome] = field(default_factory=list)

    @property
    def passed_task_ids(self) -> set[str]:
        return {o.task_id for o in self.outcomes if o.passed}

    @property
    def failed_task_ids(self) -> set[str]:
        return {o.task_id for o in self.outcomes if not o.passed}

    def to_optimizer_feedback(self) -> dict[str, Any]:
        """Serialize evolve-set feedback F_t. Refuses held_out splits!"""
        if self.split != "evolve":
            raise ValueError(
                "Feedback hygiene violation: held_out evaluation cannot be serialized for optimizer"
            )
        return {
            "evolve_score": round(self.score, 2),
            "passed": self.passed_count,
            "total": self.total_count,
            "tasks": [
                {
                    "task_id": o.task_id,
                    "domain": o.domain,
                    "passed": o.passed,
                    "reason": o.reason,
                    "rounds_used": o.rounds_used,
                    "gate_triggers": o.gate_triggers,
                    "quote_repairs": o.quote_repairs,
                    "verify_errors_remaining": o.verify_errors_remaining,
                    "files_changed": o.files_changed,
                }
                for o in self.outcomes
            ],
        }


@dataclass
class CRSIRoundRecord:
    round_num: int
    base_evolve_score: float
    candidates_proposed: int
    candidates_evaluated: int
    accepted_sample: str | None
    selected_version: str
    selected_evolve_score: float
    root_cause: str = ""
    predicted_tasks: list[str] = field(default_factory=list)
    fixed_tasks: list[str] = field(default_factory=list)
    missed_tasks: list[str] = field(default_factory=list)


@dataclass
class CRSIConfig:
    rounds: int = 3
    candidates_per_round: int = 3
    rollouts_per_task: int = 1
    condition: sim_memory.TransferCondition = "full_sim"
    policy_profile: str = "local"
    optimizer_profile: str = "local"
    multi_model_profiles: list[str] | None = None
    regression_tolerance: float = 0.0
    domain_label: str = "strata_coding_v1"
    benchmark_label: str = "strata_bench_v1"


@dataclass
class CRSIRunSummary:
    condition: sim_memory.TransferCondition
    policy_model: str
    initial_harness: harness_mod.HarnessSpec
    final_harness: harness_mod.HarnessSpec
    final_sim: sim_memory.SIMRecord
    evolve_before: float
    evolve_after: float
    held_out_before: float
    held_out_after: float
    rounds: list[CRSIRoundRecord] = field(default_factory=list)

    @property
    def held_out_delta(self) -> float:
        return round(self.held_out_after - self.held_out_before, 2)


_PROPOSER_SYSTEM_PROMPT = """You are the Harness Optimization Proposer (P) in a Continual Recursive Self-Improvement (CRSI) loop.
You optimize Software Steve's executable `HarnessSpec` JSON configuration around a frozen task-solving policy model.

Editable `HarnessSpec` fields and valid ranges:
- max_rounds: int (3..20)
- head_chars: int (1000..20000)
- tail_chars: int (1000..20000)
- budget_reminder_ratio: float (0.4..0.95)
- enable_quote_repair: bool
- enable_placeholder_guard: bool
- interlock_enabled: bool
- max_gate_rejections: int (0..5)
- require_evidence_before_complete: bool
- require_read_before_edit: bool
- require_verify_after_edit: bool
- require_diff_before_complete: bool
- enable_contract_quality_notice: bool
- prompt_clauses: list[str] (general, benchmark-agnostic coding guidelines; never hardcode task answers!)
- contract_checklist: list[str] (general deliverable verification checks)
- model_overrides: dict[str, {max_rounds?, budget_reminder_ratio?, max_gate_rejections?, extra_prompt_clauses?}]

Return strict JSON ONLY with shape:
{
  "candidates": [
    {
      "sample_id": "s1",
      "cited_problem_id": "P1 or empty string for new diagnosis",
      "root_cause": "concise root-cause diagnosis of recurring harness failure",
      "rationale": "why this HarnessSpec change addresses the failure on this policy model",
      "what": "one-sentence summary of the HarnessSpec edit",
      "predicted_tasks": ["evo-..."],
      "spec_patch": {"field_name": "new_value"}
    }
  ]
}
Never hardcode benchmark file paths or task-specific answers into prompt_clauses.
"""

_SELECTOR_SYSTEM_PROMPT = """You are the Harness Optimization Selector (S) in a Continual Recursive Self-Improvement (CRSI) loop.
Given the current harness H_t, evolve-set feedback F_t, evaluated candidate manifests + evolve outcomes F_t^C, and Self-Improvement Memory (SIM), choose at most one candidate to adopt as H_{t+1}.
Weigh: (1) evolve-set score improvement, (2) simplicity, (3) domain generality (reject task-overfit prompt hacks), and (4) regression risk on previously passing evolve tasks.
If no candidate improves performance or warrants adoption, return `selected_sample: ""`.

Return strict JSON ONLY:
{
  "selected_sample": "s1 or empty string",
  "rationale": "concise justification referencing evolve evidence and SIM history"
}
"""


def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```json").removeprefix("```").strip()
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(cleaned[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def apply_spec_patch(
    base: harness_mod.HarnessSpec,
    patch: dict[str, Any],
    *,
    new_version: str,
    policy_model: str,
    domain: str,
) -> harness_mod.HarnessSpec | None:
    """Validate and merge a candidate patch onto ``base``; returns None if invalid or no-op."""
    if not isinstance(patch, dict) or not patch:
        return None
    forbidden = {"version", "parent_version", "created_at", "evolved_with_model", "evolved_on_domain"}
    clean_patch = {k: v for k, v in patch.items() if k not in forbidden}
    if not clean_patch:
        return None
    merged_data = {**base.model_dump(), **clean_patch}
    try:
        candidate = harness_mod.HarnessSpec.model_validate(merged_data)
    except ValidationError:
        return None

    # Reject byte-identical effective specs
    compare_a = base.model_dump(exclude=forbidden)
    compare_b = candidate.model_dump(exclude=forbidden)
    if compare_a == compare_b:
        return None

    candidate.parent_version = base.version
    candidate.version = new_version
    candidate.evolved_with_model = policy_model
    candidate.evolved_on_domain = domain
    return candidate


def screen_candidates(
    base: harness_mod.HarnessSpec,
    manifests: list[CandidateManifest],
    *,
    round_num: int,
    policy_model: str,
    domain: str,
) -> list[tuple[CandidateManifest, harness_mod.HarnessSpec]]:
    """Pre-execution screening (§3.1): bounds check, deduplication, and evolve-ID firewall."""
    valid_evolve_ids = bench_mod.evolve_task_ids()
    screened: list[tuple[CandidateManifest, harness_mod.HarnessSpec]] = []
    seen_patches: set[str] = set()

    for idx, manifest in enumerate(manifests, start=1):
        sample_id = manifest.sample_id.strip() or f"s{idx}"
        manifest.sample_id = sample_id
        # Enforce held-out firewall on predictions
        if any(tid not in valid_evolve_ids for tid in manifest.predicted_tasks):
            logger.warning(
                "Rejecting candidate %s: predicted_tasks contains non-evolve task ID",
                sample_id,
            )
            continue
        if not manifest.root_cause.strip():
            continue

        new_ver = f"crsi-r{round_num + 1}-{sample_id}"
        spec = apply_spec_patch(
            base,
            manifest.spec_patch,
            new_version=new_ver,
            policy_model=policy_model,
            domain=domain,
        )
        if spec is None:
            continue

        sig = json.dumps(
            spec.model_dump(
                exclude={"version", "parent_version", "created_at", "evolved_with_model", "evolved_on_domain"}
            ),
            sort_keys=True,
        )
        if sig in seen_patches:
            continue
        seen_patches.add(sig)
        screened.append((manifest, spec))

    return screened


async def evaluate_split(
    spec: harness_mod.HarnessSpec,
    split: bench_mod.SplitName,
    *,
    profiles: list[str],
    rollouts_per_task: int = 1,
    tasks: list[bench_mod.BenchmarkTask] | None = None,
) -> SplitEvaluation:
    """Evaluate ``spec`` on every task in ``split`` across ``profiles`` and ``rollouts_per_task``."""
    suite = tasks if tasks is not None else bench_mod.list_tasks(split)
    outcomes: list[bench_mod.TaskOutcome] = []
    reps = max(1, rollouts_per_task)
    for profile in profiles:
        for task in suite:
            if task.split != split:
                raise ValueError(f"Task {task.id} belongs to {task.split}, not {split}")
            for _ in range(reps):
                outcome = await bench_mod.run_single_task_rollout(
                    task, spec, profile=profile
                )
                outcomes.append(outcome)

    total = len(outcomes)
    passed = sum(1 for o in outcomes if o.passed)
    pct = (100.0 * passed / total) if total else 0.0
    return SplitEvaluation(
        split=split,
        score=round(pct, 2),
        passed_count=passed,
        total_count=total,
        outcomes=outcomes,
    )


async def propose_candidates(
    spec: harness_mod.HarnessSpec,
    evolve_eval: SplitEvaluation,
    run_history: list[dict[str, Any]],
    sim_rendered: str,
    *,
    k: int,
    optimizer_profile: str,
    policy_model: str,
) -> list[CandidateManifest]:
    """Invoke Proposer P(H_t, F_t, D_t; M_t) to sample up to k candidate manifests."""
    feedback = evolve_eval.to_optimizer_feedback()
    user_payload = {
        "policy_model": policy_model,
        "requested_candidates": k,
        "current_harness": spec.model_dump(),
        "evolve_feedback_F_t": feedback,
        "target_run_history_D_t": run_history[-5:],
    }
    raw = await chat_completion(
        [
            {"role": "system", "content": f"{_PROPOSER_SYSTEM_PROMPT}\n\n{sim_rendered}"},
            {"role": "user", "content": json.dumps(user_payload, indent=2)},
        ],
        temperature=0.4,
        max_tokens=2048,
        stream=False,
        profile=optimizer_profile,
    )
    parsed = _extract_json_dict(str(raw)) or {}
    items = parsed.get("candidates")
    if not isinstance(items, list):
        return []
    out: list[CandidateManifest] = []
    for item in items[: max(1, k)]:
        if not isinstance(item, dict):
            continue
        try:
            out.append(CandidateManifest.model_validate(item))
        except ValidationError:
            continue
    return out


async def select_candidate(
    base_spec: harness_mod.HarnessSpec,
    base_eval: SplitEvaluation,
    evaluated: list[tuple[CandidateManifest, harness_mod.HarnessSpec, SplitEvaluation]],
    sim_rendered: str,
    *,
    optimizer_profile: str,
    regression_tolerance: float = 0.0,
) -> tuple[CandidateManifest, harness_mod.HarnessSpec, SplitEvaluation] | None:
    """Invoke Selector S(H_t, F_t, C_t, F_t^C; M_t) with deterministic regression guard."""
    eligible = [
        triple
        for triple in evaluated
        if triple[2].score >= base_eval.score - regression_tolerance
        # Require strictly higher score or equal score with a fixed task if base wasn't already 100%
        and (
            triple[2].score > base_eval.score
            or bool(triple[2].passed_task_ids - base_eval.passed_task_ids)
        )
    ]
    if not eligible:
        return None

    summary_packet = {
        "current_evolve_score": base_eval.score,
        "current_passed_tasks": sorted(base_eval.passed_task_ids),
        "candidates": [
            {
                "sample_id": m.sample_id,
                "cited_problem_id": m.cited_problem_id,
                "root_cause": m.root_cause,
                "what": m.what,
                "rationale": m.rationale,
                "spec_patch": m.spec_patch,
                "predicted_tasks": m.predicted_tasks,
                "evolve_score": ev.score,
                "newly_fixed": sorted(ev.passed_task_ids - base_eval.passed_task_ids),
                "regressed": sorted(base_eval.passed_task_ids - ev.passed_task_ids),
            }
            for m, _s, ev in eligible
        ],
    }
    raw = await chat_completion(
        [
            {"role": "system", "content": f"{_SELECTOR_SYSTEM_PROMPT}\n\n{sim_rendered}"},
            {"role": "user", "content": json.dumps(summary_packet, indent=2)},
        ],
        temperature=0.0,
        max_tokens=512,
        stream=False,
        profile=optimizer_profile,
    )
    parsed = _extract_json_dict(str(raw))
    if parsed is not None:
        try:
            decision = SelectionDecision.model_validate(parsed)
        except ValidationError:
            decision = None
        if decision is not None:
            if not decision.selected_sample.strip():
                return None
            for triple in eligible:
                if triple[0].sample_id == decision.selected_sample.strip():
                    return triple

    # Deterministic fallback when selector JSON is malformed: highest evolve score, fewest regressions
    return max(
        eligible,
        key=lambda t: (
            t[2].score,
            len(t[2].passed_task_ids - base_eval.passed_task_ids)
            - len(base_eval.passed_task_ids - t[2].passed_task_ids),
        ),
    )


async def run_crsi(
    config: CRSIConfig,
    *,
    starting_harness: harness_mod.HarnessSpec | None = None,
    starting_sim: sim_memory.SIMRecord | None = None,
    evolve_tasks: list[bench_mod.BenchmarkTask] | None = None,
    held_out_tasks: list[bench_mod.BenchmarkTask] | None = None,
) -> CRSIRunSummary:
    """Execute a complete N-round Continual RSI run (§3.1-§3.3)."""
    profiles = (
        list(config.multi_model_profiles)
        if config.multi_model_profiles
        else [config.policy_profile]
    )
    policy_model = "+".join(harness_mod.resolve_model_name(p) for p in profiles)

    if config.condition == "cold_start":
        current_spec = harness_mod.seed_harness_spec()
        current_sim = sim_memory.SIMRecord()
    else:
        current_spec = (starting_harness or harness_mod.load_harness_spec()).model_copy(
            deep=True
        )
        base_sim = (starting_sim or sim_memory.load_sim_record()).model_copy(deep=True)
        if config.condition == "harness_transfer":
            current_sim = sim_memory.SIMRecord()
        elif config.condition == "problem_only":
            current_sim = base_sim
            for prob in current_sim.problems:
                prob.attempts = []
        else:
            current_sim = base_sim

    initial_spec = current_spec.model_copy(deep=True)

    # Held-out before score (strictly isolated from optimization loop)
    held_before_eval = await evaluate_split(
        current_spec,
        "held_out",
        profiles=profiles,
        rollouts_per_task=config.rollouts_per_task,
        tasks=held_out_tasks,
    )

    run_history_d_t: list[dict[str, Any]] = []
    round_records: list[CRSIRoundRecord] = []
    evolve_before_score: float | None = None
    last_evolve_score: float = 0.0

    for round_num in range(config.rounds):
        base_evolve = await evaluate_split(
            current_spec,
            "evolve",
            profiles=profiles,
            rollouts_per_task=config.rollouts_per_task,
            tasks=evolve_tasks,
        )
        if evolve_before_score is None:
            evolve_before_score = base_evolve.score
        last_evolve_score = base_evolve.score

        sim_rendered = sim_memory.render_for_optimizer(
            current_sim, condition=config.condition
        )
        proposed = await propose_candidates(
            current_spec,
            base_evolve,
            run_history_d_t,
            sim_rendered,
            k=config.candidates_per_round,
            optimizer_profile=config.optimizer_profile,
            policy_model=policy_model,
        )
        screened = screen_candidates(
            current_spec,
            proposed,
            round_num=round_num,
            policy_model=policy_model,
            domain=config.domain_label,
        )

        evaluated: list[
            tuple[CandidateManifest, harness_mod.HarnessSpec, SplitEvaluation]
        ] = []
        for manifest, cand_spec in screened:
            cand_eval = await evaluate_split(
                cand_spec,
                "evolve",
                profiles=profiles,
                rollouts_per_task=config.rollouts_per_task,
                tasks=evolve_tasks,
            )
            evaluated.append((manifest, cand_spec, cand_eval))

        chosen = await select_candidate(
            current_spec,
            base_evolve,
            evaluated,
            sim_rendered,
            optimizer_profile=config.optimizer_profile,
            regression_tolerance=config.regression_tolerance,
        )

        if chosen is None:
            run_history_d_t.append(
                {
                    "round": round_num + 1,
                    "accepted": False,
                    "evolve_score": base_evolve.score,
                }
            )
            round_records.append(
                CRSIRoundRecord(
                    round_num=round_num + 1,
                    base_evolve_score=base_evolve.score,
                    candidates_proposed=len(proposed),
                    candidates_evaluated=len(evaluated),
                    accepted_sample=None,
                    selected_version=current_spec.version,
                    selected_evolve_score=base_evolve.score,
                )
            )
            continue

        manifest, next_spec, next_eval = chosen
        newly_passed = next_eval.passed_task_ids
        fixed = [tid for tid in manifest.predicted_tasks if tid in newly_passed]
        missed = [tid for tid in manifest.predicted_tasks if tid not in newly_passed]

        attempt = sim_memory.SIMAttempt(
            round=round_num + 1,
            sample=manifest.sample_id,
            accepted=True,
            backfilled=False,
            what=manifest.what,
            rationale=manifest.rationale,
            files="steve_harness.json",
            predicted=list(manifest.predicted_tasks),
            fixed=fixed,
            missed=missed,
            passed=next_eval.passed_count,
            total=next_eval.total_count,
            domain=config.domain_label,
            policy_model=policy_model,
            benchmark=config.benchmark_label,
        )
        current_sim = sim_memory.update_sim(
            current_sim,
            cited_problem_id=manifest.cited_problem_id,
            root_cause=manifest.root_cause,
            attempt=attempt,
            condition=config.condition,
        )
        current_spec = next_spec
        last_evolve_score = next_eval.score

        run_history_d_t.append(
            {
                "round": round_num + 1,
                "accepted": True,
                "version": current_spec.version,
                "what": manifest.what,
                "spec_patch": manifest.spec_patch,
                "evolve_score_before": base_evolve.score,
                "evolve_score_after": next_eval.score,
            }
        )
        round_records.append(
            CRSIRoundRecord(
                round_num=round_num + 1,
                base_evolve_score=base_evolve.score,
                candidates_proposed=len(proposed),
                candidates_evaluated=len(evaluated),
                accepted_sample=manifest.sample_id,
                selected_version=current_spec.version,
                selected_evolve_score=next_eval.score,
                root_cause=manifest.root_cause,
                predicted_tasks=list(manifest.predicted_tasks),
                fixed_tasks=fixed,
                missed_tasks=missed,
            )
        )

    if config.rounds == 0:
        evo0 = await evaluate_split(
            current_spec,
            "evolve",
            profiles=profiles,
            rollouts_per_task=config.rollouts_per_task,
            tasks=evolve_tasks,
        )
        evolve_before_score = evo0.score
        last_evolve_score = evo0.score

    # Final evolve check if last round accepted a new spec
    if round_records and round_records[-1].accepted_sample is not None:
        last_evolve_score = round_records[-1].selected_evolve_score

    held_after_eval = await evaluate_split(
        current_spec,
        "held_out",
        profiles=profiles,
        rollouts_per_task=config.rollouts_per_task,
        tasks=held_out_tasks,
    )

    return CRSIRunSummary(
        condition=config.condition,
        policy_model=policy_model,
        initial_harness=initial_spec,
        final_harness=current_spec,
        final_sim=current_sim,
        evolve_before=evolve_before_score or 0.0,
        evolve_after=last_evolve_score,
        held_out_before=held_before_eval.score,
        held_out_after=held_after_eval.score,
        rounds=round_records,
    )
