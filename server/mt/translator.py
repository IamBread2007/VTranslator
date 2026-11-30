import base64
import io
import json
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

import httpx
from PIL import Image, ImageDraw, ImageFont

from .geometry import tile_ranges
from .schemas import Box

# v4: a reply that skips ids is asked again for them, so v3 entries can hold
#     source text in the regions such a reply left out.
# v5: a follow-up that adds nothing now falls back to single-region asks, so v4
#     entries can hold pages left short by the old early stop.
# v6: a reply that salvaged a pair from non-JSON now continues into the fallback
#     instead of ending the page, so v5 entries can hold pages that stopped at
#     1 id.
PROMPT_VERSION = "6"
MAX_EDGE = 1600
MAX_VISION_IMAGES = 12
JPEG_QUALITY = 85
TILE_OVERLAP = 200
RETRY_INSTRUCTION = "Return only valid JSON matching the required schema"

LANG_NAMES = {
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "en": "English",
    # Brazilian Portuguese: readers of manga in pt-BR expect this variety, so the
    # prompt asks for it rather than for European Portuguese.
    "pt": "Brazilian Portuguese",
    # Scanlations a reader calls "Mexican" use the Latin American register,
    # which differs from Castilian in pronouns and slang.
    "es": "Latin American Spanish",
    "id": "Indonesian",
    # fr has no competing variety in the scanlations a reader meets, so the
    # prompt takes the plain language name and no register note is needed.
    "fr": "French",
    "vi": "Vietnamese",
}

_PROMPT_PREAMBLE = "You translate comics (manga, manhwa, manhua, webtoon)."

_VISION_INTRO = """You receive images of ONE page with numbered labels and the OCR text of each
labeled region. Rules:
- Use the visuals to understand context, emotion and who is speaking.
- If OCR text is clearly wrong and the image is readable, fix it before translating.
"""

# The vision path cannot corroborate OCR against an image, so it drops that clause.
_TEXT_INTRO = """You receive the OCR text of each numbered region of ONE page, with no images.
Rules:
- Infer context, emotion and speaker from the text and the surrounding regions.
- If OCR text is clearly wrong, fix it before translating.
"""

# Everything from here to the end is shared by both modalities verbatim: it is the
# part that must never drift between the vision and text-only prompts.
_SHARED_RULES = """- For Vietnamese, choose pronouns (anh/em/tao/mày/cậu/tớ/...) that fit the
  characters' relationship and tone.
- Keep proper names consistent with the previous context.
- Translate concisely so the text fits inside its bubble.
- Keep a glossary of recurring names, terms and the address pronouns chosen for each
  speaker pair, so later pages stay consistent.
- Output ONLY JSON: {"translations":[{"id":<int>,"text":"<translation>"}],
  "glossary":[{"term":"<source>","translation":"<vi>","note":"<pronoun or context>"}]}
  with one translation per given id. "glossary" may be empty."""

SYSTEM_PROMPT = f"{_PROMPT_PREAMBLE}\n{_VISION_INTRO}{_SHARED_RULES}"
TEXT_SYSTEM_PROMPT = f"{_PROMPT_PREAMBLE}\n{_TEXT_INTRO}{_SHARED_RULES}"


class TranslationError(RuntimeError):
    pass


def resize_max_edge(img: Image.Image, max_edge: int = MAX_EDGE) -> Image.Image:
    longest = max(img.size)
    if longest <= max_edge:
        return img
    scale = max_edge / longest
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    return img.resize(size, Image.Resampling.LANCZOS)


def annotate_region(
    img: Image.Image, blocks: Sequence[tuple[int, Box]], y0: int = 0
) -> Image.Image:
    """Draw white-on-red id labels; `blocks` use page coords, `img` starts at y0."""
    out = img.convert("RGB")
    draw = ImageDraw.Draw(out)
    font_px = max(14, out.width // 40)
    font = ImageFont.load_default(size=font_px)
    # Outlines are drawn in a separate pass so no region edge covers an id label.
    stroke = max(2, out.width // 400)
    for _, box in blocks:
        draw.rectangle(
            (box.x, box.y - y0, box.x + box.w, box.y + box.h - y0),
            outline=(230, 30, 30),
            width=stroke,
        )
    for bid, box in blocks:
        label = str(bid)
        left, t, r, b = draw.textbbox((0, 0), label, font=font)
        lw, lh = r - left + 8, b - t + 6
        x = min(max(box.x, 0), max(out.width - lw, 0))
        top = box.y - y0
        # Prefer just above the box so OCR text stays visible.
        y = top - lh if top - lh >= 0 else max(top, 0)
        y = min(y, max(out.height - lh, 0))
        draw.rectangle((x, y, x + lw, y + lh), fill=(200, 0, 0), outline=(0, 0, 0))
        draw.text((x + 4 - left, y + 3 - t), label, fill=(255, 255, 255), font=font)
    return out


def build_som_image(
    page: Image.Image, blocks: Sequence[tuple[int, Box]]
) -> Image.Image:
    """One page image with a red outline and `[n]` label per region (Set-of-Mark).

    Labels let the model refer to a region by id from its position in the page,
    so it can tell speakers apart without reading the OCR text first. The longest
    edge is capped at MAX_EDGE so the page stays within the vision payload limit.
    """
    return resize_max_edge(annotate_region(page, blocks))


def _vertical_tiles(width: int, height: int) -> tuple[list[tuple[int, int]], bool]:
    ranges = tile_ranges(width, height)
    max_tiles = MAX_VISION_IMAGES - 1  # one slot is the overview
    if len(ranges) <= max_tiles:
        return ranges, False
    # Coarsen: fewer, taller tiles that still cover the whole page.
    step = math.ceil(height / max_tiles)
    coarse = [
        (i * step, min(height, i * step + step + TILE_OVERLAP))
        for i in range(max_tiles)
    ]
    coarse = [(a, b) for a, b in coarse if a < height]
    coarse[-1] = (coarse[-1][0], height)
    return coarse, True


def build_vision_images(
    page: Image.Image,
    blocks: Sequence[tuple[int, Box]],
    warnings: list[str] | None = None,
) -> list[Image.Image]:
    if page.height <= 3 * page.width:
        return [resize_max_edge(annotate_region(page, blocks))]
    images = [resize_max_edge(annotate_region(page, blocks))]  # global overview
    ranges, coarsened = _vertical_tiles(page.width, page.height)
    if coarsened and warnings is not None:
        warnings.append(
            f"vision tiles coarsened to {len(ranges)} to stay within {MAX_VISION_IMAGES} images"
        )
    for y0, y1 in ranges:
        tile = page.crop((0, y0, page.width, y1))
        inside = [(i, b) for i, b in blocks if y0 <= b.y + b.h / 2 < y1]
        images.append(resize_max_edge(annotate_region(tile, inside, y0=y0)))
    return images


def to_data_url(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _glossary_dict(entry: object) -> dict[str, str]:
    """Glossary entry as a plain dict; the pipeline may hand over schema models.

    Duck-typed so this module keeps working with plain dicts (and with callers
    that pass the Pydantic model) without importing the schemas module.
    """
    if isinstance(entry, dict):
        return entry
    dump = getattr(entry, "model_dump", None)
    if callable(dump):
        dumped = dump()
        if isinstance(dumped, dict):
            return dumped
    return {
        "term": getattr(entry, "term", ""),
        "translation": getattr(entry, "translation", ""),
        "note": getattr(entry, "note", ""),
    }


def build_messages(
    images: Sequence[Image.Image],
    items: Sequence[tuple[int, str]],
    src: str,
    tgt: str,
    prev_context: Sequence[str],
    glossary: Sequence[dict[str, str]] = (),
    system_prompt: str = SYSTEM_PROMPT,
) -> list[dict]:
    src_name = LANG_NAMES.get(src, src)
    tgt_name = LANG_NAMES.get(tgt, tgt)
    lines = [f"Translate from {src_name} to {tgt_name}."]
    if len(images) > 1:
        lines.append(
            "The first image may be a small overview of the whole page; the following"
            " images are vertical tiles of the SAME page. Region ids are global across"
            " all images."
        )
    if prev_context:
        lines.append("Previous context (earlier lines of this chapter):")
        lines.extend(f"- {c}" for c in list(prev_context)[-20:])
    if glossary:
        lines.append("Glossary from earlier pages (use these terms and pronouns):")
        lines.extend(
            f"- {g['term']} = {g['translation']}"
            + (f" ({g['note']})" if g.get("note") else "")
            for g in list(glossary)[-GLOSSARY_CAP:]
        )
    lines.append("OCR text per region (id: text):")
    lines.extend(f"{i}: {t}" for i, t in items)
    content: list[dict] = [{"type": "text", "text": "\n".join(lines)}]
    content.extend(
        {"type": "image_url", "image_url": {"url": to_data_url(im)}} for im in images
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": content},
    ]


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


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


def parse_translations(raw: str, valid_ids: set[int]) -> dict[int, str]:
    obj = _extract_obj(raw or "")
    entries = obj.get("translations") if obj else None
    if not isinstance(entries, list):
        return {}
    out: dict[int, str] = {}
    for e in entries:
        if not isinstance(e, dict):
            continue
        raw_id = e.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
            continue
        try:
            bid = int(raw_id)
        except ValueError:
            continue
        text = e.get("text")
        if bid in valid_ids and isinstance(text, str) and text.strip():
            out[bid] = text.strip()
    return out


GLOSSARY_CAP = 30


@dataclass(frozen=True)
class TranslationResult:
    translations: dict[int, str]
    glossary: list[dict[str, str]]


def _result(raw: str, valid: set[int]) -> TranslationResult:
    """One reply yields both halves; a reply with no glossary still yields its translations."""
    return TranslationResult(
        translations=_parse_reply(raw, valid),
        glossary=parse_glossary(raw),
    )


def parse_glossary(raw: str) -> list[dict[str, str]]:
    """Glossary entries from a translation reply, capped and type-checked.

    A reply without a glossary (older prompt or translations-only output) yields
    an empty list, so glossary loss never fails a translation. Entries whose term
    or translation is not a string are dropped so the stored context stays clean.
    """
    obj = _extract_obj(raw or "")
    entries = obj.get("glossary") if obj else None
    if not isinstance(entries, list):
        return []
    out: list[dict[str, str]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        term, tr = e.get("term"), e.get("translation")
        if not (isinstance(term, str) and isinstance(tr, str) and term.strip()):
            continue
        note = e.get("note")
        out.append(
            {
                "term": term.strip(),
                "translation": tr.strip(),
                "note": note.strip() if isinstance(note, str) else "",
            }
        )
        if len(out) == GLOSSARY_CAP:
            break
    return out


def response_schema(ids: Sequence[int]) -> dict:
    """Structured-output schema: exactly one translation per asked id.

    The enum and item bounds stop a constrained decoder from merging, skipping or
    inventing regions, which is what the re-ask loop otherwise has to repair.
    """
    entry = {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "enum": list(ids)},
            "text": {"type": "string"},
        },
        "required": ["id", "text"],
        "additionalProperties": False,
    }
    term = {
        "type": "object",
        "properties": {k: {"type": "string"} for k in ("term", "translation", "note")},
        "required": ["term", "translation", "note"],
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "manga_translation",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "translations": {
                        "type": "array",
                        "minItems": len(ids),
                        "maxItems": len(ids),
                        "items": entry,
                    },
                    "glossary": {"type": "array", "items": term},
                },
                "required": ["translations", "glossary"],
                "additionalProperties": False,
            },
        },
    }


# A provider without structured outputs rejects the field with one of these.
_SCHEMA_REJECTED = {400, 422}


def _retry_messages(messages: list[dict], raw: str) -> list[dict]:
    return [
        *messages,
        {"role": "assistant", "content": raw},
        {"role": "user", "content": RETRY_INSTRUCTION},
    ]


def _still_missing(
    items: Sequence[tuple[int, Box, str]], result: TranslationResult
) -> list[tuple[int, Box, str]]:
    return [it for it in items if it[0] not in result.translations]


def _merge_reply(
    result: TranslationResult, raw: str, wanted: set[int]
) -> TranslationResult | None:
    """`result` plus the ids `raw` newly translates; None when it adds none."""
    # Only ids still missing are taken: the first reply saw the whole page at
    # once, so its answers stay, and its glossary terms keep their translation.
    added = _parse_reply(raw, wanted)
    if not added:
        return None
    known = {g["term"] for g in result.glossary}
    extra = [g for g in parse_glossary(raw) if g["term"] not in known]
    return TranslationResult(
        translations={**result.translations, **added},
        glossary=(result.glossary + extra)[:GLOSSARY_CAP],
    )


def _lists_translations(raw: str) -> bool:
    # A reply in some other shape did not follow the schema at all, which asking
    # again for the missing ids would not fix; only a translations list is short.
    obj = _extract_obj(raw or "")
    return obj is not None and isinstance(obj.get("translations"), list)


def _ask_until_complete(
    items: Sequence[tuple[int, Box, str]],
    result: TranslationResult,
    ask: Callable[[Sequence[tuple[int, Box, str]]], str],
) -> TranslationResult:
    """Batch re-ask while a reply adds ids, then one region per ask.

    A follow-up that adds nothing repeats itself, and stopping there left measured
    pages with 1 of 10 regions translated; asking a single region per request
    recovered every remaining id, so the stall falls back instead of giving up.
    At most one batch ask per round plus one ask per still-missing id.
    """
    while missing := _still_missing(items, result):
        merged = _merge_reply(result, ask(missing), {i for i, _, _ in missing})
        if merged is not None:
            result = merged
            continue
        for item in missing:
            one = _merge_reply(result, ask([item]), {item[0]})
            if one is not None:
                result = one
        break
    return result


async def _ask_until_complete_async(
    items: Sequence[tuple[int, Box, str]],
    result: TranslationResult,
    ask: Callable[[Sequence[tuple[int, Box, str]]], Awaitable[str]],
) -> TranslationResult:
    """`_ask_until_complete` over an awaiting ask, for the async request path."""
    while missing := _still_missing(items, result):
        merged = _merge_reply(result, await ask(missing), {i for i, _, _ in missing})
        if merged is not None:
            result = merged
            continue
        for item in missing:
            one = _merge_reply(result, await ask([item]), {item[0]})
            if one is not None:
                result = one
        break
    return result


def _parse_reply(raw: str, valid: set[int]) -> dict[int, str]:
    # Salvage even when the text parses as JSON: a reply cut after its first
    # entry can still close its braces, and the pairs it finished are real.
    translations = parse_translations(raw, valid)
    if translations:
        return translations
    return {
        i: t for i, t in _salvage_entries(raw) if i in valid and i not in translations
    }


_ENTRY = re.compile(r'\{\s*"id"\s*:\s*(\d+)\s*,\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"')
_TRANSLATIONS = re.compile(r'"translations"\s*:\s*\[')


def _closing_bracket(raw: str, start: int) -> int:
    """Index of the `]` that ends the array opened before `start`, quotes aware.

    A `]` inside a translation is just text, and cutting the scan there would
    lose every entry after it.
    """
    in_string = escaped = False
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "]":
            return i
    return -1


def _salvage_entries(raw: str) -> list[tuple[int, str]]:
    """Complete id/text pairs from a reply the model cut off mid-JSON.

    A long reply sometimes stops before its closing braces, and then a whole
    page's translations are thrown away even though most pairs are intact. Only
    the translations array is harvested: glossary entries carry the same keys.
    """
    start = _TRANSLATIONS.search(raw)
    if start is None:
        return []
    end = _closing_bracket(raw, start.end())
    entries: list[tuple[int, str]] = []
    for m in _ENTRY.finditer(raw, start.end(), end if end >= 0 else len(raw)):
        try:
            text = json.loads(f'"{m.group(2)}"')
        except ValueError:
            continue
        if isinstance(text, str) and text.strip():
            entries.append((int(m.group(1)), text.strip()))
    return entries


class LlmTranslator:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 90.0,
        client: httpx.Client | None = None,
        async_client: httpx.AsyncClient | None = None,
        vision: bool = True,
    ):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self.model = model
        self.vision = vision
        self.timeout_s = timeout_s
        # Injected clients belong to the caller; only clients created here may be
        # released by aclose(), otherwise a test or a shared transport is closed
        # from under its owner.
        self._owns_client = client is None
        self._owns_async_client = async_client is None
        self._client = client or httpx.Client()
        self._async_client = async_client or httpx.AsyncClient()
        # Structured outputs are tried first and dropped for good on rejection.
        self._structured = True

    async def aclose(self) -> None:
        """Release owned clients so per-request translators do not leak them."""
        try:
            if self._owns_async_client:
                await self._async_client.aclose()
        finally:
            if self._owns_client:
                self._client.close()

    def _redact(self, text: str) -> str:
        # An upstream error can echo the credential; it must not reach the
        # extension, whose user typed that key into a local form.
        key = self._api_key.strip()
        return text.replace(key, "[redacted]") if key else text

    def _content(self, r: httpx.Response) -> str:
        # Redact the whole body first: bounding before redaction would leak the
        # prefix of a key that straddles the cut.
        text = self._redact(r.text)
        if r.status_code != 200:
            raise TranslationError(f"LLM HTTP {r.status_code}: {text[:200]}")
        try:
            content = r.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise TranslationError(f"LLM bad response: {text[:200]}") from e
        return content if isinstance(content, str) else ""

    def _body(self, messages: list[dict], ids: Sequence[int] | None) -> dict:
        body = {"model": self.model, "messages": messages, "temperature": 0.3}
        if ids and self._structured:
            body["response_format"] = response_schema(ids)
        return body

    def _rejects_schema(self, r: httpx.Response, ids: Sequence[int] | None) -> bool:
        # Providers without structured outputs answer 400/422 to the field. The
        # verdict sticks for this translator, so later pages do not pay for a
        # request that is bound to fail.
        if ids and self._structured and r.status_code in _SCHEMA_REJECTED:
            self._structured = False
            return True
        return False

    def _headers(self) -> dict:
        # A local provider needs no credential, and an empty Bearer header
        # would be rejected by servers that do look for one.
        if not self._api_key.strip():
            return {}
        return {"Authorization": f"Bearer {self._api_key}"}

    def _post(self, messages: list[dict], ids: Sequence[int] | None) -> httpx.Response:
        try:
            return self._client.post(
                self.url,
                headers=self._headers(),
                json=self._body(messages, ids),
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as e:
            raise TranslationError(f"LLM network error: {type(e).__name__}") from e

    async def _post_async(
        self, messages: list[dict], ids: Sequence[int] | None
    ) -> httpx.Response:
        # Only httpx.HTTPError is caught. CancelledError is a BaseException and is
        # deliberately allowed through: the whole point of this path is that
        # cancelling the task tears down the outbound request. Converting it to
        # TranslationError would make a user-requested stop indistinguishable
        # from a genuine failure, and the page would be marked errored.
        try:
            return await self._async_client.post(
                self.url,
                headers=self._headers(),
                json=self._body(messages, ids),
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as e:
            raise TranslationError(f"LLM network error: {type(e).__name__}") from e

    def _complete(self, messages: list[dict], ids: Sequence[int] | None = None) -> str:
        r = self._post(messages, ids)
        if self._rejects_schema(r, ids):
            r = self._post(messages, ids)
        return self._content(r)

    async def _complete_async(
        self, messages: list[dict], ids: Sequence[int] | None = None
    ) -> str:
        r = await self._post_async(messages, ids)
        if self._rejects_schema(r, ids):
            r = await self._post_async(messages, ids)
        return self._content(r)

    def translate(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
    ) -> dict[int, str]:
        return self.translate_full(
            page, items, src, tgt, prev_context, warnings, glossary
        ).translations

    def _messages(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None,
        glossary: Sequence[dict[str, str]],
    ) -> list[dict]:
        images = (
            build_vision_images(page, [(i, b) for i, b, _ in items], warnings)
            if self.vision
            else []
        )
        return build_messages(
            images,
            [(i, t) for i, _, t in items],
            src,
            tgt,
            prev_context,
            glossary,
            system_prompt=SYSTEM_PROMPT if self.vision else TEXT_SYSTEM_PROMPT,
        )

    def _read_all(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        ctx: Sequence[str],
        glossary: Sequence[dict[str, str]],
        warnings: list[str] | None = None,
    ) -> TranslationResult:
        """One reply per ask; regions a reply skips are asked again together.

        HY-MT2 7B sometimes answers a whole page with one region, as valid JSON,
        and a continuation turn barely fixes that (measured 1 of 7 recovered). A
        fresh request listing only the skipped regions gets all of them, 7 of 7.
        """
        messages = self._messages(page, items, src, tgt, ctx, warnings, glossary)
        ids = [i for i, _, _ in items]
        raw = self._complete(messages, ids)
        if _extract_obj(raw) is None:
            raw = self._complete(_retry_messages(messages, raw), ids)
        result = _result(raw, {i for i, _, _ in items})
        # A non-JSON reply can still close a brace twice and salvage real pairs;
        # those prove the model answered the page, so the rest is asked for. Only
        # a reply with nothing to salvage ends the page, since it satisfied
        # neither the schema nor the salvage pattern.
        if not result.translations and not _lists_translations(raw):
            return result
        return _ask_until_complete(
            items,
            result,
            lambda subset: self._complete(
                self._messages(page, subset, src, tgt, ctx, None, glossary),
                [i for i, _, _ in subset],
            ),
        )

    async def _read_all_async(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        ctx: Sequence[str],
        glossary: Sequence[dict[str, str]],
    ) -> TranslationResult:
        messages = self._messages(page, items, src, tgt, ctx, None, glossary)
        ids = [i for i, _, _ in items]
        raw = await self._complete_async(messages, ids)
        if _extract_obj(raw) is None:
            raw = await self._complete_async(_retry_messages(messages, raw), ids)
        result = _result(raw, {i for i, _, _ in items})
        if not result.translations and not _lists_translations(raw):
            return result
        return await _ask_until_complete_async(
            items,
            result,
            lambda subset: self._complete_async(
                self._messages(page, subset, src, tgt, ctx, None, glossary),
                [i for i, _, _ in subset],
            ),
        )

    def translate_full(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
    ) -> TranslationResult:
        glossary = [_glossary_dict(g) for g in glossary]
        if not items:
            return TranslationResult(translations={}, glossary=[])
        return self._read_all(page, items, src, tgt, prev_context, glossary, warnings)

    async def translate_async(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
    ) -> dict[int, str]:
        """Cancellable counterpart of `translate`.

        Awaiting an AsyncClient request means cancelling the task aborts the
        socket, which is what stops the provider continuing to bill for tokens.
        """
        result = await self.translate_async_full(
            page, items, src, tgt, prev_context, warnings, glossary
        )
        return result.translations

    async def translate_async_full(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
    ) -> TranslationResult:
        glossary = [_glossary_dict(g) for g in glossary]
        if not items:
            return TranslationResult(translations={}, glossary=[])
        return await self._read_all_async(page, items, src, tgt, prev_context, glossary)
