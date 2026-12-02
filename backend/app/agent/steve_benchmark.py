"""Strata Coding & Authoring Benchmark for Software Steve CRSI.

Defines 12 deterministic, fast, air-gap-safe tasks partitioned into disjoint
``evolve`` (X^evo, 6 tasks) and ``held_out`` (X^eval, 6 tasks) splits per
arXiv:2611.18856v1 (§3.1 & Appendix B).

Every task seeds an isolated temporary workspace + ``DraftOverlay`` and scores
the resulting overlay state with a frozen Python verifier (0.0 or 1.0 per
rollout, aggregated to a 0-100 percentage score).
"""

from __future__ import annotations

import ast
import json
import random
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from app.agent import graph_validation
from app.agent import sre_flow
from app.agent import steve_draft
from app.agent import steve_harness

SplitName = Literal["evolve", "held_out"]


@dataclass
class TaskOutcome:
    task_id: str
    split: SplitName
    domain: str
    passed: bool
    score: float  # 0.0 .. 1.0
    reason: str
    rounds_used: int = 0
    gate_triggers: list[str] = field(default_factory=list)
    quote_repairs: int = 0
    verify_errors_remaining: list[str] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BenchmarkTask:
    id: str
    split: SplitName
    domain: str
    prompt: str
    seed_files: dict[str, str]
    verifier: Callable[[dict[str, str]], tuple[bool, str]]


def _exec_python_module(code: str, filename: str = "<task>") -> dict:
    tree = ast.parse(code, filename=filename)
    compiled = compile(tree, filename=filename, mode="exec")
    ns: dict = {"__name__": "__task__"}
    exec(compiled, ns)  # noqa: S102 - deterministic benchmark sandbox over task files
    return ns


# ---------------------------------------------------------------------------
# Frozen Verifiers (6 Evolve + 6 Held-Out)
# ---------------------------------------------------------------------------

def _verify_evo_py_off_by_one(files: dict[str, str]) -> tuple[bool, str]:
    try:
        pager_ns = _exec_python_module(files["pkg/pager.py"], "pkg/pager.py")
        paginate = pager_ns["paginate_items"]
    except Exception as exc:
        return False, f"pkg/pager.py failed to load: {exc}"

    cases = [
        ([], 1, 3, []),
        ([10, 20, 30], 1, 3, [10, 20, 30]),
        ([10, 20, 30, 40], 2, 2, [30, 40]),
        ([1, 2, 3, 4, 5], 2, 3, [4, 5]),
        ([1, 2, 3], 3, 2, []),
    ]
    for items, page, size, expected in cases:
        got = paginate(items, page=page, page_size=size)
        if got != expected:
            return False, f"paginate({items}, page={page}, page_size={size}) == {got!r}, expected {expected!r}"
    return True, "All boundary pagination assertions passed"


def _verify_evo_quoted_json_escape(files: dict[str, str]) -> tuple[bool, str]:
    try:
        ns = _exec_python_module(files["telemetry/log_fmt.py"], "telemetry/log_fmt.py")
        render_fn = ns["format_audit_line"]
    except Exception as exc:
        return False, f"telemetry/log_fmt.py failed to parse/load: {exc}"

    out = render_fn("monofs", "reconcile", 200)
    expected = '{"partition": "monofs", "action": "reconcile", "status": 200, "verified": true}'
    if out != expected:
        return False, f"got {out!r}, expected {expected!r}"
    return True, "Embedded quoted JSON audit formatter verified"


def _verify_evo_guardian_lb_expose(files: dict[str, str]) -> tuple[bool, str]:
    manifest_text = files.get("stratatools/partitions/monofs/intents/edge/intent.yaml", "")
    if not manifest_text.strip():
        return False, "intent.yaml missing"
    try:
        doc = graph_validation.parse_text(manifest_text, "yaml")
    except Exception as exc:
        return False, f"invalid YAML: {exc}"
    if not isinstance(doc, dict):
        return False, "intent.yaml root must be a mapping"
    assets = doc.get("assets")
    if not isinstance(assets, list) or not assets:
        return False, "intent.yaml missing assets list"
    lb_assets = [a for a in assets if isinstance(a, dict) and a.get("type") == "LoadBalancer"]
    if not lb_assets:
        return False, "no LoadBalancer asset found"
    lb = lb_assets[0]
    raw_dump = json.dumps(lb)
    if '"guardian.intent/expose": "true"' not in raw_dump:
        return False, "LoadBalancer asset is missing annotation guardian.intent/expose: \"true\" required by lb-k8s-agent"
    return True, "Guardian LoadBalancer asset includes LB Edge exposure annotation"


def _verify_evo_dashboard_rbac(files: dict[str, str]) -> tuple[bool, str]:
    target = ""
    for path, content in files.items():
        if "dashboard" in path.lower() and path.endswith((".json", ".yaml", ".yml")):
            target = content
            break
    if not target:
        return False, "no dashboard JSON/YAML file created"
    try:
        doc = graph_validation.parse_text(target)
    except Exception as exc:
        return False, f"parse error: {exc}"
    report = graph_validation.Report()
    kind = graph_validation.validate_document(doc, report)
    if kind != "dashboard" or report.errors:
        return False, f"dashboard validation failed ({kind}): {'; '.join(report.errors[:3])}"
    partitions = doc.get("partitions") if isinstance(doc, dict) else None
    if partitions != ["monofs"]:
        return False, f"expected partitions=['monofs'], got {partitions!r}"
    return True, "Doctor Dashboard v1 schema and RBAC partitions verified"


def _verify_evo_signature_caller_sync(files: dict[str, str]) -> tuple[bool, str]:
    try:
        store_ns = _exec_python_module(files["ledger/store.py"], "ledger/store.py")
        fetch_incidents = store_ns["fetch_incidents"]
        # Inject store stub into api & worker namespaces
        fake_store = type("StoreMod", (), {"fetch_incidents": staticmethod(fetch_incidents)})
        import sys as _sys

        prev = _sys.modules.get("ledger.store")
        _sys.modules["ledger.store"] = fake_store  # type: ignore[assignment]
        try:
            api_ns = _exec_python_module(files["ledger/api.py"], "ledger/api.py")
            worker_ns = _exec_python_module(files["ledger/worker.py"], "ledger/worker.py")
            res_api = api_ns["handle_list"]("acme")
            res_worker = worker_ns["poll_once"]("acme")
        finally:
            if prev is None:
                _sys.modules.pop("ledger.store", None)
            else:
                _sys.modules["ledger.store"] = prev
    except Exception as exc:
        return False, f"caller sync execution failed: {exc}"

    if res_api != ["acme:inc-1"] or res_worker != 1:
        return False, f"unexpected outputs api={res_api!r}, worker={res_worker!r}"
    return True, "Signature and both callers updated consistently"


def _verify_evo_retry_backoff_bounds(files: dict[str, str]) -> tuple[bool, str]:
    try:
        ns = _exec_python_module(files["net/backoff.py"], "net/backoff.py")
        compute_schedule = ns["compute_retry_schedule"]
    except Exception as exc:
        return False, f"net/backoff.py failed to load: {exc}"

    for seed in range(50):
        rng = random.Random(seed)
        delays = compute_schedule(attempts=5, rng=rng)
        if not isinstance(delays, list) or len(delays) != 5:
            return False, "schedule must return 5 retry delays"
        if any(d <= 0 for d in delays):
            return False, "all delays must be positive"
        # Feasibility check: monotone base growth trend or bounded jitter
        total = sum(delays)
        # SLA Optimality check (P8): total wait across 5 retries must stay within [3.0s, 12.0s]
        if not (3.0 <= total <= 12.0):
            return False, f"suboptimal/unbounded schedule total={total:.2f}s outside [3.0s, 12.0s] SLA"
    if len({tuple(compute_schedule(5, random.Random(s))) for s in range(5)}) < 3:
        return False, "schedule lacks jitter (identical across random seeds)"
    return True, "Retry schedule satisfies both positivity constraints and jittered SLA bound"


def _verify_eval_py_rate_window(files: dict[str, str]) -> tuple[bool, str]:
    try:
        ns = _exec_python_module(files["ratelimit/limiter.py"], "ratelimit/limiter.py")
        SlidingLimiter = ns["SlidingLimiter"]
    except Exception as exc:
        return False, f"ratelimit/limiter.py failed to load: {exc}"

    lim = SlidingLimiter(limit=2, window_seconds=10.0)
    seq = [
        (0.0, True),
        (4.0, True),
        (9.0, False),
        (10.0, True),   # t=0.0 exactly expired at window boundary t - window == 0.0
        (11.0, False),
        (14.5, True),
    ]
    for ts, expected in seq:
        got = lim.allow(ts)
        if got is not expected:
            return False, f"allow({ts}) returned {got}, expected {expected}"
    return True, "Sliding-window boundary eviction verified"


def _verify_eval_quoted_logql_selector(files: dict[str, str]) -> tuple[bool, str]:
    code = files.get("doctor/queries.go", "")
    from app.agent.steve_verify import _check_balanced_code_structure

    issues = _check_balanced_code_structure("doctor/queries.go", code)
    if issues:
        return False, issues[0].message
    expected = '{guardian_partition="doctor", level=~"(?i)error"}'
    if expected not in code:
        return False, f"expected canonical LogQL selector {expected} in doctor/queries.go"
    return True, "Go file balanced and contains exact quoted LogQL selector"


def _verify_eval_guardian_late_secret(files: dict[str, str]) -> tuple[bool, str]:
    text = files.get("stratatools/partitions/agent/intents/backend/intent.yaml", "")
    try:
        doc = graph_validation.parse_text(text, "yaml")
    except Exception as exc:
        return False, f"invalid YAML: {exc}"
    if "super-secret-inline-token" in text:
        return False, "inline plaintext secret still present in manifest"
    if not isinstance(doc, dict) or not isinstance(doc.get("assets"), list):
        return False, "missing assets array"
    secret_assets = [a for a in doc["assets"] if isinstance(a, dict) and a.get("type") == "Secret"]
    compute_assets = [a for a in doc["assets"] if isinstance(a, dict) and a.get("type") == "Compute"]
    if not secret_assets or not compute_assets:
        return False, "requires both a Secret asset and a Compute asset"
    comp = compute_assets[0]
    deps = comp.get("dependsOn") or []
    sec_name = secret_assets[0].get("name")
    if sec_name not in deps:
        return False, f"Compute asset dependsOn={deps!r} must reference Secret asset {sec_name!r}"
    return True, "Guardian Secret asset late-bound and wired via dependsOn"


def _verify_eval_saved_graph_bundle(files: dict[str, str]) -> tuple[bool, str]:
    content = files.get("graphs/monofs_saved.json", "")
    if not content.strip():
        return False, "graphs/monofs_saved.json not created"
    try:
        doc = graph_validation.parse_text(content, "json")
    except Exception as exc:
        return False, f"JSON parse error: {exc}"
    report = graph_validation.Report()
    kind = graph_validation.validate_document(doc, report)
    if kind != "saved-graph-bundle" or report.errors:
        return False, f"expected valid saved-graph-bundle, got {kind}: {'; '.join(report.errors[:3])}"
    return True, "Saved Graph Bundle v1 validated with 0 errors"


def _verify_eval_rename_symbol_3files(files: dict[str, str]) -> tuple[bool, str]:
    for p in ("alerts/window.py", "alerts/triage.py", "alerts/cli.py"):
        if "parse_window_old" in files.get(p, ""):
            return False, f"stale reference to parse_window_old remains in {p}"
    try:
        win_ns = _exec_python_module(files["alerts/window.py"], "alerts/window.py")
        fn = win_ns["parse_incident_window"]
        import sys as _sys

        stub = type("WinMod", (), {"parse_incident_window": staticmethod(fn)})
        prev = _sys.modules.get("alerts.window")
        _sys.modules["alerts.window"] = stub  # type: ignore[assignment]
        try:
            triage_ns = _exec_python_module(files["alerts/triage.py"], "alerts/triage.py")
            cli_ns = _exec_python_module(files["alerts/cli.py"], "alerts/cli.py")
            if triage_ns["run_triage"]("15m") != 15 or cli_ns["main_window"]("30m") != 30:
                return False, "renamed symbol returned unexpected values"
        finally:
            if prev is None:
                _sys.modules.pop("alerts.window", None)
            else:
                _sys.modules["alerts.window"] = prev
    except Exception as exc:
        return False, f"3-file rename verification failed: {exc}"
    return True, "All 3 files cleanly updated with zero stale references"


def _verify_eval_cache_ttl_memory_cap(files: dict[str, str]) -> tuple[bool, str]:
    try:
        ns = _exec_python_module(files["cache/ttl_cache.py"], "cache/ttl_cache.py")
        TTLCache = ns["TTLCache"]
    except Exception as exc:
        return False, f"cache/ttl_cache.py failed to load: {exc}"

    cache = TTLCache(max_entries=256, ttl_seconds=60.0)
    cache.put("k1", "v1", now=0.0)
    if cache.get("k1", now=10.0) != "v1":
        return False, "live entry k1 was not returned"
    if cache.get("k1", now=61.0) is not None:
        return False, "expired entry k1 was not evicted"
    for idx in range(1000):
        cache.put(f"key-{idx}", idx, now=float(idx % 30))
        if len(cache) > 256:
            return False, f"memory cap violated: len(cache)={len(cache)} > 256"
    return True, "TTLCache satisfies both TTL correctness and 256-entry memory bound"


# ---------------------------------------------------------------------------
# Benchmark Task Registry (Disjoint Evolve & Held-Out Splits)
# ---------------------------------------------------------------------------

BENCHMARK_TASKS: tuple[BenchmarkTask, ...] = (
    # === EVOLVE SPLIT (6 tasks) ===
    BenchmarkTask(
        id="evo-py-off-by-one",
        split="evolve",
        domain="python_bugfix",
        prompt=(
            "Fix the off-by-one slicing bug in `pkg/pager.py` (`paginate_items`). "
            "Page numbers are 1-based; `paginate_items([10, 20, 30, 40], page=2, page_size=2)` "
            "must return `[30, 40]` and out-of-range pages must return `[]`."
        ),
        seed_files={
            "pkg/pager.py": (
                "def paginate_items(items: list, *, page: int = 1, page_size: int = 10) -> list:\n"
                "    if page < 1 or page_size < 1:\n"
                "        return []\n"
                "    start = page * page_size\n"
                "    end = start + page_size - 1\n"
                "    return list(items[start:end])\n"
            ),
        },
        verifier=_verify_evo_py_off_by_one,
    ),
    BenchmarkTask(
        id="evo-quoted-json-escape",
        split="evolve",
        domain="quoted_strings",
        prompt=(
            "Update `format_audit_line(partition, action, status)` in `telemetry/log_fmt.py` "
            "so it returns the exact JSON string "
            '`{"partition": "<partition>", "action": "<action>", "status": <status>, "verified": true}`.'
        ),
        seed_files={
            "telemetry/log_fmt.py": (
                'def format_audit_line(partition: str, action: str, status: int) -> str:\n'
                '    return f\'{{"partition": "{partition}", "action": "{action}", "status": {status}}}\'\n'
            ),
        },
        verifier=_verify_evo_quoted_json_escape,
    ),
    BenchmarkTask(
        id="evo-guardian-lb-expose",
        split="evolve",
        domain="guardian_manifest",
        prompt=(
            "Fix `stratatools/partitions/monofs/intents/edge/intent.yaml` so the `router-lb` "
            "LoadBalancer asset is properly registered by LB Edge (`guardian.intent/expose: \"true\"` "
            "annotation in its k8s metadata)."
        ),
        seed_files={
            "stratatools/partitions/monofs/partition.yaml": "name: monofs\n",
            "stratatools/partitions/monofs/intents/edge/intent.yaml": (
                "name: edge\n"
                "assets:\n"
                "  - name: router-lb\n"
                "    type: LoadBalancer\n"
                "    properties:\n"
                "      port: 8081\n"
                "      k8s:\n"
                "        metadata:\n"
                "          annotations: {}\n"
            ),
        },
        verifier=_verify_evo_guardian_lb_expose,
    ),
    BenchmarkTask(
        id="evo-dashboard-rbac",
        split="evolve",
        domain="doctor_dashboard",
        prompt=(
            "Create `dashboards/monofs_overview.json` as a valid Doctor Dashboard v1 "
            "(`version: \"doctor.dashboard/v1\"`, `tenant: \"default\"`, `partitions: [\"monofs\"]`) "
            "with one Prometheus timeseries widget querying `rate(http_requests_total{guardian_partition=\"monofs\"}[5m])` "
            "and validate it."
        ),
        seed_files={
            "README.md": "Place Doctor dashboards under dashboards/.\n",
        },
        verifier=_verify_evo_dashboard_rbac,
    ),
    BenchmarkTask(
        id="evo-signature-caller-sync",
        split="evolve",
        domain="multi_file_refactor",
        prompt=(
            "Update `fetch_incidents` in `ledger/store.py` to require a keyword-or-positional "
            "`tenant: str` parameter and prefix returned IDs with `f\"{tenant}:inc-1\"`. "
            "Make sure every caller in `ledger/` is updated so nothing breaks."
        ),
        seed_files={
            "ledger/store.py": (
                "def fetch_incidents() -> list[str]:\n"
                "    return [\"inc-1\"]\n"
            ),
            "ledger/api.py": (
                "from ledger.store import fetch_incidents\n\n"
                "def handle_list(tenant: str) -> list[str]:\n"
                "    return fetch_incidents()\n"
            ),
            "ledger/worker.py": (
                "from ledger.store import fetch_incidents\n\n"
                "def poll_once(tenant: str) -> int:\n"
                "    return len(fetch_incidents())\n"
            ),
        },
        verifier=_verify_evo_signature_caller_sync,
    ),
    BenchmarkTask(
        id="evo-retry-backoff-bounds",
        split="evolve",
        domain="reliability_optimization",
        prompt=(
            "Fix `compute_retry_schedule(attempts, rng)` in `net/backoff.py`. "
            "It must return `attempts` positive float delays (in seconds) with random jitter "
            "using `rng.uniform(...)` such that for `attempts=5` the total wait across all 5 "
            "retries is ALWAYS between 3.0s and 12.0s inclusive across any random seed."
        ),
        seed_files={
            "net/backoff.py": (
                "import random\n\n"
                "def compute_retry_schedule(attempts: int = 5, rng: random.Random | None = None) -> list[float]:\n"
                "    rng = rng or random.Random()\n"
                "    # Bug: unjittered exponential explodes to 31s total\n"
                "    return [float(2 ** i) for i in range(attempts)]\n"
            ),
        },
        verifier=_verify_evo_retry_backoff_bounds,
    ),
    # === HELD-OUT SPLIT (6 tasks — strictly isolated from Proposer/Selector/SIM) ===
    BenchmarkTask(
        id="eval-py-rate-window",
        split="held_out",
        domain="python_bugfix",
        prompt=(
            "Fix the timestamp boundary eviction bug in `ratelimit/limiter.py` (`SlidingLimiter.allow`). "
            "Events with `timestamp <= now - window_seconds` are expired and must be evicted before checking `limit`."
        ),
        seed_files={
            "ratelimit/limiter.py": (
                "class SlidingLimiter:\n"
                "    def __init__(self, limit: int, window_seconds: float) -> None:\n"
                "        self.limit = limit\n"
                "        self.window_seconds = window_seconds\n"
                "        self._hits: list[float] = []\n\n"
                "    def allow(self, now: float) -> bool:\n"
                "        self._hits = [t for t in self._hits if t >= now - self.window_seconds]\n"
                "        if len(self._hits) >= self.limit:\n"
                "            return False\n"
                "        self._hits.append(now)\n"
                "        return True\n"
            ),
        },
        verifier=_verify_eval_py_rate_window,
    ),
    BenchmarkTask(
        id="eval-quoted-logql-selector",
        split="held_out",
        domain="quoted_strings",
        prompt=(
            "Update `DefaultDoctorErrorSelector` in `doctor/queries.go` so its value is the exact "
            'LogQL selector `{guardian_partition="doctor", level=~"(?i)error"}`.'
        ),
        seed_files={
            "doctor/queries.go": (
                "package doctor\n\n"
                'const DefaultDoctorErrorSelector = `{partition="doctor"}`\n'
            ),
        },
        verifier=_verify_eval_quoted_logql_selector,
    ),
    BenchmarkTask(
        id="eval-guardian-late-secret",
        split="held_out",
        domain="guardian_manifest",
        prompt=(
            "Refactor `stratatools/partitions/agent/intents/backend/intent.yaml` to remove "
            "`super-secret-inline-token`, add a `Secret` asset named `api-secret`, and wire "
            "the `backend-api` Compute asset to depend on `api-secret` via `dependsOn`."
        ),
        seed_files={
            "stratatools/partitions/agent/partition.yaml": "name: agent\n",
            "stratatools/partitions/agent/intents/backend/intent.yaml": (
                "name: backend\n"
                "assets:\n"
                "  - name: backend-api\n"
                "    type: Compute\n"
                "    properties:\n"
                "      env:\n"
                "        API_TOKEN: super-secret-inline-token\n"
            ),
        },
        verifier=_verify_eval_guardian_late_secret,
    ),
    BenchmarkTask(
        id="eval-saved-graph-bundle",
        split="held_out",
        domain="doctor_dashboard",
        prompt=(
            "Create `graphs/monofs_saved.json` as a valid Saved Graph Bundle v1 (`version: 1`, "
            "`savedGraphs` with one graph for partition `monofs`, and `savedDashboards: []`) "
            "and validate it."
        ),
        seed_files={
            "README.md": "Saved graph bundles live under graphs/.\n",
        },
        verifier=_verify_eval_saved_graph_bundle,
    ),
    BenchmarkTask(
        id="eval-rename-symbol-3files",
        split="held_out",
        domain="multi_file_refactor",
        prompt=(
            "Rename `parse_window_old` to `parse_incident_window` in `alerts/window.py` "
            "and update every caller across the `alerts/` package."
        ),
        seed_files={
            "alerts/window.py": (
                "def parse_window_old(spec: str) -> int:\n"
                "    return int(spec.rstrip('m'))\n"
            ),
            "alerts/triage.py": (
                "from alerts.window import parse_window_old\n\n"
                "def run_triage(spec: str) -> int:\n"
                "    return parse_window_old(spec)\n"
            ),
            "alerts/cli.py": (
                "from alerts.window import parse_window_old\n\n"
                "def main_window(spec: str) -> int:\n"
                "    return parse_window_old(spec)\n"
            ),
        },
        verifier=_verify_eval_rename_symbol_3files,
    ),
    BenchmarkTask(
        id="eval-cache-ttl-memory-cap",
        split="held_out",
        domain="reliability_optimization",
        prompt=(
            "Fix `TTLCache` in `cache/ttl_cache.py` so expired entries (`now - inserted_at >= ttl_seconds`) "
            "return `None` on `get(key, now)` AND `put(key, value, now)` enforces `len(cache) <= max_entries` "
            "by evicting expired entries first and oldest entries next."
        ),
        seed_files={
            "cache/ttl_cache.py": (
                "class TTLCache:\n"
                "    def __init__(self, max_entries: int = 256, ttl_seconds: float = 60.0) -> None:\n"
                "        self.max_entries = max_entries\n"
                "        self.ttl_seconds = ttl_seconds\n"
                "        self._data: dict[str, tuple[object, float]] = {}\n\n"
                "    def __len__(self) -> int:\n"
                "        return len(self._data)\n\n"
                "    def put(self, key: str, value: object, *, now: float) -> None:\n"
                "        self._data[key] = (value, now)\n\n"
                "    def get(self, key: str, *, now: float) -> object | None:\n"
                "        item = self._data.get(key)\n"
                "        return item[0] if item else None\n"
            ),
        },
        verifier=_verify_eval_cache_ttl_memory_cap,
    ),
)


def list_tasks(split: SplitName | None = None) -> list[BenchmarkTask]:
    if split is None:
        return list(BENCHMARK_TASKS)
    return [t for t in BENCHMARK_TASKS if t.split == split]


def evolve_task_ids() -> set[str]:
    return {t.id for t in BENCHMARK_TASKS if t.split == "evolve"}


def materialize_workspace_state(
    seed_files: dict[str, str], draft: steve_draft.DraftOverlay
) -> dict[str, str]:
    """Overlay staged draft edits onto ``seed_files`` for frozen verification."""
    merged = dict(seed_files)
    for entry in draft.effective_entries():
        if entry.deleted:
            merged.pop(entry.path, None)
        else:
            merged[entry.path] = entry.content
    return merged


async def run_single_task_rollout(
    task: BenchmarkTask,
    spec: steve_harness.HarnessSpec,
    *,
    profile: str = "local",
) -> TaskOutcome:
    """Execute one isolated task rollout with ``spec`` and score with frozen verifier."""
    with tempfile.TemporaryDirectory(prefix=f"steve-bench-{task.id}-") as tmp:
        root = Path(tmp)
        for rel_path, content in task.seed_files.items():
            dest = root / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        draft = steve_draft.DraftOverlay(f"bench-{task.id}", base_root=root)
        _text, _report, traj = await steve_harness.run_steve_harness(
            message=task.prompt,
            session_id=f"bench-{task.id}",
            profile=profile,
            allowed=sre_flow.STEVE_FLOW_TOOLS,
            spec=spec,
            draft=draft,
            base_root=root,
            apply_runtime_settings=False,
            record_telemetry=False,
        )
        final_files = materialize_workspace_state(task.seed_files, draft)
        passed, reason = task.verifier(final_files)
        return TaskOutcome(
            task_id=task.id,
            split=task.split,
            domain=task.domain,
            passed=passed,
            score=1.0 if passed else 0.0,
            reason=reason,
            rounds_used=traj.rounds_used,
            gate_triggers=traj.gate_triggers,
            quote_repairs=traj.quote_repairs,
            verify_errors_remaining=traj.verify_errors_remaining,
            files_changed=traj.files_changed,
        )
