from PIL import Image

from mt.ocr import (
    choose_engine,
    classify_scripts,
    crop_with_padding,
    is_junk,
    pad_for_crop,
    padded_crop,
    resolve_from_probe,
    resolve_source_lang,
    select_probe_crops,
    split_han_only,
)
from mt.schemas import Box


def test_crop_clamps_to_image():
    img = Image.new("RGB", (100, 100))
    c = crop_with_padding(img, Box(x=95, y=95, w=10, h=10), pad=4)
    assert c.size == (9, 9)


def test_choose_engine_mapping():
    assert choose_engine("auto", "ja") == "ppocrv6:manga"
    assert choose_engine("auto", "ko") == "ppocrv5:korean"
    assert choose_engine("auto", "zh") == "ppocrv6:zh-small"
    assert choose_engine("auto", "en") == "ppocrv5:latin"
    assert choose_engine("paddle", "ja") == "paddle:v5"
    assert choose_engine("paddle", "ko") == "paddle:korean"


def test_choose_engine_sends_brazilian_portuguese_to_the_latin_model():
    # The chinese-dict probe misreads pt accents (measured: "Vocè nǎo", "Amanhǎ"),
    # while latin_PP-OCRv5_mobile_rec reads them exactly, so pt must never fall
    # through to the default paddle:v5 arm.
    assert choose_engine("auto", "pt") == "ppocrv5:latin"
    assert choose_engine("paddle", "pt") == "paddle:latin"


def test_choose_engine_sends_every_latin_language_to_one_shared_engine():
    # es (which is what a "Mexican" source means: PaddleOCR has no mx code), id
    # and fr all resolve to the same latin_PP-OCRv5_mobile_rec as pt, so a single
    # engine key is right and four would load four copies of one model.
    for lang in ("es", "id", "fr"):
        assert choose_engine("auto", lang) == "ppocrv5:latin", lang
        assert choose_engine("paddle", lang) == "paddle:latin", lang


def test_choose_engine_auto_uses_the_measured_winner_per_language():
    # Golden-label CER on the benchmark corpus; runner-up gaps are in
    # docs/ocr-bench-report.md. ja left manga_ocr for the v6 finetune once
    # vertical columns were read right-to-left (0.089 vs 0.277 corpus CER).
    from mt.ocr import AUTO_ENGINES

    assert choose_engine("auto", "ja") == "ppocrv6:manga"
    assert choose_engine("auto", "zh") == "ppocrv6:zh-small"
    assert choose_engine("auto", "ko") == "ppocrv5:korean"
    # en rides the latin dict too: script detection lands every Latin page on
    # "en", so that entry has to read the accents of the others (see ocr.py).
    assert choose_engine("auto", "en") == "ppocrv5:latin"
    for lang in ("ja", "ko", "zh", "en", "pt", "es", "id", "fr"):
        assert lang in AUTO_ENGINES, lang


def test_choose_engine_keeps_manga_ocr_as_an_explicit_override():
    # Unreachable through auto now, but it follows column order and fails in
    # different ways, so it stays selectable.
    assert choose_engine("manga_ocr", "ja") == "manga_ocr"


def test_choose_engine_ppocrv6_covers_japanese_and_chinese_only():
    # The finetune is trained on japanese manga and chinese manhua; it has no
    # Hangul or Latin dictionary, so those two keep their paddle engines.
    assert choose_engine("ppocrv6", "ja") == "ppocrv6:manga"
    assert choose_engine("ppocrv6", "zh") == "ppocrv6:manga"
    assert choose_engine("ppocrv6", "ko") == "paddle:korean"
    assert choose_engine("ppocrv6", "en") == "paddle:v5"
    assert choose_engine("ppocrv6", "pt") == "paddle:latin"
    assert choose_engine("ppocrv6", "fr") == "paddle:latin"


def test_choose_engine_rejects_unknown_names():
    import pytest

    with pytest.raises(ValueError, match="unknown ocr_engine"):
        choose_engine("paddleocr", "ja")


def test_rapid_engine_hands_rapidocr_the_manga_finetune_and_its_post_processing(
    monkeypatch,
):
    """The engine must not fall back to rapidocr's own det/rec models."""
    import sys
    import types

    from mt.ocr import (
        MANGA_V6_ENGINE,
        V6_MANGA_REPO,
        V6_MANGA_REVISION,
        RapidOcrEngine,
    )

    seen: dict = {}

    fake_rapidocr = types.ModuleType("rapidocr")

    class FakeRapidOCR:
        def __init__(self, params=None):
            seen["params"] = params

    fake_rapidocr.RapidOCR = FakeRapidOCR

    fake_hub = types.ModuleType("huggingface_hub")

    def fake_download(repo_id, filename, revision=None):
        seen.setdefault("files", []).append((repo_id, filename, revision))
        return f"cache/{filename}"

    fake_hub.hf_hub_download = fake_download

    monkeypatch.setitem(sys.modules, "rapidocr", fake_rapidocr)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)
    RapidOcrEngine(MANGA_V6_ENGINE)

    # Upstream deletes old releases from main; an unpinned download 404s.
    assert len(V6_MANGA_REVISION) == 40
    assert seen["files"] == [
        (V6_MANGA_REPO, "det/manga_det_v0.2.onnx", V6_MANGA_REVISION),
        (V6_MANGA_REPO, "rec/manga_rec_v0.2.onnx", V6_MANGA_REVISION),
        (V6_MANGA_REPO, "ppocrv6_dict.txt", V6_MANGA_REVISION),
    ]
    params = seen["params"]
    assert params["Det.model_path"] == "cache/det/manga_det_v0.2.onnx"
    assert params["Rec.model_path"] == "cache/rec/manga_rec_v0.2.onnx"
    assert params["Rec.rec_keys_path"] == "cache/ppocrv6_dict.txt"
    # Model-card values, not rapidocr's 0.3/0.5/1.6/736 defaults.
    assert params["Det.thresh"] == 0.15
    assert params["Det.box_thresh"] == 0.25
    assert params["Det.unclip_ratio"] == 1.4
    assert params["Det.limit_side_len"] == 960
    assert params["Global.use_cls"] is False


def test_get_engine_builds_the_onnx_engine_once_for_ppocrv6(monkeypatch):
    import sys
    import types

    import mt.ocr as ocr

    built: list = []

    fake_rapidocr = types.ModuleType("rapidocr")

    class FakeRapidOCR:
        def __init__(self, params=None):
            built.append(params)

    fake_rapidocr.RapidOCR = FakeRapidOCR
    fake_hub = types.ModuleType("huggingface_hub")
    fake_hub.hf_hub_download = lambda repo_id, filename, revision=None: (
        f"cache/{filename}"
    )
    monkeypatch.setitem(sys.modules, "rapidocr", fake_rapidocr)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)
    monkeypatch.setattr(ocr, "_ENGINES", {})

    engine = ocr.get_engine("ppocrv6:manga")
    assert isinstance(engine, ocr.RapidOcrEngine)
    assert ocr.get_engine("ppocrv6:manga") is engine
    assert len(built) == 1


def test_rapid_routes_resolve_to_the_models_they_name():
    """Every key must resolve to the recogniser its name promises.

    Cheap: rapidocr's resolver only reads default_models.yaml, so nothing is
    downloaded and onnxruntime never starts.
    """
    import mt.ocr as ocr
    from rapidocr.utils.model_resolver import route_to_model_key
    from rapidocr.utils.typings import TaskType

    expected_rec = {
        "ppocrv6:ja-small": "multi_PP-OCRv6_rec_small",
        "ppocrv6:ja-medium": "multi_PP-OCRv6_rec_medium",
        "ppocrv6:zh-tiny": "multi_PP-OCRv6_rec_tiny",
        "ppocrv6:zh-small": "multi_PP-OCRv6_rec_small",
        "ppocrv6:zh-medium": "multi_PP-OCRv6_rec_medium",
        "ppocrv6:en-small": "multi_PP-OCRv6_rec_small",
        "ppocrv6:latin-small": "multi_PP-OCRv6_rec_small",
        "ppocrv5:korean": "korean_PP-OCRv5_rec_mobile",
        "ppocrv5:latin": "latin_PP-OCRv5_rec_mobile",
        "ppocrv5:en": "en_PP-OCRv5_rec_mobile",
        "ppocrv5:ch-mobile": "ch_PP-OCRv5_rec_mobile",
        "ppocrv5:ch-server": "ch_PP-OCRv5_rec_server",
    }
    for key, model_key in expected_rec.items():
        params = ocr.rapid_params(key)
        assert (
            route_to_model_key(
                TaskType.REC,
                params["Rec.ocr_version"],
                params["Rec.lang_type"],
                params["Rec.model_type"],
            )
            == model_key
        ), key

    expected_det = {
        "ppocrv6:zh-tiny": "multi_PP-OCRv6_det_tiny",
        "ppocrv6:ja-small": "multi_PP-OCRv6_det_small",
        "ppocrv6:ja-medium": "multi_PP-OCRv6_det_medium",
        "ppocrv6:en-small": "multi_PP-OCRv6_det_small",
        "ppocrv5:korean": "ch_PP-OCRv5_det_mobile",
        "ppocrv5:ch-server": "ch_PP-OCRv5_det_mobile",
    }
    for key, model_key in expected_det.items():
        params = ocr.rapid_params(key)
        assert (
            route_to_model_key(
                TaskType.DET,
                # The config default we never widen: det only needs to find the
                # lines, the recogniser's dictionary is what has to match.
                params["Det.ocr_version"],
                "ch",
                params["Det.model_type"],
            )
            == model_key
        ), key


def test_ppocrv6_tiny_has_no_japanese_route():
    """rapidocr's tiny language set omits japan, so japanese starts at small."""
    import pytest
    from rapidocr.utils.model_resolver import route_to_model_key
    from rapidocr.utils.typings import ModelType, OCRVersion, TaskType

    from mt.ocr import V6_ROUTES

    with pytest.raises(ValueError, match="Unsupported"):
        route_to_model_key(TaskType.REC, OCRVersion.PPOCRV6, "japan", ModelType.TINY)
    assert "ppocrv6:ja-tiny" not in V6_ROUTES


def test_rapid_params_rejects_keys_that_are_not_rapidocr_engines():
    import pytest

    from mt.ocr import is_rapid_engine, rapid_params

    with pytest.raises(ValueError, match="unknown rapidocr engine"):
        rapid_params("ppocrv6:ja-tiny")

    assert is_rapid_engine("ppocrv6:manga")
    assert is_rapid_engine("ppocrv6:ja-medium")
    assert is_rapid_engine("ppocrv5:korean")
    assert not is_rapid_engine("paddle:v5")
    assert not is_rapid_engine("manga_ocr")


def _v6_engine_returning(txts, scores, boxes=None):
    from mt.ocr import RapidOcrEngine

    class _Result:
        pass

    class _Fake:
        def __call__(self, _img):
            res = _Result()
            res.txts, res.scores, res.boxes = txts, scores, boxes
            return res

    engine = object.__new__(RapidOcrEngine)
    engine._ocr = _Fake()
    return engine


def test_rapid_engine_reads_vertical_columns_right_to_left():
    """Rapidocr hands columns back left to right; japanese reads them right
    to left, so a two-column bubble must not come out with its words swapped."""
    import numpy as np

    boxes = np.array(
        [
            [[0, 0], [40, 0], [40, 200], [0, 200]],
            [[80, 0], [120, 0], [120, 200], [80, 200]],
        ]
    )
    engine = _v6_engine_returning(("あとで", "おはよう"), (0.9, 0.8), boxes)
    out = engine.read(Image.new("RGB", (200, 300)))
    assert out.text == "おはようあとで"


def test_rapid_engine_keeps_horizontal_lines_in_order():
    import numpy as np

    boxes = np.array(
        [
            [[0, 0], [300, 0], [300, 50], [0, 50]],
            [[0, 100], [300, 100], [300, 150], [0, 150]],
        ]
    )
    engine = _v6_engine_returning(("one", "two"), (0.9, 0.8), boxes)
    out = engine.read(Image.new("RGB", (300, 200)))
    assert out.text == "onetwo"


def test_ppocrv6_engine_joins_lines_and_drops_blank_ones():
    from PIL import Image

    engine = _v6_engine_returning(("こんにちは", "   ", "world"), (0.9, 0.1, 0.5))
    out = engine.read(Image.new("RGB", (20, 20)))
    assert out.text == "こんにちはworld"
    assert out.confidence == 0.7


def test_ppocrv6_engine_reports_zero_confidence_when_nothing_is_read():
    from PIL import Image

    out = _v6_engine_returning(None, None).read(Image.new("RGB", (20, 20)))
    assert (out.text, out.confidence) == ("", 0.0)


def test_classify_scripts_counts():
    ev = classify_scripts("안녕하세요 hello!")
    assert ev["hangul"] == 5 and ev["latin"] == 5 and ev["kana"] == 0


def test_resolve_kana_fast_path_high():
    assert resolve_from_probe("これはテストです。わろす", probe_confidence=0.9) == (
        "ja",
        "high",
    )


def test_resolve_latin_fast_path_high():
    text = "I don't know what you mean, okay?"
    assert resolve_from_probe(text, probe_confidence=0.9) == ("en", "high")


def test_resolve_hangul_fast_path_high():
    assert resolve_from_probe("오늘도 화이팅합니다", probe_confidence=0.9) == (
        "ko",
        "high",
    )


def test_resolve_han_only_is_ambiguous():
    assert resolve_from_probe("这是一个测试", probe_confidence=0.9) == (
        None,
        "ambiguous",
    )


def test_resolve_junk_probe_is_ambiguous():
    # junk-yield thấp → không tin script classification
    assert resolve_from_probe("안", probe_confidence=0.2) == (None, "ambiguous")


def test_split_han_only_finds_simplified_chinese():
    assert split_han_only("我们说过这个问题") == ("zh", "medium")


def test_split_han_only_finds_japanese_shinjitai():
    assert split_han_only("駅前桜沢弁図") == ("ja", "medium")


def test_split_han_only_shared_kanji_is_ambiguous():
    # có kana → không dùng split
    assert split_han_only("学校の先生") == (None, "ambiguous")


def test_select_probe_crops_spans_page():
    boxes = [
        Box(x=0, y=0, w=10, h=10),
        Box(x=0, y=100, w=10, h=10),
        Box(x=0, y=200, w=10, h=10),
        Box(x=0, y=300, w=10, h=10),
    ]
    picks = select_probe_crops(boxes, page_h=400, k=3)
    assert len(picks) == 3
    assert picks[0].y == 0 and picks[-1].y == 300
    assert len({b.y for b in picks}) == 3


def test_resolve_explicit_language_skips_probes():
    def boom(_):
        raise AssertionError("probe must not run when language is explicit")

    r = resolve_source_lang([], requested="ko", primary=boom, korean=boom)
    assert r.lang == "ko" and r.evidence == "explicit" and r.warnings == []


def test_resolve_fast_path_skips_korean_probe():
    def boom(_):
        raise AssertionError("korean probe must not run on fast path")

    r = resolve_source_lang(
        [], requested="auto", primary=lambda _: ("これはテストです", 0.9), korean=boom
    )
    assert (r.lang, r.evidence, r.warnings) == ("ja", "high", [])


def test_resolve_ambiguous_falls_to_korean_probe():
    # primary đọc ra Han-only (PP-OCRv5 không có Hangul) → korean probe
    r = resolve_source_lang(
        [],
        requested="auto",
        primary=lambda _: ("学校先生", 0.9),
        korean=lambda _: ("안녕하세요", 0.9),
    )
    assert (r.lang, r.evidence) == ("ko", "medium") and r.warnings == []


def test_resolve_low_evidence_warns():
    # han-only, không phân được ja/zh, korean probe không thấy Hangul
    r = resolve_source_lang(
        [],
        requested="auto",
        primary=lambda _: ("学校先生", 0.9),
        korean=lambda _: ("nothing", 0.9),
    )
    assert (r.lang, r.evidence) == ("zh", "low")
    assert r.warnings and "inconclusive" in r.warnings[0]


def test_korean_probe_never_pins_model_names():
    # Pinning a model name makes PaddleOCR ignore `lang`, which silently
    # swaps the korean probe to the zh dict (regression caught 2026-10-01).
    from mt.ocr import PADDLE_ARGS, PADDLE_MODELS

    assert set(PADDLE_MODELS) <= set(PADDLE_ARGS)
    assert "paddle:korean" not in PADDLE_MODELS


def test_pad_for_crop_scales_with_box_with_floor_of_eight():
    assert pad_for_crop(Box(x=0, y=0, w=100, h=50)) == 8  # 0.08*50=4 -> floor 8
    assert pad_for_crop(Box(x=0, y=0, w=400, h=300)) == 24  # 0.08*300


def test_short_bubble_dialogue_is_kept():
    assert is_junk("え?", "text_bubble", 0.61) is False
    assert is_junk("あっ", "text_bubble", 0.9) is False
    assert is_junk("ああ", "text_bubble", 0.9) is False
    assert is_junk("네?", "text_bubble", 0.9) is False


def test_symbol_noise_is_rejected():
    assert is_junk("///", "text_bubble", 0.9) is True
    assert is_junk("111", "text_bubble", 0.9) is True
    assert is_junk("///", "text_free", 0.4) is True


def test_strict_filter_only_for_low_confidence_text_free():
    assert is_junk("え?", "text_free", 0.4) is True
    assert is_junk("えっと", "text_free", 0.4) is False


def test_padded_crop_replicates_edges_outside_page():
    img = Image.new("RGB", (100, 100), (10, 20, 30))
    c = padded_crop(img, Box(x=0, y=0, w=10, h=10))
    assert c.size == (10 + 8 + 8, 10 + 8 + 8)
    assert c.getpixel((0, 0)) == (10, 20, 30)


class _ScriptedEngine:
    """Returns a canned confidence per call so the invert retry can be observed."""

    def __init__(self, confidences):
        self.confidences = list(confidences)
        self.seen = []

    def read(self, crop):
        from mt.ocr import OcrResult

        self.seen.append(crop.copy())
        return OcrResult(text="x", confidence=self.confidences.pop(0))


def test_read_crop_retries_inverted_when_low_confidence_on_dark_bubble():
    from mt.ocr import read_crop

    page = Image.new("RGB", (60, 60), (20, 20, 20))
    eng = _ScriptedEngine([0.3, 0.9])
    out = read_crop(eng, page, Box(x=10, y=10, w=30, h=30))
    assert out.confidence == 0.9
    assert len(eng.seen) == 2
    assert eng.seen[1].getpixel((0, 0)) == (255 - 20, 255 - 20, 255 - 20)


def test_read_crop_keeps_first_read_when_confident():
    from mt.ocr import read_crop

    page = Image.new("RGB", (60, 60), (20, 20, 20))
    eng = _ScriptedEngine([0.9])
    assert read_crop(eng, page, Box(x=10, y=10, w=30, h=30)).confidence == 0.9
    assert len(eng.seen) == 1


def test_read_crop_skips_invert_on_light_background():
    from mt.ocr import read_crop

    page = Image.new("RGB", (60, 60), (240, 240, 240))
    eng = _ScriptedEngine([0.3])
    read_crop(eng, page, Box(x=10, y=10, w=30, h=30))
    assert len(eng.seen) == 1
