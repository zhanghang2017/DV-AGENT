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

    # Compute 4x4 grid MAE and heatmap overlay
    diff_px = diff_img.load()
    cur_px = cur_aligned.load()
    heat = Image.new("RGB", (target_w, target_h))
    heat_px = heat.load()

    cell_w = max(1, target_w // grid)
    cell_h = max(1, target_h // grid)
    grid_sums = [[0.0] * grid for _ in range(grid)]
    grid_counts = [[0] * grid for _ in range(grid)]
    total_err = 0.0

    for y in range(target_h):
        gy = min(grid - 1, y // cell_h)
        for x in range(target_w):
            gx = min(grid - 1, x // cell_w)
            dr, dg, db = diff_px[x, y]
            err = (dr + dg + db) / (3.0 * 255.0)
            grid_sums[gy][gx] += err
            grid_counts[gy][gx] += 1
            total_err += err
            cr, cg, cb = cur_px[x, y]
            if max(dr, dg, db) > 24:
                heat_px[x, y] = (255, 42, 133)
            else:
                heat_px[x, y] = (cr // 3, cg // 3, cb // 3)

    total_pixels = max(1, target_w * target_h)
    mean_diff = total_err / total_pixels
    similarity_score = round(max(0.0, (1.0 - mean_diff) * 100.0), 2)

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
        "topDiffCells": cells[:3],
        "refAlignedB64": _to_b64_png(ref_aligned),
        "curAlignedB64": _to_b64_png(cur_aligned),
        "diffHeatmapB64": _to_b64_png(heat),
    }
