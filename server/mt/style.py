import cv2
import numpy as np
from PIL import Image

from .schemas import Box, Style

SNAP_DIST = 40.0
DARK_LUMA = 0.4


def _hex(rgb: np.ndarray) -> str:
    r, g, b = (round(float(c)) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _snap(rgb: np.ndarray) -> np.ndarray:
    """Snap near-black / near-white colours to pure black / white."""
    if np.linalg.norm(rgb - 0.0) < SNAP_DIST:
        return np.zeros(3)
    if np.linalg.norm(rgb - 255.0) < SNAP_DIST:
        return np.full(3, 255.0)
    return np.clip(rgb, 0, 255)


def _luma(rgb: np.ndarray) -> float:
    r, g, b = (float(c) / 255.0 for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _two_colors(crop: Image.Image) -> tuple[np.ndarray, np.ndarray]:
    """Return (text_color, background_color) via 2-cluster k-means."""
    px = np.asarray(crop.convert("RGB"), dtype=np.float32).reshape(-1, 3)
    if len(px) < 2 or np.allclose(px, px[0]):
        c = px[0] if len(px) else np.zeros(3, np.float32)
        return c, c
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0)
    best = np.zeros((len(px), 1), np.int32)  # ignored without USE_INITIAL_LABELS
    _, labels, centers = cv2.kmeans(px, 2, best, criteria, 3, cv2.KMEANS_PP_CENTERS)
    counts = np.bincount(labels.ravel(), minlength=2)
    fg = int(np.argmin(counts))  # fewer pixels = text strokes
    return centers[fg], centers[1 - fg]


def _mask_colors(
    rgb: np.ndarray, mask: np.ndarray
) -> tuple[np.ndarray, np.ndarray] | None:
    """Glyph fill and surround colours from a text mask, or None if the mask is empty.

    Erosion trims anti-aliased edges so the fill is pure glyph colour. A 1px stroke
    vanishes under erosion, so the un-eroded mask is the fallback. The surround is
    a ring just outside the glyphs, so it excludes the glyph and any stroke inside.
    """
    binary = (mask > 0).astype(np.uint8)
    if not binary.any():
        return None
    core = cv2.erode(binary, np.ones((3, 3), np.uint8))
    if not core.any():
        core = binary
    ring = cv2.dilate(binary, np.ones((5, 5), np.uint8)) - cv2.dilate(
        binary, np.ones((2, 2), np.uint8)
    )
    fg = np.median(rgb[core.astype(bool)], axis=0)
    if ring.any():
        bg = np.median(rgb[ring.astype(bool)], axis=0)
    else:
        bg = np.median(rgb.reshape(-1, 3), axis=0)
    return fg.astype(np.float32), bg.astype(np.float32)


def _text_angle(mask: np.ndarray) -> float:
    ys, xs = np.nonzero(mask)
    if len(xs) < 24 or max(np.ptp(xs), np.ptp(ys)) < 12:
        return 0.0
    scale = min(1.0, 512.0 / max(mask.shape))
    indices = np.linspace(0, len(xs) - 1, min(len(xs), 12000), dtype=int)
    x = (xs[indices] - xs.min()).astype(np.float64) * scale
    y = (ys[indices] - ys.min()).astype(np.float64) * scale
    angles = np.arange(-45.0, 45.5, 0.5)
    scores = np.empty((len(angles), 2))
    for i, angle in enumerate(angles):
        sin, cos = np.sin(np.deg2rad(angle)), np.cos(np.deg2rad(angle))
        for axis, projection in enumerate((y * cos - x * sin, x * cos + y * sin)):
            projection -= projection.min()
            bins = projection.astype(np.int32)
            fraction = projection - bins
            profile = np.bincount(bins, 1 - fraction, minlength=bins.max() + 2)
            profile += np.bincount(bins + 1, fraction, minlength=len(profile))
            scores[i, axis] = np.dot(profile, profile) / len(x)

    peaks = scores.max(axis=0)
    # Similar axes on a square or round mask do not establish a line direction.
    if min(peaks) >= max(peaks) * 0.94:
        return 0.0
    axis = int(np.argmax(peaks))
    profile = scores[:, axis]
    best = profile.max()
    candidates = np.flatnonzero(profile >= best * 0.999)
    index = candidates[np.argmin(np.abs(angles[candidates]))]
    angle = float(angles[index])
    if (
        abs(angle) < 3.0
        or best < profile[90] * 1.04
        or best < np.median(profile) * 1.06
    ):
        return 0.0
    return angle


def _enclosed_stroke(
    rgb: np.ndarray, mask: np.ndarray, fg: np.ndarray, bg: np.ndarray
) -> tuple[np.ndarray, float] | None:
    binary = (mask > 0).astype(np.uint8)
    count = np.count_nonzero(binary)
    if count < 8 or count > binary.size * 0.9:
        return None
    x, y, w, h = cv2.boundingRect(binary)
    x0, y0 = max(0, x - 32), max(0, y - 32)
    x1, y1 = min(binary.shape[1], x + w + 32), min(binary.shape[0], y + h + 32)
    rgb = rgb[y0:y1, x0:x1].astype(np.float32)
    binary = binary[y0:y1, x0:x1]
    scale = min(1.0, 512.0 / max(binary.shape))
    if scale < 1.0:
        size = (
            max(1, round(binary.shape[1] * scale)),
            max(1, round(binary.shape[0] * scale)),
        )
        rgb = cv2.resize(rgb, size, interpolation=cv2.INTER_NEAREST)
        binary = cv2.resize(binary, size, interpolation=cv2.INTER_NEAREST)
    edge = np.zeros(binary.shape, bool)
    edge[[0, -1], :] = True
    edge[:, [0, -1]] = True
    if binary[edge].any() or np.count_nonzero(binary) < 8:
        return None
    # The near-glyph background sample can be the outline, so use the exterior.
    exterior_bg = np.median(rgb[edge], axis=0) if edge.any() else bg
    kernel = np.ones((3, 3), np.uint8)
    glyph = binary.astype(bool)
    adjacent = (cv2.dilate(binary, kernel) > 0) & ~glyph
    boundary = glyph & (cv2.erode(binary, kernel) == 0)
    samples = rgb[adjacent]
    if len(samples) < 8:
        return None
    quantized = samples.astype(np.uint16) // 16
    keys = quantized[:, 0] * 256 + quantized[:, 1] * 16 + quantized[:, 2]
    palette, counts = np.unique(keys, return_counts=True)
    best = None
    best_score = 0.0
    tried = []
    for index in np.argsort(counts)[-8:][::-1]:
        color = np.median(samples[keys == palette[index]], axis=0)
        if any(np.linalg.norm(color - previous) < 32 for previous in tried):
            continue
        tried.append(color)
        if min(np.linalg.norm(color - fg), np.linalg.norm(color - exterior_bg)) < 40:
            continue
        direction = exterior_bg - fg
        length_squared = float(np.dot(direction, direction))
        if length_squared > 0:
            fraction = float(np.dot(color - fg, direction) / length_squared)
            if (
                0 <= fraction <= 1
                and np.linalg.norm(color - fg - fraction * direction) < 40
            ):
                continue
        band = (np.linalg.norm(rgb - color, axis=2) < 36) & ~glyph
        _, labels = cv2.connectedComponents(band.astype(np.uint8), connectivity=8)
        tied = np.unique(labels[adjacent & band])
        tied = tied[(tied != 0) & ~np.isin(tied, np.unique(labels[edge]))]
        selected = np.isin(labels, tied).astype(np.uint8)
        if np.count_nonzero(selected) < 8:
            continue
        touches = cv2.dilate(selected, kernel) > 0
        if np.count_nonzero(touches & boundary) < np.count_nonzero(boundary) * 0.7:
            continue
        # Flooding through a broken band must reach the glyph, not prove enclosure.
        flooded = np.pad(selected, 1)
        cv2.floodFill(flooded, None, (0, 0), 2, flags=4)
        outside = flooded[1:-1, 1:-1] == 2
        enclosed = glyph & ~outside
        evidence = np.count_nonzero(enclosed)
        if evidence < max(8, np.count_nonzero(glyph) * 0.8):
            continue
        outer = (selected > 0) & (cv2.dilate(outside.astype(np.uint8), kernel) > 0)
        if np.count_nonzero(outer) < 8:
            continue
        distance = cv2.distanceTransform((~enclosed).astype(np.uint8), cv2.DIST_L2, 5)
        width = float(np.median(distance[outer])) / scale
        stroke = np.median(rgb[selected > 0], axis=0)
        score = evidence * float(np.linalg.norm(stroke - fg))
        if width >= 0.75 and score > best_score:
            best = (stroke, width)
            best_score = score
    return best


def estimate_style(
    page: Image.Image,
    box: Box,
    kind: str,
    line_count: int,
    mask_roi: np.ndarray | None = None,
    *,
    source: str = "",
) -> Style:
    """Estimate text style from the ORIGINAL (not inpainted) page.

    With `mask_roi` (text pixels in page coordinates), the glyph colour comes from
    the mask rather than k-means over the whole crop, so a bubble's fill or outline
    does not dilute the text colour. K-means remains the fallback for no mask.
    `source` is the OCR text, used to tell prose from an SFX shout.
    """
    x0, y0 = max(box.x, 0), max(box.y, 0)
    x1, y1 = min(box.x + box.w, page.width), min(box.y + box.h, page.height)
    crop = page.crop((x0, y0, max(x1, x0 + 1), max(y1, y0 + 1)))
    colors = None
    angle = 0.0
    inferred_stroke = None
    if mask_roi is not None:
        roi = mask_roi[y0 : y0 + crop.height, x0 : x0 + crop.width]
        if roi.shape == (crop.height, crop.width):
            rgb = np.asarray(crop.convert("RGB"), np.float32)
            colors = _mask_colors(rgb, roi)
            if colors is not None:
                angle = _text_angle(roi)
                inferred_stroke = _enclosed_stroke(rgb, roi, *colors)
    fg, bg = colors if colors is not None else _two_colors(crop)
    fg, bg = _snap(fg), _snap(bg)

    # Light-on-light samples without a proven outline need a legibility override.
    if (
        inferred_stroke is None
        and kind == "text_bubble"
        and _luma(bg) >= 0.5
        and _luma(fg) >= 0.75
    ):
        fg = np.zeros(3)

    dark_bg = _luma(bg) < DARK_LUMA
    if inferred_stroke is not None:
        stroke, measured_width = inferred_stroke
        stroke = _snap(stroke)
        stroke_width = max(1, int(np.floor(measured_width + 0.5)))
    elif kind == "text_free" or dark_bg:
        stroke_width = 3
        stroke = np.zeros(3) if _luma(fg) >= 0.5 else np.full(3, 255.0)
    else:
        stroke_width = 0
        stroke = np.full(3, 255.0)

    font_px = int(min(max(box.h / max(line_count, 1) * 0.8, 12), 72))

    alnum = sum(ch.isalnum() for ch in source)
    # RapidOCR flattens lines into one string, so prose is recognised from the
    # text itself: a long horizontal free-text run, or several lines with
    # enough letters, is narration rather than an SFX shout.
    prose = (
        kind == "text_free"
        and box.w >= box.h
        and (alnum >= 20 or (line_count >= 2 and alnum >= 12))
    )
    bg_white = bool(np.all(bg == 255.0))
    if kind == "text_bubble" and not bg_white:
        # v1: rectangle-shape check skipped; non-white bubble → narration box.
        font = "narration"
    elif prose:
        font = "narration"
    elif kind == "text_free" and box.h > 0.08 * page.height:
        font = "shout"
    else:
        font = "dialogue"

    return Style(
        color=_hex(fg),
        stroke_color=_hex(stroke),
        stroke_width=stroke_width,
        font_px=font_px,
        font=font,
        angle_deg=angle,
    )
