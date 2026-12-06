"""Unit tests for Pro/billing email triggers and idempotency in BillingService."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from bson import ObjectId

from app.config import BillingSettings, EmailSettings
from app.infrastructure.cache.entitlement_cache import EntitlementCache
from app.infrastructure.email.zeptomail import ZeptoMailProvider
from app.repositories.billing_event_repository import BillingEventRepository
from app.repositories.custom_domain_repository import CustomDomainRepository
from app.repositories.entitlement_event_repository import EntitlementEventRepository
from app.repositories.entitlement_override_repository import (
    EntitlementOverrideRepository,
)
from app.repositories.feature_flag_repository import FeatureFlagRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.billing import BillingService, PaddleProvider
from app.services.entitlements import EntitlementService, SubscriptionEvent
from app.services.entitlements.lifecycle import LifecycleService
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
        if request.method == "PATCH" and path.startswith("/subscriptions/"):
            sub_id = path.split("/")[2]
            body = json.loads(request.content or b"{}")
            sub = self.subscriptions[sub_id]
            if "scheduled_change" in body:
                sub["scheduled_change"] = body["scheduled_change"]
            return httpx.Response(200, json={"data": sub})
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
        self.overrides = EntitlementOverrideRepository(
            FakeCollection("entitlement_overrides"), self.ent_events, cache
        )
        self.entitlements = EntitlementService(
            self.subs, self.overrides, self.ent_events, cache, selfhost=False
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

    async def deliver(
        self, payload_or_name: str | dict[str, Any], *, drain: bool = True
    ) -> str:
        payload = (
            _load(payload_or_name)
            if isinstance(payload_or_name, str)
            else payload_or_name
        )
        self.paddle.register(payload)
        raw = json.dumps(payload).encode()
        outcome = await self.billing.handle_webhook(raw, _sign(raw))
        if drain:
            await self.billing.drain_mail_tasks()
        return outcome

    def make_lifecycle(self, now: datetime) -> LifecycleService:
        return LifecycleService(
            self.entitlements,
            self.subs,
            self.overrides,
            self.ent_events,
            self.users,  # type: ignore[arg-type]
            CustomDomainRepository(FakeCollection("custom_domains")),
            FeatureFlagRepository(FakeCollection("feature_flags")),
            self.mailer,
            app_url="https://spoo.me",
            clock=lambda: now,
        )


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
    async def test_not_resent_when_repurchasing_from_grace_after_welcome(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        assert len(w.mailer.sent) == 1
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.TERM_ENDED,
            actor="lifecycle",
            reason="term ended",
            grace_until=datetime.now(timezone.utc) + timedelta(days=14),
        )
        repurchase = _load("subscription_activated")
        repurchase["event_id"] = "evt_repurchase_grace"
        repurchase["data"]["id"] = "sub_repurchase_grace"
        assert await w.deliver(repurchase) == "applied"
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_sent_when_ops_granted_pro_upgrades_to_paid_paddle_from_active(self):
        w = _World()
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.GRANTED,
            actor="ops",
            reason="manual grant",
            provider="manual",
            kind="recurring",
            current_period_end=datetime.now(timezone.utc) + timedelta(days=30),
        )
        assert await w.deliver("subscription_activated") == "applied"
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

    @pytest.mark.asyncio
    async def test_sent_when_ops_granted_pro_upgrades_to_prepaid_from_active(self):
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
        assert await w.deliver("transaction_completed_prepaid") == "applied"
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

    @pytest.mark.asyncio
    async def test_sent_when_ops_granted_pro_upgrades_from_grace(self):
        w = _World()
        await w.entitlements.transition(
            USER_ID,
            SubscriptionEvent.GRANTED,
            actor="ops",
            reason="manual grant",
            provider="manual",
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
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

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
        await w.billing.drain_mail_tasks()
        assert [m[2] for m in w.mailer.sent] == ["plan_cancelled.html"]

        # Subsequent Paddle webhook for the same scheduled cancel must not resend.
        webhook = _load("subscription_updated_cancel_scheduled")
        webhook["data"]["current_billing_period"]["ends_at"] = "2026-10-04T12:00:00Z"
        webhook["data"]["scheduled_change"]["effective_at"] = "2026-10-04T12:00:00Z"
        assert await w.deliver(webhook) == "ignored_noop"
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_cancel_resume_cancel_in_same_period_sends_second_email(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        w.mailer.sent.clear()

        await w.billing.cancel(USER_ID)
        await w.billing.drain_mail_tasks()
        assert [m[2] for m in w.mailer.sent] == ["plan_cancelled.html"]

        await w.billing.resume(USER_ID)
        await w.billing.drain_mail_tasks()
        assert len(w.mailer.sent) == 1

        # Re-canceling in the exact same billing period sends a fresh confirmation.
        await w.billing.cancel(USER_ID)
        await w.billing.drain_mail_tasks()
        assert [m[2] for m in w.mailer.sent] == [
            "plan_cancelled.html",
            "plan_cancelled.html",
        ]

        # Duplicate webhook for the second cancel must still be a noop.
        webhook = _load("subscription_updated_cancel_scheduled")
        webhook["event_id"] = "evt_cancel_second_dup"
        assert await w.deliver(webhook) == "ignored_noop"
        assert len(w.mailer.sent) == 2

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


class TestNonBlockingAndLockRelease:
    @pytest.mark.asyncio
    async def test_webhook_returns_before_mailer_and_releases_lock_first(self):
        gate = asyncio.Event()
        started = asyncio.Event()
        lock_held_during_mail: list[bool] = []
        outcome_during_mail: list[str | None] = []

        class _SlowMailer(_FakeMailer):
            async def send_html(self, to_email, subject, template_name, context, text):
                lock_held_during_mail.append(
                    f"billing:lock:user:{USER_ID}" in w.redis.store
                )
                doc = await w.billing_events.find_by_event_id("evt_activated_0001")
                outcome_during_mail.append(doc.outcome.value if doc else None)
                started.set()
                await gate.wait()
                return await super().send_html(
                    to_email, subject, template_name, context, text
                )

        w = _World(mailer=_SlowMailer())
        outcome = await w.deliver("subscription_activated", drain=False)
        assert outcome == "applied"
        assert w.mailer.sent == []

        await asyncio.wait_for(started.wait(), timeout=2)
        assert lock_held_during_mail == [False]
        assert outcome_during_mail == ["applied"]

        gate.set()
        await w.billing.drain_mail_tasks()
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

    @pytest.mark.asyncio
    async def test_cancel_returns_before_mailer_and_releases_lock_first(self):
        w = _World()
        assert await w.deliver("subscription_activated") == "applied"
        w.mailer.sent.clear()

        gate = asyncio.Event()
        started = asyncio.Event()
        lock_held_during_mail: list[bool] = []

        orig_send = w.mailer.send_html

        async def _slow_send(to_email, subject, template_name, context, text):
            lock_held_during_mail.append(
                f"billing:lock:user:{USER_ID}" in w.redis.store
            )
            started.set()
            await gate.wait()
            return await orig_send(to_email, subject, template_name, context, text)

        w.mailer.send_html = _slow_send  # type: ignore[method-assign]
        await w.billing.cancel(USER_ID)
        assert w.mailer.sent == []

        await asyncio.wait_for(started.wait(), timeout=2)
        assert lock_held_during_mail == [False]

        gate.set()
        await w.billing.drain_mail_tasks()
        assert [m[2] for m in w.mailer.sent] == ["plan_cancelled.html"]


class TestSelfHealingRetrySweep:
    @pytest.mark.asyncio
    async def test_transient_welcome_failure_heals_on_lifecycle_tick_without_spam(self):
        w = _World()
        w.mailer.fail_next = True
        assert await w.deliver("subscription_activated") == "applied"
        assert w.mailer.sent == []

        sub = await w.subs.find_by_user(USER_ID)
        assert sub is not None and sub.updated_at is not None

        # Within the 30s grace delay, tick leaves in-flight live sends alone.
        early_tick = w.make_lifecycle(sub.updated_at + timedelta(seconds=10))
        assert (await early_tick.tick())["billing_mails"] == 0

        # Next tick after 1 minute retries and self-heals once.
        heal_tick = w.make_lifecycle(sub.updated_at + timedelta(minutes=2))
        assert (await heal_tick.tick())["billing_mails"] == 1
        assert [m[2] for m in w.mailer.sent] == ["welcome_pro.html"]

        # Subsequent tick is idempotent and sends nothing.
        assert (await heal_tick.tick())["billing_mails"] == 0
        assert len(w.mailer.sent) == 1

    @pytest.mark.asyncio
    async def test_transient_past_due_and_cancel_failures_heal_on_lifecycle_tick(self):
        w = _World()
        future_end = (datetime.now(timezone.utc) + timedelta(days=45)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        activated = _load("subscription_activated")
        activated["data"]["current_billing_period"]["ends_at"] = future_end
        assert await w.deliver(activated) == "applied"
        w.mailer.sent.clear()

        past_due = _load("subscription_past_due")
        past_due["data"]["current_billing_period"]["ends_at"] = future_end
        w.mailer.raise_next = True
        assert await w.deliver(past_due) == "applied"
        assert w.mailer.sent == []

        sub = await w.subs.find_by_user(USER_ID)
        assert sub is not None and sub.updated_at is not None
        tick = w.make_lifecycle(sub.updated_at + timedelta(minutes=2))
        assert (await tick.tick())["billing_mails"] == 1
        assert [m[2] for m in w.mailer.sent] == ["payment_failed.html"]
        assert (await tick.tick())["billing_mails"] == 0

        # Recover, then fail cancel email and let tick self-heal it.
        recover = _load("subscription_activated")
        recover["event_id"] = "evt_recover_for_cancel"
        recover["data"]["current_billing_period"]["ends_at"] = future_end
        assert await w.deliver(recover) == "applied"
        w.mailer.sent.clear()

        cancel_payload = _load("subscription_updated_cancel_scheduled")
        cancel_payload["data"]["current_billing_period"]["ends_at"] = future_end
        cancel_payload["data"]["scheduled_change"]["effective_at"] = future_end
        w.mailer.fail_next = True
        assert await w.deliver(cancel_payload) == "applied"
        assert w.mailer.sent == []

        sub = await w.subs.find_by_user(USER_ID)
        assert sub is not None and sub.updated_at is not None
        tick2 = w.make_lifecycle(sub.updated_at + timedelta(minutes=2))
        assert (await tick2.tick())["billing_mails"] == 1
        assert [m[2] for m in w.mailer.sent] == ["plan_cancelled.html"]
        assert (await tick2.tick())["billing_mails"] == 0

    @pytest.mark.asyncio
    async def test_missing_period_end_uses_revision_key_consistently_with_retry(self):
        w = _World()
        activated = _load("subscription_activated")
        activated["data"]["current_billing_period"] = None
        assert await w.deliver(activated) == "applied"
        w.mailer.sent.clear()

        cancel_payload = _load("subscription_updated_cancel_scheduled")
        cancel_payload["data"]["current_billing_period"] = None
        cancel_payload["data"]["scheduled_change"]["effective_at"] = None
        w.mailer.fail_next = True
        assert await w.deliver(cancel_payload) == "applied"
        assert w.mailer.sent == []

        sub = await w.subs.find_by_user(USER_ID)
        assert sub is not None and sub.updated_at is not None
        tick = w.make_lifecycle(sub.updated_at + timedelta(minutes=2))
        assert (await tick.tick())["billing_mails"] == 1
        assert [m[2] for m in w.mailer.sent] == ["plan_cancelled.html"]
        # Recorded dedupe key uses revision, never event_id.
        reminder_periods = [
            d.get("period") for d in w.ent_events._col.docs if d.get("period")
        ]
        assert f"cancel_scheduled:{sub.revision}" in reminder_periods
        assert (await tick.tick())["billing_mails"] == 0

    @pytest.mark.asyncio
    async def test_retry_sweep_never_spams_legacy_renewals_or_old_subscriptions(self):
        w = _World()
        old = datetime.now(timezone.utc) - timedelta(days=45)
        await w.subs._col.insert_one(
            {
                "user_id": USER_ID,
                "provider": "paddle",
                "provider_ids": {
                    "subscription_id": "sub_01hv8x29kz0t586xy6zn1a62ny",
                    "customer_id": "ctm_01hv6y1jedq4p1n0yqn5ba3ky4",
                },
                "plan": "pro",
                "kind": "recurring",
                "status": "active",
                "current_period_end": old + timedelta(days=30),
                "revision": 2,
                "created_at": old,
                "updated_at": old,
            }
        )
        # Routine monthly renewal on a pre-existing subscriber who never had welcome_pro.
        assert await w.deliver("subscription_updated_renewal") == "applied"
        assert w.mailer.sent == []

        sub = await w.subs.find_by_user(USER_ID)
        assert sub is not None and sub.updated_at is not None
        tick = w.make_lifecycle(sub.updated_at + timedelta(minutes=2))
        assert (await tick.tick())["billing_mails"] == 0
        assert w.mailer.sent == []

        # Also verify subscriptions older than 24h are outside the retry window.
        late_tick = w.make_lifecycle(sub.updated_at + timedelta(hours=25))
        assert (await late_tick.tick())["billing_mails"] == 0


class TestEndToEndZeptoMailRendering:
    @pytest.mark.asyncio
    async def test_billing_service_renders_real_templates_through_zeptomail(self):
        http = MagicMock()
        http.post = AsyncMock(return_value=MagicMock(status_code=200))
        provider = ZeptoMailProvider(
            settings=EmailSettings(
                zepto_api_token="test-token",
                zepto_from_email="noreply@spoo.me",
                zepto_from_name="spoo.me",
            ),
            http_client=http,
            app_url="https://spoo.me/",
        )
        w = _World(mailer=provider)  # type: ignore[arg-type]

        assert await w.deliver("subscription_activated") == "applied"
        assert await w.deliver("subscription_past_due") == "applied"
        recover = _load("subscription_activated")
        recover["event_id"] = "evt_e2e_recover"
        assert await w.deliver(recover) == "applied"
        assert await w.deliver("subscription_updated_cancel_scheduled") == "applied"

        assert http.post.await_count == 3
        payloads = [call.kwargs["json"] for call in http.post.await_args_list]
        for payload in payloads:
            assert payload["to"][0]["email_address"]["address"] == "alex@example.com"
            assert payload["to"][0]["email_address"]["name"] == "Alex"
            assert "https://spoo.me//static" not in payload["htmlbody"]
            assert "https://spoo.me//dashboard" not in payload["htmlbody"]
            assert "\u2014" not in payload["htmlbody"]
            assert "\u2014" not in payload["textbody"]
        assert "Welcome to spoo.me Pro" in payloads[0]["htmlbody"]
        assert "Your renewal payment failed" in payloads[1]["htmlbody"]
        assert "October 4, 2026" in payloads[2]["htmlbody"]
