"""Unit tests for Pro/billing email triggers and idempotency in BillingService."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from bson import ObjectId

from app.config import BillingSettings
from app.infrastructure.cache.entitlement_cache import EntitlementCache
from app.repositories.billing_event_repository import BillingEventRepository
from app.repositories.entitlement_event_repository import EntitlementEventRepository
from app.repositories.entitlement_override_repository import (
    EntitlementOverrideRepository,
)
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.billing import BillingService, PaddleProvider
from app.services.entitlements import EntitlementService, SubscriptionEvent
from tests.fake_mongo import FakeCollection, FakeRedis

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "paddle"
USER_ID = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
SECRET = "pdl_ntfset_test_secret"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _sign(raw: bytes) -> str:
    ts = int(time.time())
    h1 = hmac.new(SECRET.encode(), f"{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    return f"ts={ts};h1={h1}"


@dataclass
class _User:
    id: ObjectId
    email: str | None
    user_name: str | None = "Alex"


class _FakeUsers:
    def __init__(self, user: _User | None) -> None:
        self._user = user

    async def find_by_id(self, user_id: ObjectId) -> _User | None:
        if self._user is not None and self._user.id == user_id:
            return self._user
        return None


class _FakeMailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str, dict[str, Any], str]] = []
        self.fail_next = False
        self.raise_next = False

    async def send_html(
        self,
        to_email: str,
        subject: str,
        template_name: str,
        context: dict[str, Any],
        text_body: str,
    ) -> bool:
        if self.raise_next:
            self.raise_next = False
            raise RuntimeError("mailer unavailable")
        if self.fail_next:
            self.fail_next = False
            return False
        self.sent.append((to_email, subject, template_name, context, text_body))
        return True


class _Paddle:
    def __init__(self) -> None:
        self.subscriptions: dict[str, dict[str, Any]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.adjustments: dict[str, dict[str, Any]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST":
            if path.endswith("/cancel"):
                sub_id = path.split("/")[2]
                sub = self.subscriptions[sub_id]
                end = sub["current_billing_period"]["ends_at"]
                sub["scheduled_change"] = {"action": "cancel", "effective_at": end}
                return httpx.Response(200, json={"data": sub})
            return httpx.Response(200, json={"data": {}})
        for prefix, store in (
            ("/subscriptions/", self.subscriptions),
            ("/transactions/", self.transactions),
            ("/adjustments/", self.adjustments),
        ):
            if path.startswith(prefix):
                entity = store.get(path[len(prefix) :])
                if entity is None:
                    return httpx.Response(404, json={"error": "not found"})
                return httpx.Response(200, json={"data": entity})
        return httpx.Response(404)

    def register(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = payload["data"]
        if payload["event_type"].startswith("subscription."):
            self.subscriptions[data["id"]] = data
        elif payload["event_type"].startswith("transaction."):
            self.transactions[data["id"]] = data
        elif payload["event_type"].startswith("adjustment."):
            self.adjustments[data["id"]] = data
        return payload


class _World:
    def __init__(self, *, user: _User | None = None, mailer: _FakeMailer | None = None):
        self.redis = FakeRedis()
        cache = EntitlementCache(self.redis)
        self.ent_events = EntitlementEventRepository(
            FakeCollection("entitlement_events")
        )
        self.subs = SubscriptionRepository(
            FakeCollection("subscriptions", unique=("user_id",)),
            self.ent_events,
            cache,
        )
        overrides = EntitlementOverrideRepository(
            FakeCollection("entitlement_overrides"), self.ent_events, cache
        )
        self.entitlements = EntitlementService(
            self.subs, overrides, self.ent_events, cache, selfhost=False
        )
        self.paddle = _Paddle()
        self.billing_events = BillingEventRepository(
            FakeCollection("billing_events", unique=("event_id",))
        )
        settings = BillingSettings(
            provider="paddle",
            paddle_api_key="pdl_sdbx_test",
            paddle_webhook_secret=SECRET,
            paddle_price_pro_monthly="pri_pro_monthly_test",
            paddle_price_pro_year="pri_pro_year_test",
        )
        provider = PaddleProvider(
            httpx.AsyncClient(transport=httpx.MockTransport(self.paddle.handler)),
            api_key="pdl_sdbx_test",
            webhook_secret=SECRET,
            env="sandbox",
        )
        self.mailer = mailer if mailer is not None else _FakeMailer()
        self.users = _FakeUsers(user or _User(USER_ID, "alex@example.com", "Alex"))
        self.billing = BillingService(
            provider,
            self.entitlements,
            self.subs,
            self.billing_events,
            self.redis,
            settings,
            app_url="https://spoo.me",
            users=self.users,
            entitlement_events=self.ent_events,
            mailer=self.mailer,
        )

    async def deliver(self, payload_or_name: str | dict[str, Any]) -> str:
        payload = (
            _load(payload_or_name)
            if isinstance(payload_or_name, str)
            else payload_or_name
        )
        self.paddle.register(payload)
        raw = json.dumps(payload).encode()
        return await self.billing.handle_webhook(raw, _sign(raw))


class TestWelcomeProEmail:
    @pytest.mark.asyncio
    async def test_sent_once_on_first_recurring_pro_activation(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        assert len(w.mailer.sent) == 1
        to, subject, template, ctx, text = w.mailer.sent[0]
        assert to == "alex@example.com"
        assert subject == "Welcome to spoo.me Pro"
        assert template == "welcome_pro.html"
        assert ctx["user_name"] == "Alex"
        assert "https://spoo.me/dashboard/domains" in text
        assert "https://spoo.me/upgrade/welcome" in text

        # Subsequent renewal and replayed activation must not resend.
        assert await w.deliver("subscription_updated_renewal") == "applied"
        replay = _load("subscription_activated")
        replay["event_id"] = "evt_replay_different_id"
        assert await w.deliver(replay) == "applied"
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_sent_once_on_first_prepaid_pro_purchase(self):
        w = _World()
        assert await w.deliver("transaction_completed_prepaid") == "applied"
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

        # Buying a second prepaid year while already Pro does not resend.
        second = _load("transaction_completed_prepaid")
        second["event_id"] = "evt_prepaid_second"
        second["data"]["id"] = "txn_second_year"
        assert await w.deliver(second) == "applied"
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_sent_when_transitioning_from_lapsed_if_never_sent(self):
        w = _World()
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.GRANTED,
            actor="ops",
            reason="manual grant",
            provider="manual",
            kind="prepaid",
            prepaid_until=datetime.now(timezone.utc) + timedelta(days=30),
        )
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.ENDED,
            actor="ops",
            reason="lapsed",
        )
        assert await w.deliver("subscription_activated") == "applied"
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

    @pytest.mark.asyncio
    async def test_not_resent_after_lapse_and_resubscribe(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        assert len(w.mailer.sent) == 1

        await w.entitlements.transition(
            USER_ID, SubscriptionEvent.ENDED, actor="ops", reason="lapsed"
        )
        resub = _load("subscription_activated")
        resub["event_id"] = "evt_resub_002"
        resub["data"]["id"] = "sub_resub_002"
        assert await w.deliver(resub) == "applied"
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_not_sent_when_repurchasing_from_grace(self):
        w = _World()
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.GRANTED,
            actor="ops",
            reason="manual",
            provider="paddle",
            kind="recurring",
            current_period_end=datetime.now(timezone.utc) + timedelta(days=1),
        )
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.TERM_ENDED,
            actor="lifecycle",
            reason="term ended",
            grace_until=datetime.now(timezone.utc) + timedelta(days=14),
        )
        assert await w.deliver("subscription_activated") == "applied"
        assert w.mailer.sent == []

    @pytest.mark.asyncio
    async def test_email_failure_never_breaks_webhook_and_does_not_mark_sent(self):
        w = _World()
        w.mailer.raise_next = True
        assert await w.deliver("subscription_activated") == "applied"
        assert w.mailer.sent == []
        # Entitlement version only counts the subscription change, not emails.
        assert await w.ent_events.count_for(USER_ID) == 1

        # Because the first send failed, no dedupe marker was stored.
        await w.entitlements.transition(
            USER_ID, SubscriptionEvent.ENDED, actor="ops", reason="lapsed"
        )
        retry = _load("subscription_activated")
        retry["event_id"] = "evt_retry_welcome"
        retry["data"]["id"] = "sub_retry_welcome"
        assert await w.deliver(retry) == "applied"
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]


class TestPaymentFailedEmail:
    @pytest.mark.asyncio
    async def test_sent_on_past_due_and_deduped_per_billing_period(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        w.mailer.sent.clear()

        assert await w.deliver("subscription_past_due") == "applied"
        assert len(w.mailer.sent) == 1
        to, subject, template, ctx, text = w.mailer.sent[0]
        assert to == "alex@example.com"
        assert "payment failed" in subject.lower()
        assert template == "payment_failed.html"
        assert ctx["user_name"] == "Alex"
        assert "https://spoo.me/dashboard/settings" in text

        # Recover and fail again in the SAME billing period: still deduped.
        recover = _load("subscription_activated")
        recover["event_id"] = "evt_recover_same_period"
        assert await w.deliver(recover) == "applied"
        second_fail = _load("subscription_past_due")
        second_fail["event_id"] = "evt_fail_same_period"
        assert await w.deliver(second_fail) == "applied"
        assert len(w.mailer.sent) == 1

        # Renew into a NEW billing period, then fail: sends a new notice.
        assert await w.deliver("subscription_updated_renewal") == "applied"
        next_period_fail = _load("subscription_past_due")
        next_period_fail["event_id"] = "evt_fail_next_period"
        next_period_fail["data"]["current_billing_period"]["ends_at"] = (
            "2026-11-04T12:00:00Z"
        )
        assert await w.deliver(next_period_fail) == "applied"
        assert len(w.mailer.sent) == 2

    @pytest.mark.asyncio
    async def test_email_failure_does_not_fail_past_due_webhook(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        w.mailer.sent.clear()
        w.mailer.fail_next = True

        assert await w.deliver("subscription_past_due") == "applied"
        assert w.mailer.sent == []
        sub = await w.subs.find_by_user(USER_ID)
        assert sub is not None and sub.status.value == "past_due"


class TestPlanCancelledEmail:
    @pytest.mark.asyncio
    async def test_sent_on_cancel_scheduled_webhook_with_period_end_date(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        w.mailer.sent.clear()

        assert await w.deliver("subscription_updated_cancel_scheduled") == "applied"
        assert len(w.mailer.sent) == 1
        to, subject, template, ctx, text = w.mailer.sent[0]
        assert to == "alex@example.com"
        assert "cancellation" in subject.lower()
        assert template == "plan_cancelled.html"
        assert ctx["period_end_date"] == "October 4, 2026"
        assert "October 4, 2026" in text
        assert "https://spoo.me/dashboard/settings" in text

    @pytest.mark.asyncio
    async def test_api_cancel_and_subsequent_webhook_only_send_once(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        w.mailer.sent.clear()

        await w.billing.cancel(USER_ID)
        assert [m[2] for m in w.mailer.sent] == ["plan_cancelled.html"]

        # Subsequent Paddle webhook for the same scheduled cancel must not resend.
        webhook = _load("subscription_updated_cancel_scheduled")
        webhook["data"]["current_billing_period"]["ends_at"] = "2026-10-04T12:00:00Z"
        webhook["data"]["scheduled_change"]["effective_at"] = "2026-10-04T12:00:00Z"
        assert await w.deliver(webhook) == "ignored_noop"
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_email_exception_never_breaks_cancel_or_bumps_version(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        version_before = await w.ent_events.count_for(USER_ID)
        w.mailer.sent.clear()
        w.mailer.raise_next = True

        assert await w.deliver("subscription_updated_cancel_scheduled") == "applied"
        assert w.mailer.sent == []
        # Only the transition bumped version, never email audit rows.
        assert await w.ent_events.count_for(USER_ID) == version_before + 1
