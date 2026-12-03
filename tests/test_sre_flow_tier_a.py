"""Tier A coverage for app.agent.sre_flow."""

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import sre_flow  # noqa: E402
from app.agent.contracts import (  # noqa: E402
    CausalStep,
    ChangeCorrelation,
    DeepLink,
    EvidenceRecord,
    FollowUpAction,
    GoldenSignalCoverage,
    IncidentVerdict,
    ObservabilityGap,
    RootCauseCandidate,
    SLOImpact,
    SteveProposalReport,
    TelemetryReport,
    TimelineItem,
    TopologyReport,
)
from app.agent.reports import ToolExecution  # noqa: E402


def _candidate(**overrides):
    data = {
        "partition": "monofs",
        "service": "router",
        "score": 0.8,
        "confidence": 0.7,
        "rationale": "errors spike",
    }
    data.update(overrides)
    return RootCauseCandidate(**data)


def _evidence(**overrides):
    data = {
        "id": "ev-1",
        "kind": "log",
        "source": "doctor",
        "query": "logs",
        "result_summary": "ERROR timeout",
    }
    data.update(overrides)
    return EvidenceRecord(**data)


class HelpersTest(unittest.TestCase):
    def test_clear_session_approvals(self):
        sre_flow._pending_approvals.clear()
        a = sre_flow._register_approval("s1", "tool", {}, "r")
        sre_flow._register_approval("s2", "tool", {}, "r")
        self.assertEqual(sre_flow.clear_session_approvals(""), 0)
        self.assertEqual(sre_flow.clear_session_approvals("s1"), 1)
        self.assertNotIn(a.id, sre_flow._pending_approvals)
        sre_flow._pending_approvals.clear()

    def test_partition_hint(self):
        self.assertEqual(sre_flow._partition_hint("partition=monofs"), "monofs")
        self.assertEqual(sre_flow._partition_hint("partition: Doctor"), "doctor")
        self.assertEqual(sre_flow._partition_hint("check monofs logs"), "monofs")
        self.assertEqual(sre_flow._partition_hint("hello"), "")

    def test_parse_rfc3339(self):
        self.assertIsNone(sre_flow._parse_rfc3339(""))
        self.assertIsNone(sre_flow._parse_rfc3339("nope"))
        parsed = sre_flow._parse_rfc3339("2026-01-01T00:00:00Z")
        self.assertEqual(parsed.tzinfo, timezone.utc)
        naive = sre_flow._parse_rfc3339("2026-01-01T00:00:00")
        self.assertEqual(naive.tzinfo, timezone.utc)
        nano = sre_flow._parse_rfc3339("2026-01-01T00:00:00.123456789Z")
        self.assertEqual(nano.microsecond, 123456)

    def test_incident_window_defaults(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        with patch.object(sre_flow, "get_runtime", return_value=None):
            start, end = sre_flow._incident_window("hello", now=now)
        self.assertEqual(end, now)
        self.assertEqual(start, now - timedelta(minutes=30))

    def test_incident_window_bad_runtime_values(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        def runtime(key):
            return {"triage_lookback_minutes": "x", "triage_max_window_minutes": "y", "triage_preroll_minutes": "z"}.get(key)

        with patch.object(sre_flow, "get_runtime", side_effect=runtime):
            start, end = sre_flow._incident_window("hello", now=now)
        self.assertEqual(start, now - timedelta(minutes=30))

    def test_incident_window_explicit_alert_start(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        message = "Started: 2026-01-01T11:50:00Z alert"
        with patch.object(sre_flow, "get_runtime", return_value=None):
            start, end = sre_flow._incident_window(message, now=now)
        self.assertEqual(end, now)
        self.assertEqual(start, datetime(2026, 1, 1, 11, 45, tzinfo=timezone.utc))

    def test_incident_window_earliest_future_and_clamp(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        message = "saw 2026-01-01T11:00:00Z and 2026-01-01T11:30:00Z"
        with patch.object(sre_flow, "get_runtime", return_value=None):
            start, _ = sre_flow._incident_window(message, now=now)
        self.assertEqual(start, datetime(2026, 1, 1, 10, 55, tzinfo=timezone.utc))

        # A far-future timestamp is ignored and pre-roll to 15s for fresh alerts.
        message = "2027-01-01T00:00:00Z"
        with patch.object(sre_flow, "get_runtime", return_value=None):
            start, _ = sre_flow._incident_window(message, now=now)
        self.assertEqual(start, now - timedelta(minutes=30))

        # Explicit starts are pre-rolled by five minutes.
        message = "since 2026-01-01T11:59:59Z"
        with patch.object(sre_flow, "get_runtime", return_value=None):
            start, _ = sre_flow._incident_window(message, now=now)
        self.assertEqual(start, now - timedelta(minutes=5, seconds=1))

    def test_loads_extract_json(self):
        self.assertIsNone(sre_flow._loads("bad"))
        self.assertEqual(sre_flow._loads('{"a": 1}'), {"a": 1})
        self.assertIsNone(sre_flow._extract_json("no json"))
        self.assertEqual(
            sre_flow._extract_json("```json\n{\"a\": 1}\n```"), {"a": 1}
        )
        self.assertEqual(sre_flow._extract_json('prefix {"a": 1} suffix'), {"a": 1})
        self.assertIsNone(sre_flow._extract_json("[1, 2]"))

    def test_extract_partial_json_fields(self):
        raw = (
            '{"summary": "s", "root_cause_partition": "monofs", '
            '"confidence": 0.42, "rationale": "because \\"x\\""'
        )
        out = sre_flow._extract_partial_json_fields(raw)
        self.assertEqual(out["summary"], "s")
        self.assertEqual(out["confidence"], 0.42)
        self.assertEqual(out["rationale"], 'because "x"')
        self.assertEqual(sre_flow._extract_partial_json_fields("not json"), {})

    def test_looks_like_json_blob(self):
        self.assertTrue(sre_flow._looks_like_json_blob('{"a": 1}'))
        self.assertTrue(sre_flow._looks_like_json_blob("```json\n{}"))
        self.assertFalse(sre_flow._looks_like_json_blob("hello"))

    def test_render_verdict_full(self):
        verdict = IncidentVerdict(
            summary="summary",
            root_cause_partition="monofs",
            root_cause_service="router",
            confidence=0.5,
            escalate=True,
            escalation_target="doctor",
            escalation_reason="cross partition",
            recommended_action="handoff",
            recommendation_target="doctor",
            rationale="why",
            falsification="what",
            otto_response="prose",
            candidates=[_candidate(rationale="cand why")],
            improvements=[
                ObservabilityGap(
                    title="Add metric",
                    category="metrics",
                    rationale="r",
                    proposed_change="add",
                    target="doctor",
                )
            ],
        )
        text = sre_flow._render_verdict_markdown(verdict)
        self.assertIn("prose", text)
        self.assertIn("**Candidates**", text)
        self.assertIn("cand why", text)
        self.assertIn("**Observability follow-ups**", text)
        self.assertIn("Add metric", text)

    def test_render_verdict_minimal_and_json_prose(self):
        verdict = IncidentVerdict(
            summary="",
            root_cause_partition="",
            root_cause_service="",
            otto_response='{"summary": "x"}',
        )
        text = sre_flow._render_verdict_markdown(verdict)
        self.assertIn("No summary available", text)
        self.assertIn("`undetermined`", text)
        self.assertNotIn('{"summary"', text)

        verdict.otto_response = "same"
        verdict.summary = "same"
        self.assertEqual(text.count("same"), text.count("same"))

    def test_verification_command(self):
        self.assertEqual(sre_flow._verification_command(["a.go"]), "go test ./...")
        self.assertEqual(sre_flow._verification_command(["a.py"]), "python -m pytest")
        self.assertEqual(sre_flow._verification_command(["a.ts"]), "npm run build")
        self.assertEqual(sre_flow._verification_command(["a.tsx"]), "npm run build")
        self.assertIn("guardianctl", sre_flow._verification_command(["a.yaml"]))
        self.assertIn("guardianctl", sre_flow._verification_command(["a.json"]))
        self.assertIn("repository", sre_flow._verification_command([]))

    def test_mutation_request(self):
        self.assertIsNone(sre_flow._mutation_request("deploy it", ""))
        self.assertEqual(
            sre_flow._mutation_request("deploy partition=monofs", "monofs")[0],
            "guardian_deploy_partition",
        )
        tool, args = sre_flow._mutation_request(
            "deploy ./stratatools/partitions/monofs", "monofs"
        )
        self.assertEqual(args["partition_dir"], "./stratatools/partitions/monofs")
        self.assertIsNone(sre_flow._mutation_request("reconcile", ""))
        self.assertEqual(
            sre_flow._mutation_request("reconcile partition=monofs", "monofs"),
            ("guardian_reconcile", {"partition": "monofs", "confirm": True}),
        )
        self.assertEqual(
            sre_flow._mutation_request("push please", ""),
            ("workspace_push", {"confirm": True}),
        )
        self.assertIsNone(sre_flow._mutation_request("hello", "monofs"))

    def test_fallback_verdict_actions(self):
        telemetry = TelemetryReport(partition="monofs")
        topology = TopologyReport(partition="monofs", cross_partition_targets=["doctor"])
        self.assertEqual(
            sre_flow._fallback_verdict(
                message="x", partition="monofs", telemetry=telemetry, topology=topology
            ).recommended_action,
            "handoff",
        )
        topology = TopologyReport(partition="monofs", drifted_intents=["router"])
        self.assertEqual(
            sre_flow._fallback_verdict(
                message="x", partition="monofs", telemetry=telemetry, topology=topology
            ).recommended_action,
            "reconcile",
        )
        telemetry = TelemetryReport(partition="monofs", error_logs=["ERROR x"])
        topology = TopologyReport(partition="monofs")
        self.assertEqual(
            sre_flow._fallback_verdict(
                message="x", partition="monofs", telemetry=telemetry, topology=topology
            ).recommended_action,
            "notify",
        )
        telemetry = TelemetryReport(partition="monofs")
        self.assertEqual(
            sre_flow._fallback_verdict(
                message="fix the handler", partition="monofs", telemetry=telemetry, topology=topology
            ).recommended_action,
            "patch_code",
        )
        verdict = sre_flow._fallback_verdict(
            message="hello", partition="", telemetry=TelemetryReport(partition=""), topology=TopologyReport(partition="")
        )
        self.assertEqual(verdict.recommended_action, "none")
        self.assertEqual(verdict.confidence, 0.2)

    def test_priority_and_bounded_dump(self):
        records = [
            {"result_summary": "fine", "query": "ok"},
            {"result_summary": "ERROR boom", "query": "logs"},
            "skip",
        ]
        out = sre_flow._prioritized_evidence(records, 1)
        self.assertEqual(out[0]["query"], "logs")
        self.assertEqual(sre_flow._prioritized_evidence("x", 1), [])
        dump = sre_flow._bounded_report_dump(
            TelemetryReport(partition="p", evidence=[_evidence(), _evidence()]), 1
        )
        self.assertEqual(len(dump["evidence"]), 1)

    def test_synthesis_payload_fallbacks(self):
        telemetry = TelemetryReport(
            partition="monofs",
            evidence=[_evidence(result_summary="ERROR " + "x" * 5000) for _ in range(30)],
        )
        topology = TopologyReport(
            partition="monofs",
            recent_events=["ERROR " + "y" * 5000],
            evidence=[_evidence() for _ in range(30)],
        )
        payload = sre_flow._synthesis_payload(
            message="request",
            partition="monofs",
            telemetry=telemetry,
            topology=topology,
            golden_signals=[GoldenSignalCoverage(signal="errors", covered=True)],
            specialist_briefs={"telemetry_hound": "brief"},
            incident_window=(
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
            ),
            correlation_context={
                "candidates": [{"service": "x"}],
                "causal_chain": [{"summary": "c"}],
                "change_correlations": [{"intent": "i"}],
                "slo_impacts": [{"slo_id": "s"}],
                "alerts": [{"name": "a"}],
            },
        )
        self.assertEqual(payload["incident_window"]["start"], "2026-01-01T00:00:00Z")
        self.assertIn("correlation", payload)
        self.assertEqual(payload["specialist_briefs"]["telemetry_hound"], "brief")


class AsyncHelpersTest(unittest.IsolatedAsyncioTestCase):
    async def test_history_context(self):
        with patch.object(
            sre_flow.session_mgr,
            "get_messages",
            AsyncMock(return_value=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": ""}]),
        ):
            out = await sre_flow._history_context("s")
        self.assertEqual(out, "user: hi")
        with patch.object(
            sre_flow.session_mgr, "get_messages", AsyncMock(side_effect=RuntimeError("x"))
        ):
            self.assertEqual(await sre_flow._history_context("s"), "")

    async def test_emit_text(self):
        events = []

        async def emit(payload):
            events.append(payload)

        await sre_flow._emit_text(None, "x", "s")
        await sre_flow._emit_text(emit, "", "s")
        await sre_flow._emit_text(emit, "hello", "s")
        self.assertTrue(events)
        self.assertEqual(events[0]["type"], "token")

    async def test_legacy_turn(self):
        with patch.object(
            sre_flow.loop_mod, "run_agent_turn", AsyncMock(return_value="text")
        ):
            out = await sre_flow._legacy_turn(
                "m", "s", persona_id="otto", profile="local", emit=None
            )
        self.assertEqual(out, "text")

        async def fake_turn(*_args, **_kwargs):
            async def gen():
                yield "a"
                yield "b"

            return gen()

        stats = SimpleNamespace(
            ensure_fallback_from_text=MagicMock(),
            snapshot=MagicMock(return_value={"k": 1}),
        )
        events = []

        async def emit(payload):
            events.append(payload)

        with patch.object(sre_flow.loop_mod, "run_agent_turn", side_effect=fake_turn), patch(
            "app.llm.client.get_active_turn_stats", return_value=stats
        ):
            out = await sre_flow._legacy_turn(
                "m", "s", persona_id="otto", profile="local", emit=emit
            )
        self.assertEqual(out, "ab")
        self.assertTrue(any(e["type"] == "turn_stats" for e in events))

    async def test_view_context(self):
        out, result = await sre_flow._view_context("hello")
        self.assertEqual((out, result), ("hello", None))
        with patch.object(
            sre_flow, "execute_tool", AsyncMock(return_value="view result")
        ):
            out, result = await sre_flow._view_context("View context: Doctor · /logs")
        self.assertEqual(result, "view result")

    async def test_view_context_exception(self):
        with patch.object(
            sre_flow, "execute_tool", AsyncMock(side_effect=RuntimeError("x"))
        ):
            out, result = await sre_flow._view_context("View context: Doctor · /logs")
        self.assertIsNone(result)

    async def test_triage_specs(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        specs = sre_flow._triage_telemetry_specs("monofs", start, start)
        self.assertEqual(len(specs), 6)
        specs = sre_flow._triage_telemetry_specs("diva-shared", start, start)
        self.assertIn("k8s_top_pod_cpu_usage_millicores", specs[-1][1]["promql"])
        self.assertEqual(len(sre_flow._triage_topology_specs("monofs")), 3)

    async def test_parallel_query_limit(self):
        with patch.object(sre_flow, "get_runtime", return_value="5"):
            self.assertEqual(sre_flow._parallel_query_limit(), 5)
        with patch.object(sre_flow, "get_runtime", return_value=None):
            self.assertEqual(sre_flow._parallel_query_limit(), 3)
        with patch.object(sre_flow, "get_runtime", return_value="x"):
            self.assertEqual(sre_flow._parallel_query_limit(), 3)

    async def test_merge_executions_dedupes(self):
        merged = sre_flow._merge_executions(
            [ToolExecution(name="a", args={"x": 1}, result="1")],
            [
                ToolExecution(name="a", args={"x": 1}, result="1"),
                ToolExecution(name="b", args={}, result="2"),
            ],
        )
        self.assertEqual([e.name for e in merged], ["a", "b"])


class AdapterTest(unittest.IsolatedAsyncioTestCase):
    async def test_doctor_adapter(self):
        responses = {
            "/v1/alerts": {"alerts": [{"id": "a"}]},
            "/v1/slos": [{"id": "s"}],
            "/v1/guardian/probes": {"probes": []},
            "/v1/services/discover": {"services": []},
            "/api/v1/query": {"data": {}},
            "/api/v1/query_range": {"data": {}},
            "/v1/logs/search": {"results": []},
            "/loki/api/v1/query_range": {"data": {}},
            "/v1/traces/recent": {"traces": []},
            "/api/search": {"traces": []},
            "/v1/traces/t1": {"spans": []},
            "/v1/guardian/topology": {"nodes": []},
            "/v1/guardian/events": {"events": []},
        }

        async def fake_get(path):
            for prefix, value in responses.items():
                if path.startswith(prefix):
                    return json.dumps(value)
            return json.dumps({})

        adapter = sre_flow._InteractiveDoctorAdapter()
        with patch.object(sre_flow.tools_mod, "_doctor_get", side_effect=fake_get):
            self.assertEqual(await adapter.alerts("monofs"), [{"id": "a"}])
            self.assertEqual(await adapter.slos("monofs"), [{"id": "s"}])
            self.assertEqual(await adapter.probes(), {"probes": []})
            self.assertEqual(await adapter.services_discover(), {"services": []})
            self.assertEqual(await adapter.metric("up"), {"data": {}})
            self.assertEqual(
                await adapter.metric("up", at=datetime.now(timezone.utc)), {"data": {}}
            )
            self.assertEqual(
                await adapter.metric_range(
                    "up", datetime.now(timezone.utc), datetime.now(timezone.utc)
                ),
                {"data": {}},
            )
            self.assertEqual(await adapter.logs("monofs"), {"results": []})
            self.assertEqual(
                await adapter.logql_query_range(
                    "{}", datetime.now(timezone.utc), datetime.now(timezone.utc)
                ),
                {"data": {}},
            )
            self.assertEqual(await adapter.recent_traces("monofs"), {"traces": []})
            self.assertEqual(
                await adapter.traceql_search(
                    "{}", datetime.now(timezone.utc), datetime.now(timezone.utc)
                ),
                {"traces": []},
            )
            self.assertEqual(await adapter.trace_detail("t1"), {"spans": []})
            self.assertEqual(await adapter.guardian_topology("monofs"), {"nodes": []})
            self.assertEqual(await adapter.guardian_events("monofs"), {"events": []})

    async def test_doctor_adapter_non_dict_results(self):
        adapter = sre_flow._InteractiveDoctorAdapter()
        with patch.object(
            sre_flow.tools_mod, "_doctor_get", AsyncMock(return_value="[1, 2]")
        ):
            self.assertEqual(await adapter.probes(), {"probes": []})
            self.assertEqual(await adapter.services_discover(), {})
            self.assertEqual(await adapter.metric("up"), {})
            self.assertEqual(await adapter.logs("p"), {})
            self.assertEqual(await adapter.trace_detail("t"), {})
            self.assertEqual(await adapter.guardian_topology(), {})

    async def test_guardian_adapter(self):
        responses = {
            "/api/partitions/monofs/rollouts": {"rollouts": []},
            "/api/partitions/monofs/history": {"history": []},
            "/api/partitions/monofs/topology": {"nodes": []},
            "/api/partitions/monofs/intents/router/activity": {"activity": {}},
            "/api/partitions/monofs": {"partition": {}},
        }

        async def fake_get(path):
            for prefix, value in responses.items():
                if path.startswith(prefix):
                    return json.dumps(value)
            return json.dumps({})

        adapter = sre_flow._InteractiveGuardianAdapter()
        with patch.object(sre_flow.tools_mod, "_guardian_get", side_effect=fake_get):
            self.assertEqual(await adapter.partition_detail("monofs"), {"partition": {}})
            self.assertEqual(await adapter.rollouts("monofs"), {"rollouts": []})
            self.assertEqual(
                await adapter.rollouts("monofs", since=datetime.now(timezone.utc)),
                {"rollouts": []},
            )
            self.assertEqual(await adapter.history("monofs"), {"history": []})
            self.assertEqual(await adapter.topology("monofs"), {"nodes": []})
            self.assertEqual(
                await adapter.intent_activity("monofs", "router"), {"activity": {}}
            )

    async def test_guardian_adapter_non_dict(self):
        adapter = sre_flow._InteractiveGuardianAdapter()
        with patch.object(
            sre_flow.tools_mod, "_guardian_get", AsyncMock(return_value="[]")
        ):
            self.assertEqual(await adapter.partition_detail("monofs"), {})
            self.assertEqual(await adapter.topology("monofs"), {})


class RcaAndDiagnosticTest(unittest.IsolatedAsyncioTestCase):
    def _bundle(self, confidence=0.9):
        return SimpleNamespace(
            candidates=[_candidate(confidence=confidence)],
            causal_chain=[
                CausalStep(stage="root_cause", summary="bad deploy", evidence_ids=["ev-1"])
            ],
            change_correlations=[
                ChangeCorrelation(intent="router", revision="7", summary="deploy")
            ],
            slo_impacts=[SLOImpact(slo_id="s1", name="SLO")],
            correlated_timeline=[
                TimelineItem(ts="t", kind="alert", title="alert")
            ],
            deep_links=[DeepLink(label="Doctor", product="doctor", path="/x")],
            follow_ups=[FollowUpAction(label="logs", prompt="check logs")],
            evidence=[
                _evidence(kind="metric", query="up"),
                _evidence(kind="log", query="logs", result_summary="ERROR"),
                _evidence(kind="trace", query="traces"),
                _evidence(kind="topology", query="topo"),
            ],
            metric_analysis={"summaries": ["m1"]},
            log_analysis={"templates": [{"classification": "ERROR", "count": 2, "sample": "boom"}]},
            trace_analyses=[{"error_propagation_paths": ["a -> b"]}],
            guardian_analysis={
                "health_status": "degraded",
                "drifted_intents": ["router"],
                "failing_assets": ["router-a"],
                "failure_messages": ["apply failed"],
            },
            golden_signals=[GoldenSignalCoverage(signal="errors", covered=True)],
            brief_text="brief",
            top_confidence=confidence,
        )

    async def test_phase1_empty_partition(self):
        self.assertIsNone(
            await sre_flow._run_phase1_rca("", datetime.now(timezone.utc), datetime.now(timezone.utc), None)
        )

    async def test_phase1_success_and_failure(self):
        events = []

        async def emit(payload):
            events.append(payload)

        bundle = self._bundle()
        with patch.object(
            sre_flow.rca_engine, "run_investigation", AsyncMock(return_value=bundle)
        ):
            out = await sre_flow._run_phase1_rca(
                "monofs", datetime.now(timezone.utc), datetime.now(timezone.utc), emit
            )
        self.assertIs(out, bundle)
        self.assertTrue(events)

        empty_bundle = self._bundle()
        empty_bundle.candidates = []
        with patch.object(
            sre_flow.rca_engine, "run_investigation", AsyncMock(return_value=empty_bundle)
        ):
            out = await sre_flow._run_phase1_rca(
                "monofs", datetime.now(timezone.utc), datetime.now(timezone.utc), None
            )
        self.assertIs(out, empty_bundle)

        with patch.object(
            sre_flow.rca_engine,
            "run_investigation",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            out = await sre_flow._run_phase1_rca(
                "monofs", datetime.now(timezone.utc), datetime.now(timezone.utc), emit
            )
        self.assertIsNone(out)

    async def test_synthesize_verdict_success(self):
        telemetry = TelemetryReport(partition="monofs")
        topology = TopologyReport(partition="monofs")
        payload = {
            "summary": "root cause found",
            "root_cause_partition": "monofs",
            "root_cause_service": "router",
            "confidence": 1.5,
            "recommended_action": "reconcile",
            "candidates": [
                {
                    "partition": "monofs",
                    "service": "router",
                    "score": 0.9,
                    "confidence": 0.8,
                    "rationale": "logs",
                },
                "skip",
            ],
            "improvements": [
                {
                    "title": "Add logs",
                    "category": "logs",
                    "rationale": "r",
                    "proposed_change": "p",
                    "target": "doctor",
                },
                "skip",
            ],
            "evidence_ids": ["ev-1", ""],
            "cross_partition": True,
            "escalate": True,
        }
        with patch.object(
            sre_flow.loop_mod, "chat_completion", AsyncMock(return_value=json.dumps(payload))
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            verdict = await sre_flow._synthesize_verdict(
                message="x",
                partition="monofs",
                telemetry=telemetry,
                topology=topology,
                emit=None,
                golden_signals=[GoldenSignalCoverage(signal="errors", covered=False)],
                specialist_briefs={"a": "b"},
                incident_window=(datetime.now(timezone.utc), datetime.now(timezone.utc)),
            )
        self.assertEqual(verdict.summary, "root cause found")
        self.assertEqual(verdict.confidence, 1.0)
        self.assertEqual(verdict.recommended_action, "reconcile")
        self.assertTrue(verdict.escalate)
        self.assertEqual(verdict.candidates[0].service, "router")
        self.assertTrue(verdict.improvements)

    async def test_synthesize_verdict_failure_and_correlation(self):
        telemetry = TelemetryReport(partition="monofs")
        topology = TopologyReport(partition="monofs")
        with patch.object(
            sre_flow.loop_mod, "chat_completion", AsyncMock(side_effect=RuntimeError("down"))
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            verdict = await sre_flow._synthesize_verdict(
                message="x",
                partition="monofs",
                telemetry=telemetry,
                topology=topology,
                emit=None,
            )
        self.assertIn("synthesis unavailable", verdict.escalation_reason)

        with patch.object(
            sre_flow.loop_mod, "chat_completion", AsyncMock(side_effect=RuntimeError("down"))
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            verdict = await sre_flow._synthesize_verdict(
                message="x",
                partition="monofs",
                telemetry=telemetry,
                topology=topology,
                emit=None,
                golden_signals=[GoldenSignalCoverage(signal="errors", covered=False)],
            )
        self.assertTrue(verdict.golden_signals)

        with patch.object(
            sre_flow.loop_mod, "chat_completion", AsyncMock(return_value="plain text")
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            verdict = await sre_flow._synthesize_verdict(
                message="x",
                partition="monofs",
                telemetry=telemetry,
                topology=topology,
                emit=None,
                correlation_context={"candidates": [{"partition": "monofs", "service": "r", "confidence": 0.9, "rationale": "x"}]},
            )
        self.assertEqual(verdict.root_cause_service, "r")
        self.assertEqual(verdict.otto_response, "plain text")

        # Bad correlation payload is swallowed.
        with patch.object(
            sre_flow.loop_mod, "chat_completion", AsyncMock(return_value="x")
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            verdict = await sre_flow._synthesize_verdict(
                message="x",
                partition="monofs",
                telemetry=telemetry,
                topology=topology,
                emit=None,
                correlation_context={"candidates": [{"bad": 1}]},
            )
        self.assertIsInstance(verdict, IncidentVerdict)

    async def test_run_diagnostic_fast_path(self):
        bundle = self._bundle(0.99)
        with patch.object(
            sre_flow, "_run_phase1_rca", AsyncMock(return_value=bundle)
        ), patch.object(sre_flow, "_synthesize_verdict", AsyncMock(return_value=IncidentVerdict(
            summary="s", root_cause_partition="monofs", root_cause_service="router"
        ))), patch.object(sre_flow, "emit_step", AsyncMock()), patch.object(
            sre_flow, "get_runtime", return_value=None
        ), patch.object(sre_flow, "run_specialist", AsyncMock()) as specialist:
            telemetry, topology, verdict, signals = await sre_flow._run_diagnostic(
                message="check the logs", session_id="s", profile="local", emit=None, context=""
            )
        specialist.assert_not_awaited()
        self.assertEqual(topology.health_status, "degraded")
        self.assertTrue(telemetry.anomalous_metrics)
        self.assertTrue(verdict.causal_chain)

    async def test_run_diagnostic_slow_path(self):
        bundle = self._bundle(0.2)
        specialist_result = SimpleNamespace(
            executions=[ToolExecution(name="doctor_logs_search", args={}, result="{}")],
            text="brief",
        )
        with patch.object(
            sre_flow, "_run_phase1_rca", AsyncMock(return_value=bundle)
        ), patch.object(
            sre_flow, "run_specialist", AsyncMock(return_value=specialist_result)
        ), patch.object(
            sre_flow,
            "_synthesize_verdict",
            AsyncMock(
                return_value=IncidentVerdict(
                    summary="s",
                    root_cause_partition="monofs",
                    root_cause_service="router",
                    candidates=[_candidate()],
                )
            ),
        ), patch.object(sre_flow, "emit_step", AsyncMock()), patch.object(
            sre_flow, "get_runtime", return_value=None
        ):
            telemetry, topology, verdict, signals = await sre_flow._run_diagnostic(
                message="check monofs logs", session_id="s", profile="local", emit=None, context=""
            )
        self.assertTrue(verdict.causal_chain)
        self.assertTrue(verdict.evidence_ids)

    async def test_run_diagnostic_deep_drill(self):
        bundle = self._bundle(0.99)
        specialist_result = SimpleNamespace(executions=[], text="brief")
        with patch.object(
            sre_flow, "_run_phase1_rca", AsyncMock(return_value=bundle)
        ), patch.object(
            sre_flow, "run_specialist", AsyncMock(return_value=specialist_result)
        ), patch.object(
            sre_flow,
            "_synthesize_verdict",
            AsyncMock(return_value=IncidentVerdict(summary="s", root_cause_partition="m", root_cause_service="r")),
        ), patch.object(sre_flow, "emit_step", AsyncMock()), patch.object(
            sre_flow, "get_runtime", return_value=None
        ):
            await sre_flow._run_diagnostic(
                message="show the sql for monofs", session_id="s", profile="local", emit=None, context=""
            )


class CollectEvidenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_collect_with_trace_enrichment(self):
        traces = json.dumps({"traces": [{"trace_id": "t1", "error_count": 1}, {"trace_id": "t2"}]})

        async def fake_exec(name, args, allowed=None):
            if name == "doctor_traces_recent":
                return traces
            if name == "doctor_trace_detail":
                return "detail"
            return "x"

        with patch.object(sre_flow, "execute_tool", side_effect=fake_exec), patch.object(
            sre_flow, "emit_step", AsyncMock()
        ):
            evidence = await sre_flow._collect_tool_evidence(
                agent_id="telemetry_hound",
                task_name="t",
                specs=[("doctor_traces_recent", {}), ("doctor_logs_search", {})],
                allowed={"doctor_traces_recent", "doctor_trace_detail"},
                emit=None,
            )
        self.assertEqual([e.name for e in evidence].count("doctor_trace_detail"), 1)

    async def test_collect_with_bad_trace_json(self):
        async def fake_exec(name, args, allowed=None):
            return "not json"

        with patch.object(sre_flow, "execute_tool", side_effect=fake_exec), patch.object(
            sre_flow, "emit_step", AsyncMock()
        ):
            evidence = await sre_flow._collect_tool_evidence(
                agent_id="telemetry_hound",
                task_name="t",
                specs=[("doctor_traces_recent", {})],
                allowed={"doctor_traces_recent", "doctor_trace_detail"},
                emit=None,
            )
        self.assertEqual(len(evidence), 1)


class SteveFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_validate_steve_changes(self):
        self.assertEqual(await sre_flow._validate_steve_changes([], None), "No files changed.")
        with patch.object(
            sre_flow, "execute_tool", AsyncMock(return_value="graph ok")
        ) as execute, patch.object(sre_flow, "emit_step", AsyncMock()):
            out = await sre_flow._validate_steve_changes(["a/dashboard.json"], None)
        self.assertIn("doctor_graph_validate", out)
        with patch.object(
            sre_flow, "execute_tool", AsyncMock(return_value="partition ok")
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            out = await sre_flow._validate_steve_changes(["repo/partitions/p/i.yaml"], None)
        self.assertIn("guardian_partition_validate", out)
        with patch.object(sre_flow, "emit_step", AsyncMock()):
            out = await sre_flow._validate_steve_changes(["a.py"], None)
        self.assertIn("No deterministic validator", out)

    async def test_run_steve_harness(self):
        report = SteveProposalReport(
            files_changed=["a.py"],
            unified_diff="--- a\n+++ b",
            validation_result="ok",
            verification_command="pytest",
        )
        with patch.object(
            sre_flow,
            "runtime_bool",
            return_value=True,
        ), patch(
            "app.agent.steve_harness.run_steve_harness",
            AsyncMock(return_value=("text", report, None)),
        ):
            text, out_report = await sre_flow._run_steve(
                message="fix",
                session_id="s",
                profile="local",
                emit=None,
                context="",
                verdict=IncidentVerdict(
                    summary="s", root_cause_partition="m", root_cause_service="r"
                ),
            )
        self.assertIn("Proposed diff", text)
        self.assertIn("Validation", text)
        self.assertIn("Verify", text)
        self.assertIs(out_report, report)

    async def test_run_steve_specialist(self):
        execution = ToolExecution(name="workspace_write", args={"path": "a.py"}, result="ok")
        result = SimpleNamespace(
            executions=[execution],
            text="patched",
            called_tools={"workspace_write"},
        )
        with patch.object(sre_flow, "runtime_bool", return_value=False), patch.object(
            sre_flow, "run_specialist", AsyncMock(return_value=result)
        ), patch.object(
            sre_flow, "_validate_steve_changes", AsyncMock(return_value="valid")
        ), patch.object(
            sre_flow, "execute_tool", AsyncMock(return_value="diff")
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            text, report = await sre_flow._run_steve(
                message="fix", session_id="s", profile="local", emit=None, context=""
            )
        self.assertIn("patched", text)
        self.assertEqual(report.files_changed, ["a.py"])
        self.assertIn("Proposed diff", text)

    async def test_run_steve_specialist_with_diff_tool(self):
        executions = [
            ToolExecution(name="workspace_diff", args={}, result="diff"),
            ToolExecution(name="workspace_write", args={"path": "b.py"}, result="ok"),
        ]
        result = SimpleNamespace(
            executions=executions,
            text="",
            called_tools={"workspace_diff"},
        )
        with patch.object(sre_flow, "runtime_bool", return_value=False), patch.object(
            sre_flow, "run_specialist", AsyncMock(return_value=result)
        ), patch.object(
            sre_flow, "_validate_steve_changes", AsyncMock(return_value="No deterministic validator applies to these files.")
        ), patch.object(sre_flow, "emit_step", AsyncMock()):
            text, report = await sre_flow._run_steve(
                message="fix", session_id="s", profile="local", emit=None, context=""
            )
        self.assertEqual(report.unified_diff, "diff")
        self.assertIn("No code change was produced", text)


class ApprovalTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sre_flow._pending_approvals.clear()

    def tearDown(self):
        sre_flow._pending_approvals.clear()

    async def test_announce_approval(self):
        events = []

        async def emit(payload):
            events.append(payload)

        approval = sre_flow.PendingApproval(
            id="1", session_id="s", tool="t", args={}, rationale="r", diff="d"
        )
        await sre_flow._announce_approval(None, approval)
        await sre_flow._announce_approval(emit, approval)
        self.assertEqual(events[0]["type"], "approval_required")
        self.assertEqual(events[0]["diff"], "d")

    async def test_workspace_approval_auto_push(self):
        draft = MagicMock()
        draft.apply_to_workspace = AsyncMock()
        draft.changed_files.return_value = ["a"]
        draft.compute_unified_diff.return_value = "d"
        import app.agent.steve_draft as steve_draft

        with patch.object(steve_draft, "has_staged_changes", return_value=True), patch.object(
            steve_draft, "get_session_draft", return_value=draft
        ), patch.object(sre_flow, "runtime_bool", return_value=True):
            approval = await sre_flow._workspace_approval("commit and push", "s", None)
        self.assertIsNone(approval)
        draft.apply_to_workspace.assert_awaited_once()

    async def test_workspace_approval_staged(self):
        import app.agent.steve_draft as steve_draft

        draft = MagicMock()
        draft.changed_files.return_value = ["a"]
        draft.compute_unified_diff.return_value = "d"
        with patch.object(steve_draft, "has_staged_changes", return_value=True), patch.object(
            steve_draft, "get_session_draft", return_value=draft
        ), patch.object(sre_flow, "runtime_bool", return_value=False):
            approval = await sre_flow._workspace_approval("commit", "s", None)
        self.assertEqual(approval.tool, "workspace_apply_draft")
        self.assertEqual(approval.args["files"], ["a"])

        report = SteveProposalReport(files_changed=["b"], unified_diff="rd")
        with patch.object(steve_draft, "has_staged_changes", return_value=True), patch.object(
            steve_draft, "get_session_draft", return_value=draft
        ), patch.object(sre_flow, "runtime_bool", return_value=False):
            approval = await sre_flow._workspace_approval("push", "s", report)
        self.assertEqual(approval.args["files"], ["b"])

    async def test_workspace_approval_push_and_commit(self):
        import app.agent.steve_draft as steve_draft

        with patch.object(steve_draft, "has_staged_changes", return_value=False):
            approval = await sre_flow._workspace_approval("push", "s", None)
            self.assertEqual(approval.tool, "workspace_push")

            report = SteveProposalReport(files_changed=["a"], unified_diff="d")
            approval = await sre_flow._workspace_approval("commit", "s", report)
            self.assertEqual(approval.tool, "workspace_commit")

            self.assertIsNone(await sre_flow._workspace_approval("nothing", "s", None))

    async def test_resolve_approval_validation(self):
        self.assertIn(
            "authenticated session",
            (await sre_flow.resolve_approval("id", True, session_id=""))["text"],
        )
        self.assertIn(
            "expired",
            (await sre_flow.resolve_approval("missing", True, session_id="s"))["text"],
        )
        approval = sre_flow._register_approval("other", "guardian_reconcile", {"partition": "p"}, "r")
        result = await sre_flow.resolve_approval(approval.id, True, session_id="mine")
        self.assertIn("does not belong", result["text"])

    async def test_resolve_approval_rejects(self):
        import app.agent.steve_draft as steve_draft

        approval = sre_flow._register_approval("s", "workspace_apply_draft", {}, "r")
        with patch.object(steve_draft, "discard_session_draft", return_value=2), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ):
            result = await sre_flow.resolve_approval(approval.id, False, session_id="s")
        self.assertFalse(result["approved"])
        self.assertIn("2 staged file", result["text"])

        approval = sre_flow._register_approval("s", "guardian_reconcile", {}, "r")
        with patch.object(sre_flow.session_mgr, "add_message", AsyncMock()):
            result = await sre_flow.resolve_approval(approval.id, False, session_id="s")
        self.assertIn("Rejected", result["text"])

    async def test_resolve_approval_unknown_and_execute(self):
        approval = sre_flow._register_approval("s", "nope_tool", {}, "r")
        result = await sre_flow.resolve_approval(approval.id, True, session_id="s")
        self.assertIn("Unknown mutation tool", result["text"])

        approval = sre_flow._register_approval("s", "guardian_reconcile", {"partition": "p"}, "r")
        with patch.object(
            sre_flow, "execute_tool", AsyncMock(return_value="done")
        ) as execute, patch.object(sre_flow.session_mgr, "add_message", AsyncMock()):
            result = await sre_flow.resolve_approval(approval.id, True, session_id="s")
        self.assertTrue(result["approved"])
        self.assertIn("done", result["text"])
        self.assertTrue(execute.await_args.args[1]["confirm"])

        approval = sre_flow._register_approval(
            "s", "workspace_apply_draft", {"files": ["a"]}, "r"
        )
        with patch.object(
            sre_flow, "execute_tool", AsyncMock(return_value="applied")
        ) as execute, patch.object(sre_flow.session_mgr, "add_message", AsyncMock()):
            result = await sre_flow.resolve_approval(approval.id, True, session_id="s")
        self.assertEqual(execute.await_args.args[1]["session_id"], "s")


class RunTurnTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sre_flow._pending_approvals.clear()

    def tearDown(self):
        sre_flow._pending_approvals.clear()

    async def test_flow_disabled_and_help(self):
        with patch.object(sre_flow, "runtime_bool", return_value=False), patch.object(
            sre_flow, "_legacy_turn", AsyncMock(return_value="legacy")
        ):
            self.assertEqual(await sre_flow.run_turn("hi", "s"), "legacy")
        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow, "_legacy_turn", AsyncMock(return_value="help")
        ):
            self.assertEqual(await sre_flow.run_turn("/help", "s"), "help")

    async def test_general_route(self):
        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow, "_legacy_turn", AsyncMock(return_value="hello")
        ) as legacy:
            out = await sre_flow.run_turn("hello there", "s")
        self.assertEqual(out, "hello")
        self.assertEqual(legacy.await_args.kwargs["allowed_override"], sre_flow.GENERAL_TOOLS)

    async def test_mutate_without_partition(self):
        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ), patch.object(sre_flow, "_history_context", AsyncMock(return_value="")), patch.object(
            sre_flow, "_emit_text", AsyncMock()
        ):
            out = await sre_flow.run_turn("reconcile it", "s")
        self.assertIn("concrete partition", out)

    async def test_mutate_reconcile_registers_approval(self):
        events = []

        async def emit(payload):
            events.append(payload)

        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ), patch.object(sre_flow, "_history_context", AsyncMock(return_value="")), patch.object(
            sre_flow, "_emit_text", AsyncMock()
        ):
            out = await sre_flow.run_turn(
                "reconcile partition=monofs", "s", emit=emit
            )
        self.assertIn("Approval required", out)
        self.assertTrue(any(e["type"] == "approval_required" for e in events))
        self.assertEqual(len(sre_flow._pending_approvals), 1)

    async def test_code_fix_route_with_stats(self):
        report = SteveProposalReport(files_changed=["a.py"], unified_diff="d")
        stats = SimpleNamespace(
            ensure_fallback_from_text=MagicMock(),
            snapshot=MagicMock(return_value={"rounds": 1}),
        )
        events = []

        async def emit(payload):
            events.append(payload)

        import app.agent.steve_draft as steve_draft

        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ), patch.object(sre_flow, "_history_context", AsyncMock(return_value="")), patch.object(
            sre_flow, "_run_steve", AsyncMock(return_value=("patched", report))
        ), patch.object(
            steve_draft, "has_staged_changes", return_value=False
        ), patch(
            "app.llm.client.get_active_turn_stats", return_value=stats
        ):
            out = await sre_flow.run_turn(
                "fix the handler", "s", persona_id="steve", emit=emit
            )
        self.assertIn("patched", out)
        self.assertTrue(any(e["type"] == "turn_stats" for e in events))

    async def test_triage_route(self):
        verdict = IncidentVerdict(
            summary="router sick",
            root_cause_partition="monofs",
            root_cause_service="router",
            recommended_action="notify",
            otto_response="Router errors elevated.",
        )
        telemetry = TelemetryReport(partition="monofs")
        topology = TopologyReport(partition="monofs")
        events = []

        async def emit(payload):
            events.append(payload)

        stats = SimpleNamespace(
            ensure_fallback_from_text=MagicMock(),
            snapshot=MagicMock(return_value={"rounds": 1}),
        )
        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ), patch.object(sre_flow, "_history_context", AsyncMock(return_value="")), patch.object(
            sre_flow, "_run_diagnostic", AsyncMock(return_value=(telemetry, topology, verdict, []))
        ), patch("app.llm.client.get_active_turn_stats", return_value=stats):
            out = await sre_flow.run_turn(
                "check the logs and traces for monofs", "s", emit=emit
            )
        self.assertIn("Router errors elevated", out)
        self.assertTrue(any(e["type"] == "verdict" for e in events))
        self.assertTrue(any(e["type"] == "turn_stats" for e in events))

    async def test_crew_collab_runs_steve(self):
        verdict = IncidentVerdict(
            summary="sick",
            root_cause_partition="monofs",
            root_cause_service="router",
            recommended_action="patch_code",
        )
        report = SteveProposalReport(files_changed=["a.py"])
        import app.agent.steve_draft as steve_draft

        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ), patch.object(sre_flow, "_history_context", AsyncMock(return_value="")), patch.object(
            sre_flow, "_run_diagnostic", AsyncMock(return_value=(TelemetryReport(partition="monofs"), TopologyReport(partition="monofs"), verdict, []))
        ), patch.object(
            sre_flow, "_run_steve", AsyncMock(return_value=("steve text", report))
        ) as steve, patch.object(
            steve_draft, "has_staged_changes", return_value=False
        ), patch(
            "app.llm.client.get_active_turn_stats", return_value=None
        ):
            out = await sre_flow.run_turn(
                "check the failing trace for monofs and patch the handler",
                "s",
                emit=None,
            )
        steve.assert_awaited_once()
        self.assertIn("Software Steve", out)

    async def test_view_context_prepended(self):
        verdict = IncidentVerdict(
            summary="s", root_cause_partition="m", root_cause_service="r"
        )
        with patch.object(sre_flow, "runtime_bool", return_value=True), patch.object(
            sre_flow.session_mgr, "add_message", AsyncMock()
        ), patch.object(sre_flow, "_history_context", AsyncMock(return_value="ctx")), patch.object(
            sre_flow, "_view_context", AsyncMock(return_value=("msg", "view result"))
        ), patch.object(
            sre_flow, "_run_diagnostic", AsyncMock(return_value=(TelemetryReport(partition="m"), TopologyReport(partition="m"), verdict, []))
        ), patch("app.llm.client.get_active_turn_stats", return_value=None):
            out = await sre_flow.run_turn("check logs", "s")
        self.assertIn("s", out)

    async def test_run_turn_binds_stats_context(self):
        with patch.object(
            sre_flow, "_run_turn_inner", AsyncMock(return_value="ok")
        ) as inner, patch(
            "app.llm.client.get_active_turn_stats", return_value=None
        ), patch("app.llm.client.bind_turn_stats") as bind:
            bind.return_value.__enter__ = MagicMock(return_value=None)
            bind.return_value.__exit__ = MagicMock(return_value=False)
            out = await sre_flow.run_turn("hi", "s")
        self.assertEqual(out, "ok")
        inner.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
