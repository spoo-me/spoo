"""Click history: newest first, cursor pagination, owner scoping."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from pydantic import ValidationError as PydanticValidationError

from app.errors import ValidationError
from app.repositories.click_repository import ClickRepository
from app.schemas.dto.requests.clicks import ClickFilters
from app.services.click.history import ClickHistoryService, decode_cursor, encode_cursor
from tests.fake_mongo import FakeCollection

OWNER = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
OTHER = ObjectId("cccccccccccccccccccccccc")
URL_A = ObjectId("bbbbbbbbbbbbbbbbbbbbbbb1")
URL_B = ObjectId("bbbbbbbbbbbbbbbbbbbbbbb2")
T0 = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _click(at, *, owner=OWNER, url=URL_A, click_id="set", **extra):
    doc = {
        "_id": ObjectId(),
        "clicked_at": at,
        "meta": {
            "url_id": url,
            "short_code": "abc",
            "owner_id": owner,
            "domain": None,
        },
        "ip_address": "9.8.7.6",
        "country": "Germany",
        "city": "Berlin",
        "browser": "Chrome",
        "os": "Windows",
        "redirect_ms": 5,
        "referrer": None,
        "bot_name": None,
        "device": "desktop",
    }
    if click_id == "set":
        doc["click_id"] = f"cid-{at.timestamp()}-{doc['_id']}"
    elif click_id is not None:
        doc["click_id"] = click_id
    doc.update(extra)
    return doc


def _service(docs):
    col = FakeCollection("clicks")
    col.docs = list(docs)
    return ClickHistoryService(ClickRepository(col))


async def _walk(svc, **kw):
    seen, cursor = [], None
    while True:
        page = await svc.page(OWNER, before=cursor, **kw)
        seen.extend(page.clicks)
        cursor = page.next_cursor
        if cursor is None:
            return seen


async def test_newest_first_with_a_cursor_to_the_next_page():
    svc = _service(_click(T0 + timedelta(seconds=i)) for i in range(5))

    page = await svc.page(OWNER, limit=2)

    assert [c.clicked_at for c in page.clicks] == [
        T0 + timedelta(seconds=4),
        T0 + timedelta(seconds=3),
    ]
    assert page.next_cursor is not None


async def test_walking_the_cursor_returns_every_click_exactly_once():
    svc = _service(_click(T0 + timedelta(seconds=i)) for i in range(7))

    rows = await _walk(svc, limit=3)

    assert len(rows) == 7
    assert len({r.click_id for r in rows}) == 7
    assert [r.clicked_at for r in rows] == sorted(
        (r.clicked_at for r in rows), reverse=True
    )


async def test_clicks_in_the_same_millisecond_are_not_skipped_or_repeated():
    svc = _service(_click(T0) for _ in range(5))

    rows = await _walk(svc, limit=2)

    assert len(rows) == 5
    assert len({r.click_id for r in rows}) == 5


async def test_last_page_has_no_cursor_even_when_it_is_exactly_full():
    svc = _service(_click(T0 + timedelta(seconds=i)) for i in range(4))

    first = await svc.page(OWNER, limit=2)
    last = await svc.page(OWNER, limit=2, before=first.next_cursor)

    assert len(last.clicks) == 2
    assert last.next_cursor is None


async def test_empty_history():
    page = await _service([]).page(OWNER, limit=50)
    assert page.clicks == [] and page.next_cursor is None


async def test_link_filter_narrows_to_one_link():
    svc = _service(
        [
            _click(T0, url=URL_A),
            _click(T0 + timedelta(seconds=1), url=URL_B),
            _click(T0 + timedelta(seconds=2), url=URL_B),
        ]
    )

    page = await svc.page(OWNER, limit=50, filters=ClickFilters(link=str(URL_B)))

    assert {c.url_id for c in page.clicks} == {str(URL_B)}
    assert len(page.clicks) == 2


async def test_another_accounts_clicks_never_appear_even_by_link_id():
    svc = _service([_click(T0, owner=OTHER, url=URL_A), _click(T0, owner=OWNER)])

    everything = await svc.page(OWNER, limit=50)
    by_foreign_link = await ClickHistoryService(
        ClickRepository(_col([_click(T0, owner=OTHER, url=URL_A)]))
    ).page(OWNER, limit=50, filters=ClickFilters(link=str(URL_A)))

    assert len(everything.clicks) == 1
    assert by_foreign_link.clicks == []


def _col(docs):
    col = FakeCollection("clicks")
    col.docs = list(docs)
    return col


async def test_a_click_stored_without_click_id_is_identified_by_its_id():
    doc = _click(T0, click_id=None)
    svc = _service([doc])

    (row,) = (await svc.page(OWNER, limit=50)).clicks

    assert row.click_id == str(doc["_id"])


async def test_rows_never_carry_the_ip():
    svc = _service([_click(T0)])

    page = await svc.page(OWNER, limit=50)

    assert "9.8.7.6" not in page.model_dump_json()
    assert "ip_address" not in page.model_dump_json()


async def test_row_carries_destination_and_old_clicks_have_none():
    new, old = (
        await _service(
            [
                _click(T0, destination="https://example.com/b"),
                _click(T0 - T0.resolution),
            ]
        ).page(OWNER, limit=2)
    ).clicks
    assert new.destination == "https://example.com/b"
    assert old.destination is None


async def test_row_shape_matches_the_live_row_fields():
    from app.services.click.derivation import ClickFacts
    from app.services.click.live import build_live_row
    from tests.factories import make_click_event

    (row,) = (await _service([_click(T0)]).page(OWNER, limit=1)).clicks
    live = build_live_row(
        make_click_event(),
        ClickFacts(
            "Chrome", "Windows", "desktop", None, "Germany", "Berlin", False, None
        ),
    )

    assert set(row.model_dump()) == set(live.model_dump())


def test_cursor_round_trips_and_is_opaque():
    oid = ObjectId()
    cursor = encode_cursor(T0, oid)

    assert decode_cursor(cursor) == (T0, oid)
    assert str(oid) not in cursor


@pytest.mark.parametrize("cursor", ["", "garbage", "!!!!", "bm90LWEtY3Vyc29y"])
def test_a_malformed_cursor_is_a_validation_error(cursor):
    with pytest.raises(ValidationError):
        decode_cursor(cursor)


async def test_filters_are_and_combined_and_null_means_direct_traffic():
    svc = _service(
        [
            _click(T0, browser="Chrome", referrer=None),
            _click(T0 + timedelta(seconds=1), browser="Chrome", referrer="t.co"),
            _click(T0 + timedelta(seconds=2), browser="Firefox", referrer=None),
        ]
    )

    page = await svc.page(
        OWNER, limit=50, filters=ClickFilters(browser="Chrome", referrer="")
    )

    assert [c.referrer for c in page.clicks] == [None]
    assert [c.browser for c in page.clicks] == ["Chrome"]


async def test_null_filter_also_matches_a_field_missing_from_old_clicks():
    doc = _click(T0)
    del doc["device"]
    del doc["referrer"]

    page = await _service([doc]).page(
        OWNER, limit=50, filters=ClickFilters(device="", referrer="")
    )

    assert len(page.clicks) == 1


async def test_filters_cannot_override_the_owner():
    svc = _service([_click(T0, owner=OTHER)])

    page = await svc.page(OWNER, limit=50, filters=ClickFilters(browser="Chrome"))

    assert page.clicks == []


async def test_variant_and_meta_field_filters():
    svc = _service(
        [
            _click(T0, variant_index=1),
            _click(T0 + timedelta(seconds=1), variant_index=2),
            _click(T0 + timedelta(seconds=2)),
        ]
    )

    one = await svc.page(OWNER, limit=50, filters=ClickFilters(variant="1"))
    none = await svc.page(OWNER, limit=50, filters=ClickFilters(variant=""))
    code = await svc.page(OWNER, limit=50, filters=ClickFilters(short_code="abc"))

    assert [c.variant_index for c in one.clicks] == [1]
    assert [c.variant_index for c in none.clicks] == [None]
    assert len(code.clicks) == 3


async def test_export_is_newest_first_and_capped():
    svc = ClickHistoryService(
        ClickRepository(_col(_click(T0 + timedelta(seconds=i)) for i in range(5))),
        export_cap=2,
    )

    rows = [r async for r in svc.export(OWNER)]

    assert [r.clicked_at for r in rows] == [
        T0 + timedelta(seconds=4),
        T0 + timedelta(seconds=3),
    ]
    assert "ip_address" not in rows[0].model_dump()


def test_repository_query_always_carries_the_owner():
    query = ClickRepository._owner_query(OWNER, ClickFilters(link=str(URL_A), bot=""))

    assert query == {
        "meta.url_id": URL_A,
        "bot_name": None,
        "meta.owner_id": OWNER,
    }


def test_trigger_filter_treats_old_clicks_as_links():
    assert ClickFilters(trigger="qr").mongo_match() == {"trigger": "qr"}
    assert ClickFilters(trigger="link").mongo_match() == {"trigger": {"$ne": "qr"}}
    assert ClickFilters(trigger="qr").matches_row('{"trigger": "qr"}')
    assert not ClickFilters(trigger="qr").matches_row('{"trigger": "link"}')
    with pytest.raises(PydanticValidationError):
        ClickFilters(trigger="email")
