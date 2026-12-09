"""Unified Plan-and-Execute state machine parameterized by execution mode."""

from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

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
        entry="planner_node",
        allow_mutating=True,
        require_plan_confirm=False,
        replan_policy="active",
        visual_verify=True,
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
        page_mutating_tools: set[str],
        mutating_mcp_tools: set[str],
        artifact_hook: Callable[[object], Awaitable[None]] | None = None,
    ):
        self.context = context
        self.run_react_loop = run_react_loop
        self.page_mutating_tools = page_mutating_tools
        self.mutating_mcp_tools = mutating_mcp_tools
        self.artifact_hook = artifact_hook
        self.policy = resolve_mode_policy(context.run.get("mode"))

    async def _set_node(self, node: str):
        self.context.run["graphNode"] = node
        await self.context.runtime.checkpoint()

    def _is_readonly_tool(self, name: str, original_name: str) -> bool:
        return name not in self.page_mutating_tools and original_name not in self.mutating_mcp_tools

    async def run(self):
        run = self.context.run
        run.setdefault("replanCount", 0)
        if self.policy.entry == "qa_node":
            await self._qa_node()
            await self._set_node("end")
            return

        plan_result = await self._planner_node()
        plan = run.get("plan") or {}
        if plan.get("status") != "approved":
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

            if not self.policy.visual_verify:
                break
            verify_round += 1
            passed, feedback = await self._verify_node(mutated_page=mutated_page)
            if passed or verify_round >= MAX_VERIFY_ROUNDS:
                break
            if self.policy.replan_policy == "off" or run.get("replanCount", 0) >= MAX_REPLANS:
                break
            replan_ok = await self._replanner_node(f"质量验收未通过：{feedback}")
            if not replan_ok:
                break

        await self._finalize_node()
        await self._set_node("end")

    async def _qa_node(self):
        await self._set_node("qa_node")
        await self.run_react_loop(
            self.context,
            node_prompt="\n[当前节点：Ask 只读问答] 仅可使用只读工具获取信息并直接回答用户问题，禁止修改网页或本地文件。",
            tool_filter=lambda name, orig: self._is_readonly_tool(name, orig) and name not in ("plan_submit", "todo_update"),
        )

    async def _planner_node(self) -> dict:
        await self._set_node("planner_node")
        if self.policy.require_plan_confirm:
            prompt = "\n[当前节点：Plan 规划阶段] 请先使用只读工具了解现状，然后调用 plan_submit 提交清晰的执行计划（summary 与 steps）等待用户确认。"
            tool_filter = lambda name, orig: self._is_readonly_tool(name, orig) and name != "todo_update"
        else:
            prompt = "\n[当前节点：Craft 规划/直通阶段] 请先使用只读工具了解现状；对于需要多步骤执行的任务，必须先调用 plan_submit 提交结构化步骤以自动批准并进入分步执行与验收；仅在简单单轮问答时可直接回答结束。"
            tool_filter = lambda name, orig: self._is_readonly_tool(name, orig) and name != "todo_update"

        return await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=tool_filter,
            stop_on_tools={"plan_submit"},
        )

    async def _executor_node(self) -> dict:
        await self._set_node("executor_node")
        run = self.context.run
        todos = run.get("todos") or []
        mutated_page = False

        for idx, step in enumerate(todos):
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
                    f"请专注完成此步骤，完成后调用 todo_update 将该步骤标记为 done 并给出简短结果；"
                    f"若遇到阻塞无法继续，请明确说明失败原因。"
                )
                if attempts > 1:
                    step_prompt += f"（第 {attempts} 次局部重试，上次原因：{last_error}）"
                try:
                    outcome = await self.run_react_loop(
                        self.context,
                        node_prompt=step_prompt,
                        tool_filter=lambda name, orig: name != "plan_submit",
                        stop_when_step_done=step.get("id"),
                    )
                    mutated_page = mutated_page or bool(outcome.get("mutated_page"))
                    if outcome.get("circuit_broken") or outcome.get("failed"):
                        last_error = outcome.get("error") or "工具连续失败或触发局部熔断"
                        continue
                    succeeded = True
                    break
                except AppError as err:
                    if err.code in ("CONTEXT_LIMIT", "BUDGET_EXCEEDED"):
                        raise
                    last_error = str(err)

            if succeeded:
                if step.get("status") == "in_progress":
                    step["status"] = "done"
                await self.context.runtime.checkpoint()
                continue

            step["status"] = "failed"
            await self.context.runtime.checkpoint()
            if self.policy.replan_policy != "off" and run.get("replanCount", 0) < MAX_REPLANS:
                return {"mutated_page": mutated_page, "needs_replan": True, "error": last_error}
            return {"mutated_page": mutated_page, "needs_replan": False, "error": last_error}

        return {"mutated_page": mutated_page, "needs_replan": False}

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
        run["plan"]["status"] = "replanning"
        await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=lambda name, orig: self._is_readonly_tool(name, orig) and name != "todo_update",
            stop_on_tools={"plan_submit"},
        )
        return (run.get("plan") or {}).get("status") == "approved"

    async def _verify_node(self, *, mutated_page: bool = True) -> tuple[bool, str]:
        await self._set_node("verify_node")
        if mutated_page:
            prompt = (
                "\n[当前节点：Visual Verify 视觉与页面验收] 你刚刚修改了网页状态。"
                "请调用 browser_screenshot 或 browser_read / browser_eval 核对核心目标是否生效且无异常。"
                "若已达标请以“验收通过”开头简短说明；若存在错位、报错或未完成项，请以“验收未通过：”开头列出具体问题。"
            )
            allowed = ("browser_screenshot", "browser_read", "browser_eval")
        else:
            prompt = (
                "\n[当前节点：Verify 完整性验收] 请对照用户原始需求核对已收集的信息、数据覆盖度与执行结论，确认无明显遗漏或未处理的错误。"
                "若已达标请以“验收通过”开头简短说明；若仍缺少关键数据或核心步骤，请以“验收未通过：”开头列出具体缺失项。"
            )
            allowed = ("browser_read", "task_state_read")
        await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=lambda name, _orig: name in allowed,
            max_rounds=2,
        )
        messages = self.context.chat.get("messages") or []
        last_text = ""
        for msg in reversed(messages):
            if msg.get("role") == "assistant" and isinstance(msg.get("content"), str) and msg["content"].strip():
                last_text = msg["content"].strip()
                break
        if "验收未通过" in last_text and not last_text.startswith("验收通过"):
            return False, last_text
        return True, last_text

    async def _finalize_node(self):
        await self._set_node("finalize_node")
        messages = self.context.chat.get("messages") or []
        last = messages[-1] if messages else {}
        if not (last.get("role") == "assistant" and last.get("content") and not last.get("tool_calls")):
            await self.run_react_loop(
                self.context,
                node_prompt="\n[当前节点：Finalize 总结收尾] 请根据以上执行结果向用户输出清晰的最终总结。",
                tool_filter=lambda _name, _orig: False,
                max_rounds=1,
            )
        if self.policy.artifact_landing and callable(self.artifact_hook):
            await self.artifact_hook(self.context)
