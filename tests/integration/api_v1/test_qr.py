"""Integration tests for the branded QR image endpoints.

Covers GET /api/v1/qr/{alias} and the /{alias}.qr friendly route: proxy
happy path (including the ?qr=1 tracking contract in the upstream call),
upstream failure mapping to 503, unknown-alias 404, ETag/304 short-circuit,
and size validation.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
from bson import ObjectId
from fastapi.testclient import TestClient

from app.dependencies import get_url_service
from app.errors import NotFoundError
from app.routes.api_v1 import router as api_v1_router
from app.routes.redirect_routes import router as redirect_router
from tests.conftest import build_test_app
from tests.factories import make_url_cache

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _make_cache_data(**overrides):
    overrides.setdefault("alias", "abc123")
    overrides.setdefault("long_url", "https://example.com/destination")
    overrides.setdefault("owner_id", str(ObjectId()))
    return make_url_cache(domain="", **overrides)


def _upstream_response(status_code: int = 200, content: bytes = PNG_BYTES):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    return resp


def _build_client(url_svc: AsyncMock, http_client: AsyncMock) -> TestClient:
    app = build_test_app(
        api_v1_router,
        redirect_router,
        overrides={get_url_service: lambda: url_svc},
        extra_state={"http_client": http_client},
    )
    # Entering the client context runs the lifespan that stamps app.state.
    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()
    return client


def _make_mocks(alias: str = "abc123"):
    url_svc = AsyncMock()
    url_svc.resolve = AsyncMock(return_value=(_make_cache_data(alias=alias), "v2"))
    http_client = AsyncMock()
    http_client.get = AsyncMock(return_value=_upstream_response())
    return url_svc, http_client


class TestQrImageEndpoint:
    def test_serves_png_with_cache_headers(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        resp = client.get("/api/v1/qr/abc123")

        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content == PNG_BYTES
        assert resp.headers["Cache-Control"] == "public, max-age=3600"
        assert resp.headers["ETag"].startswith('"')

    def test_upstream_content_carries_tracking_param(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        client.get("/api/v1/qr/abc123")

        params = http_client.get.call_args.kwargs["params"]
        assert params["content"].endswith("/abc123?qr=1")
        assert params["size"] == 512

    def test_size_param_passed_through(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        client.get("/api/v1/qr/abc123?size=256")

        assert http_client.get.call_args.kwargs["params"]["size"] == 256

    def test_size_out_of_range_rejected(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        assert client.get("/api/v1/qr/abc123?size=1001").status_code == 422
        assert client.get("/api/v1/qr/abc123?size=32").status_code == 422
        http_client.get.assert_not_called()

    def test_unknown_alias_404(self):
        url_svc, http_client = _make_mocks()
        url_svc.resolve = AsyncMock(side_effect=NotFoundError("nope"))
        client = _build_client(url_svc, http_client)

        resp = client.get("/api/v1/qr/missing")

        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"
        http_client.get.assert_not_called()

    def test_upstream_error_status_maps_to_503(self):
        url_svc, http_client = _make_mocks()
        http_client.get = AsyncMock(return_value=_upstream_response(500, b""))
        client = _build_client(url_svc, http_client)

        resp = client.get("/api/v1/qr/abc123")

        assert resp.status_code == 503
        assert resp.json()["code"] == "qr_service_unavailable"

    def test_upstream_connect_error_maps_to_503(self):
        url_svc, http_client = _make_mocks()
        http_client.get = AsyncMock(side_effect=httpx.ConnectError("down"))
        client = _build_client(url_svc, http_client)

        resp = client.get("/api/v1/qr/abc123")

        assert resp.status_code == 503
        assert resp.json()["code"] == "qr_service_unavailable"

    def test_if_none_match_returns_304_without_upstream_call(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        etag = client.get("/api/v1/qr/abc123").headers["ETag"]
        resp = client.get("/api/v1/qr/abc123", headers={"If-None-Match": etag})

        assert resp.status_code == 304
        assert resp.headers["ETag"] == etag
        assert http_client.get.call_count == 1

    def test_weak_etag_form_matches(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        etag = client.get("/api/v1/qr/abc123").headers["ETag"]
        resp = client.get("/api/v1/qr/abc123", headers={"If-None-Match": f"W/{etag}"})

        assert resp.status_code == 304


class TestAliasDotQrRoute:
    def test_serves_same_png(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        resp = client.get("/abc123.qr")

        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content == PNG_BYTES
        url_svc.resolve.assert_awaited_with("abc123")

    def test_does_not_shadow_the_redirect(self):
        url_svc, http_client = _make_mocks()
        client = _build_client(url_svc, http_client)

        resp = client.get("/abc123", follow_redirects=False)

        assert resp.status_code == 302
