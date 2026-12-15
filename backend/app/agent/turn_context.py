"""Per-turn execution context shared across tools, web actions, memory, and subagents."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Awaitable, Callable

EventSink = Callable[[dict], Awaitable[None]]


@dataclass
class TurnContext:
    session_id: str = ""
    persona_id: str = "assistant"
    profile: str = "local"
    emit: EventSink | None = None
    allowed_tools: set[str] | None = None
    subagent_depth: int = 0
    saw_untrusted_web: bool = False


_turn_ctx: ContextVar[TurnContext | None] = ContextVar("turn_context", default=None)


def get_turn_context() -> TurnContext | None:
    return _turn_ctx.get()


@contextmanager
def bind_turn_context(ctx: TurnContext):
    token = _turn_ctx.set(ctx)
    try:
        yield ctx
    finally:
        _turn_ctx.reset(token)


async def emit_turn_event(event: dict) -> bool:
    """Emit a WebSocket/UI event on the active turn's sink if bound."""
    ctx = _turn_ctx.get()
    if ctx is None or ctx.emit is None:
        return False
    payload = dict(event)
    if ctx.session_id and "session_id" not in payload:
        payload["session_id"] = ctx.session_id
    try:
        await ctx.emit(payload)
        return True
    except Exception:
        return False


def mark_untrusted_web_seen() -> None:
    ctx = _turn_ctx.get()
    if ctx is not None:
        ctx.saw_untrusted_web = True
