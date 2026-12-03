import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import steve_benchmark as bench  # noqa: E402
from app.agent import steve_draft  # noqa: E402
from app.agent import steve_harness  # noqa: E402


PASSING_FILES = {
    "pkg/pager.py": (
        "def paginate_items(items, *, page=1, page_size=10):\n"
        "    if page < 1 or page_size < 1:\n"
        "        return []\n"
        "    start = (page - 1) * page_size\n"
        "    return list(items[start:start + page_size])\n"
    ),
    "telemetry/log_fmt.py": (
        "def format_audit_line(partition, action, status):\n"
        "    return f'{{\"partition\": \"{partition}\", \"action\": \"{action}\", "
        "\"status\": {status}, \"verified\": true}}'\n"
    ),
    "stratatools/partitions/monofs/intents/edge/intent.yaml": (
        "name: edge\n"
        "assets:\n"
        "  - name: router-lb\n"
        "    type: LoadBalancer\n"
        "    properties:\n"
        "      k8s:\n"
        "        metadata:\n"
        "          annotations:\n"
        "            guardian.intent/expose: \"true\"\n"
    ),
    "ledger/store.py": (
        "def fetch_incidents(tenant: str) -> list[str]:\n"
        "    return [f\"{tenant}:inc-1\"]\n"
    ),
    "ledger/api.py": (
        "from ledger.store import fetch_incidents\n\n"
        "def handle_list(tenant: str) -> list[str]:\n"
        "    return fetch_incidents(tenant)\n"
    ),
    "ledger/worker.py": (
        "from ledger.store import fetch_incidents\n\n"
        "def poll_once(tenant: str) -> int:\n"
        "    return len(fetch_incidents(tenant))\n"
    ),
    "net/backoff.py": (
        "import random\n\n"
        "def compute_retry_schedule(attempts=5, rng=None):\n"
        "    rng = rng or random.Random()\n"
        "    base = [0.5, 0.75, 1.0, 1.25, 1.5]\n"
        "    return [base[i] + rng.uniform(0.0, 0.1) for i in range(attempts)]\n"
    ),
    "ratelimit/limiter.py": (
        "class SlidingLimiter:\n"
        "    def __init__(self, limit, window_seconds):\n"
        "        self.limit = limit\n"
        "        self.window_seconds = window_seconds\n"
        "        self._hits = []\n\n"
        "    def allow(self, now):\n"
        "        self._hits = [t for t in self._hits if t > now - self.window_seconds]\n"
        "        if len(self._hits) >= self.limit:\n"
        "            return False\n"
        "        self._hits.append(now)\n"
        "        return True\n"
    ),
    "doctor/queries.go": (
        "package doctor\n\n"
        "const DefaultDoctorErrorSelector = "
        "`{guardian_partition=\"doctor\", level=~\"(?i)error\"}`\n"
    ),
    "stratatools/partitions/agent/intents/backend/intent.yaml": (
        "name: backend\n"
        "assets:\n"
        "  - name: backend-api\n"
        "    type: Compute\n"
        "    dependsOn:\n"
        "      - api-secret\n"
        "  - name: api-secret\n"
        "    type: Secret\n"
    ),
    "graphs/monofs_saved.json": (
        '{"version": 1, "savedGraphs": [{"id": "g1", "title": "Graph", '
        '"query": "up", "partitions": ["monofs"]}], "savedDashboards": []}'
    ),
    "alerts/window.py": (
        "def parse_incident_window(spec: str) -> int:\n"
        "    return int(spec.rstrip('m'))\n"
    ),
    "alerts/triage.py": (
        "from alerts.window import parse_incident_window\n\n"
        "def run_triage(spec):\n"
        "    return parse_incident_window(spec)\n"
    ),
    "alerts/cli.py": (
        "from alerts.window import parse_incident_window\n\n"
        "def main_window(spec):\n"
        "    return parse_incident_window(spec)\n"
    ),
    "cache/ttl_cache.py": (
        "class TTLCache:\n"
        "    def __init__(self, max_entries=256, ttl_seconds=60.0):\n"
        "        self.max_entries = max_entries\n"
        "        self.ttl_seconds = ttl_seconds\n"
        "        self._data = {}\n\n"
        "    def __len__(self):\n"
        "        return len(self._data)\n\n"
        "    def _evict(self, now):\n"
        "        for key in [k for k, (_, ts) in self._data.items() "
        "if now - ts >= self.ttl_seconds]:\n"
        "            del self._data[key]\n\n"
        "    def put(self, key, value, *, now):\n"
        "        self._evict(now)\n"
        "        self._data[key] = (value, now)\n"
        "        while len(self._data) > self.max_entries:\n"
        "            oldest = min(self._data, key=lambda k: self._data[k][1])\n"
        "            del self._data[oldest]\n\n"
        "    def get(self, key, *, now):\n"
        "        item = self._data.get(key)\n"
        "        if not item:\n"
        "            return None\n"
        "        if now - item[1] >= self.ttl_seconds:\n"
        "            del self._data[key]\n"
        "            return None\n"
        "        return item[0]\n"
    ),
}

DASHBOARD_WIDGET = {
    "id": "w1",
    "title": "Traffic",
    "kind": "timeseries",
    "gridPos": {"x": 0, "y": 0, "w": 6, "h": 4},
    "queries": [{"refId": "A", "datasource": "prometheus", "expr": "up"}],
}


class VerifierTest(unittest.TestCase):
    def test_evo_verifiers_pass_with_fixed_files(self):
        cases = [
            ("evo-py-off-by-one", "pkg/pager.py"),
            ("evo-quoted-json-escape", "telemetry/log_fmt.py"),
            ("evo-guardian-lb-expose", "stratatools/partitions/monofs/intents/edge/intent.yaml"),
            ("evo-signature-caller-sync", "ledger/store.py"),
            ("evo-retry-backoff-bounds", "net/backoff.py"),
        ]
        by_id = {t.id: t for t in bench.list_tasks()}
        for task_id, _ in cases:
            task = by_id[task_id]
            files = dict(task.seed_files)
            files.update(PASSING_FILES)
            passed, reason = task.verifier(files)
            self.assertTrue(passed, f"{task_id}: {reason}")

    def test_dashboard_verifier(self):
        dashboard = {
            "version": "doctor.dashboard/v1",
            "id": "monofs-overview",
            "title": "MonoFS",
            "tenant": "default",
            "partitions": ["monofs"],
            "variables": [],
            "layout": [DASHBOARD_WIDGET],
        }
        import json

        files = {"dashboards/monofs_overview.json": json.dumps(dashboard)}
        passed, reason = bench._verify_evo_dashboard_rbac(files)
        self.assertTrue(passed, reason)
        self.assertIn("partitions", reason)

    def test_eval_verifiers_pass_with_fixed_files(self):
        files = dict(PASSING_FILES)
        checks = [
            bench._verify_eval_py_rate_window,
            bench._verify_eval_quoted_logql_selector,
            bench._verify_eval_guardian_late_secret,
            bench._verify_eval_saved_graph_bundle,
            bench._verify_eval_rename_symbol_3files,
            bench._verify_eval_cache_ttl_memory_cap,
        ]
        for check in checks:
            passed, reason = check(files)
            self.assertTrue(passed, f"{check.__name__}: {reason}")


class VerifierFailureTest(unittest.TestCase):
    def test_load_failures(self):
        for fn, path in [
            (bench._verify_evo_py_off_by_one, "pkg/pager.py"),
            (bench._verify_evo_quoted_json_escape, "telemetry/log_fmt.py"),
            (bench._verify_evo_retry_backoff_bounds, "net/backoff.py"),
            (bench._verify_eval_py_rate_window, "ratelimit/limiter.py"),
            (bench._verify_eval_cache_ttl_memory_cap, "cache/ttl_cache.py"),
        ]:
            passed, reason = fn({path: "def broken(:\n"})
            self.assertFalse(passed)
            self.assertIn("failed to", reason)

    def test_evo_guardian_lb_failures(self):
        self.assertFalse(bench._verify_evo_guardian_lb_expose({})[0])
        self.assertFalse(
            bench._verify_evo_guardian_lb_expose(
                {"stratatools/partitions/monofs/intents/edge/intent.yaml": "a: [\n"}
            )[0]
        )
        self.assertFalse(
            bench._verify_evo_guardian_lb_expose(
                {"stratatools/partitions/monofs/intents/edge/intent.yaml": "- x\n"}
            )[0]
        )
        self.assertFalse(
            bench._verify_evo_guardian_lb_expose(
                {
                    "stratatools/partitions/monofs/intents/edge/intent.yaml": (
                        "name: edge\nassets:\n  - name: x\n    type: Compute\n"
                    )
                }
            )[0]
        )
        passed, reason = bench._verify_evo_guardian_lb_expose(
            {
                "stratatools/partitions/monofs/intents/edge/intent.yaml": (
                    "name: edge\nassets:\n  - name: lb\n    type: LoadBalancer\n"
                )
            }
        )
        self.assertFalse(passed)
        self.assertIn("expose", reason)

    def test_evo_dashboard_failures(self):
        self.assertFalse(bench._verify_evo_dashboard_rbac({})[0])
        self.assertFalse(
            bench._verify_evo_dashboard_rbac({"dashboards/dash.json": "{bad"})[0]
        )
        import json

        wrong_partitions = {
            "dashboards/dash.json": json.dumps(
                {
                    "version": "doctor.dashboard/v1",
                    "id": "d",
                    "title": "t",
                    "tenant": "default",
                    "partitions": ["other"],
                    "variables": [],
                    "layout": [DASHBOARD_WIDGET],
                }
            )
        }
        passed, reason = bench._verify_evo_dashboard_rbac(wrong_partitions)
        self.assertFalse(passed)
        self.assertIn("partitions", reason)

    def test_evo_signature_failures(self):
        bad = dict(PASSING_FILES)
        bad["ledger/store.py"] = "def fetch_incidents():\n    return ['inc-1']\n"
        passed, reason = bench._verify_evo_signature_caller_sync(bad)
        self.assertFalse(passed)
        self.assertIn("caller sync", reason)

        missing = {"ledger/store.py": PASSING_FILES["ledger/store.py"]}
        self.assertFalse(bench._verify_evo_signature_caller_sync(missing)[0])

    def test_retry_bounds_failures(self):
        passed, reason = bench._verify_evo_retry_backoff_bounds(
            {"net/backoff.py": "def compute_retry_schedule(attempts=5, rng=None):\n    return [1]\n"}
        )
        self.assertFalse(passed)
        self.assertIn("5 retry delays", reason)

        passed, reason = bench._verify_evo_retry_backoff_bounds(
            {
                "net/backoff.py": (
                    "def compute_retry_schedule(attempts=5, rng=None):\n"
                    "    return [-1] * attempts\n"
                )
            }
        )
        self.assertFalse(passed)
        self.assertIn("positive", reason)

        passed, reason = bench._verify_evo_retry_backoff_bounds(
            {
                "net/backoff.py": (
                    "def compute_retry_schedule(attempts=5, rng=None):\n"
                    "    return [100] * attempts\n"
                )
            }
        )
        self.assertFalse(passed)
        self.assertIn("SLA", reason)

        passed, reason = bench._verify_evo_retry_backoff_bounds(
            {
                "net/backoff.py": (
                    "def compute_retry_schedule(attempts=5, rng=None):\n"
                    "    return [1.0, 1.0, 1.0, 1.0, 1.0]\n"
                )
            }
        )
        self.assertFalse(passed)
        self.assertIn("jitter", reason)

    def test_rate_window_failure(self):
        passed, reason = bench._verify_eval_py_rate_window(
            {
                "ratelimit/limiter.py": (
                    "class SlidingLimiter:\n"
                    "    def __init__(self, limit, window_seconds):\n"
                    "        self.limit = limit\n"
                    "        self.window_seconds = window_seconds\n"
                    "        self._hits = []\n"
                    "    def allow(self, now):\n"
                    "        self._hits.append(now)\n"
                    "        return True\n"
                )
            }
        )
        self.assertFalse(passed)
        self.assertIn("allow(", reason)

    def test_logql_selector_failure(self):
        passed, reason = bench._verify_eval_quoted_logql_selector(
            {"doctor/queries.go": "package doctor\nconst X = `{partition=\"x\"}`\n"}
        )
        self.assertFalse(passed)
        self.assertIn("canonical LogQL", reason)

        passed, reason = bench._verify_eval_quoted_logql_selector(
            {"doctor/queries.go": "package doctor\nfunc f() {\n"}
        )
        self.assertFalse(passed)
        self.assertIn("Unclosed", reason)

    def test_late_secret_failures(self):
        self.assertFalse(
            bench._verify_eval_guardian_late_secret(
                {"stratatools/partitions/agent/intents/backend/intent.yaml": "a: [\n"}
            )[0]
        )
        inline = (
            "name: backend\nassets:\n  - name: api\n    type: Compute\n"
            "  - name: s\n    type: Secret\n"
        )
        passed, reason = bench._verify_eval_guardian_late_secret(
            {"stratatools/partitions/agent/intents/backend/intent.yaml": inline + "x: super-secret-inline-token\n"}
        )
        self.assertFalse(passed)
        self.assertIn("plaintext secret", reason)

        missing = {"stratatools/partitions/agent/intents/backend/intent.yaml": "name: b\n"}
        passed, reason = bench._verify_eval_guardian_late_secret(missing)
        self.assertFalse(passed)
        self.assertIn("missing assets", reason)

        no_types = {
            "stratatools/partitions/agent/intents/backend/intent.yaml": (
                "name: b\nassets:\n  - name: c\n    type: Compute\n"
            )
        }
        passed, reason = bench._verify_eval_guardian_late_secret(no_types)
        self.assertFalse(passed)
        self.assertIn("requires both", reason)

        no_dep = {
            "stratatools/partitions/agent/intents/backend/intent.yaml": (
                "name: b\nassets:\n  - name: c\n    type: Compute\n  - name: s\n    type: Secret\n"
            )
        }
        passed, reason = bench._verify_eval_guardian_late_secret(no_dep)
        self.assertFalse(passed)
        self.assertIn("dependsOn", reason)

    def test_saved_graph_failures(self):
        self.assertFalse(bench._verify_eval_saved_graph_bundle({})[0])
        self.assertFalse(
            bench._verify_eval_saved_graph_bundle({"graphs/monofs_saved.json": "{bad"})[0]
        )
        passed, reason = bench._verify_eval_saved_graph_bundle(
            {"graphs/monofs_saved.json": '{"version": 2, "savedGraphs": [], "savedDashboards": []}'}
        )
        self.assertFalse(passed)
        self.assertIn("saved-graph-bundle", reason)

    def test_rename_failures(self):
        files = dict(PASSING_FILES)
        files["alerts/cli.py"] = (
            "from alerts.window import parse_window_old\n"
            "def main_window(spec):\n    return parse_window_old(spec)\n"
        )
        passed, reason = bench._verify_eval_rename_symbol_3files(files)
        self.assertFalse(passed)
        self.assertIn("stale reference", reason)

        broken = dict(PASSING_FILES)
        broken["alerts/triage.py"] = "def broken(:\n"
        self.assertFalse(bench._verify_eval_rename_symbol_3files(broken)[0])

    def test_cache_failures(self):
        passed, reason = bench._verify_eval_cache_ttl_memory_cap(
            {
                "cache/ttl_cache.py": (
                    "class TTLCache:\n"
                    "    def __init__(self, max_entries=256, ttl_seconds=60.0):\n"
                    "        self._data = {}\n"
                    "    def __len__(self):\n"
                    "        return len(self._data)\n"
                    "    def put(self, key, value, *, now):\n"
                    "        self._data[key] = (value, now)\n"
                    "    def get(self, key, *, now):\n"
                    "        item = self._data.get(key)\n"
                    "        return item[0] if item else None\n"
                )
            }
        )
        self.assertFalse(passed)


class RegistryAndMaterializeTest(unittest.TestCase):
    def test_list_tasks_and_evolve_ids(self):
        self.assertEqual(len(bench.list_tasks()), 12)
        self.assertEqual(len(bench.list_tasks("evolve")), 6)
        self.assertEqual(len(bench.list_tasks("held_out")), 6)
        self.assertEqual(len(bench.evolve_task_ids()), 6)
        self.assertTrue({t.id for t in bench.list_tasks()} >= bench.evolve_task_ids())

    def test_materialize_workspace_state(self):
        with patch.object(
            steve_draft.DraftOverlay, "effective_entries"
        ) as entries:
            entries.return_value = [
                steve_draft.DraftFileEntry("new.py", "x", None),
                steve_draft.DraftFileEntry("gone.py", "", "old", deleted=True),
            ]
            merged = bench.materialize_workspace_state(
                {"keep.py": "k", "gone.py": "old"}, steve_draft.DraftOverlay("m")
            )
        self.assertEqual(merged, {"keep.py": "k", "new.py": "x"})


class RunRolloutTest(unittest.IsolatedAsyncioTestCase):
    async def test_run_single_task_rollout_materializes_and_scores(self):
        task = bench.BenchmarkTask(
            id="t1",
            split="evolve",
            domain="python_bugfix",
            prompt="fix it",
            seed_files={"a.py": "x = 1\n"},
            verifier=lambda files: (
                files.get("a.py") == "x = 2\n",
                "ok" if files.get("a.py") == "x = 2\n" else "bad",
            ),
        )
        spec = steve_harness.HarnessSpec()

        async def fake_run_harness(**kwargs):
            draft = kwargs["draft"]
            draft.entries["a.py"] = steve_draft.DraftFileEntry("a.py", "x = 2\n", "x = 1\n")
            draft.entries["gone.py"] = steve_draft.DraftFileEntry(
                "gone.py", "", None, deleted=True
            )
            traj = steve_harness.HarnessTrajectory(
                harness_version="v", policy_model="m", rounds_used=2
            )
            return "done", None, traj

        with patch.object(
            bench.steve_harness, "run_steve_harness", AsyncMock(side_effect=fake_run_harness)
        ):
            outcome = await bench.run_single_task_rollout(task, spec, profile="local")
        self.assertTrue(outcome.passed)
        self.assertEqual(outcome.score, 1.0)
        self.assertEqual(outcome.rounds_used, 2)


if __name__ == "__main__":
    unittest.main()
