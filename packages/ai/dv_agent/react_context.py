"""Context preparation service for each ReAct step."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import deliverables
from .compact import archived_skill_reads, compact_history, estimate_messages_tokens, estimate_request_tokens, pinned_skill_contents, resolve_context_budget
from .context_projection import evict_tool_bodies_lru, replay_evicted_tool_bodies
from .model import is_max_tokens_unsupported
from .errors import AppError
from .execution import build_task_snapshot
from .tool_policy import CONTROL_TOOLS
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
    only_exhausted: bool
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
        prompt = {**system}
        prev_compact_upto = (chat.get("compact") or {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
        history, compacted = await compact_history(chat, prompt, summary_model, context.model, context.key)
        if media is not None and hasattr(media, "prune_stale_images"):
            media.prune_stale_images(current_round=int((run.get("metrics") or {}).get("modelRequests") or 0))
        descriptors = getattr(context.tools, "descriptors", None) or {}
        tier1_exclude = {
            *CONTROL_TOOLS,
            *(
                name
                for name, cls in (getattr(context.tools, "classifications", None) or {}).items()
                if cls == "control"
            ),
            *(
                name
                for name, desc in descriptors.items()
                if getattr(desc, "clear_policy", "ephemeral") in {"protected", "never"}
            ),
        }
        compact_state = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
        upto = int(compact_state.get("upto") or 0)
        committed_evicted = list(compact_state.get("evicted") or [])
        legacy_tc = chat.get("toolClear") if isinstance(chat.get("toolClear"), dict) else {}
        legacy_upto = max(0, int(legacy_tc.get("upto") or 0) - upto)
        # Stage 1: idempotently replay already-committed evictions before measuring tokens.
        history, replayed_indices = replay_evicted_tool_bodies(
            history,
            committed_evicted,
            raw_upto=legacy_upto,
        )
        clear_rounds = int(compact_state.get("clearRoundsSinceCompact") or 0)
        current_tokens = ledger.estimate_with_anchor([prompt, *history])
        protected_refs: set[str] = set()
        for todo in run.get("todos") or []:
            if isinstance(todo, dict) and todo.get("status") != "done":
                for ref in todo.get("inputRefs") or []:
                    if isinstance(ref, str) and ref:
                        protected_refs.add(ref)

        usage_records: dict[str, dict[str, Any]] | None = None
        async def _load_usage_records() -> dict[str, dict[str, Any]]:
            nonlocal usage_records
            if usage_records is not None:
                return usage_records
            usage_records = {}
            host_fn = getattr(rt, "host", None)
            if callable(host_fn):
                try:
                    res = await host_fn("resource.list", {"limit": 100})
                    items = res.get("items") if isinstance(res, dict) else (res if isinstance(res, list) else [])
                    for d in items or []:
                        if not isinstance(d, dict):
                            continue
                        rid = str(d.get("resourceId") or "")
                        ver = d.get("version")
                        rec = {
                            "lastUsedAt": int(d.get("lastUsedAt") or 0),
                            "useCount": int(d.get("useCount") or 0),
                            "sizeBytes": int(d.get("sizeBytes") or 0),
                        }
                        if rid and ver:
                            usage_records[f"{rid}:{ver}"] = rec
                        if rid:
                            usage_records[rid] = rec
                        sref = str(d.get("storageRef") or "")
                        if sref:
                            usage_records[sref] = rec
                except Exception:
                    pass
            return usage_records

        cleared = False
        if current_tokens >= budget["trigger"] and clear_rounds < 2:
            loaded_usage = await _load_usage_records()
            stop_target = min(int(budget["target_tokens"]), int(budget["trigger"] * 0.68)) if budget["trigger"] > 0 else int(budget["target_tokens"])
            history, newly_evicted, _freed, cleared = evict_tool_bodies_lru(
                history,
                budget=budget,
                current_tokens=current_tokens,
                usage_records=loaded_usage,
                protected_refs=protected_refs,
                excluded_tools=tier1_exclude,
                already_evicted_indices=replayed_indices,
                stop_at_tokens=stop_target,
            )
            if cleared:
                if not isinstance(chat.get("compact"), dict):
                    chat["compact"] = {}
                chat["compact"]["clearRoundsSinceCompact"] = clear_rounds + 1
                chat["compact"]["evicted"] = [*committed_evicted, *newly_evicted]
                ledger.reset_token_anchor()
                current_tokens = estimate_messages_tokens([prompt, *history])
        auto_compacted = False
        escalate_tier2 = current_tokens >= budget["trigger"] and (not cleared or clear_rounds >= 2)
        auto_compact_due = current_tokens >= budget["auto_compact_trigger"] or escalate_tier2
        if auto_compact_due:
            loaded_usage = await _load_usage_records()
            history, auto_compacted = await compact_history(
                chat,
                prompt,
                summary_model,
                context.model,
                context.key,
                auto_trigger=budget["trigger"] if escalate_tier2 else budget["auto_compact_trigger"],
                current_tokens=current_tokens,
                usage_records=loaded_usage,
                protected_refs=protected_refs,
                allow_max_tokens=allow_max,
            )
            if auto_compacted:
                ledger.reset_token_anchor()
        new_compact_upto = (chat.get("compact") or {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
        if (new_compact_upto > prev_compact_upto or auto_compacted) and isinstance(chat.get("compact"), dict):
            chat["compact"]["clearRoundsSinceCompact"] = 0
        if new_compact_upto > prev_compact_upto:
            if media is not None and hasattr(media, "prune_for_compaction"):
                media.prune_for_compaction()
        if compacted or cleared or auto_compacted:
            chat["context"]["tokens"] = estimate_messages_tokens([prompt, *history])
            await rt.checkpoint()
        if chat["context"]["tokens"] > chat["context"]["limit"]:
            await rt.checkpoint()
            raise AppError("上下文已超过配置上限，请先手动压缩上下文或新建对话", "CONTEXT_LIMIT")

        effective_max_reqs = (
            ledger.effective_max_requests()
            if hasattr(ledger, "effective_max_requests")
            else (ledger.limits["maxModelRequests"] if ledger.limits.get("maxModelRequests", 0) > 0 else 100)
        )
        used_reqs = int((run.get("metrics") or {}).get("modelRequests") or 0)
        remaining_reqs = effective_max_reqs - used_reqs
        explicit_max_ms = int(ledger.limits.get("maxActiveMs") or 0)
        remaining_ms_low = bool(explicit_max_ms > 0 and (explicit_max_ms - ledger.active_ms()) < 60_000)

        def exhausted(name: str) -> bool:
            entry = context.tools.entries.get(name)
            identity = entry[2] if entry else name
            is_disabled = (
                ledger.is_tool_disabled(identity, run)
                if hasattr(ledger, "is_tool_disabled")
                else identity in getattr(ledger, "disabled_tools", ())
            )
            return is_disabled or tool_counts.get(name, 0) >= context.tools.limit(rt.config.settings, name)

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
            if name == "parallel_tasks" and not run.get("parentRunId") and (
                ledger.watermark_notified or remaining_reqs <= 4 or remaining_ms_low
            ):
                return False
            desc = context.tools.descriptor(name) if hasattr(context.tools, "descriptor") else None
            if desc and desc.visibility_check and not desc.visibility_check(run):
                return False
            if final_reply and (
                final_reply_text_only
                or (not run.get("deliverables") and not run.get("confirmedDocumentTargets"))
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
        if final_reply and not tools:
            context.active_tool_filter = lambda *_: False
        else:
            context.active_tool_filter = lambda name, _: name in context.tools.entries and base_tool_allowed(context.tools.entries[name][0])
        context.deferred_tool_names = frozenset(
            definition["function"]["name"] for definition in unactivated_deferred
        ) if tool_search_def is not None else frozenset()

        local_now = datetime.now().astimezone()
        ambient_messages: list[dict[str, Any]] = [{
            "role": "user",
            "content": "[当前环境日期，仅作时间参考]\n" + json.dumps({
                "localDate": local_now.strftime("%Y-%m-%d"),
                "timezone": str(local_now.tzinfo or "local"),
            }, ensure_ascii=False),
        }]
        if pinned_skills := pinned_skill_contents(chat):
            ambient_messages.append({
                "role": "user",
                "content": "[已加载的技能核心规范（跨压缩保留，无需重复调用 skill_read）]\n" + json.dumps(pinned_skills, ensure_ascii=False),
            })
        if archived := archived_skill_reads(chat):
            ambient_messages.append({
                "role": "user",
                "content": "[已归档的技能参考索引，按需用 skill_read 读取]\n" + json.dumps(archived, ensure_ascii=False),
            })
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
        last_user_idx = next(
            (i for i in range(len(history) - 1, -1, -1) if history[i].get("role") == "user"),
            None,
        )
        model_messages = [prompt]
        if last_user_idx is not None and last_user_idx > 0:
            model_messages.extend(history[:last_user_idx])
            model_messages.extend(ambient_messages)
            model_messages.extend(history[last_user_idx:])
        else:
            model_messages.extend(history)
            model_messages.extend(ambient_messages)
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
            and getattr(ledger, "post_artifact_request_base", None) is None
        ):
            hit_90 = (
                (effective_max_reqs > 0 and used_reqs >= int(effective_max_reqs * 0.90))
                or (explicit_max_ms > 0 and ledger.active_ms() >= int(explicit_max_ms * 0.90))
            )
            hit_75 = (
                (effective_max_reqs > 0 and used_reqs >= int(effective_max_reqs * 0.75))
                or (explicit_max_ms > 0 and ledger.active_ms() >= int(explicit_max_ms * 0.75))
            )
            watermark_stage = None
            watermark_note = ""
            if hit_90 and not getattr(ledger, "watermark_90_notified", False):
                ledger.watermark_90_notified = True
                ledger.watermark_75_notified = True
                ledger.watermark_notified = True
                watermark_stage = "90%"
                watermark_note = "执行预算已使用约 90%，即将达到单次运行上限。请立即停止扩展探索，优先完成必要校验与成果收口，或准备输出最终总结。"
            elif hit_75 and not getattr(ledger, "watermark_75_notified", False):
                ledger.watermark_75_notified = True
                ledger.watermark_notified = True
                watermark_stage = "75%"
                watermark_note = "执行预算已使用约 75%，请尽快收敛当前探索分支，优先推进核心处理、校验与交付收敛。"
            if watermark_stage is not None:
                remaining_rounds = max(1, self.max_tool_rounds - total_tool_rounds)
                budget_state: dict[str, Any] = {
                    "stage": watermark_stage,
                    "usedRequests": used_reqs,
                    "maxRequests": effective_max_reqs,
                    "remainingRequests": max(0, remaining_reqs),
                    "remainingRounds": remaining_rounds,
                    "note": watermark_note,
                }
                if run.get("deliverables"):
                    budget_state["deliverables"] = deliverables.snapshot(run)
                model_messages.append({
                    "role": "user",
                    "origin": "runtime",
                    "content": f"[执行预算水位 {watermark_stage}]\n" + json.dumps(budget_state, ensure_ascii=False),
                })
        if final_reply:
            notice = (
                (soft_land_reason or "本轮已进入收尾阶段。")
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
            original = next((m.get("content") for m in chat["messages"][:upto]
                             if m.get("runId") == run["runId"] and m.get("role") == "user"), None)
            if isinstance(original, str):
                model_messages.append({"role":"user", "content":"[本轮原始需求摘录]\n"+original[:1800]})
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
            used_reqs == 0 or compacted or cleared or auto_compacted or not recent_note_visible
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
        snapshot = build_task_snapshot(run, chat)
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
        watermark_warning = ledger.check_budget_watermark()
        if watermark_warning:
            model_messages.append({"role": "user", "content": "[预算提醒] " + watermark_warning})
        if (
            not final_reply
            and not workflow
            and str(run.get("graphNode") or "") in ("craft_node", "executor_node")
        ):
            ro_rounds = getattr(ledger, "read_only_rounds", 0)
            if not getattr(ledger, "has_mutated", False):
                pacing_level = getattr(ledger, "read_only_pacing_level", 0)
                if ro_rounds >= 8 and pacing_level < 1:
                    ledger.read_only_pacing_level = 1
                    ledger.read_only_pacing_notified = True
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
            only_exhausted=False,
            has_repeat_warning=has_repeat_warning,
            pending_feedback=pending_feedback,
            reset_streak=reset_streak,
            history_message_count=len(history) + 1,
        )
