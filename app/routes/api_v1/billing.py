"""
POST /api/v1/billing/checkout         — mint a checkout link for Pro
POST /api/v1/billing/portal           — mint a customer portal link
GET  /api/v1/billing/summary          — plan, price, next payment, card, refund window
GET  /api/v1/billing/invoices         — the customer's payments, newest first
POST /api/v1/billing/invoices/{id}/download — temporary invoice PDF link
POST /api/v1/billing/cancel           — schedule cancellation at period end
POST /api/v1/billing/resume           — undo a scheduled cancellation
POST /api/v1/billing/refund-request   — send a refund request to support
POST /api/v1/billing/webhooks/paddle  — provider webhook intake (unauthenticated, signed)
"""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Request

from app.dependencies import BillingSvc, ContactSvc, JwtUser, JwtVerifiedUser
from app.middleware.openapi import AUTH_RESPONSES
from app.middleware.rate_limiter import Limits, limiter
from app.schemas.dto.requests.billing import CheckoutRequest, RefundRequest
from app.schemas.dto.responses.billing import (
    BillingSummaryResponse,
    CancelResponse,
    CheckoutResponse,
    EmptyResponse,
    InvoiceDownloadResponse,
    InvoiceListResponse,
    PortalResponse,
    WebhookAckResponse,
)

router = APIRouter(prefix="/billing", tags=["Billing"])


@router.post(
    "/checkout",
    responses=AUTH_RESPONSES,
    operation_id="createCheckout",
    summary="Start Checkout",
)
@limiter.limit(Limits.BILLING_WRITE)
async def create_checkout(
    request: Request,
    body: CheckoutRequest,
    user: JwtVerifiedUser,
    billing: BillingSvc,
) -> CheckoutResponse:
    """Create a checkout for the Pro plan and return where to send the browser.

    The server decides founding-cohort eligibility and attaches the discount;
    no code is ever shown to the user. `return` is the dashboard path to land
    on once the payment is confirmed.

    **Authentication**: Required (interactive session, verified email).
    """
    url = await billing.checkout(
        user.user_id,
        body.cadence,
        from_=body.from_feature,
        return_to=body.return_to,
    )
    return CheckoutResponse(url=url)


@router.post(
    "/portal",
    responses=AUTH_RESPONSES,
    operation_id="createPortalSession",
    summary="Open Billing Portal",
)
@limiter.limit(Limits.BILLING_WRITE)
async def create_portal(
    request: Request,
    user: JwtUser,
    billing: BillingSvc,
) -> PortalResponse:
    """Return an authenticated link to the billing portal (invoices, payment
    method, cancellation).

    **Authentication**: Required (interactive session).
    """
    return PortalResponse(url=await billing.portal(user.user_id))


@router.get(
    "/summary",
    responses=AUTH_RESPONSES,
    operation_id="getBillingSummary",
    summary="Billing Summary",
)
@limiter.limit(Limits.BILLING_READ)
async def billing_summary(
    request: Request, user: JwtUser, billing: BillingSvc
) -> BillingSummaryResponse:
    """The plan's price, next payment, payment method, scheduled cancellation
    and refund window, read from the billing provider.

    **Authentication**: Required (interactive session).
    """
    return BillingSummaryResponse.model_validate(
        asdict(await billing.summary(user.user_id))
    )


@router.get(
    "/invoices",
    responses=AUTH_RESPONSES,
    operation_id="listInvoices",
    summary="List Invoices",
)
@limiter.limit(Limits.BILLING_READ)
async def list_invoices(
    request: Request, user: JwtUser, billing: BillingSvc
) -> InvoiceListResponse:
    """Up to 50 payments for the account, newest first.

    **Authentication**: Required (interactive session).
    """
    invoices = await billing.invoices(user.user_id)
    return InvoiceListResponse.model_validate(
        {"invoices": [asdict(i) for i in invoices]}
    )


@router.post(
    "/invoices/{invoice_id}/download",
    responses=AUTH_RESPONSES,
    operation_id="downloadInvoice",
    summary="Download Invoice",
)
@limiter.limit(Limits.BILLING_WRITE)
async def download_invoice(
    request: Request, invoice_id: str, user: JwtUser, billing: BillingSvc
) -> InvoiceDownloadResponse:
    """A temporary link to the invoice PDF. 404 unless the payment belongs to
    this account.

    **Authentication**: Required (interactive session).
    """
    return InvoiceDownloadResponse(
        url=await billing.invoice_url(user.user_id, invoice_id)
    )


@router.post(
    "/cancel",
    responses=AUTH_RESPONSES,
    operation_id="cancelSubscription",
    summary="Cancel at Period End",
)
@limiter.limit(Limits.BILLING_WRITE)
async def cancel_subscription(
    request: Request, user: JwtUser, billing: BillingSvc
) -> CancelResponse:
    """Schedule the monthly subscription to end with the current billing
    period. Pro stays until then. 409 `not_cancellable` for yearly plans, no
    subscription, or a cancellation already scheduled.

    **Authentication**: Required (interactive session).
    """
    return CancelResponse(cancel_scheduled_for=await billing.cancel(user.user_id))


@router.post(
    "/resume",
    responses=AUTH_RESPONSES,
    operation_id="resumeSubscription",
    summary="Undo Scheduled Cancellation",
)
@limiter.limit(Limits.BILLING_WRITE)
async def resume_subscription(
    request: Request, user: JwtUser, billing: BillingSvc
) -> EmptyResponse:
    """Keep the monthly subscription. 409 `nothing_to_resume` when no
    cancellation is scheduled.

    **Authentication**: Required (interactive session).
    """
    await billing.resume(user.user_id)
    return EmptyResponse()


@router.post(
    "/refund-request",
    status_code=202,
    responses=AUTH_RESPONSES,
    operation_id="requestRefund",
    summary="Request a Refund",
)
@limiter.limit(Limits.CONTACT)
async def request_refund(
    request: Request,
    body: RefundRequest,
    user: JwtUser,
    billing: BillingSvc,
    contact: ContactSvc,
) -> EmptyResponse:
    """Send a refund request to support. 409 `refund_window_closed` when the
    last payment is older than 14 days or already refunded.

    **Authentication**: Required (interactive session).
    """
    charge = await billing.refund_context(user.user_id)
    await contact.send_refund_request(
        email=user.email or "unknown",
        user_id=str(user.user_id),
        transaction_id=charge.id,
        reason=body.reason,
    )
    return EmptyResponse()


@router.post(
    "/webhooks/paddle",
    include_in_schema=False,
    operation_id="paddleWebhook",
)
@limiter.exempt
async def paddle_webhook(request: Request, billing: BillingSvc) -> WebhookAckResponse:
    raw = await request.body()
    outcome = await billing.handle_webhook(raw, request.headers.get("Paddle-Signature"))
    return WebhookAckResponse(outcome=outcome)
