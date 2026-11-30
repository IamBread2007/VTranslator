"""Google provider: one POST per region, segments joined in order.

Every test drives an httpx.MockTransport, so nothing touches the network.
"""

from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from mt.google import GoogleTranslator
from mt.schemas import Box, LlmOptions
from mt.translator import TranslationError

PAGE = Image.new("RGB", (4, 4))
BOX = Box(x=0, y=0, w=4, h=4)


def _reply(*segments: str, detected: str = "ja") -> httpx.Response:
    # Real shape: a top-level list whose [0] holds one
    # [translated, source, ...] list per segment.
    return httpx.Response(
        200,
        json=[[[s, f"source{i}"] for i, s in enumerate(segments)], None, detected],
    )


def _translator(handler) -> GoogleTranslator:
    return GoogleTranslator(client=httpx.Client(transport=httpx.MockTransport(handler)))


def _form(req: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(req.content.decode())


def test_segments_are_joined_in_order():
    translator = _translator(lambda req: _reply("Xin chào ", "thế giới"))
    result = translator.translate_full(
        PAGE, [(1, BOX, "こんにちは世界")], "ja", "vi", []
    )
    assert result.translations == {1: "Xin chào thế giới"}
    assert result.glossary == []


def test_multi_segment_reply_keeps_every_segment():
    translator = _translator(lambda req: _reply("Dòng một\n", "Dòng hai\n", "Dòng ba"))
    result = translator.translate_full(
        PAGE, [(4, BOX, "一行目\n二行目\n三行目")], "ja", "vi", []
    )
    assert result.translations == {4: "Dòng một\nDòng hai\nDòng ba"}


def test_region_maps_src_to_google_language_codes():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return _reply("x")

    translator = _translator(handler)
    translator.translate_full(PAGE, [(1, BOX, "こんにちは")], "ja", "vi", [])
    translator.translate_full(PAGE, [(2, BOX, "你好")], "zh", "vi", [])

    assert seen[0].method == "POST"
    assert _form(seen[0])["sl"] == ["ja"]
    assert _form(seen[1])["sl"] == ["zh-CN"]
    assert _form(seen[0])["q"] == ["こんにちは"]
    assert _form(seen[0])["tl"] == ["vi"]
    assert _form(seen[0])["dt"] == ["t"]


def test_empty_source_is_skipped_without_a_request():
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return _reply("x")

    translator = _translator(handler)
    result = translator.translate_full(
        PAGE, [(1, BOX, "  \n\t"), (2, BOX, "ok")], "ja", "vi", []
    )

    assert len(calls) == 1
    assert result.translations == {2: "x"}


def test_http_429_becomes_translation_error_mentioning_the_status():
    translator = _translator(lambda req: httpx.Response(429, text="too many"))

    with pytest.raises(TranslationError, match="429"):
        translator.translate_full(PAGE, [(1, BOX, "こんにちは")], "ja", "vi", [])


def test_translations_keep_their_region_ids_with_one_post_each():
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return _reply(f"<{_form(req)['q'][0]}>")

    translator = _translator(handler)
    result = translator.translate_full(
        PAGE, [(7, BOX, "一"), (9, BOX, "二")], "ja", "vi", []
    )

    assert result.translations == {7: "<一>", 9: "<二>"}
    assert len(calls) == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"d": [[["x"]]]},
        ["not a segment list"],
    ],
)
def test_malformed_payload_becomes_translation_error(payload):
    translator = _translator(lambda req: httpx.Response(200, json=payload))

    with pytest.raises(TranslationError, match="bad response"):
        translator.translate_full(PAGE, [(1, BOX, "こんにちは")], "ja", "vi", [])


def test_llm_options_accepts_google_without_url_or_model():
    opts = LlmOptions(kind="google", base_url="", model="")

    assert opts.kind == "google"
    assert opts.vision is True


def test_llm_options_still_rejects_empty_model_for_openai():
    with pytest.raises(ValidationError):
        LlmOptions(kind="openai", base_url="http://127.0.0.1:8080/v1", model="")
