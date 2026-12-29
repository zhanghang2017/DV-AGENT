"""Dedicated read-only subagent for distilling oversized offloaded tool outputs."""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

_DISTILL_RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "exact": {"type": "object"},
                    "sourceRef": {"type": "string"},
                },
                "required": ["label", "exact", "sourceRef"],
            },
        },
        "omitted": {"type": "string"},
        "uncertainties": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "items", "omitted", "uncertainties"],
}

_DISTILL_ALLOWED_TOOLS = ["tool_result_read"]
_DISTILL_NOISE_KEYS = frozenset({
    "_attachedImages",
    "imageId",
    "imageVersion",
    "imageContentHash",
    "referenceId",
    "referenceVersion",
})


def _sanitize_outline_for_distill(outline: dict[str, Any]) -> dict[str, Any]:
    """Strip media/attachment hint keys from the outline so the text-only worker does not hallucinate readImage."""
    cleaned = dict(outline)
    if isinstance(cleaned.get("structure"), dict):
        cleaned["structure"] = {
            k: v for k, v in cleaned["structure"].items() if k not in _DISTILL_NOISE_KEYS
        }
    if isinstance(cleaned.get("keyIndex"), list):
        cleaned["keyIndex"] = [
            item for item in cleaned["keyIndex"]
            if not (isinstance(item, dict) and item.get("key") in _DISTILL_NOISE_KEYS)
        ]
    return cleaned


async def distill_oversized_result(
    *,
    context: Any,
    rt: Any,
    run: dict[str, Any],
    tool_name: str,
    ref: str,
    outline: dict[str, Any],
    inline_limit: int,
) -> dict[str, Any] | None:
    """Invoke a dedicated AgentExecutor-backed read-only worker to distill an oversized offloaded result.

    Returns ``{"resultRef": ref, "tool": tool_name, "distilled": ...}`` when distillation succeeds and
    fits within ``inline_limit``; otherwise returns ``None`` so the caller falls back to the structure outline.
    """
    if context is None or run.get("parentRunId") or not callable(getattr(rt, "make_tools", None)):
        return None
    executor_cls = getattr(rt, "executor_cls", None)
    if executor_cls is None:
        return None
    try:
        from .parallel import run_parallel_tasks
    except Exception:
        return None

    outline_str = json.dumps(_sanitize_outline_for_distill(outline), ensure_ascii=False)
    prompt = (
        f"请读取外存结果 ref={ref}（来源工具: {tool_name}），先阅读下方结构骨架，"
        f"再使用 tool_result_read(ref={ref!r}, expr=...) 或 query=... 提取全部核心事实与精确数值。\n"
        f"结构骨架:\n{outline_str[:3000]}"
    )
    try:
        res = await run_parallel_tasks(
            context,
            {
                "tasks": [
                    {
                        "id": f"distill_{ref[:8]}",
                        "role": "只读数据提炼子代理",
                        "prompt": prompt,
                        "resultSchema": _DISTILL_RESULT_SCHEMA,
                        "allowedTools": list(_DISTILL_ALLOWED_TOOLS),
                    }
                ],
                "maxConcurrency": 1,
                "systemHint": (
                    "你仅有 tool_result_read 一个工具可用，禁止尝试调用任何其他工具（如 readImage）。"
                    "最多调用 1-2 次 tool_result_read(expr=...) 精准提取所需字段后，必须立即严格按 resultSchema 输出紧凑 JSON。"
                ),
            },
            executor_cls=executor_cls,
            registry_cls=type(context.tools),
            context_cls=type(context),
        )
    except Exception as exc:
        logger.debug("Distill subagent skipped for %s (%s): %s", tool_name, ref, exc)
        return None

    if not isinstance(res, dict):
        return None
    results = res.get("results")
    if not isinstance(results, list) or not results:
        return None
    first = results[0]
    if not isinstance(first, dict) or not first.get("ok"):
        return None
    distilled = first.get("structured") or first.get("result")
    if not isinstance(distilled, dict):
        return None
    candidate = {"resultRef": ref, "tool": tool_name, "distilled": distilled}
    if len(json.dumps(candidate, ensure_ascii=False)) > inline_limit:
        return None
    return candidate
