"""Generic, contract-driven Task Convergence Engine.

Built directly on ExecutionLedger, taskState, taskRequirements, deliverables,
and PlanExecuteStateMachine without natural-language semantic inference,
task-type classifiers, task-type budgets, or extra model calls.

Core guarantees:
- Zero natural-language target extraction or task-nature heuristics.
- Dynamic synchronization of explicit taskRequirements on every evaluation so
  requirements added mid-run are never missed.
- Unified convergence decision entry (`evaluate_convergence`) returning
  ConvergenceDecision (continue | change_strategy | wait | request_input |
  finalize_success | finalize_partial).
- Progressive intervention triggered ONLY when the current batch confirms
  objective stagnation (`progress == "stalled"`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import deliverables
from .capability_contracts import ensure_v3_metrics, is_v3_feature_enabled
from .info_gain import _collect_run_evidence_refs, build_no_gain_feedback, ensure_info_gain_state, normalize_target_id

CONVERGENCE_STATE_VERSION = 4

# Centralized initial exploration convergence thresholds (calibrated via replay tests).
EXPLORATION_REVIEW_THRESHOLD = 6
EXPLORATION_POST_REVIEW_LIMIT = 3
EXPLORATION_UNTARGETED_POST_REVIEW_LIMIT = 1

WORKER_EPHEMERAL_REVIEW_THRESHOLD = 2
WORKER_EPHEMERAL_POST_REVIEW_LIMIT = 1
WORKER_EPHEMERAL_UNTARGETED_LIMIT = 0

WORKER_RUN_SCOPED_REVIEW_THRESHOLD = 4
WORKER_RUN_SCOPED_POST_REVIEW_LIMIT = 2
WORKER_RUN_SCOPED_UNTARGETED_LIMIT = 0


def resolve_convergence_profile(run: dict) -> dict[str, int | bool]:
    """Return differentiated convergence thresholds for main runs vs ephemeral / run-scoped workers."""
    is_worker = bool(run.get("parentRunId"))
    if not is_worker:
        return {
            "isWorker": False,
            "reviewThreshold": EXPLORATION_REVIEW_THRESHOLD,
            "postReviewLimit": EXPLORATION_POST_REVIEW_LIMIT,
            "untargetedPostReviewLimit": EXPLORATION_UNTARGETED_POST_REVIEW_LIMIT,
        }
    lifecycle = str(run.get("workerLifecycle") or "ephemeral").strip().lower()
    if lifecycle == "run_scoped":
        return {
            "isWorker": True,
            "reviewThreshold": WORKER_RUN_SCOPED_REVIEW_THRESHOLD,
            "postReviewLimit": WORKER_RUN_SCOPED_POST_REVIEW_LIMIT,
            "untargetedPostReviewLimit": WORKER_RUN_SCOPED_UNTARGETED_LIMIT,
        }
    return {
        "isWorker": True,
        "reviewThreshold": WORKER_EPHEMERAL_REVIEW_THRESHOLD,
        "postReviewLimit": WORKER_EPHEMERAL_POST_REVIEW_LIMIT,
        "untargetedPostReviewLimit": WORKER_EPHEMERAL_UNTARGETED_LIMIT,
    }

CONVERGENCE_ACTIONS = frozenset({
    "continue",
    "change_strategy",
    "wait",
    "request_input",
    "finalize_success",
    "finalize_partial",
})


@dataclass
class ConvergenceDecision:
    """Unified runtime decision separating execution stopping from task completion."""

    action: str  # continue | change_strategy | wait | request_input | finalize_success | finalize_partial
    reason: str
    evidence_sufficient: bool
    open_items: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    feedback: str | None = None
    soft_land_reason: str | None = None

    @property
    def should_stop(self) -> bool:
        return self.action in {"finalize_success", "finalize_partial"}

    @property
    def completion_outcome(self) -> str:
        if self.action == "finalize_success":
            return "complete"
        if self.action == "request_input":
            return "needs_input"
        return "partial"

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "evidenceSufficient": self.evidence_sufficient,
            "completionOutcome": self.completion_outcome,
            "openItems": list(self.open_items),
            "evidenceRefs": list(self.evidence_refs),
            **({"feedback": self.feedback} if self.feedback else {}),
            **({"softLandReason": self.soft_land_reason} if self.soft_land_reason else {}),
        }


def _is_active_fact(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("status", "active") == "active"


def _sync_explicit_criteria(run: dict, state: dict[str, Any]) -> list[dict[str, Any]]:
    """Rebuild completionCriteria solely from current explicit taskRequirements.

    Evaluated dynamically on every convergence check so requirements registered
    mid-run (via task_state_update or tool contracts) are never missed.
    Observed targets in factLedger are facts only and never promoted to criteria.
    """
    criteria: list[dict[str, Any]] = []
    explicit_targets: list[str] = []
    for req in run.get("taskRequirements") or []:
        if not isinstance(req, dict):
            continue
        raw_res = str(req.get("resourceId") or "").strip()
        if not raw_res and isinstance(req.get("verification"), dict):
            raw_res = str(req["verification"].get("targetId") or "").strip()
        norm_target = normalize_target_id(raw_res) if raw_res else ""
        if norm_target and norm_target != "page" and norm_target not in explicit_targets:
            explicit_targets.append(norm_target)
        criteria.append({
            "id": str(req.get("id") or f"req-{len(criteria) + 1}"),
            "kind": "requirement",
            "description": str(req.get("description") or req.get("kind") or "完成任务要求"),
            "target": norm_target,
            "required": bool(req.get("required", True)),
            "status": "satisfied" if req.get("status") == "fulfilled" and not req.get("evidenceStale") else "pending",
            "evidenceRefs": list(req.get("evidenceRefs") or []),
        })
    state["completionCriteria"] = criteria
    state["targets"] = explicit_targets
    return criteria


def _migrate_legacy_convergence_state(run: dict, state: dict[str, Any]) -> None:
    """Discard legacy heuristic targets/criteria and unattributed stall streaks on resume.

    Preserves verified evidence (factLedger, evidenceRecords) and executed action history.
    """
    version = int(state.get("version") or 0)
    has_legacy_criteria = any(
        isinstance(c, dict) and c.get("kind") != "requirement"
        for c in (state.get("completionCriteria") or [])
    )
    if version >= CONVERGENCE_STATE_VERSION and not has_legacy_criteria and not state.get("needsCausalEvidence"):
        return

    state["version"] = CONVERGENCE_STATE_VERSION
    state["needsCausalEvidence"] = False
    state["targets"] = []
    state["resolvedTargets"] = []
    state["unmatchedTargets"] = []
    state["completionCriteria"] = [
        c for c in (state.get("completionCriteria") or [])
        if isinstance(c, dict) and c.get("kind") == "requirement"
    ]
    _sync_explicit_criteria(run, state)
    state["openItems"] = [
        str(c.get("description") or c.get("id") or "")
        for c in state["completionCriteria"]
        if isinstance(c, dict) and c.get("required", True) and c.get("status") != "satisfied"
    ]
    if state.get("convergenceReason") in {"strategy_exhausted", "no_viable_strategy"}:
        state["convergenceReason"] = None
    # Also migrate infoGainState so unattributed legacy stagnation streaks are not inherited.
    if isinstance(run.get("infoGainState"), dict):
        ensure_info_gain_state(run)


def ensure_convergence_state(run: dict) -> dict[str, Any]:
    """Ensure run['convergenceState'] exists with contract-driven fields."""
    state = run.get("convergenceState")
    if isinstance(state, dict):
        state.setdefault("goal", str(run.get("userGoal") or (run.get("taskState") or {}).get("goal") or "").strip()[:500])
        state.setdefault("bootstrapped", False)
        state.setdefault("targets", [])
        state.setdefault("completionCriteria", [])
        state.setdefault("evidenceRefs", [])
        state.setdefault("openItems", [])
        state.setdefault("conflicts", [])
        state.setdefault("phase", "investigating")
        state.setdefault("evidenceSufficient", False)
        state.setdefault("convergenceReason", None)
        state.setdefault("completionOutcome", None)
        state.setdefault("lastDecision", None)
        state.setdefault("postSufficientExtraCalls", 0)
        _migrate_legacy_convergence_state(run, state)
        return state
    state = {
        "version": CONVERGENCE_STATE_VERSION,
        "goal": str(run.get("userGoal") or (run.get("taskState") or {}).get("goal") or "").strip()[:500],
        "bootstrapped": False,
        "targets": [],
        "completionCriteria": [],
        "evidenceRefs": [],
        "openItems": [],
        "conflicts": [],
        "phase": "investigating",  # investigating | verifying_conflict | ready_to_answer | converged
        "evidenceSufficient": False,
        "sufficientAtMs": None,
        "convergenceReason": None,
        "completionOutcome": None,  # complete | partial | needs_input
        "lastDecision": None,
        "postSufficientExtraCalls": 0,
    }
    run["convergenceState"] = state
    return state


def bootstrap_convergence_state(
    run: dict,
    *,
    user_text: str,
    first_tool_calls: list[dict[str, Any]] | None = None,
    settings: dict | None = None,
) -> dict[str, Any]:
    """Initialize convergence state using only userGoal and explicit requirements.

    Never infers targets or completion criteria from natural-language regexes or
    raw tool arguments.
    """
    _ = first_tool_calls  # Retained in signature for caller compatibility; intentionally unused.
    state = ensure_convergence_state(run)
    if not is_v3_feature_enabled(settings, "taskConvergence", True):
        return state

    goal = str(run.get("userGoal") or user_text or state.get("goal") or "").strip()[:500]
    if goal:
        state["goal"] = goal
        task_state = run.get("taskState")
        if isinstance(task_state, dict) and not str(task_state.get("goal") or "").strip():
            task_state["goal"] = goal
    state["bootstrapped"] = True

    criteria = _sync_explicit_criteria(run, state)
    state["openItems"] = [
        str(c.get("description") or c.get("id") or "")
        for c in criteria
        if c.get("required", True) and c.get("status") != "satisfied"
    ]
    return state


def _collect_active_facts(fact_ledger: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in fact_ledger.values() if _is_active_fact(entry)]


def goal_verified(
    *,
    has_unresolved_conflicts: bool,
    has_uncertain_actions: bool,
    has_pending_required_work: bool,
    has_missing_deliverables: bool,
    has_explicit_criteria: bool,
    criteria_verified: bool,
    model_finished: bool,
    last_failed: bool,
    requires_external_evidence: bool = False,
    has_relevant_valid_evidence: bool = True,
) -> bool:
    """Universal objective completion check.

    - With explicit contract/criteria: all required items must be verified, with no
      unresolved conflicts, uncertain actions, missing deliverables, or failures.
    - Without explicit criteria: defer to the model's decision to finish, while still
      enforcing objective safety checks (conflicts, uncertain actions, failures).
    """
    _ = (requires_external_evidence, has_relevant_valid_evidence)
    if last_failed:
        return False
    if has_unresolved_conflicts:
        return False
    if has_uncertain_actions:
        return False
    if has_pending_required_work:
        return False
    if has_missing_deliverables:
        return False
    if has_explicit_criteria:
        return criteria_verified
    return model_finished


def _record_shadow_diff(run: dict, legacy_converge: bool, v2_decision: ConvergenceDecision) -> None:
    metrics = ensure_v3_metrics(run)
    diffs = metrics.setdefault("shadowConvergenceDiffs", [])
    v2_converge = v2_decision.action == "finalize_success"
    if legacy_converge != v2_converge:
        diffs.append({
            "legacyConverge": legacy_converge,
            "v2Action": v2_decision.action,
            "v2Reason": v2_decision.reason,
            "openItems": v2_decision.open_items[:4],
        })
        if len(diffs) > 30:
            del diffs[:-30]


def evaluate_convergence(
    run: dict,
    *,
    info_gain_report: dict[str, Any] | None = None,
    batch_tool_names: tuple[str, ...] = (),
    mutated_page: bool = False,
    last_failed: bool = False,
    elapsed_ms: int | None = None,
    resource_exhausted: bool = False,
    budget_exhausted: bool = False,
    budget_reason_code: str | None = None,
    budget_reason_text: str | None = None,
    has_viable_action: bool = True,
    has_viable_strategy: bool = True,
    has_untried_valid_path: bool | None = None,
    waiting: bool = False,
    model_finished: bool = False,
    settings: dict | None = None,
) -> dict[str, Any]:
    """Single unified convergence decision entry.

    Never depends on task.type, task.complexity, inferred natural-language targets,
    unused tool counts, or strategySwitchCount thresholds.
    """
    _ = (mutated_page, has_viable_strategy, has_untried_valid_path)
    state = ensure_convergence_state(run)
    if not is_v3_feature_enabled(settings, "taskConvergence", True):
        dec = ConvergenceDecision(action="continue", reason="disabled", evidence_sufficient=False)
        return {
            "shouldConverge": False,
            "phase": state.get("phase", "investigating"),
            "reason": None,
            "decision": dec.to_dict(),
        }

    metrics = ensure_v3_metrics(run)

    # Track extra calls made AFTER explicit contract evidence was declared sufficient.
    if state.get("evidenceSufficient") and batch_tool_names:
        non_passive = [
            n for n in batch_tool_names
            if n not in {"task_state_update", "todo_update", "plan_submit", "verification_submit"}
        ]
        if non_passive:
            state["postSufficientExtraCalls"] = int(state.get("postSufficientExtraCalls") or 0) + len(non_passive)
            metrics["postSufficientExtraCalls"] = state["postSufficientExtraCalls"]

    fact_ledger = run.get("factLedger") if isinstance(run.get("factLedger"), dict) else {}
    active_facts = _collect_active_facts(fact_ledger)
    raw_conflicts = [
        c for c in (run.get("factConflicts") or [])
        if isinstance(c, dict) and not c.get("resolved")
    ]
    state["conflicts"] = raw_conflicts

    # Sync active evidence references
    all_refs: list[str] = []
    for entry in active_facts:
        for ref in entry.get("evidenceRefs") or []:
            if isinstance(ref, str) and ref and ref not in all_refs:
                all_refs.append(ref)
    for rec in run.get("evidenceRecords") or []:
        if isinstance(rec, dict):
            cid = str(rec.get("sourceCallId") or rec.get("id") or "").strip()
            if cid and cid not in all_refs:
                all_refs.append(cid)
    state["evidenceRefs"] = all_refs[-80:]

    # Dynamically rebuild criteria from current explicit taskRequirements.
    criteria = _sync_explicit_criteria(run, state)

    open_items = [
        str(c.get("description") or c.get("id") or "")
        for c in criteria
        if isinstance(c, dict) and c.get("required", True) and c.get("status") != "satisfied"
    ]
    state["openItems"] = open_items

    # Hard obligations
    has_missing_deliverables = bool((deliverables.summary(run) or {}).get("missing"))
    has_uncertain = bool(run.get("unresolvedUncertainActions"))
    has_pending_todos = any(
        isinstance(t, dict) and t.get("status") in ("pending", "in_progress", "failed")
        for t in (run.get("todos") or [])
    )
    has_unfulfilled_reqs = any(
        isinstance(r, dict) and r.get("required", True) and (r.get("status") != "fulfilled" or bool(r.get("evidenceStale")))
        for r in (run.get("taskRequirements") or [])
    )
    has_pending_required_work = has_pending_todos or has_unfulfilled_reqs
    has_explicit_criteria = bool(criteria)
    criteria_verified = bool(criteria) and not open_items and not has_unfulfilled_reqs

    can_complete = goal_verified(
        has_unresolved_conflicts=bool(raw_conflicts),
        has_uncertain_actions=has_uncertain,
        has_pending_required_work=has_pending_required_work,
        has_missing_deliverables=has_missing_deliverables,
        has_explicit_criteria=has_explicit_criteria,
        criteria_verified=criteria_verified,
        model_finished=model_finished,
        last_failed=last_failed,
    )

    is_resource_exhausted = bool(resource_exhausted or budget_exhausted)
    ig_state = run.get("infoGainState") if isinstance(run.get("infoGainState"), dict) else {}
    report_dict = info_gain_report if isinstance(info_gain_report, dict) else {}
    current_progress = str(report_dict.get("progress") or report_dict.get("progressKind") or "")
    stagnation_streak = int(
        report_dict.get("consecutiveNoGainRounds")
        if "consecutiveNoGainRounds" in report_dict
        else ig_state.get("consecutiveNoGainRounds") or 0
    )
    is_waiting = bool(waiting or current_progress == "waiting")
    is_current_batch_stalled = current_progress == "stalled"

    decision: ConvergenceDecision

    if can_complete:
        state["evidenceSufficient"] = True
        state["phase"] = "ready_to_answer"
        state["convergenceReason"] = "completed"
        state["completionOutcome"] = "complete"
        if state.get("sufficientAtMs") is None and elapsed_ms is not None:
            state["sufficientAtMs"] = int(max(0, elapsed_ms))
        if metrics.get("timeToSufficientEvidenceMs") is None and elapsed_ms is not None:
            metrics["timeToSufficientEvidenceMs"] = int(max(0, elapsed_ms))
        metrics["convergenceReason"] = "completed"
        decision = ConvergenceDecision(
            action="finalize_success",
            reason="completed",
            evidence_sufficient=True,
            open_items=[],
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason="已满足全部明确要求并完成验证，进入最终回答阶段",
        )
    elif is_resource_exhausted:
        state["evidenceSufficient"] = False
        state["phase"] = "ready_to_answer"
        reason_code = budget_reason_code or "budget_requests"
        state["convergenceReason"] = reason_code
        state["completionOutcome"] = "partial"
        if not metrics.get("convergenceReason"):
            metrics["convergenceReason"] = reason_code
        decision = ConvergenceDecision(
            action="finalize_partial",
            reason=reason_code,
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason=budget_reason_text or "执行资源已到达上限，请输出已验证结论及未完成项",
        )
    elif run.get("browserBlock"):
        decision = ConvergenceDecision(
            action="request_input",
            reason="browser_block_user_input_required",
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason="缺少用户侧操作或输入，请协助处理后继续",
        )
    elif is_waiting:
        decision = ConvergenceDecision(
            action="wait",
            reason="waiting_external",
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
        )
    elif not has_viable_action:
        state["evidenceSufficient"] = False
        state["phase"] = "ready_to_answer"
        state["convergenceReason"] = "tools_exhausted"
        state["completionOutcome"] = "partial"
        metrics["convergenceReason"] = "tools_exhausted"
        decision = ConvergenceDecision(
            action="finalize_partial",
            reason="tools_exhausted",
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason="当前可用工具已全部耗尽或停用，请基于已有结果输出结论与缺口",
        )
    elif is_current_batch_stalled and stagnation_streak >= 4:
        state["evidenceSufficient"] = False
        state["phase"] = "ready_to_answer"
        state["convergenceReason"] = "no_info_gain_converged"
        state["completionOutcome"] = "partial"
        metrics["convergenceReason"] = "no_info_gain_converged"
        conflict_note = (
            [f"存在无法消解的证据冲突：{raw_conflicts[0].get('target')}.{raw_conflicts[0].get('attribute')}"]
            if raw_conflicts
            else []
        )
        decision = ConvergenceDecision(
            action="finalize_partial",
            reason="no_info_gain_converged",
            evidence_sufficient=False,
            open_items=open_items or conflict_note,
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason="连续多轮确认客观停滞（重复操作、持续相同失败或状态振荡），已结束无效循环，请如实输出已证实结论与未解决缺口",
        )
    elif is_current_batch_stalled and stagnation_streak == 3:
        state["phase"] = "verifying_conflict" if raw_conflicts else "investigating"
        state["evidenceSufficient"] = False
        decision = ConvergenceDecision(
            action="change_strategy",
            reason="no_info_gain_switch_strategy",
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
            feedback=build_no_gain_feedback("switch_path", run),
        )
    elif is_current_batch_stalled and stagnation_streak == 2:
        state["phase"] = "verifying_conflict" if raw_conflicts else "investigating"
        state["evidenceSufficient"] = False
        decision = ConvergenceDecision(
            action="continue",
            reason="no_info_gain_reuse_evidence",
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
            feedback=build_no_gain_feedback("reuse_evidence", run),
        )
    elif raw_conflicts:
        state["phase"] = "verifying_conflict"
        state["evidenceSufficient"] = False
        decision = ConvergenceDecision(
            action="continue",
            reason="conflict_verification_needed",
            evidence_sufficient=False,
            open_items=open_items or [f"消解冲突：{raw_conflicts[0].get('target')}.{raw_conflicts[0].get('attribute')}"],
            evidence_refs=list(state["evidenceRefs"]),
            feedback=(
                f"[证据冲突提示] 检测到 {len(raw_conflicts)} 处未消解的事实冲突"
                f"（例如 {raw_conflicts[0].get('target')}.{raw_conflicts[0].get('attribute')}）。"
                "请执行一次针对性核实以确认真实状态。"
            ),
        )
    else:
        state["phase"] = "investigating"
        state["evidenceSufficient"] = False
        decision = ConvergenceDecision(
            action="continue",
            reason="investigating",
            evidence_sufficient=False,
            open_items=open_items,
            evidence_refs=list(state["evidenceRefs"]),
        )

    state["lastDecision"] = decision.to_dict()
    run["convergenceDecision"] = decision.to_dict()

    if is_v3_feature_enabled(settings, "convergenceShadowMode", False):
        legacy_converge = bool(criteria_verified) and not raw_conflicts and not last_failed
        _record_shadow_diff(run, legacy_converge, decision)
        return {
            "shouldConverge": False,
            "phase": "investigating",
            "reason": None,
            "decision": decision.to_dict(),
            "shadowMode": True,
        }

    return {
        "shouldConverge": decision.should_stop,
        "phase": state["phase"],
        "reason": decision.reason if decision.should_stop or decision.action != "continue" else None,
        "softLandReason": decision.soft_land_reason,
        "feedback": decision.feedback,
        "conflicts": raw_conflicts,
        "decision": decision.to_dict(),
    }


def build_convergence_snapshot(
    run: dict,
    *,
    remaining_budget: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build an ambient convergence snapshot for TaskSnapshot and post-compaction recovery."""
    state = run.get("convergenceState")
    if not isinstance(state, dict) or not state.get("bootstrapped"):
        return None

    criteria = state.get("completionCriteria") or []
    satisfied_criteria = [
        {"id": c.get("id"), "description": c.get("description"), "evidenceRefs": (c.get("evidenceRefs") or [])[:4]}
        for c in criteria
        if isinstance(c, dict) and c.get("status") == "satisfied"
    ][:8]
    unsatisfied_criteria = [
        {"id": c.get("id"), "description": c.get("description"), "target": c.get("target")}
        for c in criteria
        if isinstance(c, dict) and c.get("status") != "satisfied"
    ][:8]

    fact_ledger = run.get("factLedger") if isinstance(run.get("factLedger"), dict) else {}
    active_facts = []
    for entry in fact_ledger.values():
        if not _is_active_fact(entry):
            continue
        role = str(entry.get("evidenceRole") or "")
        if role == "environment":
            continue
        active_facts.append({
            "targetId": entry.get("targetId") or entry.get("target"),
            "attribute": entry.get("attribute"),
            "value": entry.get("value"),
            "role": role,
            "evidenceRefs": (entry.get("evidenceRefs") or [])[:3],
        })
        if len(active_facts) >= 12:
            break

    unresolved_conflicts = [
        {
            "target": c.get("target"),
            "attribute": c.get("attribute"),
            "previousValue": c.get("previousValue"),
            "newValue": c.get("newValue"),
        }
        for c in (state.get("conflicts") or [])
        if isinstance(c, dict) and not c.get("resolved")
    ][:6]

    ig_state = run.get("infoGainState") if isinstance(run.get("infoGainState"), dict) else {}
    failed_strategies = list(ig_state.get("failedStrategies") or [])[:6]
    progress_by_scope = ig_state.get("progressByScope") if isinstance(ig_state.get("progressByScope"), dict) else {}
    exploration_rounds = int(ig_state.get("explorationRounds") or 0)
    exploration_review_pending = bool(ig_state.get("explorationReviewPending"))

    return {
        "goal": state.get("goal") or run.get("userGoal") or "",
        "phase": state.get("phase"),
        "targets": (state.get("targets") or [])[:8],
        "evidenceSufficient": bool(state.get("evidenceSufficient")),
        "satisfiedCriteria": satisfied_criteria,
        "unsatisfiedCriteria": unsatisfied_criteria,
        "openItems": (state.get("openItems") or [])[:6],
        "activeFacts": active_facts,
        "unresolvedConflicts": unresolved_conflicts,
        "conflictsCount": len(unresolved_conflicts),
        "failedStrategies": failed_strategies,
        **({"explorationRounds": exploration_rounds} if exploration_rounds > 0 else {}),
        **({"explorationReviewPending": True} if exploration_review_pending else {}),
        **({"progressByScope": progress_by_scope} if progress_by_scope else {}),
        **({"remainingBudget": remaining_budget} if remaining_budget else {}),
        **({"convergenceReason": state["convergenceReason"]} if state.get("convergenceReason") else {}),
        **({"completionOutcome": state["completionOutcome"]} if state.get("completionOutcome") else {}),
    }
