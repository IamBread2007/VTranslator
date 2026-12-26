import asyncio
import base64
import io
import json
import logging
from typing import Any

import pytest
from PIL import Image, ImageDraw

import mt.pipeline as pipeline_module
from mt.__main__ import _parse_env_fallbacks, build_pipeline
from mt.config import Settings
from mt.google import GoogleTranslator
from mt.ocr import OcrResult
from mt.pipeline import (
    ImageTooLargeError,
    Pipeline,
    ProviderNotConfiguredError,
    UnsupportedImageError,
)
from mt.pool import EndpointRegistry, EndpointSpec
from mt.schemas import (
    AddressEntry,
    Box,
    CropTranslateOptions,
    GlossaryEntry,
    LlmOptions,
    Style,
    TranslateOptions,
)
from mt.style import estimate_style
from mt.translator import (
    HyMt3Translator,
    LlmTranslator,
    TranslationError,
    TranslationResult,
)


class FakeDet:
    def __init__(self, items):
        self.items = items
        self.calls = 0

    def detect(self, img):
        self.calls += 1
        return self.items


class FakeOcr:
    def read(self, crop):
        return OcrResult(text="テキスト", confidence=0.9)


class EmptyOcr:
    """The detector saw text but the recognizer came back with nothing."""

    def read(self, crop):
        return OcrResult(text="", confidence=0.9)


class FakeTr:
    def __init__(self, reply="Chữ"):
        self.calls = 0
        self.reply = reply

    def translate(self, page, items, src, tgt, prev_context, warnings=None):
        self.calls += 1
        return {items[0][0]: self.reply} if self.reply else {}


class NoopInpainter:
    def inpaint(self, page, blocks):
        return page.copy()


class ClosableTr(FakeTr):
    """A request-owned translator that records pipeline cleanup."""

    def __init__(self, reply="Chữ"):
        super().__init__(reply)
        self.closed = 0

    async def aclose(self):
        self.closed += 1


class FailingTr(ClosableTr):
    def translate(self, page, items, src, tgt, prev_context, warnings=None):
        self.calls += 1
        raise TranslationError("upstream failed")


class CloseRaisingTr(ClosableTr):
    """Cleanup fails; the pipeline must log that, not surface it."""

    async def aclose(self):
        self.closed += 1
        raise RuntimeError("close failed")


class FailingCloseTr(FailingTr, CloseRaisingTr):
    """Translation and cleanup both fail: the translation error must win."""


def fake_style(*_args, **_kwargs):
    return Style(
        color="#000000",
        stroke_color="#ffffff",
        stroke_width=0,
        font_px=20,
        font="dialogue",
    )


def default_text_items():
    return [
        (Box(x=0, y=0, w=200, h=200), "bubble", 0.9),
        (Box(x=40, y=40, w=100, h=60), "text_bubble", 0.9),
    ]


_UNSET: Any = object()


def make_pipeline(
    tmp_path,
    detector=None,
    translator=_UNSET,
    ocr=None,
    style_estimator=fake_style,
    inpainter=None,
    max_image_bytes=25 * 1024 * 1024,
    max_dimension=20000,
    max_pixels=30_000_000,
    llm_base_url="http://fallback",
    llm_vision=True,
    translator_factory=None,
    llm_api_key="",
    env_fallbacks=(),
    default_strategy="failover",
    endpoint_registry=None,
):
    return Pipeline(
        detector=detector or FakeDet(default_text_items()),
        get_ocr=lambda key: ocr or FakeOcr(),
        translator=FakeTr() if translator is _UNSET else translator,
        style_estimator=style_estimator,
        inpainter=inpainter or NoopInpainter(),
        cache_dir=tmp_path,
        ocr_engine="auto",
        llm_model="m",
        llm_base_url=llm_base_url,
        llm_vision=llm_vision,
        translator_factory=translator_factory,
        llm_api_key=llm_api_key,
        env_fallbacks=env_fallbacks,
        default_strategy=default_strategy,
        endpoint_registry=endpoint_registry,
        perception_config={"detector": "fake"},
        max_image_bytes=max_image_bytes,
        max_dimension=max_dimension,
        max_pixels=max_pixels,
    )


def _png(size=(300, 300)):
    b = io.BytesIO()
    Image.new("RGB", size, "white").save(b, "PNG")
    return b.getvalue()


def test_no_text_skips_llm(tmp_path):
    tr = FakeTr()
    det = FakeDet([(Box(x=0, y=0, w=100, h=100), "bubble", 0.9)])
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert r.blocks == [] and tr.calls == 0
    assert r.warnings == ["no text detected"]


def test_detected_but_unreadable_text_warns(tmp_path):
    # Path B (explicit source lang) used to ship warnings=[] even though the
    # detector found text and the recognizer read none of it. The extension then
    # painted blocks=[] as a successful translation of an untouched page.
    det = FakeDet([(Box(x=40, y=40, w=100, h=60), "text_free", 0.9)])
    tr = FakeTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr, ocr=EmptyOcr())
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert r.blocks == [] and tr.calls == 0
    assert "no readable text" in r.warnings


def test_style_is_measured_before_inpaint(tmp_path):
    seen = {}

    def style_fn(page, box, kind, line_count, mask_roi=None, source=""):
        seen["pixel"] = page.getpixel((0, 0))
        return fake_style()

    class BlackInpainter:
        def inpaint(self, page, blocks):
            return Image.new("RGB", page.size, "black")

    p = make_pipeline(tmp_path, style_estimator=style_fn, inpainter=BlackInpainter())
    p.run(_png(), TranslateOptions(source_lang="ja"))
    assert seen["pixel"] == (255, 255, 255)


def test_response_blocks_and_render_box(tmp_path):
    r = make_pipeline(tmp_path).run(_png(), TranslateOptions(source_lang="ja"))
    assert r.resolved_source_lang == "ja" and (r.width, r.height) == (300, 300)
    [b] = r.blocks
    assert (b.id, b.source, b.translation) == (1, "テキスト", "Chữ")
    # text inside bubble → bubble shrunk 12% per side
    assert b.render_box == Box(x=24, y=24, w=152, h=152)
    png = base64.b64decode(r.inpainted_png)
    assert Image.open(io.BytesIO(png)).size == (300, 300)


def test_bubble_text_boxes_merge_into_one_block(tmp_path):
    det = FakeDet(
        [
            (Box(x=0, y=0, w=200, h=200), "bubble", 0.9),
            (Box(x=30, y=40, w=60, h=60), "text_bubble", 0.9),
            (Box(x=110, y=40, w=60, h=60), "text_bubble", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det).run(
        _png(), TranslateOptions(source_lang="ja")
    )
    [b] = r.blocks
    # One bubble speaks once: both boxes are one translation drawn on the
    # bubble's single render box, instead of two texts overprinting.
    assert b.source == "テキスト\nテキスト"
    assert b.box == Box(x=30, y=40, w=140, h=60)
    assert b.render_box == Box(x=24, y=24, w=152, h=152)


def test_text_free_inside_a_bubble_renders_where_it_sits(tmp_path):
    det = FakeDet(
        [
            (Box(x=0, y=0, w=200, h=200), "bubble", 0.9),
            (Box(x=120, y=130, w=40, h=40), "text_free", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det).run(
        _png(), TranslateOptions(source_lang="ja")
    )
    [b] = r.blocks
    # Lettering on artwork is drawn in its own box, not across the bubble it
    # happens to sit in.
    assert b.render_box == Box(x=120, y=130, w=40, h=40)


def test_artwork_inside_a_read_bubble_is_dropped(tmp_path):
    det = FakeDet(
        [
            (Box(x=0, y=0, w=200, h=200), "bubble", 0.9),
            (Box(x=20, y=40, w=120, h=60), "text_bubble", 0.9),
            (Box(x=150, y=150, w=30, h=30), "text_free", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det).run(
        _png(), TranslateOptions(source_lang="ja")
    )
    # The bubble's speech is read; the free box inside it is a drawing the OCR
    # guessed at, and drawing it would overprint the bubble's translation.
    [b] = r.blocks
    assert b.kind == "text_bubble"
    assert b.source == "テキスト"


def test_style_reads_glyphs_not_the_bubble_fill(tmp_path):
    img = Image.new("RGB", (300, 300), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((20, 20, 280, 280), fill=(180, 180, 180))
    for x in range(40, 260, 14):
        draw.line((x, 50, x, 250), fill=(0, 0, 0), width=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    det = FakeDet(
        [
            (Box(x=20, y=20, w=260, h=260), "bubble", 0.9),
            (Box(x=20, y=20, w=260, h=260), "text_bubble", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det, style_estimator=estimate_style).run(
        buf.getvalue(), TranslateOptions(source_lang="ja")
    )
    [b] = r.blocks
    # Hairline glyphs on a grey bubble: a grown mask samples the fill and the
    # text mounts almost invisible, so the style mask must be undilated.
    assert int(b.style.color[1:3], 16) < 40, b.style.color


def test_long_flat_free_text_is_narration_with_source_intact(tmp_path):
    prose = "A single long line of prose with no newline at all"

    class ProseOcr:
        def read(self, crop):
            return OcrResult(text=prose, confidence=0.9)

    det = FakeDet([(Box(x=20, y=20, w=220, h=40), "text_free", 0.9)])
    r = make_pipeline(
        tmp_path, detector=det, ocr=ProseOcr(), style_estimator=estimate_style
    ).run(_png(), TranslateOptions(source_lang="ja"))
    [b] = r.blocks
    # RapidOCR flattens lines, so the style decision must come from the source
    # text itself, and the block must keep that source unchanged.
    assert b.style.font == "narration"
    assert b.source == prose


def test_missing_translation_falls_back_to_source(tmp_path):
    p = make_pipeline(tmp_path, translator=FakeTr(reply=""))
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert r.blocks[0].translation == "テキスト"
    assert "missing translation for id 1" in r.warnings


def test_same_context_hits_translation_cache(tmp_path):
    tr = FakeTr()
    p = make_pipeline(tmp_path, translator=tr)
    opts = TranslateOptions(source_lang="ja", prev_context=["A"])
    p.run(_png(), opts)
    p.run(_png(), opts)
    assert tr.calls == 1


def test_changed_context_misses_translation_only(tmp_path):
    det = FakeDet(default_text_items())
    tr = FakeTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    p.run(_png(), TranslateOptions(source_lang="ja", prev_context=["A"]))
    p.run(_png(), TranslateOptions(source_lang="ja", prev_context=["B"]))
    assert det.calls == 1  # perception reused
    assert tr.calls == 2  # translation invalidated


def test_changed_llm_model_misses_translation_only(tmp_path):
    # Cache keys must include the model: a different model may translate
    # differently, but perception (detect/OCR) results stay valid.
    det = FakeDet(default_text_items())
    tr = FakeTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    opts = TranslateOptions(source_lang="ja")
    p.run(_png(), opts)
    p.llm_model = "other-model"
    p.run(_png(), opts)
    assert det.calls == 1
    assert tr.calls == 2


def test_request_provider_overrides_default_translator(tmp_path):
    det = FakeDet(default_text_items())
    default_tr = FakeTr()
    request_tr = ClosableTr()
    seen: list[LlmOptions] = []

    def factory(llm: LlmOptions):
        seen.append(llm)
        return request_tr

    p = make_pipeline(
        tmp_path,
        detector=det,
        translator=default_tr,
        translator_factory=factory,
    )
    llm = LlmOptions(
        base_url="http://request:8080/v1/",
        api_key="request-secret-key",
        model="request-model",
        vision=False,
    )
    p.run(_png(), TranslateOptions(source_lang="ja", llm=llm))

    assert det.calls == 1
    assert default_tr.calls == 0
    assert request_tr.calls == 1
    assert request_tr.closed == 1
    assert seen[0].base_url == "http://request:8080/v1"
    assert seen[0].vision is False


def test_provider_identity_invalidates_translation_only(tmp_path):
    det = FakeDet(default_text_items())
    default_tr = FakeTr()
    translators: list[ClosableTr] = []

    def factory(_llm: LlmOptions):
        translator = ClosableTr()
        translators.append(translator)
        return translator

    p = make_pipeline(
        tmp_path,
        detector=det,
        translator=default_tr,
        translator_factory=factory,
    )
    variants = [
        LlmOptions(base_url="http://a", model="m", vision=True),
        LlmOptions(base_url="http://b", model="m", vision=True),
        LlmOptions(base_url="http://a", model="n", vision=True),
        LlmOptions(base_url="http://a", model="m", vision=False),
    ]
    for llm in variants:
        p.run(_png(), TranslateOptions(source_lang="ja", llm=llm))

    assert det.calls == 1
    assert default_tr.calls == 0
    assert sum(tr.calls for tr in translators) == len(variants)
    assert len(translators) == len(variants)
    assert all(tr.closed == 1 for tr in translators)


def test_changing_only_api_key_reuses_translation_cache(tmp_path, monkeypatch):
    # Host proxy exclusions must not affect this offline cache-key test.
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    det = FakeDet(default_text_items())
    default_tr = LlmTranslator("http://fallback", "fallback-secret-key", "m")
    request_tr = ClosableTr()
    key_parts: list[tuple] = []
    real_make_key = pipeline_module.make_key

    def spy(*parts):
        key_parts.append(parts)
        return real_make_key(*parts)

    monkeypatch.setattr(pipeline_module, "make_key", spy)

    p = make_pipeline(
        tmp_path,
        detector=det,
        translator=default_tr,
        translator_factory=lambda _llm: request_tr,
    )
    for key in ("first-secret-key", "second-secret-key"):
        p.run(
            _png(),
            TranslateOptions(
                source_lang="ja",
                llm=LlmOptions(base_url="http://request", model="m", api_key=key),
            ),
        )

    assert det.calls == 1
    assert request_tr.calls == 1
    assert request_tr.closed == 1
    material = json.dumps(key_parts, default=str)
    assert "first-secret-key" not in material
    assert "second-secret-key" not in material
    assert "fallback-secret-key" not in material


def test_factory_not_invoked_on_translation_cache_hit(tmp_path):
    det = FakeDet(default_text_items())
    request_tr = ClosableTr()
    factory_calls: list[LlmOptions] = []

    def factory(llm: LlmOptions):
        factory_calls.append(llm)
        return request_tr

    p = make_pipeline(
        tmp_path,
        detector=det,
        translator=FakeTr(),
        translator_factory=factory,
    )
    opts = TranslateOptions(
        source_lang="ja",
        llm=LlmOptions(base_url="http://request", model="m"),
    )
    p.run(_png(), opts)
    p.run(_png(), opts)

    assert det.calls == 1
    assert len(factory_calls) == 1
    assert request_tr.calls == 1
    assert request_tr.closed == 1


def test_request_translator_is_closed_after_success(tmp_path):
    tr = ClosableTr()
    p = make_pipeline(
        tmp_path,
        translator=FakeTr(),
        translator_factory=lambda _llm: tr,
    )
    p.run(
        _png(),
        TranslateOptions(
            source_lang="ja", llm=LlmOptions(base_url="http://request", model="m")
        ),
    )
    assert tr.calls == 1
    assert tr.closed == 1


def test_request_translator_is_closed_after_failure(tmp_path):
    tr = FailingTr()
    p = make_pipeline(
        tmp_path,
        translator=FakeTr(),
        translator_factory=lambda _llm: tr,
    )
    with pytest.raises(TranslationError):
        p.run(
            _png(),
            TranslateOptions(
                source_lang="ja", llm=LlmOptions(base_url="http://request", model="m")
            ),
        )
    assert tr.calls == 1
    assert tr.closed == 1


def test_close_failure_does_not_mask_a_translation_error(tmp_path, caplog):
    tr = FailingCloseTr()
    p = make_pipeline(
        tmp_path,
        translator=FakeTr(),
        translator_factory=lambda _llm: tr,
    )
    with (
        caplog.at_level(logging.WARNING, logger="mt.pipeline"),
        pytest.raises(TranslationError),
    ):
        p.run(
            _png(),
            TranslateOptions(
                source_lang="ja",
                llm=LlmOptions(base_url="http://request", model="m"),
            ),
        )
    assert tr.calls == 1
    assert tr.closed == 1
    assert "close failed" in caplog.text


def test_close_is_called_once_on_success_when_close_raises(tmp_path, caplog):
    tr = CloseRaisingTr()
    p = make_pipeline(
        tmp_path,
        translator=FakeTr(),
        translator_factory=lambda _llm: tr,
    )
    with caplog.at_level(logging.WARNING, logger="mt.pipeline"):
        resp = p.run(
            _png(),
            TranslateOptions(
                source_lang="ja",
                llm=LlmOptions(base_url="http://request", model="m"),
            ),
        )
    assert tr.calls == 1
    assert tr.closed == 1
    assert resp.blocks
    assert "close failed" in caplog.text


def test_build_pipeline_without_llm_env_has_no_default_translator(monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    init: dict[str, Any] = {"_env_file": None}
    settings = Settings(**init)
    assert settings.llm_base_url == settings.llm_api_key == settings.llm_model == ""
    assert build_pipeline(settings).translator is None


def test_llm_vision_env_reaches_the_pipeline(monkeypatch):
    # A text-only remote (a GGUF served by llama.cpp) must not make the local
    # server build and upload page images that the remote will discard.
    monkeypatch.setenv("LLM_BASE_URL", "http://remote")
    monkeypatch.setenv("LLM_MODEL", "gemma")
    monkeypatch.setenv("LLM_VISION", "false")
    settings = Settings(_env_file=None)
    assert settings.llm_vision is False
    pipe = build_pipeline(settings)
    assert pipe.llm_vision is False
    assert pipe.translator is not None and pipe.translator.vision is False

    monkeypatch.delenv("LLM_VISION")
    assert Settings(_env_file=None).llm_vision is True
    assert build_pipeline(Settings(_env_file=None)).translator.vision is True


def test_build_pipeline_selects_hymt3_translator_from_env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setenv("LLM_MODEL", "hy-mt3")
    monkeypatch.setenv("LLM_VISION", "false")
    pipe = build_pipeline(Settings(_env_file=None))
    tr = pipe.translator
    assert isinstance(tr, HyMt3Translator)
    assert tr.vision is False
    asyncio.run(tr.aclose())


def test_request_factory_selects_hymt3_for_a_saved_hymt3_profile():
    pipe = build_pipeline(Settings(_env_file=None))
    factory = pipe.translator_factory
    assert factory is not None
    hy = factory(
        LlmOptions(
            base_url="http://127.0.0.1:8080",
            model="kalle07/Hy-MT3-7B-heresy-ara-GGUF:Q4_K_M",
            vision=False,
        )
    )
    other = factory(LlmOptions(base_url="http://127.0.0.1:11434/v1", model="qwen2.5"))
    google = factory(LlmOptions(kind="google", base_url="", model=""))
    assert isinstance(hy, HyMt3Translator)
    assert type(other) is LlmTranslator
    assert isinstance(google, GoogleTranslator)

    async def close_all():
        await hy.aclose()
        await other.aclose()
        await google.aclose()

    asyncio.run(close_all())


def test_rejects_too_many_pixels_before_rgb_decode(tmp_path):
    p = make_pipeline(tmp_path, max_pixels=10_000)
    with pytest.raises(ImageTooLargeError):
        p.run(_png((200, 200)), TranslateOptions(source_lang="ja"))


def test_rejects_too_many_bytes(tmp_path):
    p = make_pipeline(tmp_path, max_image_bytes=10)
    with pytest.raises(ImageTooLargeError):
        p.run(_png(), TranslateOptions(source_lang="ja"))


def test_rejects_non_image(tmp_path):
    with pytest.raises(UnsupportedImageError):
        make_pipeline(tmp_path).run(b"not an image", TranslateOptions())


class FakeAsyncTr(FakeTr):
    """A translator with a cancellable async path that can be held open."""

    def __init__(self, reply="Chu", block=False):
        super().__init__(reply)
        self.block = block
        self.started = None
        self.cancelled = False

    async def translate_async(self, img, items, src, tgt, ctx, warnings=None):
        self.calls += 1
        if self.block:
            self.started = asyncio.get_event_loop().run_in_executor(None, self._never)
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return {items[0][0]: self.reply} if self.reply else {}

    @staticmethod
    def _never():
        return None


def test_run_async_returns_a_response(tmp_path):
    p = make_pipeline(tmp_path)
    r = asyncio.run(p.run_async(_png(), TranslateOptions(source_lang="ja")))
    assert r.blocks


def test_run_still_works_synchronously(tmp_path):
    # The CLI and the existing tests depend on this entry point.
    p = make_pipeline(tmp_path)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert r.blocks


def test_cancelling_before_the_llm_never_calls_the_translator(tmp_path):
    tr = FakeAsyncTr(block=True)
    p = make_pipeline(tmp_path, translator=tr)

    async def main():
        task = asyncio.create_task(
            p.run_async(_png(), TranslateOptions(source_lang="ja"))
        )
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert tr.cancelled is True


def test_perception_cache_survives_a_cancelled_llm_call(tmp_path):
    # Perception already ran; cancelling the LLM must keep its cache entry so a
    # retry is translation-only rather than a full re-perceive.
    tr = FakeAsyncTr(block=True)
    p = make_pipeline(tmp_path, translator=tr)

    async def first():
        task = asyncio.create_task(
            p.run_async(_png(), TranslateOptions(source_lang="ja"))
        )
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(first())

    tr2 = FakeAsyncTr(block=False)
    p2 = make_pipeline(tmp_path, translator=tr2)
    # Same cache dir and same inputs, so perception must come back from cache.
    asyncio.run(p2.run_async(_png(), TranslateOptions(source_lang="ja")))
    assert tr2.calls == 1


def test_no_translation_cache_entry_after_cancel(tmp_path):
    tr = FakeAsyncTr(block=True)
    p = make_pipeline(tmp_path, translator=tr)

    async def main():
        task = asyncio.create_task(
            p.run_async(_png(), TranslateOptions(source_lang="ja"))
        )
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    files = list((tmp_path / "translation").glob("*.json"))
    assert files == []


class FakeGlossaryTr:
    """Returns a glossary alongside translations and records the glossary it was given."""

    def __init__(self):
        self.received_glossary = None

    def translate_full(
        self, page, items, src, tgt, prev_context, warnings=None, glossary=()
    ):
        from mt.translator import TranslationResult

        self.received_glossary = list(glossary)
        gloss = [{"term": "Yuki", "translation": "Yuki", "note": "anh"}]
        return TranslationResult(translations={items[0][0]: "Chữ"}, glossary=gloss)

    def translate(
        self, page, items, src, tgt, prev_context, warnings=None, glossary=()
    ):
        return self.translate_full(
            page, items, src, tgt, prev_context, warnings, glossary
        ).translations


def test_glossary_is_returned_in_the_response(tmp_path):
    p = make_pipeline(tmp_path, translator=FakeGlossaryTr())
    resp = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert [g.model_dump() for g in resp.glossary] == [
        {"term": "Yuki", "translation": "Yuki", "note": "anh"}
    ]


def test_glossary_from_previous_page_is_fed_into_next_translation(tmp_path):
    tr = FakeGlossaryTr()
    p = make_pipeline(tmp_path, translator=tr)
    first = p.run(_png(), TranslateOptions(source_lang="ja"))
    p.run(
        _png(),
        TranslateOptions(source_lang="ja", prev_context=["x"], glossary=first.glossary),
    )
    assert tr.received_glossary == first.glossary


def test_glossary_is_capped_at_thirty_before_feeding_forward(tmp_path):
    from mt.schemas import GlossaryEntry

    big = [GlossaryEntry(term=f"t{i}", translation="v", note="") for i in range(40)]
    opts = TranslateOptions(source_lang="ja", glossary=big)
    assert len(opts.glossary) == 30


def test_glossary_change_invalidates_translation_cache(tmp_path):
    tr = FakeGlossaryTr()
    p = make_pipeline(tmp_path, translator=tr)
    p.run(_png(), TranslateOptions(source_lang="ja"))
    p.run(
        _png(),
        TranslateOptions(
            source_lang="ja",
            glossary=[GlossaryEntry(term="A", translation="B", note="")],
        ),
    )
    files = list((tmp_path / "translation").glob("*.json"))
    assert len(files) == 2, files


def test_translation_cache_key_separates_provider_kinds():
    # Otherwise identical inputs must still key apart: a Google translation and
    # an LLM translation of the same page are not interchangeable.
    openai = pipeline_module._provider_identity("openai", "http://a", "m", True)
    google = pipeline_module._provider_identity("google", "http://a", "m", True)

    assert openai != google
    assert pipeline_module.make_key("translation", *openai) != pipeline_module.make_key(
        "translation", *google
    )


@pytest.mark.parametrize(
    ("source_lang", "expected"),
    [
        ("ja", [(1, "Neighbor"), (2, "Upper speech"), (3, "Lower speech")]),
        ("en", [(1, "Upper speech"), (2, "Lower speech"), (3, "Neighbor")]),
    ],
)
def test_joined_bubble_lobes_stay_adjacent_in_response_and_translation(
    tmp_path, source_lang, expected
):
    class SequenceOcr:
        def __init__(self):
            self.texts = iter(["Lower speech", "Neighbor", "Upper speech"])

        def read(self, crop):
            return OcrResult(text=next(self.texts), confidence=0.9)

    class RecordingTr:
        def translate(self, page, items, src, tgt, prev_context, warnings=None):
            self.items = list(items)
            return {i: text for i, _box, text in items}

    det = FakeDet(
        [
            (Box(x=0, y=0, w=200, h=400), "bubble", 0.9),
            (Box(x=220, y=150, w=100, h=100), "bubble", 0.9),
            (Box(x=40, y=320, w=120, h=50), "text_bubble", 0.9),
            (Box(x=230, y=175, w=80, h=50), "text_bubble", 0.9),
            (Box(x=40, y=30, w=120, h=50), "text_bubble", 0.9),
        ]
    )
    tr = RecordingTr()
    r = make_pipeline(tmp_path, detector=det, ocr=SequenceOcr(), translator=tr).run(
        _png((320, 400)), TranslateOptions(source_lang=source_lang)
    )

    assert [(b.id, b.source) for b in r.blocks] == expected
    assert [(i, text) for i, _box, text in tr.items] == expected
    speeches = [b for b in r.blocks if b.source != "Neighbor"]
    assert not _overlap(speeches[0].render_box, speeches[1].render_box)


def test_nested_bubble_does_not_merge_with_outer_bubble_speech(tmp_path):
    det = FakeDet(
        [
            (Box(x=0, y=0, w=400, h=400), "bubble", 0.9),
            (Box(x=200, y=50, w=150, h=150), "bubble", 0.9),
            (Box(x=100, y=100, w=50, h=50), "text_bubble", 0.9),
            (Box(x=220, y=100, w=50, h=50), "text_bubble", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det).run(
        _png((400, 400)), TranslateOptions(source_lang="ja")
    )
    assert [(b.id, b.box, b.source) for b in r.blocks] == [
        (1, Box(x=220, y=100, w=50, h=50), "テキスト"),
        (2, Box(x=100, y=100, w=50, h=50), "テキスト"),
    ]
    assert r.blocks[0].render_box == Box(x=218, y=68, w=114, h=114)


def test_v12_perception_is_recomputed_before_translation(tmp_path, monkeypatch):
    class OldOcr:
        def read(self, crop):
            return OcrResult(text="Old perception", confidence=0.9)

    opts = TranslateOptions(source_lang="ja")
    data = _png()
    with monkeypatch.context() as old_version:
        old_version.setattr(pipeline_module, "PIPELINE_VERSION", "12")
        old = make_pipeline(tmp_path, ocr=OldOcr()).run(data, opts)
    assert old.blocks[0].source == "Old perception"

    det = FakeDet(default_text_items())
    tr = FakeTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    fresh = p.run(data, opts)
    assert fresh.blocks[0].source == "テキスト"
    assert det.calls == tr.calls == 1
    assert p.run(data, opts).blocks == fresh.blocks
    assert det.calls == tr.calls == 1


def _overlap(a: Box, b: Box) -> bool:
    return a.x < b.x + b.w and b.x < a.x + a.w and a.y < b.y + b.h and b.y < a.y + a.h


def _lobe_png(w, h):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "PNG")
    return buf.getvalue()


def test_two_speeches_in_a_joined_bubble_get_their_own_lobes(tmp_path):
    # Two speakers share one connected balloon. Drawn as one block, both
    # translations would land centred on the neck between them.
    det = FakeDet(
        [
            (Box(x=0, y=0, w=400, h=200), "bubble", 0.9),
            (Box(x=30, y=50, w=60, h=100), "text_bubble", 0.9),
            (Box(x=310, y=50, w=60, h=100), "text_bubble", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det).run(
        _lobe_png(400, 200), TranslateOptions(source_lang="ja")
    )
    assert len(r.blocks) == 2
    a, b = (blk.render_box for blk in r.blocks)
    assert not _overlap(a, b)
    for blk in r.blocks:
        rb = blk.render_box
        assert rb.x <= blk.box.x and blk.box.x + blk.box.w <= rb.x + rb.w
    # Manga reads right to left, so the right lobe speaks first.
    assert r.blocks[0].box.x > r.blocks[1].box.x


def test_stacked_speeches_in_a_tall_joined_bubble_split_top_and_bottom(tmp_path):
    det = FakeDet(
        [
            (Box(x=0, y=0, w=200, h=400), "bubble", 0.9),
            (Box(x=40, y=30, w=120, h=50), "text_bubble", 0.9),
            (Box(x=40, y=320, w=120, h=50), "text_bubble", 0.9),
        ]
    )
    r = make_pipeline(tmp_path, detector=det).run(
        _lobe_png(200, 400), TranslateOptions(source_lang="ja")
    )
    assert len(r.blocks) == 2
    top, bottom = sorted(r.blocks, key=lambda b: b.box.y)
    assert top.render_box.y + top.render_box.h <= bottom.render_box.y
    assert r.blocks[0].box.y < r.blocks[1].box.y


# ---------- Wave 2A: address rules, pool wiring, retry, crop recovery ----------


class ProviderTr:
    """Owned translator usable by both the single and pooled translation paths."""

    def __init__(self, fail_times=0, reply="Chữ"):
        self.fail_times = fail_times
        self.reply = reply
        self.calls = 0
        self.closed = 0
        self.last_address_rules = None
        self.last_prev_page = None

    def translate_full(
        self,
        page,
        items,
        src,
        tgt,
        prev_context,
        warnings=None,
        glossary=(),
        address_rules=(),
        prev_page=None,
    ):
        self.calls += 1
        self.last_address_rules = list(address_rules)
        self.last_prev_page = prev_page
        if self.calls <= self.fail_times:
            raise TranslationError(
                "LLM HTTP 429: slow down", status_code=429, retry_after="60"
            )
        return TranslationResult(
            translations={it[0]: self.reply for it in items},
            glossary=[],
        )

    async def aclose(self):
        self.closed += 1


class AddressTr:
    def __init__(self):
        self.calls = 0
        self.received = []

    def translate_full(
        self,
        page,
        items,
        src,
        tgt,
        prev_context,
        warnings=None,
        glossary=(),
        address_rules=(),
        prev_page=None,
    ):
        self.calls += 1
        self.received.append((list(address_rules), prev_page))
        return TranslationResult(
            translations={it[0]: "dịch " + it[2] for it in items},
            glossary=[],
            address_rules=[
                {
                    "speaker": "An",
                    "listener": "Binh",
                    "scene": "",
                    "self_form": "anh",
                    "address_form": "em",
                    "verified": False,
                }
            ],
        )


def test_address_rules_forwarded_returned_and_cached(tmp_path):
    det = FakeDet(default_text_items())
    tr = AddressTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)

    first = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert [r.model_dump() for r in first.address_rules] == [
        {
            "speaker": "An",
            "listener": "Binh",
            "scene": "",
            "self_form": "anh",
            "address_form": "em",
            "verified": False,
        }
    ]
    rules_in, prev = tr.received[0]
    assert rules_in == []
    assert prev is None

    rule = AddressEntry(
        speaker="An", listener="Binh", scene="", self_form="anh", address_form="em"
    )
    opts = TranslateOptions(source_lang="ja", address_rules=[rule])
    second = p.run(_png(), opts)
    assert tr.calls == 2
    rules_in, prev = tr.received[1]
    assert [r.model_dump() for r in rules_in] == [rule.model_dump()]
    assert prev is not None and prev.size == (300, 300)
    assert [r.model_dump() for r in second.address_rules] == [rule.model_dump()]

    # Same rules hit the translation cache; perception was reused throughout.
    third = p.run(_png(), opts)
    assert tr.calls == 2
    assert det.calls == 1
    assert [r.model_dump() for r in third.address_rules] == [rule.model_dump()]
    assert len(list((tmp_path / "translation").glob("*.json"))) == 2

    # A fresh process reloads the stored rules from the cache.
    tr2 = AddressTr()
    p2 = make_pipeline(tmp_path, detector=FakeDet(default_text_items()), translator=tr2)
    reloaded = p2.run(_png(), opts)
    assert tr2.calls == 0
    assert [r.model_dump() for r in reloaded.address_rules] == [rule.model_dump()]


def test_changing_address_rules_invalidates_translation_only(tmp_path):
    det = FakeDet(default_text_items())
    tr = AddressTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    p.run(_png(), TranslateOptions(source_lang="ja"))
    p.run(
        _png(),
        TranslateOptions(
            source_lang="ja",
            address_rules=[
                AddressEntry(
                    speaker="An",
                    listener="Binh",
                    scene="",
                    self_form="anh",
                    address_form="em",
                )
            ],
        ),
    )
    assert det.calls == 1
    assert tr.calls == 2


def test_last_page_is_bounded_copy_for_prev_page_context(tmp_path):
    tr = FakeTr()
    p = make_pipeline(tmp_path, translator=tr)
    p.run(_png((2000, 400)), TranslateOptions(source_lang="ja"))
    assert p._last_page is not None
    assert p._last_page.size == (1600, 320)


def test_failover_uses_backup_and_cools_primary(tmp_path):
    registry = EndpointRegistry()
    created: dict[str, list[ProviderTr]] = {"primary": [], "backup": []}

    def factory(llm: LlmOptions):
        name = "primary" if llm.base_url == "http://primary" else "backup"
        tr = ProviderTr(fail_times=5 if name == "primary" else 0)
        created[name].append(tr)
        return tr

    p = make_pipeline(
        tmp_path,
        translator=None,
        translator_factory=factory,
        endpoint_registry=registry,
    )
    opts = TranslateOptions(
        source_lang="ja",
        llm=LlmOptions(base_url="http://primary", api_key="pkey", model="m"),
        llm_fallbacks=[LlmOptions(base_url="http://backup", api_key="bkey", model="m")],
    )
    first = p.run(_png((300, 300)), opts)
    assert first.blocks[0].translation == "Chữ"
    assert len(created["primary"]) == 1
    assert created["primary"][0].calls == 1
    assert created["primary"][0].closed == 1
    assert len(created["backup"]) == 1
    assert created["backup"][0].calls == 1
    assert created["backup"][0].closed == 1
    primary_spec = EndpointSpec(base_url="http://primary", api_key="pkey", model="m")
    backup_spec = EndpointSpec(base_url="http://backup", api_key="bkey", model="m")
    assert registry.is_cooling_down(primary_spec)
    assert not registry.is_cooling_down(backup_spec)

    second = p.run(_png((301, 300)), opts)
    assert second.blocks[0].translation == "Chữ"
    # The cooled primary is skipped entirely; the backup answers again.
    assert len(created["primary"]) == 1
    assert len(created["backup"]) == 2
    assert created["backup"][1].calls == 1
    assert created["backup"][1].closed == 1


def test_round_robin_alternates_providers(tmp_path):
    registry = EndpointRegistry()
    used: list[str] = []

    def factory(llm: LlmOptions):
        used.append(llm.base_url)
        return ProviderTr()

    p = make_pipeline(
        tmp_path,
        translator=None,
        translator_factory=factory,
        endpoint_registry=registry,
    )
    opts = TranslateOptions(
        source_lang="ja",
        llm=LlmOptions(base_url="http://a", model="m"),
        llm_fallbacks=[LlmOptions(base_url="http://b", model="m")],
        llm_strategy="round_robin",
    )
    p.run(_png((300, 300)), opts)
    p.run(_png((301, 300)), opts)
    assert used == ["http://a", "http://b"]


def test_env_fallbacks_and_default_strategy_used_without_request_llm(tmp_path):
    registry = EndpointRegistry()
    used: list[str] = []

    def factory(llm: LlmOptions):
        used.append(llm.base_url)
        return ProviderTr()

    p = make_pipeline(
        tmp_path,
        translator=FakeTr(),
        translator_factory=factory,
        env_fallbacks=[LlmOptions(base_url="http://env-backup", model="m")],
        default_strategy="round_robin",
        endpoint_registry=registry,
    )
    opts = TranslateOptions(source_lang="ja")
    p.run(_png((300, 300)), opts)
    p.run(_png((301, 300)), opts)
    assert used == ["http://fallback", "http://env-backup"]


def test_env_primary_adapter_never_closes_shared_translator(tmp_path):
    inner = ProviderTr()
    p = make_pipeline(
        tmp_path,
        translator=inner,
        translator_factory=None,
        env_fallbacks=[LlmOptions(base_url="http://env-backup", model="m")],
    )
    resp = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert resp.blocks[0].translation == "Chữ"
    assert inner.calls == 1
    assert inner.closed == 0


def test_changing_only_fallback_api_key_reuses_translation_cache(tmp_path, monkeypatch):
    det = FakeDet(default_text_items())
    created: list[ProviderTr] = []

    def factory(_llm: LlmOptions):
        tr = ProviderTr()
        created.append(tr)
        return tr

    key_parts: list[tuple] = []
    real_make_key = pipeline_module.make_key

    def spy(*parts):
        key_parts.append(parts)
        return real_make_key(*parts)

    monkeypatch.setattr(pipeline_module, "make_key", spy)
    p = make_pipeline(
        tmp_path, detector=det, translator=None, translator_factory=factory
    )
    for key in ("backup-secret-one", "backup-secret-two"):
        p.run(
            _png(),
            TranslateOptions(
                source_lang="ja",
                llm=LlmOptions(
                    base_url="http://primary",
                    api_key="primary-secret",
                    model="m",
                ),
                llm_fallbacks=[
                    LlmOptions(
                        base_url="http://backup",
                        api_key=key,
                        model="m2",
                    )
                ],
            ),
        )

    assert det.calls == 1
    assert len(created) == 1
    assert created[0].calls == 1
    assert created[0].closed == 1
    material = json.dumps(key_parts, default=str)
    for secret in ("backup-secret-one", "backup-secret-two", "primary-secret"):
        assert secret not in material


def test_build_pipeline_parses_env_fallbacks_and_strategy():
    fallbacks = [
        {
            "base_url": "http://backup1",
            "api_key": "secret-1",
            "model": "m1",
            "vision": False,
        },
        {"kind": "google", "base_url": "", "model": ""},
    ]
    s = Settings(
        _env_file=None,
        llm_base_url="http://primary",
        llm_api_key="primary-secret",
        llm_model="m",
        llm_fallbacks_json=json.dumps(fallbacks),
        llm_strategy="round_robin",
    )
    pipe = build_pipeline(s)
    assert pipe.llm_api_key == "primary-secret"
    assert [f.model_dump() for f in pipe.env_fallbacks] == [
        LlmOptions.model_validate(f).model_dump() for f in fallbacks
    ]
    assert pipe.default_strategy == "round_robin"
    assert pipe.translator is not None
    asyncio.run(pipe.translator.aclose())


@pytest.mark.parametrize(
    "raw",
    [
        "{broken",
        '{"base_url":"http://x","model":"m"}',
        json.dumps([{"base_url": "http://x", "model": "m"}] * 9),
        json.dumps([{"base_url": "ftp://x", "model": "m"}]),
    ],
)
def test_build_pipeline_rejects_malformed_env_fallbacks(raw):
    s = Settings(
        _env_file=None,
        llm_base_url="http://primary",
        llm_model="m",
        llm_fallbacks_json=raw,
    )
    with pytest.raises(SystemExit) as exc:
        build_pipeline(s)
    assert "Invalid LLM_FALLBACKS_JSON" in str(exc.value)


def test_env_fallbacks_parser_blank_and_secret_safe_errors():
    assert _parse_env_fallbacks("") == []
    assert _parse_env_fallbacks("   ") == []
    raw = json.dumps(
        [{"base_url": "ftp://x", "model": "m", "api_key": "top-secret-key"}]
    )
    with pytest.raises(SystemExit) as exc:
        _parse_env_fallbacks(raw)
    assert "Invalid LLM_FALLBACKS_JSON" in str(exc.value)
    assert "top-secret-key" not in str(exc.value)


@pytest.mark.parametrize(
    ("source", "translated", "src", "tgt", "expected"),
    [
        ("テキスト", "テキスト", "ja", "ja", False),
        ("テキスト", "", "ja", "vi", True),
        ("テキスト", "   ", "ja", "vi", True),
        ("テキスト", None, "ja", "vi", True),
        ("テキスト", "Chữ", "ja", "vi", False),
        ("https://example.com/a", "https://example.com/a", "en", "vi", False),
        ("12345", "12345", "ja", "vi", False),
        ("...!", "...!", "ja", "vi", False),
        ("OK", "OK", "ja", "vi", False),
        ("Sfx!", "Sfx!", "ja", "vi", False),
        ("こんにちは", "こんにちは", "ja", "vi", True),
        ("こ", "こ", "ja", "vi", False),
        ("안녕하세요", "안녕하세요", "ko", "vi", True),
        ("Hello world", "Hello world", "ja", "vi", True),
        ("Xin chào bạn", "Xin chào bạn", "ja", "vi", False),
        ("abcdef", "abcdef", "en", "vi", True),
        ("abcde", "abcde", "en", "vi", False),
    ],
)
def test_needs_untranslated_retry_rules(source, translated, src, tgt, expected):
    assert (
        pipeline_module._needs_untranslated_retry(source, translated, src, tgt)
        is expected
    )


class EchoOnceTr:
    def __init__(self):
        self.calls: list[list[tuple[int, str]]] = []

    def translate_full(
        self, page, items, src, tgt, prev_context, warnings=None, glossary=()
    ):
        self.calls.append([(i, text) for i, _, text in items])
        if len(self.calls) == 1:
            return TranslationResult(
                translations={i: text for i, _, text in items}, glossary=[]
            )
        return TranslationResult(
            translations={i: "Bản dịch" for i, _, text in items}, glossary=[]
        )


def test_untranslated_echo_is_retried_once(tmp_path):
    tr = EchoOnceTr()
    p = make_pipeline(tmp_path, translator=tr)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert [b.translation for b in r.blocks] == ["Bản dịch"]
    assert tr.calls == [[(1, "テキスト")], [(1, "テキスト")]]


@pytest.mark.parametrize("text", ["OK", "Sfx!"])
def test_untranslated_short_tokens_are_not_retried(tmp_path, text):
    class TokenOcr:
        def read(self, crop):
            return OcrResult(text=text, confidence=0.9)

    class EchoTr:
        def __init__(self):
            self.calls = 0

        def translate_full(
            self, page, items, src, tgt, prev_context, warnings=None, glossary=()
        ):
            self.calls += 1
            return TranslationResult(
                translations={i: t for i, _, t in items}, glossary=[]
            )

    tr = EchoTr()
    p = make_pipeline(tmp_path, ocr=TokenOcr(), translator=tr)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert tr.calls == 1
    assert [b.translation for b in r.blocks] == [text]


class RetryFailingTr:
    def __init__(self):
        self.calls = 0

    def translate_full(
        self, page, items, src, tgt, prev_context, warnings=None, glossary=()
    ):
        self.calls += 1
        if self.calls == 1:
            return TranslationResult(
                translations={i: text for i, _, text in items}, glossary=[]
            )
        raise TranslationError("retry boom")


def test_untranslated_retry_failure_is_fail_open(tmp_path):
    tr = RetryFailingTr()
    p = make_pipeline(tmp_path, translator=tr)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert tr.calls == 2
    assert r.blocks[0].translation == "テキスト"
    assert "untranslated retry failed" in r.warnings


def test_untranslated_retry_still_missing_falls_back_to_source(tmp_path):
    class PartialMissingTwiceTr:
        def __init__(self):
            self.calls = 0

        def translate_full(
            self, page, items, src, tgt, prev_context, warnings=None, glossary=()
        ):
            self.calls += 1
            # Return block 1 on pass 1 and never translate block 2, so the
            # targeted retry runs once and block 2 still falls back to source.
            return TranslationResult(
                translations={1: "Một"} if any(i == 1 for i, _, _ in items) else {},
                glossary=[],
            )

    det = FakeDet(
        [
            (Box(x=0, y=0, w=120, h=120), "bubble", 0.9),
            (Box(x=150, y=0, w=120, h=120), "bubble", 0.9),
            (Box(x=20, y=20, w=80, h=60), "text_bubble", 0.9),
            (Box(x=170, y=20, w=80, h=60), "text_bubble", 0.9),
        ]
    )
    tr = PartialMissingTwiceTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert tr.calls == 2
    assert r.blocks[0].translation == "Một"
    assert r.blocks[1].translation == "テキスト"
    assert "missing translation for id 2" in r.warnings


class RetryMergingTr:
    def __init__(self):
        self.calls = 0

    def translate_full(
        self,
        page,
        items,
        src,
        tgt,
        prev_context,
        warnings=None,
        glossary=(),
        address_rules=(),
        prev_page=None,
    ):
        self.calls += 1
        if self.calls == 1:
            return TranslationResult(
                translations={i: text for i, _, text in items},
                glossary=[{"term": "A", "translation": "A1", "note": ""}],
                address_rules=[
                    {
                        "speaker": "An",
                        "listener": "Binh",
                        "scene": "",
                        "self_form": "anh",
                        "address_form": "em",
                        "verified": False,
                    }
                ],
            )
        return TranslationResult(
            translations={i: "Bản dịch" for i, _, text in items},
            glossary=[
                {"term": "A", "translation": "A2", "note": "dup"},
                {"term": "B", "translation": "B1", "note": ""},
            ],
            address_rules=[
                {
                    "speaker": "Binh",
                    "listener": "An",
                    "scene": "",
                    "self_form": "em",
                    "address_form": "anh",
                    "verified": False,
                },
                {
                    "speaker": "An",
                    "listener": "Binh",
                    "scene": "",
                    "self_form": "anh",
                    "address_form": "em",
                    "verified": True,
                },
            ],
        )


def test_untranslated_retry_merges_glossary_and_address_rules(tmp_path):
    tr = RetryMergingTr()
    p = make_pipeline(tmp_path, translator=tr)
    r = p.run(_png(), TranslateOptions(source_lang="ja"))
    assert r.blocks[0].translation == "Bản dịch"
    assert [g.term for g in r.glossary] == ["A", "B"]
    assert r.glossary[0].translation == "A1"
    by_pair = {(a.speaker, a.listener): a for a in r.address_rules}
    assert by_pair[("An", "Binh")].verified is True
    assert by_pair[("An", "Binh")].address_form == "em"
    assert by_pair[("Binh", "An")].address_form == "anh"


def test_translate_crop_offsets_blocks_and_inpaint_size(tmp_path):
    crop_box = Box(x=50, y=40, w=120, h=100)
    det = FakeDet(
        [
            (Box(x=10, y=10, w=100, h=80), "bubble", 0.9),
            (Box(x=20, y=20, w=60, h=30), "text_bubble", 0.9),
        ]
    )
    tr = FakeTr()
    p = make_pipeline(tmp_path, detector=det, translator=tr)
    r = p.translate_crop(
        _png((300, 300)),
        CropTranslateOptions(source_lang="ja", crop_box=crop_box),
    )
    assert r.crop_box == crop_box
    assert det.calls == 1
    png = base64.b64decode(r.crop_inpainted_png)
    assert Image.open(io.BytesIO(png)).size == (120, 100)
    [b] = r.blocks
    assert b.box == Box(x=70, y=60, w=60, h=30)
    assert b.render_box == Box(x=72, y=59, w=76, h=62)
    assert b.translation == "Chữ"


def test_translate_crop_empty_detector_falls_back_to_full_crop(tmp_path):
    crop_box = Box(x=50, y=40, w=120, h=100)
    det = FakeDet([])
    p = make_pipeline(tmp_path, detector=det, translator=FakeTr())
    r = p.translate_crop(
        _png((300, 300)),
        CropTranslateOptions(source_lang="ja", crop_box=crop_box),
    )
    [b] = r.blocks
    assert b.box == Box(x=50, y=40, w=120, h=100)
    assert b.render_box == Box(x=50, y=40, w=120, h=100)
    assert b.translation == "Chữ"


def test_translate_crop_clamps_box_to_page(tmp_path):
    p = make_pipeline(tmp_path, detector=FakeDet([]), translator=FakeTr())
    r = p.translate_crop(
        _png((300, 300)),
        CropTranslateOptions(
            source_lang="ja", crop_box=Box(x=250, y=200, w=200, h=200)
        ),
    )
    assert r.crop_box == Box(x=250, y=200, w=50, h=100)
    png = base64.b64decode(r.crop_inpainted_png)
    assert Image.open(io.BytesIO(png)).size == (50, 100)


def test_translate_crop_measures_style_before_inpaint(tmp_path):
    events: list[str] = []
    seen: dict[str, tuple[int, int, int]] = {}

    def style_fn(crop, box, kind, line_count, mask_roi=None, source=""):
        events.append("style")
        seen["pixel"] = crop.getpixel((0, 0))
        return fake_style()

    class RecordingInpainter:
        def inpaint(self, page, blocks):
            events.append("inpaint")
            return Image.new("RGB", page.size, "black")

    p = make_pipeline(
        tmp_path,
        detector=FakeDet([]),
        style_estimator=style_fn,
        inpainter=RecordingInpainter(),
    )
    r = p.translate_crop(
        _png((300, 300)),
        CropTranslateOptions(source_lang="ja", crop_box=Box(x=10, y=10, w=120, h=100)),
    )
    assert events == ["style", "inpaint"]
    assert seen["pixel"] == (255, 255, 255)
    png = base64.b64decode(r.crop_inpainted_png)
    img = Image.open(io.BytesIO(png))
    assert img.size == (120, 100)
    assert img.getpixel((0, 0))[:3] == (0, 0, 0)


@pytest.mark.parametrize(
    "crop_box",
    [
        Box(x=400, y=0, w=50, h=50),
        Box(x=0, y=0, w=3, h=50),
        Box(x=0, y=0, w=50, h=3),
    ],
)
def test_translate_crop_rejects_out_of_bounds_or_tiny_crop(tmp_path, crop_box):
    p = make_pipeline(tmp_path)
    with pytest.raises(UnsupportedImageError):
        p.translate_crop(
            _png((300, 300)),
            CropTranslateOptions(source_lang="ja", crop_box=crop_box),
        )


def test_translate_crop_missing_translation_warns_and_falls_back(tmp_path):
    p = make_pipeline(tmp_path, detector=FakeDet([]), translator=FakeTr(reply=""))
    r = p.translate_crop(
        _png((300, 300)),
        CropTranslateOptions(source_lang="ja", crop_box=Box(x=0, y=0, w=50, h=50)),
    )
    assert r.blocks[0].translation == "テキスト"
    assert "missing translation for id 1" in r.warnings


def test_translate_crop_rejects_missing_provider(tmp_path):
    p = make_pipeline(
        tmp_path,
        detector=FakeDet([]),
        translator=FakeTr(),
        llm_base_url="",
    )
    with pytest.raises(ProviderNotConfiguredError):
        p.translate_crop(
            _png((300, 300)),
            CropTranslateOptions(source_lang="ja", crop_box=Box(x=0, y=0, w=50, h=50)),
        )
