from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.prefetch.event_llm import (  # noqa: E402
    EventContext,
    EventLLMPredictor,
    RecentMiss,
    TemplateCandidate,
    build_closed_menu_messages,
    parse_and_validate_predictions,
    resolve_prefetch_llm_mode,
)


def _sample_candidates() -> list[TemplateCandidate]:
    return [
        TemplateCandidate(
            id="tpl_44f0",
            template='histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{service="checkout"}[5m])))',
            window_sec=3600,
            avg_duration_ms=840.0,
        ),
        TemplateCandidate(
            id="tpl_8c11",
            template='sum(rate(db_pool_wait_seconds_total{service="checkout"}[5m]))',
            window_sec=3600,
            avg_duration_ms=420.0,
        ),
    ]


def test_resolve_prefetch_llm_mode_defaults_local(monkeypatch):
    monkeypatch.delenv("PREFETCH_LLM_MODE", raising=False)
    assert resolve_prefetch_llm_mode() == "local"

    monkeypatch.setenv("PREFETCH_LLM_MODE", "external")
    assert resolve_prefetch_llm_mode() == "external"

    monkeypatch.setenv("PREFETCH_LLM_MODE", "hybrid")
    assert resolve_prefetch_llm_mode() == "hybrid"

    monkeypatch.setenv("PREFETCH_LLM_MODE", "unknown_mode")
    assert resolve_prefetch_llm_mode() == "local"


def test_closed_menu_rejects_hallucinated_ids_and_sorts():
    cands = _sample_candidates()
    raw = """```json
    {
      "predictions": [
        {"id": "tpl_invented_999", "confidence": 0.99, "window_sec": 3600, "reason": "hallucinated"},
        {"id": "tpl_8c11", "confidence": 0.72, "window_sec": 3600, "reason": "db wait"},
        {"id": "tpl_44f0", "confidence": 0.91, "window_sec": 3600, "reason": "p99 latency"},
        {"id": "tpl_44f0", "confidence": 0.10, "window_sec": 3600, "reason": "duplicate"}
      ]
    }
    ```"""
    preds = parse_and_validate_predictions(raw, cands, max_k=5)
    assert [p.candidate.id for p in preds] == ["tpl_44f0", "tpl_8c11"]
    assert preds[0].confidence == 0.91
    assert preds[1].confidence == 0.72

    assert parse_and_validate_predictions("not json at all", cands) == []


def test_build_closed_menu_messages_redacts_secrets():
    ev = EventContext(
        tenant="payments",
        timestamp_utc="2026-11-29T09:05:00Z",
        trigger="alert_firing",
        alert_name="CheckoutHighLatency",
        affected_service="checkout",
        summary="Authorization: Bearer super_secret_token_12345",
    )
    msgs = build_closed_menu_messages(
        ev,
        _sample_candidates(),
        [RecentMiss(predicted=["tpl_91a2"], actual=["tpl_44f0"], when="10m ago")],
    )
    assert len(msgs) == 2
    assert "super_secret_token_12345" not in msgs[1]["content"]


@pytest.mark.anyio
async def test_event_llm_predictor_modes_and_hybrid_fallback(monkeypatch):
    cands = _sample_candidates()
    ev = EventContext(
        tenant="payments",
        timestamp_utc="2026-11-29T09:05:00Z",
        trigger="alert_firing",
        alert_name="CheckoutHighLatency",
        affected_service="checkout",
    )

    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "openai")
    calls: list[str] = []

    async def fake_chat_completion(messages, *, profile="local", **kwargs):
        calls.append(profile)
        if profile == "local":
            raise RuntimeError("ollama offline")
        return json.dumps(
            {"predictions": [{"id": "tpl_44f0", "confidence": 0.88, "window_sec": 3600, "reason": "alert"}]}
        )

    predictor = EventLLMPredictor(mode="hybrid")
    with (
        patch("app.prefetch.event_llm.external_profile", return_value="provider:openai"),
        patch("app.prefetch.event_llm.chat_completion", side_effect=fake_chat_completion),
    ):
        preds = await predictor.predict(ev, cands)

    assert calls == ["local", "provider:openai"]
    assert len(preds) == 1
    assert preds[0].candidate.id == "tpl_44f0"


@pytest.mark.anyio
async def test_submit_to_doctor_posts_candidates():
    cands = _sample_candidates()
    preds = parse_and_validate_predictions(
        json.dumps({"predictions": [{"id": "tpl_44f0", "confidence": 0.9, "window_sec": 3600, "reason": "alert"}]}),
        cands,
    )

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"warmed": 1, "shadowed": 0, "skipped": 0, "failed": 0})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        res = await EventLLMPredictor().submit_to_doctor(
            preds,
            tenant="payments",
            doctor_url="http://doctor-query:18080",
            token="svc-tok",
            client=client,
        )

    assert res["warmed"] == 1
    assert captured["url"] == "http://doctor-query:18080/v1/prefetch/candidates"
    assert captured["auth"] == "Bearer svc-tok"
    assert captured["body"]["candidates"][0]["brain"] == "event_llm"
    assert captured["body"]["candidates"][0]["templateHash"] == "tpl_44f0"
