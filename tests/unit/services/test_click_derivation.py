"""derive_click_facts: the one place a click's browser, device and geo are decided."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.errors import ValidationError
from app.services.click.derivation import derive_click_facts, sanitize_referrer

CHROME_WIN = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0"
)
GOOGLEBOT_MOBILE = (
    "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/W.X.Y.Z Mobile Safari/537.36 "
    "(compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
)


def _geoip(country="Germany", city="Berlin"):
    geoip = AsyncMock()
    geoip.get_country.return_value = country
    geoip.get_city.return_value = city
    return geoip


async def _derive(geoip=None, **overrides):
    args = dict(user_agent=CHROME_WIN, client_ip="1.2.3.4", referrer=None, cf_city=None)
    args.update(overrides)
    return await derive_click_facts(geoip or _geoip(), **args)


async def test_browser_os_device_and_geo():
    facts = await _derive()
    assert (facts.browser, facts.os, facts.device) == ("Chrome", "Windows", "desktop")
    assert (facts.country, facts.city) == ("Germany", "Berlin")
    assert facts.is_bot is False and facts.bot_name is None


async def test_cf_city_fills_in_when_geoip_has_no_city():
    facts = await _derive(_geoip(city=None), cf_city="Hamburg")
    assert facts.city == "Hamburg"


async def test_unknown_when_neither_source_knows():
    facts = await _derive(_geoip(country=None, city=None))
    assert (facts.country, facts.city) == ("Unknown", "Unknown")


async def test_bot_is_named():
    facts = await _derive(user_agent=GOOGLEBOT_MOBILE)
    assert facts.is_bot is True
    assert facts.bot_name


@pytest.mark.parametrize("user_agent", ["", "!!"])
async def test_missing_or_unparseable_ua_is_rejected(user_agent):
    with pytest.raises(ValidationError):
        await _derive(user_agent=user_agent)


def test_referrer_is_reduced_to_a_safe_domain():
    assert sanitize_referrer(None) is None
    assert sanitize_referrer("") is None
    assert sanitize_referrer("https://www.t.co/x?y=1") == "t.co"
