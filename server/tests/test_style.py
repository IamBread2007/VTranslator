import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from mt.schemas import Box, Style
from mt.style import estimate_style


def _sample(fg, bg):
    img = Image.new("RGB", (120, 60), bg)
    ImageDraw.Draw(img).rectangle((20, 20, 100, 40), fill=fg)  # "nét chữ"
    return img


def test_black_text_on_white():
    s = estimate_style(
        _sample((0, 0, 0), (255, 255, 255)),
        Box(x=0, y=0, w=120, h=60),
        kind="text_bubble",
        line_count=1,
    )
    assert s.color == "#000000" and s.font == "dialogue"


def test_white_text_on_dark_gets_dark_stroke():
    s = estimate_style(
        _sample((255, 255, 255), (20, 20, 20)),
        Box(x=0, y=0, w=120, h=60),
        kind="text_free",
        line_count=1,
    )
    assert s.color == "#ffffff" and s.stroke_width > 0 and s.stroke_color == "#000000"


def _red_glyph_on_blue():
    # Red glyph on a blue bubble: k-means over the whole crop splits blue against
    # red and can settle on the blue, while the mask isolates the red fill.
    img = Image.new("RGB", (120, 60), (30, 60, 200))
    ImageDraw.Draw(img).rectangle((26, 24, 94, 36), fill=(220, 20, 20))
    return img


def test_red_glyph_on_blue_samples_the_glyph():
    from mt.inpaint import stroke_mask

    img = _red_glyph_on_blue()
    box = Box(x=0, y=0, w=120, h=60)
    mask = stroke_mask(img, [box])
    s = estimate_style(img, box, "text_bubble", 1, mask_roi=mask)
    r = int(s.color[1:3], 16)
    assert r > 150, s.color
    assert s.color.lower() != "#ffffff"


def test_thin_glyph_falls_back_to_nonempty_sample():
    import numpy as np

    img = Image.new("RGB", (120, 60), (255, 255, 255))
    ImageDraw.Draw(img).line((20, 10, 20, 50), fill=(0, 0, 0), width=1)
    box = Box(x=0, y=0, w=120, h=60)
    mask = np.zeros((60, 120), np.uint8)
    mask[10:51, 20] = 255
    s = estimate_style(img, box, "text_bubble", 1, mask_roi=mask)
    assert s.color.startswith("#") and len(s.color) == 7


def _dense_glyph_bubble():
    # Bold black glyph bars covering 66% of a white bubble: dense enough that a
    # minority-ink vote inverts the mask and samples white ground as text.
    img = Image.new("RGB", (200, 120), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for y in (12, 41, 70):
        for x in (4, 36, 68, 100, 132, 164):
            draw.rectangle((x, y, x + 29, y + 29), fill=(0, 0, 0))
    return img


def test_dense_bubble_text_stays_black():
    from mt.inpaint import stroke_mask

    img = _dense_glyph_bubble()
    box = Box(x=0, y=0, w=200, h=120)
    mask = stroke_mask(img, [box])
    s = estimate_style(img, box, "text_bubble", 1, mask_roi=mask)
    assert s.color == "#000000"


def _grey_bubble_with_thin_strokes():
    # Mid-grey fill, hairline glyphs: sampling through the dilated inpaint mask
    # reads the fill (#b4b4b4), which passes the light-on-light guard, so the
    # translated text is invisible. The undilated mask reads the glyphs.
    img = Image.new("RGB", (300, 300), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((20, 20, 280, 280), fill=(180, 180, 180))
    for x in range(40, 260, 14):
        draw.line((x, 50, x, 250), fill=(0, 0, 0), width=2)
    return img


def test_style_reads_thin_glyphs_through_the_undilated_mask():
    from mt.inpaint import stroke_mask, text_mask

    img = _grey_bubble_with_thin_strokes()
    box = Box(x=20, y=20, w=260, h=260)
    grown = estimate_style(img, box, "text_bubble", 1, mask_roi=text_mask(img, [box]))
    strokes = estimate_style(
        img, box, "text_bubble", 1, mask_roi=stroke_mask(img, [box])
    )
    assert strokes.color == "#000000"
    # The grown mask is what used to reach the renderer: a fill-coloured glyph.
    assert int(grown.color[1:3], 16) > 120, grown.color


def test_light_on_light_bubble_forces_black():
    # A sample lighter than its own white ground cannot be read, so it is error
    # rather than intent: the guard overrides it to keep the text visible.
    import numpy as np

    img = Image.new("RGB", (200, 120), (255, 255, 255))
    ImageDraw.Draw(img).rectangle((60, 40, 140, 80), fill=(220, 220, 220))
    box = Box(x=0, y=0, w=200, h=120)
    mask = np.zeros((120, 200), np.uint8)
    mask[40:81, 60:141] = 255
    s = estimate_style(img, box, "text_bubble", 1, mask_roi=mask)
    assert s.color == "#000000"


def _tilted_lines(angle, layout="horizontal"):
    mask = np.zeros((360, 360), np.uint8)
    if layout == "tall_multiline":
        for y in range(70, 290, 24):
            mask[y : y + 3, 135:225] = 255
    else:
        for y in (135, 175, 215):
            mask[y : y + 3, 65:295] = 255
        if layout == "vertical":
            mask = mask.T.copy()
    # OpenCV's positive rotation is opposite to canvas clockwise rotation.
    matrix = cv2.getRotationMatrix2D((180, 180), -angle, 1.0)
    return cv2.warpAffine(mask, matrix, (360, 360), flags=cv2.INTER_NEAREST)


@pytest.mark.parametrize("angle", [-31.0, -18.0, 18.0, 31.0])
@pytest.mark.parametrize("layout", ["horizontal", "tall_multiline", "vertical"])
def test_projection_profile_recovers_the_authored_tilt(angle, layout):
    from mt.style import _text_angle

    assert _text_angle(_tilted_lines(angle, layout)) == pytest.approx(angle, abs=0.75)


@pytest.mark.parametrize("angle", [-2.0, 0.0, 2.0])
def test_a_small_tilt_snaps_back_to_horizontal(angle):
    from mt.style import _text_angle

    assert _text_angle(_tilted_lines(angle)) == 0.0


@pytest.mark.parametrize("case", ["empty", "sparse", "square", "dense", "round"])
def test_uninformative_masks_do_not_invent_an_angle(case):
    from mt.style import _text_angle

    mask = np.zeros((80, 80), np.uint8)
    if case == "sparse":
        mask[20, 20] = mask[60, 60] = 255
    elif case == "square":
        mask[20:60, 20:60] = 255
    elif case == "dense":
        mask[:] = 255
    elif case == "round":
        cv2.circle(mask, (40, 40), 25, 255, -1)
    assert _text_angle(mask) == 0.0


@pytest.mark.parametrize("angle", [-18.0, 18.0])
@pytest.mark.parametrize("kind", ["text_bubble", "text_free"])
def test_estimate_style_emits_clockwise_angle_from_the_cropped_mask(angle, kind):
    mask = np.zeros((440, 480), np.uint8)
    mask[40:400, 60:420] = _tilted_lines(angle, "tall_multiline")
    mask[0:20, :] = 255
    rgb = np.full((440, 480, 3), 255, np.uint8)
    rgb[mask > 0] = 0
    style = estimate_style(
        Image.fromarray(rgb), Box(x=60, y=40, w=360, h=360), kind, 9, mask
    )
    assert style.angle_deg == pytest.approx(angle, abs=0.75)
    assert style.model_dump()["angle_deg"] == style.angle_deg
    assert style.color == "#000000"


@pytest.mark.parametrize("mask", [None, np.zeros((60, 120), np.uint8), np.ones((2, 2))])
def test_missing_empty_or_mismatched_mask_keeps_upright_fallback(mask):
    style = estimate_style(
        _sample((0, 0, 0), (255, 255, 255)),
        Box(x=0, y=0, w=120, h=60),
        "text_bubble",
        1,
        mask,
    )
    assert style.angle_deg == 0.0
    assert style.color == "#000000"


def _outlined_glyph(width=2, color=(245, 190, 50), thin=False):
    mask = np.zeros((120, 120), np.uint8)
    if thin:
        mask[30:90, 60] = 255
    else:
        mask[30:90, 40:52] = 255
        mask[65:90, 40:80] = 255
    band = cv2.dilate(mask, np.ones((2 * width + 1, 2 * width + 1), np.uint8))
    rgb = np.full((120, 120, 3), 20, np.uint8)
    rgb[band > 0] = color
    rgb[mask > 0] = (0, 0, 0)
    return Image.fromarray(rgb), mask


@pytest.mark.parametrize("width", [2, 6])
@pytest.mark.parametrize(
    "color, hex_color", [((245, 190, 50), "#f5be32"), ((255, 255, 255), "#ffffff")]
)
@pytest.mark.parametrize("kind", ["text_free", "text_bubble"])
def test_an_adjacent_colour_band_is_measured_as_the_real_outline(
    width, color, hex_color, kind
):
    img, mask = _outlined_glyph(width, color)
    style = estimate_style(img, Box(x=0, y=0, w=120, h=120), kind, 1, mask)
    assert style.stroke_color == hex_color
    assert style.stroke_width == width
    assert isinstance(style.stroke_width, int)
    assert style.color == "#000000"


@pytest.mark.parametrize("width", [2, 6])
def test_outline_measurement_preserves_thin_glyph_fill(width):
    from mt.style import _enclosed_stroke

    img, mask = _outlined_glyph(width, thin=True)
    inferred = _enclosed_stroke(
        np.asarray(img, np.float32), mask, np.zeros(3), np.full(3, 20.0)
    )
    assert inferred is not None
    color, measured_width = inferred
    np.testing.assert_allclose(color, [245, 190, 50], atol=1)
    assert measured_width == pytest.approx(width, abs=0.5)
    style = estimate_style(img, Box(x=0, y=0, w=120, h=120), "text_free", 1, mask)
    assert style.color == "#000000"
    assert style.stroke_width == width


def test_a_dark_background_is_not_mistaken_for_an_outline():
    from mt.style import _enclosed_stroke

    img = Image.new("RGB", (80, 80), (20, 20, 20))
    ImageDraw.Draw(img).rectangle((26, 26, 54, 54), fill=(255, 255, 255))
    rgb = np.asarray(img, dtype=np.float32)
    mask = np.zeros((80, 80), np.uint8)
    mask[26:55, 26:55] = 255
    assert _enclosed_stroke(rgb, mask, np.full(3, 255.0), np.full(3, 20.0)) is None
    style = estimate_style(img, Box(x=0, y=0, w=80, h=80), "text_free", 1, mask)
    assert style.stroke_width == 3
    assert style.stroke_color == "#000000"


@pytest.mark.parametrize(
    "case", ["distant", "touching_box", "open", "edge", "dense", "empty", "antialias"]
)
def test_non_outline_bands_are_rejected(case):
    from mt.style import _enclosed_stroke

    img, mask = _outlined_glyph(2)
    rgb = np.asarray(img).copy()
    if case in ("distant", "touching_box"):
        rgb[:] = 20
        x = 32 if case == "distant" else 38
        cv2.rectangle(rgb, (x, 20), (95, 100), (245, 190, 50), 2)
        rgb[mask > 0] = 0
    elif case == "open":
        rgb[28:32, 44:48] = 20
    elif case == "edge":
        rgb, mask = rgb[30:, 40:], mask[30:, 40:]
    elif case == "dense":
        mask[:] = 255
    elif case == "empty":
        mask[:] = 0
    elif case == "antialias":
        rgb[:] = 255
        rgb[cv2.dilate(mask, np.ones((3, 3), np.uint8)) > 0] = 128
        rgb[mask > 0] = 0
    assert (
        _enclosed_stroke(rgb.astype(np.float32), mask, np.zeros(3), np.full(3, 20.0))
        is None
    )


def test_disconnected_art_of_same_colour_does_not_inflate_stroke_width():
    img, mask = _outlined_glyph(2)
    rgb = np.asarray(img).copy()
    rgb[5:15, 5:115] = (245, 190, 50)
    style = estimate_style(
        Image.fromarray(rgb), Box(x=0, y=0, w=120, h=120), "text_free", 1, mask
    )
    assert style.stroke_width == 2
    assert style.stroke_color == "#f5be32"


def test_clipped_page_box_keeps_valid_style():
    img, mask = _outlined_glyph(6)
    style = estimate_style(img, Box(x=-10, y=-10, w=140, h=140), "text_free", 1, mask)
    assert style.stroke_width == 6
    assert style.angle_deg == 0.0


def _style_payload():
    return {
        "color": "#000000",
        "stroke_color": "#ffffff",
        "stroke_width": 0,
        "font_px": 20,
        "font": "dialogue",
    }


def test_style_defaults_missing_angle_to_upright():
    assert Style.model_validate(_style_payload()).angle_deg == 0.0


@pytest.mark.parametrize("angle", [-45.0, 0.0, 45.0])
def test_style_accepts_supported_angle_boundaries(angle):
    assert (
        Style.model_validate({**_style_payload(), "angle_deg": angle}).angle_deg
        == angle
    )


@pytest.mark.parametrize(
    "angle", [-45.01, 45.01, float("inf"), float("-inf"), float("nan")]
)
def test_style_rejects_nonfinite_or_out_of_range_angles(angle):
    with pytest.raises(ValidationError):
        Style.model_validate({**_style_payload(), "angle_deg": angle})


def _boxed_page(size, box):
    img = Image.new("RGB", size, (255, 255, 255))
    ImageDraw.Draw(img).rectangle(
        (box.x, box.y, box.x + box.w - 1, box.y + box.h - 1), outline=(0, 0, 0)
    )
    return img


@pytest.mark.parametrize(
    ("kind", "box", "source", "expected"),
    [
        # Short tall SFX: free text taller than 8% of the page is a shout.
        ("text_free", Box(x=0, y=0, w=120, h=60), "ドン", "shout"),
        # Short small heading: free text that is small on the page stays dialogue.
        ("text_free", Box(x=0, y=0, w=120, h=20), "Heading", "dialogue"),
        # White speech bubble.
        ("text_bubble", Box(x=0, y=0, w=120, h=60), "Speech", "dialogue"),
        # Two lines with 12-19 alphanumerics: narration only because it is
        # multi-line, exercising the line rule rather than the 20-char one.
        (
            "text_free",
            Box(x=0, y=0, w=200, h=120),
            "first row\nsecond",
            "narration",
        ),
    ],
)
def test_font_role_pins(kind, box, source, expected):
    img = _boxed_page((300, 300), box)
    style = estimate_style(img, box, kind, source.count("\n") + 1, source=source)
    assert style.font == expected
