#!/usr/bin/env python3
"""lagent — Terminal CLI / REPL for Strata Agent over /ws/chat."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import webbrowser
from urllib.parse import urlencode

import websockets


def _ws_url(base_url: str, token: str) -> str:
    url = base_url.rstrip("/")
    if url.startswith("https://"):
        ws = "wss://" + url[len("https://") :]
    elif url.startswith("http://"):
        ws = "ws://" + url[len("http://") :]
    else:
        ws = url
    if not ws.endswith("/ws/chat"):
        ws += "/ws/chat"
    if token:
        sep = "&" if "?" in ws else "?"
        ws += f"{sep}{urlencode({'token': token})}"
    return ws


def _osc8_link(url: str, label: str) -> str:
    return f"\033]8;;{url}\033\\{label}\033]8;;\033\\"


async def _send_turn(
    ws,
    message: str,
    *,
    session_id: str | None,
    persona: str,
    open_urls: bool,
) -> str | None:
    payload: dict = {
        "type": "message",
        "data": message,
        "persona": persona,
    }
    if session_id:
        payload["session_id"] = session_id
    await ws.send(json.dumps(payload))

    current_session = session_id
    while True:
        raw = await ws.recv()
        msg = json.loads(raw)
        mtype = msg.get("type", "")

        if mtype == "session" and msg.get("session_id"):
            current_session = str(msg["session_id"])
        elif mtype == "persona":
            label = msg.get("name") or msg.get("data") or persona
            eng = msg.get("engine_label") or msg.get("engine") or ""
            sys.stderr.write(f"\033[90m[{label}{f' · {eng}' if eng else ''}]\033[0m\n")
        elif mtype == "crew_step":
            agent = msg.get("agent_name") or msg.get("agent_id") or "subagent"
            status = msg.get("status", "")
            summary = msg.get("summary") or msg.get("task_name") or ""
            sys.stderr.write(f"\033[36m  ↳ {agent} ({status}): {summary[:120]}\033[0m\n")
        elif mtype == "open_url" and msg.get("url"):
            url = str(msg["url"])
            title = str(msg.get("title") or url)
            sys.stdout.write(f"\n🔗 {_osc8_link(url, title)} ({url})\n")
            sys.stdout.flush()
            if open_urls:
                try:
                    webbrowser.open(url)
                except Exception:
                    subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif mtype == "approval_required":
            aid = str(msg.get("id") or "")
            tool = str(msg.get("tool") or "")
            args = msg.get("args") or {}
            diff = msg.get("diff") or ""
            sys.stderr.write(f"\n\033[33m[APPROVAL REQUIRED] {tool} args={json.dumps(args)}\033[0m\n")
            if diff:
                sys.stderr.write(diff[:2000] + "\n")
            answer = input("Approve? [y/N]: ").strip().lower()
            await ws.send(
                json.dumps({
                    "type": "approval",
                    "id": aid,
                    "approved": answer in {"y", "yes"},
                    "session_id": current_session,
                })
            )
        elif mtype == "token":
            sys.stdout.write(str(msg.get("data") or ""))
            sys.stdout.flush()
        elif mtype == "error":
            sys.stderr.write(f"\n\033[31mError: {msg.get('data')}\033[0m\n")
            break
        elif mtype == "done":
            sys.stdout.write("\n")
            sys.stdout.flush()
            break
    return current_session


async def _run(args: argparse.Namespace) -> int:
    ws_endpoint = _ws_url(args.url, args.token)
    session_id: str | None = args.session or None
    persona = args.persona

    async with websockets.connect(ws_endpoint, max_size=8 * 1024 * 1024) as ws:
        if args.prompt:
            prompt = " ".join(args.prompt).strip()
            await _send_turn(
                ws,
                prompt,
                session_id=session_id,
                persona=persona,
                open_urls=args.open_urls,
            )
            return 0

        sys.stderr.write(
            f"Connected to {args.url} (persona={persona}). Commands: /new, /persona <name>, /exit\n"
        )
        while True:
            try:
                line = input(f"\n({persona})> ").strip()
            except (EOFError, KeyboardInterrupt):
                sys.stdout.write("\n")
                return 0
            if not line:
                continue
            if line in {"/exit", "/quit"}:
                return 0
            if line == "/new":
                session_id = None
                sys.stderr.write("Started new session.\n")
                continue
            if line.startswith("/persona "):
                persona = line.split(None, 1)[1].strip().lower() or "assistant"
                sys.stderr.write(f"Switched persona to '{persona}'.\n")
                continue
            session_id = await _send_turn(
                ws,
                line,
                session_id=session_id,
                persona=persona,
                open_urls=args.open_urls,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Terminal CLI for Strata Agent")
    parser.add_argument("prompt", nargs="*", help="One-shot prompt (omit for interactive REPL)")
    parser.add_argument("--url", default=os.getenv("AGENT_URL", "http://localhost:8090"), help="Backend URL")
    parser.add_argument("--token", default=os.getenv("AGENT_API_TOKEN", ""), help="API bearer token")
    parser.add_argument("--persona", default="assistant", help="Persona id (assistant|otto|steve|auto)")
    parser.add_argument("--session", default="", help="Resume an existing session ID")
    parser.add_argument("--open-urls", action="store_true", help="Automatically open open_url events in browser")
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
