"""Per-tab visual state and revision tracking."""
import copy
from typing import Any


def default_visual_state(
    profile_id: str = "",
    page_key: str = "",
    page_revision: int = 0,
    tab_id: str = "",
) -> dict:
    return {
        "active": False,
        "profileId": profile_id,
        "tabId": tab_id,
        "pageKey": page_key,
        "pageRevision": page_revision,
        "implRevision": 0,
        "fullPageVerifiedRevision": None,
        "verifiedZones": {},
        "zoneRevisions": {},
    }


def _norm_tab_id(tab_id: Any) -> str:
    return tab_id.strip() if isinstance(tab_id, str) and tab_id.strip() else ""


def get_visual_state(
    run: dict,
    tab_id: str | None = None,
    *,
    create: bool = True,
    set_current: bool = False,
) -> dict | None:
    """Resolve per-tab visualState from run['visualStates'] while keeping run['visualState'] synced."""
    if not isinstance(run, dict):
        return default_visual_state() if create else None
    norm_tab = _norm_tab_id(tab_id) or _norm_tab_id(run.get("tabId"))
    states = run.get("visualStates")
    if not isinstance(states, dict):
        if not create and not isinstance(run.get("visualState"), dict):
            return None
        states = {}
        if create:
            run["visualStates"] = states
    existing_single = run.get("visualState")
    if isinstance(existing_single, dict) and not any(v is existing_single for v in states.values()):
        existing_key = _norm_tab_id(existing_single.get("tabId")) or _norm_tab_id(run.get("tabId")) or "__default__"
        if existing_key != "__default__":
            existing_single["tabId"] = existing_key
        else:
            existing_single.setdefault("tabId", "")
        states[existing_key] = existing_single

    lookup_key = norm_tab or "__default__"
    vs = states.get(lookup_key)
    if not isinstance(vs, dict) and norm_tab and isinstance(states.get("__default__"), dict):
        default_vs = states["__default__"]
        if not _norm_tab_id(default_vs.get("tabId")):
            default_vs["tabId"] = norm_tab
            states[norm_tab] = states.pop("__default__")
            vs = default_vs
    if not isinstance(vs, dict):
        if not create:
            return None
        profile_id = ""
        if isinstance(existing_single, dict):
            profile_id = str(existing_single.get("profileId") or "")
        vs = default_visual_state(profile_id=profile_id, tab_id=norm_tab)
        states[lookup_key] = vs
    else:
        vs.setdefault("tabId", norm_tab)

    if set_current or not isinstance(run.get("visualState"), dict):
        run["visualState"] = vs
    return vs


def iter_visual_states(run: dict) -> list[dict]:
    """Return all unique per-tab visualState dicts registered on run."""
    if not isinstance(run, dict):
        return []
    result: list[dict] = []
    seen: set[int] = set()
    states = run.get("visualStates")
    if isinstance(states, dict):
        for vs in states.values():
            if isinstance(vs, dict) and id(vs) not in seen:
                seen.add(id(vs))
                result.append(vs)
    single = run.get("visualState")
    if isinstance(single, dict) and id(single) not in seen:
        seen.add(id(single))
        result.append(single)
    return result


def sync_visual_target(
    visual_state: dict,
    *,
    tab_id: str | None = None,
    page_key: str | None = None,
    page_revision: int | None = None,
) -> bool:
    """Bind or update (tabId, pageKey, pageRevision), invalidating only when identity changes."""
    if not isinstance(visual_state, dict):
        return False
    changed = False
    norm_tab = _norm_tab_id(tab_id)
    if norm_tab:
        prev_tab = _norm_tab_id(visual_state.get("tabId"))
        if prev_tab and prev_tab != norm_tab:
            changed = True
        visual_state["tabId"] = norm_tab
    if isinstance(page_key, str) and page_key:
        prev_key = str(visual_state.get("pageKey") or "")
        if prev_key and prev_key != page_key:
            changed = True
        visual_state["pageKey"] = page_key
    if page_revision is not None:
        prev_rev = visual_state.get("pageRevision")
        if prev_rev is not None and prev_rev != page_revision and (visual_state.get("pageKey") or visual_state.get("active")):
            changed = True
        visual_state["pageRevision"] = page_revision
    if changed:
        visual_state["implRevision"] = int(visual_state.get("implRevision", 0)) + 1
        visual_state["verifiedZones"] = {}
        visual_state["fullPageVerifiedRevision"] = None
    return changed


def resume_visual_state(
    prev_visual: dict | None,
    *,
    profile_id: str = "",
    page_key: str = "",
    page_revision: int = 0,
    tab_id: str = "",
) -> tuple[dict, str | None]:
    """Restore visualState only when profileId, tabId, pageKey, and pageRevision strictly match."""
    norm_tab = _norm_tab_id(tab_id)
    if not isinstance(prev_visual, dict) or not prev_visual.get("active"):
        return default_visual_state(profile_id, page_key, page_revision, tab_id=norm_tab), None
    if prev_visual.get("profileId", "") != profile_id:
        return default_visual_state(profile_id, page_key, page_revision, tab_id=norm_tab), "身份切换，已重置区域视觉验收状态"
    prev_tab = _norm_tab_id(prev_visual.get("tabId"))
    if norm_tab and prev_tab and prev_tab != norm_tab:
        return default_visual_state(profile_id, page_key, page_revision, tab_id=norm_tab), "目标标签页变化，已重置区域视觉验收状态"
    if not page_key or prev_visual.get("pageKey", "") != page_key:
        return default_visual_state(profile_id, page_key, page_revision, tab_id=norm_tab), "目标页面变化，已重置区域视觉验收状态"
    if prev_visual.get("pageRevision") != page_revision:
        return default_visual_state(profile_id, page_key, page_revision, tab_id=norm_tab), "页面已重新加载或发生外部变更，已重置区域视觉验收状态"
    restored = copy.deepcopy(prev_visual)
    restored["tabId"] = norm_tab or prev_tab
    restored.setdefault("verifiedZones", {})
    restored.setdefault("zoneRevisions", {})
    restored.setdefault("implRevision", 0)
    return restored, None


def resume_visual_states(
    prev_visual_states: dict | None,
    prev_visual_single: dict | None,
    *,
    profile_id: str = "",
    active_tab_id: str = "",
    active_page_key: str = "",
    active_page_revision: int = 0,
    live_tabs: list[dict] | None = None,
    url_key_fn: Any = None,
) -> tuple[dict[str, dict], dict]:
    """Restore per-tab visualStates using live host tab metadata; drop closed or drifted tabs."""
    norm_active = _norm_tab_id(active_tab_id)
    live_map: dict[str, dict] = {}
    if isinstance(live_tabs, list):
        for entry in live_tabs:
            if isinstance(entry, dict):
                tid = _norm_tab_id(entry.get("id"))
                if tid:
                    live_map[tid] = entry

    restored_states: dict[str, dict] = {}
    if isinstance(prev_visual_states, dict) and prev_visual_states:
        for raw_tid, prev_vs in prev_visual_states.items():
            if not isinstance(prev_vs, dict) or not prev_vs.get("active"):
                continue
            tid = _norm_tab_id(prev_vs.get("tabId")) or ("" if raw_tid == "__default__" else _norm_tab_id(raw_tid))
            if not tid:
                # Legacy unkeyed state without reliable tabId: only attempt restore on active tab
                if norm_active:
                    cand, reason = resume_visual_state(
                        prev_vs,
                        profile_id=profile_id,
                        page_key=active_page_key,
                        page_revision=active_page_revision,
                        tab_id=norm_active,
                    )
                    if reason is None and cand.get("active"):
                        restored_states[norm_active] = cand
                continue
            if tid == norm_active:
                cand, reason = resume_visual_state(
                    prev_vs,
                    profile_id=profile_id,
                    page_key=active_page_key,
                    page_revision=active_page_revision,
                    tab_id=tid,
                )
                if reason is None and cand.get("active"):
                    restored_states[tid] = cand
            elif tid in live_map:
                meta = live_map[tid]
                t_url = str(meta.get("url") or "")
                t_rev = meta.get("revision")
                t_key = url_key_fn(t_url) if callable(url_key_fn) and t_url else ""
                if t_key and isinstance(t_rev, int):
                    cand, reason = resume_visual_state(
                        prev_vs,
                        profile_id=profile_id,
                        page_key=t_key,
                        page_revision=t_rev,
                        tab_id=tid,
                    )
                    if reason is None and cand.get("active"):
                        restored_states[tid] = cand
            # Closed tabs or tabs without verifiable host identity/revision are intentionally dropped.
    elif isinstance(prev_visual_single, dict) and prev_visual_single.get("active"):
        cand, reason = resume_visual_state(
            prev_visual_single,
            profile_id=profile_id,
            page_key=active_page_key,
            page_revision=active_page_revision,
            tab_id=norm_active,
        )
        if reason is None and cand.get("active"):
            restored_states[norm_active or "__default__"] = cand

    active_key = norm_active or "__default__"
    if active_key not in restored_states:
        restored_states[active_key] = default_visual_state(
            profile_id=profile_id,
            page_key=active_page_key,
            page_revision=active_page_revision,
            tab_id=norm_active,
        )
    return restored_states, restored_states[active_key]


def invalidate_visual_state(
    visual_state: dict,
    *,
    zone_id: str | None = None,
    tab_id: str | None = None,
    page_key: str | None = None,
    page_revision: int | None = None,
) -> dict:
    """Invalidate either a single attributed zone or all zones conservatively."""
    if not isinstance(visual_state, dict):
        return default_visual_state()
    if sync_visual_target(visual_state, tab_id=tab_id, page_key=page_key, page_revision=page_revision):
        return visual_state

    if zone_id:
        zone_revs = visual_state.setdefault("zoneRevisions", {})
        zone_revs[zone_id] = int(zone_revs.get(zone_id, 0)) + 1
        verified = visual_state.get("verifiedZones")
        if isinstance(verified, dict):
            verified.pop(zone_id, None)
        visual_state["fullPageVerifiedRevision"] = None
        return visual_state

    visual_state["implRevision"] = int(visual_state.get("implRevision", 0)) + 1
    visual_state["verifiedZones"] = {}
    visual_state["fullPageVerifiedRevision"] = None
    return visual_state


def _reconcile_step_rule(todo: dict, rule: dict) -> tuple[dict, bool]:
    """Merge restored rule with current visual todo declaration; return (merged, conflicted)."""
    merged = dict(rule)
    conflict = False
    todo_tid = str(todo.get("targetId") or (f"step:{todo['id']}" if todo.get("id") else "")).strip()
    rule_tid = str(rule.get("targetId") or "").strip()
    if todo_tid and rule_tid and todo_tid != rule_tid:
        conflict = True
    for field in ("zoneId", "region", "ignoreRegions", "requireStable", "requirePreview", "previewUrl"):
        if field in todo and todo[field] is not None:
            if field in rule and rule[field] is not None and rule[field] != todo[field]:
                conflict = True
            merged[field] = copy.deepcopy(todo[field])
        elif field in rule and rule[field] is not None:
            todo.setdefault(field, copy.deepcopy(rule[field]))
    return merged, conflict


def restore_declared_checks(run: dict, previous: dict | None, profile_id: str) -> None:
    """Carry only explicit obligations from an interrupted task with a matching identity."""
    resume = previous.get("visualResume") if isinstance(previous, dict) else None
    if not isinstance(resume, dict) or (resume.get("profileId") and resume["profileId"] != profile_id):
        return
    required = [tid for tid in resume.get("requiredTargetIds") or [] if isinstance(tid, str) and tid.strip()]
    if not required:
        return
    run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": required}
    visual_todos = {
        str(t["id"]): t
        for t in (run.get("todos") or [])
        if isinstance(t, dict) and t.get("verification") == "visual" and t.get("id")
    }
    todos_by_target: dict[str, list[dict]] = {}
    for todo in visual_todos.values():
        tid = str(todo.get("targetId") or f"step:{todo['id']}").strip()
        todos_by_target.setdefault(tid, []).append(todo)

    step_rules: dict[str, dict] = {}
    rules_by_target: dict[str, list[dict]] = {}
    conflicted_steps: set[str] = set()
    conflicted_targets: set[str] = set()
    for rule in resume.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        tid = str(rule.get("targetId") or "").strip()
        if tid not in required:
            continue
        sid = str(rule.get("stepId") or "").strip()
        if sid:
            todo = visual_todos.get(sid)
            if todo is not None:
                merged, conflict = _reconcile_step_rule(todo, rule)
                step_rules[sid] = merged
                if conflict:
                    conflicted_steps.add(sid)
            else:
                step_rules[sid] = dict(rule)
                conflicted_steps.add(sid)
        rules_by_target.setdefault(tid, []).append(step_rules[sid] if sid else dict(rule))
    run["visualStepRules"] = step_rules
    run["visualRules"] = {
        tid: copy.deepcopy(items[0])
        for tid, items in rules_by_target.items()
        if len(items) == 1
    }

    targets = run["visualTargets"] = {}
    evidence = run["visualEvidence"] = {}
    resume_evidence = resume.get("evidence") or {}

    def _restore_single_evidence(key: str | None, tid: str, tab: str | None, vs: dict, *, step_id: str | None = None, expected_zone: str | None = None, expected_region=None) -> str:
        if not key or not isinstance(resume_evidence.get(key), dict):
            return "stale"
        rec = copy.deepcopy(resume_evidence[key])
        if rec.get("targetId") != tid or rec.get("tabId") != tab:
            return "stale"
        rec_step = str(rec.get("stepId") or "").strip()
        if rec_step:
            if rec_step not in visual_todos or rec_step in conflicted_steps or (step_id and rec_step != step_id):
                rec["status"] = "stale"
                evidence[key] = rec
                return "stale"
        else:
            linked_todos = todos_by_target.get(tid) or []
            if len(linked_todos) > 1 or tid in conflicted_targets:
                rec["status"] = "stale"
                evidence[key] = rec
                return "stale"
            if len(linked_todos) == 1:
                only_todo = linked_todos[0]
                if only_todo.get("id") in conflicted_steps:
                    rec["status"] = "stale"
                    evidence[key] = rec
                    return "stale"
                if only_todo.get("zoneId") and rec.get("zoneId") and rec.get("zoneId") != only_todo["zoneId"]:
                    rec["status"] = "stale"
                    evidence[key] = rec
                    return "stale"
                if only_todo.get("region") is not None and rec.get("region") != only_todo["region"]:
                    rec["status"] = "stale"
                    evidence[key] = rec
                    return "stale"
        if expected_zone and rec.get("zoneId") and rec.get("zoneId") != expected_zone:
            rec["status"] = "stale"
            evidence[key] = rec
            return "stale"
        if expected_region is not None and rec.get("region") != expected_region:
            rec["status"] = "stale"
            evidence[key] = rec
            return "stale"
        if any(rec.get(field) != vs.get(field) for field in ("pageKey", "pageRevision", "implRevision")) or (
            rec.get("zoneRevision", 0) != vs.get("zoneRevisions", {}).get(rec.get("zoneId"), 0)
        ):
            rec["status"] = "stale"
        evidence[key] = rec
        return str(rec.get("status") or "stale")

    for tid in required:
        target = (resume.get("targets") or {}).get(tid)
        if not isinstance(target, dict):
            continue
        tab = target.get("tabId")
        vs = get_visual_state(run, tab, create=False)
        if not vs or not vs.get("active"):
            continue
        restored_target = copy.deepcopy(target)
        targets[tid] = restored_target
        step_scopes = restored_target.get("stepScopes")
        if isinstance(step_scopes, dict) and step_scopes:
            statuses: list[str] = []
            for sid, scope in step_scopes.items():
                if not isinstance(scope, dict):
                    continue
                st = _restore_single_evidence(
                    scope.get("evidenceRef"),
                    tid,
                    tab,
                    vs,
                    step_id=str(sid),
                    expected_zone=scope.get("zoneId"),
                    expected_region=scope.get("region"),
                )
                scope["status"] = st
                statuses.append(st)
            if statuses and all(s == "verified" for s in statuses):
                restored_target["status"] = "verified"
            elif any(s == "failed" for s in statuses):
                restored_target["status"] = "failed"
            else:
                restored_target["status"] = "stale"
        else:
            st = _restore_single_evidence(restored_target.get("evidenceRef"), tid, tab, vs)
            if st != "verified":
                restored_target["status"] = st if st in ("stale", "failed") else "stale"
    for rec in evidence.values():
        if isinstance(rec, dict) and rec.get("status") == "stale":
            sid = str(rec.get("stepId") or "").strip()
            if sid and sid in visual_todos and visual_todos[sid].get("verificationStatus") == "verified":
                visual_todos[sid]["verificationStatus"] = "stale"
