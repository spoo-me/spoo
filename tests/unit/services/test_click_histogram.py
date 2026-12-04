"""Click time range on history/export and the histogram endpoint."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError

from app.dependencies import (
    CurrentUser,
    get_click_history_service,
    get_entitlements,
    require_jwt,
)
from app.repositories.click_repository import ClickRepository
from app.routes.api_v1 import router as api_v1_router
from app.schemas.dto.requests.clicks import ClickFilters, ClickHistogramQuery
from app.services.click.history import ClickHistoryService, pick_step
from app.services.entitlements.resolver import for_plan
from app.services.features.catalog import Plan
from tests.conftest import build_test_app
from tests.fake_mongo import FakeCollection, _matches
from tests.unit.routes.test_clicks import _flag_service

OWNER = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
OTHER = ObjectId("cccccccccccccccccccccccc")
URL = ObjectId("bbbbbbbbbbbbbbbbbbbbbbb1")
T0 = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}


class AggCollection(FakeCollection):
    """Runs the one pipeline shape the histogram sends: $match then $group."""

    async def aggregate(self, pipeline, **kwargs):
        match, group = pipeline[0]["$match"], pipeline[1]["$group"]
        trunc = group["_id"]["$dateTrunc"]
        width = UNITS[trunc["unit"]] * trunc["binSize"]
        out: dict[datetime, dict] = {}
        for d in self.docs:
            if not _matches(d, match):
                continue
            ts = d["clicked_at"].timestamp()
            key = datetime.fromtimestamp(ts // width * width, tz=timezone.utc).replace(
                tzinfo=None
            )
            row = out.setdefault(key, {"_id": key, "total": 0, "bots": 0})
            row["total"] += 1
            row["bots"] += d.get("bot_name") is not None

        class _Cur:
            async def to_list(self, length=None):
                return list(out.values())

        return _Cur()


def _click(at, *, owner=OWNER, **extra):
    doc = {
        "_id": ObjectId(),
        "clicked_at": at,
        "meta": {"url_id": URL, "short_code": "abc", "owner_id": owner, "domain": None},
        "ip_address": "9.8.7.6",
        "country": "Germany",
        "city": "Berlin",
        "browser": "Chrome",
        "os": "Windows",
        "redirect_ms": 5,
        "click_id": f"cid-{at.timestamp()}-{ObjectId()}",
        "bot_name": None,
    }
    doc.update(extra)
    return doc


def _svc(docs):
    col = AggCollection("clicks")
    col.docs = list(docs)
    return ClickHistoryService(ClickRepository(col))


def _q(**kw):
    return ClickHistogramQuery.model_validate(kw)


# ── range on history and export ─────────────────────────────────────────────


def _five():
    return [_click(T0 + timedelta(seconds=i)) for i in range(5)]


async def test_history_range_is_from_inclusive_to_exclusive():
    page = await _svc(_five()).page(
        OWNER,
        limit=50,
        since=T0 + timedelta(seconds=1),
        until=T0 + timedelta(seconds=4),
    )

    assert [c.clicked_at for c in page.clicks] == [
        T0 + timedelta(seconds=i) for i in (3, 2, 1)
    ]


async def test_history_range_composes_with_the_before_cursor():
    svc = _svc(_five())
    kw = {"since": T0 + timedelta(seconds=1), "until": T0 + timedelta(seconds=4)}

    first = await svc.page(OWNER, limit=2, **kw)
    second = await svc.page(OWNER, limit=2, before=first.next_cursor, **kw)

    assert [c.clicked_at.second for c in first.clicks] == [3, 2]
    assert [c.clicked_at.second for c in second.clicks] == [1]
    assert second.next_cursor is None


async def test_export_honours_the_range_and_the_cap():
    svc = ClickHistoryService(
        ClickRepository(_col(_five())),
        export_cap=2,
    )
    rows = [
        r
        async for r in svc.export(
            OWNER, since=T0 + timedelta(seconds=1), until=T0 + timedelta(seconds=4)
        )
    ]
    assert [r.clicked_at.second for r in rows] == [3, 2]

    rows = [r async for r in svc.export(OWNER, since=T0 + timedelta(seconds=4))]
    assert [r.clicked_at.second for r in rows] == [4]


def _col(docs):
    col = FakeCollection("clicks")
    col.docs = list(docs)
    return col


def test_owner_query_adds_the_window_only_when_given():
    assert "clicked_at" not in ClickRepository._owner_query(OWNER, None)
    q = ClickRepository._owner_query(OWNER, None, T0, T0 + timedelta(hours=1))
    assert q["clicked_at"] == {"$gte": T0, "$lt": T0 + timedelta(hours=1)}
    assert q["meta.owner_id"] == OWNER


# ── step ladder ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "span, target, seconds",
    [
        (timedelta(seconds=30), 60, 1),
        (timedelta(minutes=1), 60, 1),
        (timedelta(minutes=5), 60, 5),
        (timedelta(minutes=15), 60, 15),
        (timedelta(hours=1), 60, 60),
        (timedelta(hours=24), 60, 1800),
        (timedelta(hours=24), 240, 600),
        (timedelta(days=7), 60, 10800),
        (timedelta(days=31), 60, 86400),
        (timedelta(days=31), 240, 21600),
        (timedelta(days=31), 10, 86400),
    ],
)
def test_pick_step_is_the_smallest_that_fits(span, target, seconds):
    start = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert pick_step(start, start + span, target)[0] == seconds


def test_pick_step_counts_the_boundary_a_misaligned_range_crosses():
    start = datetime(2026, 1, 1, 0, 0, 59, 500000, tzinfo=timezone.utc)
    # 60s long but touches 61 one-second buckets
    assert pick_step(start, start + timedelta(seconds=60), 60)[0] == 5


# ── histogram ───────────────────────────────────────────────────────────────


async def test_buckets_are_aligned_and_gaps_are_zero_filled():
    start = datetime(2026, 1, 2, 12, 7, 0, tzinfo=timezone.utc)
    end = start + timedelta(hours=1)
    svc = _svc(
        [
            _click(start + timedelta(minutes=1)),
            _click(start + timedelta(minutes=1, seconds=5)),
            _click(start + timedelta(minutes=40)),
        ]
    )

    res = await svc.histogram(OWNER, since=start, until=end, buckets=60)

    assert res.interval_seconds == 60
    assert res.buckets[0].t == datetime(2026, 1, 2, 12, 7, tzinfo=timezone.utc)
    assert len(res.buckets) == 60
    assert all(b.t.timestamp() % 60 == 0 for b in res.buckets)
    by_t = {b.t.minute: b.total for b in res.buckets}
    assert by_t[8] == 2 and by_t[47] == 1
    assert sum(b.total for b in res.buckets) == 3
    assert sum(1 for b in res.buckets if b.total == 0) == 58


async def test_first_bucket_starts_on_the_step_boundary_before_from():
    start = datetime(2026, 1, 2, 12, 3, 20, tzinfo=timezone.utc)
    res = await _svc([]).histogram(
        OWNER, since=start, until=start + timedelta(minutes=4, seconds=50), buckets=10
    )

    assert res.interval_seconds == 60
    first = res.buckets[0].t
    assert first == datetime(2026, 1, 2, 12, 3, 0, tzinfo=timezone.utc)
    assert len(res.buckets) == 6


async def test_bots_are_counted_and_other_owners_are_not():
    start = T0
    svc = _svc(
        [
            _click(start + timedelta(seconds=1)),
            _click(start + timedelta(seconds=1), bot_name="Googlebot"),
            _click(start + timedelta(seconds=1), bot_name="Bingbot"),
            _click(start + timedelta(seconds=1), owner=OTHER),
        ]
    )

    res = await svc.histogram(
        OWNER, since=start, until=start + timedelta(seconds=30), buckets=60
    )

    hit = [b for b in res.buckets if b.total]
    assert [(b.total, b.bots) for b in hit] == [(3, 2)]


async def test_filters_apply_and_empty_means_null():
    svc = _svc(
        [
            _click(T0 + timedelta(seconds=1), country="France"),
            _click(T0 + timedelta(seconds=2)),
            _click(T0 + timedelta(seconds=3), referrer="t.co"),
        ]
    )
    kw = {"since": T0, "until": T0 + timedelta(seconds=30), "buckets": 60}

    de = await svc.histogram(OWNER, filters=ClickFilters(country="Germany"), **kw)
    direct = await svc.histogram(OWNER, filters=ClickFilters(referrer=""), **kw)

    assert sum(b.total for b in de.buckets) == 2
    assert sum(b.total for b in direct.buckets) == 2


async def test_range_edges_are_from_inclusive_to_exclusive():
    svc = _svc([_click(T0), _click(T0 + timedelta(seconds=10))])

    res = await svc.histogram(
        OWNER, since=T0, until=T0 + timedelta(seconds=10), buckets=60
    )

    assert sum(b.total for b in res.buckets) == 1


# ── query validation ────────────────────────────────────────────────────────


def test_naive_times_are_utc():
    q = _q(**{"from": "2026-01-02T12:00:00", "to": "2026-01-02T13:00:00"})
    assert q.from_ == T0 and q.to == T0 + timedelta(hours=1)


def test_to_defaults_to_now():
    now = datetime.now(timezone.utc)
    q = _q(**{"from": (now - timedelta(hours=1)).isoformat()})
    assert abs((q.to - now).total_seconds()) < 5


@pytest.mark.parametrize(
    "extra",
    [
        {"to": "2026-01-02T12:00:00Z"},
        {"to": "2026-01-02T11:00:00Z"},
        {"to": "2026-02-02T12:00:01Z"},
        {"buckets": 9},
        {"buckets": 241},
    ],
)
def test_bad_histogram_queries_are_rejected(extra):
    with pytest.raises(PydanticValidationError):
        _q(**{"from": "2026-01-02T12:00:00Z", **extra})


def test_exactly_31_days_is_allowed():
    q = _q(**{"from": "2026-01-02T12:00:00Z", "to": "2026-02-02T12:00:00Z"})
    assert q.to - q.from_ == timedelta(days=31)


# ── routes ──────────────────────────────────────────────────────────────────


def _client(docs=(), *, plan=Plan.PRO):
    svc = _svc(docs)
    app = build_test_app(
        api_v1_router,
        overrides={
            require_jwt: lambda: CurrentUser(user_id=OWNER, email_verified=True),
            get_entitlements: lambda: for_plan(plan),
            get_click_history_service: lambda: svc,
        },
        extra_state={"feature_flag_service": _flag_service(rolled_out=True)},
    )
    return TestClient(app, raise_server_exceptions=False)


def _p(**kw):
    return {"from": "2026-01-02T12:00:00Z", "to": "2026-01-02T13:00:00Z", **kw}


def test_histogram_wire_shape():
    with _client([_click(T0 + timedelta(minutes=2), bot_name="Googlebot")]) as c:
        body = c.get("/api/v1/clicks/histogram", params=_p()).json()

    assert set(body) == {"interval_seconds", "from", "to", "buckets"}
    assert body["interval_seconds"] == 60
    assert body["from"] == "2026-01-02T12:00:00+00:00"
    assert body["to"] == "2026-01-02T13:00:00+00:00"
    assert len(body["buckets"]) == 60
    assert body["buckets"][2] == {
        "t": "2026-01-02T12:02:00+00:00",
        "total": 1,
        "bots": 1,
    }


def test_histogram_is_pro_only_and_validated():
    with _client(plan=Plan.FREE) as c:
        resp = c.get("/api/v1/clicks/histogram", params=_p())
        assert resp.status_code == 403 and resp.json()["code"] == "plan_required"
    with _client() as c:
        assert c.get("/api/v1/clicks/histogram").status_code == 422
        bad = c.get("/api/v1/clicks/histogram", params=_p(to="2026-01-02T11:00:00Z"))
        assert bad.status_code == 422
        far = c.get("/api/v1/clicks/histogram", params=_p(to="2026-03-01T00:00:00Z"))
        assert far.status_code == 422
        assert c.get("/api/v1/clicks/histogram", params=_p(link="x")).status_code == 400


def test_history_and_export_take_from_and_to():
    docs = [_click(T0 + timedelta(minutes=m)) for m in (5, 30, 90)]
    with _client(docs) as c:
        hist = c.get("/api/v1/clicks", params=_p()).json()
        exp = c.get("/api/v1/clicks/export", params={**_p(), "format": "json"}).json()
        assert len(hist["clicks"]) == 2 and len(exp) == 2
        assert c.get("/api/v1/clicks", params=_p(to=_p()["from"])).status_code == 422
        assert (
            c.get(
                "/api/v1/clicks/export", params=_p(to="2026-01-02T11:00Z")
            ).status_code
            == 422
        )
