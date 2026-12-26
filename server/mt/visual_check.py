"""Bounded zoom-in visual check for ambiguous Vietnamese pronouns.

A full-page thumbnail is often too small to tell two similar characters apart,
so the VLM may ask for a closer look at up to a few bubbles. Everything here is
bounded: at most MAX_VISUAL_CHECKS primary bubbles, MAX_ZOOM_CROPS images, and
each image capped at 1024 px on its longest edge.
"""

import base64
import io
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .address import ADDRESS_CAP, normalize_address_entry
from .schemas import Box

# Local copies so this module never imports `translator`, which imports it.
JPEG_QUALITY = 85

MAX_ZOOM_CROPS = 4
MAX_PRIMARY_CHECKS = 3
MAX_EDGE = 1024

ZOOM_REQUEST_PROMPT = """\
If the speaker or listener of a bubble is visually unclear and knowing it would \
change the Vietnamese pronouns, you may optionally add \
"address_image_requests": [{"id": <int>, "view": "panel" | "previous"}] \
(at most 3 items, only for bubbles where the artwork would settle who is \
speaking)."""

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _resize_max_edge(img: Image.Image, max_edge: int = MAX_EDGE) -> Image.Image:
    longest = max(img.size)
    if longest <= max_edge:
        return img
    scale = max_edge / longest
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    return img.resize(size, Image.Resampling.LANCZOS)


def _extract_obj(raw: str) -> dict | None:
    candidates = [raw]
    candidates += _FENCE.findall(raw)
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        candidates.append(raw[start : end + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_image_requests(
    raw_json: str, valid_ids: set[int], cap: int = MAX_PRIMARY_CHECKS
) -> dict[int, str]:
    obj = _extract_obj(raw_json or "")
    entries = obj.get("address_image_requests") if obj else None
    if not isinstance(entries, list):
        return {}
    out: dict[int, str] = {}
    for entry in entries:
        if len(out) >= cap:
            break
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id")
        view = entry.get("view")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            continue
        if raw_id not in valid_ids or view not in ("panel", "previous"):
            continue
        out.setdefault(raw_id, view)
    return out


def _annotate_crop(
    tile: Image.Image, targets: Sequence[tuple[int, Box]], x0: int, y0: int
) -> Image.Image:
    """Draw the target boxes and red `[n]` labels, compensating for the crop."""
    out = tile.convert("RGB")
    draw = ImageDraw.Draw(out)
    font = ImageFont.load_default(size=max(14, out.width // 40))
    stroke = max(2, out.width // 400)
    for _, box in targets:
        left = box.x - x0
        top = box.y - y0
        draw.rectangle(
            (left, top, left + box.w, top + box.h),
            outline=(230, 30, 30),
            width=stroke,
        )
    for bid, box in targets:
        label = f"[{bid}]"
        tl, tt, tr, tb = draw.textbbox((0, 0), label, font=font)
        lw, lh = tr - tl + 8, tb - tt + 6
        x = min(max(box.x - x0, 0), max(out.width - lw, 0))
        top = box.y - y0
        y = top - lh if top - lh >= 0 else max(top, 0)
        y = min(y, max(out.height - lh, 0))
        draw.rectangle((x, y, x + lw, y + lh), fill=(200, 0, 0), outline=(0, 0, 0))
        draw.text((x + 4 - tl, y + 3 - tt), label, fill=(255, 255, 255), font=font)
    return out


def _panel_crop(
    page: Image.Image, box: Box, targets: Sequence[tuple[int, Box]]
) -> Image.Image:
    dx = max(box.w, int(page.width * 0.35))
    dy = max(box.h, int(page.height * 0.22))
    x0 = max(0, box.x - dx)
    y0 = max(0, box.y - dy)
    x1 = min(page.width, box.x + box.w + dx)
    y1 = min(page.height, box.y + box.h + dy)
    tile = page.crop((x0, y0, x1, y1))
    return _resize_max_edge(_annotate_crop(tile, targets, x0, y0), MAX_EDGE)


def build_zoom_crops(
    page: Image.Image,
    items: Sequence[tuple[int, Box, str]],
    requests: Mapping[int, str],
    prev_page: Image.Image | None = None,
    max_crops: int = MAX_ZOOM_CROPS,
) -> list[tuple[int, str, Image.Image]]:
    if max_crops <= 0 or not requests:
        return []
    req = dict(requests)
    ordered = [(i, b) for i, b, _ in items if isinstance(i, int)]
    boxes = dict(ordered)
    ids = [i for i, _ in ordered]
    crops: list[tuple[int, str, Image.Image]] = []
    primary = 0
    for bid in ids:
        view = req.get(bid)
        if view is None:
            continue
        if primary >= MAX_PRIMARY_CHECKS or len(crops) >= max_crops:
            break
        primary += 1
        box = boxes[bid]
        crops.append(
            (
                bid,
                f"bubble {bid} with surrounding panel",
                _panel_crop(page, box, [(bid, box)]),
            )
        )
        if view != "previous" or len(crops) >= max_crops:
            continue
        pos = ids.index(bid)
        if pos > 0:
            prev_id = ids[pos - 1]
            prev_box = boxes[prev_id]
            crops.append(
                (
                    bid,
                    f"preceding bubble {prev_id} for bubble {bid}",
                    _panel_crop(page, prev_box, [(prev_id, prev_box)]),
                )
            )
        elif prev_page is not None:
            top = int(prev_page.height * 0.6)
            tail = prev_page.crop((0, top, prev_page.width, prev_page.height))
            crops.append(
                (
                    bid,
                    f"end of previous page for bubble {bid}",
                    _resize_max_edge(tail, MAX_EDGE),
                )
            )
    return crops[:max_crops]


def _data_url(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


_REVIEW_SYSTEM = (
    "You are reviewing Vietnamese manga translations for pronoun accuracy. "
    "Use the numbered close-up images to decide who is speaking to whom."
)


def build_visual_review_messages(
    crops: Sequence[tuple[int, str, Image.Image]],
    items: Sequence[tuple[int, Box, str]],
    translations: Mapping[int, str],
    history: Sequence[object],
) -> list[dict]:
    sources = {i: src for i, _, src in items if isinstance(i, int)}
    lines = [
        "Images below are close-ups of specific bubbles, labelled [id].",
        (
            "For each requested bubble, decide the correct Vietnamese self pronoun "
            "and listener address form from the artwork."
        ),
        (
            'Reply ONLY JSON: {"address_repairs":[{"id":<int>,"speaker":"<name>",'
            '"listener":"<name>","scene":"<short>","self_form":"<vi>",'
            '"address_form":"<vi>","edits":[{"from":"<vi>","to":"<vi>"}]}]}.'
        ),
        (
            "At most 3 exact word substitutions per bubble; use empty edits [] "
            'when the draft is already correct. "to": "" deletes a redundant pronoun.'
        ),
    ]
    if history:
        lines.append("Known address rules (speaker -> listener):")
        # Pydantic AddressEntry models and plain dicts both arrive here, so
        # normalize rather than assuming a dict.
        for entry in [normalize_address_entry(e) for e in list(history)[-ADDRESS_CAP:]]:
            if entry["speaker"] and entry["listener"]:
                lines.append(
                    f"- {entry['speaker']} -> {entry['listener']} "
                    f"({entry['scene']}): self={entry['self_form']}, "
                    f"address={entry['address_form']}"
                )
    seen: set[int] = set()
    for bid, description, _ in crops:
        lines.append(f"Image for bubble [{bid}]: {description}")
        if bid in seen:
            continue
        seen.add(bid)
        lines.append(f"  source: {sources.get(bid, '')}")
        lines.append(f"  draft: {translations.get(bid, '')}")
    content: list[dict] = [{"type": "text", "text": "\n".join(lines)}]
    content.extend(
        {"type": "image_url", "image_url": {"url": _data_url(img)}}
        for _, _, img in crops
    )
    return [
        {"role": "system", "content": _REVIEW_SYSTEM},
        {"role": "user", "content": content},
    ]


def parse_address_repairs(raw_json: str) -> list[dict[str, Any]]:
    obj = _extract_obj(raw_json or "")
    entries = obj.get("address_repairs") if obj else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict)]
