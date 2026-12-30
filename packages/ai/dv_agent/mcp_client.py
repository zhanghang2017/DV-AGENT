import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
import hashlib
import json
import os
from urllib.parse import urlparse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from .tool_policy import fingerprint, mcp_classification
from .errors import AppError

_SAFE_ENV_KEYS = (
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
    "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH",
    "LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR",
)


_BLOCKED_RUNTIME_ENV_KEYS = (
    "NODE_OPTIONS", "NODE_PATH", "PYTHONPATH", "PYTHONHOME",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
)


def _stdio_env(runtime_env, secrets):
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    if runtime_env:
        for k, v in runtime_env.items():
            if k not in _BLOCKED_RUNTIME_ENV_KEYS:
                env[k] = v
    if secrets:
        env.update(secrets)
    return env


def _validate_mcp_url(raw_url):
    parsed = urlparse(str(raw_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AppError("MCP 服务地址无效，仅支持 HTTP(S) URL", "MCP_CONNECTION")
    return str(raw_url).strip()


def tool_limit_key(server_id, name):
    identity = json.dumps([server_id, name], ensure_ascii=True, separators=(",", ":"))
    return "mcp:" + hashlib.sha256(identity.encode()).hexdigest()


class MCPManager:
    def __init__(self, config, changed):
        self.execution_config, self.changed = config, changed
        self.connections, self.statuses = {}, {}

    def config(self, server_id):
        config = next((c for c in self.execution_config.settings["mcp"] if c["id"] == server_id), None)
        if not config:
            raise AppError("MCP 配置不存在")
        return config

    def workflow_server(self, reference):
        configs = self.execution_config.settings["mcp"]
        exact = next((config for config in configs if config["id"] == reference), None)
        if exact:
            return exact
        names = [config for config in configs if config["name"] == reference]
        if len(names) > 1:
            raise AppError(f"MCP 服务名称重复，请使用服务 ID：{reference}")
        if not names:
            raise AppError(f"MCP 服务未配置：{reference}")
        return names[0]

    async def require_enabled(self, config):
        if config.get("enabled"):
            return
        if config.get("credentialLabel") and not await self.execution_config.secret("mcp:" + config["id"]):
            raise AppError(f'请在设置 → MCP 服务中配置{config["credentialLabel"]}并启用服务')
        raise AppError(f'请在设置 → MCP 服务中启用 {config["name"]}')

    async def connect(self, server_id):
        config = self.config(server_id)
        record = self.connections.get(server_id)
        if not record:
            record = {"ready": asyncio.get_running_loop().create_future(), "stop": asyncio.Event(), "tools": [], "session": None}
            self.connections[server_id] = record
            self.statuses[server_id] = "连接中"
            record["task"] = asyncio.create_task(self._own_connection(config.copy(), record))
            await self.changed()
        await asyncio.shield(record["ready"])

    async def _own_connection(self, config, record):
        server_id = config["id"]
        try:
            runtime_env = config.get("runtimeEnv")
            credential_keys = config.get("credentialKeys")
            secrets = json.loads(await self.execution_config.secret("mcp:" + server_id) or "{}") if credential_keys != [] else {}
            if credential_keys is not None:
                secrets = {key: secrets.get(key, "") for key in credential_keys}
            async with AsyncExitStack() as stack:
                if config["type"] == "stdio":
                    directory = config.get("requiredDirectory")
                    if directory is not None and not os.path.isdir(directory):
                        raise AppError("工作目录不存在，请重新选择目录")
                    env = _stdio_env(runtime_env, secrets) if (runtime_env or secrets) else None
                    transport = stdio_client(StdioServerParameters(command=config["command"], args=config.get("args", []), env=env))
                    read, write = await stack.enter_async_context(transport)
                else:
                    mcp_url = _validate_mcp_url(config.get("url"))
                    read, write, _ = await stack.enter_async_context(streamablehttp_client(mcp_url, headers=secrets, timeout=timedelta(seconds=30)))
                session = await stack.enter_async_context(ClientSession(read, write, read_timeout_seconds=timedelta(seconds=30)))
                async with asyncio.timeout(15):
                    await session.initialize()
                    cursor = None
                    while True:
                        page = await session.list_tools(cursor=cursor)
                        record["tools"].extend(tool.model_dump(by_alias=True, exclude_none=True) for tool in page.tools)
                        cursor = page.nextCursor
                        if not cursor:
                            break
                record["session"] = session
                self.statuses[server_id] = "已连接"
                record["ready"].set_result(None)
                await self.changed()
                await record["stop"].wait()
        except asyncio.CancelledError:
            pass
        except Exception:
            self.statuses[server_id] = "连接失败：请检查工作目录或内置服务资源" if config.get("requiredDirectory") else "连接失败"
            if not record["ready"].done():
                record["ready"].set_exception(AppError("MCP 连接失败，请检查服务配置与凭据", "MCP_CONNECTION"))
        finally:
            if not record["ready"].done():
                record["ready"].set_exception(AppError("MCP 连接已停止", "CANCELLED"))
            record["session"] = None
            if self.connections.get(server_id) is record and not record["stop"].is_set():
                self.connections.pop(server_id, None)
            try:
                await self.changed()
            except Exception:
                pass

    async def disconnect(self, server_id):
        record = self.connections.pop(server_id, None)
        if record:
            record["stop"].set()
            try:
                await asyncio.wait_for(asyncio.shield(record["task"]), 2)
            except TimeoutError:
                record["task"].cancel()
                await asyncio.gather(record["task"], return_exceptions=True)
            if record["ready"].done() and not record["ready"].cancelled():
                record["ready"].exception()
        if server_id not in self.connections:
            self.statuses[server_id] = "未连接"

    async def wait_ready(self, timeout: float = 5.0) -> None:
        """Wait bounded time for in-flight enabled MCP connections so cold-start runs see MCP tools."""
        pending = []
        for config in self.execution_config.settings.get("mcp") or []:
            if not config.get("enabled"):
                continue
            record = self.connections.get(config["id"])
            if record and not record["ready"].done():
                pending.append(asyncio.shield(record["ready"]))
        if not pending:
            return
        try:
            async with asyncio.timeout(max(0.1, float(timeout))):
                await asyncio.gather(*pending, return_exceptions=True)
        except TimeoutError:
            pass

    def tools(self):
        entries = []
        for config in self.execution_config.settings["mcp"]:
            record = self.connections.get(config["id"])
            if not config.get("enabled") or not record or not record["session"]:
                continue
            builtin_effects = (
                config.get("builtinToolEffectTypes")
                if config.get("builtinTrusted") is True and isinstance(config.get("builtinToolEffectTypes"), dict)
                else {}
            )
            builtin_locators = (
                config.get("builtinToolLocatorFields")
                if config.get("builtinTrusted") is True and isinstance(config.get("builtinToolLocatorFields"), dict)
                else {}
            )
            for i, tool in enumerate(record["tools"]):
                alias = "mcp_" + hashlib.sha256(config["id"].encode()).hexdigest()[:12] + "_" + str(i)
                raw_effect_type = builtin_effects.get(tool["name"])
                effect_type = raw_effect_type if raw_effect_type in {"read", "mutation", "artifact", "navigation"} else None
                raw_locators = builtin_locators.get(tool["name"])
                locator_fields = (
                    tuple(f.strip() for f in raw_locators if isinstance(f, str) and f.strip())
                    if isinstance(raw_locators, (list, tuple))
                    else ()
                )
                entries.append({
                    "server": config["id"],
                    "original": tool["name"],
                    "limitKey": tool_limit_key(config["id"], tool["name"]),
                    "fingerprint": fingerprint(tool),
                    "classification": mcp_classification(config, tool),
                    "effectType": effect_type,
                    "builtinTrusted": config.get("builtinTrusted") is True,
                    "locatorFields": locator_fields,
                    "readOnlyHint": (tool.get("annotations") or {}).get("readOnlyHint") is True,
                    "definition": {"type": "function", "function": {
                        "name": alias, "description": (config["name"] + ": " + tool.get("description", tool["name"]))[:2000], "parameters": tool["inputSchema"]}},
                })
        return entries

    async def call(self, server_id, name, args):
        config = self.config(server_id)
        if not config.get("enabled"):
            raise AppError("MCP 已停用")
        record = self.connections.get(server_id)
        if not record or not record["session"]:
            raise AppError("MCP 未连接")
        try:
            async with asyncio.timeout(30):
                result = await record["session"].call_tool(name, args)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise AppError("MCP 工具超时，结果未知，请核实后再操作", "MCP_TIMEOUT") from None
        except Exception:
            raise AppError("MCP 工具失败或超时，结果未知，请核实后再操作", "MCP_TOOL_ERROR") from None
        if config.get("raiseToolErrors") and result.isError:
            detail = next((part.text for part in result.content if part.type == "text"), "MCP 工具执行失败")
            raise AppError(detail, "MCP_REPORTED_ERROR")
        return result.model_dump(by_alias=True, exclude_none=True)

    def state(self):
        return [{"id": config["id"], "status": self.statuses.get(config["id"], "未连接"), "tools": [
            {"name": tool["name"], "description": tool.get("description", ""), "limitKey": tool_limit_key(config["id"], tool["name"]), "fingerprint": fingerprint(tool), "classification": mcp_classification(config, tool), "readOnlyHint": (tool.get("annotations") or {}).get("readOnlyHint")}
            for tool in self.connections.get(config["id"], {}).get("tools", [])
        ]} for config in self.execution_config.settings["mcp"]]

    async def close(self):
        await asyncio.gather(*(self.disconnect(server_id) for server_id in list(self.connections)))
