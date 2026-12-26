import asyncio
import json
import socket
import struct
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from mt.app import create_app
from mt.config import Settings
from mt.pipeline import (
    ImageTooLargeError,
    ProviderNotConfiguredError,
    UnsupportedImageError,
)
from mt.schemas import Box, CropTranslateResponse, TranslateResponse
from mt.translator import TranslationError
from tests.test_pipeline import ClosableTr, FakeTr, _png, make_pipeline


def make_client(pipeline=None, **overrides):
    s = Settings(
        llm_base_url="http://x",
        llm_api_key="k",
        llm_model="m",
        **overrides,
    )
    return TestClient(create_app(s, pipeline=pipeline))


class FakePipeline:
    def __init__(self, exc=None):
        self.exc = exc
        self.opts = None
        self.crop_opts = None

    def run(self, image_bytes, opts):
        self.opts = opts
        if self.exc:
            raise self.exc
        return TranslateResponse(
            width=1,
            height=1,
            inpainted_png="",
            resolved_source_lang="ja",
            blocks=[],
            warnings=[],
        )

    def translate_crop(self, image_bytes, opts):
        self.crop_opts = opts
        if self.exc:
            raise self.exc
        return CropTranslateResponse(
            crop_box=opts.crop_box,
            crop_inpainted_png="",
            resolved_source_lang="ja",
            blocks=[],
            warnings=[],
        )


def _post(c, image=b"img", options='{"source_lang":"ja"}', headers=None):
    return c.post(
        "/translate",
        files={"image": ("a.png", image)},
        data={"options": options},
        headers=headers,
    )


_CROP_OPTIONS = '{"source_lang":"ja","crop_box":{"x":1,"y":2,"w":10,"h":10}}'


def _post_crop(c, image=b"img", options=_CROP_OPTIONS, headers=None):
    return c.post(
        "/translate-crop",
        files={"image": ("a.png", image)},
        data={"options": options},
        headers=headers,
    )


def test_translate_ok_with_fake_pipeline():
    p = FakePipeline()
    r = _post(make_client(p))
    assert r.status_code == 200 and r.json()["resolved_source_lang"] == "ja"
    assert p.opts is not None and p.opts.source_lang == "ja"


def test_translate_accepts_llm_options():
    p = FakePipeline()
    r = _post(
        make_client(p),
        options=(
            '{"source_lang":"ja","llm":{"base_url":" http://127.0.0.1:8080/v1/ ",'
            '"api_key":"local-secret","model":" m ","vision":false}}'
        ),
    )
    assert r.status_code == 200
    opts = p.opts
    assert opts is not None and opts.llm is not None
    assert opts.llm.base_url == "http://127.0.0.1:8080/v1"
    assert opts.llm.model == "m"
    assert opts.llm.vision is False


@pytest.mark.parametrize(
    "llm",
    [
        '{"base_url":"ftp://127.0.0.1/v1","model":"m"}',
        '{"base_url":"127.0.0.1:8080/v1","model":"m"}',
        '{"base_url":"http://","model":"m"}',
        '{"base_url":"http://127.0.0.1:8080/v1","model":"   "}',
        '{"base_url":"http://127.0.0.1:8080/v1","model":""}',
        '{"base_url":"http://127.0.0.1:8080/v1","model":"m","vision":"false"}',
    ],
)
def test_invalid_llm_options_return_422(llm):
    r = _post(make_client(FakePipeline()), options=f'{{"llm":{llm}}}')
    assert r.status_code == 422


def test_a_web_page_origin_cannot_translate():
    # A site the user visits must not be able to spend this machine's quota.
    r = _post(make_client(FakePipeline()), headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_the_extension_origin_can_translate():
    r = _post(
        make_client(FakePipeline()),
        headers={"Origin": "chrome-extension://abcdefghijklmnop"},
    )
    assert r.status_code == 200


def test_a_local_tool_without_origin_still_works():
    assert _post(make_client(FakePipeline())).status_code == 200


def test_missing_provider_returns_503_without_calling_translator(tmp_path):
    tr = FakeTr()
    pipe = make_pipeline(tmp_path, translator=tr, llm_base_url="")
    r = _post(make_client(pipe), image=_png())
    assert r.status_code == 503
    assert tr.calls == 0


def test_missing_provider_stays_503_when_translation_is_cached(tmp_path):
    tr = ClosableTr()
    pipe = make_pipeline(
        tmp_path,
        translator=None,
        llm_base_url="",
        translator_factory=lambda _llm: tr,
    )
    first = _post(
        make_client(pipe),
        image=_png(),
        options=(
            '{"source_lang":"ja","llm":{"base_url":"http://request","model":"m"}}'
        ),
    )
    assert first.status_code == 200
    assert tr.calls == 1

    offline = make_pipeline(tmp_path, translator=None, llm_base_url="")
    r = _post(make_client(offline), image=_png())
    assert r.status_code == 503
    assert tr.calls == 1


def test_translate_llm_error_502():
    p = FakePipeline(TranslationError("LLM HTTP 429: quota"))
    r = _post(make_client(p))
    assert r.status_code == 502 and "429" in r.text


def test_translate_invalid_image_400():
    r = _post(make_client(FakePipeline(UnsupportedImageError("bad"))))
    assert r.status_code == 400


def test_translate_oversize_pipeline_413():
    r = _post(make_client(FakePipeline(ImageTooLargeError("big"))))
    assert r.status_code == 413


def test_translate_upload_cap_413_without_running_pipeline():
    p = FakePipeline()
    r = _post(make_client(p, max_image_bytes=4), image=b"0123456789")
    assert r.status_code == 413 and p.opts is None


def test_translate_bad_options_422():
    c = make_client(FakePipeline())
    assert _post(c, options='{"source_lang":"xx"}').status_code == 422
    assert _post(c, options="{broken").status_code == 422


def test_translate_accepts_explicit_brazilian_portuguese():
    # pt is manual-only: it must be a valid explicit request even though the
    # script fast-path can never resolve to it.
    p = FakePipeline()
    r = _post(make_client(p), options='{"source_lang":"pt"}')
    assert r.status_code == 200
    assert p.opts is not None and p.opts.source_lang == "pt"


def test_health_no_auth():
    assert make_client().get("/health").json() == {"ok": True}


def test_schema_roundtrip():
    from mt.schemas import Block, Box, Style, TranslateResponse

    b = Block(
        id=1,
        box=Box(x=0, y=0, w=10, h=10),
        render_box=Box(x=0, y=0, w=10, h=10),
        kind="text_bubble",
        source="こんにちは",
        translation="Xin chào",
        style=Style(
            color="#000000",
            stroke_color="#ffffff",
            stroke_width=0,
            font_px=20,
            font="dialogue",
        ),
    )
    r = TranslateResponse(
        width=10,
        height=10,
        inpainted_png="",
        resolved_source_lang="ja",
        blocks=[b],
        warnings=[],
    )
    assert TranslateResponse.model_validate_json(r.model_dump_json()) == r


class BlockingAsyncPipeline:
    """A pipeline with a cancellable async path that can be held open."""

    def __init__(self) -> None:
        self.cancelled = False
        self.finished = False
        self._started = threading.Event()

    def run(self, image_bytes, opts):  # pragma: no cover - async path is used
        raise AssertionError("the async path should have been preferred")

    async def run_async(self, image_bytes, opts):
        self._started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.finished = True
        return TranslateResponse(
            width=1,
            height=1,
            inpainted_png="",
            resolved_source_lang="ja",
            blocks=[],
            warnings=[],
        )

    def started(self):
        return self._started.wait(10)


def _start_server(pipeline):
    s = Settings(
        llm_base_url="",
        llm_api_key="",
        llm_model="",
        max_image_bytes=10 * 1024 * 1024,
    )
    config = uvicorn.Config(
        create_app(s, pipeline=pipeline), host="127.0.0.1", port=0, log_level="warning"
    )
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    port = None
    while time.monotonic() < deadline:
        sockets = getattr(srv, "servers", None) or []
        if sockets:
            port = sockets[0].sockets[0].getsockname()[1]
            break
        time.sleep(0.05)
    assert port is not None
    return srv, thread, port


def test_disconnect_cancels_the_pipeline_over_a_real_socket():
    # The end-to-end proof: a client that vanishes mid-request must tear the
    # pipeline down instead of letting it run to completion. TestClient cannot
    # express this, so it needs a real server and a real RST.
    p = BlockingAsyncPipeline()
    srv, thread, port = _start_server(p)
    try:
        boundary = b"--X\r\n"
        body = (
            boundary
            + b'Content-Disposition: form-data; name="options"\r\n\r\n'
            + b'{"source_lang":"ja"}\r\n'
            + boundary
            + b'Content-Disposition: form-data; name="image"; filename="a.png"\r\n'
            + b"Content-Type: image/png\r\n\r\n"
            + b"img"
            + b"\r\n"
            + b"--X--\r\n"
        )
        head = (
            b"POST /translate HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: multipart/form-data; boundary=X\r\n"
            + b"Content-Length: "
            + str(len(body)).encode()
            + b"\r\n"
            + b"Connection: close\r\n\r\n"
        )
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(head + body)
        assert p.started(), "pipeline never started"

        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        s.close()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not p.cancelled:
            time.sleep(0.05)
        assert p.cancelled, "the pipeline kept running after the client vanished"
        assert not p.finished
    finally:
        srv.should_exit = True
        thread.join(timeout=5)


def test_a_client_that_waits_still_gets_its_answer():
    p = FakePipeline()
    srv, thread, port = _start_server(p)
    try:
        r = httpx.post(
            f"http://127.0.0.1:{port}/translate",
            files={"image": ("a.png", b"img")},
            data={"options": '{"source_lang":"ja"}'},
            timeout=15,
        )
        assert r.status_code == 200
        assert r.json()["resolved_source_lang"] == "ja"
    finally:
        srv.should_exit = True
        thread.join(timeout=5)


def test_translate_crop_ok_with_fake_pipeline():
    p = FakePipeline()
    r = _post_crop(make_client(p))
    assert r.status_code == 200
    assert r.json()["crop_box"] == {"x": 1, "y": 2, "w": 10, "h": 10}
    assert p.crop_opts is not None
    assert p.crop_opts.crop_box == Box(x=1, y=2, w=10, h=10)


def test_translate_crop_accepts_schema_options():
    p = FakePipeline()
    options = {
        "source_lang": "ja",
        "crop_box": {"x": 5, "y": 6, "w": 40, "h": 50},
        "address_rules": [
            {
                "speaker": "An",
                "listener": "Binh",
                "self_form": "anh",
                "address_form": "em",
            }
        ],
        "llm_fallbacks": [
            {"base_url": "http://backup:8080/v1", "model": "backup-model"}
        ],
        "llm_strategy": "round_robin",
    }
    r = _post_crop(make_client(p), options=json.dumps(options))
    assert r.status_code == 200
    opts = p.crop_opts
    assert opts is not None
    assert opts.crop_box == Box(x=5, y=6, w=40, h=50)
    assert opts.address_rules[0].speaker == "An"
    assert opts.llm_fallbacks[0].base_url == "http://backup:8080/v1"
    assert opts.llm_strategy == "round_robin"


def test_translate_crop_enforces_local_caller():
    c = make_client(FakePipeline())
    evil = _post_crop(c, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    ext = _post_crop(c, headers={"Origin": "chrome-extension://abcdefghijklmnop"})
    assert ext.status_code == 200
    assert _post_crop(c).status_code == 200


@pytest.mark.parametrize(
    "options",
    [
        '{"source_lang":"ja"}',
        '{"source_lang":"ja","crop_box":{"x":0,"y":0,"w":0,"h":10}}',
        '{"source_lang":"ja","crop_box":{"x":0,"y":0,"w":10,"h":-5}}',
        "{broken",
    ],
)
def test_translate_crop_bad_options_422(options):
    p = FakePipeline()
    r = _post_crop(make_client(p), options=options)
    assert r.status_code == 422
    assert p.crop_opts is None


def test_translate_crop_upload_cap_413_without_running_pipeline():
    p = FakePipeline()
    r = _post_crop(make_client(p, max_image_bytes=4), image=b"0123456789")
    assert r.status_code == 413
    assert p.crop_opts is None


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (UnsupportedImageError("crop box out of bounds or too small"), 400),
        (ImageTooLargeError("too many pixels"), 413),
        (ProviderNotConfiguredError("translation provider not configured"), 503),
        (TranslationError("LLM HTTP 429: quota"), 502),
    ],
)
def test_translate_crop_maps_pipeline_errors(exc, status):
    p = FakePipeline(exc)
    r = _post_crop(make_client(p))
    assert r.status_code == status
    if status == 502:
        assert "429" in r.text


def test_translate_crop_missing_pipeline_503():
    r = _post_crop(make_client(None))
    assert r.status_code == 503


def test_translate_crop_prefers_async_pipeline_path():
    class AsyncCropPipeline:
        def __init__(self):
            self.calls = 0

        def translate_crop(self, image_bytes, opts):  # pragma: no cover
            raise AssertionError("the async path should have been preferred")

        async def translate_crop_async(self, image_bytes, opts):
            self.calls += 1
            await asyncio.sleep(0)
            return CropTranslateResponse(
                crop_box=opts.crop_box,
                crop_inpainted_png="",
                resolved_source_lang="ja",
                blocks=[],
                warnings=[],
            )

    p = AsyncCropPipeline()
    r = _post_crop(make_client(p))
    assert r.status_code == 200
    assert p.calls == 1
