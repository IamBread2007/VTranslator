"""Google's free translate endpoint as a provider.

It replaces only the translation step: it receives the OCR text of one region and
returns that region's translation, so detection, OCR, inpainting and rendering
stay unchanged.
"""

from collections.abc import Sequence

import httpx
from PIL import Image

from .schemas import Box
from .translator import TranslationError, TranslationResult

ENDPOINT = "https://translate.googleapis.com/translate_a/single"

# Google's codes differ from the app's slugs for Chinese, which needs a script.
LANG_CODES = {
    "ja": "ja",
    "ko": "ko",
    "zh": "zh-CN",
    "en": "en",
    "pt": "pt",
    "es": "es",
    "id": "id",
    "fr": "fr",
    "auto": "auto",
}


class GoogleTranslator:
    def __init__(
        self,
        timeout_s: float = 90.0,
        client: httpx.Client | None = None,
    ):
        self.timeout_s = timeout_s
        self._owns_client = client is None
        self._client = client or httpx.Client()

    async def aclose(self) -> None:
        # The pipeline closes every factory-owned translator.
        if self._owns_client:
            self._client.close()

    def _post(self, text: str, sl: str, tgt: str) -> str:
        r = self._client.post(
            ENDPOINT,
            data={"client": "gtx", "sl": sl, "tl": tgt, "dt": "t", "q": text},
            timeout=self.timeout_s,
        )
        if r.status_code != 200:
            raise TranslationError(
                f"Google Translate HTTP {r.status_code}",
                status_code=r.status_code,
                retry_after=r.headers.get("retry-after"),
            )
        try:
            # The payload is a top-level list: payload[0] holds one segment per
            # sentence/line; each segment's first element is its translated
            # text, already carrying its separators.
            payload = r.json()
            if not isinstance(payload, list) or not payload:
                raise ValueError("payload is not a non-empty list")
            segments = payload[0]
            if not isinstance(segments, list):
                raise TypeError("payload[0] is not a list")
            return "".join(
                seg[0]
                for seg in segments
                if isinstance(seg, list) and seg and isinstance(seg[0], str)
            )
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise TranslationError(
                f"Google Translate bad response: {r.text[:200]}"
            ) from e

    def translate_full(
        self,
        page: Image.Image,
        items: Sequence[tuple[int, Box, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
        address_rules: Sequence[object] = (),
        prev_page: Image.Image | None = None,
    ) -> TranslationResult:
        # The endpoint is per-text, so each region gets its own POST; one page is
        # a handful of calls and a burst of concurrent ones gets rate limited.
        sl = LANG_CODES.get(src, src)
        translations: dict[int, str] = {}
        for item_id, _box, text in items:
            if not text.strip():
                continue
            translations[item_id] = self._post(text, sl, tgt)
        return TranslationResult(translations=translations, glossary=[])
