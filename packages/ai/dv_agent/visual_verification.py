"""Explicit target registration, evidence validation and invalidation."""
from .visual_state import _norm_tab_id, get_visual_state, invalidate_visual_state, sync_visual_target


def validate_visual_evidence(
    run: dict,
    ev: dict | None,
    *,
    expected_zone: str | None = None,
    expected_region: dict | None = None,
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
    visual_todos = [t for t in (run.get("todos") or []) if isinstance(t, dict) and t.get("verification") == "visual"]
    ev_step = str(ev.get("stepId") or "").strip()
    if ev_step and visual_todos and not any(t.get("id") == ev_step for t in visual_todos):
        return False, f"验收证据关联的步骤（{ev_step}）不存在", None
    for todo in visual_todos:
        if todo.get("id") != (expected_step_id or ev_step) and not (
            not expected_step_id and not ev_step and todo.get("targetId") and todo["targetId"] == ev.get("targetId")
        ):
            continue
        if ev_step and ev_step != todo.get("id"):
            return False, "验收证据属于其他步骤", None
        if todo.get("targetId") and ev.get("targetId") != todo["targetId"]:
            return False, "验收目标不匹配", None
        if todo.get("zoneId") and ev.get("zoneId") != todo["zoneId"]:
            return False, "验收区域 zoneId 与步骤声明不一致", None
        if todo.get("region") is not None and ev.get("region") != todo["region"]:
            return False, "验收区域 region 与步骤声明不一致", None
        if ev.get("ignoreRegions", []) != todo.get("ignoreRegions", []):
            return False, "忽略范围与验收条件不匹配", None
        if todo.get("requireStable") and ev.get("stability") != "stable":
            return False, "缺少连续稳定帧", None
        if todo.get("requirePreview") and not ev.get("previewVerified"):
            return False, "缺少预览来源", None
    if expected_region is not None and ev.get("region") != expected_region:
        return False, "视觉对比证据的区域坐标（region）与当前验收区域不一致，请重新对比", None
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
    if (expected_target_kind and ev_target_kind and ev_target_kind != expected_target_kind
            and {ev_target_kind, expected_target_kind} != {"canvas", "element"}):
        return False, f"视觉对比目标类型（{ev_target_kind}）与要求（{expected_target_kind}）不一致", vs
    if ev_zone == "__full_page__":
        if ev_target_kind == "viewport":
            pass
        elif ev_target_kind in ("element", "canvas"):
            if not ev_scope.startswith("selector:"):
                return False, "元素验收需要与目标选择器匹配的截图", vs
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
    step_id: str | None = None,
    region: dict | None = None,
    ignore_regions: list | None = None,
    capture_scope: str | None = None,
    require_stable: bool | None = None,
    require_preview: bool | None = None,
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
    norm_step = str(step_id or "").strip()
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

    def _build_step_scope() -> dict:
        return {
            "stepId": norm_step,
            "zoneId": zone_id,
            "region": region,
            "ignoreRegions": list(ignore_regions or []),
            **({"captureScope": capture_scope} if capture_scope else {}),
            **({"requireStable": bool(require_stable)} if require_stable is not None else {}),
            **({"requirePreview": bool(require_preview)} if require_preview is not None else {}),
            "status": "pending",
            "evidenceRef": None,
        }

    existing = targets.get(norm_id)
    if isinstance(existing, dict):
        existing_tab = _norm_tab_id(existing.get("tabId"))
        if existing_tab and norm_tab and existing_tab != norm_tab:
            return False, f"视觉目标 {norm_id} 已绑定标签页 {existing_tab}，禁止跨标签页复用到 {norm_tab}", None
        if existing.get("kind") != kind and {existing.get("kind"), kind} != {"canvas", "element"}:
            return False, f"视觉目标 {norm_id} 已绑定类型为 {existing.get('kind')}，禁止临时改为 {kind}", None
        if existing.get("selector", "") != selector:
            return False, f"视觉目标 {norm_id} 已绑定 selector={existing.get('selector')!r}，禁止临时修改验收范围", None
        if existing.get("referenceId") and existing.get("referenceId") != reference_id:
            return False, f"视觉目标 {norm_id} 已绑定参考图 {existing.get('referenceId')}，禁止临时切换参考图", None
        if norm_parent and existing.get("parentTargetId") and existing.get("parentTargetId") != norm_parent:
            return False, f"视觉目标 {norm_id} 已绑定父目标 {existing.get('parentTargetId')}，禁止修改层级关系", None
        if norm_step:
            scopes = existing.setdefault("stepScopes", {})
            prev_scope = scopes.get(norm_step)
            if isinstance(prev_scope, dict):
                if prev_scope.get("zoneId") and prev_scope.get("zoneId") != zone_id:
                    return False, f"步骤 {norm_step} 已绑定区域 {prev_scope.get('zoneId')}，禁止临时修改", None
                if "region" in prev_scope and prev_scope.get("region") != region:
                    return False, f"步骤 {norm_step} 已绑定其他坐标区域", None
                if capture_scope:
                    prev_scope["captureScope"] = capture_scope
            else:
                scopes[norm_step] = _build_step_scope()
        else:
            if existing.get("zoneId") and existing.get("zoneId") != zone_id:
                return False, f"视觉目标 {norm_id} 已绑定区域 {existing.get('zoneId')}，禁止临时修改", None
            if "region" in existing and existing.get("region") != region:
                return False, f"视觉目标 {norm_id} 已绑定其他坐标区域", None
            existing["region"] = region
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
        **({"region": region} if not norm_step else {}),
        **({"stepScopes": {norm_step: _build_step_scope()}} if norm_step else {}),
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
    step_id: str | None = None,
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
    norm_step = str(step_id or "").strip()
    scopes = target.get("stepScopes")
    if norm_step and isinstance(scopes, dict) and isinstance(scopes.get(norm_step), dict):
        scopes[norm_step]["status"] = status
        if evidence_ref is not None:
            scopes[norm_step]["evidenceRef"] = evidence_ref
        if evidence_ref is not None:
            target["evidenceRef"] = evidence_ref
        scope_statuses = [str(s.get("status") or "pending") for s in scopes.values() if isinstance(s, dict)]
        if scope_statuses and all(s == "verified" for s in scope_statuses):
            target["status"] = "verified"
        elif any(s == "failed" for s in scope_statuses):
            target["status"] = "failed"
        elif any(s == "stale" for s in scope_statuses):
            target["status"] = "stale"
        else:
            target["status"] = "pending"
    else:
        target["status"] = status
        if evidence_ref is not None:
            target["evidenceRef"] = evidence_ref
        if isinstance(scopes, dict) and status in ("stale", "failed"):
            for sc in scopes.values():
                if isinstance(sc, dict) and sc.get("status") in ("verified", "pending"):
                    sc["status"] = status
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
    affected_targets: list[tuple[str, str | None]] = []
    affected_target_ids: set[str] = set()
    for rec in store.values():
        if not isinstance(rec, dict) or rec.get("status") not in ("compared", "verified"):
            continue
        rec_tab = _norm_tab_id(rec.get("tabId"))
        rec_zone = str(rec.get("zoneId") or "__full_page__").strip()
        rec_tid = str(rec.get("targetId") or "").strip()
        rec_sid = str(rec.get("stepId") or "").strip() or None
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
            affected_targets.append((rec_tid, rec_sid))
        marked += 1

    # Sync VisualTarget statuses and cascade stale to parents + reopen affected verification requirements.
    for tid, sid in affected_targets:
        update_visual_target_status(run, tid, status="stale", bump_revision=True, step_id=sid)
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
            reopen_task_requirement(run, "verification", resource_id=tid, mark_stale=True)
        reopen_task_requirement(run, "verification", req_id="req-visual-verification", mark_stale=True)
        reopen_task_requirement(run, "verification", verification_method="visual", mark_stale=True)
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
