"""Executable coding harness (H_t) for Software Steve.

Incorporates the core coding & agentic-workspace harness mechanisms studied in
arXiv:2611.18856v1 (*Self-Improvement Memory Enables Continual Recursive
Self-Improvement*, Yu et al., 2026):
  1. Serializable, versioned ``HarnessSpec`` (H_t) with per-model-family overrides
  2. Malformed JSON & unescaped-quote recovery parser for code tool calls (§F.1.2)
  3. Head-and-tail tool-output truncation preserving headers & tracebacks (§F.5.3)
  4. Step-budget sparse intervention reminder (§F.5.1, §F.5.3, §F.5.4)
  5. Cross-turn ``ExecutionGatingInterlock`` completion state machine with bounded
     rejections and P3/P8 deliverable-contract & quality checks (§F.2.1, §F.2.2)
"""

from __future__ import annotations

import json
import logging
import math
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field

from app.agent import loop as loop_mod
from app.agent import sim_memory
from app.agent import steve_draft
from app.agent import steve_verify
from app.agent.contracts import SteveProposalReport
from app.agent.guardrails import zero_fabrication_ok
from app.agent.personas import persona_system_prompt
from app.agent.reports import ToolExecution, build_steve_report
from app.agent.specialists import emit_step
from app.agent.tools import build_tool_instructions, execute_tool
from app.config import get_runtime, runtime_bool
from app.llm.client import default_profile, profile_config

logger = logging.getLogger(__name__)

EventSink = Callable[[dict], Awaitable[None]]

DEFAULT_HARNESS_PATH = "/data/steve_harness.json"

_KNOWN_TOOL_ARG_KEYS = (
    "path",
    "old_str",
    "new_str",
    "content",
    "replace_all",
    "create_dirs",
    "query",
    "file_pattern",
    "case_sensitive",
    "regex",
    "max_results",
    "start_line",
    "end_line",
    "line_numbers",
    "max_bytes",
    "suite",
    "commit_message",
    "push",
    "confirm",
    "partition",
    "intent",
    "asset",
    "include",
    "root",
    "promql",
    "search",
    "limit",
    "product",
    "action",
    "paths",
    "name",
    "message",
)

_EVIDENCE_TOOLS = {
    "monofs_search",
    "monofs_status",
    "monofs_refs",
    "workspace_status",
    "workspace_list",
    "workspace_read",
    "workspace_grep",
    "workspace_diff",
    "guardian_overview",
    "guardian_partition_detail",
    "guardian_asset_describe",
    "guardian_catalog",
    "doctor_logs_search",
    "doctor_metrics_names",
    "doctor_metrics_labels",
    "doctor_metrics_query",
    "strata_view_context",
    "lb_edge_services",
}

_EDIT_INTENT_RE = re.compile(
    r"\b(?:fix|patch|debug|edit|refactor|update|change|rename|remove|author|"
    r"proposal|dashboard|graph|manifest|bug|workspace|repo|repository|codebase|"
    r"monofs|guardian|doctor|strata|nightwatch|partition|intent|asset|file|files|"
    r"directory|folder|handler|service|endpoint|diff|commit|push|branch|"
    r"search|grep|locate|read|list|validate|verify)\b"
    r"|(?:^|[\s\"'`(])[\w./-]+\.(?:py|ts|tsx|js|jsx|go|rs|yaml|yml|json|toml|md|sh|sql)\b"
    r"|(?:^|[\s\"'`(])(?:\./|src/|backend/|frontend/|tests/|scripts/|partitions/)",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ModelFamilyOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_rounds: int | None = Field(default=None, ge=3, le=20)
    budget_reminder_ratio: float | None = Field(default=None, ge=0.4, le=0.95)
    max_gate_rejections: int | None = Field(default=None, ge=0, le=5)
    extra_prompt_clauses: list[str] = Field(default_factory=list)


class HarnessSpec(BaseModel):
    """Serializable executable harness specification H_t evolved by CRSI."""

    model_config = ConfigDict(extra="forbid")

    version: str = "seed-v1"
    parent_version: str = ""
    created_at: str = Field(default_factory=_utc_now_iso)
    evolved_with_model: str = ""
    evolved_on_domain: str = ""

    # Loop & Context Budgets (§F.5.3, §F.5.4)
    max_rounds: int = Field(default=10, ge=3, le=20)
    head_chars: int = Field(default=4500, ge=1000, le=20000)
    tail_chars: int = Field(default=3500, ge=1000, le=20000)
    budget_reminder_ratio: float = Field(default=0.75, ge=0.4, le=0.95)

    # Parser & Recovery (§F.1.2)
    enable_quote_repair: bool = True
    enable_placeholder_guard: bool = True

    # ExecutionGatingInterlock Predicates (§F.2.1, §F.2.2)
    interlock_enabled: bool = True
    max_gate_rejections: int = Field(default=3, ge=0, le=5)
    require_evidence_before_complete: bool = True
    require_read_before_edit: bool = True
    require_verify_after_edit: bool = True
    require_diff_before_complete: bool = True
    enable_contract_quality_notice: bool = True

    # Evolved Guidance Clauses & Deliverable Contract Checklist (§4.3.3, §F.4, §F.5)
    prompt_clauses: list[str] = Field(default_factory=list)
    contract_checklist: list[str] = Field(
        default_factory=lambda: [
            "When changing a function, method, or schema field, check callers across the workspace with workspace_grep.",
            "For Doctor Saved Graphs or Dashboards, ensure non-empty `partitions` RBAC scope and valid 12-column gridPos.",
            "For Guardian LoadBalancer assets exposed through LB Edge, verify `guardian.intent/expose: \"true\"`.",
        ]
    )
    model_overrides: dict[str, ModelFamilyOverride] = Field(default_factory=dict)


def seed_harness_spec() -> HarnessSpec:
    """Canonical unevolved seed harness H_0."""
    return HarnessSpec(version="seed-v1")


def _detect_model_family(model_name: str) -> str:
    lowered = (model_name or "").lower()
    for family in ("gemma", "qwen", "deepseek", "claude", "opus", "sonnet", "gemini", "gpt", "grok"):
        if family in lowered:
            return "claude" if family in {"opus", "sonnet"} else family
    return ""


def resolve_model_name(profile: str) -> str:
    try:
        cfg = profile_config(profile)
        return str(cfg.get("model") or profile)
    except Exception:
        return str(profile or "local")


def effective_spec_for_model(
    base_spec: HarnessSpec,
    model_name: str,
    *,
    apply_runtime_settings: bool = True,
) -> HarnessSpec:
    """Apply per-model-family overrides and operator runtime settings."""
    spec = base_spec.model_copy(deep=True)
    family = _detect_model_family(model_name)
    override = spec.model_overrides.get(family) or spec.model_overrides.get(model_name)
    if override is not None:
        if override.max_rounds is not None:
            spec.max_rounds = override.max_rounds
        if override.budget_reminder_ratio is not None:
            spec.budget_reminder_ratio = override.budget_reminder_ratio
        if override.max_gate_rejections is not None:
            spec.max_gate_rejections = override.max_gate_rejections
        for clause in override.extra_prompt_clauses:
            if clause not in spec.prompt_clauses:
                spec.prompt_clauses.append(clause)

    if apply_runtime_settings:
        raw_rounds = get_runtime("steve_max_rounds")
        if raw_rounds is not None:
            try:
                spec.max_rounds = max(3, min(20, int(raw_rounds)))
            except (TypeError, ValueError):
                pass
        if get_runtime("steve_interlock_enabled") is not None:
            spec.interlock_enabled = runtime_bool("steve_interlock_enabled", default=True)
    return spec


# ---------------------------------------------------------------------------
# Persistence with graceful /data fallback
# ---------------------------------------------------------------------------

def _fallback_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "lagent-steve"
    d.mkdir(parents=True, exist_ok=True)
    return d


def configured_harness_path() -> Path:
    raw = str(get_runtime("steve_harness_path") or DEFAULT_HARNESS_PATH).strip() or DEFAULT_HARNESS_PATH
    return Path(raw)


def load_harness_spec(path: str | Path | None = None) -> HarnessSpec:
    candidate = Path(path) if path is not None else configured_harness_path()
    for target in (candidate, _fallback_dir() / candidate.name):
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                return HarnessSpec.model_validate(data)
            except Exception as exc:
                logger.warning("Invalid HarnessSpec at %s (%s); using seed-v1", target, exc)
    return seed_harness_spec()


def save_harness_spec(spec: HarnessSpec, path: str | Path | None = None) -> Path:
    candidate = Path(path) if path is not None else configured_harness_path()
    serialized = json.dumps(spec.model_dump(), indent=2)
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text(serialized, encoding="utf-8")
        return candidate
    except OSError:
        if path is not None and str(candidate) != DEFAULT_HARNESS_PATH:
            raise
        fallback = _fallback_dir() / candidate.name
        logger.debug("Harness path %s not writable; falling back to %s", candidate, fallback)
        fallback.write_text(serialized, encoding="utf-8")
        return fallback


def reset_harness_spec_to_seed(path: str | Path | None = None) -> HarnessSpec:
    """Reset H_t to H_0 while intentionally keeping SIM intact (§F.6)."""
    seed = seed_harness_spec()
    save_harness_spec(seed, path=path)
    return seed


# ---------------------------------------------------------------------------
# Head-and-Tail Output Truncation (arXiv:2611.18856v1 §F.5.3)
# ---------------------------------------------------------------------------

def truncate_head_tail(
    text: str, head_chars: int = 4500, tail_chars: int = 3500
) -> str:
    if not text or len(text) <= head_chars + tail_chars + 120:
        return text
    omitted = len(text) - head_chars - tail_chars
    return (
        f"{text[:head_chars]}\n"
        f"\n...[{omitted} chars omitted by head+tail truncation; "
        f"use workspace_read(start_line=..., end_line=...) or workspace_grep for middle lines]...\n\n"
        f"{text[-tail_chars:]}"
    )


# ---------------------------------------------------------------------------
# Quote-Repair Tool Call Parser (arXiv:2611.18856v1 §F.1.2)
# ---------------------------------------------------------------------------

_TOOL_START_RE = re.compile(r'\{\s*"tool"\s*:\s*"([^"]+)"')
_ARGS_START_RE = re.compile(r'"args"\s*:\s*\{')
_KEY_ANCHOR_RE = re.compile(
    r'"(' + "|".join(re.escape(k) for k in _KNOWN_TOOL_ARG_KEYS) + r')"\s*:\s*'
)


def _unescape_partial_raw_string(raw: str) -> str:
    """Normalize a raw slice taken from a malformed JSON string value.

    Models either emit completely unescaped quotes/newlines inside code blocks
    or mix valid ``\\n`` / ``\\"`` escapes with raw unescaped ``"`` quotes.
    """
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt in ('"', "\\", "/"):
                out.append(nxt)
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_single_tool_block(block: str) -> dict | None:
    tool_match = _TOOL_START_RE.search(block)
    if not tool_match:
        return None
    tool_name = tool_match.group(1).strip()
    args_match = _ARGS_START_RE.search(block, tool_match.end())
    if not args_match:
        return {"tool": tool_name, "args": {}}

    # Find matching closing }} at the end of the block
    end_match = re.search(r"\}\s*\}\s*$", block.strip())
    if not end_match:
        return None
    trimmed = block.strip()
    args_body = trimmed[args_match.end() : end_match.start()]

    anchors = list(_KEY_ANCHOR_RE.finditer(args_body))
    if not anchors:
        return None

    # Filter out false-positive key anchors that sit mid-line without a preceding
    # comma (at index 0 the first key has no leading comma).
    valid_anchors: list[re.Match[str]] = []
    for idx, anchor in enumerate(anchors):
        if idx == 0:
            if args_body[: anchor.start()].strip() == "":
                valid_anchors.append(anchor)
            continue
        prefix = args_body[: anchor.start()].rstrip()
        if prefix.endswith(","):
            valid_anchors.append(anchor)

    if not valid_anchors:
        return None

    reconstructed_args: dict[str, Any] = {}
    for idx, anchor in enumerate(valid_anchors):
        key = anchor.group(1)
        val_start = anchor.end()
        if idx + 1 < len(valid_anchors):
            # Walk back from next anchor's start to strip the separating comma
            next_start = valid_anchors[idx + 1].start()
            comma_pos = args_body.rfind(",", val_start, next_start)
            val_raw = args_body[val_start:comma_pos].strip() if comma_pos != -1 else args_body[val_start:next_start].strip()
        else:
            val_raw = args_body[val_start:].strip()
            if val_raw.endswith(","):
                val_raw = val_raw[:-1].rstrip()

        if val_raw.startswith('"') and val_raw.endswith('"') and len(val_raw) >= 2:
            inner = val_raw[1:-1]
            try:
                reconstructed_args[key] = json.loads(val_raw)
            except json.JSONDecodeError:
                reconstructed_args[key] = _unescape_partial_raw_string(inner)
        else:
            lowered = val_raw.lower()
            if lowered == "true":
                reconstructed_args[key] = True
            elif lowered == "false":
                reconstructed_args[key] = False
            elif lowered == "null":
                reconstructed_args[key] = None
            else:
                try:
                    reconstructed_args[key] = int(val_raw)
                except ValueError:
                    try:
                        reconstructed_args[key] = float(val_raw)
                    except ValueError:
                        reconstructed_args[key] = val_raw.strip('"')

    candidate_json = json.dumps({"tool": tool_name, "args": reconstructed_args})
    parsed = json.loads(candidate_json)
    return parsed if isinstance(parsed, dict) else None


def _iter_candidate_tool_blocks(text: str) -> list[str]:
    """Extract raw ``{"tool": ... }}`` candidate spans, including multi-line ones."""
    blocks: list[str] = []
    starts = [m.start() for m in _TOOL_START_RE.finditer(text or "")]
    for i, start in enumerate(starts):
        limit = starts[i + 1] if i + 1 < len(starts) else len(text)
        segment = text[start:limit]
        # Find last `}` pair closing args + outer object
        close_matches = list(re.finditer(r"\}\s*\}", segment))
        if close_matches:
            end = close_matches[-1].end()
            blocks.append(segment[:end])
    return blocks


def repair_and_extract_tool_calls(
    text: str, *, enable_repair: bool = True
) -> tuple[list[dict], int]:
    """Extract tool calls, repairing malformed code-string quotes when needed.

    Returns ``(calls, repaired_count)``.
    """
    standard_calls = loop_mod._extract_tool_calls(text or "")
    candidate_blocks = _iter_candidate_tool_blocks(text or "")
    if standard_calls and len(standard_calls) >= len(candidate_blocks):
        return standard_calls, 0
    if not enable_repair or not candidate_blocks:
        return standard_calls, 0

    calls: list[dict] = []
    repaired = 0
    for block in candidate_blocks:
        try:
            obj = json.loads(block.strip())
            if isinstance(obj, dict) and "tool" in obj:
                if not isinstance(obj.get("args"), dict):
                    obj["args"] = {k: v for k, v in obj.items() if k not in ("tool", "args")}
                calls.append(obj)
                continue
        except json.JSONDecodeError:
            pass

        fixed = _repair_single_tool_block(block)
        if fixed is not None:
            calls.append(fixed)
            repaired += 1

    if calls:
        return calls, repaired
    return standard_calls, 0


# ---------------------------------------------------------------------------
# ExecutionGatingInterlock & Trajectory State (§F.2.1 & §F.2.2)
# ---------------------------------------------------------------------------

@dataclass
class HarnessState:
    round_num: int = 0
    total_tool_calls: int = 0
    evidence_calls: int = 0
    files_read: set[str] = field(default_factory=set)
    files_modified: list[str] = field(default_factory=list)
    edit_revision: int = 0
    verified_revision: int = 0
    diffed_revision: int = 0
    last_turn_had_parse_error: bool = False
    last_verify_errors: list[str] = field(default_factory=list)
    budget_notice_sent: bool = False
    contract_notice_sent: bool = False
    consecutive_rejections: int = 0
    gate_triggers: list[str] = field(default_factory=list)
    quote_repairs: int = 0


@dataclass
class HarnessTrajectory:
    harness_version: str
    policy_model: str
    rounds_used: int
    executions: list[ToolExecution] = field(default_factory=list)
    gate_triggers: list[str] = field(default_factory=list)
    quote_repairs: int = 0
    verify_errors_remaining: list[str] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)
    unified_diff: str = ""
    elapsed_ms: int = 0
    errors: list[str] = field(default_factory=list)


class ExecutionGatingInterlock:
    """Cross-turn completion state machine preventing premature/unverified exit."""

    def __init__(self, spec: HarnessSpec, *, task_requires_evidence: bool = True) -> None:
        self.spec = spec
        self.task_requires_evidence = task_requires_evidence

    async def check_pre_edit(
        self, raw_path: str, state: HarnessState, draft: steve_draft.DraftOverlay
    ) -> str | None:
        if not self.spec.interlock_enabled or not self.spec.require_read_before_edit:
            return None
        try:
            rel = draft.normalize_rel_path(raw_path)
        except Exception:
            return None
        if rel in state.files_read or rel in draft.entries:
            return None
        if await draft.base_file_exists(rel):
            state.gate_triggers.append("pre_edit_unread_guard")
            return (
                f"Error: [ExecutionGatingInterlock] Refusing blind edit to existing file '{rel}'. "
                f"Call workspace_read(path='{rel}', line_numbers=true) first so your edit "
                "preserves surrounding context, imports, and signatures."
            )
        return None

    def _reject(
        self, state: HarnessState, kind: str, message: str
    ) -> tuple[bool, str]:
        state.consecutive_rejections += 1
        state.gate_triggers.append(kind)
        return True, message

    def check_completion_attempt(
        self, response_text: str, state: HarnessState
    ) -> tuple[bool, str]:
        if not self.spec.interlock_enabled:
            return False, ""
        if state.consecutive_rejections >= self.spec.max_gate_rejections:
            return False, ""

        # Gate A: Unrecovered parse failure on previous turn
        if state.last_turn_had_parse_error:
            state.last_turn_had_parse_error = False
            return self._reject(
                state,
                "gate_a_parse_error",
                "[ExecutionGatingInterlock]: Your previous tool call failed JSON parsing and did not run. "
                "Emit a valid JSON tool call on its own line (prefer workspace_edit with concise old_str/new_str) "
                "before finishing.",
            )

        # Gate B: Zero workspace/telemetry evidence on an actionable coding request
        if (
            self.spec.require_evidence_before_complete
            and self.task_requires_evidence
            and state.evidence_calls == 0
            and state.edit_revision == 0
        ):
            return self._reject(
                state,
                "gate_b_zero_evidence",
                "[ExecutionGatingInterlock]: You attempted to conclude without inspecting the workspace. "
                "Call workspace_list, workspace_grep, monofs_search, or workspace_read first.",
            )

        # Gate D: Active verification failure on staged edits
        if state.edit_revision > 0 and state.last_verify_errors:
            preview = "\n".join(f"  - {err}" for err in state.last_verify_errors[:6])
            return self._reject(
                state,
                "gate_d_verify_errors",
                "[ExecutionGatingInterlock]: Cannot complete while staged changes have active verification errors:\n"
                f"{preview}\nFix these issues with workspace_edit and re-run workspace_verify().",
            )

        # Gate C1: Staged edits have not been verified since last write/edit
        if (
            self.spec.require_verify_after_edit
            and state.edit_revision > state.verified_revision
        ):
            return self._reject(
                state,
                "gate_c1_unverified_edit",
                "[ExecutionGatingInterlock]: Staged files were modified without verification. "
                "Call workspace_verify() now to validate syntax, schemas, and bundle contracts.",
            )

        # Gate C2: Staged edits have not had workspace_diff reviewed since last write/edit
        if (
            self.spec.require_diff_before_complete
            and state.edit_revision > state.diffed_revision
        ):
            return self._reject(
                state,
                "gate_c2_undiffed_edit",
                "[ExecutionGatingInterlock]: Call workspace_diff() to inspect the unified diff before concluding.",
            )

        # Advisory P3 / P8 Notice: External Deliverable Contract & Solution Quality Audit (at most once)
        if (
            self.spec.enable_contract_quality_notice
            and state.edit_revision > 0
            and not state.contract_notice_sent
            and self.spec.contract_checklist
        ):
            state.contract_notice_sent = True
            items = "\n".join(f"  - {item}" for item in self.spec.contract_checklist)
            return self._reject(
                state,
                "notice_p3_p8_contract_quality",
                "[ExecutionGatingInterlock NOTICE — Deliverable Contract & Quality Audit]:\n"
                "Passing syntax checks proves FEASIBILITY, not full CONTRACT COMPLIANCE or OPTIMALITY. "
                "Before finalizing, audit your change against:\n"
                f"{items}\n"
                "If any caller, edge case, or schema requirement is incomplete, edit and re-verify now; "
                "otherwise provide your final technical summary.",
            )

        return False, ""


def _phase_task_name(tool_name: str) -> str:
    if tool_name in {"monofs_search", "workspace_grep", "workspace_list", "workspace_status", "monofs_status", "monofs_refs"}:
        return "steve.locate"
    if tool_name == "workspace_read" or tool_name.startswith(("doctor_", "guardian_", "strata_", "lb_edge")):
        if tool_name in {"doctor_graph_validate", "guardian_partition_validate", "guardian_intent_plan"}:
            return "steve.verify"
        return "steve.read"
    if tool_name in {"workspace_edit", "workspace_write"}:
        return "steve.edit"
    if tool_name == "workspace_verify":
        return "steve.verify"
    if tool_name == "workspace_diff":
        return "steve.diff"
    return "steve.execute"


def _verification_command_for_files(files: list[str]) -> str:
    for path in files:
        if path.endswith(".go"):
            return "go test ./..."
        if path.endswith(".py"):
            return "python3 -m unittest discover -s tests"
        if path.endswith((".ts", ".tsx")):
            return "npm run build"
        if "partitions/" in path and path.endswith((".yaml", ".yml", ".json")):
            return "guardianctl partition validate-local --root ./stratatools/partitions"
        if path.endswith((".yaml", ".yml", ".json")) and ("dashboard" in path.lower() or "graph" in path.lower()):
            return "python3 .github/skills/create-doctor-graphs/scripts/validate_graph_file.py " + path
    return "Run the repository's test suite and review the staged diff."


def _build_harness_system_prompt(
    spec: HarnessSpec,
    allowed: set[str] | None,
    context: str,
    *,
    system_prompt_override: str | None = None,
) -> str:
    base = system_prompt_override or persona_system_prompt("steve")
    harness_policy = (
        "\n\nSteve Coding Harness Protocol:\n"
        "1. Locate & Read First: Use `workspace_grep` / `monofs_search` / `workspace_list`, then "
        "`workspace_read(path=..., line_numbers=true)` before modifying an existing file.\n"
        "2. Surgical Edits Preferred: Use `workspace_edit(path, old_str, new_str)` for existing files "
        "instead of rewriting entire files. Never emit abbreviated placeholders like `# ... existing code ...`.\n"
        "3. Staged Draft Safety: Edits land in an isolated session draft overlay. Always run "
        "`workspace_verify()` and `workspace_diff()` after editing and repair any reported errors before finishing.\n"
        "4. Proposal-First: Do not call `workspace_commit` or `workspace_push` directly; the harness "
        "surfaces an approval card with your verified unified diff."
    )
    if spec.prompt_clauses:
        clauses = "\n".join(f"- {clause}" for clause in spec.prompt_clauses)
        harness_policy += f"\n\nEvolved Harness Guidelines ({spec.version}):\n{clauses}"

    full = base + harness_policy + build_tool_instructions(allowed)
    if context.strip():
        full += "\n\nConversation context:\n" + context.strip()[-4500:]
    return full


async def run_steve_harness(
    *,
    message: str,
    session_id: str,
    profile: str | None = None,
    allowed: set[str] | None = None,
    emit: EventSink | None = None,
    context: str = "",
    spec: HarnessSpec | None = None,
    draft: steve_draft.DraftOverlay | None = None,
    base_root: Path | None = None,
    apply_runtime_settings: bool = True,
    record_telemetry: bool = True,
    system_prompt_override: str | None = None,
) -> tuple[str, SteveProposalReport, HarnessTrajectory]:
    """Execute Software Steve's multi-round coding harness."""
    profile = profile or default_profile()
    model_name = resolve_model_name(profile)
    raw_spec = spec or load_harness_spec()
    eff_spec = effective_spec_for_model(
        raw_spec, model_name, apply_runtime_settings=apply_runtime_settings
    )
    session_draft = draft or steve_draft.get_or_create_session_draft(
        session_id, base_root=base_root
    )

    if record_telemetry:
        sim_memory.record_turn_telemetry(model_name)

    state = HarnessState(edit_revision=session_draft.edit_revision)
    initial_edit_rev = session_draft.edit_revision
    task_requires_evidence = bool(_EDIT_INTENT_RE.search(message or ""))
    interlock = ExecutionGatingInterlock(
        eff_spec, task_requires_evidence=task_requires_evidence
    )
    trajectory = HarnessTrajectory(
        harness_version=eff_spec.version,
        policy_model=model_name,
        rounds_used=0,
    )

    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": _build_harness_system_prompt(
                eff_spec,
                allowed,
                context,
                system_prompt_override=system_prompt_override,
            ),
        },
        {"role": "user", "content": message},
    ]

    active_profile = profile
    escalated = False
    force_grammar = False
    budget_trigger_round = max(
        1, math.ceil(eff_spec.max_rounds * eff_spec.budget_reminder_ratio) - 1
    )
    final_text = ""
    started = time.perf_counter()

    await emit_step(
        emit,
        "software_steve",
        "steve.locate",
        "started",
        summary=f"Harness {eff_spec.version} ({model_name}, max {eff_spec.max_rounds} rounds)",
    )

    with steve_draft.bind_draft(session_draft):
        try:
            for round_num in range(eff_spec.max_rounds):
                state.round_num = round_num
                trajectory.rounds_used = round_num + 1

                if (
                    not escalated
                    and active_profile == "local"
                    and loop_mod._should_escalate(profile, round_num)
                ):
                    active_profile = "fallback"
                    escalated = True
                    logger.info(
                        "[STEVE_HARNESS] Escalating to fallback after %d rounds", round_num
                    )

                # Step-budget sparse intervention (§F.5.1, §F.5.3, §F.5.4)
                if (
                    not state.budget_notice_sent
                    and round_num >= budget_trigger_round
                    and round_num + 1 < eff_spec.max_rounds
                    and (
                        state.edit_revision > state.verified_revision
                        or state.edit_revision > state.diffed_revision
                    )
                ):
                    state.budget_notice_sent = True
                    remaining = eff_spec.max_rounds - round_num
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                f"[Harness Step-Budget Notice]: {remaining} round(s) remaining. "
                                "Finish any pending edits now, then run workspace_verify() and "
                                "workspace_diff() so your staged deliverable is verified before the budget ends."
                            ),
                        }
                    )

                constrained = loop_mod._tool_grammar(active_profile)
                if force_grammar and constrained:
                    response = await loop_mod._constrained_chat(
                        messages, active_profile, constrained
                    )
                else:
                    response = await loop_mod.chat_completion(
                        messages, stream=False, profile=active_profile
                    )
                force_grammar = False

                calls, repaired_count = repair_and_extract_tool_calls(
                    response, enable_repair=eff_spec.enable_quote_repair
                )
                if repaired_count > 0:
                    state.quote_repairs += repaired_count
                    trajectory.quote_repairs += repaired_count
                    if record_telemetry:
                        sim_memory.record_quote_repair_telemetry(
                            model_name, repaired_count
                        )

                if not calls and loop_mod.looks_like_tool_attempt(response):
                    # Try GBNF retry on grammar-capable profiles before flagging Gate A
                    if constrained:
                        retry_resp = await loop_mod._constrained_chat(
                            messages, active_profile, constrained
                        )
                        calls, rep2 = repair_and_extract_tool_calls(
                            retry_resp, enable_repair=eff_spec.enable_quote_repair
                        )
                        if calls:
                            response = retry_resp
                            state.quote_repairs += rep2
                            trajectory.quote_repairs += rep2
                    if not calls:
                        state.last_turn_had_parse_error = True

                if not calls:
                    rejected, gate_feedback = interlock.check_completion_attempt(
                        response, state
                    )
                    if rejected and round_num + 1 < eff_spec.max_rounds:
                        gate_kind = state.gate_triggers[-1] if state.gate_triggers else "interlock"
                        if record_telemetry:
                            sim_memory.record_gate_rejection_telemetry(
                                model_name, gate_kind
                            )
                        await emit_step(
                            emit,
                            "software_steve",
                            "steve.interlock",
                            "tool_result",
                            summary=f"{gate_kind}: {gate_feedback[:240]}",
                        )
                        cleaned_resp = loop_mod._strip_tool_calls(response)
                        if cleaned_resp:
                            messages.append({"role": "assistant", "content": cleaned_resp})
                        messages.append({"role": "user", "content": gate_feedback})
                        continue

                    final_text = loop_mod._strip_tool_calls(response)
                    break

                # Reset consecutive completion rejections once the agent takes real tool actions
                state.consecutive_rejections = 0
                state.last_turn_had_parse_error = False

                assistant_prose = loop_mod._strip_tool_calls(response)
                if assistant_prose:
                    messages.append({"role": "assistant", "content": assistant_prose})

                formatted_results: list[tuple[str, str]] = []
                for call in calls:
                    tool_name = str(call.get("tool", "")).strip()
                    tool_args = call.get("args", {})
                    if not isinstance(tool_args, dict):
                        tool_args = {}

                    phase_task = _phase_task_name(tool_name)
                    await emit_step(
                        emit,
                        "software_steve",
                        phase_task,
                        "tool_call",
                        tool=tool_name,
                        tool_args={
                            k: (v if k not in {"content", "old_str", "new_str"} else f"<{len(str(v))} chars>")
                            for k, v in tool_args.items()
                        },
                        summary=tool_name,
                    )

                    # Pre-edit blind-overwrite check
                    pre_err: str | None = None
                    if tool_name in {"workspace_edit", "workspace_write"}:
                        pre_err = await interlock.check_pre_edit(
                            str(tool_args.get("path", "")), state, session_draft
                        )

                    if pre_err is not None:
                        raw_output = pre_err
                    else:
                        raw_output = await execute_tool(
                            tool_name, tool_args, allowed=allowed
                        )

                    truncated_output = truncate_head_tail(
                        raw_output,
                        head_chars=eff_spec.head_chars,
                        tail_chars=eff_spec.tail_chars,
                    )
                    execution = ToolExecution(
                        name=tool_name, args=tool_args, result=raw_output
                    )
                    trajectory.executions.append(execution)
                    formatted_results.append((tool_name, truncated_output))
                    state.total_tool_calls += 1

                    # Update deliverable & evidence tracking
                    if tool_name in _EVIDENCE_TOOLS:
                        state.evidence_calls += 1
                    if tool_name == "workspace_read" and not raw_output.startswith("Error:"):
                        try:
                            rel_read = session_draft.normalize_rel_path(
                                str(tool_args.get("path", ""))
                            )
                            state.files_read.add(rel_read)
                        except Exception:
                            pass
                    elif tool_name in {"workspace_edit", "workspace_write"} and not raw_output.startswith("Error:"):
                        state.edit_revision = session_draft.edit_revision
                        try:
                            rel_mod = session_draft.normalize_rel_path(
                                str(tool_args.get("path", ""))
                            )
                            state.files_read.add(rel_mod)
                            if rel_mod not in state.files_modified:
                                state.files_modified.append(rel_mod)
                        except Exception:
                            pass
                    elif tool_name == "workspace_verify":
                        v_report = await steve_verify.run_verification(
                            draft=session_draft,
                            target_path=str(tool_args.get("path", "")),
                            suite=str(tool_args.get("suite", "auto")),
                            check_placeholders=eff_spec.enable_placeholder_guard,
                        )
                        state.verified_revision = session_draft.edit_revision
                        state.last_verify_errors = [
                            err.format() for err in v_report.errors
                        ]
                        if record_telemetry:
                            sim_memory.record_verify_telemetry(
                                model_name, failed=not v_report.ok
                            )
                    elif tool_name in {"doctor_graph_validate", "guardian_partition_validate"}:
                        if "INVALID" not in raw_output and not raw_output.startswith("Error:"):
                            if len(session_draft.changed_files()) <= 1:
                                state.verified_revision = session_draft.edit_revision
                                state.last_verify_errors = []
                    elif tool_name == "workspace_diff" and not raw_output.startswith("Error:"):
                        state.diffed_revision = session_draft.edit_revision

                    await emit_step(
                        emit,
                        "software_steve",
                        phase_task,
                        "tool_result",
                        tool=tool_name,
                        summary=truncated_output[:500],
                    )

                messages.append(
                    {"role": "user", "content": loop_mod._format_tool_results(formatted_results)}
                )
            else:
                # Max rounds exhausted: request concise synthesis over gathered evidence
                final_text = await loop_mod.chat_completion(
                    messages, stream=False, profile=active_profile
                )
                final_text = loop_mod._strip_tool_calls(final_text)

            # Ensure final verification and unified diff are always computed when edits exist
            changed_this_session = session_draft.changed_files()
            validation_summary = "No files changed."
            unified_diff = ""
            if changed_this_session:
                v_final = await steve_verify.run_verification(
                    draft=session_draft,
                    check_placeholders=eff_spec.enable_placeholder_guard,
                )
                validation_summary = v_final.render()
                trajectory.verify_errors_remaining = [
                    err.format() for err in v_final.errors
                ]
                unified_diff = session_draft.compute_unified_diff()
                if state.diffed_revision < session_draft.edit_revision:
                    await emit_step(
                        emit,
                        "software_steve",
                        "steve.diff",
                        "completed",
                        summary=unified_diff[:500] or "Computed staged unified diff",
                    )

            if state.edit_revision == initial_edit_rev and trajectory.executions:
                ok, reason = zero_fabrication_ok(
                    final_text, [item.result for item in trajectory.executions]
                )
                if not ok:
                    trajectory.errors.append(reason)
                    final_text = (
                        "No data was returned by the tools, so there is nothing to report.\n\n"
                        + final_text
                    )

            trajectory.files_changed = changed_this_session
            trajectory.unified_diff = unified_diff
            trajectory.gate_triggers = list(state.gate_triggers)
            trajectory.elapsed_ms = int((time.perf_counter() - started) * 1000)

            from app.llm.client import get_active_turn_stats

            turn_stats = get_active_turn_stats()
            if turn_stats is not None:
                turn_stats.rounds = max(turn_stats.rounds, trajectory.rounds_used)
                turn_stats.tool_calls += len(trajectory.executions)
                turn_stats.ensure_fallback_from_text(final_text, model=model_name)

            report = build_steve_report(
                trajectory.executions,
                final_text,
                unified_diff=unified_diff,
                validation_result=validation_summary,
                verification_command=_verification_command_for_files(changed_this_session),
            )
            for path in changed_this_session:
                if path not in report.files_changed:
                    report.files_changed.append(path)
            report.harness_version = eff_spec.version
            report.gate_triggers = list(state.gate_triggers)
            report.quote_repairs = state.quote_repairs

            await emit_step(
                emit,
                "software_steve",
                "steve.complete",
                "completed",
                summary=(
                    f"Completed in {trajectory.rounds_used} round(s), "
                    f"{len(report.files_changed)} staged file(s)"
                ),
            )
            return final_text, report, trajectory

        except Exception as exc:
            logger.exception("Steve harness failed")
            trajectory.errors.append(str(exc))
            trajectory.elapsed_ms = int((time.perf_counter() - started) * 1000)
            await emit_step(
                emit, "software_steve", "steve.complete", "failed", summary=str(exc)
            )
            raise
