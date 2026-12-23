"""
Repository for the `urlsV2` MongoDB collection.

All methods are async and return typed Pydantic document models.
Errors are handled by BaseRepository — domain methods delegate to
shared CRUD helpers.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.infrastructure.logging import get_logger
from app.repositories.base import BaseRepository
from app.schemas.models.base import ANONYMOUS_OWNER_ID
from app.schemas.models.url import UrlStatus, UrlV2Doc
from app.shared.url_utils import SINGLE_DESTINATION_FIELDS, parse_destination

log = get_logger(__name__)


def dest_host_filter(host: str) -> dict:
    """A host verdict reaches links that hide the host in a geo rule or a
    variant, not only links whose long_url points there. The legacy urls and
    emojis collections carry no rules, so their host-only queries stay
    complete without this."""
    return {"$or": [{"dest.host": host}, {"dest.secondary_hosts": host}]}


# Every host a link can route to, for grouping: main plus secondary.
_ALL_HOSTS = {"$setUnion": [["$dest.host"], {"$ifNull": ["$dest.secondary_hosts", []]}]}
# Every URL the link routes to; the sweeps pick the one on the host they emit.
_ALL_URLS = {
    "$concatArrays": [
        ["$long_url"],
        {
            "$map": {
                "input": {"$objectToArray": {"$ifNull": ["$geo_rules", {}]}},
                "as": "rule",
                "in": "$$rule.v",
            }
        },
        {
            "$map": {
                "input": {"$ifNull": ["$ab_variants", []]},
                "as": "v",
                "in": "$$v.url",
            }
        },
        *(
            {"$cond": [{"$eq": [{"$type": f"${field}"}, "string"]}, [f"${field}"], []]}
            for field in SINGLE_DESTINATION_FIELDS
        ),
    ]
}
# (host, registrable) pairs for every destination; secondary_registrable is
# index-aligned with secondary_hosts by construction (UrlDestination.for_link).
# $zip stops at the shorter list: a doc stamped before secondary_registrable
# existed yields no pairs until the backfill's second pass re-stamps it.
_HOST_PAIRS = {
    "$concatArrays": [
        [["$dest.host", "$dest.registrable_domain"]],
        {
            "$zip": {
                "inputs": [
                    {"$ifNull": ["$dest.secondary_hosts", []]},
                    {"$ifNull": ["$dest.secondary_registrable", []]},
                ]
            }
        },
    ]
}


# Mongo caps a single query document at 16MB; a host-wide block can name
# tens of thousands of (alias, domain) pairs, so the $or is chunked.
_ALIAS_CHUNK = 1_000


def _alias_chunks(
    pairs: list[tuple[str, str]],
) -> list[list[dict[str, str]]]:
    clauses = [{"alias": a, "domain": d} for a, d in pairs]
    return [clauses[i : i + _ALIAS_CHUNK] for i in range(0, len(clauses), _ALIAS_CHUNK)]


def _host_samples(docs: list[dict]) -> list[tuple[str, str]]:
    """(host, sample URL on that host) per grouped row. A secondary host's
    sample must be the geo or variant URL, not the link's main destination,
    or the analyzer screens the wrong page."""
    out: list[tuple[str, str]] = []
    for d in docs:
        host = d.get("_id")
        if not host:
            continue
        urls = [u for u in d.get("urls") or [] if isinstance(u, str) and u]
        sample = next(
            (u for u in urls if (parse_destination(u) or {}).get("host") == host),
            urls[0] if urls else "",
        )
        out.append((host, sample))
    return out


# Matching ``None`` covers both null and absent in MongoDB.
_REUSE_UNSET_FIELDS = (
    "password",
    "max_clicks",
    "expire_after",
    "starts_at",
    "geo_rules",
    "ab_variants",
)


def reusable_link_query(owner_id: ObjectId, domain: str, long_url: str) -> dict:
    """Filter for the plain ACTIVE links ``find_reusable`` may hand back."""
    query: dict = {
        "owner_id": owner_id,
        "long_url": long_url,
        "domain": domain,
        "status": UrlStatus.ACTIVE,
        "block_bots": {"$ne": True},
    }
    query.update(dict.fromkeys(_REUSE_UNSET_FIELDS))
    return query


class UrlRepository(BaseRepository[UrlV2Doc]):
    async def find_by_alias(self, alias: str, domain: str) -> UrlV2Doc | None:
        """Find a URL by ``(alias, domain)``."""
        return await self._find_one({"alias": alias, "domain": domain})

    async def find_by_id(self, url_id: ObjectId) -> UrlV2Doc | None:
        """Find a URL document by its ObjectId."""
        return await self._find_one({"_id": url_id})

    async def find_by_id_and_owner(
        self, url_id: ObjectId, owner_id: ObjectId
    ) -> UrlV2Doc | None:
        """Find a URL by ObjectId, scoped to its owner.

        Ownership lives IN the query so a foreign id answers exactly like a
        missing one — read surfaces must not confirm that someone else's
        URL exists.
        """
        return await self._find_one({"_id": url_id, "owner_id": owner_id})

    async def find_by_alias_and_owner(
        self, alias: str, domain: str, owner_id: ObjectId
    ) -> UrlV2Doc | None:
        """Find a URL by ``(alias, domain)``, scoped to its owner.

        Same no-existence-oracle shape as ``find_by_id_and_owner`` — a
        foreign link is indistinguishable from a missing one.
        """
        return await self._find_one(
            {"alias": alias, "domain": domain, "owner_id": owner_id}
        )

    async def find_reusable(
        self, owner_id: ObjectId, domain: str, long_url: str
    ) -> UrlV2Doc | None:
        """Oldest ACTIVE link of ``owner_id`` on ``domain`` that redirects
        every visitor straight to ``long_url``; ``_id`` breaks timestamp ties.

        Links with a password, click limit, expiry, schedule, geo rules,
        A/B variants or bot blocking never match: they gate or reroute
        visitors, so handing one back would surprise the caller. Cosmetic
        settings (tags, QR style, a custom preview) do not block reuse.
        """
        query = reusable_link_query(owner_id, domain, long_url)
        docs = await self._find_many(
            query, sort=[("created_at", 1), ("_id", 1)], limit=1
        )
        return docs[0] if docs else None

    async def insert(self, doc: dict) -> ObjectId:
        """Insert a new URL document. Returns the inserted _id."""
        return await self._insert(doc)

    async def update(self, url_id: ObjectId, update_ops: dict) -> bool:
        """Apply a MongoDB update document to a URL.

        Returns True if the document was matched (and potentially modified).
        """
        return await self._update({"_id": url_id}, update_ops)

    async def delete(self, url_id: ObjectId) -> bool:
        """Hard-delete a URL document. Returns True if a document was deleted."""
        return await self._delete({"_id": url_id})

    async def claim_by_token_hash(
        self,
        url_id: ObjectId,
        token_hash: str,
        new_owner_id: ObjectId,
        claimed_at: datetime,
    ) -> bool:
        """CAS-transfer an anonymous URL to *new_owner_id*.

        Hash + anonymous owner live in the filter, so races and burned
        tokens match nothing. Hash unset on success — single use.
        """
        return await self._update(
            {
                "_id": url_id,
                "claim_token_hash": token_hash,
                "owner_id": ANONYMOUS_OWNER_ID,
            },
            {
                "$set": {
                    "owner_id": new_owner_id,
                    "claimed_at": claimed_at,
                    "updated_at": claimed_at,
                },
                "$unset": {"claim_token_hash": ""},
            },
        )

    async def count_claimed(self, owner_id: ObjectId) -> int:
        """How many links the owner has claimed in (``claimed_at`` present).

        Backs the per-account claim ceiling; served by the owner_claimed
        partial index.
        """
        return await self._count(
            {"owner_id": owner_id, "claimed_at": {"$exists": True}}
        )

    async def list_claimed_ids(
        self, owner_id: ObjectId, *, limit: int = 1024
    ) -> list[ObjectId]:
        """ids of the owner's claimed-in links (``claimed_at`` present).

        Served by the owner_claimed partial index (holds only claimed
        links platform-wide — sub-ms). The cap is a backstop above the
        write-side claim ceiling: unreachable by construction, so a full
        cursor means something bypassed the ceiling and scope=all stats
        are silently undercounting — exactly what the warning is for.
        """
        try:
            cursor = self._col.find(
                {"owner_id": owner_id, "claimed_at": {"$exists": True}},
                {"_id": 1},
            ).limit(limit)
            ids = [d["_id"] async for d in cursor]
        except PyMongoError as exc:
            log.error(
                "repo_list_claimed_ids_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
        if len(ids) >= limit:
            log.warning(
                "claimed_ids_truncated",
                owner_id=str(owner_id),
                limit=limit,
            )
        return ids

    async def record_meta_image_validation(
        self, url_id: ObjectId, image_url: str, meta: dict
    ) -> bool:
        """CAS-write async image-validation results.

        Filtering on the CURRENT image URL means a user edit that raced the
        validator makes this a no-op instead of clobbering the new image.
        """
        return await self._update(
            {"_id": url_id, "meta_tags.image": image_url},
            {"$set": {"meta_tags.image_meta": meta}},
        )

    async def clear_meta_image(self, url_id: ObjectId, image_url: str) -> bool:
        """CAS-clear an image that failed async validation."""
        return await self._update(
            {"_id": url_id, "meta_tags.image": image_url},
            {"$set": {"meta_tags.image": None, "meta_tags.image_meta": None}},
        )

    async def list_aliases_by_owner_and_domain(
        self, owner_id: ObjectId, domain: str
    ) -> list[str]:
        """Return all aliases owned by *owner_id* under *domain*.

        Used by bulk-delete to drive cache invalidation. Two-step (list then
        delete) trades atomicity for explicit cache cleanup — a cache miss
        post-delete is correct behavior anyway.
        """
        try:
            cursor = self._col.find(
                {"owner_id": owner_id, "domain": domain},
                projection={"alias": 1, "_id": 0},
            )
            docs = await cursor.to_list(length=None)
            return [d["alias"] for d in docs if "alias" in d]
        except PyMongoError as exc:
            log.error(
                "repo_list_aliases_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def delete_many_by_owner_and_domain(
        self, owner_id: ObjectId, domain: str, *, retain_blocked: bool = False
    ) -> int:
        """Bulk-delete all URLs owned by *owner_id* under *domain*.

        Both filters required defensively — a missing or empty arg here would
        silently delete more than intended. ``retain_blocked`` is the
        account-erasure mode: BLOCKED docs survive (abuse audit trail +
        alias reservation, same exclusion as ``delete_by_owner``) so the
        domain cascade can never hard-delete what the owner-wide erasure
        step just retained. The interactive domain cascades leave it off.
        """
        if not owner_id or not domain:
            raise ValueError("owner_id and domain are both required for bulk delete")
        query: dict = {"owner_id": owner_id, "domain": domain}
        if retain_blocked:
            query["status"] = {"$ne": UrlStatus.BLOCKED.value}
        try:
            result = await self._col.delete_many(query)
            return int(result.deleted_count or 0)
        except PyMongoError as exc:
            log.error(
                "repo_delete_many_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def iter_by_owner(self, owner_id: ObjectId) -> AsyncIterator[UrlV2Doc]:
        """Stream every URL the owner has, across all domains.

        Drives the account-erasure per-link cache/edge purge; the deletion
        itself is a separate bulk call (two-step like the domain cascade —
        a cache miss after delete is correct behavior anyway). Refuses the
        anonymous sentinel, mirroring ``delete_by_owner``.
        """
        if not owner_id or owner_id == ANONYMOUS_OWNER_ID:
            raise ValueError("owner_id must be a real account id")
        try:
            async for doc in self._col.find({"owner_id": owner_id}):
                yield UrlV2Doc.from_mongo(doc)  # type: ignore[misc]
        except PyMongoError as exc:
            log.error(
                "repo_iter_by_owner_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

    async def delete_by_owner(self, owner_id: ObjectId) -> int:
        """Bulk-delete the owner's URLs across every domain — except BLOCKED.

        Account-erasure only — unlike the domain-scoped bulk deletes there
        is deliberately no domain guard. BLOCKED docs are excluded: they are
        the abuse audit trail and the alias reservation (see
        ``scrub_blocked_owner_pii``), and deleting them would free aliases
        still circulating in phishing mail. Refuses the anonymous sentinel
        so a bug can never mass-delete unclaimed links. Returns the number
        of documents deleted.
        """
        if not owner_id or owner_id == ANONYMOUS_OWNER_ID:
            raise ValueError("owner_id must be a real account id")
        return await self._delete_many(
            {"owner_id": owner_id, "status": {"$ne": UrlStatus.BLOCKED.value}}
        )

    async def scrub_blocked_owner_pii(
        self, owner_id: ObjectId, *, domain: str | None = None
    ) -> int:
        """Strip creator PII off the owner's BLOCKED docs, in place.

        Erasure retains BLOCKED links under GDPR Art. 17(3) (abuse
        prevention): ``owner_id``, status, alias, and the ``blocked_*``
        audit fields stay so the enforcement record survives and the alias
        can never be re-registered by the next phisher. Everything that
        identifies the creator as a person goes: ``creation_ip``, the
        ``meta_tags.updated_ip`` audit mirror, and the link ``password``.
        ``domain`` narrows the scrub to one fqdn (the erasure domain
        cascade); None scrubs owner-wide. Returns the number of BLOCKED
        docs retained (matched, not modified — an already-scrubbed doc
        still counts as retained).
        """
        if not owner_id or owner_id == ANONYMOUS_OWNER_ID:
            raise ValueError("owner_id must be a real account id")
        query: dict = {"owner_id": owner_id, "status": UrlStatus.BLOCKED.value}
        if domain is not None:
            query["domain"] = domain
        try:
            result = await self._col.update_many(
                query,
                {
                    "$unset": {
                        "creation_ip": "",
                        "meta_tags.updated_ip": "",
                        "password": "",
                    }
                },
            )
            return int(result.matched_count or 0)
        except PyMongoError as exc:
            log.error(
                "repo_scrub_blocked_pii_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

    async def find_by_ids_and_owner(
        self, url_ids: list[ObjectId], owner_id: ObjectId
    ) -> list[UrlV2Doc]:
        """Fetch the subset of *url_ids* owned by *owner_id*.

        The ownership-scoped batch fetch behind /urls/bulk/*: ownership is
        enforced IN the query so a foreign id simply doesn't come back —
        never as a post-fetch compare (fail closed). Both filters required
        defensively, mirroring the bulk-delete guard below.
        """
        if not url_ids or not owner_id:
            raise ValueError("url_ids and owner_id are both required for bulk fetch")
        try:
            cursor = self._col.find({"_id": {"$in": url_ids}, "owner_id": owner_id})
            docs = await cursor.to_list(length=None)
            return [UrlV2Doc.from_mongo(doc) for doc in docs]
        except PyMongoError as exc:
            log.error(
                "repo_find_by_ids_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def delete_by_ids_and_owner(
        self, url_ids: list[ObjectId], owner_id: ObjectId
    ) -> int:
        """Bulk-delete exactly *url_ids* if owned by *owner_id*.

        Both filters required defensively — the compound filter keeps the
        write fail-closed even if a caller's pre-fetch went stale.
        """
        if not url_ids or not owner_id:
            raise ValueError("url_ids and owner_id are both required for bulk delete")
        try:
            result = await self._col.delete_many(
                {"_id": {"$in": url_ids}, "owner_id": owner_id}
            )
            return int(result.deleted_count or 0)
        except PyMongoError as exc:
            # Distinct from the domain-cascade's repo_delete_many_failed:
            # a targeted by-ids delete failing is a different triage story
            # than a domain-wide wipe failing.
            log.error(
                "repo_delete_by_ids_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def update_by_ids_and_owner(
        self, url_ids: list[ObjectId], owner_id: ObjectId, set_ops: dict
    ) -> int:
        """Apply one ``$set`` to exactly *url_ids* if owned by *owner_id*.

        Same defensive posture as the bulk delete above; *set_ops* is the
        bare field map (the ``$set`` wrapper is applied here).
        """
        if not url_ids or not owner_id:
            raise ValueError("url_ids and owner_id are both required for bulk update")
        if not set_ops:
            raise ValueError("set_ops must not be empty")
        try:
            result = await self._col.update_many(
                {"_id": {"$in": url_ids}, "owner_id": owner_id}, {"$set": set_ops}
            )
            return int(result.modified_count or 0)
        except DuplicateKeyError:
            # Expected outcome, not a failure: the (domain, alias) unique
            # index arbitrates alias races on domain moves and the caller
            # maps the violation to a per-item conflict. Logging this at
            # ERROR would page people for working-as-designed behavior.
            raise
        except PyMongoError as exc:
            log.error(
                "repo_update_many_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def apply_by_ids_and_owner(
        self, url_ids: list[ObjectId], owner_id: ObjectId, update: dict | list
    ) -> int:
        """Apply a raw update (operator document or aggregation pipeline) to
        exactly *url_ids* if owned by *owner_id*. The caller supplies the
        operators; ``update_by_ids_and_owner`` stays the ``$set``-only twin.
        """
        if not url_ids or not owner_id:
            raise ValueError("url_ids and owner_id are both required for bulk update")
        if not update:
            raise ValueError("update must not be empty")
        try:
            result = await self._col.update_many(
                {"_id": {"$in": url_ids}, "owner_id": owner_id}, update
            )
            return int(result.modified_count or 0)
        except PyMongoError as exc:
            log.error(
                "repo_update_many_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def list_ids_by_owner_and_tag_ids(
        self, owner_id: ObjectId, tag_ids: list[ObjectId]
    ) -> list[ObjectId]:
        """Every id of the owner's links carrying any of *tag_ids* (multikey
        index). Uncapped on purpose: a clipped list would make tag-scoped
        stats silently undercount, and an account's own link count bounds it."""
        if not owner_id or not tag_ids:
            raise ValueError("owner_id and tag_ids are both required")
        try:
            cursor = self._col.find(
                {"owner_id": owner_id, "tag_ids": {"$in": tag_ids}}, {"_id": 1}
            )
            ids = [d["_id"] async for d in cursor]
        except PyMongoError as exc:
            log.error(
                "repo_list_ids_by_tags_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise
        return ids

    async def count_tag_ids_by_owner(self, owner_id: ObjectId) -> dict[ObjectId, int]:
        """Links per tag id over the owner's links."""
        if not owner_id:
            raise ValueError("owner_id is required")
        pipeline = [
            {"$match": {"owner_id": owner_id, "tag_ids.0": {"$exists": True}}},
            {"$unwind": "$tag_ids"},
            {"$group": {"_id": "$tag_ids", "count": {"$sum": 1}}},
        ]
        rows = await self._aggregate(pipeline)
        return {row["_id"]: int(row["count"]) for row in rows}

    async def pull_tag_id_by_owner(self, owner_id: ObjectId, tag_id: ObjectId) -> int:
        """Strip one tag id from every link the owner has; returns links modified."""
        if not owner_id or not tag_id:
            raise ValueError("owner_id and tag_id are both required")
        try:
            result = await self._col.update_many(
                {"owner_id": owner_id, "tag_ids": tag_id},
                {"$pull": {"tag_ids": tag_id}},
            )
            return int(result.modified_count or 0)
        except PyMongoError as exc:
            log.error(
                "repo_update_many_failed",
                collection=self._collection_name,
                error=str(exc),
            )
            raise

    async def check_alias_exists(self, alias: str, domain: str) -> bool:
        """Return True if the alias is taken under the given domain namespace."""
        doc = await self._find_one_raw({"alias": alias, "domain": domain}, {"_id": 1})
        return doc is not None

    # ── Safety enforcement surface ────────────────────────────────────────
    # Equality matches on dest.host (sparse index). Docs predating the backfill
    # don't match — the backfill runs before enforcement is enabled.

    async def list_by_dest_host_with_urls(
        self, host: str, *, limit: int = 50_000
    ) -> list[tuple[str, str, str]]:
        """(alias, domain, long_url) of every link pointing at *host*,
        deliberately status-blind: a re-delivered block must still evict
        entries the first attempt flipped but failed to evict."""
        cursor = self._col.find(
            dest_host_filter(host),
            {"alias": 1, "domain": 1, "long_url": 1},
        ).limit(limit)
        docs = await cursor.to_list(length=limit)
        if len(docs) >= limit:
            log.warning(
                "dest_host_listing_truncated",
                collection=self._collection_name,
                host=host,
                limit=limit,
            )
        return [(d["alias"], d.get("domain", ""), d.get("long_url", "")) for d in docs]

    async def unblock_by_dest_host(self, host: str) -> int:
        """Remove *host* as a block cause and reactivate the links that have
        no cause left. A link also blocked for another of its destinations
        stays BLOCKED; a per-link block (``blocked_hosts`` null) is never
        touched by a host unblock. Blocks stamped before ``blocked_hosts``
        existed were host-of-long_url blocks, so they match on ``dest.host``.
        Scoped to docs carrying ``blocked_reason`` so a manual operator ban is
        never undone. Stamps stay; ``unblocked_at`` records the reversal."""
        now = datetime.now(timezone.utc)
        await self._col.update_many(
            {"blocked_hosts": host, "status": UrlStatus.BLOCKED.value},
            {"$pull": {"blocked_hosts": host}},
        )
        result = await self._col.update_many(
            {
                "$or": [
                    {**dest_host_filter(host), "blocked_hosts": []},
                    {"blocked_hosts": {"$exists": False}, "dest.host": host},
                ],
                "status": UrlStatus.BLOCKED.value,
                "blocked_reason": {"$exists": True},
            },
            {
                "$set": {
                    "status": UrlStatus.ACTIVE.value,
                    "unblocked_at": now,
                    "updated_at": now,
                }
            },
        )
        return int(result.modified_count)

    async def list_active_owned_by_dest_host(
        self, host: str, *, limit: int = 1_000
    ) -> list[UrlV2Doc]:
        """Full docs for OWNED active links to *host* — the link.blocked
        event set (anonymous links have no possible webhook subscriber)."""
        cursor = self._col.find(
            {
                **dest_host_filter(host),
                "status": UrlStatus.ACTIVE.value,
                "owner_id": {"$ne": ANONYMOUS_OWNER_ID},
            }
        ).limit(limit)
        docs = await cursor.to_list(length=limit)
        if len(docs) >= limit:
            # Owners past the cap get no link.blocked event at all.
            log.warning("owned_event_set_truncated", host=host, limit=limit)
        return [UrlV2Doc.from_mongo(d) for d in docs]

    async def list_active_hosts_by_registrable(
        self, registrable_domain: str, *, limit: int = 200
    ) -> list[tuple[str, str]]:
        """Distinct ACTIVE destination hosts under one registrable domain,
        each with a sample long_url — the feed-delta sweep's fan-out unit
        (verdicts are host-keyed, feeds are domain-keyed)."""
        pipeline = [
            {
                "$match": {
                    "$or": [
                        {"dest.registrable_domain": registrable_domain},
                        {"dest.secondary_registrable": registrable_domain},
                    ],
                    "status": UrlStatus.ACTIVE.value,
                }
            },
            {"$project": {"pairs": _HOST_PAIRS, "urls": _ALL_URLS}},
            {"$unwind": "$pairs"},
            {"$match": {"pairs.1": registrable_domain}},
            {
                "$group": {
                    "_id": {"$arrayElemAt": ["$pairs", 0]},
                    "urls": {"$first": "$urls"},
                }
            },
            {"$limit": limit},
        ]
        docs = await self._aggregate(pipeline)
        if len(docs) >= limit:
            # Loud truncation: silence would read as full coverage.
            log.warning(
                "feed_delta_hosts_truncated",
                registrable_domain=registrable_domain,
                limit=limit,
            )
        return _host_samples(docs)

    async def list_recent_destination_hosts(
        self, since: datetime, *, limit: int = 20_000
    ) -> list[tuple[str, str]]:
        """Distinct destination hosts of links created since *since*, each
        with a sample long_url. Rides the _id index (ObjectIds embed their
        creation time) — no extra index needed for the screening sweep."""
        since_id = ObjectId.from_datetime(since)
        pipeline = [
            {"$match": {"_id": {"$gte": since_id}, "dest.host": {"$exists": True}}},
            {"$project": {"hosts": _ALL_HOSTS, "urls": _ALL_URLS}},
            {"$unwind": "$hosts"},
            {
                "$group": {
                    "_id": "$hosts",
                    "urls": {"$first": "$urls"},
                }
            },
            {"$limit": limit},
        ]
        docs = await self._aggregate(pipeline)
        return _host_samples(docs)

    async def list_active_owned_by_aliases(
        self, pairs: list[tuple[str, str]], *, limit: int = 1_000
    ) -> list[UrlV2Doc]:
        """Full docs for OWNED active links among *(alias, domain)* pairs —
        the link.blocked event set for a per-link block."""
        if not pairs:
            return []
        docs: list[dict] = []
        for chunk in _alias_chunks(pairs):
            if len(docs) >= limit:
                break
            cursor = self._col.find(
                {
                    "$or": chunk,
                    "status": UrlStatus.ACTIVE.value,
                    "owner_id": {"$ne": ANONYMOUS_OWNER_ID},
                }
            ).limit(limit - len(docs))
            docs.extend(await cursor.to_list(length=limit - len(docs)))
        return [UrlV2Doc.from_mongo(d) for d in docs]

    async def block_active_by_aliases(
        self, pairs: list[tuple[str, str]], *, reason: str
    ) -> int:
        """Flip specific ACTIVE links to BLOCKED by (alias, domain). The
        per-link enforcement path: a compromised legitimate site or a
        redirector endpoint gets its aliases blocked without a host-wide
        verdict — which makes the doc-level ``blocked_reason`` the ONLY
        reason-of-record for these. Idempotent like the host-wide flip."""
        if not pairs:
            return 0
        now = datetime.now(timezone.utc)
        modified = 0
        for chunk in _alias_chunks(pairs):
            result = await self._col.update_many(
                {"$or": chunk, "status": UrlStatus.ACTIVE.value},
                {
                    "$set": {
                        "status": UrlStatus.BLOCKED.value,
                        "updated_at": now,
                        "blocked_at": now,
                        "blocked_reason": reason,
                        # Per-link cause: a host unblock never reactivates it.
                        "blocked_hosts": None,
                    }
                },
            )
            modified += int(result.modified_count)
        return modified

    async def destination_history(self, host: str) -> dict:
        """First-party history of a destination host — the deep tier's
        strongest FREE signal. One aggregation over the dest.host index:
        how many links point here, the anon/owned split, total clicks, and
        the earliest sighting. All facts we already own; no network."""
        pipeline = [
            {"$match": dest_host_filter(host)},
            {
                "$group": {
                    "_id": None,
                    "link_count": {"$sum": 1},
                    "anon_count": {
                        "$sum": {
                            "$cond": [
                                {"$eq": ["$owner_id", ANONYMOUS_OWNER_ID]},
                                1,
                                0,
                            ]
                        }
                    },
                    "total_clicks": {"$sum": {"$ifNull": ["$total_clicks", 0]}},
                    "distinct_owners": {"$addToSet": "$owner_id"},
                    "first_seen": {"$min": "$_id"},
                    "edited_count": {
                        "$sum": {"$cond": [{"$ifNull": ["$updated_at", False]}, 1, 0]}
                    },
                }
            },
        ]
        docs = await self._aggregate(pipeline)
        if not docs:
            return {
                "link_count": 0,
                "anon_count": 0,
                "owned_count": 0,
                "distinct_owners": 0,
                "total_clicks": 0,
                "first_seen": None,
                "edited_count": 0,
            }
        d = docs[0]
        owners = [o for o in d.get("distinct_owners", []) if o != ANONYMOUS_OWNER_ID]
        first = d.get("first_seen")
        return {
            "link_count": d.get("link_count", 0),
            "anon_count": d.get("anon_count", 0),
            "owned_count": d.get("link_count", 0) - d.get("anon_count", 0),
            "distinct_owners": len(owners),
            "total_clicks": d.get("total_clicks", 0),
            "first_seen": (
                first.generation_time.isoformat() if first is not None else None
            ),
            "edited_count": d.get("edited_count", 0),
        }

    async def host_breadth(self, host: str, *, sample: int = 8) -> dict:
        """How WIDELY a destination host is used on the platform — the
        evidence for deciding whether abuse is the host or one path on it.

        A host with hundreds of links across many distinct paths and many
        distinct creators is a shared platform (Google Sites, raw
        githubusercontent, a website builder): blocking it host-wide
        punishes every unrelated tenant. A host whose every link is the
        same handful of paths from one anonymous creator is a purpose-built
        destination. Also reports how many of its links are ALREADY blocked
        — a host with a long history of blocked links has earned less
        benefit of the doubt.
        """
        pipeline = [
            {"$match": dest_host_filter(host)},
            {
                "$group": {
                    "_id": None,
                    "total": {"$sum": 1},
                    "blocked": {
                        "$sum": {
                            "$cond": [
                                {"$eq": ["$status", UrlStatus.BLOCKED.value]},
                                1,
                                0,
                            ]
                        }
                    },
                    "paths": {"$addToSet": "$long_url"},
                    "creators": {"$addToSet": "$owner_id"},
                    "aliases": {"$addToSet": "$alias"},
                }
            },
        ]
        docs = await self._aggregate(pipeline)
        if not docs:
            return {
                "total_links": 0,
                "blocked_links": 0,
                "distinct_urls": 0,
                "distinct_creators": 0,
                "sample_urls": [],
                "sample_aliases": [],
            }
        d = docs[0]
        urls = d.get("paths", []) or []
        aliases = [a for a in (d.get("aliases", []) or []) if a]
        return {
            "total_links": d.get("total", 0),
            "blocked_links": d.get("blocked", 0),
            "distinct_urls": len(urls),
            "distinct_creators": len(d.get("creators", []) or []),
            "sample_urls": urls[:sample],
            # Personal-name aliases on throwaway pages: the identity-abuse signature.
            "sample_aliases": aliases[:sample],
        }

    async def block_active_by_dest_host(self, host: str, *, reason: str) -> int:
        """Flip every ACTIVE link pointing at *host* to BLOCKED. Returns the
        number of links flipped. Idempotent: already-BLOCKED links no longer
        match the filter. ``blocked_at``/``blocked_reason`` are the per-link
        audit trail — ``updated_at`` is lossy, these survive later edits."""
        now = datetime.now(timezone.utc)
        result = await self._col.update_many(
            {**dest_host_filter(host), "status": UrlStatus.ACTIVE.value},
            {
                "$set": {
                    "status": UrlStatus.BLOCKED.value,
                    "updated_at": now,
                    "blocked_at": now,
                    "blocked_reason": reason,
                    "blocked_hosts": [host],
                }
            },
        )
        # Already-blocked links gain this host as a second cause; a pre-field
        # block's first cause is dest.host. Per-link blocks (null) are skipped.
        await self._col.update_many(
            {
                **dest_host_filter(host),
                "status": UrlStatus.BLOCKED.value,
                "blocked_reason": {"$exists": True},
                "$or": [
                    {"blocked_hosts": {"$type": "array"}},
                    {"blocked_hosts": {"$exists": False}},
                ],
            },
            [
                {
                    "$set": {
                        "blocked_hosts": {
                            "$setUnion": [
                                {
                                    "$ifNull": [
                                        "$blocked_hosts",
                                        {
                                            "$cond": [
                                                {
                                                    "$eq": [
                                                        {"$type": "$dest.host"},
                                                        "string",
                                                    ]
                                                },
                                                ["$dest.host"],
                                                [],
                                            ]
                                        },
                                    ]
                                },
                                [host],
                            ]
                        }
                    }
                }
            ],
        )
        return int(result.modified_count)

    async def increment_clicks(
        self,
        url_id: ObjectId,
        last_click_time: datetime | None = None,
        increment: int = 1,
        scan: bool = False,
    ) -> None:
        """Atomically increment total_clicks (and qr_scans for a QR scan) and
        update last_click timestamp."""
        click_time = last_click_time or datetime.now(timezone.utc)
        inc = {"total_clicks": increment}
        if scan:
            inc["qr_scans"] = increment
        await self._update(
            {"_id": url_id},
            {
                "$inc": inc,
                # $max: a retried older event must not move last_click backwards.
                "$max": {"last_click": click_time},
            },
        )

    async def expire_if_max_clicks(self, url_id: ObjectId, max_clicks: int) -> bool:
        """Conditionally expire the URL if total_clicks >= max_clicks.

        This is an atomic conditional update — not a read-then-write.
        Returns True only if the URL was actually expired (status changed),
        not if it was already EXPIRED. Uses ``modified_count`` to avoid
        duplicate expiration side-effects.
        """
        return await self._update_modified(
            {"_id": url_id, "total_clicks": {"$gte": max_clicks}},
            {"$set": {"status": UrlStatus.EXPIRED}},
        )

    async def expire_if_time_reached(self, url_id: ObjectId) -> bool:
        """Conditionally expire the URL if its expire_after has passed.

        Atomic conditional update mirroring ``expire_if_max_clicks`` —
        matches only ACTIVE docs so BLOCKED/INACTIVE are never clobbered.
        Returns True only if this call performed the flip (modified_count).
        ``$lte`` on a date never matches null/missing (BSON type
        bracketing), so no explicit null guard is needed.
        """
        return await self._update_modified(
            {
                "_id": url_id,
                "status": UrlStatus.ACTIVE,
                "expire_after": {"$lte": datetime.now(timezone.utc)},
            },
            {"$set": {"status": UrlStatus.EXPIRED}},
        )

    async def find_by_owner(
        self,
        query: dict,
        sort_field: str,
        sort_order: int,
        skip: int,
        limit: int,
    ) -> list[UrlV2Doc]:
        """Return a page of UrlV2Doc models matching *query*.

        The query must already include the owner_id filter (built by the
        service layer).
        """
        try:
            cursor = (
                self._col.find(query)
                .sort(sort_field, sort_order)
                .skip(skip)
                .limit(limit)
            )
            docs = await cursor.to_list(length=limit)
            return [UrlV2Doc.from_mongo(d) for d in docs]  # type: ignore[misc]
        except PyMongoError as exc:
            log.error(
                "repo_find_by_owner_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

    async def count_by_query(self, query: dict) -> int:
        """Count documents matching query."""
        return await self._count(query)

    async def find_by_image_url(
        self, image_url: str | None = None, *, sha256: str | None = None
    ) -> list[UrlV2Doc]:
        """Return every link referencing *image_url* or *sha256* in meta_tags or qr_style."""
        clauses: list[dict] = []
        if image_url:
            clauses.append({"meta_tags.image": image_url})
            clauses.append({"qr_style.logo_url": image_url})
        if sha256:
            pattern = f"/{re.escape(sha256.lower())}(?:\\.[a-z0-9]+)?$"
            clauses.append({"meta_tags.image": {"$regex": pattern, "$options": "i"}})
            clauses.append({"qr_style.logo_url": {"$regex": pattern, "$options": "i"}})
        if not clauses:
            return []
        try:
            cursor = self._col.find({"$or": clauses})
            docs = await cursor.to_list(length=None)
            return [UrlV2Doc.from_mongo(d) for d in docs]  # type: ignore[misc]
        except PyMongoError as exc:
            log.error(
                "repo_find_by_image_url_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

    async def remediate_image_url(
        self,
        image_url: str | None = None,
        *,
        sha256: str | None = None,
        block_links: bool = True,
        reason: str = "csam_image",
    ) -> int:
        """Strip matching image references from meta_tags and qr_style, optionally blocking links."""
        meta_clauses: list[dict] = []
        qr_clauses: list[dict] = []
        if image_url:
            meta_clauses.append({"meta_tags.image": image_url})
            qr_clauses.append({"qr_style.logo_url": image_url})
        if sha256:
            pattern = f"/{re.escape(sha256.lower())}(?:\\.[a-z0-9]+)?$"
            meta_clauses.append(
                {"meta_tags.image": {"$regex": pattern, "$options": "i"}}
            )
            qr_clauses.append(
                {"qr_style.logo_url": {"$regex": pattern, "$options": "i"}}
            )
        if not meta_clauses:
            return 0
        now = datetime.now(timezone.utc)
        block_fields: dict = (
            {
                "status": UrlStatus.BLOCKED.value,
                "blocked_at": now,
                "blocked_reason": reason,
            }
            if block_links
            else {}
        )
        meta_query = (
            meta_clauses[0] if len(meta_clauses) == 1 else {"$or": meta_clauses}
        )
        qr_query = qr_clauses[0] if len(qr_clauses) == 1 else {"$or": qr_clauses}
        try:
            r_meta = await self._col.update_many(
                meta_query,
                {
                    "$set": {
                        "meta_tags.image": None,
                        "meta_tags.image_meta": None,
                        "updated_at": now,
                        **block_fields,
                    }
                },
            )
            r_qr = await self._col.update_many(
                qr_query,
                {
                    "$set": {
                        "qr_style.logo_url": None,
                        "qr_style.logo": "none",
                        "updated_at": now,
                        **block_fields,
                    }
                },
            )
            return int(r_meta.modified_count + r_qr.modified_count)
        except PyMongoError as exc:
            log.error(
                "repo_remediate_image_url_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
