"""The billing section's routes: summary, invoices, invoice download, cancel,
resume and refund request, over real services and a recorded Paddle transport.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

import app.services.billing.service as billing_service
from app.dependencies import get_contact_service
from app.services.contact_service import ContactService

from . import test_billing as tb
from .test_billing import USER_ID, World

CUSTOMER = "ctm_01hv6y1jedq4p1n0yqn5ba3ky4"
PERIOD_END = "2026-10-04T10:18:47.635628Z"
VISA = {
    "status": "captured",
    "method_details": {"type": "card", "card": {"type": "visa", "last4": "4242"}},
}


def charge(
    tx_id: str,
    *,
    status: str = "completed",
    days_ago: float = 1,
    amount: int = 900,
    refunded: bool = False,
    customer: str = CUSTOMER,
    payment: dict | None = VISA,
) -> dict:
    billed = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {
        "id": tx_id,
        "status": status,
        "customer_id": customer,
        "billed_at": billed.isoformat(),
        "created_at": billed.isoformat(),
        "currency_code": "USD",
        "items": [{"price": {"id": "pri_pro_monthly_test", "name": "Pro monthly"}}],
        "details": {
            "totals": {"grand_total": str(amount), "currency_code": "USD"},
            "adjusted_totals": {"grand_total": "0" if refunded else str(amount)},
        },
        "payments": [payment] if payment else [],
    }


class AccountPaddle(tb.Paddle):
    def __init__(self):
        super().__init__()
        self.charges: list[dict] = []
        self.patches: list[tuple[str, dict]] = []

    def add_charge(self, **kw) -> dict:
        c = charge(**kw)
        self.charges.append(c)
        self.transactions[c["id"]] = c
        return c

    def set_from_fixture(self, name: str) -> dict:
        payload = super().set_from_fixture(name)
        data = payload["data"]
        if payload["event_type"].startswith("subscription."):
            data["management_urls"] = {
                "update_payment_method": "https://portal.test/pm"
            }
            data["recurring_transaction_details"] = {
                "totals": {"grand_total": "900", "currency_code": "USD"}
            }
        return payload

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/transactions":
            wanted = request.url.params["status"].split(",")
            rows = [
                c
                for c in self.charges
                if c["customer_id"] == request.url.params["customer_id"]
                and c["status"] in wanted
            ]
            return httpx.Response(200, json={"data": rows, "meta": {"pagination": {}}})
        if request.method == "GET" and path.endswith("/invoice"):
            tx = path.split("/")[2]
            return httpx.Response(200, json={"data": {"url": f"https://pdf.test/{tx}"}})
        if (
            request.method == "POST"
            and path.endswith("/cancel")
            and not self.fail_cancel
        ):
            sub = self.subscriptions[path.split("/")[2]]
            sub["scheduled_change"] = {
                "action": "cancel",
                "effective_at": sub["current_billing_period"]["ends_at"],
            }
            self.posts.append((path, json.loads(request.content or b"{}")))
            return httpx.Response(200, json={"data": sub})
        if request.method == "PATCH":
            body = json.loads(request.content)
            self.patches.append((path, body))
            sub = self.subscriptions[path.split("/")[2]]
            if "scheduled_change" in body:
                sub["scheduled_change"] = body["scheduled_change"]
            return httpx.Response(200, json={"data": sub})
        return super().handler(request)


class FakeNotifier:
    def __init__(self):
        self.embeds: list[dict] = []
        self.ok = True

    async def send_embed(self, **kw) -> bool:
        self.embeds.append(kw)
        return self.ok


def make_world() -> tuple[World, FakeNotifier]:
    with patch.object(tb, "Paddle", AccountPaddle):
        w = World()
    notifier = FakeNotifier()
    contact = ContactService(notifier, captcha=None)  # type: ignore[arg-type]
    w.app.dependency_overrides[get_contact_service] = lambda: contact
    return w, notifier


def summary(w: World) -> dict:
    resp = w.client.get("/api/v1/billing/summary")
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestSummary:
    def test_free_account_is_all_null(self):
        w, _ = make_world()
        assert summary(w) == {
            "kind": None,
            "status": None,
            "price": None,
            "next_payment": None,
            "payment_method": None,
            "cancel_scheduled_for": None,
            "update_payment_method_url": None,
            "refund_eligible_until": None,
        }

    def test_recurring_active_shows_the_discounted_price_and_card(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_1", days_ago=3)
        body = summary(w)
        assert body["kind"] == "recurring"
        assert body["status"] == "active"
        assert body["price"] == {"amount": 900, "currency": "USD", "interval": "month"}
        assert body["next_payment"]["amount"] == 900
        assert body["next_payment"]["currency"] == "USD"
        assert body["next_payment"]["date"].startswith("2026-10-04T10:18:47")
        assert body["payment_method"] == {"kind": "card", "label": "Visa ending 4242"}
        assert body["cancel_scheduled_for"] is None
        assert body["update_payment_method_url"] == "https://portal.test/pm"
        assert body["refund_eligible_until"] is not None

    @pytest.mark.asyncio
    async def test_recurring_with_a_scheduled_cancel_has_no_next_payment(self):
        w, _ = make_world()
        w.deliver("subscription_updated_cancel_scheduled")
        w.paddle.add_charge(tx_id="txn_1")
        body = summary(w)
        assert body["status"] == "cancel_at_period_end"
        assert body["next_payment"] is None
        assert body["cancel_scheduled_for"] is not None
        assert body["price"]["amount"] == 900

    def test_prepaid_prices_the_last_payment_per_year(self):
        w, _ = make_world()
        w.deliver("transaction_completed_prepaid")
        w.paddle.add_charge(tx_id="txn_year", amount=9000, days_ago=2)
        body = summary(w)
        assert body["kind"] == "prepaid"
        assert body["price"] == {"amount": 9000, "currency": "USD", "interval": "year"}
        assert body["next_payment"] is None
        assert body["update_payment_method_url"] is None
        assert body["cancel_scheduled_for"] is None
        assert body["payment_method"]["label"] == "Visa ending 4242"

    def test_paypal_and_unknown_methods_get_neutral_labels(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(
            tx_id="txn_1",
            payment={"status": "captured", "method_details": {"type": "paypal"}},
        )
        assert summary(w)["payment_method"] == {"kind": "paypal", "label": "PayPal"}
        w.paddle.charges.clear()
        w.paddle.add_charge(
            tx_id="txn_2",
            payment={"status": "captured", "method_details": {"type": "ideal"}},
        )
        assert summary(w)["payment_method"]["kind"] == "other"
        w.paddle.charges.clear()
        w.paddle.add_charge(tx_id="txn_3", payment=None)
        assert summary(w)["payment_method"] is None

    def test_refund_window_closes_after_fourteen_days_and_on_refund(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_old", days_ago=15)
        assert summary(w)["refund_eligible_until"] is None
        w.paddle.charges.clear()
        w.paddle.add_charge(tx_id="txn_refunded", days_ago=1, refunded=True)
        assert summary(w)["refund_eligible_until"] is None


class TestInvoices:
    def test_lists_paid_refunded_failed_and_pending_newest_first(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_new", days_ago=1)
        w.paddle.add_charge(tx_id="txn_refunded", days_ago=40, refunded=True)
        w.paddle.add_charge(tx_id="txn_failed", status="past_due", days_ago=70)
        w.paddle.add_charge(tx_id="txn_pending", status="billed", days_ago=0)
        w.paddle.add_charge(tx_id="txn_draft", status="draft")
        resp = w.client.get("/api/v1/billing/invoices")
        assert resp.status_code == 200
        rows = resp.json()["invoices"]
        assert [r["id"] for r in rows] == [
            "txn_new",
            "txn_refunded",
            "txn_failed",
            "txn_pending",
        ]
        assert [r["status"] for r in rows] == ["paid", "refunded", "failed", "pending"]
        assert rows[0]["amount"] == 900
        assert rows[0]["currency"] == "USD"
        assert rows[0]["description"] == "Pro monthly"
        assert rows[0]["date"].endswith("+00:00")

    def test_no_account_is_an_empty_list(self):
        w, _ = make_world()
        assert w.client.get("/api/v1/billing/invoices").json() == {"invoices": []}

    def test_download_returns_the_temporary_link(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_mine")
        resp = w.client.post("/api/v1/billing/invoices/txn_mine/download")
        assert resp.status_code == 200
        assert resp.json() == {"url": "https://pdf.test/txn_mine"}

    def test_download_of_someone_elses_transaction_is_404(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_theirs", customer="ctm_someone_else")
        resp = w.client.post("/api/v1/billing/invoices/txn_theirs/download")
        assert resp.status_code == 404

    def test_download_of_an_unknown_transaction_is_404(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        assert (
            w.client.post("/api/v1/billing/invoices/txn_nope/download").status_code
            == 404
        )

    def test_download_without_an_account_is_404(self):
        w, _ = make_world()
        assert (
            w.client.post("/api/v1/billing/invoices/txn_x/download").status_code == 404
        )


class TestCancelAndResume:
    def test_cancel_schedules_at_period_end_and_entitlements_follow(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        resp = w.client.post("/api/v1/billing/cancel")
        assert resp.status_code == 200
        assert resp.json()["cancel_scheduled_for"].startswith("2026-10-04T10:18:47")
        path, body = w.paddle.posts[-1]
        assert path.endswith("/cancel")
        assert body == {"effective_from": "next_billing_period"}
        assert w.me()["plan"]["status"] == "cancel_at_period_end"
        w.paddle.add_charge(tx_id="txn_1")
        after = summary(w)
        assert after["cancel_scheduled_for"] is not None
        assert after["next_payment"] is None

    def test_cancel_twice_is_409_not_cancellable(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        assert w.client.post("/api/v1/billing/cancel").status_code == 200
        resp = w.client.post("/api/v1/billing/cancel")
        assert resp.status_code == 409
        assert resp.json()["code"] == "not_cancellable"

    def test_cancel_without_a_subscription_is_409(self):
        w, _ = make_world()
        resp = w.client.post("/api/v1/billing/cancel")
        assert resp.status_code == 409
        assert resp.json()["code"] == "not_cancellable"

    def test_cancel_a_prepaid_year_is_409_and_never_calls_the_provider(self):
        w, _ = make_world()
        w.deliver("transaction_completed_prepaid")
        resp = w.client.post("/api/v1/billing/cancel")
        assert resp.status_code == 409
        assert resp.json()["code"] == "not_cancellable"
        assert not any(p.endswith("/cancel") for p, _ in w.paddle.posts)

    def test_resume_removes_the_scheduled_cancel(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.client.post("/api/v1/billing/cancel")
        resp = w.client.post("/api/v1/billing/resume")
        assert resp.status_code == 200
        assert resp.json() == {}
        assert w.paddle.patches[-1][1] == {"scheduled_change": None}
        assert w.me()["plan"]["status"] == "active"

    def test_resume_waits_out_a_webhook_holding_the_lock(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.client.post("/api/v1/billing/cancel")
        key = f"billing:lock:user:{tb.USER_ID}"
        w.redis.store[key] = "slow-handler"
        threading.Timer(0.3, lambda: w.redis.store.pop(key, None)).start()
        resp = w.client.post("/api/v1/billing/resume")
        assert resp.status_code == 200
        assert w.me()["plan"]["status"] == "active"

    def test_cancel_waits_out_a_webhook_holding_the_lock(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        key = f"billing:lock:user:{tb.USER_ID}"
        w.redis.store[key] = "slow-handler"
        threading.Timer(0.3, lambda: w.redis.store.pop(key, None)).start()
        resp = w.client.post("/api/v1/billing/cancel")
        assert resp.status_code == 200
        assert w.me()["plan"]["status"] == "cancel_at_period_end"

    def test_a_lock_that_never_frees_is_still_409(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.client.post("/api/v1/billing/cancel")
        w.redis.store[f"billing:lock:user:{tb.USER_ID}"] = "stuck"
        with patch.object(billing_service, "_SYNC_LOCK_WAIT_SECONDS", 0.2):
            resp = w.client.post("/api/v1/billing/resume")
        assert resp.status_code == 409

    def test_resume_with_nothing_scheduled_is_409(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        resp = w.client.post("/api/v1/billing/resume")
        assert resp.status_code == 409
        assert resp.json()["code"] == "nothing_to_resume"
        assert w.paddle.patches == []

    def test_resume_without_a_subscription_is_409(self):
        w, _ = make_world()
        resp = w.client.post("/api/v1/billing/resume")
        assert resp.status_code == 409
        assert resp.json()["code"] == "nothing_to_resume"

    def test_provider_failure_on_cancel_is_502_and_leaves_state_alone(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.fail_cancel = True
        assert w.client.post("/api/v1/billing/cancel").status_code == 502
        assert w.me()["plan"]["status"] == "active"


class TestRefundRequest:
    def test_inside_the_window_it_reaches_support_with_the_details(self):
        w, notifier = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_recent", days_ago=3)
        resp = w.client.post(
            "/api/v1/billing/refund-request", json={"reason": "Not using it"}
        )
        assert resp.status_code == 202
        assert resp.json() == {}
        embed = notifier.embeds[-1]
        assert embed["channel"] == "contact"
        text = json.dumps(embed["fields"])
        assert str(USER_ID) in text
        assert "txn_recent" in text
        assert "Not using it" in text

    def test_reason_is_optional(self):
        w, notifier = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_recent", days_ago=3)
        assert (
            w.client.post("/api/v1/billing/refund-request", json={}).status_code == 202
        )
        assert "none given" in json.dumps(notifier.embeds[-1]["fields"])

    def test_reason_over_a_thousand_characters_is_rejected(self):
        w, notifier = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_recent", days_ago=3)
        resp = w.client.post(
            "/api/v1/billing/refund-request", json={"reason": "x" * 1001}
        )
        assert resp.status_code == 422
        assert notifier.embeds == []

    def test_outside_the_window_is_409_and_sends_nothing(self):
        w, notifier = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_old", days_ago=15)
        resp = w.client.post("/api/v1/billing/refund-request", json={"reason": "x"})
        assert resp.status_code == 409
        assert resp.json()["code"] == "refund_window_closed"
        assert notifier.embeds == []

    def test_an_already_refunded_payment_is_409(self):
        w, _ = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_r", days_ago=1, refunded=True)
        resp = w.client.post("/api/v1/billing/refund-request", json={})
        assert resp.status_code == 409
        assert resp.json()["code"] == "refund_window_closed"

    def test_no_payments_is_409(self):
        w, _ = make_world()
        resp = w.client.post("/api/v1/billing/refund-request", json={})
        assert resp.status_code == 409
        assert resp.json()["code"] == "refund_window_closed"

    def test_a_failed_send_is_an_error_not_a_silent_202(self):
        w, notifier = make_world()
        w.deliver("subscription_activated")
        w.paddle.add_charge(tx_id="txn_recent", days_ago=3)
        notifier.ok = False
        resp = w.client.post("/api/v1/billing/refund-request", json={})
        assert resp.status_code >= 500
