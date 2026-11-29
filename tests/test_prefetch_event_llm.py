from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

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


class PrefetchModeTest(unittest.TestCase):
    def test_resolve_prefetch_llm_mode_defaults_local(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PREFETCH_LLM_MODE", None)
            self.assertEqual(resolve_prefetch_llm_mode(), "local")

            os.environ["PREFETCH_LLM_MODE"] = "external"
            self.assertEqual(resolve_prefetch_llm_mode(), "external")

            os.environ["PREFETCH_LLM_MODE"] = "hybrid"
            self.assertEqual(resolve_prefetch_llm_mode(), "hybrid")

            os.environ["PREFETCH_LLM_MODE"] = "unknown_mode"
            self.assertEqual(resolve_prefetch_llm_mode(), "local")


class ClosedMenuTest(unittest.TestCase):
    def test_closed_menu_rejects_hallucinated_ids_and_sorts(self):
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
        self.assertEqual([p.candidate.id for p in preds], ["tpl_44f0", "tpl_8c11"])
        self.assertEqual(preds[0].confidence, 0.91)
        self.assertEqual(preds[1].confidence, 0.72)

        self.assertEqual(parse_and_validate_predictions("not json at all", cands), [])

    def test_build_closed_menu_messages_redacts_secrets(self):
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
        self.assertEqual(len(msgs), 2)
        self.assertNotIn("super_secret_token_12345", msgs[1]["content"])


class EventLLMPredictorTest(unittest.IsolatedAsyncioTestCase):
    async def test_event_llm_predictor_modes_and_hybrid_fallback(self):
        cands = _sample_candidates()
        ev = EventContext(
            tenant="payments",
            timestamp_utc="2026-11-29T09:05:00Z",
            trigger="alert_firing",
            alert_name="CheckoutHighLatency",
            affected_service="checkout",
        )

        calls: list[str] = []

        async def fake_chat_completion(messages, *, profile="local", **kwargs):
            calls.append(profile)
            if profile == "local":
                raise RuntimeError("ollama offline")
            return json.dumps(
                {"predictions": [{"id": "tpl_44f0", "confidence": 0.88, "window_sec": 3600, "reason": "alert"}]}
            )

        with patch.dict(os.environ, {"LLM_FALLBACK_PROVIDER": "openai"}, clear=False):
            predictor = EventLLMPredictor(mode="hybrid")
            with (
                patch("app.prefetch.event_llm.external_profile", return_value="provider:openai"),
                patch("app.prefetch.event_llm.chat_completion", side_effect=fake_chat_completion),
            ):
                preds = await predictor.predict(ev, cands)

        self.assertEqual(calls, ["local", "provider:openai"])
        self.assertEqual(len(preds), 1)
        self.assertEqual(preds[0].candidate.id, "tpl_44f0")

    async def test_submit_to_doctor_posts_candidates(self):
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

        self.assertEqual(res["warmed"], 1)
        self.assertEqual(captured["url"], "http://doctor-query:18080/v1/prefetch/candidates")
        self.assertEqual(captured["auth"], "Bearer svc-tok")
        self.assertEqual(captured["body"]["candidates"][0]["brain"], "event_llm")
        self.assertEqual(captured["body"]["candidates"][0]["templateHash"], "tpl_44f0")


if __name__ == "__main__":
    unittest.main()
