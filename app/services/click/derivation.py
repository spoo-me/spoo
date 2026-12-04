"""Per-click facts derived from the raw request, shared by the stats handler
and the live stream so a click reads the same wherever it is shown."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ua_parser import Result
from ua_parser import parse as ua_parse

from app.errors import ValidationError
from app.infrastructure.geoip import GeoIPService
from app.infrastructure.logging import get_logger
from app.services.click.bot_detection import get_bot_name, is_bot_request
from app.shared.url_utils import registrable_domain

log = get_logger(__name__)

_DESKTOP_OS_FAMILIES = frozenset(
    {"Windows", "Mac OS X", "Linux", "Chrome OS", "Ubuntu", "Fedora"}
)
_MOBILE_OS_FAMILIES = frozenset({"Windows Phone", "KaiOS", "Firefox OS"})


def classify_device(ua: Result, user_agent: str) -> str:
    """Bucket a parsed UA into ``mobile`` / ``tablet`` / ``desktop`` / ``unknown``.

    ua-parser reports device family/brand/model but deliberately no type;
    this is the token fallback chain Matomo's DeviceDetector itself uses
    when its model regexes don't decide. The signals survive Chrome's UA
    reduction (the "Mobile" token and OS family are preserved; the device
    model is frozen to "K"). Known, accepted limit: iPad Safari sends a
    Mac UA since iPadOS 13 and lands in ``desktop`` — indistinguishable
    server-side, counted the same way by GA4/Adobe/Matomo.
    """
    os_family = ua.os.family if ua.os else ""
    device_family = ua.device.family if ua.device else ""
    if os_family == "iOS":
        return "tablet" if "iPad" in device_family else "mobile"
    if os_family == "Android":
        # Chrome on Android carries "Mobile" on phones only; tablets omit it
        return "mobile" if "Mobile" in user_agent else "tablet"
    if os_family in _DESKTOP_OS_FAMILIES:
        return "desktop"
    if os_family in _MOBILE_OS_FAMILIES:
        return "mobile"
    if device_family == "Generic Smartphone":
        return "mobile"
    if device_family == "Generic Tablet":
        return "tablet"
    return "unknown"


def sanitize_referrer(referrer: str | None) -> str | None:
    """The v2 stored form: registrable domain, Mongo-unsafe characters removed."""
    if not referrer:
        return None
    domain = registrable_domain(referrer)
    domain = re.sub(r"[$\x00-\x1F\x7F-\x9F]", "_", domain)
    return re.sub(r"[^a-zA-Z0-9.-]", "_", domain)


@dataclass(frozen=True)
class ClickFacts:
    browser: str
    os: str
    device: str
    referrer: str | None
    country: str
    city: str
    is_bot: bool
    bot_name: str | None


async def derive_click_facts(
    geoip: GeoIPService,
    *,
    user_agent: str,
    client_ip: str,
    referrer: str | None,
    cf_city: str | None,
    schema: str = "v2",
) -> ClickFacts:
    """Raises ``ValidationError`` for a missing or unparseable User-Agent."""
    if not user_agent:
        raise ValidationError("Invalid User-Agent")

    try:
        ua = ua_parse(user_agent)
    except Exception:
        log.warning("ua_parse_failed", schema=schema, user_agent=user_agent[:200])
        raise ValidationError(
            "An internal error occurred while processing the User-Agent"
        ) from None

    if not ua or not ua.user_agent or not ua.os:
        log.debug("ua_invalid", schema=schema, user_agent=user_agent[:200])
        raise ValidationError("Invalid User-Agent")

    country = await geoip.get_country(client_ip)
    city = await geoip.get_city(client_ip) or cf_city
    is_bot = is_bot_request(user_agent)

    return ClickFacts(
        browser=ua.user_agent.family,
        os=ua.os.family,
        device=classify_device(ua, user_agent),
        referrer=sanitize_referrer(referrer),
        country=country or "Unknown",
        city=city or "Unknown",
        is_bot=is_bot,
        bot_name=get_bot_name(user_agent) if is_bot else None,
    )
