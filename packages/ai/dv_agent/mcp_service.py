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
            result = await mcp.call(server, name, args)
        else:
            await session.permission(True)
            try:
                identity = {"runId": run["runId"], "server": server, "tool": name}
                ticket = await host("mcp.effect.prepare", {**identity, "input": args}, timeout=0)
            finally:
                await session.permission(False)
            result = await mcp.call(server, name, args)
            result = await host("mcp.effect.complete", {**identity, "ticket": ticket, "result": result}, timeout=0)
        return await self._register_mcp_resources(host=host, run=run, server=server, config=config, result=result)

    async def _register_mcp_resources(self, *, host: Any, run: dict, server: str, config: dict, result: Any) -> Any:
        if not callable(host) or not isinstance(result, dict):
            return result
        content_blocks = result.get("content") if isinstance(result.get("content"), list) else []
        structured = result.get("structuredContent")
        registered: list[dict] = []
        account = str(config.get("account") or config.get("profileId") or "")
        run_id = str(run.get("runId") or "")
        try:
            for idx, block in enumerate(content_blocks):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "resource_link" and isinstance(block.get("uri"), str):
                    uri = block["uri"].strip()
                    res = await host("resource.register", {
                        "runId": run_id,
                        "provider": "external_mcp",
                        "sourceKey": f"mcp:{server}:{account}:{uri}",
                        "name": str(block.get("name") or uri.rsplit("/", 1)[-1] or "resource"),
                        "mimeType": str(block.get("mimeType") or "application/octet-stream"),
                        "capabilities": ["read", "mount"],
                        "status": "pending",
                        "trustLevel": "unverified_external",
                        "hostSaved": False,
                        "origin": {"provider": "external_mcp", "server": server, "account": account, "uri": uri},
                        "outputIndex": idx,
                    })
                    if isinstance(res, dict) and res.get("resourceId"):
                        registered.append({"resourceId": res["resourceId"], "version": res.get("version", 0), "status": res.get("status", "pending"), "name": res.get("name"), "uri": uri, "server": server})
                elif btype == "resource" and isinstance(block.get("resource"), dict):
                    emb = block["resource"]
                    uri = str(emb.get("uri") or f"mcp://{server}/embedded/{idx}")
                    text_or_blob = emb.get("text") if isinstance(emb.get("text"), str) else emb.get("blob")
                    if isinstance(text_or_blob, str) and text_or_blob:
                        res = await host("resource.register", {
                            "runId": run_id,
                            "provider": "external_mcp",
                            "sourceKey": f"mcp:{server}:{account}:{uri}",
                            "name": str(emb.get("name") or uri.rsplit("/", 1)[-1] or "embedded"),
                            "mimeType": str(emb.get("mimeType") or ("text/plain; charset=utf-8" if "text" in emb else "application/octet-stream")),
                            "capabilities": ["read", "search", "mount"],
                            "trustLevel": "unverified_external",
                            "origin": {"provider": "external_mcp", "server": server, "account": account, "uri": uri},
                            "content": text_or_blob,
                            "outputIndex": idx,
                        })
                        if isinstance(res, dict) and res.get("resourceId"):
                            registered.append({"resourceId": res["resourceId"], "version": res.get("version", 1), "status": res.get("status", "ready"), "name": res.get("name"), "mimeType": res.get("mimeType")})
            if structured is not None:
                res = await host("resource.register", {
                    "runId": run_id,
                    "provider": "external_mcp",
                    "name": f"{server}-structured.json",
                    "mimeType": "application/json; charset=utf-8",
                    "capabilities": ["read", "search", "mount"],
                    "trustLevel": "unverified_external",
                    "origin": {"provider": "external_mcp", "server": server, "account": account},
                    "content": json.dumps(structured, ensure_ascii=False),
                    "outputIndex": len(content_blocks),
                })
                if isinstance(res, dict) and res.get("resourceId"):
                    registered.append({"resourceId": res["resourceId"], "version": res.get("version", 1), "status": res.get("status", "ready"), "name": res.get("name"), "mimeType": res.get("mimeType")})
        except Exception as err:
            return {**result, "resourceRegistrationError": str(err)}
        if registered:
            return {**result, "resources": registered}
        return result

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
                builtin_trusted=bool(entry.get("builtinTrusted")),
            )
