"""Stateless MCP authorization, invocation, and side-effect prepare/complete service."""

from __future__ import annotations

import asyncio
import json
from typing import Any


class McpInvocationService:
    """Executes MCP tool calls with per-session authorization locking and effect-ticket protocol."""

    async def authorize(
        self,
        *,
        host: Any,
        mcp: Any,
        run: dict,
        server_id: str,
        name: str,
        args: Any,
        session: Any,
    ) -> None:
        config = mcp.config(server_id)
        async with getattr(session, "authorization_lock", asyncio.Lock()):
            await session.permission(True)
            try:
                await host(
                    "authorization.request",
                    {
                        "runId": run["runId"],
                        "scope": "mcp-tool:" + json.dumps([server_id, name], ensure_ascii=True, separators=(",", ":")),
                        "server": server_id,
                        "tool": name,
                        "detail": config["name"] + " / " + name + "\n" + json.dumps(args, ensure_ascii=False)[:2000],
                    },
                    timeout=0,
                )
            finally:
                await session.permission(False)

    async def invoke(
        self,
        *,
        host: Any,
        mcp: Any,
        run: dict,
        server: str,
        name: str,
        args: Any,
        session: Any,
        authorize: bool = True,
    ) -> Any:
        config = mcp.config(server)
        if name not in config.get("effectTools", ()):
            if authorize:
                await self.authorize(host=host, mcp=mcp, run=run, server_id=server, name=name, args=args, session=session)
            return await mcp.call(server, name, args)

        await session.permission(True)
        try:
            identity = {"runId": run["runId"], "server": server, "tool": name}
            ticket = await host("mcp.effect.prepare", {**identity, "input": args}, timeout=0)
        finally:
            await session.permission(False)
        result = await mcp.call(server, name, args)
        return await host("mcp.effect.complete", {**identity, "ticket": ticket, "result": result}, timeout=0)

    def register_tools(self, registry: Any, *, host: Any, mcp: Any, run: dict, session: Any) -> None:
        for entry in mcp.tools():

            async def external(args, entry=entry):
                return await self.invoke(
                    host=host,
                    mcp=mcp,
                    run=run,
                    server=entry["server"],
                    name=entry["original"],
                    args=args,
                    session=session,
                )

            registry.register(
                entry["definition"],
                external,
                entry["limitKey"],
                entry["original"],
                protocol="mcp",
                classification=entry.get("classification", "unknown"),
                source=f"mcp:{entry['server']}",
                effect_type=entry.get("effectType"),
            )
