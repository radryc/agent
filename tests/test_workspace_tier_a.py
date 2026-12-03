"""Tier A coverage for app.agent.workspace."""

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import workspace as W  # noqa: E402
from app.agent import steve_draft  # noqa: E402


class HelpersTest(unittest.TestCase):
    def test_overlay_dir_env_fallbacks(self):
        with patch.object(W, "get_runtime", return_value=""), patch.dict(
            "os.environ", {"MONOFS_OVERLAY_DIR": "/env/overlay"}, clear=True
        ):
            self.assertEqual(W.overlay_dir(), Path("/env/overlay"))
        with patch.object(W, "get_runtime", return_value=""), patch.dict(
            "os.environ", {"MONOFS_OVERLAY": "/legacy"}, clear=True
        ):
            self.assertEqual(W.overlay_dir(), Path("/legacy"))
        with patch.object(W, "get_runtime", return_value=""), patch.dict(
            "os.environ", {}, clear=True
        ):
            self.assertEqual(W.overlay_dir(), Path(W.DEFAULT_OVERLAY))
        with patch.object(W, "get_runtime", return_value="~/overlay"):
            self.assertEqual(W.overlay_dir(), Path("~/overlay").expanduser())

    def test_router_and_socket(self):
        with patch.object(W, "get_runtime", return_value=" router:1 "):
            self.assertEqual(W.router_addr(), "router:1")
        with patch.object(W, "get_runtime", return_value=None):
            self.assertEqual(W.router_addr(), "")

    def test_fuse_mount_active_oserror(self):
        with patch.object(W.os.path, "ismount", side_effect=OSError("nope")):
            self.assertFalse(W.fuse_mount_active())
        with patch.object(W.os.path, "ismount", return_value=True):
            self.assertTrue(W.fuse_mount_active())

    def test_mount_and_headless_combinations(self):
        with patch.object(W, "fuse_mount_active", return_value=True), patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: False)
        ):
            self.assertTrue(W.mount_active())
            self.assertFalse(W.headless_active())
        with patch.object(W, "fuse_mount_active", return_value=False), patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ):
            self.assertTrue(W.mount_active())
            self.assertTrue(W.headless_active())

    def test_workspace_snapshot(self):
        with patch.object(W, "mount_root", return_value=Path("/m")), patch.object(
            W, "overlay_dir", return_value=Path("/o")
        ), patch.object(W, "router_addr", return_value="r"), patch.object(
            W, "mount_active", return_value=True
        ), patch.object(
            W, "headless_active", return_value=False
        ), patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ):
            snap = W.workspace_snapshot()
        self.assertEqual(snap["mount"], "/m")
        self.assertEqual(snap["overlay"], "/o")
        self.assertEqual(snap["router"], "r")
        self.assertTrue(snap["writable"])

    def test_confirmed_variants(self):
        self.assertTrue(W._is_confirmed({"confirm": True}))
        self.assertFalse(W._is_confirmed({"confirm": False}))
        for value in ("1", "true", "yes", "y", "on", "confirm", "approved"):
            self.assertTrue(W._is_confirmed({"confirm": value}))
        self.assertFalse(W._is_confirmed({}))

    def test_truncate(self):
        self.assertEqual(W._truncate("abc", 5), "abc")
        self.assertIn("truncated", W._truncate("abcdef", 3))

    def test_optional_int_and_bool(self):
        self.assertIsNone(W._to_optional_int(None))
        self.assertIsNone(W._to_optional_int(""))
        self.assertIsNone(W._to_optional_int("x"))
        self.assertEqual(W._to_optional_int("7"), 7)
        self.assertTrue(W._to_bool_flag(True))
        self.assertTrue(W._to_bool_flag(None, default=True))
        self.assertFalse(W._to_bool_flag(None))
        self.assertTrue(W._to_bool_flag("YES"))
        self.assertFalse(W._to_bool_flag("no"))
        self.assertTrue(W._to_bool_flag("on"))
        self.assertTrue(W._to_bool_flag("y"))
        self.assertTrue(W._to_bool_flag("1"))

    def test_format_ranged_text(self):
        text = "a\nb\nc\nd"
        self.assertEqual(
            W._format_ranged_text("f", text, start_line=None, end_line=None, line_numbers=False),
            text,
        )
        self.assertEqual(
            W._format_ranged_text("f", "", start_line=None, end_line=None, line_numbers=True),
            "[f · empty file]",
        )
        self.assertEqual(
            W._format_ranged_text("f", "", start_line=None, end_line=None, line_numbers=False),
            "",
        )
        out = W._format_ranged_text("f", text, start_line=2, end_line=3, line_numbers=True)
        self.assertIn("lines 2-3 of 4", out)
        self.assertIn("   2 | b", out)
        many = "\n".join(str(i) for i in range(700))
        out = W._format_ranged_text("f", many, start_line=1, end_line=None, line_numbers=False)
        self.assertIn("more lines", out)
        out = W._format_ranged_text("f", text, start_line=9, end_line=None, line_numbers=False)
        self.assertIn("exceeds file length", out)
        out = W._format_ranged_text("f", text, start_line=1, end_line=100, line_numbers=False)
        self.assertIn("lines 1-4", out)


class WorkspaceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.root_patch = patch.object(W, "mount_root", return_value=self.root)
        self.fuse_patch = patch.object(W, "fuse_mount_active", return_value=False)
        self.root_patch.start()
        self.fuse_patch.start()

    async def asyncTearDown(self):
        self.fuse_patch.stop()
        self.root_patch.stop()
        self.tmp.cleanup()

    async def test_resolve_path_escape_and_absolute(self):
        inside = self.root / "a.txt"
        self.assertEqual(W._resolve_path(str(inside)), inside)
        self.assertEqual(W._resolve_path(""), self.root)
        with self.assertRaises(W.WorkspaceError):
            W._resolve_path("../outside")

    async def test_relative_fallback(self):
        self.assertEqual(W._relative(self.root / "a"), "a")
        self.assertEqual(W._relative(Path("/outside/x")), "/outside/x")

    async def test_read_variants(self):
        self.assertEqual(await W.workspace_read({}), "Error: path is required")
        self.assertIn("is not a file", await W.workspace_read({"path": "missing"}))

        target = self.root / "lines.txt"
        target.write_text("one\ntwo\nthree\n", encoding="utf-8")
        out = await W.workspace_read(
            {"path": "lines.txt", "start_line": 2, "line_numbers": "yes"}
        )
        self.assertIn("2 | two", out)
        out = await W.workspace_read({"path": "lines.txt", "start_line": "x"})
        self.assertIn("one", out)

        big = self.root / "big.txt"
        big.write_text("a" * 5000, encoding="utf-8")
        out = await W.workspace_read({"path": "big.txt", "max_bytes": 1024})
        self.assertIn("truncated at 1024 bytes", out)

        binary = self.root / "bin"
        binary.write_bytes(b"\xff\xfe\x00")
        self.assertIn("binary", await W.workspace_read({"path": "bin"}))

    async def test_read_headless_branches(self):
        with patch.object(W, "headless_active", return_value=True), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(
                side_effect=[
                    {"stat": {"is_dir": True, "size": 0}},
                ]
            ),
        ):
            out = await W.workspace_read({"path": "dir"})
        self.assertIn("is a directory", out)

        content = base64.b64encode(b"hello\nworld").decode()
        with patch.object(W, "headless_active", return_value=True), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(
                side_effect=[
                    {"stat": {"is_dir": False, "size": 12}},
                    {"content": content},
                ]
            ),
        ):
            out = await W.workspace_read({"path": "f"})
        self.assertIn("hello", out)
        self.assertIn("truncated at", out)

        binary = base64.b64encode(b"\xff\xfe").decode()
        with patch.object(W, "headless_active", return_value=True), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(
                side_effect=[
                    {"stat": {"is_dir": False, "size": 2}},
                    {"content": binary},
                ]
            ),
        ):
            out = await W.workspace_read({"path": "f"})
        self.assertIn("binary", out)

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(side_effect=W.WorkspaceError("no sock"))
        ):
            out = await W.workspace_read({"path": "f"})
        self.assertIn("Error: no sock", out)

    async def test_read_uses_active_draft(self):
        draft = MagicMock()
        draft.read_file = AsyncMock(return_value="draft content")
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            out = await W.workspace_read({"path": "f"})
        self.assertEqual(out, "draft content")
        draft.read_file.assert_awaited_once()

    async def test_write_variants(self):
        self.assertEqual(await W.workspace_write({}), "Error: path is required")
        self.assertEqual(
            await W.workspace_write({"path": "a"}), "Error: content is required"
        )
        out = await W.workspace_write({"path": "a.txt", "content": 123})
        self.assertIn("Wrote 3 bytes", out)
        out = await W.workspace_write({"path": "a.txt", "content": "again"})
        self.assertIn("updated", out)

        out = await W.workspace_write(
            {"path": "missing/b.txt", "content": "x", "create_dirs": "false"}
        )
        self.assertIn("parent directory", out)

        self.root.joinpath("dir").mkdir()
        out = await W.workspace_write({"path": "dir", "content": "x"})
        self.assertIn("Error writing", out)

        with patch.object(Path, "write_text", side_effect=OSError("disk")):
            out = await W.workspace_write({"path": "err.txt", "content": "x"})
        self.assertIn("Error writing", out)

    async def test_write_uses_draft_and_bypass(self):
        draft = MagicMock()
        draft.write_file = AsyncMock(return_value="staged")
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            self.assertEqual(
                await W.workspace_write({"path": "f", "content": "x"}), "staged"
            )
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            out = await W.workspace_write(
                {"path": "f.txt", "content": "x", "_bypass_draft": True}
            )
        self.assertIn("Wrote", out)

    async def test_write_headless(self):
        with patch.object(W, "headless_active", return_value=True), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(
                side_effect=[
                    W.WorkspaceError("missing"),
                    {"ok": True},
                ]
            ),
        ):
            out = await W.workspace_write({"path": "a.txt", "content": "hi"})
        self.assertIn("created", out)

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(
                side_effect=[
                    {"stat": {"is_dir": True}},
                ]
            ),
        ):
            out = await W.workspace_write({"path": "dir", "content": "hi"})
        self.assertIn("is a directory", out)

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(side_effect=[W.WorkspaceError("no"), W.WorkspaceError("no"), W.WorkspaceError("no")]),
        ):
            out = await W.workspace_write(
                {"path": "a/b.txt", "content": "hi", "create_dirs": "false"}
            )
        self.assertIn("parent directory", out)

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(side_effect=W.WorkspaceError("dead"))
        ):
            out = await W.workspace_write({"path": "a.txt", "content": "hi"})
        self.assertIn("Error: dead", out)

    async def test_edit_variants(self):
        self.assertEqual(await W.workspace_edit({}), "Error: path is required")
        self.assertEqual(
            await W.workspace_edit({"path": "f"}), "Error: old_str is required"
        )
        self.assertEqual(
            await W.workspace_edit({"path": "f", "old_str": "a"}),
            "Error: new_str is required",
        )

        draft = MagicMock()
        draft.edit_file = AsyncMock(return_value="edited")
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            self.assertEqual(
                await W.workspace_edit(
                    {"path": "f", "old_str": 1, "new_str": 2, "replace_all": "yes"}
                ),
                "edited",
            )
        draft.edit_file.assert_awaited_once_with(
            "f", "1", "2", replace_all=True
        )

        (self.root / "f.txt").write_text("hello", encoding="utf-8")
        with patch.object(steve_draft, "get_active_draft", return_value=None):
            out = await W.workspace_edit(
                {"path": "f.txt", "old_str": "hello", "new_str": "bye"}
            )
        self.assertIn("bye", (self.root / "f.txt").read_text())
        self.assertIn("Wrote", out)

        with patch.object(steve_draft, "get_active_draft", return_value=None):
            out = await W.workspace_edit(
                {"path": "missing.txt", "old_str": "a", "new_str": "b"}
            )
        self.assertIn("Error:", out)

        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            W, "workspace_write", AsyncMock(return_value="Error: blocked")
        ):
            out = await W.workspace_edit(
                {"path": "f.txt", "old_str": "bye", "new_str": "hi"}
            )
        self.assertEqual(out, "Error: blocked")

    async def test_grep(self):
        (self.root / "a.py").write_text("needle here\n", encoding="utf-8")
        out = await W.workspace_grep({"query": "needle"})
        self.assertIn("needle", out)
        out = await W.workspace_grep({"query": "n..dle", "regex": True})
        self.assertIn("needle", out)

    async def test_list_variants(self):
        self.assertIn("is not a directory", await W.workspace_list({"path": "missing"}))
        self.assertIn("is empty", await W.workspace_list({"path": "."}))
        (self.root / "dir").mkdir()
        (self.root / "file.txt").write_text("abc", encoding="utf-8")
        out = await W.workspace_list({})
        self.assertIn("dir/", out)
        self.assertIn("file.txt", out)
        self.assertIn("3 bytes", out)
        self.assertIn("escapes", await W.workspace_list({"path": "../x"}))
        with patch.object(Path, "iterdir", side_effect=OSError("boom")):
            out = await W.workspace_list({})
        self.assertIn("Error listing", out)

    async def test_list_active_draft(self):
        draft = MagicMock()
        draft.list_dir = AsyncMock(return_value="draft listing")
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            self.assertEqual(await W.workspace_list({}), "draft listing")
        draft.list_dir = AsyncMock(return_value=None)
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            self.assertIn("is empty", await W.workspace_list({}))

    async def test_list_headless(self):
        entries = [
            {"name": "file", "is_dir": False, "size": 5},
            {"name": "dir", "is_dir": True},
            {"name": "weird"},
        ]
        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(return_value={"entries": entries})
        ):
            out = await W.workspace_list({"path": "repo"})
        self.assertIn("dir/", out)
        self.assertIn("file", out)
        self.assertIn("5 bytes", out)

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(return_value={"entries": []})
        ):
            self.assertIn("is empty", await W.workspace_list({}))

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(return_value={"entries": [{"bad": 1}, {"name": "x"}]})
        ):
            out = await W.workspace_list({})
        self.assertIn("x", out)

        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(side_effect=W.WorkspaceError("dead"))
        ):
            out = await W.workspace_list({})
        self.assertIn("Error: dead", out)

        many = [{"name": f"f{i}", "is_dir": False} for i in range(W.MAX_LIST_ENTRIES + 5)]
        with patch.object(W, "headless_active", return_value=True), patch.object(
            W, "_socket_fs_call", AsyncMock(return_value={"entries": many})
        ):
            out = await W.workspace_list({})
        self.assertIn("truncated", out)

    async def test_status(self):
        with patch.object(W, "session_socket", return_value=MagicMock(exists=lambda: False)):
            out = await W.workspace_status({})
        self.assertIn("Session socket not found", out)

        with patch.object(W, "session_socket", return_value=MagicMock(exists=lambda: True)), patch.object(
            W, "_run_session", AsyncMock(return_value="session ok")
        ):
            out = await W.workspace_status({})
        self.assertIn("session ok", out)

        with patch.object(W, "session_socket", return_value=MagicMock(exists=lambda: True)), patch.object(
            W, "_run_session", AsyncMock(side_effect=W.WorkspaceError("denied"))
        ):
            out = await W.workspace_status({})
        self.assertIn("denied", out)

    async def test_apply_draft(self):
        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            steve_draft, "get_session_draft", return_value=None
        ):
            self.assertEqual(
                await W.workspace_apply_draft({}),
                "No staged draft changes to apply.",
            )

        draft = MagicMock()
        draft.has_changes.return_value = False
        with patch.object(steve_draft, "get_session_draft", return_value=draft):
            out = await W.workspace_apply_draft({"session_id": "s"})
        self.assertIn("No staged draft changes", out)

        draft = MagicMock()
        draft.has_changes.return_value = True
        draft.apply_to_workspace = AsyncMock(return_value="applied")
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            out = await W.workspace_apply_draft(
                {"commit_message": "msg", "push": "true"}
            )
        self.assertEqual(out, "applied")
        draft.apply_to_workspace.assert_awaited_once_with(
            commit_message="msg", push=True
        )

    async def test_diff(self):
        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            W, "_run_session", AsyncMock(return_value="raw diff")
        ):
            self.assertEqual(await W.workspace_diff({}), "raw diff")

        (self.root / "f.txt").write_text("x", encoding="utf-8")
        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            W, "_run_session", AsyncMock(return_value="raw diff")
        ) as run:
            out = await W.workspace_diff({"path": "f.txt"})
        self.assertEqual(out, "raw diff")
        self.assertEqual(run.await_args.args[0], ["diff", "f.txt"])

        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            W, "_run_session", AsyncMock(side_effect=W.WorkspaceError("not active"))
        ):
            self.assertIn("Error: not active", await W.workspace_diff({}))

        draft = MagicMock()
        draft.has_changes.return_value = True
        draft.compute_unified_diff.return_value = "draft diff"
        with patch.object(steve_draft, "get_active_draft", return_value=draft), patch.object(
            W, "_run_session", AsyncMock(side_effect=W.WorkspaceError("not active"))
        ):
            self.assertEqual(await W.workspace_diff({}), "draft diff")

        with patch.object(steve_draft, "get_active_draft", return_value=draft), patch.object(
            W, "_run_session", AsyncMock(return_value="(empty output)")
        ):
            self.assertEqual(await W.workspace_diff({}), "draft diff")

        with patch.object(steve_draft, "get_active_draft", return_value=draft), patch.object(
            W, "_run_session", AsyncMock(return_value="session diff")
        ):
            self.assertIn("draft diff", await W.workspace_diff({}))
            self.assertIn("session diff", await W.workspace_diff({}))

        with patch.object(steve_draft, "get_active_draft", return_value=draft), patch.object(
            W, "_run_session", AsyncMock(return_value="Error: x")
        ):
            self.assertEqual(await W.workspace_diff({}), "draft diff")

        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            W, "headless_active", return_value=True
        ), patch.object(W, "_run_session", AsyncMock(return_value="headless diff")) as run:
            await W.workspace_diff({"path": "/repo"})
        self.assertEqual(run.await_args.args[0], ["diff", "repo"])

    async def test_diff_invalid_path(self):
        with patch.object(steve_draft, "get_active_draft", return_value=None):
            out = await W.workspace_diff({"path": "../escape"})
        self.assertIn("Error:", out)

    async def test_session_actions(self):
        out = await W.workspace_session({"action": "bogus"})
        self.assertIn("action must be one of", out)
        out = await W.workspace_session({"action": "discard"})
        self.assertIn("confirm=true", out)
        with patch.object(W, "_run_session", AsyncMock(return_value="ok")):
            self.assertEqual(
                await W.workspace_session({"action": "discard", "confirm": True}),
                "ok",
            )
        self.assertIn(
            "'paths' is required",
            await W.workspace_session({"action": "add"}),
        )
        self.assertIn(
            "'paths' is required",
            await W.workspace_session({"action": "add", "paths": " , "}),
        )
        self.assertIn(
            "'name' is required",
            await W.workspace_session({"action": "branch_create"}),
        )
        with patch.object(W, "_run_session", AsyncMock(return_value="ok")) as run:
            self.assertEqual(
                await W.workspace_session({"action": "add", "paths": "a, b"}), "ok"
            )
            self.assertEqual(run.await_args.args[0], ["add", "a", "b"])
            self.assertEqual(
                await W.workspace_session({"action": "branch_show"}), "ok"
            )
            self.assertEqual(run.await_args.args[0], ["branch", "show"])
            self.assertEqual(
                await W.workspace_session({"action": "branch_create", "name": "main"}),
                "ok",
            )
            self.assertEqual(run.await_args.args[0], ["branch", "create", "main"])
            self.assertEqual(
                await W.workspace_session({"action": "branch_switch", "name": "dev"}),
                "ok",
            )
            self.assertEqual(run.await_args.args[0], ["branch", "switch", "dev"])
            self.assertEqual(
                await W.workspace_session({"action": "status"}), "ok"
            )
        with patch.object(
            W, "_run_session", AsyncMock(side_effect=W.WorkspaceError("dead"))
        ):
            self.assertIn(
                "Error: dead", await W.workspace_session({"action": "status"})
            )

    async def test_commit(self):
        self.assertEqual(
            await W.workspace_commit({}), "Error: message is required"
        )
        with patch.object(W, "_run_session", AsyncMock(return_value="ok")) as run:
            out = await W.workspace_commit(
                {"message": "msg", "paths": "a, b"}
            )
        self.assertIn("ok", out)
        self.assertEqual(run.await_args_list[0].args[0], ["add", "a", "b"])
        with patch.object(
            W, "_run_session", AsyncMock(side_effect=W.WorkspaceError("dead"))
        ):
            self.assertIn(
                "Error: dead", await W.workspace_commit({"message": "m"})
            )

    async def test_push(self):
        with patch.object(W, "_run_session", AsyncMock(return_value="ok")):
            out = await W.workspace_push({})
        self.assertIn("ok", out)
        with patch.object(
            W, "_run_session", AsyncMock(side_effect=W.WorkspaceError("dead"))
        ):
            self.assertIn("Error: dead", await W.workspace_push({}))


class RunSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_socket(self):
        with patch.object(W, "session_socket", return_value=Path("/nonexistent/sock")):
            with self.assertRaises(W.WorkspaceError):
                await W._run_session(["status"])

    async def test_runs_subprocess(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sock = Path(tmp.name) / "session.sock"
        sock.write_text("", encoding="utf-8")
        with patch.object(W, "session_socket", return_value=sock), patch.object(
            W, "overlay_dir", return_value=Path(tmp.name)
        ), patch.object(W.oidc, "get_token", AsyncMock(return_value="tok")), patch.object(
            W.asyncio, "create_subprocess_exec", AsyncMock()
        ):
            proc = MagicMock()
            proc.communicate = AsyncMock(return_value=(b"out", b""))
            proc.returncode = 0
            W.asyncio.create_subprocess_exec.return_value = proc
            self.assertEqual(await W._run_session(["status"]), "out")

            proc.communicate = AsyncMock(return_value=(b"", b"bad"))
            proc.returncode = 2
            self.assertIn("Error (exit 2)", await W._run_session(["status"]))

            proc.communicate = AsyncMock(return_value=(b"", b""))
            proc.returncode = 0
            self.assertEqual(await W._run_session(["status"]), "(empty output)")

            proc.communicate = AsyncMock(side_effect=__import__("asyncio").TimeoutError())
            with self.assertRaises(W.WorkspaceError):
                await W._run_session(["status"], timeout=0.01)


class SocketCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_socket(self):
        with patch.object(W, "session_socket", return_value=Path("/nonexistent/sock")):
            with self.assertRaises(W.WorkspaceError):
                await W._socket_fs_call("stat", path="x")

    async def test_connect_failure(self):
        with patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ), patch.object(
            W.asyncio, "open_unix_connection", AsyncMock(side_effect=OSError("nope"))
        ):
            with self.assertRaises(W.WorkspaceError):
                await W._socket_fs_call("stat", path="x")

    async def test_bad_response(self):
        reader = MagicMock()
        reader.readline = AsyncMock(return_value=b"not json")
        writer = MagicMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
        with patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ), patch.object(
            W.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        ):
            with self.assertRaises(W.WorkspaceError):
                await W._socket_fs_call("stat", path="x")

    async def test_unsuccessful_response(self):
        reader = MagicMock()
        reader.readline = AsyncMock(return_value=b'{"success": false, "error": "bad"}')
        writer = MagicMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
        with patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ), patch.object(
            W.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        ):
            with self.assertRaises(W.WorkspaceError):
                await W._socket_fs_call("stat", path="x")

    async def test_timeout_and_oserror(self):
        import asyncio

        reader = MagicMock()
        reader.readline = AsyncMock(side_effect=asyncio.TimeoutError())
        writer = MagicMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
        with patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ), patch.object(
            W.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        ):
            with self.assertRaises(W.WorkspaceError):
                await W._socket_fs_call("stat", path="x", timeout=0.01)

        reader.readline = AsyncMock(side_effect=OSError("broken"))
        with patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ), patch.object(
            W.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        ):
            with self.assertRaises(W.WorkspaceError):
                await W._socket_fs_call("stat", path="x")

    async def test_success(self):
        reader = MagicMock()
        reader.readline = AsyncMock(return_value=b'{"success": true, "ok": 1}')
        writer = MagicMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
        with patch.object(
            W, "session_socket", return_value=MagicMock(exists=lambda: True)
        ), patch.object(
            W.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        ):
            out = await W._socket_fs_call("stat", path="x")
        self.assertEqual(out["ok"], 1)


if __name__ == "__main__":
    unittest.main()
