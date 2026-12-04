"""Unit tests for WebhookService status transitions."""

from __future__ import annotations

import pytest
from bson import ObjectId

from app.errors import PlanRequiredError, ValidationError
from app.schemas.enums.webhook import EndpointDisabledReason, WebhookStatus
from app.schemas.models.webhook import WebhookEndpointDoc
from app.services.webhooks.service import _status_transition


def _endpoint(
    *,
    status: WebhookStatus = WebhookStatus.ACTIVE,
    disabled_reason: EndpointDisabledReason | None = None,
) -> WebhookEndpointDoc:
    return WebhookEndpointDoc(
        id=ObjectId(),
        user_id=ObjectId(),
        url="https://hooks.example.com/events",
        events=["url.clicked"],
        status=status,
        disabled_reason=disabled_reason,
    )


class TestStatusTransition:
    def test_reactivating_over_limit_endpoint_is_rejected(self):
        doc = _endpoint(
            status=WebhookStatus.DISABLED,
            disabled_reason=EndpointDisabledReason.OVER_LIMIT,
        )
        with pytest.raises(PlanRequiredError):
            _status_transition(doc, WebhookStatus.ACTIVE.value)

    def test_reactivating_failure_disabled_endpoint_clears_reason(self):
        doc = _endpoint(
            status=WebhookStatus.DISABLED,
            disabled_reason=EndpointDisabledReason.CONSECUTIVE_FAILURES,
        )
        updates = _status_transition(doc, WebhookStatus.ACTIVE.value)
        assert updates == {
            "status": "active",
            "disabled_reason": None,
            "consecutive_failures": 0,
            "dropped_count": 0,
        }

    def test_setting_disabled_directly_is_rejected(self):
        with pytest.raises(ValidationError):
            _status_transition(_endpoint(), WebhookStatus.DISABLED.value)
