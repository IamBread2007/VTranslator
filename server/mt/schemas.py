from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
)

ColorStr = str  # validated with regex below


class Box(BaseModel):
    x: int
    y: int
    w: int
    h: int


class Style(BaseModel):
    color: str = Field(pattern=r"^#[0-9a-f]{6}$")
    stroke_color: str = Field(pattern=r"^#[0-9a-f]{6}$")
    stroke_width: int
    font_px: int
    font: Literal["dialogue", "shout", "narration"]
    # Canvas convention: positive is clockwise on screen.
    angle_deg: float = Field(default=0.0, ge=-45.0, le=45.0, allow_inf_nan=False)


class Block(BaseModel):
    id: int
    box: Box
    render_box: Box
    kind: Literal["text_bubble", "text_free"]
    source: str
    translation: str
    style: Style
    # Measured bubble contour (12 widths, fractions of box.w). None on blocks
    # without a clean bubble, where the client keeps the rectangle/ellipse shape.
    slice_widths: list[float] | None = None


class GlossaryEntry(BaseModel):
    term: str = Field(max_length=200)
    translation: str = Field(max_length=200)
    note: str = Field(default="", max_length=200)


class AddressEntry(BaseModel):
    speaker: str = Field(max_length=80)
    listener: str = Field(max_length=80)
    scene: str = Field(default="", max_length=80)
    self_form: str = Field(default="", max_length=40)
    address_form: str = Field(default="", max_length=40)
    verified: bool = False


LlmStrategy = Literal["failover", "round_robin"]


class LlmOptions(BaseModel):
    """Per-request provider; replaces the .env LLM settings when present."""

    # Declared first so the URL and model validators can read it from info.data.
    kind: Literal["openai", "google"] = "openai"
    base_url: str
    api_key: str = ""
    model: str
    vision: StrictBool = True

    @field_validator("base_url", mode="before")
    @classmethod
    def _normalize_base_url(cls, v: Any, info: ValidationInfo) -> Any:
        # A pasted URL often carries padding or a trailing slash; both are
        # harmless and the client appends /chat/completions itself.
        if not isinstance(v, str):
            return v  # let the field's own type check report it
        if info.data.get("kind") == "google":
            # Google owns its endpoint, so empty (or stray) values are unused.
            return v.strip()
        url = v.strip().rstrip("/")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("base_url must be an http(s) URL with a host")
        return url

    @field_validator("model", mode="before")
    @classmethod
    def _require_model(cls, v: Any, info: ValidationInfo) -> Any:
        if info.data.get("kind") == "google" and isinstance(v, str):
            return v.strip()
        if not isinstance(v, str) or not v.strip():
            raise ValueError("model must be a non-empty string")
        return v.strip()


class TranslateOptions(BaseModel):
    # Latin-script sources ("pt", "es", "id", "fr") are manual-only: the script
    # fast-path cannot separate them from each other or from "en", so auto
    # never yields them. "es" also covers Mexican Spanish.
    source_lang: Literal["auto", "ja", "ko", "zh", "en", "pt", "es", "id", "fr"] = (
        "auto"
    )
    target_lang: Literal["vi"] = "vi"
    prev_context: list[str] = Field(default_factory=list, max_length=20)
    glossary: list[GlossaryEntry] = Field(default_factory=list)
    address_rules: list[AddressEntry] = Field(default_factory=list)
    llm: LlmOptions | None = None
    llm_fallbacks: list[LlmOptions] = Field(default_factory=list, max_length=8)
    llm_strategy: LlmStrategy = "failover"

    @field_validator("glossary", "address_rules", mode="before")
    @classmethod
    def _cap_chapter_memory(cls, v: Any) -> Any:
        # Prior-page memory is fed forward whole; the newest entries are the
        # ones still relevant, so cap at the same 30 the prompt builder uses.
        if isinstance(v, list) and len(v) > 30:
            return v[-30:]
        return v


class TranslateResponse(BaseModel):
    width: int
    height: int
    inpainted_png: str
    resolved_source_lang: Literal["ja", "ko", "zh", "en", "pt", "es", "id", "fr"]
    blocks: list[Block]
    warnings: list[str]
    glossary: list[GlossaryEntry] = Field(default_factory=list)
    address_rules: list[AddressEntry] = Field(default_factory=list)


class CropTranslateOptions(TranslateOptions):
    crop_box: Box

    @field_validator("crop_box")
    @classmethod
    def _require_positive_crop(cls, v: Box) -> Box:
        if v.w <= 0 or v.h <= 0:
            raise ValueError("crop_box dimensions must be positive")
        return v


class CropTranslateResponse(BaseModel):
    crop_box: Box
    crop_inpainted_png: str
    blocks: list[Block]
    resolved_source_lang: Literal["ja", "ko", "zh", "en", "pt", "es", "id", "fr"]
    warnings: list[str]
    glossary: list[GlossaryEntry] = Field(default_factory=list)
    address_rules: list[AddressEntry] = Field(default_factory=list)
