"""Multi-provider / API-key rotation with per-endpoint cooldowns.

A failing endpoint (rate limited, bad key, transient 5xx) is parked for a
cooldown window instead of being retried on every page. Keys never appear in
registry keys, logs, cache keys, or error text: endpoint state is keyed by an
opaque HMAC of the endpoint identity under a per-process random secret.
"""

import asyncio
import hashlib
import hmac
import inspect
import logging
import math
import re
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Literal

from .translator import TranslationError

RotationStrategy = Literal["failover", "round_robin"]

DEFAULT_RATE_LIMIT_COOLDOWN_S = 60.0
MIN_COOLDOWN_S = 5.0
MAX_COOLDOWN_S = 600.0
TRANSIENT_COOLDOWN_S = 15.0
AUTH_COOLDOWN_S = 300.0

_RATE_LIMIT = 429
_AUTH_STATUSES = frozenset({401, 403})
_HTTP_CODE = re.compile(r"HTTP (\d{3})")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EndpointSpec:
    kind: Literal["openai", "google"] = "openai"
    base_url: str = ""
    # repr=False keeps the key out of logs and tracebacks that format the spec.
    api_key: str = field(default="", repr=False)
    model: str = ""
    vision: bool = True
    label: str = ""

    @property
    def display_name(self) -> str:
        if self.label:
            return self.label
        return f"{self.kind}:{self.model or 'default'}"


def parse_retry_after(header: str | None, now: float | None = None) -> float | None:
    if not isinstance(header, str):
        return None
    text = header.strip()
    if not text:
        return None
    base = time.time() if now is None else now
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = when.timestamp() - base
    if not math.isfinite(seconds):
        return None
    return min(MAX_COOLDOWN_S, max(MIN_COOLDOWN_S, seconds))


class EndpointRegistry:
    """Thread-safe cooldown and rotation state, keyed by opaque fingerprints."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secret = secrets.token_bytes(32)
        self._cooldown_until: dict[str, float] = {}
        self._cursors: dict[tuple[str, ...], int] = {}

    def key_for(self, spec: EndpointSpec) -> str:
        # Label and vision are part of the identity: two pool slots with
        # different labels are distinct endpoints even when they share a URL.
        payload = "\x00".join(
            [
                spec.kind,
                spec.base_url.strip().rstrip("/"),
                spec.model.strip(),
                spec.api_key,
                "1" if spec.vision else "0",
                spec.label,
            ]
        ).encode()
        return hmac.new(self._secret, payload, hashlib.sha256).hexdigest()

    def _until(self, spec: EndpointSpec) -> float:
        return self._cooldown_until.get(self.key_for(spec), 0.0)

    def cooldown_remaining(self, spec: EndpointSpec, now: float | None = None) -> float:
        now = time.time() if now is None else now
        with self._lock:
            return max(0.0, self._until(spec) - now)

    def is_cooling_down(self, spec: EndpointSpec, now: float | None = None) -> bool:
        return self.cooldown_remaining(spec, now) > 0.0

    def record_failure(
        self,
        spec: EndpointSpec,
        status_code: int | None = None,
        retry_after: str | None = None,
        now: float | None = None,
    ) -> float:
        now = time.time() if now is None else now
        if status_code == _RATE_LIMIT:
            parsed = parse_retry_after(retry_after, now)
            duration = parsed if parsed is not None else DEFAULT_RATE_LIMIT_COOLDOWN_S
        elif status_code in _AUTH_STATUSES:
            duration = AUTH_COOLDOWN_S
        else:
            duration = TRANSIENT_COOLDOWN_S
        key = self.key_for(spec)
        with self._lock:
            self._cooldown_until[key] = now + duration
        return duration

    def record_success(self, spec: EndpointSpec) -> None:
        key = self.key_for(spec)
        with self._lock:
            self._cooldown_until.pop(key, None)

    def order_endpoints(
        self,
        specs: Sequence[EndpointSpec],
        strategy: RotationStrategy = "failover",
        now: float | None = None,
    ) -> list[EndpointSpec]:
        now = time.time() if now is None else now
        if not specs:
            return []
        with self._lock:
            healthy = [s for s in specs if self._until(s) <= now]
            cooling = [s for s in specs if self._until(s) > now]
            if strategy == "round_robin" and len(healthy) > 1:
                group = tuple(self.key_for(s) for s in specs)
                cursor = self._cursors.get(group, 0)
                self._cursors[group] = (cursor + 1) % len(healthy)
                shift = cursor % len(healthy)
                healthy = healthy[shift:] + healthy[:shift]
            cooling.sort(key=lambda s: self._until(s))
        return healthy + cooling

    def clear(self) -> None:
        with self._lock:
            self._cooldown_until.clear()
            self._cursors.clear()


DEFAULT_REGISTRY = EndpointRegistry()


def _status_from_error(exc: TranslationError) -> int | None:
    raw = getattr(exc, "status_code", None)
    if raw is None:
        # A test/legacy subclass may declare status_code on the class, which
        # TranslationError.__init__ shadows with an instance attribute of None.
        raw = getattr(type(exc), "status_code", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    match = _HTTP_CODE.search(str(exc))
    return int(match.group(1)) if match else None


def _retry_after_from_error(exc: TranslationError) -> str | None:
    raw = getattr(exc, "retry_after", None)
    if raw is None:
        raw = getattr(type(exc), "retry_after", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _scrub_secret(text: str, secrets_to_hide: Sequence[str]) -> str:
    # Replace longer keys first so a shorter key that is a prefix of a longer
    # one cannot leave the remainder of the longer credential behind.
    for secret in sorted({k for k in secrets_to_hide if k}, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


def _accepted_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    if not kwargs:
        return {}
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return dict(kwargs)
    names = {
        p.name
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in kwargs.items() if k in names}


class PooledTranslator:
    """Tries endpoints in registry order until one returns a translation."""

    def __init__(
        self,
        specs: Sequence[EndpointSpec],
        factory: Callable[[EndpointSpec], Any],
        strategy: RotationStrategy = "failover",
        registry: EndpointRegistry | None = None,
    ) -> None:
        if not specs:
            raise ValueError("PooledTranslator needs at least one endpoint")
        self._specs = list(specs)
        self._factory = factory
        self._strategy: RotationStrategy = strategy
        self._registry = registry if registry is not None else DEFAULT_REGISTRY
        self._secrets = tuple(spec.api_key for spec in self._specs if spec.api_key)

    def _ordered(self) -> list[EndpointSpec]:
        return self._registry.order_endpoints(self._specs, self._strategy)

    def _record_error(
        self, spec: EndpointSpec, exc: TranslationError, failures: list[str]
    ) -> None:
        status = _status_from_error(exc)
        self._registry.record_failure(
            spec,
            status_code=status,
            retry_after=_retry_after_from_error(exc),
        )
        scrubbed = _scrub_secret(str(exc), self._secrets)
        # Bound each component so one verbose provider cannot bury the rest.
        failures.append(f"{spec.display_name}: {scrubbed[:120]}")
        logger.warning(
            "endpoint %s failed (status=%s); trying next", spec.display_name, status
        )

    def _all_failed(self, failures: list[str]) -> TranslationError:
        joined = _scrub_secret("; ".join(failures), self._secrets)
        return TranslationError("all translation endpoints failed: " + joined[:500])

    async def _close(self, translator: Any, spec: EndpointSpec) -> None:
        aclose = getattr(translator, "aclose", None)
        try:
            if callable(aclose):
                await aclose()
                return
            close = getattr(translator, "close", None)
            if callable(close):
                close()
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask outcome
            # Log only the type name: a close error can echo a credential.
            logger.warning(
                "failed to close translator for %s (%s)",
                spec.display_name,
                type(exc).__name__,
            )

    def _close_sync(self, translator: Any, spec: EndpointSpec) -> None:
        try:
            asyncio.get_running_loop()
            loop_running = True
        except RuntimeError:
            loop_running = False
        close = getattr(translator, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask outcome
                logger.warning(
                    "failed to close translator for %s (%s)",
                    spec.display_name,
                    type(exc).__name__,
                )
            return
        aclose = getattr(translator, "aclose", None)
        if not callable(aclose):
            return
        if loop_running:
            # asyncio.run refuses a running loop; a short-lived worker thread
            # still releases owned clients without re-entering this loop.
            worker = threading.Thread(
                target=asyncio.run, args=(self._close(translator, spec),)
            )
            worker.start()
            worker.join()
            return
        asyncio.run(self._close(translator, spec))

    def translate_full(
        self,
        page: Any,
        items: Sequence[tuple[int, Any, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
        **kwargs: Any,
    ) -> Any:
        failures: list[str] = []
        for spec in self._ordered():
            try:
                translator = self._factory(spec)
            except TranslationError as exc:
                self._record_error(spec, exc, failures)
                continue
            try:
                extra = _accepted_kwargs(translator.translate_full, kwargs)
                result = translator.translate_full(
                    page, items, src, tgt, prev_context, warnings, glossary, **extra
                )
            except TranslationError as exc:
                self._record_error(spec, exc, failures)
                continue
            finally:
                # Each attempt owns its clients; release them on both paths.
                self._close_sync(translator, spec)
            self._registry.record_success(spec)
            return result
        raise self._all_failed(failures)

    async def translate_async_full(
        self,
        page: Any,
        items: Sequence[tuple[int, Any, str]],
        src: str,
        tgt: str,
        prev_context: Sequence[str],
        warnings: list[str] | None = None,
        glossary: Sequence[dict[str, str]] = (),
        **kwargs: Any,
    ) -> Any:
        failures: list[str] = []
        for spec in self._ordered():
            try:
                translator = self._factory(spec)
            except TranslationError as exc:
                self._record_error(spec, exc, failures)
                continue
            try:
                full_async = getattr(translator, "translate_async_full", None)
                if callable(full_async):
                    extra = _accepted_kwargs(full_async, kwargs)
                    result = await full_async(
                        page, items, src, tgt, prev_context, warnings, glossary, **extra
                    )
                else:
                    # Providers like GoogleTranslator only implement the sync
                    # entry point; push it off the loop so a cancel still works.
                    full_sync = translator.translate_full
                    extra = _accepted_kwargs(full_sync, kwargs)
                    result = await asyncio.to_thread(
                        full_sync,
                        page,
                        items,
                        src,
                        tgt,
                        prev_context,
                        warnings,
                        glossary,
                        **extra,
                    )
            except TranslationError as exc:
                self._record_error(spec, exc, failures)
                continue
            finally:
                # CancelledError is a BaseException and skips the except
                # clauses above, so a user cancel stops the loop immediately;
                # the finally still releases the in-flight translator.
                await self._close(translator, spec)
            self._registry.record_success(spec)
            return result
        raise self._all_failed(failures)

    async def aclose(self) -> None:
        """No-op: each attempt closes its own translator before returning."""
