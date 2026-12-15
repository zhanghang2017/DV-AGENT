"""Unified Plan-and-Execute state machine parameterized by execution mode."""

from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from . import deliverables
from .errors import AppError

ExecutionMode = Literal["ask", "plan", "craft"]
ReplanPolicy = Literal["off", "on_error", "active"]

MAX_REPLANS = 3
MAX_VERIFY_ROUNDS = 2


@dataclass(frozen=True)
class ModePolicy:
    mode: ExecutionMode
    entry: str
    allow_mutating: bool
    require_plan_confirm: bool
    replan_policy: ReplanPolicy
    visual_verify: bool
    max_step_retries: int
    artifact_landing: bool = False


MODE_POLICIES: dict[str, ModePolicy] = {
    "ask": ModePolicy(
        mode="ask",
        entry="qa_node",
        allow_mutating=False,
        require_plan_confirm=False,
        replan_policy="off",
        visual_verify=False,
        max_step_retries=0,
        artifact_landing=False,
    ),
    "plan": ModePolicy(
        mode="plan",
        entry="planner_node",
        allow_mutating=True,
        require_plan_confirm=True,
        replan_policy="on_error",
        visual_verify=False,
        max_step_retries=1,
        artifact_landing=False,
    ),
    "craft": ModePolicy(
        mode="craft",
        entry="craft_node",
        allow_mutating=True,
        require_plan_confirm=False,
        replan_policy="active",
        visual_verify=False,
        max_step_retries=3,
        artifact_landing=True,
    ),
}


def resolve_mode_policy(mode: str | None) -> ModePolicy:
    return MODE_POLICIES.get(mode or "craft", MODE_POLICIES["craft"])


class PlanExecuteStateMachine:
    """Single Plan-and-Execute state machine driven by ModePolicy."""

    def __init__(
        self,
        context,
        run_react_loop: Callable[..., Awaitable[dict]],
        *,
        artifact_hook: Callable[[object], Awaitable[None]] | None = None,
    ):
        self.context = context
        self.run_react_loop = run_react_loop
        self.artifact_hook = artifact_hook
        self.policy = resolve_mode_policy(context.run.get("mode"))

    async def _set_node(self, node: str):
        self.context.run["graphNode"] = node
        await self.context.runtime.checkpoint()

    @staticmethod
    def _is_budget_soft_land(run: dict) -> bool:
        if run.get("stopReason") == "budget_soft_land":
            return True
        if run.get("settleReasonCode") in {"budget_requests", "budget_time", "budget_rounds", "tool_streak"}:
            return True
        reason = str(run.get("settleReason") or "")
        return ("配额" in reason) or ("时间" in reason) or ("执行轮数" in reason)

    @staticmethod
    def _has_incomplete_visual_state(run: dict) -> bool:
        vs = run.get("visualState")
        if not isinstance(vs, dict):
            return False
        impl_rev = vs.get("implRevision", 0)
        if vs.get("fullPageVerifiedRevision") == impl_rev and impl_rev > 0:
            return False
        zones = vs.get("verifiedZones")
        return bool(vs.get("active") or (isinstance(zones, dict) and len(zones) > 0))

    async def _reconcile_settled_todos(self, todos_list: list[dict]) -> bool:
        """Reconcile remaining in_progress/pending todos when a run gracefully soft-lands."""
        unfinished = [t for t in todos_list if t.get("status") != "done"]
        if not unfinished:
            return True
        budget_hit = self._is_budget_soft_land(self.context.run)
        if budget_hit:
            for todo in unfinished:
                if todo.get("status") == "in_progress" and not str(todo.get("result") or "").strip():
                    todo["result"] = "已达到安全运行预算，阶段结束，尚未完成，可继续"
            await self.context.runtime.checkpoint()
            return False
        for todo in unfinished:
            if todo.get("status") == "in_progress":
                todo["status"] = "done"
                if not str(todo.get("result") or "").strip():
                    todo["result"] = "正式交付产物已生成，已自动收敛并输出当前结论"
            elif todo.get("status") == "pending":
                todo["status"] = "skipped"
                if not str(todo.get("result") or "").strip():
                    todo["result"] = "已提前收敛并输出当前结论"
        await self.context.runtime.checkpoint()
        return True
    def _is_readonly_tool(self, name: str, original_name: str) -> bool:
        return self.context.tools.classifications.get(name) in {"readonly", "control"}

    def _is_non_mutating_tool(self, name: str, original_name: str) -> bool:
        return self.context.tools.classifications.get(name) in {"readonly", "navigation", "control"}

    async def run(self):
        run = self.context.run
        run.setdefault("replanCount", 0)
        run["executionOutcome"] = "incomplete"
        run["outcomeReason"] = "任务尚未完成"
        if self.policy.entry == "qa_node":
            result = await self._qa_node()
            if not result.get("failed") and self._has_answer():
                run["executionOutcome"] = "completed"
                run.pop("outcomeReason", None)
            await self._sync_artifacts()
            await self._set_node("end")
            return

        if self.policy.entry == "craft_node":
            craft_result = await self._craft_node()
            plan = run.get("plan") or {}
            if plan.get("status") != "approved":
                mutated_page = bool(craft_result.get("mutated_page"))
                deliverable_missing = bool(run.get("deliverables")) and bool(deliverables.summary(run).get("missing"))
                todos_list = run.get("todos") or []
                has_failed_todo = any(t.get("status") == "failed" for t in todos_list)
                unfinished_todos = [t for t in todos_list if t.get("status") != "done"]
                if (
                    not craft_result.get("failed")
                    and self._has_answer()
                    and not has_failed_todo
                    and not deliverable_missing
                    and (
                        (
                            not run.get("settled")
                            and bool(run.get("artifacts") or run.get("deliveryReceipts"))
                            and any(t.get("status") == "done" for t in todos_list)
                            and len(unfinished_todos) == 1
                            and unfinished_todos[0].get("status") == "in_progress"
                            and not self._is_budget_soft_land(run)
                        )
                        or (bool(run.get("settled")) and bool(unfinished_todos))
                    )
                ):
                    if run.get("settled"):
                        await self._reconcile_settled_todos(todos_list)
                    else:
                        unfinished_todos[0]["status"] = "done"
                        await self.context.runtime.checkpoint()
                budget_incomplete = self._is_budget_soft_land(run) and (
                    self._has_unfinished_todos() or self._has_incomplete_visual_state(run)
                )
                if mutated_page and self.policy.visual_verify and not craft_result.get("failed") and not budget_incomplete:
                    passed, feedback = await self._verify_node(mutated_page=True)
                    if passed:
                        run["executionOutcome"] = "completed"
                        run.pop("outcomeReason", None)
                    else:
                        run["outcomeReason"] = feedback or "未获得明确验收结果"
                    await self._finalize_node()
                elif not craft_result.get("failed") and (self._has_answer() or run.get("deliveryReceipts")) and not self._has_unfinished_todos() and not budget_incomplete:
                    run["executionOutcome"] = "completed"
                    run.pop("outcomeReason", None)
                    await self._sync_artifacts()
                else:
                    if budget_incomplete:
                        run["outcomeReason"] = run.get("settleReason") or "阶段结束，尚未完成，可继续"
                    elif craft_result.get("failed"):
                        run["outcomeReason"] = craft_result.get("error") or (
                            "存在未完成或失败的任务步骤，任务未全部完成" if self._has_unfinished_todos() else "任务尚未完成"
                        )
                    elif self._has_unfinished_todos():
                        run["outcomeReason"] = "存在未完成或失败的任务步骤，任务未全部完成"
                    else:
                        run["outcomeReason"] = "任务尚未完成"
                    await self._sync_artifacts()
                await self._set_node("end")
                return
            plan_result = craft_result
        else:
            plan_result = await self._planner_node()
            plan = run.get("plan") or {}
            if plan.get("status") != "approved":
                tool_calls = int((run.get("metrics") or {}).get("toolCalls") or 0)
                if not plan and not plan_result.get("failed") and self._has_answer() and tool_calls == 0:
                    run["executionOutcome"] = "completed"
                    run.pop("outcomeReason", None)
                else:
                    run["outcomeReason"] = "执行计划未获批准或未有效提交"
                await self._sync_artifacts()
                await self._set_node("end")
                return

        mutated_page = bool(plan_result.get("mutated_page"))
        verify_round = 0
        while True:
            while True:
                exec_outcome = await self._executor_node()
                mutated_page = mutated_page or bool(exec_outcome.get("mutated_page"))
                if not exec_outcome.get("needs_replan"):
                    break
                if self.policy.replan_policy == "off" or run.get("replanCount", 0) >= MAX_REPLANS:
                    break
                replan_ok = await self._replanner_node(exec_outcome.get("error") or "步骤执行受阻")
                if not replan_ok:
                    break

            if not exec_outcome.get("completed"):
                todos_list = run.get("todos") or []
                has_failed_todo = any(t.get("status") == "failed" for t in todos_list)
                deliverable_missing = bool(run.get("deliverables")) and bool(deliverables.summary(run).get("missing"))
                if run.get("settled") and self._has_answer() and not has_failed_todo and not deliverable_missing:
                    reconciled = await self._reconcile_settled_todos(todos_list)
                    if reconciled and not (self._is_budget_soft_land(run) and self._has_incomplete_visual_state(run)):
                        run["executionOutcome"] = "completed"
                        run.pop("outcomeReason", None)
                        break
                    run["outcomeReason"] = run.get("settleReason") or "阶段结束，尚未完成，可继续"
                    break
                run["outcomeReason"] = exec_outcome.get("error") or "仍有未完成步骤"
                break
            if not self.policy.visual_verify:
                run["executionOutcome"] = "completed"
                run.pop("outcomeReason", None)
                break
            verify_round += 1
            passed, feedback = await self._verify_node(mutated_page=mutated_page)
            if passed:
                run["executionOutcome"] = "completed"
                run.pop("outcomeReason", None)
                break
            run["outcomeReason"] = feedback or "未获得明确验收结果"
            if verify_round >= MAX_VERIFY_ROUNDS:
                break
            if self.policy.replan_policy == "off" or run.get("replanCount", 0) >= MAX_REPLANS:
                break
            replan_ok = await self._replanner_node(f"质量验收未通过：{feedback}")
            if not replan_ok:
                break

        await self._finalize_node()
        await self._set_node("end")

    def _has_answer(self):
        messages = self.context.chat.get("messages") or []
        return bool(messages and messages[-1].get("role") == "assistant" and str(messages[-1].get("content") or "").strip())

    def _has_unfinished_todos(self) -> bool:
        todos = self.context.run.get("todos") or []
        return any(t.get("status") in ("pending", "in_progress", "failed") for t in todos)

    @staticmethod
    def _plan_completion_gate(run: dict, response: dict) -> tuple[bool, str | None]:
        """Ensure Plan mode submits a structured plan instead of skipping confirmation."""
        if run.get("plan") or run.get("settled"):
            return True, None
        tool_calls = int((run.get("metrics") or {}).get("toolCalls") or 0)
        content = str((response or {}).get("content") or "").strip()
        if tool_calls == 0 and len(content) <= 240:
            return True, None
        return (
            False,
            "当前处于 Plan 模式，禁止跳过计划确认直接输出最终分析或纯文本计划。"
            "请立即调用 plan_submit 提交结构化执行计划（summary 与 steps）等待用户确认。",
        )

    @staticmethod
    def _craft_completion_gate(run: dict, response: dict) -> tuple[bool, str | None]:
        ok, reason = PlanExecuteStateMachine._todo_completion_gate(run, response)
        if not ok:
            return False, reason
        pending_nav = run.get("pendingNavigationTarget")
        if isinstance(pending_nav, dict) and pending_nav.get("requestedUrl"):
            return (
                False,
                f"此前请求访问 {pending_nav.get('requestedUrl')}，但页面偏离并停留在 {pending_nav.get('landedUrl')}，尚未到达目标页面也未完成用户接管。"
                "如需用户登录、扫码或验证，请立即调用 browser_handoff 挂起等待用户接管（切勿仅输出文字说明）；"
                "若确认无需继续访问原目标，请先调用 todo_update 或相应工具明确收尾后再结束。",
            )
        return True, None

    @staticmethod
    def _todo_completion_gate(run: dict, response: dict) -> tuple[bool, str | None]:
        todos = run.get("todos") or []
        incomplete = [t for t in todos if t.get("status") in ("pending", "in_progress")]
        if not incomplete:
            return True, None
        has_failed = any(t.get("status") == "failed" for t in todos)
        deliverable_missing = bool(run.get("deliverables")) and bool(deliverables.summary(run).get("missing"))
        if (
            not has_failed
            and not deliverable_missing
            and bool(run.get("artifacts") or run.get("deliveryReceipts"))
            and any(t.get("status") == "done" for t in todos)
            and len(incomplete) == 1
            and incomplete[0].get("status") == "in_progress"
            and str((response or {}).get("content") or "").strip()
        ):
            return True, None
        titles = "、".join(str(t.get("title") or t.get("id") or "") for t in incomplete[:4])
        suffix = f" 等 {len(incomplete)} 项" if len(incomplete) > 4 else ""
        return (
            False,
            f"仍有未完成的任务步骤（{titles}{suffix}）。请继续调用工具完成剩余步骤并更新 todo_update；"
            "若确认存在阻塞无法继续，请调用 todo_update 将阻塞步骤标记为 failed 后再向用户说明原因。",
        )

    async def _qa_node(self):
        await self._set_node("qa_node")
        return await self.run_react_loop(
            self.context,
            node_prompt="\n[当前节点：Ask 只读问答] 仅可使用只读与浏览检索工具获取信息并直接回答用户问题，禁止修改网页或本地文件。",
            tool_filter=lambda name, orig: self._is_non_mutating_tool(name, orig) and name not in ("plan_submit", "todo_update", "verification_submit"),
        )

    async def _craft_node(self) -> dict:
        await self._set_node("craft_node")
        prompt = (
            "\n[当前节点：Craft 自主执行] 你可以直接使用当前开放的工具自主完成任务。"
            "若对网页或工作区进行了实际修改，请在当前回合自行调用只读/截图工具核实结果后再回答。"
        )
        return await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=lambda name, orig: name != "verification_submit",
            stop_on_tools={"plan_submit"},
            stop_gate=self._craft_completion_gate,
        )

    def _planning_tool_allowed(self, name: str, original_name: str) -> bool:
        return self._is_non_mutating_tool(name, original_name) and name not in ("todo_update", "verification_submit")

    async def _planner_node(self) -> dict:
        await self._set_node("planner_node")
        run = self.context.run
        max_revisions = 5
        result = {}
        for rev in range(max_revisions + 1):
            plan = run.get("plan") or {}
            feedback = str(plan.get("feedback") or "").strip() if plan.get("status") == "rejected" else ""
            if rev == 0:
                prompt = "\n[当前节点：Plan 规划阶段] 请先使用只读与浏览检索工具了解现状，然后调用 plan_submit 提交清晰的执行计划（summary 与 steps）等待用户确认。"
            else:
                prompt = (
                    f"\n[当前节点：Plan 修订阶段（第 {rev} 次）] 用户对上一版执行计划提出了修改意见：{feedback}。"
                    "请据此调整执行计划（steps 与 deliverables，若用户要求直接对话输出则移除文件交付要求）后重新调用 plan_submit 提交确认。"
                )
            result = await self.run_react_loop(
                self.context,
                node_prompt=prompt,
                tool_filter=self._planning_tool_allowed,
                stop_on_tools={"plan_submit"},
                stop_gate=self._plan_completion_gate,
                max_rounds=6,
            )
            plan = run.get("plan") or {}
            if plan.get("status") != "rejected" or not str(plan.get("feedback") or "").strip() or run.get("settled"):
                break
        return result

    async def _executor_node(self) -> dict:
        await self._set_node("executor_node")
        run = self.context.run
        todos = run.get("todos") or []
        mutated_page = False

        for idx, original_step in enumerate(todos):
            step = next((t for t in run.get("todos", []) if t["id"] == original_step["id"]), None)
            if step is None:
                return {"completed": False, "error": "计划步骤已丢失"}
            if step.get("status") == "done":
                continue
            step["status"] = "in_progress"
            await self.context.runtime.checkpoint()

            attempts = 0
            last_error = ""
            succeeded = False
            while attempts <= self.policy.max_step_retries:
                attempts += 1
                step_prompt = (
                    f"\n[当前节点：Executor 执行步骤 {idx + 1}/{len(todos)}] "
                    f"当前目标：{step.get('title', '')}。"
                    f"请专注完成此步骤，若修改了页面或工作区请自行核实结果后再调用 todo_update 将该步骤标记为 done，提供 result 与 references 工具证据；"
                    f"若遇到阻塞无法继续，请明确说明失败原因。"
                )
                if attempts > 1:
                    step_prompt += f"（第 {attempts} 次局部重试，上次原因：{last_error}）"
                try:
                    outcome = await self.run_react_loop(
                        self.context,
                        node_prompt=step_prompt,
                        tool_filter=lambda name, orig: name not in ("plan_submit", "verification_submit"),
                        stop_when_step_done=step.get("id"),
                    )
                    mutated_page = mutated_page or bool(outcome.get("mutated_page"))
                    if outcome.get("circuit_broken") or outcome.get("failed"):
                        last_error = outcome.get("error") or "工具连续失败或触发局部熔断"
                        continue
                    step = next((t for t in run.get("todos", []) if t["id"] == original_step["id"]), None)
                    if step and step.get("status") == "done" and not run.get("browserBlock"):
                        succeeded = True
                        break
                    last_error = "执行已结束，但当前步骤没有通过 todo_update 明确完成"
                except AppError as err:
                    if err.code in ("CONTEXT_LIMIT", "BUDGET_EXCEEDED"):
                        raise
                    last_error = str(err)

            if succeeded:
                await self.context.runtime.checkpoint()
                continue

            step = next((t for t in run.get("todos", []) if t["id"] == original_step["id"]), original_step)
            step["status"] = "failed"
            await self.context.runtime.checkpoint()
            if run.get("settled"):
                return {"mutated_page": mutated_page, "needs_replan": False, "error": last_error}
            if self.policy.replan_policy != "off" and run.get("replanCount", 0) < MAX_REPLANS:
                return {"mutated_page": mutated_page, "needs_replan": True, "error": last_error}
            return {"mutated_page": mutated_page, "needs_replan": False, "error": last_error}

        return {"mutated_page": mutated_page, "needs_replan": False, "completed": bool(run.get("todos")) and all(t.get("status") == "done" for t in run["todos"])}

    async def _replanner_node(self, reason: str) -> bool:
        run = self.context.run
        run["replanCount"] = int(run.get("replanCount") or 0) + 1
        await self._set_node("replanner_node")
        prompt = (
            f"\n[当前节点：Replanner 重规划（第 {run['replanCount']}/{MAX_REPLANS} 次）] "
            f"上一步骤执行受阻：{reason}。"
            f"请结合当前进展与页面/工作区状态，调用 plan_submit 提交调整后的剩余执行步骤；"
            f"若确认无法继续，请直接向用户说明阻塞原因。"
        )
        if isinstance(run.get("plan"), dict):
            run["plan"]["status"] = "replanning"
        await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=self._planning_tool_allowed,
            stop_on_tools={"plan_submit"},
        )
        return (run.get("plan") or {}).get("status") == "approved"

    async def _verify_node(self, *, mutated_page: bool = True) -> tuple[bool, str]:
        await self._set_node("verify_node")
        run = self.context.run
        run.pop("verification", None)
        prompt = (
            "\n[当前节点：Visual Verify / Verify 验收] 对照用户目标和当前执行结果，"
            "使用只读工具核实关键结果，然后调用 verification_submit 提交 passed、summary、references。"
            "references 必须使用本轮已成功的工具调用 ID；仅操作调用成功不足以证明业务目标成功。"
            "没有证据、存在遗漏或结果不明时 passed=false。不要使用 browser_eval。"
        )
        await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=lambda name, orig: name == "verification_submit" or (self._is_readonly_tool(name, orig) and self.context.tools.classifications.get(name) == "readonly" and name != "parallel_tasks"),
            stop_on_tools={"verification_submit"},
            max_rounds=4,
        )
        verdict = run.get("verification") or {}
        return verdict.get("passed") is True, verdict.get("summary") or "未提交有效的结构化验收结果"

    async def _sync_artifacts(self):
        if self.policy.artifact_landing and callable(self.artifact_hook):
            await self.artifact_hook(self.context)

    async def _finalize_node(self):
        run = self.context.run
        if (run.get("executionOutcome") == "completed" or run.get("settled")) and self._has_answer():
            await self._sync_artifacts()
            return
        await self._set_node("finalize_node")
        await self.run_react_loop(
            self.context,
            node_prompt="\n[当前节点：Finalize 总结收尾] 请向用户说明实际完成情况。状态："
            + str(self.context.run.get("executionOutcome")) + "；原因："
            + str(self.context.run.get("outcomeReason") or "已满足完成条件")
            + "。未完成时必须明确说明，不能宣称成功。禁止调用任何工具，也不要输出任何工具调用标签（如 DSML/XML），直接用自然语言说明结果。",
            tool_filter=lambda _name, _orig: False,
            max_rounds=1,
        )
        await self._sync_artifacts()
