"""Unit tests for all email templates rendered through ZeptoMailProvider."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import EmailSettings
from app.infrastructure.email.zeptomail import ZeptoMailProvider

TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "app" / "templates" / "emails"
STATIC_IMAGES_DIR = Path(__file__).resolve().parents[3] / "app" / "static" / "images"
CADDYFILE_PATH = Path(__file__).resolve().parents[3] / "deploy" / "caddy" / "Caddyfile"
IMG_SRC_RE = re.compile(r'<img[^>]+src="([^"]+)"')

ALL_SENDABLE_TEMPLATES = [
    (
        "verification.html",
        {"otp_code": "482910", "user_name": "Alex"},
        ["482910", "https://spoo.me", "Verify your email address"],
    ),
    (
        "welcome.html",
        {"user_name": "Alex"},
        ["Alex", "https://spoo.me/dashboard", "Open dashboard"],
    ),
    (
        "password_reset.html",
        {"otp_code": "931047", "user_name": "Alex"},
        ["931047", "Reset your password", "support@spoo.me"],
    ),
    (
        "deletion_requested.html",
        {
            "purge_date": "August 26, 2026 at 14:03 UTC",
            "restore_url": "https://spoo.me/restore-account?token=tok123",
        },
        [
            "August 26, 2026 at 14:03 UTC",
            "https://spoo.me/restore-account?token=tok123",
            "Cancel account deletion",
        ],
    ),
    (
        "deletion_requested.html",
        {"purge_date": "August 26, 2026 at 14:03 UTC", "restore_url": None},
        ["https://spoo.me/login", "Restore my account", "restore option"],
    ),
    (
        "deletion_cancelled.html",
        {},
        ["cancelled", "https://spoo.me/dashboard", "support@spoo.me"],
    ),
    (
        "deletion_completed.html",
        {},
        ["permanently deleted", "15 days", "Support Team, spoo.me"],
    ),
    (
        "plan_reminder.html",
        {
            "end_date": "January 25, 2027",
            "days_left": 7,
            "grace_days": 14,
            "scheduled_cancel": False,
            "domains": ["go.acme.com", "links.acme.com"],
        },
        ["January 25, 2027", "go.acme.com", "https://spoo.me/upgrade", "Renew Pro"],
    ),
    (
        "plan_reminder.html",
        {
            "end_date": "January 25, 2027",
            "days_left": 1,
            "grace_days": 14,
            "scheduled_cancel": True,
            "domains": [],
        },
        ["1 day", "https://spoo.me/dashboard/settings", "Manage billing settings"],
    ),
    (
        "plan_grace_started.html",
        {
            "grace_date": "February 8, 2027",
            "grace_days": 14,
            "domains": ["go.acme.com"],
        },
        ["until February 8, 2027", "14", "go.acme.com", "https://spoo.me/upgrade"],
    ),
    (
        "plan_lapsed.html",
        {"lapsed_date": "February 8, 2027", "domains": ["go.acme.com"]},
        ["ended on February 8, 2027", "go.acme.com", "https://spoo.me/upgrade"],
    ),
    (
        "welcome_pro.html",
        {"user_name": "Alex"},
        [
            "Welcome to spoo.me Pro",
            "https://spoo.me/dashboard/domains",
            "Connect a domain",
            "https://spoo.me/upgrade/welcome",
            "Custom domains",
            "Branded QR codes",
            "Live click stream",
        ],
    ),
    (
        "payment_failed.html",
        {"user_name": "Alex"},
        [
            "Your renewal payment failed",
            "https://spoo.me/dashboard/settings",
            "Update payment method",
            "Paddle",
        ],
    ),
    (
        "plan_cancelled.html",
        {"user_name": "Alex", "period_end_date": "November 4, 2026"},
        [
            "Pro cancellation scheduled",
            "November 4, 2026",
            "https://spoo.me/dashboard/settings",
            "nothing is deleted",
        ],
    ),
]


def _make_provider(
    app_url: str = "https://spoo.me",
) -> tuple[ZeptoMailProvider, MagicMock]:
    http = MagicMock()
    http.post = AsyncMock(return_value=MagicMock(status_code=200))
    provider = ZeptoMailProvider(
        settings=EmailSettings(
            zepto_api_token="test-token",
            zepto_from_email="noreply@spoo.me",
            zepto_from_name="spoo.me",
        ),
        http_client=http,
        app_url=app_url,
    )
    return provider, http


def test_all_email_template_files_are_covered():
    on_disk = {p.name for p in TEMPLATE_DIR.glob("*.html")} - {"base.html"}
    covered = {name for name, _, _ in ALL_SENDABLE_TEMPLATES}
    assert on_disk == covered


@pytest.mark.parametrize(
    ("template_name", "context", "expected_snippets"), ALL_SENDABLE_TEMPLATES
)
def test_template_renders_clean_modern_html(template_name, context, expected_snippets):
    provider, _ = _make_provider()
    html = provider._jinja.get_template(template_name).render(
        app_url="https://spoo.me", **context
    )

    assert 'name="color-scheme" content="light dark"' in html
    assert 'name="supported-color-schemes" content="light dark"' in html
    assert "@media (prefers-color-scheme: dark)" in html
    assert "[data-ogsc]" in html
    assert "[data-ogsb]" in html
    assert "<!--[if mso]>" in html
    assert 'width="560"' in html
    if 'class="btn-primary"' in html:
        assert 'bgcolor="#111113"' in html
        assert "mso-padding-alt:" in html
    if template_name == "deletion_completed.html":
        assert "icon-box-danger" in html
    assert "netlify.app" not in html
    assert "new.email" not in html
    srcs = IMG_SRC_RE.findall(html)
    assert srcs, f"{template_name} should include self-hosted brand/status icons"
    prefix = "https://spoo.me/static/images/"
    for src in srcs:
        assert src.startswith(prefix), (
            f"unexpected image host in {template_name}: {src}"
        )
        rel = src[len(prefix) :]
        assert (STATIC_IMAGES_DIR / rel).is_file(), f"missing static icon: {rel}"
    assert "\u2014" not in html
    assert "\u2013" not in html
    assert "support@spoo.me" in html
    assert "https://github.com/spoo-me/spoo" in html
    assert "https://spoo.me/discord" in html
    assert "https://x.com/spoo_me" in html

    for snippet in expected_snippets:
        assert snippet in html


@pytest.mark.parametrize(
    ("template_name", "context"),
    [
        (
            "verification.html",
            {"otp_code": "<script>x</script>", "user_name": "<b>A</b>"},
        ),
        ("welcome.html", {"user_name": "<img src=x onerror=alert(1)>"}),
        ("password_reset.html", {"otp_code": "123456", "user_name": "<svg/onload=1>"}),
        ("welcome_pro.html", {"user_name": "<script>bad()</script>"}),
        ("payment_failed.html", {"user_name": "<script>bad()</script>"}),
        (
            "plan_cancelled.html",
            {"user_name": "<b>A</b>", "period_end_date": "<script>x</script>"},
        ),
        (
            "plan_reminder.html",
            {
                "end_date": "Jan 1, 2027",
                "days_left": 7,
                "grace_days": 14,
                "scheduled_cancel": False,
                "domains": ["<script>evil.com</script>"],
            },
        ),
        (
            "deletion_requested.html",
            {
                "purge_date": "<script>x</script>",
                "restore_url": "https://spoo.me/restore-account?token=<b>A</b>",
            },
        ),
        (
            "plan_grace_started.html",
            {
                "grace_date": "<script>x</script>",
                "grace_days": 14,
                "domains": ["<svg/onload=1>"],
            },
        ),
        (
            "plan_lapsed.html",
            {
                "lapsed_date": "<script>x</script>",
                "domains": ["<b>A</b>"],
            },
        ),
    ],
)
def test_templates_autoescape_untrusted_values(template_name, context):
    provider, _ = _make_provider()
    html = provider._jinja.get_template(template_name).render(
        app_url="https://spoo.me", **context
    )
    assert "<script>" not in html
    assert "<svg" not in html
    assert "<b>A</b>" not in html


def test_optional_variables_omit_cleanly():
    provider, _ = _make_provider()
    for name, ctx in [
        ("verification.html", {"otp_code": "123456", "user_name": None}),
        ("welcome.html", {"user_name": None}),
        ("password_reset.html", {"otp_code": "654321", "user_name": None}),
        ("welcome_pro.html", {"user_name": None}),
        ("payment_failed.html", {"user_name": None}),
        ("plan_cancelled.html", {"user_name": None, "period_end_date": ""}),
    ]:
        html = provider._jinja.get_template(name).render(
            app_url="https://spoo.me", **ctx
        )
        assert "None" not in html


async def test_provider_methods_contain_no_em_or_en_dashes():
    provider, http = _make_provider()
    purge_at = datetime(2026, 8, 26, 14, 3, tzinfo=timezone.utc)
    calls = [
        provider.send_verification_email("a@example.com", "Alex", "123456"),
        provider.send_welcome_email("a@example.com", "Alex"),
        provider.send_password_reset_email("a@example.com", "Alex", "654321"),
        provider.send_deletion_requested("a@example.com", purge_at, restore_token="t"),
        provider.send_deletion_cancelled("a@example.com"),
        provider.send_erasure_confirmation("a@example.com"),
    ]
    for coro in calls:
        assert await coro is True
        payload = http.post.call_args.kwargs["json"]
        for field in ("subject", "htmlbody", "textbody"):
            assert "\u2014" not in payload[field]
            assert "\u2013" not in payload[field]
            assert "netlify.app" not in payload[field]
            assert "new.email" not in payload[field]


async def test_trailing_slash_app_url_never_produces_double_slashes():
    provider, http = _make_provider(app_url="https://spoo.me///")
    purge_at = datetime(2026, 8, 26, 14, 3, tzinfo=timezone.utc)
    calls = [
        provider.send_welcome_email("a@example.com", "Alex"),
        provider.send_deletion_requested("a@example.com", purge_at, restore_token="t"),
        provider.send_html(
            "a@example.com",
            "Welcome to spoo.me Pro",
            "welcome_pro.html",
            {"user_name": "Alex"},
            "Welcome",
        ),
    ]
    for coro in calls:
        assert await coro is True
        payload = http.post.call_args.kwargs["json"]
        for field in ("htmlbody", "textbody"):
            assert "https://spoo.me//" not in payload[field]
            assert "//static/" not in payload[field]
            assert "//dashboard" not in payload[field]
            assert "//restore-account" not in payload[field]


async def test_send_html_populates_to_name_from_context():
    provider, http = _make_provider()
    assert (
        await provider.send_html(
            "a@example.com",
            "Welcome to spoo.me Pro",
            "welcome_pro.html",
            {"user_name": "Alex"},
            "Welcome",
        )
        is True
    )
    payload = http.post.call_args.kwargs["json"]
    assert payload["to"][0]["email_address"]["name"] == "Alex"

    assert (
        await provider.send_html(
            "b@example.com",
            "Welcome to spoo.me Pro",
            "welcome_pro.html",
            {"user_name": None},
            "Welcome",
        )
        is True
    )
    payload = http.post.call_args.kwargs["json"]
    assert payload["to"][0]["email_address"]["name"] == "b@example.com"


def test_caddyfile_routes_restore_account_to_next_in_prod_and_beta():
    caddy = CADDYFILE_PATH.read_text()
    next_blocks = re.findall(r"@next\s*\{([^}]*)\}", caddy, re.DOTALL)
    assert len(next_blocks) == 2
    for block in next_blocks:
        assert "/restore-account" in block
