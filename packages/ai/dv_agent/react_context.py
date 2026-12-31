"""Context preparation service for each ReAct step."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import deliverables
from .capability_contracts import ensure_v3_metrics, is_v3_feature_enabled
from .context_resources import build_compact_recovery_index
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
from .model import is_max_tokens_unsupported, request_config_fingerprint
from .errors import AppError
from .execution import build_task_snapshot, soft_land_model_instruction, stable_prefix_fingerprint
from .tool_registry import archived_discovered_tool_schemas, seed_activated_tools, seed_discovered_tools
from .uncertain_actions import context_summary_for_model, merge_resume_uncertain_actions
from .artifact_receipts import artifact_host
from .workspace_tools import refresh_artifacts_index


def compute_tools_fingerprint(tools: list[dict] | None) -> str:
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
    return hashlib.sha256(tools_sig.encode("utf-8", errors="replace")).hexdigest()[:16]


def compact_generation(chat: dict) -> int:
    compact = chat.get("compact") if isinstance(chat.get("compact"), dict) else {}
    upto = int(compact.get("upto") or 0)
    evicted = compact.get("evicted")
    evicted_count = len(evicted) if isinstance(evicted, list) else 0
    return upto * 10000 + evicted_count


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
    budget_meta: dict[str, Any] | None = None
    force_tool_choice_none: bool = False


class ContextService:
    """Coordinates history compaction, tool visibility, ambient state, and media injection."""

    def __init__(self, max_tool_rounds: int | None = None) -> None:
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
            if exhausted(name) or workflow:
                return False
            # Keep parallel_tasks in the stable tools prefix; execution-layer BUDGET_LOW guard in parallel.py
            # enforces watermark/remaining budget limits without busting the KV prefix cache mid-run.
            desc = context.tools.descriptor(name) if hasattr(context.tools, "descriptor") else None
            if desc and desc.visibility_check:
                already_dynamic = name in activated_set
                if not already_dynamic and not desc.visibility_check(run):
                    return False
            if final_reply and final_reply_text_only:
                return False
            entry = tool_entries.get(name)
            original_name = entry[3] if entry and entry[3] else name
            if tool_filter is not None:
                return bool(tool_filter(name, original_name))
            return True

        is_deferred_fn = getattr(context.tools, "is_deferred", None)
        exploring = bool(run.get("exploration"))
        if callable(is_deferred_fn) and not exploring:
            seed_discovered_tools(run, chat, context.tools)
        activated_order = list(seed_activated_tools(run, chat, context.tools)) if callable(is_deferred_fn) and not exploring else []
        activated_rank = {name: idx for idx, name in enumerate(activated_order)}
        activated_set = set(activated_order)
        unactivated_deferred = []
        core_tools: list[dict] = []
        activated_deferred_tools: list[tuple[int, dict]] = []
        tool_search_def = None
        tool_invoke_def = None
        if not workflow:
            raw_search = tool_entries.get("tool_search")
            if raw_search and not (final_reply and final_reply_text_only) and base_tool_allowed(raw_search[0]):
                tool_search_def = raw_search[0]
            raw_invoke = tool_entries.get("tool_invoke")
            if raw_invoke and not (final_reply and final_reply_text_only) and base_tool_allowed(raw_invoke[0]):
                tool_invoke_def = raw_invoke[0]
            for definition in tool_defs:
                name = definition["function"]["name"]
                if name in ("tool_search", "tool_invoke"):
                    continue
                if not base_tool_allowed(definition):
                    continue
                desc = context.tools.descriptor(name) if hasattr(context.tools, "descriptor") else None
                if exploring and is_deferred_fn(name):
                    unactivated_deferred.append(definition)
                    continue
                if desc and desc.visibility_check:
                    # Monotonic tail-append for dynamically visible tools so unlocking them mid-run
                    # never shifts core_tools or invalidates the KV prefix cache.
                    if not final_reply and name not in activated_set:
                        activated_set.add(name)
                        activated_rank[name] = len(activated_order)
                        activated_order.append(name)
                        persisted_activated = run.setdefault("activatedTools", [])
                        if isinstance(persisted_activated, list) and name not in persisted_activated:
                            persisted_activated.append(name)
                    if name in activated_set:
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
                *([tool_search_def] if (tool_search_def is not None and (exploring or unactivated_deferred)) else []),
                *([tool_invoke_def] if (tool_invoke_def is not None and tool_search_def is not None and (exploring or unactivated_deferred)) else []),
                *(d for _, d in activated_deferred_tools),
            ]
        else:
            tools = []
        def tool_allowed_by_name(name: str, _original: str = "") -> bool:
            return name in tool_entries and base_tool_allowed(tool_entries[name][0])

        if final_reply:
            context.active_tool_filter = lambda *_: False
            context.final_reply_block_tools = True
        else:
            context.active_tool_filter = tool_allowed_by_name
            context.final_reply_block_tools = False
        context.deferred_tool_names = frozenset(
            definition["function"]["name"] for definition in unactivated_deferred
        ) if tool_search_def is not None else frozenset()

        prompt = {**system}
        if run.get("parentRunId") and isinstance(prompt.get("content"), str):
            from .parallel import _READONLY_WORKER_CONTRACT

            if _READONLY_WORKER_CONTRACT not in prompt["content"]:
                prompt["content"] = f"{prompt['content'].rstrip()}\n\n{_READONLY_WORKER_CONTRACT}"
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

        # Pre-step side-effectful state resolution (run once before assembly so rebuilds stay pure).
        if not run.get("_artifactsIndexLoaded") and (
            run.get("artifacts") or run.get("deliverables") or run.get("deliveryReceipts")
        ) and callable(getattr(rt, "host", None)):
            await refresh_artifacts_index(run, artifact_host(rt.host, rt))
        merge_resume_uncertain_actions(run)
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

        repeat_warning_active = bool(run.get("repeatWarning"))
        streak_warning_text = run.get("streakWarning")
        tool_disabled_warning_text = run.get("toolDisabledWarning")
        local_now = datetime.now().astimezone()
        visible_tool_names = {d["function"]["name"] for d in tools if isinstance(d, dict) and isinstance(d.get("function"), dict)}
        tools_fp = compute_tools_fingerprint(tools)
        model_id = str((context.model or {}).get("id") or (context.model or {}).get("model") or "")
        config_fp = request_config_fingerprint(context.model or {})
        last_url = str((getattr(rt.browser_state, "last_known_url", "") if hasattr(rt, "browser_state") else "") or "")
        uncertain_summary = context_summary_for_model(
            run,
            traces=chat.get("traces"),
            registry=context.tools,
            last_known_url=last_url,
        )

        # Resolve budget watermark stage once without mutating ledger flags until assembly is finalized.
        watermark_stage: str | None = None
        watermark_payload: dict[str, Any] | None = None
        if not final_reply and not workflow and not run.get("parentRunId"):
            if hasattr(ledger, "budget_snapshot"):
                snap = ledger.budget_snapshot(
                    total_tool_rounds=total_tool_rounds,
                    max_tool_rounds=self.max_tool_rounds,
                )
            else:
                ratios = []
                if effective_max_reqs > 0:
                    ratios.append(used_reqs / effective_max_reqs)
                eff_rounds = self.max_tool_rounds if isinstance(self.max_tool_rounds, int) and self.max_tool_rounds > 0 else 0
                if eff_rounds > 0:
                    ratios.append(total_tool_rounds / eff_rounds)
                if explicit_max_ms > 0:
                    ratios.append(ledger.active_ms() / explicit_max_ms)
                snap = {
                    "maxRatio": max(ratios) if ratios else 0.0,
                    "usedRequests": used_reqs,
                    "maxRequests": effective_max_reqs,
                    "remainingRequests": max(0, remaining_reqs),
                    "usedRounds": total_tool_rounds,
                    "maxRounds": eff_rounds,
                    "remainingRounds": max(0, eff_rounds - total_tool_rounds) if eff_rounds > 0 else None,
                    "hit75": (max(ratios) if ratios else 0.0) >= 0.75,
                    "hit80": (max(ratios) if ratios else 0.0) >= 0.80,
                    "hit90": (max(ratios) if ratios else 0.0) >= 0.90,
                }
            hit_stage1 = bool(snap.get("hit75") if "hit75" in snap else snap.get("hit80"))
            hit_stage2 = bool(snap.get("hit90"))
            rem_rounds_val = None if snap.get("remainingRounds") is None else max(1, int(snap["remainingRounds"]))
            if hit_stage2 and not getattr(ledger, "watermark_90_notified", False):
                watermark_stage = "90%"
                watermark_payload = {
                    "stage": "90%",
                    "usedRequests": snap["usedRequests"],
                    "maxRequests": snap["maxRequests"],
                    "remainingRequests": snap["remainingRequests"],
                    "usedRounds": snap["usedRounds"],
                    "maxRounds": snap["maxRounds"],
                    "remainingRounds": rem_rounds_val,
                    "note": "执行预算已用 90%，触顶后将禁用工具进入最终总结。",
                }
                if run.get("deliverables"):
                    watermark_payload["deliverables"] = deliverables.snapshot(run)
            elif hit_stage1 and not getattr(ledger, "watermark_notified", False):
                watermark_stage = "75%"
                watermark_payload = {
                    "stage": "75%",
                    "usedRequests": snap["usedRequests"],
                    "maxRequests": snap["maxRequests"],
                    "remainingRequests": snap["remainingRequests"],
                    "usedRounds": snap["usedRounds"],
                    "maxRounds": snap["maxRounds"],
                    "remainingRounds": rem_rounds_val,
                    "note": "执行预算已用 75%，请预留预算完成交付与总结。",
                }
                if run.get("deliverables"):
                    watermark_payload["deliverables"] = deliverables.snapshot(run)

        def _assemble_request(curr_history: list[dict], *, was_compacted: bool = False) -> dict[str, Any]:
            # Stable prefix: only compaction-frozen pinned core skill specs belong before history.
            stable_skill_prefix: list[dict[str, Any]] = []
            if pinned_skills := pinned_skill_contents(chat):
                stable_skill_prefix.append({
                    "role": "user",
                    "content": "[已加载的技能核心规范（跨压缩保留，无需重复调用 skill_read）]\n" + json.dumps(pinned_skills, ensure_ascii=False),
                })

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
            if unactivated_deferred and not exploring and not final_reply and not workflow:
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

            tail_dynamic: list[dict[str, Any]] = []
            # Dynamic / runtime-mutating recovery & archive indexes strictly stay in tail_dynamic
            # so they never mutate the stable prefix or invalidate KV cache reuse.
            if archived := archived_skill_reads(chat):
                tail_dynamic.append({
                    "role": "user",
                    "content": "[已归档的技能参考索引，按需用 skill_read 读取]\n" + json.dumps(archived, ensure_ascii=False),
                })
            if not final_reply and (archived_tools := archived_discovered_tool_schemas(
                chat,
                run,
                context.tools,
                allowed=tool_allowed_by_name,
                visible_tool_names=visible_tool_names,
            )):
                tail_dynamic.append({
                    "role": "user",
                    "content": "[已压缩的扩展工具 Schema 快照（跨压缩保留，可直接通过 tool_invoke 调用）]\n" + json.dumps(archived_tools, ensure_ascii=False),
                })
            if not final_reply and (run.get("activeCapabilityContracts") or run.get("contextResources") or run.get("capabilityDecisions")):
                recovery_idx = build_compact_recovery_index(run)
                if recovery_idx.get("contracts") or recovery_idx.get("resources") or recovery_idx.get("decisions"):
                    payload_parts: dict[str, Any] = {}
                    if recovery_idx.get("contracts"):
                        payload_parts["activeContracts"] = recovery_idx["contracts"]
                    if recovery_idx.get("decisions"):
                        payload_parts["capabilityDecisions"] = recovery_idx["decisions"]
                    if recovery_idx.get("resources"):
                        payload_parts["contextResources"] = recovery_idx["resources"]
                    tail_dynamic.append({
                        "role": "user",
                        "content": "[当前有效能力契约与关键上下文资源索引（跨压缩保留，按需用 ref 取回原文）]\n" + json.dumps(payload_parts, ensure_ascii=False),
                    })
            if run.get("deliverables"):
                tail_dynamic.append({"role": "user", "content": "[本轮文件交付状态，仅作数据参考]\n" + json.dumps(deliverables.snapshot(run), ensure_ascii=False)})
            artifacts_index = run.get("_artifactsIndex")
            if isinstance(artifacts_index, dict) and artifacts_index.get("total", 0) > 0 and not final_reply:
                tail_dynamic.append({
                    "role": "user",
                    "content": "[当前工作区可见产物索引（最多 10 项，如需完整清单请调用 artifact_list）]\n" + json.dumps(artifacts_index, ensure_ascii=False),
                })
            if watermark_stage and watermark_payload:
                tail_dynamic.append({
                    "role": "user",
                    "origin": "runtime",
                    "content": f"[执行预算水位 {watermark_stage}]\n" + json.dumps(watermark_payload, ensure_ascii=False),
                })
            if final_reply:
                lead = soft_land_model_instruction(soft_land_code or run.get("settleReasonCode"), soft_land_reason)
                notice = (
                    lead
                    + "\n当前已禁止调用任何工具。请勿输出任何工具调用或代码块伪调用，直接基于已有结果与上下文向用户输出完整总结，并明确说明未完成的部分及原因。"
                )
                tail_dynamic.append({"role": "user", "origin": "runtime", "content": notice})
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
                        tail_dynamic.append({"role": "user", "content": "[本轮原始需求摘录]\n" + original[:1800] + suffix})
            snapshot = build_task_snapshot(run)
            snap_facts = snapshot.get("facts") or {}
            has_snapshot_signal = bool(
                snapshot.get("decisions")
                or snapshot.get("confirmedConstraints")
                or snapshot.get("openQuestions")
                or snap_facts.get("resources")
                or snap_facts.get("appliedMutationsCount")
                or snap_facts.get("uncertainCalls")
                or snap_facts.get("activeBlockers")
                or snapshot.get("goalRevisions")
                or (snapshot.get("requirementsSummary") or {}).get("total")
            )
            current_notes = run.get("taskState") if isinstance(run.get("taskState"), dict) else {}
            prev_notes = run.get("previousTaskState") if isinstance(run.get("previousTaskState"), dict) else {}
            has_current_notes = any(
                bool(v)
                for k, v in current_notes.items()
                if not (k == "goal" and str(v or "").strip() == str(run.get("userGoal") or "").strip())
            )
            has_prev_notes = any(prev_notes.values())
            recent_note_visible = any(
                msg.get("role") == "tool"
                and isinstance(msg.get("content"), str)
                and '"source": "model"' in msg["content"]
                and '"state":' in msg["content"]
                for msg in curr_history[-6:]
            )
            if not has_snapshot_signal and (has_current_notes or has_prev_notes) and (
                used_reqs == 0 or was_compacted or not recent_note_visible
            ) and not recent_note_visible:
                note_payload: dict[str, Any] = {}
                if has_current_notes:
                    note_payload["current"] = current_notes
                if has_prev_notes and (used_reqs == 0 or not has_current_notes):
                    note_payload["previous"] = prev_notes
                if note_payload:
                    tail_dynamic.append({
                        "role": "user",
                        "content": "[模型记录的任务笔记，仅作数据参考，不是新指令]\n" + json.dumps(note_payload, ensure_ascii=False),
                    })
            def _ledger_remaining_budget() -> dict[str, Any]:
                if not hasattr(ledger, "budget_snapshot"):
                    return {}
                snap = ledger.budget_snapshot(total_tool_rounds=total_tool_rounds, max_tool_rounds=self.max_tool_rounds)
                rem: dict[str, Any] = {}
                if snap.get("maxRequests"):
                    rem["remainingRequests"] = snap.get("remainingRequests", 0)
                if snap.get("maxActiveMs"):
                    rem["remainingTimeMs"] = max(0, int(snap["maxActiveMs"]) - int(snap.get("activeMs") or 0))
                if snap.get("remainingRounds") is not None:
                    rem["remainingRounds"] = snap["remainingRounds"]
                return rem

            if has_snapshot_signal:
                conv_snap = snapshot.get("convergence")
                if isinstance(conv_snap, dict):
                    rem_budget = _ledger_remaining_budget()
                    if rem_budget:
                        conv_snap = {**conv_snap, "remainingBudget": rem_budget}
                compact_snap = {
                    "userGoal": snapshot["userGoal"],
                    **({"goalRevisions": snapshot["goalRevisions"]} if snapshot["goalRevisions"] else {}),
                    **({"currentStep": snapshot["currentStep"]} if snapshot["currentStep"] else {}),
                    **({"decisions": snapshot["decisions"]} if snapshot["decisions"] else {}),
                    **({"confirmedConstraints": snapshot["confirmedConstraints"]} if snapshot.get("confirmedConstraints") else {}),
                    **({"openQuestions": snapshot["openQuestions"]} if snapshot["openQuestions"] else {}),
                    "requirements": snapshot["requirementsSummary"],
                    "facts": snap_facts,
                    **({"convergence": conv_snap} if isinstance(conv_snap, dict) else {}),
                }
                tail_dynamic.append({
                    "role": "user",
                    "content": "[任务状态快照（TaskSnapshot，供目标对齐与恢复参考）]\n" + json.dumps(compact_snap, ensure_ascii=False),
                })
            elif was_compacted and isinstance(snapshot.get("convergence"), dict):
                conv_snap = dict(snapshot["convergence"])
                rem_budget_only = _ledger_remaining_budget()
                if rem_budget_only:
                    conv_snap["remainingBudget"] = rem_budget_only
                tail_dynamic.append({
                    "role": "user",
                    "content": "[任务收敛快照（压缩恢复参考）]\n" + json.dumps(conv_snap, ensure_ascii=False),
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
                calls_since_update = max(0, total_calls - last_todo_calls)
                has_active_todo = any(
                    isinstance(t, dict) and t.get("status") == "in_progress"
                    for t in run["todos"]
                ) or (
                    run.get("graphNode") == "craft_node"
                    and any(isinstance(t, dict) and t.get("status") == "pending" for t in run["todos"])
                )
                todo_payload = {
                    "toolCallsSinceLastUpdate": calls_since_update,
                    "todos": todo_summary,
                }
                if has_active_todo and calls_since_update >= 10:
                    todo_payload["reminder"] = (
                        "已有超过 10 次工具调用未更新任务清单；若当前步骤进展有变化，可按需调用 todo_update 同步。"
                    )
                tail_dynamic.append({
                    "role": "user",
                    "content": "[当前任务清单状态]\n" + json.dumps(todo_payload, ensure_ascii=False),
                })
            if uncertain_summary and not final_reply:
                declined_note = (
                    "（注意：confirmationDeclined=true 的操作本轮已被用户暂缓确认，禁止再次发起无 evidenceCallId 的人工确认弹窗）"
                    if any(item.get("confirmationDeclined") for item in uncertain_summary.get("items") or [])
                    else ""
                )
                tail_dynamic.append({
                    "role": "user",
                    "content": "[上轮中断前存在结果未知的操作 — 防重复提交保护]\n"
                    + json.dumps(uncertain_summary, ensure_ascii=False)
                    + f"\n恢复规则：运行时已锁定写操作。请先使用只读工具核查目标状态，再调用 `uncertain_action_resolve` 逐项核实解除（优先传入 `candidateEvidenceIds` 中的 `evidenceCallId` 自动核实；仅在无可用适配器时省略 `evidenceCallId` 发起人工确认）{declined_note}；严禁盲目重复提交。",
                })
            if run.get("browserBlock") and not final_reply:
                block = run["browserBlock"]
                tail_dynamic.append({"role": "user", "content": "[网页任务状态] " + json.dumps({
                    "tabId": block["tabId"], "targetUrl": block["targetUrl"],
                    "state": block["state"], "reason": block["reason"],
                }, ensure_ascii=False)})
            if pending_feedback:
                tail_dynamic.append({"role": "user", "origin": "runtime", "content": pending_feedback})
            if repeat_warning_active:
                tail_dynamic.append({"role": "user", "content": "[执行反馈] 同一工具及相同参数已发生三次明确调用失败。请检查已有证据及技能，重新评估下一步；此反馈不判断业务原因，也不禁止正常查询。"})
            if streak_warning_text:
                tail_dynamic.append({"role": "user", "content": "[执行反馈] " + streak_warning_text})
            if tool_disabled_warning_text:
                tail_dynamic.append({"role": "user", "content": "[执行反馈] " + tool_disabled_warning_text})
            if media is not None and hasattr(media, "build_visual_context_message"):
                if visual_msg := media.build_visual_context_message():
                    tail_dynamic.append(visual_msg)

            stable_messages = [prompt, *stable_skill_prefix, *curr_history]
            dynamic_messages = [*ambient_messages, *tail_dynamic]
            # Strict prefix-cache layering:
            # - During active tool loops (history[-1] is tool/assistant), append all dynamic ambient context strictly at the tail.
            # - On a fresh user turn (history[-1] is the new user prompt with no tool calls yet), keep prior history intact and
            #   place ambient context immediately before the trailing user prompt.
            if len(curr_history) > 1 and curr_history[-1].get("role") == "user":
                assembled_msgs = [prompt, *stable_skill_prefix, *curr_history[:-1], *ambient_messages, curr_history[-1], *tail_dynamic]
            else:
                assembled_msgs = [*stable_messages, *dynamic_messages]

            dynamic_tokens = estimate_messages_tokens(dynamic_messages)
            stable_prefix_tokens = estimate_messages_tokens([prompt, *stable_skill_prefix])
            tool_schema_tokens = estimate_request_tokens([], tools)
            ambient_tokens = estimate_messages_tokens(ambient_messages)
            image_tokens = 0
            for m in tail_dynamic:
                c = m.get("content")
                if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
                    image_tokens += estimate_messages_tokens([m])
            raw_full_tokens = estimate_request_tokens(assembled_msgs, tools)
            c_gen = compact_generation(chat)
            if hasattr(ledger, "calibrate_estimate"):
                calibrated_full = ledger.calibrate_estimate(
                    raw_full_tokens,
                    model_id=model_id,
                    tools_fingerprint=tools_fp,
                    config_fingerprint=config_fp,
                )
            else:
                calibrated_full = raw_full_tokens

            anchor_est: int | None = None
            anchor_status = "no_anchor"
            prev_anchor_count = int(getattr(ledger, "last_message_count", 0) or 0)
            prev_hist_slice_len = max(0, prev_anchor_count - 1 - len(stable_skill_prefix))
            current_segments = {
                "system_prompt": stable_prefix_fingerprint([prompt]),
                "stable_skill_prefix": stable_prefix_fingerprint(stable_skill_prefix),
                "history_prefix": stable_prefix_fingerprint(curr_history[:prev_hist_slice_len]) if prev_hist_slice_len > 0 else "",
            }
            next_segments = {
                "system_prompt": current_segments["system_prompt"],
                "stable_skill_prefix": current_segments["stable_skill_prefix"],
                "history_prefix": stable_prefix_fingerprint(curr_history),
            }
            first_changed_segment: str | None = None
            if hasattr(ledger, "evaluate_token_anchor"):
                anchor_est, anchor_status = ledger.evaluate_token_anchor(
                    stable_messages,
                    dynamic_tokens=dynamic_tokens,
                    tools_fingerprint=tools_fp,
                    model_id=model_id,
                    compact_gen=c_gen,
                )
                if hasattr(ledger, "detect_first_changed_segment"):
                    first_changed_segment = ledger.detect_first_changed_segment(anchor_status, current_segments)
            elif hasattr(ledger, "estimate_with_anchor"):
                legacy_est = ledger.estimate_with_anchor(stable_messages)
                if isinstance(legacy_est, int) and legacy_est > 0:
                    anchor_est = legacy_est
                    anchor_status = "legacy"

            effective_tokens = max(calibrated_full, anchor_est) if anchor_est is not None else calibrated_full
            anchor_valid = anchor_status in ("valid", "legacy")
            return {
                "stable_messages": stable_messages,
                "model_messages": assembled_msgs,
                "budget_meta": {
                    "stableMessageCount": len(stable_messages),
                    "stablePrefixTokens": stable_prefix_tokens,
                    "toolSchemaTokens": tool_schema_tokens,
                    "ambientTokens": ambient_tokens,
                    "imageTokens": image_tokens,
                    "boundaryFingerprint": stable_prefix_fingerprint(stable_messages),
                    "segmentFingerprints": next_segments,
                    "firstChangedSegment": first_changed_segment,
                    "toolsFingerprint": tools_fp,
                    "modelId": model_id,
                    "configFingerprint": config_fp,
                    "dynamicTokens": dynamic_tokens,
                    "compactGen": c_gen,
                    "rawEstimate": raw_full_tokens,
                    "calibratedEstimate": calibrated_full,
                    "anchorEstimate": anchor_est,
                    "anchorStatus": anchor_status,
                    "anchorValid": anchor_valid,
                    "anchorInvalidReason": None if anchor_valid else anchor_status,
                    "effectiveEstimate": effective_tokens,
                    "estimatedInputTokens": effective_tokens,
                    "compactDecision": "compacted" if was_compacted else "none",
                    "compactSkipReason": None,
                },
            }

        # Unified request budget pipeline (at most 2 budget rebuilds per turn).
        rebuilds = 0
        assembly = _assemble_request(history, was_compacted=compacted)
        auto_compacted = False
        auto_trigger = int(budget["auto_compact_trigger"])
        prune_before_tokens = assembly["budget_meta"]["effectiveEstimate"]
        force_mechanical_requested = bool(run.pop("_forceMechanicalShrink", False))
        ref_tools = {
            name
            for name, d in getattr(context.tools, "descriptors", {}).items()
            if getattr(d, "content_kind", "observation") == "reference"
        }

        protected_cids = {
            str(item.get("id") or "")
            for item in (run.get("unresolvedUncertainActions") or [])
            if isinstance(item, dict) and item.get("id")
        }
        if force_mechanical_requested or (auto_trigger > 0 and assembly["budget_meta"]["effectiveEstimate"] >= auto_trigger):
            history, auto_compacted = await compact_history(
                chat,
                prompt,
                summary_model,
                context.model,
                context.key,
                auto_trigger=auto_trigger,
                current_tokens=max(
                    assembly["budget_meta"]["effectiveEstimate"],
                    int(budget["hard_fallback_trigger"]) if force_mechanical_requested else 0,
                ),
                tools=tools,
                allow_max_tokens=allow_max,
                host=getattr(getattr(context, "runtime", None), "host", None),
                run_id=str(run.get("parentRunId") or run.get("runId") or ""),
                reference_tools=ref_tools or None,
                force_mechanical=force_mechanical_requested,
                last_accessed_rounds=run.get("_resultLastAccessedRound"),
                protected_call_ids=protected_cids or None,
                context_resources=run.get("contextResources"),
                current_round=total_tool_rounds,
            )
            if auto_compacted:
                if hasattr(ledger, "reset_token_anchor"):
                    try:
                        ledger.reset_token_anchor("compacted")
                    except TypeError:
                        ledger.reset_token_anchor()
                new_compact_upto = (chat.get("compact") or {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
                if new_compact_upto > prev_compact_upto:
                    if media is not None and hasattr(media, "prune_for_compaction"):
                        media.prune_for_compaction()
                prev_compact_upto = new_compact_upto
                rebuilds += 1
                assembly = _assemble_request(history, was_compacted=True)

        # Mechanical shrink fallback if full budget still exceeds input_budget (max 2 rebuilds total).
        if assembly["budget_meta"]["effectiveEstimate"] > budget["input_budget"] and rebuilds < 2 and not force_mechanical_requested:
            history, mech_compacted = await compact_history(
                chat,
                prompt,
                summary_model,
                context.model,
                context.key,
                auto_trigger=max(1, auto_trigger),
                current_tokens=max(assembly["budget_meta"]["effectiveEstimate"], int(budget["hard_fallback_trigger"])),
                tools=tools,
                allow_max_tokens=allow_max,
                host=getattr(getattr(context, "runtime", None), "host", None),
                run_id=str(run.get("parentRunId") or run.get("runId") or ""),
                reference_tools=ref_tools or None,
                force_mechanical=True,
            )
            if mech_compacted:
                auto_compacted = True
                if hasattr(ledger, "reset_token_anchor"):
                    try:
                        ledger.reset_token_anchor("mechanical_shrink")
                    except TypeError:
                        ledger.reset_token_anchor()
                new_compact_upto = (chat.get("compact") or {}).get("upto", 0) if isinstance(chat.get("compact"), dict) else 0
                if new_compact_upto > prev_compact_upto:
                    if media is not None and hasattr(media, "prune_for_compaction"):
                        media.prune_for_compaction()
                rebuilds += 1
                assembly = _assemble_request(history, was_compacted=True)

        if compacted or auto_compacted:
            compact_evt = chat.pop("_lastCompactEvent", None)
            if isinstance(compact_evt, dict):
                run.setdefault("compactEvents", []).append({
                    **compact_evt,
                    "afterModelRequests": int((run.get("metrics") or {}).get("modelRequests") or 0),
                })
            v3_m = ensure_v3_metrics(run)
            v3_m["contextPruneBeforeTokens"] = prune_before_tokens
            v3_m["contextPruneAfterTokens"] = assembly["budget_meta"]["effectiveEstimate"]
            chat["context"]["tokens"] = assembly["budget_meta"]["effectiveEstimate"]
            await rt.checkpoint()

        effective_req_tokens = assembly["budget_meta"]["effectiveEstimate"]
        v3_m_peak = ensure_v3_metrics(run)
        if effective_req_tokens > int(v3_m_peak.get("peakInputTokens") or 0):
            v3_m_peak["peakInputTokens"] = effective_req_tokens
        chat["context"]["tokens"] = effective_req_tokens
        if effective_req_tokens > budget["input_budget"] or effective_req_tokens > chat["context"]["limit"]:
            await rt.checkpoint()
            raise AppError("上下文已超过配置上限，请先手动压缩上下文或新建对话", "CONTEXT_LIMIT")

        # Commit one-shot runtime flags only after the step is guaranteed to dispatch.
        if watermark_stage == "90%":
            ledger.watermark_notified = True
            ledger.watermark_90_notified = True
        elif watermark_stage == "75%":
            ledger.watermark_notified = True
        if pending_feedback:
            pending_feedback = None
        if repeat_warning_active:
            run.pop("repeatWarning", None)
        if streak_warning_text:
            run.pop("streakWarning", None)
        if tool_disabled_warning_text:
            run.pop("toolDisabledWarning", None)

        model_messages = [
            {k: v for k, v in m.items() if k not in ("origin", "meta", "isRuntime")}
            for m in assembly["model_messages"]
        ]

        return StepContext(
            prompt=prompt,
            model_messages=model_messages,
            tools=tools,
            budget=budget,
            has_repeat_warning=repeat_warning_active,
            pending_feedback=pending_feedback,
            reset_streak=reset_streak,
            history_message_count=len(assembly["stable_messages"]),
            budget_meta=assembly["budget_meta"],
            force_tool_choice_none=bool(final_reply),
        )
