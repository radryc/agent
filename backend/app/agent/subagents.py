"""Dynamic subagent orchestrator with session rosters and per-agent LLM routing."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select

from app.agent import session as session_mgr
from app.agent.session import SessionSubagentRow
from app.agent.skills_loader import (
    SLUG_RE,
    get_skill_def,
    render_skill_markdown,
    write_skill_file,
)
from app.agent.turn_context import TurnContext, bind_turn_context, get_turn_context
from app.config import get_runtime
from app.llm.client import available_profiles, default_profile

logger = logging.getLogger(__name__)

_SPAWN_TOOLS = {"spawn_subagent", "spawn_subagents", "define_subagent"}


@dataclass
class SubagentSpec:
    name: str
    description: str = ""
    system_prompt: str = "You are a focused subagent. Complete the assigned task concisely and accurately."
    llm_profile: str = ""
    model: str = ""
    tools: list[str] = field(default_factory=list)
    mutating: bool = False
    allow_spawn: bool = False
    max_rounds: int = 8


# ---------------------------------------------------------------------------
# Session roster persistence
# ---------------------------------------------------------------------------


def _db_ready() -> bool:
    return session_mgr._session_factory is not None


async def save_session_subagent(session_id: str, spec: SubagentSpec) -> dict:
    if not _db_ready():
        raise RuntimeError("Database is not initialized")
    now = datetime.utcnow()
    async with session_mgr._get_session() as db:
        existing = (
            await db.execute(
                select(SessionSubagentRow).where(
                    SessionSubagentRow.session_id == session_id,
                    SessionSubagentRow.name == spec.name,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.description = spec.description
            existing.system_prompt = spec.system_prompt
            existing.llm_profile = spec.llm_profile
            existing.model = spec.model
            existing.tools_json = json.dumps(spec.tools)
            existing.mutating = 1 if spec.mutating else 0
            existing.allow_spawn = 1 if spec.allow_spawn else 0
            existing.max_rounds = spec.max_rounds
            existing.updated_at = now
            await db.commit()
            row_id = existing.id
        else:
            row_id = str(uuid.uuid4())
            db.add(
                SessionSubagentRow(
                    id=row_id,
                    session_id=session_id,
                    name=spec.name,
                    description=spec.description,
                    system_prompt=spec.system_prompt,
                    llm_profile=spec.llm_profile,
                    model=spec.model,
                    tools_json=json.dumps(spec.tools),
                    mutating=1 if spec.mutating else 0,
                    allow_spawn=1 if spec.allow_spawn else 0,
                    max_rounds=spec.max_rounds,
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
    return {
        "id": row_id,
        "session_id": session_id,
        "name": spec.name,
        "llm_profile": spec.llm_profile,
        "model": spec.model,
        "tools": spec.tools,
        "mutating": spec.mutating,
        "allow_spawn": spec.allow_spawn,
        "max_rounds": spec.max_rounds,
    }


async def get_session_subagent(session_id: str, name: str) -> SubagentSpec | None:
    if not session_id or not _db_ready():
        return None
    async with session_mgr._get_session() as db:
        row = (
            await db.execute(
                select(SessionSubagentRow).where(
                    SessionSubagentRow.session_id == session_id,
                    SessionSubagentRow.name == name.strip().lower(),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        try:
            tools_list = json.loads(row.tools_json or "[]")
        except json.JSONDecodeError:
            tools_list = []
        return SubagentSpec(
            name=row.name,
            description=row.description or "",
            system_prompt=row.system_prompt or "",
            llm_profile=row.llm_profile or "",
            model=row.model or "",
            tools=[str(t) for t in tools_list if str(t).strip()],
            mutating=bool(row.mutating),
            allow_spawn=bool(row.allow_spawn),
            max_rounds=int(row.max_rounds or 8),
        )


async def list_session_subagents(session_id: str) -> list[SubagentSpec]:
    if not session_id or not _db_ready():
        return []
    async with session_mgr._get_session() as db:
        rows = (
            await db.execute(
                select(SessionSubagentRow).where(SessionSubagentRow.session_id == session_id)
            )
        ).scalars().all()
        out: list[SubagentSpec] = []
        for row in rows:
            try:
                tools_list = json.loads(row.tools_json or "[]")
            except json.JSONDecodeError:
                tools_list = []
            out.append(
                SubagentSpec(
                    name=row.name,
                    description=row.description or "",
                    system_prompt=row.system_prompt or "",
                    llm_profile=row.llm_profile or "",
                    model=row.model or "",
                    tools=[str(t) for t in tools_list if str(t).strip()],
                    mutating=bool(row.mutating),
                    allow_spawn=bool(row.allow_spawn),
                    max_rounds=int(row.max_rounds or 8),
                )
            )
        return out


# ---------------------------------------------------------------------------
# Subagent execution with confinement & CrewTimeline events
# ---------------------------------------------------------------------------


def _compute_effective_tools(
    requested_tools: list[str] | None,
    *,
    parent_allowed: set[str] | None,
    mutating: bool,
    allow_spawn: bool,
    next_depth: int,
    max_depth: int,
) -> set[str]:
    from app.agent.tools import get_skill, skill_list

    if requested_tools:
        candidate = {str(t).strip() for t in requested_tools if str(t).strip()}
    elif parent_allowed is not None:
        candidate = set(parent_allowed)
    else:
        candidate = {s.name for s in skill_list()}

    # Privilege confinement: never exceed parent's allowlist
    if parent_allowed is not None:
        candidate &= parent_allowed

    # Strip mutating tools when mutating=False
    if not mutating:
        filtered: set[str] = set()
        for name in candidate:
            sk = get_skill(name)
            if sk is not None and not sk.mutating and name != "shell_exec":
                filtered.add(name)
        candidate = filtered

    # Enforce recursion depth bound
    if not allow_spawn or next_depth >= max_depth:
        candidate -= _SPAWN_TOOLS
    else:
        # Ensure coordinator subagent can spawn if parent had spawn tools
        if parent_allowed is None or "spawn_subagent" in parent_allowed:
            candidate.add("spawn_subagent")
        if parent_allowed is None or "spawn_subagents" in parent_allowed:
            candidate.add("spawn_subagents")

    return candidate


async def run_subagent(
    *,
    task: str,
    agent_type: str = "general",
    llm_profile: str = "",
    model: str = "",
    tools: list[str] | None = None,
    context: str = "",
    max_rounds: int | None = None,
    mutating_override: bool | None = None,
) -> dict:
    from app.agent import loop as loop_mod
    from app.agent.specialists import emit_step
    from app.agent.tools import build_tool_instructions

    parent_ctx = get_turn_context()
    current_depth = parent_ctx.subagent_depth if parent_ctx else 0
    max_depth = max(1, int(get_runtime("subagent_max_depth") or 2))
    if current_depth >= max_depth:
        return {
            "agent_id": agent_type,
            "error": f"Maximum subagent depth ({max_depth}) reached; cannot spawn further subagents.",
        }

    session_id = parent_ctx.session_id if parent_ctx else ""
    emit = parent_ctx.emit if parent_ctx else None

    # Resolve spec: session roster -> SKILL.md -> built-in general
    spec: SubagentSpec | None = None
    type_key = str(agent_type or "general").strip().lower()
    if type_key != "general":
        spec = await get_session_subagent(session_id, type_key)
        if spec is None:
            sk_def = get_skill_def(type_key)
            if sk_def is not None:
                spec = SubagentSpec(
                    name=sk_def.name,
                    description=sk_def.description,
                    system_prompt=sk_def.body or f"You are {sk_def.name}: {sk_def.description}",
                    llm_profile=sk_def.llm_profile,
                    model=sk_def.model,
                    tools=list(sk_def.tools),
                    mutating=sk_def.mutating,
                    allow_spawn=sk_def.allow_spawn,
                    max_rounds=sk_def.max_rounds,
                )
    if spec is None:
        spec = SubagentSpec(name=type_key or "general")

    resolved_profile = (
        str(llm_profile or "").strip()
        or spec.llm_profile
        or (parent_ctx.profile if parent_ctx else default_profile())
    )
    resolved_model = str(model or "").strip() or spec.model
    resolved_rounds = max(1, min(int(max_rounds or spec.max_rounds or 8), 20))
    resolved_mutating = spec.mutating if mutating_override is None else bool(mutating_override)
    requested_tools = tools if tools is not None else (spec.tools or None)

    next_depth = current_depth + 1
    effective_tools = _compute_effective_tools(
        requested_tools,
        parent_allowed=parent_ctx.allowed_tools if parent_ctx else None,
        mutating=resolved_mutating,
        allow_spawn=spec.allow_spawn,
        next_depth=next_depth,
        max_depth=max_depth,
    )

    timeout_s = max(5, int(get_runtime("subagent_timeout_seconds") or 120))
    agent_id = spec.name
    await emit_step(emit, agent_id, task[:120], "started", summary=f"profile={resolved_profile}")

    sys_prompt = spec.system_prompt + build_tool_instructions(effective_tools, persona_id="assistant")
    if context.strip():
        sys_prompt += f"\n\n## Context from parent agent\n{context.strip()}"

    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": task},
    ]

    child_ctx = TurnContext(
        session_id=session_id,
        persona_id=agent_id,
        profile=resolved_profile,
        emit=emit,
        allowed_tools=effective_tools,
        subagent_depth=next_depth,
    )

    try:
        with bind_turn_context(child_ctx):
            result_text = await asyncio.wait_for(
                loop_mod._run_tool_loop(
                    messages,
                    profile=resolved_profile,
                    allowed=effective_tools,
                    require_tools=False,
                    metric_value=False,
                    max_rounds=resolved_rounds,
                    model_override=resolved_model or None,
                ),
                timeout=float(timeout_s),
            )
        await emit_step(emit, agent_id, task[:120], "completed", summary=result_text[:300])
        return {
            "agent_id": agent_id,
            "profile": resolved_profile,
            "model": resolved_model,
            "summary": result_text,
            "allowed_tools": sorted(effective_tools),
            "errors": [],
        }
    except asyncio.TimeoutError:
        err = f"Subagent '{agent_id}' timed out after {timeout_s}s"
        await emit_step(emit, agent_id, task[:120], "failed", summary=err)
        return {"agent_id": agent_id, "profile": resolved_profile, "model": resolved_model, "summary": "", "errors": [err]}
    except Exception as exc:
        err = f"Subagent '{agent_id}' failed: {exc}"
        logger.warning("%s", err)
        await emit_step(emit, agent_id, task[:120], "failed", summary=err)
        return {"agent_id": agent_id, "profile": resolved_profile, "model": resolved_model, "summary": "", "errors": [err]}


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


def _parse_tools_arg(raw) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        return [str(t).strip() for t in raw if str(t).strip()]
    if isinstance(raw, str):
        items = [t.strip() for t in raw.split(",") if t.strip()]
        return items or None
    return None


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


async def _tool_list_llm_profiles(_args: dict) -> str:
    return json.dumps({"profiles": available_profiles()}, indent=2)


async def _tool_define_subagent(args: dict) -> str:
    name = str(args.get("name", "") or "").strip().lower()
    if not name or not SLUG_RE.match(name):
        return "Error: invalid subagent name (must match ^[a-z0-9][a-z0-9_-]{0,47}$)"
    description = str(args.get("description", "") or "").strip()
    system_prompt = str(args.get("system_prompt", "") or "").strip()
    if not system_prompt:
        return "Error: system_prompt is required"

    tools_list = _parse_tools_arg(args.get("tools")) or []
    llm_profile = str(args.get("llm_profile", "") or "").strip()
    model = str(args.get("model", "") or "").strip()
    mutating = _as_bool(args.get("mutating"), False)
    allow_spawn = _as_bool(args.get("allow_spawn"), False)
    persist = _as_bool(args.get("persist"), False)
    try:
        max_rounds = max(1, min(int(args.get("max_rounds", 8) or 8), 20))
    except (TypeError, ValueError):
        max_rounds = 8

    spec = SubagentSpec(
        name=name,
        description=description or f"Custom subagent {name}",
        system_prompt=system_prompt,
        llm_profile=llm_profile,
        model=model,
        tools=tools_list,
        mutating=mutating,
        allow_spawn=allow_spawn,
        max_rounds=max_rounds,
    )

    ctx = get_turn_context()
    session_id = ctx.session_id if ctx else ""
    saved_session: dict | None = None
    if session_id and _db_ready():
        saved_session = await save_session_subagent(session_id, spec)

    persisted_skill: dict | None = None
    if persist:
        raw = render_skill_markdown(
            name=spec.name,
            description=spec.description,
            body=spec.system_prompt,
            mode="subagent",
            llm_profile=spec.llm_profile,
            model=spec.model,
            max_rounds=spec.max_rounds,
            tools=spec.tools,
            mutating=spec.mutating,
            allow_spawn=spec.allow_spawn,
        )
        skill_def = write_skill_file(spec.name, raw)
        persisted_skill = skill_def.to_metadata_dict()

    return json.dumps(
        {
            "defined": True,
            "name": spec.name,
            "session_roster": saved_session,
            "persisted_skill": persisted_skill,
        },
        indent=2,
    )


async def _tool_spawn_subagent(args: dict) -> str:
    task = str(args.get("task", "") or "").strip()
    if not task:
        return "Error: task is required"
    res = await run_subagent(
        task=task,
        agent_type=str(args.get("type", "general") or "general"),
        llm_profile=str(args.get("llm_profile", "") or ""),
        model=str(args.get("model", "") or ""),
        tools=_parse_tools_arg(args.get("tools")),
        context=str(args.get("context", "") or ""),
        max_rounds=int(args["max_rounds"]) if args.get("max_rounds") else None,
    )
    return json.dumps(res, indent=2)


async def _tool_spawn_subagents(args: dict) -> str:
    raw_tasks = args.get("tasks")
    if isinstance(raw_tasks, str):
        try:
            raw_tasks = json.loads(raw_tasks)
        except json.JSONDecodeError:
            return "Error: tasks must be a JSON list of task objects"
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return "Error: tasks must be a non-empty list"

    max_parallel = max(1, int(get_runtime("subagent_max_parallel") or 4))
    batch = raw_tasks[:max_parallel]

    async def _one(item: dict) -> dict:
        if not isinstance(item, dict) or not str(item.get("task", "")).strip():
            return {"agent_id": "invalid", "errors": ["Missing task"]}
        return await run_subagent(
            task=str(item["task"]).strip(),
            agent_type=str(item.get("type", "general") or "general"),
            llm_profile=str(item.get("llm_profile", "") or ""),
            model=str(item.get("model", "") or ""),
            tools=_parse_tools_arg(item.get("tools")),
            context=str(item.get("context", "") or ""),
            max_rounds=int(item["max_rounds"]) if item.get("max_rounds") else None,
        )

    results = await asyncio.gather(*(_one(item) for item in batch))
    return json.dumps({"count": len(results), "results": list(results)}, indent=2)


def register_subagent_tools() -> None:
    from app.agent.tools import Skill, register

    register(Skill(
        name="list_llm_profiles",
        category="subagents",
        description="List all configured LLM profiles (local, fallback, provider:<name>) so you can assign models to subagents.",
        parameters={},
        status_prefix="Listing LLM profiles",
        handler=_tool_list_llm_profiles,
    ))
    register(Skill(
        name="define_subagent",
        category="subagents",
        description="Define a named subagent for the current session (e.g. lead, developer, reviewer) and optionally persist it as a reusable SKILL.md.",
        parameters={
            "name": "Subagent slug (e.g. lead, developer, reviewer)",
            "description": "Short role description",
            "system_prompt": "Instructions for this subagent",
            "tools": "Comma-separated list of allowed tools",
            "llm_profile": "Optional LLM profile (e.g. provider:claude, provider:deepseek, local)",
            "model": "Optional model override on the chosen profile",
            "max_rounds": "Max tool rounds (default 8)",
            "mutating": "true or false (default false)",
            "allow_spawn": "true if this subagent can spawn child subagents (default false)",
            "persist": "true to also save as a reusable SKILL.md (default false)",
        },
        status_prefix="Defining subagent",
        handler=_tool_define_subagent,
    ))
    register(Skill(
        name="spawn_subagent",
        category="subagents",
        description="Run a focused subagent (from session roster, SKILL.md, or general) on a specific task and LLM profile.",
        parameters={
            "task": "Clear task description for the subagent",
            "type": "Subagent name/type (default 'general')",
            "llm_profile": "Optional LLM profile override",
            "model": "Optional model override",
            "tools": "Optional comma-separated tool allowlist",
            "context": "Optional background context to pass to the subagent",
            "max_rounds": "Optional max tool rounds",
        },
        status_prefix="Running subagent",
        handler=_tool_spawn_subagent,
    ))
    register(Skill(
        name="spawn_subagents",
        category="subagents",
        description="Run multiple subagent tasks in parallel (up to subagent_max_parallel) and return all results.",
        parameters={
            "tasks": "JSON list of {task, type?, llm_profile?, model?, tools?, context?} objects",
        },
        status_prefix="Running parallel subagents",
        handler=_tool_spawn_subagents,
    ))
