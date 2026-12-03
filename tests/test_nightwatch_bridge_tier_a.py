import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.agent import nightwatch_bridge as bridge  # noqa: E402
from app.agent.contracts import (  # noqa: E402
    IncidentVerdict,
    ObservabilityGap,
    RootCauseCandidate,
)


class HelpersTest(unittest.TestCase):
    def test_source_for(self):
        self.assertEqual(bridge._source_for("topology"), "guardian")
        self.assertEqual(bridge._source_for("guardian_event"), "guardian")
        self.assertEqual(bridge._source_for("code"), "monofs")
        self.assertEqual(bridge._source_for("metric"), "doctor")

    def test_is_empty_summary(self):
        for value in (
            "",
            "no data",
            "no samples",
            "no records",
            "no traces",
            "no topology",
            "no history",
            "unavailable: x",
            "query failed: x",
            "0 records",
            "0 traces",
        ):
            self.assertTrue(bridge._is_empty_summary(value), value)
        self.assertFalse(bridge._is_empty_summary("3 series"))

    def test_reports_from_pack(self):
        pack = {
            "incident": {"partition": "p"},
            "evidence": [
                "junk",
                {
                    "kind": "metric",
                    "id": "e1",
                    "query": "up",
                    "summary": "1 series",
                    "metadata": {"signal": "metric"},
                },
                {
                    "kind": "log",
                    "query": "logs",
                    "summary": "error boom",
                },
                {
                    "kind": "log",
                    "query": "logs",
                    "summary": "all clear",
                },
                {
                    "kind": "trace",
                    "query": "traces",
                    "summary": "exception in span",
                },
                {
                    "kind": "trace",
                    "query": "traces",
                    "summary": "fine",
                },
                {
                    "kind": "guardian_event",
                    "query": "events",
                    "summary": "rollout applied",
                },
                {
                    "kind": "code",
                    "query": "search",
                    "summary": "",
                },
            ],
            "topology_candidates": [
                "junk",
                {
                    "partition": "billing",
                    "service": "billing.pay",
                    "score": 0.5,
                    "rationale": "r",
                    "signals": [],
                },
                {"service": "unknown", "score": "bad"},
            ],
        }
        telemetry, topology, candidates = bridge._reports_from_pack(pack)
        self.assertEqual(telemetry.partition, "p")
        self.assertEqual(telemetry.metrics_queried, ["up"])
        self.assertIn("error boom", telemetry.error_logs)
        self.assertNotIn("all clear", telemetry.error_logs)
        self.assertIn("exception in span", telemetry.failing_spans)
        self.assertNotIn("fine", telemetry.failing_spans)
        self.assertIn("rollout applied", topology.recent_events)
        self.assertTrue(telemetry.evidence)
        self.assertTrue(topology.evidence)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].partition, "billing")
        self.assertEqual(candidates[0].confidence, 0.5)


class AssessmentTest(unittest.TestCase):
    def _verdict(self, **kw):
        base = dict(
            summary="s",
            root_cause_partition="p",
            root_cause_service="p.api",
            evidence_ids=["e1"],
            recommended_action="restart",
        )
        base.update(kw)
        return IncidentVerdict(**base)

    def test_assessment_with_citations(self):
        pack = {"evidence": [{"id": "e1"}, {"id": "e2"}, "junk"]}
        out = bridge._assessment(self._verdict(), pack)
        self.assertEqual(out["evidence_ids"], ["e1"])
        self.assertEqual(out["recommended_action"], "restart")
        self.assertEqual(out["root_cause_candidate"]["service"], "p.api")

    def test_assessment_without_citations_escalates(self):
        out = bridge._assessment(self._verdict(evidence_ids=["missing"]), {"evidence": []})
        self.assertEqual(out["evidence_ids"], [])
        self.assertTrue(out["escalate"])
        self.assertEqual(out["recommended_action"], "escalate")
        self.assertIn("no valid evidence", out["escalation_reason"])

        existing = bridge._assessment(
            self._verdict(evidence_ids=[], escalation_reason="already no valid evidence"),
            {},
        )
        self.assertEqual(existing["escalation_reason"], "already no valid evidence")

    def test_patch_code_becomes_notify(self):
        out = bridge._assessment(
            self._verdict(recommended_action="patch_code", evidence_ids=["e1"]),
            {"evidence": [{"id": "e1"}]},
        )
        self.assertEqual(out["recommended_action"], "notify")


class AssessWithFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)

    async def test_flow_disabled_uses_legacy(self):
        with patch.object(bridge, "runtime_bool", return_value=False), patch.object(
            bridge, "legacy_assess", AsyncMock(return_value={"legacy": True})
        ):
            out = await bridge.assess_with_flow({"incident": {}})
        self.assertEqual(out, {"legacy": True})

    async def test_flow_synthesis_and_candidate_merge(self):
        pack = {
            "incident": {"id": "i1", "title": "Title", "partition": "p"},
            "alerts": [
                {"alertname": "A"},
                {"alertname": "B"},
                "junk",
                {"no": "name"},
            ],
            "evidence": [{"id": "e1", "kind": "metric", "query": "up", "summary": "1 series"}],
            "topology_candidates": [
                {"partition": "p", "service": "p.api", "score": 0.5}
            ],
            "causal_chain": [{"stage": "root_cause"}],
            "change_correlations": [{"intent": "app"}],
            "slo_impacts": [{"slo_id": "s"}],
        }
        verdict = IncidentVerdict(
            summary="s",
            root_cause_partition="p",
            root_cause_service="p.api",
            evidence_ids=["e1"],
            recommended_action="restart",
        )

        async def fake_synth(**kwargs):
            self.assertIn("Alerting partition: p", kwargs["message"])
            self.assertIn("Available evidence IDs: e1", kwargs["message"])
            self.assertEqual(kwargs["correlation_context"]["alerts"][0]["alertname"], "A")
            return verdict

        with (
            patch.object(bridge, "runtime_bool", return_value=True),
            patch.object(bridge, "_synthesize_verdict", AsyncMock(side_effect=fake_synth)),
            patch.object(
                bridge, "analyze_golden_signals", return_value=["golden"]
            ) as golden,
        ):
            out = await bridge.assess_with_flow(pack)

        self.assertEqual(out["summary"], "s")
        # Candidates were attached to the verdict by the bridge.
        self.assertEqual(len(verdict.candidates), 1)
        golden.assert_called_once()

    async def test_flow_failure_falls_back_to_legacy(self):
        with (
            patch.object(bridge, "runtime_bool", return_value=True),
            patch.object(
                bridge,
                "_synthesize_verdict",
                AsyncMock(side_effect=RuntimeError("model down")),
            ),
            patch.object(
                bridge, "legacy_assess", AsyncMock(return_value={"legacy": True})
            ),
        ):
            out = await bridge.assess_with_flow({"incident": {"partition": "p"}})
        self.assertEqual(out, {"legacy": True})

    async def test_empty_evidence_message_has_no_ids(self):
        verdict = IncidentVerdict(
            summary="s",
            root_cause_partition="p",
            root_cause_service="p.api",
            evidence_ids=[],
            recommended_action="none",
        )
        captured = {}

        async def fake_synth(**kwargs):
            captured["message"] = kwargs["message"]
            return verdict

        with (
            patch.object(bridge, "runtime_bool", return_value=True),
            patch.object(bridge, "_synthesize_verdict", AsyncMock(side_effect=fake_synth)),
        ):
            await bridge.assess_with_flow({"incident": {"partition": "p"}})
        self.assertNotIn("Available evidence IDs", captured["message"])
        self.assertIn("Alerts: none", captured["message"])


if __name__ == "__main__":
    unittest.main()
