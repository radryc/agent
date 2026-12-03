"""Tier A coverage for app.agent.graph_validation."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import graph_validation as gv  # noqa: E402


def _report(document):
    report = gv.Report()
    kind = gv.validate_document(document, report)
    return report, kind


def _graph(**overrides):
    data = {
        "title": "Errors",
        "query": "sum(rate(errors_total[5m]))",
        "partitions": ["monofs"],
        "rangeMinutes": 60,
        "refreshIntervalSec": 30,
    }
    data.update(overrides)
    return data


def _dashboard(**overrides):
    data = {
        "version": "doctor.dashboard/v1",
        "id": "overview",
        "title": "Overview",
        "tenant": "default",
        "partitions": ["monofs"],
        "variables": [],
        "layout": [],
    }
    data.update(overrides)
    return data


def _widget(**overrides):
    data = {
        "id": "errors",
        "title": "Errors",
        "kind": "timeseries",
        "gridPos": {"x": 0, "y": 0, "w": 6, "h": 4},
        "queries": [{"refId": "A", "datasource": "prometheus", "expr": "up"}],
    }
    data.update(overrides)
    return data


class ParseAndLoadTest(unittest.TestCase):
    def test_parse_json(self):
        self.assertEqual(gv.parse_text('{"a": 1}'), {"a": 1})
        self.assertEqual(gv.parse_text('{"a": 1}', "json"), {"a": 1})

    def test_parse_yaml_explicit_and_sniffed(self):
        self.assertEqual(gv.parse_text("a: 1\n", "yaml"), {"a": 1})
        self.assertEqual(gv.parse_text("a: 1\n"), {"a": 1})

    def test_parse_yaml_module_missing(self):
        with patch.object(gv, "yaml", None):
            with self.assertRaises(RuntimeError):
                gv.parse_text("a: 1\n", "yaml")
            with self.assertRaises(RuntimeError):
                gv.parse_text("a: 1\n")

    def test_load_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.json"
            path.write_text('{"title": "t"}', encoding="utf-8")
            self.assertEqual(gv.load_document(path), {"title": "t"})

    def test_helpers(self):
        self.assertTrue(gv.is_nonempty_string(" x "))
        self.assertFalse(gv.is_nonempty_string("  "))
        self.assertFalse(gv.is_nonempty_string(1))
        self.assertTrue(gv.is_number(1.5))
        self.assertFalse(gv.is_number(True))


class SavedGraphTest(unittest.TestCase):
    def test_valid_graph(self):
        report, kind = _report(_graph())
        self.assertEqual(report.errors, [])
        self.assertEqual(kind, "saved-graph")

    def test_graph_not_object(self):
        report = gv.Report()
        gv.validate_saved_graph([], "$", report)
        self.assertTrue(report.errors)

    def test_missing_title_query_and_bad_partitions(self):
        report = gv.Report()
        gv.validate_saved_graph(
            {
                "title": "",
                "query": "",
                "partitions": None,
                "id": 3,
                "rangeMinutes": 0,
                "refreshIntervalSec": -1,
            },
            "$",
            report,
        )
        joined = "\n".join(report.errors)
        self.assertIn("missing non-empty title", joined)
        self.assertIn("missing non-empty query", joined)
        self.assertIn("partitions is required", joined)
        self.assertIn("id must be a non-empty string", joined)
        self.assertIn("rangeMinutes must be a positive number", joined)
        self.assertIn("refreshIntervalSec must be zero", joined)

    def test_partition_validation_variants(self):
        report = gv.Report()
        gv.validate_partitions("monofs", "p", report)
        self.assertIn("must be an array", report.errors[0])

        report = gv.Report()
        gv.validate_partitions(["", "monofs", "monofs"], "p", report)
        self.assertTrue(any("non-empty string" in e for e in report.errors))
        self.assertTrue(any("duplicate partition" in e for e in report.errors))

        report = gv.Report()
        gv.validate_partitions(["*", "monofs"], "p", report)
        self.assertTrue(report.warnings)

        report = gv.Report()
        gv.validate_partitions([], "p", report)
        self.assertIn("at least one partition", report.errors[0])

    def test_range_and_refresh_warnings(self):
        report = gv.Report()
        gv.validate_saved_graph(
            _graph(rangeMinutes=17, refreshIntervalSec=2), "$", report
        )
        self.assertEqual(report.errors, [])
        self.assertEqual(len(report.warnings), 2)

    def test_range_non_number(self):
        report = gv.Report()
        gv.validate_saved_graph(_graph(rangeMinutes="x"), "$", report)
        self.assertTrue(any("rangeMinutes" in e for e in report.errors))

    def test_refresh_non_number(self):
        report = gv.Report()
        gv.validate_saved_graph(_graph(refreshIntervalSec="x"), "$", report)
        self.assertTrue(any("refreshIntervalSec" in e for e in report.errors))

    def test_list_of_graphs(self):
        report, kind = _report([_graph()])
        self.assertEqual(report.errors, [])
        self.assertEqual(kind, "saved-graph-list")

    def test_empty_list(self):
        report, kind = _report([])
        self.assertIn("graph list is empty", report.errors)
        self.assertEqual(kind, "saved-graph-list")

    def test_non_dict_root(self):
        report, kind = _report("nope")
        self.assertIn("document root must be an object or array", report.errors)
        self.assertEqual(kind, "unknown")


class SavedDashboardTest(unittest.TestCase):
    def test_valid_and_duplicate_graph_ids(self):
        bundle = {
            "version": 1,
            "savedGraphs": [
                _graph(id="a"),
                _graph(id="a"),
            ],
            "savedDashboards": [{"name": "d", "partitions": ["monofs"], "graphs": []}],
        }
        report, kind = _report(bundle)
        self.assertEqual(kind, "saved-graph-bundle")
        self.assertTrue(any("duplicate graph id" in e for e in report.errors))

    def test_bundle_version_invalid_and_shapes(self):
        report = gv.Report()
        kind = gv.validate_saved_bundle(
            {"version": 2, "savedGraphs": {}, "savedDashboards": None}, report
        )
        self.assertEqual(kind, "saved-graph-bundle")
        self.assertTrue(any("version must be 1" in e for e in report.errors))
        self.assertTrue(any("savedGraphs must be an array" in e for e in report.errors))
        self.assertTrue(any("savedDashboards must be an array" in e for e in report.errors))

    def test_empty_bundle(self):
        report = gv.Report()
        gv.validate_saved_bundle(
            {"version": 1, "savedGraphs": [], "savedDashboards": []}, report
        )
        self.assertIn("bundle contains no savedGraphs", "\n".join(report.errors))

    def test_dashboard_duplicate_id_and_empty_graphs_warning(self):
        report = gv.Report()
        gv.validate_saved_dashboard(
            {
                "name": "",
                "partitions": ["monofs"],
                "graphs": [],
            },
            "$",
            report,
        )
        self.assertTrue(any("missing non-empty name" in e for e in report.errors))
        self.assertTrue(report.warnings)

    def test_dashboard_not_object_and_bad_graphs(self):
        report = gv.Report()
        gv.validate_saved_dashboard([], "$", report)
        self.assertIn("expected an object", report.errors[0])

        report = gv.Report()
        gv.validate_saved_dashboard(
            {"name": "d", "partitions": ["monofs"], "graphs": "x"}, "$", report
        )
        self.assertTrue(any("graphs must be an array" in e for e in report.errors))

    def test_dashboard_bundle(self):
        doc = {
            "version": "doctor.dashboard.bundle/v1",
            "dashboards": [_dashboard(), _dashboard()],
        }
        report, kind = _report(doc)
        self.assertEqual(kind, "dashboard-bundle")
        self.assertTrue(any("duplicate dashboard id" in e for e in report.errors))

    def test_dashboard_bundle_invalid(self):
        report, kind = _report(
            {"version": "doctor.dashboard.bundle/v1", "dashboards": "x"}
        )
        self.assertEqual(kind, "dashboard-bundle")
        self.assertTrue(any("dashboards must be an array" in e for e in report.errors))

        report, kind = _report(
            {"version": "doctor.dashboard.bundle/v1", "dashboards": [1]}
        )
        self.assertTrue(any("expected an object" in e for e in report.errors))

    def test_empty_dashboard_bundle_warns(self):
        report, kind = _report(
            {"version": "doctor.dashboard.bundle/v1", "dashboards": []}
        )
        self.assertEqual(kind, "dashboard-bundle")
        self.assertTrue(report.warnings)

    def test_shorthand_dashboard(self):
        report, kind = _report(
            {"name": "d", "partitions": ["monofs"], "graphs": []}
        )
        self.assertEqual(kind, "saved-dashboard")

    def test_unknown_document(self):
        report, kind = _report({"foo": "bar"})
        self.assertEqual(kind, "unknown")
        self.assertIn("unknown document type", report.errors[0])


class DashboardDocumentTest(unittest.TestCase):
    def test_valid_dashboard(self):
        report, kind = _report(_dashboard(layout=[_widget()]))
        self.assertEqual(report.errors, [])
        self.assertEqual(kind, "dashboard")

    def test_dashboard_required_fields(self):
        report = gv.Report()
        kind = gv.validate_dashboard(
            {
                "version": "bad",
                "id": "Bad ID",
                "title": "",
                "tenant": "",
                "partitions": ["monofs"],
                "layout": [],
            },
            "$",
            report,
        )
        self.assertEqual(kind, "dashboard")
        joined = "\n".join(report.errors)
        self.assertIn("version must be", joined)
        self.assertIn("missing non-empty title", joined)
        self.assertIn("missing non-empty tenant", joined)
        self.assertTrue(report.warnings)  # Bad ID slug warning + empty layout warning

    def test_layout_not_array(self):
        report, kind = _report(_dashboard(layout="x"))
        self.assertEqual(kind, "dashboard")
        self.assertIn("layout must be an array", "\n".join(report.errors))

    def test_duplicate_widget_id(self):
        report, _ = _report(
            _dashboard(layout=[_widget(), _widget()])
        )
        self.assertTrue(any("duplicate widget id" in e for e in report.errors))

    def test_variables(self):
        report = gv.Report()
        gv.validate_variables(
            [
                1,
                {"name": "", "label": "", "type": "bogus", "defaultValue": ""},
                {"name": "x", "label": "X", "type": "label_values", "defaultValue": ""},
                {"name": "x", "label": "X", "type": "custom", "defaultValue": "a"},
                {"name": "y", "label": "Y", "type": "text", "defaultValue": "a"},
            ],
            "v",
            report,
        )
        joined = "\n".join(report.errors)
        self.assertIn("expected an object", joined)
        self.assertIn("missing non-empty name", joined)
        self.assertIn("missing non-empty label", joined)
        self.assertIn("type must be one of", joined)
        self.assertIn("require labelKey", joined)
        self.assertIn("require an options array", joined)
        self.assertIn("missing non-empty defaultValue", joined)
        self.assertIn("duplicate variable name", joined)

    def test_variables_none_and_not_list(self):
        report = gv.Report()
        gv.validate_variables(None, "v", report)
        self.assertEqual(report.errors, [])
        gv.validate_variables("x", "v", report)
        self.assertIn("variables must be an array", report.errors[0])

    def test_widget_not_object(self):
        report = gv.Report()
        gv.validate_widget("x", "w", report)
        self.assertIn("expected an object", report.errors[0])

    def test_widget_basic_errors(self):
        report = gv.Report()
        gv.validate_widget(
            {
                "id": "Bad Id",
                "title": "",
                "kind": "bogus",
                "gridPos": "x",
                "queries": [],
            },
            "w",
            report,
        )
        joined = "\n".join(report.errors)
        self.assertIn("missing non-empty title", joined)
        self.assertIn("kind must be one of", joined)
        self.assertIn("gridPos must be an object", joined)
        self.assertIn("requires at least one query", joined)
        self.assertTrue(any("URL-safe slug" in w for w in report.warnings))

    def test_markdown_topology_queries_must_be_list(self):
        report = gv.Report()
        gv.validate_widget(
            {
                "id": "md",
                "title": "T",
                "kind": "markdown",
                "gridPos": {"x": 0, "y": 0, "w": 12, "h": 2},
                "queries": "x",
            },
            "w",
            report,
        )
        self.assertTrue(any("queries must be an array" in e for e in report.errors))

    def test_grid_pos_errors(self):
        report = gv.Report()
        gv.validate_grid_pos({}, "g", report)
        self.assertTrue(any("gridPos.x must be an integer" in e for e in report.errors))

        report = gv.Report()
        gv.validate_grid_pos({"x": 10, "y": -1, "w": 5, "h": 30}, "g", report)
        joined = "\n".join(report.errors)
        self.assertIn("gridPos.y", joined)
        self.assertIn("gridPos.h", joined)
        self.assertIn("exceeds the 12-column grid", joined)

        report = gv.Report()
        gv.validate_grid_pos({"x": 0, "y": 0, "w": 0, "h": 0}, "g", report)
        joined = "\n".join(report.errors)
        self.assertIn("gridPos.w", joined)
        self.assertIn("gridPos.h", joined)

    def test_query_validation(self):
        report = gv.Report()
        gv.validate_query("x", "q", report)
        self.assertIn("expected an object", report.errors[0])

        report = gv.Report()
        gv.validate_query({"refId": "", "datasource": "bogus", "expr": ""}, "q", report)
        joined = "\n".join(report.errors)
        self.assertIn("missing non-empty refId", joined)
        self.assertIn("datasource must be one of", joined)
        self.assertIn("missing non-empty expr", joined)

    def test_duplicate_refid_and_datasource_warnings(self):
        report = gv.Report()
        gv.validate_widget(
            _widget(
                kind="gauge",
                queries=[
                    {"refId": "A", "datasource": "loki", "expr": "x"},
                    {"refId": "A", "datasource": "loki", "expr": "y"},
                ],
            ),
            "w",
            report,
        )
        self.assertTrue(any("duplicate refId" in e for e in report.errors))
        self.assertTrue(any("gauge widgets" in w for w in report.warnings))

    def test_logs_and_traces_warnings(self):
        report = gv.Report()
        gv.validate_widget(
            _widget(
                kind="logs",
                queries=[{"refId": "A", "datasource": "prometheus", "expr": "x"}],
            ),
            "w",
            report,
        )
        gv.validate_widget(
            _widget(
                kind="traces",
                queries=[{"refId": "A", "datasource": "prometheus", "expr": "x"}],
            ),
            "w",
            report,
        )
        self.assertTrue(any("logs widgets" in w for w in report.warnings))
        self.assertTrue(any("traces widgets" in w for w in report.warnings))

    def test_visualization_validation(self):
        report = gv.Report()
        gv.validate_widget(_widget(visualization="x"), "w", report)
        self.assertTrue(any("visualization must be an object" in e for e in report.errors))

        report = gv.Report()
        gv.validate_widget(
            _widget(
                kind="stat",
                visualization={
                    "displayMode": "bogus",
                    "unit": "bogus",
                    "thresholds": "x",
                },
            ),
            "w",
            report,
        )
        joined = "\n".join(report.errors)
        self.assertIn("displayMode must be", joined)
        self.assertIn("unit must be", joined)
        self.assertIn("thresholds must be an array", joined)
        self.assertTrue(any("displayMode applies to timeseries" in w for w in report.warnings))

    def test_threshold_validation(self):
        report = gv.Report()
        gv.validate_widget(
            _widget(
                visualization={
                    "thresholds": [
                        1,
                        {"value": "x", "color": "bogus"},
                        {"value": 1, "color": "red"},
                    ]
                }
            ),
            "w",
            report,
        )
        joined = "\n".join(report.errors)
        self.assertIn("expected an object", joined)
        self.assertIn("value must be a number", joined)
        self.assertIn("color must be one of", joined)

    def test_markdown_requires_content(self):
        report = gv.Report()
        gv.validate_widget(
            _widget(kind="markdown", queries=[], visualization={"unit": "none"}),
            "w",
            report,
        )
        self.assertTrue(any("markdownContent" in e for e in report.errors))

    def test_widget_partitions(self):
        report = gv.Report()
        gv.validate_widget(_widget(partitions="x"), "w", report)
        self.assertTrue(any("partitions must be an array" in e for e in report.errors))


class RenderAndCliTest(unittest.TestCase):
    def test_render_report_with_warning_and_error(self):
        report = gv.Report()
        report.warn("careful")
        report.error("broken")
        text = gv.render_report(report, "kind", "file.json")
        self.assertIn("file.json: INVALID (kind)", text)
        self.assertIn("warning: careful", text)
        self.assertIn("error: broken", text)

    def test_cli_usage(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = gv.cli(["validator"])
        self.assertEqual(code, 2)
        self.assertIn("usage", err.getvalue())

    def test_cli_ok_missing_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps(_graph()), encoding="utf-8")
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"foo": "bar"}), encoding="utf-8")
            unparseable = Path(tmp) / "broken.json"
            unparseable.write_text("{not json", encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = gv.cli(
                    [
                        "validator",
                        str(good),
                        str(Path(tmp) / "missing.json"),
                        str(bad),
                        str(unparseable),
                    ]
                )
        self.assertEqual(code, 1)
        self.assertIn("file does not exist", err.getvalue())
        self.assertIn("could not parse", err.getvalue())
        self.assertIn("OK (saved-graph)", out.getvalue())

    def test_cli_all_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps(_graph()), encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = gv.cli(["validator", str(good)])
        self.assertEqual(code, 0)
        self.assertIn("validated 1 file(s)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
