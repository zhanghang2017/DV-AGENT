import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx

from .errors import AppError


def endpoint(base):
    if not isinstance(base, str):
        raise AppError("请输入 HTTP(S) Base URL", "INVALID_URL")
    try:
        parsed = urlsplit(base.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError()
        parsed.port
    except ValueError:
        raise AppError("Base URL 必须为 HTTP(S) 接口前缀", "INVALID_URL") from None
    return base.strip().rstrip("/") + "/chat/completions"


class ModelClient:
    def __init__(self):
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(120), follow_redirects=False)

    async def close(self):
        await self.client.aclose()

    async def complete(self, config, key, messages, tools, delta):
        content, calls, finish_reason = "", {}, None

        async def add(part):
            nonlocal content
            if isinstance(part.get("content"), str):
                content += part["content"]
                await delta(part["content"])
            for item in part.get("tool_calls") or []:
                index = item.get("index", 0)
                if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= 50:
                    raise AppError("模型返回无效工具索引", "MODEL_PROTOCOL")
                call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                call["id"] += item.get("id") or ""
                function = item.get("function") or {}
                call["function"]["name"] += function.get("name") or ""
                call["function"]["arguments"] += function.get("arguments") or ""

        async def read_event(value):
            nonlocal finish_reason
            body = json.loads(value)
            if body.get("error"):
                raise AppError("模型流返回错误", "MODEL_STREAM_ERROR")
            for choice in body.get("choices") or []:
                await add(choice.get("delta") or {})
                if choice.get("finish_reason") is not None:
                    finish_reason = choice["finish_reason"]

        payload = {"model": config["model"], "messages": messages, "stream": True}
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        try:
            async with asyncio.timeout(120):
                async with self.client.stream("POST", endpoint(config["baseURL"]), json=payload, headers={"Authorization": "Bearer " + key} if key else {}) as response:
                    if response.is_error:
                        raw = await response.aread()
                        code = ""
                        try:
                            candidate = json.loads(raw).get("error", {}).get("code", "")
                            if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,63}", candidate) and (not key or candidate not in key):
                                code = candidate
                        except (ValueError, AttributeError):
                            pass
                        hint = "：请在火山方舟控制台开通该模型服务" if code == "ModelNotOpen" else "：请检查 API Key" if response.status_code == 401 else ""
                        if not hint and response.status_code in (400, 415, 422) and any(isinstance(message.get('content'), list) and any(part.get('type') == 'image_url' for part in message['content']) for message in messages):
                            hint = '：当前请求包含图片，请确认所选模型和服务支持图片输入；图片仍保留在聊天中，可切换模型重试'
                        raise AppError(f"模型请求失败 HTTP {response.status_code}" + (f" ({code})" if code else "") + hint, "MODEL_HTTP_ERROR")
                    if "application/json" in response.headers.get("content-type", ""):
                        body = json.loads(await response.aread())
                        choices = body.get("choices") or []
                        choice = choices[0] if choices else {}
                        finish_reason = choice.get("finish_reason")
                        message = choice.get("message") or {}
                        await add({**message, "tool_calls": [{**call, "index": i} for i, call in enumerate(message.get("tool_calls") or [])]})
                    else:
                        data, done = [], False
                        async for line in response.aiter_lines():
                            if line.startswith("data:"):
                                data.append(line[5:].lstrip())
                            elif not line and data:
                                value, data = "\n".join(data), []
                                if value == "[DONE]":
                                    done = True
                                    break
                                await read_event(value)
                        if data:
                            value = "\n".join(data)
                            done = value == "[DONE]"
                            if not done:
                                await read_event(value)
                        if not done and finish_reason not in ("stop", "tool_calls", "function_call", "length"):
                            raise AppError("模型连接提前结束，回复未完成", "MODEL_STREAM_INCOMPLETE")
                    if finish_reason == "length":
                        raise AppError("回复达到模型的输出长度上限，内容已截断", "MODEL_OUTPUT_TRUNCATED")
        except (httpx.HTTPError, TimeoutError):
            raise AppError("模型连接失败或超时，请检查网络与服务地址", "MODEL_NETWORK_ERROR") from None
        except (ValueError, TypeError, KeyError):
            raise AppError("模型响应格式无效", "MODEL_PROTOCOL") from None
        result = {"role": "assistant", "content": content or None}
        if not content and not calls:
            raise AppError("模型未返回回复或工具调用", "MODEL_PROTOCOL")
        if calls:
            result["tool_calls"] = [calls[i] for i in sorted(calls)]
        return result
