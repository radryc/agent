from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import ssl
import time
from typing import Any, AsyncIterator
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
import websockets

from app.config import settings
from app.security.tls import http_verify, httpx_client_kwargs
from app.terminal.policy import TerminalPolicy, mint_egress_proxy_env, resolve_sandbox_endpoint

logger = logging.getLogger(__name__)


def _to_ws_url(base_http_url: str, session_id: str) -> str:
    parts = urlsplit(base_http_url.rstrip("/"))
    scheme = "wss" if parts.scheme == "https" else "ws"
    base_path = parts.path.rstrip("/")
    path = f"{base_path}/ws/pty/{quote(session_id, safe='')}"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _ws_ssl_kwargs(ws_url: str) -> dict[str, Any]:
    if not ws_url.startswith("wss://"):
        return {}
    verify = http_verify()
    if isinstance(verify, ssl.SSLContext):
        return {"ssl": verify}
    return {}


def _sandbox_auth_headers() -> dict[str, str]:
    token = (settings.agent_terminal_sandbox_token or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _display_workspace_cwd(cwd: str) -> str:
    if not cwd:
        return "/workspace"
    return cwd


class RemoteSandboxSession:
    """Proxy handle to a PTY session running inside lagent-sandbox."""

    def __init__(
        self,
        session_id: str,
        endpoint: str,
        policy: TerminalPolicy,
        *,
        start_cwd: str = "/workspace",
    ) -> None:
        self.session_id = session_id
        self.endpoint = endpoint.rstrip("/")
        self.policy = policy
        self.start_cwd = start_cwd or "/workspace"
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.closed = False
        self.last_active = time.time()
        self.cwd = self.start_cwd
        self._ws: Any = None
        self._pump_task: asyncio.Task | None = None
        self._connect_lock = asyncio.Lock()
        self._scrollback: list[str] = []
        self._scrollback_bytes = 0
        self._max_scrollback_bytes = 32 * 1024

    def _append_scrollback(self, text: str) -> None:
        if not text:
            return
        self._scrollback.append(text)
        self._scrollback_bytes += len(text)
        while self._scrollback_bytes > self._max_scrollback_bytes and self._scrollback:
            removed = self._scrollback.pop(0)
            self._scrollback_bytes -= len(removed)

    def replay_output(self) -> str:
        return "".join(self._scrollback)

    async def connect(self) -> None:
        async with self._connect_lock:
            if self._ws is not None and not self.closed:
                return
            ws_url = _to_ws_url(self.endpoint, self.session_id)
            headers = _sandbox_auth_headers()
            ssl_kwargs = _ws_ssl_kwargs(ws_url)
            self._ws = await websockets.connect(
                ws_url,
                additional_headers=headers or None,
                open_timeout=10,
                **ssl_kwargs,
            )
            env = mint_egress_proxy_env(self.policy, self.session_id)
            await self._ws.send(
                json.dumps(
                    {
                        "type": "open",
                        "cwd": self.start_cwd,
                        "cols": 80,
                        "rows": 24,
                        "env": env,
                    }
                )
            )
            self._pump_task = asyncio.create_task(self._pump())

    async def write(self, data: str) -> None:
        if self.closed or self._ws is None:
            return
        try:
            await self._ws.send(json.dumps({"type": "input", "data": data}))
            self.last_active = time.time()
        except Exception as exc:
            logger.warning("Failed writing to sandbox PTY %s: %s", self.session_id, exc)
            self.closed = True

    async def resize(self, cols: int, rows: int) -> None:
        if self.closed or self._ws is None or cols <= 0 or rows <= 0:
            return
        await self._ws.send(json.dumps({"type": "resize", "cols": cols, "rows": rows}))
        self.last_active = time.time()

    async def signal(self, sig_name: str) -> None:
        if self.closed or self._ws is None:
            return
        await self._ws.send(json.dumps({"type": "signal", "signal": sig_name}))
        self.last_active = time.time()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.send(json.dumps({"type": "close"}))
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
        if self._pump_task and not self._pump_task.done():
            self._pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump_task

    async def _pump(self) -> None:
        exit_emitted = False
        try:
            assert self._ws is not None
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                mtype = msg.get("type")
                self.last_active = time.time()
                if mtype == "ready":
                    if msg.get("cwd"):
                        self.cwd = str(msg["cwd"])
                        await self._broadcast(
                            {
                                "type": "terminal_cwd",
                                "session_id": self.session_id,
                                "cwd": _display_workspace_cwd(self.cwd),
                            }
                        )
                elif mtype == "output":
                    text = str(msg.get("data") or "")
                    self._append_scrollback(text)
                    await self._broadcast(
                        {
                            "type": "terminal_output",
                            "session_id": self.session_id,
                            "data": text,
                        }
                    )
                elif mtype == "cwd":
                    self.cwd = str(msg.get("cwd") or self.cwd)
                    await self._broadcast(
                        {
                            "type": "terminal_cwd",
                            "session_id": self.session_id,
                            "cwd": _display_workspace_cwd(self.cwd),
                        }
                    )
                elif mtype == "exit":
                    exit_emitted = True
                    await self._broadcast(
                        {
                            "type": "terminal_exit",
                            "session_id": self.session_id,
                            "exit_code": int(msg.get("exit_code") or 0),
                        }
                    )
                    break
                elif mtype == "error":
                    await self._broadcast(
                        {
                            "type": "terminal_error",
                            "session_id": self.session_id,
                            "data": str(msg.get("data") or "Sandbox error"),
                        }
                    )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Remote sandbox stream ended for %s: %s", self.session_id, exc)
            await self._broadcast(
                {
                    "type": "terminal_error",
                    "session_id": self.session_id,
                    "data": f"Sandbox connection closed: {exc}",
                }
            )
        finally:
            self.closed = True
            if not exit_emitted:
                await self._broadcast(
                    {
                        "type": "terminal_exit",
                        "session_id": self.session_id,
                        "exit_code": 0,
                    }
                )
            if self._ws is not None:
                with contextlib.suppress(Exception):
                    await self._ws.close()
                self._ws = None

    async def _broadcast(self, msg: dict[str, Any]) -> None:
        if not self.subscribers:
            return
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in self.subscribers:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self.subscribers.discard(q)


async def execute_remote_command(
    command: str,
    session_id: str,
    policy: TerminalPolicy,
) -> AsyncIterator[dict[str, Any]]:
    """Run a one-shot command inside the configured sandbox via POST /exec."""
    endpoint = resolve_sandbox_endpoint(policy.workspace_mode)
    if not endpoint:
        yield {
            "type": "exec_output",
            "data": "Terminal sandbox is not configured\n",
        }
        yield {"type": "exec_done", "exit_code": 1}
        return

    env = mint_egress_proxy_env(policy, session_id)
    headers = _sandbox_auth_headers()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(65.0, connect=5.0),
            headers=headers,
            **httpx_client_kwargs(),
        ) as client:
            resp = await client.post(
                f"{endpoint}/exec",
                json={
                    "command": command,
                    "session_id": session_id,
                    "env": env,
                },
            )
    except Exception as exc:
        yield {"type": "exec_output", "data": f"Sandbox error: {exc}\n"}
        yield {"type": "exec_done", "exit_code": 1}
        return

    if resp.status_code != 200:
        yield {
            "type": "exec_output",
            "data": f"Sandbox exec failed (HTTP {resp.status_code}): {resp.text[:300]}\n",
        }
        yield {"type": "exec_done", "exit_code": 1}
        return

    data = resp.json()
    output = str(data.get("output") or "")
    if output:
        yield {"type": "exec_output", "data": output}
    if data.get("cwd"):
        yield {"type": "exec_cwd", "cwd": _display_workspace_cwd(str(data["cwd"]))}
    yield {"type": "exec_done", "exit_code": int(data.get("exit_code") or 0)}
