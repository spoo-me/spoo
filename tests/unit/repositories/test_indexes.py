"""Unit tests for ensure_indexes."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId
from pymongo.errors import CollectionInvalid, OperationFailure


class TestEnsureIndexes:
    @pytest.mark.asyncio
    async def test_ensure_indexes_calls_create_index(self):
        from app.repositories.indexes import ensure_indexes

        # Build a mock db with mock collections
        db = MagicMock()
        users_col = AsyncMock()
        urls_v2_col = AsyncMock()
        clicks_col = AsyncMock()
        api_keys_col = AsyncMock()
        tokens_col = AsyncMock()

        page_layouts_col = AsyncMock()
        urls_legacy_col = AsyncMock()
        emojis_col = AsyncMock()
        app_grants_col = AsyncMock()
        feature_flags_col = AsyncMock()
        custom_domains_col = AsyncMock()
        reports_col = AsyncMock()
        report_submissions_col = AsyncMock()
        webhook_events_col = AsyncMock()
        webhook_endpoints_col = AsyncMock()
        webhook_deliveries_col = AsyncMock()
        safety_verdicts_col = AsyncMock()
        feed_domains_col = AsyncMock()
        scheduled_tasks_col = AsyncMock()
        subscriptions_col = AsyncMock()
        overrides_col = AsyncMock()
        ent_events_col = AsyncMock()
        csam_incidents_col = AsyncMock()

        db.__getitem__ = lambda self, name: {
            "users": users_col,
            "urlsV2": urls_v2_col,
            "tags": AsyncMock(),
            "urls": urls_legacy_col,
            "emojis": emojis_col,
            "clicks": clicks_col,
            "api-keys": api_keys_col,
            "verification-tokens": tokens_col,
            "page-layouts": page_layouts_col,
            "app-grants": app_grants_col,
            "feature_flags": feature_flags_col,
            "custom_domains": custom_domains_col,
            "reports": reports_col,
            "report_submissions": report_submissions_col,
            "webhook-events": webhook_events_col,
            "webhook-endpoints": webhook_endpoints_col,
            "webhook-deliveries": webhook_deliveries_col,
            "safety_verdicts": safety_verdicts_col,
            "safety_feed_domains": feed_domains_col,
            "scheduled_tasks": scheduled_tasks_col,
            "subscriptions": subscriptions_col,
            "entitlement_overrides": overrides_col,
            "entitlement_events": ent_events_col,
            "billing_events": AsyncMock(),
            "csam_incidents": csam_incidents_col,
        }[name]

        # create_collection raises CollectionInvalid when collection already exists
        db.create_collection = AsyncMock(side_effect=CollectionInvalid("clicks"))

        await ensure_indexes(db)

        # Check a few critical indexes
        users_col.create_index.assert_any_await([("email", 1)], unique=True)
        subscriptions_col.create_index.assert_any_await([("user_id", 1)], unique=True)
        subscriptions_col.create_index.assert_any_await(
            [("provider_ids.subscription_id", 1)], sparse=True
        )
        subscriptions_col.create_index.assert_any_await(
            [("status", 1), ("updated_at", 1)]
        )
        overrides_col.create_index.assert_any_await(
            [("user_id", 1), ("key", 1)], unique=True
        )
        ent_events_col.create_index.assert_any_await([("user_id", 1), ("at", -1)])
        ent_events_col.create_index.assert_any_await([("kind", 1), ("at", -1)])
        ent_events_col.create_index.assert_any_await(
            [("user_id", 1), ("kind", 1), ("period", 1)]
        )
        urls_v2_col.create_index.assert_any_await(
            [("owner_id", 1), ("long_url", 1)],
            name="owner_long_url",
            partialFilterExpression={
                "owner_id": {"$gt": ObjectId("000000000000000000000000")}
            },
        )
        # Erasure sweep: partial — holds only PENDING_DELETION/ERASING docs.
        users_col.create_index.assert_any_await(
            [("status", 1), ("purge_after", 1)],
            name="pending_deletion_sweep",
            partialFilterExpression={
                "status": {"$in": ["PENDING_DELETION", "ERASING"]}
            },
        )
        urls_v2_col.create_index.assert_any_await(
            [("owner_id", 1)],
            name="owner_claimed",
            partialFilterExpression={"claimed_at": {"$exists": True}},
        )
        page_layouts_col.create_index.assert_any_await(
            [("user_id", 1), ("page", 1)], unique=True
        )
        # Per-domain alias namespace via compound unique. The legacy
        # ``alias_1`` global unique is dropped (see test below).
        urls_v2_col.create_index.assert_any_await(
            [("domain", 1), ("alias", 1)], unique=True
        )
        urls_v2_col.drop_index.assert_any_await("alias_1")
        # Webhooks: the claim index and the coupled TTL pair.
        webhook_deliveries_col.create_index.assert_any_await(
            [("status", 1), ("next_attempt_at", 1)], name="ix_claim"
        )
        webhook_deliveries_col.create_index.assert_any_await(
            [("webhook_id", 1)], unique=True
        )
        webhook_events_col.create_index.assert_any_await([("event_id", 1)], unique=True)
        webhook_events_col.create_index.assert_any_await(
            [("created_at", 1)], expireAfterSeconds=2_592_000, name="ttl_created_at"
        )
        webhook_deliveries_col.create_index.assert_any_await(
            [("created_at", 1)], expireAfterSeconds=2_592_000, name="ttl_created_at"
        )
        # Safety verdicts: one per destination host.
        safety_verdicts_col.create_index.assert_any_await([("host", 1)], unique=True)
        safety_verdicts_col.create_index.assert_any_await([("registrable_domain", 1)])
        feed_domains_col.create_index.assert_any_await([("feed", 1), ("synced_at", 1)])
        # Destination decomposition: sparse dest_registrable on all three
        # url collections (pre-backfill docs lack `dest`).
        for _c in (urls_v2_col, urls_legacy_col, emojis_col):
            _c.create_index.assert_any_await(
                [("dest.registrable_domain", 1)], name="dest_registrable", sparse=True
            )
        # Secondary hosts exist only on v2 links (geo rules, pre-start page).
        urls_v2_col.create_index.assert_any_await(
            [("dest.secondary_hosts", 1)], name="dest_secondary_hosts", sparse=True
        )
        for _c in (urls_legacy_col, emojis_col):
            assert not any(
                call.kwargs.get("name") == "dest_secondary_hosts"
                for call in _c.create_index.await_args_list
            )
        # Scheduler: the task runner's claim index.
        scheduled_tasks_col.create_index.assert_any_await(
            [("enabled", 1), ("next_run_at", 1)], name="ix_claim"
        )
        urls_v2_col.create_index.assert_any_await([("owner_id", 1)])
        clicks_col.create_index.assert_any_await(
            [("meta.url_id", 1), ("clicked_at", -1)]
        )
        clicks_col.create_index.assert_any_await(
            [("meta.owner_id", 1), ("clicked_at", -1)]
        )
        clicks_col.create_index.assert_any_await(
            [("meta.domain", 1), ("clicked_at", -1)], sparse=True
        )
        api_keys_col.create_index.assert_any_await([("token_hash", 1)], unique=True)
        tokens_col.create_index.assert_any_await(
            [("expires_at", 1)], expireAfterSeconds=0
        )
        # Erasure's delete_by_user_or_email $or: the email branch needs its
        # own index (user_id branch rides the existing user_id index).
        tokens_col.create_index.assert_any_await([("email", 1)])
        app_grants_col.create_index.assert_any_await(
            [("user_id", 1), ("app_id", 1)], unique=True
        )
        app_grants_col.create_index.assert_any_await(
            [("user_id", 1), ("revoked_at", 1)]
        )
        app_grants_col.create_index.assert_any_await([("app_id", 1), ("revoked_at", 1)])
        feature_flags_col.create_index.assert_any_await([("name", 1)], unique=True)
        # Reports: dedupe+velocity storage keys on the (domain, code) pair —
        # domain null for the system default. Secondary indexes serve the
        # funnel's triage reads (velocity sort, status filter).
        reports_col.create_index.assert_any_await(
            [("domain", 1), ("code", 1)], unique=True
        )
        reports_col.create_index.assert_any_await([("last_reported_at", -1)])
        reports_col.create_index.assert_any_await([("status", 1)])
        # Erasure-cascade predicates: pull_reporter (multikey) and the two
        # $or branches of delete_by_reporter — each branch needs its index.
        reports_col.create_index.assert_any_await([("reporter_ids", 1)])
        report_submissions_col.create_index.assert_any_await([("created_at", -1)])
        report_submissions_col.create_index.assert_any_await([("reporter_id", 1)])
        report_submissions_col.create_index.assert_any_await([("reporter_email", 1)])
        custom_domains_col.create_index.assert_any_await(
            [("fqdn", 1)],
            unique=True,
            partialFilterExpression={
                "status": {"$in": ["pending", "verifying", "active", "suspended"]}
            },
            name="fqdn_unique_non_revoked",
        )
        custom_domains_col.create_index.assert_any_await(
            [("owner_id", 1), ("created_at", -1)]
        )
        custom_domains_col.create_index.assert_any_await(
            [("status", 1), ("last_verified_at", 1)]
        )
        users_col.create_index.assert_any_await([("storage_prefix", 1)], sparse=True)
        urls_v2_col.create_index.assert_any_await([("meta_tags.image", 1)], sparse=True)
        urls_v2_col.create_index.assert_any_await(
            [("qr_style.logo_url", 1)], sparse=True
        )
        csam_incidents_col.create_index.assert_any_await([("sha256", 1)])
        csam_incidents_col.create_index.assert_any_await([("owner_id", 1)], sparse=True)
        csam_incidents_col.create_index.assert_any_await([("created_at", -1)])

    @pytest.mark.asyncio
    async def test_ensure_indexes_creates_timeseries_collection(self):
        from app.repositories.indexes import ensure_indexes

        db = MagicMock()
        for_col = AsyncMock()
        db.__getitem__ = lambda self, name: for_col
        db.create_collection = AsyncMock(return_value=None)

        await ensure_indexes(db)

        db.create_collection.assert_awaited_once_with(
            "clicks",
            timeseries={
                "timeField": "clicked_at",
                "metaField": "meta",
                "granularity": "hours",
            },
        )

    @pytest.mark.asyncio
    async def test_drop_alias_1_swallows_index_not_found(self):
        # On boots after the legacy alias_1 has been dropped, drop_index
        # raises OperationFailure code 27. Must be silently swallowed so
        # ensure_indexes stays idempotent.
        from app.repositories.indexes import ensure_indexes

        db = MagicMock()
        col = AsyncMock()
        not_found = OperationFailure("alias_1 not found", code=27)
        col.drop_index = AsyncMock(side_effect=not_found)
        db.__getitem__ = lambda self, name: col
        db.create_collection = AsyncMock(side_effect=CollectionInvalid("clicks"))

        # Must not raise.
        await ensure_indexes(db)
        col.drop_index.assert_any_await("alias_1")

    @pytest.mark.asyncio
    async def test_sweep_index_recreated_on_options_conflict(self):
        # Deploys carrying the old PENDING_DELETION-only partial filter hit
        # code 85 — the index must be drop-recreated, not left stale.
        from app.repositories.indexes import ensure_indexes

        db = MagicMock()
        col = AsyncMock()
        conflict = OperationFailure("options conflict", code=85)

        async def create_index(keys, **kwargs):
            if (
                kwargs.get("name") == "pending_deletion_sweep"
                and not col.drop_index.await_count
            ):
                raise conflict
            return None

        col.create_index = AsyncMock(side_effect=create_index)
        col.drop_index = AsyncMock()
        db.__getitem__ = lambda self, name: col
        db.create_collection = AsyncMock(side_effect=CollectionInvalid("clicks"))

        await ensure_indexes(db)

        col.drop_index.assert_any_await("pending_deletion_sweep")
        # Recreated with the new $in filter after the drop.
        col.create_index.assert_any_await(
            [("status", 1), ("purge_after", 1)],
            name="pending_deletion_sweep",
            partialFilterExpression={
                "status": {"$in": ["PENDING_DELETION", "ERASING"]}
            },
        )

    @pytest.mark.asyncio
    async def test_sweep_index_recreate_tolerates_racing_drop(self):
        """Rolling deploy: two instances hit code 85 together; the loser's
        drop_index gets code 27 (IndexNotFound). Recreating is still correct,
        so startup must swallow it (same guard as _ensure_ttl_index)."""
        from app.repositories.indexes import ensure_indexes

        db = MagicMock()
        col = AsyncMock()
        conflict = OperationFailure("options conflict", code=85)
        not_found = OperationFailure("index not found", code=27)

        async def create_index(keys, **kwargs):
            if (
                kwargs.get("name") == "pending_deletion_sweep"
                and not col.drop_index.await_count
            ):
                raise conflict
            return None

        async def drop_index(name):
            if name == "pending_deletion_sweep":
                raise not_found
            return None

        col.create_index = AsyncMock(side_effect=create_index)
        col.drop_index = AsyncMock(side_effect=drop_index)
        db.__getitem__ = lambda self, name: col
        db.create_collection = AsyncMock(side_effect=CollectionInvalid("clicks"))

        # Must not raise.
        await ensure_indexes(db)

        col.drop_index.assert_any_await("pending_deletion_sweep")
        # Recreated even though the racing instance won the drop.
        col.create_index.assert_any_await(
            [("status", 1), ("purge_after", 1)],
            name="pending_deletion_sweep",
            partialFilterExpression={
                "status": {"$in": ["PENDING_DELETION", "ERASING"]}
            },
        )

    @pytest.mark.asyncio
    async def test_sweep_index_drop_propagates_non_index_not_found(self):
        # Only IndexNotFound is a benign race — anything else (permissions,
        # connection loss) must fail startup, not be papered over.
        from app.repositories.indexes import ensure_indexes

        db = MagicMock()
        col = AsyncMock()
        conflict = OperationFailure("options conflict", code=85)
        perm_err = OperationFailure("not authorized", code=13)  # Unauthorized

        async def create_index(keys, **kwargs):
            if kwargs.get("name") == "pending_deletion_sweep":
                raise conflict
            return None

        async def drop_index(name):
            if name == "pending_deletion_sweep":
                raise perm_err
            return None

        col.create_index = AsyncMock(side_effect=create_index)
        col.drop_index = AsyncMock(side_effect=drop_index)
        db.__getitem__ = lambda self, name: col
        db.create_collection = AsyncMock(side_effect=CollectionInvalid("clicks"))

        with pytest.raises(OperationFailure) as exc_info:
            await ensure_indexes(db)
        assert exc_info.value.code == 13

    @pytest.mark.asyncio
    async def test_drop_alias_1_propagates_other_errors(self):
        # Any drop_index failure that ISN'T IndexNotFound must propagate —
        # silent swallowing of e.g. permission errors would mask real bugs.
        from app.repositories.indexes import ensure_indexes

        db = MagicMock()
        col = AsyncMock()
        perm_err = OperationFailure("not authorized", code=13)  # Unauthorized
        col.drop_index = AsyncMock(side_effect=perm_err)
        db.__getitem__ = lambda self, name: col
        db.create_collection = AsyncMock(side_effect=CollectionInvalid("clicks"))

        with pytest.raises(OperationFailure):
            await ensure_indexes(db)
