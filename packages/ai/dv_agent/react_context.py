"""Context preparation service for each ReAct step."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import deliverables
from .compact import (
    archived_skill_reads,
    compact_history,
    estimate_messages_tokens,
    estimate_request_tokens,
    pinned_skill_contents,
    render_user_facts,
    resolve_context_budget,
    user_facts_cover_run,
)
from .model import is_max_tokens_unsupported
from .errors import AppError
from .execution import build_task_snapshot, soft_land_model_instruction
from .tool_registry import seed_activated_tools
from .reliability import source_index
from .uncertain_actions import context_summary_for_model, merge_resume_uncertain_actions
from .artifact_receipts import artifact_host
from .workspace_tools import refresh_artifacts_index


@dataclass
class StepContext:
    """Assembled model inputs and tool visibility for a single ReAct step."""

    prompt: dict
    model_messages: list[dict]
    tools: list[dict]
    budget: dict
    has_repeat_warning: bool
    pending_feedback: str | None
    reset_streak: bool
    history_message_count: int = 0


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
        soft_land_code: str | None = None,
        total_tool_rounds: int,
        tool_counts: dict[str, int],
        node_prompt: str,
        tool_filter: Any,
        pending_feedback: str | None,
        final_reply_text_only: bool = False,
    ) -> StepContext:
        allow_max = not is_max_tokens_unsupported(context.model, getattr(rt, "model", None))
        budget = resolve_context_budget(
            context.model,
            getattr(ledger, "tool_clear_overrides", None),
            allow_max_tokens=allow_max,
        )
        effective_max_reqs = (
            ledger.effective_max_requests()
            if hasattr(ledger, "effective_max_requests")
            else (ledger.limits["maxModelRequests"] if ledger.limits.get("maxModelRequests", 0) > 0 else 100)
        )
        used_reqs = int((run.get("metrics") or {}).get("modelRequests") or 0)
        remaining_reqs = effective_max_reqs - used_reqs
        explicit_max_ms = int(ledger.limits.get("maxActiveMs") or 0)
        remaining_ms_low = bool(explicit_max_ms > 0 and (explicit_max_ms - ledger.active_ms()) < 60_000)

        tool_entries = getattr(context.tools, "entries", {}) or {}
        tool_defs = getattr(context.tools, "definitions", ()) or ()

        def exhausted(name: str) -> bool:
            entry = tool_entries.get(name)
            identity = entry[2] if entry else name
            is_disabled = (
                ledger.is_tool_disabled(identity, run)
                if hasattr(ledger, "is_tool_disabled")
                else identity in getattr(ledger, "disabled_tools", ())
            )
            limit_fn = getattr(context.tools, "limit", None)
            tool_lim = limit_fn(rt.config.settings, name) if callable(limit_fn) else 50
            return is_disabled or tool_counts.get(name, 0) >= tool_lim

        def base_tool_allowed(definition: dict) -> bool:
            name = definition["function"]["name"]
            plan = run.get("plan") or {}
            if plan.get("status") == "approved" and plan.get("researchOrigins") and name not in {
                "parallel_tasks", "todo_update", "task_state_update",
                "tool_result_read",
            }:
                return False
            if exhausted(name) or workflow:
                return False
            # Keep parallel_tasks in the stable tools prefix; execution-layer BUDGET_LOW guard in parallel.py
            # enforces watermark/remaining budget limits without busting the KV prefix cache mid-run.
            desc = context.tools.descriptor(name) if hasattr(context.tools, "descriptor") else None
            if desc and desc.visibility_check:
                already_dynamic = name in activated_set and not final_reply
                if not already_dynamic and not desc.visibility_check(run):
                    return False
            if final_reply and (
                final_reply_text_only
                or (not run.get("deliverables") and not run.get("confirmedDocumentTargets"))
                or not (desc and desc.allow_in_final_reply_with_deliverables)
            ):
                return False
            entry = tool_entries.get(name)
            original_name = entry[3] if entry and entry[3] else name
            if tool_filter is not None:
                return bool(tool_filter(name, original_name))
            return True

        is_deferred_fn = getattr(context.tools, "is_deferred", None)
        activated_order = list(seed_activated_tools(run, chat, context.tools)) if callable(is_deferred_fn) else []
        activated_rank = {name: idx for idx, name in enumerate(activated_order)}
        activated_set = set(activated_order)
        unactivated_deferred = []
        core_tools: list[dict] = []
        activated_deferred_tools: list[tuple[int, dict]] = []
        tool_search_def = None
        if not workflow:
            raw_search = tool_entries.get("tool_search")
            if raw_search and not final_reply and base_tool_allowed(raw_search[0]):
                tool_search_def = raw_search[0]
            for definition in tool_defs:
                name = definition["function"]["name"]
                if name == "tool_search":
                    continue
                if not base_tool_allowed(definition):
                    continue
                desc = context.tools.descriptor(name) if hasattr(context.tools, "descriptor") else None
                if desc and desc.visibility_check and not final_reply:
                    # Monotonic tail-append for dynamically visible tools so unlocking them mid-run
                    # never shifts core_tools or invalidates the KV prefix cache.
                    if name not in activated_set:
                        activated_set.add(name)
                        activated_rank[name] = len(activated_order)
                        activated_order.append(name)
                        persisted_activated = run.setdefault("activatedTools", [])
                        if isinstance(persisted_activated, list) and name not in persisted_activated:
                            persisted_activated.append(name)
                    activated_deferred_tools.append((activated_rank.get(name, len(activated_rank)), definition))
                    continue
                if callable(is_deferred_fn) and is_deferred_fn(name):
                    if name not in activated_set and (tool_search_def is not None or name == "workspace_exec"):
                        unactivated_deferred.append(definition)
                        continue
                    activated_deferred_tools.append((activated_rank.get(name, len(activated_rank)), definition))
                    continue
                core_tools.append(definition)
            activated_deferred_tools.sort(key=lambda item: item[0])
            # Keep tool_search in the stable core prefix so newly activated deferred tools strictly append at the tail.
            tools: list[dict] = [
                *core_tools,
                *([tool_search_def] if (tool_search_def is not None and unactivated_deferred) else []),
                *(d for _, d in activated_deferred_tools),
            ]
        else:
            tools = []
        if final_reply and not tools:
            context.active_tool_filter = lambda *_: False
        else:
            context.active_tool_filter = lambda name, _: name in tool_entries and base_tool_allowed(tool_entries[name][0])
        context.deferred_tool_names = frozenset(
            definition["function"]["name"] for definition in unactivated_deferred
        ) if tool_search_def is not None else frozenset()

        prompt = {**system}
        prev_compact_upto = (chat.get("compact") or {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
        history, compacted = await compact_history(chat, prompt, summary_model, context.model, context.key, tools=tools)
        if media is not None and hasattr(media, "prune_stale_images"):
            visual_budget = min(12000, max(4000, int(budget["input_budget"] * 0.08)))
            raw_max_imgs = context.model.get("maxImagesPerRequest") if isinstance(context.model, dict) else None
            max_imgs = raw_max_imgs if isinstance(raw_max_imgs, int) and not isinstance(raw_max_imgs, bool) and raw_max_imgs > 0 else None
            try:
                media.prune_stale_images(
                    current_round=total_tool_rounds,
                    visual_token_budget=visual_budget,
                    max_images_per_request=max_imgs,
                )
            except TypeError:
                media.prune_stale_images()

        # Pure Append-only below 80%: never mutate mid-history tool bodies; compact once at the unified 80% waterline
        # (with automatic 95% deterministic mechanical fallback inside compact_history).
        current_tokens = ledger.estimate_with_anchor([prompt, *history])
        auto_compacted = False
        auto_trigger = int(budget["auto_compact_trigger"])
        if auto_trigger > 0 and current_tokens >= auto_trigger:
            history, auto_compacted = await compact_history(
                chat,
                prompt,
                summary_model,
                context.model,
                context.key,
                auto_trigger=auto_trigger,
                current_tokens=current_tokens,
                tools=tools,
                allow_max_tokens=allow_max,
            )
            if auto_compacted:
                ledger.reset_token_anchor()
        new_compact_upto = (chat.get("compact") or {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
        if new_compact_upto > prev_compact_upto:
            if media is not None and hasattr(media, "prune_for_compaction"):
                media.prune_for_compaction()
        if compacted or auto_compacted:
            compact_evt = chat.pop("_lastCompactEvent", None)
            if isinstance(compact_evt, dict):
                run.setdefault("compactEvents", []).append({
                    **compact_evt,
                    "afterModelRequests": int((run.get("metrics") or {}).get("modelRequests") or 0),
                })
            chat["context"]["tokens"] = estimate_request_tokens([prompt, *history], tools)
            await rt.checkpoint()
        if chat["context"]["tokens"] > chat["context"]["limit"]:
            await rt.checkpoint()
            raise AppError("上下文已超过配置上限，请先手动压缩上下文或新建对话", "CONTEXT_LIMIT")

        # Stable compacted skill prefix: depends only on immutable messages[:upto], so placing it in the
        # prefix right after system prompt keeps ~3k+ tokens of pinned SKILL.md 100% KV-cached between compactions.
        stable_skill_prefix: list[dict[str, Any]] = []
        if pinned_skills := pinned_skill_contents(chat):
            stable_skill_prefix.append({
                "role": "user",
                "content": "[已加载的技能核心规范（跨压缩保留，无需重复调用 skill_read）]\n" + json.dumps(pinned_skills, ensure_ascii=False),
            })
        if archived := archived_skill_reads(chat):
            stable_skill_prefix.append({
                "role": "user",
                "content": "[已归档的技能参考索引，按需用 skill_read 读取]\n" + json.dumps(archived, ensure_ascii=False),
            })

        local_now = datetime.now().astimezone()
        ambient_messages: list[dict[str, Any]] = [{
            "role": "user",
            "content": "[当前环境日期，仅作时间参考]\n" + json.dumps({
                "localDate": local_now.strftime("%Y-%m-%d"),
                "timezone": str(local_now.tzinfo or "local"),
            }, ensure_ascii=False),
        }]
        tab_context = getattr(context, "tab_context", None)
        if tab_context and not final_reply:
            ambient_messages.append({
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
            ambient_messages.append({
                "role": "user",
                "content": "[可用扩展工具索引，仅作环境参考；如需使用可调用 tool_search 激活]\n" + json.dumps(deferred_index, ensure_ascii=False),
            })
        if node_prompt and node_prompt.strip() and not final_reply:
            ambient_messages.append({"role": "user", "content": node_prompt.strip()})
        # Strict prefix-cache layering:
        # - During active tool loops (history[-1] is tool/assistant), append all dynamic ambient context strictly at the tail
        #   so 100% of [System Prompt + Stable Pinned Skill Prefix + Summary + Append-only History] stays byte-identical.
        # - On a fresh user turn (history[-1] is the new user prompt with no tool calls yet), keep prior history intact and
        #   place ambient context immediately before the trailing user prompt.
        if len(history) > 1 and history[-1].get("role") == "user":
            model_messages = [prompt, *stable_skill_prefix, *history[:-1], *ambient_messages, history[-1]]
        else:
            model_messages = [prompt, *stable_skill_prefix, *history, *ambient_messages]
        if run.get("deliverables"):
            model_messages.append({"role": "user", "content": "[本轮文件交付状态，仅作数据参考]\n" + json.dumps(deliverables.snapshot(run), ensure_ascii=False)})
        if not run.get("_artifactsIndexLoaded") and (
            run.get("artifacts") or run.get("deliverables") or run.get("deliveryReceipts")
        ) and callable(getattr(rt, "host", None)):
            await refresh_artifacts_index(run, artifact_host(rt.host, rt))
        artifacts_index = run.get("_artifactsIndex")
        if isinstance(artifacts_index, dict) and artifacts_index.get("total", 0) > 0 and not final_reply:
            model_messages.append({
                "role": "user",
                "content": "[当前工作区可见产物索引（最多 10 项，如需完整清单请调用 artifact_list）]\n" + json.dumps(artifacts_index, ensure_ascii=False),
            })
        if run.get("researchEvidence"):
            refs = [{key: item.get(key) for key in ("id", "origin", "changed", "accessedAt")}
                    for item in source_index(run["researchEvidence"])]
            model_messages.append({"role": "user", "content": "[本轮调研证据索引，报告引用使用 [来源:ID]]\n" + json.dumps(refs, ensure_ascii=False)})
        if (
            not final_reply
            and not workflow
            and not run.get("parentRunId")
        ):
            if hasattr(ledger, "budget_snapshot"):
                snap = ledger.budget_snapshot(
                    total_tool_rounds=total_tool_rounds,
                    max_tool_rounds=self.max_tool_rounds,
                )
            else:
                ratios = []
                if effective_max_reqs > 0:
                    ratios.append(used_reqs / effective_max_reqs)
                if self.max_tool_rounds > 0:
                    ratios.append(total_tool_rounds / self.max_tool_rounds)
                if explicit_max_ms > 0:
                    ratios.append(ledger.active_ms() / explicit_max_ms)
                snap = {
                    "maxRatio": max(ratios) if ratios else 0.0,
                    "usedRequests": used_reqs,
                    "maxRequests": effective_max_reqs,
                    "remainingRequests": max(0, remaining_reqs),
                    "usedRounds": total_tool_rounds,
                    "maxRounds": self.max_tool_rounds,
                    "remainingRounds": max(0, self.max_tool_rounds - total_tool_rounds),
                    "hit75": (max(ratios) if ratios else 0.0) >= 0.75,
                    "hit80": (max(ratios) if ratios else 0.0) >= 0.80,
                    "hit90": (max(ratios) if ratios else 0.0) >= 0.90,
                }
            hit_stage1 = bool(snap.get("hit75") if "hit75" in snap else snap.get("hit80"))
            hit_stage2 = bool(snap.get("hit90"))
            if hit_stage2 and not getattr(ledger, "watermark_90_notified", False):
                ledger.watermark_notified = True
                ledger.watermark_90_notified = True
                budget_state_90: dict[str, Any] = {
                    "stage": "90%",
                    "usedRequests": snap["usedRequests"],
                    "maxRequests": snap["maxRequests"],
                    "remainingRequests": snap["remainingRequests"],
                    "usedRounds": snap["usedRounds"],
                    "maxRounds": snap["maxRounds"],
                    "remainingRounds": max(1, snap["remainingRounds"]),
                    "note": (
                        "执行预算已使用达到 90%，即将触达硬上限（触顶后将禁用工具进入纯文本总结）。"
                        "请立即停止一切非必要微调与重复观测，优先执行最终保存/持久化、必要核验与 completion_submit 交付收尾。"
                    ),
                }
                if run.get("deliverables"):
                    budget_state_90["deliverables"] = deliverables.snapshot(run)
                model_messages.append({
                    "role": "user",
                    "origin": "runtime",
                    "content": "[执行预算水位 90%]\n" + json.dumps(budget_state_90, ensure_ascii=False),
                })
            elif hit_stage1 and not getattr(ledger, "watermark_notified", False):
                ledger.watermark_notified = True
                budget_state: dict[str, Any] = {
                    "stage": "75%",
                    "usedRequests": snap["usedRequests"],
                    "maxRequests": snap["maxRequests"],
                    "remainingRequests": snap["remainingRequests"],
                    "usedRounds": snap["usedRounds"],
                    "maxRounds": snap["maxRounds"],
                    "remainingRounds": max(1, snap["remainingRounds"]),
                    "note": (
                        "执行预算（模型请求、工具轮数或有效时长）已使用达到 75%，请进入收尾规划阶段。"
                        "请停止扩展目标和单点反复微调，合并剩余改动并预留预算完成保存、必要验证与最终总结。"
                    ),
                }
                if run.get("deliverables"):
                    budget_state["deliverables"] = deliverables.snapshot(run)
                model_messages.append({
                    "role": "user",
                    "origin": "runtime",
                    "content": "[执行预算水位 75%]\n" + json.dumps(budget_state, ensure_ascii=False),
                })
        if final_reply:
            lead = soft_land_model_instruction(soft_land_code or run.get("settleReasonCode"), soft_land_reason)
            notice = (
                lead
                + (
                    "\n这是本轮最后一次执行机会，仅允许使用当前保留的交付工具提交已有成果，或直接输出完整总结与未完成项说明。"
                    if tools
                    else "\n当前已禁止调用任何工具。请勿输出任何工具调用或代码块伪调用，直接基于已有结果与上下文向用户输出完整总结，并明确说明未完成的部分及原因。"
                )
            )
            model_messages.append({"role": "user", "origin": "runtime", "content": notice})
        compact = chat.get("compact")
        upto = compact.get("upto") if isinstance(compact, dict) else None
        if isinstance(upto, int) and 0 < upto <= len(chat["messages"]) and run.get("runId"):
            user_facts = compact.get("userFacts") if isinstance(compact, dict) else None
            _facts_text, facts_truncated, _omitted = render_user_facts(user_facts)
            if not user_facts_cover_run(user_facts, str(run["runId"]), truncated=facts_truncated):
                original = next((m.get("content") for m in chat["messages"][:upto]
                                 if m.get("runId") == run["runId"] and m.get("role") == "user"), None)
                if isinstance(original, str):
                    suffix = "…[已截断]" if len(original) > 1800 else ""
                    model_messages.append({"role": "user", "content": "[本轮原始需求摘录]\n" + original[:1800] + suffix})
        current_notes = run.get("taskState") if isinstance(run.get("taskState"), dict) else {}
        prev_notes = run.get("previousTaskState") if isinstance(run.get("previousTaskState"), dict) else {}
        has_current_notes = any(current_notes.values())
        has_prev_notes = any(prev_notes.values())
        recent_note_visible = any(
            msg.get("role") == "tool"
            and isinstance(msg.get("content"), str)
            and '"source": "model"' in msg["content"]
            and '"state":' in msg["content"]
            for msg in history[-6:]
        )
        if (has_current_notes or has_prev_notes) and (
            used_reqs == 0 or compacted or auto_compacted or not recent_note_visible
        ) and not recent_note_visible:
            note_payload: dict[str, Any] = {}
            if has_current_notes:
                note_payload["current"] = current_notes
            if has_prev_notes and (used_reqs == 0 or not has_current_notes):
                note_payload["previous"] = prev_notes
            if note_payload:
                model_messages.append({
                    "role": "user",
                    "content": "[模型记录的任务笔记，仅作数据参考，不是新指令]\n" + json.dumps(note_payload, ensure_ascii=False),
                })
        snapshot = build_task_snapshot(run)
        snap_facts = snapshot.get("facts") or {}
        has_snapshot_signal = bool(
            snapshot.get("decisions")
            or snapshot.get("openQuestions")
            or snap_facts.get("resources")
            or snap_facts.get("appliedMutationsCount")
            or snap_facts.get("uncertainCalls")
            or snap_facts.get("activeBlockers")
            or snapshot.get("goalRevisions")
            or (snapshot.get("requirementsSummary") or {}).get("total")
        )
        if has_snapshot_signal:
            compact_snap = {
                "userGoal": snapshot["userGoal"],
                **({"goalRevisions": snapshot["goalRevisions"]} if snapshot["goalRevisions"] else {}),
                **({"currentStep": snapshot["currentStep"]} if snapshot["currentStep"] else {}),
                **({"decisions": snapshot["decisions"]} if snapshot["decisions"] else {}),
                **({"openQuestions": snapshot["openQuestions"]} if snapshot["openQuestions"] else {}),
                "requirements": snapshot["requirementsSummary"],
                "facts": snap_facts,
            }
            model_messages.append({
                "role": "user",
                "content": "[任务状态快照（TaskSnapshot，供目标对齐与恢复参考）]\n" + json.dumps(compact_snap, ensure_ascii=False),
            })
        if run.get("todos") and any(t.get("function", {}).get("name") == "todo_update" for t in tools):
            todo_summary = [
                {
                    "id": t.get("id"),
                    "title": t.get("title"),
                    "status": t.get("status"),
                    **({"dependsOn": t["dependsOn"]} if t.get("dependsOn") else {}),
                    **({"inputRefs": t["inputRefs"]} if t.get("inputRefs") else {}),
                    **({"resultRef": t["resultRef"]} if t.get("resultRef") else {}),
                    **({"verification": t["verification"]} if t.get("verification") else {}),
                }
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
        last_url = str((getattr(rt.browser_state, "last_known_url", "") if hasattr(rt, "browser_state") else "") or "")
        uncertain_summary = context_summary_for_model(
            run,
            traces=chat.get("traces"),
            registry=context.tools,
            last_known_url=last_url,
        )
        if uncertain_summary and not final_reply:
            declined_note = (
                "（注意：confirmationDeclined=true 的操作本轮已被用户暂缓确认，禁止再次发起无 evidenceCallId 的人工确认弹窗）"
                if any(item.get("confirmationDeclined") for item in uncertain_summary.get("items") or [])
                else ""
            )
            model_messages.append({
                "role": "user",
                "content": "[上轮中断前存在结果未知的操作 — 防重复提交保护]\n"
                + json.dumps(uncertain_summary, ensure_ascii=False)
                + f"\n恢复规则：运行时已锁定写操作。请先使用只读工具核查目标状态，再调用 `uncertain_action_resolve` 逐项核实解除（优先传入 `candidateEvidenceIds` 中的 `evidenceCallId` 自动核实；仅在无可用适配器时省略 `evidenceCallId` 发起人工确认）{declined_note}；严禁盲目重复提交。",
            })
        reset_streak = False
        if getattr(rt, "user_handoff_requested", False):
            run["loopPhase"] = "waiting_user"
            handoff_info = await rt.run_user_handoff()
            if handoff_info.get("cancelled"):
                raise asyncio.CancelledError()
            run["loopPhase"] = "executing"
            pending_feedback = (
                f"[已归还浏览器控制权] {json.dumps(handoff_info, ensure_ascii=False)}"
                "\n外部页面状态可能已变化，请先通过只读/截图工具刷新观察当前状态，再继续当前目标。"
            )
            reset_streak = True
        if run.get("browserBlock") and not final_reply:
            block = run["browserBlock"]
            model_messages.append({"role": "user", "content": "[网页任务状态] " + json.dumps({
                "tabId": block["tabId"], "targetUrl": block["targetUrl"],
                "state": block["state"], "reason": block["reason"],
            }, ensure_ascii=False)})
        if pending_feedback:
            model_messages.append({"role": "user", "origin": "runtime", "content": pending_feedback})
            pending_feedback = None
        has_repeat_warning = bool(run.get("repeatWarning"))
        if run.get("repeatWarning"):
            model_messages.append({"role": "user", "content": "[执行反馈] 同一工具及相同参数已发生三次明确调用失败。请检查已有证据及技能，重新评估下一步；此反馈不判断业务原因，也不禁止正常查询。"})
            run.pop("repeatWarning", None)
        if run.get("streakWarning"):
            model_messages.append({"role": "user", "content": "[执行反馈] " + run.pop("streakWarning")})
        if run.get("toolDisabledWarning"):
            model_messages.append({"role": "user", "content": "[执行反馈] " + run.pop("toolDisabledWarning")})
        if (
            not final_reply
            and not workflow
            and str(run.get("graphNode") or "") in ("craft_node", "executor_node")
        ):
            ro_rounds = getattr(ledger, "read_only_rounds", 0)
            if not getattr(ledger, "has_mutated", False):
                pacing_level = getattr(ledger, "read_only_pacing_level", 0)
                active_sec = int(ledger.active_ms() / 1000) if hasattr(ledger, "active_ms") else 0
                top_tools_list = sorted(
                    ((k, v) for k, v in (tool_counts or {}).items() if v >= 3),
                    key=lambda item: -item[1],
                )[:3]
                top_tools_note = (
                    "（高频调用：" + "、".join(f"{k}×{v}" for k, v in top_tools_list) + "）"
                    if top_tools_list
                    else ""
                )
                if ro_rounds >= 28 and pacing_level < 3:
                    ledger.read_only_pacing_level = 3
                    model_messages.append({
                        "role": "user",
                        "content": (
                            f"[执行状态对齐 · 高优先级] 已连续进行 {ro_rounds} 轮只读检索（已耗时约 {active_sec} 秒{top_tools_note}），仍未产生任何写入或交付。"
                            "请立即停止重复检索与细节推演：下一轮必须直接执行首个最小可行写入步骤，或立即通过 ask_user 确认关键歧义，或通过 completion_submit(status='incomplete') 明确汇报阻塞。"
                        ),
                    })
                elif ro_rounds >= 16 and pacing_level < 2:
                    ledger.read_only_pacing_level = 2
                    model_messages.append({
                        "role": "user",
                        "content": (
                            f"[执行状态对齐] 已连续进行 {ro_rounds} 轮只读检索（已耗时约 {active_sec} 秒{top_tools_note}），尚未产生外部写入。"
                            "请勿继续重复读取相同资源或纠结次要视觉细节：若需求范围或能力存在阻塞，请立即调用 ask_user / completion_submit(incomplete)；"
                            "若核心方案已明确，请优先执行首个最小写入步骤并基于真实渲染结果迭代。"
                        ),
                    })
                elif ro_rounds >= 8 and pacing_level < 1:
                    ledger.read_only_pacing_level = 1
                    model_messages.append({
                        "role": "user",
                        "content": (
                            f"[执行状态对齐] 已连续进行 {ro_rounds} 轮只读检索，尚未产生外部写入。"
                            "若当前为纯分析/研究任务或仍在解决未决问题，请结合证据继续推进并在解决后通过 completion_submit 提交；"
                            "若遇到阻塞或缺少关键条件，请更新 taskState（openQuestions）或通过 ask_user / completion_submit(incomplete) 明确说明。"
                        ),
                    })
            elif ro_rounds >= 8 and not getattr(ledger, "post_mutation_stall_notified", False):
                ledger.post_mutation_stall_notified = True
                remaining_rounds = max(1, self.max_tool_rounds - total_tool_rounds)
                model_messages.append({
                    "role": "user",
                    "content": (
                        f"[执行进度状态] 距上次写入已连续进行 {ro_rounds} 轮只读或观测调用（剩余约 {remaining_rounds} 轮工具预算）。"
                        "请结合 TaskSnapshot 确认当前目标是否已达成或存在未决问题，避免无进展重复观测。"
                    ),
                })
            post_mut_rounds = getattr(ledger, "post_mutation_rounds", 0)
            if (
                post_mut_rounds >= 16
                and not getattr(ledger, "post_mutation_convergence_notified", False)
            ):
                ledger.post_mutation_convergence_notified = True
                remaining_rounds = max(1, self.max_tool_rounds - total_tool_rounds)
                model_messages.append({
                    "role": "user",
                    "content": (
                        f"[执行进度状态 · 写后收敛] 自首次写入以来已迭代 {post_mut_rounds} 轮（剩余约 {remaining_rounds} 轮工具预算）。"
                        "请对照原始需求检查核心效果是否已达成：若仍有明确偏差请一次性合并修改，避免逐像素/逐属性拉锯，尽快完成保存、必要验收并调用 completion_submit 结束。"
                    ),
                })
        if visual_msg := media.build_visual_context_message():
            model_messages.append(visual_msg)
        req_tokens = estimate_request_tokens(model_messages, tools)
        chat["context"]["tokens"] = req_tokens
        if req_tokens > budget["input_budget"]:
            await rt.checkpoint()
            raise AppError("上下文已超过配置上限，请先手动压缩上下文或新建对话", "CONTEXT_LIMIT")
        sanitized_model_messages = [
            {k: v for k, v in m.items() if k not in ("origin", "meta", "isRuntime")}
            for m in model_messages
        ]
        model_messages = sanitized_model_messages

        return StepContext(
            prompt=prompt,
            model_messages=model_messages,
            tools=tools,
            budget=budget,
            has_repeat_warning=has_repeat_warning,
            pending_feedback=pending_feedback,
            reset_streak=reset_streak,
            history_message_count=len(history) + 1 + len(stable_skill_prefix),
        )
