import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import reports  # noqa: E402
from app.agent.reports import ToolExecution  # noqa: E402


def _exec(name, result="", args=None):
    return ToolExecution(name=name, args=args or {}, result=result)


class HelperTest(unittest.TestCase):
    def test_text_helpers(self):
        self.assertEqual(reports._loads('{"a": 1}'), {"a": 1})
        self.assertIsNone(reports._loads("{bad"))
        self.assertEqual(reports._hash("abc"), reports._hash("abc"))
        self.assertEqual(reports._short("  a\n b  "), "a b")
        self.assertTrue(reports._short("x" * 10, 5).endswith("…"))
        self.assertEqual(
            reports._short({"b": 1, "a": 2}), json.dumps({"a": 2, "b": 1}, sort_keys=True)
        )
        self.assertEqual(reports._short([1, 2]), "[1, 2]")

    def test_walk_and_collect_strings(self):
        payload = {
            "drifted": "a",
            "nested": [{"failing_assets": ["b", "c"]}, {"failing_assets": []}],
            "empty": "",
        }
        out = reports._collect_strings(payload, {"drifted", "failing_assets"}, limit=2)
        self.assertEqual(out, ["a", "b"])
        out2 = reports._collect_strings(payload, {"drifted", "failing_assets"}, limit=10)
        self.assertIn("a", out2)

    def test_iter_records_nested(self):
        payload = {
            "results": [1],
            "data": {"records": [2], "data": {"entries": [3]}},
        }
        self.assertEqual(list(reports._iter_records(payload)), [1, 2, 3])
        self.assertEqual(list(reports._iter_records([1, 2])), [1, 2])
        self.assertEqual(list(reports._iter_records("x")), [])

    def test_record_text_and_level(self):
        self.assertEqual(reports._record_text("s"), "s")
        self.assertEqual(reports._record_text({"line": "l"}), "l")
        self.assertIn("a", reports._record_text({"a": "b"}))
        self.assertEqual(reports._record_level("x"), "")
        self.assertEqual(
            reports._record_level({"labels": {"severity_text": "WARN"}}), "warn"
        )
        self.assertEqual(reports._record_level({"severity": "ERROR"}), "error")

    def test_log_highlights(self):
        result = json.dumps(
            {
                "results": [
                    {"line": "all good", "level": "info"},
                    {"line": "boom 500", "level": "info"},
                    {"line": "error duplicate", "level": "error"},
                    {"line": "error duplicate", "level": "error"},
                ]
            }
        )
        highlights = reports._log_highlights(_exec("doctor_logs_search", result))
        self.assertEqual(len(highlights), 2)

        prose = "ok\nERROR: boom\nwarn: careful\n"
        highlights2 = reports._log_highlights(_exec("doctor_logs_search", prose))
        self.assertEqual(len(highlights2), 1)

    def test_span_failures(self):
        payload = {
            "error_summary": {"traces_with_errors": 2, "error_spans": 3},
            "traces": [
                {"trace_id": "tr-1", "error_count": 1, "error_spans": [{"name": "a"}]},
                {"trace_id": "tr-2", "error_count": 1},
                "junk",
            ],
            "spans": [
                {"service": "svc", "name": "op", "status_code": "STATUS_CODE_ERROR"},
                {"service": "svc", "name": "ok", "status_code": "OK"},
            ],
        }
        failures = reports._span_failures(_exec("doctor_trace_detail", json.dumps(payload)))
        self.assertIn("2 traces / 3 error spans", failures)
        self.assertTrue(any("tr-1: a" in f for f in failures))
        self.assertTrue(any("tr-2: error spans" in f for f in failures))
        self.assertTrue(any("svc/op" in f for f in failures))
        self.assertEqual(reports._span_failures(_exec("x", "not json")), [])

    def test_metric_helpers(self):
        self.assertFalse(reports._metric_has_data(None))
        self.assertTrue(reports._metric_has_data({"returned": 1}))
        self.assertTrue(reports._metric_has_data({"series": 2}))
        self.assertTrue(reports._metric_has_data({"results": [1]}))
        self.assertTrue(reports._metric_has_data({"data": {"result": [1]}}))
        self.assertFalse(reports._metric_has_data({}))

        self.assertFalse(reports._metric_is_anomalous({}, "errors"))
        payload = {"data": {"result": [{"value": [0, "0"]}]}}
        self.assertFalse(reports._metric_is_anomalous(payload, "errors_total"))
        up = {"data": {"result": [{"value": [0, "1"]}]}}
        self.assertFalse(reports._metric_is_anomalous(up, 'up{partition="p"}'))
        down = {"data": {"result": [{"value": [0, "0"]}]}}
        self.assertTrue(reports._metric_is_anomalous(down, 'up{partition="p"}'))
        spike = {"data": {"result": [{"value": [0, "5"]}]}}
        self.assertTrue(reports._metric_is_anomalous(spike, "errors_total"))
        self.assertTrue(
            reports._metric_is_anomalous({"data": {"result": [{"last": [0, "3"]}]}}, "latency")
        )
        self.assertTrue(reports._metric_is_anomalous({"series": 1}, "errors"))
        self.assertFalse(reports._metric_is_anomalous({"series": 1}, "other"))

        self.assertEqual(
            reports._metric_label(_exec("x", "", {"promql": "up"})), "up"
        )
        labels_payload = json.dumps({"results": [{"labels": {"service": "svc"}}]})
        self.assertIn("service", reports._metric_label(_exec("x", labels_payload)))
        self.assertEqual(reports._metric_label(_exec("doctor_metrics", "x")), "doctor_metrics")

    def test_kind_and_source(self):
        self.assertEqual(reports._kind_for("doctor_metrics_query"), "metric")
        self.assertEqual(reports._kind_for("doctor_slos"), "metric")
        self.assertEqual(reports._kind_for("doctor_logs_search"), "log")
        self.assertEqual(reports._kind_for("doctor_trace_detail"), "trace")
        self.assertEqual(reports._kind_for("workspace_read"), "code")
        self.assertEqual(reports._kind_for("guardian_overview"), "topology")

        self.assertEqual(reports._source_for("guardian_overview"), "guardian")
        self.assertEqual(reports._source_for("lb_edge_services"), "guardian")
        self.assertEqual(reports._source_for("monofs_search"), "monofs")
        self.assertEqual(reports._source_for("workspace_read"), "monofs")
        self.assertEqual(reports._source_for("doctor_logs_search"), "doctor")

    def test_evidence(self):
        ev = reports._evidence(_exec("doctor_logs_search", "boom", {"q": 1}), evidence_id="e1")
        self.assertEqual(ev.id, "e1")
        self.assertEqual(ev.kind, "log")
        self.assertEqual(ev.source, "doctor")
        self.assertIn("doctor_logs_search", ev.query)
        empty = reports._evidence(_exec("x", ""))
        self.assertEqual(empty.result_summary, "(empty)")

    def test_failure_count_and_topology_health(self):
        self.assertEqual(
            reports._failure_count({"failing": True, "failed": 2, "unhealthy": [1, 2]}), 5
        )
        self.assertEqual(reports._failure_count([{"failing": 1}] * 3), 3)

        def health(payload):
            return reports._topology_health(
                [_exec("guardian_overview", json.dumps(payload))]
            )

        self.assertEqual(health({"health": "healthy"}), "healthy")
        self.assertEqual(health({"status": "degraded"}), "degraded")
        self.assertEqual(health({"overall_health": "failing"}), "failing")
        self.assertEqual(health({"failed": 2}), "degraded")

        prose = reports._topology_health(
            [_exec("guardian_partition_detail", "failure=3")]
        )
        self.assertEqual(prose, "failing")
        degraded = reports._topology_health(
            [_exec("guardian_partition_detail", "intent is invalid")]
        )
        self.assertEqual(degraded, "degraded")
        self.assertEqual(reports._topology_health([_exec("x", "")]), "unknown")


class BuildTelemetryTest(unittest.TestCase):
    def test_telemetry_report_signals_and_gaps(self):
        executions = [
            _exec(
                "doctor_metrics_query",
                json.dumps({"data": {"result": [{"value": [0, "5"]}]}}),
                {"promql": "errors_total"},
            ),
            _exec(
                "doctor_logs_search",
                json.dumps({"results": [{"line": "boom", "level": "error"}]}),
            ),
            _exec(
                "doctor_trace_detail",
                json.dumps({"traces": [{"trace_id": "t", "error_count": 1, "error_spans": [{"name": "x"}]}]}),
            ),
            _exec("guardian_overview", ""),
        ]
        report = reports.build_telemetry_report("p", executions)
        self.assertEqual(report.metrics_queried, ["errors_total"])
        self.assertEqual(report.anomalous_metrics, ["errors_total"])
        self.assertTrue(report.error_logs)
        self.assertTrue(report.failing_spans)
        self.assertIn("guardian_overview", report.empty_signals)
        categories = {g.category for g in report.observability_gaps}
        self.assertIn("labels", categories)
        self.assertEqual(len(report.evidence), 4)

    def test_gap_category_mapping(self):
        report = reports.build_telemetry_report(
            "",
            [
                _exec("doctor_metrics_query", ""),
                _exec("doctor_logs_search", ""),
                _exec("doctor_trace_detail", ""),
                _exec("workspace_read", ""),
            ],
        )
        categories = sorted(g.category for g in report.observability_gaps)
        self.assertEqual(categories, ["docs", "logs", "metrics", "traces"])


class BuildTopologyTest(unittest.TestCase):
    def test_drift_failing_and_cross_partition(self):
        payload = {
            "drifted_intents": ["app"],
            "failing_assets": ["app.api"],
            "cross_partition_targets": ["billing"],
            "health": "healthy",
            "intents": [
                "junk",
                {
                    "name": "app",
                    "status": "Drifted",
                    "assets": [
                        {"name": "api", "observedHealth": "failing"},
                        {"name": "cache", "health": "healthy"},
                    ],
                },
                {"name": "other", "health": "degraded", "assets": []},
            ],
        }
        report = reports.build_topology_report(
            "p", [_exec("guardian_partition_detail", json.dumps(payload))]
        )
        self.assertIn("app", report.drifted_intents)
        self.assertIn("app.api", report.failing_assets)
        self.assertEqual(report.cross_partition_targets, ["billing"])
        self.assertEqual(report.health_status, "failing")

    def test_intents_degrade_health(self):
        payload = {
            "intents": [{"name": "app", "health": "error", "assets": []}]
        }
        report = reports.build_topology_report(
            "p", [_exec("guardian_overview", json.dumps(payload))]
        )
        self.assertEqual(report.health_status, "degraded")

    def test_recent_events_and_error_lines(self):
        result = "APPLY failed: image pull\nretrying\nsuccess=1"
        report = reports.build_topology_report(
            "p",
            [
                _exec("guardian_intent_activity", result),
                _exec("doctor_event_analysis", "failure=2\nall failed:"),
            ],
        )
        self.assertTrue(report.recent_events)
        self.assertTrue(any("APPLY failed" in e for e in report.recent_events))
        self.assertEqual(len(report.evidence), 2)

    def test_recent_events_cap(self):
        lines = "\n".join(f"error {i}" for i in range(20))
        report = reports.build_topology_report(
            "p", [_exec("guardian_partition_rollouts", lines)]
        )
        self.assertLessEqual(len(report.recent_events), 12)


class BuildSteveReportTest(unittest.TestCase):
    def test_collects_paths_from_tools_and_diff(self):
        executions = [
            _exec("workspace_write", "ok", {"path": "a.py"}),
            _exec("workspace_edit", "ok", {"path": "a.py"}),
            _exec("workspace_read", "ok", {"path": "b.py"}),
        ]
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
        report = reports.build_steve_report(
            executions,
            "summary",
            unified_diff=diff,
            validation_result="PASS",
            verification_command="pytest",
        )
        self.assertEqual(report.files_changed, ["a.py", "x.py"])
        self.assertEqual(report.summary, "summary")
        self.assertEqual(report.validation_result, "PASS")

    def test_empty_report(self):
        report = reports.build_steve_report([], "")
        self.assertEqual(report.files_changed, [])
        self.assertEqual(report.unified_diff, "")


if __name__ == "__main__":
    unittest.main()
