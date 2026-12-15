import numpy as np

from .schemas import Box

# Detector class id for text drawn over artwork; see detector.LABELS.
TEXT_FREE_LABEL = 2


def tile_ranges(width: int, height: int) -> list[tuple[int, int]]:
    """Vertical tiles with 200px overlap; single tile when height <= 2*width."""
    if width <= 0 or height <= 0:
        return [(0, max(height, 0))]
    if height <= 2 * width:
        return [(0, height)]
    tile_h = int(1.5 * width)
    overlap = 200
    if tile_h <= overlap:
        return [(0, height)]
    step = tile_h - overlap
    ranges: list[tuple[int, int]] = []
    y0 = 0
    while y0 + tile_h < height:
        ranges.append((y0, y0 + tile_h))
        y0 += step
    ranges.append((y0, height))
    return ranges


def _iou(a: Box, b: Box) -> float:
    ix0, iy0 = max(a.x, b.x), max(a.y, b.y)
    ix1, iy1 = min(a.x + a.w, b.x + b.w), min(a.y + a.h, b.y + b.h)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    union = a.w * a.h + b.w * b.h - inter
    return inter / union if union else 0.0


def _iomin(a: Box, b: Box) -> float:
    """Intersection over the smaller box: high when one fragment sits inside the other."""
    ix0, iy0 = max(a.x, b.x), max(a.y, b.y)
    ix1, iy1 = min(a.x + a.w, b.x + b.w), min(a.y + a.h, b.y + b.h)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    smaller = min(a.w * a.h, b.w * b.h)
    return inter / smaller if smaller else 0.0


def _union(a: Box, b: Box) -> Box:
    x0, y0 = min(a.x, b.x), min(a.y, b.y)
    x1, y1 = max(a.x + a.w, b.x + b.w), max(a.y + a.h, b.y + b.h)
    return Box(x=x0, y=y0, w=x1 - x0, h=y1 - y0)


# A bubble cut by a tile seam yields two fragments whose IoU is low (each covers
# only part of the bubble), but the smaller fragment lies almost fully inside
# the union. IoMin catches that case; plain IoU would leave two overlapping
# translations for one bubble.
IOMIN_THR = 0.75


# A suppressed free-text proposal comes back only when it still owns this many
# ink pixels that no winning box covers.
FREE_TEXT_MIN_INK = 12
# A wide free-text winner splits only on a real internal gutter: a gap of at
# least this many pixels and this share of the width, ink on both sides, and
# two separate rows of text shared across it.
FREE_TEXT_SPLIT_MIN_GAP = 12
FREE_TEXT_SPLIT_GAP_FRAC = 0.05
FREE_TEXT_SPLIT_MIN_SPAN_FRAC = 0.2
FREE_TEXT_SPLIT_MIN_H = 32
FREE_TEXT_SPLIT_ASPECT = 1.25
FREE_TEXT_BAND_MIN_H = 3
FREE_TEXT_BAND_MIN_COUNT = 2


def _ink_roi(ink: np.ndarray, box: Box) -> np.ndarray:
    """Mask view under `box`; NumPy clamps the far extents to the page."""
    return ink[
        max(0, box.y) : max(0, box.y + box.h),
        max(0, box.x) : max(0, box.x + box.w),
    ]


def _match(
    kept: list[tuple[Box, int, float]], box: Box, label: int, iou_thr: float
) -> int | None:
    """Index of the first same-class box overlapping `box`, or None."""
    for i, (other, other_label, _) in enumerate(kept):
        if other_label == label and (
            _iou(box, other) > iou_thr or _iomin(box, other) >= IOMIN_THR
        ):
            return i
    return None


def _recover_free_text(
    kept: list[tuple[Box, int, float]],
    suppressed: list[tuple[Box, int, float]],
    ink: np.ndarray,
    iou_thr: float,
) -> list[tuple[Box, int, float]]:
    """Recover free-text proposals NMS suppressed but whose ink no free winner owns.

    Only free-text winners are cleared: a bubble container's ink is not theirs
    to claim. A suppressed proposal with unclaimed ink is consolidated with
    every same-class winner it matches into one union at the max score,
    rechecked as it grows, so the missing line survives exactly once.
    """
    remaining = ink.copy()
    for box, label, _ in kept:
        if label == TEXT_FREE_LABEL:
            _ink_roi(remaining, box)[:] = 0
    for box, label, score in suppressed:
        if np.count_nonzero(_ink_roi(remaining, box)) < FREE_TEXT_MIN_INK:
            continue
        while (i := _match(kept, box, label, iou_thr)) is not None:
            other, _, previous = kept.pop(i)
            box = _union(box, other)
            score = max(score, previous)
        _ink_roi(remaining, box)[:] = 0
        kept.append((box, label, score))
    kept.sort(key=lambda t: -t[2])
    return kept


def _shared_text_bands(roi: np.ndarray, cut: int) -> int:
    """Full-width text rows grouped into bands of 3+ rows shared across `cut`."""
    left = roi[:, :cut].any(axis=1)
    right = roi[:, cut:].any(axis=1)
    shared = left & right
    edges = np.flatnonzero(np.diff(np.r_[False, shared, False])).reshape(-1, 2)
    # Runs belong to the same line until a row is blank on both sides.
    band = np.cumsum(~(left | right))
    return len({band[a] for a, b in edges if b - a >= FREE_TEXT_BAND_MIN_H})


def _split_free_text(
    box: Box, label: int, score: float, ink: np.ndarray
) -> list[tuple[Box, int, float]]:
    """Split one wide free-text winner on its widest internal blank gutter.

    Measured on the page-clipped ROI; the halves keep the original outer
    bounds, y/h, label and score, with a quarter of the gap as inner padding.
    Otherwise the box is returned untouched.
    """
    roi = _ink_roi(ink, box)
    height, width = roi.shape
    whole = [(box, label, score)]
    if width < FREE_TEXT_SPLIT_ASPECT * height or height < FREE_TEXT_SPLIT_MIN_H:
        return whole
    cols = np.flatnonzero(roi.any(axis=0))
    if len(cols) < 2:
        return whole
    runs = np.diff(cols) - 1
    k = int(np.argmax(runs))
    gap = int(runs[k])
    if gap < max(FREE_TEXT_SPLIT_MIN_GAP, FREE_TEXT_SPLIT_GAP_FRAC * width):
        return whole
    cut = int(cols[k]) + 1
    left_span = int(cols[k]) - int(cols[0]) + 1
    right_span = int(cols[-1]) - int(cols[k + 1]) + 1
    if min(left_span, right_span) < FREE_TEXT_SPLIT_MIN_SPAN_FRAC * width:
        return whole
    if _shared_text_bands(roi, cut) < FREE_TEXT_BAND_MIN_COUNT:
        return whole
    pad = gap // 4
    x0 = max(0, box.x)
    right_x = x0 + int(cols[k + 1]) - pad
    return [
        (Box(x=box.x, y=box.y, w=x0 + cut + pad - box.x, h=box.h), label, score),
        (Box(x=right_x, y=box.y, w=box.x + box.w - right_x, h=box.h), label, score),
    ]


def merge_boxes(
    found: list[tuple[Box, int, float]],
    iou_thr: float = 0.5,
    *,
    free_text_ink: np.ndarray | None = None,
) -> list[tuple[Box, int, float]]:
    """Per-class merge of detector proposals.

    Every class but free text unions same-class boxes that overlap (IoU > thr
    or IoMin >= 0.75), keeping the highest score. Free text is NMS instead: a
    broad weak proposal can enclose several strong lines, and unioning would
    swallow them. With `free_text_ink`, suppressed proposals recover ink no
    free winner owns, and wide winners split on a real internal gutter.
    """
    kept: list[tuple[Box, int, float]] = []
    suppressed: list[tuple[Box, int, float]] = []
    for box, label, score in sorted(found, key=lambda t: -t[2]):
        match = _match(kept, box, label, iou_thr)
        if match is None:
            kept.append((box, label, score))
        elif label == TEXT_FREE_LABEL:
            suppressed.append((box, label, score))
        else:
            kbox, lbl, ksc = kept[match]
            kept[match] = (_union(kbox, box), lbl, ksc)
    if free_text_ink is None:
        return kept
    if suppressed:
        kept = _recover_free_text(kept, suppressed, free_text_ink, iou_thr)
    out: list[tuple[Box, int, float]] = []
    for box, label, score in kept:
        if label == TEXT_FREE_LABEL:
            out.extend(_split_free_text(box, label, score, free_text_ink))
        else:
            out.append((box, label, score))
    return out


# Fragments split by a seam are separated by a thin horizontal gap inside the
# overlap band; a real neighbouring bubble sits farther apart than this.
SEAM_MAX_GAP = 12
SEAM_MIN_H_OVERLAP = 0.6


def stitch_tile_seams(
    found: list[tuple[Box, int, float]],
    seams: list[tuple[int, int]],
    max_gap: int = SEAM_MAX_GAP,
    min_h_overlap: float = SEAM_MIN_H_OVERLAP,
) -> list[tuple[Box, int, float]]:
    """Join same-class fragments that are stacked across a tile overlap band.

    Two fragments join when the vertical gap between them is at most `max_gap`,
    lies inside a seam band, and their x-extents overlap by at least
    `min_h_overlap` of the narrower box.
    """
    items = list(found)
    merged = True
    while merged:
        merged = False
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, la, sa = items[i]
                b, lb, sb = items[j]
                if la != lb or not _seam_pair(a, b, seams, max_gap, min_h_overlap):
                    continue
                items[i] = (_union(a, b), la, max(sa, sb))
                del items[j]
                merged = True
                break
            if merged:
                break
    return items


def _seam_pair(
    a: Box,
    b: Box,
    seams: list[tuple[int, int]],
    max_gap: int,
    min_h_overlap: float,
) -> bool:
    up, dn = (a, b) if a.y <= b.y else (b, a)
    gap_lo = up.y + up.h
    gap_hi = dn.y
    if gap_hi - gap_lo > max_gap:
        return False
    lo, hi = min(gap_lo, gap_hi), max(gap_lo, gap_hi)
    if not any(max(lo, s0) <= min(hi, s1) for s0, s1 in seams):
        return False
    x_overlap = min(a.x + a.w, b.x + b.w) - max(a.x, b.x)
    narrower = min(a.w, b.w)
    return narrower > 0 and x_overlap / narrower >= min_h_overlap


def contains(outer: Box, inner: Box, min_frac: float = 0.8) -> bool:
    """True when at least min_frac of inner's area lies inside outer."""
    ix0, iy0 = max(outer.x, inner.x), max(outer.y, inner.y)
    ix1, iy1 = (
        min(outer.x + outer.w, inner.x + inner.w),
        min(outer.y + outer.h, inner.y + inner.h),
    )
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    area = inner.w * inner.h
    return area > 0 and inter / area >= min_frac


def _union_of(boxes: list[Box], idxs: list[int]) -> Box:
    x0 = min(boxes[i].x for i in idxs)
    y0 = min(boxes[i].y for i in idxs)
    x1 = max(boxes[i].x + boxes[i].w for i in idxs)
    y1 = max(boxes[i].y + boxes[i].h for i in idxs)
    return Box(x=x0, y=y0, w=x1 - x0, h=y1 - y0)


def _widest_gap(spans: list[tuple[float, float]]) -> tuple[float, float]:
    """Widest empty stretch between projected spans, as (size, cut position).

    Size is 0 when the spans cover the axis, so callers never handle an Optional.
    """
    ordered = sorted(spans)
    best = (0.0, 0.0)
    reach = ordered[0][1]
    for start, end in ordered[1:]:
        if start > reach:
            gap = start - reach
            if gap > best[0]:
                best = (gap, (reach + start) / 2)
        reach = max(reach, end)
    return best


def _units(
    boxes: list[Box], idxs: list[int], bubbles: tuple[Box, ...]
) -> list[list[int]]:
    """Reading units: each text box alone, except all text in one bubble is one unit.

    Keeping bubble text together stops a sentence split by a neighbouring bubble
    from being read as two unrelated lines.
    """
    owned: dict[int, list[int]] = {}
    units: list[list[int]] = []
    for i in idxs:
        owner = min(
            (k for k, bb in enumerate(bubbles) if contains(bb, boxes[i])),
            key=lambda k: bubbles[k].w * bubbles[k].h,
            default=None,
        )
        if owner is None:
            units.append([i])
        else:
            owned.setdefault(owner, []).append(i)
    units.extend(owned.values())
    return units


def _leaf_order(boxes: list[Box], idxs: list[int], rtl: bool, tol: float) -> list[int]:
    """Read rows top to bottom, following the reading direction within each row."""
    placed = sorted(idxs, key=lambda i: (boxes[i].y, boxes[i].x))
    rows: list[list[int]] = []
    for i in placed:
        if rows and boxes[i].y - boxes[rows[-1][0]].y <= tol:
            rows[-1].append(i)
        else:
            rows.append([i])
    out: list[int] = []
    for row in rows:
        out.extend(sorted(row, key=lambda i: boxes[i].x, reverse=rtl))
    return out


def _xy_cut(
    boxes: list[Box],
    idxs: list[int],
    rtl: bool,
    min_x_gap: float,
    min_y_gap: float,
) -> list[int]:
    if len(idxs) <= 1:
        return list(idxs)
    # The widest gap on each axis is a candidate cut. A vertical gutter separates
    # panel columns; a horizontal band separates tiers. The wider gap wins, so a
    # tall gutter is not overridden by a thin line gap.
    x_size, x_cut = _widest_gap([(boxes[i].x, boxes[i].x + boxes[i].w) for i in idxs])
    y_size, y_cut = _widest_gap([(boxes[i].y, boxes[i].y + boxes[i].h) for i in idxs])
    cut_x = x_size > 0 and x_size >= min_x_gap
    cut_y = y_size > 0 and y_size >= min_y_gap
    if cut_x and (not cut_y or x_size >= y_size):
        low = [i for i in idxs if boxes[i].x + boxes[i].w / 2 < x_cut]
        high = [i for i in idxs if boxes[i].x + boxes[i].w / 2 >= x_cut]
        first, second = (high, low) if rtl else (low, high)
        return _xy_cut(boxes, first, rtl, min_x_gap, min_y_gap) + _xy_cut(
            boxes, second, rtl, min_x_gap, min_y_gap
        )
    if cut_y:
        top = [i for i in idxs if boxes[i].y + boxes[i].h / 2 < y_cut]
        bottom = [i for i in idxs if boxes[i].y + boxes[i].h / 2 >= y_cut]
        return _xy_cut(boxes, top, rtl, min_x_gap, min_y_gap) + _xy_cut(
            boxes, bottom, rtl, min_x_gap, min_y_gap
        )
    # No qualifying gap: the cell is one tier. The half-median band threshold also
    # serves as the row tolerance, so line spacing and tier spacing agree.
    return _leaf_order(boxes, idxs, rtl, min_y_gap)


def sort_reading_order(
    boxes: list[Box], rtl: bool = False, bubbles: tuple[Box, ...] = ()
) -> list[int]:
    """Panel-aware reading order via recursive XY-Cut.

    A gutter must reach 4% of the page width and a band half the median box
    height to split the page, so ordinary line spacing does not cut a panel. `rtl`
    reads the right column first. `bubbles` groups a balloon's speeches into one
    spatial unit before cutting gutters, so a neighbour never splits a balloon.
    """
    if not boxes:
        return []
    heights = sorted(b.h for b in boxes)
    med = heights[len(heights) // 2]
    tol = 0.5 * med if med > 0 else 0.0
    page_w = max(b.x + b.w for b in boxes) - min(b.x for b in boxes)
    units = _units(boxes, list(range(len(boxes))), bubbles)
    unit_boxes = [_union_of(boxes, u) for u in units]
    ordered_units = _xy_cut(
        unit_boxes, list(range(len(units))), rtl, 0.04 * page_w, tol
    )
    out: list[int] = []
    for u_idx in ordered_units:
        out.extend(_leaf_order(boxes, units[u_idx], rtl, tol))
    return out
