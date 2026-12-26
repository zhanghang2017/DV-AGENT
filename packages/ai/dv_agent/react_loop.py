"""Run-scoped ReAct loop coordinator reused across state-machine nodes."""

from __future__ import annotations

from typing import Any

from . import deliverables
from .browser_state import browser_block_reason, ensure_browser_state
from .execution import SummaryModel
from .media import ensure_media_buffer
from .model_service import ModelRequestService
from .react_context import ContextService
from .tool_executor import ToolExecutionService


class ReactLoopRunner:
    """Coordinates ReAct steps across state-machine nodes without resetting run-level counters."""

    def __init__(
        self,
        context: Any,
        ledger: Any,
        *,
        system: dict,
        workflow: Any = None,
        max_tool_rounds: int = 80,
        context_service: ContextService | None = None,
        model_service: ModelRequestService | None = None,
        tool_executor: ToolExecutionService | None = None,
    ) -> None:
        self.context = context
        self.rt = context.runtime
        self.run_dict = context.run
        self.chat = context.chat
        self.ledger = ledger
        self.system = system
        self.workflow = workflow
        self.max_tool_rounds = max_tool_rounds
        self.summary_model = SummaryModel(self.rt.model, ledger)
        self.media = ensure_media_buffer(self.rt)
        self.browser_state = ensure_browser_state(self.rt)
        self.tool_counts: dict[str, int] = {}
        self.total_tool_rounds = 0
        self.last_known_url = str(getattr(context, "tab_url", None) or "")
        self.last_action_sig: Any = None
        self.same_action_streak = 0
        self.context_service = context_service or ContextService(max_tool_rounds=max_tool_rounds)
        self.model_service = model_service or ModelRequestService()
        self.tool_executor = tool_executor or ToolExecutionService()

    def _exhausted(self, name: str) -> bool:
        entry = self.context.tools.entries.get(name)
        identity = entry[2] if entry else name
        return identity in getattr(self.ledger, "disabled_tools", ()) or self.tool_counts.get(name, 0) >= self.context.tools.limit(self.rt.config.settings, name)

    async def run(
        self,
        _ctx: Any = None,
        *,
        system: dict | None = None,
        node_prompt: str = "",
        tool_filter: Any = None,
        stop_on_tools: Any = None,
        stop_when_step_done: Any = None,
        max_rounds: int | None = None,
        step_budget_rounds: int | None = None,
        stop_gate: Any = None,
        max_stop_gate_retries: int = 2,
    ) -> dict:
        run, chat, rt, ledger = self.run_dict, self.chat, self.rt, self.ledger
        node_rounds = 0
        final_reply = False
        final_reply_text_only = False
        soft_land_reason = None
        soft_land_code = None
        mutated_page = False
        last_failed = False
        last_error = ""
        policy_blocked = False
        circuit_broken = False
        pending_feedback: str | None = None
        dsml_retries = 0
        gate_retries = 0
        truncation_retries = 0
        only_exhausted = False
        consecutive_circuit_broken_rounds = 0
        blocker_recovery_attempts: dict[tuple, int] = {}
        run["loopPhase"] = "executing"

        while True:
            if run.get("settled"):
                run["loopPhase"] = "finishing"
                return {"mutated_page": mutated_page, "failed": True, "error": "本轮已用完收尾机会"}
            if not self.workflow and not final_reply:
                try:
                    soft_land_reason, soft_land_code = ledger.soft_land_info(
                        total_tool_rounds=self.total_tool_rounds,
                        max_tool_rounds=self.max_tool_rounds,
                    )
                except TypeError:
                    soft_land_reason, soft_land_code = ledger.soft_land_info()
                final_reply = bool(soft_land_reason)
            if final_reply:
                run["loopPhase"] = "finishing"
                reason_code = soft_land_code or (
                    "budget_rounds" if self.total_tool_rounds >= self.max_tool_rounds
                    else "tools_exhausted" if only_exhausted
                    else "node_rounds"
                )
                run["settleReasonCode"] = reason_code
                run["settleReason"] = soft_land_reason or (
                    "工具执行轮数已达到上限" if reason_code == "budget_rounds"
                    else "当前可用工具已达调用上限或停用" if reason_code == "tools_exhausted"
                    else "本轮已达到收敛条件"
                )
                if reason_code in {"budget_requests", "budget_time", "budget_rounds", "stagnation_blocked"}:
                    run["stopReason"] = "budget_soft_land"
                await rt.checkpoint()

            step_ctx = await self.context_service.prepare_step(
                context=self.context,
                rt=rt,
                run=run,
                chat=chat,
                ledger=ledger,
                summary_model=self.summary_model,
                media=self.media,
                system=system or self.system,
                workflow=self.workflow,
                final_reply=final_reply,
                soft_land_reason=soft_land_reason,
                soft_land_code=soft_land_code if final_reply else None,
                total_tool_rounds=self.total_tool_rounds,
                tool_counts=self.tool_counts,
                node_prompt=node_prompt,
                tool_filter=tool_filter,
                pending_feedback=pending_feedback,
                final_reply_text_only=final_reply_text_only,
            )
            pending_feedback = step_ctx.pending_feedback
            if step_ctx.reset_streak:
                self.last_action_sig, self.same_action_streak = None, 0

            try:
                model_res = await self.model_service.request(
                    context=self.context,
                    rt=rt,
                    run=run,
                    chat=chat,
                    ledger=ledger,
                    model_messages=step_ctx.model_messages,
                    tools=step_ctx.tools,
                    workflow=self.workflow,
                    final_reply=final_reply,
                    history_message_count=step_ctx.history_message_count,
                    node_rounds=node_rounds,
                    last_failed=last_failed,
                    has_repeat_warning=step_ctx.has_repeat_warning,
                    needs_replan=bool(getattr(ledger, "no_progress_streak", 0) >= 3),
                )
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code == "MODEL_CONTRACT_CHANGED":
                    ledger.reset_token_anchor()
                    continue
                if code == "MODEL_OUTPUT_TRUNCATED" and not self.workflow:
                    max_requests = ledger.limits["maxModelRequests"]
                    can_retry_trunc = not max_requests or run["metrics"]["modelRequests"] < max_requests
                    limit_retries = 1 if final_reply else 2
                    if truncation_retries < limit_retries and can_retry_trunc:
                        truncation_retries += 1
                        if final_reply:
                            pending_feedback = (
                                "[执行反馈] 上一次最终总结因达到单次模型输出长度上限而被截断。"
                                "请精简篇幅，以清晰的结构化要点直接输出核心结论与已交付产物索引，避免冗长重复。"
                            )
                        else:
                            pending_feedback = (
                                "[执行反馈] 上一次回复因达到单次模型输出长度上限而被截断。"
                                "请拆分为更小的增量步骤分步执行；若需写入长文本、HTML 或长脚本，请使用 artifact_write(append=True) 分段写入并通过 workspace_exec(entryScript=...) 执行。"
                            )
                        continue
                raise
            truncation_retries = 0
            response = model_res.response
            stripped_dsml = model_res.stripped_dsml

            if not response.get("tool_calls"):
                if getattr(rt, "user_handoff_requested", False):
                    continue
                max_requests = ledger.limits["maxModelRequests"]
                can_retry_reply = not max_requests or run["metrics"]["modelRequests"] < max_requests
                if (
                    final_reply
                    and not step_ctx.tools
                    and can_retry_reply
                    and stripped_dsml
                    and len(str(response.get("content") or "").strip()) < 80
                    and dsml_retries < 1
                ):
                    final_reply_text_only = True
                    dsml_retries += 1
                    pending_feedback = (
                        "[执行反馈] 当前收尾阶段已禁止任何工具调用，且上一次回复未包含完整正文总结。"
                        "请勿输出任何工具调用，直接以纯文本输出完整总结与未完成项说明。"
                    )
                    continue
                if final_reply:
                    run["settled"] = True
                if final_reply and browser_block_reason(run):
                    return {"mutated_page": mutated_page, "failed": True, "error": browser_block_reason(run)}
                if not self.workflow and not final_reply and step_ctx.tools:
                    if stripped_dsml:
                        if dsml_retries < 2:
                            dsml_retries += 1
                            pending_feedback = (
                                "[执行反馈] 检测到输出了无法解析为结构化工具调用的文本标记，未执行任何操作。"
                                "请使用标准 function calling（tool_calls）调用工具继续执行。"
                            )
                            continue
                        last_failed = True
                        last_error = "模型连续输出无法解析的文本工具调用标记且未触发结构化工具调用"
                        return {"mutated_page": mutated_page, "failed": True, "circuit_broken": circuit_broken, "error": last_error, "stop_reason": "malformed_tool_leak"}
                    delivery = deliverables.summary(run)
                    missing_files = delivery["missing"] if delivery and run.get("graphNode") == "craft_node" else []
                    if run.get("browserBlock") or missing_files or callable(stop_gate):
                        nudge_reason = browser_block_reason(run)
                        if not nudge_reason and missing_files:
                            nudge_reason = "仍缺少已登记的交付项：" + "、".join(missing_files)
                        allow_stop = False
                        if not nudge_reason and callable(stop_gate):
                            allow_stop, nudge_reason = stop_gate(run, response)
                        if allow_stop and run.pop("_autoClosedFinalTodo", False):
                            await rt.checkpoint()
                        if not allow_stop:
                            if gate_retries < max_stop_gate_retries:
                                gate_retries += 1
                                pending_feedback = (
                                    f"[执行反馈] 尚不能结束当前阶段：{nudge_reason or '未满足退出条件'}。"
                                    "请继续调用相应工具完成或核实。"
                                )
                                continue
                            return {
                                "mutated_page": mutated_page,
                                "failed": True,
                                "circuit_broken": circuit_broken,
                                "last_tool_failed": last_failed,
                                "content": str(response.get("content") or "").strip(),
                                "error": nudge_reason or last_error,
                                "stop_reason": "gate_unmet",
                            }
                if last_failed and not final_reply and not self.workflow and step_ctx.tools and not policy_blocked and not circuit_broken:
                    if not str(response.get("content") or "").strip():
                        if gate_retries < max_stop_gate_retries:
                            gate_retries += 1
                            pending_feedback = f"[执行反馈] 上一步操作失败（{last_error or '工具调用失败'}），且未给出有效说明。请继续使用工具排查或向用户说明阻塞原因。"
                            continue
                        return {"mutated_page": mutated_page, "failed": True, "error": last_error}
                return {"mutated_page": mutated_page, "failed": policy_blocked or (last_failed and not str(response.get("content") or "").strip()), "circuit_broken": circuit_broken, "error": last_error}

            self.total_tool_rounds += 1
            node_rounds += 1
            all_called_exhausted = all(self._exhausted(call["function"]["name"]) for call in response["tool_calls"])
            has_other_available = any(
                not self._exhausted(d["function"]["name"])
                for d in step_ctx.tools
                if d["function"]["name"] not in {"todo_update", "task_state_update", "tool_search"}
            )
            only_exhausted = all_called_exhausted and not has_other_available

            batch_res = await self.tool_executor.execute_batch(
                context=self.context,
                rt=rt,
                run=run,
                chat=chat,
                ledger=ledger,
                media=self.media,
                browser_state=self.browser_state,
                tool_calls=response["tool_calls"],
                tools=step_ctx.tools,
                model_messages=step_ctx.model_messages,
                budget=step_ctx.budget,
                tool_counts=self.tool_counts,
                total_tool_rounds=self.total_tool_rounds,
                stop_on_tools=stop_on_tools,
                last_known_url=self.last_known_url,
                last_action_sig=self.last_action_sig,
                same_action_streak=self.same_action_streak,
            )
            mutated_page = mutated_page or batch_res.mutated_page
            last_failed = batch_res.last_failed
            last_error = batch_res.last_error
            policy_blocked = batch_res.policy_blocked
            circuit_broken = batch_res.circuit_broken
            self.last_known_url = batch_res.last_known_url
            self.last_action_sig = batch_res.last_action_sig
            self.same_action_streak = batch_res.same_action_streak

            if final_reply:
                max_requests = ledger.limits["maxModelRequests"]
                can_retry_reply = not max_requests or run["metrics"]["modelRequests"] < max_requests
                if policy_blocked and dsml_retries < 1 and can_retry_reply:
                    final_reply_text_only = True
                    dsml_retries += 1
                    pending_feedback = (
                        "[执行反馈] 当前收尾阶段已禁止任何工具调用。"
                        "请勿调用任何工具，直接以纯文本输出基于已有结果的完整总结与未完成项说明。"
                    )
                    continue
                run["settled"] = True
                return {"mutated_page": mutated_page, "failed": last_failed, "error": last_error}
            if batch_res.stop_tool_hit:
                return {"mutated_page": mutated_page, "failed": last_failed, "circuit_broken": circuit_broken, "error": last_error}
            if stop_when_step_done is not None:
                matched_step = next((s for s in (run.get("todos") or []) if s.get("id") == stop_when_step_done), None)
                if matched_step:
                    step_status = matched_step.get("status")
                    if step_status == "done" and not browser_block_reason(run):
                        return {"mutated_page": mutated_page, "failed": last_failed, "circuit_broken": circuit_broken, "error": last_error}
                    if step_status == "failed":
                        return {
                            "mutated_page": mutated_page,
                            "failed": True,
                            "circuit_broken": circuit_broken,
                            "error": str(matched_step.get("result") or last_error or "步骤已标记为失败"),
                            "step_marked_failed": True,
                        }
            if step_budget_rounds is not None and node_rounds >= step_budget_rounds:
                return {
                    "mutated_page": mutated_page,
                    "failed": True,
                    "circuit_broken": circuit_broken,
                    "step_budget_exceeded": True,
                    "error": f"单步执行已达轮数上限（{step_budget_rounds} 轮），尚未通过 todo_update 更新状态",
                }

            if batch_res.circuit_broken and not batch_res.mutated_page and (all_called_exhausted or not has_other_available):
                consecutive_circuit_broken_rounds += 1
            elif batch_res.circuit_broken and batch_res.last_failed:
                consecutive_circuit_broken_rounds += 1
            else:
                consecutive_circuit_broken_rounds = 0

            # Recompute whether any usable tool remains after this batch's outcomes (e.g. a single tool just got disabled).
            if all_called_exhausted and has_other_available:
                has_remaining_after_batch = any(
                    not self._exhausted(d["function"]["name"])
                    for d in step_ctx.tools
                    if d["function"]["name"] not in {"todo_update", "task_state_update", "tool_search"}
                )
                only_exhausted = not has_remaining_after_batch
                if not only_exhausted and not pending_feedback:
                    pending_feedback = (
                        "[执行反馈] 部分工具已达上限或已局部熔断，但当前仍有其他可用工具可以继续推进任务。"
                        "请改用其他可用工具或合法参数继续执行，切勿重复调用已停用工具。"
                    )
            try:
                soft_land_reason, soft_land_code = ledger.soft_land_info(
                    total_tool_rounds=self.total_tool_rounds,
                    max_tool_rounds=self.max_tool_rounds,
                )
            except TypeError:
                soft_land_reason, soft_land_code = ledger.soft_land_info()
            facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
            active_blockers = [b for b in (facts.get("blockers") or []) if isinstance(b, dict) and b.get("active", True)]
            blocker_exhausted = False
            if active_blockers and not self.workflow:
                blocker_sig = tuple(sorted((str(b.get("code") or ""), str(b.get("scopeKey") or "")) for b in active_blockers))
                attempts = blocker_recovery_attempts.get(blocker_sig, 0)
                if attempts == 0:
                    blocker_recovery_attempts[blocker_sig] = 1
                    run["loopPhase"] = "recovering"
                    if not pending_feedback:
                        top_b = active_blockers[0]
                        pending_feedback = (
                            f"[阻塞恢复引导] 检测到作用域阻塞（{top_b.get('code')}: {top_b.get('message')}）。"
                            "请先结合 TaskSnapshot 定位未决问题，仅执行一次适用的最小只读验证或可信恢复入口（如 uncertain_action_resolve / browser_handoff / 切换可用标签页）；"
                            "若仍无法恢复，请通过 ask_user 或直接向用户清晰说明阻塞原因。"
                        )
                elif batch_res.circuit_broken or (
                    batch_res.last_failed
                    and any(
                        str(b.get("code") or "") in str(batch_res.last_error or "")
                        or str(b.get("message") or "") in str(batch_res.last_error or "")
                        for b in active_blockers
                    )
                    and any(
                        b.get("code") in {"TAB_QUARANTINED", "TAB_RECOVERING", "TOOL_DISABLED", "TOOL_CIRCUIT_OPEN"}
                        for b in active_blockers
                    )
                ):
                    blocker_exhausted = True
                    run["loopPhase"] = "finishing"
                    soft_land_reason = soft_land_reason or f"存在未解除的运行阻塞（{active_blockers[0].get('code')}），已保留当前状态并停止重复尝试"
                    soft_land_code = soft_land_code or "blocker_unrecoverable"
            elif getattr(rt, "user_handoff_requested", False):
                run["loopPhase"] = "waiting_user"
            elif not final_reply:
                run["loopPhase"] = "executing"

            final_reply = (
                only_exhausted
                or blocker_exhausted
                or consecutive_circuit_broken_rounds >= 3
                or self.total_tool_rounds >= self.max_tool_rounds
                or (max_rounds is not None and node_rounds >= max_rounds)
                or bool(soft_land_reason)
            )
