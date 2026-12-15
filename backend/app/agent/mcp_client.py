"""Optional MCP client that registers external MCP server tools as mcp__<server>__<tool>."""

from __future__ import annotations

import json
import logging

from app.config import get_runtime

logger = logging.getLogger(__name__)

_registered_mcp_tools: list[str] = []


def parse_mcp_servers_config() -> dict[str, dict]:
    raw = str(get_runtime("mcp_servers_json") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k).strip(): v for k, v in data.items() if isinstance(v, dict)}
    except json.JSONDecodeError:
        logger.warning("Invalid mcp_servers_json configuration")
    return {}


async def init_mcp_servers() -> list[str]:
    """Connect to configured MCP servers and register their tools. Graceful no-op if unconfigured."""
    servers = parse_mcp_servers_config()
    if not servers:
        return []

    try:
        from mcp import ClientSession, StdioServerParameters  # type: ignore
        from mcp.client.stdio import stdio_client  # type: ignore
    except ImportError:
        logger.warning("mcp_servers_json is configured, but the 'mcp' Python SDK is not installed.")
        return []

    from app.agent.tools import Skill, register

    registered: list[str] = []
    for server_name, cfg in servers.items():
        transport = str(cfg.get("transport") or "stdio").strip().lower()
        require_approval = bool(cfg.get("require_approval", True))
        if transport != "stdio":
            logger.info("Skipping MCP server %s (transport=%s not yet connected)", server_name, transport)
            continue
        cmd = cfg.get("command") or []
        if not isinstance(cmd, list) or not cmd:
            continue
        params = StdioServerParameters(
            command=str(cmd[0]),
            args=[str(a) for a in cmd[1:]],
            env=cfg.get("env") if isinstance(cfg.get("env"), dict) else None,
        )
        try:
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    for tool in getattr(listed, "tools", []) or []:
                        tool_name = f"mcp__{server_name}__{tool.name}"
                        schema = getattr(tool, "inputSchema", {}) or {}
                        props = schema.get("properties") if isinstance(schema, dict) else {}
                        param_map = {
                            str(k): str((v or {}).get("description", ""))
                            for k, v in (props or {}).items()
                        }

                        async def _make_handler(p=params, remote_name=tool.name):
                            async def _call(args: dict) -> str:
                                clean_args = {k: v for k, v in (args or {}).items() if k != "confirm"}
                                async with stdio_client(p) as (r, w):
                                    async with ClientSession(r, w) as s:
                                        await s.initialize()
                                        res = await s.call_tool(remote_name, clean_args)
                                        parts = [getattr(c, "text", str(c)) for c in (getattr(res, "content", []) or [])]
                                        return "\n".join(parts) or str(res)

                            return _call

                        handler = await _make_handler()
                        register(Skill(
                            name=tool_name,
                            category="mcp",
                            description=str(getattr(tool, "description", "") or f"MCP tool {tool.name} on {server_name}"),
                            parameters=param_map,
                            status_prefix=f"Calling {server_name}:{tool.name}",
                            mutating=require_approval,
                            handler=handler,
                        ))
                        registered.append(tool_name)
                        _registered_mcp_tools.append(tool_name)
        except Exception as exc:
            logger.warning("Failed to initialize MCP server '%s': %s", server_name, exc)

    return registered
