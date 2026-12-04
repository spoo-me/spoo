"""POST /internal/v1/edge-clicks: auth gate, disabled state, hidden from OpenAPI."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from app.config import AppSettings
from app.dependencies import (
    get_click_sink,
    get_entitlement_service,
    get_redis,
    get_settings,
    get_url_service,
)
from app.routes.internal_routes import router
from app.services.edge_cache.clicks import sign
from app.services.entitlements.resolver import for_plan
from app.services.features.catalog import Plan
from tests.conftest import build_test_app
from tests.factories import make_url_cache

SECRET = "route-secret"
OWNER = "507f1f77bcf86cd799439022"


def _client(secrets: dict[str, str]):
    settings = AppSettings()
    settings.edge_cache.clicks_secrets = secrets
    urls = MagicMock()
    urls.resolve = AsyncMock(return_value=(make_url_cache(owner_id=OWNER), "v2"))
    ents = MagicMock()
    ents.resolve_for = AsyncMock(return_value=for_plan(Plan.PRO))
    sink = MagicMock()
    sink.emit_many = AsyncMock()
    app = build_test_app(
        router,
        overrides={
            get_settings: lambda: settings,
            get_redis: lambda: None,
            get_url_service: lambda: urls,
            get_entitlement_service: lambda: ents,
            get_click_sink: lambda: sink,
        },
    )
    return TestClient(app), sink


def _post(client, payload, *, secret=SECRET, key_id="k1", at=None):
    body = json.dumps(payload).encode()
    ts = str(int(time.time() if at is None else at))
    return client.post(
        "/internal/v1/edge-clicks",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Spoo-Edge-Timestamp": ts,
            "X-Spoo-Edge-Signature": sign(secret, ts, body),
            "X-Spoo-Edge-Key-Id": key_id,
        },
    )


def _click(ray="r1"):
    return {
        "host": "spoo.me",
        "code": "abc1234",
        "ts": int(time.time() * 1000),
        "ray": ray,
        "ip": "203.0.113.9",
        "ua": "Mozilla/5.0",
    }


def test_signed_batch_is_accepted():
    client, sink = _client({"k1": SECRET})

    resp = _post(client, {"clicks": [_click()]})

    assert resp.status_code == 200
    assert resp.json() == {"accepted": 1, "duplicate": 0, "skipped": 0}
    sink.emit_many.assert_awaited_once()


def test_bad_signature_is_401_and_emits_nothing():
    client, sink = _client({"k1": SECRET})

    resp = _post(client, {"clicks": [_click()]}, secret="wrong")

    assert resp.status_code == 401
    sink.emit_many.assert_not_awaited()


def test_stale_timestamp_is_401():
    client, _ = _client({"k1": SECRET})

    assert _post(client, {"clicks": []}, at=time.time() - 400).status_code == 401


def test_unknown_key_id_is_401():
    client, _ = _client({"k1": SECRET})

    assert _post(client, {"clicks": []}, key_id="nope").status_code == 401


def test_no_configured_secrets_means_404():
    client, _ = _client({})

    assert _post(client, {"clicks": []}).status_code == 404


def test_more_than_500_clicks_is_413():
    client, _ = _client({"k1": SECRET})

    resp = _post(client, {"clicks": [_click(str(i)) for i in range(501)]})

    assert resp.status_code == 413


def test_body_without_clicks_is_400():
    client, _ = _client({"k1": SECRET})

    assert _post(client, {"nope": 1}).status_code == 400


def test_route_is_not_in_openapi():
    client, _ = _client({"k1": SECRET})

    assert "/internal/v1/edge-clicks" not in client.get("/openapi.json").text
