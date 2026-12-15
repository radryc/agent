"""Root-confined local filesystem and approval-gated shell tools for the assistant."""

from __future__ import annotations

import asyncio
import difflib
import fnmatch
import logging
import os
import re
import shlex
import shutil
from pathlib import Path

from app.config import get_runtime, runtime_bool

logger = logging.getLogger(__name__)

_MAX_READ_LINES = 500
_MAX_SHELL_OUTPUT = 16 * 1024  # 16 KB
_DEFAULT_SHELL_TIMEOUT = 30
_MAX_SHELL_TIMEOUT = 120

# Safe read-only commands allowed without confirm=true ONLY when
# assistant_auto_approve_readonly_shell is explicitly enabled.
_SAFE_READONLY_COMMANDS: set[tuple[str, ...]] = {
    ("ls",),
    ("pwd",),
    ("cat",),
    ("rg",),
    ("grep",),
    ("head",),
    ("tail",),
    ("wc",),
    ("which",),
    ("git", "status"),
    ("git", "diff"),
    ("git", "log"),
    ("git", "branch"),
    ("python", "--version"),
    ("python3", "--version"),
}

_SHELL_METACHARS = re.compile(r"[;&|`$><\n]")


def resolve_workdir() -> Path:
    """Resolve the confinement root for local_* and shell_exec tools."""
    configured = str(get_runtime("assistant_workdir") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(os.getcwd()).resolve()


def resolve_confined_path(rel_path: str, *, root: Path | None = None) -> Path:
    """Resolve rel_path inside root, rejecting path traversal and escaping symlinks."""
    base = (root or resolve_workdir()).resolve()
    raw = str(rel_path or ".").strip() or "."
    candidate = Path(raw)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (base / candidate).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"Error: path escapes assistant_workdir ({raw})")
    return resolved


def is_safe_readonly_command(command: str) -> bool:
    """Return True if command is a simple read-only command with no shell metacharacters."""
    cmd = str(command or "").strip()
    if not cmd or _SHELL_METACHARS.search(cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens:
        return False
    if (tokens[0],) in _SAFE_READONLY_COMMANDS:
        return True
    if len(tokens) >= 2 and (tokens[0], tokens[1]) in _SAFE_READONLY_COMMANDS:
        return True
    return False


async def _tool_local_list(args: dict) -> str:
    rel = str(args.get("path", ".") or ".")
    try:
        depth = max(1, min(int(args.get("depth", 2) or 2), 5))
    except (TypeError, ValueError):
        depth = 2
    try:
        root = resolve_workdir()
        target = resolve_confined_path(rel, root=root)
    except ValueError as exc:
        return str(exc)
    if not target.exists():
        return f"Error: path does not exist: {rel}"
    if target.is_file():
        return str(target.relative_to(root))

    entries: list[str] = []
    base_depth = len(target.parts)
    for dirpath, dirnames, filenames in os.walk(target):
        cur = Path(dirpath)
        rel_depth = len(cur.parts) - base_depth
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in {"node_modules", "__pycache__", ".venv"})
        if rel_depth >= depth:
            dirnames[:] = []
        for d in dirnames:
            entries.append(f"{(cur / d).relative_to(root)}/")
        for f in sorted(filenames):
            if f.startswith("."):
                continue
            entries.append(str((cur / f).relative_to(root)))
            if len(entries) >= 200:
                entries.append("...[truncated at 200 entries]")
                return "\n".join(entries)
    return "\n".join(entries) if entries else "(empty directory)"


async def _tool_local_read(args: dict) -> str:
    rel = str(args.get("path", "") or "").strip()
    if not rel:
        return "Error: path is required"
    try:
        start_line = max(1, int(args.get("start_line", 1) or 1))
        end_line = int(args.get("end_line", start_line + 199) or (start_line + 199))
    except (TypeError, ValueError):
        return "Error: start_line and end_line must be integers"
    end_line = min(end_line, start_line + _MAX_READ_LINES - 1)
    line_numbers = str(args.get("line_numbers", True)).strip().lower() not in {"false", "0", "no"}

    try:
        target = resolve_confined_path(rel)
    except ValueError as exc:
        return str(exc)
    if not target.is_file():
        return f"Error: file not found: {rel}"
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as exc:
        return f"Error reading file: {exc}"
    selected = lines[start_line - 1 : end_line]
    if line_numbers:
        body = "\n".join(f"{i}: {line}" for i, line in enumerate(selected, start=start_line))
    else:
        body = "\n".join(selected)
    header = f"File: {rel} (lines {start_line}-{min(end_line, len(lines))} of {len(lines)})\n"
    return header + body


async def _tool_local_glob(args: dict) -> str:
    pattern = str(args.get("pattern", "") or "").strip()
    if not pattern:
        return "Error: pattern is required"
    root = resolve_workdir()
    matches: list[str] = []
    for path in sorted(root.glob(pattern)):
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                continue
            matches.append(str(resolved.relative_to(root)))
            if len(matches) >= 200:
                matches.append("...[truncated at 200 matches]")
                break
        except Exception:
            continue
    return "\n".join(matches) if matches else "No files matched."


async def _tool_local_grep(args: dict) -> str:
    pattern = str(args.get("pattern", "") or "").strip()
    if not pattern:
        return "Error: pattern is required"
    rel = str(args.get("path", ".") or ".")
    glob_filter = str(args.get("glob", "") or "").strip()
    try:
        root = resolve_workdir()
        target = resolve_confined_path(rel, root=root)
    except ValueError as exc:
        return str(exc)

    rg_bin = shutil.which("rg")
    if rg_bin:
        cmd = [rg_bin, "-n", "--no-heading", "--max-count", "50", pattern, str(target)]
        if glob_filter:
            cmd.extend(["-g", glob_filter])
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            out = stdout.decode("utf-8", errors="replace").strip()
            if not out:
                return "No matches found."
            return out[:_MAX_SHELL_OUTPUT]
        except Exception as exc:
            logger.debug("rg failed, falling back to python grep: %s", exc)

    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"Error: invalid regex: {exc}"
    hits: list[str] = []
    files = [target] if target.is_file() else target.rglob("*")
    for f in files:
        if not f.is_file():
            continue
        if any(part.startswith(".") or part in {"node_modules", "__pycache__", ".venv"} for part in f.parts):
            continue
        rel_f = str(f.relative_to(root))
        if glob_filter and not fnmatch.fnmatch(rel_f, glob_filter):
            continue
        try:
            for idx, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if regex.search(line):
                    hits.append(f"{rel_f}:{idx}:{line}")
                    if len(hits) >= 100:
                        return "\n".join(hits) + "\n...[truncated]"
        except Exception:
            continue
    return "\n".join(hits) if hits else "No matches found."


async def _tool_local_edit(args: dict) -> str:
    rel = str(args.get("path", "") or "").strip()
    old_str = args.get("old_str")
    new_str = args.get("new_str")
    if not rel or old_str is None or new_str is None:
        return "Error: path, old_str, and new_str are required"
    try:
        target = resolve_confined_path(rel)
    except ValueError as exc:
        return str(exc)
    if not target.is_file():
        return f"Error: file not found: {rel}"
    content = target.read_text(encoding="utf-8", errors="replace")
    old_s = str(old_str)
    new_s = str(new_str)
    if old_s not in content:
        return f"Error: old_str not found in {rel}"
    updated = content.replace(old_s, new_s, 1)
    diff = "".join(
        difflib.unified_diff(
            content.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
    )
    target.write_text(updated, encoding="utf-8")
    return f"Edited {rel}.\n```diff\n{diff[:8000]}\n```"


async def _tool_local_write(args: dict) -> str:
    rel = str(args.get("path", "") or "").strip()
    content = args.get("content")
    if not rel or content is None:
        return "Error: path and content are required"
    try:
        target = resolve_confined_path(rel)
    except ValueError as exc:
        return str(exc)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(content), encoding="utf-8")
    return f"Wrote {len(str(content))} bytes to {rel}."


async def _tool_shell_exec(args: dict) -> str:
    command = str(args.get("command", "") or "").strip()
    if not command:
        return "Error: command is required"
    rel_cwd = str(args.get("cwd", ".") or ".")
    try:
        cwd = resolve_confined_path(rel_cwd)
    except ValueError as exc:
        return str(exc)
    if not cwd.is_dir():
        return f"Error: cwd is not a directory: {rel_cwd}"

    confirm = str(args.get("confirm", False)).strip().lower() in {"true", "1", "yes"}
    auto_ro = runtime_bool("assistant_auto_approve_readonly_shell", default=False)
    if not confirm and not (auto_ro and is_safe_readonly_command(command)):
        return (
            f"Approval required: shell_exec mutates or executes arbitrary commands "
            f"(command={command!r}, cwd={rel_cwd!r}). Re-run with confirm=true after user approval."
        )

    try:
        timeout = max(1, min(int(args.get("timeout", _DEFAULT_SHELL_TIMEOUT) or _DEFAULT_SHELL_TIMEOUT), _MAX_SHELL_TIMEOUT))
    except (TypeError, ValueError):
        timeout = _DEFAULT_SHELL_TIMEOUT

    try:
        proc = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "-lc",
            command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=float(timeout))
    except asyncio.TimeoutError:
        return f"Error: command timed out after {timeout}s"
    except Exception as exc:
        return f"Error running command: {exc}"

    out_text = stdout.decode("utf-8", errors="replace")
    err_text = stderr.decode("utf-8", errors="replace")
    combined = out_text
    if err_text:
        combined += ("\n--- stderr ---\n" if combined else "") + err_text
    if len(combined) > _MAX_SHELL_OUTPUT:
        combined = combined[:_MAX_SHELL_OUTPUT] + "\n...[truncated]"
    return f"exit_code={proc.returncode}\n{combined}".strip()


def register_local_tools() -> None:
    from app.agent.tools import Skill, register

    register(Skill(
        name="local_list",
        category="local",
        description="List files and directories inside the configured assistant working directory.",
        parameters={"path": "Relative path (default '.')", "depth": "Max traversal depth (default 2)"},
        status_prefix="Listing files",
        handler=_tool_local_list,
    ))
    register(Skill(
        name="local_read",
        category="local",
        description="Read lines from a file inside the assistant working directory.",
        parameters={
            "path": "Relative file path",
            "start_line": "Start line (1-based, default 1)",
            "end_line": "End line (inclusive, default start+199)",
            "line_numbers": "Include line numbers (default true)",
        },
        status_prefix="Reading file",
        handler=_tool_local_read,
    ))
    register(Skill(
        name="local_glob",
        category="local",
        description="Find files matching a glob pattern inside the assistant working directory.",
        parameters={"pattern": "Glob pattern (e.g. '**/*.py')"},
        status_prefix="Searching files",
        handler=_tool_local_glob,
    ))
    register(Skill(
        name="local_grep",
        category="local",
        description="Search file contents by regex inside the assistant working directory.",
        parameters={
            "pattern": "Regex pattern to search for",
            "path": "Optional relative directory/file (default '.')",
            "glob": "Optional filename glob filter (e.g. '*.py')",
        },
        status_prefix="Searching code",
        handler=_tool_local_grep,
    ))
    register(Skill(
        name="local_edit",
        category="local",
        description="Apply a surgical string replacement to a file inside the assistant working directory.",
        parameters={
            "path": "Relative file path",
            "old_str": "Exact existing text to replace",
            "new_str": "Replacement text",
            "confirm": "Must be true to apply edit",
        },
        status_prefix="Editing file",
        mutating=True,
        handler=_tool_local_edit,
    ))
    register(Skill(
        name="local_write",
        category="local",
        description="Create or overwrite a file inside the assistant working directory.",
        parameters={
            "path": "Relative file path",
            "content": "Full file content",
            "confirm": "Must be true to write file",
        },
        status_prefix="Writing file",
        mutating=True,
        handler=_tool_local_write,
    ))
    register(Skill(
        name="shell_exec",
        category="local",
        description="Execute a bash command inside the assistant working directory (approval-gated unless read-only allowlist is enabled).",
        parameters={
            "command": "Bash command to run",
            "cwd": "Relative working directory (default '.')",
            "timeout": "Timeout in seconds (default 30, max 120)",
            "confirm": "Set true after user approval",
        },
        status_prefix="Running command",
        # Mutation gate is enforced inside _tool_shell_exec so safe read-only commands
        # can be auto-approved when assistant_auto_approve_readonly_shell=true.
        mutating=False,
        handler=_tool_shell_exec,
    ))
