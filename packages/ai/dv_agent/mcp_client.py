import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
import hashlib
import json
import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from .errors import AppError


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
                    env = {**os.environ, **secrets}
                    if runtime_env:
                        env.update(runtime_env)
                        env.pop("NODE_OPTIONS", None)
                        env.pop("NODE_PATH", None)
                    transport = stdio_client(StdioServerParameters(command=config["command"], args=config.get("args", []), env=env if runtime_env or secrets else None))
                    read, write = await stack.enter_async_context(transport)
                else:
                    read, write, _ = await stack.enter_async_context(streamablehttp_client(config["url"], headers=secrets, timeout=timedelta(seconds=30)))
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
            if self.connections.get(server_id) is record and record["ready"].done() and not record["ready"].cancelled() and record["ready"].exception() is not None:
                self.connections.pop(server_id, None)
            await self.changed()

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

    def tools(self):
        entries = []
        for config in self.execution_config.settings["mcp"]:
            record = self.connections.get(config["id"])
            if not config.get("enabled") or not record or not record["session"]:
                continue
            for i, tool in enumerate(record["tools"]):
                alias = "mcp_" + hashlib.sha256(config["id"].encode()).hexdigest()[:12] + "_" + str(i)
                entries.append({"server": config["id"], "original": tool["name"], "limitKey": tool_limit_key(config["id"], tool["name"]), "definition": {"type": "function", "function": {
                    "name": alias, "description": (config["name"] + ": " + tool.get("description", tool["name"]))[:2000], "parameters": tool["inputSchema"]}}})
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
            {"name": tool["name"], "description": tool.get("description", ""), "limitKey": tool_limit_key(config["id"], tool["name"])}
            for tool in self.connections.get(config["id"], {}).get("tools", [])
        ]} for config in self.execution_config.settings["mcp"]]

    async def close(self):
        await asyncio.gather(*(self.disconnect(server_id) for server_id in list(self.connections)))
