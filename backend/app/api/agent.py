from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request

from app.agent.opencode import is_opencode_available, list_opencode_models, list_opencode_providers
from app.agent.personas import default_persona_id, list_personas, resolve_engine
from app.agent import sim_memory
from app.agent import steve_harness
from app.agent.workspace import workspace_snapshot
from app.llm.client import (
    available_profiles,
    default_profile,
    fallback_ready,
    hybrid_enabled,
    list_models as list_llm_models,
    llm_mode,
    profile_config,
)
from app.llm.presets import LLM_MODEL_PRESETS
from app.config import get_runtime, runtime_bool, settings
from app.auth.api_auth import require_admin_auth, require_api_auth, resolve_request_principal
from app.terminal.policy import resolve_sandbox_endpoint, resolve_terminal_policy

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_api_auth)])


@router.get("/api/agent/status")
async def agent_status(request: Request):
    """Return available personas, their engines, and workspace state."""
    opencode_ok = await is_opencode_available()
    principal = await resolve_request_principal(request)
    terminal_policy = await resolve_terminal_policy(principal)
    sandbox_endpoint = resolve_sandbox_endpoint(
        terminal_policy.workspace_mode if terminal_policy.allowed else "rw"
    ) or resolve_sandbox_endpoint("ro")
    sandbox_configured = bool(sandbox_endpoint)
    sandboxed = sandbox_configured or bool(settings.agent_terminal_require_sandbox)

    personas = []
    for persona in list_personas():
        engine = await resolve_engine(persona.id)
        personas.append({
            "id": persona.id,
            "name": persona.name,
            "role": persona.role,
            "summary": persona.summary,
            "avatar": persona.avatar,
            "accent": persona.accent,
            "engine": {
                "id": engine.id,
                "label": engine.label,
                "available": engine.available,
                "detail": engine.detail,
            },
        })

    return {
        "default_persona": default_persona_id(),
        "personas": personas,
        "workspace": workspace_snapshot(),
        "terminal": terminal_policy.to_status_dict(
            sandbox_configured=sandbox_configured,
            sandboxed=sandboxed,
        ),
        "llm_mode": llm_mode(),
        "llm_profile": default_profile(),
        "auto_switch_enabled": runtime_bool("auto_switch_enabled", default=True),
        "auto_push_enabled": runtime_bool("auto_push_enabled", default=False),
        "agent_flow_enabled": runtime_bool("agent_flow_enabled", default=True),
        "public_urls": {
            "doctor": str(get_runtime("doctor_public_url") or ""),
            "guardian": str(get_runtime("guardian_public_url") or ""),
        },
        # Legacy shape (kept for older clients)
        "agents": [
            {
                "id": "local",
                "name": "Local Agent",
                "description": "Gemma 4 via llama.cpp",
                "available": True,
                "default": True,
            },
            {
                "id": "opencode",
                "name": "OpenCode",
                "description": "OpenCode SDK agent via OpenCode server API",
                "available": opencode_ok,
                "default": False,
            },
        ],
        "active": "local",
    }


@router.get("/api/agent/models")
async def agent_models():
    """Return discoverable models from the active LLM and OpenCode server."""
    mode = llm_mode()
    active = default_profile()
    try:
        active_config = profile_config(active)
    except ValueError:
        active_config = {
            "base_url": str(get_runtime("llm_base_url") or ""),
            "model": str(get_runtime("llm_model") or "gemma-4-E4B-it"),
        }
    result: dict = {
        "mode": mode,
        "default_profile": active,
        # "local" is the legacy key; it describes the profile turns actually use.
        "local": {
            "provider": "openai-compatible",
            "base_url": active_config.get("base_url") or "",
            "current_model": active_config.get("model") or "",
            "profile": active,
            "models": [],
            "presets": [dict(p) for p in LLM_MODEL_PRESETS],
            "grammar_enabled": runtime_bool("llm_grammar_enabled", default=True),
        },
        "profiles": available_profiles(),
        "hybrid": {
            "enabled": hybrid_enabled(),
            "fallback_ready": fallback_ready(),
            "after_rounds": get_runtime("llm_hybrid_after_rounds"),
        },
        "opencode": {
            "provider": str(get_runtime("opencode_provider_id") or "anthropic"),
            "server_url": str(get_runtime("opencode_server_url") or ""),
            "current_model": str(get_runtime("opencode_model") or ""),
            "models": [],
            "providers": [],
        },
        "known_providers": [
            {"id": "anthropic", "name": "Anthropic"},
            {"id": "openai", "name": "OpenAI"},
            {"id": "google-vertex", "name": "Google Vertex AI"},
            {"id": "amazon-bedrock", "name": "Amazon Bedrock"},
            {"id": "openrouter", "name": "OpenRouter"},
            {"id": "groq", "name": "Groq"},
            {"id": "deepseek", "name": "DeepSeek"},
            {"id": "github-copilot", "name": "GitHub Copilot"},
            {"id": "ollama", "name": "Ollama (local)"},
            {"id": "lmstudio", "name": "LM Studio (local)"},
            {"id": "openai-compatible", "name": "OpenAI-compatible API"},
            {"id": "opencode-go", "name": "OpenCode Go"},
        ],
    }

    llm_models = await list_llm_models(active)
    if llm_models:
        result["local"]["models"] = [
            {"id": m.get("id", ""), "name": m.get("id", "")}
            for m in llm_models
        ]

    opencode_ok = await is_opencode_available()
    if opencode_ok:
        oc_models = await list_opencode_models()
        result["opencode"]["models"] = oc_models
        oc_providers = await list_opencode_providers()
        result["opencode"]["providers"] = oc_providers

    return result


@router.get("/api/agent/steve/harness")
async def get_steve_harness_status():
    """Return Software Steve's active HarnessSpec, SIM record summary, and runtime counters."""
    spec = steve_harness.load_harness_spec()
    record = sim_memory.load_sim_record()
    return {
        "harness": spec.model_dump(),
        "sim": sim_memory.sim_summary(record),
        "runtime_telemetry": sim_memory.get_runtime_telemetry_snapshot(),
    }


@router.post(
    "/api/agent/steve/harness/reset",
    dependencies=[Depends(require_admin_auth)],
)
async def reset_steve_harness():
    """Reset HarnessSpec to seed-v1 while preserving SIM improvement history (§F.6)."""
    spec = steve_harness.reset_harness_spec_to_seed()
    record = sim_memory.load_sim_record()
    return {
        "ok": True,
        "harness": spec.model_dump(),
        "sim": sim_memory.sim_summary(record),
    }
