"""Image comparison without browser or task state."""
import base64
import hashlib
import io
import math
from PIL import Image, ImageChops


def _aligned_canvas_size(ref_w: int, ref_h: int, cur_w: int, cur_h: int, *, max_side: int = 1280) -> tuple[int, int]:
    target_w = min(max_side, max(ref_w, cur_w))
    target_h = min(max_side, max(ref_h, cur_h))
    if max(ref_w, cur_w) > max_side or max(ref_h, cur_h) > max_side:
        overall_scale = min(max_side / max(1, max(ref_w, cur_w)), max_side / max(1, max(ref_h, cur_h)))
        target_w = max(1, int(round(max(ref_w, cur_w) * overall_scale)))
        target_h = max(1, int(round(max(ref_h, cur_h) * overall_scale)))
    return target_w, target_h


def _fit_placement(src_w: int, src_h: int, target_w: int, target_h: int) -> tuple[int, int, int, int]:
    scale = min(target_w / max(1, src_w), target_h / max(1, src_h))
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))
    offset_x = (target_w - new_w) // 2
    offset_y = (target_h - new_h) // 2
    return new_w, new_h, offset_x, offset_y


def _letterbox(img: Image.Image, target_w: int, target_h: int, fill=(24, 24, 28)) -> Image.Image:
    """Proportionally resize image to fit within (target_w, target_h) and pad without cropping or stretching."""
    w, h = img.size
    new_w, new_h, offset_x, offset_y = _fit_placement(w, h, target_w, target_h)
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), fill)
    canvas.paste(resized, (offset_x, offset_y))
    return canvas


def _to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _grid_position_label(row: int, col: int, grid: int) -> str:
    if grid <= 1:
        return "full"
    v_labels = ("top", "bottom") if grid == 2 else ("top", "upper-mid", "lower-mid", "bottom") if grid == 4 else tuple(f"r{i+1}" for i in range(grid))
    h_labels = ("left", "right") if grid == 2 else ("left", "center-left", "center-right", "right") if grid == 4 else tuple(f"c{i+1}" for i in range(grid))
    return f"{v_labels[row]}-{h_labels[col]}"


def _exceeds_threshold(raw_diff_pct: float, threshold: float) -> bool:
    if threshold == 0.0:
        return raw_diff_pct > 0.0
    return raw_diff_pct >= threshold


def compare_pngs(
    ref_bytes: bytes,
    cur_bytes: bytes,
    *,
    max_side: int = 1280,
    grid: int = 4,
    ignore_regions: list[dict] | None = None,
    diff_threshold_pct: float = 5.0,
) -> dict:
    """Compare reference and rendered PNGs using proportional letterboxing and 4x4 grid diff."""
    if isinstance(diff_threshold_pct, bool) or not isinstance(diff_threshold_pct, (int, float)):
        raise ValueError("diff_threshold_pct must be a finite number between 0 and 100")
    threshold = float(diff_threshold_pct)
    if not math.isfinite(threshold) or threshold < 0.0 or threshold > 100.0:
        raise ValueError("diff_threshold_pct must be a finite number between 0 and 100")

    ref_img = Image.open(io.BytesIO(ref_bytes)).convert("RGB")
    cur_img = Image.open(io.BytesIO(cur_bytes)).convert("RGB")
    ref_w, ref_h = ref_img.size
    cur_w, cur_h = cur_img.size

    ref_ratio = ref_w / max(1, ref_h)
    cur_ratio = cur_w / max(1, cur_h)
    ratio_diff = abs(ref_ratio - cur_ratio) / max(ref_ratio, cur_ratio)
    ratio_mismatch = ratio_diff > 0.08

    target_w, target_h = _aligned_canvas_size(ref_w, ref_h, cur_w, cur_h, max_side=max_side)

    ref_aligned = _letterbox(ref_img, target_w, target_h)
    cur_aligned = _letterbox(cur_img, target_w, target_h)
    diff_img = ImageChops.difference(ref_aligned, cur_aligned)

    # Compute 4x4 grid MAE, color/brightness delta, and heatmap overlay
    mask = _ignore_mask(ignore_regions, ref_w, ref_h, target_w, target_h)
    ignored = mask.load() if mask else None
    ignored_count = mask.histogram()[255] if mask else 0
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
            if ignored is not None and ignored[x, y]:
                heat_px[x, y] = (80, 135, 210)
                continue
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

    total_pixels = target_w * target_h - ignored_count
    if total_pixels <= 0:
        raise ValueError("Effective comparison region has no pixels")
    mean_diff = total_err / total_pixels
    overall_diff_pct = mean_diff * 100.0
    similarity_score = round(max(0.0, (1.0 - mean_diff) * 100.0), 2)
    brightness_delta = round((cur_luma_sum - ref_luma_sum) / total_pixels, 2)
    mean_delta_rgb = round(mean_diff * 255.0, 2)

    cells_with_raw: list[tuple[float, dict]] = []
    for r in range(grid):
        for c in range(grid):
            cnt = grid_counts[r][c]
            if cnt <= 0:
                continue
            bx0 = int(round(c * ref_w / grid))
            by0 = int(round(r * ref_h / grid))
            bx1 = int(round((c + 1) * ref_w / grid))
            by1 = int(round((r + 1) * ref_h / grid))
            raw_cell_diff_pct = (grid_sums[r][c] / cnt) * 100.0
            cells_with_raw.append((
                raw_cell_diff_pct,
                {
                    "row": r + 1,
                    "col": c + 1,
                    "position": _grid_position_label(r, c, grid),
                    "bounds": {"x": bx0, "y": by0, "width": max(1, bx1 - bx0), "height": max(1, by1 - by0)},
                    "diffPct": round(raw_cell_diff_pct, 2),
                },
            ))
    cells_with_raw.sort(key=lambda pair: pair[0], reverse=True)
    cells = [cell for _raw, cell in cells_with_raw]
    exceeding_cells = [cell for raw_pct, cell in cells_with_raw if _exceeds_threshold(raw_pct, threshold)]
    visual_changed = _exceeds_threshold(overall_diff_pct, threshold) or bool(exceeding_cells)

    return {
        "refSize": {"width": ref_w, "height": ref_h},
        "curSize": {"width": cur_w, "height": cur_h},
        "ratioMismatch": ratio_mismatch,
        "ratioDiffPct": round(ratio_diff * 100.0, 2),
        "similarityScore": similarity_score,
        "visual_changed": visual_changed,
        "comparedPixelCount": total_pixels,
        "ignoredPixelPct": round(100 * ignored_count / (target_w * target_h), 2),
        "diffThresholdPct": round(threshold, 2),
        "exceedingCellCount": len(exceeding_cells),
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
        "exceedingCells": exceeding_cells,
        "refAlignedB64": _to_b64_png(ref_aligned),
        "curAlignedB64": _to_b64_png(cur_aligned),
        "diffHeatmapB64": _to_b64_png(heat),
    }


def pixel_bounds(region: dict, width: int, height: int) -> tuple[int, int, int, int]:
    if not isinstance(region, dict) or set(region) != {"x", "y", "width", "height"}:
        raise ValueError("Expected a pixel rectangle")
    values = [region.get(k) for k in ("x", "y", "width", "height")]
    if any(
        isinstance(v, bool)
        or not isinstance(v, (int, float))
        or not math.isfinite(v)
        or v < 0
        or v > max(width, height)
        for v in values
    ):
        raise ValueError("Expected nonnegative finite pixel coordinates")
    rx, ry, rw, rh = (float(v) for v in values)
    if rw <= 0 or rh <= 0:
        raise ValueError("Rectangle is empty or outside the image")
    if rx + rw > width + 1e-6 or ry + rh > height + 1e-6:
        raise ValueError("Rectangle is empty or outside the image")
    x = math.floor(rx)
    y = math.floor(ry)
    right = min(width, max(x + 1, math.ceil(rx + rw)))
    bottom = min(height, max(y + 1, math.ceil(ry + rh)))
    if x >= right or y >= bottom or right > width or bottom > height:
        raise ValueError("Rectangle is empty or outside the image")
    return x, y, right, bottom


def crop_png(png_bytes: bytes, region: dict) -> bytes:
    with Image.open(io.BytesIO(png_bytes)) as img:
        cropped = img.crop(pixel_bounds(region, *img.size))
        out = io.BytesIO()
        cropped.save(out, format="PNG")
        return out.getvalue()


def _ignore_mask(regions, ref_w, ref_h, target_w, target_h):
    if regions is None or regions == []:
        return None
    if not isinstance(regions, list) or len(regions) > 256:
        raise ValueError("ignoreRegions must be an array of up to 256 rectangles")
    mask = Image.new("L", (target_w, target_h))
    width, height, dx, dy = _fit_placement(ref_w, ref_h, target_w, target_h)
    for rect in regions:
        x, y, right, bottom = pixel_bounds(rect, ref_w, ref_h)
        box = (dx + round(x * width / ref_w), dy + round(y * height / ref_h),
               dx + round(right * width / ref_w), dy + round(bottom * height / ref_h))
        if box[0] == box[2] or box[1] == box[3]:
            raise ValueError("Region is smaller than one comparison pixel")
        mask.paste(255, box)
    if mask.histogram()[255] == width * height:
        raise ValueError("ignoreRegions covers the entire reference")
    return mask


def frame_key(pixels: bytes, regions: list, ref_size: tuple[int, int], *, max_side: int = 1280):
    """Compare decoded frames on the same aligned canvas and mask rules as compare_pngs, preserving capture dimensions."""
    with Image.open(io.BytesIO(pixels)) as frame:
        rgb = frame.convert("RGB")
        cur_w, cur_h = rgb.size
        ref_w, ref_h = ref_size
        target_w, target_h = _aligned_canvas_size(ref_w, ref_h, cur_w, cur_h, max_side=max_side)
        aligned = _letterbox(rgb, target_w, target_h)
        mask = _ignore_mask(regions, ref_w, ref_h, target_w, target_h)
        if mask:
            aligned.paste((0, 0, 0), mask=mask)
        return (cur_w, cur_h), hashlib.sha256(aligned.tobytes()).digest()


def image_size(pixels: bytes):
    with Image.open(io.BytesIO(pixels)) as img:
        return img.size
