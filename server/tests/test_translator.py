import asyncio
import json

import httpx
import pytest
from PIL import Image

from mt.schemas import AddressEntry, Box
from mt.translator import (
    _SHARED_RULES,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    TEXT_SYSTEM_PROMPT,
    HyMt3Translator,
    LlmTranslator,
    TranslationError,
    TranslationResult,
    _parse_reply,
    build_hymt3_prompt,
    build_messages,
    build_vision_images,
    is_hymt3_model,
    parse_hymt3_reply,
    parse_translations,
    response_schema,
)


def test_prompt_version_is_bumped_past_the_generic_llm_prompt_entries():
    # v5 cache entries can hold pages that ended at 1 id because a reply that
    # salvaged a pair from non-JSON stopped the page instead of continuing into
    # the fallback; the version bump is what makes those entries stale.
    # v7: Hy-MT3 models get the plain delimiter prompt instead of the JSON
    # prompt, so v6 entries for those models are stale too.
    # v8: prompts ask for directional address rules and a bounded zoom-in
    # visual pronoun check, so v7 entries are stale.
    assert PROMPT_VERSION == "8"


def test_parse_plain_json():
    raw = '{"translations":[{"id":1,"text":"Chào"}]}'
    assert parse_translations(raw, {1}) == {1: "Chào"}


def test_parse_fenced_json_and_ignores_unknown_ids():
    raw = (
        'Đây:\n```json\n{"translations":[{"id":1,"text":"A"},{"id":9,"text":"B"}]}\n```'
    )
    assert parse_translations(raw, {1, 2}) == {1: "A"}


def test_parse_garbage_returns_empty():
    assert parse_translations("xin lỗi tôi không thể", {1}) == {}


def test_a_reply_cut_off_mid_json_keeps_its_complete_entries():
    # The model sometimes stops before the closing braces; the pairs it did
    # finish are real translations and a whole page must not be thrown away.
    raw = (
        '{"translations":[{"id":2,"text":"Gì vậy!? Không thấy đâu!!"},'
        '{"id":3,"text":"Thật sao~? Tớ muốn ăn kẹp "'
    )
    assert _parse_reply(raw, {2, 3, 4}) == {
        2: "Gì vậy!? Không thấy đâu!!",
        3: "Thật sao~? Tớ muốn ăn kẹp",
    }


def test_salvage_ignores_an_id_without_its_text():
    raw = '{"translations":[{"id":2,"text":"hai"},{"id":3,"text":'
    assert _parse_reply(raw, {2, 3}) == {2: "hai"}


def test_salvage_leaves_ids_outside_the_request_alone():
    raw = '{"translations":[{"id":7,"text":"bay"},{"id":2,"text":"hai"'
    assert _parse_reply(raw, {2, 3}) == {2: "hai"}


def test_salvage_ignores_what_follows_the_translations_array():
    # A truncated reply can end inside glossary entries, which may carry the
    # same id/text keys; only the translations array is a translation.
    raw = (
        '{"translations":[{"id":1,"text":"uno"}],'
        '"glossary":[{"id":2,"text":"ten"},{"id":3,"text":"drie"'
    )
    assert _parse_reply(raw, {1, 2, 3}) == {1: "uno"}


def test_a_bracket_inside_a_translation_is_not_the_end_of_the_array():
    # "]" is ordinary text; stopping the scan at it would lose the entries after.
    raw = (
        '{"translations":[{"id":1,"text":"Phần [1] xong"},'
        '{"id":3,"text":"ba"},{"id":4,"text":"bốn"'
    )
    assert _parse_reply(raw, {1, 3, 4}) == {
        1: "Phần [1] xong",
        3: "ba",
        4: "bốn",
    }


def test_salvage_survives_an_escaped_quote_at_the_cut():
    # The escaped quote must not end the scan: entry 1 is complete and kept,
    # entry 2 has no closing quote yet and is dropped.
    raw = '{"translations":[{"id":1,"text":"a \\" b"},{"id":2,"text":"hai'
    assert _parse_reply(raw, {1, 2}) == {1: 'a " b'}


def test_normal_page_builds_one_vision_image():
    img = Image.new("RGB", (800, 1200), "white")
    vis = build_vision_images(img, [(1, Box(x=10, y=10, w=50, h=80))])
    assert len(vis) == 1


def test_long_webtoon_builds_overview_plus_tiles():
    img = Image.new("RGB", (800, 10000), "white")
    blocks = [(1, Box(x=10, y=100, w=50, h=80)), (2, Box(x=20, y=9000, w=50, h=80))]
    vis = build_vision_images(img, blocks)
    assert len(vis) > 2
    assert all(max(v.size) <= 1600 for v in vis)


def test_messages_contain_all_images_and_ids():
    imgs = [Image.new("RGB", (100, 100)), Image.new("RGB", (100, 100))]
    msgs = build_messages(imgs, [(1, "こんにちは")], "ja", "vi", ["câu trước"])
    user = msgs[-1]["content"]
    assert sum(p["type"] == "image_url" for p in user) == 2
    assert "1: こんにちは" in next(p["text"] for p in user if p["type"] == "text")


def _translator(handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return LlmTranslator("http://llm", "k", "m", client=client)


def _items(text):
    return [(1, Box(x=0, y=0, w=20, h=20), text)]


def test_translate_success():
    content = '{"translations":[{"id":1,"text":"Xin chào"}]}'

    def h(req):
        body = json.loads(req.content)
        assert body["model"] == "m"
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    out = _translator(h).translate(
        Image.new("RGB", (50, 50)), _items("こんにちは"), "ja", "vi", []
    )
    assert out == {1: "Xin chào"}


def test_translate_retries_once_on_bad_json_then_returns_partial():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"content": "???"}}]})

    t = _translator(h)
    assert t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", []) == {}
    assert len(calls) == 2


def test_translate_http_error_raises():
    t = _translator(lambda req: httpx.Response(429, json={"error": "quota"}))
    with pytest.raises(TranslationError, match="429"):
        t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])


def _async_translator(handler):
    return LlmTranslator(
        "http://llm",
        "k",
        "m",
        async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _ok(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def test_translate_async_returns_the_same_result_as_the_sync_path():
    def handler(req):
        return httpx.Response(
            200, json=_ok('{"translations":[{"id":1,"text":"dich"}]}')
        )

    async def run():
        t = _async_translator(handler)
        return await t.translate_async(
            Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "dich"}


def test_translate_async_retries_once_on_bad_json():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json=_ok("not json at all"))
        return httpx.Response(
            200, json=_ok('{"translations":[{"id":1,"text":"dich"}]}')
        )

    async def run():
        t = _async_translator(handler)
        return await t.translate_async(
            Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "dich"}
    assert len(calls) == 2


def _three_items():
    return [
        (1, Box(x=0, y=0, w=20, h=20), "line one"),
        (2, Box(x=0, y=40, w=20, h=20), "line two"),
        (3, Box(x=0, y=80, w=20, h=20), "line three"),
    ]


def _scripted(replies):
    """Translator answering `replies` in order; each request body is kept."""
    sent = []

    def h(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    return _translator(h), sent


def _last_user_text(body) -> str:
    content = body["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    return next(p["text"] for p in content if p["type"] == "text")


def test_a_complete_reply_needs_no_follow_up():
    t, sent = _scripted(
        [
            '{"translations":[{"id":1,"text":"a"},{"id":2,"text":"b"},{"id":3,"text":"c"}]}'
        ]
    )
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {1: "a", 2: "b", 3: "c"}
    assert len(sent) == 1


def test_ids_the_reply_skipped_are_asked_for_again():
    # A local model (HY-MT2 7B) answers a whole page with valid JSON for the first
    # region only; the rest of the page would keep its source text.
    t, sent = _scripted(
        [
            (
                '{"translations":[{"id":1,"text":"mot"}],'
                '"glossary":[{"term":"A","translation":"B","note":""}]}'
            ),
            (
                '{"translations":[{"id":1,"text":"khac"},{"id":2,"text":"hai"},'
                '{"id":3,"text":"ba"}]}'
            ),
        ]
    )
    res = t.translate_full(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])

    assert res.translations == {1: "mot", 2: "hai", 3: "ba"}
    assert res.glossary == [{"term": "A", "translation": "B", "note": ""}]
    assert len(sent) == 2
    ask = _last_user_text(sent[1])
    assert "2: line two" in ask and "3: line three" in ask
    assert "line one" not in ask


def test_follow_ups_continue_while_each_one_adds_ids():
    t, sent = _scripted(
        [
            '{"translations":[]}',
            '{"translations":[{"id":2,"text":"hai"}]}',
            '{"translations":[{"id":1,"text":"mot"},{"id":3,"text":"ba"}]}',
        ]
    )
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 3


def test_a_follow_up_that_adds_nothing_falls_back_to_one_region_at_a_time():
    # Measured on a real page: the batch re-ask can repeat an id the reply already
    # gave and add nothing, which used to end a 10-region page with one
    # translation. One region per request recovered every remaining id.
    t, sent = _scripted(
        [
            '{"translations":[{"id":1,"text":"mot"}]}',
            '{"translations":[{"id":1,"text":"mot"}]}',
            '{"translations":[{"id":2,"text":"hai"}]}',
            '{"translations":[{"id":3,"text":"ba"}]}',
        ]
    )
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 4
    assert "2: line two" in _last_user_text(sent[2])
    assert "line one" not in _last_user_text(sent[2])
    assert "3: line three" in _last_user_text(sent[3])


def test_a_region_the_model_never_translates_costs_one_ask_and_ends_the_page():
    t, sent = _scripted(
        [
            '{"translations":[{"id":1,"text":"mot"}]}',
            '{"translations":[{"id":1,"text":"mot"}]}',
            '{"translations":[]}',
            '{"translations":[]}',
        ]
    )
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {1: "mot"}
    assert len(sent) == 4


def test_a_follow_up_keeps_the_first_translation_of_a_glossary_term():
    t, _ = _scripted(
        [
            (
                '{"translations":[{"id":1,"text":"mot"}],'
                '"glossary":[{"term":"A","translation":"B","note":"first"}]}'
            ),
            (
                '{"translations":[{"id":2,"text":"hai"},{"id":3,"text":"ba"}],'
                '"glossary":[{"term":"A","translation":"Z","note":""},'
                '{"term":"C","translation":"D","note":""}]}'
            ),
        ]
    )
    res = t.translate_full(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert res.glossary == [
        {"term": "A", "translation": "B", "note": "first"},
        {"term": "C", "translation": "D", "note": ""},
    ]


def test_a_reply_without_a_translations_list_gets_no_follow_up():
    t, sent = _scripted(['{"0": "Chu"}'])
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {}
    assert len(sent) == 1


def test_a_non_json_reply_that_salvaged_one_region_still_asks_for_the_rest():
    # Measured on a real page: the model doubled a closing brace, so json.loads
    # failed and the retry repeated it. Salvaging id 1 was taken as "the page is
    # done", which left 1 of 10 regions translated in the browser.
    broken = (
        '{"translations":[{"id":1,"text":"mot"}],'
        '"glossary":[{"term":"A","translation":"B","note":""}]}}'
    )
    t, sent = _scripted(
        [
            broken,
            broken,
            '{"translations":[{"id":2,"text":"hai"},{"id":3,"text":"ba"}]}',
        ]
    )
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 3
    ask = _last_user_text(sent[2])
    assert "2: line two" in ask and "3: line three" in ask
    assert "line one" not in ask


def test_translate_async_also_continues_after_a_salvaged_non_json_reply():
    broken = '{"translations":[{"id":1,"text":"mot"}],"glossary":[]}}'
    replies = [
        broken,
        broken,
        '{"translations":[{"id":2,"text":"hai"},{"id":3,"text":"ba"}]}',
    ]
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    async def run():
        t = _async_translator(handler)
        return await t.translate_async(
            Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 3


def test_a_non_json_reply_with_nothing_to_salvage_stops_after_the_retry():
    # An outright refusal has no translation to build on, so one ask per region
    # would only repeat it; the page ends instead of spending ten more requests.
    t, sent = _scripted(["xin lỗi, tôi không thể", "xin lỗi, tôi không thể"])
    out = t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    assert out == {}
    assert len(sent) == 2


def test_translate_async_asks_again_for_skipped_ids():
    replies = [
        '{"translations":[{"id":1,"text":"mot"}]}',
        '{"translations":[{"id":2,"text":"hai"},{"id":3,"text":"ba"}]}',
    ]
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    async def run():
        t = _async_translator(handler)
        return await t.translate_async(
            Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 2
    assert "line one" not in _last_user_text(sent[1])


def test_translate_async_falls_back_to_one_region_at_a_time_too():
    replies = [
        '{"translations":[{"id":1,"text":"mot"}]}',
        '{"translations":[{"id":1,"text":"mot"}]}',
        '{"translations":[{"id":2,"text":"hai"}]}',
        '{"translations":[{"id":3,"text":"ba"}]}',
    ]
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    async def run():
        t = _async_translator(handler)
        return await t.translate_async(
            Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 4
    assert "2: line two" in _last_user_text(sent[2])
    assert "line one" not in _last_user_text(sent[2])


def test_translate_async_http_error_raises_translation_error():
    async def run():
        t = _async_translator(lambda req: httpx.Response(429, json={"error": "quota"}))
        await t.translate_async(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])

    with pytest.raises(TranslationError, match="429"):
        asyncio.run(run())


def test_cancellation_propagates_and_is_not_turned_into_a_translation_error():
    # This is the property the whole Stop feature rests on. If CancelledError
    # were caught and re-raised as TranslationError, a cancelled request would
    # look like a failed one: the page would be marked errored and the upstream
    # call billed as if it had failed on its own merits.
    started = asyncio.Event()

    async def handler(req):
        started.set()
        await asyncio.sleep(30)  # never completes inside the test
        return httpx.Response(200, json=_ok("{}"))

    async def run():
        t = _async_translator(handler)
        task = asyncio.create_task(
            t.translate_async(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_cancelling_before_the_request_starts_never_reaches_the_llm():
    calls = []

    async def handler(req):
        calls.append(1)
        return httpx.Response(200, json=_ok("{}"))

    async def run():
        t = _async_translator(handler)
        task = asyncio.create_task(
            t.translate_async(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
        )
        task.cancel()  # before the coroutine ever runs
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert calls == [], "a cancelled run still spent an LLM call"


def test_translate_async_returns_empty_without_calling_the_llm():
    calls = []

    async def handler(req):
        calls.append(1)
        return httpx.Response(200, json=_ok("{}"))

    async def run():
        t = _async_translator(handler)
        return await t.translate_async(Image.new("RGB", (50, 50)), [], "ja", "vi", [])

    assert asyncio.run(run()) == {}
    assert calls == []


def test_som_builds_single_annotated_image_under_edge_cap():
    from mt.translator import build_som_image

    page = Image.new("RGB", (800, 1200), "white")
    som = build_som_image(
        page, [(1, Box(x=10, y=10, w=50, h=80)), (2, Box(x=300, y=600, w=120, h=60))]
    )
    assert isinstance(som, Image.Image)
    assert max(som.size) <= 1600


def test_som_draws_red_outline_for_each_region():
    from mt.translator import build_som_image

    page = Image.new("RGB", (400, 400), "white")
    som = build_som_image(page, [(1, Box(x=50, y=50, w=100, h=100))])
    # Outline colour must appear on the box edge, not inside the empty interior.
    assert som.getpixel((50, 100))[0] > 150
    assert som.getpixel((100, 100)) == (255, 255, 255)


def test_parse_accepts_glossary_object_and_returns_translations_only():
    raw = (
        '{"translations":[{"id":1,"text":"x"}],'
        '"glossary":[{"term":"A","translation":"B","note":"anh-em"}]}'
    )
    assert parse_translations(raw, {1}) == {1: "x"}


def test_parse_glossary_is_exposed_separately():
    from mt.translator import parse_glossary

    raw = '{"translations":[],"glossary":[{"term":"A","translation":"B","note":"n"}]}'
    assert parse_glossary(raw) == [{"term": "A", "translation": "B", "note": "n"}]


def test_parse_glossary_caps_at_thirty_and_drops_malformed():
    from mt.translator import parse_glossary

    entries = [{"term": f"t{i}", "translation": "v", "note": ""} for i in range(40)]
    entries.append({"term": 5})  # malformed: non-string term
    raw = json.dumps({"translations": [], "glossary": entries})
    out = parse_glossary(raw)
    assert len(out) == 30
    assert all(isinstance(e["term"], str) for e in out)


def test_parse_glossary_missing_returns_empty():
    from mt.translator import parse_glossary

    assert parse_glossary('{"translations":[{"id":1,"text":"x"}]}') == []
    assert parse_glossary("garbage") == []


def test_vision_request_uses_som_image_for_normal_page():
    # Normal pages send one image; it must carry the outline + [n] markers.
    page = Image.new("RGB", (400, 400), "white")
    vis = build_vision_images(page, [(1, Box(x=50, y=50, w=100, h=100))])
    assert len(vis) == 1
    assert vis[0].getpixel((50, 100))[0] > 150  # red outline present


def test_vision_webtoon_still_overview_plus_tiles_with_som_markers():
    img = Image.new("RGB", (800, 10000), "white")
    blocks = [(1, Box(x=10, y=100, w=50, h=80)), (2, Box(x=20, y=9000, w=50, h=80))]
    vis = build_vision_images(img, blocks)
    assert len(vis) > 2
    assert all(max(v.size) <= 1600 for v in vis)
    assert vis[0].getpixel((10, 140))[0] > 150  # overview carries the outline


def test_translate_result_carries_glossary_separately_from_translations():
    from mt.translator import TranslationResult

    content = (
        '{"translations":[{"id":1,"text":"Xin chào"}],'
        '"glossary":[{"term":"A","translation":"B","note":"anh-em"}]}'
    )

    def h(req):
        return httpx.Response(200, json=_ok(content))

    res = _translator(h).translate_full(
        Image.new("RGB", (50, 50)), _items("こんにちは"), "ja", "vi", []
    )
    assert isinstance(res, TranslationResult)
    assert res.translations == {1: "Xin chào"}
    assert res.glossary == [{"term": "A", "translation": "B", "note": "anh-em"}]


def test_prompt_includes_glossary_context_from_previous_pages():
    imgs = [Image.new("RGB", (100, 100))]
    gloss = [{"term": "Yuki", "translation": "Yuki", "note": "em gái, gọi là em"}]
    msgs = build_messages(imgs, [(1, "x")], "ja", "vi", ["câu trước"], glossary=gloss)
    text = next(p["text"] for p in msgs[-1]["content"] if p["type"] == "text")
    assert "Yuki" in text and "em gái" in text


def _sent_translator(handler, **kwargs):
    sent = {}

    def capture(req):
        sent["json"] = json.loads(req.content)
        sent["headers"] = {k.lower(): v for k, v in req.headers.items()}
        return handler(req)

    client = httpx.Client(transport=httpx.MockTransport(capture))
    return LlmTranslator("http://llm", "k", "m", client=client, **kwargs), sent


def _translated_ok(req):
    return httpx.Response(200, json=_ok('{"translations":[{"id":1,"text":"dich"}]}'))


VISION_PROMPT_V8 = """You translate comics (manga, manhwa, manhua, webtoon).
You receive images of ONE page with numbered labels and the OCR text of each
labeled region. Rules:
- Use the visuals to understand context, emotion and who is speaking.
- If OCR text is clearly wrong and the image is readable, fix it before translating.
If the speaker or listener of a bubble is visually unclear and knowing it would change the Vietnamese pronouns, you may optionally add "address_image_requests": [{"id": <int>, "view": "panel" | "previous"}] (at most 3 items, only for bubbles where the artwork would settle who is speaking).
- For Vietnamese, choose pronouns (anh/em/tao/mày/cậu/tớ/...) that fit the
  characters' relationship and tone.
- Keep proper names consistent with the previous context.
- Translate concisely so the text fits inside its bubble.
- Keep a glossary of recurring names, terms and the address pronouns chosen for each
  speaker pair, so later pages stay consistent.
- Before translating Vietnamese dialogue, identify the speaker, the listener and their relationship or scene for each line.
- Pronoun choice is directional: keep `speaker -> listener` separate from `listener -> speaker`. Apply these rules only to direct speech, never to narration, inner thoughts, quotations or third-person references.
- Optionally add "address_decisions": [{"id": <int>, "speaker": "<name/role>", "listener": "<name/role>", "scene": "<short label>", "self_form": "<vi self pronoun or ''>", "address_form": "<vi listener form or ''>"}] (at most 12 items, only for lines of clear direct speech).
- Output ONLY JSON: {"translations":[{"id":<int>,"text":"<translation>"}],
  "glossary":[{"term":"<source>","translation":"<vi>","note":"<pronoun or context>"}]}
  with one translation per given id. "glossary" may be empty."""


def test_vision_prompt_is_byte_identical_to_the_shipped_prompt():
    assert SYSTEM_PROMPT == VISION_PROMPT_V8


def test_both_prompts_end_with_the_same_shared_rules():
    # One source of truth: a rule added above must reach both modalities, and the
    # modalities may differ only in their opening lines.
    assert SYSTEM_PROMPT.endswith(_SHARED_RULES)
    assert TEXT_SYSTEM_PROMPT.endswith(_SHARED_RULES)
    assert SYSTEM_PROMPT != TEXT_SYSTEM_PROMPT
    vision_intro = SYSTEM_PROMPT[: -len(_SHARED_RULES)]
    text_intro = TEXT_SYSTEM_PROMPT[: -len(_SHARED_RULES)]
    assert "You receive images" in vision_intro
    assert "no images" in text_intro


def test_text_only_translation_sends_no_images():
    t, sent = _sent_translator(_translated_ok, vision=False)
    assert t.translate(
        Image.new("RGB", (50, 50)), _items("xin chào"), "ja", "vi", []
    ) == {1: "dich"}
    content = sent["json"]["messages"][-1]["content"]
    assert all(part["type"] != "image_url" for part in content)
    text = next(part["text"] for part in content if part["type"] == "text")
    assert "1: xin chào" in text
    system = sent["json"]["messages"][0]["content"]
    assert system != SYSTEM_PROMPT and "JSON" in system


def test_vision_translation_still_sends_images_and_vision_prompt():
    t, sent = _sent_translator(_translated_ok)
    t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
    content = sent["json"]["messages"][-1]["content"]
    assert any(part["type"] == "image_url" for part in content)
    assert sent["json"]["messages"][0]["content"] == SYSTEM_PROMPT


def test_blank_api_key_omits_authorization():
    sent = {}

    def capture(req):
        sent["headers"] = {k.lower(): v for k, v in req.headers.items()}
        return _translated_ok(req)

    client = httpx.Client(transport=httpx.MockTransport(capture))
    t = LlmTranslator("http://llm", "   ", "m", client=client)
    t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
    assert "authorization" not in sent["headers"]


def test_upstream_error_redacts_api_key():
    t = LlmTranslator(
        "http://llm",
        "local-secret",
        "m",
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(401, json={"error": "bad key local-secret"})
            )
        ),
    )
    with pytest.raises(TranslationError) as raised:
        t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
    assert "local-secret" not in str(raised.value)
    assert "[redacted]" in str(raised.value)


def _error_message(handler, api_key):
    t = LlmTranslator(
        "http://llm",
        api_key,
        "m",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(TranslationError) as raised:
        t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
    return str(raised.value)


def test_upstream_error_redacts_every_occurrence():
    body = '{"error":"bad key local-secret","hint":"local-secret"}'
    msg = _error_message(lambda req: httpx.Response(401, text=body), "local-secret")
    assert "local-secret" not in msg
    assert msg.count("[redacted]") == 2


def test_bad_response_redacts_api_key():
    body = '{"oops":"local-secret"}'  # valid JSON, no choices -> bad response
    msg = _error_message(lambda req: httpx.Response(200, text=body), "local-secret")
    assert "LLM bad response" in msg
    assert "local-secret" not in msg


def test_key_straddling_the_200_character_bound_is_fully_redacted():
    key = "sk-straddle-secret"
    body = "x" * 190 + key + "y" * 50
    msg = _error_message(lambda req: httpx.Response(500, text=body), key)
    assert "sk-str" not in msg, "a truncated key prefix leaked"
    assert "[redacted]" in msg
    assert len(msg) <= len("LLM HTTP 500: ") + 200


def _mock_clients():
    sync = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    async_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    )
    return sync, async_client


def test_aclose_closes_owned_clients():
    t = LlmTranslator("http://llm", "k", "m")
    asyncio.run(t.aclose())
    assert t._client.is_closed
    assert t._async_client.is_closed


def test_aclose_leaves_borrowed_clients_open():
    sync, async_client = _mock_clients()
    t = LlmTranslator("http://llm", "k", "m", client=sync, async_client=async_client)
    asyncio.run(t.aclose())
    assert not sync.is_closed
    assert not async_client.is_closed
    sync.close()
    asyncio.run(async_client.aclose())


def test_aclose_closes_owned_sync_client_only():
    borrowed = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    )
    t = LlmTranslator("http://llm", "k", "m", client=borrowed)
    asyncio.run(t.aclose())
    assert not borrowed.is_closed
    assert t._async_client.is_closed
    borrowed.close()


def test_aclose_closes_owned_async_client_only():
    borrowed = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    )
    t = LlmTranslator("http://llm", "k", "m", async_client=borrowed)
    asyncio.run(t.aclose())
    assert t._client.is_closed
    assert not borrowed.is_closed
    asyncio.run(borrowed.aclose())


def test_request_enforces_a_schema_sized_to_the_asked_ids():
    t, sent = _scripted(
        [
            '{"translations":[{"id":1,"text":"a"},{"id":2,"text":"b"},{"id":3,"text":"c"}],"glossary":[]}'
        ]
    )
    t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    fmt = sent[0]["response_format"]
    assert fmt["type"] == "json_schema"
    tr = fmt["json_schema"]["schema"]["properties"]["translations"]
    assert tr["minItems"] == tr["maxItems"] == 3
    assert tr["items"]["properties"]["id"]["enum"] == [1, 2, 3]


def test_follow_up_schema_covers_only_the_missing_ids():
    t, sent = _scripted(
        [
            '{"translations":[{"id":1,"text":"a"}],"glossary":[]}',
            '{"translations":[{"id":2,"text":"b"},{"id":3,"text":"c"}],"glossary":[]}',
        ]
    )
    t.translate(Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", [])
    ids = sent[1]["response_format"]["json_schema"]["schema"]["properties"][
        "translations"
    ]["items"]["properties"]["id"]["enum"]
    assert ids == [2, 3]


def test_a_provider_that_rejects_the_schema_is_asked_again_without_it():
    sent = []

    def h(req):
        body = json.loads(req.content)
        sent.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": "response_format not supported"})
        return httpx.Response(200, json=_ok('{"translations":[{"id":1,"text":"ok"}]}'))

    t = _translator(h)
    img = Image.new("RGB", (50, 50))
    assert t.translate(img, _items("x"), "ja", "vi", []) == {1: "ok"}
    assert t.translate(img, _items("y"), "ja", "vi", []) == {1: "ok"}
    # Once rejected, later pages skip the doomed first attempt.
    assert ["response_format" in b for b in sent] == [True, False, False]


def test_async_path_falls_back_without_the_schema_too():
    sent = []

    def h(req):
        body = json.loads(req.content)
        sent.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": "unknown field"})
        return httpx.Response(200, json=_ok('{"translations":[{"id":1,"text":"ok"}]}'))

    async def run():
        return await _async_translator(h).translate_async(
            Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "ok"}
    assert ["response_format" in b for b in sent] == [True, False]


@pytest.mark.parametrize(
    "model",
    [
        "hy-mt3",
        "Hy-MT3-30B-A3B",
        "kalle07/Hy-MT3-7B-heresy-ara-GGUF:Q4_K_M",
        "tencent/Hy_MT3-7B",
    ],
)
def test_is_hymt3_model_matches_the_hymt3_family(model):
    assert is_hymt3_model(model)


@pytest.mark.parametrize("model", ["gemma", "qwen2.5-vl", "hy-mt2", "llama-3.1"])
def test_is_hymt3_model_ignores_other_models(model):
    assert not is_hymt3_model(model)


def test_hymt3_prompt_uses_the_models_plain_delimiter_format():
    prompt = build_hymt3_prompt([(1, "こんにちは"), (2, "さようなら")], "vi")
    assert "into Vietnamese" in prompt
    assert "retain the exact same number of delimiters" in prompt
    assert '<t id="1">こんにちは</t>' in prompt
    assert '<t id="2">さようなら</t>' in prompt
    assert "Reference the following translations" not in prompt
    assert "[Background Information]" not in prompt


def test_hymt3_prompt_carries_glossary_and_background():
    prompt = build_hymt3_prompt(
        [(1, "x")],
        "vi",
        ["câu trước"],
        [{"term": "Yuki", "translation": "Yuki", "note": "em gái"}],
    )
    assert "Reference the following translations:" in prompt
    assert "Yuki translates to Yuki (em gái)" in prompt
    assert "[Background Information]" in prompt
    assert "câu trước" in prompt
    assert "taking the provided background information into consideration" in prompt
    assert prompt.index("Reference the following translations:") < prompt.index(
        "[Background Information]"
    )


def test_parse_hymt3_reply_reads_tagged_translations_and_ignores_other_ids():
    raw = (
        "Đây là bản dịch:\n"
        '<t id="2">Hai</t>\n'
        '<t id="1">Một</t>\n'
        '<t id="9">Không hỏi</t>'
    )
    assert parse_hymt3_reply(raw, {1, 2}) == {1: "Một", 2: "Hai"}


def test_parse_hymt3_reply_handles_multiline_text_and_single_quotes():
    raw = "<t id='1'>dòng một\ndòng hai</t>"
    assert parse_hymt3_reply(raw, {1}) == {1: "dòng một\ndòng hai"}


def _hymt3(handler, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return HyMt3Translator("http://llm", "k", "hy-mt3", client=client, **kwargs)


def _async_hymt3(handler):
    return HyMt3Translator(
        "http://llm",
        "k",
        "hy-mt3",
        async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_hymt3_translate_sends_one_plain_user_message_without_schema():
    sent = {}

    def capture(req):
        sent["body"] = json.loads(req.content)
        return httpx.Response(200, json=_ok('<t id="1">Xin chào</t>'))

    out = _hymt3(capture).translate(
        Image.new("RGB", (50, 50)), _items("こんにちは"), "ja", "vi", []
    )
    assert out == {1: "Xin chào"}
    body = sent["body"]
    assert body["model"] == "hy-mt3"
    assert len(body["messages"]) == 1
    assert body["messages"][0]["role"] == "user"
    assert isinstance(body["messages"][0]["content"], str)
    assert '<t id="1">こんにちは</t>' in body["messages"][0]["content"]
    assert "response_format" not in body
    assert body["temperature"] == 0.7
    assert body["top_p"] == 1.0


def test_hymt3_vision_option_does_not_attach_page_images():
    sent = {}

    def capture(req):
        sent["body"] = json.loads(req.content)
        return httpx.Response(200, json=_ok('<t id="1">Xin chào</t>'))

    _hymt3(capture, vision=True).translate(
        Image.new("RGB", (50, 50)), _items("こんにちは"), "ja", "vi", []
    )
    assert isinstance(sent["body"]["messages"][0]["content"], str)


def test_hymt3_skipped_ids_are_asked_again_and_glossary_is_kept():
    replies = [
        '<t id="1">mot</t>',
        '<t id="2">hai</t>\n<t id="3">ba</t>',
    ]
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    glossary = [{"term": "Yuki", "translation": "Yuki", "note": "em gái"}]
    res = _hymt3(handler).translate_full(
        Image.new("RGB", (50, 50)),
        _three_items(),
        "ja",
        "vi",
        ["câu trước"],
        glossary=glossary,
    )
    assert res.translations == {1: "mot", 2: "hai", 3: "ba"}
    assert res.glossary == glossary
    assert len(sent) == 2
    assert all("response_format" not in body for body in sent)
    first = sent[0]["messages"][0]["content"]
    assert "Yuki translates to Yuki" in first
    assert "[Background Information]" in first
    assert "câu trước" in first
    assert '<t id="1">line one</t>' in first
    ask = sent[1]["messages"][0]["content"]
    assert '<t id="2">line two</t>' in ask and '<t id="3">line three</t>' in ask
    assert "line one" not in ask


def test_hymt3_follow_up_that_adds_nothing_falls_back_to_one_region_at_a_time():
    replies = [
        '<t id="1">mot</t>',
        '<t id="1">mot</t>',
        '<t id="2">hai</t>',
        '<t id="3">ba</t>',
    ]
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    out = _hymt3(handler).translate(
        Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", []
    )
    assert out == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 4
    ask_two = sent[2]["messages"][0]["content"]
    ask_three = sent[3]["messages"][0]["content"]
    assert '<t id="2">line two</t>' in ask_two
    assert "line one" not in ask_two
    assert '<t id="3">line three</t>' in ask_three


def test_hymt3_async_path_reasks_skipped_ids():
    replies = [
        '<t id="1">mot</t>',
        '<t id="2">hai</t>\n<t id="3">ba</t>',
    ]
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(replies[len(sent) - 1]))

    async def run():
        return await _async_hymt3(handler).translate_async(
            Image.new("RGB", (50, 50)), _three_items(), "ja", "vi", []
        )

    assert asyncio.run(run()) == {1: "mot", 2: "hai", 3: "ba"}
    assert len(sent) == 2
    assert all("response_format" not in body for body in sent)
    ask = sent[1]["messages"][0]["content"]
    assert '<t id="2">line two</t>' in ask and "line one" not in ask


# ---------- Wave 2A: address rules, visual check, status metadata ----------


def test_translation_error_carries_status_and_retry_after_sync():
    def handler(req):
        return httpx.Response(
            429, json={"error": "slow down"}, headers={"retry-after": "45"}
        )

    with pytest.raises(TranslationError) as raised:
        _translator(handler).translate(
            Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", []
        )
    assert raised.value.status_code == 429
    assert raised.value.retry_after == "45"


def test_translation_error_carries_status_and_retry_after_async():
    def handler(req):
        return httpx.Response(
            429, json={"error": "slow down"}, headers={"retry-after": "45"}
        )

    async def run():
        await _async_translator(handler).translate_async(
            Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", []
        )

    with pytest.raises(TranslationError) as raised:
        asyncio.run(run())
    assert raised.value.status_code == 429
    assert raised.value.retry_after == "45"


def test_build_messages_includes_directional_address_rules_and_skips_blank():
    model_rule = AddressEntry(
        speaker="An",
        listener="Binh",
        scene="classroom",
        self_form="anh",
        address_form="em",
    )
    dict_rule = {
        "speaker": "Binh",
        "listener": "An",
        "scene": "",
        "self_form": "em",
        "address_form": "anh",
    }
    msgs = build_messages(
        [],
        [(1, "x")],
        "ja",
        "vi",
        [],
        address_rules=[
            model_rule,
            dict_rule,
            {"speaker": "", "listener": "Ghost", "self_form": "anh"},
            {"speaker": "Ghost", "listener": "", "address_form": "em"},
        ],
    )
    text = next(p["text"] for p in msgs[-1]["content"] if p["type"] == "text")
    assert '- An -> Binh (classroom): self="anh", address="em"' in text
    assert '- Binh -> An: self="em", address="anh"' in text
    assert "Ghost" not in text


def test_response_schema_includes_address_decisions_and_optional_zoom_requests():
    base = response_schema([1, 2])["json_schema"]["schema"]
    assert "address_decisions" in base["properties"]
    assert "address_decisions" in base["required"]
    assert "address_image_requests" not in base["properties"]
    assert "address_image_requests" not in base["required"]

    zoomed = response_schema([1, 2], include_zoom_requests=True)["json_schema"][
        "schema"
    ]
    assert "address_image_requests" in zoomed["properties"]
    assert "address_image_requests" in zoomed["required"]


def test_text_only_request_schema_omits_zoom_requests():
    t, sent = _sent_translator(_translated_ok, vision=False)
    t.translate(Image.new("RGB", (50, 50)), _items("x"), "ja", "vi", [])
    props = sent["json"]["response_format"]["json_schema"]["schema"]["properties"]
    assert "address_decisions" in props
    assert "address_image_requests" not in props


def test_translate_full_merges_address_decisions_with_incoming_rules():
    reply = (
        '{"translations":[{"id":1,"text":"Anh không hiểu em."}],"glossary":[],'
        '"address_decisions":[{"id":1,"speaker":"An","listener":"Binh",'
        '"scene":"","self_form":"anh","address_form":"em"}]}'
    )
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(reply))

    incoming = AddressEntry(
        speaker="Cu",
        listener="Ty",
        scene="home",
        self_form="tôi",
        address_form="cậu",
        verified=True,
    )
    res = _translator(handler).translate_full(
        Image.new("RGB", (60, 60), "white"),
        _items("こんにちは"),
        "ja",
        "vi",
        [],
        address_rules=[incoming],
    )
    assert len(sent) == 1
    assert "Cu -> Ty (home)" in _last_user_text(sent[0])
    assert res.translations == {1: "Anh không hiểu em."}
    by_pair = {(r["speaker"], r["listener"]): r for r in res.address_rules}
    assert by_pair[("An", "Binh")] == {
        "speaker": "An",
        "listener": "Binh",
        "scene": "",
        "self_form": "anh",
        "address_form": "em",
        "verified": False,
    }
    assert by_pair[("Cu", "Ty")]["verified"] is True
    assert by_pair[("Cu", "Ty")]["self_form"] == "tôi"


def test_translate_async_full_merges_address_decisions_with_incoming_rules():
    reply = (
        '{"translations":[{"id":1,"text":"Anh không hiểu em."}],"glossary":[],'
        '"address_decisions":[{"id":1,"speaker":"An","listener":"Binh",'
        '"scene":"","self_form":"anh","address_form":"em"}]}'
    )
    sent = []

    async def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(reply))

    incoming = {
        "speaker": "Cu",
        "listener": "Ty",
        "scene": "",
        "self_form": "tôi",
        "address_form": "cậu",
        "verified": False,
    }

    async def run():
        return await _async_translator(handler).translate_async_full(
            Image.new("RGB", (60, 60), "white"),
            _items("こんにちは"),
            "ja",
            "vi",
            [],
            address_rules=[incoming],
        )

    res = asyncio.run(run())
    assert len(sent) == 1
    by_pair = {(r["speaker"], r["listener"]): r for r in res.address_rules}
    assert by_pair[("An", "Binh")]["self_form"] == "anh"
    assert by_pair[("An", "Binh")]["address_form"] == "em"
    assert by_pair[("Cu", "Ty")]["address_form"] == "cậu"


def test_empty_items_preserve_incoming_address_rules_without_calling_llm():
    calls = []
    incoming = AddressEntry(
        speaker="An", listener="Binh", self_form="anh", address_form="em"
    )

    def handler(req):
        calls.append(1)
        return httpx.Response(200, json=_ok("{}"))

    sync_res = _translator(handler).translate_full(
        Image.new("RGB", (10, 10)),
        [],
        "ja",
        "vi",
        [],
        address_rules=[incoming],
    )
    assert sync_res == TranslationResult(
        translations={},
        glossary=[],
        address_rules=[incoming.model_dump()],
    )

    async def run():
        return await _async_translator(handler).translate_async_full(
            Image.new("RGB", (10, 10)),
            [],
            "ja",
            "vi",
            [],
            address_rules=[incoming],
        )

    async_res = asyncio.run(run())
    assert async_res == TranslationResult(
        translations={},
        glossary=[],
        address_rules=[incoming.model_dump()],
    )
    assert calls == []


def _review_images(body) -> list[str]:
    content = body["messages"][-1]["content"]
    return [
        part["image_url"]["url"]
        for part in content
        if isinstance(part, dict) and part["type"] == "image_url"
    ]


def _review_text(body) -> str:
    content = body["messages"][-1]["content"]
    return next(part["text"] for part in content if part["type"] == "text")


_MODEL_REQUEST_REPLY = (
    '{"translations":[{"id":1,"text":"Tôi không hiểu cậu."}],"glossary":[],'
    '"address_decisions":[],"address_image_requests":[{"id":1,"view":"previous"}]}'
)
_PATCH_REVIEW_REPLY = (
    '{"address_repairs":[{"id":1,"speaker":"An","listener":"Binh","scene":"",'
    '"self_form":"anh","address_form":"em",'
    '"edits":[{"from":"Tôi","to":"anh"},{"from":"cậu","to":"em"}]}]}'
)


def test_zoom_in_visual_check_requested_by_model_uses_prev_page_sync():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        content = _MODEL_REQUEST_REPLY if len(sent) == 1 else _PATCH_REVIEW_REPLY
        return httpx.Response(200, json=_ok(content))

    res = _translator(handler).translate_full(
        Image.new("RGB", (300, 400), "white"),
        _items("こんにちは"),
        "ja",
        "vi",
        [],
        prev_page=Image.new("RGB", (300, 400), "blue"),
    )
    assert len(sent) == 2
    review_body = sent[1]
    assert "response_format" not in review_body
    imgs = _review_images(review_body)
    assert len(imgs) == 2
    assert all(url.startswith("data:image/jpeg;base64,") for url in imgs)
    review_text = _review_text(review_body)
    assert "bubble 1 with surrounding panel" in review_text
    assert "end of previous page for bubble 1" in review_text
    assert res.translations == {1: "Anh không hiểu em."}
    assert res.address_rules == [
        {
            "speaker": "An",
            "listener": "Binh",
            "scene": "",
            "self_form": "anh",
            "address_form": "em",
            "verified": True,
        }
    ]


def test_zoom_in_visual_check_requested_by_model_async():
    sent = []

    async def handler(req):
        sent.append(json.loads(req.content))
        content = _MODEL_REQUEST_REPLY if len(sent) == 1 else _PATCH_REVIEW_REPLY
        return httpx.Response(200, json=_ok(content))

    async def run():
        return await _async_translator(handler).translate_async_full(
            Image.new("RGB", (300, 400), "white"),
            _items("こんにちは"),
            "ja",
            "vi",
            [],
        )

    res = asyncio.run(run())
    assert len(sent) == 2
    assert "response_format" not in sent[1]
    imgs = _review_images(sent[1])
    assert len(imgs) == 1
    assert imgs[0].startswith("data:image/jpeg;base64,")
    assert res.translations == {1: "Anh không hiểu em."}
    assert [r["verified"] for r in res.address_rules] == [True]


_HEURISTIC_REPLY = (
    '{"translations":[{"id":1,"text":"Ta sẽ đưa ngài về."}],"glossary":[],'
    '"address_decisions":[{"id":1,"speaker":"An","listener":"Binh",'
    '"scene":"","self_form":"ta","address_form":"ngài"}]}'
)
_HEURISTIC_REVIEW_REPLY = (
    '{"address_repairs":[{"id":1,"speaker":"An","listener":"Binh","scene":"",'
    '"self_form":"anh","address_form":"em",'
    '"edits":[{"from":"Ta","to":"anh"},{"from":"ngài","to":"em"}]}]}'
)


def test_heuristic_pronoun_suspect_triggers_zoom_in_sync():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        content = _HEURISTIC_REPLY if len(sent) == 1 else _HEURISTIC_REVIEW_REPLY
        return httpx.Response(200, json=_ok(content))

    res = _translator(handler).translate_full(
        Image.new("RGB", (300, 300), "white"),
        _items("こんにちは"),
        "ja",
        "vi",
        [],
    )
    assert len(sent) == 2
    assert "response_format" not in sent[1]
    assert "bubble 1 with surrounding panel" in _review_text(sent[1])
    assert res.translations == {1: "Anh sẽ đưa em về."}
    assert res.address_rules == [
        {
            "speaker": "An",
            "listener": "Binh",
            "scene": "",
            "self_form": "anh",
            "address_form": "em",
            "verified": True,
        }
    ]


def test_heuristic_pronoun_suspect_triggers_zoom_in_async():
    sent = []

    async def handler(req):
        sent.append(json.loads(req.content))
        content = _HEURISTIC_REPLY if len(sent) == 1 else _HEURISTIC_REVIEW_REPLY
        return httpx.Response(200, json=_ok(content))

    async def run():
        return await _async_translator(handler).translate_async_full(
            Image.new("RGB", (300, 300), "white"),
            _items("こんにちは"),
            "ja",
            "vi",
            [],
        )

    res = asyncio.run(run())
    assert len(sent) == 2
    assert "response_format" not in sent[1]
    assert res.translations == {1: "Anh sẽ đưa em về."}
    assert [r["verified"] for r in res.address_rules] == [True]


@pytest.mark.parametrize("use_async", [False, True])
def test_zoom_in_failure_is_fail_open(use_async):
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            return httpx.Response(200, json=_ok(_MODEL_REQUEST_REPLY))
        return httpx.Response(500, json={"error": "boom"})

    warnings = []
    page = Image.new("RGB", (120, 120), "white")
    if use_async:

        async def run():
            return await _async_translator(handler).translate_async_full(
                page,
                _items("こんにちは"),
                "ja",
                "vi",
                [],
                warnings=warnings,
            )

        res = asyncio.run(run())
    else:
        res = _translator(handler).translate_full(
            page, _items("こんにちは"), "ja", "vi", [], warnings=warnings
        )
    assert len(calls) == 2
    assert res.translations == {1: "Tôi không hiểu cậu."}
    assert res.address_rules == []
    assert warnings == ["visual pronoun check skipped"]


def test_zoom_in_cancellation_propagates():
    calls = []

    async def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json=_ok(_MODEL_REQUEST_REPLY))
        raise asyncio.CancelledError

    warnings = []

    async def run():
        await _async_translator(handler).translate_async_full(
            Image.new("RGB", (60, 60), "white"),
            _items("こんにちは"),
            "ja",
            "vi",
            [],
            warnings=warnings,
        )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert len(calls) == 2
    assert warnings == []


def test_zoom_in_visual_check_skipped_when_vision_disabled():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(_MODEL_REQUEST_REPLY))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    t = LlmTranslator("http://llm", "k", "m", client=client, vision=False)
    res = t.translate_full(
        Image.new("RGB", (60, 60), "white"), _items("こんにちは"), "ja", "vi", []
    )
    assert len(calls) == 1
    assert res.translations == {1: "Tôi không hiểu cậu."}
    assert res.address_rules == []


def test_zoom_and_address_decisions_skipped_when_target_not_vietnamese():
    calls = []
    reply = (
        '{"translations":[{"id":1,"text":"Anh không hiểu em."}],"glossary":[],'
        '"address_decisions":[{"id":1,"speaker":"An","listener":"Binh",'
        '"scene":"","self_form":"anh","address_form":"em"}],'
        '"address_image_requests":[{"id":1,"view":"panel"}]}'
    )

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json=_ok(reply))

    incoming = AddressEntry(
        speaker="Cu", listener="Ty", self_form="tôi", address_form="cậu"
    )
    res = _translator(handler).translate_full(
        Image.new("RGB", (60, 60), "white"),
        _items("こんにちは"),
        "ja",
        "en",
        [],
        address_rules=[incoming],
    )
    assert len(calls) == 1
    assert res.translations == {1: "Anh không hiểu em."}
    assert res.address_rules == [incoming.model_dump()]


def test_hymt3_preserves_incoming_address_rules_and_prev_page():
    incoming = AddressEntry(
        speaker="An", listener="Binh", self_form="anh", address_form="em"
    )
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=_ok('<t id="1">Xin chào</t>'))

    res = _hymt3(handler).translate_full(
        Image.new("RGB", (60, 60), "white"),
        _items("こんにちは"),
        "ja",
        "vi",
        [],
        address_rules=[incoming],
        prev_page=Image.new("RGB", (60, 60), "blue"),
    )
    assert len(sent) == 1
    assert res.translations == {1: "Xin chào"}
    assert res.address_rules == [incoming.model_dump()]


def test_hymt3_async_preserves_incoming_address_rules():
    incoming = {
        "speaker": "An",
        "listener": "Binh",
        "scene": "",
        "self_form": "anh",
        "address_form": "em",
        "verified": False,
    }

    async def handler(req):
        return httpx.Response(200, json=_ok('<t id="1">Xin chào</t>'))

    async def run():
        return await _async_hymt3(handler).translate_async_full(
            Image.new("RGB", (60, 60), "white"),
            _items("こんにちは"),
            "ja",
            "vi",
            [],
            address_rules=[incoming],
            prev_page=Image.new("RGB", (60, 60), "blue"),
        )

    res = asyncio.run(run())
    assert res.translations == {1: "Xin chào"}
    assert res.address_rules == [incoming]
