"""
What the dashboard's billing section shows, derived from our subscription row
and the provider's own records. Pure functions: the service fetches, this
module decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.schemas.enums.plan import Plan
from app.schemas.models.subscription import SubscriptionDoc, SubscriptionKind
from app.services.billing.port import ProviderCharge, ProviderSubscription
from app.shared.datetime_utils import as_aware_utc

REFUND_WINDOW = timedelta(days=14)
_SETTLED = "completed"
_BRAND_NAMES = {
    "american_express": "American Express",
    "diners_club": "Diners Club",
    "jcb": "JCB",
    "unionpay": "UnionPay",
}


@dataclass(frozen=True)
class Price:
    amount: int
    currency: str
    interval: str


@dataclass(frozen=True)
class NextPayment:
    amount: int
    currency: str
    date: datetime


@dataclass(frozen=True)
class PaymentMethod:
    kind: str
    label: str


@dataclass(frozen=True)
class Summary:
    kind: str | None = None
    status: str | None = None
    price: Price | None = None
    next_payment: NextPayment | None = None
    payment_method: PaymentMethod | None = None
    cancel_scheduled_for: datetime | None = None
    update_payment_method_url: str | None = None
    refund_eligible_until: datetime | None = None


@dataclass(frozen=True)
class Invoice:
    id: str
    date: datetime | None
    amount: int
    currency: str
    status: str
    description: str


def last_settled(charges: list[ProviderCharge]) -> ProviderCharge | None:
    """The newest completed payment that moved money; the provider lists newest first."""
    return next((c for c in charges if c.status == _SETTLED and c.amount > 0), None)


def refund_eligible_until(
    charges: list[ProviderCharge], now: datetime | None = None
) -> datetime | None:
    last = last_settled(charges)
    paid_at = as_aware_utc(last.billed_at) if last else None
    if last is None or paid_at is None or last.refunded:
        return None
    deadline = paid_at + REFUND_WINDOW
    return deadline if deadline > (now or datetime.now(timezone.utc)) else None


def payment_method_label(charge: ProviderCharge | None) -> PaymentMethod | None:
    method = charge.payment_method if charge else None
    if method is None:
        return None
    if method.kind == "card":
        brand = method.brand or ""
        name = _BRAND_NAMES.get(brand) or brand.replace("_", " ").title() or "Card"
        label = f"{name} ending {method.last4}" if method.last4 else name
        return PaymentMethod("card", label)
    if method.kind == "paypal":
        return PaymentMethod("paypal", "PayPal")
    return PaymentMethod("other", "Payment method on file")


def invoice_status(charge: ProviderCharge) -> str:
    if charge.status == "past_due":
        return "failed"
    if charge.status != _SETTLED:
        return "pending"
    return "refunded" if charge.refunded else "paid"


def invoices_from(charges: list[ProviderCharge]) -> list[Invoice]:
    return [
        Invoice(
            id=c.id,
            date=c.billed_at,
            amount=c.amount,
            currency=c.currency,
            status=invoice_status(c),
            description=c.description,
        )
        for c in charges
    ]


def build_summary(
    sub: SubscriptionDoc | None,
    remote: ProviderSubscription | None,
    charges: list[ProviderCharge],
    now: datetime | None = None,
) -> Summary:
    if sub is None or sub.provider_ids.get("customer_id") is None:
        return Summary()
    if sub.effective_plan is not Plan.PRO:
        return Summary()
    settled = last_settled(charges)
    common = {
        "kind": sub.kind.value,
        "status": sub.status.value,
        "payment_method": payment_method_label(settled),
        "refund_eligible_until": refund_eligible_until(charges, now),
    }
    if sub.kind is SubscriptionKind.PREPAID:
        price = Price(settled.amount, settled.currency, "year") if settled else None
        return Summary(price=price, **common)
    if remote is None:
        return Summary(**common)
    price = None
    if remote.price_amount is not None and remote.currency:
        price = Price(remote.price_amount, remote.currency, remote.interval or "month")
    cancel_at = None
    next_payment = None
    if remote.scheduled_cancel:
        cancel_at = remote.scheduled_cancel_at or remote.current_period_end
    elif price and remote.next_billed_at:
        next_payment = NextPayment(price.amount, price.currency, remote.next_billed_at)
    return Summary(
        price=price,
        next_payment=next_payment,
        cancel_scheduled_for=cancel_at,
        update_payment_method_url=remote.update_payment_method_url,
        **common,
    )
