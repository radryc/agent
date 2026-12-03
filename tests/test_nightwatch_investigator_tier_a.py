import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import rca_engine  # noqa: E402
from app.nightwatch.guardian import NightwatchUpstreamError  # noqa: E402
from app.nightwatch.investigator import (  # noqa: E402
    Candidate,
    EvidenceDraft,
    ImprovementDraft,
    InvestigationResult,
    Investigator,
    _metric_values,
    _prom_summary,
)


def _ev(kind, query, summary, source="doctor"):
    return EvidenceDraft(
        kind=kind,
        query=query,
        from_ts=None,
        to_ts=None,
        result_summary=summary,
        result_hash="h",
        source=source,
    )


class PromHelpersTest(unittest.TestCase):
    def test_prom_summary_shapes(self):
        self.assertEqual(_prom_summary("bad"), "no data")
        self.assertEqual(_prom_summary({}), "no data")
        self.assertEqual(_prom_summary({"data": {"result": []}}), "no samples")
        self.assertEqual(_prom_summary({"data": {"result": "x"}}), "no samples")

        matrix = {
            "data": {
                "resultType": "matrix",
                "result": [
                    {
                        "metric": {"__name__": "m", "service": "svc"},
                        "values": [[1, "1"], [2, "2"], [3, "3"]],
                    },
                    {"metric": {}, "values": []},
                    "junk",
                ]
                + [{"metric": {"service": f"s{i}"}, "value": [0, "1"]} for i in range(6)],
            }
        }
        summary = _prom_summary(matrix)
        self.assertIn("9 series", summary)
        self.assertIn("service=svc: 1 -> 3 (3 points)", summary)
        self.assertIn("+4 more", summary)

        vector = {
            "data": {
                "resultType": "vector",
                "result": [
                    {"metric": {"service": "svc"}, "value": [0, "5"]},
                    {"metric": {}, "value": []},
                ],
            }
        }
        self.assertIn("service=svc: 5", _prom_summary(vector))

    def test_metric_values(self):
        self.assertEqual(_metric_values("bad"), [])
        self.assertEqual(_metric_values({}), [])
        self.assertEqual(_metric_values({"data": {"result": "x"}}), [])
        payload = {
            "data": {
                "result": [
                    {"value": [0, "1.5"]},
                    {"value": [0, "bad"]},
                    {"values": [[0, "2"], [1, "bad"], [2]]},
                    "junk",
                ]
            }
        }
        self.assertEqual(_metric_values(payload), [1.5, 2.0])


class InvestigatorHelpersTest(unittest.IsolatedAsyncioTestCase):
    def test_affected_service(self):
        self.assertEqual(
            Investigator._affected_service("p", [{"service": "p.api"}]), "p.api"
        )
        self.assertEqual(
            Investigator._affected_service(
                "p", [{"labels": {"guardian_asset": "api"}}]
            ),
            "p.api",
        )
        self.assertEqual(Investigator._affected_service("p", [{}]), "p")

    def test_rank_cross_partition_candidates(self):
        investigator = Investigator(None, None)
        alerts = [
            {
                "target_partition": "billing",
                "target_service": "billing.pay",
            },
            {"target_partition": "billing", "target_service": "billing.pay"},
            {"target_partition": "orders", "target_service": "orders.api"},
            {},
        ]
        fleet = {
            "nodes": [
                {"id": "n1", "partition": "orders", "name": "api"},
                {"id": "n2", "partition": "billing", "asset": "db", "health": {"level": "critical"}},
                {"id": "n3", "partition": "orders", "name": "other"},
                {"id": "n4", "partition": "billing", "asset": "cache", "status": "failing"},
                {"id": "n5", "partition": "orders", "name": "api2"},
                "junk",
            ],
            "edges": [
                {"from": "n1", "to": "n2"},
                {"from": "n2", "to": "n4"},
                {"from": "n1", "to": "n5"},
                "junk",
                {"from": "", "to": "x"},
            ],
        }
        candidates = investigator._rank_cross_partition_candidates(
            "orders", alerts, fleet
        )
        self.assertTrue(candidates)
        self.assertEqual(candidates[0].partition, "billing")
        self.assertEqual(candidates[0].relation, "cross_partition_target")
        # no seeds case
        no_seed = investigator._rank_cross_partition_candidates(
            "orders", [], {"nodes": [{"id": "x", "partition": "other"}], "edges": []}
        )
        self.assertEqual(no_seed, [])
        # malformed fleet
        self.assertEqual(
            investigator._rank_cross_partition_candidates("orders", [], "bad"), []
        )

    def test_deterministic_recommendation_and_summary(self):
        bundle = rca_engine.CorrelationBundle(
            partition="p",
            affected_service="p.api",
            onset=datetime(2026, 1, 1, tzinfo=timezone.utc),
            guardian_analysis={"drifted_intents": ["x"]},
        )
        self.assertEqual(Investigator._deterministic_recommendation([], bundle), "reconcile")

        bundle2 = rca_engine.CorrelationBundle(
            partition="p",
            affected_service="p.api",
            onset=datetime(2026, 1, 1, tzinfo=timezone.utc),
            change_correlations=[
                rca_engine.ChangeCorrelation(intent="app", rollback=True, summary="s")
            ],
        )
        self.assertEqual(Investigator._deterministic_recommendation([], bundle2), "rollback")

        bundle3 = rca_engine.CorrelationBundle(
            partition="p",
            affected_service="p.api",
            onset=datetime(2026, 1, 1, tzinfo=timezone.utc),
            change_correlations=[
                rca_engine.ChangeCorrelation(
                    intent="app",
                    minutes_before_onset=5.0,
                    health_status="failing",
                    summary="s",
                )
            ],
        )
        self.assertEqual(Investigator._deterministic_recommendation([], bundle3), "rollback")

        probe = [_ev("metric", 'guardian_probe_up{x}', "1 series; value: 0")]
        self.assertEqual(Investigator._deterministic_recommendation(probe), "reconcile")
        up = [_ev("metric", "up{x}", "1 series; value: 0")]
        self.assertEqual(Investigator._deterministic_recommendation(up), "restart")
        self.assertEqual(Investigator._deterministic_recommendation([]), "none")

        self.assertIn(
            "handoff only",
            Investigator._deterministic_summary(
                partition="p",
                affected_service="p.api",
                candidate_partition="billing",
                candidate_service="billing.pay",
                confidence=0.8,
                evidence_count=1,
                cross_partition=True,
            ),
        )
        self.assertIn(
            "No action taken",
            Investigator._deterministic_summary(
                partition="p",
                affected_service="p.api",
                candidate_partition="p",
                candidate_service="p.api",
                confidence=0.8,
                evidence_count=3,
                cross_partition=False,
            ),
        )

    def test_evidence_helpers(self):
        self.assertTrue(Investigator._evidence_failed(_ev("metric", "q", "no data")))
        self.assertTrue(
            Investigator._evidence_failed(_ev("metric", "q", "unavailable: x"))
        )
        self.assertTrue(
            Investigator._evidence_failed(_ev("metric", "q", "query failed: x"))
        )
        self.assertFalse(Investigator._evidence_failed(_ev("metric", "q", "ok")))
        self.assertEqual(
            Investigator._evidence_text(
                [_ev("metric", "q1", "s1"), _ev("log", "q2", "s2")], "log"
            ),
            "q2 s2",
        )

    def test_llm_improvements_validation(self):
        raw = [
            "junk",
            {"title": "", "proposed_change": "x"},
            {"title": "NoChange", "proposed_change": ""},
            {
                "title": "Add metric",
                "category": "bogus",
                "rationale": "r",
                "proposed_change": "change",
                "target": "t",
                "confidence": "bad",
            },
            {
                "title": "Add metric",
                "category": "logs",
                "proposed_change": "dup",
            },
            {
                "title": "Second",
                "category": "logs",
                "proposed_change": "c",
                "confidence": -1,
            },
        ]
        parsed = Investigator._llm_improvements(raw)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].category, "metrics")
        self.assertEqual(parsed[0].confidence, 0.5)
        self.assertEqual(parsed[1].confidence, 0.0)
        self.assertEqual(Investigator._llm_improvements("bad"), [])

    def test_derive_improvements_all_branches(self):
        evidence = [
            _ev("metric", 'up{guardian_partition="p"}', "no samples"),
            _ev("metric", 'guardian_probe_up{guardian_partition="p"}', "5 series"),
            _ev("metric", 'count by (__name__) ({guardian_partition="p"})', "3 series; __name__=p_requests"),
            _ev("log", "logs q=error", "0 records"),
            _ev("trace", "traces", "no traces"),
        ]
        suggestions = Investigator._derive_improvements(
            {"partition": "p"}, [{"alertname": "GuardianPusherDown", "labels": {"guardian_pusher": "k8s"}}], evidence
        )
        titles = [s.title for s in suggestions]
        self.assertTrue(any("heartbeat" in t.lower() for t in titles))
        self.assertTrue(any("structured" in t.lower() for t in titles))
        self.assertTrue(any("standard process" in t.lower() for t in titles))
        self.assertTrue(any("p_*" in t for t in titles))
        self.assertLessEqual(len(suggestions), 4)

        no_pusher = Investigator._derive_improvements(
            {"partition": "p"}, [], [_ev("log", "q", "0 records"), _ev("trace", "q", "0 traces")]
        )
        titles2 = [s.title for s in no_pusher]
        self.assertTrue(any("structured error-path" in t.lower() for t in titles2))
        self.assertTrue(any("OTLP" in t for t in titles2))

        empty = Investigator._derive_improvements({"partition": ""}, [], [])
        self.assertEqual(empty, [])

    def test_merge_improvements_dedup(self):
        a = ImprovementDraft("A", "metrics", "r", "c", "t", 0.5)
        b = ImprovementDraft("a", "logs", "r", "c", "t", 0.5)
        c = ImprovementDraft("B", "logs", "r", "c", "t", 0.5)
        merged = Investigator._merge_improvements([b, c], [a, c])
        self.assertEqual([m.title for m in merged], ["A", "B"])
        self.assertEqual(merged[0].category, "metrics")

    def test_assess_without_assessor(self):
        import asyncio

        investigator = Investigator(None, None)
        self.assertEqual(
            asyncio.run(
                investigator._assess(
                    incident={},
                    alerts=[],
                    evidence=[],
                    candidates=[],
                    affected_service="p",
                    evidence_prefix="ev",
                )
            ),
            {},
        )

    def test_assess_with_assessor_and_exception(self):
        import asyncio

        async def assessor(pack):
            self.assertIn("incident", pack)
            return {"summary": "ok"}

        investigator = Investigator(None, None, assessor=assessor)
        out = asyncio.run(
            investigator._assess(
                incident={"id": "i", "partition": "p"},
                alerts=[{"alertname": "A"}],
                evidence=[_ev("metric", "q", "s")],
                candidates=[Candidate("p", "p.api", 0.5, 0.5, "r")],
                affected_service="p.api",
                evidence_prefix="ev",
                bundle=None,
            )
        )
        self.assertEqual(out, {"summary": "ok"})

        async def bad_assessor(pack):
            raise RuntimeError("boom")

        investigator2 = Investigator(None, None, assessor=bad_assessor)
        out2 = asyncio.run(
            investigator2._assess(
                incident={},
                alerts=[],
                evidence=[],
                candidates=[],
                affected_service="p",
                evidence_prefix="ev",
            )
        )
        self.assertIn("boom", out2["error"])


class MergeAssessmentTest(unittest.TestCase):
    def _merge(self, **overrides):
        args = dict(
            incident={"partition": "orders"},
            assessment={},
            evidence=[],
            candidates=[],
            affected_service="orders.api",
            errors=[],
            bundle=None,
        )
        args.update(overrides)
        return Investigator._merge_assessment(Investigator(None, None), **args)

    def test_defaults_and_top_candidate(self):
        top = Candidate("orders", "orders.api", 0.5, 0.6, "top rationale")
        result = self._merge(candidates=[top])
        self.assertEqual(result.root_cause_partition, "orders")
        self.assertEqual(result.root_cause_service, "orders.api")
        self.assertEqual(result.confidence, 0.6)
        self.assertEqual(result.rationale, "top rationale")
        self.assertIn("Re-checking", result.falsification)
        self.assertTrue(result.escalate)

    def test_zero_confidence_override_with_no_valid_evidence(self):
        top = Candidate("orders", "orders.api", 0.5, 0.77, "r")
        result = self._merge(
            candidates=[top],
            assessment={
                "root_cause_candidate": {"confidence": 0.0},
                "escalation_reason": "no valid evidence cited",
            },
        )
        self.assertEqual(result.confidence, 0.77)
        self.assertTrue(result.escalate)

    def test_bad_confidence_and_explicit_fields(self):
        result = self._merge(
            assessment={
                "root_cause_candidate": {
                    "partition": "billing",
                    "service": "billing.pay",
                    "confidence": "bad",
                },
                "summary": "explicit summary",
                "rationale": "explicit rationale",
                "falsification": "explicit falsification",
                "recommended_action": "rollback",
                "recommended_target": "billing.pay",
                "evidence_ids": [" ev-1 ", ""],
            }
        )
        self.assertEqual(result.confidence, 0.2)
        self.assertEqual(result.summary, "explicit summary")
        self.assertEqual(result.rationale, "explicit rationale")
        self.assertEqual(result.falsification, "explicit falsification")
        self.assertEqual(result.evidence_ids, [" ev-1 "])
        self.assertTrue(result.cross_partition)
        self.assertEqual(result.recommended_action, "handoff")

    def test_deterministic_action_fallbacks(self):
        evidence = [_ev("metric", 'guardian_probe_up{x}', "value: 0")]
        result = self._merge(
            assessment={"recommended_action": "bogus"},
            evidence=evidence,
        )
        self.assertEqual(result.recommended_action, "escalate")

        result2 = self._merge(
            assessment={"recommended_action": "none"}, evidence=[]
        )
        self.assertEqual(result2.recommended_action, "escalate")

    def test_escalation_reasons_and_bundle_candidates(self):
        bundle = rca_engine.CorrelationBundle(
            partition="orders",
            affected_service="orders.api",
            onset=datetime(2026, 1, 1, tzinfo=timezone.utc),
            candidates=[Candidate("orders", "orders.api", 0.4, 0.4, "r")],
        )
        result = self._merge(
            assessment={
                "root_cause_candidate": {"partition": "orders", "service": "orders.api", "confidence": 0.1},
                "recommended_action": "none",
                "escalation_reason": "operator should look",
            },
            errors=["err"],
            evidence=[_ev("metric", "q", "s")],
            bundle=bundle,
        )
        self.assertTrue(result.escalate)
        self.assertIn("below escalation threshold", result.escalation_reason)
        self.assertIn("no safe, verifiable action", result.escalation_reason)
        self.assertIn("not collect enough evidence", result.escalation_reason)
        self.assertIn("operator should look", result.escalation_reason)
        self.assertEqual(result.recommended_action, "escalate")

    def test_escalate_flag_no_valid_evidence_and_citations(self):
        result = self._merge(
            assessment={"escalate": True, "escalation_reason": "no valid evidence"},
            evidence=[_ev("metric", "q", "ok"), _ev("metric", "q2", "no data")],
        )
        self.assertTrue(result.escalate)
        self.assertEqual(result.evidence_ids, [])

        bundle = rca_engine.CorrelationBundle(
            partition="orders",
            affected_service="orders.api",
            onset=datetime(2026, 1, 1, tzinfo=timezone.utc),
            causal_chain=[rca_engine.CausalStep(stage="root_cause", summary="s")],
            correlated_timeline=[rca_engine.TimelineItem(ts="t", kind="alert", title="a")],
            change_correlations=[rca_engine.ChangeCorrelation(intent="app")],
            slo_impacts=[rca_engine.SLOImpact(slo_id="s")],
        )
        result2 = self._merge(assessment={}, bundle=bundle)
        self.assertEqual(len(result2.causal_chain), 1)
        self.assertEqual(len(result2.correlated_timeline), 1)
        self.assertEqual(len(result2.change_correlations), 1)
        self.assertEqual(len(result2.slo_impacts), 1)


class FakeGuardian:
    async def partition_detail(self, partition):
        return {"health": {"status": "degraded"}, "intents": []}

    async def rollouts(self, partition, since=None, limit=10):
        return {"rollouts": []}

    async def history(self, partition, limit=20):
        return {"events": [], "deployments": []}

    async def topology(self, partition):
        return {"nodes": [], "edges": []}


class FakeDoctor:
    async def guardian_topology(self, partition=None):
        return {"nodes": [], "edges": []}

    async def alerts(self, partition=None):
        return []

    async def slos(self, partition):
        return []

    async def probes(self, partition=None):
        return {"probes": []}

    async def services_discover(self, window):
        return {"services": []}

    async def metric(self, query, at=None):
        return {"data": {"result": []}}

    async def logs(self, partition, **kwargs):
        return {"logs": []}

    async def recent_traces(self, partition, **kwargs):
        return {"traces": []}


class InvestigateIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_investigate_builds_result_and_improvements(self):
        async def assessor(pack):
            return {
                "summary": "assessed",
                "root_cause_candidate": {
                    "partition": "orders",
                    "service": "orders.api",
                    "confidence": 0.9,
                },
                "recommended_action": "restart",
                "recommended_target": "orders.api",
                "evidence_ids": ["ev-0"],
                "improvements": [
                    {
                        "title": "Add metric",
                        "category": "metrics",
                        "proposed_change": "emit",
                        "rationale": "gap",
                    }
                ],
            }

        investigator = Investigator(FakeGuardian(), FakeDoctor(), assessor=assessor)
        result = await investigator.investigate(
            {"id": "i", "partition": "orders", "title": "t"},
            [{"alertname": "A", "labels": {}, "annotations": {}}],
        )
        self.assertIsInstance(result, InvestigationResult)
        self.assertEqual(result.root_cause_service, "orders.api")
        self.assertTrue(result.improvements)

    async def test_investigate_suppresses_improvements_on_failed_evidence(self):
        class FailingDoctor(FakeDoctor):
            async def metric(self, query, at=None):
                raise NightwatchUpstreamError("doctor", "400", status_code=400)

            async def logs(self, partition, **kwargs):
                raise NightwatchUpstreamError("doctor", "400", status_code=400)

        async def assessor(pack):
            return {
                "root_cause_candidate": {"partition": "orders", "confidence": 0.9},
                "recommended_action": "restart",
                "improvements": [{"title": "x", "proposed_change": "y"}],
            }

        investigator = Investigator(FakeGuardian(), FailingDoctor(), assessor=assessor)
        result = await investigator.investigate(
            {"id": "i", "partition": "orders", "title": "t"}, []
        )
        self.assertEqual(result.improvements, [])

    async def test_collect_fleet_anomalies_error_and_payload(self):
        class FleetDoctor(FakeDoctor):
            async def metric(self, query, at=None):
                if "guardian_probe_up" in query:
                    raise NightwatchUpstreamError("doctor", "fail", status_code=500)
                return {
                    "data": {
                        "result": [
                            {"metric": {"guardian_partition": "billing", "service": "billing.pay"}, "value": [0, "0"]},
                            {"metric": {"guardian_partition": ""}, "value": [0, "0"]},
                            {"metric": {"guardian_partition": "orders"}, "value": [0, "0"]},
                            "junk",
                        ]
                    }
                }

        investigator = Investigator(FakeGuardian(), FleetDoctor())
        errors = []
        candidates = await investigator._collect_fleet_anomalies(
            "orders", datetime.now(timezone.utc), [], errors
        )
        self.assertTrue(candidates)
        self.assertEqual(candidates[0].partition, "billing")
        self.assertTrue(errors)
        self.assertIn("fleet metric failed", errors[0])


if __name__ == "__main__":
    unittest.main()
