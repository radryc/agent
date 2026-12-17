from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import json
import logging
import os
import re
import resource
import secrets
import signal
import struct
import termios
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel

logger = logging.getLogger("lagent-sandbox")

_ALLOWED_ENV_KEYS = frozenset(
    {
        "TERM",
        "COLORTERM",
        "LANG",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)
_ALLOWED_SIGNALS = {
    "SIGINT": signal.SIGINT,
    "SIGTERM": signal.SIGTERM,
    "SIGTSTP": signal.SIGTSTP,
    "SIGHUP": signal.SIGHUP,
    "SIGQUIT": signal.SIGQUIT,
}
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_MAX_EXEC_OUTPUT_BYTES = 256 * 1024


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass
class SandboxConfig:
    auth_required: bool
    auth_token: str
    workspace_dir: str
    workspace_mode: str
    shell: str
    home_root: str
    max_sessions: int
    idle_timeout_seconds: float
    max_nproc: int
    exec_timeout_seconds: float


def load_config() -> SandboxConfig:
    mode = (os.getenv("SANDBOX_WORKSPACE_MODE", "ro") or "ro").strip().lower()
    if mode not in {"ro", "rw"}:
        mode = "ro"
    return SandboxConfig(
        auth_required=_env_bool("SANDBOX_AUTH_REQUIRED", True),
        auth_token=(os.getenv("SANDBOX_AUTH_TOKEN") or "").strip(),
        workspace_dir=os.path.realpath(os.getenv("SANDBOX_WORKSPACE_DIR", "/workspace")),
        workspace_mode=mode,
        shell=(os.getenv("SANDBOX_SHELL") or "/bin/bash").strip() or "/bin/bash",
        home_root=os.path.realpath(os.getenv("SANDBOX_HOME_ROOT", "/tmp/sandbox-homes")),
        max_sessions=max(1, _env_int("SANDBOX_MAX_SESSIONS", 16)),
        idle_timeout_seconds=max(10.0, _env_float("SANDBOX_IDLE_TIMEOUT_SECONDS", 1800.0)),
        max_nproc=max(16, _env_int("SANDBOX_MAX_NPROC", 128)),
        exec_timeout_seconds=max(1.0, _env_float("SANDBOX_EXEC_TIMEOUT_SECONDS", 60.0)),
    )


def _extract_bearer(header_val: str | None) -> str:
    if not header_val:
        return ""
    scheme, _, token = header_val.strip().partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _is_authorized(header_val: str | None, cfg: SandboxConfig) -> bool:
    if not cfg.auth_required:
        return True
    if not cfg.auth_token:
        return False
    candidate = _extract_bearer(header_val)
    if not candidate:
        return False
    return secrets.compare_digest(candidate, cfg.auth_token)


def require_sandbox_auth(authorization: str | None = Header(default=None)) -> None:
    cfg = load_config()
    if not _is_authorized(authorization, cfg):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _sanitize_session_id(session_id: str) -> str:
    cleaned = (session_id or "").strip()
    if _SAFE_SESSION_RE.match(cleaned):
        return cleaned
    return secrets.token_hex(12)


def _resolve_workspace_cwd(requested: str | None, cfg: SandboxConfig) -> str:
    root = Path(cfg.workspace_dir).resolve()
    raw = str(requested or "").strip()
    if not raw or raw == "~":
        candidate = root
    else:
        p = Path(raw)
        candidate = (p if p.is_absolute() else (root / p))
        try:
            candidate = candidate.resolve()
        except OSError:
            candidate = root
    if candidate != root and root not in candidate.parents:
        candidate = root
    if candidate.is_dir():
        return str(candidate)
    if root.is_dir():
        return str(root)
    return cfg.home_root


def _session_home(session_id: str, cfg: SandboxConfig) -> str:
    safe_id = _sanitize_session_id(session_id)
    home = Path(cfg.home_root) / safe_id
    home.mkdir(parents=True, exist_ok=True)
    return str(home)


def _build_child_env(
    session_id: str,
    cfg: SandboxConfig,
    client_env: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Construct a clean environment with zero inherited host/container secrets."""
    home = _session_home(session_id, cfg)
    env: dict[str, str] = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": home,
        "SHELL": cfg.shell,
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "LANG": "C.UTF-8",
        "PS1": f"[sandbox:{cfg.workspace_mode} \\W]\\$ ",
        "SANDBOX_WORKSPACE_MODE": cfg.workspace_mode,
    }
    if isinstance(client_env, dict):
        for key, value in client_env.items():
            k = str(key)
            if k in _ALLOWED_ENV_KEYS and value is not None:
                sval = str(value).replace("\x00", "")
                if len(sval) <= 2048:
                    env[k] = sval
    return env


@dataclass
class PtySession:
    session_id: str
    pid: int
    fd: int
    cwd: str
    workspace_mode: str
    subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)
    output_task: asyncio.Task | None = None
    closed: bool = False
    last_active: float = field(default_factory=time.time)


class PtyManager:
    def __init__(self) -> None:
        self._sessions: dict[str, PtySession] = {}
        self._lock = asyncio.Lock()
        self._cleanup_task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._cleanup_task and not self._cleanup_task.done():
            return
        self._cleanup_task = asyncio.create_task(self._idle_loop())

    async def stop(self) -> None:
        if self._cleanup_task:
            self._cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._cleanup_task
            self._cleanup_task = None

        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()

        for session in sessions:
            await self._shutdown_session(session)

    def active_count(self) -> int:
        return sum(1 for s in self._sessions.values() if not s.closed)

    async def open_or_attach(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
        cols: int = 80,
        rows: int = 24,
        client_env: dict[str, Any] | None = None,
    ) -> PtySession:
        cfg = load_config()
        resolved_cwd = _resolve_workspace_cwd(cwd, cfg)
        child_env = _build_child_env(session_id, cfg, client_env)

        async with self._lock:
            existing = self._sessions.get(session_id)
            if existing and not existing.closed:
                existing.last_active = time.time()
                return existing
            if self.active_count() >= cfg.max_sessions:
                raise RuntimeError(f"Maximum sandbox sessions ({cfg.max_sessions}) reached")

            pid, fd = await asyncio.to_thread(
                self._spawn_pty,
                cfg.shell,
                resolved_cwd,
                child_env,
                cfg.max_nproc,
            )
            session = PtySession(
                session_id=session_id,
                pid=pid,
                fd=fd,
                cwd=resolved_cwd,
                workspace_mode=cfg.workspace_mode,
            )
            self._sessions[session_id] = session
            session.output_task = asyncio.create_task(self._read_loop(session))

        if cols > 0 and rows > 0:
            await self.resize(session, cols, rows)
        return session

    async def subscribe(self, session: PtySession) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=512)
        session.subscribers.add(q)
        session.last_active = time.time()
        return q

    async def unsubscribe(self, session: PtySession, q: asyncio.Queue[dict[str, Any]]) -> None:
        session.subscribers.discard(q)
        session.last_active = time.time()

    async def write(self, session: PtySession, data: str) -> None:
        if session.closed:
            return
        encoded = data.encode("utf-8", errors="replace")
        await asyncio.to_thread(os.write, session.fd, encoded)
        session.last_active = time.time()

    async def resize(self, session: PtySession, cols: int, rows: int) -> None:
        if session.closed or cols <= 0 or rows <= 0:
            return
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        with contextlib.suppress(OSError):
            await asyncio.to_thread(fcntl.ioctl, session.fd, termios.TIOCSWINSZ, winsize)
        session.last_active = time.time()

    async def send_signal(self, session: PtySession, signal_name: str) -> None:
        if session.closed:
            return
        sig = _ALLOWED_SIGNALS.get(signal_name.upper(), signal.SIGINT)
        with contextlib.suppress(ProcessLookupError):
            os.kill(session.pid, sig)
        session.last_active = time.time()

    async def close_if_detached(self, session: PtySession) -> None:
        if not session.subscribers and not session.closed:
            await self._shutdown_session(session)

    def _spawn_pty(
        self,
        shell: str,
        cwd: str,
        env: dict[str, str],
        max_nproc: int,
    ) -> tuple[int, int]:
        pid, fd = os.forkpty()
        if pid == 0:
            with contextlib.suppress(ValueError, OSError):
                resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            with contextlib.suppress(ValueError, OSError):
                soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
                cap = min(max_nproc, hard) if hard != resource.RLIM_INFINITY else max_nproc
                if cap > 0 and (soft == resource.RLIM_INFINITY or soft > cap):
                    resource.setrlimit(resource.RLIMIT_NPROC, (cap, hard))
            with contextlib.suppress(Exception):
                os.chdir(cwd)
            try:
                os.execvpe(shell, [shell, "-i"], env)
            except Exception:
                os._exit(127)
        return pid, fd

    async def _read_loop(self, session: PtySession) -> None:
        try:
            while not session.closed:
                try:
                    chunk = await asyncio.to_thread(os.read, session.fd, 4096)
                    if not chunk:
                        break
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        break
                    raise

                session.last_active = time.time()
                await self._broadcast(
                    session,
                    {
                        "type": "output",
                        "data": chunk.decode("utf-8", errors="replace"),
                    },
                )
                cwd = await self._read_proc_cwd(session.pid)
                if cwd and cwd != session.cwd:
                    session.cwd = cwd
                    await self._broadcast(session, {"type": "cwd", "cwd": cwd})
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception("Sandbox PTY read failed for %s", session.session_id)
            await self._broadcast(session, {"type": "error", "data": str(exc)})
        finally:
            await self._close_session(session)

    async def _close_session(self, session: PtySession) -> None:
        if session.closed:
            return
        session.closed = True

        with contextlib.suppress(OSError):
            os.close(session.fd)

        exit_code = await asyncio.to_thread(self._reap_pid, session.pid)
        await self._broadcast(session, {"type": "exit", "exit_code": exit_code})

        async with self._lock:
            current = self._sessions.get(session.session_id)
            if current is session:
                del self._sessions[session.session_id]

    async def _shutdown_session(self, session: PtySession) -> None:
        if not session.closed:
            with contextlib.suppress(ProcessLookupError):
                os.kill(session.pid, signal.SIGTERM)
            with contextlib.suppress(OSError):
                os.close(session.fd)
        if session.output_task and not session.output_task.done():
            session.output_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session.output_task
        await self._close_session(session)

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            cfg = load_config()
            now = time.time()
            stale: list[PtySession] = []
            async with self._lock:
                for session in self._sessions.values():
                    if session.subscribers:
                        continue
                    if now - session.last_active > cfg.idle_timeout_seconds:
                        stale.append(session)
            for session in stale:
                await self._shutdown_session(session)

    async def _broadcast(self, session: PtySession, msg: dict[str, Any]) -> None:
        if not session.subscribers:
            return
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in session.subscribers:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            session.subscribers.discard(q)

    async def _read_proc_cwd(self, pid: int) -> str:
        try:
            return await asyncio.to_thread(os.readlink, f"/proc/{pid}/cwd")
        except OSError:
            return ""

    def _reap_pid(self, pid: int) -> int:
        try:
            _, status_code = os.waitpid(pid, 0)
        except ChildProcessError:
            return 0
        if os.WIFEXITED(status_code):
            return os.WEXITSTATUS(status_code)
        if os.WIFSIGNALED(status_code):
            return 128 + os.WTERMSIG(status_code)
        return 0


pty_manager = PtyManager()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await pty_manager.start()
    try:
        yield
    finally:
        await pty_manager.stop()


app = FastAPI(title="Lagent Terminal Sandbox", version="0.1.0", lifespan=lifespan)


class ExecRequest(BaseModel):
    command: str
    session_id: str = "default"
    cwd: str | None = None
    env: dict[str, str] | None = None
    timeout: float | None = None


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    cfg = load_config()
    ws_path = Path(cfg.workspace_dir)
    return {
        "status": "ok",
        "workspace": cfg.workspace_dir,
        "workspace_mode": cfg.workspace_mode,
        "workspace_ready": ws_path.is_dir(),
        "active_sessions": pty_manager.active_count(),
    }


@app.post("/exec", dependencies=[Depends(require_sandbox_auth)])
async def exec_command(req: ExecRequest) -> dict[str, Any]:
    cfg = load_config()
    cmd = (req.command or "").strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="Empty command")

    cwd = _resolve_workspace_cwd(req.cwd, cfg)
    env = _build_child_env(req.session_id, cfg, req.env)
    timeout = min(req.timeout or cfg.exec_timeout_seconds, cfg.exec_timeout_seconds)

    def _preexec() -> None:
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    proc = await asyncio.create_subprocess_exec(
        cfg.shell,
        "-lc",
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=cwd,
        env=env,
        preexec_fn=_preexec,
    )
    try:
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return {
            "output": f"Command timed out after {timeout:.0f}s\n",
            "exit_code": 124,
            "cwd": cwd,
        }

    truncated = False
    if len(stdout_bytes) > _MAX_EXEC_OUTPUT_BYTES:
        stdout_bytes = stdout_bytes[:_MAX_EXEC_OUTPUT_BYTES]
        truncated = True
    text = stdout_bytes.decode("utf-8", errors="replace")
    if truncated:
        text += "\n...[output truncated]"
    return {
        "output": text,
        "exit_code": int(proc.returncode or 0),
        "cwd": cwd,
    }


@app.websocket("/ws/pty/{session_id}")
async def ws_pty(websocket: WebSocket, session_id: str) -> None:
    cfg = load_config()
    if not _is_authorized(websocket.headers.get("authorization"), cfg):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    session: PtySession | None = None
    queue: asyncio.Queue[dict[str, Any]] | None = None
    sender_task: asyncio.Task | None = None
    send_lock = asyncio.Lock()

    async def safe_send(payload: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(payload)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await safe_send({"type": "error", "data": "Invalid JSON"})
                continue

            msg_type = str(msg.get("type") or "")

            if msg_type == "open":
                if session is None:
                    try:
                        session = await pty_manager.open_or_attach(
                            session_id,
                            cwd=msg.get("cwd"),
                            cols=int(msg.get("cols") or 80),
                            rows=int(msg.get("rows") or 24),
                            client_env=msg.get("env"),
                        )
                    except Exception as exc:
                        await safe_send({"type": "error", "data": str(exc)})
                        continue

                    queue = await pty_manager.subscribe(session)

                    async def _pump(q: asyncio.Queue[dict[str, Any]]) -> None:
                        try:
                            while True:
                                item = await q.get()
                                await safe_send(item)
                        except asyncio.CancelledError:
                            pass
                        except Exception:
                            pass

                    sender_task = asyncio.create_task(_pump(queue))
                    await safe_send(
                        {
                            "type": "ready",
                            "workspace_mode": session.workspace_mode,
                            "cwd": session.cwd,
                        }
                    )
                continue

            if session is None:
                await safe_send({"type": "error", "data": "PTY session not opened"})
                continue

            if msg_type == "input":
                await pty_manager.write(session, str(msg.get("data") or ""))
            elif msg_type == "resize":
                cols = int(msg.get("cols") or 0)
                rows = int(msg.get("rows") or 0)
                await pty_manager.resize(session, cols, rows)
            elif msg_type == "signal":
                await pty_manager.send_signal(session, str(msg.get("signal") or "SIGINT"))
            elif msg_type == "close":
                await pty_manager._shutdown_session(session)
                break
    except WebSocketDisconnect:
        pass
    finally:
        if sender_task:
            sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender_task
        if session is not None and queue is not None:
            await pty_manager.unsubscribe(session, queue)
            if not session.subscribers:
                await pty_manager.close_if_detached(session)
