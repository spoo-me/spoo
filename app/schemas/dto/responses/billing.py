"""Response DTOs for /api/v1/billing."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from app.schemas.dto.base import ResponseBase, UtcDatetime


class CheckoutResponse(ResponseBase):
    url: str = Field(description="Where to send the browser to pay")


class PortalResponse(ResponseBase):
    url: str = Field(description="Authenticated customer portal link")


class WebhookAckResponse(ResponseBase):
    outcome: str = Field(
        description="applied, duplicate, ignored_stale, ignored_noop or ignored_unknown"
    )


class PriceBlock(ResponseBase):
    amount: int = Field(description="Minor units, after any discount", examples=[900])
    currency: str = Field(examples=["USD"])
    interval: Literal["month", "year"]


class NextPaymentBlock(ResponseBase):
    amount: int = Field(examples=[900])
    currency: str = Field(examples=["USD"])
    date: UtcDatetime


class PaymentMethodBlock(ResponseBase):
    kind: Literal["card", "paypal", "other"]
    label: str = Field(examples=["Visa ending 4242"])


class BillingSummaryResponse(ResponseBase):
    kind: Literal["recurring", "prepaid"] | None = Field(
        default=None, description="Null without a subscription"
    )
    status: str | None = Field(
        default=None, description="Same values as `plan.status` on /me/entitlements"
    )
    price: PriceBlock | None = None
    next_payment: NextPaymentBlock | None = Field(
        default=None,
        description="Recurring only; null when a cancellation is scheduled",
    )
    payment_method: PaymentMethodBlock | None = None
    cancel_scheduled_for: UtcDatetime | None = None
    update_payment_method_url: str | None = Field(
        default=None, description="Hosted page to change the card; recurring only"
    )
    refund_eligible_until: UtcDatetime | None = Field(
        default=None,
        description="End of the 14 day refund window; null when closed or refunded",
    )


class InvoiceItem(ResponseBase):
    id: str
    date: UtcDatetime | None = None
    amount: int = Field(description="Minor units", examples=[900])
    currency: str = Field(examples=["USD"])
    status: Literal["paid", "refunded", "pending", "failed"]
    description: str


class InvoiceListResponse(ResponseBase):
    invoices: list[InvoiceItem]


class InvoiceDownloadResponse(ResponseBase):
    url: str = Field(description="Temporary link to the invoice PDF")


class CancelResponse(ResponseBase):
    cancel_scheduled_for: UtcDatetime


class EmptyResponse(ResponseBase):
    pass
