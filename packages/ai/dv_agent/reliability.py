"""Bounded recovery advice and evidence accounting for a single run."""

import time

from .capability_contracts import ensure_v3_metrics

VALID_EVIDENCE_METHODS = frozenset({"execution", "state", "visual", "structure", "test", "citation", "artifact"})

_METHOD_SUPPORTED_CLAIMS = {
    "execution": frozenset({"execution", "invoked", "applied"}),
    "state": frozenset({"state", "readback", "value"}),
    "visual": frozenset({"visual", "appearance", "layout"}),
    "structure": frozenset({"structure", "schema", "dom", "ast"}),
    "test": frozenset({"test", "behavior", "regression"}),
    "citation": frozenset({"citation", "source", "quote"}),
    "artifact": frozenset({"artifact", "file", "content"}),
}


def record_evidence(
    run: dict,
    *,
    evidence_id: str,
    resource_id: str,
    method: str,
    claims: list[str] | tuple[str, ...],
    source_call_id: str,
    version: str | None = None,
    timestamp: int | None = None,
) -> dict:
    """Record a dimension-scoped Evidence entry on run['evidenceRecords']."""
    norm_method = str(method or "execution").strip().lower()
    if norm_method not in VALID_EVIDENCE_METHODS:
        norm_method = "execution"
    allowed_claims = _METHOD_SUPPORTED_CLAIMS[norm_method]
    clean_claims = [
        str(c).strip()
        for c in (claims or ())
        if isinstance(c, str) and c.strip()
    ][:12]
    entry = {
        "id": str(evidence_id or "").strip() or f"ev:{source_call_id}:{norm_method}",
        "resourceId": str(resource_id or "").strip() or "run",
        **({"version": str(version).strip()} if version is not None and str(version).strip() else {}),
        "method": norm_method,
        "supportedDimensions": sorted(allowed_claims),
        "claims": clean_claims,
        "sourceCallId": str(source_call_id or "").strip(),
        "timestamp": int(timestamp if timestamp is not None else time.time() * 1000),
    }
    records = run.setdefault("evidenceRecords", [])
    if isinstance(records, list):
        existing = next((r for r in records if isinstance(r, dict) and r.get("id") == entry["id"]), None)
        if existing is not None:
            existing.update(entry)
        else:
            records.append(entry)
            if len(records) > 120:
                del records[:-120]
    return entry


def evidence_supports_dimension(evidence: dict, required_dimension: str) -> bool:
    """Check whether an Evidence record can legitimately prove the requested dimension (no cross-dimension substitution)."""
    if not isinstance(evidence, dict):
        return False
    method = str(evidence.get("method") or "").strip().lower()
    dim = str(required_dimension or "").strip().lower()
    if not method or not dim:
        return False
    supported = _METHOD_SUPPORTED_CLAIMS.get(method, frozenset())
    return dim == method or dim in supported


def recovery(code, dispatched, uncertain):
    phase = "dispatched" if dispatched else "before_execution"
    if uncertain:
        category, action = "unknown_effect", "verify_outcome"
    elif code in {"CAPABILITY_CONSTRAINT_UNSATISFIED", "FALLBACK_EVIDENCE_REQUIRED", "CAPABILITY_UNAVAILABLE"}:
        category, action = "capability_contract", "use_preferred_or_collect_evidence"
    elif code in {"WEB_TARGET_BLOCKED", "WEB_SOURCE_OUT_OF_SCOPE", "WEB_REDIRECT_OUT_OF_SCOPE", "WEB_TARGET_RETRY_EXHAUSTED"}:
        category, action = "web_access", "use_authorized_source"
    elif code == "WEB_TARGET_RATE_LIMITED":
        category, action = "web_access", "wait"
    elif code == "BROWSER_TAB_PROTECTED":
        category, action = "page_control", "use_background_tab"
    elif code in {"TOOL_NOT_ALLOWED", "WEB_AUTH_DENIED", "BROWSER_OP_AUTH_DENIED", "EVAL_TAB_FORBIDDEN", "PERMISSION_DENIED"}:
        category, action = "permission", "request_access"
    elif code in {"EVAL_STALE_REFERENCE", "EVAL_CROSS_FRAME", "EVAL_STALE_CONTEXT", "STALE_REFERENCE", "EVAL_CONTEXT_LOST", "STALE_PAGE_REVISION", "STALE_PAGE_ORIGIN", "STALE_PROFILE_CONTEXT"}:
        category, action = "page_changed", "read_page"
    elif code in {"EVAL_BUSY", "CDP_BUSY"}:
        category, action = "busy", "wait"
    elif "TIMEOUT" in code:
        category, action = "timeout", "check_state"
    elif code in {"WEB_NETWORK_ERROR", "NETWORK_ERROR", "ECONNRESET", "WEB_FETCH_FAILED"}:
        category, action = "network", "retry_with_backoff"
    else:
        category, action = "failed", "review_input"
    return dict(category=category, phase=phase, nextAction=action, retryable=category == "network")


def source_key(item):
    return item["url"].partition("#")[0], " ".join(item.get("excerpt","").split())


def source_index(records):
    unique = {}
    variants = {}
    for item in records.values():
        url, excerpt = source_key(item)
        unique.setdefault((url, excerpt), item)
        variants.setdefault(url, set()).add(excerpt)
    return [{**item, "changed": len(variants[url]) > 1}
            for (url, _), item in unique.items()]


def completion_record(run, pending, missing, chat=None):
    notes = run.get("taskState") or {}
    goal = str(notes.get("goal") or "").strip()
    if not goal and isinstance(chat, dict):
        run_id = run.get("runId")
        start_idx = run.get("messageStartIndex")
        msgs = chat.get("messages") or []
        if isinstance(start_idx, int) and 0 <= start_idx < len(msgs) and msgs[start_idx].get("role") == "user":
            goal = str(msgs[start_idx].get("content") or "").strip()
        if not goal and run_id:
            for msg in msgs:
                if msg.get("role") == "user" and msg.get("runId") == run_id:
                    goal = str(msg.get("content") or "").strip()
                    break

    raw_reqs = run.get("taskRequirements") if isinstance(run.get("taskRequirements"), list) else []
    requirements_summary = []
    unfulfilled_required = []
    stale_required = []
    evidence_refs = []
    for req in raw_reqs:
        if not isinstance(req, dict):
            continue
        is_req = bool(req.get("required", True))
        status = str(req.get("status") or "pending")
        is_stale = bool(req.get("evidenceStale"))
        refs = [str(r) for r in (req.get("evidenceRefs") or []) if isinstance(r, str) and r.strip()]
        for r in refs:
            if r not in evidence_refs:
                evidence_refs.append(r)
        ver = req.get("verification") if isinstance(req.get("verification"), dict) else None
        requirements_summary.append({
            "id": str(req.get("id") or ""),
            "kind": str(req.get("kind") or ""),
            "required": is_req,
            "status": status,
            **({"stale": True} if is_stale else {}),
            **({"verificationMethod": ver.get("method")} if ver and ver.get("method") else {}),
            **({"evidenceRefs": refs} if refs else {}),
        })
        if is_req and status != "fulfilled":
            unfulfilled_required.append(str(req.get("description") or req.get("id") or req.get("kind") or ""))
        if is_req and is_stale:
            stale_required.append(str(req.get("id") or ""))

    unresolved_uncertain = bool(run.get("unresolvedUncertainActions"))
    facts = run.get("executionFacts") if isinstance(run.get("executionFacts"), dict) else {}
    active_blockers = [
        b for b in (facts.get("blockers") or [])
        if isinstance(b, dict) and b.get("active", True)
    ]
    has_blocker = bool(run.get("browserBlock") or active_blockers)
    missing_list = list(missing or [])
    pending_list = list(pending or [])

    # Include evidenceRecords refs in evidence_refs.
    evidence_records = [r for r in (run.get("evidenceRecords") or []) if isinstance(r, dict)]
    for rec in evidence_records:
        eid = str(rec.get("id") or "").strip()
        if eid and eid not in evidence_refs:
            evidence_refs.append(eid)

    # Check degraded deliveries from capability fallback decisions (Section 6.4).
    degraded_deliveries = [d for d in (run.get("degradedDeliveries") or []) if isinstance(d, dict)]
    degraded_issues: list[str] = []
    degraded_violates_required = False
    for deg in degraded_deliveries:
        cap_id = str(deg.get("capabilityId") or deg.get("tool") or "fallback")
        lims = [str(x) for x in (deg.get("limitations") or []) if isinstance(x, str) and x.strip()]
        tradeoffs = [str(x) for x in (deg.get("tradeoffs") or []) if isinstance(x, str) and x.strip()]
        detail_parts = lims + tradeoffs
        if detail_parts:
            degraded_issues.append(f"能力降级（{cap_id}）已知限制：{', '.join(detail_parts[:6])}")
        if deg.get("affectsRequired") is True:
            degraded_violates_required = True

    # Separate execution result from verificationStatus (Section 6.2).
    applied_mutations = [m for m in (facts.get("appliedMutations") or []) if isinstance(m, dict)]
    has_mutations = bool(applied_mutations)
    has_trusted_mutation_receipt = bool(applied_mutations) and all(
        m.get("verified") is True or m.get("trustLevel") == "host_verified"
        for m in applied_mutations
    )
    has_non_execution_evidence = any(
        str(rec.get("method") or "") in {"state", "visual", "structure", "test", "artifact", "citation"}
        for rec in evidence_records
    ) or bool(facts.get("verifiedRefs"))

    ver_reqs = [r for r in requirements_summary if r.get("required") and (r.get("kind") == "verification" or r.get("verificationMethod"))]
    fulfilled_ver_reqs = [r for r in ver_reqs if r.get("status") == "fulfilled" and not r.get("stale")]
    has_explicit_reqs = bool(requirements_summary)

    if unresolved_uncertain or stale_required:
        verification_status = "failed"
    elif ver_reqs:
        if len(fulfilled_ver_reqs) == len(ver_reqs):
            verification_status = "verified"
        elif fulfilled_ver_reqs:
            verification_status = "partial"
        else:
            verification_status = "failed"
    elif has_mutations:
        if has_trusted_mutation_receipt or has_non_execution_evidence:
            verification_status = "verified"
        else:
            verification_status = "not_planned"
    elif has_explicit_reqs:
        if not unfulfilled_required and (evidence_refs or has_non_execution_evidence):
            verification_status = "verified"
        elif unfulfilled_required:
            verification_status = "partial" if any(r.get("status") == "fulfilled" for r in requirements_summary) else "not_planned"
        else:
            verification_status = "not_required"
    else:
        verification_status = "not_required"

    can_complete = (
        not unfulfilled_required
        and not unresolved_uncertain
        and not missing_list
        and not stale_required
        and not has_blocker
        and not degraded_violates_required
    )
    remaining_issues = []
    for item in unfulfilled_required:
        remaining_issues.append(f"未满足必需任务要求：{item}")
    for item in missing_list:
        remaining_issues.append(f"缺少必需交付物：{item}")
    if unresolved_uncertain:
        remaining_issues.append("存在未核实的未知副作用操作")
    if stale_required:
        remaining_issues.append("存在已失效的必需验收证据")
    if has_blocker:
        remaining_issues.append("存在未解除的运行阻塞")
    remaining_issues.extend(degraded_issues)

    unverified = bool(
        unresolved_uncertain
        or stale_required
        or verification_status == "not_planned"
        or any(
            r.get("required") and r.get("kind") == "verification" and r.get("status") != "fulfilled"
            for r in requirements_summary
        )
    )
    explicit_outcome = run.get("executionOutcome")
    explicit_str = explicit_outcome.strip() if isinstance(explicit_outcome, str) and explicit_outcome.strip() else ""
    if explicit_str and explicit_str != "completed":
        outcome = explicit_str
        can_complete = False
    elif has_blocker:
        outcome = "blocked"
    elif degraded_violates_required:
        outcome = "partial"
    elif unverified and (has_mutations or unresolved_uncertain or stale_required or ver_reqs):
        outcome = "unverified"
    elif not can_complete or pending_list:
        outcome = "partial"
    else:
        outcome = "completed"

    metrics = ensure_v3_metrics(run)
    if ver_reqs:
        metrics["verificationCoverage"] = round(len(fulfilled_ver_reqs) / len(ver_reqs), 4)
    elif has_mutations:
        metrics["verificationCoverage"] = 1.0 if verification_status == "verified" else 0.0
    else:
        metrics["verificationCoverage"] = 1.0
    if outcome == "unverified":
        metrics["unverifiedCompletionCount"] = int(metrics.get("unverifiedCompletionCount") or 0) + 1

    return {
        "goal": goal[:500],
        "pending": pending_list,
        "missing": missing_list,
        "unverified": unverified,
        "canComplete": can_complete,
        "verificationStatus": verification_status,
        "requirements": requirements_summary,
        "remainingIssues": remaining_issues,
        "evidenceRefs": evidence_refs,
        "citations": run.get("citationCheck"),
        "outcome": outcome,
    }
