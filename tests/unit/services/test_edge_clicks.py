"""Edge click ingest: signature checks, dedupe, and origin-side re-checks."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.errors import AuthenticationError, NotFoundError
from app.services.edge_cache.clicks import (
    BatchTooLargeError,
    EdgeClickIngestor,
    sign,
    verify_signature,
)
from app.services.entitlements.resolver import ANONYMOUS, for_plan
from app.services.features.catalog import Plan
from tests.factories import make_url_cache

OWNER = "507f1f77bcf86cd799439022"
SECRETS = {"k1": "s3cret", "k0": "old-secret"}
BODY = b'{"clicks":[]}'


def _headers(secret="s3cret", key_id="k1", *, at=None, body=BODY):
    ts = str(int(time.time() if at is None else at))
    return {
        "key_id": key_id,
        "timestamp": ts,
        "signature": sign(secret, ts, body),
        "body": body,
    }


class TestVerifySignature:
    def test_good_signature_passes(self):
        verify_signature(SECRETS, **_headers())

    def test_rotation_accepts_either_key_id(self):
        verify_signature(SECRETS, **_headers("old-secret", "k0"))

    def test_wrong_secret_is_rejected(self):
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **_headers("not-it"))

    def test_unknown_key_id_is_rejected(self):
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **_headers(key_id="k9"))

    def test_tampered_body_is_rejected(self):
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **{**_headers(), "body": b'{"clicks":[1]}'})

    def test_stale_timestamp_is_rejected(self):
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **_headers(at=time.time() - 301))

    def test_far_future_timestamp_is_rejected(self):
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **_headers(at=time.time() + 61))

    def test_slightly_early_clock_is_tolerated(self):
        verify_signature(SECRETS, **_headers(at=time.time() + 30))

    @pytest.mark.parametrize("missing", ["key_id", "timestamp", "signature"])
    def test_missing_header_is_rejected(self, missing):
        args = {**_headers(), missing: None}
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **args)

    def test_non_numeric_timestamp_is_rejected(self):
        args = {**_headers(), "timestamp": "yesterday"}
        with pytest.raises(AuthenticationError):
            verify_signature(SECRETS, **args)


class FakeRedis:
    def __init__(self):
        self.keys: dict[str, str] = {}

    def pipeline(self, transaction=False):
        return FakePipeline(self)

    async def delete(self, *keys):
        for key in keys:
            self.keys.pop(key, None)


class FakePipeline:
    def __init__(self, redis):
        self._redis = redis
        self._ops = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def set(self, key, value, nx=False, ex=None):
        self._ops.append(key)

    async def execute(self):
        out = []
        for key in self._ops:
            if key in self._redis.keys:
                out.append(None)
            else:
                self._redis.keys[key] = "1"
                out.append(True)
        return out


def _click(**overrides):
    base = {
        "host": "spoo.me",
        "code": "abc1234",
        "ts": int(time.time() * 1000),
        "ray": "ray-1",
        "ip": "203.0.113.9",
        "ua": "Mozilla/5.0",
        "referer": "https://t.co/x",
        "country": "DE",
        "city": "Berlin",
        "resolved_country": None,
        "geo_matched": False,
    }
    base.update(overrides)
    return base


def _ingestor(*, url=None, plan=Plan.PRO, redis=None, resolve=None):
    urls = MagicMock()
    if resolve is None:
        found = url if url is not None else make_url_cache(owner_id=OWNER)
        resolve = AsyncMock(return_value=(found, "v2"))
    urls.resolve = resolve
    ents = MagicMock()
    ents.resolve_for = AsyncMock(return_value=for_plan(plan))
    sink = MagicMock()
    sink.emit_many = AsyncMock()
    return EdgeClickIngestor(urls, ents, sink, redis), sink, ents, urls


class TestIngest:
    async def test_pro_click_is_emitted_with_the_ray_as_click_id(self):
        ing, sink, _, _ = _ingestor(redis=FakeRedis())
        ts = int((time.time() - 60) * 1000)

        result = await ing.ingest([_click(ts=ts, ray="abc-LHR")])

        assert result.to_dict() == {"accepted": 1, "duplicate": 0, "skipped": 0}
        (event,) = sink.emit_many.await_args.args[0]
        assert event.click_id == "abc-LHR"
        assert event.enqueued_at.timestamp() == ts / 1000
        assert event.client_ip == "203.0.113.9"
        assert event.cf_city == "Berlin"
        assert event.redirect_ms == 0
        assert event.short_code == "abc1234"

    async def test_utm_params_ride_the_event_and_are_sanitised(self):
        ing, sink, _, _ = _ingestor(redis=FakeRedis())

        await ing.ingest(
            [_click(utm_source="news\x00letter", utm_medium="email", utm_campaign=None)]
        )

        (event,) = sink.emit_many.await_args.args[0]
        assert (event.utm_source, event.utm_medium, event.utm_campaign) == (
            "newsletter",
            "email",
            None,
        )

    async def test_same_ray_twice_is_a_duplicate(self):
        redis = FakeRedis()
        ing, sink, _, _ = _ingestor(redis=redis)

        first = await ing.ingest([_click()])
        second = await ing.ingest([_click()])

        assert first.accepted == 1
        assert second.to_dict() == {"accepted": 0, "duplicate": 1, "skipped": 0}
        assert sink.emit_many.await_count == 1

    async def test_repeat_inside_one_batch_is_a_duplicate(self):
        ing, sink, _, _ = _ingestor(redis=FakeRedis())

        result = await ing.ingest([_click(), _click()])

        assert (result.accepted, result.duplicate) == (1, 1)
        assert len(sink.emit_many.await_args.args[0]) == 1

    async def test_lapsed_owner_is_skipped_and_not_marked_seen(self):
        redis = FakeRedis()
        ing, sink, _, _ = _ingestor(plan=Plan.FREE, redis=redis)

        result = await ing.ingest([_click()])

        assert result.to_dict() == {"accepted": 0, "duplicate": 0, "skipped": 1}
        sink.emit_many.assert_not_awaited()
        assert redis.keys == {}

    async def test_unknown_link_is_skipped(self):
        ing, sink, _, _ = _ingestor(resolve=AsyncMock(side_effect=NotFoundError("x")))

        result = await ing.ingest([_click()])

        assert result.skipped == 1
        sink.emit_many.assert_not_awaited()

    async def test_ownerless_legacy_link_is_skipped(self):
        ing, _, ents, _ = _ingestor(url=make_url_cache(owner_id=None))

        result = await ing.ingest([_click()])

        assert result.skipped == 1
        ents.resolve_for.assert_not_awaited()

    async def test_entitlements_are_resolved_once_per_owner(self):
        ing, _, ents, urls = _ingestor(redis=FakeRedis())

        await ing.ingest([_click(ray="a"), _click(ray="b"), _click(ray="c")])

        assert ents.resolve_for.await_count == 1
        assert urls.resolve.await_count == 1

    async def test_degraded_entitlements_keep_the_click(self):
        ing, _, ents, _ = _ingestor(redis=FakeRedis())
        ents.resolve_for = AsyncMock(
            return_value=ANONYMOUS.model_copy(update={"degraded": True})
        )

        result = await ing.ingest([_click()])

        assert result.accepted == 1

    async def test_malformed_and_out_of_range_clicks_are_skipped(self):
        ing, _, _, _ = _ingestor(redis=FakeRedis())
        old = int((time.time() - 8 * 86_400) * 1000)

        result = await ing.ingest(
            [{"host": "spoo.me"}, _click(ip=""), _click(ts=old, ray="old")]
        )

        assert result.to_dict() == {"accepted": 0, "duplicate": 0, "skipped": 3}

    async def test_oversized_batch_is_refused(self):
        ing, _, _, _ = _ingestor()

        with pytest.raises(BatchTooLargeError):
            await ing.ingest([_click(ray=str(i)) for i in range(501)])

    async def test_redis_failure_propagates_so_the_worker_retries(self):
        redis = MagicMock()
        redis.pipeline = MagicMock(side_effect=ConnectionError("down"))
        ing, sink, _, _ = _ingestor(redis=redis)

        with pytest.raises(ConnectionError):
            await ing.ingest([_click()])
        sink.emit_many.assert_not_awaited()


class TestStreamSinkBatch:
    async def test_emit_many_is_one_pipelined_round_trip(self):
        from app.services.click.sinks.stream import RedisStreamSink
        from tests.factories import make_click_event

        pipe = MagicMock()
        pipe.execute = AsyncMock()
        pipe.__aenter__ = AsyncMock(return_value=pipe)
        pipe.__aexit__ = AsyncMock(return_value=False)
        redis = MagicMock()
        redis.pipeline = MagicMock(return_value=pipe)
        redis.xadd = AsyncMock()
        sink = RedisStreamSink(redis, "clicks", 1000, fallback=MagicMock())

        await sink.emit_many([make_click_event(), make_click_event()])

        assert pipe.xadd.call_count == 2
        pipe.execute.assert_awaited_once()
        redis.xadd.assert_not_awaited()

    async def test_pipeline_failure_falls_back_per_event(self):
        from app.services.click.sinks.stream import RedisStreamSink
        from tests.factories import make_click_event

        redis = MagicMock()
        redis.pipeline = MagicMock(side_effect=ConnectionError("down"))
        redis.xadd = AsyncMock(side_effect=ConnectionError("down"))
        fallback = MagicMock()
        fallback.emit = AsyncMock()
        sink = RedisStreamSink(redis, "clicks", 1000, fallback=fallback)

        await sink.emit_many([make_click_event(), make_click_event()])

        assert fallback.emit.await_count == 2

    async def test_partial_pipeline_error_only_retries_failed_entry(self):
        from app.services.click.sinks.stream import RedisStreamSink
        from tests.factories import make_click_event

        e1, e2 = make_click_event(short_code="ok"), make_click_event(short_code="bad")
        pipe = MagicMock()
        pipe.execute = AsyncMock(return_value=[b"1-0", RuntimeError("oom")])
        pipe.__aenter__ = AsyncMock(return_value=pipe)
        pipe.__aexit__ = AsyncMock(return_value=False)
        redis = MagicMock()
        redis.pipeline = MagicMock(return_value=pipe)
        redis.xadd = AsyncMock(side_effect=RuntimeError("oom"))
        fallback = MagicMock()
        fallback.emit = AsyncMock()
        sink = RedisStreamSink(redis, "clicks", 1000, fallback=fallback)

        await sink.emit_many([e1, e2])

        fallback.emit.assert_awaited_once_with(e2)


class TestEdgeClickHardening:
    async def test_sink_failure_releases_claimed_rays_so_retry_succeeds(self):
        from app.services.edge_cache.clicks import IngestResult

        redis = FakeRedis()
        ingestor, sink, _, _ = _ingestor(redis=redis)
        sink.emit_many = AsyncMock(side_effect=[RuntimeError("mongo down"), None])

        with pytest.raises(RuntimeError, match="mongo down"):
            await ingestor.ingest([_click(ray="ray-1"), _click(ray="ray-2")])

        retry = await ingestor.ingest([_click(ray="ray-1"), _click(ray="ray-2")])
        assert retry == IngestResult(accepted=2, duplicate=0, skipped=0)
        assert sink.emit_many.await_count == 2

    def test_non_ascii_signature_raises_auth_error_not_type_error(self):
        from app.errors import AuthenticationError
        from app.services.edge_cache.clicks import verify_signature

        with pytest.raises(AuthenticationError):
            verify_signature(
                {"k1": "secret"},
                key_id="k1",
                timestamp="1700000000",
                signature="ééé",
                body=b"{}",
                now=1700000000.0,
            )

    async def test_malformed_owner_id_returns_false(self):
        from app.services.edge_cache.tracking import owner_tracks_edge_clicks

        entitlements = MagicMock()
        entitlements.resolve_for = AsyncMock()
        assert (
            await owner_tracks_edge_clicks(
                entitlements, "not-an-object-id", if_degraded=True
            )
            is False
        )
        entitlements.resolve_for.assert_not_awaited()

    async def test_inline_sink_skips_validation_error_per_event(self):
        from app.errors import ValidationError
        from app.services.click.sinks.inline import InlineSink
        from tests.factories import make_click_event

        click_service = MagicMock()
        click_service.track_click = AsyncMock(
            side_effect=[ValidationError("empty ua"), None]
        )
        sink = InlineSink(click_service)

        await sink.emit_many(
            [
                make_click_event(short_code="a", user_agent=""),
                make_click_event(short_code="b", user_agent="Mozilla/5.0"),
            ]
        )

        assert click_service.track_click.await_count == 2
