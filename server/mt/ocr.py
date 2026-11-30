"""OCR engines + page-level source language resolution (script fast-path).

Language is decided from Unicode script evidence, never by comparing
rec_scores across different language models.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

import numpy as np
from PIL import Image, ImageOps

from .schemas import Box

Evidence = Literal["high", "medium", "low", "explicit"]
Probe = Callable[[list[Image.Image]], tuple[str, float | None]]

JUNK_THRESHOLD = 0.5
BUBBLE_KEEP_SCORE = 0.60
MIN_SCRIPT_CHARS = 3
MIN_SCRIPT_RATIO = 0.15
LATIN_RATIO = 0.8
MIN_LATIN_CHARS = 5
ZH_MIN_DISTINCT = 3
JA_MIN_DISTINCT = 2

# Simplified forms that differ from both traditional and Japanese shinjitai
# (diff simplified-vs-traditional, minus characters shared with shinjitai).
ZH_ONLY = frozenset(
    "们这说过个问题时为么还对吗吧呢给让认识话语请谁读听见觉观视车东长门开关间"
    "买卖农进远运边达层岁爱发书乐兴举龙马鸟鱼风飞无业专丽习乡亲仅从众优伤"
    "钱银铁错闻阳阴队难页顶项须顺领颜饭饮驾鸡鲜头样实战单转传变济经续绿隐总"
)
# Shinjitai that differ from both traditional and simplified Chinese
# (diff shinjitai-vs-traditional, minus characters shared with simplified).
JA_ONLY = frozenset(
    "駅桜沢弁図広仏払売読歩渋浜険験検剣圧囲営栄円縄恵拡価気楽薬鉄単戦観権歳様"
    "黒県帰転伝対発変実辺済斎斉経続緑隠庁総聴徳姫雑涙悪亜込畑峠辻働枠"
)


@dataclass(frozen=True)
class OcrResult:
    text: str
    confidence: float | None


class OcrEngine(Protocol):
    def read(self, crop: Image.Image) -> OcrResult: ...


@dataclass
class ResolveResult:
    lang: str
    evidence: Evidence
    warnings: list[str] = field(default_factory=list)


def crop_with_padding(img: Image.Image, box: Box, pad: int = 4) -> Image.Image:
    x0 = max(0, box.x - pad)
    y0 = max(0, box.y - pad)
    x1 = min(img.width, box.x + box.w + pad)
    y1 = min(img.height, box.y + box.h + pad)
    return img.crop((x0, y0, x1, y1))


# Tight crops clip glyphs that touch the bubble border, which PP-OCRv5 then
# misreads; the margin scales with the box so small bubbles still get room.
PAD_MIN = 8
PAD_RATIO = 0.08
# Bright text on a dark bubble only reads reliably after inversion; the retry
# runs only on low-confidence reads so the common case costs one OCR call.
INVERT_CONFIDENCE = 0.65
DARK_BACKGROUND_LUMA = 128


def pad_for_crop(box: Box) -> int:
    return max(PAD_MIN, int(min(box.w, box.h) * PAD_RATIO))


def padded_crop(img: Image.Image, box: Box) -> Image.Image:
    """Crop with `pad_for_crop` margin; out-of-page margin repeats edge pixels.

    Black or white fill would read as a bubble border to the OCR model, so the
    edge is replicated, matching cv2.BORDER_REPLICATE.
    """
    pad = pad_for_crop(box)
    x0, y0 = box.x - pad, box.y - pad
    x1, y1 = box.x + box.w + pad, box.y + box.h + pad
    inside = img.crop(
        (
            max(0, x0),
            max(0, y0),
            min(img.width, x1),
            min(img.height, y1),
        )
    )
    arr = np.asarray(inside)
    before_x, after_x = max(0, -x0), max(0, x1 - img.width)
    before_y, after_y = max(0, -y0), max(0, y1 - img.height)
    if before_x or after_x or before_y or after_y:
        arr = np.pad(
            arr,
            ((before_y, after_y), (before_x, after_x), (0, 0)),
            mode="edge",
        )
    return Image.fromarray(arr)


def _mean_luma(img: Image.Image) -> float:
    return float(np.asarray(img.convert("L")).mean())


def read_crop(engine: "OcrEngine", page: Image.Image, box: Box) -> OcrResult:
    crop = padded_crop(page, box)
    first = engine.read(crop)
    if first.confidence is None or first.confidence >= INVERT_CONFIDENCE:
        return first
    if _mean_luma(crop) >= DARK_BACKGROUND_LUMA:
        return first
    retry = engine.read(ImageOps.invert(crop))
    if retry.confidence is not None and retry.confidence > first.confidence:
        return retry
    return first


def is_junk(text: str, kind: str, det_score: float) -> bool:
    """Drop OCR output with no real script content; keep short bubble exclamations.

    Short dialogue ("え?", "네?") is a complete utterance inside a confident
    bubble, so a single letter is enough there. Free-floating text needs three
    letters because background line art is often detected as text.
    """
    alpha = classify_scripts(text)["alphabetic"]
    if alpha == 0:
        return True
    if kind == "text_bubble" and det_score >= BUBBLE_KEEP_SCORE:
        return False
    return alpha < MIN_SCRIPT_CHARS


# Latin-script source languages share one recogniser: PP-OCRv5 maps pt, es, id
# and fr alike to latin_PP-OCRv5_mobile_rec, so listing them separately would
# load four copies of one model.
LATIN_SOURCE_LANGS = ("pt", "es", "id", "fr")


MANGA_V6_ENGINE = "ppocrv6:manga"

# Measured winners per source language under `auto`: golden-label corpus CER
# over the benchmark corpus (docs/ocr-bench-report.md, "auto" table), lower is
# better. A route within 0.5% absolute CER of the best is a tie, and a tie goes
# to the faster one.
#   ja  ppocrv6:manga    0.089 CER  0.13 s/box   (ppocrv6:ja-small 0.147,
#                                                 manga_ocr 0.277)
#   zh  ppocrv6:zh-small 0.074 CER  0.17 s/box   (ppocrv6:zh-medium is 0.072 but
#                                                 costs 2.07 s/box: a 0.2% gap,
#                                                 so the faster route wins)
#   ko  ppocrv5:korean   0.071 CER  0.11 s/box   (paddle:korean ties exactly at
#                                                 2.35 s/box)
#   en/pt/es/id/fr  ppocrv5:latin 0.007 CER 0.10 s/box
#       Latin shares one recogniser, and it is the only route that keeps the
#       accents: on the french fixture the english v5 dict read "Bien sur" and
#       "Å pied?" for "Bien sûr" and "À pied", and on the spanish one
#       "iCómo estás" for "¿Cómo estás". Script detection sends every Latin page
#       to "en" (it cannot tell the languages apart), so the "en" entry has to
#       be the multilingual dict too -- on the english fixture every route read
#       the same text, one character off, so nothing is lost.
AUTO_ENGINES = {
    "ja": MANGA_V6_ENGINE,
    "zh": "ppocrv6:zh-small",
    "ko": "ppocrv5:korean",
    "en": "ppocrv5:latin",
    "pt": "ppocrv5:latin",
    "es": "ppocrv5:latin",
    "id": "ppocrv5:latin",
    "fr": "ppocrv5:latin",
}


def choose_engine(ocr_engine: str, lang: str) -> str:
    if ocr_engine == "auto":
        # Every supported source language has a measured entry; the fallback is
        # only for a lang the API never actually sends.
        return AUTO_ENGINES.get(lang, "paddle:v5")
    if ocr_engine == "manga_ocr":
        # Explicit override: the reference manga recogniser, kept because it has
        # different failure modes (it follows column order but can invent text).
        return "manga_ocr"
    if ocr_engine in ("paddle", "ppocrv6"):
        if ocr_engine == "ppocrv6" and lang in ("ja", "zh"):
            # Opt-in: the v6 manga finetune is trained on japanese manga and
            # chinese manhua only, so ja and zh leave PP-OCRv5 while every other
            # language (Hangul and Latin have no dictionary in it) keeps its
            # paddle engine.
            return MANGA_V6_ENGINE
        if lang in LATIN_SOURCE_LANGS:
            return "paddle:latin"
        return "paddle:korean" if lang == "ko" else "paddle:v5"
    raise ValueError(f"unknown ocr_engine: {ocr_engine}")


# ---------- pure script fast-path ----------


def _script_of(ch: str) -> str | None:
    o = ord(ch)
    if 0xAC00 <= o <= 0xD7A3:
        return "hangul"
    if 0x3040 <= o <= 0x30FF or 0xFF66 <= o <= 0xFF9F:
        return "kana"
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
        return "han"
    if ("A" <= ch <= "Z") or ("a" <= ch <= "z") or 0x00C0 <= o <= 0x024F:
        return "latin"
    return None


def classify_scripts(text: str) -> dict[str, int]:
    """Count chars per script; `alphabetic` excludes spaces, digits, punctuation."""
    ev = {"hangul": 0, "kana": 0, "han": 0, "latin": 0, "alphabetic": 0}
    for ch in text:
        script = _script_of(ch)
        if script is not None:
            ev[script] += 1
            ev["alphabetic"] += 1
        elif ch.isalpha():
            ev["alphabetic"] += 1
    return ev


def _has_script(ev: dict[str, int], script: str) -> bool:
    n = ev[script]
    return n >= MIN_SCRIPT_CHARS and n >= MIN_SCRIPT_RATIO * ev["alphabetic"]


def resolve_from_probe(
    text: str, probe_confidence: float | None
) -> tuple[str | None, Literal["high", "ambiguous"]]:
    if probe_confidence is not None and probe_confidence < JUNK_THRESHOLD:
        return None, "ambiguous"
    ev = classify_scripts(text)
    if _has_script(ev, "kana"):
        return "ja", "high"
    if _has_script(ev, "hangul"):
        return "ko", "high"
    if ev["latin"] >= MIN_LATIN_CHARS and ev["latin"] >= LATIN_RATIO * ev["alphabetic"]:
        return "en", "high"
    return None, "ambiguous"


def split_han_only(text: str) -> tuple[str | None, Literal["medium", "ambiguous"]]:
    ev = classify_scripts(text)
    if ev["kana"] or ev["hangul"] or not ev["han"]:
        return None, "ambiguous"
    chars = set(text)
    if len(chars & ZH_ONLY) >= ZH_MIN_DISTINCT:
        return "zh", "medium"
    if len(chars & JA_ONLY) >= JA_MIN_DISTINCT:
        return "ja", "medium"
    return None, "ambiguous"


# ---------- orchestration ----------


def select_probe_crops(text_boxes: Sequence[Box], page_h: int, k: int = 3) -> list[Box]:
    """Largest box per vertical band (top/middle/bottom), topped up by area."""
    if not text_boxes or k <= 0:
        return []
    by_area = sorted(text_boxes, key=lambda b: b.w * b.h, reverse=True)
    band_h = max(1, page_h) / k
    picks: list[Box] = []
    for band in range(k):
        for b in by_area:
            center = b.y + b.h / 2
            if min(int(center // band_h), k - 1) == band:
                picks.append(b)
                break
    for b in by_area:
        if len(picks) >= k:
            break
        if b not in picks:
            picks.append(b)
    return sorted(picks[:k], key=lambda b: b.y)


def _fallback_lang(texts: Sequence[str]) -> str:
    ev = classify_scripts("".join(texts))
    counts = {"ja": ev["kana"], "ko": ev["hangul"], "en": ev["latin"], "zh": ev["han"]}
    best = max(counts, key=lambda lang: counts[lang])
    # Nothing readable at all: default to manga's most common source.
    return best if counts[best] else "ja"


def resolve_source_lang(
    crops: list[Image.Image], requested: str, primary: Probe, korean: Probe
) -> ResolveResult:
    if requested != "auto":
        return ResolveResult(requested, "explicit", [])

    text, conf = primary(crops)
    lang, _ = resolve_from_probe(text, conf)
    if lang:
        return ResolveResult(lang, "high", [])

    lang, _ = split_han_only(text)
    if lang:
        return ResolveResult(lang, "medium", [])

    ko_text, _ = korean(crops)
    if _has_script(classify_scripts(ko_text), "hangul"):
        return ResolveResult("ko", "medium", [])

    ev = classify_scripts(text)
    han_only = ev["han"] > 0 and ev["han"] == ev["alphabetic"]
    lang = "zh" if han_only else _fallback_lang([text, ko_text])
    warning = (
        f"source language auto-detection inconclusive (evidence=low); using {lang}"
    )
    return ResolveResult(lang, "low", [warning])


# ---------- engines (lazy, cached by key) ----------

PADDLE_ARGS = {
    "paddle:v5": {"lang": "ch"},
    "paddle:korean": {"lang": "korean"},
    # The Latin languages all resolve to latin_PP-OCRv5_mobile_rec, which reads
    # their accents exactly; the chinese-dict probe misreads them ("Vocè nǎo",
    # "Amanhǎ", and "Bientot ... A pied" for french).
    "paddle:latin": {"lang": "pt"},
}

# Server models cost 4-15s per vertical bubble crop on CPU (measured 2026-10-01);
# mobile does the whole page in ~6s and a crop in ~0.4s. Pinning any model name
# makes PaddleOCR ignore `lang`, so only the zh-dict primary probe may pin models;
# `lang="korean"` already resolves to a mobile rec with the Hangul dict.
PADDLE_MODELS = {
    "paddle:v5": {
        "text_detection_model_name": "PP-OCRv5_mobile_det",
        "text_recognition_model_name": "PP-OCRv5_mobile_rec",
    },
}


class PaddleOcrEngine:
    def __init__(self, key: str):
        from paddleocr import PaddleOCR

        if key not in PADDLE_ARGS:
            raise ValueError(f"unknown paddle engine: {key}")
        self.key = key
        self._ocr = PaddleOCR(
            **PADDLE_ARGS[key],
            ocr_version="PP-OCRv5",
            **PADDLE_MODELS.get(key, {}),
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            # Paddle 3.3 oneDNN/PIR bug: ConvertPirAttribute2RuntimeAttribute.
            enable_mkldnn=False,
        )

    def read(self, crop: Image.Image) -> OcrResult:
        res = self._ocr.predict(np.asarray(crop.convert("RGB")))
        texts: list[str] = []
        scores: list[float] = []
        for page in res:
            for t, s in zip(page["rec_texts"], page["rec_scores"], strict=True):
                if t.strip():
                    texts.append(t)
                    scores.append(float(s))
        conf = sum(scores) / len(scores) if scores else 0.0
        return OcrResult("".join(texts), conf)


class MangaOcrEngine:
    def __init__(self):
        from manga_ocr import MangaOcr

        self._mocr = MangaOcr()

    def read(self, crop: Image.Image) -> OcrResult:
        return OcrResult(self._mocr(crop.convert("RGB")), None)


# ---------- rapidocr engines (onnxruntime): PP-OCRv6 family + PP-OCRv5 picks

# Shared by every rapidocr route: read_crop and is_junk filter on raw scores
# themselves, so text_score 0.0 keeps every line, and the textline-orientation
# model is a load we never need (page boxes are already upright).
RAPID_COMMON = {
    "Global.use_cls": False,
    "Global.text_score": 0.0,
}
# Every rapidocr route reads bubble crops, never a full page, and those crops
# already carry page-resolution glyphs: upscaling a small bubble to a fixed
# short side (rapidocr's `min` default) would hand the recogniser a text size it
# never saw in training. One resize policy for the whole family, so the
# benchmark compares recognisers rather than resize strategies.
RAPID_DET_CROPS = {
    "Det.limit_type": "max",
    "Det.limit_side_len": 960,
}

# Kellenok/PP-OCRv6_manga v0.2: a manga/anime finetune of PP-OCRv6 (tiny det +
# small rec, ~23 MB of ONNX) that reads japanese lettering, rare kanji and SFX
# far better than PP-OCRv5. Both files ship FP32 and FP16; FP32 matches Paddle
# output exactly and is what runs here (onnxruntime, CPU).
V6_MANGA_REPO = "Kellenok/PP-OCRv6_manga"
# Last v0.2 commit: the v0.3 release deleted the v0.2 files from main.
V6_MANGA_REVISION = "02af751fcea728fba69ee421a95838f3e549daa2"
V6_MANGA_FILES = {
    "Det.model_path": "det/manga_det_v0.2.onnx",
    "Rec.model_path": "rec/manga_rec_v0.2.onnx",
    "Rec.rec_keys_path": "ppocrv6_dict.txt",
}
# The model card's DB post-processing: its 0.3/0.5/1.6 defaults lose lines on
# light, thin bubbles, so the finetune runs with the thresholds it was measured
# with instead.
V6_MANGA_PARAMS = {
    **RAPID_COMMON,
    **RAPID_DET_CROPS,
    "Det.thresh": 0.15,
    "Det.box_thresh": 0.25,
    "Det.unclip_ratio": 1.4,
}

# Official PP-OCRv6: one multilingual model per size, so the key names the
# language it is asked for. `japan` is absent from the tiny language set in
# rapidocr's default_models.yaml, which is why there is no ppocrv6:ja-tiny.
V6_ROUTES: dict[str, tuple[str, str]] = {
    "ppocrv6:ja-small": ("small", "japan"),
    "ppocrv6:ja-medium": ("medium", "japan"),
    "ppocrv6:zh-tiny": ("tiny", "ch"),
    "ppocrv6:zh-small": ("small", "ch"),
    "ppocrv6:zh-medium": ("medium", "ch"),
    "ppocrv6:en-small": ("small", "en"),
    # pt, es and id all resolve to the same multilingual model, as they do for
    # the paddle latin engine; "pt" is the code our latin fixtures exercise.
    "ppocrv6:latin-small": ("small", "pt"),
}
# PP-OCRv5 recognisers: Hangul has no PP-OCRv6 dictionary at all, and the stock
# routes are what the paddle engines wrap, so they are the ones to measure.
V5_ROUTES: dict[str, tuple[str, str]] = {
    "ppocrv5:korean": ("korean", "mobile"),
    "ppocrv5:latin": ("latin", "mobile"),
    "ppocrv5:en": ("en", "mobile"),
    "ppocrv5:ch-mobile": ("ch", "mobile"),
    "ppocrv5:ch-server": ("ch", "server"),
}


def _v6_params(size: str, rec_lang: str) -> dict:
    """One official PP-OCRv6 route; det and rec share the size."""
    from rapidocr import EngineType, ModelType, OCRVersion

    return {
        **RAPID_COMMON,
        **RAPID_DET_CROPS,
        "Det.engine_type": EngineType.ONNXRUNTIME,
        "Det.ocr_version": OCRVersion.PPOCRV6,
        "Det.model_type": ModelType(size),
        "Rec.engine_type": EngineType.ONNXRUNTIME,
        "Rec.ocr_version": OCRVersion.PPOCRV6,
        "Rec.model_type": ModelType(size),
        "Rec.lang_type": rec_lang,
    }


def _v5_params(rec_lang: str, rec_size: str = "mobile") -> dict:
    """One PP-OCRv5 route; det stays on the mobile model, as paddle does."""
    from rapidocr import EngineType, ModelType, OCRVersion

    return {
        **RAPID_COMMON,
        **RAPID_DET_CROPS,
        "Det.engine_type": EngineType.ONNXRUNTIME,
        "Det.ocr_version": OCRVersion.PPOCRV5,
        "Det.model_type": ModelType.MOBILE,
        "Rec.engine_type": EngineType.ONNXRUNTIME,
        "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.model_type": ModelType(rec_size),
        "Rec.lang_type": rec_lang,
    }


def rapid_params(key: str) -> dict:
    """RapidOCR params for an engine key, or raise if the key is not one.

    The version enums come from rapidocr itself and are built here rather than
    at import time, so a missing rapidocr/onnxruntime install only breaks the
    keys that need it.
    """
    if key == MANGA_V6_ENGINE:
        from huggingface_hub import hf_hub_download

        params = dict(V6_MANGA_PARAMS)
        for name, filename in V6_MANGA_FILES.items():
            params[name] = hf_hub_download(
                V6_MANGA_REPO, filename, revision=V6_MANGA_REVISION
            )
        return params

    if key in V6_ROUTES:
        size, rec_lang = V6_ROUTES[key]
        return _v6_params(size, rec_lang)

    if key in V5_ROUTES:
        rec_lang, rec_size = V5_ROUTES[key]
        return _v5_params(rec_lang, rec_size)

    raise ValueError(f"unknown rapidocr engine: {key}")


def is_rapid_engine(key: str) -> bool:
    return key == MANGA_V6_ENGINE or key in V6_ROUTES or key in V5_ROUTES


def _spans(boxes) -> list[tuple[float, float, float, float]]:
    """(x0, y0, x1, y1) for each detected line; rapidocr hands back quads."""
    spans = []
    for box in boxes:
        arr = np.asarray(box, dtype=float).reshape(-1, 2)
        spans.append(
            (float(arr[:, 0].min()), float(arr[:, 1].min()),
             float(arr[:, 0].max()), float(arr[:, 1].max()))
        )
    return spans


def is_vertical_layout(boxes) -> bool:
    """True when the detected lines stand in columns, as japanese ones do."""
    spans = _spans(boxes)
    aspects = [(x1 - x0) / (y1 - y0) for x0, y0, x1, y1 in spans if y1 > y0]
    if not aspects:
        return False
    return float(np.median(aspects)) < 0.8


def column_order(boxes) -> list[int]:
    """Line indexes in japanese reading order: columns right to left, down each.

    The recogniser itself reads a column correctly but hands the columns back
    left to right, so a bubble with two vertical columns comes out with its
    words swapped. Only used when `is_vertical_layout` says the crop is set in
    columns; horizontal lines are already in reading order.
    """
    spans = _spans(boxes)
    widths = [x1 - x0 for x0, _, x1, _ in spans]
    tolerance = max(8.0, 0.6 * float(np.median(widths)))
    columns: list[tuple[float, list[int]]] = []
    for index in sorted(range(len(spans)), key=lambda i: -spans[i][0]):
        x0, _, x1, _ = spans[index]
        center = (x0 + x1) / 2
        for column_center, members in columns:
            if abs(center - column_center) <= tolerance:
                members.append(index)
                break
        else:
            columns.append((center, [index]))
    order: list[int] = []
    for _, members in columns:
        order.extend(sorted(members, key=lambda i: spans[i][1]))
    return order


class RapidOcrEngine:
    """Any rapidocr route (manga finetune or an official v6/v5 model)."""

    def __init__(self, key: str):
        from rapidocr import RapidOCR

        self.key = key
        self._ocr = RapidOCR(params=rapid_params(key))

    def read(self, crop: Image.Image) -> OcrResult:
        res = self._ocr(np.asarray(crop.convert("RGB")))
        # Nothing found leaves txts/scores as None; blank lines are dropped
        # without losing the score/line pairing.
        rows = list(zip(res.txts or (), res.scores or (), strict=True))
        if len(rows) > 1 and res.boxes is not None and is_vertical_layout(res.boxes):
            rows = [rows[i] for i in column_order(res.boxes)]
        pairs = [(t, float(s)) for t, s in rows if t.strip()]
        conf = sum(s for _, s in pairs) / len(pairs) if pairs else 0.0
        return OcrResult("".join(t for t, _ in pairs), conf)


_ENGINES: dict[str, OcrEngine] = {}


def get_engine(key: str) -> OcrEngine:
    if key not in _ENGINES:
        if key == "manga_ocr":
            _ENGINES[key] = MangaOcrEngine()
        elif is_rapid_engine(key):
            _ENGINES[key] = RapidOcrEngine(key)
        else:
            _ENGINES[key] = PaddleOcrEngine(key)
    return _ENGINES[key]


def make_probe(key: str, get: Callable[[str], OcrEngine] | None = None) -> Probe:
    """Probe callable over crops; engine is loaded only when first called."""
    getter = get or get_engine

    def probe(crops: list[Image.Image]) -> tuple[str, float | None]:
        engine = getter(key)
        results = [engine.read(c) for c in crops]
        scored = [r.confidence for r in results if r.text and r.confidence is not None]
        conf = sum(scored) / len(scored) if scored else 0.0
        return "\n".join(r.text for r in results if r.text), conf

    return probe
