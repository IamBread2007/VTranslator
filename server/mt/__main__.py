"""Run the local server: `python -m mt` (reads settings from env / .env)."""

import json
import logging
import threading

import uvicorn
from PIL import Image
from pydantic import ValidationError

from .app import create_app
from .config import Settings
from .detector import MODEL_ID, ComicDetector
from .google import GoogleTranslator
from .inpaint import LamaInpainter, OpenCvInpainter
from .ocr import get_engine
from .pipeline import OwnedTranslator, Pipeline
from .schemas import Box, LlmOptions
from .style import estimate_style
from .translator import HyMt3Translator, LlmTranslator, is_hymt3_model

DETECTOR_THRESHOLD = 0.3


class LazyDetector:
    """Loads the RT-DETR model on first request, not at import/startup."""

    def __init__(self, threshold: float):
        self.threshold = threshold
        self._det: ComicDetector | None = None
        self._lock = threading.Lock()

    def detect(self, img: Image.Image) -> list[tuple[Box, str, float]]:
        with self._lock:
            if self._det is None:
                self._det = ComicDetector(threshold=self.threshold)
        return self._det.detect(img)


class LazyLama:
    """LaMa (optional extra dependency) loaded on first request."""

    def __init__(self):
        self._impl: LamaInpainter | None = None

    def inpaint(self, page: Image.Image, blocks: list[tuple[Box, str]]) -> Image.Image:
        if self._impl is None:
            self._impl = LamaInpainter()
        return self._impl.inpaint(page, blocks)


def _make_llm_translator(
    base_url: str,
    api_key: str,
    model: str,
    timeout_s: float,
    vision: bool,
) -> LlmTranslator:
    cls = HyMt3Translator if is_hymt3_model(model) else LlmTranslator
    return cls(
        base_url,
        api_key,
        model,
        timeout_s=timeout_s,
        vision=vision,
    )


def _parse_env_fallbacks(raw: str) -> list[LlmOptions]:
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid LLM_FALLBACKS_JSON: {exc}") from exc
    if not isinstance(data, list):
        raise SystemExit("Invalid LLM_FALLBACKS_JSON: expected a JSON array")
    if len(data) > 8:
        raise SystemExit("Invalid LLM_FALLBACKS_JSON: at most 8 fallbacks allowed")
    options: list[LlmOptions] = []
    for index, item in enumerate(data):
        try:
            options.append(LlmOptions.model_validate(item))
        except ValidationError as exc:
            # Omit pydantic's input_value: it can echo an api_key into logs.
            details = "; ".join(
                f"{'.'.join(str(part) for part in err['loc']) or 'item'}: {err['msg']}"
                for err in exc.errors(include_url=False, include_input=False)
            )
            raise SystemExit(
                f"Invalid LLM_FALLBACKS_JSON: item {index}: {details}"
            ) from exc
    return options


def build_pipeline(s: Settings) -> Pipeline:
    if s.style_engine != "kmeans":
        # YuzuMarker is Task 6 Step 5 (optional, not implemented yet).
        raise SystemExit(f"STYLE_ENGINE={s.style_engine} not supported; use kmeans")
    inpainter = LazyLama() if s.inpainter == "lama" else OpenCvInpainter()
    # A .env provider is only usable when it names both a URL and a model; the
    # request provider can still supply one later through the factory.
    fallback = (
        _make_llm_translator(
            s.llm_base_url,
            s.llm_api_key,
            s.llm_model,
            s.llm_timeout_s,
            s.llm_vision,
        )
        if s.llm_base_url.strip() and s.llm_model.strip()
        else None
    )

    def make_translator(llm: LlmOptions) -> OwnedTranslator:
        # Google replaces only the LLM step: same per-region text in, text out.
        if llm.kind == "google":
            return GoogleTranslator(timeout_s=s.llm_timeout_s)
        return _make_llm_translator(
            llm.base_url,
            llm.api_key,
            llm.model,
            s.llm_timeout_s,
            llm.vision,
        )

    return Pipeline(
        detector=LazyDetector(DETECTOR_THRESHOLD),
        get_ocr=get_engine,
        translator=fallback,
        translator_factory=make_translator,
        style_estimator=estimate_style,
        inpainter=inpainter,
        cache_dir=s.cache_dir,
        ocr_engine=s.ocr_engine,
        llm_model=s.llm_model,
        llm_base_url=s.llm_base_url,
        llm_vision=s.llm_vision,
        llm_api_key=s.llm_api_key,
        env_fallbacks=_parse_env_fallbacks(s.llm_fallbacks_json),
        default_strategy=s.llm_strategy,
        perception_config={
            "detector": MODEL_ID,
            "threshold": DETECTOR_THRESHOLD,
            "ocr_engine": s.ocr_engine,
            "ocr_version": "PP-OCRv5-mobile",
            "style_engine": s.style_engine,
            "inpainter": s.inpainter,
        },
        max_image_bytes=s.max_image_bytes,
        max_dimension=s.max_dimension,
        max_pixels=s.max_pixels,
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    # Required fields come from env/.env; pyright can't see pydantic-settings sources.
    s = Settings()  # pyright: ignore[reportCallIssue]
    app = create_app(s, pipeline=build_pipeline(s))
    uvicorn.run(app, host=s.host, port=s.port)


if __name__ == "__main__":
    main()
