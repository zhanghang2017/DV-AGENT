"""Bounded recovery advice and evidence accounting for a single run."""



def recovery(code, dispatched, uncertain):
    phase = "dispatched" if dispatched else "before_execution"
    if uncertain:
        category, action = "unknown_effect", "verify_outcome"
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
    return {"goal": goal[:500], "pending": pending,
            "missing": missing, "unverified": bool(run.get("unresolvedUncertainActions")),
            "citations": run.get("citationCheck"), "outcome": run.get("executionOutcome", "completed")}
