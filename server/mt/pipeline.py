"""Page pipeline: detect → resolve lang → OCR → style (original) → inpaint → LLM.

Two cache stages: perception (everything before the LLM) and translation.
"""

import asyncio
import base64
import inspect
import io
import logging
import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, cast

from PIL import Image, UnidentifiedImageError

from .address import ADDRESS_CAP, merge_address_rules, normalize_address_entry
from .cache import StageCache, make_key, normalize_context
from .geometry import contains, sort_reading_order
from .inpaint import stroke_mask
from .ocr import (
    OcrEngine,
    choose_engine,
    crop_with_padding,
    is_junk,
    make_probe,
    read_crop,
    resolve_source_lang,
    select_probe_crops,
)
from .pool import EndpointRegistry, EndpointSpec, PooledTranslator
from .schemas import (
    AddressEntry,
    Block,
    Box,
    CropTranslateOptions,
    CropTranslateResponse,
    GlossaryEntry,
    LlmOptions,
    LlmStrategy,
    Style,
    TranslateOptions,
    TranslateResponse,
)
from .translator import (
    GLOSSARY_CAP,
    PROMPT_VERSION,
    TranslationError,
    TranslationResult,
    resize_max_edge,
)

# v3: PP-OCRv5 mobile det/rec replaced server models (CPU speed), CUDA torch.
# v4: pt added, which routes to latin_PP-OCRv5_mobile_rec instead of the
#     chinese-dict probe; v3 perception entries for pt pages use the wrong model.
# v8: blocks carry measured slice widths, so v7 perception entries are stale.
# v9: mask polarity is a border vote and light-on-light bubble text is forced
#     black, so v8 entries hold inverted dense-text masks and white glyph styles.
# v10: style samples the undilated stroke mask (a grown mask colours glyphs with
#     bubble fill), and a bubble's text boxes become one block instead of one
#     overlapping render each, so v9 entries carry washed-out colours and
#     duplicate blocks.
# v11: border strokes are told apart from thick glyphs by shape, so v10 entries
#     can hold titles and SFX that were never erased.
# v12: bubble-aware order and measured typography make v11 perception stale.
# v13: free-text NMS/recovery/split and prose narration make v12 perception stale.
PIPELINE_VERSION = "13"
BUBBLE_SHRINK = 0.12
# Two text boxes in one bubble are separate speeches when the empty space between
# them exceeds this share of the bubble on some axis. Columns of one speech sit
# ~5-10% apart; two speakers in a joined balloon sit in opposite lobes.
LOBE_GAP = 0.25
TEXT_KINDS = ("text_bubble", "text_free")

# Contour profile: how many horizontal slices measure each bubble, how much
# clearance each measured side keeps from the outline, and what counts as
# outline ink on the cleaned page (see slice_widths).
SLICE_COUNT = 12
SLICE_MARGIN_PX = 6
SLICE_BORDER_LUMA = 128

log = logging.getLogger("mt.pipeline")


class ImageTooLargeError(ValueError):
    pass


class UnsupportedImageError(ValueError):
    pass


class ProviderNotConfiguredError(RuntimeError):
    """No usable request provider and no usable .env fallback."""


# Only the provider identity belongs in the cache key; the credential must not.
def _provider_identity(
    kind: str, base_url: str, model: str, vision: bool
) -> tuple[str, str, str, bool]:
    return (kind, base_url.strip().rstrip("/"), model.strip(), vision)


_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_ASCII_LATIN_RE = re.compile(r"[A-Za-z]")
_VI_DIACRITIC_RE = re.compile(
    "[ăâđêôơưĂÂĐÊÔƠƯ"
    "àáạảãằắặẳẵầấậẩẫèéẹẻẽềếệểễìíịỉĩòóọỏõồốộổỗờớợởỡ"
    "ùúụủũừứựửữỳýỵỷỹ"
    "ÀÁẠẢÃẰẮẶẲẴẦẤẬẨẪÈÉẸẺẼỀẾỆỂỄÌÍỊỈĨÒÓỌỎÕỒỐỘỔỖỜỚỢỞỠ"
    "ÙÚỤỦŨỪỨỰỬỮỲÝỴỶỸ]"
)


def _needs_untranslated_retry(
    source: str, translated: str | None, src_lang: str, tgt_lang: str
) -> bool:
    """True when the model echoed a substantive non-target source string."""
    if src_lang == tgt_lang:
        return False
    if not translated or not translated.strip():
        return True
    src = source.strip()
    if translated.strip() != src:
        return False
    if not src or src.lower().startswith(("http://", "https://")):
        return False
    if not any(ch.isalnum() for ch in src) or src.isdigit():
        return False
    if len(_CJK_RE.findall(src)) >= 2:
        return True
    return len(_ASCII_LATIN_RE.findall(src)) >= 6 and not _VI_DIACRITIC_RE.search(src)


def _accepted_kwargs(fn: Any, **candidates: Any) -> dict[str, Any]:
    """Pass optional translator kwargs only when the callable accepts them."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return candidates
    names = {
        p.name
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in candidates.items() if k in names}


class Detector(Protocol):
    def detect(self, img: Image.Image) -> list[tuple[Box, str, float]]: ...


class Inpainter(Protocol):
    def inpaint(
        self, page: Image.Image, blocks: list[tuple[Box, str]]
    ) -> Image.Image: ...


class Translator(Protocol):
    def translate(
        self,
        page: Image.Image,
        items: list[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: list[str],
        warnings: list[str] | None = None,
    ) -> dict[int, str]: ...


class OwnedTranslator(Protocol):
    """Factory output is request-owned and must release its own resources.

    It only needs the full-result entry point: a provider that has no token
    billing and no glossary (Google) never implements the older `translate`.
    """

    def translate_full(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
    ) -> TranslationResult: ...

    async def aclose(self) -> None: ...


StyleFn = Callable[..., Style]


def shrink_box(box: Box, frac: float = BUBBLE_SHRINK) -> Box:
    dx, dy = int(box.w * frac), int(box.h * frac)
    return Box(x=box.x + dx, y=box.y + dy, w=box.w - 2 * dx, h=box.h - 2 * dy)


def _union(boxes: Sequence[Box]) -> Box:
    x0, y0 = min(b.x for b in boxes), min(b.y for b in boxes)
    x1 = max(b.x + b.w for b in boxes)
    y1 = max(b.y + b.h for b in boxes)
    return Box(x=x0, y=y0, w=x1 - x0, h=y1 - y0)


def _gap(a: Box, b: Box) -> tuple[int, int]:
    """Empty space between two boxes on each axis; 0 where they overlap."""
    gx = max(0, b.x - (a.x + a.w), a.x - (b.x + b.w))
    gy = max(0, b.y - (a.y + a.h), a.y - (b.y + b.h))
    return gx, gy


def _speeches(boxes: Sequence[Box], bubble: Box) -> list[list[int]]:
    """Cluster one bubble's text boxes into separate speeches.

    Lines and columns of one speech sit close together; two speakers sharing a
    joined balloon sit in opposite lobes. Boxes link when the empty space between
    them is under `LOBE_GAP` of the bubble on both axes (single linkage).
    """
    parent = list(range(len(boxes)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            gx, gy = _gap(boxes[i], boxes[j])
            if gx <= LOBE_GAP * bubble.w and gy <= LOBE_GAP * bubble.h:
                parent[root(j)] = root(i)
    clusters: dict[int, list[int]] = {}
    for i in range(len(boxes)):
        clusters.setdefault(root(i), []).append(i)
    return list(clusters.values())


def _lobes(speeches: Sequence[Box], bubble: Box) -> list[Box]:
    """Cut `bubble` into one non-overlapping region per speech.

    Each pair of speeches is separated along the axis with more empty space,
    at the middle of that space: an axis-aligned stand-in for cutting a joined
    balloon at its neck. One speech keeps the whole bubble.
    """
    if len(speeches) < 2:
        return [bubble]
    out = []
    for i, s in enumerate(speeches):
        x0, y0 = bubble.x, bubble.y
        x1, y1 = bubble.x + bubble.w, bubble.y + bubble.h
        for j, o in enumerate(speeches):
            if i == j:
                continue
            gx, gy = _gap(s, o)
            if gx >= gy:
                if o.x >= s.x + s.w:
                    x1 = min(x1, (s.x + s.w + o.x) // 2)
                else:
                    x0 = max(x0, (o.x + o.w + s.x) // 2)
            elif o.y >= s.y + s.h:
                y1 = min(y1, (s.y + s.h + o.y) // 2)
            else:
                y0 = max(y0, (o.y + o.h + s.y) // 2)
        out.append(Box(x=x0, y=y0, w=max(x1 - x0, 1), h=max(y1 - y0, 1)))
    return out


def group_blocks(
    read: Sequence[tuple[Box, str, str]],
    bubbles: Sequence[Box],
) -> list[tuple[Box, str, str, Box | None]]:
    """One block per bubble: union box, joined text, parent bubble.

    A bubble's text can be detected as several boxes: two lines of one speech,
    a column split, or a drawing the detector read as text. Every block with a
    bubble is drawn centred in that bubble's `render_box`, so separate blocks in
    one bubble overprint each other, and the translator sees one sentence in
    pieces. Grouping a bubble's text boxes gives one translation drawn once, in
    reading order.

    `text_free` boxes stay their own block even inside a bubble: lettering on
    artwork is drawn where it sits, not across the bubble. One exception: a
    free box inside a bubble whose speech was already read is artwork (a doodle
    or diagram the OCR guessed at), and drawing it would land on the bubble's
    own translation, so it is dropped.
    """

    def _owner(box: Box) -> int | None:
        return min(
            (k for k, bb in enumerate(bubbles) if contains(bb, box)),
            key=lambda k: bubbles[k].w * bubbles[k].h,
            default=None,
        )

    bubbles_with_text = {
        k
        for box, kind, _ in read
        if kind == "text_bubble" and (k := _owner(box)) is not None
    }
    groups: list[list] = []  # [member indexes, parent bubble or None]
    by_bubble: dict[int, int] = {}
    for i, (box, kind, _text) in enumerate(read):
        parent_idx = None
        if kind == "text_bubble":
            parent_idx = _owner(box)
        elif kind == "text_free" and _owner(box) in bubbles_with_text:
            continue
        if parent_idx is None:
            groups.append([[i], None])
        elif parent_idx in by_bubble:
            groups[by_bubble[parent_idx]][0].append(i)
        else:
            by_bubble[parent_idx] = len(groups)
            groups.append([[i], bubbles[parent_idx]])

    split: list[list] = []
    for members, parent in groups:
        if parent is None or len(members) < 2:
            split.append([members, parent])
            continue
        speeches = _speeches([read[i][0] for i in members], parent)
        lobes = _lobes(
            [_union([read[members[j]][0] for j in s]) for s in speeches], parent
        )
        for s, lobe in zip(speeches, lobes, strict=True):
            split.append([[members[j] for j in s], lobe])

    out: list[tuple[Box, str, str, Box | None]] = []
    for members, parent in split:
        ordered = sorted(members, key=lambda i: (read[i][0].y, read[i][0].x))
        boxes = [read[i][0] for i in ordered]
        x0 = min(b.x for b in boxes)
        y0 = min(b.y for b in boxes)
        x1 = max(b.x + b.w for b in boxes)
        y1 = max(b.y + b.h for b in boxes)
        out.append(
            (
                Box(x=x0, y=y0, w=x1 - x0, h=y1 - y0),
                read[ordered[0]][1],
                "\n".join(read[i][2] for i in ordered),
                parent,
            )
        )
    return out


def slice_widths(
    clean: Image.Image, box: Box, bubble: Box | None
) -> list[float] | None:
    """Twelve bubble widths across `box`, each normalised to `box.w`.

    `clean` is the grayscale page after inpainting: the text is gone, so at each
    slice's centre line the first dark pixel met while scanning outward from the
    bubble's centre is the bubble outline, however irregular its shape. Each
    side keeps `SLICE_MARGIN_PX` of clearance from that outline so the client
    never lets a glyph touch the border. Returns None for a block with no
    containing bubble, the client's cue to keep its shape fallback.
    """
    if bubble is None or box.w <= 0 or box.h <= 0:
        return None

    # PIL's index type is mode-dependent (float or an RGBA tuple); this copy is
    # resized RGB, so every sample read below is the single luma value.
    px = cast("Any", clean.load())
    left_limit = max(0, bubble.x)
    right_limit = min(clean.width - 1, bubble.x + bubble.w - 1)
    cx = min(max(bubble.x + bubble.w // 2, left_limit), right_limit)

    widths: list[float] = []
    for i in range(SLICE_COUNT):
        y = box.y + (2 * i + 1) * box.h // (2 * SLICE_COUNT)
        y = min(max(y, 0), clean.height - 1)
        left = cx
        while left > left_limit and px[left - 1, y] >= SLICE_BORDER_LUMA:
            left -= 1
        right = cx
        while right < right_limit and px[right + 1, y] >= SLICE_BORDER_LUMA:
            right += 1
        span = right - left + 1 - 2 * SLICE_MARGIN_PX
        widths.append(min(1.0, max(0.0, span / box.w)))
    return widths


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _as_entry(entry: GlossaryEntry | dict[str, str]) -> GlossaryEntry:
    """LLM replies carry glossary entries as dicts; the response holds models."""
    return entry if isinstance(entry, GlossaryEntry) else GlossaryEntry(**entry)


def _normalized_result(result: TranslationResult) -> TranslationResult:
    rules = [
        normalize_address_entry(entry)
        for entry in (getattr(result, "address_rules", ()) or ())
    ]
    return TranslationResult(
        translations=result.translations,
        glossary=[_as_entry(g).model_dump() for g in result.glossary],
        address_rules=rules,
    )


class _SharedTranslatorAdapter:
    """Present the shared .env translator without transferring ownership."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def translate_full(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
        **kwargs: Any,
    ) -> TranslationResult:
        full = getattr(self._inner, "translate_full", None)
        if callable(full):
            extra = _accepted_kwargs(full, **kwargs)
            return full(
                page,
                items,
                src,
                tgt,
                prev_context,
                warnings=warnings,
                glossary=glossary,
                **extra,
            )
        result = self._inner.translate(
            page, items, src, tgt, list(prev_context), warnings=warnings
        )
        return TranslationResult(translations=result, glossary=[])

    async def translate_async_full(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
        **kwargs: Any,
    ) -> TranslationResult:
        full_async = getattr(self._inner, "translate_async_full", None)
        if callable(full_async):
            extra = _accepted_kwargs(full_async, **kwargs)
            return await full_async(
                page,
                items,
                src,
                tgt,
                prev_context,
                warnings=warnings,
                glossary=glossary,
                **extra,
            )
        async_call = getattr(self._inner, "translate_async", None)
        if callable(async_call):
            translated = await async_call(
                page, items, src, tgt, prev_context, warnings=warnings
            )
            return TranslationResult(translations=translated, glossary=[])
        return await asyncio.to_thread(
            self.translate_full,
            page,
            items,
            src,
            tgt,
            prev_context,
            warnings,
            glossary,
            **kwargs,
        )

    async def aclose(self) -> None:
        # The shared translator outlives every request; closing it would break
        # the next page.
        return None


class Pipeline:
    def __init__(
        self,
        *,
        detector: Detector,
        get_ocr: Callable[[str], OcrEngine],
        translator: Translator | None,
        style_estimator: StyleFn,
        inpainter: Inpainter,
        cache_dir: str | Path,
        ocr_engine: str,
        llm_model: str,
        llm_base_url: str = "",
        llm_vision: bool = True,
        translator_factory: Callable[[LlmOptions], OwnedTranslator] | None = None,
        perception_config: dict[str, Any],
        max_image_bytes: int,
        max_dimension: int,
        max_pixels: int,
        llm_api_key: str = "",
        env_fallbacks: Sequence[LlmOptions] = (),
        default_strategy: LlmStrategy = "failover",
        endpoint_registry: EndpointRegistry | None = None,
    ):
        self.detector = detector
        self.get_ocr = get_ocr
        self.translator = translator
        self.style_estimator = style_estimator
        self.inpainter = inpainter
        self.cache = StageCache(cache_dir)
        self.ocr_engine = ocr_engine
        self.llm_model = llm_model
        self.llm_base_url = llm_base_url
        self.llm_api_key = llm_api_key
        self.llm_vision = llm_vision
        self.translator_factory = translator_factory
        self.env_fallbacks = list(env_fallbacks)
        self.default_strategy = default_strategy
        self.endpoint_registry = (
            endpoint_registry if endpoint_registry is not None else EndpointRegistry()
        )
        self.perception_config = perception_config
        self.max_image_bytes = max_image_bytes
        self.max_dimension = max_dimension
        self.max_pixels = max_pixels
        # Last completed page as a bounded copy; next page uses it for the
        # previous-page zoom-in check without retaining full-resolution art.
        self._last_page: Image.Image | None = None
        # Models (torch/paddle) are not guaranteed thread-safe, and the
        # detector, OCR and inpainter all load weights onto the same GPU, so a
        # lock per resource would raise peak VRAM with no guard on when the
        # second model may be loaded. One lock keeps inference serialised
        # without such a guard; the LLM call is outside this lock.
        self._infer_lock = threading.Lock()

    # ---------- steps 1–2: image safety ----------

    def _open(self, data: bytes) -> Image.Image:
        if len(data) > self.max_image_bytes:
            raise ImageTooLargeError(f"image exceeds {self.max_image_bytes} bytes")
        try:
            img = Image.open(io.BytesIO(data))
            w, h = img.size  # header only, not decoded yet
        except Image.DecompressionBombError as e:
            raise ImageTooLargeError(str(e)) from e
        except (UnidentifiedImageError, OSError) as e:
            raise UnsupportedImageError("unsupported image") from e
        if max(w, h) > self.max_dimension or w * h > self.max_pixels:
            raise ImageTooLargeError(f"image {w}x{h} exceeds limits")
        try:
            img.load()
            return img.convert("RGB")
        except (OSError, ValueError) as e:
            raise UnsupportedImageError("cannot decode image") from e

    # ---------- steps 5–11: perception ----------

    def _perceive(self, page: Image.Image, requested: str) -> tuple[dict, bytes]:
        found = self.detector.detect(page)
        bubbles = [b for b, k, _ in found if k == "bubble"]
        texts = [(b, k, s) for b, k, s in found if k in TEXT_KINDS]
        if not texts:
            lang = requested if requested != "auto" else "ja"
            meta = {"lang": lang, "warnings": ["no text detected"], "blocks": []}
            return meta, _png_bytes(page)

        probe_boxes = select_probe_crops([b for b, _, _ in texts], page.height)
        crops = [crop_with_padding(page, b) for b in probe_boxes]
        res = resolve_source_lang(
            crops,
            requested,
            primary=make_probe("paddle:v5", self.get_ocr),
            korean=make_probe("paddle:korean", self.get_ocr),
        )
        engine = self.get_ocr(choose_engine(self.ocr_engine, res.lang))

        read: list[tuple[Box, str, str]] = []
        for box, kind, score in texts:
            text = read_crop(engine, page, box).text.strip()
            if text and not is_junk(text, kind, score):
                read.append((box, kind, text))

        warnings = list(res.warnings)
        if not read:
            # Path B (an explicit source language) skips language probing, so
            # res.warnings is empty even when the detector found text and the
            # recognizer read none of it. Without this the response is a
            # blocks=[] with no reason — indistinguishable from a translated
            # page on the client, which used to mark it as done.
            warnings.append("no readable text")

        # A bubble's text boxes are one block: they share one render box, so
        # separate blocks would overprint each other (see group_blocks).
        groups = group_blocks(read, bubbles)
        order = sort_reading_order(
            [g[0] for g in groups], rtl=res.lang == "ja", bubbles=tuple(bubbles)
        )
        # Glyph pixels come from the mask, computed once per page on the original
        # image. Style reads the UNDILATED stroke mask: the inpaint mask grows
        # 3px per side, and a colour sampled through it is mostly bubble fill,
        # which renders thin glyphs washed out.
        page_mask = stroke_mask(page, [b for b, _, _ in read])
        # Style MUST be measured on the original page, before inpainting; the
        # mask only selects which pixels inside that page are glyphs. Every style
        # is sampled in this pass, before the inpainter touches the page, so no
        # style can come from a cleaned pixel.
        styles: dict[int, Style] = {}
        for idx in order:
            box, kind, text, _parent = groups[idx]
            styles[idx] = self.style_estimator(
                page,
                box,
                kind,
                text.count("\n") + 1,
                mask_roi=page_mask,
                source=text,
            )

        if read:
            inpainted = self.inpainter.inpaint(page, [(b, k) for b, k, _ in read])
        else:
            inpainted = page
        # Slice widths are measured on the cleaned page, not the original: with
        # the glyphs gone, the outline is the only ink a scan can meet.
        clean = inpainted.convert("L")
        blocks: list[dict] = []
        for n, idx in enumerate(order, start=1):
            box, kind, text, parent = groups[idx]
            render = shrink_box(parent) if parent else box
            blocks.append(
                {
                    "id": n,
                    "box": box.model_dump(),
                    "render_box": render.model_dump(),
                    "kind": kind,
                    "source": text,
                    "style": styles[idx].model_dump(),
                    "slice_widths": slice_widths(clean, box, parent),
                }
            )
        meta = {"lang": res.lang, "warnings": warnings, "blocks": blocks}
        return meta, _png_bytes(inpainted)

    # ---------- full run ----------

    def _perceive_locked(self, page: Image.Image, requested: str) -> tuple[dict, bytes]:
        # The inference lock is acquired inside the worker thread. Holding it on
        # the event loop would stall the disconnect watcher for the whole
        # perception, which is precisely when a Stop needs to be noticed.
        with self._infer_lock:
            return self._perceive(page, requested)

    def _perceive_crop(self, crop: Image.Image, requested: str) -> tuple[dict, bytes]:
        found = self.detector.detect(crop)
        bubbles = [b for b, k, _ in found if k == "bubble"]
        texts = [(b, k, s) for b, k, s in found if k in TEXT_KINDS]
        full_box = Box(x=0, y=0, w=crop.width, h=crop.height)
        used_fallback = False
        if not texts:
            texts = [(full_box, "text_bubble", 1.0)]
            used_fallback = True

        probe_boxes = select_probe_crops([b for b, _, _ in texts], crop.height)
        crops = [crop_with_padding(crop, b) for b in probe_boxes]
        res = resolve_source_lang(
            crops,
            requested,
            primary=make_probe("paddle:v5", self.get_ocr),
            korean=make_probe("paddle:korean", self.get_ocr),
        )
        engine = self.get_ocr(choose_engine(self.ocr_engine, res.lang))

        read: list[tuple[Box, str, str]] = []
        for box, kind, score in texts:
            text = read_crop(engine, crop, box).text.strip()
            if used_fallback:
                # The whole crop is the only target, so junk scoring would only
                # throw away the user's dragged selection.
                if text:
                    read.append((box, kind, text))
            elif text and not is_junk(text, kind, score):
                read.append((box, kind, text))

        if not read and not used_fallback:
            text = read_crop(engine, crop, full_box).text.strip()
            if text:
                read = [(full_box, "text_bubble", text)]
                bubbles = []

        if not read:
            meta = {
                "lang": res.lang,
                "warnings": [*res.warnings, "no readable text"],
                "blocks": [],
            }
            return meta, _png_bytes(crop)

        groups = group_blocks(read, bubbles)
        order = sort_reading_order(
            [g[0] for g in groups], rtl=res.lang == "ja", bubbles=tuple(bubbles)
        )
        # Style MUST be measured on the original crop before inpainting; the
        # mask only selects glyph pixels inside that original image.
        crop_mask = stroke_mask(crop, [b for b, _, _ in read])
        styles: dict[int, Style] = {}
        for idx in order:
            box, kind, text, _parent = groups[idx]
            styles[idx] = self.style_estimator(
                crop,
                box,
                kind,
                text.count("\n") + 1,
                mask_roi=crop_mask,
                source=text,
            )

        inpainted = self.inpainter.inpaint(crop, [(b, k) for b, k, _ in read])
        clean = inpainted.convert("L")
        blocks: list[dict] = []
        for n, idx in enumerate(order, start=1):
            box, kind, text, parent = groups[idx]
            render = shrink_box(parent) if parent else box
            blocks.append(
                {
                    "id": n,
                    "box": box.model_dump(),
                    "render_box": render.model_dump(),
                    "kind": kind,
                    "source": text,
                    "style": styles[idx].model_dump(),
                    "slice_widths": slice_widths(clean, box, parent),
                }
            )
        meta = {"lang": res.lang, "warnings": list(res.warnings), "blocks": blocks}
        return meta, _png_bytes(inpainted)

    def _perceive_crop_locked(
        self, crop: Image.Image, requested: str
    ) -> tuple[dict, bytes]:
        with self._infer_lock:
            return self._perceive_crop(crop, requested)

    def _resolve_endpoints(
        self, opts: TranslateOptions
    ) -> tuple[list[tuple[LlmOptions | None, tuple[str, str, str, bool]]], LlmStrategy]:
        """Validate provider presence and build the ordered endpoint list."""
        endpoints: list[tuple[LlmOptions | None, tuple[str, str, str, bool]]] = []
        if opts.llm is not None:
            endpoints.append(
                (
                    opts.llm,
                    _provider_identity(
                        opts.llm.kind,
                        opts.llm.base_url,
                        opts.llm.model,
                        opts.llm.vision,
                    ),
                )
            )
        elif (
            self.translator is not None
            and self.llm_base_url.strip()
            and self.llm_model.strip()
        ):
            endpoints.append(
                (
                    None,
                    _provider_identity(
                        "openai", self.llm_base_url, self.llm_model, self.llm_vision
                    ),
                )
            )

        if opts.llm_fallbacks:
            fallbacks = list(opts.llm_fallbacks)
        elif opts.llm is None:
            fallbacks = list(self.env_fallbacks)
        else:
            # An explicit request provider opts out of .env fallbacks unless the
            # request names its own.
            fallbacks = []
        for llm in fallbacks:
            endpoints.append(
                (
                    llm,
                    _provider_identity(llm.kind, llm.base_url, llm.model, llm.vision),
                )
            )
        if not endpoints:
            raise ProviderNotConfiguredError("translation provider not configured")
        strategy: LlmStrategy = (
            opts.llm_strategy
            if opts.llm is not None or opts.llm_fallbacks
            else self.default_strategy
        )
        return endpoints, strategy

    def _make_request_translator(self, llm: LlmOptions) -> OwnedTranslator:
        # The factory owns the clients it creates; run_async closes this object.
        if self.translator_factory is None:
            raise ProviderNotConfiguredError("translation provider not configured")
        return self.translator_factory(llm)

    def _require_fallback(self) -> Translator:
        if self.translator is None:
            raise ProviderNotConfiguredError("translation provider not configured")
        return self.translator

    def _acquire_translator(
        self,
        endpoints: Sequence[tuple[LlmOptions | None, tuple[str, str, str, bool]]],
        strategy: LlmStrategy,
    ) -> tuple[OwnedTranslator | None, Translator | OwnedTranslator]:
        if len(endpoints) == 1:
            llm = endpoints[0][0]
            if llm is not None:
                owned = self._make_request_translator(llm)
                return owned, owned
            return None, self._require_fallback()

        specs: list[EndpointSpec] = []
        spec_llm: dict[int, LlmOptions | None] = {}
        for llm, _identity in endpoints:
            if llm is None:
                spec = EndpointSpec(
                    kind="openai",
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                    vision=self.llm_vision,
                    label="default",
                )
            else:
                spec = EndpointSpec(
                    kind=llm.kind,
                    base_url=llm.base_url,
                    api_key=llm.api_key,
                    model=llm.model,
                    vision=llm.vision,
                )
            specs.append(spec)
            spec_llm[id(spec)] = llm

        def make_attempt(spec: EndpointSpec) -> Any:
            llm = spec_llm[id(spec)]
            if llm is not None:
                return self._make_request_translator(llm)
            if self.translator_factory is not None:
                # The .env primary is rebuilt per attempt like any request
                # provider, so the factory keeps ownership and cleanup.
                return self.translator_factory(
                    LlmOptions(
                        kind=spec.kind,
                        base_url=spec.base_url,
                        api_key=spec.api_key,
                        model=spec.model,
                        vision=spec.vision,
                    )
                )
            # Never give the long-lived .env translator to the pool: every
            # pooled attempt is closed when it ends.
            return _SharedTranslatorAdapter(self._require_fallback())

        owned = PooledTranslator(
            specs,
            make_attempt,
            strategy=strategy,
            registry=self.endpoint_registry,
        )
        return owned, owned

    async def _translate_async(
        self,
        translator: Translator | OwnedTranslator,
        page: Image.Image,
        items: list[tuple[int, Box, str]],
        lang: str,
        tgt: str,
        ctx: list[str],
        warnings: list[str],
        glossary: Sequence[GlossaryEntry | dict[str, str]] = (),
        address_rules: Sequence[AddressEntry | dict[str, Any]] = (),
        prev_page: Image.Image | None = None,
    ) -> TranslationResult:
        # A translator that implements the async path can be cancelled mid-request,
        # which is what stops the provider generating and billing further tokens.
        # One that does not is pushed to a thread so the event loop keeps running.
        full_async = getattr(translator, "translate_async_full", None)
        if callable(full_async):
            extra = _accepted_kwargs(
                full_async, address_rules=address_rules, prev_page=prev_page
            )
            result = await full_async(
                page,
                items,
                lang,
                tgt,
                ctx,
                warnings=warnings,
                glossary=glossary,
                **extra,
            )
            return _normalized_result(result)
        full_sync = getattr(translator, "translate_full", None)
        if callable(full_sync):
            extra = _accepted_kwargs(
                full_sync, address_rules=address_rules, prev_page=prev_page
            )
            result = await asyncio.to_thread(
                full_sync,
                page,
                items,
                lang,
                tgt,
                ctx,
                warnings=warnings,
                glossary=glossary,
                **extra,
            )
            return _normalized_result(result)
        # Translators written before the glossary exist only return the
        # translations half, so there is nothing to feed to the next page.
        async_call = getattr(translator, "translate_async", None)
        if callable(async_call):
            tr = await async_call(page, items, lang, tgt, ctx, warnings=warnings)
            return TranslationResult(translations=tr, glossary=[])
        sync_call = getattr(translator, "translate", None)
        if callable(sync_call):
            tr = await asyncio.to_thread(
                sync_call,
                page,
                items,
                lang,
                tgt,
                ctx,
                warnings=warnings,
            )
            return TranslationResult(translations=tr, glossary=[])
        raise TranslationError("translator has no translation entry point")

    async def _translate_with_retry(
        self,
        translator: Translator | OwnedTranslator,
        page: Image.Image,
        items: list[tuple[int, Box, str]],
        lang: str,
        tgt: str,
        ctx: list[str],
        warnings: list[str],
        glossary_in: list[GlossaryEntry],
        address_rules_in: list[AddressEntry],
        prev_page: Image.Image | None,
    ) -> tuple[dict[int, str], list[GlossaryEntry], list[AddressEntry]]:
        result = await self._translate_async(
            translator,
            page,
            items,
            lang,
            tgt,
            ctx,
            warnings,
            glossary_in,
            address_rules=address_rules_in,
            prev_page=prev_page,
        )
        translations = dict(result.translations)
        glossary = [_as_entry(g) for g in result.glossary]
        rules = merge_address_rules((), result.address_rules)
        # Only run targeted recovery when pass 1 produced at least one output
        # (a partial page or echoed source). An empty dict means the translator
        # already exhausted its own retries on an unusable reply, so re-sending
        # the whole page would double-bill without helping.
        retry_items = (
            [
                it
                for it in items
                if _needs_untranslated_retry(it[2], translations.get(it[0]), lang, tgt)
            ]
            if translations
            else []
        )
        if retry_items:
            try:
                extra = await self._translate_async(
                    translator,
                    page,
                    retry_items,
                    lang,
                    tgt,
                    ctx,
                    warnings,
                    glossary_in,
                    address_rules=address_rules_in,
                    prev_page=prev_page,
                )
            except TranslationError as exc:
                log.warning("untranslated retry failed: %s", exc)
                warnings.append("untranslated retry failed")
            else:
                sources = {bid: text for bid, _, text in retry_items}
                for bid, new_text in extra.translations.items():
                    if bid not in sources or not new_text or not new_text.strip():
                        continue
                    old = translations.get(bid)
                    if (
                        old is None
                        or not old.strip()
                        or new_text.strip() != sources[bid].strip()
                    ):
                        translations[bid] = new_text
                terms = {g.term for g in glossary}
                for g in extra.glossary:
                    entry = _as_entry(g)
                    if entry.term not in terms:
                        glossary.append(entry)
                        terms.add(entry.term)
                rules = merge_address_rules(rules, extra.address_rules)
        address_rules = [AddressEntry(**r) for r in rules]
        return translations, glossary, address_rules

    def run(self, image_bytes: bytes, opts: TranslateOptions) -> TranslateResponse:
        # Single implementation, two entry points: the CLI and the existing tests
        # stay synchronous, and the HTTP handler awaits the cancellable one.
        return asyncio.run(self.run_async(image_bytes, opts))

    async def run_async(
        self, image_bytes: bytes, opts: TranslateOptions
    ) -> TranslateResponse:
        t0 = time.perf_counter()
        page = self._open(image_bytes)

        p_key = make_key(
            "perception",
            PIPELINE_VERSION,
            make_key(image_bytes.hex()),
            opts.source_lang,
            self.ocr_engine,
            self.perception_config,
        )
        cached = self.cache.get_perception(p_key)
        p_hit = cached is not None
        if cached is None:
            # Perception is CPU-bound, so it runs in a thread and a cancel cannot
            # kill it mid-inference. The checkpoint sits *before* it starts, so a
            # stop already requested is honoured without spending the work; a stop
            # arriving during it is honoured at the next checkpoint below.
            await asyncio.sleep(0)
            cached = await asyncio.to_thread(
                self._perceive_locked, page, opts.source_lang
            )
            self.cache.put_perception(p_key, *cached)
        meta, png = cached

        lang: str = meta["lang"]
        warnings: list[str] = list(meta.get("warnings", []))
        raw_blocks: list[dict] = meta["blocks"]
        translations: dict[int, str] = {}
        glossary: list[GlossaryEntry] = []
        address_rules: list[AddressEntry] = []
        t_hit = None

        if raw_blocks:
            endpoints, strategy = self._resolve_endpoints(opts)
            identities = [identity for _, identity in endpoints]
            ctx = normalize_context(opts.prev_context)
            # A previous page can hand over more terms than the prompt should carry.
            glossary_in = list(opts.glossary[-GLOSSARY_CAP:])
            address_rules_in = list(opts.address_rules[-ADDRESS_CAP:])
            key_parts: list[Any] = [
                "translation",
                p_key,
                lang,
                opts.target_lang,
                *identities[0],
                PROMPT_VERSION,
                ctx,
                # The glossary changes the translation, so it belongs in the key.
                [g.model_dump() for g in glossary_in],
                # Prior address rules steer pronouns, so they key apart too.
                [a.model_dump() for a in address_rules_in],
            ]
            if len(identities) > 1:
                # Multi-endpoint behaviour (fallback set and strategy) changes
                # which provider may answer, without ever naming a credential.
                key_parts.extend(identities[1:])
                key_parts.append(strategy)
            t_key = make_key(*key_parts)
            stored = self.cache.get_translation(t_key)
            t_hit = stored is not None
            if stored is not None:
                translations = {int(k): v for k, v in stored["translations"].items()}
                glossary = [GlossaryEntry(**g) for g in stored["glossary"]]
                address_rules = [
                    AddressEntry(**a) for a in stored.get("address_rules", [])
                ]
            else:
                # Everything above was free. This is the point where the run
                # starts costing money, so it is the last checkpoint before it.
                await asyncio.sleep(0)
                items = [(b["id"], Box(**b["box"]), b["source"]) for b in raw_blocks]
                owned, translator = self._acquire_translator(endpoints, strategy)
                try:
                    (
                        translations,
                        glossary,
                        address_rules,
                    ) = await self._translate_with_retry(
                        translator,
                        page,
                        items,
                        lang,
                        opts.target_lang,
                        ctx,
                        warnings,
                        glossary_in,
                        address_rules_in,
                        self._last_page,
                    )
                finally:
                    if owned is not None:
                        try:
                            await owned.aclose()
                        except Exception:
                            # Cleanup must never mask a TranslationError or turn a
                            # finished page into a 500; the client is already gone.
                            log.warning(
                                "request translator close failed", exc_info=True
                            )
                # Written only after a completed translation, so a cancelled run
                # leaves nothing that a later read could mistake for a hit.
                self.cache.put_translation(
                    t_key,
                    {
                        "translations": {str(k): v for k, v in translations.items()},
                        "glossary": [g.model_dump() for g in glossary],
                        "address_rules": [a.model_dump() for a in address_rules],
                    },
                )

        blocks: list[Block] = []
        for b in raw_blocks:
            tr = translations.get(b["id"])
            if not tr:
                warnings.append(f"missing translation for id {b['id']}")
                tr = b["source"]
            blocks.append(Block(**b, translation=tr))

        log.info(
            "translate %.2fs perception_hit=%s translation_hit=%s blocks=%d",
            time.perf_counter() - t0,
            p_hit,
            t_hit,
            len(blocks),
        )
        # Keep a bounded copy for the next page's zoom-in check.
        self._last_page = resize_max_edge(page.copy())
        return TranslateResponse(
            width=page.width,
            height=page.height,
            inpainted_png=base64.b64encode(png).decode("ascii"),
            resolved_source_lang=lang,  # type: ignore[arg-type]
            blocks=blocks,
            warnings=warnings,
            glossary=glossary,
            address_rules=address_rules,
        )

    def translate_crop(
        self, image_bytes: bytes, opts: CropTranslateOptions
    ) -> CropTranslateResponse:
        return asyncio.run(self.translate_crop_async(image_bytes, opts))

    async def translate_crop_async(
        self, image_bytes: bytes, opts: CropTranslateOptions
    ) -> CropTranslateResponse:
        # The crop still passes full-image safety bounds before any decode.
        page = self._open(image_bytes)
        x0 = max(0, min(opts.crop_box.x, page.width))
        y0 = max(0, min(opts.crop_box.y, page.height))
        x1 = max(0, min(opts.crop_box.x + opts.crop_box.w, page.width))
        y1 = max(0, min(opts.crop_box.y + opts.crop_box.h, page.height))
        cw, ch = x1 - x0, y1 - y0
        if cw < 4 or ch < 4:
            raise UnsupportedImageError("crop box out of bounds or too small")
        clamped = Box(x=x0, y=y0, w=cw, h=ch)
        crop_img = page.crop((x0, y0, x1, y1))

        # Checkpoint before inference so a stop requested in flight is honoured.
        await asyncio.sleep(0)
        meta, crop_png = await asyncio.to_thread(
            self._perceive_crop_locked, crop_img, opts.source_lang
        )
        lang: str = meta["lang"]
        warnings: list[str] = list(meta.get("warnings", []))
        raw_blocks: list[dict] = meta["blocks"]

        translations: dict[int, str] = {}
        glossary: list[GlossaryEntry] = []
        address_rules: list[AddressEntry] = []
        if raw_blocks:
            endpoints, strategy = self._resolve_endpoints(opts)
            ctx = normalize_context(opts.prev_context)
            glossary_in = list(opts.glossary[-GLOSSARY_CAP:])
            address_rules_in = list(opts.address_rules[-ADDRESS_CAP:])
            items = [(b["id"], Box(**b["box"]), b["source"]) for b in raw_blocks]
            owned, translator = self._acquire_translator(endpoints, strategy)
            try:
                (
                    translations,
                    glossary,
                    address_rules,
                ) = await self._translate_with_retry(
                    translator,
                    crop_img,
                    items,
                    lang,
                    opts.target_lang,
                    ctx,
                    warnings,
                    glossary_in,
                    address_rules_in,
                    None,
                )
            finally:
                if owned is not None:
                    try:
                        await owned.aclose()
                    except Exception:
                        log.warning("request translator close failed", exc_info=True)

        blocks: list[Block] = []
        for b in raw_blocks:
            tr = translations.get(b["id"])
            if not tr:
                warnings.append(f"missing translation for id {b['id']}")
                tr = b["source"]
            # Blocks are reported in full-page coordinates even though the crop
            # was translated in its own local coordinate space.
            box = {
                **b["box"],
                "x": b["box"]["x"] + clamped.x,
                "y": b["box"]["y"] + clamped.y,
            }
            render = {
                **b["render_box"],
                "x": b["render_box"]["x"] + clamped.x,
                "y": b["render_box"]["y"] + clamped.y,
            }
            blocks.append(
                Block(**{**b, "box": box, "render_box": render}, translation=tr)
            )
        return CropTranslateResponse(
            crop_box=clamped,
            crop_inpainted_png=base64.b64encode(crop_png).decode("ascii"),
            blocks=blocks,
            resolved_source_lang=lang,  # type: ignore[arg-type]
            warnings=warnings,
            glossary=glossary,
            address_rules=address_rules,
        )
