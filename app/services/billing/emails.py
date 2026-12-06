"""Transactional billing emails and self-healing retry helpers.

Shared by BillingService (live webhook/API dispatch) and LifecycleService
(periodic retry sweep) so both paths use identical copy and dedupe keys.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol

from bson import ObjectId

from app.infrastructure.logging import get_logger
from app.repositories.entitlement_event_repository import EntitlementEventRepository
from app.schemas.models.entitlement_event import (
    EntitlementEventDoc,
    EntitlementEventKind,
)
from app.schemas.models.subscription import SubscriptionDoc, SubscriptionStatus
from app.shared.datetime_utils import as_aware_utc

if TYPE_CHECKING:
    from app.repositories.user_repository import UserRepository

log = get_logger(__name__)

WELCOME_PRO_PERIOD = "welcome_pro"


class BillingMailer(Protocol):
    async def send_html(
        self,
        to_email: str,
        subject: str,
        template_name: str,
        context: dict,
        text_body: str,
    ) -> bool: ...


def format_billing_date(dt: datetime | None) -> str:
    aware = as_aware_utc(dt)
    return f"{aware:%B} {aware.day}, {aware.year}" if aware else ""


def payment_failed_period(revision: int, period_end: datetime | None) -> str:
    aware = as_aware_utc(period_end)
    if aware is not None:
        return f"payment_failed:{aware.date()}"
    return f"payment_failed:rev:{revision}"


def cancel_scheduled_period(revision: int, period_end: datetime | None) -> str:
    aware = as_aware_utc(period_end)
    if aware is not None:
        return f"cancel_scheduled:{revision}:{aware.date()}"
    return f"cancel_scheduled:{revision}"


async def send_welcome_pro(
    user_id: ObjectId,
    *,
    users: UserRepository | None,
    entitlement_events: EntitlementEventRepository | None,
    mailer: BillingMailer | None,
    app_url: str,
    actor: str = "billing",
    now: datetime | None = None,
) -> bool:
    base = app_url.rstrip("/")
    return await _mail_once(
        user_id,
        WELCOME_PRO_PERIOD,
        subject="Welcome to spoo.me Pro",
        template="welcome_pro.html",
        context={},
        text=(
            "Your spoo.me Pro plan is now active. Here is what is unlocked:\n"
            "- Custom domains with automatic SSL\n"
            "- Branded QR codes\n"
            "- Custom social preview cards\n"
            "- Geo, A/B, and scheduled routing\n"
            "- Live click stream\n"
            "- 2-year analytics history\n\n"
            f"Connect a domain: {base}/dashboard/domains\n"
            f"Pro welcome checklist: {base}/upgrade/welcome"
        ),
        users=users,
        entitlement_events=entitlement_events,
        mailer=mailer,
        actor=actor,
        now=now,
    )


async def send_payment_failed(
    user_id: ObjectId,
    *,
    revision: int,
    period_end: datetime | None,
    users: UserRepository | None,
    entitlement_events: EntitlementEventRepository | None,
    mailer: BillingMailer | None,
    app_url: str,
    actor: str = "billing",
    now: datetime | None = None,
) -> bool:
    base = app_url.rstrip("/")
    return await _mail_once(
        user_id,
        payment_failed_period(revision, period_end),
        subject="Action needed: your spoo.me Pro renewal payment failed",
        template="payment_failed.html",
        context={},
        text=(
            "We were unable to process the renewal payment for your spoo.me Pro "
            "subscription. Your links, custom domains, and analytics stay active "
            "while Paddle retries the payment over the next few days.\n\n"
            f"Update your payment method: {base}/dashboard/settings"
        ),
        users=users,
        entitlement_events=entitlement_events,
        mailer=mailer,
        actor=actor,
        now=now,
    )


async def send_plan_cancelled(
    user_id: ObjectId,
    *,
    revision: int,
    key_period_end: datetime | None,
    display_period_end: datetime | None,
    users: UserRepository | None,
    entitlement_events: EntitlementEventRepository | None,
    mailer: BillingMailer | None,
    app_url: str,
    actor: str = "billing",
    now: datetime | None = None,
) -> bool:
    base = app_url.rstrip("/")
    period_end_date = format_billing_date(display_period_end)
    until_clause = (
        f"until {period_end_date}"
        if period_end_date
        else "until the end of your current billing period"
    )
    return await _mail_once(
        user_id,
        cancel_scheduled_period(revision, key_period_end),
        subject="Your spoo.me Pro cancellation is scheduled",
        template="plan_cancelled.html",
        context={"period_end_date": period_end_date},
        text=(
            "Your recurring spoo.me Pro subscription is scheduled to cancel at "
            f"the end of your billing period. You keep Pro access {until_clause}. "
            "Nothing is deleted when your account moves back to Free.\n\n"
            f"Manage billing settings: {base}/dashboard/settings"
        ),
        users=users,
        entitlement_events=entitlement_events,
        mailer=mailer,
        actor=actor,
        now=now,
    )


async def retry_unsent_billing_email(
    sub: SubscriptionDoc,
    *,
    now: datetime,
    cutoff: datetime,
    users: UserRepository,
    entitlement_events: EntitlementEventRepository,
    mailer: BillingMailer | None,
    app_url: str,
) -> bool:
    """Self-heal a recent Paddle subscription whose live email failed."""
    if mailer is None:
        return False
    if sub.status is SubscriptionStatus.ACTIVE:
        if await entitlement_events.has_reminder(
            sub.user_id, EntitlementEventKind.REMINDER_SENT, WELCOME_PRO_PERIOD
        ):
            return False
        created_at = as_aware_utc(sub.created_at)
        eligible = created_at is not None and created_at >= cutoff
        if not eligible:
            eligible = await entitlement_events.has_welcome_eligible_change_since(
                sub.user_id, cutoff
            )
        if not eligible:
            return False
        return await send_welcome_pro(
            sub.user_id,
            users=users,
            entitlement_events=entitlement_events,
            mailer=mailer,
            app_url=app_url,
            actor="lifecycle",
            now=now,
        )
    if sub.status is SubscriptionStatus.PAST_DUE:
        return await send_payment_failed(
            sub.user_id,
            revision=sub.revision,
            period_end=sub.current_period_end,
            users=users,
            entitlement_events=entitlement_events,
            mailer=mailer,
            app_url=app_url,
            actor="lifecycle",
            now=now,
        )
    if sub.status is SubscriptionStatus.CANCEL_AT_PERIOD_END:
        return await send_plan_cancelled(
            sub.user_id,
            revision=sub.revision,
            key_period_end=sub.current_period_end,
            display_period_end=sub.current_period_end,
            users=users,
            entitlement_events=entitlement_events,
            mailer=mailer,
            app_url=app_url,
            actor="lifecycle",
            now=now,
        )
    return False


async def _mail_once(
    user_id: ObjectId,
    period: str,
    *,
    subject: str,
    template: str,
    context: dict[str, Any],
    text: str,
    users: UserRepository | None,
    entitlement_events: EntitlementEventRepository | None,
    mailer: BillingMailer | None,
    actor: str,
    now: datetime | None,
) -> bool:
    if mailer is None or users is None:
        return False
    kind = EntitlementEventKind.REMINDER_SENT
    try:
        if entitlement_events is not None and (
            await entitlement_events.has_reminder(user_id, kind, period)
        ):
            return False
        user = await users.find_by_id(user_id)
        if user is None or not user.email:
            return False
        greeting = f"Hello {user.user_name}," if user.user_name else "Hello,"
        full_text = f"{greeting}\n\n{text}\n\nSupport Team, spoo.me"
        sent = await mailer.send_html(
            user.email,
            subject,
            template,
            {**context, "user_name": user.user_name},
            full_text,
        )
        if not sent:
            return False
        if entitlement_events is not None:
            await entitlement_events.append(
                EntitlementEventDoc(
                    user_id=user_id,
                    kind=kind,
                    actor=actor,
                    reason=subject,
                    period=period,
                    at=now or datetime.now(timezone.utc),
                )
            )
        return True
    except Exception as exc:
        log.warning(
            "billing_mail_failed",
            user_id=str(user_id),
            period=period,
            template=template,
            error=str(exc),
        )
        return False
