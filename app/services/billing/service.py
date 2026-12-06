"""
Billing: checkout links, the customer portal, and turning provider webhooks
into subscription transitions.

Webhook handling, in order: verify the signature (401, nothing stored);
record the event id (an applied or ignored duplicate stops here with 200);
take a short lock on the subscription or transaction (a concurrent duplicate
gets 409); re-fetch the entity from the provider and act on that, never on
the payload; write the transition through the entitlement service. Any
exception marks the row failed and bubbles as a 500 so the provider retries,
and a failed row is retried, not deduped.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from bson import ObjectId

from app.config import BillingSettings
from app.errors import (
    BillingProviderError,
    ConflictError,
    InvalidTransitionError,
    NotCancellableError,
    NotFoundError,
    NothingToResumeError,
    RefundWindowClosedError,
)
from app.infrastructure.logging import get_logger
from app.repositories.billing_event_repository import BillingEventRepository
from app.repositories.entitlement_event_repository import EntitlementEventRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.models.billing_event import BillingEventDoc, BillingEventOutcome
from app.schemas.models.subscription import (
    SubscriptionDoc,
    SubscriptionKind,
    SubscriptionProvider,
    SubscriptionStatus,
)
from app.services.billing.emails import (
    BillingMailer,
    send_payment_failed,
    send_plan_cancelled,
    send_welcome_pro,
)
from app.services.billing.port import (
    BillingProvider,
    ProviderCharge,
    ProviderSubscription,
    WebhookEvent,
)
from app.services.billing.summary import (
    Invoice,
    Summary,
    build_summary,
    invoices_from,
    last_settled,
    refund_eligible_until,
)
from app.services.entitlements.service import EntitlementService
from app.services.entitlements.state_machine import SubscriptionEvent, is_noop
from app.services.entitlements.terms import GRACE_DAYS, PREPAID_DAYS
from app.services.features.catalog import Plan
from app.shared.datetime_utils import as_aware_utc

if TYPE_CHECKING:
    from app.repositories.user_repository import UserRepository

log = get_logger(__name__)

_LOCK_SECONDS = 30
_UNLOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
# Cancel and resume wait out a webhook handler before mutating the provider.
_SYNC_LOCK_WAIT_SECONDS = 5.0
# Paddle gives up on a delivery after 5s and retries much later.
_WEBHOOK_LOCK_WAIT_SECONDS = 3.0
# Events that carry no dates of their own: a repeat in the same status is
# nothing to write, unlike a renewal that moves the period end.
_STATE_ONLY_EVENTS = {
    SubscriptionEvent.TERM_ENDED,
    SubscriptionEvent.PAST_DUE_CEILING,
    SubscriptionEvent.CANCEL_SCHEDULED,
    SubscriptionEvent.CANCEL_REVOKED,
    SubscriptionEvent.PAYMENT_FAILED,
}
_FOUNDING_RENEWAL_STATUSES = {SubscriptionStatus.ACTIVE, SubscriptionStatus.GRACE}
# The provider still bills these; a second monthly checkout would bill twice.
_LIVE_RECURRING = {
    SubscriptionStatus.ACTIVE,
    SubscriptionStatus.PAST_DUE,
    SubscriptionStatus.CANCEL_AT_PERIOD_END,
}
_NOT_YET_APPLIED = {BillingEventOutcome.RECEIVED, BillingEventOutcome.FAILED}
_WELCOME_PRIOR_STATUSES = {None, SubscriptionStatus.LAPSED, SubscriptionStatus.GRACE}
_MANUAL_UPGRADE_EVENTS = {
    SubscriptionEvent.GRANTED,
    SubscriptionEvent.PAYMENT_SUCCEEDED,
    SubscriptionEvent.CANCEL_REVOKED,
}
_MailJob = Callable[[], Awaitable[bool]]


class BillingService:
    def __init__(
        self,
        provider: BillingProvider,
        entitlements: EntitlementService,
        subscriptions: SubscriptionRepository,
        events: BillingEventRepository,
        redis,
        settings: BillingSettings,
        *,
        app_url: str,
        users: UserRepository | None = None,
        entitlement_events: EntitlementEventRepository | None = None,
        mailer: BillingMailer | None = None,
    ) -> None:
        self._provider = provider
        self._entitlements = entitlements
        self._subs = subscriptions
        self._events = events
        self._redis = redis
        self._settings = settings
        self._app_url = app_url.rstrip("/")
        self._users = users
        self._entitlement_events = entitlement_events
        self._mailer = mailer
        self._pending_mail_tasks: set[asyncio.Task[Any]] = set()

    async def drain_mail_tasks(self) -> None:
        """Await all background mail tasks scheduled by this service."""
        while self._pending_mail_tasks:
            tasks = tuple(self._pending_mail_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)

    def _schedule_mails(self, jobs: list[_MailJob]) -> None:
        if not jobs or self._mailer is None or self._users is None:
            return

        async def _run() -> None:
            for job in jobs:
                await job()

        task = asyncio.create_task(_run(), name="billing-mail")
        self._pending_mail_tasks.add(task)
        task.add_done_callback(self._pending_mail_tasks.discard)

    # ── Checkout and portal ──────────────────────────────────────────────

    async def founding_status(self) -> tuple[int, datetime | None]:
        """(seats left, window end). Seats count founding subscriptions here;
        the provider's discount usage limit is the second fence."""
        until = self._settings.founding_until
        if until is None:
            return 0, None
        used = await self._subs.count_founding()
        return max(0, self._settings.founding_seats - used), until

    async def _founding_discount(
        self, existing: SubscriptionDoc | None, cadence: str
    ) -> str | None:
        # One Paddle discount holds one flat amount, so each cadence has its own.
        settings = self._settings
        if existing is not None and existing.founding:
            if (
                existing.founding_streak_ok
                and existing.status in _FOUNDING_RENEWAL_STATUSES
            ):
                return _by_cadence(
                    settings.paddle_discount_founding_renew_monthly,
                    settings.paddle_discount_founding_renew_year,
                    cadence,
                )
            return None
        seats_left, until = await self.founding_status()
        if until is None or datetime.now(timezone.utc) >= until or seats_left <= 0:
            return None
        return _by_cadence(
            settings.paddle_discount_founding_first_monthly,
            settings.paddle_discount_founding_first_year,
            cadence,
        )

    async def checkout(
        self, user_id: ObjectId, cadence: str, *, from_: str | None, return_to: str
    ) -> str:
        price_id = (
            self._settings.paddle_price_pro_year
            if cadence == "year"
            else self._settings.paddle_price_pro_monthly
        )
        existing = await self._subs.find_by_user(user_id)
        if cadence == "monthly" and existing is not None and _holds_a_term(existing):
            raise ConflictError("already_subscribed")
        discount_id = await self._founding_discount(existing, cadence)
        custom_data: dict[str, Any] = {
            "user_id": str(user_id),
            "cadence": cadence,
            "return_to": return_to,
            "founding": discount_id is not None,
        }
        if from_:
            custom_data["from"] = from_
        page = f"{self._app_url}/upgrade/checkout?return={quote(return_to, safe='/')}"
        if from_:
            page += f"&from={quote(from_)}"
        checkout = await self._provider.create_checkout(
            price_id=price_id,
            discount_id=discount_id,
            custom_data=custom_data,
            checkout_url=page,
        )
        log.info(
            "billing_checkout_created",
            user_id=str(user_id),
            cadence=cadence,
            founding=discount_id is not None,
            transaction_id=checkout.transaction_id,
        )
        return checkout.url

    async def portal(self, user_id: ObjectId) -> str:
        sub = await self._subs.find_by_user(user_id)
        customer_id = sub.provider_ids.get("customer_id") if sub else None
        if not customer_id:
            raise NotFoundError("no billing account for this user")
        sub_id = sub.provider_ids.get("subscription_id")
        return await self._provider.portal_url(customer_id, [sub_id] if sub_id else [])

    # ── Account: summary, invoices, cancel, resume, refund ───────────────

    async def summary(self, user_id: ObjectId) -> Summary:
        sub = await self._subs.find_by_user(user_id)
        customer_id = sub.provider_ids.get("customer_id") if sub else None
        if sub is None or not customer_id:
            return Summary()
        remote = None
        sub_id = sub.provider_ids.get("subscription_id")
        if sub.kind is SubscriptionKind.RECURRING and sub_id and _holds_a_term(sub):
            remote = await self._provider.fetch_subscription(sub_id)
        charges = await self._provider.list_charges(customer_id)
        return build_summary(sub, remote, charges)

    async def invoices(self, user_id: ObjectId) -> list[Invoice]:
        customer_id = await self._customer_id(user_id)
        if customer_id is None:
            return []
        return invoices_from(await self._provider.list_charges(customer_id))

    async def invoice_url(self, user_id: ObjectId, transaction_id: str) -> str:
        customer_id = await self._customer_id(user_id)
        if customer_id is None:
            raise NotFoundError("invoice not found")
        try:
            tx = await self._provider.fetch_transaction(transaction_id)
        except BillingProviderError as exc:
            raise NotFoundError("invoice not found") from exc
        if tx.customer_id != customer_id:
            raise NotFoundError("invoice not found")
        return await self._provider.invoice_url(transaction_id)

    async def cancel(self, user_id: ObjectId) -> datetime:
        sub = await self._subs.find_by_user(user_id)
        sub_id = sub.provider_ids.get("subscription_id") if sub else None
        if (
            sub is None
            or not sub_id
            or sub.kind is not SubscriptionKind.RECURRING
            or sub.status is not SubscriptionStatus.ACTIVE
        ):
            raise NotCancellableError("this subscription cannot be canceled here")
        lock_key = f"billing:lock:user:{user_id}"
        token = await self._lock(lock_key, wait=_SYNC_LOCK_WAIT_SECONDS)
        if token is None:
            raise ConflictError("another update for this subscription is in flight")
        pending_mails: list[_MailJob] = []
        try:
            sub = await self._subs.find_by_user(user_id)
            sub_id = sub.provider_ids.get("subscription_id") if sub else None
            if (
                sub is None
                or not sub_id
                or sub.kind is not SubscriptionKind.RECURRING
                or sub.status is not SubscriptionStatus.ACTIVE
            ):
                raise NotCancellableError("this subscription cannot be canceled here")
            await self._provider.schedule_cancel(sub_id)
            remote = await self._sync_subscription_locked(
                sub_id, lock_key=lock_key, pending_mails=pending_mails
            )
        finally:
            await self._unlock(lock_key, token)
        self._schedule_mails(pending_mails)
        end = remote.scheduled_cancel_at or remote.current_period_end
        if end is None:
            raise BillingProviderError("billing provider returned no cancel date")
        log.info(
            "billing_cancel_scheduled", user_id=str(user_id), subscription_id=sub_id
        )
        return end

    async def resume(self, user_id: ObjectId) -> None:
        sub = await self._subs.find_by_user(user_id)
        sub_id = sub.provider_ids.get("subscription_id") if sub else None
        if (
            sub is None
            or not sub_id
            or sub.kind is not SubscriptionKind.RECURRING
            or sub.status is not SubscriptionStatus.CANCEL_AT_PERIOD_END
        ):
            raise NothingToResumeError("there is no scheduled cancellation to undo")
        lock_key = f"billing:lock:user:{user_id}"
        token = await self._lock(lock_key, wait=_SYNC_LOCK_WAIT_SECONDS)
        if token is None:
            raise ConflictError("another update for this subscription is in flight")
        try:
            sub = await self._subs.find_by_user(user_id)
            sub_id = sub.provider_ids.get("subscription_id") if sub else None
            if (
                sub is None
                or not sub_id
                or sub.kind is not SubscriptionKind.RECURRING
                or sub.status is not SubscriptionStatus.CANCEL_AT_PERIOD_END
            ):
                raise NothingToResumeError("there is no scheduled cancellation to undo")
            await self._provider.unschedule_cancel(sub_id)
            await self._sync_subscription_locked(sub_id, lock_key=lock_key)
        finally:
            await self._unlock(lock_key, token)
        log.info("billing_cancel_revoked", user_id=str(user_id), subscription_id=sub_id)

    async def refund_context(self, user_id: ObjectId) -> ProviderCharge:
        """The payment a refund request is about; raises when the window is shut."""
        customer_id = await self._customer_id(user_id)
        charges = await self._provider.list_charges(customer_id) if customer_id else []
        last = last_settled(charges)
        if last is None or refund_eligible_until(charges) is None:
            raise RefundWindowClosedError(
                "the refund window for your last payment has closed"
            )
        return last

    async def _customer_id(self, user_id: ObjectId) -> str | None:
        sub = await self._subs.find_by_user(user_id)
        return sub.provider_ids.get("customer_id") if sub else None

    async def _sync_subscription_locked(
        self,
        sub_id: str,
        *,
        lock_key: str,
        pending_mails: list[_MailJob] | None = None,
    ) -> ProviderSubscription:
        """Apply the provider's current subscription through the webhook path,
        so entitlements and the cache move now instead of on delivery."""
        event = WebhookEvent(
            event_id=f"api:{secrets.token_hex(8)}",
            event_type="subscription.updated",
            occurred_at=datetime.now(timezone.utc),
            data={"id": sub_id},
        )
        await self._apply_subscription(
            event, lock_key=lock_key, pending_mails=pending_mails
        )
        return await self._provider.fetch_subscription(sub_id)

    # ── Webhooks ─────────────────────────────────────────────────────────

    async def handle_webhook(self, raw: bytes, signature: str | None) -> str:
        event = self._provider.verify_webhook(raw, signature)
        data = event.data
        recorded = await self._events.insert_new(
            BillingEventDoc(
                event_id=event.event_id,
                type=event.event_type,
                occurred_at=event.occurred_at,
                subscription_id=_subscription_ref(event),
                transaction_id=_transaction_ref(event),
                payload={"event_type": event.event_type, "data": data},
                received_at=datetime.now(timezone.utc),
            )
        )
        if not recorded and await self._already_applied(event.event_id):
            return "duplicate"

        lock_key = await self._lock_key_for(event)
        token = await self._lock(lock_key, wait=_WEBHOOK_LOCK_WAIT_SECONDS)
        if token is None:
            raise ConflictError("another delivery for this subscription is in flight")
        pending_mails: list[_MailJob] = []
        try:
            # A twin that read the row before we applied it waits on the lock.
            if not recorded and await self._already_applied(event.event_id):
                return "duplicate"
            try:
                outcome, detail = await self._apply(
                    event, lock_key=lock_key, pending_mails=pending_mails
                )
            except Exception as exc:
                await self._events.set_outcome(
                    event.event_id, BillingEventOutcome.FAILED, str(exc)[:200]
                )
                raise
            await self._events.set_outcome(event.event_id, outcome, detail)
        finally:
            await self._unlock(lock_key, token)
        self._schedule_mails(pending_mails)
        log.info(
            "billing_webhook_handled",
            event_id=event.event_id,
            event_type=event.event_type,
            outcome=outcome.value,
            detail=detail,
        )
        return outcome.value

    async def _already_applied(self, event_id: str) -> bool:
        """RECEIVED or FAILED means not yet applied; redelivery retries it."""
        earlier = await self._events.find_by_event_id(event_id)
        if earlier is None or earlier.outcome in _NOT_YET_APPLIED:
            return False
        log.info("billing_webhook_duplicate", event_id=event_id)
        return True

    async def _lock_key_for(self, event: WebhookEvent) -> str:
        sub_id = _subscription_ref(event)
        if sub_id:
            ours = await self._subs.find_by_provider_subscription(sub_id)
            if ours is not None:
                return f"billing:lock:user:{ours.user_id}"
        uid = _user_id(event.data.get("custom_data") or {})
        if uid is not None:
            return f"billing:lock:user:{uid}"
        return f"billing:lock:{sub_id or _transaction_ref(event) or event.event_id}"

    async def _lock(self, key: str, wait: float = 0) -> str | None:
        if self._redis is None:
            return ""
        token = secrets.token_hex(8)
        deadline = time.monotonic() + wait
        while True:
            if await self._redis.set(key, token, nx=True, ex=_LOCK_SECONDS):
                return token
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    async def _unlock(self, key: str, token: str) -> None:
        if self._redis is None:
            return
        if hasattr(self._redis, "eval"):
            await self._redis.eval(_UNLOCK_LUA, 1, key, token)
        elif await self._redis.get(key) == token:
            await self._redis.delete(key)

    async def _with_user_lock(self, user_id: ObjectId, held_key: str, fn):
        user_key = f"billing:lock:user:{user_id}"
        if held_key == user_key:
            return await fn()
        token = await self._lock(user_key)
        if token is None:
            raise ConflictError("another delivery for this account is in flight")
        try:
            return await fn()
        finally:
            await self._unlock(user_key, token)

    async def _user_exists(self, user_id: ObjectId) -> bool:
        if self._users is None:
            return True
        return await self._users.find_by_id(user_id) is not None

    async def _apply(
        self,
        event: WebhookEvent,
        *,
        lock_key: str,
        pending_mails: list[_MailJob] | None = None,
    ) -> tuple[BillingEventOutcome, str | None]:
        entity, _, _ = event.event_type.partition(".")
        if entity == "subscription":
            return await self._apply_subscription(
                event, lock_key=lock_key, pending_mails=pending_mails
            )
        if event.event_type == "transaction.completed":
            return await self._apply_transaction(
                event, lock_key=lock_key, pending_mails=pending_mails
            )
        if event.event_type == "adjustment.updated":
            return await self._apply_adjustment(event, lock_key=lock_key)
        return BillingEventOutcome.IGNORED_NOOP, "unhandled event type"

    async def _apply_subscription(
        self,
        event: WebhookEvent,
        *,
        lock_key: str,
        pending_mails: list[_MailJob] | None = None,
    ) -> tuple[BillingEventOutcome, str | None]:
        ps = await self._provider.fetch_subscription(event.data["id"])
        ours = await self._subs.find_by_provider_subscription(ps.id)
        if ours is not None:
            user_id: ObjectId | None = ours.user_id
        else:
            user_id = _user_id(ps.custom_data)
        if user_id is None:
            log.error(
                "billing_unknown_user", subscription_id=ps.id, event_id=event.event_id
            )
            return BillingEventOutcome.IGNORED_UNKNOWN, "no user for subscription"

        async def _run() -> tuple[BillingEventOutcome, str | None]:
            sub = await self._subs.find_by_user(user_id)
            if sub is None and not await self._user_exists(user_id):
                log.warning(
                    "billing_deleted_user",
                    user_id=str(user_id),
                    subscription_id=ps.id,
                    event_id=event.event_id,
                )
                return BillingEventOutcome.IGNORED_UNKNOWN, "user no longer exists"
            tracked = sub.provider_ids.get("subscription_id") if sub else None
            if (
                sub is not None
                and sub.status is SubscriptionStatus.LAPSED
                and sub.provider_ids.get("refunded_subscription_id") == ps.id
            ):
                return BillingEventOutcome.IGNORED_STALE, "refunded subscription"
            if sub is not None and sub.kind is SubscriptionKind.PREPAID:
                if sub.effective_plan is Plan.PRO:
                    if ps.id != tracked and ps.status == "active":
                        log.error(
                            "billing_competing_subscription",
                            user_id=str(user_id),
                            tracked_subscription_id=tracked,
                            incoming_subscription_id=ps.id,
                            event_id=event.event_id,
                        )
                        return BillingEventOutcome.IGNORED_STALE, "prepaid term governs"
                    return BillingEventOutcome.IGNORED_NOOP, "prepaid term governs"
            elif sub is not None and tracked and ps.id != tracked:
                if ps.status != "active":
                    return BillingEventOutcome.IGNORED_STALE, "superseded subscription"
                if sub.status in _LIVE_RECURRING:
                    log.error(
                        "billing_competing_subscription",
                        user_id=str(user_id),
                        tracked_subscription_id=tracked,
                        incoming_subscription_id=ps.id,
                        event_id=event.event_id,
                    )
                    return (
                        BillingEventOutcome.IGNORED_STALE,
                        "competing active subscription",
                    )

            now = datetime.now(timezone.utc)
            provider_ids = {
                **(sub.provider_ids if sub else {}),
                "subscription_id": ps.id,
                "customer_id": ps.customer_id,
            }
            provider_ids.pop("refunded_subscription_id", None)
            fields: dict[str, Any] = {
                "provider": SubscriptionProvider.PADDLE,
                "kind": SubscriptionKind.RECURRING,
                "provider_ids": provider_ids,
            }
            if ps.current_period_end is not None:
                fields["current_period_end"] = ps.current_period_end
            founding_now = self._founding_discount_applied(ps.discount_id)
            founding = founding_now or bool(sub and sub.founding)
            streak_ok = founding_now or bool(sub and sub.founding_streak_ok)
            status = sub.status if sub else None
            events: list[SubscriptionEvent] = []
            if ps.status == "active":
                if status in (
                    None,
                    SubscriptionStatus.LAPSED,
                    SubscriptionStatus.GRACE,
                ):
                    events.append(SubscriptionEvent.GRANTED)
                    fields.update(founding=founding, founding_streak_ok=streak_ok)
                elif ps.scheduled_cancel:
                    if status is not SubscriptionStatus.CANCEL_AT_PERIOD_END:
                        events.append(SubscriptionEvent.CANCEL_SCHEDULED)
                elif status is SubscriptionStatus.CANCEL_AT_PERIOD_END:
                    events.append(SubscriptionEvent.CANCEL_REVOKED)
                else:
                    events.append(SubscriptionEvent.PAYMENT_SUCCEEDED)
                if ps.scheduled_cancel and SubscriptionEvent.GRANTED in events:
                    events.append(SubscriptionEvent.CANCEL_SCHEDULED)
            elif ps.status == "past_due":
                events.append(SubscriptionEvent.PAYMENT_FAILED)
            elif ps.status in ("canceled", "paused"):
                if status is None:
                    return (
                        BillingEventOutcome.IGNORED_STALE,
                        f"{ps.status} before any activation",
                    )
                if status is SubscriptionStatus.PAST_DUE:
                    events.append(SubscriptionEvent.PAST_DUE_CEILING)
                else:
                    events.append(SubscriptionEvent.TERM_ENDED)
                    end = (
                        as_aware_utc(ps.canceled_at)
                        or as_aware_utc(sub.current_period_end if sub else None)
                        or now
                    )
                    fields["grace_until"] = max(now, end) + timedelta(days=GRACE_DAYS)
            else:
                return BillingEventOutcome.IGNORED_NOOP, f"provider status {ps.status}"

            events = [
                e
                for e in events
                if not (e in _STATE_ONLY_EVENTS and is_noop(status, e))
            ]
            if not events:
                return BillingEventOutcome.IGNORED_NOOP, "no state change"
            outcome, detail, applied, after = await self._transition_all(
                user_id, events, event, fields
            )
            if applied and after is not None and pending_mails is not None:
                self._collect_subscription_mails(
                    pending_mails,
                    user_id,
                    applied,
                    prior_status=status,
                    prior_provider=sub.provider if sub else None,
                    ps=ps,
                    after=after,
                )
            return outcome, detail

        return await self._with_user_lock(user_id, lock_key, _run)

    async def _apply_transaction(
        self,
        event: WebhookEvent,
        *,
        lock_key: str,
        pending_mails: list[_MailJob] | None = None,
    ) -> tuple[BillingEventOutcome, str | None]:
        tx = await self._provider.fetch_transaction(event.data["id"])
        if tx.subscription_id:
            return BillingEventOutcome.IGNORED_NOOP, "subscription payment"
        if tx.status != "completed":
            return BillingEventOutcome.IGNORED_NOOP, f"transaction {tx.status}"
        year_price = self._settings.paddle_price_pro_year
        if not year_price or year_price not in tx.price_ids:
            log.error(
                "billing_unknown_price", transaction_id=tx.id, prices=tx.price_ids
            )
            return BillingEventOutcome.IGNORED_UNKNOWN, "no known price on transaction"
        user_id = _user_id(tx.custom_data)
        if user_id is None:
            log.error(
                "billing_unknown_user", transaction_id=tx.id, event_id=event.event_id
            )
            return BillingEventOutcome.IGNORED_UNKNOWN, "no user on transaction"

        async def _run() -> tuple[BillingEventOutcome, str | None]:
            ours = await self._subs.find_by_user(user_id)
            if ours is None and not await self._user_exists(user_id):
                log.warning(
                    "billing_deleted_user",
                    user_id=str(user_id),
                    transaction_id=tx.id,
                    event_id=event.event_id,
                )
                return BillingEventOutcome.IGNORED_UNKNOWN, "user no longer exists"
            if (
                ours is not None
                and ours.provider_ids.get("last_transaction_id") == tx.id
            ):
                return BillingEventOutcome.IGNORED_NOOP, "transaction already applied"
            now = datetime.now(timezone.utc)
            base = now
            provider_ids = {**(ours.provider_ids if ours else {})}
            provider_ids.pop("refunded_subscription_id", None)
            to_cancel = None
            if ours is not None and ours.effective_plan is Plan.PRO:
                base = max(now, as_aware_utc(ours.term_end) or now)
                if (
                    ours.kind is SubscriptionKind.RECURRING
                    and ours.status is not SubscriptionStatus.CANCEL_AT_PERIOD_END
                ):
                    to_cancel = ours.provider_ids.get("subscription_id")
            if tx.customer_id:
                provider_ids["customer_id"] = tx.customer_id
            provider_ids["last_transaction_id"] = tx.id
            founding_now = self._founding_discount_applied(tx.discount_id)
            if to_cancel:
                # Written before the provider call so reconcile retries on failure.
                provider_ids["cancel_pending"] = to_cancel
            fields = {
                "provider": SubscriptionProvider.PADDLE,
                "kind": SubscriptionKind.PREPAID,
                "provider_ids": provider_ids,
                "prepaid_until": base + timedelta(days=PREPAID_DAYS),
                "founding": founding_now or bool(ours and ours.founding),
                "founding_streak_ok": founding_now
                or bool(ours and ours.founding_streak_ok),
            }
            outcome, detail, applied, _ = await self._transition_all(
                user_id, [SubscriptionEvent.GRANTED], event, fields
            )
            if to_cancel and outcome is BillingEventOutcome.APPLIED:
                await self.schedule_pending_cancel(user_id, to_cancel)
            prior_status = ours.status if ours else None
            prior_provider = ours.provider if ours else None
            if (
                SubscriptionEvent.GRANTED in applied
                and pending_mails is not None
                and (
                    prior_status in _WELCOME_PRIOR_STATUSES
                    or prior_provider is SubscriptionProvider.MANUAL
                )
            ):
                pending_mails.append(self._make_welcome_job(user_id))
            return outcome, detail

        return await self._with_user_lock(user_id, lock_key, _run)

    async def schedule_pending_cancel(self, user_id: ObjectId, sub_id: str) -> bool:
        return await schedule_pending_cancel(
            self._provider, self._subs, user_id, sub_id
        )

    def _founding_discount_applied(self, discount_id: str | None) -> bool:
        """Founding is what the provider applied, never what checkout intended."""
        s = self._settings
        founding_ids = {
            s.paddle_discount_founding_first_monthly,
            s.paddle_discount_founding_first_year,
            s.paddle_discount_founding_renew_monthly,
            s.paddle_discount_founding_renew_year,
        } - {""}
        return discount_id in founding_ids

    async def _apply_adjustment(
        self, event: WebhookEvent, *, lock_key: str
    ) -> tuple[BillingEventOutcome, str | None]:
        adj = await self._provider.fetch_adjustment(event.data["id"])
        if not (
            adj.action in ("refund", "chargeback")
            and adj.type == "full"
            and adj.status == "approved"
        ):
            return (
                BillingEventOutcome.IGNORED_NOOP,
                f"{adj.action} {adj.type} {adj.status}",
            )
        ours = None
        if adj.subscription_id:
            ours = await self._subs.find_by_provider_subscription(adj.subscription_id)
        user_id = ours.user_id if ours else None
        if user_id is None:
            tx = await self._provider.fetch_transaction(adj.transaction_id)
            user_id = _user_id(tx.custom_data)
        if user_id is None:
            log.error(
                "billing_unknown_user", adjustment_id=adj.id, event_id=event.event_id
            )
            return BillingEventOutcome.IGNORED_UNKNOWN, "no user for refund"

        async def _run() -> tuple[BillingEventOutcome, str | None]:
            sub = await self._subs.find_by_user(user_id)
            sub_id = adj.subscription_id or (
                sub.provider_ids.get("subscription_id") if sub else None
            )
            fields: dict[str, Any] = {}
            if sub is not None and sub_id:
                fields["provider_ids"] = {
                    **sub.provider_ids,
                    "refunded_subscription_id": sub_id,
                }
            if sub_id:
                try:
                    remote = await self._provider.fetch_subscription(sub_id)
                    if remote.status != "canceled":
                        await self._provider.cancel_immediately(sub_id)
                except BillingProviderError as exc:
                    log.error(
                        "billing_refund_cancel_failed",
                        subscription_id=sub_id,
                        user_id=str(user_id),
                        error=str(exc),
                    )
            outcome, detail, _, _ = await self._transition_all(
                user_id, [SubscriptionEvent.ENDED], event, fields
            )
            return outcome, detail

        return await self._with_user_lock(user_id, lock_key, _run)

    async def _transition_all(
        self,
        user_id: ObjectId,
        events: list[SubscriptionEvent],
        event: WebhookEvent,
        fields: dict[str, Any],
    ) -> tuple[
        BillingEventOutcome,
        str | None,
        list[SubscriptionEvent],
        SubscriptionDoc | None,
    ]:
        applied: list[SubscriptionEvent] = []
        after: SubscriptionDoc | None = None
        for sub_event in events:
            try:
                after = await self._entitlements.transition(
                    user_id,
                    sub_event,
                    actor="paddle",
                    reason=f"{event.event_type} {event.event_id}",
                    **fields,
                )
            except InvalidTransitionError as exc:
                log.warning(
                    "billing_webhook_stale",
                    event_id=event.event_id,
                    sub_event=sub_event.value,
                    detail=str(exc),
                )
                if applied:
                    names = ",".join(e.value for e in applied)
                    return (
                        BillingEventOutcome.APPLIED,
                        f"{names}; {exc}",
                        applied,
                        after,
                    )
                return BillingEventOutcome.IGNORED_STALE, str(exc), applied, after
            applied.append(sub_event)
            fields = {}
        return (
            BillingEventOutcome.APPLIED,
            ",".join(e.value for e in applied),
            applied,
            after,
        )

    def _collect_subscription_mails(
        self,
        pending: list[_MailJob],
        user_id: ObjectId,
        applied: list[SubscriptionEvent],
        *,
        prior_status: SubscriptionStatus | None,
        prior_provider: SubscriptionProvider | None,
        ps: ProviderSubscription,
        after: SubscriptionDoc,
    ) -> None:
        welcome_eligible = (
            SubscriptionEvent.GRANTED in applied
            and prior_status in _WELCOME_PRIOR_STATUSES
        ) or (
            prior_provider is SubscriptionProvider.MANUAL
            and any(e in _MANUAL_UPGRADE_EVENTS for e in applied)
        )
        if welcome_eligible:
            pending.append(self._make_welcome_job(user_id))
        if SubscriptionEvent.PAYMENT_FAILED in applied:
            period_end = as_aware_utc(after.current_period_end) or as_aware_utc(
                ps.current_period_end
            )
            pending.append(
                self._make_payment_failed_job(
                    user_id, revision=after.revision, period_end=period_end
                )
            )
        if SubscriptionEvent.CANCEL_SCHEDULED in applied:
            key_end = as_aware_utc(after.current_period_end) or as_aware_utc(
                ps.scheduled_cancel_at
            )
            display_end = as_aware_utc(ps.scheduled_cancel_at) or as_aware_utc(
                after.current_period_end
            )
            pending.append(
                self._make_plan_cancelled_job(
                    user_id,
                    revision=after.revision,
                    key_period_end=key_end,
                    display_period_end=display_end,
                )
            )

    def _make_welcome_job(self, user_id: ObjectId) -> _MailJob:
        async def _send() -> bool:
            return await send_welcome_pro(
                user_id,
                users=self._users,
                entitlement_events=self._entitlement_events,
                mailer=self._mailer,
                app_url=self._app_url,
            )

        return _send

    def _make_payment_failed_job(
        self, user_id: ObjectId, *, revision: int, period_end: datetime | None
    ) -> _MailJob:
        async def _send() -> bool:
            return await send_payment_failed(
                user_id,
                revision=revision,
                period_end=period_end,
                users=self._users,
                entitlement_events=self._entitlement_events,
                mailer=self._mailer,
                app_url=self._app_url,
            )

        return _send

    def _make_plan_cancelled_job(
        self,
        user_id: ObjectId,
        *,
        revision: int,
        key_period_end: datetime | None,
        display_period_end: datetime | None,
    ) -> _MailJob:
        async def _send() -> bool:
            return await send_plan_cancelled(
                user_id,
                revision=revision,
                key_period_end=key_period_end,
                display_period_end=display_period_end,
                users=self._users,
                entitlement_events=self._entitlement_events,
                mailer=self._mailer,
                app_url=self._app_url,
            )

        return _send


async def schedule_pending_cancel(
    provider: BillingProvider,
    subs: SubscriptionRepository,
    user_id: ObjectId,
    sub_id: str,
) -> bool:
    """Cancel the recurring subscription a prepaid year replaced. Clears
    ``cancel_pending`` once the provider shows it canceled or scheduled, and
    leaves it for the next attempt when the provider refuses. The webhook
    handler and the lifecycle tick both retry through here."""
    try:
        remote = await provider.fetch_subscription(sub_id)
        if remote.status != "canceled" and not remote.scheduled_cancel:
            await provider.schedule_cancel(sub_id)
    except BillingProviderError as exc:
        log.error(
            "billing_schedule_cancel_failed",
            subscription_id=sub_id,
            user_id=str(user_id),
            error=str(exc),
        )
        return False
    await subs.clear_cancel_pending(user_id)
    return True


def _user_id(custom_data: dict[str, Any]) -> ObjectId | None:
    raw = custom_data.get("user_id") if custom_data else None
    if isinstance(raw, str) and ObjectId.is_valid(raw):
        return ObjectId(raw)
    return None


def _holds_a_term(sub: SubscriptionDoc) -> bool:
    """True while the provider is still billing, or a prepaid term is live.
    Grace is not a term: the banner there tells the customer to buy again."""
    if sub.kind is SubscriptionKind.RECURRING:
        return sub.status in _LIVE_RECURRING
    return sub.status is SubscriptionStatus.ACTIVE


def _by_cadence(monthly: str, year: str, cadence: str) -> str | None:
    return (year if cadence == "year" else monthly) or None


def _subscription_ref(event: WebhookEvent) -> str | None:
    data = event.data
    if event.event_type.startswith("subscription."):
        return data.get("id")
    return data.get("subscription_id")


def _transaction_ref(event: WebhookEvent) -> str | None:
    data = event.data
    if event.event_type.startswith("transaction."):
        return data.get("id")
    return data.get("transaction_id")
