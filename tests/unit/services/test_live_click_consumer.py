"""The `live` consumer group: copy a click to the owner's live stream, or do nothing."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId

from app.schemas.models.base import ANONYMOUS_OWNER_ID
from app.services.click.handlers import V2ClickHandler
from app.services.click.live import (
    LiveClickConsumer,
    presence_key,
    stream_key,
)
from app.services.click.protocol import ClickContext
from tests.factories import make_click_event, make_url_cache
from tests.unit.services.live_fakes import FakeRedis

OWNER = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
URL_ID = ObjectId("bbbbbbbbbbbbbbbbbbbbbbbb")
CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0"


def _geoip():
    geoip = AsyncMock()
    geoip.get_country.return_value = "Germany"
    geoip.get_city.return_value = None
    return geoip


def _event(**overrides):
    url = overrides.pop(
        "url",
        make_url_cache(alias="abc", _id=str(URL_ID), owner_id=str(OWNER), domain=""),
    )
    base = dict(url=url, user_agent=CHROME, referrer="https://www.t.co/x")
    base.update(overrides)
    return make_click_event(**base)


def _payload(**overrides):
    return _event(**overrides).model_dump(mode="json")


def _watching(redis: FakeRedis) -> FakeRedis:
    redis.keys[presence_key(str(OWNER))] = "1"
    return redis


class TestLiveClickConsumer:
    async def test_viewer_present_copies_the_row_to_the_owner_stream(self):
        redis = _watching(FakeRedis())
        event = _event()

        await LiveClickConsumer(redis, _geoip()).consume(event.model_dump(mode="json"))

        ((_, fields),) = redis.streams[stream_key(str(OWNER))]
        row = json.loads(fields["row"])
        assert row["click_id"] == event.click_id
        assert row["short_code"] == "abc"
        assert row["url_id"] == str(URL_ID)
        assert (row["country"], row["city"]) == ("Germany", "Berlin")
        assert (row["browser"], row["os"], row["device"]) == (
            "Chrome",
            "Windows",
            "desktop",
        )
        assert row["referrer"] == "t.co"
        assert redis.maxlens[stream_key(str(OWNER))] == 500
        assert redis.expiries[stream_key(str(OWNER))] > 0

    async def test_row_never_carries_the_ip(self):
        redis = _watching(FakeRedis())
        await LiveClickConsumer(redis, _geoip()).consume(_payload(client_ip="9.8.7.6"))

        ((_, fields),) = redis.streams[stream_key(str(OWNER))]
        assert "9.8.7.6" not in fields["row"]
        assert "ip_address" not in fields["row"]

    async def test_no_viewer_writes_nothing(self):
        redis = FakeRedis()
        await LiveClickConsumer(redis, _geoip()).consume(_payload())
        assert redis.streams == {}

    async def test_other_owners_viewer_does_not_count(self):
        redis = FakeRedis()
        redis.keys[presence_key("someone-else")] = "1"
        await LiveClickConsumer(redis, _geoip()).consume(_payload())
        assert redis.streams == {}

    @pytest.mark.parametrize("owner", [None, str(ANONYMOUS_OWNER_ID)])
    async def test_unowned_links_are_skipped_without_a_redis_call(self, owner):
        redis = _watching(FakeRedis())
        url = make_url_cache(alias="abc", owner_id=owner)
        await LiveClickConsumer(redis, _geoip()).consume(_payload(url=url))
        assert redis.streams == {}
        assert redis.exists_calls == 0

    async def test_presence_is_cached_between_events(self):
        redis = _watching(FakeRedis())
        consumer = LiveClickConsumer(redis, _geoip())
        for _ in range(5):
            await consumer.consume(_payload())
        assert redis.exists_calls == 1
        assert len(redis.streams[stream_key(str(OWNER))]) == 5

    async def test_blocked_bot_is_not_shown_because_it_is_not_stored(self):
        redis = _watching(FakeRedis())
        url = make_url_cache(
            alias="abc", _id=str(URL_ID), owner_id=str(OWNER), block_bots=True
        )
        await LiveClickConsumer(redis, _geoip()).consume(
            _payload(
                url=url, user_agent="Googlebot/2.1 (+http://www.google.com/bot.html)"
            )
        )
        assert redis.streams == {}

    async def test_invalid_user_agent_is_skipped(self):
        redis = _watching(FakeRedis())
        await LiveClickConsumer(redis, _geoip()).consume(_payload(user_agent=""))
        assert redis.streams == {}

    async def test_a_stale_event_is_not_replayed_to_a_new_viewer(self):
        redis = _watching(FakeRedis())
        old = datetime.now(timezone.utc) - timedelta(minutes=10)
        await LiveClickConsumer(redis, _geoip()).consume(_payload(enqueued_at=old))
        assert redis.streams == {}

    async def test_malformed_payload_is_dropped(self):
        redis = _watching(FakeRedis())
        await LiveClickConsumer(redis, _geoip()).consume("not a dict")
        assert redis.streams == {}

    async def test_no_redis_configured_is_a_no_op(self):
        await LiveClickConsumer(None, _geoip()).consume(_payload())

    async def test_never_raises_when_redis_is_down(self):
        redis = _watching(FakeRedis())
        redis.fail = True
        await LiveClickConsumer(redis, _geoip()).consume(_payload())

    async def test_never_raises_when_geoip_blows_up(self):
        redis = _watching(FakeRedis())
        geoip = _geoip()
        geoip.get_country.side_effect = RuntimeError("mmdb corrupt")
        await LiveClickConsumer(redis, geoip).consume(_payload())
        assert redis.streams == {}


class TestParityWithTheStatsHandler:
    async def test_live_row_matches_the_stored_click(self):
        """The two code paths read one derivation, so they cannot drift."""
        geoip = _geoip()
        event = _event(
            utm_source="news",
            utm_medium="email",
            utm_campaign="q4",
            variant_index=1,
            destination="https://example.com/b",
        )

        click_repo = AsyncMock()
        handler = V2ClickHandler(click_repo, AsyncMock(), geoip, AsyncMock())
        await handler.handle(
            ClickContext(
                url_data=event.url,
                short_code=event.short_code,
                client_ip=event.client_ip,
                redirect_ms=event.redirect_ms,
                user_agent=event.user_agent,
                referrer=event.referrer,
                is_emoji=event.is_emoji,
                cf_city=event.cf_city,
                utm_source=event.utm_source,
                utm_medium=event.utm_medium,
                utm_campaign=event.utm_campaign,
                variant_index=event.variant_index,
                clicked_at=event.enqueued_at,
                click_id=event.click_id,
                destination=event.destination,
            )
        )
        stored = click_repo.insert.await_args.args[0]

        redis = _watching(FakeRedis())
        await LiveClickConsumer(redis, geoip).consume(event.model_dump(mode="json"))
        ((_, fields),) = redis.streams[stream_key(str(OWNER))]
        live = json.loads(fields["row"])

        assert live["click_id"] == stored["click_id"]
        assert live["short_code"] == stored["meta"]["short_code"]
        assert live["url_id"] == str(stored["meta"]["url_id"])
        assert live["domain"] == stored["meta"].get("domain")
        for field in (
            "country",
            "city",
            "browser",
            "os",
            "device",
            "referrer",
            "bot_name",
            "utm_source",
            "utm_medium",
            "utm_campaign",
            "variant_index",
            "redirect_ms",
            "destination",
        ):
            assert live[field] == stored.get(field), field
        assert datetime.fromisoformat(live["clicked_at"]) == stored["clicked_at"]


class TestLiveFanoutClickSink:
    async def test_emits_inner_then_publishes_when_viewer_present(self):
        from app.services.click.live import ROW_FIELD, LiveFanoutClickSink

        redis = _watching(FakeRedis())
        event = _event()
        inner = AsyncMock()
        sink = LiveFanoutClickSink(inner, LiveClickConsumer(redis, _geoip()))

        await sink.emit(event)

        inner.emit.assert_awaited_once_with(event)
        entries = redis.streams.get(stream_key(str(OWNER)), [])
        assert len(entries) == 1
        row = json.loads(entries[0][1][ROW_FIELD])
        assert row["click_id"] == event.click_id

    async def test_emit_many_fans_out_each_event(self):
        from app.services.click.live import LiveFanoutClickSink

        redis = _watching(FakeRedis())
        events = [_event(), _event()]
        inner = AsyncMock()
        sink = LiveFanoutClickSink(inner, LiveClickConsumer(redis, _geoip()))

        await sink.emit_many(events)

        inner.emit_many.assert_awaited_once_with(events)
        assert len(redis.streams.get(stream_key(str(OWNER)), [])) == 2

    async def test_never_raises_on_redis_failure(self):
        from app.services.click.live import LiveFanoutClickSink

        redis = AsyncMock()
        redis.exists.side_effect = RuntimeError("redis down")
        inner = AsyncMock()
        sink = LiveFanoutClickSink(inner, LiveClickConsumer(redis, _geoip()))

        await sink.emit(_event())
        inner.emit.assert_awaited_once()
