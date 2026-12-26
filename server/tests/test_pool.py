import asyncio
import time
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from typing import Literal

import pytest
from PIL import Image

from mt.pool import (
    AUTH_COOLDOWN_S,
    DEFAULT_RATE_LIMIT_COOLDOWN_S,
    MAX_COOLDOWN_S,
    MIN_COOLDOWN_S,
    TRANSIENT_COOLDOWN_S,
    EndpointRegistry,
    EndpointSpec,
    PooledTranslator,
    parse_retry_after,
)
from mt.schemas import Box
from mt.translator import TranslationError, TranslationResult

FAKE_KEY = "fake-key-for-tests-1234"


def spec(
    *,
    kind: Literal["openai", "google"] = "openai",
    base_url: str = "https://api.example.com",
    api_key: str = FAKE_KEY,
    model: str = "gpt-x",
    vision: bool = True,
    label: str = "",
) -> EndpointSpec:
    return EndpointSpec(
        kind=kind,
        base_url=base_url,
        api_key=api_key,
        model=model,
        vision=vision,
        label=label,
    )


def page():
    return Image.new("RGB", (100, 100), (255, 255, 255))


ITEMS = [(1, Box(x=1, y=1, w=20, h=20), "hello")]


def test_constants():
    assert DEFAULT_RATE_LIMIT_COOLDOWN_S == 60.0
    assert MIN_COOLDOWN_S == 5.0
    assert MAX_COOLDOWN_S == 600.0
    assert TRANSIENT_COOLDOWN_S == 15.0
    assert AUTH_COOLDOWN_S == 300.0


class TestSpec:
    def test_display_name_prefers_label(self):
        assert spec(label="main").display_name == "main"
        assert spec().display_name == "openai:gpt-x"
        assert spec(kind="google", model="").display_name == "google:default"

    def test_api_key_not_in_repr(self):
        assert FAKE_KEY not in repr(spec())
        assert FAKE_KEY not in str(spec())
        assert FAKE_KEY not in spec().display_name

    def test_frozen(self):
        s = spec()
        with pytest.raises(FrozenInstanceError):
            s.model = "other"


class TestParseRetryAfter:
    def test_numeric_seconds(self):
        assert parse_retry_after("45") == 45.0
        assert parse_retry_after("12.5") == 12.5

    def test_clamped(self):
        assert parse_retry_after("1") == MIN_COOLDOWN_S
        assert parse_retry_after("9999") == MAX_COOLDOWN_S

    def test_http_date(self):
        now = time.time()
        future = datetime.fromtimestamp(now + 120, tz=UTC)
        header = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        out = parse_retry_after(header, now=now)
        assert out is not None
        assert 115 <= out <= 125

    def test_past_http_date_clamps_to_min(self):
        header = "Wed, 21 Oct 2015 07:28:00 GMT"
        assert parse_retry_after(header, now=time.time()) == MIN_COOLDOWN_S

    def test_unparseable_and_empty(self):
        assert parse_retry_after(None) is None
        assert parse_retry_after("") is None
        assert parse_retry_after("banana") is None
        assert parse_retry_after("-5") == MIN_COOLDOWN_S


class TestRegistry:
    def test_keys_are_opaque_and_stable(self):
        reg = EndpointRegistry()
        key = reg.key_for(spec())
        assert FAKE_KEY not in key
        assert FAKE_KEY not in repr(key)
        assert key == reg.key_for(spec())
        assert key != reg.key_for(spec(api_key="other"))
        assert key != reg.key_for(spec(model="gpt-y"))
        assert key != reg.key_for(spec(base_url="https://b.example.com"))
        assert key != reg.key_for(spec(kind="google"))

    def test_failure_cooldowns_and_success(self):
        reg = EndpointRegistry()
        s = spec()
        now = 1000.0
        assert not reg.is_cooling_down(s, now)
        assert reg.cooldown_remaining(s, now) == 0.0
        assert reg.record_failure(s, status_code=429, now=now) == 60.0
        assert reg.is_cooling_down(s, now + 1)
        assert reg.cooldown_remaining(s, now + 30) == 30.0
        assert not reg.is_cooling_down(s, now + 100)
        assert reg.cooldown_remaining(s, now + 100) == 0.0
        reg.record_success(s)
        assert not reg.is_cooling_down(s, now)

    @pytest.mark.parametrize(
        "status,expected",
        [
            (429, DEFAULT_RATE_LIMIT_COOLDOWN_S),
            (401, AUTH_COOLDOWN_S),
            (403, AUTH_COOLDOWN_S),
            (408, TRANSIENT_COOLDOWN_S),
            (500, TRANSIENT_COOLDOWN_S),
            (502, TRANSIENT_COOLDOWN_S),
            (503, TRANSIENT_COOLDOWN_S),
            (504, TRANSIENT_COOLDOWN_S),
            (400, TRANSIENT_COOLDOWN_S),
            (None, TRANSIENT_COOLDOWN_S),
        ],
    )
    def test_status_cooldowns(self, status, expected):
        reg = EndpointRegistry()
        assert reg.record_failure(spec(), status_code=status) == expected

    def test_429_honours_retry_after(self):
        reg = EndpointRegistry()
        now = 500.0
        assert reg.record_failure(spec(), 429, retry_after="90", now=now) == 90.0
        reg.record_failure(spec(), 503, retry_after="90", now=now)
        assert reg.cooldown_remaining(spec(), now) == TRANSIENT_COOLDOWN_S

    def test_order_failover_preserves_declared_order(self):
        reg = EndpointRegistry()
        a, b, c = spec(label="a"), spec(label="b"), spec(label="c")
        assert reg.order_endpoints([a, b, c], "failover") == [a, b, c]
        reg.record_failure(b)
        assert reg.order_endpoints([a, b, c], "failover") == [a, c, b]

    def test_order_round_robin_rotates(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b"), spec(label="c")]
        first = reg.order_endpoints(specs, "round_robin")
        second = reg.order_endpoints(specs, "round_robin")
        third = reg.order_endpoints(specs, "round_robin")
        fourth = reg.order_endpoints(specs, "round_robin")
        assert [s.label for s in first] == ["a", "b", "c"]
        assert [s.label for s in second] == ["b", "c", "a"]
        assert [s.label for s in third] == ["c", "a", "b"]
        assert [s.label for s in fourth] == ["a", "b", "c"]

    def test_round_robin_keeps_cooling_at_tail(self):
        reg = EndpointRegistry()
        a, b, c = spec(label="a"), spec(label="b"), spec(label="c")
        reg.record_failure(a)
        ordered = reg.order_endpoints([a, b, c], "round_robin")
        assert ordered[-1] == a
        assert {s.label for s in ordered[:2]} == {"b", "c"}

    def test_all_cooling_keeps_soonest_available_first(self):
        reg = EndpointRegistry()
        now = 1000.0
        a, b, c = spec(label="a"), spec(label="b"), spec(label="c")
        reg.record_failure(a, status_code=429, now=now)  # 60s
        reg.record_failure(b, status_code=503, now=now)  # 15s
        reg.record_failure(c, status_code=401, now=now)  # 300s
        ordered = reg.order_endpoints([a, b, c], "failover", now=now + 1)
        assert ordered == [b, a, c]

    def test_clear(self):
        reg = EndpointRegistry()
        reg.record_failure(spec())
        reg.clear()
        assert not reg.is_cooling_down(spec())

    def test_thread_safety_smoke(self):
        import threading

        reg = EndpointRegistry()
        errors = []

        def worker():
            try:
                for _ in range(50):
                    reg.record_failure(spec())
                    reg.order_endpoints([spec(), spec(label="b")], "round_robin")
                    reg.record_success(spec())
            except Exception as exc:  # noqa: BLE001 - report worker failures
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []


class FakeTranslator:
    def __init__(self, outcome, label=""):
        self.outcome = outcome
        self.label = label
        self.closed = 0

    def translate_full(self, page_, items, src, tgt, prev, warnings=None, glossary=()):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def translate_async_full(
        self, page_, items, src, tgt, prev, warnings=None, glossary=()
    ):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def aclose(self):
        self.closed += 1


RESULT = TranslationResult(translations={1: "Chào"}, glossary=[])


class TestPooledTranslator:
    def test_empty_specs_rejected(self):
        with pytest.raises(ValueError):
            PooledTranslator([], lambda s: FakeTranslator(RESULT))

    def test_success_first_endpoint_and_close(self):
        reg = EndpointRegistry()
        made = []

        def factory(s):
            t = FakeTranslator(RESULT)
            made.append(t)
            return t

        pooled = PooledTranslator([spec()], factory, registry=reg)
        out = pooled.translate_full(page(), ITEMS, "en", "vi", [])
        assert out is RESULT
        assert made[0].closed == 1

    def test_failover_on_translation_error(self):
        reg = EndpointRegistry()
        made = []

        def factory(s):
            t = FakeTranslator(
                TranslationError("LLM HTTP 503: down") if s.label == "a" else RESULT
            )
            made.append(t)
            return t

        specs = [spec(label="a"), spec(label="b")]
        pooled = PooledTranslator(specs, factory, registry=reg)
        out = pooled.translate_full(page(), ITEMS, "en", "vi", [])
        assert out is RESULT
        assert reg.is_cooling_down(specs[0])
        assert not reg.is_cooling_down(specs[1])
        assert all(t.closed == 1 for t in made)

    def test_extracts_status_code_and_retry_after_from_exception(self):
        class Err(TranslationError):
            status_code = 429
            retry_after = "77"

        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]

        def factory(s):
            return FakeTranslator(Err("rate limited") if s.label == "a" else RESULT)

        pooled = PooledTranslator(specs, factory, registry=reg)
        pooled.translate_full(page(), ITEMS, "en", "vi", [])
        assert reg.cooldown_remaining(specs[0]) == pytest.approx(77.0, abs=1)

    def test_regex_http_status_fallback(self):
        reg = EndpointRegistry()
        specs = [spec(label="a")]

        def factory(s):
            return FakeTranslator(TranslationError("LLM HTTP 401: bad key"))

        pooled = PooledTranslator(specs, factory, registry=reg)
        with pytest.raises(TranslationError):
            pooled.translate_full(page(), ITEMS, "en", "vi", [])
        assert reg.cooldown_remaining(specs[0]) == pytest.approx(AUTH_COOLDOWN_S, abs=1)

    def test_all_fail_raises_summary_without_key(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]

        def factory(s):
            return FakeTranslator(TranslationError(f"boom {FAKE_KEY}"))

        pooled = PooledTranslator(specs, factory, registry=reg)
        with pytest.raises(TranslationError) as excinfo:
            pooled.translate_full(page(), ITEMS, "en", "vi", [])
        msg = str(excinfo.value)
        assert FAKE_KEY not in msg
        assert "a" in msg and "b" in msg

    def test_factory_exception_closes_nothing_and_fails_over(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]

        def factory(s):
            if s.label == "a":
                raise TranslationError("LLM HTTP 502")
            return FakeTranslator(RESULT)

        pooled = PooledTranslator(specs, factory, registry=reg)
        assert pooled.translate_full(page(), ITEMS, "en", "vi", []) is RESULT

    def test_close_failure_is_logged_not_masked(self, caplog):
        class BadClose(FakeTranslator):
            async def aclose(self):
                raise RuntimeError("close broke")

        reg = EndpointRegistry()
        specs = [spec(label="a")]
        pooled = PooledTranslator(specs, lambda s: BadClose(RESULT), registry=reg)
        with caplog.at_level("WARNING"):
            out = pooled.translate_full(page(), ITEMS, "en", "vi", [])
        assert out is RESULT
        assert any("close" in r.message.lower() for r in caplog.records)

    def test_async_success(self):
        reg = EndpointRegistry()
        specs = [spec(label="a")]
        made = []

        def factory(s):
            t = FakeTranslator(RESULT)
            made.append(t)
            return t

        pooled = PooledTranslator(specs, factory, registry=reg)
        out = asyncio.run(pooled.translate_async_full(page(), ITEMS, "en", "vi", []))
        assert out is RESULT
        assert made[0].closed == 1

    def test_async_failover(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]

        def factory(s):
            return FakeTranslator(
                TranslationError("LLM HTTP 500") if s.label == "a" else RESULT
            )

        pooled = PooledTranslator(specs, factory, registry=reg)
        out = asyncio.run(pooled.translate_async_full(page(), ITEMS, "en", "vi", []))
        assert out is RESULT
        assert reg.is_cooling_down(specs[0])

    def test_cancelled_error_propagates_immediately(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]
        calls = []

        def factory(s):
            calls.append(s.label)
            return FakeTranslator(asyncio.CancelledError())

        pooled = PooledTranslator(specs, factory, registry=reg)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(pooled.translate_async_full(page(), ITEMS, "en", "vi", []))
        assert calls == ["a"]
        assert not reg.is_cooling_down(specs[0])

    def test_sync_cancelled_error_not_swallowed(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]

        def factory(s):
            return FakeTranslator(asyncio.CancelledError())

        pooled = PooledTranslator(specs, factory, registry=reg)
        with pytest.raises(asyncio.CancelledError):
            pooled.translate_full(page(), ITEMS, "en", "vi", [])

    def test_aclose_idempotent(self):
        pooled = PooledTranslator([spec()], lambda s: FakeTranslator(RESULT))
        asyncio.run(pooled.aclose())
        asyncio.run(pooled.aclose())

    def test_round_robin_strategy_used(self):
        reg = EndpointRegistry()
        specs = [spec(label="a"), spec(label="b")]
        seen = []

        def factory(s):
            seen.append(s.label)
            return FakeTranslator(RESULT)

        pooled = PooledTranslator(specs, factory, strategy="round_robin", registry=reg)
        pooled.translate_full(page(), ITEMS, "en", "vi", [])
        pooled.translate_full(page(), ITEMS, "en", "vi", [])
        assert seen == ["a", "b"]

    def test_async_failover_to_sync_only_endpoint(self):
        # GoogleTranslator only exposes translate_full; the async pool path
        # must still await it in a worker thread instead of failing over early.
        reg = EndpointRegistry()
        specs = [spec(label="llm"), spec(label="google", kind="google", model="")]
        closed = []

        class AsyncLlm:
            async def translate_async_full(
                self, page_, items, src, tgt, prev, warnings=None, glossary=()
            ):
                raise TranslationError("LLM HTTP 503")

            async def aclose(self):
                closed.append("llm")

        class SyncOnlyGoogle:
            def translate_full(
                self, page_, items, src, tgt, prev, warnings=None, glossary=()
            ):
                return RESULT

            async def aclose(self):
                closed.append("google")

        def factory(s):
            return AsyncLlm() if s.label == "llm" else SyncOnlyGoogle()

        pooled = PooledTranslator(specs, factory, registry=reg)
        out = asyncio.run(pooled.translate_async_full(page(), ITEMS, "en", "vi", []))
        assert out is RESULT
        assert reg.is_cooling_down(specs[0])
        assert not reg.is_cooling_down(specs[1])
        assert closed == ["llm", "google"]
