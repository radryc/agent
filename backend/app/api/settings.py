from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.agent.personas import get_persona
from app.agent.workspace import workspace_snapshot
from app.auth.api_auth import require_admin_auth, require_api_auth
from app.config import get_all_runtime_settings, get_runtime, save_runtime_settings
from app.llm.client import LLM_MODES, default_profile, llm_mode

router = APIRouter(tags=["settings"], dependencies=[Depends(require_api_auth)])


class SettingsPayload(BaseModel):
    system_prompt: str | None = None
    llm_mode: str | None = None
    llm_model: str | None = None
    gemini_api_key: str | None = None
    llm_providers_json: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_grammar_enabled: bool | None = None
    llm_tool_grammar: str | None = None
    llm_request_extra: str | None = None
    llm_hybrid_enabled: bool | None = None
    llm_hybrid_after_rounds: int | None = None
    llm_max_tool_rounds: int | None = None
    llm_fallback_base_url: str | None = None
    llm_fallback_model: str | None = None
    llm_fallback_api_key: str | None = None
    llm_fallback_provider: str | None = None
    gemini_image_model: str | None = None
    gemini_image_aspect_ratio: str | None = None
    gemini_image_count: int | None = None
    agent_oidc_issuer: str | None = None
    agent_oidc_token_url: str | None = None
    agent_oidc_device_authorization_url: str | None = None
    agent_oidc_authorization_url: str | None = None
    agent_oidc_redirect_url: str | None = None
    agent_oidc_client_id: str | None = None
    agent_oidc_client_secret: str | None = None
    agent_oidc_audience: str | None = None
    agent_oidc_scope: str | None = None
    agent_oidc_token: str | None = None
    agent_oidc_public_base_url: str | None = None
    opencode_api_key: str | None = None
    opencode_server_url: str | None = None
    opencode_model: str | None = None
    opencode_provider_id: str | None = None
    opencode_system_prompt: str | None = None
    steve_engine: str | None = None
    steve_llm_base_url: str | None = None
    steve_llm_model: str | None = None
    steve_llm_api_key: str | None = None
    steve_system_prompt: str | None = None
    steve_harness_enabled: bool | None = None
    steve_max_rounds: int | None = None
    steve_interlock_enabled: bool | None = None
    steve_verify_exec_enabled: bool | None = None
    steve_harness_path: str | None = None
    steve_sim_path: str | None = None
    default_persona: str | None = None
    assistant_engine: str | None = None
    assistant_system_prompt: str | None = None
    assistant_max_rounds: int | None = None
    assistant_workdir: str | None = None
    assistant_auto_approve_readonly_shell: bool | None = None
    assistant_include_strata_tools: bool | None = None
    assistant_browser_enabled: bool | None = None
    assistant_auto_approve_skill_write: bool | None = None
    assistant_skills_dirs: str | None = None
    assistant_writable_skills_dir: str | None = None
    web_search_provider: str | None = None
    tavily_api_key: str | None = None
    brave_search_api_key: str | None = None
    searxng_base_url: str | None = None
    web_reader_prefix: str | None = None
    skill_llm_overrides_json: str | None = None
    subagent_max_depth: int | None = None
    subagent_max_parallel: int | None = None
    subagent_timeout_seconds: int | None = None
    subagent_max_tokens: int | None = None
    mcp_servers_json: str | None = None
    auto_switch_enabled: bool | None = None
    auto_push_enabled: bool | None = None
    agent_flow_enabled: bool | None = None
    triage_lookback_minutes: int | None = None
    triage_preroll_minutes: int | None = None
    triage_max_window_minutes: int | None = None
    triage_max_parallel_queries: int | None = None
    triage_fast_path_confidence: float | None = None
    doctor_public_url: str | None = None
    guardian_public_url: str | None = None
    monofs_router: str | None = None
    monofs_mount: str | None = None
    monofs_overlay: str | None = None


def _mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "*" * len(secret)
    return f"{secret[:4]}{'*' * (len(secret) - 8)}{secret[-4:]}"


@router.get("/api/settings")
async def get_settings():
    data = get_all_runtime_settings()
    data["llm_mode_effective"] = llm_mode()
    data["llm_profile"] = default_profile()
    # Provider / MCP blobs may contain API keys; never echo them back.
    data.pop("llm_providers_json", None)
    data["llm_providers_configured"] = bool(get_runtime("llm_providers_json"))
    data.pop("mcp_servers_json", None)
    data["mcp_servers_configured"] = bool(get_runtime("mcp_servers_json"))

    llm_key = (get_runtime("llm_api_key") or "").strip()
    data["llm_api_key"] = ""
    data["llm_api_key_set"] = bool(llm_key)
    data["llm_api_key_masked"] = _mask_secret(llm_key)

    fallback_key = (get_runtime("llm_fallback_api_key") or "").strip()
    data["llm_fallback_api_key"] = ""
    data["llm_fallback_api_key_set"] = bool(fallback_key)
    data["llm_fallback_api_key_masked"] = _mask_secret(fallback_key)

    gemini_key = (get_runtime("gemini_api_key") or "").strip()
    data["gemini_api_key"] = ""
    data["gemini_api_key_set"] = bool(gemini_key)
    data["gemini_api_key_masked"] = _mask_secret(gemini_key)

    opencode_key = (get_runtime("opencode_api_key") or "").strip()
    data["opencode_api_key"] = ""
    data["opencode_api_key_set"] = bool(opencode_key)
    data["opencode_api_key_masked"] = _mask_secret(opencode_key)

    steve_key = (get_runtime("steve_llm_api_key") or "").strip()
    data["steve_llm_api_key"] = ""
    data["steve_llm_api_key_set"] = bool(steve_key)
    data["steve_llm_api_key_masked"] = _mask_secret(steve_key)

    oidc_secret = (get_runtime("agent_oidc_client_secret") or "").strip()
    data["agent_oidc_client_secret"] = ""
    data["agent_oidc_client_secret_set"] = bool(oidc_secret)
    data["agent_oidc_client_secret_masked"] = _mask_secret(oidc_secret)

    oidc_token = (get_runtime("agent_oidc_token") or "").strip()
    data["agent_oidc_token"] = ""
    data["agent_oidc_token_set"] = bool(oidc_token)
    data["agent_oidc_token_masked"] = _mask_secret(oidc_token)

    tavily_key = (get_runtime("tavily_api_key") or "").strip()
    data["tavily_api_key"] = ""
    data["tavily_api_key_set"] = bool(tavily_key)
    data["tavily_api_key_masked"] = _mask_secret(tavily_key)

    brave_key = (get_runtime("brave_search_api_key") or "").strip()
    data["brave_search_api_key"] = ""
    data["brave_search_api_key_set"] = bool(brave_key)
    data["brave_search_api_key_masked"] = _mask_secret(brave_key)

    # Surface the effective (default) Steve and Assistant prompts so they can be edited.
    if not str(data.get("steve_system_prompt") or "").strip():
        persona = get_persona("steve")
        if persona is not None:
            data["steve_system_prompt"] = persona.default_prompt
    if not str(data.get("assistant_system_prompt") or "").strip():
        persona = get_persona("assistant")
        if persona is not None:
            data["assistant_system_prompt"] = persona.default_prompt

    data["workspace"] = workspace_snapshot()
    return data


@router.put("/api/settings", dependencies=[Depends(require_admin_auth)])
async def put_settings(payload: SettingsPayload):
    overrides = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "llm_mode" in overrides:
        mode = str(overrides["llm_mode"] or "").strip().lower()
        if mode and mode not in LLM_MODES:
            raise HTTPException(
                status_code=422,
                detail=f"llm_mode must be one of: {', '.join(LLM_MODES)}",
            )
        overrides["llm_mode"] = mode
    for key in (
        "llm_api_key",
        "llm_fallback_api_key",
        "gemini_api_key",
        "opencode_api_key",
        "steve_llm_api_key",
        "agent_oidc_client_secret",
        "agent_oidc_token",
        "tavily_api_key",
        "brave_search_api_key",
    ):
        if key in overrides and not str(overrides.get(key) or "").strip():
            overrides.pop(key, None)
    save_runtime_settings(overrides)
    return await get_settings()
