from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx

# Ensure the standalone prefetcher repo is importable in local dev/test
# checkouts when it is not installed into site-packages. The monorepo layout
# puts it next to the agent checkout; CI checks it out inside the repo root.
_PREFETCHER_CANDIDATES = (
    Path(__file__).resolve().parents[4] / "prefetcher" / "python",
    Path(__file__).resolve().parents[3] / "prefetcher" / "python",
)
for _candidate in _PREFETCHER_CANDIDATES:
    if not _candidate.is_dir():
        continue
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
    _existing_pkg = sys.modules.get("prefetcher")
    if _existing_pkg is not None and getattr(_existing_pkg, "__file__", None) is None:
        sys.modules.pop("prefetcher", None)
    break

from prefetcher.event_llm import (  # noqa: E402
    EventContext,
    EventLLMPredictor as _CoreEventLLMPredictor,
    EventPrediction,
    RecentMiss,
    TemplateCandidate,
    build_closed_menu_messages as _core_build_messages,
    parse_and_validate_predictions as _core_parse_predictions,
)

from app.agent.guardrails import redact_sensitive_text  # noqa: E402
from app.llm.client import (  # noqa: E402
    LLM_MODES,
    LLM_MODE_EXTERNAL,
    LLM_MODE_HYBRID,
    LLM_MODE_LOCAL,
    chat_completion,
    external_profile,
    llm_mode,
)

logger = logging.getLogger(__name__)


def resolve_prefetch_llm_mode(override: str | None = None) -> str:
    """Resolve the LLM provider mode for Brain 2 (`local`, `external`, `hybrid`)."""
    raw = (override if override is not None else os.getenv("PREFETCH_LLM_MODE", "")).strip().lower()
    if raw == "auto":
        return llm_mode()
    if raw in LLM_MODES:
        return raw
    if raw:
        logger.warning("Unknown PREFETCH_LLM_MODE %r; falling back to %s", raw, LLM_MODE_LOCAL)
    return LLM_MODE_LOCAL


def build_closed_menu_messages(
    event: EventContext,
    candidates: list[TemplateCandidate],
    recent_misses: list[RecentMiss] | None = None,
    *,
    max_k: int = 5,
) -> list[dict[str, str]]:
    return _core_build_messages(
        event,
        candidates,
        recent_misses,
        max_k=max_k,
        redact_fn=redact_sensitive_text,
    )


def parse_and_validate_predictions(
    raw_text: str,
    candidates: list[TemplateCandidate],
    *,
    max_k: int = 5,
) -> list[EventPrediction]:
    return _core_parse_predictions(
        raw_text,
        candidates,
        max_k=max_k,
        redact_fn=redact_sensitive_text,
    )


class EventLLMPredictor:
    """Strata adapter around standalone `prefetcher.EventLLMPredictor`."""

    def __init__(self, mode: str | None = None) -> None:
        self._mode_override = mode

    def effective_mode(self) -> str:
        return resolve_prefetch_llm_mode(self._mode_override)

    async def predict(
        self,
        event: EventContext,
        candidates: list[TemplateCandidate],
        recent_misses: list[RecentMiss] | None = None,
        *,
        max_k: int = 5,
        mode: str | None = None,
    ) -> list[EventPrediction]:
        active_mode = resolve_prefetch_llm_mode(mode if mode is not None else self._mode_override)
        if active_mode == LLM_MODE_EXTERNAL:
            profiles = [external_profile()]
        elif active_mode == LLM_MODE_HYBRID:
            profiles = ["local", external_profile()]
        else:
            profiles = [LLM_MODE_LOCAL]

        async def _complete(messages: list[dict[str, str]], profile: str) -> str:
            raw = await chat_completion(
                messages,
                temperature=0.1,
                max_tokens=512,
                stream=False,
                profile=profile,
            )
            return str(raw)

        core = _CoreEventLLMPredictor(_complete, redact_fn=redact_sensitive_text)
        return await core.predict_with_profiles(
            event,
            candidates,
            profiles,
            recent_misses,
            max_k=max_k,
        )

    async def submit_to_doctor(
        self,
        predictions: list[EventPrediction],
        *,
        tenant: str,
        doctor_url: str,
        token: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        return await _CoreEventLLMPredictor.submit_candidates(
            predictions,
            tenant=tenant,
            target_url=doctor_url,
            endpoint_path="/v1/prefetch/candidates",
            token=token,
            client=client,
        )
