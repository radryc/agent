import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import rca_engine  # noqa: E402
from app.agent.contracts import EvidenceRecord  # noqa: E402


class TraceTreeAnalyzerTest(unittest.TestCase):
    def test_isolates_leaf_error_span_and_propagation_path(self):
        payload = {
            "trace_id": "abc123def456",
            "spans": [
                {
                    "span_id": "s1",
                    "parent_span_id": "",
                    "partition": "orders",
                    "service": "orders.api",
                    "name": "GET /checkout",
                    "status_code": "STATUS_CODE_ERROR",
                    "duration_ms": 820,
                },
                {
                    "span_id": "s2",
                    "parent_span_id": "s1",
                    "partition": "billing",
                    "service": "billing.api",
                    "name": "POST /charge",
                    "status_code": "STATUS_CODE_ERROR",
                    "duration_ms": 790,
                },
                {
                    "span_id": "s3",
                    "parent_span_id": "s2",
                    "partition": "billing-db",
                    "service": "billing-db.postgres",
                    "name": "SELECT accounts",
                    "status_code": "STATUS_CODE_ERROR",
                    "status_message": "connection pool exhausted",
                    "duration_ms": 760,
                    "start_time": "2026-11-27T10:00:01Z",
                },
            ],
        }
        tree = rca_engine.analyze_trace_tree(payload)
        self.assertEqual(tree["trace_id"], "abc123def456")
        self.assertEqual(tree["error_count"], 3)
        self.assertEqual(len(tree["leaf_error_spans"]), 1)
        leaf = tree["leaf_error_spans"][0]
        self.assertEqual(leaf["partition"], "billing-db")
        self.assertEqual(leaf["service"], "billing-db.postgres")
        self.assertIn("connection pool exhausted", leaf["status_message"])
        self.assertIn("orders.api:GET /checkout", tree["error_propagation_paths"][0])
        self.assertIn("billing-db.postgres:SELECT accounts", tree["error_propagation_paths"][0])


class LogAnalyzerTest(unittest.TestCase):
    def test_template_dedup_baseline_diff_and_trace_pivot(self):
        baseline = [
            {"service": "orders.api", "level": "warn", "line": "cache miss for key 101"},
        ]
        incident = [
            {
                "service": "orders.api",
                "level": "error",
                "line": "upstream 10.0.1.5:8080 refused trace_id=abcdef0123456789abcdef0123456789",
                "timestamp": "2026-11-27T10:01:00Z",
            },
            {
                "service": "orders.api",
                "level": "error",
                "line": "upstream 10.0.1.9:8080 refused trace_id=fedcba9876543210fedcba9876543210",
                "timestamp": "2026-11-27T10:02:00Z",
            },
            {"service": "orders.api", "level": "warn", "line": "cache miss for key 202"},
        ]
        res = rca_engine.analyze_logs(incident, baseline, default_partition="orders")
        self.assertEqual(res["error_records"], 3)
        self.assertEqual(len(res["templates"]), 2)
        top = res["templates"][0]
        self.assertEqual(top["classification"], "new_in_incident")
        self.assertEqual(top["count"], 2)
        self.assertIn("<IP>", top["template"])
        self.assertEqual(len(res["trace_ids"]), 2)


class MetricDeltaAnalyzerTest(unittest.TestCase):
    def test_selects_discovered_metrics_and_rejects_zero_false_positives(self):
        queries = rca_engine.select_partition_metrics(
            [
                "http_server_request_duration_count",
                "http_server_request_duration_bucket",
                "k8s_top_pod_cpu_usage_millicores",
            ],
            "orders",
        )
        promqls = [q["promql"] for q in queries]
        self.assertTrue(any("http_server_request_duration_count" in p for p in promqls))
        self.assertTrue(any("histogram_quantile(0.95" in p for p in promqls))
        self.assertTrue(any("k8s_top_pod_cpu_usage_millicores" in p for p in promqls))

        onset = datetime(2026, 11, 27, 10, 0, 0, tzinfo=timezone.utc)
        t0 = (onset - timedelta(minutes=10)).timestamp()
        t1 = (onset + timedelta(minutes=2)).timestamp()
        deltas = rca_engine.analyze_metric_deltas(
            [
                # Healthy zero error rate must NOT be flagged anomalous
                {
                    "signal": "errors",
                    "promql": "5xx",
                    "payload": {
                        "data": {
                            "result": [
                                {
                                    "metric": {"service": "orders.healthy"},
                                    "values": [[t0, "0"], [t1, "0"]],
                                }
                            ]
                        }
                    },
                },
                # Real latency spike (+200%) must be flagged
                {
                    "signal": "latency",
                    "promql": "p95",
                    "payload": {
                        "data": {
                            "result": [
                                {
                                    "metric": {"service": "orders.api", "guardian_partition": "orders"},
                                    "values": [[t0, "0.1"], [t1, "0.35"]],
                                }
                            ]
                        }
                    },
                },
            ],
            onset,
        )
        self.assertEqual(len(deltas["anomalies"]), 1)
        self.assertEqual(deltas["anomalies"][0]["service"], "orders.api")


class GuardianAndCorrelatorTest(unittest.TestCase):
    def test_correlates_rollout_trace_leaf_and_directed_topology(self):
        onset = datetime(2026, 11, 27, 10, 5, 0, tzinfo=timezone.utc)
        end = datetime(2026, 11, 27, 10, 15, 0, tzinfo=timezone.utc)
        guardian_state = rca_engine.analyze_guardian_state(
            "orders",
            detail={
                "health": {"status": "degraded"},
                "intents": [
                    {
                        "name": "app",
                        "status": "Drifted",
                        "assets": [{"name": "api", "observedHealth": "failing", "summary": "crashloop"}],
                    }
                ],
            },
            rollouts_payload={
                "rollouts": [
                    {
                        "intent": "app",
                        "deploymentRevision": "rev-42",
                        "appliedAt": "2026-11-27T10:02:00Z",
                        "healthStatus": "failing",
                        "assets": [{"name": "api", "version": "v2.1.0", "change": "updated"}],
                    }
                ]
            },
            history_payload={},
            intent_activities={"app": {"lastError": "APPLY failed: image pull backoff"}},
            onset=onset,
        )
        self.assertIn("app", guardian_state["drifted_intents"])
        self.assertIn("orders.app.api", guardian_state["failing_assets"])
        self.assertEqual(len(guardian_state["changes"]), 1)
        self.assertEqual(guardian_state["changes"][0].minutes_before_onset, 3.0)

        bundle = rca_engine.correlate_candidates(
            partition="orders",
            affected_service="orders.app.api",
            onset=onset,
            end=end,
            alerts=[
                {
                    "alertname": "HighErrorRate",
                    "partition": "orders",
                    "service": "orders.app.api",
                    "severity": "critical",
                    "starts_at": onset,
                    "target_partition": "billing",
                    "target_service": "billing.payments.api",
                }
            ],
            fleet_alerts=[
                {
                    "alertname": "BillingDBTimeout",
                    "partition": "billing",
                    "service": "billing.payments.api",
                    "status": "firing",
                    "starts_at": onset - timedelta(seconds=120),
                }
            ],
            fleet_topology={
                "nodes": [
                    {"id": "n1", "partition": "orders", "name": "api", "asset": "api"},
                    {"id": "n2", "partition": "billing", "name": "api", "asset": "payments.api", "status": "failing"},
                    {"id": "n0", "partition": "gateway", "name": "edge", "asset": "edge"},
                ],
                "edges": [
                    {"from": "n0", "to": "n1", "relation": "calls"},
                    {"from": "n1", "to": "n2", "relation": "calls"},
                ],
            },
            trace_analyses=[
                {
                    "trace_id": "tr-1",
                    "error_count": 2,
                    "leaf_error_spans": [
                        {
                            "partition": "billing",
                            "service": "billing.payments.api",
                            "name": "POST /charge",
                            "status_message": "503 unavailable",
                            "trace_id": "tr-1",
                            "start_time": "2026-11-27T10:06:00Z",
                        }
                    ],
                    "error_propagation_paths": ["orders.api -> billing.payments.api (503 unavailable)"],
                }
            ],
            log_analysis={"total_records": 5, "error_records": 2, "templates": [], "trace_ids": ["tr-1"]},
            metric_analysis={"anomalies": [], "down_services": [], "summaries": []},
            guardian_analysis=guardian_state,
            failing_probes=[
                {
                    "name": "orders-to-billing",
                    "partition": "orders",
                    "target_partition": "billing",
                    "target_service": "billing.payments.api",
                    "error": "HTTP 503",
                    "checked_at": "2026-11-27T10:05:30Z",
                }
            ],
            slos=[
                {
                    "id": "orders-avail",
                    "name": "Orders availability",
                    "service": "orders.app.api",
                    "objective": 99.0,
                    "status": {"state": "fast_burn", "budgetRemaining": 15.0, "fastBurn": 18.0},
                }
            ],
            evidence=[
                EvidenceRecord(id="ev-0", kind="trace", source="doctor", query="trace", result_summary="ok"),
            ],
            evidence_ids_by_tag={"trace": ["ev-0"], "rollout": ["ev-0"], "topology": ["ev-0"], "alert": ["ev-0"], "probe": ["ev-0"]},
        )

        # Billing (downstream callee + trace leaf + earlier alert + failing probe) outranks upstream gateway caller
        self.assertTrue(bundle.candidates)
        self.assertEqual(bundle.candidates[0].partition, "billing")
        self.assertNotIn("gateway", [c.partition for c in bundle.candidates])
        self.assertGreaterEqual(bundle.candidates[0].confidence, 0.70)
        stages = [step.stage for step in bundle.causal_chain]
        self.assertIn("change", stages)
        self.assertIn("root_cause", stages)
        self.assertIn("propagation", stages)
        self.assertIn("impact", stages)
        # Ensure no hardcoded doctor/k8s-main leaks into improvements
        for imp in bundle.improvements:
            self.assertNotIn("k8s-main", imp.title)
            self.assertNotIn("doctor", imp.title.lower())


if __name__ == "__main__":
    unittest.main()
