from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

from errors import NotFoundError, ValidationError
from schemas.models.qr_style import QrLogoDoc
from services.qr_logo_service import QrLogoService

USER = ObjectId()
LOGO = QrLogoDoc(id="abc", url="https://r2/abc.png", name="mark")


def _service(logos: list[QrLogoDoc]) -> tuple[QrLogoService, AsyncMock]:
    repo = AsyncMock()
    repo.find_by_id = AsyncMock(return_value=MagicMock(qr_logos=logos))
    return QrLogoService(repo), repo


@pytest.mark.asyncio
async def test_a_link_can_only_use_its_owners_logos():
    svc, _ = _service([LOGO])
    await svc.require_owned(USER, LOGO.url)
    with pytest.raises(ValidationError):
        await svc.require_owned(USER, "https://r2/someone-else.png")


@pytest.mark.asyncio
async def test_removing_an_unknown_logo_is_not_found():
    svc, repo = _service([LOGO])
    with pytest.raises(NotFoundError):
        await svc.remove(USER, "nope")
    repo.update.assert_not_called()
    await svc.remove(USER, "abc")
    repo.update.assert_awaited_once_with(USER, {"$pull": {"qr_logos": {"id": "abc"}}})


@pytest.mark.asyncio
async def test_upload_needs_storage():
    svc, repo = _service([])
    with pytest.raises(ValidationError):
        await svc.add(USER, "data:image/png;base64,AAAA", "x")
    repo.update.assert_not_called()
