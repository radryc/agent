import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import steve_draft  # noqa: E402
from app.agent import steve_verify  # noqa: E402
from app.agent import workspace  # noqa: E402


class ReportAndIssuesTest(unittest.TestCase):
    def test_issue_format_and_report_render(self):
        issue = steve_verify.VerifyIssue(
            path="a.py", severity="error", validator="python_ast", line=2, message="bad"
        )
        self.assertIn("a.py:2", issue.format())
        self.assertIn("ERROR", issue.format())
        no_line = steve_verify.VerifyIssue(
            path="a.py", severity="warning", validator="x", line=None, message="m"
        )
        self.assertNotIn(":None", no_line.format())

        report = steve_verify.VerifyReport(
            ok=False,
            checked_files=["a.py"],
            validators_run=["conflict_markers"],
            issues=[issue] + [
                steve_verify.VerifyIssue(
                    path="b.py", severity="warning", validator="w", line=None, message=f"m{i}"
                )
                for i in range(30)
            ],
            test_output="test ran",
        )
        rendered = report.render()
        self.assertIn("FAIL (1 error(s))", rendered)
        self.assertIn("additional issue(s)", rendered)
        self.assertIn("Test runner output", rendered)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(len(report.warnings), 30)

        ok_report = steve_verify.VerifyReport(
            ok=True, checked_files=[], validators_run=[]
        )
        self.assertIn("(none)", ok_report.render())

    def test_conflict_and_placeholder_detection(self):
        content = (
            "<<<<<<< HEAD\n"
            "=======\n"
            ">>>>>>> branch\n"
            "# ... existing code ...\n"
            "// rest of file unchanged\n"
            "/* keep existing */\n"
            "... existing code ...\n"
            "clean line\n"
        )
        issues = steve_verify._check_conflict_and_placeholders("a.py", content)
        validators = {i.validator for i in issues}
        self.assertIn("conflict_markers", validators)
        self.assertIn("placeholder_guard", validators)
        self.assertEqual(len([i for i in issues if i.validator == "conflict_markers"]), 3)
        no_placeholders = steve_verify._check_conflict_and_placeholders(
            "a.py", content, check_placeholders=False
        )
        self.assertTrue(all(i.validator == "conflict_markers" for i in no_placeholders))

    def test_python_ast(self):
        self.assertEqual(steve_verify._check_python_ast("a.py", "x = 1\n"), [])
        issues = steve_verify._check_python_ast("a.py", "def f(:\n")
        self.assertEqual(issues[0].validator, "python_ast")
        self.assertIsNotNone(issues[0].line)


class JsonYamlTest(unittest.TestCase):
    def test_looks_like_doctor_graph(self):
        self.assertTrue(
            steve_verify._looks_like_doctor_graph(
                "x.json", {"version": "doctor.dashboard/v1"}
            )
        )
        self.assertTrue(
            steve_verify._looks_like_doctor_graph(
                "x.json", {"version": "doctor.dashboard.bundle/v1"}
            )
        )
        self.assertTrue(
            steve_verify._looks_like_doctor_graph("x.json", {"savedGraphs": []})
        )
        self.assertTrue(
            steve_verify._looks_like_doctor_graph(
                "x.json", {"version": 1, "graphs": []}
            )
        )
        self.assertTrue(steve_verify._looks_like_doctor_graph("my_dashboard.json", {}))
        self.assertFalse(steve_verify._looks_like_doctor_graph("x.json", {}))

    def test_json_and_yaml_errors(self):
        issues, validators = steve_verify._check_json_or_yaml(
            "a.json", "{bad"
        )
        self.assertEqual(issues[0].validator, "json_yaml")
        self.assertIn("JSON syntax error", issues[0].message)
        self.assertEqual(validators, ["json_yaml"])

        with patch.object(steve_verify, "yaml") as fake_yaml:
            fake_yaml.safe_load.side_effect = RuntimeError("yaml boom")
            issues, _ = steve_verify._check_json_or_yaml("a.yaml", "x")
            self.assertIn("YAML parse error", issues[0].message)
            self.assertIsNone(issues[0].line)

    def test_json_graph_validation_errors_and_warnings(self):
        valid = '{"version": "doctor.dashboard/v1", "id": "d", "title": "t", "tenant": "default", "partitions": ["p"], "layout": []}'
        issues, validators = steve_verify._check_json_or_yaml("dash.json", valid)
        self.assertFalse([i for i in issues if i.severity == "error"])
        self.assertIn("doctor_graph", validators)

        invalid = '{"version": "doctor.dashboard/v1", "id": "d", "title": "t", "tenant": "default", "partitions": [], "layout": []}'
        issues, _ = steve_verify._check_json_or_yaml("dash.json", invalid, force_graph=True)
        self.assertTrue(any(i.validator == "doctor_graph" for i in issues))

    def test_yaml_without_pyyaml_uses_graph_validation(self):
        with patch.object(steve_verify, "yaml", None), patch.object(
            steve_verify.graph_validation, "parse_text", return_value={"a": 1}
        ) as parse:
            issues, _ = steve_verify._check_json_or_yaml("a.yaml", "a: 1")
        self.assertEqual(issues, [])
        parse.assert_called_once()


class StructuralTest(unittest.TestCase):
    def test_go_missing_package(self):
        issues = steve_verify._check_balanced_code_structure(
            "a.go", "func Main() {}\n"
        )
        self.assertIn("package", issues[0].message)

    def test_unterminated_block_comment(self):
        issues = steve_verify._check_balanced_code_structure(
            "a.go", "package p\n/* comment\n"
        )
        self.assertIn("Unterminated", issues[0].message)

    def test_unterminated_backtick(self):
        issues = steve_verify._check_balanced_code_structure(
            "a.ts", "const x = `abc\n"
        )
        self.assertIn("Unterminated backtick", issues[0].message)

    def test_backtick_with_escapes_in_ts(self):
        code = "const x = `a\\`b`;\nconst y = 1;\n"
        self.assertEqual(steve_verify._check_balanced_code_structure("a.ts", code), [])

    def test_unmatched_and_unclosed_delimiters(self):
        issues = steve_verify._check_balanced_code_structure(
            "a.ts", "function f() { return 1; )\n"
        )
        self.assertIn("Unmatched closing", issues[0].message)
        issues = steve_verify._check_balanced_code_structure(
            "a.ts", "function f() { return 1;\n"
        )
        self.assertIn("Unclosed", issues[0].message)

    def test_strings_and_comments_ignored(self):
        code = (
            "// } unclosed in comment\n"
            "const s = \"}}{{ not counted\";\n"
            "const t = 'x';\n"
            "const ok = {a: [1, 2]};\n"
        )
        self.assertEqual(steve_verify._check_balanced_code_structure("a.ts", code), [])
        go = 'package p\n// }\nvar s = "}{"\nfunc f() {}\n'
        self.assertEqual(steve_verify._check_balanced_code_structure("a.go", go), [])

    def test_go_single_quoted_rune(self):
        go = "package p\nvar r = '}'\nfunc f() {}\n"
        self.assertEqual(steve_verify._check_balanced_code_structure("a.go", go), [])


class GuardianValidationTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_partition_paths(self):
        self.assertEqual(
            await steve_verify._validate_guardian_partitions({"a.py": "x"}, None),
            ([], False),
        )

    async def test_partition_yaml_missing_name_and_no_guardianctl(self):
        files = {"stratatools/partitions/p/partition.yaml": "intents: []\n"}
        with patch.object(steve_verify.shutil, "which", return_value=None), patch.object(
            steve_verify.os, "getenv", return_value=""
        ):
            issues, ran = await steve_verify._validate_guardian_partitions(files, None)
        self.assertTrue(ran)
        self.assertTrue(any("non-empty `name`" in i.message for i in issues))

    async def test_guardianctl_success_with_base_root(self):
        class Proc:
            returncode = 0

            async def communicate(self):
                return (b"ok", b"")

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            part = root / "stratatools" / "partitions" / "p"
            part.mkdir(parents=True)
            (part / "partition.yaml").write_text("name: p\n")
            files = {
                "stratatools/partitions/p/partition.yaml": "name: p\n",
                "stratatools/partitions/p/intents/i/intent.yaml": "name: i\n",
                "stratatools/partitions/p/notyaml.txt": "x",
            }
            gctl = root / "guardianctl"
            gctl.write_text("#!/bin/sh\n")
            with patch.object(
                steve_verify.shutil, "which", return_value=str(gctl)
            ), patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=Proc()),
            ) as spawn:
                issues, ran = await steve_verify._validate_guardian_partitions(files, root)
        self.assertTrue(ran)
        self.assertEqual(issues, [])
        spawn.assert_awaited_once()

    async def test_guardianctl_failure_and_timeout(self):
        class FailProc:
            returncode = 2

            async def communicate(self):
                return (b"", b"invalid bundle")

            def kill(self):
                pass

        files = {"partitions/p/partition.yaml": "name: p\n"}
        with tempfile.TemporaryDirectory() as tmp:
            gctl = Path(tmp) / "guardianctl"
            gctl.write_text("#!/bin/sh\n")
            with patch.object(
                steve_verify.shutil, "which", return_value=str(gctl)
            ), patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=FailProc()),
            ):
                issues, ran = await steve_verify._validate_guardian_partitions(files, None)
        self.assertTrue(ran)
        self.assertIn("guardianctl validate-local failed", issues[0].message)

        class TimeoutProc:
            returncode = 0

            async def communicate(self):
                raise asyncio.TimeoutError()

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            gctl = Path(tmp) / "guardianctl"
            gctl.write_text("#!/bin/sh\n")
            with patch.object(
                steve_verify.shutil, "which", return_value=str(gctl)
            ), patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=TimeoutProc()),
            ):
                issues, ran = await steve_verify._validate_guardian_partitions(files, None)
        self.assertTrue(ran)
        self.assertEqual(issues, [])


class OptInTestSuiteTest(unittest.IsolatedAsyncioTestCase):
    def _make_root(self, tmp):
        root = Path(tmp)
        (root / "tests").mkdir()
        (root / "tests" / "test_x.py").write_text("import unittest\n", encoding="utf-8")
        return root

    async def test_not_a_dir_and_no_runner(self):
        self.assertEqual(
            await steve_verify._run_opt_in_test_suite({}, Path("/does/not/exist")),
            ([], ""),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            issues, output = await steve_verify._run_opt_in_test_suite(
                {"a.md": "x"}, root
            )
            self.assertEqual((issues, output), ([], ""))

    async def test_python_runner_success_and_failure(self):
        class Proc:
            def __init__(self, code, out, err):
                self.returncode = code
                self._out = out
                self._err = err

            async def communicate(self):
                return (self._out, self._err)

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_root(tmp)
            with patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=Proc(0, b"tests ok", b"")),
            ) as spawn:
                issues, output = await steve_verify._run_opt_in_test_suite(
                    {"pkg/a.py": "x = 1\n"}, root
                )
            self.assertEqual(issues, [])
            self.assertIn("tests ok", output)
            args = spawn.await_args.args
            self.assertEqual(args[1:4], ("-m", "unittest", "discover"))

            with patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=Proc(2, b"", b"failed hard")),
            ):
                issues, output = await steve_verify._run_opt_in_test_suite(
                    {"pkg/a.py": "x = 1\n"}, root
                )
            self.assertIn("exited with code 2", issues[0].message)
            self.assertIn("failed hard", output)

    async def test_timeout(self):
        class Proc:
            returncode = 0

            async def communicate(self):
                raise asyncio.TimeoutError()

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_root(tmp)
            with patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=Proc()),
            ):
                issues, output = await steve_verify._run_opt_in_test_suite(
                    {"pkg/a.py": "x = 1\n"}, root
                )
        self.assertIn("timed out", issues[0].message)
        self.assertEqual(output, "")

    async def test_go_and_ts_runner_selection(self):
        class Proc:
            returncode = 0

            async def communicate(self):
                return (b"", b"")

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            (root / "go.mod").write_text("module x\n")
            (root / "tsconfig.json").write_text("{}")
            with patch.object(
                steve_verify.asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=Proc()),
            ) as spawn, patch.object(steve_verify.shutil, "which", return_value="/bin/x"):
                await steve_verify._run_opt_in_test_suite({"main.go": "package x"}, root)
                self.assertEqual(spawn.await_args.args[0], "go")
                await steve_verify._run_opt_in_test_suite({"app.ts": "x"}, root)
                self.assertEqual(spawn.await_args.args[0], "npx")

    def test_sanitized_env(self):
        with patch.dict(
            "os.environ",
            {"API_KEY": "secret", "PLAIN": "ok", "CLIENT_SECRET": "x"},
            clear=True,
        ):
            env = steve_verify._sanitized_env()
        self.assertEqual(env, {"PLAIN": "ok"})


class RunVerificationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_no_draft_no_target_is_noop(self):
        report = await steve_verify.run_verification()
        self.assertTrue(report.ok)
        self.assertEqual(report.validators_run, ["noop"])

    async def test_draft_target_errors(self):
        draft = steve_draft.DraftOverlay("v", base_root=self.root)
        report = await steve_verify.run_verification(draft=draft, target_path="../x")
        self.assertFalse(report.ok)
        self.assertEqual(report.issues[0].validator, "path")

        report = await steve_verify.run_verification(draft=draft, target_path="missing.py")
        self.assertFalse(report.ok)
        self.assertIn("is not a file", report.issues[0].message)

    async def test_draft_entries_and_suites(self):
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        draft = steve_draft.DraftOverlay("v", base_root=self.root)
        await draft.write_file("a.py", "x = 2\n")
        await draft.write_file("dash.json", '{"version": "doctor.dashboard/v1"}')
        await draft.write_file("gone.py", "x")
        draft.entries["gone.py"].deleted = True

        report = await steve_verify.run_verification(draft=draft)
        self.assertIn("a.py", report.checked_files)
        self.assertNotIn("gone.py", report.checked_files)

        graph_report = await steve_verify.run_verification(draft=draft, suite="graph")
        self.assertTrue(any(v in graph_report.validators_run for v in ("doctor_graph", "json_yaml")))

        syntax_report = await steve_verify.run_verification(draft=draft, suite="syntax")
        self.assertIn("python_ast", syntax_report.validators_run)

    async def test_draft_failing_checks(self):
        draft = steve_draft.DraftOverlay("v", base_root=self.root)
        await draft.write_file("bad.py", "def f(:\n")
        report = await steve_verify.run_verification(draft=draft)
        self.assertFalse(report.ok)
        self.assertTrue(report.errors)

    async def test_non_draft_workspace_read_error_and_success(self):
        with patch.object(
            workspace, "workspace_read", AsyncMock(return_value="Error: missing")
        ):
            report = await steve_verify.run_verification(target_path="a.py")
        self.assertFalse(report.ok)
        self.assertEqual(report.issues[0].validator, "path")

        with patch.object(
            workspace, "workspace_read", AsyncMock(return_value="x = 1\n")
        ), patch.object(workspace, "headless_active", return_value=True):
            report2 = await steve_verify.run_verification(target_path="a.py")
        self.assertTrue(report2.ok)
        self.assertEqual(report2.checked_files, ["a.py"])

    async def test_target_path_on_draft(self):
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        draft = steve_draft.DraftOverlay("v", base_root=self.root)
        report = await steve_verify.run_verification(draft=draft, target_path="a.py")
        self.assertTrue(report.ok)
        self.assertEqual(report.checked_files, ["a.py"])

    async def test_guardian_and_tests_suites(self):
        draft = steve_draft.DraftOverlay("v", base_root=self.root)
        await draft.write_file(
            "partitions/p/partition.yaml", "name: p\n"
        )
        with patch.object(
            steve_verify, "_validate_guardian_partitions",
            AsyncMock(return_value=([], True)),
        ) as validate:
            report = await steve_verify.run_verification(draft=draft, suite="guardian")
        self.assertIn("guardian_bundle", report.validators_run)
        validate.assert_awaited_once()

        with patch.object(
            steve_verify, "runtime_bool", return_value=True
        ), patch.object(
            steve_verify,
            "_run_opt_in_test_suite",
            AsyncMock(return_value=([], "out")),
        ):
            report = await steve_verify.run_verification(draft=draft, suite="tests")
        self.assertIn("subprocess_test", report.validators_run)

    async def test_workspace_verify_handler(self):
        with patch.object(
            steve_verify,
            "run_verification",
            AsyncMock(
                return_value=steve_verify.VerifyReport(
                    ok=True, checked_files=[], validators_run=[]
                )
            ),
        ):
            out = await steve_verify.workspace_verify({"path": "a.py", "suite": "syntax"})
        self.assertIn("Verification: PASS", out)


if __name__ == "__main__":
    unittest.main()
