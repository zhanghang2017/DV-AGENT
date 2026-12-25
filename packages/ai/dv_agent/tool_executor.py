"""Tool execution service handling validation, policy checks, invocation, offloading, and trace recording."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass
from typing import Any

from .browser_state import StateIntegrityError, wrap_untrusted_content
from .compact import extract_markdown_headings, has_active_skill_read
from .errors import AppError
from .reliability import recovery
from .execution import (
    build_task_snapshot,
    clear_execution_fact_blockers,
    exception_status,
    record_execution_fact,
)
from .local_compute import invocation
from .tool_policy import FILESYSTEM_WRITES, builtin_classification
from .tool_registry import ExecutionPolicy, default_normalize_outcome
from .uncertain_actions import action_fingerprint, build_uncertain_record, record_uncertain_outcome

logger = logging.getLogger(__name__)

LEGACY_TOOL_ALIASES = {
    "task_state_read": "task_state_update",
}

_PRE_EXECUTION_ERROR_CODES = frozenset({
    "DOC_WRITE_NOT_AUTHORIZED",
    "MODAL_IMAGE_PREP_FAILED",
    "INVALID_ARGUMENT",
    "INVALID_TOOL_ARGS",
    "WORKSPACE_CONTRACT_CHANGED",
    "TOOL_BUDGET",
    "TOOL_NOT_ALLOWED",
    "TOOL_DEFERRED_NOT_ACTIVATED",
    "UNCERTAIN_ACTION_BLOCKED",
    "DUPLICATE_APPLIED_ACTION_BLOCKED",
    "PERMISSION_DENIED",
    "BROWSER_TAB_PROTECTED",
    "WEB_SOURCE_OUT_OF_SCOPE",
    "WEB_TARGET_BLOCKED",
    "WEB_TARGET_RATE_LIMITED",
    "WEB_UNSUPPORTED_CONTENT",
    "EVAL_NOT_STARTED",
    "EVAL_INVALID_ARGUMENT",
    "EVAL_SYNTAX",
    "EVAL_STALE_REFERENCE",
    "EVAL_CROSS_FRAME",
    "EVAL_BUSY",
    "CDP_BUSY",
    "EVAL_TAB_FORBIDDEN",
})

_DETERMINISTIC_NO_EFFECT_CODES = _PRE_EXECUTION_ERROR_CODES | frozenset({
    "EVAL_SCRIPT_ERROR",
    "WORKSPACE_EXPORT_FAILED",
    "MODAL_EXEC_FAILED",
    "SANDBOX_UNAVAILABLE",
})


def _extract_offload_text(result: Any, serialized: str) -> tuple[str, Any]:
    """Unwrap pure-text MCP envelopes before offloading to avoid nested JSON escaping bloat."""
    if (
        isinstance(result, dict)
        and isinstance(result.get("content"), list)
        and result["content"]
        and set(result.keys()).issubset({"content", "isError"})
        and not result.get("isError")
        and all(
            isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            for part in result["content"]
        )
    ):
        unwrapped = "\n".join(part["text"] for part in result["content"])
        parsed_inner: Any = None
        if unwrapped.startswith("{") and unwrapped.endswith("}"):
            try:
                candidate = json.loads(unwrapped)
                if isinstance(candidate, dict):
                    parsed_inner = candidate
            except (ValueError, TypeError):
                pass
        return unwrapped, parsed_inner
    return serialized, result


def _is_pre_execution_rejection(error: Exception) -> bool:
    """Return True when an exception deterministically prevented side-effect execution."""
    error_data = getattr(error, "data", None)
    if isinstance(error_data, dict) and (
        error_data.get("executionStarted") is False or error_data.get("effectState") == "none"
    ):
        return True
    code = getattr(error, "code", None)
    return isinstance(error, AppError) and isinstance(code, str) and code.upper() in _PRE_EXECUTION_ERROR_CODES


_NON_DELIVERABLE_STATE_TOOLS = frozenset({
    "todo_update",
    "task_state_update",
    "plan_submit",
    "ask_user",
    "uncertain_action_resolve",
    "tool_search",
    "browser_wait",
    "browser_wait_for",
})
_BUILTIN_ARTIFACT_TOOLS = frozenset({"artifact_write", "artifact_edit", "artifact_submit", "doc_write"})


def _extract_result_dict_candidates(result: Any) -> list[dict]:
    if not isinstance(result, dict):
        return []
    candidates = [result]
    if isinstance(result.get("value"), dict):
        candidates.append(result["value"])
    content = result.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                text = part["text"].strip()
                if text.startswith("{") and text.endswith("}"):
                    try:
                        parsed = json.loads(text)
                        if isinstance(parsed, dict):
                            candidates.append(parsed)
                    except Exception:
                        pass
    return candidates


def _result_reported_unchanged(result: Any) -> bool:
    """Check whether a tool result explicitly indicates no state change occurred."""
    return any(
        item.get("unchanged") is True or item.get("changed") is False or item.get("status") == "unchanged"
        for item in _extract_result_dict_candidates(result)
    )


def _result_reported_applied(result: Any) -> bool:
    """Check whether a tool result carries explicit confirmation that a state change was applied."""
    return any(
        item.get("applied") is True or item.get("changed") is True or item.get("status") == "applied"
        for item in _extract_result_dict_candidates(result)
    )


def is_readonly_eval_call(result: Any = None) -> bool:
    """Return True ONLY when the trusted Host explicitly marked the eval result as read-only.

    Untrusted page JS output ({ok: false}, {changed: false}) and static JS regexes are never
    trusted to prove that arbitrary page script execution had no side effect.
    """
    return isinstance(result, dict) and result.get("trustedReadOnly") is True


def derive_tool_effects(
    tool_name: str,
    args: Any,
    tool_cls: str,
    mutated_page: bool,
    *,
    result: Any = None,
    failed: bool = False,
    effect_unknown: bool = False,
    protocol: str | None = None,
    source: str | None = None,
    original_name: str | None = None,
    effect_type: str | None = None,
    call_id: str | None = None,
    tab_id: str | None = None,
) -> list[dict[str, Any]]:
    """Produce one or more normalized ToolEffect records (supporting multi-artifact outputs)."""
    arg_dict = args if isinstance(args, dict) else {}
    ev_ref = call_id if isinstance(call_id, str) and call_id else None

    def _make(eff_type: str, status: str, resource_id: str | None = None) -> dict[str, Any]:
        eff: dict[str, Any] = {"type": eff_type, "status": status}
        if isinstance(resource_id, str) and resource_id.strip():
            eff["resourceId"] = resource_id.strip()
        if status == "applied" and ev_ref:
            eff["evidenceRefs"] = [ev_ref]
        return eff

    if failed:
        fail_type = "navigation" if tool_cls == "navigation" else ("artifact" if tool_name in _BUILTIN_ARTIFACT_TOOLS else "mutation")
        return [_make(fail_type, "unknown" if effect_unknown else "unchanged", tab_id if fail_type in ("mutation", "navigation") else None)]

    if tool_name in _NON_DELIVERABLE_STATE_TOOLS or tool_cls in ("readonly", "control"):
        return [_make("read", "unchanged")]

    if tool_cls == "navigation":
        nav_target = str(arg_dict.get("tabId") or tab_id or "").strip() or None
        return [_make("navigation", "applied", nav_target)]

    if tool_name in _BUILTIN_ARTIFACT_TOOLS:
        res_id = str(arg_dict.get("name") or (result.get("name") if isinstance(result, dict) else "") or "").strip() or None
        return [_make("artifact", "applied", res_id)]

    if tool_name == "workspace_exec":
        artifacts = result.get("artifacts") if isinstance(result, dict) else None
        if isinstance(artifacts, list) and artifacts:
            effects: list[dict[str, Any]] = []
            for item in artifacts:
                res_id = str(item.get("name") if isinstance(item, dict) else item).strip() or None
                effects.append(_make("artifact", "applied", res_id))
            return effects
        return [_make("read", "unchanged")]

    if tool_name == "browser_tabs" and str(arg_dict.get("action") or "list").strip().lower() in ("list", "select"):
        return [_make("read", "unchanged")]

    if tool_name == "browser_evaluate":
        eval_tab = str(arg_dict.get("tabId") or tab_id or "").strip() or None
        if isinstance(result, dict) and result.get("trustedReadOnly") is True:
            return [_make("read", "unchanged", eval_tab)]
        # Arbitrary page JS output ({applied:true}, {ok:false}, {changed:false}) is untrusted;
        # keep effect status unknown until corroborated by trusted read-back or visual evidence.
        return [_make("mutation", "unknown", eval_tab)]

    if mutated_page:
        page_tab = str(arg_dict.get("tabId") or tab_id or "").strip() or None
        return [_make("mutation", "applied", page_tab)]

    is_mcp = protocol == "mcp" or tool_name.startswith("mcp_")
    if is_mcp:
        if effect_type == "read":
            return [_make("read", "unchanged")]
        if _result_reported_unchanged(result):
            eff_t = effect_type if effect_type in ("mutation", "artifact", "navigation") else "mutation"
            return [_make(eff_t, "unchanged")]
        if effect_type in ("mutation", "artifact", "navigation"):
            res_id = str(arg_dict.get("path") or arg_dict.get("destination") or arg_dict.get("resourceId") or "").strip() or None
            return [_make(effect_type, "unknown" if effect_unknown else "applied", res_id)]
        if source == "mcp:builtin-filesystem" and (original_name or "") in FILESYSTEM_WRITES:
            res_id = str(arg_dict.get("path") or arg_dict.get("destination") or "").strip() or None
            return [_make("artifact", "unknown" if effect_unknown else "applied", res_id)]
        if tool_cls == "side_effect":
            res_id = str(arg_dict.get("path") or arg_dict.get("resourceId") or arg_dict.get("id") or "").strip() or None
            if not effect_unknown and _result_reported_applied(result):
                return [_make("mutation", "applied", res_id)]
            # External MCP tools returning bare success without declared effect contract require verification.
            return [_make("mutation", "unknown", res_id)]
        return [_make("mutation", "unknown")]

    if tool_cls == "side_effect":
        if effect_type == "read":
            return [_make("read", "unchanged")]
        if _result_reported_unchanged(result):
            eff_t = effect_type if effect_type in ("mutation", "artifact", "navigation") else "mutation"
            return [_make(eff_t, "unchanged")]
        eff_t = effect_type if effect_type in ("mutation", "artifact", "navigation") else "mutation"
        res_id = str(arg_dict.get("path") or arg_dict.get("name") or arg_dict.get("tabId") or tab_id or "").strip() or None
        return [_make(eff_t, "unknown" if effect_unknown else "applied", res_id)]

    return [_make("read", "unchanged")]


def derive_tool_effect(
    tool_name: str,
    args: Any,
    tool_cls: str,
    mutated_page: bool,
    *,
    result: Any = None,
    failed: bool = False,
    effect_unknown: bool = False,
    protocol: str | None = None,
    source: str | None = None,
    original_name: str | None = None,
    effect_type: str | None = None,
    call_id: str | None = None,
    tab_id: str | None = None,
) -> dict[str, Any]:
    """Produce a single normalized ToolEffect (first effect from derive_tool_effects)."""
    return derive_tool_effects(
        tool_name,
        args,
        tool_cls,
        mutated_page,
        result=result,
        failed=failed,
        effect_unknown=effect_unknown,
        protocol=protocol,
        source=source,
        original_name=original_name,
        effect_type=effect_type,
        call_id=call_id,
        tab_id=tab_id,
    )[0]


@dataclass
class ToolBatchResult:
    """Outcome summary for a batch of tool calls in one ReAct step."""

    mutated_page: bool
    last_failed: bool
    last_error: str
    policy_blocked: bool
    circuit_broken: bool
    stop_tool_hit: bool
    last_known_url: str
    last_action_sig: Any
    same_action_streak: int
    wrote_state: bool = False
    progress_kind: str = "no_progress"
    uncertain_side_effect: bool = False


def _ledger_browser_scope(ledger: Any, run: dict, tab_id: str | None = None) -> str | None:
    if not hasattr(ledger, "browser_scope"):
        return None
    try:
        return ledger.browser_scope(run, tab_id=tab_id)
    except TypeError:
        return ledger.browser_scope(run)


def _ledger_is_tool_disabled(ledger: Any, identity: str, run: dict, tab_id: str | None = None) -> bool:
    if hasattr(ledger, "is_tool_disabled"):
        try:
            return bool(ledger.is_tool_disabled(identity, run, tab_id=tab_id))
        except TypeError:
            return bool(ledger.is_tool_disabled(identity, run))
    return identity in getattr(ledger, "disabled_tools", ())


class ToolExecutionService:
    """Executes tool_calls sequentially within a step with policy, circuit-breaker, and trace enforcement."""

    def _handle_tool_exception(
        self,
        *,
        error: Exception,
        tool_name: str,
        args: Any,
        dispatched: bool,
        tracks_uncertain: bool,
        desc: Any,
        browser_state: Any,
        run: dict,
        trace: dict,
        media: Any,
        ledger: Any,
        round_idx: int | None = None,
    ) -> tuple[dict[str, Any], bool, bool, bool]:
        """Classify an exception, update trace/ledger/domain state, and return (result, not_started, effect_unknown, policy_blocked)."""
        raw_data = getattr(error, "data", {})
        error_data = raw_data if isinstance(raw_data, dict) else {}
        error_code = str(getattr(error, "code", "") or "").upper()
        not_started = _is_pre_execution_rejection(error)
        stage = trace.get("executionPhase")
        explicit_failed_state = str(error_data.get("executionState") or "").strip().lower() == "failed"
        deterministic_no_effect = (
            not_started
            or error_code in _DETERMINISTIC_NO_EFFECT_CODES
            or explicit_failed_state
            or stage in {"preparing", "computing", "committed"}
        )
        effect_unknown = dispatched and not deterministic_no_effect and tracks_uncertain
        policy_blocked = error_code == "TOOL_NOT_ALLOWED"
        outcome = exception_status(error)
        try:
            if desc and desc.domain_update:
                desc.domain_update(
                    browser_state=browser_state,
                    run=run,
                    trace=trace,
                    tool_name=tool_name,
                    args=args,
                    result=None,
                    status="unknown" if dispatched and not not_started else "failed",
                    media=media,
                    round_idx=round_idx,
                    capabilities=getattr(desc, "capabilities", None),
                )
        finally:
            if stage == "committed":
                record_uncertain_outcome(run, trace, status="failed", effect_certainty="certain")
            elif effect_unknown:
                record_uncertain_outcome(run, trace, status="unknown", effect_certainty="unknown", detail=str(error))
            else:
                record_uncertain_outcome(run, trace, status="failed", effect_certainty="not_applied", detail=str(error))
            ledger.finish(trace, outcome, error)
        detail = str(error) if isinstance(error, AppError) else "工具执行失败，请检查参数；结果未知时请读取核实"
        trace.update(status="失败", detail=detail[:2000])
        result: dict[str, Any] = {"error": trace["detail"]}
        if isinstance(error, AppError):
            result["code"] = error.code
            if (
                error_data
                or tool_name == "browser_evaluate"
                or error.code in {"TOOL_NOT_ALLOWED", "TOOL_DEFERRED_NOT_ACTIVATED", "TOOL_TIMEOUT", "TOOL_CANCELLED"}
            ):
                result.update(code=error.code, **error_data)
        return result, not_started, effect_unknown, policy_blocked

    async def _serialize_and_offload_result(
        self,
        *,
        tool_name: str,
        args: Any,
        result: Any,
        failed: bool,
        desc: Any,
        rt: Any,
        run: dict,
        trace: dict,
        ledger: Any,
        model_messages: list[dict],
        budget: dict,
    ) -> str:
        """Serialize a tool result, track skill reads, offload oversized payloads, and wrap untrusted output."""
        serialized = json.dumps(result, ensure_ascii=False)
        remaining_tokens = max(2000, budget["input_budget"] - ledger.estimate_with_anchor(model_messages))
        inline_limit = min(12000, max(4000, remaining_tokens * 2))
        max_chars = min(18000, inline_limit + 6000)
        skill_batch = (
            tool_name == "skill_read"
            and isinstance(result, dict)
            and isinstance(result.get("files"), dict)
            and isinstance(result.get("id"), str)
        )
        if skill_batch:
            trace["skillResources"] = [
                {"id": result["id"], "file": name}
                for name, text in result["files"].items()
                if isinstance(text, str)
            ]
        elif tool_name == "skill_read" and not failed and isinstance(result, str):
            trace["skillResources"] = [{"id": args.get("id"), "file": args.get("file") or "SKILL.md"}]

        # For successful pure-text MCP envelopes, unwrap first so nested JSON escaping does not falsely trip inline_limit.
        pure_text_mcp = False
        unwrapped_text = serialized
        index_candidate: Any = result
        if not failed and not skill_batch:
            unwrapped_text, index_candidate = _extract_offload_text(result, serialized)
            pure_text_mcp = unwrapped_text is not serialized
        effective_payload = unwrapped_text if pure_text_mcp else serialized

        if len(effective_payload) > max_chars:
            if skill_batch:
                message_content = json.dumps({
                    "id": result["id"],
                    "fileIndex": [
                        {
                            "file": name,
                            "chars": len(text),
                            "headings": extract_markdown_headings(text),
                            "preview": text[:600],
                        }
                        if isinstance(text, str)
                        else {"file": name, "value": text}
                        for name, text in result["files"].items()
                    ],
                    "note": "批读总长超过本轮上限，已提供各文件目录与头部预览；如需完整正文，请按需逐个调用 skill_read(id=..., file=...)",
                }, ensure_ascii=False)
            else:
                message_content = effective_payload[:max_chars] + f"\n...[内容过长已截断，共 {len(effective_payload)} 字符]"
        else:
            message_content = effective_payload

        should_offload = not failed and (
            ((desc is None or desc.allow_offload) and len(effective_payload) > inline_limit)
            or (tool_name == "skill_read" and len(serialized) > max_chars)
        )
        if should_offload:
            host_fn = getattr(rt, "host", None)
            if callable(host_fn):
                try:
                    offload_text, offload_index_candidate = (
                        (serialized, result) if skill_batch else (unwrapped_text, index_candidate)
                    )
                    saved = await host_fn(
                        "toolResult.save",
                        {
                            "runId": run.get("parentRunId") or run["runId"],
                            "tool": tool_name,
                            "content": offload_text,
                            "callId": str(trace.get("id") or ""),
                            "outputIndex": 0,
                            "holderKind": "message",
                            "holderId": str(trace.get("id") or ""),
                        },
                    )
                    if isinstance(saved, dict) and isinstance(saved.get("ref"), str):
                        res_meta = saved.get("resource") if isinstance(saved.get("resource"), dict) else None
                        if res_meta:
                            trace["resourceRef"] = {
                                "resourceId": res_meta.get("resourceId"),
                                "version": res_meta.get("version"),
                            }
                        if skill_batch:
                            offload_payload: dict[str, Any] = {
                                "resultRef": saved["ref"],
                                "tool": tool_name,
                                "id": result["id"],
                                "totalChars": saved.get("totalChars", len(offload_text)),
                                "fileIndex": [
                                    {
                                        "file": name,
                                        "chars": len(text),
                                        "headings": extract_markdown_headings(text),
                                        "preview": text[:600],
                                    }
                                    if isinstance(text, str)
                                    else {"file": name, "value": text}
                                    for name, text in result["files"].items()
                                ],
                                "note": "批读总长超过上限已外存，已保留每个文件的标题目录与头部预览；如需某文件完整正文，请优先逐个调用 skill_read(id=..., file=...) 或使用 tool_result_read(ref=..., query=...)",
                            }
                        else:
                            offload_payload = {
                                "resultRef": saved["ref"],
                                **({"resource": res_meta} if res_meta else {}),
                                "tool": tool_name,
                                "totalChars": saved.get("totalChars", len(offload_text)),
                                "previewChars": 4000,
                                "preview": offload_text[:4000],
                                "note": f"结果超过 {inline_limit} 字符已外存，如需查看后续片段或按关键词检索请调用 tool_result_read",
                            }
                            if isinstance(offload_index_candidate, dict):
                                index_source = (
                                    offload_index_candidate.get("value")
                                    if isinstance(offload_index_candidate.get("value"), dict)
                                    else offload_index_candidate
                                )
                                if isinstance(index_source, dict) and len(index_source) > 1:
                                    offload_payload["keyIndex"] = [
                                        {
                                            "key": str(k),
                                            "chars": len(v) if isinstance(v, str) else len(json.dumps(v, ensure_ascii=False)),
                                        }
                                        for k, v in list(index_source.items())[:50]
                                    ]
                        message_content = json.dumps(offload_payload, ensure_ascii=False)
                except Exception as save_err:
                    logger.warning("toolResult.save failed for %s: %s", tool_name, save_err)
                    trace["resultPersistFailed"] = True
                    trace["resultPersistError"] = str(save_err)
                    if len(serialized) > max_chars:
                        message_content = json.dumps({
                            "ok": not failed,
                            "persistFailed": True,
                            "persistError": str(save_err),
                            "totalChars": len(serialized),
                            "preview": serialized[:max_chars],
                            "note": "工具操作已完成，但完整结果外存失败；不可将原操作视为失败，且不得假定完整正文已持久化。",
                        }, ensure_ascii=False)

        if desc and desc.untrusted_output and (not failed or tool_name == "browser_evaluate"):
            message_content = wrap_untrusted_content(message_content)
        return message_content

    async def execute_batch(
        self,
        *,
        context: Any,
        rt: Any,
        run: dict,
        chat: dict,
        ledger: Any,
        media: Any,
        browser_state: Any,
        tool_calls: list[dict],
        tools: list[dict],
        model_messages: list[dict],
        budget: dict,
        tool_counts: dict[str, int],
        total_tool_rounds: int,
        stop_on_tools: Any,
        last_known_url: str,
        last_action_sig: Any,
        same_action_streak: int,
    ) -> ToolBatchResult:
        mutated_page = False
        wrote_state = False
        last_failed = False
        last_error = ""
        policy_blocked = False
        circuit_broken = False
        stop_tool_hit = False
        batch_confirmed_write = False
        batch_new_evidence = False
        batch_uncertain_side_effect = False
        batch_non_waiting_calls = 0
        batch_waiting_calls = 0
        batch_tool_names: list[str] = []
        ask_user_barrier_hit = False
        allowed_names = {definition["function"]["name"] for definition in tools}

        run["undispatchedCallIds"] = [item["id"] for item in tool_calls]
        for index, call in enumerate(tool_calls):
            ledger.check()
            trace = {
                "id": call["id"],
                "runId": run["runId"],
                "name": call["function"]["name"],
                "target": run["tabId"],
                "status": "执行中",
                "detail": "",
            }
            chat["traces"].append(trace)
            if getattr(rt, "user_handoff_requested", False):
                msg = "用户已主动接管网页，本批后续未执行操作已取消"
                trace.update(status="已取消", detail=msg)
                trace["invocationStatus"] = "cancelled"
                batch_waiting_calls += 1
                chat["messages"].append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps({"error": msg}, ensure_ascii=False),
                })
                await rt.checkpoint()
                continue
            if ask_user_barrier_hit:
                msg = "因前置 ask_user 等待用户回答，本工具已跳过执行"
                trace.update(status="已跳过", detail=msg)
                trace["invocationStatus"] = "skipped"
                batch_waiting_calls += 1
                chat["messages"].append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps({"deferred": True, "code": "ASK_USER_BARRIER", "note": msg}, ensure_ascii=False),
                })
                await rt.checkpoint()
                continue

            ledger.begin(trace, "tool")
            tool_name = call["function"]["name"]
            canonical_name = LEGACY_TOOL_ALIASES.get(tool_name, tool_name)
            batch_tool_names.append(canonical_name)
            args: Any = call["function"].get("arguments") or "{}"
            failed = False
            effect_unknown = False
            not_started = False
            dispatched = False
            tracks_uncertain = False
            result: Any = None
            desc = context.tools.descriptor(tool_name if tool_name in context.tools.entries else canonical_name) if hasattr(context.tools, "descriptor") else None
            if tool_name == "task_state_read":
                tool_cls = "readonly"
            elif tool_name in LEGACY_TOOL_ALIASES:
                tool_cls = context.tools.classifications.get(canonical_name) or builtin_classification(canonical_name)
            else:
                tool_cls = context.tools.classifications.get(tool_name)
            tool_protocol = getattr(context.tools, "protocols", {}).get(tool_name if tool_name in context.tools.entries else canonical_name)
            policy = getattr(desc, "execution", ExecutionPolicy())
            trace["classification"] = tool_cls
            trace["tracksUncertainEffects"] = tool_cls in ("side_effect", "unknown") and policy.track_uncertain_effects
            tool_source = tool_protocol or "builtin"
            try:
                await rt.checkpoint()
                raw_arguments = call["function"].get("arguments") or "{}"
                try:
                    args = json.loads(raw_arguments)
                except json.JSONDecodeError as json_err:
                    raise AppError(
                        f"工具 {tool_name} 参数 JSON 解析失败（第 {json_err.pos} 字符：{json_err.msg}），请检查引号与转义后重新调用",
                        "INVALID_TOOL_ARGS",
                    ) from json_err
                if not isinstance(args, dict):
                    raise AppError("工具参数必须为对象", "INVALID_TOOL_ARGS")
                trace["arguments"] = copy.deepcopy(args)
                if tool_name.startswith("artifact_") and isinstance(args.get("name"), str):
                    trace["target"] = f"artifact:{args['name']}"
                elif tool_name == "tool_result_read" and isinstance(args.get("ref"), str):
                    trace["target"] = f"ref:{args['ref']}"
                elif tool_name == "skill_read" and isinstance(args.get("id"), str):
                    trace["target"] = f"skill:{args['id']}"
                elif tool_name.startswith(("task_state_", "todo_", "plan_", "verification_", "workspace_")) or tool_name in {"ask_user", "parallel_tasks", "artifact_list", "doc_read", "doc_write"}:
                    trace["target"] = f"internal:{tool_name}"
                if desc and desc.pre_dispatch:
                    desc.pre_dispatch(run=run, chat=chat, args=args, tool_name=canonical_name, classification=tool_cls)
                identity = context.tools.entries.get(canonical_name, (None, None, canonical_name))[2]
                explicit_tab_id = (
                    args.get("tabId").strip()
                    if isinstance(args, dict) and isinstance(args.get("tabId"), str) and args["tabId"].strip()
                    else None
                )
                is_browser_scoped = canonical_name.startswith("browser_") or tool_source == "official_playwright_mcp"
                browser_scope_key = _ledger_browser_scope(ledger, run, explicit_tab_id) if is_browser_scoped else None
                was_tool_disabled = _ledger_is_tool_disabled(ledger, identity, run, explicit_tab_id)
                try:
                    circuit_reason = ledger.check_call_circuit(
                        identity,
                        args,
                        run=run,
                        scope=browser_scope_key,
                        tab_id=explicit_tab_id,
                    )
                except TypeError:
                    circuit_reason = ledger.check_call_circuit(
                        identity,
                        args,
                        run=run,
                        scope=browser_scope_key,
                    )
                if not circuit_reason and desc and desc.streak_scoped:
                    action_sig = (last_known_url, canonical_name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                    if action_sig == last_action_sig:
                        same_action_streak += 1
                    else:
                        last_action_sig = action_sig
                        same_action_streak = 1
                    if same_action_streak >= 3:
                        circuit_reason = f"工具 {tool_name} 在同一页面连续 {same_action_streak} 次以相同参数空转，已触发防鬼打墙熔断，请更换操作路径"
                if circuit_reason:
                    circuit_broken = True
                    last_failed = True
                    last_error = circuit_reason
                    circuit_code = "TOOL_DISABLED" if was_tool_disabled else "TOOL_CIRCUIT_OPEN"
                    trace.update(status="已熔断", detail=circuit_reason, circuitBroken=True, errorCode=circuit_code)
                    ledger.finish(trace, "circuit_broken")
                    record_execution_fact(
                        run,
                        call_id=call["id"],
                        tool_name=canonical_name,
                        result={"error": circuit_reason, "circuitBroken": True, "code": circuit_code},
                        trace=trace,
                        failed=True,
                        effect_unknown=False,
                        error_code=circuit_code,
                        error_message=circuit_reason,
                        tool_cls=tool_cls or "unknown",
                        tool_source=tool_source,
                        scope_key=browser_scope_key or f"tool:{identity}",
                        is_internal=False,
                    )
                    chat["messages"].append({
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps({"error": circuit_reason, "circuitBroken": True, "code": circuit_code}, ensure_ascii=False),
                    })
                    await rt.checkpoint()
                    continue

                if tool_name not in allowed_names and canonical_name not in allowed_names:
                    if canonical_name in getattr(context, "deferred_tool_names", ()):
                        raise AppError(
                            f'工具 {canonical_name} 为延迟加载扩展工具，尚未激活；请先调用 tool_search({{"names": ["{canonical_name}"]}}) 激活后再调用',
                            "TOOL_DEFERRED_NOT_ACTIVATED",
                        )
                    raise AppError("当前模式或执行阶段不允许调用此工具", "TOOL_NOT_ALLOWED")

                tracks_uncertain = trace["tracksUncertainEffects"]

                if run.get("unresolvedUncertainActions") and tool_cls in ("side_effect", "unknown"):
                    raise AppError(
                        "上轮中断存在结果未知的写操作，请先调用只读工具核查目标状态并通过 uncertain_action_resolve 逐项核实，或交由用户确认后再执行",
                        "UNCERTAIN_ACTION_BLOCKED",
                    )
                if tracks_uncertain:
                    fp = action_fingerprint(run.get("profileId") or "", canonical_name, args, source=tool_source)
                    if fp in set(run.get("appliedActionFingerprints") or []) and fp not in set(run.get("reauthorizedFingerprints") or []):
                        raise AppError(
                            f"操作 {tool_name} 与此前已确认生效的操作相同，已被防重复提交保护拦截；如确需再次执行，请先通过 uncertain_action_resolve（conclusion='reauthorize'）获取用户授权",
                            "DUPLICATE_APPLIED_ACTION_BLOCKED",
                        )

                limit = context.tools.limit(rt.config.settings, canonical_name)
                if tool_counts.get(canonical_name, 0) >= limit:
                    raise AppError(f"工具 {canonical_name} 已达到本轮 {limit} 次调用上限")
                tool_counts[canonical_name] = tool_counts.get(canonical_name, 0) + 1
                rt.active_tool_call_id = call["id"]
                if tool_name == "skill_read" and "files" not in args and has_active_skill_read(chat, str(args.get("id") or ""), str(args.get("file") or "SKILL.md")):
                    result = {
                        "id": args.get("id"),
                        "file": args.get("file") or "SKILL.md",
                        "deduplicated": True,
                        "note": "该技能内容已在上文加载且未被清除，请直接参考上文内容，无需重复读取",
                    }
                else:
                    if tracks_uncertain:
                        trace["uncertainRecord"] = build_uncertain_record(
                            call["id"],
                            run,
                            canonical_name,
                            args,
                            source=tool_source,
                            classification=tool_cls,
                            last_known_url=last_known_url,
                        )
                        trace["effectCertainty"] = "unknown"
                    run["undispatchedCallIds"] = [item["id"] for item in tool_calls[index + 1:]]
                    dispatched = True
                    if tool_name == "task_state_read" and tool_name not in context.tools.entries:
                        result = {
                            "current": copy.deepcopy(run.get("taskState") or {}),
                            "previous": copy.deepcopy(run.get("previousTaskState")),
                            "snapshot": build_task_snapshot(run),
                        }
                    else:
                        trace["executionLocation"] = policy.location
                        trace["executionPhase"] = "preparing" if policy.location == "isolated" else "dispatched"
                        with invocation(trace, ledger):
                            result = await context.tools.call(tool_name if tool_name in context.tools.entries else canonical_name, args)

                outcome_obj = (
                    desc.normalize_result(tool_name, result)
                    if desc and desc.normalize_result
                    else default_normalize_outcome(tool_name, result, protocol=tool_protocol)
                )
                result = outcome_obj.result
                reported_error = outcome_obj.reported_error
                trace["reportedError"] = reported_error
                failed = reported_error
                effect_unknown = outcome_obj.effect_certainty == "unknown" and tracks_uncertain
                if outcome_obj.diagnostic_status == "timeout":
                    trace["resultState"] = "none" if outcome_obj.effect_certainty == "not_applied" else "unknown"
                if outcome_obj.error_message:
                    last_error = outcome_obj.error_message

                structured_web_read = canonical_name in ("web_fetch", "web_search", "browser_navigate")
                value_status = None
                evidence_available = canonical_name != "web_search"
                if structured_web_read and isinstance(result, dict):
                    value_status = result.get("contentStatus")
                    if value_status:
                        trace["contentStatus"] = value_status
                        evidence_available = value_status == "usable"
                    if result.get("requestStatus"):
                        trace["requestStatus"] = result["requestStatus"]
                    if isinstance(result.get("executed"), bool):
                        trace["executed"] = result["executed"]
                    if result.get("failureReason"):
                        trace["failureReason"] = result["failureReason"]
                    if isinstance(result.get("recovery"), dict):
                        trace["webRecovery"] = result["recovery"]
                    if isinstance(result.get("items"), list) and canonical_name == "web_fetch":
                        evidence_available = any(
                            (item.get("result") or {}).get("contentStatus") == "usable" for item in result["items"]
                        )
                    if result.get("userTab") is True and isinstance(result.get("tabId"), str):
                        trace["openedTabId"] = result["tabId"]
                if evidence_available and not failed and (desc.evidence_eligible if desc else (tool_cls == "readonly" and tool_name not in {"task_state_read", "tool_result_read", "skill_read", "parallel_tasks"})):
                    trace["verifiedRead"] = True

                record_uncertain_outcome(
                    run,
                    trace,
                    status=outcome_obj.diagnostic_status or outcome_obj.status,
                    effect_certainty=outcome_obj.effect_certainty,
                    detail=last_error,
                )

                media_result = media.ingest_tool_result_details(tool_name, call["id"], result, total_tool_rounds)
                result = media_result.cleaned_result
                updated_ids = getattr(media_result, "updated_resource_ids", ()) or ()
                if updated_ids:
                    from .visual_compare import (
                        invalidate_visual_states_for_reference,
                        mark_visual_evidence_stale,
                        reopen_stale_visual_todos,
                    )
                    for updated_ref_id in updated_ids:
                        invalidate_visual_states_for_reference(run, updated_ref_id)
                        mark_visual_evidence_stale(run, reference_id=updated_ref_id)
                        reopen_stale_visual_todos(run, reference_id=updated_ref_id)
                call_mutated_page = False
                if desc and desc.domain_update:
                    bs_info = desc.domain_update(
                        browser_state=browser_state,
                        run=run,
                        trace=trace,
                        tool_name=tool_name,
                        args=args,
                        result=result,
                        status=outcome_obj.status,
                        media=media,
                        round_idx=total_tool_rounds,
                        capabilities=getattr(desc, "capabilities", None),
                    )
                    if bs_info.get("mutated_page"):
                        mutated_page = True
                        call_mutated_page = True
                    if bs_info.get("last_url"):
                        last_known_url = bs_info["last_url"]
                    if bs_info.get("last_url") or last_known_url:
                        trace["observedUrl"] = bs_info.get("last_url") or last_known_url
                    if bs_info.get("reset_streak"):
                        last_action_sig, same_action_streak = None, 0
                tool_effects = derive_tool_effects(
                    canonical_name,
                    args,
                    tool_cls or "unknown",
                    call_mutated_page,
                    result=result,
                    failed=failed,
                    effect_unknown=effect_unknown,
                    protocol=tool_protocol,
                    source=desc.source if desc else tool_source,
                    original_name=desc.original_name if desc else None,
                    effect_type=desc.effect_type if desc else None,
                    call_id=call["id"],
                    tab_id=run.get("tabId"),
                )
                trace["toolEffect"] = tool_effects[0]
                if len(tool_effects) > 1:
                    trace["toolEffects"] = tool_effects
                if not failed:
                    from .state_machine import fulfill_task_requirement
                    for eff in tool_effects:
                        if eff["status"] == "applied" and (
                            eff["type"] == "mutation"
                            or (eff["type"] == "artifact" and canonical_name != "workspace_exec")
                        ):
                            wrote_state = True
                            fulfill_task_requirement(
                                run,
                                eff["type"],
                                evidence_ref=call["id"],
                                resource_id=eff.get("resourceId"),
                            )
                        if eff["status"] == "unknown" and eff["type"] in ("mutation", "artifact", "navigation"):
                            batch_uncertain_side_effect = True
                    # Confirmed target write: trusted applied write effect (never browser_evaluate unknown,
                    # never navigation/files/todo/task_state/self-reported page ok) or passed verification.
                    if any(
                        eff["status"] == "applied"
                        and (
                            (eff["type"] == "artifact" and canonical_name != "workspace_exec")
                            or (eff["type"] == "mutation" and canonical_name != "browser_evaluate")
                        )
                        for eff in tool_effects
                    ):
                        batch_confirmed_write = True
                    elif canonical_name == "verification_submit" and isinstance(result, dict) and result.get("passed") is True:
                        batch_confirmed_write = True
                trace.update(status="调用失败" if reported_error else "调用结束", detail=json.dumps(result, ensure_ascii=False)[:4000])
                ledger.finish(trace, outcome_obj.diagnostic_status or ("failed" if reported_error else "succeeded"))
            except asyncio.CancelledError:
                if desc and desc.domain_update:
                    try:
                        desc.domain_update(
                            browser_state=browser_state,
                            run=run,
                            trace=trace,
                            tool_name=tool_name,
                            args=args,
                            result=None,
                            status="cancelled" if dispatched else "failed",
                            media=media,
                            round_idx=total_tool_rounds,
                            capabilities=getattr(desc, "capabilities", None),
                        )
                    except StateIntegrityError:
                        pass
                stage = trace.get("executionPhase")
                if stage == "committed":
                    detail, certainty = "已停止；产物已写入", "certain"
                elif not dispatched:
                    detail, certainty = "已停止，未执行", "not_applied"
                elif tool_cls == "readonly" or stage in {"preparing", "computing"}:
                    detail, certainty = "已停止", "not_applied"
                elif tracks_uncertain or stage == "submitting":
                    detail, certainty = "已停止；已发出的操作可能已经生效", "unknown"
                else:
                    detail, certainty = "已停止", "unknown"
                trace.update(status="已停止", detail=detail)
                record_uncertain_outcome(run, trace, status="cancelled", effect_certainty=certainty, detail=detail)
                ledger.finish(trace, "cancelled")
                chat["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"error": trace["detail"]}, ensure_ascii=False)})
                raise
            except StateIntegrityError as error:
                if dispatched and tracks_uncertain:
                    record_uncertain_outcome(run, trace, status="unknown", effect_certainty="unknown", detail=str(error))
                ledger.finish(trace, "failed", error)
                raise
            except Exception as error:
                failed = True
                result, not_started, effect_unknown, hit_policy_block = self._handle_tool_exception(
                    error=error,
                    tool_name=tool_name,
                    args=args,
                    dispatched=dispatched,
                    tracks_uncertain=tracks_uncertain,
                    desc=desc,
                    browser_state=browser_state,
                    run=run,
                    trace=trace,
                    media=media,
                    ledger=ledger,
                    round_idx=total_tool_rounds,
                )
                if hit_policy_block:
                    policy_blocked = True
                last_error = str(result.get("error") or "")

            if failed and isinstance(result, dict):
                err_code_upper = str(result.get("code") or "").upper()
                advice = recovery(err_code_upper, dispatched and not not_started, effect_unknown)
                trace["recovery"] = advice
                result["recovery"] = advice
                if (
                    tool_name in ("readImage", "readimage", "image_crop", "browser_visual_compare")
                    and err_code_upper in {"IMAGE_REF_NOT_FOUND", "ATTACHMENT_NOT_FOUND", "INVALID_ARGUMENT"}
                    and media is not None
                    and hasattr(media, "list_available_image_ids")
                    and "availableImageIds" not in result
                ):
                    avail_ids = media.list_available_image_ids()
                    if avail_ids:
                        result["availableImageIds"] = avail_ids
            last_failed = failed
            if not failed:
                last_error = ""
                policy_blocked = False
            if not failed and stop_on_tools and tool_name in stop_on_tools:
                if tool_name != "plan_submit" or (isinstance(result, dict) and result.get("approved") is True):
                    stop_tool_hit = True
            identity = context.tools.entries.get(tool_name, (None, None, tool_name))[2]
            explicit_tab_id = (
                args.get("tabId").strip()
                if isinstance(args, dict) and isinstance(args.get("tabId"), str) and args["tabId"].strip()
                else None
            )
            is_browser_scoped = canonical_name.startswith("browser_") or tool_source == "official_playwright_mcp"
            err_code_for_ledger = str(result.get("code") or "").upper() if (failed and isinstance(result, dict)) else None
            browser_scope_key = _ledger_browser_scope(ledger, run, explicit_tab_id) if is_browser_scoped else None
            try:
                outcome_flags = ledger.record_call_outcome(
                    identity,
                    args,
                    failed,
                    error_code=err_code_for_ledger,
                    run=run,
                    scoped_browser=is_browser_scoped,
                    tab_id=explicit_tab_id,
                )
            except TypeError:
                outcome_flags = ledger.record_call_outcome(
                    identity,
                    args,
                    failed,
                    error_code=err_code_for_ledger,
                    run=run,
                    scoped_browser=is_browser_scoped,
                )
            fact_error_code = err_code_for_ledger
            fact_error_message = last_error if failed else None
            if outcome_flags["tool_disabled"]:
                circuit_broken = True
                trace["circuitBroken"] = True
                run["toolDisabledWarning"] = f"工具 {tool_name} 已连续失败 6 次，本轮已熔断停用。请改用其他方式或向用户汇总当前进度。"
                if not fact_error_code or fact_error_code not in {"TAB_QUARANTINED", "TAB_RECOVERING", "BROWSER_RECHECK_REQUIRED"}:
                    fact_error_code = "TOOL_DISABLED"
                    fact_error_message = run["toolDisabledWarning"]
            if fact_error_code in {"TAB_QUARANTINED", "TAB_RECOVERING", "BROWSER_RECHECK_REQUIRED"}:
                scope_key = _ledger_browser_scope(ledger, run, explicit_tab_id)
            elif is_browser_scoped:
                scope_key = browser_scope_key
            elif fact_error_code in {"TOOL_DISABLED", "TOOL_CIRCUIT_OPEN"} or not failed:
                scope_key = f"tool:{identity}"
            else:
                scope_key = None
            record_execution_fact(
                run,
                call_id=call["id"],
                tool_name=canonical_name,
                result=result,
                trace=trace,
                tool_effects=trace.get("toolEffects") or ([trace["toolEffect"]] if isinstance(trace.get("toolEffect"), dict) else None),
                failed=failed,
                effect_unknown=effect_unknown,
                error_code=fact_error_code,
                error_message=fact_error_message,
                tool_cls=tool_cls or "unknown",
                tool_source=tool_source,
                scope_key=scope_key,
                is_internal=(tool_cls == "control" or canonical_name in {"verification_submit", "completion_submit"}),
            )
            if not failed and canonical_name == "browser_task_resolve":
                clear_execution_fact_blockers(run, codes={"BROWSER_RECHECK_REQUIRED"})
            if not failed and hasattr(ledger, "bump_tab_generation"):
                should_bump_tab = (
                    (canonical_name == "browser_handoff" and isinstance(result, dict) and result.get("resumed") is True)
                    or canonical_name in ("browser_navigate", "browser_navigate_back", "browser_close")
                    or (canonical_name == "browser_tabs" and isinstance(args, dict) and args.get("action") == "close")
                )
                if should_bump_tab:
                    affected_tab = (
                        str(
                            (result.get("closedTabId") if isinstance(result, dict) else None)
                            or (result.get("tabId") if isinstance(result, dict) and canonical_name == "browser_handoff" else None)
                            or explicit_tab_id
                            or run.get("tabId")
                            or ""
                        ).strip()
                        or None
                    )
                    old_scope = ledger.bump_tab_generation(run, tab_id=affected_tab)
                    clear_execution_fact_blockers(
                        run,
                        scope_key=old_scope,
                        codes={"TAB_QUARANTINED", "TAB_RECOVERING", "TOOL_DISABLED", "TOOL_CIRCUIT_OPEN"},
                    )
            if (
                not failed
                and canonical_name == "uncertain_action_resolve"
                and not run.get("unresolvedUncertainActions")
                and hasattr(ledger, "clear_browser_scope")
            ):
                ledger.clear_browser_scope()
                clear_execution_fact_blockers(run, scope_key=ledger.browser_scope(run))
            if outcome_flags["repeat_warning"]:
                run["repeatWarning"] = True
                trace["repeatWarning"] = True

            is_waiting_call = (
                canonical_name in {"ask_user", "browser_handoff", "browser_wait", "browser_wait_for"}
                or (
                    isinstance(result, dict)
                    and isinstance(result.get("polling"), dict)
                    and bool(result["polling"].get("waiting"))
                )
            )
            if is_waiting_call:
                batch_waiting_calls += 1
            else:
                batch_non_waiting_calls += 1
                if effect_unknown:
                    batch_uncertain_side_effect = True
                if not failed:
                    if canonical_name not in _NON_DELIVERABLE_STATE_TOOLS:
                        if hasattr(ledger, "evaluate_call_evidence"):
                            if ledger.evaluate_call_evidence(identity, result, failed=False, tool_name=canonical_name):
                                batch_new_evidence = True

            message_content = await self._serialize_and_offload_result(
                tool_name=tool_name,
                args=args,
                result=result,
                failed=failed,
                desc=desc,
                rt=rt,
                run=run,
                trace=trace,
                ledger=ledger,
                model_messages=model_messages,
                budget=budget,
            )
            chat["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": message_content})
            if canonical_name == "ask_user":
                ask_user_barrier_hit = True
            await rt.checkpoint()

        # Settle progress & stagnation once per completed tool batch (decoupled from mutated_page risk flag).
        if batch_confirmed_write:
            progress_kind = "confirmed_write"
        elif batch_non_waiting_calls == 0 and batch_waiting_calls > 0:
            progress_kind = "waiting"
        elif batch_new_evidence:
            progress_kind = "new_evidence"
        else:
            progress_kind = "no_progress"

        if hasattr(ledger, "record_batch_progress"):
            try:
                progress_signal = ledger.record_batch_progress(
                    progress_kind=progress_kind,
                    uncertain_side_effect=batch_uncertain_side_effect,
                    tool_names=batch_tool_names,
                    mutated_state=bool(wrote_state or mutated_page),
                )
            except TypeError:
                progress_signal = ledger.record_batch_progress(
                    progress_kind=progress_kind,
                    uncertain_side_effect=batch_uncertain_side_effect,
                    tool_names=batch_tool_names,
                )
            if progress_signal == "replan":
                run["streakWarning"] = (
                    "连续 3 个工具批次均未产生新的有效证据或已确认状态变化。"
                    "请立即重新规划：更换数据源/执行路径、先执行最小验证写入，或通过 ask_user 确认阻塞点。"
                )
            elif progress_signal == "stagnation_blocked":
                run["streakWarning"] = (
                    "重新规划后连续 3 个工具批次仍无新增证据或状态进展，已触发停滞阻塞保护，请汇总当前已验证成果与未完成原因。"
                )

        run.pop("undispatchedCallIds", None)
        return ToolBatchResult(
            mutated_page=mutated_page,
            last_failed=last_failed,
            last_error=last_error,
            policy_blocked=policy_blocked,
            circuit_broken=circuit_broken,
            stop_tool_hit=stop_tool_hit,
            last_known_url=last_known_url,
            last_action_sig=last_action_sig,
            same_action_streak=same_action_streak,
            wrote_state=wrote_state,
            progress_kind=progress_kind,
            uncertain_side_effect=batch_uncertain_side_effect,
        )
