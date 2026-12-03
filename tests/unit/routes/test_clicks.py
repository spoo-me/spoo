"""GET /api/v1/clicks and /api/v1/clicks/live: Pro gating and wire format."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from dependencies import (
    CurrentUser,
    get_click_history_service,
    get_entitlements,
    get_live_click_stream,
    require_jwt,
)
from errors import RateLimitError
from repositories.click_repository import ClickRepository
from routes.api_v1 import router as api_v1_router
from schemas.enums.rollout_type import RolloutType
from schemas.models.feature_flag import FeatureFlagDoc
from services.click.history import ClickHistoryService
from services.entitlements.resolver import for_plan
from services.feature_flag_service import FeatureFlagService
from services.features.catalog import Plan
from tests.conftest import build_test_app
from tests.fake_mongo import FakeCollection

OWNER = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
LINK = "bbbbbbbbbbbbbbbbbbbbbbb1"
T0 = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _flag_service(*, rolled_out: bool) -> FeatureFlagService:
    flag = FeatureFlagDoc.model_validate(
        {
            "name": "live_click_stream",
            "enabled": rolled_out,
            "rollout_type": RolloutType.EVERYONE,
            "created_at": T0,
            "updated_at": T0,
        }
    )
    cache = AsyncMock()
    cache.get.return_value = flag
    return FeatureFlagService(AsyncMock(), cache)


def _user() -> CurrentUser:
    return CurrentUser(user_id=OWNER, email_verified=True)


class _Session:
    def __init__(self, frames):
        self._frames = frames
        self.link = "unset"

    async def events(self, link=None, is_disconnected=None, recheck=None):
        self.link = link
        for frame in self._frames:
            yield frame


class _Stream:
    def __init__(self, frames=(), error=None):
        self.session = _Session(frames)
        self.error = error
        self.opened_with: tuple | None = None

    async def open(self, owner_id, last_event_id):
        if self.error:
            raise self.error
        self.opened_with = (owner_id, last_event_id)
        return self.session


@pytest.fixture
def make_client():
    """Clients run inside their lifespan so app.state is populated."""
    with ExitStack() as stack:
        yield lambda **kw: stack.enter_context(_client(**kw))


def _client(*, plan=Plan.PRO, rolled_out=True, stream=None, history=None):
    col = FakeCollection("clicks")
    col.docs = [
        {
            "_id": ObjectId(),
            "clicked_at": T0,
            "meta": {
                "url_id": ObjectId(LINK),
                "short_code": "abc",
                "owner_id": OWNER,
                "domain": None,
            },
            "ip_address": "9.8.7.6",
            "country": "Germany",
            "city": "Berlin",
            "browser": "Chrome",
            "os": "Windows",
            "redirect_ms": 5,
            "click_id": "cid-1",
        }
    ]
    app = build_test_app(
        api_v1_router,
        overrides={
            require_jwt: _user,
            get_entitlements: lambda: for_plan(plan),
            get_live_click_stream: lambda: stream or _Stream(),
            get_click_history_service: lambda: (
                history or ClickHistoryService(ClickRepository(col))
            ),
        },
        extra_state={"feature_flag_service": _flag_service(rolled_out=rolled_out)},
    )
    return TestClient(app, raise_server_exceptions=False)


class TestGating:
    @pytest.mark.parametrize("path", ["/api/v1/clicks", "/api/v1/clicks/live"])
    def test_free_plan_gets_403_plan_required(self, make_client, path):
        resp = make_client(plan=Plan.FREE).get(path)

        assert resp.status_code == 403
        assert resp.json()["code"] == "plan_required"

    @pytest.mark.parametrize("path", ["/api/v1/clicks", "/api/v1/clicks/live"])
    def test_flag_off_is_403_even_for_pro(self, make_client, path):
        assert make_client(rolled_out=False).get(path).status_code == 403

    def test_free_user_never_reaches_the_stream(self, make_client):
        stream = _Stream()
        make_client(plan=Plan.FREE, stream=stream).get("/api/v1/clicks/live")
        assert stream.opened_with is None

    def test_pro_gets_history(self, make_client):
        assert make_client().get("/api/v1/clicks").status_code == 200


class TestHistoryRoute:
    def test_returns_rows_without_the_ip(self, make_client):
        body = make_client().get("/api/v1/clicks").json()

        assert body["next_cursor"] is None
        (row,) = body["clicks"]
        assert row["click_id"] == "cid-1"
        assert row["clicked_at"] == "2026-01-02T12:00:00+00:00"
        assert "ip_address" not in row and "9.8.7.6" not in str(body)

    @pytest.mark.parametrize("limit", [0, 101, "x"])
    def test_limit_is_bounded(self, make_client, limit):
        assert make_client().get(
            "/api/v1/clicks", params={"limit": limit}
        ).status_code in (
            400,
            422,
        )

    def test_bad_cursor_and_bad_link_are_rejected(self, make_client):
        client = make_client()
        assert (
            client.get("/api/v1/clicks", params={"before": "nope"}).status_code == 400
        )
        assert client.get("/api/v1/clicks", params={"link": "nope"}).status_code == 400

    def test_passes_link_limit_and_owner_to_the_service(self, make_client):
        history = AsyncMock()
        history.page.return_value = SimpleNamespace(
            model_dump=lambda **_: {}, clicks=[], next_cursor=None
        )
        client = make_client(history=history)

        client.get("/api/v1/clicks", params={"limit": 7, "link": LINK})

        history.page.assert_awaited_once_with(
            OWNER, limit=7, before=None, url_id=ObjectId(LINK)
        )


class TestStreamRoute:
    def test_sse_headers_and_frames(self, make_client):
        frames = [
            ": connected\n\n",
            'id: 17-0\nevent: click\ndata: {"click_id":"c1"}\n\n',
        ]
        resp = make_client(stream=_Stream(frames)).get("/api/v1/clicks/live")

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        # no-transform keeps compressing proxies (Next, Cloudflare) from buffering it.
        assert resp.headers["cache-control"] == "no-cache, no-transform"
        assert resp.headers["x-accel-buffering"] == "no"
        assert resp.text == "".join(frames)

    def test_last_event_id_header_and_link_reach_the_stream(self, make_client):
        stream = _Stream([": connected\n\n"])
        make_client(stream=stream).get(
            "/api/v1/clicks/live",
            params={"link": LINK},
            headers={"Last-Event-ID": "1700000000000-3"},
        )

        assert stream.opened_with == (str(OWNER), "1700000000000-3")
        assert stream.session.link == LINK

    def test_bad_link_is_rejected_before_a_slot_is_taken(self, make_client):
        stream = _Stream()
        resp = make_client(stream=stream).get(
            "/api/v1/clicks/live", params={"link": "x"}
        )

        assert resp.status_code == 400
        assert stream.opened_with is None

    def test_over_the_cap_is_429(self, make_client):
        stream = _Stream(error=RateLimitError("At most 5 live streams"))
        assert make_client(stream=stream).get("/api/v1/clicks/live").status_code == 429
