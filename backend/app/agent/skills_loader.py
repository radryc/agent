"""Dynamic SKILL.md loader, validator, hot-reloader, and agent-writable authoring."""

from __future__ import annotations

import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.config import get_runtime, runtime_bool

logger = logging.getLogger(__name__)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
VALID_MODES = ("inline", "subagent", "persona")

_FRONTMATTER_RE = re.compile(r"^\s*---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)


@dataclass
class SkillDefinition:
    name: str
    description: str
    mode: str = "inline"  # "inline" | "subagent" | "persona"
    llm_profile: str = ""
    model: str = ""
    temperature: float = 0.2
    max_rounds: int = 8
    tools: list[str] = field(default_factory=list)
    mutating: bool = False
    allow_spawn: bool = False
    body: str = ""
    raw: str = ""
    source_dir: str = ""
    file_path: str = ""
    readonly: bool = True

    def to_metadata_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "mode": self.mode,
            "llm_profile": self.llm_profile,
            "model": self.model,
            "temperature": self.temperature,
            "max_rounds": self.max_rounds,
            "tools": list(self.tools),
            "mutating": self.mutating,
            "allow_spawn": self.allow_spawn,
            "source_dir": self.source_dir,
            "readonly": self.readonly,
        }


_cache: dict[str, SkillDefinition] | None = None


def _writable_skills_root() -> Path:
    raw = str(get_runtime("assistant_writable_skills_dir") or "/data/skills").strip()
    return Path(raw).expanduser().resolve()


def _skills_search_dirs() -> list[Path]:
    raw = str(
        get_runtime("assistant_skills_dirs")
        or ".github/skills,/data/skills,~/.agents/skills"
    )
    dirs: list[Path] = []
    seen: set[Path] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        p = Path(cleaned).expanduser()
        if not p.is_absolute():
            # Resolve relative to repo root (two levels above backend/app/agent) or cwd
            repo_candidate = Path(__file__).resolve().parents[3] / cleaned
            p = repo_candidate if repo_candidate.exists() else (Path.cwd() / cleaned)
        resolved = p.resolve()
        if resolved not in seen:
            seen.add(resolved)
            dirs.append(resolved)
    # Always include writable dir last so user overrides win
    w_root = _writable_skills_root()
    if w_root not in seen:
        dirs.append(w_root)
    return dirs


def _llm_overrides() -> dict[str, dict]:
    raw = str(get_runtime("skill_llm_overrides_json") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k).strip().lower(): v for k, v in parsed.items() if isinstance(v, dict)}
    except json.JSONDecodeError:
        logger.warning("Invalid skill_llm_overrides_json")
    return {}


def parse_skill_markdown(
    raw_text: str,
    *,
    fallback_name: str = "",
    source_dir: str = "",
    file_path: str = "",
    readonly: bool = True,
) -> SkillDefinition:
    match = _FRONTMATTER_RE.match(raw_text or "")
    meta: dict = {}
    body = raw_text or ""
    if match:
        yaml_text, body = match.group(1), match.group(2)
        loaded = yaml.safe_load(yaml_text)
        if isinstance(loaded, dict):
            meta = loaded
    name = str(meta.get("name") or fallback_name or "").strip().lower()
    description = str(meta.get("description") or "").strip()
    mode = str(meta.get("mode") or "inline").strip().lower()
    if mode not in VALID_MODES:
        mode = "inline"
    llm_profile = str(meta.get("llm_profile") or "").strip()
    model = str(meta.get("model") or "").strip()
    try:
        temperature = float(meta.get("temperature", 0.2))
    except (TypeError, ValueError):
        temperature = 0.2
    try:
        max_rounds = max(1, min(int(meta.get("max_rounds", 8)), 30))
    except (TypeError, ValueError):
        max_rounds = 8
    raw_tools = meta.get("tools") or []
    tools_list = [str(t).strip() for t in raw_tools if str(t).strip()] if isinstance(raw_tools, list) else []
    mutating = bool(meta.get("mutating", False))
    allow_spawn = bool(meta.get("allow_spawn", False))

    # Apply runtime skill_llm_overrides_json precedence
    override = _llm_overrides().get(name)
    if override:
        if override.get("profile") or override.get("llm_profile"):
            llm_profile = str(override.get("profile") or override.get("llm_profile")).strip()
        if "model" in override and override.get("model") is not None:
            model = str(override.get("model")).strip()

    return SkillDefinition(
        name=name,
        description=description,
        mode=mode,
        llm_profile=llm_profile,
        model=model,
        temperature=temperature,
        max_rounds=max_rounds,
        tools=tools_list,
        mutating=mutating,
        allow_spawn=allow_spawn,
        body=body.strip(),
        raw=raw_text,
        source_dir=source_dir,
        file_path=file_path,
        readonly=readonly,
    )


def render_skill_markdown(
    *,
    name: str,
    description: str,
    body: str,
    mode: str = "subagent",
    llm_profile: str = "",
    model: str = "",
    temperature: float = 0.2,
    max_rounds: int = 8,
    tools: list[str] | None = None,
    mutating: bool = False,
    allow_spawn: bool = False,
) -> str:
    frontmatter: dict = {
        "name": name.strip().lower(),
        "description": description.strip(),
        "mode": mode.strip().lower() or "subagent",
    }
    if llm_profile:
        frontmatter["llm_profile"] = llm_profile.strip()
    if model:
        frontmatter["model"] = model.strip()
    frontmatter["temperature"] = float(temperature)
    frontmatter["max_rounds"] = int(max_rounds)
    if tools:
        frontmatter["tools"] = [str(t).strip() for t in tools if str(t).strip()]
    frontmatter["mutating"] = bool(mutating)
    frontmatter["allow_spawn"] = bool(allow_spawn)
    fm_yaml = yaml.safe_dump(frontmatter, sort_keys=False).strip()
    return f"---\n{fm_yaml}\n---\n\n{body.strip()}\n"


def validate_skill_draft(raw_text: str) -> dict:
    """Validate a SKILL.md draft and return {valid, errors, warnings, parsed}."""
    errors: list[str] = []
    warnings: list[str] = []

    match = _FRONTMATTER_RE.match(raw_text or "")
    if not match:
        errors.append("Missing YAML frontmatter delimited by '---' lines.")
        return {"valid": False, "errors": errors, "warnings": warnings, "parsed": None}

    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        errors.append(f"Invalid YAML frontmatter: {exc}")
        return {"valid": False, "errors": errors, "warnings": warnings, "parsed": None}

    if not isinstance(meta, dict):
        errors.append("YAML frontmatter must be a mapping.")
        return {"valid": False, "errors": errors, "warnings": warnings, "parsed": None}

    name = str(meta.get("name") or "").strip().lower()
    if not name or not SLUG_RE.match(name):
        errors.append("Invalid 'name': must match ^[a-z0-9][a-z0-9_-]{0,47}$.")

    description = str(meta.get("description") or "").strip()
    if not description:
        errors.append("Missing required 'description' field.")

    mode = str(meta.get("mode") or "inline").strip().lower()
    if mode not in VALID_MODES:
        errors.append(f"Invalid 'mode' ({mode!r}): must be one of {', '.join(VALID_MODES)}.")

    tools_list = meta.get("tools")
    if tools_list is not None:
        if not isinstance(tools_list, list):
            errors.append("'tools' must be a list of tool names.")
        else:
            from app.agent.tools import get_skill

            for t in tools_list:
                tname = str(t).strip()
                if tname and not tname.startswith("mcp__") and get_skill(tname) is None:
                    warnings.append(f"Unknown tool '{tname}' (not currently registered).")

    llm_profile = str(meta.get("llm_profile") or "").strip()
    if llm_profile:
        from app.llm.client import profile_config

        try:
            profile_config(llm_profile)
        except ValueError:
            warnings.append(f"LLM profile '{llm_profile}' is not currently configured.")

    if bool(meta.get("mutating", False)) and not tools_list:
        warnings.append("mutating=true is set without an explicit 'tools' allowlist.")

    body = match.group(2).strip()
    if not body:
        warnings.append("Skill markdown body is empty.")

    parsed = parse_skill_markdown(raw_text, readonly=False) if not errors else None
    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "parsed": parsed.to_metadata_dict() if parsed else None,
    }


def reload_skills() -> dict[str, SkillDefinition]:
    """Scan configured skill directories and rebuild the in-memory cache."""
    global _cache
    writable_root = _writable_skills_root()
    discovered: dict[str, SkillDefinition] = {}

    for directory in _skills_search_dirs():
        if not directory.is_dir():
            continue
        is_readonly = directory != writable_root
        for child in sorted(directory.iterdir()):
            if not child.is_dir():
                continue
            skill_file = child / "SKILL.md"
            if not skill_file.is_file():
                continue
            try:
                raw = skill_file.read_text(encoding="utf-8")
                skill_def = parse_skill_markdown(
                    raw,
                    fallback_name=child.name,
                    source_dir=str(directory),
                    file_path=str(skill_file),
                    readonly=is_readonly,
                )
                if skill_def.name:
                    discovered[skill_def.name] = skill_def
            except Exception as exc:
                logger.warning("Failed to load skill from %s: %s", skill_file, exc)

    _cache = discovered
    return discovered


def list_all_skills(*, refresh: bool = False) -> list[SkillDefinition]:
    global _cache
    if refresh or _cache is None:
        reload_skills()
    return list((_cache or {}).values())


def get_skill_def(name: str, *, refresh: bool = False) -> SkillDefinition | None:
    global _cache
    if refresh or _cache is None:
        reload_skills()
    return (_cache or {}).get(str(name or "").strip().lower())


def get_persona_skills() -> list[SkillDefinition]:
    return [s for s in list_all_skills() if s.mode == "persona"]


def get_subagent_skills() -> list[SkillDefinition]:
    return [s for s in list_all_skills() if s.mode == "subagent"]


def write_skill_file(
    name: str,
    raw_content: str,
) -> SkillDefinition:
    """Validate and write a SKILL.md into assistant_writable_skills_dir, then hot-reload."""
    slug = str(name or "").strip().lower()
    if not slug or not SLUG_RE.match(slug):
        raise ValueError(f"Invalid skill name '{name}': must match ^[a-z0-9][a-z0-9_-]{{0,47}}$")
    validation = validate_skill_draft(raw_content)
    if not validation["valid"]:
        raise ValueError("Invalid SKILL.md: " + "; ".join(validation["errors"]))

    root = _writable_skills_root()
    root.mkdir(parents=True, exist_ok=True)
    target_dir = (root / slug).resolve()
    if not target_dir.is_relative_to(root):
        raise ValueError("Path escapes assistant_writable_skills_dir")
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / "SKILL.md"
    target_file.write_text(raw_content, encoding="utf-8")

    reload_skills()
    loaded = get_skill_def(slug)
    if loaded is None:
        raise RuntimeError(f"Skill '{slug}' written but failed to reload")
    return loaded


def delete_skill_file(name: str) -> bool:
    """Delete a user-created skill from assistant_writable_skills_dir (refuses readonly)."""
    slug = str(name or "").strip().lower()
    if not slug or not SLUG_RE.match(slug):
        raise ValueError(f"Invalid skill name '{name}'")
    existing = get_skill_def(slug, refresh=True)
    if existing is None:
        return False
    if existing.readonly:
        raise PermissionError(f"Skill '{slug}' is read-only and cannot be deleted")
    root = _writable_skills_root()
    target_dir = (root / slug).resolve()
    if not target_dir.is_relative_to(root):
        raise ValueError("Path escapes assistant_writable_skills_dir")
    if target_dir.is_dir():
        shutil.rmtree(target_dir)
    reload_skills()
    return True


def format_skills_index_prompt() -> str:
    """Format compact <available_skills> index for assistant system prompt."""
    skills = list_all_skills()
    if not skills:
        return ""
    lines = ["## Available Skills (use skill_read(name) or spawn_subagent(type=name))"]
    for sk in skills[:30]:
        llm_tag = f" [llm={sk.llm_profile or 'default'}{('/' + sk.model) if sk.model else ''}]" if (sk.llm_profile or sk.model) else ""
        lines.append(f"- {sk.name} ({sk.mode}){llm_tag}: {sk.description}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


async def _tool_skill_list(_args: dict) -> str:
    skills = [s.to_metadata_dict() for s in list_all_skills(refresh=True)]
    return json.dumps({"count": len(skills), "skills": skills}, indent=2)


async def _tool_skill_read(args: dict) -> str:
    name = str(args.get("name", "") or "").strip().lower()
    if not name:
        return "Error: name is required"
    sk = get_skill_def(name, refresh=True)
    if sk is None:
        return f"Error: skill '{name}' not found"
    return sk.raw


async def _tool_skill_validate(args: dict) -> str:
    raw = str(args.get("content", "") or "")
    if not raw.strip():
        return "Error: content is required"
    return json.dumps(validate_skill_draft(raw), indent=2)


async def _tool_skill_write(args: dict) -> str:
    name = str(args.get("name", "") or "").strip().lower()
    raw = str(args.get("content", "") or "").strip()
    if not raw:
        description = str(args.get("description", "") or "").strip()
        body = str(args.get("body", "") or "").strip()
        if not name or not description or not body:
            return "Error: provide either raw 'content' or ('name', 'description', 'body')"
        tools_arg = args.get("tools")
        if isinstance(tools_arg, str):
            tools_list = [t.strip() for t in tools_arg.split(",") if t.strip()]
        elif isinstance(tools_arg, list):
            tools_list = [str(t).strip() for t in tools_arg if str(t).strip()]
        else:
            tools_list = []
        raw = render_skill_markdown(
            name=name,
            description=description,
            body=body,
            mode=str(args.get("mode", "subagent") or "subagent"),
            llm_profile=str(args.get("llm_profile", "") or ""),
            model=str(args.get("model", "") or ""),
            tools=tools_list,
            mutating=str(args.get("mutating", False)).strip().lower() in {"true", "1", "yes"},
            allow_spawn=str(args.get("allow_spawn", False)).strip().lower() in {"true", "1", "yes"},
        )
    elif not name:
        parsed = parse_skill_markdown(raw)
        name = parsed.name

    try:
        saved = write_skill_file(name, raw)
        return json.dumps({"saved": True, "skill": saved.to_metadata_dict()}, indent=2)
    except Exception as exc:
        return f"Error writing skill: {exc}"


async def _tool_skill_delete(args: dict) -> str:
    name = str(args.get("name", "") or "").strip().lower()
    if not name:
        return "Error: name is required"
    try:
        deleted = delete_skill_file(name)
        return json.dumps({"deleted": deleted, "name": name})
    except Exception as exc:
        return f"Error deleting skill: {exc}"


def register_skill_tools() -> None:
    from app.agent.tools import Skill, register

    register(Skill(
        name="skill_list",
        category="skills",
        description="List all available SKILL.md definitions (inline, subagent, and persona modes).",
        parameters={},
        status_prefix="Listing skills",
        handler=_tool_skill_list,
    ))
    register(Skill(
        name="skill_read",
        category="skills",
        description="Read the full instructions of a skill by name.",
        parameters={"name": "Skill name slug"},
        status_prefix="Reading skill",
        handler=_tool_skill_read,
    ))
    register(Skill(
        name="skill_validate",
        category="skills",
        description="Validate a SKILL.md draft (YAML frontmatter, slug, mode, tools, and LLM profile).",
        parameters={"content": "Raw SKILL.md content to validate"},
        status_prefix="Validating skill",
        handler=_tool_skill_validate,
    ))
    register(Skill(
        name="skill_write",
        category="skills",
        description="Create or update a SKILL.md file in the writable skills directory and hot-reload it.",
        parameters={
            "name": "Skill slug (lowercase a-z, 0-9, -, _)",
            "description": "Short description of when to use the skill",
            "body": "Markdown instructions body",
            "mode": "inline, subagent (default), or persona",
            "llm_profile": "Optional LLM profile (e.g. provider:claude, fallback, local)",
            "model": "Optional model override on the chosen profile",
            "tools": "Optional comma-separated list of allowed tool names",
            "mutating": "true or false (default false)",
            "allow_spawn": "true to allow this subagent to spawn child subagents (default false)",
            "content": "Optional raw SKILL.md content instead of structured fields",
            "confirm": "Must be true unless assistant_auto_approve_skill_write is enabled",
        },
        status_prefix="Writing skill",
        mutating=True,
        auto_confirm_key="assistant_auto_approve_skill_write",
        handler=_tool_skill_write,
    ))
    register(Skill(
        name="skill_delete",
        category="skills",
        description="Delete a user-created SKILL.md from the writable skills directory.",
        parameters={"name": "Skill slug to delete", "confirm": "Must be true to delete"},
        status_prefix="Deleting skill",
        mutating=True,
        handler=_tool_skill_delete,
    ))
