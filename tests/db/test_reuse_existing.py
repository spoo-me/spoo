"""``find_reusable`` against real documents and the real partial index:
null-or-absent matching and the planner's index choice are only ever
exercised here, not by the unit mocks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bson import ObjectId

from app.repositories.url_repository import UrlRepository, reusable_link_query
from app.schemas.models.base import ANONYMOUS_OWNER_ID

OWNER = ObjectId()
LONG_URL = "https://example.com/article/42"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _insert(real_db, alias: str, **overrides) -> ObjectId:
    doc = {
        "_id": ObjectId(),
        "alias": alias,
        "domain": "spoo.me",
        "owner_id": OWNER,
        "created_at": T0,
        "long_url": LONG_URL,
        "status": "ACTIVE",
        "total_clicks": 0,
        **overrides,
    }
    await real_db["urlsV2"].insert_one(doc)
    return doc["_id"]


async def _find(real_db, *, owner=OWNER, domain="spoo.me", long_url=LONG_URL):
    return await UrlRepository(real_db["urlsV2"]).find_reusable(owner, domain, long_url)


async def test_returns_the_oldest_matching_link(real_db):
    await _insert(real_db, "newer", created_at=T0 + timedelta(days=1))
    oldest = await _insert(real_db, "oldest")

    found = await _find(real_db)

    assert found is not None
    assert found.id == oldest


async def test_equal_timestamps_resolve_to_the_lowest_id(real_db):
    ids = [await _insert(real_db, f"tie{n}") for n in range(5)]

    found = await _find(real_db)

    assert found is not None
    assert found.id == min(ids)


async def test_matches_explicit_nulls_and_absent_fields_alike(real_db):
    """The create path writes unset options as null; older docs lack them."""
    await _insert(
        real_db,
        "nulls",
        block_bots=False,
        password=None,
        max_clicks=None,
        expire_after=None,
        starts_at=None,
        geo_rules=None,
        ab_variants=None,
    )

    found = await _find(real_db)

    assert found is not None
    assert found.alias == "nulls"


async def test_skips_links_that_do_not_behave_like_a_plain_one(real_db):
    await _insert(real_db, "pw", password="$argon2id$hash")
    await _insert(real_db, "bots", block_bots=True)
    await _insert(real_db, "clicks", max_clicks=10)
    await _insert(real_db, "expiry", expire_after=T0 + timedelta(days=9999))
    await _insert(real_db, "sched", starts_at=T0 + timedelta(days=9999))
    await _insert(real_db, "geo", geo_rules={"IN": "https://example.in/"})
    await _insert(
        real_db, "ab", ab_variants=[{"url": "https://example.com/b", "weight": 50}]
    )
    for status in ("INACTIVE", "EXPIRED", "BLOCKED"):
        await _insert(real_db, status.lower(), status=status)

    assert await _find(real_db) is None


async def test_scoped_to_owner_domain_and_exact_url(real_db):
    await _insert(real_db, "other-owner", owner_id=ObjectId())
    await _insert(real_db, "other-domain", domain="links.acme.com")
    await _insert(real_db, "other-url", long_url=LONG_URL + "?utm=1")

    assert await _find(real_db) is None
    assert (await _find(real_db, domain="links.acme.com")).alias == "other-domain"
    assert (await _find(real_db, long_url=LONG_URL + "?utm=1")).alias == "other-url"


async def test_lookup_is_served_by_the_partial_index(real_db):
    await _insert(real_db, "mine")
    for n in range(50):
        await _insert(real_db, f"noise{n}", long_url=f"https://example.com/{n}")

    plan = (
        await real_db["urlsV2"]
        .find(reusable_link_query(OWNER, "spoo.me", LONG_URL))
        .sort([("created_at", 1), ("_id", 1)])
        .limit(1)
        .explain()
    )

    assert "owner_long_url" in str(plan["queryPlanner"]["winningPlan"])
    assert plan["executionStats"]["totalDocsExamined"] == 1


async def test_anonymous_links_stay_out_of_the_index(real_db):
    await _insert(real_db, "anon", owner_id=ANONYMOUS_OWNER_ID)
    await _insert(real_db, "mine")

    hinted = (
        await real_db["urlsV2"].find({}).hint("owner_long_url").to_list(length=None)
    )

    assert [d["alias"] for d in hinted] == ["mine"]
