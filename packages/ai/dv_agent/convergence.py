"""Evidence-driven Task Convergence Engine (V3).

Built directly on ExecutionLedger, taskState, taskRequirements, completionCheck,
and PlanExecuteStateMachine without task-type budgets, complexity upgrades, or
separate referee/planning model calls.

Core V3 guarantees:
- Target-normalized, role-aware evidence coverage (environment / location /
  symptom / cause / verification). Tool names, raw fact counts, snapshots/skills,
  or unmatched selectors can NEVER falsely trigger success convergence.
- Single unified convergence decision entry (`evaluate_convergence`) returning
  ConvergenceDecision (continue | change_strategy | wait | request_input |
  finalize_success | finalize_partial).
- Zero dependency on task.type, task.complexity, task.budget_profile, or
  task.upgrade_reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any

from .capability_contracts import ensure_v3_metrics, is_v3_feature_enabled
from . import deliverables
from .info_gain import infer_evidence_role, normalize_target_id

CONVERGENCE_ACTIONS = frozenset({
    "continue",
    "change_strategy",
    "wait",
    "request_input",
    "finalize_success",
    "finalize_partial",
})

_DIAGNOSIS_HINT_RE = re.compile(
    r"(?:为什么|为何|原因|排查|诊断|检查|定位|分析一下|分析.*原因|不生效|没生效|没有居中|未居中|错位|重叠|隐藏|不显示|遮挡|溢出|样式|布局|报错|异常|失败|卡住|why|diagnos|inspect|debug|mismatch|broken|not\s+working|not\s+centered|overlap|hidden|layout|css|style|console|network|error)",
    re.IGNORECASE,
)
_EXPLICIT_FIX_RE = re.compile(
    r"(?:帮我(?:修|改|调|删|加)|并(?:修复|修改|调整|更新|改)|请(?:修复|修改|改成|改为)|and\s+(?:fix|update|change|edit)|fix\s+(?:it|this|the))",
    re.IGNORECASE,
)
_READONLY_GUARD_RE = re.compile(
    r"(?:不要修改|只排查|只诊断|只检查|仅检查|先看|先查|不要改|read[- ]?only)",
    re.IGNORECASE,
)
_TARGET_TOKEN_RE = re.compile(
    r"(?:#[A-Za-z0-9_-]{2,40}|\.[A-Za-z0-9_-]{2,40}|`[^`]{1,60}`|「[^」]{1,40}」|\"[^\"]{1,40}\")",
)
_NATURAL_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_-])id\s*(?:=|:|为|是|\s)\s*['\"`]?([A-Za-z][A-Za-z0-9_-]{1,40})['\"`]?",
    re.IGNORECASE,
)
_NATURAL_CLASS_RE = re.compile(
    r"(?<![A-Za-z0-9_-])class\s*(?:=|:|为|是|\s)\s*['\"`]?([A-Za-z][A-Za-z0-9_-]{1,40})['\"`]?",
    re.IGNORECASE,
)
_CSS_ID_BOUNDARY_RE = re.compile(r"#[A-Za-z0-9_-]+")
_CSS_CLASS_BOUNDARY_RE = re.compile(r"\.[A-Za-z0-9_-]+")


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


def extract_initial_targets(user_text: str, first_tool_calls: list[dict[str, Any]] | None = None) -> list[str]:
    """Extract and normalize target identifiers from user request and first tool call arguments.

    Supports '#cfg', 'id cfg', 'id=cfg', 'id="cfg"', 'id 为 cfg', '.card', 'class foo', etc.
    """
    targets: list[str] = []

    def _add(raw_val: str) -> None:
        norm = normalize_target_id(raw_val)
        if norm and norm != "page" and norm not in targets and len(targets) < 12:
            targets.append(norm[:120])

    text = str(user_text or "")
    for m in _NATURAL_ID_RE.finditer(text):
        _add(f"#{m.group(1)}")
    for m in _NATURAL_CLASS_RE.finditer(text):
        _add(f".{m.group(1)}")
    for match in _TARGET_TOKEN_RE.findall(text):
        cleaned = match.strip("`「」\"").strip()
        if cleaned:
            _add(cleaned)

    for tc in first_tool_calls or ():
        if not isinstance(tc, dict):
            continue
        fn_name = str((tc.get("function") or {}).get("name") or "")
        # Ignore skill/meta tool arguments as DOM targets.
        if fn_name in {"skill_read", "tool_search", "browser_snapshot", "todo_update", "task_state_update"}:
            continue
        raw_args = (tc.get("function") or {}).get("arguments")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except (ValueError, TypeError):
                parsed = None
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = None
        if isinstance(parsed, dict):
            for key in ("selector", "targetId", "path"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    _add(val)
            raw_targets = parsed.get("targets")
            if isinstance(raw_targets, list):
                for item in raw_targets[:12]:
                    if isinstance(item, str) and item.strip():
                        _add(item)
                    elif isinstance(item, dict):
                        tval = str(item.get("selector") or item.get("id") or item.get("text") or "").strip()
                        if tval:
                            _add(tval)
    return targets[:12]


def _target_matches(criterion_target: str, fact_entry: dict[str, Any]) -> bool:
    """Strict normalized identifier matching (NO bidirectional substring matching).

    Matches when:
    - Normalized targetId equals criterion_target exactly, OR
    - criterion_target is an #id / .class token present as an exact CSS token in entry's targetId, OR
    - criterion_target is explicitly listed in entry['coveredTargets'] (shared root-cause evidence).
    """
    ct = normalize_target_id(criterion_target)
    if not ct or ct == "page":
        return False
    et = normalize_target_id(str(fact_entry.get("targetId") or fact_entry.get("target") or ""))
    if et == ct:
        return True
    covered = fact_entry.get("coveredTargets")
    if isinstance(covered, list) and ct in {normalize_target_id(str(x)) for x in covered if isinstance(x, str)}:
        return True
    if ct.startswith("#"):
        if ct in {tok.lower() for tok in _CSS_ID_BOUNDARY_RE.findall(et)}:
            return True
    elif ct.startswith("."):
        if ct in {tok.lower() for tok in _CSS_CLASS_BOUNDARY_RE.findall(et)}:
            return True
    return False


def _is_active_fact(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("status", "active") == "active"


def _is_unmatched_location_fact(entry: dict[str, Any]) -> bool:
    if str(entry.get("attribute") or "") != "matched":
        return False
    val = entry.get("value")
    if val is False:
        return True
    if isinstance(val, dict) and val.get("matched") is False:
        return True
    return False


def ensure_convergence_state(run: dict) -> dict[str, Any]:
    """Ensure run['convergenceState'] exists with unified evidence-driven fields."""
    state = run.get("convergenceState")
    if isinstance(state, dict):
        state.setdefault("targets", [])
        state.setdefault("resolvedTargets", [])
        state.setdefault("unmatchedTargets", [])
        state.setdefault("completionCriteria", [])
        state.setdefault("evidenceRefs", [])
        state.setdefault("openItems", [])
        state.setdefault("conflicts", [])
        state.setdefault("needsCausalEvidence", False)
        state.setdefault("phase", "investigating")
        state.setdefault("evidenceSufficient", False)
        state.setdefault("convergenceReason", None)
        state.setdefault("completionOutcome", None)
        state.setdefault("lastDecision", None)
        state.setdefault("postSufficientExtraCalls", 0)
        return state
    state = {
        "version": 3,
        "goal": str(run.get("userGoal") or (run.get("taskState") or {}).get("goal") or "").strip()[:500],
        "bootstrapped": False,
        "needsCausalEvidence": False,
        "targets": [],
        "resolvedTargets": [],
        "unmatchedTargets": [],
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


def _needs_causal_evidence(goal: str, run: dict) -> bool:
    """Return True when the user asks a read-only causal/diagnostic question without explicit multi-step work."""
    if run.get("todos") or run.get("deliverables") or run.get("plan"):
        return False
    if not _DIAGNOSIS_HINT_RE.search(goal):
        return False
    if _EXPLICIT_FIX_RE.search(goal) and not _READONLY_GUARD_RE.search(goal):
        return False
    return True


def _build_initial_criteria(targets: list[str], run: dict, *, needs_causal_evidence: bool) -> list[dict[str, Any]]:
    criteria: list[dict[str, Any]] = []
    for req in run.get("taskRequirements") or []:
        if not isinstance(req, dict):
            continue
        criteria.append({
            "id": str(req.get("id") or f"crit-{len(criteria) + 1}"),
            "kind": "requirement",
            "description": str(req.get("description") or req.get("kind") or "完成任务要求"),
            "target": normalize_target_id(str(req.get("resourceId") or "")) if req.get("resourceId") else "",
            "required": bool(req.get("required", True)),
            "status": "satisfied" if req.get("status") == "fulfilled" and not req.get("evidenceStale") else "pending",
            "evidenceRefs": list(req.get("evidenceRefs") or []),
        })
    if criteria:
        return criteria

    if needs_causal_evidence:
        if targets:
            for tgt in targets[:8]:
                criteria.append({
                    "id": f"locate:{tgt}",
                    "kind": "locate",
                    "description": f"定位目标 {tgt}（实际匹配到目标元素）",
                    "target": tgt,
                    "required": True,
                    "status": "pending",
                    "evidenceRefs": [],
                })
        else:
            # No target identified yet -> keep pending location state (NEVER default to 'page').
            criteria.append({
                "id": "locate:pending",
                "kind": "locate_pending",
                "description": "定位问题涉及的具体目标元素或数据源",
                "target": "",
                "required": True,
                "status": "pending",
                "evidenceRefs": [],
            })
        criteria.append({
            "id": "confirm_symptom",
            "kind": "symptom",
            "description": "确认异常现象（元素位置、尺寸、父容器布局或错误状态）",
            "target": "*",
            "required": True,
            "status": "pending",
            "evidenceRefs": [],
        })
        criteria.append({
            "id": "confirm_cause",
            "kind": "cause",
            "description": "确认根因（生效样式、规则来源、约束关系或错误根源）",
            "target": "*",
            "required": True,
            "status": "pending",
            "evidenceRefs": [],
        })
        criteria.append({
            "id": "verify_conclusion",
            "kind": "verification",
            "description": "验证结论（计算结果或独立交叉证据支持根因）",
            "target": "*",
            "required": True,
            "status": "pending",
            "evidenceRefs": [],
        })
    return criteria


def bootstrap_convergence_state(
    run: dict,
    *,
    user_text: str,
    first_tool_calls: list[dict[str, Any]] | None = None,
    settings: dict | None = None,
) -> dict[str, Any]:
    """Initialize unified convergence state on the first normal model decision (zero extra LLM calls)."""
    state = ensure_convergence_state(run)
    if not is_v3_feature_enabled(settings, "taskConvergence", True):
        return state
    if state.get("bootstrapped"):
        return state

    goal = str(user_text or state.get("goal") or "").strip()[:500]
    targets = extract_initial_targets(goal, first_tool_calls)
    causal = _needs_causal_evidence(goal, run)
    state["goal"] = goal
    state["targets"] = targets
    state["needsCausalEvidence"] = causal
    state["bootstrapped"] = True

    criteria = _build_initial_criteria(targets, run, needs_causal_evidence=causal)
    state["completionCriteria"] = criteria
    state["openItems"] = [c["description"] for c in criteria if c.get("required") and c.get("status") != "satisfied"]
    return state


def _collect_active_facts(fact_ledger: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in fact_ledger.values() if _is_active_fact(entry)]


def _refs_for_entries(entries: list[dict[str, Any]]) -> list[str]:
    refs: list[str] = []
    for e in entries:
        for ref in e.get("evidenceRefs") or []:
            if isinstance(ref, str) and ref and ref not in refs:
                refs.append(ref)
    return refs


def _evaluate_criteria(
    state: dict[str, Any],
    active_facts: list[dict[str, Any]],
) -> tuple[bool, bool]:
    """Evaluate locate / symptom / cause / verification criteria strictly against active facts.

    Returns (targets_resolved, evidence_is_current).
    """
    targets: list[str] = list(state.get("targets") or [])
    criteria: list[dict[str, Any]] = state.get("completionCriteria") or []

    discovered_targets: list[str] = []
    for entry in active_facts:
        role = str(entry.get("evidenceRole") or infer_evidence_role(str(entry.get("attribute") or ""), target=str(entry.get("targetId") or "page")))
        et = normalize_target_id(str(entry.get("targetId") or entry.get("target") or "page"))
        if role in {"location", "symptom", "cause", "verification"} and et != "page" and not _is_unmatched_location_fact(entry):
            if et not in discovered_targets:
                discovered_targets.append(et)

    effective_targets = targets if targets else discovered_targets
    resolved_targets: list[str] = []
    unmatched_targets: list[str] = []

    for tgt in effective_targets:
        matching_entries = [e for e in active_facts if _target_matches(tgt, e)]
        has_matched_true = False
        has_matched_false = False
        for e in matching_entries:
            attr = str(e.get("attribute") or "")
            role = str(e.get("evidenceRole") or infer_evidence_role(attr, target=tgt))
            if _is_unmatched_location_fact(e):
                has_matched_false = True
                continue
            if attr == "matched":
                val = e.get("value")
                if val is True or (isinstance(val, dict) and val.get("matched") is True):
                    has_matched_true = True
            elif role in {"location", "symptom", "cause", "verification"}:
                has_matched_true = True
        if has_matched_true:
            resolved_targets.append(tgt)
        elif has_matched_false:
            unmatched_targets.append(tgt)

    state["resolvedTargets"] = resolved_targets
    state["unmatchedTargets"] = unmatched_targets
    targets_resolved = bool(effective_targets) and len(resolved_targets) == len(effective_targets)

    for crit in criteria:
        if not isinstance(crit, dict):
            continue
        kind = str(crit.get("kind") or "")
        if kind == "requirement":
            continue

        if kind == "locate":
            tgt = str(crit.get("target") or "")
            loc_entries = [
                e for e in active_facts
                if _target_matches(tgt, e)
                and not _is_unmatched_location_fact(e)
                and str(e.get("evidenceRole") or "") in {"location", "symptom", "cause", "verification"}
            ]
            if tgt in resolved_targets and loc_entries:
                crit["status"] = "satisfied"
                crit["evidenceRefs"] = _refs_for_entries(loc_entries)
            else:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
        elif kind == "locate_pending":
            if discovered_targets:
                loc_entries = [
                    e for e in active_facts
                    if any(_target_matches(t, e) for t in discovered_targets)
                    and not _is_unmatched_location_fact(e)
                ]
                crit["status"] = "satisfied"
                crit["evidenceRefs"] = _refs_for_entries(loc_entries)
            else:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
        elif kind == "symptom":
            if not targets_resolved:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
                continue
            symptom_entries: list[dict[str, Any]] = []
            all_covered = True
            for tgt in effective_targets:
                t_sym = [
                    e for e in active_facts
                    if _target_matches(tgt, e)
                    and str(e.get("evidenceRole") or "") in {"symptom", "cause"}
                    and not _is_unmatched_location_fact(e)
                ]
                if not t_sym:
                    all_covered = False
                    break
                symptom_entries.extend(t_sym)
            if all_covered and symptom_entries:
                crit["status"] = "satisfied"
                crit["evidenceRefs"] = _refs_for_entries(symptom_entries)
            else:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
        elif kind == "cause":
            if not targets_resolved:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
                continue
            cause_entries: list[dict[str, Any]] = []
            all_covered = True
            for tgt in effective_targets:
                t_cause = [
                    e for e in active_facts
                    if _target_matches(tgt, e)
                    and str(e.get("evidenceRole") or "") == "cause"
                ]
                if not t_cause:
                    all_covered = False
                    break
                cause_entries.extend(t_cause)
            if all_covered and cause_entries:
                crit["status"] = "satisfied"
                crit["evidenceRefs"] = _refs_for_entries(cause_entries)
            else:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
        elif kind == "verification":
            if not targets_resolved:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []
                continue
            ver_entries = [
                e for e in active_facts
                if str(e.get("evidenceRole") or "") == "verification"
                and (not effective_targets or any(_target_matches(t, e) for t in effective_targets) or str(e.get("targetId") or "") == "page")
            ]
            if not ver_entries:
                corroborated_all = True
                chain_entries: list[dict[str, Any]] = []
                for tgt in effective_targets:
                    t_facts = [e for e in active_facts if _target_matches(tgt, e)]
                    has_multi_src = any(len(e.get("sources") or []) >= 2 for e in t_facts if str(e.get("evidenceRole") or "") in {"cause", "symptom"})
                    has_rule = any(str(e.get("attribute") or "") in {"matchedRules", "styleSources"} for e in t_facts)
                    has_style = any(str(e.get("attribute") or "").startswith(("style.", "declared.")) for e in t_facts)
                    has_geom = any(str(e.get("attribute") or "") in {"box", "geometry", "ancestors", "parentLayout"} for e in t_facts)
                    if has_multi_src or (has_rule and (has_style or has_geom)):
                        chain_entries.extend(t_facts)
                    else:
                        corroborated_all = False
                        break
                if corroborated_all and chain_entries:
                    ver_entries = chain_entries
            if ver_entries:
                crit["status"] = "satisfied"
                crit["evidenceRefs"] = _refs_for_entries(ver_entries)
            else:
                crit["status"] = "pending"
                crit["evidenceRefs"] = []

    evidence_is_current = bool(active_facts)
    return targets_resolved, evidence_is_current


def goal_verified(
    *,
    has_unresolved_conflicts: bool,
    has_uncertain_actions: bool,
    has_pending_required_work: bool,
    has_missing_deliverables: bool,
    has_explicit_criteria: bool,
    criteria_verified: bool,
    requires_external_evidence: bool,
    has_relevant_valid_evidence: bool,
    model_finished: bool,
    last_failed: bool,
) -> bool:
    """Universal objective completion check (V3 Section 4.5)."""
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
    if requires_external_evidence:
        return model_finished and has_relevant_valid_evidence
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
    """Single unified convergence decision entry (V3 Section 4.4).

    Never depends on task.type, task.complexity, task.budget_profile, or task.upgrade_reason.
    """
    state = ensure_convergence_state(run)
    if not is_v3_feature_enabled(settings, "taskConvergence", True):
        dec = ConvergenceDecision(action="continue", reason="disabled", evidence_sufficient=False)
        return {"shouldConverge": False, "phase": state.get("phase", "investigating"), "reason": None, "decision": dec.to_dict()}

    metrics = ensure_v3_metrics(run)

    # Track extra calls made AFTER evidence was already declared sufficient.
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

    # Sync explicit taskRequirements into completionCriteria
    reqs_by_id = {
        str(r.get("id") or ""): r
        for r in (run.get("taskRequirements") or [])
        if isinstance(r, dict) and r.get("id")
    }
    criteria = state.get("completionCriteria") or []
    for crit in criteria:
        if not isinstance(crit, dict):
            continue
        cid = str(crit.get("id") or "")
        if cid in reqs_by_id:
            req = reqs_by_id[cid]
            crit["status"] = "satisfied" if req.get("status") == "fulfilled" and not req.get("evidenceStale") else "pending"
            crit["evidenceRefs"] = list(req.get("evidenceRefs") or [])

    targets_resolved, evidence_is_current = _evaluate_criteria(state, active_facts)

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
        isinstance(r, dict) and r.get("required", True) and r.get("status") != "fulfilled"
        for r in (run.get("taskRequirements") or [])
    )
    has_pending_required_work = has_pending_todos or has_unfulfilled_reqs
    has_explicit_criteria = bool(criteria)
    # Require non-page, non-skill active facts for external evidence verification
    has_relevant_valid_evidence = any(
        not _is_unmatched_location_fact(e)
        and str(e.get("evidenceRole") or "") != "environment"
        and not set(e.get("sources") or ()).issubset({"skill_read"})
        for e in active_facts
    )
    all_required_criteria_satisfied = bool(criteria) and not open_items and not has_unfulfilled_reqs
    # Explicit criteria with diagnosis/locate rules require targets_resolved; requirement-only criteria do not need DOM targets.
    has_locate_or_diag = any(
        isinstance(c, dict) and c.get("kind") in {"locate", "locate_pending", "symptom", "cause", "verification"}
        for c in criteria
    )
    criteria_verified = (
        all_required_criteria_satisfied
        and evidence_is_current
        and (targets_resolved if has_locate_or_diag else True)
    )
    requires_external_evidence = bool(state.get("needsCausalEvidence"))

    can_complete = goal_verified(
        has_unresolved_conflicts=bool(raw_conflicts),
        has_uncertain_actions=has_uncertain,
        has_pending_required_work=has_pending_required_work,
        has_missing_deliverables=has_missing_deliverables,
        has_explicit_criteria=has_explicit_criteria,
        criteria_verified=criteria_verified,
        requires_external_evidence=requires_external_evidence,
        has_relevant_valid_evidence=has_relevant_valid_evidence,
        model_finished=model_finished,
        last_failed=last_failed,
    )

    is_resource_exhausted = bool(resource_exhausted or budget_exhausted)
    is_viable = bool(has_viable_action and has_viable_strategy)
    ig_state = run.get("infoGainState") if isinstance(run.get("infoGainState"), dict) else {}
    no_gain_streak = int(
        (info_gain_report or {}).get("consecutiveNoGainRounds")
        if isinstance(info_gain_report, dict) and "consecutiveNoGainRounds" in info_gain_report
        else ig_state.get("consecutiveNoGainRounds") or 0
    )
    is_waiting = bool(waiting or (isinstance(info_gain_report, dict) and info_gain_report.get("progressKind") == "waiting"))
    untried_valid_path = bool(has_untried_valid_path) if has_untried_valid_path is not None else is_viable

    # Unified V3 decision tree (Section 4.4)
    decision: ConvergenceDecision

    if can_complete:
        state["evidenceSufficient"] = True
        state["phase"] = "ready_to_answer"
        state["convergenceReason"] = "evidence_sufficient"
        state["completionOutcome"] = "complete"
        if state.get("sufficientAtMs") is None and elapsed_ms is not None:
            state["sufficientAtMs"] = int(max(0, elapsed_ms))
        if metrics.get("timeToSufficientEvidenceMs") is None and elapsed_ms is not None:
            metrics["timeToSufficientEvidenceMs"] = int(max(0, elapsed_ms))
        metrics["convergenceReason"] = "evidence_sufficient"
        decision = ConvergenceDecision(
            action="finalize_success",
            reason="evidence_sufficient",
            evidence_sufficient=True,
            open_items=[],
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason="已收集全部必要证据并完成验证，进入最终回答阶段",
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
            open_items=open_items or ["部分必要证据尚未补齐"],
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason=budget_reason_text or "执行资源已到达上限，部分证据尚未补齐，请输出已验证结论及缺口",
        )
    elif run.get("browserBlock"):
        decision = ConvergenceDecision(
            action="request_input",
            reason="browser_block_user_input_required",
            evidence_sufficient=False,
            open_items=open_items or ["等待用户处理浏览器接管或登录/验证"],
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
    elif not is_viable:
        state["evidenceSufficient"] = False
        state["phase"] = "ready_to_answer"
        state["convergenceReason"] = "no_viable_strategy"
        state["completionOutcome"] = "partial"
        metrics["convergenceReason"] = "no_viable_strategy"
        decision = ConvergenceDecision(
            action="finalize_partial",
            reason="no_viable_strategy",
            evidence_sufficient=False,
            open_items=open_items or ["无可行替代取证策略"],
            evidence_refs=list(state["evidenceRefs"]),
            soft_land_reason="无可行替代取证策略，请如实输出已验证结论与缺口",
        )
    elif no_gain_streak >= 3:
        # Even when unresolved conflicts exist, no-gain intervention still applies (V3 Section 4.3).
        # Round 3: attempt strategy switch if any viable/untried path exists.
        # Round >=4: re-evaluate remaining paths; if no untried valid path remains -> finalize_partial.
        if no_gain_streak >= 4 and not untried_valid_path:
            state["evidenceSufficient"] = False
            state["phase"] = "ready_to_answer"
            reason_code = "no_info_gain_converged"
            state["convergenceReason"] = reason_code
            state["completionOutcome"] = "partial"
            metrics["convergenceReason"] = reason_code
            conflict_note = (
                [f"存在无法消解的证据冲突：{raw_conflicts[0].get('target')}.{raw_conflicts[0].get('attribute')}"]
                if raw_conflicts
                else []
            )
            decision = ConvergenceDecision(
                action="finalize_partial",
                reason=reason_code,
                evidence_sufficient=False,
                open_items=open_items or conflict_note or ["连续多轮无有效目标推进，必要证据尚未补齐"],
                evidence_refs=list(state["evidenceRefs"]),
                soft_land_reason="连续多轮未取得有效进展且无未尝试的有效路径，请如实输出已证实结论与未解决缺口",
            )
        elif untried_valid_path or no_gain_streak == 3:
            state["phase"] = "verifying_conflict" if raw_conflicts else "investigating"
            state["evidenceSufficient"] = False
            if isinstance(ig_state, dict):
                ig_state["strategySwitchCount"] = int(ig_state.get("strategySwitchCount") or 0) + 1
            decision = ConvergenceDecision(
                action="change_strategy",
                reason="no_info_gain_switch_strategy",
                evidence_sufficient=False,
                open_items=open_items,
                evidence_refs=list(state["evidenceRefs"]),
            )
        else:
            state["evidenceSufficient"] = False
            state["phase"] = "ready_to_answer"
            reason_code = "strategy_exhausted" if int(ig_state.get("strategySwitchCount") or 0) > 0 else "no_viable_strategy"
            state["convergenceReason"] = reason_code
            state["completionOutcome"] = "partial"
            metrics["convergenceReason"] = reason_code
            decision = ConvergenceDecision(
                action="finalize_partial",
                reason=reason_code,
                evidence_sufficient=False,
                open_items=open_items or ["无未尝试的有效替代路径"],
                evidence_refs=list(state["evidenceRefs"]),
                soft_land_reason="已尝试可用路径但仍未取得有效进展，请如实输出已验证结论与缺口",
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
                "请执行一次针对性权威验证（优先使用 browser_inspect）以确认真实状态。"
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
        legacy_converge = bool(state.get("needsCausalEvidence")) and len(fact_ledger) >= 2 and not raw_conflicts and not last_failed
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
    """Build an enriched convergence snapshot for TaskSnapshot and post-compaction recovery."""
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

    return {
        "goal": state.get("goal") or run.get("userGoal") or "",
        "phase": state.get("phase"),
        "targets": (state.get("targets") or [])[:8],
        "resolvedTargets": (state.get("resolvedTargets") or [])[:8],
        "unmatchedTargets": (state.get("unmatchedTargets") or [])[:8],
        "evidenceSufficient": bool(state.get("evidenceSufficient")),
        "satisfiedCriteria": satisfied_criteria,
        "unsatisfiedCriteria": unsatisfied_criteria,
        "openItems": (state.get("openItems") or [])[:6],
        "activeFacts": active_facts,
        "unresolvedConflicts": unresolved_conflicts,
        "conflictsCount": len(unresolved_conflicts),
        "failedStrategies": failed_strategies,
        **({"progressByScope": progress_by_scope} if progress_by_scope else {}),
        **({"remainingBudget": remaining_budget} if remaining_budget else {}),
        **({"convergenceReason": state["convergenceReason"]} if state.get("convergenceReason") else {}),
        **({"completionOutcome": state["completionOutcome"]} if state.get("completionOutcome") else {}),
    }
