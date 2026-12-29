"""Stateless MCP authorization, invocation, and side-effect prepare/complete service."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from .errors import AppError


def explore_eligible(entry, config):
    effect = entry.get("effectType")
    return (
        config.get("enabled") is True
        and entry["original"] not in (config.get("effectTools") or ())
        and entry.get("classification") == "readonly"
        and effect in (None, "read")
        and ((entry.get("builtinTrusted") is True and effect == "read")
             or entry.get("readOnlyHint") is True)
    )


def require_explore_read(mcp, server, name, expected_fingerprint):
    # tools() derives classification from current policies and connected definitions.
    matches = [item for item in mcp.tools() if item["server"] == server and item["original"] == name]
    if (len(matches) != 1 or not expected_fingerprint
            or matches[0].get("fingerprint") != expected_fingerprint
            or not explore_eligible(matches[0], mcp.config(server))):
        raise AppError("Read permission changed", "EXPLORE_PERMISSION")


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
        explore_fingerprint: str | None = None,
    ) -> Any:
        config = mcp.config(server)
        if explore_fingerprint is not None:
            require_explore_read(mcp, server, name, explore_fingerprint)
        if name not in config.get("effectTools", ()):
            if authorize:
                await self.authorize(host=host, mcp=mcp, run=run, server_id=server, name=name, args=args, session=session)
            if explore_fingerprint is not None:
                require_explore_read(mcp, server, name, explore_fingerprint)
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

            expected = entry.get("fingerprint") or ""

            async def external(args, entry=entry, expected=expected):
                return await self.invoke(
                    host=host,
                    mcp=mcp,
                    run={**run, "runId": run["parentRunId"]} if run.get("exploration") else run,
                    server=entry["server"],
                    name=entry["original"],
                    args=args,
                    session=session,
                    explore_fingerprint=expected if run.get("exploration") else None,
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
                capabilities={
                    **(entry["definition"].get("capabilities") or {}),
                    "readOnlyHint": bool(entry.get("readOnlyHint")),
                    "exploreEligible": explore_eligible(entry, mcp.config(entry["server"])),
                },
            )
