"""QR logos on /me/qr-logos, and the per-link styles that use them.

Styles are free; anything but the spoo mark in the center is Pro, and a
custom logo must be one of the owner's uploads.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.dependencies import (
    get_current_user,
    get_feature_flag_service,
    get_qr_logo_service,
    get_url_service,
    require_jwt,
)
from app.errors import ValidationError
from app.schemas.models.qr_style import QrLogoDoc, QrStyle

from .conftest import _build_test_app, _make_url_doc, _make_user
from .test_meta_tags_api import _flag_svc

URL_ID = "5f0f1d7a2f9b3c4d5e6f7a8b"
DOTS = {"dot_style": "rounded", "color": "#6D28D9"}
LOGO = QrLogoDoc(id="abc", url="https://r2/abc.png", name="mark")


def _client(user, *, pro: bool, url_svc=None, logo_svc=None) -> TestClient:
    app = _build_test_app(
        {
            get_current_user: lambda: user,
            require_jwt: lambda: user,
            get_url_service: lambda: url_svc or AsyncMock(),
            get_qr_logo_service: lambda: logo_svc or AsyncMock(),
            get_feature_flag_service: lambda: _flag_svc(pro),
        }
    )
    client = TestClient(app, raise_server_exceptions=False)
    # Entering runs the lifespan, which wires app.state services.
    client.__enter__()
    return client


def test_lists_logos():
    user = _make_user(email_verified=True)
    svc = AsyncMock()
    svc.list = AsyncMock(return_value=[LOGO])
    resp = _client(user, pro=False, logo_svc=svc).get("/api/v1/me/qr-logos")
    assert resp.status_code == 200
    assert resp.json() == {"logos": [LOGO.model_dump()]}


def test_upload_needs_pro():
    user = _make_user(email_verified=True)
    svc = AsyncMock()
    body = {"image": "data:image/png;base64,AAAA"}
    client = _client(user, pro=False, logo_svc=svc)
    assert client.post("/api/v1/me/qr-logos", json=body).status_code == 403
    svc.add.assert_not_called()
    svc.add = AsyncMock(return_value=LOGO)
    resp = _client(user, pro=True, logo_svc=svc).post("/api/v1/me/qr-logos", json=body)
    assert resp.status_code == 200 and resp.json()["id"] == "abc"


def test_custom_logo_on_a_link_must_be_an_upload():
    user = _make_user(email_verified=True)
    url_svc = AsyncMock()
    url_svc.update = AsyncMock(return_value=_make_url_doc(owner_id=user.user_id))
    logo_svc = AsyncMock()
    logo_svc.require_owned = AsyncMock(
        side_effect=ValidationError("not yours", field="logo_url")
    )
    client = _client(user, pro=True, url_svc=url_svc, logo_svc=logo_svc)
    missing = {"qr_style": {"logo": "custom"}}
    assert client.patch(f"/api/v1/urls/{URL_ID}", json=missing).status_code in (
        400,
        422,
    )
    other = {"qr_style": {"logo": "custom", "logo_url": "https://r2/x.png"}}
    assert client.patch(f"/api/v1/urls/{URL_ID}", json=other).status_code in (400, 422)
    url_svc.update.assert_not_called()


def test_bad_color_is_rejected():
    user = _make_user(email_verified=True)
    resp = _client(user, pro=True).patch(
        f"/api/v1/urls/{URL_ID}", json={"qr_style": {"color": "red"}}
    )
    assert resp.status_code in (400, 422)


def test_link_style_round_trips_on_patch():
    user = _make_user(email_verified=True)
    doc = _make_url_doc(owner_id=user.user_id)
    doc.qr_style = QrStyle(logo="none")
    url_svc = AsyncMock()
    url_svc.update = AsyncMock(return_value=doc)
    resp = _client(user, pro=True, url_svc=url_svc).patch(
        f"/api/v1/urls/{URL_ID}", json={"qr_style": {"logo": "none"}}
    )
    assert resp.status_code == 200
    assert resp.json()["qr_style"]["logo"] == "none"


def test_link_logo_change_needs_pro_but_styles_and_clearing_do_not():
    user = _make_user(email_verified=True)
    url_svc = AsyncMock()
    url_svc.update = AsyncMock(return_value=_make_url_doc(owner_id=user.user_id))
    client = _client(user, pro=False, url_svc=url_svc)
    hide = {"qr_style": {"logo": "none"}}
    assert client.patch(f"/api/v1/urls/{URL_ID}", json=hide).status_code == 403
    assert (
        client.patch(f"/api/v1/urls/{URL_ID}", json={"qr_style": DOTS}).status_code
        == 200
    )
    assert (
        client.patch(f"/api/v1/urls/{URL_ID}", json={"qr_style": None}).status_code
        == 200
    )


def test_shorten_with_hidden_logo_needs_pro():
    user = _make_user(email_verified=True)
    url_svc = AsyncMock()
    body = {"long_url": "https://example.com", "qr_style": {"logo": "none"}}
    resp = _client(user, pro=False, url_svc=url_svc).post("/api/v1/shorten", json=body)
    assert resp.status_code == 403
    url_svc.create.assert_not_called()
