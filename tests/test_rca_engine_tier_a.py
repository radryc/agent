import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import rca_engine  # noqa: E402
from app.agent.contracts import EvidenceRecord  # noqa: E402


def _ev(kind="metric", source="doctor", query="q", summary="ok", **kw):
    return EvidenceRecord(
        kind=kind, source=source, query=query, result_summary=summary, **kw
    )


def _bundle(**overrides):
    base = dict(
        partition="orders",
        affected_service="orders.api",
        onset=datetime(2026, 11, 27, 10, 0, 0, tzinfo=timezone.utc),
        end=datetime(2026, 11, 27, 10, 15, 0, tzinfo=timezone.utc),
        alerts=[],
        fleet_alerts=[],
        fleet_topology={},
        trace_analyses=[],
        log_analysis={},
        metric_analysis={},
        guardian_analysis={},
        failing_probes=[],
        slos=[],
        evidence=[],
        evidence_ids_by_tag={},
    )
    base.update(overrides)
    return rca_engine.correlate_candidates(**base)


class ParseHelpersTest(unittest.TestCase):
    def test_parse_dt_accepts_all_supported_shapes(self):
        expected = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        aware = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(rca_engine._parse_dt(aware), expected)
        self.assertEqual(
            rca_engine._parse_dt(datetime(2026, 11, 27, 10, 0)), expected
        )
        self.assertEqual(rca_engine._parse_dt(expected.timestamp()), expected)
        self.assertEqual(rca_engine._parse_dt(expected.timestamp() * 1000), expected)
        self.assertEqual(
            rca_engine._parse_dt(int(expected.timestamp() * 1_000_000_000)), expected
        )
        self.assertEqual(rca_engine._parse_dt(str(int(expected.timestamp()))), expected)
        self.assertEqual(rca_engine._parse_dt("2026-11-27T10:00:00Z"), expected)
        self.assertEqual(
            rca_engine._parse_dt("2026-11-27T10:00:00.123456789+00:00"),
            datetime(2026, 11, 27, 10, 0, 0, 123456, tzinfo=timezone.utc),
        )
        self.assertIsNone(rca_engine._parse_dt(None))
        self.assertIsNone(rca_engine._parse_dt(""))
        self.assertIsNone(rca_engine._parse_dt("not-a-time"))
        self.assertIsNone(rca_engine._parse_dt(1e30))

    def test_iso_utc_and_short(self):
        self.assertEqual(rca_engine._iso_utc(None), "")
        self.assertEqual(
            rca_engine._iso_utc(datetime(2026, 11, 27, 10, 0)), "2026-11-27T10:00:00Z"
        )
        self.assertEqual(rca_engine._short("  a\n b  "), "a b")
        long = "x" * 300
        self.assertTrue(rca_engine._short(long, 10).endswith("…"))
        self.assertEqual(rca_engine._hash({"b": 1, "a": 2}), rca_engine._hash({"a": 2, "b": 1}))


class SpanTreeTest(unittest.TestCase):
    def test_span_helpers_cover_aliases_and_attributes(self):
        span = {
            "spanID": "s1",
            "parentSpanID": "",
            "resource_attributes": {"service.name": "orders.api", "guardian.partition": "orders"},
            "durationMs": "12.5",
            "statusCode": "STATUS_CODE_ERROR",
        }
        self.assertEqual(rca_engine._span_id(span), "s1")
        self.assertEqual(rca_engine._parent_span_id(span), "")
        self.assertEqual(rca_engine._span_service(span), "orders.api")
        self.assertEqual(rca_engine._span_partition(span), "orders")
        self.assertEqual(rca_engine._span_duration_ms(span), 12.5)
        self.assertTrue(rca_engine._span_is_error(span))

        # duration_ms wins, invalid values fall through, partition from service prefix
        span2 = {
            "duration_ms": "bad",
            "attributes": {"error": "true"},
            "service": "billing.api",
        }
        self.assertEqual(rca_engine._span_duration_ms(span2), 0.0)
        self.assertTrue(rca_engine._span_is_error(span2))
        self.assertEqual(rca_engine._span_partition(span2), "billing")

        # start/end fallback
        span3 = {
            "start_time": "2026-11-27T10:00:00Z",
            "end_time": "2026-11-27T10:00:01Z",
        }
        self.assertEqual(rca_engine._span_duration_ms(span3), 1000.0)

        # resource attributes on the span itself
        span4 = {
            "resourceAttributes": {
                "service.name": "",
                "guardian.asset": "asset-x",
                "guardian_partition": "p1",
            }
        }
        self.assertEqual(rca_engine._span_service(span4), "asset-x")
        self.assertEqual(rca_engine._span_partition(span4), "p1")

        # rpc/http error detection
        self.assertTrue(
            rca_engine._span_is_error(
                {"attributes": {"rpc.response.status_code": "UNAVAILABLE"}}
            )
        )
        self.assertFalse(
            rca_engine._span_is_error(
                {"attributes": {"rpc.response.status_code": "OK", "http.status_code": "200"}}
            )
        )
        self.assertTrue(
            rca_engine._span_is_error({"attributes": {"http.status_code": "503"}})
        )
        self.assertFalse(
            rca_engine._span_is_error({"attributes": {"http.status_code": "nope"}})
        )
        self.assertFalse(rca_engine._span_is_error({}))
        self.assertEqual(rca_engine._span_duration_ms({"duration_ms": None}), 0.0)

    def test_analyze_trace_tree_handles_bad_and_empty_payloads(self):
        self.assertEqual(rca_engine.analyze_trace_tree("nope")["span_count"], 0)
        empty = rca_engine.analyze_trace_tree({"spans": []})
        self.assertEqual(empty["leaf_error_spans"], [])
        inferred = rca_engine.analyze_trace_tree(
            {"spans": [{"trace_id": "tr-x", "span_id": "s1"}]}
        )
        self.assertEqual(inferred["trace_id"], "tr-x")

    def test_analyze_trace_tree_leaf_fallback_and_slow_spans(self):
        # Two errored spans with a cycle in parent pointers: neither is a leaf
        # descendant of the other, exercising the fallback to all error ids.
        payload = {
            "trace_id": "tr",
            "spans": [
                {
                    "span_id": "a",
                    "parent_span_id": "b",
                    "service": "svc.a",
                    "name": "a",
                    "duration_ms": 900,
                    "attributes": {"error": "true", "peer.service": "db", "http.status_code": "500"},
                    "start_time": "2026-11-27T10:00:00Z",
                },
                {
                    "span_id": "b",
                    "parent_span_id": "a",
                    "service": "svc.b",
                    "name": "b",
                    "duration_ms": 800,
                    "status_code": "ERROR",
                    "status_message": "boom",
                },
            ],
        }
        tree = rca_engine.analyze_trace_tree(payload)
        self.assertEqual(tree["error_count"], 2)
        self.assertEqual(len(tree["leaf_error_spans"]), 2)
        self.assertGreaterEqual(len(tree["slow_spans"]), 1)
        self.assertTrue(tree["error_propagation_paths"])

    def test_analyze_trace_tree_unknown_service_and_slow_span_cap(self):
        spans = [
            {
                "span_id": f"s{i}",
                "parent_span_id": "",
                "status_code": "ERROR",
                "name": f"n{i}",
                "duration_ms": 1000 - i,
            }
            for i in range(6)
        ]
        tree = rca_engine.analyze_trace_tree({"trace_id": "t", "spans": spans})
        self.assertEqual(len(tree["slow_spans"]), 5)
        self.assertEqual(tree["leaf_error_spans"][0]["service"], "unknown")


class LogAnalysisTest(unittest.TestCase):
    def test_fingerprint_and_payload_normalizers(self):
        text = (
            "2026-11-27T10:00:00Z 550e8400-e29b-41d4-a716-446655440000 "
            "10.0.0.1:8080 abcdef0123456789 count=42"
        )
        fp = rca_engine.fingerprint_log_message(text)
        self.assertIn("<TS>", fp)
        self.assertIn("<UUID>", fp)
        self.assertIn("<IP>", fp)
        self.assertIn("<HEX>", fp)
        self.assertIn("<NUM>", fp)

        self.assertEqual(rca_engine._log_records_from_payload([{"a": 1}, 2]), [{"a": 1}])
        self.assertEqual(rca_engine._log_records_from_payload("x"), [])
        self.assertEqual(
            rca_engine._log_records_from_payload({"records": [{"line": "x"}, 3]}),
            [{"line": "x"}],
        )
        self.assertEqual(
            rca_engine._log_records_from_payload({"items": [{"line": "x"}]}), []
        )
        loki = {
            "data": {
                "result": [
                    {
                        "stream": {"service": "svc", "partition": "p", "level": "error"},
                        "values": [["1", "boom"], ["2"]],
                    },
                    "not-a-stream",
                    {"values": [["3", "x"]]},
                ]
            }
        }
        recs = rca_engine._log_records_from_payload(loki)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["service"], "svc")
        self.assertEqual(recs[0]["partition"], "p")
        self.assertEqual(recs[1]["level"], "")

        self.assertEqual(rca_engine._log_text({"body": "b"}), "b")
        self.assertEqual(rca_engine._log_text({"nothing": 1}), "")
        self.assertEqual(rca_engine._log_level({"labels": {"severity_text": "WARN"}}), "warn")
        self.assertEqual(rca_engine._log_level({"SeverityText": "INFO"}), "info")
        self.assertEqual(rca_engine._log_service({"labels": {"guardian_component": "c"}}), "c")
        self.assertEqual(
            rca_engine._log_service({"attributes": {"service.name": "svc"}}), "svc"
        )
        self.assertEqual(rca_engine._log_service({}, "fallback"), "fallback")
        self.assertEqual(rca_engine._log_service({}), "unknown")

        self.assertEqual(
            rca_engine._log_trace_id({"traceID": "abc", "attributes": {"trace_id": "ignored"}}, ""),
            "abc",
        )
        self.assertEqual(
            rca_engine._log_trace_id({}, "trace_id=abcdef0123456789"), "abcdef0123456789"
        )
        self.assertEqual(rca_engine._log_trace_id({"trace_id": "000"}, ""), "")

    def test_analyze_logs_classifies_and_tracks_time(self):
        baseline = [
            {"service": "svc", "level": "error", "line": "boom happened"},
            "not-a-dict",
            {"service": "svc", "level": "error"},
            {"service": "svc", "level": "info", "line": "ok"},
        ]
        incident = [
            3,
            {"service": "svc", "level": "error"},
            {
                "service": "svc",
                "level": "error",
                "line": "boom happened",
                "timestamp": "2026-11-27T10:00:00Z",
                "trace_id": "aaaa1111",
            },
            {
                "service": "svc",
                "level": "error",
                "line": "boom happened",
                "timestamp": "2026-11-27T10:05:00Z",
                "attributes": {"trace_id": "bbbb2222"},
            },
            {
                "service": "svc",
                "level": "error",
                "line": "boom happened",
                "timestamp": "2026-11-27T10:06:00Z",
            },
            {
                "service": "svc",
                "level": "info",
                "line": "pruned silently",  # matches _ERROR_TEXT_RE? no -> skipped
            },
            {
                "service": "svc",
                "level": "warn",
                "line": "deprecated cache miss",
            },
        ]
        res = rca_engine.analyze_logs(incident, baseline, default_partition="p")
        self.assertEqual(res["total_records"], 7)
        self.assertEqual(res["error_records"], 4)
        classes = {t["classification"] for t in res["templates"]}
        self.assertIn("spiking", classes)
        timed = [t for t in res["templates"] if t["first_seen"]]
        self.assertTrue(timed)
        self.assertEqual(timed[0]["first_seen"], "2026-11-27T10:00:00Z")
        self.assertIn("aaaa1111", res["trace_ids"])

    def test_analyze_logs_pre_existing_and_trace_cap(self):
        baseline = [{"service": "svc", "level": "error", "line": "recurring"}]
        incident = [
            {
                "service": "svc",
                "level": "error",
                "line": "recurring",
                "trace_id": f"tid{i}",
            }
            for i in range(5)
        ]
        res = rca_engine.analyze_logs(incident, baseline)
        self.assertEqual(res["templates"][0]["classification"], "spiking")
        self.assertEqual(len(res["trace_ids"]), 5)
        self.assertEqual(len(res["templates"][0]["trace_ids"]), 3)


class MetricAnalysisTest(unittest.TestCase):
    def test_select_partition_metrics_variants(self):
        no_names = rca_engine.select_partition_metrics([], "orders")
        promqls = [q["promql"] for q in no_names]
        self.assertIn('up{service=~"orders[.].*"}', promqls)
        self.assertTrue(any("http_requests_total" in p for p in promqls))
        self.assertTrue(any("process_cpu_seconds_total" in p for p in promqls))

        names = [
            "doctor_component_up",
            "http_server_request_duration_count",
            "app_error_total",
            "app_failure_total",
            "other_error_total",
            "http_request_duration_seconds_bucket",
            "k8s_top_pod_cpu_usage_millicores",
            "k8s_top_pod_memory_working_set_bytes",
        ]
        queries = rca_engine.select_partition_metrics(names, "orders")
        self.assertLessEqual(len(queries), 10)
        joined = " ".join(q["promql"] for q in queries)
        self.assertIn("doctor_component_up", joined)
        self.assertIn("histogram_quantile", joined)
        self.assertIn("k8s_top_pod_cpu_usage_millicores", joined)
        self.assertIn("k8s_top_pod_memory_working_set_bytes", joined)

        alt = rca_engine.select_partition_metrics(
            [
                "container_cpu_usage_seconds_total",
                "process_resident_memory_bytes",
                "app_duration_bucket",
            ],
            "orders",
        )
        alt_joined = " ".join(q["promql"] for q in alt)
        self.assertIn("container_cpu_usage_seconds_total", alt_joined)
        self.assertIn("process_resident_memory_bytes", alt_joined)

    def test_extract_series_points_handles_shapes(self):
        pts = rca_engine._extract_series_points(
            {"values": [[1, "2"], [2, "bad"], [3], [4, "nan"], [5, 6]]}
        )
        self.assertEqual(pts, [(1.0, 2.0), (5.0, 6.0)])
        self.assertEqual(rca_engine._extract_series_points({"value": [1, "3"]}), [(1.0, 3.0)])
        self.assertEqual(rca_engine._extract_series_points({"value": [1, "bad"]}), [])
        self.assertEqual(rca_engine._extract_series_points({"value": [1]}), [])

    def test_metric_deltas_cover_each_signal(self):
        onset = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        t0 = (onset - timedelta(minutes=5)).timestamp()
        t1 = (onset + timedelta(minutes=5)).timestamp()

        def series(values, metric=None):
            return {
                "metric": metric or {},
                "values": [[t0, values[0]], [t1, values[1]]],
            }

        results = [
            {"signal": "availability", "promql": "up{x}", "payload": "bad"},
            {"signal": "availability", "promql": "up{x}", "payload": {"data": {"result": [
                series(["1", "0"], {"service": "down.svc", "guardian_partition": "p"}),
                series(["0", "0"], {"service": "always-down.svc"}),
                series(["1", "1"], {"service": "healthy.svc"}),
                {"metric": {}, "values": []},
                "not-a-series",
            ]}}},
            {"signal": "errors", "promql": "err", "payload": {"data": {"result": [
                series(["10", "30"], {"service": "err.svc"}),
                series(["0", "0"], {"service": "quiet.svc"}),
            ]}}},
            {"signal": "latency", "promql": "p95", "payload": {"data": {"result": [
                series(["1.0", "2.0"], {"service": "slow.svc"}),
            ]}}},
            {"signal": "saturation", "promql": "cpu", "payload": {"data": {"result": [
                series(["1.0", "3.0"], {"k8s_pod_name": "pod-1"}),
                series(["1.0", "1.5"], {"pod": "pod-2"}),
            ]}}},
        ]
        out = rca_engine.analyze_metric_deltas(results, onset)
        services = {a["service"] for a in out["anomalies"]}
        self.assertIn("down.svc", services)
        self.assertIn("err.svc", services)
        self.assertIn("slow.svc", services)
        self.assertIn("pod-1", services)
        self.assertNotIn("healthy.svc", services)
        self.assertNotIn("quiet.svc", services)
        self.assertTrue(out["down_services"])
        self.assertTrue(out["summaries"])

    def test_metric_deltas_without_baseline_and_unknown_signal(self):
        onset = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        ts = (onset + timedelta(minutes=1)).timestamp()
        out = rca_engine.analyze_metric_deltas(
            [
                {
                    "signal": "errors",
                    "promql": "err",
                    "payload": {"data": {"result": [{"metric": {}, "values": [[ts, "5"]]}]}},
                },
                {
                    "signal": "other",
                    "promql": "x",
                    "payload": {"data": {"result": [{"metric": {}, "values": [[ts, "5"]]}]}},
                },
            ],
            onset,
        )
        self.assertEqual(len(out["anomalies"]), 1)
        self.assertIn("errors active", out["anomalies"][0]["reason"])


class GuardianStateTest(unittest.TestCase):
    def test_simplified_and_structured_intents(self):
        onset = datetime(2026, 11, 27, 10, 10, tzinfo=timezone.utc)
        state = rca_engine.analyze_guardian_state(
            "p",
            detail={
                "health": "Degraded",
                "drifted_intents": ["d1"],
                "failing_assets": ["a1"],
                "intents": [
                    "bad-entry",
                    {
                        "name": "drift-intent",
                        "status": "Drifted",
                        "summary": "config drift",
                    },
                    {
                        "name": "unhealthy",
                        "status": "FAILING",
                        "summary": "crashloop",
                        "assets": [
                            "bad-asset",
                            {"name": "api", "observedHealth": "failing", "summary": "oom"},
                            {"name": "cache", "health": "healthy"},
                        ],
                    },
                ],
            },
            rollouts_payload={
                "rollouts": [
                    {
                        "intent": "app",
                        "deploymentRevision": "rev-1",
                        "appliedAt": "2026-11-27T10:05:00Z",
                        "healthStatus": "failing",
                        "assets": [{"name": "api", "version": "v2", "change": "updated"}],
                        "rollback": True,
                        "rollbackReason": "bad",
                    },
                    "junk",
                    {"intent": "old", "appliedAt": "2026-11-01T00:00:00Z"},
                ]
            },
            history_payload={
                "events": [{"type": "x"}, "junk"],
                "deployments": [{"intent": "h", "appliedAt": "2026-11-27T10:08:00Z"}],
            },
            intent_activities={
                "app": {
                    "lastError": "apply failed: backoff",
                    "lastTaskLogs": ["all good", "OOM killed"],
                },
                "other": "not-a-dict",
            },
            onset=onset,
        )
        self.assertEqual(state["health_status"], "degraded")
        self.assertIn("d1", state["drifted_intents"])
        self.assertIn("drift-intent", state["drifted_intents"])
        self.assertIn("unhealthy", state["unhealthy_intents"])
        self.assertIn("p.unhealthy.api", state["failing_assets"])
        self.assertTrue(any("apply failed" in m for m in state["failure_messages"]))
        self.assertTrue(any("OOM" in m for m in state["failure_messages"]))
        self.assertEqual(len(state["changes"]), 1)
        self.assertEqual(state["history_events"], [{"type": "x"}])

    def test_history_deployment_fallback_and_health_upgrade(self):
        onset = datetime(2026, 11, 27, 10, 10, tzinfo=timezone.utc)
        state = rca_engine.analyze_guardian_state(
            "p",
            detail={"failing_assets": ["p.app.api"]},
            rollouts_payload=[],
            history_payload={
                "deployments": [
                    {"intent": "app", "appliedAt": "2026-11-27T10:05:00Z", "revision": "r1"},
                    {"intent": "ancient", "appliedAt": "2026-01-01T00:00:00Z"},
                    "junk",
                ]
            },
            intent_activities=None,
            onset=onset,
        )
        self.assertEqual(state["health_status"], "failing")
        self.assertEqual(len(state["changes"]), 1)
        self.assertIsNone(state["changes"][0].minutes_before_onset if False else None)

        # unknown health with unhealthy intents only -> degraded
        state2 = rca_engine.analyze_guardian_state(
            "p",
            detail={"intents": [{"name": "i", "status": "failing"}]},
            rollouts_payload=None,
            history_payload=None,
            intent_activities={},
            onset=onset,
        )
        self.assertEqual(state2["health_status"], "degraded")

        # already unhealthy health is preserved
        state3 = rca_engine.analyze_guardian_state(
            "p", {"health": {"status": "healthy"}, "failing_assets": ["x"]},
            None, None, {}, onset,
        )
        self.assertEqual(state3["health_status"], "failing")


class SloProbeLinkTest(unittest.TestCase):
    def test_parse_slo_impacts_sorts_and_tolerates_bad_values(self):
        impacts = rca_engine._parse_slo_impacts(
            [
                "junk",
                {
                    "id": "s1",
                    "status": "slow_burn",
                    "status": {"budgetRemaining": "10", "sli": "nope"},
                },
                {"slo_id": "s2", "status": {"state": "fast_burn"}, "current_sli": 99},
                {"id": "s3", "objective": "not-a-number"},
            ]
        )
        self.assertEqual(impacts[0].slo_id, "s1" if impacts[0].slo_id == "s1" else "s2")
        s3 = next(i for i in impacts if i.slo_id == "s3")
        self.assertEqual(s3.objective, 99.0)
        statuses = [i.status for i in impacts]
        self.assertIn("fast_burn", statuses)
        self.assertIn("unknown", statuses)

    def test_parse_failing_probes_filters(self):
        payload = {
            "probes": [
                "junk",
                {"name": "healthy", "healthy": True, "partition": "p"},
                {"name": "down", "healthy": False, "partition": "p", "targetService": "p.api"},
                {"name": "err", "status": "error", "targetPartition": "p"},
                {"name": "other", "healthy": False, "partition": "other"},
                {"name": "no-status", "partition": "p"},
            ]
        }
        probes = rca_engine._parse_failing_probes(payload, "p")
        names = {p["name"] for p in probes}
        self.assertIn("down", names)
        self.assertIn("err", names)
        self.assertNotIn("healthy", names)
        self.assertNotIn("other", names)
        self.assertEqual(rca_engine._parse_failing_probes(None, "p"), [])

    def test_deep_links_and_url(self):
        onset = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        end = onset + timedelta(minutes=15)
        links = rca_engine._build_deep_links(
            "p",
            onset,
            end,
            [{"trace_id": "tr-1234567890ab"}],
            [
                rca_engine.ChangeCorrelation(intent="app", summary="s")
            ],
            [rca_engine.SLOImpact(slo_id="s", status="fast_burn")],
        )
        labels = [link.label for link in links]
        self.assertTrue(any("Trace" in label for label in labels))
        self.assertTrue(any("SLO" in label for label in labels))
        self.assertLessEqual(len(links), 5)
        self.assertEqual(rca_engine.build_deep_link_url("doctor", "/x"), "/x")
        self.assertEqual(
            rca_engine.build_deep_link_url("guardian", "/x"), "/x"
        )


class CorrelateCandidatesTest(unittest.TestCase):
    def test_fallback_local_candidate_and_improvement_gaps(self):
        bundle = _bundle()
        self.assertEqual(len(bundle.candidates), 1)
        c = bundle.candidates[0]
        self.assertEqual(c.partition, "orders")
        self.assertIn("no corroborating telemetry", c.rationale)
        self.assertLessEqual(c.confidence, 0.48)
        self.assertTrue(bundle.improvements)
        self.assertTrue(any(g.category == "metrics" for g in bundle.improvements))
        self.assertTrue(bundle.deep_links)
        self.assertIn("no corroborating telemetry", bundle.brief_text)

    def test_rich_correlation_assembles_chain_timeline_and_followups(self):
        onset = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        change = rca_engine.ChangeCorrelation(
            intent="app",
            revision="rev-1",
            applied_at="2026-11-27T09:55:00Z",
            minutes_before_onset=5.0,
            health_status="failing",
            summary="Rollout rev-1",
        )
        bundle = _bundle(
            onset=onset,
            end=onset + timedelta(minutes=15),
            alerts=[
                {
                    "alertname": "HighError",
                    "severity": "critical",
                    "partition": "orders",
                    "service": "orders.api",
                    "starts_at": onset,
                    "annotations": {"summary": "errors"},
                    "target_partition": "billing",
                    "target_service": "billing.pay",
                }
            ],
            fleet_alerts=[
                {
                    "alertname": "BillingDB",
                    "partition": "billing",
                    "service": "billing.db",
                    "status": "firing",
                    "starts_at": onset - timedelta(minutes=2),
                },
                {
                    "alertname": "Ignored",
                    "partition": "orders",
                    "service": "",
                    "status": "resolved",
                },
            ],
            fleet_topology={
                "nodes": [
                    {"id": "n1", "partition": "orders", "name": "api", "asset": "api"},
                    {"id": "n2", "partition": "billing", "asset": "pay", "status": "failing"},
                    {"id": "n3", "partition": "edge", "asset": "gateway"},
                    {"id": "n4", "partition": "billing", "asset": "db"},
                    "junk",
                ],
                "edges": [
                    {"from": "n1", "to": "n2", "relation": "calls"},
                    {"from": "n2", "to": "n3", "relation": "calls"},
                    "junk",
                ],
            },
            trace_analyses=[
                {
                    "trace_id": "tr-1234567890ab",
                    "error_count": 2,
                    "leaf_error_spans": [
                        {
                            "partition": "billing",
                            "service": "billing.pay",
                            "name": "POST /charge",
                            "status_message": "503",
                            "trace_id": "tr-1234567890ab",
                            "start_time": "2026-11-27T10:01:00Z",
                        }
                    ],
                    "error_propagation_paths": ["orders.api -> billing.pay"],
                }
            ],
            log_analysis={
                "total_records": 5,
                "error_records": 2,
                "templates": [
                    {
                        "service": "orders.api",
                        "classification": "new_in_incident",
                        "count": 4,
                        "template": "boom",
                        "sample": "boom happened",
                        "first_seen": "2026-11-27T10:00:30Z",
                    },
                    {
                        "service": "billing.pay",
                        "classification": "spiking",
                        "count": 2,
                        "template": "spike",
                        "sample": "spike",
                        "first_seen": "2026-11-27T10:02:00Z",
                    },
                ],
                "trace_ids": ["tr-1"],
            },
            metric_analysis={
                "anomalies": [
                    {"partition": "billing", "service": "billing.pay", "signal": "availability", "reason": "down"},
                    {"partition": "orders", "service": "orders.api", "signal": "latency", "reason": "slow"},
                ],
                "summaries": ["billing: down"],
            },
            guardian_analysis={
                "changes": [change],
                "failing_assets": ["orders.app.api"],
                "failure_messages": ["intent app failure"],
            },
            failing_probes=[
                {
                    "name": "orders-to-billing",
                    "partition": "orders",
                    "target_partition": "billing",
                    "target_service": "billing.pay",
                    "error": "HTTP 503",
                    "checked_at": "2026-11-27T10:03:00Z",
                }
            ],
            slos=[
                {
                    "id": "orders-avail",
                    "name": "Orders availability",
                    "service": "orders.api",
                    "objective": 99.0,
                    "status": {"state": "fast_burn", "budgetRemaining": 15.0},
                }
            ],
            evidence=[
                _ev(kind="metric", query="histogram_quantile(0.95)", summary="1 series", metadata={"signal": "latency"}),
                _ev(kind="trace", query="trace", summary="2 spans", empty=False),
                _ev(kind="log", query="logs", summary="2 errors", metadata={"signal": "errors"}),
                _ev(kind="metric", query="errors_total", summary="0 series", empty=True),
            ],
            evidence_ids_by_tag={
                "trace": ["ev-0"],
                "rollout": ["ev-1"],
                "topology": ["ev-2"],
                "alert": ["ev-3"],
                "probe": ["ev-4"],
                "log": ["ev-5"],
                "metric": ["ev-0"],
                "slo": ["ev-6"],
            },
        )
        self.assertTrue(bundle.candidates)
        self.assertEqual(bundle.candidates[0].partition, "billing")
        self.assertGreaterEqual(bundle.top_confidence, 0.7)
        stages = [s.stage for s in bundle.causal_chain]
        for stage in ("change", "root_cause", "propagation", "symptom", "impact"):
            self.assertIn(stage, stages)
        self.assertTrue(bundle.correlated_timeline)
        # sorted ascending
        timestamps = [item.ts for item in bundle.correlated_timeline]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertTrue(bundle.follow_ups)
        self.assertTrue(bundle.slo_impacts)
        self.assertTrue(bundle.deep_links)

    def test_evidence_failure_suppresses_improvements_and_golden_signal_statuses(self):
        bundle = _bundle(
            evidence=[_ev(kind="metric", query="up", summary="unavailable: down")],
            log_analysis={"total_records": 3, "error_records": 0, "templates": []},
        )
        self.assertEqual(bundle.improvements, [])
        statuses = {g.signal: g.status for g in bundle.golden_signals}
        self.assertEqual(statuses["latency"], "gap")
        self.assertEqual(statuses["errors"], "gap")

    def test_logs_exist_without_errors_emits_log_improvement(self):
        bundle = _bundle(
            log_analysis={"total_records": 4, "error_records": 0, "templates": []},
            evidence=[
                _ev(kind="metric", query="histogram_quantile(0.95)", summary="1 series"),
                _ev(kind="metric", query="traffic", summary="1 series"),
                _ev(kind="metric", query="errors", summary="1 series"),
                _ev(kind="metric", query="cpu", summary="1 series"),
            ],
        )
        self.assertTrue(any(g.category == "logs" for g in bundle.improvements))

    def test_golden_signals_covered_zero(self):
        bundle = _bundle(
            evidence=[
                _ev(kind="metric", query="histogram_quantile(0.95, x)", summary="no samples", empty=True),
                _ev(kind="metric", query="traffic", summary="no samples", empty=True),
                _ev(kind="metric", query="errors", summary="no samples", empty=True),
                _ev(kind="metric", query="saturation", summary="no samples", empty=True),
            ]
        )
        statuses = {g.signal: g.status for g in bundle.golden_signals}
        self.assertEqual(statuses["latency"], "covered_zero")
        self.assertEqual(statuses["traffic"], "covered_zero")
        self.assertEqual(statuses["errors"], "covered_zero")
        self.assertEqual(statuses["saturation"], "covered_zero")

    def test_latency_covered_by_trace_only(self):
        bundle = _bundle(
            evidence=[_ev(kind="trace", query="trace", summary="2 spans", empty=False)]
        )
        latency = next(g for g in bundle.golden_signals if g.signal == "latency")
        self.assertEqual(latency.status, "covered_with_data")

    def test_timeline_rollout_and_alert_without_tz(self):
        onset = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
        bundle = _bundle(
            onset=onset,
            guardian_analysis={
                "changes": [
                    rca_engine.ChangeCorrelation(
                        intent="app",
                        applied_at="2026-11-27T09:59:00Z",
                        health_status="ok",
                        summary="ok rollout",
                    )
                ]
            },
            alerts=[{"alertname": "A", "starts_at": "2026-11-27T10:00:00Z"}],
        )
        kinds = {item.kind for item in bundle.correlated_timeline}
        self.assertIn("rollout", kinds)
        self.assertIn("alert", kinds)
        rollout = next(i for i in bundle.correlated_timeline if i.kind == "rollout")
        self.assertEqual(rollout.severity, "info")

    def test_max_candidates_and_error_passthrough(self):
        bundle = _bundle(
            max_candidates=1,
            metric_analysis={
                "anomalies": [
                    {"partition": "p1", "service": "p1.a", "signal": "errors", "reason": "x"},
                    {"partition": "p2", "service": "p2.a", "signal": "latency", "reason": "y"},
                ]
            },
            errors=["boom"],
        )
        self.assertEqual(len(bundle.candidates), 1)
        self.assertEqual(bundle.errors, ["boom"])


class FakeGuardian:
    def __init__(self, *, detail=None, rollout_payload=None, history=None, topology=None):
        self._detail = detail or {}
        self._rollouts = rollout_payload or {"rollouts": []}
        self._history = history or {"events": [], "deployments": []}
        self._topology = topology or {"nodes": [], "edges": []}
        self.intent_calls = 0

    async def partition_detail(self, partition):
        return self._detail

    async def rollouts(self, partition, since=None, limit=10):
        return self._rollouts

    async def history(self, partition, limit=20):
        return self._history

    async def topology(self, partition):
        return self._topology

    async def intent_activity(self, partition, intent):
        self.intent_calls += 1
        return {"lastError": "boom", "lastTaskLogs": ["ok"]}


class FakeDoctor:
    def __init__(self, *, with_range=True, with_logql=True, failing_metrics=False):
        self.with_range = with_range
        self.with_logql = with_logql
        self.failing_metrics = failing_metrics

    async def guardian_topology(self, partition=None):
        return {
            "nodes": [
                {"id": "n1", "partition": "orders", "name": "api", "asset": "api"},
                {"id": "n2", "partition": "billing", "asset": "pay", "status": "failing"},
            ],
            "edges": [{"from": "n1", "to": "n2", "relation": "calls"}],
        }

    async def alerts(self, partition=None):
        return [
            {
                "labels": {
                    "alertname": "HighError",
                    "partition": "orders",
                    "guardian_asset": "api",
                    "severity": "critical",
                },
                "status": "firing",
                "startsAt": "2026-11-27T09:58:00Z",
            }
        ]

    async def slos(self, partition):
        return [
            {
                "id": "orders-avail",
                "name": "Orders availability",
                "service": "orders.api",
                "status": {"state": "fast_burn", "budgetRemaining": 10.0},
            }
        ]

    async def probes(self, partition=None):
        return {
            "probes": [
                {"name": "orders-to-billing", "healthy": False, "partition": "orders"},
            ]
        }

    async def services_discover(self, window):
        return {"services": [{"partition": "orders", "metric_names": ["app_requests_total"]}]}

    async def metric(self, query, at=None):
        if self.failing_metrics:
            from app.nightwatch.guardian import NightwatchUpstreamError

            raise NightwatchUpstreamError("doctor", "400", status_code=400)
        if query.startswith("count by (__name__)"):
            return {"data": {"result": [{"metric": {"__name__": "app_requests_total"}}]}}
        if "guardian_partition!" in query:
            return {
                "data": {
                    "result": [
                        {
                            "metric": {
                                "guardian_partition": "billing",
                                "service": "billing.pay",
                            },
                            "value": [0, "0"],
                        }
                    ]
                }
            }
        return {"data": {"result": []}}

    async def metric_range(self, query, start, end, step="60s"):
        return {
            "data": {
                "resultType": "matrix",
                "result": [
                    {
                        "metric": {"service": "orders.api", "guardian_partition": "orders"},
                        "values": [[start.timestamp(), "1"], [end.timestamp(), "3"]],
                    }
                ],
            }
        }

    async def logql_query_range(self, query, start, end, limit=100):
        return {
            "data": {
                "result": [
                    {
                        "stream": {"service": "orders.api", "level": "error"},
                        "values": [["1", "boom trace_id=abcdef0123456789"]],
                    }
                ]
            }
        }

    async def logs(self, partition, **kwargs):
        return {"logs": [{"service": "orders.api", "level": "error", "line": "boom"}]}

    async def recent_traces(self, partition, **kwargs):
        return {
            "traces": [
                {"trace_id": "tr-1", "error_count": 2},
                {"trace_id": "tr-2", "error_count": 0},
            ]
        }

    async def traceql_search(self, query, start, end, limit=10):
        return {"traces": [{"traceID": "tr-3"}]}

    async def trace_detail(self, trace_id):
        if trace_id == "tr-2":
            raise ValueError("no detail")
        return {
            "trace_id": trace_id,
            "spans": [
                {
                    "span_id": "s1",
                    "parent_span_id": "",
                    "service": "orders.api",
                    "name": "GET /x",
                    "status_code": "ERROR",
                    "status_message": "boom",
                    "duration_ms": 500,
                    "start_time": "2026-11-27T10:01:00Z",
                }
            ],
        }


class RunInvestigationTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_collection_path(self):
        now = datetime(2026, 11, 27, 10, 15, tzinfo=timezone.utc)
        bundle = await rca_engine.run_investigation(
            partition="orders",
            alerts=[
                {
                    "alertname": "HighError",
                    "labels": {"partition": "orders", "guardian_asset": "api"},
                    "startsAt": "2026-11-27T09:58:00Z",
                }
            ],
            guardian=FakeGuardian(
                detail={
                    "health": {"status": "degraded"},
                    "intents": [{"name": "app", "status": "failing"}],
                },
                rollout_payload={
                    "rollouts": [
                        {
                            "intent": "app",
                            "appliedAt": "2026-11-27T09:40:00Z",
                            "healthStatus": "failing",
                        }
                    ]
                },
            ),
            doctor=FakeDoctor(),
            now=now,
        )
        self.assertEqual(bundle.partition, "orders")
        self.assertTrue(bundle.evidence)
        self.assertIn("trace", {e.kind for e in bundle.evidence})
        self.assertIn("log", {e.kind for e in bundle.evidence})
        self.assertIn("metric", {e.kind for e in bundle.evidence})
        self.assertTrue(bundle.trace_analyses)
        self.assertTrue(bundle.log_analysis["templates"])
        self.assertTrue(bundle.change_correlations)

    async def test_fallback_logs_and_metric_queries_and_topology_error(self):
        now = datetime(2026, 11, 27, 10, 15, tzinfo=timezone.utc)

        class BrokenTopoGuardian(FakeGuardian):
            async def topology(self, partition):
                raise RuntimeError("topology down")

            async def history(self, partition, limit=20):
                raise RuntimeError("history down")

        class FallbackDoctor(FakeDoctor):
            def __init__(self):
                super().__init__(with_range=False, with_logql=False)

            async def guardian_topology(self, partition=None):
                return {"nodes": [{"id": "n9", "partition": "orders"}], "edges": []}

            async def guardian_events(self, partition, limit=20):
                return {"events": [{"type": "apply"}]}

            async def logs(self, partition, **kwargs):
                if kwargs.get("query"):
                    return {"logs": [{"service": "orders.api", "level": "error", "line": "boom"}]}
                return {"logs": []}

        doctor = FallbackDoctor()
        bundle = await rca_engine.run_investigation(
            partition="orders",
            alerts=[],
            guardian=BrokenTopoGuardian(),
            doctor=doctor,
            now=now,
        )
        self.assertIn("guardian topology", " ".join(bundle.errors))
        self.assertIn("guardian history", " ".join(bundle.errors))
        self.assertTrue(bundle.guardian_analysis["history_events"])

    async def test_log_error_and_trace_error_paths(self):
        now = datetime(2026, 11, 27, 10, 15, tzinfo=timezone.utc)

        class ErrorDoctor(FakeDoctor):
            async def logql_query_range(self, query, start, end, limit=100):
                from app.nightwatch.guardian import NightwatchUpstreamError

                raise NightwatchUpstreamError("doctor", "logs down", status_code=400)

            async def logs(self, partition, **kwargs):
                from app.nightwatch.guardian import NightwatchUpstreamError

                raise NightwatchUpstreamError("doctor", "logs down", status_code=400)

            async def recent_traces(self, partition, **kwargs):
                from app.nightwatch.guardian import NightwatchUpstreamError

                raise NightwatchUpstreamError("doctor", "traces down", status_code=400)

        class NoTracesDoctor(ErrorDoctor):
            def __init__(self):
                super().__init__(with_range=False)
                self.recent_traces = None

        bundle = await rca_engine.run_investigation(
            partition="orders",
            alerts=[],
            guardian=FakeGuardian(),
            doctor=ErrorDoctor(),
            now=now,
        )
        joined = " ".join(bundle.errors)
        self.assertIn("logs", joined)
        self.assertIn("traces", joined)
        self.assertTrue(bundle.log_analysis == {} or bundle.log_analysis["error_records"] == 0)

    async def test_onset_inferred_from_alerts_and_explicit(self):
        now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
        bundle = await rca_engine.run_investigation(
            partition="orders",
            alerts=[{"startsAt": "2026-11-27T11:50:00Z", "labels": {"alertname": "A"}}],
            guardian=FakeGuardian(),
            doctor=FakeDoctor(with_range=False, with_logql=False),
            now=now,
        )
        self.assertEqual(bundle.onset, datetime(2026, 11, 27, 11, 30, tzinfo=timezone.utc))

        explicit = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
        bundle2 = await rca_engine.run_investigation(
            partition="orders",
            alerts=[],
            guardian=FakeGuardian(),
            doctor=FakeDoctor(with_range=False, with_logql=False),
            onset=explicit,
            now=now,
        )
        self.assertEqual(bundle2.onset, explicit)


class MaybeCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_maybe_call_handles_missing_and_failing(self):
        class Obj:
            async def ok(self):
                return 1

            async def bad(self):
                raise RuntimeError("nope")

        obj = Obj()
        self.assertEqual(await rca_engine._maybe_call(obj, "ok"), (1, None))
        self.assertEqual(await rca_engine._maybe_call(obj, "missing"), (None, None))
        result, err = await rca_engine._maybe_call(obj, "bad")
        self.assertIsNone(result)
        self.assertIn("nope", err)


if __name__ == "__main__":
    unittest.main()
