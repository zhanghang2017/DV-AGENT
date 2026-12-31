import asyncio
import hashlib
import inspect
import json
import re
from urllib.parse import urlsplit

import httpx

from .errors import AppError

DEFAULT_CONTEXT_WINDOW = 131072
DEFAULT_MAX_OUTPUT_TOKENS = 16384


def context_limit(model_config: dict | None) -> int:
    limit = model_config.get("contextWindow") if isinstance(model_config, dict) else None
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 4096 else DEFAULT_CONTEXT_WINDOW


def resolve_effective_output_limit(
    model_config: dict | None,
    *,
    allow_max_tokens: bool = True,
) -> tuple[int | None, bool, str]:
    """Resolve the output token limit shared between budget planning and model requests."""
    cfg = model_config if isinstance(model_config, dict) else {}
    window = context_limit(cfg)
    known_cap = cfg.get("maxOutputTokens")
    has_known_cap = isinstance(known_cap, int) and not isinstance(known_cap, bool) and known_cap > 0
    if allow_max_tokens:
        raw_max = cfg.get("maxTokens")
        if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0:
            return raw_max, True, ""
        if has_known_cap:
            return known_cap, True, ""
        return min(DEFAULT_MAX_OUTPUT_TOKENS, max(1, int(window * 0.25))), True, ""
    if has_known_cap:
        return known_cap, True, ""
    return None, False, "不具备可保证的输出预算"


def is_max_tokens_unsupported(model_config: dict | None, model_client: object | None = None) -> bool:
    if not isinstance(model_config, dict) or model_client is None:
        return False
    unsupported = getattr(model_client, "_no_max_tokens", None)
    if not unsupported:
        return False
    base = model_config.get("baseURL")
    model = model_config.get("model")
    if not isinstance(base, str) or not isinstance(model, str):
        return False
    try:
        return (endpoint(base), model) in unsupported
    except AppError:
        return False


def parse_usage(usage):
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    details = usage.get("prompt_tokens_details")
    cached = None
    if isinstance(details, dict) and type(details.get("cached_tokens")) is int:
        cached = details["cached_tokens"]
    elif type(usage.get("prompt_cache_hit_tokens")) is int:
        cached = usage["prompt_cache_hit_tokens"]
    elif type(usage.get("cached_tokens")) is int:
        cached = usage["cached_tokens"]
    comp_details = usage.get("completion_tokens_details")
    reasoning = None
    if isinstance(comp_details, dict) and type(comp_details.get("reasoning_tokens")) is int:
        reasoning = comp_details["reasoning_tokens"]
    elif type(usage.get("reasoning_tokens")) is int:
        reasoning = usage["reasoning_tokens"]
    out = {}
    if type(prompt) is int and prompt >= 0:
        out["promptTokens"] = prompt
    if type(completion) is int and completion >= 0:
        out["completionTokens"] = completion
    if type(cached) is int and cached >= 0:
        out["cachedTokens"] = cached
    if type(reasoning) is int and reasoning >= 0:
        out["reasoningTokens"] = reasoning
    return out or None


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
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0), follow_redirects=False)
        self._no_stream_options = set()
        self._no_reasoning_effort = set()
        self._no_thinking = set()
        self._no_max_tokens = set()

    async def close(self):
        await self.client.aclose()

    def provider_reasoning_capabilities(self, config: dict | None) -> dict[str, Any]:
        """Report observed provider reasoning parameter support for telemetry."""
        if not isinstance(config, dict):
            return {"reasoningEffortSupported": True, "thinkingControlSupported": True}
        base = config.get("baseURL")
        model = config.get("model")
        if not isinstance(base, str) or not isinstance(model, str):
            return {"reasoningEffortSupported": True, "thinkingControlSupported": True}
        try:
            key = (endpoint(base), model)
        except AppError:
            return {"reasoningEffortSupported": True, "thinkingControlSupported": True}
        return {
            "reasoningEffortSupported": key not in getattr(self, "_no_reasoning_effort", ()),
            "thinkingControlSupported": key not in getattr(self, "_no_thinking", ()),
            "maxTokensSupported": key not in getattr(self, "_no_max_tokens", ()),
        }

    async def complete(
        self,
        config,
        key,
        messages,
        tools,
        delta,
        *,
        on_phase=None,
        on_usage=None,
        on_reasoning=None,
        response_format=None,
        strict_output_budget=False,
        tool_choice=None,
    ):
        content, reasoning_text, calls, finish_reason, current_phase = "", "", {}, None, None
        no_stream_opts = getattr(self, "_no_stream_options", None)
        if no_stream_opts is None:
            no_stream_opts = self._no_stream_options = set()
        no_reasoning_effort = getattr(self, "_no_reasoning_effort", None)
        if no_reasoning_effort is None:
            no_reasoning_effort = self._no_reasoning_effort = set()
        no_thinking = getattr(self, "_no_thinking", None)
        if no_thinking is None:
            no_thinking = self._no_thinking = set()
        no_max_tokens = getattr(self, "_no_max_tokens", None)
        if no_max_tokens is None:
            no_max_tokens = self._no_max_tokens = set()
        no_response_format = getattr(self, "_no_response_format", None)
        if no_response_format is None:
            no_response_format = self._no_response_format = set()

        strict = config.get("_strictExplore") is True and isinstance(config.get("_exploreTrace"), list)
        telemetry = config.get("_exploreTrace")

        async def emit_usage(raw_usage):
            usage = parse_usage(raw_usage) or {}
            if isinstance(telemetry, list) and telemetry:
                telemetry[-1]["reasoningTokens"] = usage.get("reasoningTokens")
                telemetry[-1]["cachedTokens"] = usage.get("cachedTokens")
            if strict and usage.get("reasoningTokens", 0) > 0:
                raise AppError("Unexpected reasoning usage", "EXPLORE_REASONING")
            if not on_usage:
                return
            parsed = usage
            if parsed:
                res = on_usage(parsed)
                if inspect.isawaitable(res):
                    await res

        async def notify_phase(phase):
            nonlocal current_phase
            if on_phase and phase != current_phase:
                current_phase = phase
                await on_phase(phase)

        async def add(part):
            nonlocal content, reasoning_text
            reasoning = part.get("reasoning_content")
            if not isinstance(reasoning, str) or not reasoning:
                reasoning = part.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                if strict:
                    if telemetry:
                        telemetry[-1]["reasoningObserved"] = True
                    raise AppError("Unexpected reasoning content", "EXPLORE_REASONING")
                await notify_phase("thinking")
                reasoning_text += reasoning
                if on_reasoning:
                    await on_reasoning(reasoning)
            if isinstance(part.get("content"), str) and part["content"]:
                await notify_phase("generating")
                content += part["content"]
                await delta(part["content"])
            tool_deltas = part.get("tool_calls") or []
            if tool_deltas:
                await notify_phase("tool_calls")
            for item in tool_deltas:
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
            if body.get("usage"):
                await emit_usage(body["usage"])
            for choice in body.get("choices") or []:
                await add(choice.get("delta") or {})
                if choice.get("finish_reason") is not None:
                    finish_reason = choice["finish_reason"]

        url = endpoint(config["baseURL"])
        model_key = (url, config["model"])
        payload = {"model": config["model"], "messages": messages, "stream": True}
        disable_thinking = config.get("_disableThinking") is True
        reasoning_effort = config.get("reasoningEffort")
        if strict or (disable_thinking and model_key not in no_thinking):
            payload["thinking"] = {"type": "disabled"}
        elif isinstance(reasoning_effort, str) and reasoning_effort.strip() and model_key not in no_reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort.strip()
        if model_key not in no_max_tokens:
            effective_limit, _, _ = resolve_effective_output_limit(config, allow_max_tokens=True)
            if isinstance(effective_limit, int) and effective_limit > 0:
                payload["max_tokens"] = effective_limit
        if on_usage is not None and url not in no_stream_opts:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload.update(tools=tools, tool_choice=tool_choice or "auto")
        if response_format is not None and model_key not in no_response_format:
            payload["response_format"] = response_format
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            async with asyncio.timeout(600):
                for attempt in range(4):
                    if strict and (payload.get("thinking") != {"type": "disabled"} or "reasoning_effort" in payload):
                        raise AppError("Invalid exploration request", "EXPLORE_POLICY")
                    if isinstance(telemetry, list):
                        telemetry.append({"thinking": payload.get("thinking"), "effort": payload.get("reasoning_effort"), "attempt": attempt})
                    async with self.client.stream("POST", url, json=payload, headers=headers) as response:
                        if response.is_error or 300 <= getattr(response, "status_code", 200) < 400:
                            raw = await response.aread()
                            if strict and response.status_code in (400, 422) and b"thinking" in raw.lower():
                                raise AppError("Thinking control rejected", "EXPLORE_POLICY")
                            if attempt < 3 and response.status_code in (400, 422):
                                retried = False
                                if "stream_options" in payload and b"stream_options" in raw:
                                    no_stream_opts.add(url)
                                    payload.pop("stream_options", None)
                                    retried = True
                                if not strict and "thinking" in payload and (b"thinking" in raw or not retried):
                                    no_thinking.add(model_key)
                                    payload.pop("thinking", None)
                                    if isinstance(reasoning_effort, str) and reasoning_effort.strip() and model_key not in no_reasoning_effort:
                                        payload["reasoning_effort"] = reasoning_effort.strip()
                                    retried = True
                                if "reasoning_effort" in payload and b"reasoning_effort" in raw:
                                    no_reasoning_effort.add(model_key)
                                    payload.pop("reasoning_effort", None)
                                    retried = True
                                if "max_tokens" in payload and b"max_tokens" in raw:
                                    no_max_tokens.add(model_key)
                                    payload.pop("max_tokens", None)
                                    if strict_output_budget:
                                        raise AppError(
                                            "模型接口不支持 max_tokens，需要重新评估输出预算后再请求",
                                            "MODEL_CONTRACT_CHANGED",
                                        )
                                    retried = True
                                if "response_format" in payload and (b"response_format" in raw or b"json_object" in raw or not retried):
                                    no_response_format.add(model_key)
                                    payload.pop("response_format", None)
                                    retried = True
                                if payload.get("tool_choice") == "none" and (b"tool_choice" in raw or not retried):
                                    payload.pop("tool_choice", None)
                                    payload.pop("tools", None)
                                    retried = True
                                if retried:
                                    continue
                            code = ""
                            raw_lower = raw.decode("utf-8", errors="ignore").lower()
                            try:
                                parsed_err = json.loads(raw)
                                err_obj = parsed_err.get("error") if isinstance(parsed_err, dict) else {}
                                candidate = err_obj.get("code", "") if isinstance(err_obj, dict) else ""
                                if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,63}", candidate) and (not key or candidate not in key):
                                    code = candidate
                            except (ValueError, AttributeError):
                                pass
                            if response.status_code in (400, 413, 422) and (
                                code.lower() in {"context_length_exceeded", "inputtokensexceedlimit", "max_tokens_exceeded"}
                                or any(
                                    marker in raw_lower
                                    for marker in (
                                        "context_length_exceeded",
                                        "maximum context length",
                                        "context window",
                                        "too many tokens",
                                        "input length",
                                        "prompt is too long",
                                        "exceeds the maximum",
                                    )
                                )
                            ):
                                raise AppError(
                                    f"模型服务提示输入超过上下文窗口上限 HTTP {response.status_code}" + (f" ({code})" if code else ""),
                                    "PROVIDER_CONTEXT_LIMIT",
                                )
                            hint = "：请在火山方舟控制台开通该模型服务" if code == "ModelNotOpen" else "：请检查 API Key" if response.status_code == 401 else ""
                            if not hint and response.status_code in (400, 415, 422) and any(isinstance(message.get('content'), list) and any(part.get('type') == 'image_url' for part in message['content']) for message in messages):
                                hint = '：当前请求包含图片，请确认所选模型和服务支持图片输入；图片仍保留在聊天中，可切换模型重试'
                            raise AppError(f"模型请求失败 HTTP {response.status_code}" + (f" ({code})" if code else "") + hint, "MODEL_HTTP_ERROR")
                        if "application/json" in response.headers.get("content-type", ""):
                            body = json.loads(await response.aread())
                            if body.get("usage"):
                                await emit_usage(body["usage"])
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
                        break
                if finish_reason == "length":
                    raise AppError("回复达到模型的输出长度上限，内容已截断", "MODEL_OUTPUT_TRUNCATED")
        except (httpx.ConnectTimeout, httpx.ConnectError):
            raise AppError("模型服务连接失败，请检查网络与服务地址", "MODEL_NETWORK_ERROR") from None
        except (httpx.ReadTimeout, TimeoutError):
            raise AppError("模型响应超时，可尝试压缩对话或减少上下文图片后重试", "MODEL_TIMEOUT") from None
        except httpx.HTTPError:
            raise AppError("模型连接意外中断，请稍后重试", "MODEL_NETWORK_ERROR") from None
        except (ValueError, TypeError, KeyError):
            raise AppError("模型响应格式无效", "MODEL_PROTOCOL") from None
        result = {"role": "assistant", "content": content or None}
        if reasoning_text:
            result["reasoning"] = reasoning_text
        if not content and not calls:
            raise AppError("模型未返回回复或工具调用", "MODEL_PROTOCOL")
        if calls:
            result["tool_calls"] = [calls[i] for i in sorted(calls)]
        result["_requestParams"] = {
            "reasoningEffort": payload.get("reasoning_effort"),
            "thinking": payload.get("thinking"),
            "maxTokens": payload.get("max_tokens"),
            **self.provider_reasoning_capabilities(config),
        }
        return result


_EFFORT_RANK = {"low": 1, "medium": 2, "high": 3, "xhigh": 4}


def _cap_effort(desired: str, configured: str) -> str:
    if configured in _EFFORT_RANK and _EFFORT_RANK.get(desired, 1) > _EFFORT_RANK[configured]:
        return configured
    return desired


def resolve_step_model_config(
    model_config: dict,
    *,
    graph_node: str,
    node_rounds: int,
    last_failed: bool = False,
    has_repeat_warning: bool = False,
    needs_replan: bool = False,
    observed_reasoning: bool = False,
    final_reply: bool = False,
    run: dict | None = None,
) -> dict:
    """Single stage-based reasoning effort scheduler (V3).

    Decoupled from task type, business domain, and prompt length:
    - User disabled adaptiveReasoning -> strictly follow original config
    - Initial task understanding (node_rounds == 0 and not final_reply) -> keep user config
    - Evidence conflict, failure, repeat warning, or replanning -> keep user config
    - Confirmed conclusion synthesis (final_reply without conflicts) -> 'low'
    - Evidence gap requiring causal reasoning (targets located, cause pending) -> 'medium' (capped by user config)
    - Clear routine tool execution / continuous batch data processing -> 'low'
    """
    if not isinstance(model_config, dict) or model_config.get("adaptiveReasoning") is False:
        return model_config
    effort = str(model_config.get("reasoningEffort") or "").strip().lower()
    if effort not in ("medium", "high", "xhigh") and not (not effort and observed_reasoning):
        return model_config

    conv = run.get("convergenceState") if isinstance(run, dict) and isinstance(run.get("convergenceState"), dict) else {}
    has_conflicts = bool(conv.get("conflicts")) or str(conv.get("phase") or "") == "verifying_conflict"

    # Confirmed conclusion synthesis -> low reasoning cost
    if final_reply and not has_conflicts:
        return {**model_config, "reasoningEffort": "low"}

    # Evidence conflicts, repeat warnings, or replanning -> keep user configured effort
    # (single transient tool error retains hysteresis to avoid cross-provider config flapping)
    if has_conflicts or has_repeat_warning or needs_replan:
        return model_config

    # Initial task understanding -> keep user configured effort
    if node_rounds == 0:
        return model_config

    # Active explicit requirement gap -> medium (<= configured)
    criteria = conv.get("completionCriteria") if isinstance(conv.get("completionCriteria"), list) else []
    has_reasoning_gap = any(
        isinstance(c, dict)
        and c.get("required", True)
        and c.get("status") != "satisfied"
        for c in criteria
    )
    if has_reasoning_gap:
        return {**model_config, "reasoningEffort": _cap_effort("medium", effort)}

    # Routine tool execution & continuous batch data processing -> low
    if graph_node in ("craft_node", "executor_node", "qa_node"):
        return {**model_config, "reasoningEffort": "low"}
    return model_config


def request_config_fingerprint(model_config: dict | None) -> str:
    """Compute a secret-free fingerprint of request-shaping model configuration for cache attribution."""
    cfg = model_config if isinstance(model_config, dict) else {}
    effective_limit, _, _ = resolve_effective_output_limit(cfg, allow_max_tokens=True)
    payload = {
        "model": str(cfg.get("model") or ""),
        "baseURL": str(cfg.get("baseURL") or ""),
        "reasoningEffort": str(cfg.get("reasoningEffort") or ""),
        "disableThinking": bool(cfg.get("_disableThinking") is True),
        "maxTokens": effective_limit,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def compaction_model_config(model_config: dict) -> dict:
    """Disable thinking where supported, step down reasoningEffort, and grant enough output budget for compaction."""
    if not isinstance(model_config, dict):
        return model_config
    updated = dict(model_config)
    raw_max = updated.get("maxTokens")
    updated["maxTokens"] = min(raw_max, 2500) if isinstance(raw_max, int) and raw_max > 0 else 2500
    updated["_disableThinking"] = True
    if updated.get("adaptiveReasoning") is False:
        return updated
    effort = str(updated.get("reasoningEffort") or "").strip().lower()
    if effort in ("medium", "high", "xhigh"):
        updated["reasoningEffort"] = "low"
    return updated
