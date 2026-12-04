"""GET /api/v1/clicks and /api/v1/clicks/live: Pro gating and wire format."""

from __future__ import annotations

import csv
import io
import re
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app.dependencies import (
    CurrentUser,
    get_click_history_service,
    get_entitlements,
    get_live_click_stream,
    require_jwt,
)
from app.errors import RateLimitError
from app.repositories.click_repository import ClickRepository
from app.routes.api_v1 import router as api_v1_router
from app.schemas.enums.rollout_type import RolloutType
from app.schemas.models.feature_flag import FeatureFlagDoc
from app.services.click.export import COLUMNS
from app.services.click.history import ClickHistoryService
from app.services.entitlements.resolver import for_plan
from app.services.feature_flag_service import FeatureFlagService
from app.services.features.catalog import Plan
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

    async def events(self, filters=None, is_disconnected=None, recheck=None):
        self.link = filters.link if filters else None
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

        history.page.assert_awaited_once()
        args, kw = history.page.await_args
        assert args == (OWNER,)
        assert kw["limit"] == 7 and kw["before"] is None
        assert kw["filters"].mongo_match() == {"meta.url_id": ObjectId(LINK)}

    def test_every_filter_reaches_the_service(self, make_client):
        history = AsyncMock()
        history.page.return_value = SimpleNamespace(
            model_dump=lambda **_: {}, clicks=[], next_cursor=None
        )
        params = {
            "domain": "go.example.com",
            "short_code": "abc",
            "country": "Germany",
            "city": "Berlin",
            "browser": "Chrome",
            "os": "Windows",
            "device": "mobile",
            "referrer": "t.co",
            "bot": "Googlebot",
            "utm_source": "news",
            "utm_medium": "email",
            "utm_campaign": "q4",
            "variant": "2",
        }
        make_client(history=history).get("/api/v1/clicks", params=params)

        assert history.page.await_args.kwargs["filters"].mongo_match() == {
            "meta.domain": "go.example.com",
            "meta.short_code": "abc",
            "country": "Germany",
            "city": "Berlin",
            "browser": "Chrome",
            "os": "Windows",
            "device": "mobile",
            "referrer": "t.co",
            "bot_name": "Googlebot",
            "utm_source": "news",
            "utm_medium": "email",
            "utm_campaign": "q4",
            "variant_index": 2,
        }

    def test_empty_nullable_filter_means_null(self, make_client):
        history = AsyncMock()
        history.page.return_value = SimpleNamespace(
            model_dump=lambda **_: {}, clicks=[], next_cursor=None
        )
        params = {"referrer": "", "domain": "", "bot": "", "variant": ""}
        make_client(history=history).get("/api/v1/clicks", params=params)

        assert history.page.await_args.kwargs["filters"].mongo_match() == {
            "referrer": None,
            "meta.domain": None,
            "bot_name": None,
            "variant_index": None,
        }

    @pytest.mark.parametrize(
        "name", ["link", "short_code", "country", "city", "browser", "os"]
    )
    def test_empty_non_nullable_filter_is_422(self, make_client, name):
        resp = make_client().get("/api/v1/clicks", params={name: ""})
        assert resp.status_code == 422

    def test_overlong_filter_is_422(self, make_client):
        client = make_client()
        assert (
            client.get("/api/v1/clicks", params={"city": "x" * 257}).status_code == 422
        )
        assert (
            client.get("/api/v1/clicks", params={"city": "x" * 256}).status_code == 200
        )

    def test_variant_must_be_an_integer(self, make_client):
        assert (
            make_client().get("/api/v1/clicks", params={"variant": "a"}).status_code
            == 422
        )

    def test_filters_narrow_the_rows_and_rows_carry_redirect_ms(self, make_client):
        client = make_client()

        hit = client.get("/api/v1/clicks", params={"browser": "Chrome", "referrer": ""})
        miss = client.get("/api/v1/clicks", params={"browser": "Firefox"})

        assert hit.json()["clicks"][0]["redirect_ms"] == 5
        assert miss.json()["clicks"] == []


def _export_client(make_client, docs=(), cap=50_000, **kw):
    col = FakeCollection("clicks")
    col.docs = list(docs)
    svc = ClickHistoryService(ClickRepository(col), export_cap=cap)
    return make_client(history=svc, **kw)


def _doc(at, **extra):
    doc = {
        "_id": ObjectId(),
        "clicked_at": at,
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
        "click_id": f"cid-{at.second}",
    }
    doc.update(extra)
    return doc


class TestExportRoute:
    def test_free_plan_gets_403_plan_required(self, make_client):
        resp = make_client(plan=Plan.FREE).get("/api/v1/clicks/export")
        assert resp.status_code == 403
        assert resp.json()["code"] == "plan_required"

    def test_csv_headers_columns_and_no_ip(self, make_client):
        resp = _export_client(make_client, [_doc(T0)]).get("/api/v1/clicks/export")

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert resp.headers["cache-control"] == "no-store"
        assert re.fullmatch(
            r'attachment; filename="spoo-clicks-\d{8}-\d{6}\.csv"',
            resp.headers["content-disposition"],
        )
        header, line = resp.text.strip().split("\r\n")
        assert header == ",".join(COLUMNS)
        assert line == (
            "2026-01-02T12:00:00+00:00,cid-0,,abc,"
            f"{LINK},,Germany,Berlin,Chrome,Windows,,,,,,,,link,5"
        )
        assert "9.8.7.6" not in resp.text and "ip_address" not in resp.text

    def test_json_is_an_array_of_row_objects(self, make_client):
        resp = _export_client(
            make_client, [_doc(T0), _doc(T0 + timedelta(seconds=1))]
        ).get("/api/v1/clicks/export", params={"format": "json"})

        assert resp.headers["content-type"].startswith("application/json")
        assert resp.headers["content-disposition"].endswith('.json"')
        rows = resp.json()
        assert [r["click_id"] for r in rows] == ["cid-1", "cid-0"]
        assert list(rows[0]) == list(COLUMNS)
        assert rows[0]["domain"] is None and rows[0]["redirect_ms"] == 5

    def test_empty_json_export_is_an_empty_array(self, make_client):
        resp = _export_client(make_client).get(
            "/api/v1/clicks/export", params={"format": "json"}
        )
        assert resp.json() == []

    def test_unknown_format_is_422(self, make_client):
        resp = make_client().get("/api/v1/clicks/export", params={"format": "xml"})
        assert resp.status_code == 422

    @pytest.mark.parametrize("bad", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
    def test_formula_cells_get_a_leading_apostrophe(self, make_client, bad):
        resp = _export_client(make_client, [_doc(T0, city=bad)]).get(
            "/api/v1/clicks/export"
        )
        row = next(csv.DictReader(io.StringIO(resp.text)))
        assert row["city"] == "'" + bad

    def test_commas_and_quotes_survive_csv_quoting(self, make_client):
        resp = _export_client(make_client, [_doc(T0, city='A, "B"')]).get(
            "/api/v1/clicks/export"
        )
        assert next(csv.DictReader(io.StringIO(resp.text)))["city"] == 'A, "B"'

    def test_the_row_cap_applies_newest_first(self, make_client):
        docs = [_doc(T0 + timedelta(seconds=i)) for i in range(5)]
        resp = _export_client(make_client, docs, cap=3).get(
            "/api/v1/clicks/export", params={"format": "json"}
        )
        assert [r["click_id"] for r in resp.json()] == ["cid-4", "cid-3", "cid-2"]

    def test_filters_apply_and_other_owners_never_appear(self, make_client):
        other = _doc(T0, browser="Chrome")
        other["meta"]["owner_id"] = ObjectId("cccccccccccccccccccccccc")
        docs = [
            _doc(T0 + timedelta(seconds=1), browser="Firefox"),
            _doc(T0 + timedelta(seconds=2), referrer="t.co"),
            _doc(T0 + timedelta(seconds=3)),
            other,
        ]
        resp = _export_client(make_client, docs).get(
            "/api/v1/clicks/export",
            params={"format": "json", "browser": "Chrome", "referrer": ""},
        )
        assert [r["click_id"] for r in resp.json()] == ["cid-3"]

    def test_bad_link_is_400_and_empty_filter_is_422(self, make_client):
        client = make_client()
        assert (
            client.get("/api/v1/clicks/export", params={"link": "x"}).status_code == 400
        )
        assert client.get("/api/v1/clicks/export", params={"os": ""}).status_code == 422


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

    def test_filters_reach_the_stream(self, make_client):
        stream = _Stream([": connected\n\n"])
        client = make_client(stream=stream)
        seen = {}
        orig = stream.session.events

        async def spy(filters=None, **kw):
            seen["f"] = filters
            async for f in orig(filters=filters, **kw):
                yield f

        stream.session.events = spy
        client.get("/api/v1/clicks/live", params={"browser": "Chrome", "referrer": ""})

        assert seen["f"].mongo_match() == {"browser": "Chrome", "referrer": None}

    def test_empty_non_nullable_filter_is_422_before_a_slot_is_taken(self, make_client):
        stream = _Stream()
        resp = make_client(stream=stream).get(
            "/api/v1/clicks/live", params={"country": ""}
        )
        assert resp.status_code == 422
        assert stream.opened_with is None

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

    def test_history_defaults_since_to_retention_window(self, make_client):
        history = AsyncMock()
        history.page.return_value = SimpleNamespace(
            model_dump=lambda **_: {}, clicks=[], next_cursor=None
        )
        client = make_client(history=history)

        resp = client.get("/api/v1/clicks")

        assert resp.status_code == 200
        assert history.page.await_args.kwargs["since"] is not None

    def test_recheck_closes_stream_when_jwt_expires(self, make_client):
        import time

        stream = _Stream([": connected\n\n"])
        seen: dict[str, object] = {}

        async def spy(filters=None, recheck=None, **kw):
            seen["reason"] = await recheck() if recheck else None
            yield ": connected\n\n"

        stream.session.events = spy
        expired_user = CurrentUser(
            user_id=OWNER, email_verified=True, token_exp=time.time() - 10
        )
        client = make_client(stream=stream)
        client.app.dependency_overrides[require_jwt] = lambda: expired_user
        resp = client.get("/api/v1/clicks/live")

        assert resp.status_code == 200
        assert seen["reason"] == "unauthorized"

    def test_cursor_with_invalid_object_id_returns_400(self, make_client):
        import base64

        bad_cursor = (
            base64.urlsafe_b64encode(b"0:not-an-object-id").decode().rstrip("=")
        )
        resp = make_client().get("/api/v1/clicks", params={"before": bad_cursor})
        assert resp.status_code == 400

    def test_variant_overflow_is_rejected_with_422(self, make_client):
        resp = make_client().get(
            "/api/v1/clicks", params={"variant": "9223372036854775808"}
        )
        assert resp.status_code == 422
