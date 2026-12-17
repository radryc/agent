from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings

from app.security.tls import MODE_OFF, load_tls_settings, normalize_url

logger = logging.getLogger(__name__)

SETTINGS_FILE = Path("/data/lagent_settings.json")
_runtime_overrides: dict = {}


class Settings(BaseSettings):
    cors_allowed_origins: list[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8080",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8080",
    ]
    llm_base_url: str = "http://llm:8095"
    agent_name: str = "StrataDev"
    agent_system_prompt: str = (
        "You are Strata developer helper.\n\n"
        "Mission:\n"
        "- Diagnose incidents using Doctor telemetry.\n"
        "- Locate and reason about code through MonoFS.\n"
        "- Plan and execute deployments through Guardian safely.\n\n"
        "Operating model:\n"
        "- Be comprehensive and evidence-driven.\n"
        "- Use proposal-first workflow for any mutating action: inspect -> propose -> execute only after explicit user approval.\n"
        "- Keep answers concise, technical, and directly actionable.\n"
        "- State assumptions and risks when they affect reliability.\n"
        "- Prefer secure defaults and rollback-aware plans.\n\n"
        "When troubleshooting:\n"
        "1. Establish current state (stack health, partition/intent status, event timeline).\n"
        "2. Correlate Doctor events/logs/traces with affected Guardian intents.\n"
        "3. Use MonoFS search to identify probable code/config causes.\n"
        "4. Present a concrete fix proposal before mutating actions.\n"
        "5. Execute only approved changes and report outcome."
    )
    database_url: str = "sqlite+aiosqlite:////data/lagent.db"

    # LLM execution mode:
    #   "local"    — in-cluster llama.cpp only (default)
    #   "external" — only the configured external provider (LLM_FALLBACK_* or
    #                LLM_FALLBACK_PROVIDER); the local model is never called
    #   "hybrid"   — start local, escalate to the external provider
    # Leave empty to derive local/hybrid from the legacy LLM_HYBRID_ENABLED
    # boolean. External traffic stays opt-in: "external"/"hybrid" only works
    # once AGENT_LLM_FALLBACK_BASE_URL (or a provider profile) is configured.
    llm_mode: str = ""
    # LLM (OpenAI-compatible). Defaults to the in-cluster Gemma; point
    # LLM_BASE_URL/LLM_MODEL/LLM_API_KEY at a hosted provider (e.g. DeepSeek)
    # to use that instead.
    llm_model: str = "gemma-4-E4B-it"
    llm_api_key: str = ""
    # llama.cpp accepts a GBNF grammar per request. When enabled, the agent
    # retries malformed tool-call attempts with a grammar that only allows
    # {"tool": "...", "args": {...}} lines, which removes most format failures
    # from small local models. Hosted providers ignore this (and would 400).
    llm_grammar_enabled: bool = True
    llm_tool_grammar: str = ""  # optional GBNF override
    # Extra request body merged into every local chat completion (JSON object).
    # Useful for llama.cpp chat-template kwargs, e.g.
    # {"chat_template_kwargs": {"enable_thinking": false}}.
    llm_request_extra: str = ""
    # Hybrid routing: start on the local model, escalate to a hosted
    # OpenAI-compatible profile when the tool loop stalls, a tool call cannot
    # be parsed, or the turn exceeds N tool rounds. Off by default so source
    # code and telemetry never leave the cluster unless explicitly opted in.
    llm_hybrid_enabled: bool = False
    llm_hybrid_after_rounds: int = 3
    llm_max_tool_rounds: int = 5
    # External fallback is opt-in: only AGENT_LLM_FALLBACK_BASE_URL enables it.
    llm_fallback_base_url: str = Field(
        default="",
        validation_alias=AliasChoices("AGENT_LLM_FALLBACK_BASE_URL"),
    )
    llm_fallback_model: str = "deepseek-chat"
    llm_fallback_api_key: str = ""
    # Optional named provider (from LLM_PROVIDERS_JSON) to use as the fallback.
    # When set it wins over llm_fallback_base_url/model/api_key.
    llm_fallback_provider: str = ""
    # Arbitrary OpenAI-compatible provider profiles, as a JSON object:
    # {"gemini": {"base_url": "...", "model": "...", "api_key": "...",
    #             "chat_path": "/chat/completions"}}
    # Select one with profile="provider:<name>".
    llm_providers_json: str = ""

    # Steve persona (software engineering agent). Auto-detect uses Steve's native
    # coding harness (External API -> local model); OpenCode sidecar is opt-in via
    # STEVE_ENGINE=opencode.
    steve_engine: str = ""  # "", "auto", "deepseek", "local", "opencode", or "provider:<name>"
    # External Steve engine is opt-in: only AGENT_STEVE_LLM_BASE_URL enables it.
    steve_llm_base_url: str = Field(
        default="",
        validation_alias=AliasChoices("AGENT_STEVE_LLM_BASE_URL"),
    )
    steve_llm_model: str = "deepseek-chat"
    steve_llm_api_key: str = ""
    steve_system_prompt: str = ""
    # Steve executable coding harness & Self-Improvement Memory (SIM / CRSI)
    steve_harness_enabled: bool = True
    steve_max_rounds: int = 10
    steve_interlock_enabled: bool = True
    steve_verify_exec_enabled: bool = False
    steve_harness_path: str = "/data/steve_harness.json"
    steve_sim_path: str = "/data/steve_sim.json"

    # Persona switching & default assistant persona
    default_persona: str = "assistant"  # "assistant" | "otto" | "steve"
    assistant_engine: str = ""  # "", "auto", "local", "fallback", or "provider:<name>"
    assistant_system_prompt: str = ""
    assistant_max_rounds: int = 15
    assistant_workdir: str = ""
    assistant_auto_approve_readonly_shell: bool = False
    assistant_include_strata_tools: bool = True
    assistant_browser_enabled: bool = False
    assistant_auto_approve_skill_write: bool = False
    assistant_skills_dirs: str = ".github/skills,/data/skills,~/.agents/skills"
    assistant_writable_skills_dir: str = "/data/skills"

    # Web search & fetch
    web_search_provider: str = "auto"  # "auto" | "tavily" | "brave" | "searxng" | "duckduckgo"
    tavily_api_key: str = ""
    brave_search_api_key: str = ""
    searxng_base_url: str = ""
    web_reader_prefix: str = ""

    # Skills, subagents & MCP
    skill_llm_overrides_json: str = ""
    subagent_max_depth: int = 2
    subagent_max_parallel: int = 4
    subagent_timeout_seconds: int = 120
    subagent_max_tokens: int = 0
    mcp_servers_json: str = ""

    auto_switch_enabled: bool = True
    auto_push_enabled: bool = False

    # Deterministic specialist flow (TelemetryHound / TopologyAuditor / Otto /
    # Steve). Disable to fall back to the legacy single-agent tool loop.
    agent_flow_enabled: bool = True
    # Incident-scoped evidence collection. Triage queries are anchored to the
    # alert start time (when present) and never scan further back than
    # triage_max_window_minutes. triage_max_parallel_queries bounds how many
    # Doctor/Guardian requests a single triage may have in flight, so an
    # investigation cannot stampede the telemetry backend.
    triage_lookback_minutes: int = 30
    triage_preroll_minutes: int = 5
    triage_max_window_minutes: int = 120
    triage_max_parallel_queries: int = 3
    triage_fast_path_confidence: float = 0.85

    # Optional browser-facing base URLs for deep links in VerdictCard and Nightwatch.
    doctor_public_url: str = ""
    guardian_public_url: str = ""

    # MonoFS writable workspace (used by Steve to edit/commit/push code).
    # MONOFS_OVERLAY_DIR is the same variable monofs-client uses to place
    # session.sock, so honour it before falling back to the docker default.
    monofs_router: str = ""
    monofs_mount: str = "/workspace"
    monofs_search_addr: str = ""
    monofs_overlay: str = (
        os.getenv("MONOFS_OVERLAY_DIR")
        or os.getenv("MONOFS_OVERLAY")
        or "/data/monofs-overlay"
    )

    # Gemini image generation
    gemini_api_key: str = ""
    gemini_image_model: str = "imagen-3.0-generate-002"
    gemini_image_aspect_ratio: str = "16:9"
    gemini_image_count: int = 1

    # API / WebSocket authentication and terminal execution controls
    agent_auth_required: bool = True
    agent_api_token: str = ""
    # Comma-separated OIDC groups/roles allowed to mutate security settings
    # through the API. Empty means only the API token may do so.
    agent_admin_groups: str = ""
    # HMAC key for the signed lagent_sso cookie. Falls back to the API token,
    # then to a process-local random value.
    agent_session_secret: str = ""
    agent_terminal_enabled: bool = False
    agent_terminal_require_sandbox: bool = True
    agent_terminal_sandbox_ro_url: str = ""
    agent_terminal_sandbox_rw_url: str = ""
    agent_terminal_sandbox_url: str = ""
    agent_terminal_sandbox_token: str = ""
    agent_terminal_egress_proxy_url: str = ""
    agent_terminal_egress_proxy_secret: str = ""
    agent_terminal_default_network: str = "none"
    agent_terminal_policy_cache_ttl: float = 30.0
    agent_terminal_doctor_admin_fallback: bool = True
    agent_terminal_doctor_restricted_ro: bool = True
    agent_terminal_allow_api_token: bool = True

    # OIDC / SSO for Doctor, Guardian, and MonoFS calls.
    # Client credentials are the machine-to-machine path; the device flow is
    # the interactive SSO path (Settings -> SSO -> Sign in).
    agent_oidc_issuer: str = ""
    agent_oidc_token_url: str = ""
    agent_oidc_device_authorization_url: str = ""
    # Browser-facing OIDC endpoints. If empty, derived from the public base.
    agent_oidc_authorization_url: str = ""
    agent_oidc_redirect_url: str = ""
    agent_oidc_client_id: str = ""
    agent_oidc_client_secret: str = ""
    agent_oidc_audience: str = ""
    agent_oidc_scope: str = "openid email profile offline_access"
    agent_oidc_token: str = ""
    # Browser-visible Authentik/IdP base URL. The backend talks to the
    # in-cluster issuer, but the device-flow verification page must be opened
    # by the user's browser (e.g. http://localhost:9020).
    agent_oidc_public_base_url: str = ""

    # OpenCode agent
    opencode_api_key: str = ""
    opencode_server_url: str = ""
    opencode_model: str = ""
    opencode_provider_id: str = "anthropic"
    opencode_system_prompt: str = ""

    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "agent.agent.lagent-backend"
    otel_enabled: bool = False
    # None means derive from the endpoint scheme (https -> secure).
    otel_exporter_otlp_insecure: bool | None = None
    otel_metric_export_interval_ms: int = 15000

    guardian_url: str = "http://host.docker.internal:8090"
    # Strata Flags service (P1-11). When set, flags_* tools call it directly;
    # read-only list/evaluate also fall back to Guardian's /api/flags proxy.
    strata_flags_url: str = ""
    strata_flags_token: str = ""
    strata_flags_tenant: str = "default"
    # Internal Guardian M2M token. The UI enforces access policy on the
    # /api/m2m/* endpoints; a user-scoped OIDC token is not enough for the
    # machine overview/partition reads used by the agent and Nightwatch.
    guardian_internal_token: str = Field(
        default="",
        validation_alias=AliasChoices(
            "GUARDIAN_INTERNAL_TOKEN",
            "GUARDIAN_ACCESS_POLICY_TOKEN",
        ),
    )
    # Doctor query API. Defaults to the in-cluster doctor-query service; the
    # docker-compose deployment overrides this with DOCTOR_QUERY_URL.
    doctor_query_url: str = (
        "http://k8s-svc-compute-k8s-main-doctor-doctor-query-query.doctor.svc.cluster.local:18080"
    )
    # LB Edge registry API. Defaults to the in-cluster service; override with
    # LB_EDGE_REGISTRY_URL for docker-compose or an external edge.
    lb_edge_registry_url: str = (
        "http://monofs-external.lb-edge.svc.cluster.local:18081"
    )

    # Nightwatch: headless shadow-mode SRE observer. The interactive backend
    # only proxies read-only Nightwatch APIs; the worker runs in its own
    # partition with the same image and a separate entrypoint.
    nightwatch_url: str = ""
    nightwatch_proxy_token: str = ""
    nightwatch_enabled: bool = True
    nightwatch_mode: str = "shadow"
    nightwatch_poll_interval_seconds: int = 30
    nightwatch_sentinel_url: str = ""
    nightwatch_db_url: str = "sqlite+aiosqlite:////data/nightwatch.db"
    nightwatch_tenant: str = "default"
    nightwatch_correlation_window_minutes: int = 10
    nightwatch_retention_days: int = 90
    nightwatch_llm_enabled: bool = True
    # Empty means "use the agent's active LLM profile" (LLM_MODE aware).
    nightwatch_llm_profile: str = ""
    nightwatch_max_concurrent_investigations: int = 3
    nightwatch_rca_queries_file: str = ""
    nightwatch_assignment_label: str = "nightwatch.strata.io/enabled"
    nightwatch_escalation_confidence: float = 0.5
    nightwatch_escalation_after_minutes: int = 20

    model_config = {
        "env_prefix": "",
        "case_sensitive": False,
        "populate_by_name": True,
    }

    @model_validator(mode="after")
    def _require_explicit_external_llm_opt_in(self):
        """Ignore legacy LLM_*_BASE_URL values for external providers.

        Pydantic-settings also matches a field's own name, so LLM_FALLBACK_BASE_URL
        and STEVE_LLM_BASE_URL would otherwise silently re-enable egress. Only
        the AGENT_-prefixed variables may turn an external provider on.
        """
        guarded = (
            ("llm_fallback_base_url", "AGENT_LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_BASE_URL"),
            ("steve_llm_base_url", "AGENT_STEVE_LLM_BASE_URL", "STEVE_LLM_BASE_URL"),
        )
        for field_name, opt_in_env, legacy_env in guarded:
            value = getattr(self, field_name)
            if not os.getenv(opt_in_env) and value and value == os.getenv(legacy_env):
                setattr(self, field_name, "")
        return self

    @model_validator(mode="after")
    def _normalize_tls_service_urls(self):
        """Make outbound service URLs speak HTTPS when TLS is required.

        Operator-provided URLs without a scheme (for example
        ``doctor-query:18080``) get ``https://`` in required mode.  Explicitly
        configured ``http://`` URLs are left as-is because they may target a
        local service that does not terminate TLS.  ``off`` and ``optional``
        preserve the previous behavior.  MonoFS router/search addresses are CLI
        endpoints, not HTTP URLs, so they are deliberately left untouched.
        """
        tls_cfg = load_tls_settings()
        if tls_cfg.mode == MODE_OFF:
            return self
        for field_name in (
            "llm_base_url",
            "llm_fallback_base_url",
            "steve_llm_base_url",
            "guardian_url",
            "strata_flags_url",
            "doctor_query_url",
            "lb_edge_registry_url",
            "nightwatch_url",
            "nightwatch_sentinel_url",
            "opencode_server_url",
        ):
            value = getattr(self, field_name, "")
            if value:
                setattr(self, field_name, normalize_url(value, tls_cfg))
        return self


settings = Settings()


def get_runtime(key: str):
    """Return the runtime override value for key, falling back to settings default."""
    return _runtime_overrides.get(key, getattr(settings, key, None))


def get_all_runtime_settings() -> dict:
    defaults = {
        "system_prompt": settings.agent_system_prompt,
        "llm_mode": settings.llm_mode,
        "llm_base_url": settings.llm_base_url,
        "llm_model": settings.llm_model,
        "llm_api_key": settings.llm_api_key,
        "llm_grammar_enabled": settings.llm_grammar_enabled,
        "llm_tool_grammar": settings.llm_tool_grammar,
        "llm_request_extra": settings.llm_request_extra,
        "llm_hybrid_enabled": settings.llm_hybrid_enabled,
        "llm_hybrid_after_rounds": settings.llm_hybrid_after_rounds,
        "llm_max_tool_rounds": settings.llm_max_tool_rounds,
        "llm_fallback_base_url": settings.llm_fallback_base_url,
        "llm_fallback_model": settings.llm_fallback_model,
        "llm_fallback_api_key": settings.llm_fallback_api_key,
        "llm_fallback_provider": settings.llm_fallback_provider,
        "llm_providers_json": settings.llm_providers_json,
        "gemini_image_model": settings.gemini_image_model,
        "gemini_image_aspect_ratio": settings.gemini_image_aspect_ratio,
        "gemini_image_count": settings.gemini_image_count,
        "agent_oidc_issuer": settings.agent_oidc_issuer,
        "agent_oidc_token_url": settings.agent_oidc_token_url,
        "agent_oidc_device_authorization_url": settings.agent_oidc_device_authorization_url,
        "agent_oidc_authorization_url": settings.agent_oidc_authorization_url,
        "agent_oidc_redirect_url": settings.agent_oidc_redirect_url,
        "agent_oidc_client_id": settings.agent_oidc_client_id,
        "agent_oidc_client_secret": settings.agent_oidc_client_secret,
        "agent_oidc_audience": settings.agent_oidc_audience,
        "agent_oidc_scope": settings.agent_oidc_scope,
        "agent_oidc_token": settings.agent_oidc_token,
        "agent_oidc_public_base_url": settings.agent_oidc_public_base_url,
        "opencode_api_key": settings.opencode_api_key,
        "opencode_server_url": settings.opencode_server_url,
        "opencode_model": settings.opencode_model,
        "opencode_provider_id": settings.opencode_provider_id,
        "opencode_system_prompt": settings.opencode_system_prompt,
        "steve_engine": settings.steve_engine,
        "steve_llm_base_url": settings.steve_llm_base_url,
        "steve_llm_model": settings.steve_llm_model,
        "steve_llm_api_key": settings.steve_llm_api_key,
        "steve_system_prompt": settings.steve_system_prompt,
        "steve_harness_enabled": settings.steve_harness_enabled,
        "steve_max_rounds": settings.steve_max_rounds,
        "steve_interlock_enabled": settings.steve_interlock_enabled,
        "steve_verify_exec_enabled": settings.steve_verify_exec_enabled,
        "steve_harness_path": settings.steve_harness_path,
        "steve_sim_path": settings.steve_sim_path,
        "default_persona": settings.default_persona,
        "assistant_engine": settings.assistant_engine,
        "assistant_system_prompt": settings.assistant_system_prompt,
        "assistant_max_rounds": settings.assistant_max_rounds,
        "assistant_workdir": settings.assistant_workdir,
        "assistant_auto_approve_readonly_shell": settings.assistant_auto_approve_readonly_shell,
        "assistant_include_strata_tools": settings.assistant_include_strata_tools,
        "assistant_browser_enabled": settings.assistant_browser_enabled,
        "assistant_auto_approve_skill_write": settings.assistant_auto_approve_skill_write,
        "assistant_skills_dirs": settings.assistant_skills_dirs,
        "assistant_writable_skills_dir": settings.assistant_writable_skills_dir,
        "web_search_provider": settings.web_search_provider,
        "tavily_api_key": settings.tavily_api_key,
        "brave_search_api_key": settings.brave_search_api_key,
        "searxng_base_url": settings.searxng_base_url,
        "web_reader_prefix": settings.web_reader_prefix,
        "skill_llm_overrides_json": settings.skill_llm_overrides_json,
        "subagent_max_depth": settings.subagent_max_depth,
        "subagent_max_parallel": settings.subagent_max_parallel,
        "subagent_timeout_seconds": settings.subagent_timeout_seconds,
        "subagent_max_tokens": settings.subagent_max_tokens,
        "mcp_servers_json": settings.mcp_servers_json,
        "auto_switch_enabled": settings.auto_switch_enabled,
        "auto_push_enabled": settings.auto_push_enabled,
        "agent_flow_enabled": settings.agent_flow_enabled,
        "triage_lookback_minutes": settings.triage_lookback_minutes,
        "triage_preroll_minutes": settings.triage_preroll_minutes,
        "triage_max_window_minutes": settings.triage_max_window_minutes,
        "triage_max_parallel_queries": settings.triage_max_parallel_queries,
        "triage_fast_path_confidence": settings.triage_fast_path_confidence,
        "doctor_public_url": settings.doctor_public_url,
        "guardian_public_url": settings.guardian_public_url,
        "strata_flags_url": settings.strata_flags_url,
        "strata_flags_tenant": settings.strata_flags_tenant,
        "monofs_router": settings.monofs_router,
        "monofs_mount": settings.monofs_mount,
        "monofs_overlay": settings.monofs_overlay,
    }
    return {**defaults, **_runtime_overrides}


def runtime_bool(key: str, default: bool = False) -> bool:
    """Return a runtime setting coerced to bool."""
    value = get_runtime(key)
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def is_runtime_configured(key: str) -> bool:
    value = get_runtime(key)
    return bool(value and str(value).strip())


def load_runtime_settings() -> None:
    global _runtime_overrides
    if SETTINGS_FILE.exists():
        try:
            _runtime_overrides = json.loads(SETTINGS_FILE.read_text())
            logger.info("Loaded runtime settings from %s", SETTINGS_FILE)
        except Exception as exc:
            logger.warning("Failed to load runtime settings: %s", exc)


def save_runtime_settings(overrides: dict) -> None:
    global _runtime_overrides
    _runtime_overrides.update(overrides)
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(_runtime_overrides, indent=2))
    except Exception as exc:
        logger.warning("Failed to persist runtime settings: %s", exc)
