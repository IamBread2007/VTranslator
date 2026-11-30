import unicodedata
from pathlib import Path

import pytest
from PIL import Image

from mt.detector import ComicDetector
from mt.ocr import (
    choose_engine,
    crop_with_padding,
    get_engine,
    make_probe,
    resolve_source_lang,
    select_probe_crops,
)

pytestmark = pytest.mark.slow

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def detector():
    return ComicDetector()


@pytest.mark.parametrize(
    ("name", "lang", "evidence"),
    [
        ("page_ja.jpg", "ja", "high"),
        # PP-OCRv5 has only 2 Hangul chars → must go through korean probe.
        ("page_ko.jpg", "ko", "medium"),
        ("page_en.jpg", "en", "high"),
        # Every Latin page lands on "en" (the fast-path cannot separate the
        # languages), which is why auto's en entry must read Latin accents --
        # see AUTO_ENGINES in mt/ocr.py.
        ("page_fr.jpg", "en", "high"),
    ],
)
def test_resolves_page_language(detector, name, lang, evidence):
    img = Image.open(FIXTURES / name).convert("RGB")
    boxes = [b for b, kind, _ in detector.detect(img) if kind != "bubble"]
    assert boxes, f"no text boxes detected in {name}"
    crops = [crop_with_padding(img, b) for b in select_probe_crops(boxes, img.height)]
    r = resolve_source_lang(
        crops,
        requested="auto",
        primary=make_probe("paddle:v5"),
        korean=make_probe("paddle:korean"),
    )
    assert (r.lang, r.evidence) == (lang, evidence), r


def test_latin_engine_reads_portuguese_accents_intact(detector):
    """The reason pt exists as a manual choice.

    Both engines read Latin script, so auto cannot separate pt from en; the
    value of choosing pt is the latin recogniser, which keeps the accents the
    chinese-dict probe mangles ("bcè nao pode ser sérid" on this same fixture).
    """
    img = Image.open(FIXTURES / "page_pt.jpg").convert("RGB")
    boxes = [b for b, kind, _ in detector.detect(img) if kind != "bubble"]
    assert boxes, "no text boxes detected in page_pt.jpg"

    engine = get_engine(choose_engine("auto", "pt"))
    text = " ".join(engine.read(crop_with_padding(img, b)).text for b in boxes)

    folded = unicodedata.normalize("NFD", text)
    accented = [c for c in folded if unicodedata.combining(c)]
    assert accented, f"latin engine dropped every accent: {text!r}"


def test_latin_engine_reads_french_accents_intact(detector):
    """The reason fr exists as a manual choice.

    The fixture is rendered from known lines (docs/ocr-bench/render_fr.py), so
    the expected text is exact rather than a reading of it. PaddleOCR groups fr
    with pt/es/id in LATIN_LANGS, so the same recogniser must come out of
    `auto`, and it must be the one that keeps the marks: on this page the
    chinese-dict probe read "Bientot ... A pied" / "Bien sùr" and the english
    v5 dict lost the circumflex ("Bien sur", "Å pied?").
    """
    img = Image.open(FIXTURES / "page_fr.jpg").convert("RGB")
    boxes = [b for b, kind, _ in detector.detect(img) if kind != "bubble"]
    assert boxes, "no text boxes detected in page_fr.jpg"

    engine = get_engine(choose_engine("auto", "fr"))
    text = " ".join(engine.read(crop_with_padding(img, b)).text for b in boxes)

    # The lines carry grave, acute, circumflex and cedilla, so every mark must
    # survive; a recogniser with the wrong dictionary drops or swaps them.
    marks = {c for c in unicodedata.normalize("NFD", text) if unicodedata.combining(c)}
    assert marks >= {"\u0300", "\u0301", "\u0302", "\u0327"}, (
        f"latin engine dropped french marks (grave/acute/circumflex/cedilla): {text!r}"
    )
    squeezed = "".join(text.split())
    for phrase in ("çava", "trèsbien", "après-midi", "Biensûr", "Bientôt", "Àpied"):
        assert phrase in squeezed, f"{phrase!r} missing from {text!r}"
