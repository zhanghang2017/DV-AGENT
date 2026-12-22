"""Visual state management and proportional letterbox image comparison."""
import base64
import copy
import io
from typing import Any
from PIL import Image, ImageChops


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


def validate_visual_evidence(
    run: dict,
    ev: dict | None,
    *,
    expected_zone: str | None = None,
    expected_tab_id: str | None = None,
    expected_step_id: str | None = None,
    expected_target_kind: str | None = None,
    req_ref_id: str | None = None,
    req_ref_ver: str | None = None,
    image_store: dict | None = None,
    live_tab_state: dict | None = None,
) -> tuple[bool, str, dict | None]:
    """Single authoritative validator for VisualEvidence across verification_submit, todo_update, and completion gate."""
    if not isinstance(ev, dict) or ev.get("status") != "compared":
        return False, "不可使用 unverified 或失败的比较证据提交验收", None
    run_id = str(run.get("runId") or "").strip()
    ev_run_id = str(ev.get("runId") or "").strip()
    if run_id and ev_run_id and ev_run_id != run_id:
        return False, "视觉对比证据属于其他任务，请重新对比", None

    req_tab = _norm_tab_id(expected_tab_id)
    ev_tab = _norm_tab_id(ev.get("tabId"))
    target_tab_id = req_tab or ev_tab or _norm_tab_id(run.get("tabId"))
    vs = get_visual_state(run, target_tab_id or None, create=False)
    if not isinstance(vs, dict):
        return False, "当前缺少活跃的 visualState", None

    if isinstance(live_tab_state, dict):
        live_profile = str(live_tab_state.get("profileId") or "")
        vs_profile_live = str(vs.get("profileId") or "")
        if live_profile and vs_profile_live and live_profile != vs_profile_live:
            invalidate_visual_state(vs, tab_id=target_tab_id or None)
            mark_visual_evidence_stale(run, tab_id=target_tab_id or None)
            reopen_stale_visual_todos(run, tab_id=target_tab_id or None)
            return False, "目标标签页所属用户身份已切换，原视觉对比证据已失效", vs
        if live_tab_state.get("closed") is True or live_tab_state.get("exists") is False:
            invalidate_visual_state(vs, tab_id=target_tab_id or None)
            mark_visual_evidence_stale(run, tab_id=target_tab_id or None)
            reopen_stale_visual_todos(run, tab_id=target_tab_id or None)
            return False, "目标标签页已关闭，原视觉对比证据已失效", vs
        if live_tab_state.get("accessible") is False:
            invalidate_visual_state(vs, tab_id=target_tab_id or None)
            mark_visual_evidence_stale(run, tab_id=target_tab_id or None)
            reopen_stale_visual_todos(run, tab_id=target_tab_id or None)
            return False, "目标标签页已失去访问授权，原视觉对比证据已失效", vs
        live_page_key = str(live_tab_state.get("pageKey") or "")
        raw_live_rev = live_tab_state.get("pageRevision") if "pageRevision" in live_tab_state else live_tab_state.get("revision")
        live_rev = raw_live_rev if isinstance(raw_live_rev, int) else None
        if sync_visual_target(vs, tab_id=target_tab_id or None, page_key=live_page_key or None, page_revision=live_rev):
            mark_visual_evidence_stale(run, tab_id=target_tab_id or None)
            reopen_stale_visual_todos(run, tab_id=target_tab_id or None)
            return False, "页面在对比后已刷新或发生导航变化，旧视觉证据已失效，请重新对比", vs

    vs_profile = str(vs.get("profileId") or "")
    ev_profile = str(ev.get("profileId") or "")
    if vs_profile and ev_profile and ev_profile != vs_profile:
        return False, "视觉对比证据来自其他用户身份，请重新对比", vs

    vs_tab = _norm_tab_id(vs.get("tabId"))
    if (req_tab and ev_tab and ev_tab != req_tab) or (ev_tab != vs_tab):
        return False, "视觉对比证据来自其他标签页，请重新对比", vs

    if not ev.get("pageKey") or not vs.get("pageKey") or ev.get("pageKey") != vs.get("pageKey") or ev.get("pageRevision") != vs.get("pageRevision"):
        return False, "视觉对比证据来自其他页面或已过期的页面版本，请重新对比", vs

    if ev.get("implRevision") != vs.get("implRevision"):
        return False, "页面已发生修改（implRevision 已变化），请重新调用 browser_visual_compare 对比后再提交验收", vs

    ev_zone = str(ev.get("zoneId") or "__full_page__").strip() or "__full_page__"
    if expected_zone is not None:
        norm_expected_zone = str(expected_zone).strip() or "__full_page__"
        if ev_zone != norm_expected_zone:
            return False, f"视觉对比证据所属区域（{ev_zone}）与当前验收区域（{norm_expected_zone}）不一致，请重新对比", vs
    if ev_zone != "__full_page__":
        cur_zone_rev = (vs.get("zoneRevisions") or {}).get(ev_zone, 0)
        if ev.get("zoneRevision") != cur_zone_rev:
            return False, "该区域在对比后已发生修改，请重新调用 browser_visual_compare 对比", vs

    if expected_step_id:
        ev_step = str(ev.get("stepId") or "").strip()
        if ev_step and ev_step != expected_step_id:
            return False, f"视觉对比证据绑定的步骤（{ev_step}）与当前步骤（{expected_step_id}）不一致", vs

    ev_scope = str(ev.get("captureScope") or "").strip()
    ev_target_kind = str(ev.get("targetKind") or "").strip()
    if expected_target_kind and ev_target_kind and ev_target_kind != expected_target_kind:
        return False, f"视觉对比目标类型（{ev_target_kind}）与要求（{expected_target_kind}）不一致", vs
    if ev_zone == "__full_page__":
        if ev_target_kind == "viewport":
            pass
        elif ev_target_kind == "element":
            if not ev_scope.startswith("selector:"):
                return False, "element 元素验收必须使用指定元素 selector 截图", vs
        elif ev_target_kind == "canvas":
            if not ev_scope.startswith("selector:"):
                return False, "canvas 画布验收必须使用指定画布容器 selector 截图", vs
        else:
            if ev_scope == "viewport":
                return False, "整页视觉验收不能使用仅可见区域（viewport）截图，请使用整页截图、目标元素/画布 selector 或显式指定 targetKind='viewport' 重新对比", vs
            if ev_target_kind == "full_page" and ev_scope != "full_page":
                return False, "full_page 整页验收必须使用完整整页截图（fullPage: true）", vs

    ev_ref_id = ev.get("referenceId")
    ev_ref_ver = ev.get("referenceVersion")
    if ev_ref_id and isinstance(image_store, dict):
        latest_ref = image_store.get(ev_ref_id)
        if isinstance(latest_ref, dict):
            latest_purpose = str(latest_ref.get("purpose") or "")
            targets_map = run.get("visualTargets") if isinstance(run.get("visualTargets"), dict) else {}
            ev_tid = str(ev.get("targetId") or "").strip()
            bound_target = targets_map.get(ev_tid) if ev_tid else None
            is_bound_target_ref = isinstance(bound_target, dict) and bound_target.get("referenceId") == ev_ref_id
            if latest_purpose and latest_purpose != "reference" and not is_bound_target_ref:
                return False, "非参考基准图不可用于视觉验收", vs
            if latest_ref.get("version") and latest_ref.get("version") != ev_ref_ver:
                return False, "参考图已更新，旧对比证据已失效，请重新调用 browser_visual_compare 对比", vs
    if (req_ref_id and req_ref_id != ev_ref_id) or (req_ref_ver and req_ref_ver != ev_ref_ver):
        return False, "验收绑定与 compareTraceId 的参考图版本不一致", vs
    return True, "", vs


def default_visual_target_id(
    *,
    tab_id: str,
    kind: str,
    zone_id: str,
    selector: str,
) -> str:
    """Build a stable VisualTarget ID scoped by tab, kind, and selector/zone."""
    norm_tab = _norm_tab_id(tab_id) or "default"
    norm_kind = str(kind or "full_page").strip() or "full_page"
    norm_sel = str(selector or "").strip()
    norm_zone = str(zone_id or "__full_page__").strip() or "__full_page__"
    scope = norm_sel if norm_sel else norm_zone
    if norm_zone != "__full_page__" and norm_sel:
        scope = f"{norm_zone}:{norm_sel}"
    return f"target:{norm_tab}:{norm_kind}:{scope}"


def register_or_validate_visual_target(
    run: dict,
    *,
    target_id: str | None,
    kind: str,
    tab_id: str,
    zone_id: str,
    selector: str,
    reference_id: str,
    reference_version: str,
    parent_target_id: str | None = None,
    reference_provenance: dict | None = None,
) -> tuple[bool, str, dict | None]:
    """Register or enforce an immutable VisualTarget scope on run['visualTargets']."""
    targets = run.setdefault("visualTargets", {})
    norm_tab = _norm_tab_id(tab_id)
    norm_id = str(target_id or "").strip() or default_visual_target_id(
        tab_id=norm_tab,
        kind=kind,
        zone_id=zone_id,
        selector=selector,
    )
    norm_parent = str(parent_target_id or "").strip()
    if norm_parent:
        parent_t = targets.get(norm_parent)
        if not isinstance(parent_t, dict):
            return False, f"指定的父级视觉目标 {norm_parent} 不存在", None
        if kind != "region":
            return False, "仅 region 局部视觉目标可关联 parentTargetId", None
        if isinstance(reference_provenance, dict):
            root_src = str(reference_provenance.get("rootSourceId") or reference_provenance.get("sourceId") or "")
            parent_ref = str(parent_t.get("referenceId") or "")
            if root_src and parent_ref and root_src != parent_ref:
                return False, f"区域目标参考图来源（{root_src}）与父级视觉目标参考图（{parent_ref}）不一致", None

    existing = targets.get(norm_id)
    if isinstance(existing, dict):
        existing_tab = _norm_tab_id(existing.get("tabId"))
        if existing_tab and norm_tab and existing_tab != norm_tab:
            return False, f"视觉目标 {norm_id} 已绑定标签页 {existing_tab}，禁止跨标签页复用到 {norm_tab}", None
        if existing.get("kind") != kind:
            return False, f"视觉目标 {norm_id} 已绑定类型为 {existing.get('kind')}，禁止临时改为 {kind}", None
        if existing.get("selector", "") != selector:
            return False, f"视觉目标 {norm_id} 已绑定 selector={existing.get('selector')!r}，禁止临时修改验收范围", None
        if existing.get("referenceId") and existing.get("referenceId") != reference_id:
            return False, f"视觉目标 {norm_id} 已绑定参考图 {existing.get('referenceId')}，禁止临时切换参考图", None
        if norm_parent and existing.get("parentTargetId") and existing.get("parentTargetId") != norm_parent:
            return False, f"视觉目标 {norm_id} 已绑定父目标 {existing.get('parentTargetId')}，禁止修改层级关系", None
        if existing.get("referenceVersion") != reference_version:
            existing["referenceVersion"] = reference_version
            existing["revision"] = int(existing.get("revision", 0)) + 1
            if existing.get("status") == "verified":
                existing["status"] = "stale"
        existing.setdefault("revision", 0)
        existing.setdefault("status", "pending")
        return True, "", existing

    record = {
        "id": norm_id,
        "kind": kind,
        "tabId": norm_tab,
        "zoneId": zone_id,
        "selector": selector,
        "referenceId": reference_id,
        "referenceVersion": reference_version,
        "revision": 0,
        "status": "pending",
        "evidenceRef": None,
        **({"parentTargetId": norm_parent} if norm_parent else {}),
    }
    targets[norm_id] = record
    return True, "", record


def update_visual_target_status(
    run: dict,
    target_id: str,
    *,
    status: str,
    evidence_ref: str | None = None,
    bump_revision: bool = False,
) -> dict | None:
    """Update a VisualTarget's independent lifecycle status and cascade stale to parent targets."""
    if not isinstance(run, dict) or not target_id:
        return None
    targets = run.get("visualTargets")
    if not isinstance(targets, dict):
        return None
    target = targets.get(target_id)
    if not isinstance(target, dict):
        return None
    target["status"] = status
    if evidence_ref is not None:
        target["evidenceRef"] = evidence_ref
    if bump_revision:
        target["revision"] = int(target.get("revision", 0)) + 1
    if status in ("stale", "failed"):
        parent_id = str(target.get("parentTargetId") or "").strip()
        seen = {target_id}
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            parent = targets.get(parent_id)
            if not isinstance(parent, dict):
                break
            if parent.get("status") == "verified":
                parent["status"] = "stale"
                parent["revision"] = int(parent.get("revision", 0)) + 1
            parent_id = str(parent.get("parentTargetId") or "").strip()
    return target


def record_visual_evidence(run: dict, ev: dict, *, status: str) -> dict:
    """Persist metadata-only VisualEvidence in run['visualEvidence'] with unified status."""
    cmp_id = str(ev.get("compareTraceId") or "").strip()
    if not cmp_id or not isinstance(run, dict):
        return ev
    store = run.setdefault("visualEvidence", {})
    meta = {k: v for k, v in ev.items() if k != "content"}
    meta["status"] = status
    store[cmp_id] = meta
    return meta


def mark_visual_evidence_stale(
    run: dict,
    *,
    tab_id: str | None = None,
    zone_id: str | None = None,
    reference_id: str | None = None,
) -> int:
    """Mark affected VisualEvidence records stale without disturbing unrelated tabs or zones."""
    if not isinstance(run, dict):
        return 0
    store = run.get("visualEvidence")
    if not isinstance(store, dict) or not store:
        return 0
    norm_tab = _norm_tab_id(tab_id)
    norm_zone = zone_id.strip() if isinstance(zone_id, str) and zone_id.strip() else None
    norm_ref = reference_id.strip() if isinstance(reference_id, str) and reference_id.strip() else None
    targets = run.get("visualTargets") if isinstance(run.get("visualTargets"), dict) else {}
    affected_parents: set[str] = set()
    if norm_zone:
        for t in targets.values():
            if isinstance(t, dict) and t.get("zoneId") == norm_zone and t.get("parentTargetId"):
                affected_parents.add(str(t["parentTargetId"]))

    marked = 0
    affected_target_ids: set[str] = set()
    for rec in store.values():
        if not isinstance(rec, dict) or rec.get("status") not in ("compared", "verified"):
            continue
        rec_tab = _norm_tab_id(rec.get("tabId"))
        rec_zone = str(rec.get("zoneId") or "__full_page__").strip()
        rec_tid = str(rec.get("targetId") or "").strip()
        if norm_ref:
            prov = rec.get("referenceProvenance") if isinstance(rec.get("referenceProvenance"), dict) else {}
            root_ref = str(prov.get("rootSourceId") or prov.get("sourceId") or "")
            if rec.get("referenceId") != norm_ref and root_ref != norm_ref:
                continue
        if norm_tab and rec_tab and rec_tab != norm_tab:
            continue
        if norm_zone:
            is_target_zone = rec_zone == norm_zone
            is_parent = rec_zone == "__full_page__" or (rec_tid and rec_tid in affected_parents)
            if not (is_target_zone or is_parent):
                continue
        rec["status"] = "stale"
        if rec_tid:
            affected_target_ids.add(rec_tid)
        marked += 1

    # Sync VisualTarget statuses and cascade stale to parents + reopen affected verification requirements.
    for tid in affected_target_ids:
        update_visual_target_status(run, tid, status="stale", bump_revision=True)
    if isinstance(targets, dict):
        for tid, target in targets.items():
            if not isinstance(target, dict) or target.get("status") != "verified":
                continue
            if norm_ref and target.get("referenceId") != norm_ref:
                continue
            if norm_tab and _norm_tab_id(target.get("tabId")) != norm_tab:
                continue
            if norm_zone and target.get("zoneId") != norm_zone and target.get("zoneId") != "__full_page__" and tid not in affected_parents:
                continue
            if tid not in affected_target_ids:
                update_visual_target_status(run, tid, status="stale", bump_revision=True)
                affected_target_ids.add(tid)
    if marked > 0 or affected_target_ids:
        from .state_machine import reopen_task_requirement
        for tid in affected_target_ids:
            reopen_task_requirement(run, "verification", resource_id=tid)
        reopen_task_requirement(run, "verification", req_id="req-visual-verification")
    return marked


def invalidate_visual_states_for_reference(run: dict, reference_id: str) -> int:
    """Invalidate only visual states/zones whose targets or evidence reference `reference_id`."""
    norm_ref = str(reference_id or "").strip()
    if not isinstance(run, dict) or not norm_ref:
        return 0
    ev_store = run.get("visualEvidence") if isinstance(run.get("visualEvidence"), dict) else {}
    affected_tabs: set[str] = set()
    affected_zones_by_tab: dict[str, set[str]] = {}
    affected_full_tabs: set[str] = set()
    for rec in ev_store.values():
        if not isinstance(rec, dict):
            continue
        prov = rec.get("referenceProvenance") if isinstance(rec.get("referenceProvenance"), dict) else {}
        root_ref = str(prov.get("rootSourceId") or prov.get("sourceId") or "")
        if rec.get("referenceId") != norm_ref and root_ref != norm_ref:
            continue
        tab = _norm_tab_id(rec.get("tabId")) or "__default__"
        zone = str(rec.get("zoneId") or "__full_page__").strip() or "__full_page__"
        affected_tabs.add(tab)
        if zone == "__full_page__":
            affected_full_tabs.add(tab)
        else:
            affected_zones_by_tab.setdefault(tab, set()).add(zone)
    count = 0
    for tab in affected_tabs:
        vs = get_visual_state(run, None if tab == "__default__" else tab, create=False)
        if not isinstance(vs, dict) or not vs.get("active"):
            continue
        if tab in affected_full_tabs:
            invalidate_visual_state(vs)
            count += 1
        else:
            for z in affected_zones_by_tab.get(tab, ()):
                invalidate_visual_state(vs, zone_id=z)
                count += 1
    return count


def reopen_stale_visual_todos(
    run: dict,
    *,
    tab_id: str | None = None,
    zone_id: str | None = None,
    reference_id: str | None = None,
    visual_compares: dict | None = None,
) -> int:
    """Mark affected visual todos as verificationStatus='stale' while preserving execution status & result."""
    if not isinstance(run, dict):
        return 0
    todos = run.get("todos")
    if not isinstance(todos, list) or not todos:
        return 0
    norm_tab = _norm_tab_id(tab_id)
    norm_zone = zone_id.strip() if isinstance(zone_id, str) and zone_id.strip() else None
    norm_ref = reference_id.strip() if isinstance(reference_id, str) and reference_id.strip() else None
    passed_by_cmp: dict[str, dict] = {}
    zv = run.get("zoneVerifications")
    if isinstance(zv, dict):
        for rec in zv.values():
            if isinstance(rec, dict) and rec.get("compareTraceId"):
                passed_by_cmp[str(rec["compareTraceId"])] = rec
    gv = run.get("verification")
    if isinstance(gv, dict) and gv.get("compareTraceId"):
        passed_by_cmp[str(gv["compareTraceId"])] = gv
    ev_store = run.get("visualEvidence") if isinstance(run.get("visualEvidence"), dict) else {}

    stale_ids: set[str] = set()
    reopened = 0
    for todo in todos:
        if not isinstance(todo, dict) or todo.get("verification") != "visual":
            continue
        if todo.get("status") != "done" and todo.get("verificationStatus") != "verified":
            continue
        cmp_id = str(todo.get("evidenceId") or todo.get("resultRef") or "").strip()
        if not cmp_id:
            refs = todo.get("references") or []
            cmp_id = next((str(r).strip() for r in refs if str(r).strip() in passed_by_cmp), "")
        ev = (
            (visual_compares.get(cmp_id) if isinstance(visual_compares, dict) and cmp_id else None)
            or (ev_store.get(cmp_id) if cmp_id else None)
        )
        rec = passed_by_cmp.get(cmp_id) if cmp_id else None
        ev_tab = _norm_tab_id((ev or {}).get("tabId"))
        ev_zone = str((ev or {}).get("zoneId") or (rec or {}).get("zoneId") or todo.get("zoneId") or "").strip()
        if norm_ref:
            prov = (ev or {}).get("referenceProvenance") if isinstance((ev or {}).get("referenceProvenance"), dict) else {}
            root_ref = str(prov.get("rootSourceId") or prov.get("sourceId") or "")
            if (ev or {}).get("referenceId") != norm_ref and root_ref != norm_ref:
                continue
        if norm_tab and ev_tab and ev_tab != norm_tab:
            continue
        if norm_zone and ev_zone and ev_zone != norm_zone and ev_zone != "__full_page__":
            continue
        # Preserve todo['status'] ('done') and historical todo['result']; only mark verificationStatus stale.
        todo["verificationStatus"] = "stale"
        if todo.get("id"):
            stale_ids.add(str(todo["id"]))
        reopened += 1

    # Cascade stale check to downstream visual todos depending on any invalidated step.
    if stale_ids:
        changed = True
        while changed:
            changed = False
            for todo in todos:
                if not isinstance(todo, dict) or todo.get("verification") != "visual":
                    continue
                tid = str(todo.get("id") or "")
                if not tid or tid in stale_ids:
                    continue
                deps = todo.get("dependsOn") or []
                if any(str(d) in stale_ids for d in deps) and todo.get("verificationStatus") == "verified":
                    todo["verificationStatus"] = "stale"
                    stale_ids.add(tid)
                    reopened += 1
                    changed = True
    return reopened


def _letterbox(img: Image.Image, target_w: int, target_h: int, fill=(24, 24, 28)) -> Image.Image:
    """Proportionally resize image to fit within (target_w, target_h) and pad without cropping or stretching."""
    w, h = img.size
    scale = min(target_w / max(1, w), target_h / max(1, h))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), fill)
    offset_x = (target_w - new_w) // 2
    offset_y = (target_h - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y))
    return canvas


def _to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def compare_pngs(ref_bytes: bytes, cur_bytes: bytes, *, max_side: int = 1280, grid: int = 4) -> dict:
    """Compare reference and rendered PNGs using proportional letterboxing and 4x4 grid diff."""
    ref_img = Image.open(io.BytesIO(ref_bytes)).convert("RGB")
    cur_img = Image.open(io.BytesIO(cur_bytes)).convert("RGB")
    ref_w, ref_h = ref_img.size
    cur_w, cur_h = cur_img.size

    ref_ratio = ref_w / max(1, ref_h)
    cur_ratio = cur_w / max(1, cur_h)
    ratio_diff = abs(ref_ratio - cur_ratio) / max(ref_ratio, cur_ratio)
    ratio_mismatch = ratio_diff > 0.08

    target_w = min(max_side, max(ref_w, cur_w))
    target_h = min(max_side, max(ref_h, cur_h))
    # Keep proportional scale if both dimensions exceeded max_side independently
    if max(ref_w, cur_w) > max_side or max(ref_h, cur_h) > max_side:
        overall_scale = min(max_side / max(1, max(ref_w, cur_w)), max_side / max(1, max(ref_h, cur_h)))
        target_w = max(1, int(round(max(ref_w, cur_w) * overall_scale)))
        target_h = max(1, int(round(max(ref_h, cur_h) * overall_scale)))

    ref_aligned = _letterbox(ref_img, target_w, target_h)
    cur_aligned = _letterbox(cur_img, target_w, target_h)
    diff_img = ImageChops.difference(ref_aligned, cur_aligned)

    # Compute 4x4 grid MAE, color/brightness delta, and heatmap overlay
    diff_px = diff_img.load()
    ref_px = ref_aligned.load()
    cur_px = cur_aligned.load()
    heat = Image.new("RGB", (target_w, target_h))
    heat_px = heat.load()

    cell_w = max(1, target_w // grid)
    cell_h = max(1, target_h // grid)
    grid_sums = [[0.0] * grid for _ in range(grid)]
    grid_counts = [[0] * grid for _ in range(grid)]
    total_err = 0.0
    ref_luma_sum = 0.0
    cur_luma_sum = 0.0
    ref_non_bg = 0
    cur_non_bg = 0

    for y in range(target_h):
        gy = min(grid - 1, y // cell_h)
        for x in range(target_w):
            gx = min(grid - 1, x // cell_w)
            dr, dg, db = diff_px[x, y]
            err = (dr + dg + db) / (3.0 * 255.0)
            grid_sums[gy][gx] += err
            grid_counts[gy][gx] += 1
            total_err += err
            rr, rg, rb = ref_px[x, y]
            cr, cg, cb = cur_px[x, y]
            ref_luma = 0.299 * rr + 0.587 * rg + 0.114 * rb
            cur_luma = 0.299 * cr + 0.587 * cg + 0.114 * cb
            ref_luma_sum += ref_luma
            cur_luma_sum += cur_luma
            if abs(rr - 24) + abs(rg - 24) + abs(rb - 28) > 18:
                ref_non_bg += 1
            if abs(cr - 24) + abs(cg - 24) + abs(cb - 28) > 18:
                cur_non_bg += 1
            if max(dr, dg, db) > 24:
                heat_px[x, y] = (255, 42, 133)
            else:
                heat_px[x, y] = (cr // 3, cg // 3, cb // 3)

    total_pixels = max(1, target_w * target_h)
    mean_diff = total_err / total_pixels
    similarity_score = round(max(0.0, (1.0 - mean_diff) * 100.0), 2)
    brightness_delta = round((cur_luma_sum - ref_luma_sum) / total_pixels, 2)
    mean_delta_rgb = round(mean_diff * 255.0, 2)

    cells = []
    for r in range(grid):
        for c in range(grid):
            cnt = max(1, grid_counts[r][c])
            cells.append({
                "row": r + 1,
                "col": c + 1,
                "diffPct": round((grid_sums[r][c] / cnt) * 100.0, 2),
            })
    cells.sort(key=lambda item: item["diffPct"], reverse=True)

    return {
        "refSize": {"width": ref_w, "height": ref_h},
        "curSize": {"width": cur_w, "height": cur_h},
        "ratioMismatch": ratio_mismatch,
        "ratioDiffPct": round(ratio_diff * 100.0, 2),
        "similarityScore": similarity_score,
        "geometryDiff": {
            "refSize": {"width": ref_w, "height": ref_h},
            "curSize": {"width": cur_w, "height": cur_h},
            "aspectRatioDiffPct": round(ratio_diff * 100.0, 2),
            "ratioMismatch": ratio_mismatch,
            "contentCoverageRefPct": round((ref_non_bg / total_pixels) * 100.0, 2),
            "contentCoverageCurPct": round((cur_non_bg / total_pixels) * 100.0, 2),
        },
        "colorDiff": {
            "meanDeltaRGB": mean_delta_rgb,
            "brightnessDelta": brightness_delta,
            "dominantColorMismatch": abs(brightness_delta) > 25.0 or mean_diff > 0.18,
        },
        "topDiffCells": cells[:3],
        "refAlignedB64": _to_b64_png(ref_aligned),
        "curAlignedB64": _to_b64_png(cur_aligned),
        "diffHeatmapB64": _to_b64_png(heat),
    }
