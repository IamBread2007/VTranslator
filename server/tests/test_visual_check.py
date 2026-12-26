import base64
import io
import json

import pytest
from PIL import Image

from mt.schemas import Box
from mt.visual_check import (
    MAX_ZOOM_CROPS,
    ZOOM_REQUEST_PROMPT,
    build_visual_review_messages,
    build_zoom_crops,
    parse_address_repairs,
    parse_image_requests,
)


def page(width=800, height=1200):
    return Image.new("RGB", (width, height), (255, 255, 255))


def items_for(*boxes):
    return [(i + 1, box, f"line {i + 1}") for i, box in enumerate(boxes)]


def test_constants():
    assert MAX_ZOOM_CROPS == 4
    assert "address_image_requests" in ZOOM_REQUEST_PROMPT
    assert "panel" in ZOOM_REQUEST_PROMPT and "previous" in ZOOM_REQUEST_PROMPT
    assert "3" in ZOOM_REQUEST_PROMPT


class TestParseImageRequests:
    def test_plain_json(self):
        raw = '{"address_image_requests":[{"id":1,"view":"panel"},{"id":2,"view":"previous"}]}'
        assert parse_image_requests(raw, {1, 2, 3}) == {1: "panel", 2: "previous"}

    def test_fences_and_prose(self):
        raw = (
            'Reply:\n```json\n{"address_image_requests":[{"id":3,"view":"panel"}]}\n```'
        )
        assert parse_image_requests(raw, {3}) == {3: "panel"}

    @pytest.mark.parametrize(
        "entry",
        [
            {"id": True, "view": "panel"},
            {"id": "1", "view": "panel"},
            {"id": 1, "view": "sideways"},
            {"id": 1},
            {"id": 99, "view": "panel"},
            {"view": "panel"},
            "junk",
            {"id": 1.0, "view": "panel"},
        ],
    )
    def test_rejects_bad_entries(self, entry):
        raw = json.dumps({"address_image_requests": [entry]})
        assert parse_image_requests(raw, {1, 2}) == {}

    def test_caps_at_default_and_custom(self):
        entries = [{"id": i, "view": "panel"} for i in range(1, 7)]
        raw = json.dumps({"address_image_requests": entries})
        assert len(parse_image_requests(raw, {1, 2, 3, 4, 5, 6})) == 3
        assert len(parse_image_requests(raw, {1, 2, 3, 4, 5, 6}, cap=2)) == 2

    def test_first_entry_wins_for_a_repeated_id(self):
        raw = json.dumps(
            {
                "address_image_requests": [
                    {"id": 1, "view": "panel"},
                    {"id": 1, "view": "previous"},
                ]
            }
        )
        assert parse_image_requests(raw, {1}) == {1: "panel"}

    @pytest.mark.parametrize(
        "raw", ["", "nope", "[]", '{"address_image_requests":"x"}']
    )
    def test_invalid_input(self, raw):
        assert parse_image_requests(raw, {1}) == {}


class TestBuildZoomCrops:
    def test_panel_crop_expands_clamps_and_resizes(self):
        img = page(800, 1200)
        items = items_for(Box(x=10, y=10, w=60, h=40))
        crops = build_zoom_crops(img, items, {1: "panel"})
        assert len(crops) == 1
        bid, description, crop = crops[0]
        assert bid == 1
        assert description
        # The 35%/22% margin applies, clamped to the page, so the crop starts at 0.
        assert max(crop.size) <= 1024

    def test_crop_is_clamped_within_page_dimensions(self):
        img = page(400, 600)
        box = Box(x=380, y=580, w=20, h=20)
        items = [(1, box, "x")]
        crops = build_zoom_crops(img, items, {1: "panel"})
        assert len(crops) == 1
        _, _, crop = crops[0]
        # Never larger than the page even though the margin asks for more.
        assert crop.width <= 400
        assert crop.height <= 600

    def test_longest_edge_is_capped_at_1024(self):
        img = page(3000, 2000)
        items = items_for(Box(x=100, y=100, w=100, h=100))
        crops = build_zoom_crops(img, items, {1: "panel"})
        _, _, crop = crops[0]
        assert max(crop.size) <= 1024

    def test_previous_adds_preceding_bubble_crop(self):
        img = page()
        items = items_for(
            Box(x=50, y=50, w=100, h=80),
            Box(x=300, y=400, w=100, h=80),
        )
        crops = build_zoom_crops(img, items, {2: "previous"})
        descriptions = [d for _, d, _ in crops]
        assert any("preceding bubble 1 for bubble 2" in d for d in descriptions)
        assert any(bid == 2 for bid, _, _ in crops)
        assert all(max(c.size) <= 1024 for _, _, c in crops)

    def test_previous_uses_bottom_of_previous_page_when_first_bubble(self):
        img = page()
        prev = page(600, 900)
        items = items_for(Box(x=50, y=50, w=100, h=80))
        crops = build_zoom_crops(img, items, {1: "previous"}, prev_page=prev)
        texts = [d for _, d, _ in crops]
        assert "end of previous page for bubble 1" in texts
        prev_crop = crops[-1][2]
        assert prev_crop.width == 600
        # The bottom 40% of the previous page keeps the original 3:2 ratio.
        assert prev_crop.height == pytest.approx(360, abs=2)

    def test_no_previous_page_still_yields_panel_crop(self):
        img = page()
        items = items_for(Box(x=50, y=50, w=100, h=80))
        crops = build_zoom_crops(img, items, {1: "previous"}, prev_page=None)
        assert len(crops) == 1
        assert crops[0][0] == 1

    def test_max_crops_bounds_total(self):
        img = page()
        items = items_for(
            *[Box(x=20 + i * 40, y=20 + i * 40, w=50, h=50) for i in range(4)]
        )
        requests = dict.fromkeys(range(1, 5), "panel")
        crops = build_zoom_crops(img, items, requests)
        assert len(crops) <= MAX_ZOOM_CROPS
        # Only MAX_VISUAL_CHECKS primary bubbles are requested, so fewer results.
        assert len(crops) <= 3

    def test_unknown_id_is_ignored(self):
        img = page()
        items = items_for(Box(x=50, y=50, w=100, h=80))
        assert build_zoom_crops(img, items, {9: "panel"}) == []

    def test_max_crops_zero_returns_empty(self):
        img = page()
        items = items_for(Box(x=50, y=50, w=100, h=80))
        assert build_zoom_crops(img, items, {1: "panel"}, max_crops=0) == []


class TestMessages:
    def test_structure_and_jpeg_data_urls(self):
        img = page()
        crops = [(1, "focus bubble 1", img)]
        items = items_for(Box(x=50, y=50, w=100, h=80))
        msgs = build_visual_review_messages(
            crops, items, {1: "Tôi gặp cậu."}, history=[]
        )
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"
        content = msgs[1]["content"]
        assert isinstance(content, list)
        urls = [c for c in content if c.get("type") == "image_url"]
        assert len(urls) == 1
        url = urls[0]["image_url"]["url"]
        assert url.startswith("data:image/jpeg;base64,")
        raw = base64.b64decode(url.split(",", 1)[1])
        assert Image.open(io.BytesIO(raw)).format == "JPEG"

    def test_prompt_mentions_repairs_schema_and_ids(self):
        img = page()
        crops = [(1, "focus bubble 1", img)]
        items = items_for(Box(x=50, y=50, w=100, h=80))
        msgs = build_visual_review_messages(
            crops, items, {1: "Tôi gặp cậu."}, history=[]
        )
        text = json.dumps(msgs, ensure_ascii=False)
        assert "address_repairs" in text
        assert "edits" in text
        assert "Tôi gặp cậu." in text

    def test_history_is_included_and_bounded(self):
        img = page()
        crops = [(1, "focus", img)]
        items = items_for(Box(x=50, y=50, w=100, h=80))
        history = [
            {
                "speaker": f"s{i}",
                "listener": f"l{i}",
                "scene": "x",
                "self_form": "tôi",
                "address_form": "cậu",
            }
            for i in range(50)
        ]
        msgs = build_visual_review_messages(crops, items, {1: "x"}, history)
        text = msgs[1]["content"][0]["text"]
        assert text.count("tôi") <= 30

    def test_history_accepts_model_like_entries(self):
        class ModelLike:
            def __init__(self, **values):
                self._values = values

            def model_dump(self):
                return dict(self._values)

        img = page()
        crops = [(1, "focus", img)]
        items = items_for(Box(x=50, y=50, w=100, h=80))
        rule = ModelLike(
            speaker="An",
            listener="Binh",
            scene="rooftop",
            self_form="tao",
            address_form="mày",
            verified=True,
        )
        msgs = build_visual_review_messages(crops, items, {1: "x"}, [rule])
        text = msgs[1]["content"][0]["text"]
        assert "An -> Binh" in text
        assert "tao" in text and "mày" in text


class TestParseRepairs:
    def test_extracts_list(self):
        raw = '{"address_repairs":[{"id":1,"edits":[]}]}'
        assert parse_address_repairs(raw) == [{"id": 1, "edits": []}]

    def test_fenced_and_prose(self):
        raw = 'Here:\n```json\n{"address_repairs":[{"id":2,"edits":[]}]}\n```'
        assert parse_address_repairs(raw) == [{"id": 2, "edits": []}]

    def test_non_dict_items_are_dropped(self):
        raw = '{"address_repairs":[{"id":1}, "x", 3]}'
        assert parse_address_repairs(raw) == [{"id": 1}]

    @pytest.mark.parametrize(
        "raw",
        ["", "nope", "[]", '{"address_repairs":"x"}', '{"address_repairs":[1,2]}'],
    )
    def test_invalid_returns_empty(self, raw):
        assert parse_address_repairs(raw) == []
