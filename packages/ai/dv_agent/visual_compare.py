"""Visual state management and proportional letterbox image comparison."""
import base64
import copy
import io
from PIL import Image, ImageChops


def default_visual_state(profile_id: str = "", page_key: str = "", page_revision: int = 0) -> dict:
    return {
        "active": False,
        "profileId": profile_id,
        "pageKey": page_key,
        "pageRevision": page_revision,
        "implRevision": 0,
        "fullPageVerifiedRevision": None,
        "verifiedZones": {},
        "zoneRevisions": {},
    }


def resume_visual_state(
    prev_visual: dict | None,
    *,
    profile_id: str = "",
    page_key: str = "",
    page_revision: int = 0,
) -> tuple[dict, str | None]:
    """Restore visualState only when profileId, pageKey, and pageRevision strictly match."""
    if not isinstance(prev_visual, dict) or not prev_visual.get("active"):
        return default_visual_state(profile_id, page_key, page_revision), None
    if prev_visual.get("profileId", "") != profile_id:
        return default_visual_state(profile_id, page_key, page_revision), "身份切换，已重置区域视觉验收状态"
    if not page_key or prev_visual.get("pageKey", "") != page_key:
        return default_visual_state(profile_id, page_key, page_revision), "目标页面变化，已重置区域视觉验收状态"
    if prev_visual.get("pageRevision") != page_revision:
        return default_visual_state(profile_id, page_key, page_revision), "页面已重新加载或发生外部变更，已重置区域视觉验收状态"
    restored = copy.deepcopy(prev_visual)
    restored.setdefault("verifiedZones", {})
    restored.setdefault("zoneRevisions", {})
    restored.setdefault("implRevision", 0)
    return restored, None


def invalidate_visual_state(
    visual_state: dict,
    *,
    zone_id: str | None = None,
    page_key: str | None = None,
    page_revision: int | None = None,
) -> dict:
    """Invalidate either a single attributed zone or all zones conservatively."""
    if not isinstance(visual_state, dict):
        return default_visual_state()
    if page_key is not None and visual_state.get("pageKey") and page_key != visual_state.get("pageKey"):
        visual_state["pageKey"] = page_key
        visual_state["pageRevision"] = page_revision if page_revision is not None else 0
        visual_state["implRevision"] = int(visual_state.get("implRevision", 0)) + 1
        visual_state["verifiedZones"] = {}
        visual_state["fullPageVerifiedRevision"] = None
        return visual_state
    if page_revision is not None and visual_state.get("pageRevision") is not None and page_revision != visual_state.get("pageRevision"):
        visual_state["pageRevision"] = page_revision
        visual_state["implRevision"] = int(visual_state.get("implRevision", 0)) + 1
        visual_state["verifiedZones"] = {}
        visual_state["fullPageVerifiedRevision"] = None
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
