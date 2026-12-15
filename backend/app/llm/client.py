from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterator
from urllib.parse import urlsplit

import httpx

from app.agent.guardrails import redact_sensitive_text
from app.config import get_runtime, runtime_bool, settings
from app.security.tls import httpx_client_kwargs, normalize_url

logger = logging.getLogger(__name__)

_clients: dict[tuple[str, str], httpx.AsyncClient] = {}

_DEFAULT_CHAT_PATH = "/v1/chat/completions"
_DEFAULT_MODELS_PATH = "/v1/models"


@dataclass
class TurnStatsCollector:
    """Per-turn LLM token, speed (tok/s), and latency accumulator (llama.cpp WebUI style)."""

    started_at: float = field(default_factory=time.perf_counter)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    llm_ms: float = 0.0
    prompt_ms: float = 0.0
    llm_calls: int = 0
    tool_calls: int = 0
    rounds: int = 0
    model: str = ""
    estimated: bool = False
    _last_tps_hint: float = 0.0

    def record_call(
        self,
        *,
        model: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        call_ms: float = 0.0,
        predicted_ms: float = 0.0,
        prompt_ms: float = 0.0,
        predicted_per_second: float = 0.0,
        content_text: str = "",
        messages: list[dict] | None = None,
    ) -> None:
        self.llm_calls += 1
        if model:
            self.model = model

        has_exact_completion = completion_tokens > 0
        if not has_exact_completion and content_text:
            completion_tokens = max(1, (len(content_text) + 3) // 4)
            self.estimated = True
        if prompt_tokens <= 0 and messages:
            approx_chars = sum(
                len(str(m.get("content") or ""))
                for m in messages
                if isinstance(m, dict)
            )
            if approx_chars > 0:
                prompt_tokens = max(1, (approx_chars + 3) // 4)
                self.estimated = True

        self.prompt_tokens += max(0, int(prompt_tokens))
        self.completion_tokens += max(0, int(completion_tokens))
        if total_tokens > 0:
            self.total_tokens += int(total_tokens)
        else:
            self.total_tokens = self.prompt_tokens + self.completion_tokens

        gen_ms = predicted_ms if predicted_ms > 0 else call_ms
        self.llm_ms += max(0.0, float(gen_ms))
        if prompt_ms > 0:
            self.prompt_ms += float(prompt_ms)
        if predicted_per_second > 0:
            self._last_tps_hint = float(predicted_per_second)

    def ensure_fallback_from_text(self, text: str, *, model: str = "") -> None:
        """Populate fallback token estimate when chat_completion was mocked or bypassed."""
        if model and not self.model:
            self.model = model
        if self.completion_tokens == 0 and text:
            self.completion_tokens = max(1, (len(text) + 3) // 4)
            self.total_tokens = self.prompt_tokens + self.completion_tokens
            self.estimated = True

    def snapshot(self, *, elapsed_ms: float | None = None) -> dict[str, Any]:
        wall_ms = (
            float(elapsed_ms)
            if elapsed_ms is not None
            else max(1.0, (time.perf_counter() - self.started_at) * 1000.0)
        )
        gen_ms = self.llm_ms if self.llm_ms > 0 else wall_ms
        if self.llm_calls == 1 and self._last_tps_hint > 0:
            tps = round(self._last_tps_hint, 1)
        elif gen_ms > 0 and self.completion_tokens > 0:
            tps = round(self.completion_tokens / (gen_ms / 1000.0), 1)
        else:
            tps = 0.0

        prompt_tps = (
            round(self.prompt_tokens / (self.prompt_ms / 1000.0), 1)
            if self.prompt_ms > 0 and self.prompt_tokens > 0
            else None
        )
        out: dict[str, Any] = {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens or (self.prompt_tokens + self.completion_tokens),
            "tokens_per_second": tps,
            "elapsed_ms": round(wall_ms),
            "llm_ms": round(self.llm_ms) if self.llm_ms > 0 else round(wall_ms),
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "rounds": self.rounds,
            "model": self.model,
            "estimated": self.estimated,
        }
        if prompt_tps is not None:
            out["prompt_per_second"] = prompt_tps
        return out


_active_turn_stats: contextvars.ContextVar[TurnStatsCollector | None] = (
    contextvars.ContextVar("lagent_active_turn_stats", default=None)
)


def get_active_turn_stats() -> TurnStatsCollector | None:
    return _active_turn_stats.get()


@contextlib.contextmanager
def bind_turn_stats(
    collector: TurnStatsCollector | None = None,
) -> Iterator[TurnStatsCollector]:
    target = collector or TurnStatsCollector()
    token = _active_turn_stats.set(target)
    try:
        yield target
    finally:
        _active_turn_stats.reset(token)


def _extract_usage_and_timings(data: dict[str, Any]) -> dict[str, float | int]:
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    timings = data.get("timings") if isinstance(data.get("timings"), dict) else {}
    prompt_tokens = int(
        usage.get("prompt_tokens")
        or timings.get("prompt_n")
        or 0
    )
    completion_tokens = int(
        usage.get("completion_tokens")
        or timings.get("predicted_n")
        or 0
    )
    total_tokens = int(usage.get("total_tokens") or 0)
    predicted_ms = float(timings.get("predicted_ms") or 0.0)
    prompt_ms = float(timings.get("prompt_ms") or 0.0)
    predicted_per_second = float(timings.get("predicted_per_second") or 0.0)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "predicted_ms": predicted_ms,
        "prompt_ms": prompt_ms,
        "predicted_per_second": predicted_per_second,
    }

# Execution modes for the LLM backend. See settings.llm_mode.
LLM_MODE_LOCAL = "local"
LLM_MODE_EXTERNAL = "external"
LLM_MODE_HYBRID = "hybrid"
LLM_MODES = (LLM_MODE_LOCAL, LLM_MODE_EXTERNAL, LLM_MODE_HYBRID)


def llm_mode() -> str:
    """Effective LLM mode: ``local``, ``external``, or ``hybrid``.

    ``external`` sends every completion to the configured external provider and
    never calls the in-cluster model. When the mode is unset, the legacy
    ``LLM_HYBRID_ENABLED`` boolean decides between ``local`` and ``hybrid`` so
    existing deployments keep their behavior.
    """
    raw = str(get_runtime("llm_mode") or "").strip().lower()
    if raw in LLM_MODES:
        return raw
    if raw:
        logger.warning("Unknown llm_mode %r; falling back to %s", raw, LLM_MODE_LOCAL)
        return LLM_MODE_LOCAL
    if runtime_bool("llm_hybrid_enabled", default=False):
        return LLM_MODE_HYBRID
    return LLM_MODE_LOCAL


def external_profile() -> str:
    """Profile id of the configured external provider."""
    provider = str(get_runtime("llm_fallback_provider") or "").strip()
    return f"provider:{provider}" if provider else "fallback"


def external_only() -> bool:
    return llm_mode() == LLM_MODE_EXTERNAL


def default_profile() -> str:
    """Profile a new turn starts on for the active mode."""
    return external_profile() if external_only() else "local"


def _parse_json_object(raw: Any, *, what: str) -> dict:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid JSON in %s", what)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("Ignoring non-object JSON in %s", what)
        return {}
    return parsed


def provider_profiles() -> dict[str, dict]:
    """Named OpenAI-compatible providers from LLM_PROVIDERS_JSON.

    Each entry may be a base URL string or an object:
        {"base_url": str, "model": str, "api_key": str,
         "chat_path": str, "models_path": str, "supports_grammar": bool,
         "extra": {...}}
    """
    raw = _parse_json_object(get_runtime("llm_providers_json"), what="llm_providers_json")
    profiles: dict[str, dict] = {}
    for name, value in raw.items():
        key = str(name).strip()
        if not key:
            continue
        if isinstance(value, str):
            profiles[key] = {"base_url": value}
        elif isinstance(value, dict):
            profiles[key] = dict(value)
    return profiles


def _infer_paths(base_url: str, chat_path: str = "", models_path: str = "") -> tuple[str, str]:
    """Pick OpenAI-compatible paths for well-known base URLs.

    Most providers expose <base>/v1/chat/completions. Google's OpenAI-compatible
    endpoint already includes the version/segment (…/v1beta/openai), so the
    path is just /chat/completions.
    """
    if not chat_path:
        base = base_url.rstrip("/").lower()
        if base.endswith("/openai") or "/openai/" in base:
            chat_path = "/chat/completions"
        else:
            chat_path = _DEFAULT_CHAT_PATH
    if not models_path:
        models_path = "/models" if chat_path == "/chat/completions" else _DEFAULT_MODELS_PATH
    return chat_path, models_path


def _local_config() -> dict:
    base_url = normalize_url(
        str(get_runtime("llm_base_url") or settings.llm_base_url).strip()
    )
    model = str(get_runtime("llm_model") or settings.llm_model).strip() or settings.llm_model
    extra = _parse_json_object(get_runtime("llm_request_extra"), what="llm_request_extra")
    chat_path, models_path = _infer_paths(base_url)
    return {
        "id": "local",
        "base_url": base_url,
        "api_key": str(get_runtime("llm_api_key") or "").strip(),
        "model": model,
        "chat_path": chat_path,
        "models_path": models_path,
        "supports_grammar": True,
        "extra": extra,
        "label": f"Model ({model})",
    }


def _fallback_config() -> dict:
    provider = str(get_runtime("llm_fallback_provider") or "").strip()
    if provider:
        return _provider_config(provider)

    base_url = normalize_url(
        str(
            get_runtime("llm_fallback_base_url") or settings.llm_fallback_base_url
        ).strip()
        or settings.llm_fallback_base_url
    )
    model = str(
        get_runtime("llm_fallback_model") or settings.llm_fallback_model
    ).strip() or settings.llm_fallback_model
    chat_path, models_path = _infer_paths(base_url)
    return {
        "id": "fallback",
        "base_url": base_url,
        "api_key": str(get_runtime("llm_fallback_api_key") or "").strip(),
        "model": model,
        "chat_path": chat_path,
        "models_path": models_path,
        "supports_grammar": False,
        "extra": {},
        "label": f"External API ({model})",
    }


def _provider_config(name: str) -> dict:
    profiles = provider_profiles()
    key = str(name or "").strip()
    entry = profiles.get(key)
    if entry is None:
        # Case-insensitive lookup keeps hand-written LLM_PROVIDERS_JSON friendly.
        for candidate, value in profiles.items():
            if candidate.lower() == key.lower():
                entry = value
                key = candidate
                break
    if entry is None:
        raise ValueError(f"Unknown LLM provider profile: {name!r}")

    base_url = normalize_url(
        str(entry.get("base_url") or entry.get("url") or "").strip()
    )
    if not base_url:
        raise ValueError(f"LLM provider profile {name!r} has no base_url")

    chat_path, models_path = _infer_paths(
        base_url,
        str(entry.get("chat_path") or "").strip(),
        str(entry.get("models_path") or "").strip(),
    )
    model = str(entry.get("model") or "").strip() or key
    return {
        "id": f"provider:{key}",
        "base_url": base_url,
        "api_key": str(entry.get("api_key") or "").strip(),
        "model": model,
        "chat_path": chat_path,
        "models_path": models_path,
        "supports_grammar": bool(entry.get("supports_grammar", False)),
        "extra": entry.get("extra") if isinstance(entry.get("extra"), dict) else {},
        "label": f"Provider ({model})",
    }


def _profile_config(profile: str) -> dict:
    """Resolve an OpenAI-compatible endpoint profile.

    Profiles:
      - "local":    the llama.cpp / in-cluster server (LLM_*)
      - "steve":    Steve's coding engine (STEVE_LLM_*), e.g. DeepSeek
      - "fallback": the hybrid escalation target (LLM_FALLBACK_*)
      - "provider:<name>": any entry from LLM_PROVIDERS_JSON

    In ``external`` mode a request for "local" is redirected to the configured
    external provider, so no code path can reach the in-cluster model.
    """
    profile = str(profile or "local").strip() or "local"
    if profile == "local" and external_only():
        profile = external_profile()
    if profile == "steve":
        base_url = normalize_url(
            str(
                get_runtime("steve_llm_base_url") or settings.steve_llm_base_url
            ).strip()
            or settings.steve_llm_base_url
        )
        chat_path, models_path = _infer_paths(base_url)
        return {
            "id": "steve",
            "base_url": base_url,
            "api_key": str(get_runtime("steve_llm_api_key") or "").strip(),
            "model": str(get_runtime("steve_llm_model") or settings.steve_llm_model).strip()
            or settings.steve_llm_model,
            "chat_path": chat_path,
            "models_path": models_path,
            "supports_grammar": False,
            "extra": {},
            "label": "External API",
        }
    if profile == "fallback":
        return _fallback_config()
    if profile.startswith("provider:"):
        return _provider_config(profile.split(":", 1)[1])
    return _local_config()


def profile_config(profile: str = "local") -> dict:
    """Public accessor for a resolved profile (raises ValueError if unknown)."""
    return _profile_config(profile)


def profile_supports_grammar(profile: str = "local") -> bool:
    try:
        return bool(_profile_config(profile).get("supports_grammar"))
    except ValueError:
        return False


def profile_supports_native_tools(profile: str = "local") -> bool:
    """Return True when the profile supports OpenAI-standard `tools` / `tool_calls`."""
    try:
        cfg = _profile_config(profile)
    except ValueError:
        return False
    if "supports_native_tools" in cfg:
        return bool(cfg["supports_native_tools"])
    # External / named provider profiles support native function calling by default;
    # local llama.cpp stays on GBNF grammar + JSON-line unless opted in.
    return bool(is_external_llm_url(str(cfg.get("base_url") or "")))


def profile_available(profile: str = "local") -> bool:
    """Cheap configuration check (does not probe the network)."""
    requested = str(profile or "local").strip() or "local"
    if requested == "local" and external_only():
        return False
    try:
        config = _profile_config(requested)
    except ValueError:
        return False
    if config["id"] == "local":
        return True
    base_url = str(config.get("base_url") or "")
    if not base_url:
        return False
    if config.get("api_key"):
        return True
    # Self-hosted OpenAI-compatible servers often have no auth.
    local_hosts = ("localhost", "127.0.0.1", "host.docker.internal", "0.0.0.0")
    return any(host in base_url for host in local_hosts)


def profile_label(profile: str = "local") -> str:
    try:
        return str(_profile_config(profile).get("label") or profile)
    except ValueError:
        return profile


def available_profiles() -> list[dict]:
    """Configured profiles, for status/settings surfaces."""
    active = default_profile()
    if external_only():
        local_label = "Local model (disabled: external-only mode)"
    else:
        local_label = profile_label("local")
    profiles = [
        {
            "id": "local",
            "available": not external_only(),
            "label": local_label,
            "default": active == "local",
        }
    ]
    try:
        fallback = _fallback_config()
    except ValueError:
        fallback = {
            "label": "Fallback (misconfigured provider)",
            "base_url": "",
            "model": "",
        }
    profiles.append(
        {
            "id": "fallback",
            "available": profile_available("fallback"),
            "label": fallback["label"],
            "base_url": fallback["base_url"],
            "model": fallback["model"],
            "default": active == "fallback",
        }
    )
    for name in provider_profiles():
        try:
            config = _provider_config(name)
        except ValueError:
            continue
        profiles.append(
            {
                "id": config["id"],
                "available": profile_available(config["id"]),
                "label": config["label"],
                "base_url": config["base_url"],
                "model": config["model"],
                "default": config["id"] == active,
            }
        )
    return profiles


def _auth_headers(config: dict) -> dict[str, str]:
    key = str(config.get("api_key") or "").strip()
    if not key:
        return {}
    return {"Authorization": f"Bearer {key}"}


def _get_client(profile: str = "local") -> tuple[httpx.AsyncClient, dict]:
    config = _profile_config(profile)
    cache_key = (config["base_url"], config["api_key"])
    client = _clients.get(cache_key)
    if client is None or client.is_closed:
        # Never offer the platform mTLS identity to a third-party LLM host; the
        # verification context still trusts both the Strata CA and public roots.
        tls_kwargs = httpx_client_kwargs(
            include_client_cert=not is_external_llm_url(config["base_url"])
        )
        client = httpx.AsyncClient(
            base_url=config["base_url"],
            headers=_auth_headers(config),
            timeout=httpx.Timeout(connect=10.0, read=180.0, write=10.0, pool=10.0),
            **tls_kwargs,
        )
        _clients[cache_key] = client
    return client, config


async def close_client() -> None:
    for client in list(_clients.values()):
        if client and not client.is_closed:
            await client.aclose()
    _clients.clear()


def is_external_llm_url(base_url: str) -> bool:
    """Return True when base_url points to an external (non-local/non-cluster) LLM."""
    raw = str(base_url or "").strip()
    if not raw:
        return False
    host = (urlsplit(raw).hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal", "llm"}:
        return False
    if host.endswith(".svc.cluster.local") or host.endswith(".local"):
        return False
    return True


def _redact_messages(messages: list[dict]) -> list[dict]:
    redacted: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            redacted.append(msg)
            continue
        copy = dict(msg)
        content = copy.get("content")
        if isinstance(content, str):
            copy["content"] = redact_sensitive_text(content)
        elif isinstance(content, list):
            new_parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part_copy = dict(part)
                    part_copy["text"] = redact_sensitive_text(part_copy["text"])
                    new_parts.append(part_copy)
                else:
                    new_parts.append(part)
            copy["content"] = new_parts
        redacted.append(copy)
    return redacted


async def chat_completion(
    messages: list[dict],
    *,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    stream: bool = True,
    profile: str = "local",
    grammar: str | None = None,
    model_override: str | None = None,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> AsyncIterator[str] | str:
    client, config = _get_client(profile)
    effective_model = str(model_override or "").strip() or config["model"]
    outgoing_messages = (
        _redact_messages(messages)
        if is_external_llm_url(config.get("base_url", ""))
        else messages
    )
    payload: dict = {
        "model": effective_model,
        "messages": outgoing_messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
    extra = config.get("extra") or {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            # Request-level options win over provider defaults.
            payload.setdefault(key, value)
    if grammar and config.get("supports_grammar"):
        # llama.cpp extension: mask tokens that would violate the GBNF grammar.
        payload["grammar"] = grammar

    if not stream:
        t0 = time.perf_counter()
        resp = await client.post(config["chat_path"], json=payload)
        call_ms = (time.perf_counter() - t0) * 1000.0
        resp.raise_for_status()
        data = resp.json()
        message = (data.get("choices") or [{}])[0].get("message") or {}
        content = message.get("content")
        if content is None:
            content = message.get("reasoning_content") or ""
        text_out = str(content)
        collector = get_active_turn_stats()
        if collector is not None and isinstance(data, dict):
            parsed = _extract_usage_and_timings(data)
            collector.record_call(
                model=str(data.get("model") or effective_model),
                prompt_tokens=int(parsed["prompt_tokens"]),
                completion_tokens=int(parsed["completion_tokens"]),
                total_tokens=int(parsed["total_tokens"]),
                call_ms=call_ms,
                predicted_ms=float(parsed["predicted_ms"]),
                prompt_ms=float(parsed["prompt_ms"]),
                predicted_per_second=float(parsed["predicted_per_second"]),
                content_text=text_out,
                messages=outgoing_messages,
            )
        return text_out

    return _stream_tokens(
        client,
        config["chat_path"],
        payload,
        model_hint=str(effective_model),
        messages=outgoing_messages,
    )


async def chat_completion_with_tools(
    messages: list[dict],
    *,
    tools: list[dict],
    tool_choice: str = "auto",
    temperature: float = 0.7,
    max_tokens: int = 2048,
    profile: str = "local",
    model_override: str | None = None,
) -> tuple[str, list[dict]]:
    """Non-streaming chat completion returning (text_content, raw_openai_tool_calls)."""
    client, config = _get_client(profile)
    effective_model = str(model_override or "").strip() or config["model"]
    outgoing_messages = (
        _redact_messages(messages)
        if is_external_llm_url(config.get("base_url", ""))
        else messages
    )
    payload: dict = {
        "model": effective_model,
        "messages": outgoing_messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        "tools": tools,
        "tool_choice": tool_choice,
    }
    extra = config.get("extra") or {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            payload.setdefault(key, value)

    t0 = time.perf_counter()
    resp = await client.post(config["chat_path"], json=payload)
    call_ms = (time.perf_counter() - t0) * 1000.0
    resp.raise_for_status()
    data = resp.json()
    message = (data.get("choices") or [{}])[0].get("message") or {}
    content = message.get("content")
    if content is None:
        content = ""
    text_out = str(content)
    tool_calls = message.get("tool_calls") or []
    if not isinstance(tool_calls, list):
        tool_calls = []

    collector = get_active_turn_stats()
    if collector is not None and isinstance(data, dict):
        parsed = _extract_usage_and_timings(data)
        collector.record_call(
            model=str(data.get("model") or effective_model),
            prompt_tokens=int(parsed["prompt_tokens"]),
            completion_tokens=int(parsed["completion_tokens"]),
            total_tokens=int(parsed["total_tokens"]),
            call_ms=call_ms,
            predicted_ms=float(parsed["predicted_ms"]),
            prompt_ms=float(parsed["prompt_ms"]),
            predicted_per_second=float(parsed["predicted_per_second"]),
            content_text=text_out,
            messages=outgoing_messages,
        )
    return text_out, tool_calls


async def _stream_tokens(
    client: httpx.AsyncClient,
    chat_path: str,
    payload: dict,
    *,
    model_hint: str = "",
    messages: list[dict] | None = None,
) -> AsyncIterator[str]:
    collector = get_active_turn_stats()
    stream_payload = dict(payload)
    # Request usage/timings chunk on local llama.cpp when streaming
    if collector is not None and not is_external_llm_url(str(client.base_url)):
        stream_payload.setdefault("stream_options", {"include_usage": True})

    t0 = time.perf_counter()
    first_token_at: float | None = None
    streamed_parts: list[str] = []
    usage_meta: dict[str, float | int] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "predicted_ms": 0.0,
        "prompt_ms": 0.0,
        "predicted_per_second": 0.0,
    }
    resolved_model = model_hint

    try:
        async with client.stream("POST", chat_path, json=stream_payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                    if isinstance(chunk, dict):
                        if chunk.get("model"):
                            resolved_model = str(chunk["model"])
                        if "usage" in chunk or "timings" in chunk:
                            parsed = _extract_usage_and_timings(chunk)
                            for k, v in parsed.items():
                                if v:
                                    usage_meta[k] = v
                        choices = chunk.get("choices") or []
                        if choices:
                            delta = choices[0].get("delta", {})
                            content = delta.get("content")
                            if content:
                                if first_token_at is None:
                                    first_token_at = time.perf_counter()
                                streamed_parts.append(content)
                                yield content
                except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                    continue
    finally:
        if collector is not None and (streamed_parts or usage_meta["completion_tokens"]):
            end_t = time.perf_counter()
            total_ms = (end_t - t0) * 1000.0
            gen_ms = (
                float(usage_meta["predicted_ms"])
                if usage_meta["predicted_ms"]
                else (
                    (end_t - first_token_at) * 1000.0
                    if first_token_at is not None and (end_t - first_token_at) > 0.005
                    else total_ms
                )
            )
            collector.record_call(
                model=resolved_model,
                prompt_tokens=int(usage_meta["prompt_tokens"]),
                completion_tokens=int(usage_meta["completion_tokens"]),
                total_tokens=int(usage_meta["total_tokens"]),
                call_ms=total_ms,
                predicted_ms=gen_ms,
                prompt_ms=float(usage_meta["prompt_ms"]),
                predicted_per_second=float(usage_meta["predicted_per_second"]),
                content_text="".join(streamed_parts),
                messages=messages,
            )


async def check_health() -> bool:
    # Hosted OpenAI-compatible providers expose /v1/models but not /health;
    # the local llama.cpp server exposes /health.
    try:
        client, config = _get_client()
        if config["id"] == "local":
            probes = ("/health", config["models_path"])
        else:
            probes = (config["models_path"],)
        for path in probes:
            try:
                resp = await client.get(path)
            except Exception:
                continue
            if resp.status_code < 500:
                return True
        return False
    except Exception:
        return False


async def list_models(profile: str = "local") -> list[dict] | None:
    """Query the OpenAI-compatible models endpoint.

    Returns list of {id, ...} dicts or None on failure.
    """
    try:
        client, config = _get_client(profile)
        resp = await client.get(config["models_path"])
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data.get("data", [])
    except ValueError:
        return None
    except Exception:
        logger.debug("Failed to list LLM models", exc_info=True)
        return None


def hybrid_enabled() -> bool:
    return llm_mode() == LLM_MODE_HYBRID


def fallback_ready() -> bool:
    """True when the external provider is configured for the active mode."""
    return llm_mode() in (LLM_MODE_HYBRID, LLM_MODE_EXTERNAL) and profile_available(
        external_profile()
    )


def hybrid_after_rounds() -> int:
    try:
        return max(1, int(get_runtime("llm_hybrid_after_rounds") or 3))
    except (TypeError, ValueError):
        return 3


def max_tool_rounds() -> int:
    try:
        return max(1, int(get_runtime("llm_max_tool_rounds") or 5))
    except (TypeError, ValueError):
        return 5
