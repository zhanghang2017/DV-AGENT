"""Unified Plan-and-Execute state machine parameterized by execution mode."""

from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from . import deliverables
from .browser_state import browser_block_reason
from .errors import AppError

ExecutionMode = Literal["ask", "plan", "craft"]
ReplanPolicy = Literal["off", "on_error", "active"]

MAX_REPLANS = 3
MAX_VERIFY_ROUNDS = 2
DEFAULT_STEP_BUDGET_ROUNDS = 15


def sync_task_state_from_todos(run: dict) -> None:
    """Synchronize run['taskState'] progress fields from run['todos'] when taskState exists."""
    task_state = run.get("taskState")
    todos = run.get("todos")
    if not isinstance(task_state, dict) or not isinstance(todos, list) or not todos:
        return
    task_state["completed"] = [
        str(t.get("title") or "").strip()
        for t in todos
        if isinstance(t, dict) and t.get("status") == "done" and str(t.get("title") or "").strip()
    ]
    task_state["pending"] = [
        str(t.get("title") or "").strip()
        for t in todos
        if isinstance(t, dict) and t.get("status") == "pending" and str(t.get("title") or "").strip()
    ]
    task_state["currentStep"] = next(
        (
            str(t.get("title") or "").strip()
            for t in todos
            if isinstance(t, dict) and t.get("status") == "in_progress" and str(t.get("title") or "").strip()
        ),
        "",
    )


@dataclass(frozen=True)
class ModePolicy:
    mode: ExecutionMode
    entry: str
    allow_mutating: bool
    require_plan_confirm: bool
    replan_policy: ReplanPolicy
    max_step_retries: int
    visual_verify: bool = False  # Compatibility for explicitly configured mode policies.


MODE_POLICIES: dict[str, ModePolicy] = {
    "ask": ModePolicy(
        mode="ask",
        entry="qa_node",
        allow_mutating=False,
        require_plan_confirm=False,
        replan_policy="off",
        max_step_retries=0,
    ),
    "plan": ModePolicy(
        mode="plan",
        entry="planner_node",
        allow_mutating=True,
        require_plan_confirm=True,
        replan_policy="on_error",
        max_step_retries=1,
    ),
    "craft": ModePolicy(
        mode="craft",
        entry="craft_node",
        allow_mutating=True,
        require_plan_confirm=False,
        replan_policy="active",
        max_step_retries=3,
    ),
}


def resolve_mode_policy(mode: str | None) -> ModePolicy:
    return MODE_POLICIES.get(mode or "craft", MODE_POLICIES["craft"])


def _normalize_requirement_verification(raw: object) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AppError("requirement.verification 必须为对象", "INVALID_ARGUMENT")
    method = str(raw.get("method") or "").strip()
    if method not in ("visual", "state", "artifact", "citation"):
        raise AppError("requirement.verification.method 仅支持 visual / state / artifact / citation", "INVALID_ARGUMENT")
    out: dict = {"method": method}
    target_id = raw.get("targetId")
    if isinstance(target_id, str) and target_id.strip():
        out["targetId"] = target_id.strip()
    raw_criteria = raw.get("criteria")
    if raw_criteria is not None:
        if not isinstance(raw_criteria, list) or len(raw_criteria) > 20 or not all(isinstance(c, str) and c.strip() for c in raw_criteria):
            raise AppError("requirement.verification.criteria 必须为最多 20 项的非空字符串数组", "INVALID_ARGUMENT")
        out["criteria"] = [c.strip()[:240] for c in raw_criteria]
    return out


def ensure_task_requirement(
    run: dict,
    *,
    req_id: str,
    kind: Literal["answer", "mutation", "artifact", "verification"],
    description: str,
    required: bool = True,
    resource_id: str | None = None,
    verification: dict | None = None,
    source: str = "task_state_update",
) -> dict:
    """Register or update a run-level TaskRequirement without duplicating by id or weakening required items."""
    reqs = run.setdefault("taskRequirements", [])
    if not isinstance(reqs, list):
        reqs = []
        run["taskRequirements"] = reqs
    norm_res = resource_id.strip() if isinstance(resource_id, str) and resource_id.strip() else None
    norm_ver = _normalize_requirement_verification(verification)
    if norm_ver and not norm_res and isinstance(norm_ver.get("targetId"), str):
        norm_res = norm_ver["targetId"]
    existing = next((r for r in reqs if isinstance(r, dict) and r.get("id") == req_id), None)
    if existing is not None:
        prev_kind = str(existing.get("kind") or "").strip()
        prev_res = str(existing.get("resourceId") or "").strip() or None
        prev_desc = str(existing.get("description") or "").strip()
        prev_ver = existing.get("verification") if isinstance(existing.get("verification"), dict) else None
        next_desc = (description or prev_desc).strip()
        substantively_changed = (
            (prev_kind and prev_kind != kind)
            or (norm_res is not None and prev_res is not None and norm_res != prev_res)
            or (norm_res is not None and prev_res is None)
            or (prev_desc and next_desc and next_desc != prev_desc)
            or (norm_ver is not None and prev_ver != norm_ver)
        )
        existing["kind"] = kind
        existing["description"] = next_desc
        # Required obligations cannot be downgraded to optional via simple overwrites.
        if existing.get("required") is True or required:
            existing["required"] = True
        if norm_res:
            existing["resourceId"] = norm_res
        if norm_ver is not None:
            existing["verification"] = norm_ver
        if substantively_changed:
            existing.setdefault("history", []).append({
                "source": source,
                "prevStatus": existing.get("status"),
                "prevDescription": prev_desc[:160],
            })
            if existing.get("status") == "fulfilled":
                existing["status"] = "pending"
                existing["evidenceRefs"] = []
        return existing
    entry = {
        "id": req_id,
        "kind": kind,
        "description": description,
        "required": bool(required),
        "status": "pending",
        "evidenceRefs": [],
        "source": source,
        **({"resourceId": norm_res} if norm_res else {}),
        **({"verification": norm_ver} if norm_ver is not None else {}),
    }
    reqs.append(entry)
    return entry


def fulfill_task_requirement(
    run: dict,
    kind: str,
    *,
    req_id: str | None = None,
    evidence_ref: str | None = None,
    resource_id: str | None = None,
    verification_method: str | None = None,
) -> None:
    """Mark matching TaskRequirement entries as fulfilled when kind, verification method, and target resource match."""
    reqs = run.get("taskRequirements")
    if not isinstance(reqs, list):
        return
    norm_res = resource_id.strip() if isinstance(resource_id, str) and resource_id.strip() else None
    for item in reqs:
        if not isinstance(item, dict):
            continue
        if req_id is not None and item.get("id") != req_id:
            continue
        if req_id is None and item.get("kind") != kind:
            continue
        if verification_method is not None:
            ver = item.get("verification") if isinstance(item.get("verification"), dict) else None
            if ver is not None and ver.get("method") != verification_method:
                continue
        req_res = str(item.get("resourceId") or "").strip()
        if req_id is None and req_res and (not norm_res or norm_res != req_res):
            continue
        item["status"] = "fulfilled"
        item.pop("evidenceStale", None)
        if evidence_ref:
            refs = item.setdefault("evidenceRefs", [])
            if isinstance(refs, list) and evidence_ref not in refs:
                refs.append(evidence_ref)


def reopen_task_requirement(
    run: dict,
    kind: str,
    *,
    req_id: str | None = None,
    resource_id: str | None = None,
    verification_method: str | None = None,
    mark_stale: bool = False,
) -> int:
    """Revert matching fulfilled TaskRequirement entries back to pending when evidence goes stale."""
    reqs = run.get("taskRequirements")
    if not isinstance(reqs, list):
        return 0
    norm_res = resource_id.strip() if isinstance(resource_id, str) and resource_id.strip() else None
    reopened = 0
    for item in reqs:
        if not isinstance(item, dict) or item.get("status") != "fulfilled":
            continue
        if req_id is not None and item.get("id") != req_id:
            continue
        if req_id is None and item.get("kind") != kind:
            continue
        if verification_method is not None:
            ver = item.get("verification") if isinstance(item.get("verification"), dict) else None
            if not ver or ver.get("method") != verification_method:
                continue
        req_res = str(item.get("resourceId") or "").strip()
        if norm_res and req_res and req_res != norm_res:
            continue
        item["status"] = "pending"
        if mark_stale:
            item["evidenceStale"] = True
        reopened += 1
    return reopened


def register_task_requirements(run: dict, raw_requirements: object, *, source: str = "task_state_update") -> list[dict]:
    """Validate and register explicit TaskRequirement items from planning or state updates."""
    if not isinstance(raw_requirements, list) or len(raw_requirements) > 30:
        raise AppError("requirements 必须为最多 30 项的数组", "INVALID_ARGUMENT")
    valid_kinds = {"answer", "mutation", "artifact", "verification"}
    registered: list[dict] = []
    for idx, item in enumerate(raw_requirements):
        if not isinstance(item, dict):
            raise AppError("每项 requirement 必须为对象", "INVALID_ARGUMENT")
        kind = str(item.get("kind") or "").strip()
        if kind not in valid_kinds:
            raise AppError("requirement.kind 仅支持 answer / mutation / artifact / verification", "INVALID_ARGUMENT")
        desc = str(item.get("description") or "").strip()
        if not desc:
            raise AppError("每项 requirement 必须提供非空 description", "INVALID_ARGUMENT")
        req_id = str(item.get("id") or f"req-{kind}-{idx + 1}").strip()
        res_id = str(item.get("resourceId") or "").strip() or None
        required = bool(item.get("required", True))
        ver = _normalize_requirement_verification(item.get("verification"))
        entry = ensure_task_requirement(
            run,
            req_id=req_id,
            kind=kind,  # type: ignore[arg-type]
            description=desc,
            required=required,
            resource_id=res_id,
            verification=ver,
            source=source,
        )
        registered.append(entry)
        if ver and ver.get("method") == "visual":
            previous = run.get("verificationPolicy") if isinstance(run.get("verificationPolicy"), dict) else {}
            targets = list(previous.get("requiredTargetIds") or [])
            tid = ver.get("targetId") or res_id
            if isinstance(tid, str) and tid.strip() and tid.strip() not in targets:
                targets.append(tid.strip())
            run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": targets}
    return registered


def get_verification_policy(run: dict) -> dict:
    """Derive verification policy solely from explicit taskRequirements, compatible visual todos, and verificationPolicy."""
    policy = run.get("verificationPolicy")
    if not isinstance(policy, dict):
        policy = {"mode": "none", "requiredTargetIds": []}
    mode = str(policy.get("mode") or "none")
    req_targets = list(policy.get("requiredTargetIds") or [])
    for req in run.get("taskRequirements") or []:
        if not isinstance(req, dict):
            continue
        ver = req.get("verification")
        if isinstance(ver, dict) and ver.get("method") == "visual":
            mode = "visual"
            tid = ver.get("targetId") or req.get("resourceId")
            if isinstance(tid, str) and tid.strip() and tid.strip() not in req_targets:
                req_targets.append(tid.strip())
    for todo in run.get("todos") or []:
        if isinstance(todo, dict) and todo.get("verification") == "visual":
            mode = "visual"
            target = todo.get("targetId")
            if target and target not in req_targets:
                req_targets.append(target)
    if req_targets:
        mode = "visual"
    return {"mode": mode, "requiredTargetIds": req_targets}


def activate_visual_verification_policy(run: dict, *, target_id: str | None = None) -> dict:
    """Upgrade task VerificationPolicy to visual mode and record required target IDs."""
    previous = run.get("verificationPolicy") or {}
    policy = {"mode": "visual", "requiredTargetIds": list(previous.get("requiredTargetIds") or [])}
    if isinstance(target_id, str) and target_id.strip() and target_id.strip() not in policy["requiredTargetIds"]:
        policy["requiredTargetIds"].append(target_id.strip())
    run["verificationPolicy"] = policy
    ensure_task_requirement(
        run,
        req_id="req-visual-verification",
        kind="verification",
        description="完成目标页面的视觉对比与验收",
        required=True,
    )
    return policy


class PlanExecuteStateMachine:
    """Single Plan-and-Execute state machine driven by ModePolicy."""

    def __init__(
        self,
        context,
        run_react_loop: Callable[..., Awaitable[dict]],
    ):
        self.context = context
        self.run_react_loop = run_react_loop
        self.policy = resolve_mode_policy(context.run.get("mode"))

    async def _set_node(self, node: str):
        run = self.context.run
        run["graphNode"] = node
        # Commit only on exit: a failed verification may still be replanned.
        decision = run.get("convergenceDecision")
        if node == "end" and isinstance(decision, dict) and not run.get("browserBlock"):
            complete = run.get("executionOutcome") == "completed"
            outcome = "complete" if complete else "partial"
            stop = "completed" if complete else (run.get("finalStopReason") or run.get("settleReasonCode") or "incomplete")
            if not complete and stop in {"completed", "evidence_sufficient", "budget_soft_land"}:
                stop = run.get("settleReasonCode") or "incomplete"
            run["stopReason"] = stop
            run["finalStopReason"] = stop
            run["convergenceOutcome"] = outcome
            decision.update(
                action="finalize_success" if complete else "finalize_partial",
                completionOutcome=outcome, reason=stop, evidenceSufficient=complete,
            )
            state = run.get("convergenceState")
            if isinstance(state, dict):
                state.update(lastDecision=dict(decision), completionOutcome=outcome,
                             evidenceSufficient=complete, convergenceReason=stop)

        await self.context.runtime.checkpoint()

    @staticmethod
    def _is_budget_soft_land(run: dict) -> bool:
        conv_dec = run.get("convergenceDecision") if isinstance(run.get("convergenceDecision"), dict) else {}
        if conv_dec.get("action") in {"finalize_partial", "finalize_success"}:
            return conv_dec["action"] == "finalize_partial"
        if run.get("convergenceOutcome") in {"partial", "complete"}:
            return run["convergenceOutcome"] == "partial"
        if (conv_dec.get("action") == "request_input" or run.get("convergenceOutcome") == "needs_input") and (
            run.get("browserBlock") or run.get("finalStopReason") == "browser_block_user_input_required"
        ):
            return True
        if run.get("stopReason") in {
            "budget_soft_land",
            "budget_requests",
            "budget_time",
            "budget_rounds",
            "loop_blocked",
            "waiting_timeout",
            "tools_exhausted",
            "blocker_unrecoverable",
            "stagnation_blocked",
            "no_info_gain_converged",
            "exploration_converged",
            "evidence_insufficient",
        }:
            return True
        if run.get("settleReasonCode") in {
            "budget_requests",
            "budget_time",
            "budget_rounds",
            "loop_blocked",
            "waiting_timeout",
            "tools_exhausted",
            "blocker_unrecoverable",
            "stagnation_blocked",
            "no_info_gain_converged",
            "exploration_converged",
            "dynamic_budget_requests",
            "dynamic_budget_time",
            "no_viable_strategy",
            "strategy_exhausted",
            "evidence_insufficient",
        }:
            return True
        reason = str(run.get("settleReason") or "")
        return ("配额" in reason) or ("时间" in reason) or ("执行轮数" in reason)

    @staticmethod
    def _has_incomplete_visual_state(run: dict) -> bool:
        for todo in run.get("todos") or []:
            if isinstance(todo, dict) and todo.get("verification") == "visual":
                if todo.get("status") != "done" or todo.get("verificationStatus") in ("stale", "failed", "pending"):
                    return True
        policy = get_verification_policy(run)
        targets = run.get("visualTargets")
        targets_map = targets if isinstance(targets, dict) else {}
        evidence_store = run.get("visualEvidence") if isinstance(run.get("visualEvidence"), dict) else {}
        if policy.get("mode") == "visual":
            required_ids = [
                tid.strip()
                for tid in (policy.get("requiredTargetIds") or [])
                if isinstance(tid, str) and tid.strip()
            ]
            for req_tid in required_ids:
                target = targets_map.get(req_tid)
                if isinstance(target, dict):
                    if target.get("status", "pending") != "verified":
                        return True
                    ev_ref = str(target.get("evidenceRef") or "").strip()
                    if ev_ref:
                        ev_rec = evidence_store.get(ev_ref)
                        if (not isinstance(ev_rec, dict) or ev_rec.get("status") != "verified"
                                or ev_rec.get("targetId", req_tid) != req_tid):
                            return True
                else:
                    has_verified_ev = any(
                        isinstance(rec, dict)
                        and rec.get("targetId") == req_tid
                        and rec.get("status") == "verified"
                        for rec in evidence_store.values()
                    )
                    if not has_verified_ev:
                        return True
        return False

    def _is_readonly_tool(self, name: str) -> bool:
        return self.context.tools.classifications.get(name) in {"readonly", "control"}

    def _is_non_mutating_tool(self, name: str) -> bool:
        return self.context.tools.classifications.get(name) in {"readonly", "navigation", "control"}

    @staticmethod
    def _unfulfilled_requirements(run: dict) -> list[dict]:
        reqs = run.get("taskRequirements")
        if not isinstance(reqs, list):
            return []
        return [
            r for r in reqs
            if isinstance(r, dict) and r.get("required", True) and r.get("status") != "fulfilled"
        ]

    def _apply_completion_decision(
        self,
        *,
        failed: bool = False,
        require_answer: bool = False,
        verify_passed: bool | None = None,
        verify_feedback: str = "",
        error: str = "",
        allow_unverified_visual: bool = False,
    ) -> bool:
        """Single authoritative completion gate shared across all execution modes."""
        run = self.context.run
        if self._has_answer():
            fulfill_task_requirement(run, "answer")
        deliverable_missing = bool(run.get("deliverables")) and bool(deliverables.summary(run).get("missing"))
        unfinished_todos = self._has_unfinished_todos()
        incomplete_visual = (not allow_unverified_visual) and self._has_incomplete_visual_state(run)
        unfulfilled_reqs = [
            r for r in self._unfulfilled_requirements(run)
            if not (allow_unverified_visual and r.get("kind") == "verification")
        ]
        all_deliverables_fulfilled = (
            bool(run.get("deliverables"))
            and not deliverable_missing
            and not unfinished_todos
            and not incomplete_visual
            and not unfulfilled_reqs
        )
        state = run.get("convergenceState") if isinstance(run.get("convergenceState"), dict) else {}
        conv_dec = run.get("convergenceDecision") if isinstance(run.get("convergenceDecision"), dict) else {}
        open_items = list(
            dict.fromkeys(
                str(x).strip()
                for x in (*(state.get("openItems") or ()), *(conv_dec.get("openItems") or ()))
                if isinstance(x, str) and x.strip()
            )
        )
        conflicts = [
            c for c in (state.get("conflicts") or ())
            if not (isinstance(c, dict) and c.get("resolved"))
        ]
        has_unresolved_work = bool(
            open_items
            or conflicts
            or deliverable_missing
            or unfinished_todos
            or unfulfilled_reqs
            or incomplete_visual
        )
        stop_reason = str(run.get("finalStopReason") or run.get("settleReasonCode") or run.get("stopReason") or "")
        only_exploration_converged = (
            stop_reason == "exploration_converged"
            and not has_unresolved_work
            and self._has_answer()
        )
        budget_incomplete = (
            self._is_budget_soft_land(run)
            and not only_exploration_converged
            and (not all_deliverables_fulfilled or bool(open_items or conflicts))
        )

        facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
        active_fact_blockers = [
            b for b in (facts.get("blockers") or [])
            if isinstance(b, dict) and b.get("active", True)
        ]
        fact_uncertain = [u for u in (facts.get("uncertainCalls") or []) if isinstance(u, dict)]
        submission = run.get("completionSubmission") if isinstance(run.get("completionSubmission"), dict) else None

        reason: str | None = None
        if run.get("unresolvedUncertainActions") or fact_uncertain:
            reason = "存在尚未核实的未知副作用操作，请先核实后再继续"
        elif run.get("browserBlock"):
            reason = "网页任务尚未核实完成，请先处理接管页签"
        elif active_fact_blockers:
            reason = str(active_fact_blockers[0].get("message") or "存在未解决的运行阻塞项")
        elif run.get("pendingNavigationTarget"):
            reason = "目标页面尚未完成导航与核实"
        elif submission and submission.get("status") == "incomplete":
            reason = str(submission.get("summary") or "任务尚未完成，可继续")
        elif budget_incomplete:
            if open_items:
                reason = f"{run.get('settleReason') or '阶段结束，部分完成'}（未补齐：{'；'.join(open_items[:3])}）"
            else:
                reason = run.get("settleReason") or "阶段结束，尚未完成，可继续"
        elif verify_passed is False:
            reason = verify_feedback or "未获得明确验收结果"
        elif failed:
            reason = error or (
                "存在未完成或失败的任务步骤，任务未全部完成" if unfinished_todos else "任务尚未完成"
            )
        elif unfinished_todos:
            reason = "存在未完成或失败的任务步骤，任务未全部完成"
        elif deliverable_missing:
            reason = "存在尚未提交的交付物，任务未全部完成"
        elif any(r.get("kind") != "verification" for r in unfulfilled_reqs):
            non_ver = [r for r in unfulfilled_reqs if r.get("kind") != "verification"]
            desc = "、".join(str(r.get("description") or r.get("kind") or r.get("id")) for r in non_ver[:3])
            reason = f"尚未满足必需的任务结果要求：{desc}"
        elif incomplete_visual:
            reason = "存在尚未完成整页视觉验收的目标页面"
        elif unfulfilled_reqs:
            desc = "、".join(str(r.get("description") or r.get("kind") or r.get("id")) for r in unfulfilled_reqs[:3])
            reason = f"尚未满足必需的任务结果要求：{desc}"
        elif open_items:
            reason = f"存在尚未解决的任务缺口：{'；'.join(open_items[:3])}"
        elif conflicts:
            reason = "存在尚未消解的证据冲突"
        elif require_answer and not (self._has_answer() or run.get("deliveryReceipts")):
            reason = "任务尚未完成"

        if reason is not None:
            run["executionOutcome"] = "incomplete"
            run["outcomeReason"] = reason
            return False

        run["executionOutcome"] = "completed"
        run.pop("outcomeReason", None)
        return True

    async def run(self):
        run = self.context.run
        run.setdefault("replanCount", 0)
        run["executionOutcome"] = "incomplete"
        run["outcomeReason"] = "任务尚未完成"
        if self.policy.entry == "qa_node":
            result = await self._qa_node()
            self._apply_completion_decision(
                failed=bool(result.get("failed")),
                require_answer=True,
                error=str(result.get("error") or ""),
            )
            await self._set_node("end")
            return

        if self.policy.entry == "craft_node":
            craft_result = await self._craft_node()
            plan = run.get("plan") or {}
            if plan.get("status") != "approved":
                mutated_page = bool(craft_result.get("mutated_page"))
                deliverable_missing = bool(run.get("deliverables")) and bool(deliverables.summary(run).get("missing"))
                requirements_pending = deliverable_missing or self._has_unfinished_todos()
                all_deliverables_fulfilled = (
                    bool(run.get("deliverables"))
                    and not deliverable_missing
                    and not self._has_unfinished_todos()
                    and not self._has_incomplete_visual_state(run)
                    and not self._unfulfilled_requirements(run)
                )
                budget_incomplete = self._is_budget_soft_land(run) and not all_deliverables_fulfilled
                dynamic_visual_verify = self.policy.visual_verify or self._has_incomplete_visual_state(run)
                if mutated_page and dynamic_visual_verify and not craft_result.get("failed") and not requirements_pending and not budget_incomplete:
                    passed, feedback = await self._verify_node()
                    self._apply_completion_decision(
                        failed=bool(craft_result.get("failed")),
                        verify_passed=passed,
                        verify_feedback=feedback or "",
                    )
                    await self._finalize_node()
                else:
                    self._apply_completion_decision(
                        failed=bool(craft_result.get("failed")),
                        require_answer=True,
                        error=str(craft_result.get("error") or ""),
                    )
                await self._set_node("end")
                return
            plan_result = craft_result
        else:
            plan_result = await self._planner_node()
            plan = run.get("plan") or {}
            if plan.get("status") != "approved":
                tool_calls = int((run.get("metrics") or {}).get("toolCalls") or 0)
                if not plan and not plan_result.get("failed") and self._has_answer() and tool_calls == 0:
                    self._apply_completion_decision(require_answer=True)
                else:
                    run["outcomeReason"] = "执行计划未获批准或未有效提交"
                await self._set_node("end")
                return

        verify_round = 0
        while True:
            while True:
                exec_outcome = await self._executor_node()
                if not exec_outcome.get("needs_replan"):
                    break
                if self.policy.replan_policy == "off" or run.get("replanCount", 0) >= MAX_REPLANS:
                    break
                replan_ok = await self._replanner_node(exec_outcome.get("error") or "步骤执行受阻")
                if not replan_ok:
                    break

            if not exec_outcome.get("completed"):
                self._apply_completion_decision(
                    failed=True,
                    error=str(exec_outcome.get("error") or "仍有未完成步骤"),
                )
                break
            dynamic_visual_verify = self.policy.visual_verify or self._has_incomplete_visual_state(run)
            if not dynamic_visual_verify:
                self._apply_completion_decision()
                break
            verify_round += 1
            passed, feedback = await self._verify_node()
            if passed:
                if self._apply_completion_decision(verify_passed=True):
                    break
                feedback = str(run.get("outcomeReason") or feedback or "未获得明确验收结果")
            else:
                self._apply_completion_decision(verify_passed=False, verify_feedback=feedback or "")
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
        # Allow immediate user-facing reporting when an active blocker/handoff exists.
        facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
        active_blockers = [
            b for b in (facts.get("blockers") or [])
            if isinstance(b, dict) and b.get("active", True)
        ]
        if run.get("browserBlock") or active_blockers:
            return True, None
        fact_uncertain = [u for u in (facts.get("uncertainCalls") or []) if isinstance(u, dict)]
        if (run.get("unresolvedUncertainActions") or fact_uncertain) and not run.get("_uncertainNudgeSent"):
            run["_uncertainNudgeSent"] = True
            return (
                False,
                "存在尚未核实的未知副作用操作，请先通过只读/截图核实或调用 uncertain_action_resolve 处理后再结束。",
            )
        delivery = deliverables.summary(run)
        if delivery and delivery.get("missing") and not run.get("_deliverableNudgeSent"):
            run["_deliverableNudgeSent"] = True
            return (
                False,
                "存在尚未提交的必需交付物（" + "、".join(delivery["missing"]) + "），请补充生成并调用 artifact_submit 提交后再回复。",
            )
        unfulfilled = PlanExecuteStateMachine._unfulfilled_requirements(run)
        if unfulfilled:
            desc = "、".join(str(r.get("description") or r.get("kind") or r.get("id")) for r in unfulfilled[:3])
            return (
                False,
                f"尚未满足必需的任务结果要求（{desc}），请继续调用工具完成并核实后再结束。",
            )
        pending_nav = run.get("pendingNavigationTarget")
        if isinstance(pending_nav, dict) and pending_nav.get("requestedUrl"):
            return (
                False,
                f"此前请求访问 {pending_nav.get('requestedUrl')}，当前停留在 {pending_nav.get('landedUrl')}；"
                "如需用户接管可调用 browser_handoff，或通过 todo_update 明确收尾。",
            )
        ok, reason = PlanExecuteStateMachine._todo_completion_gate(run, response)
        if not ok:
            return False, reason
        return True, None

    @staticmethod
    def _has_hard_step_blocker(run: dict, step: dict) -> str | None:
        """Layer 2 objective post-conditions: return blocker reason if step cannot be auto-settled as done."""
        block = browser_block_reason(run)
        if block:
            return block
        facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
        active_blockers = [
            b for b in (facts.get("blockers") or [])
            if isinstance(b, dict) and b.get("active", True)
        ]
        if active_blockers:
            top = active_blockers[0]
            return str(top.get("message") or top.get("code") or "存在未解除的运行阻塞")
        if run.get("unresolvedUncertainActions"):
            return "存在尚未核实的不确定操作"
        if step.get("verification") == "visual" and step.get("verificationStatus") != "verified":
            return "视觉验收步骤尚未通过视觉核验"
        todos_by_id = {
            t["id"]: t for t in (run.get("todos") or [])
            if isinstance(t, dict) and t.get("id")
        }
        for dep in step.get("dependsOn") or []:
            dep_item = todos_by_id.get(dep)
            if not dep_item or dep_item.get("status") != "done":
                return f"前置依赖步骤 {dep} 尚未完成"
            if dep_item.get("verification") == "visual" and dep_item.get("verificationStatus") != "verified":
                return f"前置视觉依赖步骤 {dep} 尚未通过验收"
        return None

    @staticmethod
    def _todo_completion_gate(run: dict, response: dict) -> tuple[bool, str | None]:
        todos = run.get("todos") or []
        incomplete = [t for t in todos if t.get("status") in ("pending", "in_progress")]
        if not incomplete:
            return True, None
        content = str((response or {}).get("content") or "").strip()
        if (
            len(incomplete) == 1
            and incomplete[0].get("status") == "in_progress"
            and incomplete[0].get("verification") != "visual"
            and len(content) >= 80
            and not PlanExecuteStateMachine._has_hard_step_blocker(run, incomplete[0])
        ):
            final_step = incomplete[0]
            final_step["status"] = "done"
            if not final_step.get("result"):
                final_step["result"] = "已在最终回复中交付结果"
            sync_task_state_from_todos(run)
            run["_autoClosedFinalTodo"] = True
            return True, None
        titles = "、".join(str(t.get("title") or t.get("id") or "") for t in incomplete[:4])
        suffix = f" 等 {len(incomplete)} 项" if len(incomplete) > 4 else ""
        return (
            False,
            f"仍有未完成的任务步骤（{titles}{suffix}），请继续完成或通过 todo_update 更新状态。",
        )

    async def _qa_node(self):
        await self._set_node("qa_node")
        return await self.run_react_loop(
            self.context,
            node_prompt="\n[当前节点：Ask 只读问答] 使用只读与浏览检索工具获取信息并直接回答用户问题。",
            tool_filter=lambda name, _orig: (
                self._is_non_mutating_tool(name)
                and name not in ("plan_submit", "todo_update", "verification_submit")
            ),
        )

    async def _craft_node(self) -> dict:
        await self._set_node("craft_node")
        prompt = (
            "\n[当前节点：Craft 模式] 读写与核实工具均已开放；"
            "若对网页或工作区进行了实际修改，回复前通过只读或截图工具核实结果。"
        )
        return await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=lambda name, orig: True,
            stop_on_tools={"plan_submit"},
            stop_gate=self._craft_completion_gate,
        )

    def _planning_tool_allowed(self, name: str, _original_name: str) -> bool:
        return (
            self._is_non_mutating_tool(name)
            and name not in ("todo_update", "verification_submit")
        )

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
            sync_task_state_from_todos(run)
            await self.context.runtime.checkpoint()

            attempts = 0
            last_error = ""
            succeeded = False
            step_id = original_step["id"]

            def _step_completion_gate(run_state: dict, _response: dict, *, _sid: str = step_id) -> tuple[bool, str | None]:
                cur_step = next((t for t in (run_state.get("todos") or []) if t.get("id") == _sid), None)
                if cur_step is None or cur_step.get("status") == "failed":
                    return True, None
                if cur_step.get("status") == "done" and not browser_block_reason(run_state):
                    return True, None
                title = str(cur_step.get("title") or _sid)
                return (
                    False,
                    f"当前步骤「{title}」尚未结算，请调用 todo_update 将其明确标记为 done（附 result 与 references）或 failed（说明阻塞原因）。",
                )

            continuations = 0
            while attempts <= self.policy.max_step_retries and not run.get("settled"):
                step_prompt = (
                    f"\n[当前节点：Executor 执行步骤 {idx + 1}/{len(todos)}] "
                    f"当前目标：{step.get('title', '')}。"
                    f"请专注完成此步骤，若修改了页面或工作区请自行核实结果后再调用 todo_update 将该步骤标记为 done，提供 result 与 references 工具证据；"
                    f"若遇到阻塞无法继续，请调用 todo_update 将该步骤标记为 failed 并说明原因。"
                )
                if attempts > 0 and last_error:
                    step_prompt += f"（第 {attempts + 1} 次局部重试，上次原因：{last_error}）"
                try:
                    outcome = await self.run_react_loop(
                        self.context,
                        node_prompt=step_prompt,
                        tool_filter=lambda name, orig: name != "plan_submit",
                        stop_when_step_done=step.get("id"),
                        stop_gate=_step_completion_gate,
                        max_stop_gate_retries=1,
                        step_budget_rounds=DEFAULT_STEP_BUDGET_ROUNDS,
                    )
                    mutated_page = mutated_page or bool(outcome.get("mutated_page"))
                    # Single-step yield: continue from next model request without consuming a failure retry.
                    if outcome.get("step_yield") and not run.get("settled"):
                        continuations += 1
                        continue
                    attempts += 1
                    step = next((t for t in run.get("todos", []) if t["id"] == step_id), None)
                    # Layer 1: explicit failed or loop_blocked exits retries immediately to trigger replanning.
                    if outcome.get("step_marked_failed") or outcome.get("loop_blocked") or (step and step.get("status") == "failed"):
                        last_error = str((step or {}).get("result") or outcome.get("error") or "步骤已标记为失败")
                        break
                    # Layer 1: explicit done with clean terminal state.
                    if step and step.get("status") == "done" and not browser_block_reason(run):
                        if outcome.get("circuit_broken") or outcome.get("failed"):
                            last_error = outcome.get("error") or "工具连续失败或触发局部熔断"
                            continue
                        succeeded = True
                        break
                    # Layer 2 & 3: after 1-shot stop_gate confirmation, auto-settle only when all objective post-conditions pass.
                    if outcome.get("stop_reason") == "gate_unmet" and step is not None:
                        content = str(outcome.get("content") or "").strip()
                        blocker = self._has_hard_step_blocker(run, step)
                        if (
                            not outcome.get("last_tool_failed")
                            and not outcome.get("circuit_broken")
                            and not outcome.get("step_budget_exceeded")
                            and not blocker
                            and len(content) >= 20
                        ):
                            step["status"] = "done"
                            if not step.get("result"):
                                step["result"] = content[:300]
                            sync_task_state_from_todos(run)
                            succeeded = True
                            break
                        last_error = blocker or outcome.get("error") or "执行已结束，但当前步骤没有通过 todo_update 明确完成"
                        continue
                    if outcome.get("circuit_broken") or outcome.get("failed"):
                        last_error = outcome.get("error") or "工具连续失败或触发局部熔断"
                        continue
                    last_error = "执行已结束，但当前步骤没有通过 todo_update 明确完成"
                except AppError as err:
                    if err.code in ("CONTEXT_LIMIT", "BUDGET_EXCEEDED", "STATE_INTEGRITY_ERROR"):
                        raise
                    attempts += 1
                    last_error = str(err)

            if succeeded:
                await self.context.runtime.checkpoint()
                continue

            if run.get("settled"):
                return {"mutated_page": mutated_page, "needs_replan": False, "error": last_error}
            step = next((t for t in run.get("todos", []) if t["id"] == step_id), original_step)
            step["status"] = "failed"
            sync_task_state_from_todos(run)
            await self.context.runtime.checkpoint()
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

    async def _verify_node(self) -> tuple[bool, str]:
        await self._set_node("verify_node")
        run = self.context.run
        run.pop("verification", None)
        prompt = (
            "\n[当前节点：Visual Verify / Verify 验收] 对照用户目标和当前执行结果，"
            "使用只读工具核实关键结果，然后调用 verification_submit 提交 passed、summary、references。"
            "references 必须使用本轮已成功的工具调用 ID；仅操作调用成功不足以证明业务目标成功。"
            "没有证据、存在遗漏或结果不明时 passed=false。"
        )
        await self.run_react_loop(
            self.context,
            node_prompt=prompt,
            tool_filter=lambda name, _orig: name == "verification_submit" or (
                name not in ("browser_evaluate", "browser_eval", "parallel_tasks", "explore")
                and self._is_readonly_tool(name)
                and self.context.tools.classifications.get(name) == "readonly"
            ),
            stop_on_tools={"verification_submit"},
            max_rounds=4,
        )
        verdict = run.get("verification") or {}
        return verdict.get("passed") is True, verdict.get("summary") or "未提交有效的结构化验收结果"

    async def _finalize_node(self):
        run = self.context.run
        if (run.get("executionOutcome") == "completed" or run.get("settled")) and self._has_answer():
            return
        await self._set_node("finalize_node")
        await self.run_react_loop(
            self.context,
            node_prompt="\n[当前节点：Finalize 总结收尾] 请向用户说明实际完成情况。状态："
            + str(self.context.run.get("executionOutcome")) + "；原因："
            + str(self.context.run.get("outcomeReason") or "已满足完成条件")
            + "。当前阶段无可用工具，请直接用自然语言说明实际结果；未完成时需明确说明。",
            tool_filter=lambda _name, _orig: False,
            max_rounds=1,
        )
