import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Annotated, Any

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware

from mt.config import Settings
from mt.pipeline import (
    ImageTooLargeError,
    ProviderNotConfiguredError,
    UnsupportedImageError,
)
from mt.schemas import (
    CropTranslateOptions,
    CropTranslateResponse,
    TranslateOptions,
    TranslateResponse,
)
from mt.translator import TranslationError

READ_CHUNK = 1024 * 1024

# How often the handler checks whether the client is still there. The spike in
# tests/test_disconnect_spike.py measured the drop being noticed within one
# interval, so this bounds Stop latency rather than the work being cancelled.
DISCONNECT_POLL_S = 0.05


class ClientGone(Exception):
    """The caller vanished mid-request; nobody will read any response."""


async def _invoke(
    pipeline: Any, async_attr: str, sync_attr: str, data: bytes, opts: Any
) -> Any:
    runner = getattr(pipeline, async_attr, None)
    if runner is not None:
        return await runner(data, opts)
    return await run_in_threadpool(getattr(pipeline, sync_attr), data, opts)


async def _run_observing_client(
    request: Request, start: Callable[[], Awaitable[Any]]
) -> Any:
    """Run the pipeline, cancelling it if the client disconnects.

    Without this the server would keep paying for the upstream call after the
    user pressed Stop, because the only signal that anyone still wants the answer
    is the socket going away.

    A pipeline that implements `run_async` / `translate_crop_async` is awaited
    directly, so cancelling the task tears down the outbound LLM request. One
    that only has the synchronous entry point is pushed to a thread, where a
    cancel cannot kill it: the task still unwinds and the client is released,
    but the in-flight inference finishes. That difference is inherent to
    thread-bound CPU work and is not hidden.
    """
    job = asyncio.create_task(start())

    # A grace window before the disconnect signal is trusted. Some transports
    # report a fully consumed request body as "disconnected" the moment the
    # handler starts, which would otherwise cancel every request instantly. A
    # real user pressing Stop cannot do that in under one poll interval anyway.
    trust_disconnect_after = time.monotonic() + DISCONNECT_POLL_S
    try:
        while not job.done():
            if (
                time.monotonic() >= trust_disconnect_after
                and await request.is_disconnected()
            ):
                job.cancel()
                with suppress(asyncio.CancelledError):
                    await job
                raise ClientGone
            await asyncio.sleep(DISCONNECT_POLL_S)
        return await job
    except BaseException:
        job.cancel()
        raise


async def _observed(request: Request, start: Callable[[], Awaitable[Any]]) -> Any:
    """Map every failure mode of a translation request to its HTTP status."""
    try:
        return await _run_observing_client(request, start)
    except ClientGone as e:
        # Nothing can be delivered and nobody will read it. Raising 499 keeps
        # the outcome visible in the log rather than looking like a successful
        # translation that the client somehow ignored.
        raise HTTPException(status_code=499, detail="client disconnected") from e
    except ProviderNotConfiguredError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ImageTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e)) from e
    except UnsupportedImageError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except TranslationError as e:
        raise HTTPException(status_code=502, detail=str(e)[:300]) from e


async def _read_capped(upload: UploadFile, cap: int) -> bytes:
    """Read at most `cap` bytes; never trust Content-Length."""
    buf = bytearray()
    while chunk := await upload.read(READ_CHUNK):
        buf.extend(chunk)
        if len(buf) > cap:
            raise HTTPException(status_code=413, detail=f"image exceeds {cap} bytes")
    return bytes(buf)


def create_app(settings: Settings, pipeline=None) -> FastAPI:
    app = FastAPI(title="MangaTranslater local server")
    app.state.settings = settings
    app.state.pipeline = pipeline

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"chrome-extension://.*",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    async def local_caller(origin: str = Header(default="")) -> None:
        # Browsers always send Origin on a cross-site POST, so a page that is not
        # this extension is refused. Local CLI tools send none and stay allowed.
        if origin and not origin.startswith("chrome-extension://"):
            raise HTTPException(status_code=403, detail="forbidden origin")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.post("/translate", dependencies=[Depends(local_caller)])
    async def translate(
        image: Annotated[UploadFile, File()],
        options: Annotated[str, Form()] = "{}",
        request: Request = None,  # type: ignore[assignment]
    ) -> TranslateResponse:
        try:
            opts = TranslateOptions.model_validate_json(options)
        except ValidationError as e:
            raise HTTPException(status_code=422, detail="invalid options") from e
        data = await _read_capped(image, settings.max_image_bytes)
        if app.state.pipeline is None:
            raise HTTPException(status_code=503, detail="pipeline not configured")
        pipeline = app.state.pipeline
        return await _observed(
            request,
            lambda: _invoke(pipeline, "run_async", "run", data, opts),
        )

    @app.post("/translate-crop", dependencies=[Depends(local_caller)])
    async def translate_crop(
        image: Annotated[UploadFile, File()],
        options: Annotated[str, Form()] = "{}",
        request: Request = None,  # type: ignore[assignment]
    ) -> CropTranslateResponse:
        try:
            opts = CropTranslateOptions.model_validate_json(options)
        except ValidationError as e:
            raise HTTPException(status_code=422, detail="invalid options") from e
        data = await _read_capped(image, settings.max_image_bytes)
        if app.state.pipeline is None:
            raise HTTPException(status_code=503, detail="pipeline not configured")
        pipeline = app.state.pipeline
        return await _observed(
            request,
            lambda: _invoke(
                pipeline, "translate_crop_async", "translate_crop", data, opts
            ),
        )

    return app
