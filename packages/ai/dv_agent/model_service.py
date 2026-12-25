"""Model request service handling streaming, reasoning timing, usage, and DSML normalization."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from dataclasses import dataclass
from typing import Any

from .compact import compute_projection_fingerprint
from .dsml import extract_dsml_tool_calls, strip_dsml_tool_blocks, strip_dsml_tool_blocks_with_flag
from .execution import exception_status
from .model import request_config_fingerprint, resolve_step_model_config

TOOL_LIMIT_NOTICE = "本轮工具调用已达到上限，请发送新消息继续。"


def _pop_empty_assistant(chat: dict) -> None:
    messages = chat.get("messages")
    if messages and messages[-1].get("role") == "assistant" and not messages[-1].get("content") and not messages[-1].get("tool_calls"):
        if not messages[-1].get("reasoning"):
            messages.pop()


@dataclass
class ModelStepResult:
    """Normalized model response for a single ReAct step."""

    response: dict
    stripped_dsml: bool


class ModelRequestService:
    """Executes one model request with streaming deltas, usage tracking, and DSML rescue."""

    async def request(
        self,
        *,
        context: Any,
        rt: Any,
        run: dict,
        chat: dict,
        ledger: Any,
        model_messages: list[dict],
        tools: list[dict],
        workflow: Any,
        final_reply: bool,
        history_message_count: int | None = None,
        node_rounds: int = 0,
        last_failed: bool = False,
        has_repeat_warning: bool = False,
        needs_replan: bool = False,
    ) -> ModelStepResult:
        ledger.check(model=True)
        request = ledger.model_record(model_messages, tools)
        assistant = {"role": "assistant", "content": "", "runId": run.get("runId", "")}
        raw_content = ""
        reasoning_anchor = None

        def finish_reasoning() -> None:
            nonlocal reasoning_anchor
            if reasoning_anchor is not None:
                assistant["reasoningElapsedMs"] = assistant.get("reasoningElapsedMs", 0) + int((time.monotonic() - reasoning_anchor) * 1000)
                reasoning_anchor = None

        chat["messages"].append(assistant)
        message_index = len(chat["messages"]) - 1
        request["messageIndex"] = message_index

        async def emit_delta(phase: str) -> None:
            elapsed = assistant.get("reasoningElapsedMs", 0) + (int((time.monotonic() - reasoning_anchor) * 1000) if reasoning_anchor is not None else 0)
            await rt.event(
                "delta",
                runId=run["runId"],
                taskId=run["runId"],
                chatId=chat["id"],
                content=assistant["content"],
                reasoning=assistant.get("reasoning", ""),
                reasoningElapsedMs=elapsed,
                reasoningStatus=assistant.get("reasoningStatus"),
                messageIndex=message_index,
                modelRequestId=request["id"],
                phase=phase,
            )

        async def delta(text: str) -> None:
            nonlocal raw_content
            finish_reasoning()
            raw_content += text
            sanitized = strip_dsml_tool_blocks(raw_content, streaming=True)
            changed = sanitized != assistant["content"]
            assistant["content"] = sanitized
            if assistant.get("reasoning"):
                assistant["reasoningStatus"] = "completed"
            if changed:
                await emit_delta("generating")

        async def on_reasoning(text: str) -> None:
            nonlocal reasoning_anchor
            if text:
                run["_observedReasoning"] = True
            if reasoning_anchor is None:
                reasoning_anchor = time.monotonic()
            assistant["reasoning"] = assistant.get("reasoning", "") + text
            assistant["reasoningStatus"] = "thinking"
            await emit_delta("thinking")

        async def on_phase(phase_name: str) -> None:
            if phase_name != "thinking" and assistant.get("reasoning"):
                finish_reasoning()
                assistant["reasoningStatus"] = "completed"
            await emit_delta(phase_name)

        ledger.begin(request, "model")
        try:
            await rt.checkpoint()
            params = inspect.signature(rt.model.complete).parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, Any] = {}
            if "on_phase" in params or has_varkw:
                kwargs["on_phase"] = on_phase
            if "on_usage" in params or has_varkw:
                anchor_count = history_message_count if history_message_count is not None else len(model_messages)
                def _handle_usage(usage, req=request, msg_count=anchor_count):
                    ledger.record_usage(req, usage)
                    if isinstance(usage, dict) and type(usage.get("promptTokens")) is int:
                        ledger.update_token_anchor(usage["promptTokens"], msg_count)
                kwargs["on_usage"] = _handle_usage
            if "on_reasoning" in params or has_varkw:
                kwargs["on_reasoning"] = on_reasoning
            if "strict_output_budget" in params or has_varkw:
                kwargs["strict_output_budget"] = True
            if final_reply and not tools and ("tool_choice" in params or has_varkw):
                kwargs["tool_choice"] = "none"
            step_model = resolve_step_model_config(
                context.model,
                graph_node=str(run.get("graphNode") or ""),
                node_rounds=node_rounds,
                last_failed=last_failed,
                has_repeat_warning=has_repeat_warning,
                needs_replan=needs_replan,
                observed_reasoning=bool(run.get("_observedReasoning")),
            )
            tools_sig = json.dumps(
                [
                    (
                        (t.get("function") or {}).get("name") or "",
                        len(json.dumps(t, sort_keys=True, ensure_ascii=False)),
                    )
                    for t in (tools or [])
                    if isinstance(t, dict)
                ],
                ensure_ascii=False,
            )
            request["requestConfigFingerprint"] = request_config_fingerprint(step_model)
            request["toolsFingerprint"] = hashlib.sha256(tools_sig.encode("utf-8", errors="replace")).hexdigest()[:16]
            request["projectionFingerprint"] = compute_projection_fingerprint(
                str(step_model.get("id") or step_model.get("model") or ""),
                tools,
                model_messages,
            )
            response = await rt.model.complete(step_model, context.key, model_messages, tools, delta, **kwargs)
        except asyncio.CancelledError:
            finish_reasoning()
            if assistant.get("reasoningStatus") == "thinking":
                assistant["reasoningStatus"] = "cancelled"
            ledger.finish(request, "cancelled")
            raise
        except Exception as error:
            finish_reasoning()
            if assistant.get("reasoningStatus") == "thinking":
                assistant["reasoningStatus"] = "failed"
            ledger.finish(request, exception_status(error), error)
            error_code = getattr(error, "code", None)
            if error_code == "MODEL_CONTRACT_CHANGED":
                _pop_empty_assistant(chat)
            elif error_code == "MODEL_OUTPUT_TRUNCATED":
                messages = chat.get("messages")
                if isinstance(messages, list) and messages and messages[-1] is assistant:
                    messages.pop()
            raise
        else:
            request["outputToolNames"] = [call["function"]["name"] for call in response.get("tool_calls") or []]
            request["outputToolCount"] = len(request["outputToolNames"])
            ledger.finish(request, "succeeded")

        if workflow or (final_reply and not tools):
            ignored = response.pop("tool_calls", None)
            if final_reply and (ignored or not response.get("content")):
                content = response.get("content") or ""
                response["content"] = (content + "\n\n" if content else "") + TOOL_LIMIT_NOTICE

        raw_response_content = response.get("content") if isinstance(response.get("content"), str) else ""
        stripped_dsml = False
        if not response.get("tool_calls") and not workflow and tools:
            allowed_names = {definition["function"]["name"] for definition in tools}
            rescued_text, rescued_calls, dsml_seen = extract_dsml_tool_calls(raw_response_content or raw_content, allowed_names)
            if rescued_calls:
                response["tool_calls"] = rescued_calls
                response["content"] = rescued_text
            else:
                if isinstance(response.get("content"), str):
                    response["content"], stripped_dsml = strip_dsml_tool_blocks_with_flag(response["content"])
                if not stripped_dsml and dsml_seen:
                    stripped_dsml = True
        elif isinstance(response.get("content"), str):
            response["content"], stripped_dsml = strip_dsml_tool_blocks_with_flag(response["content"])

        finish_reasoning()
        assistant.update(response)
        if assistant.get("reasoning"):
            run["_observedReasoning"] = True
            assistant["reasoningStatus"] = "completed"
        if not response.get("tool_calls"):
            _pop_empty_assistant(chat)
        await rt.checkpoint()
        return ModelStepResult(response=response, stripped_dsml=stripped_dsml)
