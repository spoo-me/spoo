"""The SSE side of the live feed: framing, resume, filtering, presence, the cap."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from app.errors import RateLimitError
from app.schemas.dto.requests.clicks import ClickFilters
from app.services.click import live_stream
from app.services.click.live import presence_key, stream_key
from app.services.click.live_stream import (
    LiveClickStream,
    format_event,
    slots_key,
    valid_last_event_id,
)
from tests.unit.services.live_fakes import FakeRedis

real_time = time.time
real_mono = time.monotonic
OWNER = "aaaaaaaaaaaaaaaaaaaaaaaa"
LINK_A = "bbbbbbbbbbbbbbbbbbbbbbb1"
LINK_B = "bbbbbbbbbbbbbbbbbbbbbbb2"


def _row(click_id: str, url_id: str = LINK_A) -> str:
    return json.dumps({"click_id": click_id, "url_id": url_id})


def _push(redis: FakeRedis, click_id: str, url_id: str = LINK_A) -> str:
    return redis.add_entry(stream_key(OWNER), {"row": _row(click_id, url_id)})


async def _frames(session, count: int, **kw) -> list[str]:
    agen = session.events(**kw)
    out = []
    try:
        for _ in range(count):
            out.append(await agen.__anext__())
    finally:
        await agen.aclose()
    return out


def test_event_framing():
    assert (
        format_event("17-0", '{"a":1}') == 'id: 17-0\nevent: click\ndata: {"a":1}\n\n'
    )


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("1700000000000-0", True),
        ("5-12", True),
        ("$", False),
        ("abc", False),
        ("", False),
        (None, False),
    ],
)
def test_last_event_id_must_be_a_stream_id(value, ok):
    assert (valid_last_event_id(value) is not None) is ok


class TestOpen:
    async def test_marks_the_owner_present_with_a_30s_ttl(self):
        redis = FakeRedis()

        await LiveClickStream(redis).open(OWNER, None)

        assert presence_key(OWNER) in redis.keys
        assert redis.expiries[presence_key(OWNER)] == 30

    async def test_without_last_event_id_starts_at_redis_time_not_dollar(self):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, None)

        assert session._last_id.endswith("-0")
        assert session._last_id != "$"

    async def test_sixth_stream_is_refused_and_leaves_no_slot_behind(self):
        redis = FakeRedis()
        stream = LiveClickStream(redis, max_streams=5)
        for _ in range(5):
            await stream.open(OWNER, None)

        with pytest.raises(RateLimitError):
            await stream.open(OWNER, None)

        assert len(redis.zsets[slots_key(OWNER)]) == 5

    async def test_the_cap_is_per_owner(self):
        redis = FakeRedis()
        stream = LiveClickStream(redis, max_streams=1)
        await stream.open(OWNER, None)
        await stream.open("dddddddddddddddddddddddd", None)

    async def test_a_dead_slot_stops_counting(self, monkeypatch):
        redis = FakeRedis()
        stream = LiveClickStream(redis, max_streams=1)
        await stream.open(OWNER, None)
        monkeypatch.setattr(
            live_stream,
            "time",
            SimpleNamespace(time=lambda: real_time() + 120, monotonic=real_mono),
        )

        await stream.open(OWNER, None)


class TestEvents:
    async def test_streams_new_clicks_as_sse_frames(self):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, "0-0")
        first = _push(redis, "c1")

        frames = await _frames(session, 2)

        assert frames[0] == ": connected\n\n"
        assert frames[1] == f"id: {first}\nevent: click\ndata: {_row('c1')}\n\n"

    async def test_last_event_id_resumes_after_it_and_repeats_nothing(self):
        redis = FakeRedis()
        seen = _push(redis, "c1")
        later = _push(redis, "c2")
        session = await LiveClickStream(redis).open(OWNER, seen)

        frames = await _frames(session, 2)

        assert frames[1].startswith(f"id: {later}\n")
        assert "c1" not in "".join(frames)

    async def test_resume_continues_across_reads_without_gaps(self):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, "0-0")
        agen = session.events()
        await agen.__anext__()
        _push(redis, "c1")
        assert "c1" in await agen.__anext__()
        assert await agen.__anext__() == ": ping\n\n"
        _push(redis, "c2")
        assert "c2" in await agen.__anext__()
        await agen.aclose()

    async def test_link_filter_drops_other_links_server_side(self):
        redis = FakeRedis()
        _push(redis, "c1", LINK_A)
        wanted = _push(redis, "c2", LINK_B)
        session = await LiveClickStream(redis).open(OWNER, "0-0")

        frames = await _frames(session, 2, filters=ClickFilters(link=LINK_B))

        assert frames[1].startswith(f"id: {wanted}\n")
        assert "c1" not in "".join(frames)

    async def test_quiet_stream_sends_a_ping_comment(self):
        session = await LiveClickStream(FakeRedis()).open(OWNER, None)

        frames = await _frames(session, 2)

        assert frames == [": connected\n\n", ": ping\n\n"]

    async def test_a_disconnected_client_stops_the_stream_and_frees_the_slot(self):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, None)

        async def gone() -> bool:
            return True

        frames = [f async for f in session.events(is_disconnected=gone)]

        assert frames == [": connected\n\n"]
        assert redis.zsets[slots_key(OWNER)] == {}

    async def test_closing_the_generator_frees_the_slot(self):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, None)

        await _frames(session, 1)

        assert redis.zsets[slots_key(OWNER)] == {}

    async def test_presence_is_refreshed_while_connected(self, monkeypatch):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, None)
        redis.expiries.clear()
        readings = iter([0.0])
        monkeypatch.setattr(
            live_stream,
            "time",
            SimpleNamespace(time=real_time, monotonic=lambda: next(readings, 11.0)),
        )

        await _frames(session, 3)

        assert redis.expiries[presence_key(OWNER)] == 30


class TestRecheck:
    def _due(self, monkeypatch):
        readings = iter([0.0])
        monkeypatch.setattr(
            live_stream,
            "time",
            SimpleNamespace(time=real_time, monotonic=lambda: next(readings, 11.0)),
        )

    @pytest.mark.parametrize("reason", ["plan_required", "unauthorized"])
    async def test_a_failed_recheck_sends_end_and_closes(self, monkeypatch, reason):
        redis = FakeRedis()
        session = await LiveClickStream(redis).open(OWNER, None)
        self._due(monkeypatch)

        async def recheck():
            return reason

        frames = [f async for f in session.events(recheck=recheck)]

        assert frames[-1] == f'event: end\ndata: {{"reason": "{reason}"}}\n\n'
        assert redis.zsets[slots_key(OWNER)] == {}

    async def test_a_passing_recheck_keeps_streaming(self, monkeypatch):
        session = await LiveClickStream(FakeRedis()).open(OWNER, None)
        self._due(monkeypatch)
        calls = []

        async def recheck():
            calls.append(1)

        frames = await _frames(session, 4, recheck=recheck)

        assert calls and not any("event: end" in f for f in frames)

    async def test_no_recheck_before_the_refresh_is_due(self):
        session = await LiveClickStream(FakeRedis()).open(OWNER, None)
        calls = []

        async def recheck():
            calls.append(1)

        await _frames(session, 3, recheck=recheck)

        assert calls == []


ROW = json.dumps(
    {
        "click_id": "c1",
        "url_id": LINK_A,
        "short_code": "abc",
        "domain": None,
        "country": "Germany",
        "city": "Berlin",
        "browser": "Chrome",
        "os": "Windows",
        "device": "desktop",
        "referrer": None,
        "bot_name": None,
        "utm_source": "news",
        "utm_medium": None,
        "utm_campaign": None,
        "variant_index": 1,
        "redirect_ms": 5,
    }
)


class TestRowMatcher:
    def test_no_filters_match_everything(self):
        assert ClickFilters().matches_row(ROW)

    @pytest.mark.parametrize(
        "kw",
        [
            {"link": LINK_A},
            {"short_code": "abc"},
            {"country": "Germany", "city": "Berlin"},
            {"browser": "Chrome", "os": "Windows", "device": "desktop"},
            {"utm_source": "news"},
            {"variant": "1"},
            {"domain": "", "referrer": "", "bot": ""},
            {"utm_medium": "", "utm_campaign": ""},
        ],
    )
    def test_matching_filters_pass(self, kw):
        assert ClickFilters(**kw).matches_row(ROW)

    @pytest.mark.parametrize(
        "kw",
        [
            {"link": LINK_B},
            {"short_code": "xyz"},
            {"browser": "Chrome", "os": "Linux"},
            {"utm_source": ""},
            {"device": ""},
            {"variant": "2"},
            {"variant": ""},
            {"domain": "go.example.com"},
            {"referrer": "t.co"},
        ],
    )
    def test_any_failing_filter_rejects(self, kw):
        assert not ClickFilters(**kw).matches_row(ROW)

    def test_a_key_missing_from_the_row_counts_as_null(self):
        assert ClickFilters(referrer="").matches_row('{"url_id": "x"}')

    def test_garbage_rows_never_match_a_filter(self):
        assert not ClickFilters(browser="Chrome").matches_row("not json")
        assert not ClickFilters(browser="Chrome").matches_row("[1]")
