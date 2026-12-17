from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.auth.api_auth import AuthPrincipal
from app.config import settings
from app.security.tls import httpx_client_kwargs

logger = logging.getLogger(__name__)

WorkspaceMode = Literal["none", "ro", "rw"]
NetworkMode = Literal["none", "packages", "egress"]

_POLICY_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
_EPHEMERAL_PROXY_SECRET = secrets.token_hex(32)


@dataclass(frozen=True)
class TerminalPolicy:
    """Resolved per-user terminal capability from Doctor access policy."""

    allowed: bool
    workspace_mode: WorkspaceMode = "none"
    network_mode: NetworkMode = "none"
    idle_timeout_seconds: int = 1800
    max_sessions: int = 2
    subject: str = ""
    source: str = "disabled"
    reason: str = ""
    accessible_partitions: list[str] = field(default_factory=list)

    def to_status_dict(self, *, sandbox_configured: bool, sandboxed: bool) -> dict[str, Any]:
        return {
            "enabled": bool(settings.agent_terminal_enabled),
            "allowed": self.allowed,
            "workspace_mode": self.workspace_mode,
            "network_mode": self.network_mode,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "max_sessions": self.max_sessions,
            "subject": self.subject,
            "source": self.source,
            "reason": self.reason,
            "sandbox_configured": sandbox_configured,
            "sandboxed": sandboxed,
            "require_sandbox": bool(settings.agent_terminal_require_sandbox),
        }


current_terminal_policy: contextvars.ContextVar[TerminalPolicy | None] = contextvars.ContextVar(
    "current_terminal_policy",
    default=None,
)

_policy_cache: dict[tuple[str, str], tuple[float, TerminalPolicy]] = {}


def clear_policy_cache() -> None:
    _policy_cache.clear()


def _normalize_network(value: Any) -> NetworkMode:
    raw = str(value or "none").strip().lower()
    if raw in {"packages", "egress"}:
        return raw  # type: ignore[return-value]
    return "none"


def resolve_sandbox_endpoint(workspace_mode: str) -> str:
    """Return the configured sandbox base URL for the resolved workspace mode."""
    mode = (workspace_mode or "").strip().lower()
    if mode == "ro":
        candidate = (
            settings.agent_terminal_sandbox_ro_url or settings.agent_terminal_sandbox_url
        )
    elif mode == "rw":
        candidate = (
            settings.agent_terminal_sandbox_rw_url or settings.agent_terminal_sandbox_url
        )
    else:
        return ""
    return str(candidate or "").strip().rstrip("/")


def mint_egress_proxy_env(policy: TerminalPolicy, session_id: str) -> dict[str, str]:
    """Return proxy env vars with a short-lived signed session token when egress is allowed."""
    if not policy.allowed or policy.network_mode == "none":
        return {}
    proxy_url = (settings.agent_terminal_egress_proxy_url or "").strip()
    if not proxy_url:
        return {}

    secret = (
        settings.agent_terminal_egress_proxy_secret
        or settings.agent_session_secret
        or settings.agent_terminal_sandbox_token
        or _EPHEMERAL_PROXY_SECRET
    )
    claims = {
        "sub": policy.subject or "unknown",
        "sid": session_id,
        "net": policy.network_mode,
        "exp": int(time.time()) + max(60, int(policy.idle_timeout_seconds)),
    }
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    token = f"{payload_b64}.{sig}"

    parts = urlsplit(proxy_url)
    host = parts.hostname or ""
    if not host:
        return {}
    port_part = f":{parts.port}" if parts.port else ""
    netloc = f"sess:{token}@{host}{port_part}"
    authed_url = urlunsplit((parts.scheme or "http", netloc, parts.path, parts.query, ""))
    no_proxy = "localhost,127.0.0.1,.svc,.cluster.local"
    return {
        "HTTP_PROXY": authed_url,
        "HTTPS_PROXY": authed_url,
        "http_proxy": authed_url,
        "https_proxy": authed_url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def _parse_terminal_dict(
    term: dict[str, Any],
    *,
    subject: str,
    partitions: list[str],
) -> TerminalPolicy:
    enabled = bool(term.get("enabled", False))
    raw_ws = str(term.get("workspace") or ("rw" if enabled else "none")).strip().lower()
    if not enabled or raw_ws not in {"ro", "rw"}:
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=subject,
            source="doctor_policy",
            reason=str(term.get("reason") or "Terminal access disabled by Doctor policy"),
            accessible_partitions=partitions,
        )

    net_mode = _normalize_network(term.get("network") or settings.agent_terminal_default_network)
    try:
        idle_minutes = max(1, int(term.get("idle_timeout_minutes") or 30))
    except (TypeError, ValueError):
        idle_minutes = 30
    try:
        max_sessions = max(1, int(term.get("max_sessions") or 2))
    except (TypeError, ValueError):
        max_sessions = 2
    return TerminalPolicy(
        allowed=True,
        workspace_mode=raw_ws,  # type: ignore[arg-type]
        network_mode=net_mode,
        idle_timeout_seconds=idle_minutes * 60,
        max_sessions=max_sessions,
        subject=subject,
        source="doctor_policy",
        accessible_partitions=partitions,
    )


def _parse_doctor_ui_config(payload: dict[str, Any], *, subject: str) -> TerminalPolicy:
    raw_parts = payload.get("accessible_partitions")
    partitions = (
        [str(p) for p in raw_parts if str(p).strip()]
        if isinstance(raw_parts, list)
        else []
    )
    default_net = _normalize_network(settings.agent_terminal_default_network)

    term_block = payload.get("terminal")
    if isinstance(term_block, dict):
        return _parse_terminal_dict(term_block, subject=subject, partitions=partitions)

    caps = payload.get("capabilities")
    if isinstance(caps, dict) and isinstance(caps.get("terminal"), dict):
        return _parse_terminal_dict(caps["terminal"], subject=subject, partitions=partitions)

    tokens: set[str] = set()
    perms = payload.get("permissions")
    if isinstance(perms, list):
        tokens.update(str(item).strip().lower() for item in perms)
    if isinstance(caps, list):
        tokens.update(str(item).strip().lower() for item in caps)
    if isinstance(caps, dict) and isinstance(caps.get("terminal"), str):
        cap_ws = caps["terminal"].strip().lower()
        if cap_ws in {"ro", "rw"}:
            tokens.add(f"terminal:{cap_ws}")

    if "terminal:rw" in tokens:
        return TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode=default_net,
            subject=subject,
            source="doctor_policy",
            accessible_partitions=partitions,
        )
    if "terminal:ro" in tokens:
        return TerminalPolicy(
            allowed=True,
            workspace_mode="ro",
            network_mode=default_net,
            subject=subject,
            source="doctor_policy",
            accessible_partitions=partitions,
        )

    role = str(payload.get("role") or "").strip().lower()
    if settings.agent_terminal_doctor_admin_fallback and (
        payload.get("is_admin") is True or role == "admin"
    ):
        return TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode=default_net,
            subject=subject,
            source="doctor_policy",
            accessible_partitions=partitions,
        )

    # Real Doctor /v1/ui/config contract (doctor/internal/query/service.go):
    # - Restricted callers receive `accessible_partitions` (possibly empty).
    # - Unrestricted platform admins omit `accessible_partitions` while returning
    #   `default_tenant` / `default_partition`.
    if "accessible_partitions" in payload:
        if partitions and settings.agent_terminal_doctor_restricted_ro:
            return TerminalPolicy(
                allowed=True,
                workspace_mode="ro",
                network_mode="none",
                subject=subject,
                source="doctor_policy",
                accessible_partitions=partitions,
            )
        reason = (
            "No accessible partitions granted by Doctor access policy"
            if not partitions
            else "Terminal access requires unrestricted or explicit Doctor policy"
        )
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=subject,
            source="doctor_policy",
            reason=reason,
            accessible_partitions=partitions,
        )

    if settings.agent_terminal_doctor_admin_fallback and (
        "default_tenant" in payload or "default_partition" in payload
    ):
        return TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode=default_net,
            subject=subject,
            source="doctor_policy",
            accessible_partitions=partitions,
        )

    return TerminalPolicy(
        allowed=False,
        workspace_mode="none",
        network_mode="none",
        subject=subject,
        source="doctor_policy",
        reason="Terminal access not granted by Doctor access policy",
        accessible_partitions=partitions,
    )


async def resolve_terminal_policy(
    principal: AuthPrincipal,
    *,
    force_refresh: bool = False,
) -> TerminalPolicy:
    """Resolve effective terminal access using Doctor /v1/ui/config as single source of truth."""
    if not settings.agent_terminal_enabled:
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="disabled",
            reason="Terminal is disabled",
        )

    default_net = _normalize_network(settings.agent_terminal_default_network)

    if principal.kind == "dev":
        return TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode=default_net,
            subject=principal.subject or "dev",
            source="auth_disabled_dev",
        )

    if principal.kind == "api_token":
        if settings.agent_terminal_allow_api_token:
            return TerminalPolicy(
                allowed=True,
                workspace_mode="rw",
                network_mode=default_net,
                subject="api_token",
                source="api_token",
            )
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject="api_token",
            source="api_token",
            reason="API token terminal access is disabled",
        )

    if principal.kind != "oidc_user":
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="anonymous",
            reason="Authentication required for terminal access",
        )

    if not principal.bearer_token:
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="error",
            reason="Missing OIDC token for Doctor access policy lookup",
        )

    token_fp = hashlib.sha256(principal.bearer_token.encode("utf-8")).hexdigest()[:16]
    cache_key = (principal.subject or "", token_fp)
    ttl = max(0.0, float(settings.agent_terminal_policy_cache_ttl))
    now = time.monotonic()
    if ttl > 0 and not force_refresh:
        cached = _policy_cache.get(cache_key)
        if cached and now - cached[0] < ttl:
            return cached[1]

    url = f"{settings.doctor_query_url.rstrip('/')}/v1/ui/config"
    try:
        async with httpx.AsyncClient(
            timeout=_POLICY_TIMEOUT,
            headers={"Authorization": f"Bearer {principal.bearer_token}"},
            **httpx_client_kwargs(),
        ) as client:
            resp = await client.get(url)
    except Exception as exc:
        logger.warning("Doctor terminal policy lookup failed for %s: %s", principal.subject, exc)
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="error",
            reason="Doctor access policy unavailable",
        )

    if resp.status_code != 200:
        logger.warning(
            "Doctor terminal policy lookup returned HTTP %s for %s",
            resp.status_code,
            principal.subject,
        )
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="error",
            reason=f"Doctor access policy denied request (HTTP {resp.status_code})",
        )

    try:
        payload = resp.json()
    except ValueError:
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="error",
            reason="Invalid response from Doctor access policy",
        )

    if not isinstance(payload, dict):
        return TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject=principal.subject,
            source="error",
            reason="Unexpected response from Doctor access policy",
        )

    policy = _parse_doctor_ui_config(payload, subject=principal.subject)
    if ttl > 0:
        _policy_cache[cache_key] = (now, policy)
    return policy
