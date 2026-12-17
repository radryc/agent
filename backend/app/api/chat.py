from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from app.agent.loop import ensure_session
from app.agent.opencode import run_opencode
from app.agent.sre_flow import resolve_approval, run_turn
from app.agent.personas import (
    DEFAULT_PERSONA_ID,
    default_persona_id,
    engine_profile,
    get_persona,
    is_persona_id,
    persona_system_prompt,
    resolve_engine,
)
from app.agent.router import resolve_persona, strip_mention
from app.agent import session as session_mgr
from app.agent.workspace import fuse_mount_active, mount_root
from app.auth.api_auth import require_api_auth, require_ws_auth, resolve_ws_principal
from app.config import settings
from app.llm.client import default_profile
from app.terminal.exec import execute_command, get_terminal_manager
from app.terminal.policy import current_terminal_policy, resolve_terminal_policy
from app.models.schemas import ChatRequest

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/api/chat", dependencies=[Depends(require_api_auth)])
async def chat(req: ChatRequest):
    session_id = await ensure_session(req.session_id)
    session = await session_mgr.get_session(session_id)
    active_persona = (session or {}).get("active_persona")
    persona_id, _reason = await resolve_persona(
        requested=req.persona or "auto",
        active_persona=active_persona,
        message=req.message,
    )
    persona = get_persona(persona_id) or get_persona(default_persona_id())
    engine = await resolve_engine(persona.id)
    await session_mgr.set_active_persona(session_id, persona.id)
    processed = strip_mention(req.message) or req.message
    profile = engine_profile(engine.id) if persona.id != "otto" else default_profile()

    captured_verdict: dict | None = None
    captured_approval: dict | None = None

    async def _capture(event: dict) -> None:
        nonlocal captured_verdict, captured_approval
        if isinstance(event, dict) and event.get("type") == "verdict":
            captured_verdict = event.get("verdict")
        elif isinstance(event, dict) and event.get("type") == "approval_required":
            captured_approval = event

    result = await run_turn(
        processed,
        session_id,
        persona_id=persona.id,
        profile=profile,
        emit=_capture,
    )
    payload: dict = {
        "session_id": session_id,
        "persona": persona.id,
        "engine": engine.id,
        "message": {"role": "assistant", "content": result},
    }
    if captured_verdict is not None:
        payload["verdict"] = captured_verdict
    if captured_approval is not None:
        payload["approval_required"] = captured_approval
    return payload


@router.websocket("/ws/chat")
async def ws_chat(websocket: WebSocket):
    if not await require_ws_auth(websocket):
        return
    await websocket.accept()
    logger.info("WebSocket client connected")
    terminal_manager = get_terminal_manager()
    send_lock = asyncio.Lock()
    terminal_queue: asyncio.Queue[dict] | None = None
    terminal_sender_task: asyncio.Task | None = None
    terminal_session_id: str | None = None

    async def safe_send(message: dict):
        async with send_lock:
            await websocket.send_json(message)

    async def stop_terminal_streaming():
        nonlocal terminal_queue, terminal_sender_task, terminal_session_id
        if terminal_queue is not None and terminal_session_id:
            await terminal_manager.unsubscribe(terminal_session_id, terminal_queue)
        if terminal_sender_task:
            terminal_sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await terminal_sender_task
        terminal_queue = None
        terminal_sender_task = None
        terminal_session_id = None

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await safe_send({"type": "error", "data": "Invalid JSON"})
                continue

            msg_type = data.get("type", "")

            if msg_type == "ping":
                await safe_send({"type": "pong"})
                continue

            if msg_type == "terminal_start":
                if not settings.agent_terminal_enabled:
                    await safe_send({"type": "terminal_error", "data": "Terminal is disabled"})
                    continue
                principal = await resolve_ws_principal(websocket)
                policy = await resolve_terminal_policy(principal)
                if not policy.allowed:
                    await safe_send(
                        {
                            "type": "terminal_error",
                            "data": policy.reason or "Terminal access denied",
                        }
                    )
                    continue
                requested_session_id = await ensure_session(data.get("session_id"))
                await safe_send({"type": "session", "session_id": requested_session_id})

                await stop_terminal_streaming()
                try:
                    terminal_queue = await terminal_manager.subscribe(
                        requested_session_id,
                        policy=policy,
                    )
                except RuntimeError as exc:
                    await safe_send({"type": "terminal_error", "data": str(exc)})
                    continue
                terminal_session_id = requested_session_id

                async def sender(queue: asyncio.Queue[dict]):
                    while True:
                        msg = await queue.get()
                        await safe_send(msg)

                terminal_sender_task = asyncio.create_task(sender(terminal_queue))
                continue

            if msg_type == "terminal_input":
                if not terminal_session_id:
                    await safe_send({"type": "terminal_error", "data": "Terminal is not started"})
                    continue
                await terminal_manager.write(terminal_session_id, data.get("data", ""))
                continue

            if msg_type == "terminal_resize":
                if not terminal_session_id:
                    continue
                cols = int(data.get("cols", 0) or 0)
                rows = int(data.get("rows", 0) or 0)
                if cols > 0 and rows > 0:
                    await terminal_manager.resize(terminal_session_id, cols, rows)
                continue

            if msg_type == "terminal_signal":
                if not terminal_session_id:
                    continue
                signal_name = str(data.get("signal", "SIGINT"))
                sig = getattr(signal, signal_name, signal.SIGINT)
                await terminal_manager.signal(terminal_session_id, sig)
                continue

            if msg_type == "terminal_history":
                if not terminal_session_id:
                    continue
                await terminal_manager.add_history(terminal_session_id, str(data.get("command", "")))
                continue

            if msg_type == "exec":
                if not settings.agent_terminal_enabled:
                    await safe_send({"type": "error", "data": "Terminal execution is disabled"})
                    continue
                principal = await resolve_ws_principal(websocket)
                policy = await resolve_terminal_policy(principal)
                if not policy.allowed:
                    await safe_send(
                        {
                            "type": "error",
                            "data": policy.reason or "Terminal access denied",
                        }
                    )
                    continue
                user_message = data.get("data", "")
                session_id = data.get("session_id")
                if not user_message:
                    await safe_send({"type": "error", "data": "Empty command"})
                    continue
                session_id = await ensure_session(session_id)
                await safe_send({"type": "session", "session_id": session_id})
                policy_token = current_terminal_policy.set(policy)
                try:
                    async for msg in execute_command(user_message, session_id):
                        await safe_send(msg)
                except Exception as e:
                    logger.exception("Error executing command")
                    await safe_send({"type": "error", "data": str(e)})
                finally:
                    current_terminal_policy.reset(policy_token)
                continue

            if msg_type == "approval":
                approval_id = str(data.get("id") or "")
                approved = bool(data.get("approved"))
                req_session_id = data.get("session_id")
                result = await resolve_approval(
                    approval_id,
                    approved,
                    session_id=str(req_session_id) if req_session_id else None,
                )
                result_session = result.get("session_id")
                if result_session:
                    await safe_send({"type": "session", "session_id": result_session})
                await safe_send(
                    {
                        "type": "token",
                        "data": result.get("text", ""),
                        "session_id": result_session,
                    }
                )
                await safe_send({"type": "done", "session_id": result_session})
                continue

            if msg_type != "message":
                continue

            user_message = data.get("data", "")
            session_id = data.get("session_id")
            persona_request = _normalize_persona_request(data)

            if not user_message:
                await safe_send(
                    {"type": "error", "data": "Empty message"}
                )
                continue

            session_id = await ensure_session(session_id)

            await safe_send(
                {"type": "session", "session_id": session_id}
            )

            try:
                await _handle_agent_message(safe_send, user_message, session_id, persona_request)
            except Exception as e:
                logger.exception("Error during agent turn")
                await safe_send(
                    {"type": "error", "data": str(e), "session_id": session_id}
                )

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
    finally:
        await stop_terminal_streaming()


def _normalize_persona_request(data: dict) -> str:
    """Resolve the requested persona from the WS payload (new + legacy shapes)."""
    persona = data.get("persona")
    if persona is None:
        # Legacy clients sent agent: "local" | "opencode".
        legacy = str(data.get("agent") or "").strip().lower()
        persona = {"opencode": "steve", "local": "otto"}.get(legacy)
    if persona is None:
        return "auto"
    persona = str(persona).strip().lower()
    if persona == "auto" or is_persona_id(persona):
        return persona
    return "auto"


async def _handle_agent_message(
    send_json,
    user_message: str,
    session_id: str,
    persona_request: str,
) -> None:
    session = await session_mgr.get_session(session_id)
    active_persona = (session or {}).get("active_persona")

    persona_id, reason = await resolve_persona(
        requested=persona_request,
        active_persona=active_persona,
        message=user_message,
    )
    persona = get_persona(persona_id) or get_persona(default_persona_id())
    engine = await resolve_engine(persona.id)
    await session_mgr.set_active_persona(session_id, persona.id)

    await send_json(
        {
            "type": "persona",
            "data": persona.id,
            "name": persona.name,
            "role": persona.role,
            "avatar": persona.avatar,
            "accent": persona.accent,
            "engine": engine.id,
            "engine_label": engine.label,
            "reason": reason,
            "session_id": session_id,
        }
    )

    logger.info(
        "Routing turn to persona=%s engine=%s reason=%s session=%s",
        persona.id,
        engine.id,
        reason,
        session_id,
    )

    processed = strip_mention(user_message) or user_message

    if persona.id != "steve":
        profile = engine_profile(engine.id) if persona.id != "otto" else default_profile()
        await _stream_local(
            send_json,
            processed,
            session_id,
            persona_id=persona.id,
            profile=profile,
        )
        return

    # Steve: dispatch to the resolved coding engine.
    if engine.id == "opencode":
        if engine.available:
            await _stream_opencode(send_json, processed, session_id)
            return
        await send_json(
            {
                "type": "token",
                "data": (
                    "\n\n*OpenCode engine is unavailable "
                    f"({engine.detail}); falling back to the local model.*\n\n"
                ),
                "session_id": session_id,
            }
        )
        await _stream_local(
            send_json,
            processed,
            session_id,
            persona_id="steve",
            profile=default_profile(),
        )
        return

    profile = engine_profile(engine.id)
    await _stream_local(send_json, processed, session_id, persona_id="steve", profile=profile)


async def _stream_local(
    send_json,
    user_message: str,
    session_id: str,
    *,
    persona_id: str = DEFAULT_PERSONA_ID,
    profile: str | None = None,
):
    await run_turn(
        user_message,
        session_id,
        persona_id=persona_id,
        profile=profile or default_profile(),
        emit=send_json,
    )
    await send_json({"type": "done", "session_id": session_id})


async def _stream_opencode(send_json, user_message: str, session_id: str):
    if user_message.strip().lower() == "/help":
        await _stream_local(send_json, user_message, session_id, persona_id="steve")
        return

    from app.agent.steve_harness import load_harness_spec
    from app.llm.client import TurnStatsCollector

    collector = TurnStatsCollector()
    spec = load_harness_spec()
    sys_prompt = persona_system_prompt("steve")
    if spec.prompt_clauses:
        clauses = "\n".join(f"- {c}" for c in spec.prompt_clauses)
        sys_prompt += f"\n\nEvolved Harness Guidelines ({spec.version}):\n{clauses}"

    cwd = str(mount_root()) if fuse_mount_active() else None
    chunks: list[str] = []
    async for chunk in run_opencode(
        user_message,
        session_id,
        cwd=cwd,
        system_prompt=sys_prompt,
    ):
        chunks.append(chunk)
        await send_json(
            {"type": "token", "data": chunk, "session_id": session_id}
        )
    full_text = "".join(chunks)
    if full_text:
        collector.ensure_fallback_from_text(
            full_text, model=str(get_runtime("opencode_model") or "opencode")
        )
        await send_json(
            {
                "type": "turn_stats",
                "stats": collector.snapshot(),
                "session_id": session_id,
            }
        )
    await send_json({"type": "done", "session_id": session_id})
