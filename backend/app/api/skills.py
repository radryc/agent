"""REST API for the Skill Builder side tool (CRUD, validation, AI generation, test sandbox)."""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.agent.skills_loader import (
    delete_skill_file,
    get_skill_def,
    list_all_skills,
    reload_skills,
    render_skill_markdown,
    validate_skill_draft,
    write_skill_file,
)
from app.agent.subagents import run_subagent
from app.agent.tools import skill_list as list_registered_tools
from app.auth.api_auth import require_admin_auth, require_api_auth
from app.llm.client import available_profiles, chat_completion, default_profile

logger = logging.getLogger(__name__)
router = APIRouter(tags=["skills"], dependencies=[Depends(require_api_auth)])

_FENCE_RE = re.compile(r"^```(?:markdown|md|yaml)?\s*\n(.*?)\n```\s*$", re.DOTALL)


class SkillValidateRequest(BaseModel):
    content: str


class SkillWriteRequest(BaseModel):
    content: str


class SkillGenerateRequest(BaseModel):
    goal: str
    mode: str = "subagent"
    llm_profile: str = ""
    model: str = ""
    include_tools: list[str] | None = None


class SkillTestRequest(BaseModel):
    prompt: str
    llm_profile: str = ""
    model: str = ""
    max_rounds: int = 4


@router.get("/api/skills")
async def api_list_skills():
    skills = [s.to_metadata_dict() for s in list_all_skills(refresh=True)]
    return {"skills": skills}


@router.get("/api/skills/catalog/tools")
async def api_skill_tool_catalog():
    """Return all registered tools grouped by category for the Skill Builder Tool Picker."""
    grouped: dict[str, list[dict]] = {}
    for sk in list_registered_tools():
        grouped.setdefault(sk.category, []).append({
            "name": sk.name,
            "description": sk.description,
            "mutating": sk.mutating,
        })
    return {"categories": grouped}


@router.get("/api/skills/{name}")
async def api_get_skill(name: str):
    sk = get_skill_def(name, refresh=True)
    if sk is None:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    return {
        **sk.to_metadata_dict(),
        "body": sk.body,
        "raw": sk.raw,
    }


@router.post("/api/skills/validate")
async def api_validate_skill(req: SkillValidateRequest):
    return validate_skill_draft(req.content)


@router.post("/api/skills/generate")
async def api_generate_skill(req: SkillGenerateRequest):
    goal = req.goal.strip()
    if not goal:
        raise HTTPException(status_code=422, detail="goal is required")

    tool_names = [t.name for t in list_registered_tools()]
    profiles = [p["id"] for p in available_profiles()]
    prompt = (
        "Generate a valid SKILL.md file with YAML frontmatter delimited by --- lines.\n"
        "Frontmatter fields: name (lowercase slug), description, mode (inline|subagent|persona), "
        "llm_profile (optional), model (optional), temperature, max_rounds, tools (list of valid tool names), "
        "mutating (boolean), allow_spawn (boolean).\n"
        f"Requested mode: {req.mode}\n"
        f"Requested llm_profile: {req.llm_profile or '(leave empty to inherit)'}\n"
        f"Requested model: {req.model or '(leave empty)'}\n"
        f"Available LLM profiles: {', '.join(profiles)}\n"
        f"Available tools: {', '.join(tool_names[:60])}\n"
        f"Preferred tools: {', '.join(req.include_tools or [])}\n\n"
        f"User goal: {goal}\n\n"
        "Return ONLY the raw SKILL.md content (starting with ---), with no surrounding commentary."
    )
    try:
        raw = str(
            await chat_completion(
                [
                    {"role": "system", "content": "You are an expert SKILL.md author. Output only valid SKILL.md."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                max_tokens=1500,
                stream=False,
                profile=default_profile(),
            )
        ).strip()
        fence = _FENCE_RE.match(raw)
        if fence:
            raw = fence.group(1).strip()
    except Exception as exc:
        logger.warning("AI skill generation failed, returning starter template: %s", exc)
        slug = re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:32] or "custom-skill"
        raw = render_skill_markdown(
            name=slug,
            description=goal[:160],
            body=f"# {slug}\n\nFollow these steps to accomplish: {goal}\n",
            mode=req.mode,
            llm_profile=req.llm_profile,
            model=req.model,
            tools=req.include_tools or ["web_search", "web_fetch"],
        )

    validation = validate_skill_draft(raw)
    return {"content": raw, "validation": validation}


@router.put("/api/skills/{name}", dependencies=[Depends(require_admin_auth)])
async def api_put_skill(name: str, req: SkillWriteRequest):
    existing = get_skill_def(name, refresh=True)
    if existing is not None and existing.readonly:
        raise HTTPException(
            status_code=403,
            detail=f"Skill '{name}' is read-only ({existing.source_dir}); save under a new name instead.",
        )
    try:
        saved = write_skill_file(name, req.content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {**saved.to_metadata_dict(), "body": saved.body, "raw": saved.raw}


@router.delete("/api/skills/{name}", dependencies=[Depends(require_admin_auth)])
async def api_delete_skill(name: str):
    try:
        deleted = delete_skill_file(name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    return {"deleted": True, "name": name}


@router.post("/api/skills/{name}/test")
async def api_test_skill(name: str, req: SkillTestRequest):
    sk = get_skill_def(name, refresh=True)
    if sk is None:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    if not req.prompt.strip():
        raise HTTPException(status_code=422, detail="prompt is required")
    result = await run_subagent(
        task=req.prompt.strip(),
        agent_type=sk.name,
        llm_profile=req.llm_profile or sk.llm_profile,
        model=req.model or sk.model,
        max_rounds=max(1, min(req.max_rounds, 8)),
        mutating_override=False,  # Dry-run safety: never mutate during sandbox test
    )
    return result


@router.post("/api/agent/skills/reload", dependencies=[Depends(require_admin_auth)])
async def api_reload_skills():
    loaded = reload_skills()
    return {"count": len(loaded), "skills": [s.to_metadata_dict() for s in loaded.values()]}
