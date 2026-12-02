import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import steve_draft  # noqa: E402
from app.agent import steve_verify  # noqa: E402
from app.agent import workspace  # noqa: E402
from app.agent.tools import execute_tool  # noqa: E402


class DraftOverlayAndToolsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base_root = Path(self.tmp.name)
        (self.base_root / "pkg").mkdir(parents=True, exist_ok=True)
        (self.base_root / "pkg" / "math_util.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a - b\n"
            "\n"
            "def mul(a: int, b: int) -> int:\n"
            "    return a * b\n",
            encoding="utf-8",
        )
        (self.base_root / "pkg" / "win.txt").write_bytes(
            b"first line\r\nsecond line\r\nthird line\r\n"
        )
        self.mount_patch = patch.object(
            workspace, "mount_root", return_value=self.base_root
        )
        self.fuse_patch = patch.object(
            workspace, "fuse_mount_active", return_value=True
        )
        self.mount_patch.start()
        self.fuse_patch.start()

    async def asyncTearDown(self):
        self.fuse_patch.stop()
        self.mount_patch.stop()
        steve_draft.discard_session_draft("test-sess")
        self.tmp.cleanup()

    async def test_path_traversal_rejected(self):
        draft = steve_draft.DraftOverlay(session_id="test-sess", base_root=self.base_root)
        with self.assertRaises((ValueError, workspace.WorkspaceError)):
            draft.normalize_rel_path("../../etc/passwd")
        with self.assertRaises((ValueError, workspace.WorkspaceError)):
            draft.normalize_rel_path("/etc/shadow")

    async def test_direct_write_and_edit_blocked_without_confirm_outside_draft(self):
        write_res = await execute_tool(
            "workspace_write",
            {"path": "pkg/new.py", "content": "x = 1\n"},
        )
        self.assertIn("mutates system state", write_res)
        self.assertFalse((self.base_root / "pkg" / "new.py").exists())

        edit_res = await execute_tool(
            "workspace_edit",
            {"path": "pkg/math_util.py", "old_str": "a - b", "new_str": "a + b"},
        )
        self.assertIn("mutates system state", edit_res)
        self.assertIn(
            "a - b", (self.base_root / "pkg" / "math_util.py").read_text(encoding="utf-8")
        )

    async def test_ranged_line_numbered_read_and_surgical_edit_in_draft(self):
        draft = steve_draft.get_or_create_session_draft(
            "test-sess", base_root=self.base_root
        )
        with steve_draft.bind_draft(draft):
            numbered = await execute_tool(
                "workspace_read",
                {
                    "path": "pkg/math_util.py",
                    "start_line": 1,
                    "end_line": 3,
                    "line_numbers": True,
                },
            )
            self.assertIn("   1 | def add(a: int, b: int) -> int:", numbered)
            self.assertIn("   2 |     return a - b", numbered)
            self.assertNotIn("def mul", numbered)

            # Surgical edit stages into overlay without touching disk
            edit_ok = await execute_tool(
                "workspace_edit",
                {
                    "path": "pkg/math_util.py",
                    "old_str": "    return a - b",
                    "new_str": "    return a + b",
                },
            )
            self.assertIn("staged in draft", edit_ok)
            self.assertIn(
                "return a - b",
                (self.base_root / "pkg" / "math_util.py").read_text(encoding="utf-8"),
            )

            # Subsequent read reflects staged draft
            reread = await execute_tool("workspace_read", {"path": "pkg/math_util.py"})
            self.assertIn("return a + b", reread)

            # Missing target produces actionable hint
            miss = await execute_tool(
                "workspace_edit",
                {
                    "path": "pkg/math_util.py",
                    "old_str": "    return a - b",
                    "new_str": "    return 0",
                },
            )
            self.assertIn("Error:", miss)
            self.assertIn("not found", miss.lower())

            # Multi-match rejected unless replace_all=True
            multi = await execute_tool(
                "workspace_edit",
                {
                    "path": "pkg/math_util.py",
                    "old_str": "int",
                    "new_str": "float",
                },
            )
            self.assertIn("Error:", multi)
            self.assertIn("replace_all", multi)

            multi_ok = await execute_tool(
                "workspace_edit",
                {
                    "path": "pkg/math_util.py",
                    "old_str": "int",
                    "new_str": "float",
                    "replace_all": True,
                },
            )
            self.assertIn("staged in draft", multi_ok)

            # Unified diff shows staged modifications
            diff_out = await execute_tool("workspace_diff", {})
            self.assertIn("--- a/pkg/math_util.py", diff_out)
            self.assertIn("+++ b/pkg/math_util.py", diff_out)
            self.assertIn("+    return a + b", diff_out)

    async def test_crlf_preservation_and_apply_to_workspace(self):
        draft = steve_draft.DraftOverlay(session_id="test-sess", base_root=self.base_root)
        res = await draft.edit_file("pkg/win.txt", "second line", "updated second line")
        self.assertIn("staged in draft", res)
        staged = draft.entries["pkg/win.txt"].content
        self.assertIn("\r\n", staged)
        self.assertIn("updated second line\r\n", staged)

        written = await draft.apply_to_workspace()
        self.assertIn("pkg/win.txt", written)
        raw = (self.base_root / "pkg" / "win.txt").read_bytes()
        self.assertIn(b"updated second line\r\n", raw)

    async def test_workspace_grep_shadows_base_files_with_staged_overlay(self):
        draft = steve_draft.get_or_create_session_draft(
            "test-sess", base_root=self.base_root
        )
        with steve_draft.bind_draft(draft):
            await execute_tool(
                "workspace_edit",
                {
                    "path": "pkg/math_util.py",
                    "old_str": "return a - b",
                    "new_str": "return a + b  # FIXED_MARKER",
                },
            )
            await execute_tool(
                "workspace_write",
                {"path": "pkg/extra.py", "content": "MAGIC_TOKEN = 42\n"},
            )
            found_fixed = await execute_tool(
                "workspace_grep", {"query": "FIXED_MARKER"}
            )
            self.assertIn("pkg/math_util.py:2:", found_fixed)

            old_shadowed = await execute_tool(
                "workspace_grep", {"query": "return a - b"}
            )
            self.assertIn("No matches", old_shadowed)

            found_new = await execute_tool("workspace_grep", {"query": "MAGIC_TOKEN"})
            self.assertIn("pkg/extra.py:1:", found_new)

    async def test_workspace_verify_catches_syntax_placeholders_conflicts_and_schemas(self):
        draft = steve_draft.get_or_create_session_draft(
            "test-sess", base_root=self.base_root
        )
        with steve_draft.bind_draft(draft):
            # 1. Python syntax error + lazy placeholder elision
            await execute_tool(
                "workspace_write",
                {
                    "path": "pkg/broken.py",
                    "content": "def f(x):\n    # ... existing code ...\n    return (\n",
                },
            )
            # 2. Merge conflict marker
            await execute_tool(
                "workspace_write",
                {
                    "path": "pkg/conflict.yaml",
                    "content": "<<<<<<< HEAD\na: 1\n=======\na: 2\n>>>>>>> branch\n",
                },
            )
            # 3. Unbalanced Go braces
            await execute_tool(
                "workspace_write",
                {
                    "path": "pkg/handler.go",
                    "content": "package pkg\nfunc Handle() {\n\tif true {\n}\n",
                },
            )
            # 4. Invalid Doctor Dashboard v1 (empty partitions + overlapping gridPos)
            await execute_tool(
                "workspace_write",
                {
                    "path": "dashboards/bad_dashboard.json",
                    "content": (
                        '{"kind": "Dashboard", "schemaVersion": "v1", "id": "d1", '
                        '"title": "Bad", "partitions": [], "panels": []}'
                    ),
                },
            )

            verify_out = await execute_tool("workspace_verify", {})
            self.assertIn("Verification: FAIL", verify_out)
            self.assertIn("pkg/broken.py", verify_out)
            self.assertIn("placeholder", verify_out.lower())
            self.assertIn("pkg/conflict.yaml", verify_out)
            self.assertIn("pkg/handler.go", verify_out)
            self.assertIn("dashboards/bad_dashboard.json", verify_out)

            # Fix the dashboard and validate via doctor_graph_validate against staged draft!
            valid_dash = (
                '{"version": "doctor.dashboard/v1", "id": "d1", '
                '"title": "Healthy MonoFS", "tenant": "default", '
                '"partitions": ["monofs"], "layout": []}'
            )
            await execute_tool(
                "workspace_write",
                {"path": "dashboards/good_dashboard.json", "content": valid_dash},
            )
            doc_val = await execute_tool(
                "doctor_graph_validate", {"path": "dashboards/good_dashboard.json"}
            )
            self.assertIn("OK (dashboard)", doc_val)

    async def test_workspace_verify_opt_in_subprocess_unittest(self):
        tests_dir = self.base_root / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_math.py").write_text(
            "import unittest\n"
            "from pkg.math_util import add\n\n"
            "class MathTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        draft = steve_draft.DraftOverlay(session_id="test-sess", base_root=self.base_root)
        await draft.edit_file("pkg/math_util.py", "return a - b", "return a + b")

        with patch("app.agent.steve_verify.runtime_bool", return_value=True):
            report = await steve_verify.run_verification(draft=draft, suite="tests")
        self.assertTrue(report.ok, report.render())
        self.assertIn("subprocess_test", report.validators_run)


if __name__ == "__main__":
    unittest.main()
