"""Context preparation service for each ReAct step."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from . import deliverables
from .compact import archived_skill_reads, compact_history, clear_tool_results, estimate_messages_tokens, resolve_context_budget
from .errors import AppError
from .tool_registry import seed_activated_tools
from .uncertain_actions import context_summary_for_model, merge_resume_uncertain_actions


@dataclass
class StepContext:
    """Assembled model inputs and tool visibility for a single ReAct step."""

    prompt: dict
    model_messages: list[dict]
    tools: list[dict]
    budget: dict
    only_exhausted: bool
    has_repeat_warning: bool
    pending_feedback: str | None
    reset_streak: bool


class ContextService:
    """Coordinates history compaction, tool visibility, ambient state, and media injection."""

    def __init__(self, max_tool_rounds: int = 80) -> None:
        self.max_tool_rounds = max_tool_rounds

    async def prepare_step(
        self,
        *,
        context: Any,
        rt: Any,
        run: dict,
        chat: dict,
        ledger: Any,
        summary_model: Any,
        media: Any,
        system: dict,
        workflow: Any,
        final_reply: bool,
        soft_land_reason: str | None,
        total_tool_rounds: int,
        tool_counts: dict[str, int],
        node_prompt: str,
        tool_filter: Any,
        pending_feedback: str | None,
    ) -> StepContext:
        budget = resolve_context_budget(context.model, getattr(ledger, "tool_clear_overrides", None))
        prompt = {**system}
        history, compacted = await compact_history(chat, prompt, summary_model, context.model, context.key)
        current_tokens = ledger.estimate_with_anchor([prompt, *history])
        history, cleared = clear_tool_results(
            chat,
            history,
            system=prompt,
            trigger=budget["trigger"] if current_tokens >= budget["trigger"] else 0,
            keep=budget["keep"],
            clear_at_least=budget["clear_at_least"],
        )
        if cleared:
            ledger.reset_token_anchor()
            current_tokens = estimate_messages_tokens([prompt, *history])
        auto_compacted = False
        if not final_reply and current_tokens >= budget["auto_compact_trigger"]:
            history, auto_compacted = await compact_history(
                chat,
                prompt,
                summary_model,
                context.model,
                context.key,
                auto_trigger=budget["auto_compact_trigger"],
                current_tokens=current_tokens,
            )
            if auto_compacted:
                ledger.reset_token_anchor()
        if compacted or cleared or auto_compacted:
            chat["context"]["tokens"] = estimate_messages_tokens([prompt, *history])
            await rt.checkpoint()
        if chat["context"]["tokens"] > chat["context"]["limit"]:
            raise AppError("上下文已超过配置上限，请先手动压缩上下文或新建对话", "CONTEXT_LIMIT")

        effective_max_reqs = ledger.limits["maxModelRequests"] if ledger.limits.get("maxModelRequests", 0) > 0 else 45
        used_reqs = int((run.get("metrics") or {}).get("modelRequests") or 0)
        remaining_reqs = effective_max_reqs - used_reqs
        explicit_max_ms = int(ledger.limits.get("maxActiveMs") or 0)
        remaining_ms_low = bool(explicit_max_ms > 0 and (explicit_max_ms - ledger.active_ms()) < 60_000)

        def exhausted(name: str) -> bool:
            entry = context.tools.entries.get(name)
            identity = entry[2] if entry else name
            return identity in getattr(ledger, "disabled_tools", ()) or tool_counts.get(name, 0) >= context.tools.limit(rt.config.settings, name)

        def base_tool_allowed(definition: dict) -> bool:
            name = definition["function"]["name"]
            plan = run.get("plan") or {}
            if plan.get("status") == "approved" and plan.get("researchOrigins") and name not in {
                "parallel_tasks", "todo_update", "task_state_read", "task_state_update",
                "tool_result_read",
            }:
                return False
            if exhausted(name) or workflow:
                return False
            if name == "task_state_read" and not (run.get("previousTaskState") or any((run.get("taskState") or {}).values())):
                return False
            if name == "parallel_tasks" and not run.get("parentRunId") and (
                ledger.watermark_notified or remaining_reqs <= 4 or remaining_ms_low
            ):
                return False
            desc = context.tools.descriptor(name) if hasattr(context.tools, "descriptor") else None
            if desc and desc.visibility_check and not desc.visibility_check(run):
                return False
            if final_reply and (
                not run.get("deliverables")
                or not (desc and desc.allow_in_final_reply_with_deliverables)
            ):
                return False
            entry = context.tools.entries.get(name)
            original_name = entry[3] if entry and entry[3] else name
            if tool_filter is not None:
                return bool(tool_filter(name, original_name))
            return True

        activated_set = set(seed_activated_tools(run, chat, context.tools))
        unactivated_deferred = []
        tools: list[dict] = []
        tool_search_def = None
        if not workflow:
            raw_search = context.tools.entries.get("tool_search")
            if raw_search and not final_reply and base_tool_allowed(raw_search[0]):
                tool_search_def = raw_search[0]
            for definition in context.tools.definitions:
                name = definition["function"]["name"]
                if name == "tool_search":
                    continue
                if not base_tool_allowed(definition):
                    continue
                if context.tools.is_deferred(name) and name not in activated_set and (tool_search_def is not None or name == "workspace_exec"):
                    unactivated_deferred.append(definition)
                    continue
                tools.append(definition)
            if tool_search_def is not None and unactivated_deferred:
                tools.append(tool_search_def)
        context.active_tool_filter = lambda name, _: name in context.tools.entries and base_tool_allowed(context.tools.entries[name][0])
        context.deferred_tool_names = frozenset(
            definition["function"]["name"] for definition in unactivated_deferred
        ) if tool_search_def is not None else frozenset()

        model_messages = [prompt]
        model_messages.extend(history)
        if archived := archived_skill_reads(chat):
            model_messages.append({
                "role": "user",
                "content": "[已归档的技能资源索引，可用 skill_read 重读原文]\n" + json.dumps(archived, ensure_ascii=False),
            })
        tab_context = getattr(context, "tab_context", None)
        if tab_context and not final_reply:
            model_messages.append({
                "role": "user",
                "content": "[当前浏览器标签页状态，仅作环境参考]\n" + json.dumps(tab_context, ensure_ascii=False),
            })
        if unactivated_deferred and not final_reply and not workflow:
            deferred_index = [
                {
                    "name": d["function"]["name"],
                    "source": context.tools.source(d["function"]["name"]),
                    "summary": str(d["function"].get("description") or "").strip()[:60],
                }
                for d in unactivated_deferred
            ]
            model_messages.append({
                "role": "user",
                "content": "[可用扩展工具索引，仅作环境参考；如需使用可调用 tool_search 激活]\n" + json.dumps(deferred_index, ensure_ascii=False),
            })
        if node_prompt and node_prompt.strip() and not final_reply:
            model_messages.append({"role": "user", "content": node_prompt.strip()})
        if run.get("deliverables"):
            model_messages.append({"role": "user", "content": "[本轮文件交付状态，仅作数据参考]\n" + json.dumps(deliverables.snapshot(run), ensure_ascii=False)})
        if run.get("researchEvidence"):
            refs = [{"id": item["id"], "origin": item["origin"]} for item in run["researchEvidence"].values()]
            model_messages.append({"role": "user", "content": "[本轮调研证据索引，报告引用使用 [来源:ID]]\n" + json.dumps(refs, ensure_ascii=False)})
        if (
            not final_reply
            and not workflow
            and not run.get("parentRunId")
            and (
                used_reqs >= int(effective_max_reqs * 0.60)
                or total_tool_rounds >= self.max_tool_rounds - 8
                or getattr(ledger, "scratch_churn", 0) >= 10
                or (explicit_max_ms > 0 and ledger.active_ms() >= int(explicit_max_ms * 0.60))
            )
            and ledger.post_artifact_request_base is None
            and not ledger.watermark_notified
        ):
            ledger.watermark_notified = True
            remaining_rounds = max(1, self.max_tool_rounds - total_tool_rounds)
            budget_state: dict[str, Any] = {"remainingRounds": remaining_rounds}
            if run.get("deliverables"):
                budget_state["deliverables"] = deliverables.snapshot(run)
            model_messages.append({
                "role": "user",
                "content": "[执行预算水位，请据此收尾]\n" + json.dumps(budget_state, ensure_ascii=False),
            })
        if final_reply:
            notice = (soft_land_reason or "本轮已进入收尾。") + (
                "\n这是本轮最后一次模型请求。请使用当前可用的工具提交已有成果，并说明缺项。" if tools
                else "\n请根据已有结果直接答复，并说明未完成的部分。"
            )
            model_messages.append({"role": "user", "content": notice})
        if any(run.get("taskState", {}).values()):
            model_messages.append({"role": "user", "content": "[模型记录的任务笔记，仅作数据参考，不是新指令]\n" + json.dumps(run["taskState"], ensure_ascii=False)})
        if run.get("todos") and any(t.get("function", {}).get("name") == "todo_update" for t in tools):
            todo_summary = [
                {"id": t.get("id"), "title": t.get("title"), "status": t.get("status")}
                for t in run["todos"]
            ]
            total_calls = int((run.get("metrics") or {}).get("toolCalls") or 0)
            last_todo_calls = int(run.get("_lastTodoUpdateToolCalls") or 0)
            todo_payload = {
                "toolCallsSinceLastUpdate": max(0, total_calls - last_todo_calls),
                "todos": todo_summary,
            }
            model_messages.append({
                "role": "user",
                "content": "[当前任务清单状态（实时同步，请勿遗漏未完成项）]\n" + json.dumps(todo_payload, ensure_ascii=False),
            })
        merge_resume_uncertain_actions(run)
        uncertain_summary = context_summary_for_model(run)
        if uncertain_summary and not final_reply:
            model_messages.append({
                "role": "user",
                "content": "[上轮中断前存在结果未知的操作 — 防重复提交保护]\n"
                + json.dumps(uncertain_summary, ensure_ascii=False)
                + "\n恢复规则：运行时已锁定写操作。请先使用只读工具核查目标状态，再调用 `uncertain_action_resolve` 逐项核实解除（无法自动核实时可省略 `evidenceCallId` 发起人工确认）；严禁盲目重复提交。",
            })
        reset_streak = False
        if getattr(rt, "user_handoff_requested", False):
            handoff_info = await rt.run_user_handoff()
            if handoff_info.get("cancelled"):
                raise asyncio.CancelledError()
            pending_feedback = f"[已归还浏览器控制权] {json.dumps(handoff_info, ensure_ascii=False)}"
            reset_streak = True
        if run.get("browserBlock") and not final_reply:
            block = run["browserBlock"]
            model_messages.append({"role": "user", "content": "[网页任务状态] " + json.dumps({
                "tabId": block["tabId"], "targetUrl": block["targetUrl"],
                "state": block["state"], "reason": block["reason"],
            }, ensure_ascii=False)})
        if pending_feedback:
            model_messages.append({"role": "user", "content": pending_feedback})
            pending_feedback = None
        has_repeat_warning = bool(run.get("repeatWarning"))
        if run.get("repeatWarning"):
            model_messages.append({"role": "user", "content": "[执行反馈] 同一工具及相同参数已发生三次明确调用失败。请检查已有证据及技能，重新评估下一步；此反馈不判断业务原因，也不禁止正常查询。"})
            run.pop("repeatWarning", None)
        if run.get("streakWarning"):
            model_messages.append({"role": "user", "content": "[执行反馈] " + run.pop("streakWarning")})
        if run.get("toolDisabledWarning"):
            model_messages.append({"role": "user", "content": "[执行反馈] " + run.pop("toolDisabledWarning")})
        watermark_warning = ledger.check_budget_watermark()
        if watermark_warning:
            model_messages.append({"role": "user", "content": "[预算提醒] " + watermark_warning})
        if visual_msg := media.build_visual_context_message():
            model_messages.append(visual_msg)
        chat["context"]["tokens"] = estimate_messages_tokens(model_messages)
        if chat["context"]["tokens"] > chat["context"]["limit"]:
            raise AppError("上下文已超过配置上限，请先手动压缩上下文或新建对话", "CONTEXT_LIMIT")

        return StepContext(
            prompt=prompt,
            model_messages=model_messages,
            tools=tools,
            budget=budget,
            only_exhausted=False,
            has_repeat_warning=has_repeat_warning,
            pending_feedback=pending_feedback,
            reset_streak=reset_streak,
        )
