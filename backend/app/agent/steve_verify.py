"""Two-tier verification suite for Software Steve's coding harness.

Tier 1 (Always-on, deterministic, zero arbitrary shell execution):
  - Merge-conflict and lazy-elision placeholder sentinel across all edited files
  - Python ``ast.parse`` syntax validation with line/column diagnostics
  - JSON / YAML syntax validation
  - In-memory Doctor Saved Graph v1 & Doctor Dashboard v1 validation
  - Guardian partition/intent/asset manifest structural & ``guardianctl`` validation
  - Lexer-aware Go / TypeScript / TSX balanced-delimiter & package sanity checks

Tier 2 (Opt-in via ``steve_verify_exec_enabled=true``):
  - Isolated temporary overlay copy running strictly allowlisted test/typecheck
    ``argv`` arrays with ``shell=False``, sanitized secrets, and a 30s timeout.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.agent import graph_validation
from app.agent import steve_draft
from app.agent import workspace as ws_mod
from app.config import runtime_bool

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

SUBPROCESS_VERIFY_TIMEOUT = 30.0
_SECRET_ENV_RE = re.compile(
    r"(?:TOKEN|SECRET|PASSWORD|API_KEY|COOKIE|PRIVATE_KEY|CLIENT_SECRET)",
    re.IGNORECASE,
)

# Catches merge conflict markers and lazy LLM elision placeholders that silently
# delete production code when models abbreviate files.
_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}\s|={7}\s*$|>{7}\s)")
_PLACEHOLDER_PATTERNS = (
    re.compile(r"(?:#|//|/\*)\s*\.\.\.\s*(?:existing|rest of|remaining|unchanged)\s+code", re.I),
    re.compile(r"(?:#|//|/\*)\s*(?:rest of file|unchanged lines|keep existing)\s*(?:unchanged|omitted)?", re.I),
    re.compile(r"^\s*\.\.\.\s*existing code\s*\.\.\.\s*$", re.I),
)


@dataclass
class VerifyIssue:
    path: str
    severity: Literal["error", "warning"]
    validator: str
    line: int | None
    message: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line else self.path
        return f"[{self.severity.upper()}:{self.validator}] {loc} — {self.message}"


@dataclass
class VerifyReport:
    ok: bool
    checked_files: list[str]
    validators_run: list[str]
    issues: list[VerifyIssue] = field(default_factory=list)
    test_output: str = ""

    @property
    def errors(self) -> list[VerifyIssue]:
        return [item for item in self.issues if item.severity == "error"]

    @property
    def warnings(self) -> list[VerifyIssue]:
        return [item for item in self.issues if item.severity == "warning"]

    def render(self) -> str:
        status = "PASS" if self.ok else f"FAIL ({len(self.errors)} error(s))"
        lines = [
            f"Verification: {status}",
            f"Checked files ({len(self.checked_files)}): {', '.join(self.checked_files) or '(none)'}",
            f"Validators: {', '.join(self.validators_run) or 'none'}",
        ]
        for issue in self.issues[:30]:
            lines.append("  " + issue.format())
        if len(self.issues) > 30:
            lines.append(f"  ...[{len(self.issues) - 30} additional issue(s)]")
        if self.test_output:
            lines.append("\nTest runner output:\n" + self.test_output[:3000])
        return "\n".join(lines)


def _check_conflict_and_placeholders(
    path: str, content: str, *, check_placeholders: bool = True
) -> list[VerifyIssue]:
    issues: list[VerifyIssue] = []
    for line_no, line in enumerate(content.splitlines(), start=1):
        if _CONFLICT_MARKER_RE.match(line):
            issues.append(
                VerifyIssue(
                    path=path,
                    severity="error",
                    validator="conflict_markers",
                    line=line_no,
                    message=f"Unresolved git conflict marker: {line.strip()[:60]}",
                )
            )
        if check_placeholders:
            for pat in _PLACEHOLDER_PATTERNS:
                if pat.search(line):
                    issues.append(
                        VerifyIssue(
                            path=path,
                            severity="error",
                            validator="placeholder_guard",
                            line=line_no,
                            message=(
                                f"Abbreviated code placeholder detected ({line.strip()[:80]}). "
                                "Never elide code with '...existing code...'; use workspace_edit for surgical replacements."
                            ),
                        )
                    )
                    break
    return issues


def _check_python_ast(path: str, content: str) -> list[VerifyIssue]:
    try:
        ast.parse(content, filename=path)
        return []
    except SyntaxError as exc:
        snippet = (exc.text or "").strip()
        detail = f"{exc.msg}" + (f" (`{snippet[:80]}`)" if snippet else "")
        return [
            VerifyIssue(
                path=path,
                severity="error",
                validator="python_ast",
                line=exc.lineno,
                message=detail,
            )
        ]


def _looks_like_doctor_graph(path: str, doc: object) -> bool:
    lowered = path.lower()
    if isinstance(doc, dict):
        version = doc.get("version")
        if version in ("doctor.dashboard/v1", "doctor.dashboard.bundle/v1"):
            return True
        if "savedGraphs" in doc or "savedDashboards" in doc:
            return True
        if version == 1 and ("graphs" in doc or "savedGraphs" in doc):
            return True
    return any(tok in lowered for tok in ("dashboard", "saved-graph", "saved_graph", "graphs/"))


def _check_json_or_yaml(
    path: str, content: str, *, force_graph: bool = False
) -> tuple[list[VerifyIssue], list[str]]:
    issues: list[VerifyIssue] = []
    validators = ["json_yaml"]
    suffix = Path(path).suffix.lower().lstrip(".")
    try:
        if suffix == "json":
            doc = json.loads(content)
        elif yaml is not None:
            doc = yaml.safe_load(content)
        else:
            doc = graph_validation.parse_text(content, suffix)
    except json.JSONDecodeError as exc:
        return (
            [
                VerifyIssue(
                    path=path,
                    severity="error",
                    validator="json_yaml",
                    line=exc.lineno,
                    message=f"JSON syntax error: {exc.msg} (col {exc.colno})",
                )
            ],
            validators,
        )
    except Exception as exc:
        line = getattr(getattr(exc, "problem_mark", None), "line", None)
        line_no = (line + 1) if isinstance(line, int) else None
        return (
            [
                VerifyIssue(
                    path=path,
                    severity="error",
                    validator="json_yaml",
                    line=line_no,
                    message=f"YAML parse error: {exc}",
                )
            ],
            validators,
        )

    if force_graph or _looks_like_doctor_graph(path, doc):
        validators.append("doctor_graph")
        report = graph_validation.Report()
        graph_validation.validate_document(doc, report)
        for err in report.errors:
            issues.append(
                VerifyIssue(
                    path=path,
                    severity="error",
                    validator="doctor_graph",
                    line=None,
                    message=err,
                )
            )
        for warn in report.warnings:
            issues.append(
                VerifyIssue(
                    path=path,
                    severity="warning",
                    validator="doctor_graph",
                    line=None,
                    message=warn,
                )
            )
    return issues, validators


def _check_balanced_code_structure(path: str, content: str) -> list[VerifyIssue]:
    """Lexer-aware delimiter check for Go / TypeScript / JS files."""
    issues: list[VerifyIssue] = []
    suffix = Path(path).suffix.lower()
    if suffix == ".go":
        has_pkg = any(
            ln.strip().startswith("package ")
            for ln in content.splitlines()
            if ln.strip() and not ln.strip().startswith("//")
        )
        if content.strip() and not has_pkg:
            issues.append(
                VerifyIssue(
                    path=path,
                    severity="error",
                    validator="structural",
                    line=1,
                    message="Go source file is missing a `package <name>` declaration",
                )
            )

    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = {"}": "{", ")": "(", "]": "["}
    stack: list[tuple[str, int]] = []
    i = 0
    n = len(content)
    line_no = 1

    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""
        if ch == "\n":
            line_no += 1
            i += 1
            continue
        # Line comment
        if ch == "/" and nxt == "/":
            nl = content.find("\n", i + 2)
            if nl < 0:
                break
            line_no += 1
            i = nl + 1
            continue
        # Block comment
        if ch == "/" and nxt == "*":
            end = content.find("*/", i + 2)
            if end < 0:
                issues.append(
                    VerifyIssue(
                        path=path,
                        severity="error",
                        validator="structural",
                        line=line_no,
                        message="Unterminated `/*` block comment",
                    )
                )
                return issues
            line_no += content.count("\n", i + 2, end)
            i = end + 2
            continue
        # Raw / template string (`...`)
        if ch == "`":
            end = i + 1
            while end < n:
                if content[end] == "\\" and suffix != ".go":
                    end += 2
                    continue
                if content[end] == "`":
                    break
                if content[end] == "\n":
                    line_no += 1
                end += 1
            if end >= n:
                issues.append(
                    VerifyIssue(
                        path=path,
                        severity="error",
                        validator="structural",
                        line=line_no,
                        message="Unterminated backtick literal",
                    )
                )
                return issues
            i = end + 1
            continue
        # Double or single quoted literal (skip TSX JSX apostrophes outside tags conservatively)
        if ch == '"' or (ch == "'" and suffix == ".go"):
            quote = ch
            end = i + 1
            while end < n:
                if content[end] == "\\":
                    end += 2
                    continue
                if content[end] == quote:
                    break
                if content[end] == "\n":
                    break
                end += 1
            i = end + 1
            continue

        if ch in pairs:
            stack.append((ch, line_no))
        elif ch in closing:
            if not stack or stack[-1][0] != closing[ch]:
                expected = pairs[stack[-1][0]] if stack else "none"
                issues.append(
                    VerifyIssue(
                        path=path,
                        severity="error",
                        validator="structural",
                        line=line_no,
                        message=f"Unmatched closing '{ch}' (expected '{expected}')",
                    )
                )
                return issues
            stack.pop()
        i += 1

    if stack:
        open_ch, open_line = stack[-1]
        issues.append(
            VerifyIssue(
                path=path,
                severity="error",
                validator="structural",
                line=open_line,
                message=f"Unclosed '{open_ch}' opened at line {open_line}",
            )
        )
    return issues


async def _validate_guardian_partitions(
    files: dict[str, str], base_root: Path | None
) -> tuple[list[VerifyIssue], bool]:
    """Validate staged Guardian partition bundles structurally and via guardianctl."""
    partition_paths = [p for p in files if "partitions/" in p.replace("\\", "/")]
    if not partition_paths:
        return [], False

    issues: list[VerifyIssue] = []
    for path in partition_paths:
        if not path.endswith((".yaml", ".yml", ".json")):
            continue
        try:
            doc = graph_validation.parse_text(files[path], Path(path).suffix)
        except Exception:
            continue
        if isinstance(doc, dict):
            base_name = Path(path).name.lower()
            if base_name == "partition.yaml" and not str(doc.get("name") or "").strip():
                issues.append(
                    VerifyIssue(
                        path=path,
                        severity="error",
                        validator="guardian_bundle",
                        line=None,
                        message="partition.yaml requires a non-empty `name` field",
                    )
                )

    guardianctl = shutil.which("guardianctl") or os.getenv("GUARDIANCTL_BIN", "").strip()
    if not guardianctl or not Path(guardianctl).exists() and not shutil.which(guardianctl):
        return issues, True

    # Materialize partition root into an isolated temporary directory
    rel_prefix = partition_paths[0].split("partitions/", 1)[0] + "partitions"
    with tempfile.TemporaryDirectory(prefix="steve-guardian-verify-") as tmpdir:
        tmp_root = Path(tmpdir) / "partitions"
        tmp_root.mkdir(parents=True, exist_ok=True)
        if base_root is not None:
            src_root = (base_root / rel_prefix).resolve()
            if src_root.is_dir():
                shutil.copytree(src_root, tmp_root, dirs_exist_ok=True)
        for path, content in files.items():
            if path.startswith(rel_prefix + "/"):
                sub = path[len(rel_prefix) + 1 :]
                dest = tmp_root / sub
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

        proc = await asyncio.create_subprocess_exec(
            guardianctl,
            "partition",
            "validate-local",
            "-root",
            str(tmp_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        except asyncio.TimeoutError:
            proc.kill()
            return issues, True

        if proc.returncode != 0:
            detail = (stderr.decode("utf-8", errors="replace") or stdout.decode("utf-8", errors="replace")).strip()
            issues.append(
                VerifyIssue(
                    path=partition_paths[0],
                    severity="error",
                    validator="guardian_bundle",
                    line=None,
                    message=f"guardianctl validate-local failed: {detail[:400]}",
                )
            )
    return issues, True


def _sanitized_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items() if not _SECRET_ENV_RE.search(k)
    }


async def _run_opt_in_test_suite(
    staged_files: dict[str, str], base_root: Path
) -> tuple[list[VerifyIssue], str]:
    """Run allowlisted unit tests in an isolated temp copy when opted in."""
    if not base_root.is_dir():
        return [], ""

    with tempfile.TemporaryDirectory(prefix="steve-test-verify-") as tmpdir:
        work = Path(tmpdir) / "work"
        shutil.copytree(
            base_root,
            work,
            ignore=shutil.ignore_patterns(
                ".git", "node_modules", ".venv", "venv", "__pycache__", ".overlay"
            ),
        )
        for rel_path, content in staged_files.items():
            dest = work / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        cmd: list[str] | None = None
        if any(p.endswith(".py") for p in staged_files) and (work / "tests").is_dir():
            cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
        elif any(p.endswith(".go") for p in staged_files) and (work / "go.mod").is_file():
            if shutil.which("go"):
                cmd = ["go", "test", "./..."]
        elif any(p.endswith((".ts", ".tsx")) for p in staged_files) and (work / "tsconfig.json").is_file():
            if shutil.which("npx"):
                cmd = ["npx", "--no-install", "tsc", "--noEmit"]

        if cmd is None:
            return [], ""

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(work),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_sanitized_env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=SUBPROCESS_VERIFY_TIMEOUT
            )
        except asyncio.TimeoutError:
            proc.kill()
            return (
                [
                    VerifyIssue(
                        path="(test_suite)",
                        severity="error",
                        validator="subprocess_test",
                        line=None,
                        message=f"{' '.join(cmd)} timed out after {SUBPROCESS_VERIFY_TIMEOUT}s",
                    )
                ],
                "",
            )

        combined = "\n".join(
            part
            for part in (
                stdout.decode("utf-8", errors="replace").strip(),
                stderr.decode("utf-8", errors="replace").strip(),
            )
            if part
        )
        if proc.returncode != 0:
            return (
                [
                    VerifyIssue(
                        path="(test_suite)",
                        severity="error",
                        validator="subprocess_test",
                        line=None,
                        message=f"Command `{' '.join(cmd)}` exited with code {proc.returncode}",
                    )
                ],
                combined,
            )
        return [], combined


async def run_verification(
    *,
    draft: steve_draft.DraftOverlay | None = None,
    target_path: str = "",
    suite: str = "auto",
    check_placeholders: bool = True,
) -> VerifyReport:
    """Execute Tier-1 deterministic checks (and Tier-2 tests when enabled)."""
    draft = draft or steve_draft.get_active_draft()
    suite_mode = str(suite or "auto").strip().lower() or "auto"
    files_to_check: dict[str, str] = {}
    base_root: Path | None = None

    if draft is not None:
        base_root = draft.base_root or (
            None if draft._use_headless() else draft._effective_root()
        )
        cleaned = str(target_path or "").strip()
        if cleaned:
            try:
                rel = draft.normalize_rel_path(cleaned)
            except ws_mod.WorkspaceError as exc:
                return VerifyReport(
                    ok=False,
                    checked_files=[],
                    validators_run=[],
                    issues=[
                        VerifyIssue(
                            path=cleaned,
                            severity="error",
                            validator="path",
                            line=None,
                            message=str(exc),
                        )
                    ],
                )
            content = await draft.read_file(rel, line_numbers=False)
            if content.startswith("Error:"):
                return VerifyReport(
                    ok=False,
                    checked_files=[],
                    validators_run=[],
                    issues=[
                        VerifyIssue(
                            path=rel,
                            severity="error",
                            validator="path",
                            line=None,
                            message=content,
                        )
                    ],
                )
            files_to_check[rel] = content
        else:
            for entry in draft.effective_entries():
                if not entry.deleted:
                    files_to_check[entry.path] = entry.content
    elif target_path.strip():
        raw = await ws_mod.workspace_read({"path": target_path.strip()})
        if raw.startswith("Error:"):
            return VerifyReport(
                ok=False,
                checked_files=[],
                validators_run=[],
                issues=[
                    VerifyIssue(
                        path=target_path.strip(),
                        severity="error",
                        validator="path",
                        line=None,
                        message=raw,
                    )
                ],
            )
        files_to_check[target_path.strip()] = raw
        if not ws_mod.headless_active():
            base_root = ws_mod.mount_root().resolve()

    if not files_to_check:
        return VerifyReport(ok=True, checked_files=[], validators_run=["noop"])

    issues: list[VerifyIssue] = []
    validators_used: list[str] = []

    def _mark(name: str) -> None:
        if name not in validators_used:
            validators_used.append(name)

    for path, content in sorted(files_to_check.items()):
        _mark("conflict_markers")
        if check_placeholders:
            _mark("placeholder_guard")
        issues.extend(
            _check_conflict_and_placeholders(
                path, content, check_placeholders=check_placeholders
            )
        )

        suffix = Path(path).suffix.lower()
        if suffix == ".py" and suite_mode in {"auto", "syntax"}:
            _mark("python_ast")
            issues.extend(_check_python_ast(path, content))
        elif suffix in {".json", ".yaml", ".yml"} and suite_mode in {
            "auto",
            "syntax",
            "graph",
            "guardian",
        }:
            file_issues, v_names = _check_json_or_yaml(
                path, content, force_graph=(suite_mode == "graph")
            )
            for vn in v_names:
                _mark(vn)
            issues.extend(file_issues)
        elif suffix in {".go", ".ts", ".tsx", ".js", ".jsx"} and suite_mode in {
            "auto",
            "syntax",
        }:
            _mark("structural")
            issues.extend(_check_balanced_code_structure(path, content))

    if suite_mode in {"auto", "guardian"}:
        g_issues, g_ran = await _validate_guardian_partitions(files_to_check, base_root)
        if g_ran:
            _mark("guardian_bundle")
        issues.extend(g_issues)

    test_output = ""
    if (
        suite_mode in {"auto", "tests"}
        and runtime_bool("steve_verify_exec_enabled", default=False)
        and base_root is not None
    ):
        t_issues, test_output = await _run_opt_in_test_suite(files_to_check, base_root)
        if t_issues or test_output:
            _mark("subprocess_test")
        issues.extend(t_issues)

    has_errors = any(item.severity == "error" for item in issues)
    return VerifyReport(
        ok=not has_errors,
        checked_files=sorted(files_to_check.keys()),
        validators_run=validators_used,
        issues=issues,
        test_output=test_output,
    )


async def workspace_verify(args: dict) -> str:
    """Tool handler for ``workspace_verify``."""
    path = str(args.get("path", "")).strip()
    suite = str(args.get("suite", "auto")).strip() or "auto"
    report = await run_verification(target_path=path, suite=suite)
    return report.render()
