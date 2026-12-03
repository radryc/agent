from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from pathlib import Path

from app.config import get_runtime
from app.auth.oidc import oidc

logger = logging.getLogger(__name__)

DEFAULT_MOUNT = "/workspace"
DEFAULT_OVERLAY = "/data/monofs-overlay"

SESSION_STATUS_TIMEOUT = 15.0
SESSION_QUICK_TIMEOUT = 30.0
SESSION_COMMIT_TIMEOUT = 120.0
SESSION_PUSH_TIMEOUT = 570.0  # CLI uses a 10 minute socket timeout for push
MAX_READ_BYTES = 120_000
MAX_LIST_ENTRIES = 500


class WorkspaceError(Exception):
    """Raised for sandbox/availability violations in workspace tools."""


def mount_root() -> Path:
    return Path(str(get_runtime("monofs_mount") or DEFAULT_MOUNT)).expanduser()


def overlay_dir() -> Path:
    configured = str(get_runtime("monofs_overlay") or "").strip()
    if not configured:
        configured = (
            os.getenv("MONOFS_OVERLAY_DIR")
            or os.getenv("MONOFS_OVERLAY")
            or DEFAULT_OVERLAY
        )
    return Path(configured).expanduser()


def router_addr() -> str:
    return str(get_runtime("monofs_router") or "").strip()


def session_socket() -> Path:
    return overlay_dir() / "session.sock"


def fuse_mount_active() -> bool:
    """True only when the MonoFS FUSE mount is actually mounted."""
    try:
        return os.path.ismount(mount_root())
    except OSError:
        return False


def mount_active() -> bool:
    """True when a MonoFS mount (or its session socket) is available."""
    return fuse_mount_active() or session_socket().exists()


def headless_active() -> bool:
    """True when the session socket is available but the FUSE mount is not."""
    return not fuse_mount_active() and session_socket().exists()


def workspace_snapshot() -> dict:
    """Cheap, side-effect-free status used by the settings/status APIs."""
    root = mount_root()
    return {
        "mount": str(root),
        "overlay": str(overlay_dir()),
        "router": router_addr(),
        "mounted": mount_active(),
        "headless": headless_active(),
        "socket": session_socket().exists(),
        "writable": mount_active(),
    }


def _is_confirmed(args: dict) -> bool:
    value = args.get("confirm", False)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on", "confirm", "approved"}


def _truncate(text: str, max_len: int = 8000) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + "\n...[truncated]"


def _resolve_path(rel: str, *, default: str = ".") -> Path:
    """Resolve a workspace-relative path, refusing anything outside the mount root."""
    root = mount_root()
    root_resolved = root.resolve()

    cleaned = str(rel or default).strip() or default
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = root_resolved / cleaned

    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise WorkspaceError(f"cannot resolve path '{cleaned}': {exc}") from exc

    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise WorkspaceError(
            f"path '{cleaned}' escapes the MonoFS workspace root ({root_resolved})"
        )
    return resolved


def _relative(path: Path) -> str:
    try:
        return str(path.relative_to(mount_root().resolve()))
    except ValueError:
        return str(path)


async def _run_session(args: list[str], timeout: float = SESSION_QUICK_TIMEOUT) -> str:
    """Run the monofs-session CLI against the configured overlay socket."""
    if not session_socket().exists():
        raise WorkspaceError(
            "MonoFS workspace is not active (no session socket at "
            f"{session_socket()}). Configure MONOFS_ROUTER and ensure monofs-client is running."
        )

    env = {**os.environ, "MONOFS_OVERLAY_DIR": str(overlay_dir())}
    token = await oidc.get_token()
    if token:
        env["MONOFS_TOKEN"] = token
    proc = await asyncio.create_subprocess_exec(
        "monofs-session",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise WorkspaceError(f"monofs-session {' '.join(args)} timed out after {timeout}s")
    out = stdout.decode("utf-8", errors="replace").strip()
    err = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = "\n".join(part for part in (err, out) if part)
        return f"Error (exit {proc.returncode}):\n{detail}"
    return out or "(empty output)"


async def _socket_fs_call(action: str, timeout: float = SESSION_QUICK_TIMEOUT, **fields) -> dict:
    """Send one filesystem request to the monofs-client session socket."""
    socket_path = session_socket()
    if not socket_path.exists():
        raise WorkspaceError(
            "MonoFS workspace is not active (no session socket at "
            f"{socket_path}). Configure MONOFS_ROUTER and start monofs-client with --writable or --headless."
        )

    payload = {"action": action, **fields}
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(socket_path)), timeout=5
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise WorkspaceError(f"cannot connect to MonoFS session socket: {exc}") from exc

    try:
        writer.write(json.dumps(payload).encode("utf-8") + b"\n")
        await writer.drain()
        raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise WorkspaceError(f"monofs-session {action} timed out after {timeout}s") from exc
    except OSError as exc:
        raise WorkspaceError(f"monofs-session {action} failed: {exc}") from exc
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    try:
        response = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(f"invalid response from monofs-client: {exc}") from exc
    if not response.get("success"):
        raise WorkspaceError(response.get("error") or f"{action} failed")
    return response


# ---------------------------------------------------------------------------
# Tool handlers (registered in tools.py)
# ---------------------------------------------------------------------------

async def workspace_status(args: dict) -> str:
    snapshot = workspace_snapshot()
    mode = "headless (session socket)" if snapshot["headless"] else "fuse mount"
    lines = [
        f"Mount: {snapshot['mount']}",
        f"Overlay: {snapshot['overlay']}",
        f"Router: {snapshot['router'] or '(not configured)'}",
        f"Mode: {mode}",
        f"Active: {'yes' if snapshot['mounted'] else 'no'}",
    ]
    if not snapshot["socket"]:
        lines.append(
            "Session socket not found. Steve cannot edit/commit/push until the MonoFS "
            "workspace client is running (set MONOFS_ROUTER and restart the backend)."
        )
        return "\n".join(lines)
    try:
        lines.append("")
        lines.append(await _run_session(["status"], timeout=SESSION_STATUS_TIMEOUT))
    except WorkspaceError as exc:
        lines.append(str(exc))
    return _truncate("\n".join(lines))


async def workspace_list(args: dict) -> str:
    from app.agent import steve_draft

    raw = str(args.get("path", ".")).strip() or "."
    active_draft = steve_draft.get_active_draft()
    if active_draft is not None:
        merged = await active_draft.list_dir(raw)
        if merged is not None:
            return _truncate(merged)

    if headless_active():
        try:
            response = await _socket_fs_call("list", path=raw)
        except WorkspaceError as exc:
            return f"Error: {exc}"
        entries = response.get("entries") or []
        if not entries:
            return f"'{raw}' is empty"
        try:
            ordered = sorted(
                entries,
                key=lambda entry: (
                    not bool(entry.get("is_dir")),
                    str(entry.get("name", "")).lower(),
                ),
            )
        except (TypeError, AttributeError):
            ordered = entries

        lines: list[str] = []
        for entry in ordered:
            if len(lines) >= MAX_LIST_ENTRIES:
                lines.append("...[truncated]")
                break
            suffix = "/" if entry.get("is_dir") else ""
            size = ""
            if not entry.get("is_dir") and int(entry.get("size") or 0) > 0:
                size = f"  ({int(entry['size'])} bytes)"
            lines.append(f"{entry.get('name', '')}{suffix}{size}")
        return _truncate("\n".join(lines))

    try:
        target = _resolve_path(raw)
    except WorkspaceError as exc:
        return f"Error: {exc}"
    if not target.is_dir():
        return f"Error: '{_relative(target)}' is not a directory"

    entries: list[str] = []
    try:
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if len(entries) >= MAX_LIST_ENTRIES:
                entries.append("...[truncated]")
                break
            suffix = "/" if entry.is_dir() else ""
            size = ""
            if entry.is_file():
                try:
                    size = f"  ({entry.stat().st_size} bytes)"
                except OSError:
                    size = ""
            entries.append(f"{entry.name}{suffix}{size}")
    except OSError as exc:
        return f"Error listing '{_relative(target)}': {exc}"

    if not entries:
        return f"'{_relative(target)}' is empty"
    return _truncate("\n".join(entries))


def _to_optional_int(val: object) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _to_bool_flag(val: object, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in {"1", "true", "yes", "y", "on"}


def _format_ranged_text(
    rel_label: str,
    text: str,
    *,
    start_line: int | None,
    end_line: int | None,
    line_numbers: bool,
) -> str:
    if start_line is None and end_line is None and not line_numbers:
        return text
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return f"[{rel_label} · empty file]" if line_numbers else ""
    s = max(1, start_line) if start_line is not None else 1
    if s > total:
        return f"Error: start_line {s} exceeds file length ({total} lines in '{rel_label}')"
    e = end_line if end_line is not None else min(total, s + 499)
    e = max(s, min(total, e, s + 499))
    selected = lines[s - 1 : e]
    width = max(4, len(str(e)))
    body = (
        "\n".join(f"{idx:>{width}} | {line}" for idx, line in enumerate(selected, start=s))
        if line_numbers
        else "\n".join(selected)
    )
    out = f"[{rel_label} · lines {s}-{e} of {total}]\n{body}"
    if e < total and end_line is None:
        out += f"\n...[{total - e} more lines; pass start_line={e + 1} to continue]"
    return out


async def workspace_read(args: dict) -> str:
    from app.agent import steve_draft

    raw = str(args.get("path", "")).strip()
    if not raw:
        return "Error: path is required"

    start_line = _to_optional_int(args.get("start_line"))
    end_line = _to_optional_int(args.get("end_line"))
    line_numbers = _to_bool_flag(args.get("line_numbers"), default=False)
    max_bytes = _to_optional_int(args.get("max_bytes")) or MAX_READ_BYTES
    max_bytes = max(1024, min(max_bytes, 512_000))

    active_draft = steve_draft.get_active_draft()
    if active_draft is not None:
        return await active_draft.read_file(
            raw,
            start_line=start_line,
            end_line=end_line,
            line_numbers=line_numbers,
            max_bytes=max_bytes,
        )

    if headless_active():
        try:
            stat_response = await _socket_fs_call("stat", path=raw)
            stat = stat_response.get("stat") or {}
            if stat.get("is_dir"):
                return f"Error: '{raw}' is a directory"
            read_response = await _socket_fs_call(
                "read", path=raw, offset=0, size=max_bytes
            )
        except WorkspaceError as exc:
            return f"Error: {exc}"
        data = base64.b64decode(read_response.get("content") or "")
        total = int(stat.get("size") or len(data))
        truncated = total > len(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return (
                f"'{raw}' appears to be binary ({total} bytes). "
                "Reading binary files is not supported."
            )
        text = _format_ranged_text(
            raw,
            text,
            start_line=start_line,
            end_line=end_line,
            line_numbers=line_numbers,
        )
        if truncated and start_line is None and end_line is None:
            text += f"\n...[truncated at {len(data)} bytes of {total}]"
        return text

    try:
        target = _resolve_path(raw)
    except WorkspaceError as exc:
        return f"Error: {exc}"
    if not target.is_file():
        return f"Error: '{_relative(target)}' is not a file"
    try:
        data = target.read_bytes()
    except OSError as exc:
        return f"Error reading '{_relative(target)}': {exc}"

    truncated = len(data) > max_bytes
    chunk = data[:max_bytes]
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        return (
            f"'{_relative(target)}' appears to be binary ({len(data)} bytes). "
            "Reading binary files is not supported."
        )
    text = _format_ranged_text(
        _relative(target),
        text,
        start_line=start_line,
        end_line=end_line,
        line_numbers=line_numbers,
    )
    if truncated and start_line is None and end_line is None:
        text += f"\n...[truncated at {max_bytes} bytes of {len(data)}]"
    return text


async def workspace_write(args: dict) -> str:
    from app.agent import steve_draft

    raw = str(args.get("path", "")).strip()
    content = args.get("content")
    if not raw:
        return "Error: path is required"
    if content is None:
        return "Error: content is required"
    if not isinstance(content, str):
        content = str(content)

    create_dirs = str(args.get("create_dirs", "true")).strip().lower() not in {"false", "0", "no"}

    active_draft = steve_draft.get_active_draft()
    if active_draft is not None and not _to_bool_flag(args.get("_bypass_draft"), default=False):
        return await active_draft.write_file(raw, content, create_dirs=create_dirs)

    if headless_active():
        try:
            existing = None
            try:
                stat_response = await _socket_fs_call("stat", path=raw)
                existing = stat_response.get("stat")
            except WorkspaceError:
                existing = None
            if existing and existing.get("is_dir"):
                return f"Error: '{raw}' is a directory"
            if not create_dirs:
                parent = raw.strip("/").rsplit("/", 1)[0] if "/" in raw.strip("/") else ""
                if parent:
                    try:
                        await _socket_fs_call("stat", path=parent)
                    except WorkspaceError:
                        return f"Error: parent directory of '{raw}' does not exist"
            payload = content.encode("utf-8")
            await _socket_fs_call(
                "write",
                path=raw,
                content=base64.b64encode(payload).decode("ascii"),
                create_parents=create_dirs,
            )
        except WorkspaceError as exc:
            return f"Error: {exc}"
        state = "updated" if existing else "created"
        return f"Wrote {len(payload)} bytes to {raw} ({state})"

    try:
        target = _resolve_path(raw)
    except WorkspaceError as exc:
        return f"Error: {exc}"

    existed = target.exists()
    try:
        if create_dirs:
            target.parent.mkdir(parents=True, exist_ok=True)
        elif not target.parent.is_dir():
            return f"Error: parent directory of '{_relative(target)}' does not exist"
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"Error writing '{_relative(target)}': {exc}"

    state = "updated" if existed else "created"
    return f"Wrote {len(content.encode('utf-8'))} bytes to {_relative(target)} ({state})"


async def workspace_edit(args: dict) -> str:
    """Surgical search-and-replace on a workspace or staged draft file."""
    from app.agent import steve_draft

    raw = str(args.get("path", "")).strip()
    old_str = args.get("old_str")
    new_str = args.get("new_str")
    if not raw:
        return "Error: path is required"
    if old_str is None:
        return "Error: old_str is required"
    if new_str is None:
        return "Error: new_str is required"
    if not isinstance(old_str, str):
        old_str = str(old_str)
    if not isinstance(new_str, str):
        new_str = str(new_str)
    replace_all = _to_bool_flag(args.get("replace_all"), default=False)

    active_draft = steve_draft.get_active_draft()
    if active_draft is not None:
        return await active_draft.edit_file(
            raw, old_str, new_str, replace_all=replace_all
        )

    # Direct (confirmed) edit outside a draft overlay
    temp_draft = steve_draft.DraftOverlay("direct-edit")
    res = await temp_draft.edit_file(raw, old_str, new_str, replace_all=replace_all)
    if res.startswith("Error:"):
        return res
    entry = next(iter(temp_draft.entries.values()))
    write_res = await workspace_write(
        {"path": entry.path, "content": entry.content, "_bypass_draft": True}
    )
    if write_res.startswith("Error:"):
        return write_res
    return f"{write_res}\n{res}"


async def workspace_grep(args: dict) -> str:
    """Search staged draft edits and local workspace files."""
    from app.agent import steve_draft

    query = str(args.get("query", ""))
    path = str(args.get("path", "")).strip()
    file_pattern = str(args.get("file_pattern", "")).strip()
    regex = _to_bool_flag(args.get("regex"), default=False)
    case_sensitive = _to_bool_flag(args.get("case_sensitive"), default=False)
    max_results = _to_optional_int(args.get("max_results")) or 30

    active_draft = steve_draft.get_active_draft() or steve_draft.DraftOverlay("ephemeral-grep")
    return await active_draft.grep_workspace(
        query,
        path=path,
        file_pattern=file_pattern,
        regex=regex,
        case_sensitive=case_sensitive,
        max_results=max_results,
    )


async def workspace_apply_draft(args: dict) -> str:
    """Apply staged session draft edits to the MonoFS workspace."""
    from app.agent import steve_draft

    session_id = str(args.get("session_id", "")).strip()
    draft = (
        steve_draft.get_session_draft(session_id)
        if session_id
        else steve_draft.get_active_draft()
    )
    if draft is None or not draft.has_changes():
        return "No staged draft changes to apply."
    commit_message = str(args.get("commit_message", "")).strip()
    push = _to_bool_flag(args.get("push"), default=False)
    return _truncate(
        await draft.apply_to_workspace(commit_message=commit_message, push=push)
    )


async def workspace_diff(args: dict) -> str:
    from app.agent import steve_draft

    path = str(args.get("path", "")).strip()
    active_draft = steve_draft.get_active_draft()
    draft_diff = ""
    if active_draft is not None and active_draft.has_changes():
        draft_diff = active_draft.compute_unified_diff(path)

    cmd = ["diff"]
    if path:
        if headless_active():
            path = path.strip("/")
        else:
            try:
                path = _relative(_resolve_path(path))
            except WorkspaceError as exc:
                return f"Error: {exc}"
        cmd.append(path)
    try:
        session_diff = await _run_session(cmd, timeout=SESSION_QUICK_TIMEOUT)
    except WorkspaceError as exc:
        if draft_diff:
            return _truncate(draft_diff)
        if active_draft is not None:
            return "(empty output)"
        return f"Error: {exc}"

    if draft_diff:
        if session_diff and session_diff != "(empty output)" and not session_diff.startswith("Error"):
            return _truncate(f"{draft_diff}\n\n{session_diff}")
        return _truncate(draft_diff)
    return _truncate(session_diff)


_SESSION_ACTIONS = {
    "start": ("start", [], []),
    "add": ("add", [], ["paths"]),
    "rm": ("rm", [], ["paths"]),
    "discard": ("discard", [], []),
    "log": ("log", [], []),
    "refs": ("refs", [], []),
    "status": ("status", [], []),
    "branch_show": ("branch", ["show"], []),
    "branch_create": ("branch", ["create"], ["name"]),
    "branch_switch": ("branch", ["switch"], ["name"]),
}


async def workspace_session(args: dict) -> str:
    action = str(args.get("action", "")).strip().lower()
    if action not in _SESSION_ACTIONS:
        return f"Error: action must be one of: {', '.join(sorted(_SESSION_ACTIONS))}"
    if action == "discard" and not _is_confirmed(args):
        return (
            "Error: 'discard' destroys all local workspace changes and is irreversible.\n"
            "Ask the user for approval, then re-run with confirm=true."
        )

    subcommand, literals, required = _SESSION_ACTIONS[action]
    cmd = [subcommand, *literals]
    for field in required:
        value = str(args.get(field, "")).strip()
        if not value:
            return f"Error: '{field}' is required for action '{action}'"
        if field == "paths":
            paths = [p.strip() for p in value.split(",") if p.strip()]
            if not paths:
                return f"Error: '{field}' is required for action '{action}'"
            cmd.extend(paths)
        else:
            cmd.append(value)
    try:
        return _truncate(await _run_session(cmd, timeout=SESSION_QUICK_TIMEOUT))
    except WorkspaceError as exc:
        return f"Error: {exc}"


async def workspace_commit(args: dict) -> str:
    message = str(args.get("message", "")).strip()
    if not message:
        return "Error: message is required"

    try:
        lines: list[str] = []
        paths_raw = str(args.get("paths", "")).strip()
        if paths_raw:
            paths = [p.strip() for p in paths_raw.split(",") if p.strip()]
            lines.append(await _run_session(["add", *paths], timeout=SESSION_QUICK_TIMEOUT))
            lines.append("")
        lines.append(await _run_session(["commit", "--message", message], timeout=SESSION_COMMIT_TIMEOUT))
        lines.append("")
        lines.append(await _run_session(["status"], timeout=SESSION_STATUS_TIMEOUT))
        return _truncate("\n".join(lines))
    except WorkspaceError as exc:
        return f"Error: {exc}"


async def workspace_push(args: dict) -> str:
    try:
        result = await _run_session(["push"], timeout=SESSION_PUSH_TIMEOUT)
        refs = await _run_session(["refs"], timeout=SESSION_STATUS_TIMEOUT)
        return _truncate(f"{result}\n\n{refs}")
    except WorkspaceError as exc:
        return f"Error: {exc}"
