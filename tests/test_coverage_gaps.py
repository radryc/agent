import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent.contracts import (  # noqa: E402
    ApprovalRequestEvent,
    CausalStep,
    ChangeCorrelation,
    CrewStepEvent,
    DeepLink,
    EvidenceRecord,
    FollowUpAction,
    GoldenSignalCoverage,
    IncidentVerdict,
    ObservabilityGap,
    RootCauseCandidate,
    SignalContribution,
    SLOImpact,
    SteveProposalReport,
    TelemetryReport,
    TimelineItem,
    TopologyReport,
    VerdictEvent,
)
from app.llm.grammar import TOOL_CALL_GRAMMAR, tool_call_grammar  # noqa: E402
from app.llm.presets import LLM_MODEL_PRESETS, get_preset, preset_for_model  # noqa: E402
from app.models.schemas import (  # noqa: E402
    AgentInfo,
    ChatRequest,
    ChatResponse,
    HealthResponse,
    Message,
    Session,
    SessionUpdate,
    WSMessage,
)
from app.nightwatch.doctor import DoctorClient  # noqa: E402
from app.nightwatch.guardian import GuardianClient, NightwatchUpstreamError  # noqa: E402
from app.nightwatch.llm import _extract_json, _validate, assess  # noqa: E402
try:  # prometheus_client is a runtime dependency but may be absent in a minimal dev venv.
    from app.telemetry.metrics import MetricsMiddleware, render_metrics  # noqa: E402
except ModuleNotFoundError:  # pragma: no cover - environment dependent
    MetricsMiddleware = None
    render_metrics = None


class SchemaModelsTest(unittest.TestCase):
    def test_message_and_session_defaults(self):
        message = Message(role="user", content="hello")
        self.assertTrue(message.id)
        self.assertEqual(message.session_id, "")
        self.assertIsNotNone(message.created_at)

        session = Session()
        self.assertEqual(session.title, "New Chat")
        self.assertTrue(session.id)
        self.assertEqual(session.messages, [])

    def test_request_and_response_models(self):
        req = ChatRequest(message="hi")
        self.assertIsNone(req.session_id)
        resp = ChatResponse(message=Message(role="assistant", content="ok"), session_id="s1")
        self.assertEqual(resp.session_id, "s1")
        self.assertEqual(SessionUpdate(title="new").title, "new")
        self.assertEqual(AgentInfo(name="a", system_prompt="p").model, "gemma-4-E4B-it-GGUF (Q4_K_M)")
        self.assertEqual(HealthResponse(status="ok", llm="ready").version, "0.1.0")

    def test_ws_message(self):
        msg = WSMessage(type="token", data={"t": "x"}, session_id="s")
        self.assertEqual(msg.type, "token")
        self.assertEqual(msg.data, {"t": "x"})


class ContractModelsTest(unittest.TestCase):
    def test_evidence_and_signal_contracts(self):
        evidence = EvidenceRecord(kind="log", source="doctor", query="q", result_summary="ok")
        self.assertFalse(evidence.empty)
        self.assertEqual(evidence.metadata, {})

        signal = SignalContribution(signal="log_spike", summary="more errors", weight=0.5)
        self.assertEqual(signal.evidence_ids, [])
        step = CausalStep(stage="change", summary="deploy")
        self.assertIsNone(step.timestamp)
        item = TimelineItem(ts="t0", kind="rollout", title="deploy")
        self.assertEqual(item.severity, "info")
        change = ChangeCorrelation(intent="api")
        self.assertFalse(change.rollback)
        slo = SLOImpact(slo_id="slo-1")
        self.assertEqual(slo.objective, 0.0)
        link = DeepLink(label="Doctor", product="doctor", path="/x")
        self.assertEqual(link.product, "doctor")
        follow = FollowUpAction(label="go", prompt="investigate")
        self.assertEqual(follow.persona, "otto")

    def test_report_models(self):
        gap = ObservabilityGap(
            title="t", category="metrics", rationale="r", proposed_change="c", target="x"
        )
        self.assertEqual(gap.confidence, 0.8)
        telemetry = TelemetryReport(partition="p", observability_gaps=[gap])
        self.assertEqual(len(telemetry.observability_gaps), 1)
        topology = TopologyReport(partition="p")
        self.assertEqual(topology.health_status, "unknown")

        candidate = RootCauseCandidate(partition="p", service="s", rationale="r")
        self.assertEqual(candidate.relation, "")
        coverage = GoldenSignalCoverage(signal="latency", covered=False)
        self.assertEqual(coverage.status, "gap")

        verdict = IncidentVerdict(
            summary="s",
            root_cause_partition="p",
            root_cause_service="svc",
            candidates=[candidate],
            golden_signals=[coverage],
        )
        self.assertEqual(verdict.recommended_action, "none")
        self.assertFalse(verdict.cross_partition)

        proposal = SteveProposalReport()
        self.assertEqual(proposal.unified_diff, "")

    def test_event_contracts(self):
        step = CrewStepEvent(
            agent_id="rca_correlator",
            agent_name="RCA",
            task_name="task",
            status="started",
            ts="t0",
        )
        self.assertEqual(step.type, "crew_step")
        verdict = IncidentVerdict(
            summary="s", root_cause_partition="p", root_cause_service="svc"
        )
        event = VerdictEvent(verdict=verdict)
        self.assertEqual(event.type, "verdict")
        approval = ApprovalRequestEvent(
            id="a1", tool="guardian_reconcile", rationale="why"
        )
        self.assertEqual(approval.type, "approval_required")
        self.assertEqual(approval.args, {})


class LlmPresetsTest(unittest.TestCase):
    def test_get_preset(self):
        preset = get_preset(" QWEN3.5-9B ")
        self.assertIsNotNone(preset)
        self.assertEqual(preset["id"], "qwen3.5-9b")
        # A copy is returned so callers cannot mutate the module table.
        preset["id"] = "mutated"
        self.assertEqual(get_preset("qwen3.5-9b")["id"], "qwen3.5-9b")
        self.assertIsNone(get_preset(""))
        self.assertIsNone(get_preset("missing"))

    def test_preset_for_model(self):
        preset = preset_for_model("Gemma-4-E4B-it")
        self.assertIsNotNone(preset)
        self.assertEqual(preset["id"], "gemma4-e4b")
        self.assertIsNone(preset_for_model(""))
        self.assertIsNone(preset_for_model("unknown-model"))

    def test_preset_ids_unique(self):
        ids = [item["id"] for item in LLM_MODEL_PRESETS]
        self.assertEqual(len(ids), len(set(ids)))


class NightwatchLlmParseTest(unittest.TestCase):
    def test_extract_json_variants(self):
        self.assertEqual(_extract_json('{"a": 1}'), {"a": 1})
        fenced = '```json\n{"a": 1}\n```'
        self.assertEqual(_extract_json(fenced), {"a": 1})
        self.assertEqual(_extract_json("prefix {\"a\": 1} suffix"), {"a": 1})
        self.assertIsNone(_extract_json("no json here"))
        self.assertIsNone(_extract_json("{broken"))
        self.assertIsNone(_extract_json("[1, 2]"))

    def test_validate_defaults_and_clamping(self):
        result = _validate({})
        self.assertEqual(result["recommended_action"], "none")
        self.assertEqual(result["root_cause_candidate"]["confidence"], 0.0)
        self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(result["improvements"], [])

        result = _validate(
            {
                "root_cause_candidate": {"partition": " p ", "service": " svc ", "confidence": 5},
                "recommended_action": "BOGUS",
                "cross_partition": True,
                "evidence_ids": ["e1"],
                "escalate": 1,
            }
        )
        self.assertEqual(result["root_cause_candidate"]["confidence"], 1.0)
        self.assertEqual(result["root_cause_candidate"]["partition"], "p")
        self.assertEqual(result["recommended_action"], "handoff")
        self.assertTrue(result["cross_partition"])
        self.assertTrue(result["escalate"])
        self.assertEqual(result["recommended_target"], "svc")

        result = _validate({"root_cause_candidate": {}, "recommended_action": "scale"})
        self.assertEqual(result["recommended_action"], "scale")
        self.assertEqual(result["recommended_target"], "")

    def test_validate_bad_types(self):
        result = _validate(
            {
                "root_cause_candidate": "nope",
                "recommended_action": 5,
                "evidence_ids": "nope",
                "improvements": {"nope": 1},
                "confidence": "not-a-float",
            }
        )
        self.assertEqual(result["root_cause_candidate"]["service"], "")
        self.assertEqual(result["recommended_action"], "none")
        self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(result["improvements"], [])


class _MockClients(unittest.IsolatedAsyncioTestCase):
    def make_client(self, handler, cls):
        transport = httpx.MockTransport(handler)
        client = httpx.AsyncClient(transport=transport)
        return cls("http://doctor.test", client=client), client


class DoctorClientTest(_MockClients):
    async def test_alerts_shapes(self):
        payloads = {
            "/v1/alerts": [{"id": "a"}],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payloads[request.url.path])

        doctor, client = self.make_client(handler, DoctorClient)
        self.assertEqual(await doctor.alerts("p"), [{"id": "a"}])
        await client.aclose()

        def dict_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"alerts": [{"id": "b"}]})

        doctor, client = self.make_client(dict_handler, DoctorClient)
        self.assertEqual(await doctor.alerts(), [{"id": "b"}])
        await client.aclose()

        def bad_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"alerts": "nope"})

        doctor, client = self.make_client(bad_handler, DoctorClient)
        self.assertEqual(await doctor.alerts(), [])
        await client.aclose()

    async def test_slos_and_probes(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/slos"):
                return httpx.Response(200, json={"items": [{"id": "s"}]})
            if request.url.path.endswith("/v1/guardian/probes"):
                return httpx.Response(200, json={"probes": [
                    {"id": "p1", "partition": "a"},
                    {"id": "p2", "partition": "b"},
                    "junk",
                ]})
            return httpx.Response(200, json={"ok": True})

        doctor, client = self.make_client(handler, DoctorClient)
        self.assertEqual(await doctor.slos("a"), [{"id": "s"}])
        probes = await doctor.probes("a")
        self.assertEqual(probes["probes"], [{"id": "p1", "partition": "a"}])
        self.assertIn("probes", await doctor.probes())
        await client.aclose()

        def non_dict(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=["nope"])

        doctor, client = self.make_client(non_dict, DoctorClient)
        self.assertEqual(await doctor.slos("a"), ["nope"])
        self.assertEqual(await doctor.probes(), {"probes": []})
        self.assertEqual(await doctor.services_discover(), {})
        self.assertEqual(await doctor.metric("up"), {})
        await client.aclose()

    async def test_error_paths(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "boom"})

        doctor, client = self.make_client(handler, DoctorClient)
        with self.assertRaises(NightwatchUpstreamError) as ctx:
            await doctor.alerts()
        self.assertEqual(ctx.exception.status_code, 500)
        await client.aclose()

        def exploding(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        doctor, client = self.make_client(exploding, DoctorClient)
        with self.assertRaises(NightwatchUpstreamError):
            await doctor.alerts()
        await client.aclose()

    async def test_query_methods(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"result": []})

        doctor, client = self.make_client(handler, DoctorClient)
        start = datetime(2026, 11, 29, tzinfo=timezone.utc)
        end = datetime(2026, 11, 29, 1, tzinfo=timezone.utc)
        self.assertEqual(await doctor.metric("up"), {"result": []})
        self.assertEqual(await doctor.metric_range("up", start, end), {"result": []})
        self.assertEqual(await doctor.metric_exemplars("up", start, end), {"result": []})
        self.assertEqual(await doctor.logs("p", query="error", start=start, end=end), {"result": []})
        self.assertEqual(await doctor.logql_query_range("{}", start, end), {"result": []})
        self.assertEqual(await doctor.recent_traces("p", start=start, end=end), {"result": []})
        self.assertEqual(await doctor.traceql_search("{}", start, end), {"result": []})
        self.assertEqual(await doctor.trace_detail("t1"), {"result": []})
        self.assertEqual(await doctor.guardian_topology("p"), {"result": []})
        self.assertEqual(await doctor.guardian_events("p"), {"result": []})
        self.assertGreaterEqual(len(seen), 10)
        await client.aclose()

    async def test_close_only_owns_client(self):
        doctor = DoctorClient("http://doctor.test")
        await doctor.close()
        # A caller-supplied client is not closed by the wrapper.
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
        doctor = DoctorClient("http://doctor.test", client=client)
        await doctor.close()
        self.assertFalse(client.is_closed)
        await client.aclose()


class GuardianClientTest(_MockClients):
    async def test_fallback_and_shapes(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path == "/api/m2m/partitions":
                return httpx.Response(404)
            return httpx.Response(200, json={"partitions": [{"name": "p"}]})

        guardian, client = self.make_client(handler, GuardianClient)
        self.assertEqual(await guardian.list_partitions(), [{"name": "p"}])
        self.assertEqual(calls, ["/api/m2m/partitions", "/api/partitions"])
        await client.aclose()

        def list_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"name": "p"}])

        guardian, client = self.make_client(list_handler, GuardianClient)
        self.assertEqual(await guardian.list_partitions(), [{"name": "p"}])
        await client.aclose()

    async def test_all_methods(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        guardian, client = self.make_client(handler, GuardianClient)
        self.assertEqual(await guardian.partition_detail("p"), {"ok": True})
        self.assertEqual(await guardian.topology("p"), {"ok": True})
        self.assertEqual(await guardian.history("p"), {"ok": True})
        self.assertEqual(await guardian.rollouts("p"), {"ok": True})
        self.assertEqual(await guardian.intent_activity("p", "api"), {"ok": True})
        self.assertEqual(await guardian.pushers(), {"ok": True})
        await client.aclose()

    async def test_errors(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        guardian, client = self.make_client(handler, GuardianClient)
        with self.assertRaises(NightwatchUpstreamError) as ctx:
            await guardian._get("/x")
        self.assertEqual(ctx.exception.service, "guardian")
        await client.aclose()

        def all_missing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        guardian, client = self.make_client(all_missing, GuardianClient)
        with self.assertRaises(NightwatchUpstreamError):
            await guardian._get_first(["/a", "/b"])
        await client.aclose()

        guardian, client = self.make_client(all_missing, GuardianClient)
        with self.assertRaises(NightwatchUpstreamError):
            await guardian._get_first([])
        await client.aclose()


@unittest.skipIf(MetricsMiddleware is None, "prometheus_client is not installed")
class MetricsMiddlewareTest(unittest.TestCase):
    def test_middleware_and_render(self):
        async def ok(request: Request) -> Response:
            return Response("ok")

        async def boom(request: Request) -> Response:
            raise RuntimeError("boom")

        app = Starlette(
            routes=[
                Route("/ok", ok),
                Route("/boom", boom),
                Route("/metrics", lambda request: render_metrics()),
            ]
        )
        app.add_middleware(MetricsMiddleware)

        with TestClient(app, raise_server_exceptions=False) as client:
            self.assertEqual(client.get("/ok").status_code, 200)
            response = client.get("/metrics")
            self.assertEqual(response.status_code, 200)
            self.assertIn("agent_http_requests_total", response.text)
            self.assertEqual(client.get("/boom").status_code, 500)


class GrammarTest(unittest.TestCase):
    def test_tool_call_grammar_override(self):
        self.assertEqual(tool_call_grammar(), TOOL_CALL_GRAMMAR)
        self.assertEqual(tool_call_grammar("  custom  "), "custom")
        self.assertEqual(tool_call_grammar(""), TOOL_CALL_GRAMMAR)


class NightwatchAssessTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_returns_empty(self):
        from unittest.mock import patch

        with patch("app.nightwatch.llm.settings") as settings:
            settings.nightwatch_llm_enabled = False
            self.assertEqual(await assess({}), {})

    async def test_valid_assessment_filters_citations(self):
        from unittest.mock import AsyncMock, patch

        raw = json.dumps(
            {
                "summary": "shift note",
                "root_cause_candidate": {
                    "partition": "p",
                    "service": "svc",
                    "confidence": 0.7,
                },
                "recommended_action": "ack",
                "evidence_ids": ["e1", "bogus"],
            }
        )
        pack = {"evidence": [{"id": "e1"}, {"id": "e2"}, "junk"]}
        with patch("app.nightwatch.llm.settings") as settings, patch(
            "app.nightwatch.llm.chat_completion", new=AsyncMock(return_value=raw)
        ):
            settings.nightwatch_llm_enabled = True
            settings.nightwatch_llm_profile = "local"
            result = await assess(pack)

        self.assertEqual(result["summary"], "shift note")
        self.assertEqual(result["evidence_ids"], ["e1"])
        self.assertEqual(result["root_cause_candidate"]["confidence"], 0.7)
        self.assertFalse(result["escalate"])

    async def test_missing_citations_escalates(self):
        from unittest.mock import AsyncMock, patch

        raw = json.dumps(
            {
                "summary": "weak",
                "root_cause_candidate": {"partition": "p", "service": "s", "confidence": 0.9},
                "recommended_action": "none",
                "evidence_ids": ["bogus"],
                "escalation_reason": "uncertain",
            }
        )
        with patch("app.nightwatch.llm.settings") as settings, patch(
            "app.nightwatch.llm.chat_completion", new=AsyncMock(return_value=raw)
        ):
            settings.nightwatch_llm_enabled = True
            settings.nightwatch_llm_profile = "local"
            result = await assess({"evidence": []})

        self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(result["root_cause_candidate"]["confidence"], 0.0)
        self.assertTrue(result["escalate"])
        self.assertIn("no valid evidence citations", result["escalation_reason"])

    async def test_invalid_response_returns_empty(self):
        from unittest.mock import AsyncMock, patch

        with patch("app.nightwatch.llm.settings") as settings, patch(
            "app.nightwatch.llm.chat_completion", new=AsyncMock(return_value="not json")
        ):
            settings.nightwatch_llm_enabled = True
            settings.nightwatch_llm_profile = "local"
            self.assertEqual(await assess({}), {})

        with patch("app.nightwatch.llm.settings") as settings, patch(
            "app.nightwatch.llm.chat_completion", new=AsyncMock(return_value=42)
        ):
            settings.nightwatch_llm_enabled = True
            settings.nightwatch_llm_profile = "local"
            self.assertEqual(await assess({}), {})
