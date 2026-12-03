import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import steve_draft  # noqa: E402
from app.agent import workspace  # noqa: E402


class DraftEntryTest(unittest.TestCase):
    def test_is_noop(self):
        self.assertFalse(steve_draft.DraftFileEntry("a", "x", None).is_noop)
        self.assertTrue(steve_draft.DraftFileEntry("a", "x", "x").is_noop)
        self.assertFalse(steve_draft.DraftFileEntry("a", "y", "x").is_noop)
        self.assertTrue(steve_draft.DraftFileEntry("a", "", None, deleted=True).is_noop)
        self.assertFalse(steve_draft.DraftFileEntry("a", "", "x", deleted=True).is_noop)


class NormalizePathTest(unittest.IsolatedAsyncioTestCase):
    async def test_paths_with_base_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            draft = steve_draft.DraftOverlay("s", base_root=root)
            self.assertEqual(draft.normalize_rel_path("sub/a.py"), "sub/a.py")
            self.assertEqual(draft.normalize_rel_path("./sub/../sub/a.py"), "sub/a.py")
            self.assertEqual(draft.normalize_rel_path("sub\\a.py"), "sub/a.py")
            self.assertEqual(draft.normalize_rel_path(".", allow_root=True), ".")
            with self.assertRaises(workspace.WorkspaceError):
                draft.normalize_rel_path("")
            with self.assertRaises(workspace.WorkspaceError):
                draft.normalize_rel_path(".", allow_root=False)
            with self.assertRaises(workspace.WorkspaceError):
                draft.normalize_rel_path("../../etc/passwd")
            with self.assertRaises(workspace.WorkspaceError):
                draft.normalize_rel_path(str(root))

    async def test_headless_paths(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            workspace, "headless_active", return_value=True
        ), patch.object(workspace, "mount_root", return_value=Path(tmp)):
            draft = steve_draft.DraftOverlay("s")
            self.assertTrue(draft._use_headless())
            self.assertEqual(draft.normalize_rel_path("/a/b.py"), "a/b.py")
            self.assertEqual(draft.normalize_rel_path(".", allow_root=True), ".")
            with self.assertRaises(workspace.WorkspaceError):
                draft.normalize_rel_path("/")
            with self.assertRaises(workspace.WorkspaceError):
                draft.normalize_rel_path("a/../../b")


class BaseReadTest(unittest.IsolatedAsyncioTestCase):
    async def test_base_file_reads_and_binary_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "text.txt").write_text("hello", encoding="utf-8")
            (root / "bin.dat").write_bytes(b"\xff\xfe\x00")
            (root / "big.txt").write_text("a" * 100, encoding="utf-8")
            draft = steve_draft.DraftOverlay("s", base_root=root)
            self.assertTrue(await draft.base_file_exists("text.txt"))
            self.assertFalse(await draft.base_file_exists("missing.txt"))
            self.assertEqual(await draft._read_base_text("text.txt"), "hello")
            self.assertIsNone(await draft._read_base_text("missing.txt"))
            truncated = await draft._read_base_text("big.txt", max_bytes=10)
            self.assertIn("[truncated at 10 bytes of 100]", truncated)
            with self.assertRaises(workspace.WorkspaceError):
                await draft._read_base_text("bin.dat")
            (root / "adir").mkdir()
            with self.assertRaises(workspace.WorkspaceError):
                await draft._read_base_text("adir")

    async def test_headless_read_paths(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            workspace, "headless_active", return_value=True
        ), patch.object(workspace, "mount_root", return_value=Path(tmp)):
            draft = steve_draft.DraftOverlay("s")
            import base64

            stats = {"stat": {"is_dir": False}}
            with patch.object(
                workspace,
                "_socket_fs_call",
                AsyncMock(
                    side_effect=[
                        stats,
                        {"content": base64.b64encode(b"hello").decode()},
                    ]
                ),
            ):
                self.assertEqual(await draft._read_base_text("a.txt"), "hello")

            with patch.object(
                workspace,
                "_socket_fs_call",
                AsyncMock(return_value={"stat": {"is_dir": True}}),
            ):
                with self.assertRaises(workspace.WorkspaceError):
                    await draft._read_base_text("dir")

            with patch.object(
                workspace,
                "_socket_fs_call",
                AsyncMock(side_effect=workspace.WorkspaceError("file not found")),
            ):
                self.assertIsNone(await draft._read_base_text("x"))
                self.assertFalse(await draft.base_file_exists("x"))

            with patch.object(
                workspace,
                "_socket_fs_call",
                AsyncMock(side_effect=workspace.WorkspaceError("other failure")),
            ):
                with self.assertRaises(workspace.WorkspaceError):
                    await draft._read_base_text("x")

            with patch.object(
                workspace,
                "_socket_fs_call",
                AsyncMock(
                    side_effect=[
                        {"stat": {"is_dir": False}},
                        {"content": base64.b64encode(b"\xff\xfe").decode()},
                    ]
                ),
            ):
                with self.assertRaises(workspace.WorkspaceError):
                    await draft._read_base_text("bin")


class ReadFileTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.root.joinpath("a.py").write_text(
            "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8\nline9\nline10\n",
            encoding="utf-8",
        )
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        (self.root / "long.txt").write_text(
            "\n".join(f"l{i}" for i in range(600)) + "\n", encoding="utf-8"
        )
        self.draft = steve_draft.DraftOverlay("s", base_root=self.root)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_plain_and_ranged_reads(self):
        self.assertIn("line1", await self.draft.read_file("a.py", max_bytes=10))
        numbered = await self.draft.read_file("a.py", start_line=2, end_line=3, line_numbers=True)
        self.assertIn("   2 | line2", numbered)
        plain = await self.draft.read_file("a.py", start_line=2)
        self.assertIn("line2", plain)
        long_out = await self.draft.read_file("long.txt", start_line=1)
        self.assertIn("more lines", long_out)
        only_end = await self.draft.read_file("a.py", end_line=1)
        self.assertIn("lines 1-1 of 10", only_end)
        self.assertEqual(await self.draft.read_file("empty.txt"), "")
        self.assertIn("empty file", await self.draft.read_file("empty.txt", line_numbers=True))
        self.assertIn("exceeds file length", await self.draft.read_file("a.py", start_line=99))

    async def test_error_and_staged_paths(self):
        self.assertTrue((await self.draft.read_file("../x")).startswith("Error:"))
        self.assertIn("is not a file", await self.draft.read_file("missing.py"))

        await self.draft.write_file("a.py", "changed\n")
        self.assertIn("changed", await self.draft.read_file("a.py"))

        await self.draft.write_file("gone.py", "x")
        self.draft.entries["gone.py"].deleted = True
        self.assertIn("staged for deletion", await self.draft.read_file("gone.py"))

        # base read raises WorkspaceError starting with a quote
        with patch.object(
            self.draft, "_read_base_text", AsyncMock(side_effect=workspace.WorkspaceError("'a.py' is binary"))
        ):
            out = await self.draft.read_file("other.py")
            self.assertIn("binary", out)

    async def test_truncation_on_plain_read(self):
        out = await self.draft.read_file("a.py", max_bytes=4)
        self.assertIn("[truncated at 4 bytes]", out)


class WriteEditTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "existing.py").write_text("a\nb\nc\n", encoding="utf-8")
        (self.root / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        self.draft = steve_draft.DraftOverlay("s", base_root=self.root)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_write_file_variants(self):
        self.assertTrue((await self.draft.write_file("../bad", "x")).startswith("Error:"))
        res = await self.draft.write_file("new/dir/f.py", "x = 1\n")
        self.assertIn("created", res)
        res = await self.draft.write_file("existing.py", "a\nB\nc\n")
        self.assertIn("updated", res)

        big = "x" * (steve_draft.MAX_DRAFT_FILE_BYTES + 1)
        self.assertIn("exceeds draft cap", await self.draft.write_file("big.py", big))

        self.assertIn(
            "parent directory",
            await self.draft.write_file("nodir/x.py", "x", create_dirs=False),
        )
        await self.draft.write_file("nodir/y.py", "y")
        self.assertIn(
            "Staged",
            await self.draft.write_file("nodir/y.py", "z", create_dirs=False),
        )

    async def test_max_staged_files(self):
        draft = steve_draft.DraftOverlay("max", base_root=self.root)
        for i in range(steve_draft.MAX_DRAFT_FILES):
            await draft.write_file(f"f{i}.py", "x")
        self.assertIn("maximum staged files", await draft.write_file("overflow.py", "x"))
        self.assertIn("maximum staged files", await draft.edit_file("existing.py", "a", "z"))

    async def test_edit_file_errors_and_success(self):
        self.assertIn("old_str must not be empty", await self.draft.edit_file("existing.py", "", "x"))
        self.assertIn("identical", await self.draft.edit_file("existing.py", "a", "a"))
        self.assertIn("Error:", await self.draft.edit_file("../bad", "a", "b"))
        self.assertIn(
            "does not exist", await self.draft.edit_file("missing.py", "a", "b")
        )
        miss = await self.draft.edit_file("existing.py", "zzzz", "b")
        self.assertIn("not found", miss)
        # near match hint
        miss2 = await self.draft.edit_file("existing.py", "  a  ", "b")
        self.assertIn("not found", miss2)

        multi = await self.draft.edit_file("crlf.txt", "", "x")
        self.assertIn("must not be empty", multi)

        ok = await self.draft.edit_file("existing.py", "a\nb", "a\nB")
        self.assertIn("1 replacement", ok)
        self.assertIn("Edited", ok)

        await self.draft.write_file("crlf.txt", "one\r\ntwo\r\n")
        # force multi-match with replace_all
        await self.draft.write_file("multi.txt", "x\nx\nx\n")
        multi = await self.draft.edit_file("multi.txt", "x", "y")
        self.assertIn("matched 3 locations", multi)
        all_res = await self.draft.edit_file("multi.txt", "x", "y", replace_all=True)
        self.assertIn("3 replacements", all_res)

        crlf = await self.draft.edit_file("crlf.txt", "two", "TWO", replace_all=False)
        self.assertIn("Edited", crlf)
        self.assertIn("\r\n", self.draft.entries["crlf.txt"].content)

    async def test_edit_existing_deleted_and_base_read_error(self):
        await self.draft.write_file("del.py", "x")
        self.draft.entries["del.py"].deleted = True
        self.assertIn("staged for deletion", await self.draft.edit_file("del.py", "x", "y"))

        draft = steve_draft.DraftOverlay("e", base_root=self.root)
        with patch.object(
            draft, "_read_base_text", AsyncMock(side_effect=workspace.WorkspaceError("boom"))
        ):
            self.assertIn("Error: boom", await draft.edit_file("other.py", "x", "y"))

    async def test_edit_result_too_large(self):
        await self.draft.write_file("small.txt", "x")
        huge = "y" * (steve_draft.MAX_DRAFT_FILE_BYTES + 1)
        out = await self.draft.edit_file("small.txt", "x", huge)
        self.assertIn("exceeds draft cap", out)


class ListDirTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "a.py").write_text("x = 1\n")
        (self.root / "top.txt").write_text("hello")
        self.draft = steve_draft.DraftOverlay("s", base_root=self.root)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_list_dir_base_and_staged(self):
        out = await self.draft.list_dir(".")
        self.assertIn("pkg/", out)
        self.assertIn("top.txt", out)
        self.assertIn("5 bytes", out)

        await self.draft.write_file("pkg/new.py", "y = 2\n")
        await self.draft.write_file("pkg/a.py", "x = 9\n")
        await self.draft.write_file("deleted.py", "z")
        self.draft.entries["deleted.py"].deleted = True

        out = await self.draft.list_dir("pkg")
        self.assertIn("new.py", out)
        self.assertIn("[staged]", out)
        self.assertIn("a.py", out)
        self.assertNotIn("deleted.py", (await self.draft.list_dir(".")))

        self.assertIn("not a directory", await self.draft.list_dir("top.txt"))
        # empty dir
        (self.root / "empty").mkdir()
        self.assertIn("is empty", await self.draft.list_dir("empty"))
        self.assertIn("Error:", await self.draft.list_dir("../"))

    async def test_list_dir_root_allow_root_and_headless(self):
        draft = steve_draft.DraftOverlay("h")
        with patch.object(workspace, "headless_active", return_value=True), patch.object(
            workspace,
            "_socket_fs_call",
            AsyncMock(side_effect=workspace.WorkspaceError("file not found")),
        ):
            self.assertIsNone(await draft.list_dir("."))
            await draft.write_file("a/b.py", "x")
            out = await draft.list_dir("a")
            self.assertIn("b.py", out)


class GrepTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src" / "a.py").write_text("Needle here\nother\n")
        (self.root / "src" / "b.txt").write_text("needle twice\nneedle again\n")
        (self.root / "bin.dat").write_bytes(b"needle\x00rest")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "huge.py").write_text("needle")
        self.draft = steve_draft.DraftOverlay("s", base_root=self.root)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_grep_validation_and_base_scan(self):
        self.assertIn("query is required", await self.draft.grep_workspace(""))
        self.assertIn("invalid regex", await self.draft.grep_workspace("[", regex=True))
        self.assertIn("Error:", await self.draft.grep_workspace("x", path="../"))

        out = await self.draft.grep_workspace("needle")
        self.assertIn("src/a.py:1:", out)
        self.assertIn("src/b.txt:2:", out)
        self.assertNotIn("bin.dat", out)
        self.assertNotIn("node_modules", out)

        filtered = await self.draft.grep_workspace("needle", file_pattern="*.py")
        self.assertIn("src/a.py", filtered)
        self.assertNotIn("b.txt", filtered)

        limited = await self.draft.grep_workspace("needle", max_results=1)
        self.assertEqual(len(limited.splitlines()), 1)

        no_match = await self.draft.grep_workspace("absent")
        self.assertIn("No matches", no_match)

    async def test_grep_staged_files_and_single_file_scan(self):
        await self.draft.write_file("src/new.py", "NEEDLE staged\n")
        out = await self.draft.grep_workspace("needle")
        self.assertIn("[draft] src/new.py:1:", out)

        single = await self.draft.grep_workspace("needle", path="src/a.py")
        self.assertIn("src/a.py:1:", single)

        regex = await self.draft.grep_workspace("Nee.+here", path="src/a.py", regex=True)
        self.assertIn("src/a.py:1:", regex)

        case = await self.draft.grep_workspace("NEEDLE", case_sensitive=True)
        self.assertNotIn("src/a.py", case)

    async def test_grep_headless_uses_draft_only(self):
        draft = steve_draft.DraftOverlay("h")
        with patch.object(workspace, "headless_active", return_value=True), patch.object(
            workspace,
            "_socket_fs_call",
            AsyncMock(side_effect=workspace.WorkspaceError("file not found")),
        ):
            await draft.write_file("x.py", "needle\n")
            out = await draft.grep_workspace("needle")
            self.assertIn("x.py:1:", out)
            self.assertIn("No matches", await draft.grep_workspace("absent"))


class DiffAndApplyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "a.py").write_text("one\ntwo\n", encoding="utf-8")
        self.draft = steve_draft.DraftOverlay("s", base_root=self.root)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_effective_entries_and_diff(self):
        self.assertFalse(self.draft.has_changes())
        await self.draft.write_file("new.py", "x\n")
        await self.draft.write_file("a.py", "one\nTWO\n")
        await self.draft.write_file("gone.py", "z")
        self.draft.entries["gone.py"].deleted = True

        self.assertEqual(self.draft.changed_files(), ["a.py", "new.py"])
        self.assertTrue(self.draft.has_changes())
        diff = self.draft.compute_unified_diff()
        self.assertIn("--- a/a.py", diff)
        self.assertIn("+++ b/new.py", diff)
        self.assertIn("/dev/null", diff)

        filtered = self.draft.compute_unified_diff("a.py")
        self.assertNotIn("new.py", filtered)
        self.assertNotIn("gone.py", self.draft.compute_unified_diff())

    async def test_apply_to_workspace_with_base_root(self):
        self.assertIn("No staged draft changes", await self.draft.apply_to_workspace())
        await self.draft.write_file("a.py", "one\nCHANGED\n")
        await self.draft.write_file("sub/new.py", "fresh\n")
        out = await self.draft.apply_to_workspace()
        self.assertIn("Applied 2 staged file(s)", out)
        self.assertIn("CHANGED", (self.root / "a.py").read_text())
        self.assertTrue((self.root / "sub" / "new.py").is_file())
        self.assertEqual(self.draft.entries, {})

    async def test_apply_deletion_error_and_missing_file(self):
        await self.draft.write_file("a.py", "x")
        self.draft.entries["a.py"].deleted = True
        with patch.object(
            workspace, "workspace_session", AsyncMock(return_value="Error: nope")
        ):
            out = await self.draft.apply_to_workspace()
        self.assertIn("Error deleting", out)

    async def test_apply_headless_uses_workspace_helpers(self):
        draft = steve_draft.DraftOverlay("h")
        await draft.write_file("x.py", "x\n")
        with patch.object(
            workspace, "workspace_write", AsyncMock(return_value="Wrote x.py")
        ) as write_mock, patch.object(
            workspace, "workspace_commit", AsyncMock(return_value="Committed")
        ), patch.object(
            workspace, "workspace_push", AsyncMock(return_value="Pushed")
        ):
            out = await draft.apply_to_workspace(commit_message="msg", push=True)
        self.assertIn("Wrote x.py", out)
        self.assertIn("Committed", out)
        self.assertIn("Pushed", out)
        write_mock.assert_awaited_once()

    async def test_apply_write_error_and_commit_error(self):
        draft = steve_draft.DraftOverlay("h2")
        await draft.write_file("x.py", "x\n")
        with patch.object(
            workspace, "workspace_write", AsyncMock(return_value="Error: denied")
        ):
            out = await draft.apply_to_workspace()
        self.assertIn("Error: denied", out)

        draft2 = steve_draft.DraftOverlay("h3")
        await draft2.write_file("y.py", "y\n")
        with patch.object(
            workspace, "workspace_write", AsyncMock(return_value="Wrote y.py")
        ), patch.object(
            workspace, "workspace_commit", AsyncMock(return_value="Error: commit failed")
        ), patch.object(
            workspace, "workspace_push", AsyncMock(return_value="Pushed")
        ) as push_mock:
            out = await draft2.apply_to_workspace(commit_message="m", push=True)
        self.assertIn("commit failed", out)
        push_mock.assert_not_awaited()


class HelperAndRegistryTest(unittest.TestCase):
    def test_locate_and_occurrence_helpers(self):
        self.assertIsNone(steve_draft._locate_near_match_line("abc", "ab"))
        self.assertEqual(steve_draft._locate_near_match_line("ABC defx", "defx"), 1)
        self.assertIsNone(steve_draft._locate_near_match_line("abc", "zzzz"))
        self.assertEqual(steve_draft._occurrence_lines("x x x", "x"), [1, 1, 1])
        self.assertEqual(
            steve_draft._compact_hunk_preview("a.py", "a\nb", "a\nb"),
            "(whitespace-only change)",
        )
        long_before = "\n".join(f"line{i}" for i in range(40))
        preview = steve_draft._compact_hunk_preview("a.py", long_before, "changed")
        self.assertIn("more diff lines", preview)

    def test_session_registry(self):
        steve_draft.discard_session_draft("reg")
        created = steve_draft.get_or_create_session_draft("reg")
        self.assertIs(steve_draft.get_or_create_session_draft("reg"), created)
        self.assertEqual(steve_draft.get_session_draft("reg"), created)
        self.assertIsNone(steve_draft.get_session_draft(""))
        self.assertFalse(steve_draft.has_staged_changes("reg"))
        asyncio.run(created.write_file("x.py", "x"))
        self.assertTrue(steve_draft.has_staged_changes("reg"))
        self.assertEqual(steve_draft.discard_session_draft("reg"), 1)
        self.assertEqual(steve_draft.discard_session_draft("reg"), 0)

        # Ephemeral key fallback and base_root propagation
        created2 = steve_draft.get_or_create_session_draft("")
        self.assertEqual(created2.session_id, "ephemeral")
        with tempfile.TemporaryDirectory() as tmp:
            updated = steve_draft.get_or_create_session_draft("ephemeral", base_root=Path(tmp))
            self.assertEqual(updated.base_root, Path(tmp))
        steve_draft.discard_session_draft("ephemeral")

    def test_session_registry_evicts_oldest(self):
        steve_draft._session_drafts.clear()
        try:
            for i in range(steve_draft.MAX_SESSION_DRAFTS + 2):
                steve_draft.get_or_create_session_draft(f"many-{i}")
            self.assertEqual(
                len(steve_draft._session_drafts), steve_draft.MAX_SESSION_DRAFTS
            )
            self.assertIsNone(steve_draft.get_session_draft("many-0"))
        finally:
            steve_draft._session_drafts.clear()

    def test_bind_draft_context(self):
        draft = steve_draft.DraftOverlay("ctx")
        with steve_draft.bind_draft(draft) as bound:
            self.assertIs(bound, draft)
            self.assertIs(steve_draft.get_active_draft(), draft)
        self.assertIsNone(steve_draft.get_active_draft())


if __name__ == "__main__":
    unittest.main()
