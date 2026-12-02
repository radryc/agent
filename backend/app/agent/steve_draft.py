"""Session-scoped staged draft overlay for Software Steve.

Allows Steve's coding harness to read, surgically edit, write, grep, diff, and
verify multi-file changes across tool rounds without mutating the live MonoFS
workspace until the operator approves ``workspace_apply_draft`` (or enables
``auto_push_enabled``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import difflib
import fnmatch
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

MAX_DRAFT_FILES = 32
MAX_DRAFT_FILE_BYTES = 512_000
MAX_SESSION_DRAFTS = 128
MAX_GREP_RESULTS = 60
MAX_READ_LINES = 500

_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "dist",
    "build",
    ".overlay",
}


@dataclass
class DraftFileEntry:
    path: str
    content: str
    base_content: str | None
    deleted: bool = False
    updated_at: float = field(default_factory=time.time)

    @property
    def is_noop(self) -> bool:
        if self.deleted:
            return self.base_content is None
        return self.base_content is not None and self.content == self.base_content


class DraftOverlay:
    """Isolated per-session or per-rollout file staging buffer."""

    def __init__(self, session_id: str, *, base_root: Path | None = None) -> None:
        self.session_id = session_id
        self.base_root = base_root
        self.entries: dict[str, DraftFileEntry] = {}
        self.edit_revision: int = 0
        self.created_at: float = time.time()
        self.updated_at: float = time.time()
        self._lock = asyncio.Lock()

    def _effective_root(self) -> Path:
        from app.agent import workspace as ws_mod

        return (self.base_root or ws_mod.mount_root()).resolve()

    def _use_headless(self) -> bool:
        from app.agent import workspace as ws_mod

        return self.base_root is None and ws_mod.headless_active()

    def normalize_rel_path(self, raw_path: str, *, allow_root: bool = False) -> str:
        from app.agent import workspace as ws_mod

        cleaned = str(raw_path or "").strip().replace("\\", "/")
        if not cleaned or cleaned == ".":
            if allow_root:
                return "."
            raise ws_mod.WorkspaceError("path is required")

        if self._use_headless():
            parts: list[str] = []
            for part in cleaned.strip("/").split("/"):
                if not part or part == ".":
                    continue
                if part == "..":
                    raise ws_mod.WorkspaceError(
                        f"path '{raw_path}' escapes the MonoFS workspace root"
                    )
                parts.append(part)
            if not parts:
                if allow_root:
                    return "."
                raise ws_mod.WorkspaceError("path is required")
            return "/".join(parts)

        root = self._effective_root()
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise ws_mod.WorkspaceError(f"cannot resolve path '{raw_path}': {exc}") from exc

        if resolved == root:
            if allow_root:
                return "."
            raise ws_mod.WorkspaceError("file path must not be workspace root")
        if root not in resolved.parents:
            raise ws_mod.WorkspaceError(
                f"path '{raw_path}' escapes the MonoFS workspace root ({root})"
            )
        return resolved.relative_to(root).as_posix()

    async def base_file_exists(self, rel_path: str) -> bool:
        from app.agent import workspace as ws_mod

        if self._use_headless():
            try:
                resp = await ws_mod._socket_fs_call("stat", path=rel_path)
                stat = resp.get("stat") or {}
                return not bool(stat.get("is_dir"))
            except ws_mod.WorkspaceError:
                return False

        target = self._effective_root() / rel_path
        return target.is_file()

    async def _read_base_text(self, rel_path: str, max_bytes: int = 512_000) -> str | None:
        from app.agent import workspace as ws_mod

        if self._use_headless():
            try:
                stat_resp = await ws_mod._socket_fs_call("stat", path=rel_path)
                stat = stat_resp.get("stat") or {}
                if stat.get("is_dir"):
                    raise ws_mod.WorkspaceError(f"'{rel_path}' is a directory")
                read_resp = await ws_mod._socket_fs_call(
                    "read", path=rel_path, offset=0, size=max_bytes
                )
            except ws_mod.WorkspaceError as exc:
                if "not found" in str(exc).lower() or "no such" in str(exc).lower():
                    return None
                raise
            data = base64.b64decode(read_resp.get("content") or "")
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ws_mod.WorkspaceError(
                    f"'{rel_path}' appears to be binary ({len(data)} bytes). "
                    "Reading binary files is not supported."
                ) from exc

        target = self._effective_root() / rel_path
        if target.is_dir():
            raise ws_mod.WorkspaceError(f"'{rel_path}' is not a file")
        if not target.exists():
            return None
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise ws_mod.WorkspaceError(f"Error reading '{rel_path}': {exc}") from exc
        chunk = data[:max_bytes]
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ws_mod.WorkspaceError(
                f"'{rel_path}' appears to be binary ({len(data)} bytes). "
                "Reading binary files is not supported."
            ) from exc
        if len(data) > max_bytes:
            text += f"\n...[truncated at {max_bytes} bytes of {len(data)}]"
        return text

    async def read_file(
        self,
        raw_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        line_numbers: bool = False,
        max_bytes: int = 120_000,
    ) -> str:
        from app.agent import workspace as ws_mod

        try:
            rel_path = self.normalize_rel_path(raw_path)
        except ws_mod.WorkspaceError as exc:
            return f"Error: {exc}"

        entry = self.entries.get(rel_path)
        staged = entry is not None and not entry.is_noop
        if entry is not None:
            if entry.deleted:
                return f"Error: '{rel_path}' is staged for deletion in the current draft"
            text = entry.content
        else:
            try:
                base = await self._read_base_text(rel_path, max_bytes=max_bytes)
            except ws_mod.WorkspaceError as exc:
                return f"Error: {exc}" if not str(exc).startswith("'") else str(exc)
            if base is None:
                return f"Error: '{rel_path}' is not a file"
            text = base

        if start_line is None and end_line is None and not line_numbers:
            if len(text.encode("utf-8")) > max_bytes:
                encoded = text.encode("utf-8")[:max_bytes]
                return encoded.decode("utf-8", errors="ignore") + f"\n...[truncated at {max_bytes} bytes]"
            return text

        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            header = f"[{rel_path} · empty file{' · STAGED' if staged else ''}]"
            return header if line_numbers else ""

        s = max(1, int(start_line)) if start_line is not None else 1
        if s > total:
            return f"Error: start_line {s} exceeds file length ({total} lines in '{rel_path}')"
        e = int(end_line) if end_line is not None else min(total, s + MAX_READ_LINES - 1)
        e = max(s, min(total, e, s + MAX_READ_LINES - 1))

        selected = lines[s - 1 : e]
        width = max(4, len(str(e)))
        numbered = [f"{idx:>{width}} | {line}" for idx, line in enumerate(selected, start=s)]
        stage_tag = " · STAGED" if staged else ""
        header = f"[{rel_path} · lines {s}-{e} of {total}{stage_tag}]"
        body = "\n".join(numbered) if line_numbers else "\n".join(selected)
        out = f"{header}\n{body}" if (line_numbers or start_line is not None or end_line is not None) else body
        if e < total and end_line is None:
            out += f"\n...[{total - e} more lines; pass start_line={e + 1} to continue]"
        return out

    async def write_file(
        self, raw_path: str, content: str, *, create_dirs: bool = True
    ) -> str:
        from app.agent import workspace as ws_mod

        try:
            rel_path = self.normalize_rel_path(raw_path)
        except ws_mod.WorkspaceError as exc:
            return f"Error: {exc}"

        encoded = content.encode("utf-8")
        if len(encoded) > MAX_DRAFT_FILE_BYTES:
            return (
                f"Error: content size ({len(encoded)} bytes) exceeds draft cap "
                f"({MAX_DRAFT_FILE_BYTES} bytes)"
            )

        async with self._lock:
            existing = self.entries.get(rel_path)
            if existing is None and len(self.entries) >= MAX_DRAFT_FILES:
                return f"Error: maximum staged files ({MAX_DRAFT_FILES}) reached in this session"

            if not create_dirs and "/" in rel_path:
                parent = rel_path.rsplit("/", 1)[0]
                if not self._use_headless():
                    parent_dir = self._effective_root() / parent
                    has_staged_sibling = any(
                        p.startswith(parent + "/") and not e.deleted
                        for p, e in self.entries.items()
                    )
                    if not parent_dir.is_dir() and not has_staged_sibling:
                        return f"Error: parent directory of '{rel_path}' does not exist"

            if existing is not None:
                base_content = existing.base_content
            else:
                try:
                    base_content = await self._read_base_text(
                        rel_path, max_bytes=MAX_DRAFT_FILE_BYTES
                    )
                except ws_mod.WorkspaceError as exc:
                    return f"Error: {exc}"

            self.entries[rel_path] = DraftFileEntry(
                path=rel_path,
                content=content,
                base_content=base_content,
                deleted=False,
                updated_at=time.time(),
            )
            self.edit_revision += 1
            self.updated_at = time.time()

        state = "updated" if base_content is not None else "created"
        return (
            f"Staged {len(encoded)} bytes to {rel_path} ({state} in session draft; "
            "run workspace_verify and workspace_diff before proposing approval)"
        )

    async def edit_file(
        self,
        raw_path: str,
        old_str: str,
        new_str: str,
        *,
        replace_all: bool = False,
    ) -> str:
        from app.agent import workspace as ws_mod

        if not old_str:
            return "Error: old_str must not be empty; use workspace_write to create a new file"
        if old_str == new_str:
            return "Error: new_str is identical to old_str (no-op edit)"

        try:
            rel_path = self.normalize_rel_path(raw_path)
        except ws_mod.WorkspaceError as exc:
            return f"Error: {exc}"

        async with self._lock:
            existing = self.entries.get(rel_path)
            if existing is not None:
                if existing.deleted:
                    return f"Error: '{rel_path}' is staged for deletion"
                current = existing.content
                base_content = existing.base_content
            else:
                if len(self.entries) >= MAX_DRAFT_FILES:
                    return f"Error: maximum staged files ({MAX_DRAFT_FILES}) reached"
                try:
                    base_content = await self._read_base_text(
                        rel_path, max_bytes=MAX_DRAFT_FILE_BYTES
                    )
                except ws_mod.WorkspaceError as exc:
                    return f"Error: {exc}"
                if base_content is None:
                    return (
                        f"Error: '{rel_path}' does not exist. "
                        "Use workspace_write to create a new file."
                    )
                current = base_content

            uses_crlf = "\r\n" in current and "\r\n" not in old_str
            norm_current = current.replace("\r\n", "\n") if uses_crlf else current
            norm_old = old_str.replace("\r\n", "\n") if uses_crlf else old_str
            norm_new = new_str.replace("\r\n", "\n") if uses_crlf else new_str

            count = norm_current.count(norm_old)
            if count == 0:
                hint = _locate_near_match_line(norm_current, norm_old)
                hint_msg = ""
                if hint is not None:
                    s = max(1, hint - 5)
                    e = hint + 15
                    hint_msg = (
                        f" Closest partial match near line {hint}; inspect exact whitespace with "
                        f"workspace_read(path='{rel_path}', start_line={s}, end_line={e}, line_numbers=true)."
                    )
                return f"Error: old_str not found in '{rel_path}'.{hint_msg}"

            if count > 1 and not replace_all:
                lines = _occurrence_lines(norm_current, norm_old)
                line_str = ", ".join(str(n) for n in lines[:8])
                return (
                    f"Error: old_str matched {count} locations in '{rel_path}' "
                    f"(lines {line_str}). Include 2-3 more surrounding context lines in "
                    "old_str for a unique match, or set replace_all=true."
                )

            updated_norm = (
                norm_current.replace(norm_old, norm_new)
                if replace_all
                else norm_current.replace(norm_old, norm_new, 1)
            )
            updated = updated_norm.replace("\n", "\r\n") if uses_crlf else updated_norm
            encoded = updated.encode("utf-8")
            if len(encoded) > MAX_DRAFT_FILE_BYTES:
                return (
                    f"Error: resulting file ({len(encoded)} bytes) exceeds draft cap "
                    f"({MAX_DRAFT_FILE_BYTES} bytes)"
                )

            self.entries[rel_path] = DraftFileEntry(
                path=rel_path,
                content=updated,
                base_content=base_content,
                deleted=False,
                updated_at=time.time(),
            )
            self.edit_revision += 1
            self.updated_at = time.time()

        snippet = _compact_hunk_preview(rel_path, norm_current, updated_norm)
        replaced_count = count if replace_all else 1
        return (
            f"Edited '{rel_path}' ({replaced_count} replacement{'s' if replaced_count != 1 else ''} "
            f"staged in draft):\n{snippet}"
        )

    async def list_dir(self, raw_path: str = ".") -> str | None:
        """Return merged listing when staged entries touch raw_path, else None to use base."""
        from app.agent import workspace as ws_mod

        try:
            rel_dir = self.normalize_rel_path(raw_path, allow_root=True)
        except ws_mod.WorkspaceError as exc:
            return f"Error: {exc}"

        prefix = "" if rel_dir == "." else rel_dir + "/"
        relevant = {
            p: e for p, e in self.entries.items() if not prefix or p.startswith(prefix)
        }
        if not relevant and self.base_root is None:
            return None

        items: dict[str, tuple[bool, int, bool]] = {}  # name -> (is_dir, size, staged)
        if not self._use_headless():
            target = self._effective_root() if rel_dir == "." else (self._effective_root() / rel_dir)
            if target.is_dir():
                for child in target.iterdir():
                    child_rel = child.name if rel_dir == "." else f"{rel_dir}/{child.name}"
                    staged_entry = self.entries.get(child_rel)
                    if staged_entry is not None and staged_entry.deleted:
                        continue
                    is_dir = child.is_dir()
                    size = 0
                    if not is_dir:
                        try:
                            size = child.stat().st_size
                        except OSError:
                            size = 0
                    items[child.name] = (is_dir, size, False)
            elif not relevant:
                return f"Error: '{rel_dir}' is not a directory"

        for p, entry in relevant.items():
            if entry.deleted:
                tail = p[len(prefix) :]
                if "/" not in tail:
                    items.pop(tail, None)
                continue
            tail = p[len(prefix) :]
            if not tail:
                continue
            if "/" in tail:
                subdir = tail.split("/", 1)[0]
                items.setdefault(subdir, (True, 0, True))
            else:
                items[tail] = (False, len(entry.content.encode("utf-8")), not entry.is_noop)

        if not items:
            return f"'{rel_dir}' is empty"

        lines: list[str] = []
        for name, (is_dir, size, staged) in sorted(
            items.items(), key=lambda kv: (not kv[1][0], kv[0].lower())
        ):
            suffix = "/" if is_dir else ""
            size_label = f"  ({size} bytes)" if (not is_dir and size > 0) else ""
            tag = "  [staged]" if staged else ""
            lines.append(f"{name}{suffix}{size_label}{tag}")
        return "\n".join(lines[:500])

    async def grep_workspace(
        self,
        query: str,
        *,
        path: str = "",
        file_pattern: str = "",
        regex: bool = False,
        case_sensitive: bool = False,
        max_results: int = 30,
    ) -> str:
        from app.agent import workspace as ws_mod

        cleaned_query = str(query or "")
        if not cleaned_query:
            return "Error: query is required"

        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            pattern = re.compile(
                cleaned_query if regex else re.escape(cleaned_query), flags
            )
        except re.error as exc:
            return f"Error: invalid regex '{cleaned_query}': {exc}"

        try:
            rel_filter = (
                self.normalize_rel_path(path, allow_root=True)
                if str(path or "").strip()
                else "."
            )
        except ws_mod.WorkspaceError as exc:
            return f"Error: {exc}"

        limit = max(1, min(int(max_results or 30), MAX_GREP_RESULTS))
        matches: list[str] = []
        prefix = "" if rel_filter == "." else rel_filter

        def _path_matches(rel_p: str) -> bool:
            if prefix and rel_p != prefix and not rel_p.startswith(prefix + "/"):
                return False
            if file_pattern:
                base = rel_p.rsplit("/", 1)[-1]
                if not (fnmatch.fnmatch(base, file_pattern) or fnmatch.fnmatch(rel_p, file_pattern)):
                    return False
            return True

        # Pass 1: Staged draft files
        for rel_p in sorted(self.entries):
            entry = self.entries[rel_p]
            if entry.deleted or not _path_matches(rel_p):
                continue
            for idx, line in enumerate(entry.content.splitlines(), start=1):
                if pattern.search(line):
                    tag = "[draft] " if not entry.is_noop else ""
                    matches.append(f"{tag}{rel_p}:{idx}: {line[:240]}")
                    if len(matches) >= limit:
                        return "\n".join(matches)

        # Pass 2: Base workspace files (skipping any path overridden in self.entries)
        if not self._use_headless():
            root = self._effective_root()
            scan_target = root if rel_filter == "." else (root / rel_filter)
            files_to_scan: list[Path] = []
            if scan_target.is_file():
                files_to_scan.append(scan_target)
            elif scan_target.is_dir():
                for dirpath, dirnames, filenames in os.walk(scan_target):
                    dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
                    for fname in sorted(filenames):
                        files_to_scan.append(Path(dirpath) / fname)

            for file_path in files_to_scan:
                try:
                    rel_p = file_path.resolve().relative_to(root).as_posix()
                except (OSError, ValueError):
                    continue
                if rel_p in self.entries or not _path_matches(rel_p):
                    continue
                try:
                    if file_path.stat().st_size > MAX_DRAFT_FILE_BYTES:
                        continue
                    raw = file_path.read_bytes()
                except OSError:
                    continue
                if b"\x00" in raw[:4096]:
                    continue
                text = raw.decode("utf-8", errors="replace")
                for idx, line in enumerate(text.splitlines(), start=1):
                    if pattern.search(line):
                        matches.append(f"{rel_p}:{idx}: {line[:240]}")
                        if len(matches) >= limit:
                            return "\n".join(matches)

        if not matches:
            return f"No matches for '{cleaned_query}'."
        return "\n".join(matches)

    def effective_entries(self) -> list[DraftFileEntry]:
        return [
            self.entries[k]
            for k in sorted(self.entries)
            if not self.entries[k].is_noop
        ]

    def changed_files(self) -> list[str]:
        return [entry.path for entry in self.effective_entries()]

    def has_changes(self) -> bool:
        return bool(self.effective_entries())

    def compute_unified_diff(self, path_filter: str = "") -> str:
        cleaned_filter = str(path_filter or "").strip().strip("/")
        chunks: list[str] = []
        for entry in self.effective_entries():
            if cleaned_filter and entry.path != cleaned_filter and not entry.path.startswith(
                cleaned_filter + "/"
            ):
                continue
            before = (entry.base_content or "").splitlines()
            after = [] if entry.deleted else entry.content.splitlines()
            from_file = "/dev/null" if entry.base_content is None else f"a/{entry.path}"
            to_file = "/dev/null" if entry.deleted else f"b/{entry.path}"
            diff_lines = list(
                difflib.unified_diff(
                    before,
                    after,
                    fromfile=from_file,
                    tofile=to_file,
                    lineterm="",
                )
            )
            if diff_lines:
                chunks.append("\n".join(diff_lines))
        return "\n".join(chunks)

    async def apply_to_workspace(
        self, *, commit_message: str = "", push: bool = False
    ) -> str:
        from app.agent import workspace as ws_mod

        async with self._lock:
            effective = self.effective_entries()
            if not effective:
                return "No staged draft changes to apply."

            applied: list[str] = []
            outputs: list[str] = []
            for entry in effective:
                if entry.deleted:
                    res = await ws_mod.workspace_session(
                        {"action": "rm", "paths": entry.path}
                    )
                    if res.startswith("Error"):
                        return f"Error deleting '{entry.path}': {res}"
                    outputs.append(res)
                    applied.append(entry.path)
                    continue

                if self.base_root is not None:
                    target = self._effective_root() / entry.path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(entry.content, encoding="utf-8")
                    outputs.append(
                        f"Wrote {len(entry.content.encode('utf-8'))} bytes to {entry.path}"
                    )
                else:
                    res = await ws_mod.workspace_write(
                        {"path": entry.path, "content": entry.content}
                    )
                    if res.startswith("Error"):
                        return res
                    outputs.append(res)
                applied.append(entry.path)

            self.entries.clear()
            self.updated_at = time.time()

        if commit_message.strip():
            commit_res = await ws_mod.workspace_commit(
                {"message": commit_message.strip(), "paths": ",".join(applied)}
            )
            outputs.append(commit_res)
            if push and not commit_res.startswith("Error"):
                push_res = await ws_mod.workspace_push({})
                outputs.append(push_res)

        header = f"Applied {len(applied)} staged file(s): {', '.join(applied)}"
        return header + ("\n" + "\n".join(outputs) if outputs else "")


def _locate_near_match_line(content: str, needle: str) -> int | None:
    first_nonempty = next(
        (ln.strip() for ln in needle.splitlines() if ln.strip()), ""
    )
    if len(first_nonempty) < 4:
        return None
    lowered = first_nonempty.lower()
    for idx, line in enumerate(content.splitlines(), start=1):
        if lowered in line.lower():
            return idx
    return None


def _occurrence_lines(content: str, needle: str) -> list[int]:
    lines: list[int] = []
    start = 0
    while True:
        pos = content.find(needle, start)
        if pos < 0:
            break
        line_no = content.count("\n", 0, pos) + 1
        lines.append(line_no)
        start = pos + max(1, len(needle))
    return lines


def _compact_hunk_preview(path: str, before: str, after: str) -> str:
    diff = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=2,
            lineterm="",
        )
    )
    preview = "\n".join(diff[:30])
    if len(diff) > 30:
        preview += f"\n...[{len(diff) - 30} more diff lines]"
    return preview or "(whitespace-only change)"


# ---------------------------------------------------------------------------
# ContextVar & Session Registry
# ---------------------------------------------------------------------------

_active_draft_var: contextvars.ContextVar[DraftOverlay | None] = contextvars.ContextVar(
    "steve_active_draft", default=None
)
_session_drafts: OrderedDict[str, DraftOverlay] = OrderedDict()


def get_active_draft() -> DraftOverlay | None:
    return _active_draft_var.get()


@contextlib.contextmanager
def bind_draft(draft: DraftOverlay | None) -> Iterator[DraftOverlay | None]:
    token = _active_draft_var.set(draft)
    try:
        yield draft
    finally:
        _active_draft_var.reset(token)


def get_or_create_session_draft(
    session_id: str, *, base_root: Path | None = None
) -> DraftOverlay:
    key = str(session_id or "ephemeral").strip() or "ephemeral"
    existing = _session_drafts.get(key)
    if existing is not None:
        if base_root is not None:
            existing.base_root = base_root
        _session_drafts.move_to_end(key)
        return existing

    created = DraftOverlay(key, base_root=base_root)
    _session_drafts[key] = created
    while len(_session_drafts) > MAX_SESSION_DRAFTS:
        _session_drafts.popitem(last=False)
    return created


def get_session_draft(session_id: str) -> DraftOverlay | None:
    key = str(session_id or "").strip()
    return _session_drafts.get(key) if key else None


def has_staged_changes(session_id: str) -> bool:
    draft = get_session_draft(session_id)
    return bool(draft and draft.has_changes())


def discard_session_draft(session_id: str) -> int:
    key = str(session_id or "").strip()
    draft = _session_drafts.pop(key, None) if key else None
    if draft is None:
        return 0
    count = len(draft.effective_entries())
    draft.entries.clear()
    return count
