from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

from app.errors import NotFoundError, ValidationError
from app.schemas.models.qr_style import QrLogoDoc
from app.services.qr_logo_service import QrLogoService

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


def _png_bytes(width: int = 4, height: int = 4) -> bytes:
    import struct
    import zlib

    def _chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


@pytest.mark.asyncio
async def test_concurrent_cap_race_rejects_when_atomic_push_fails():
    import base64

    raw = _png_bytes(4, 4)
    data_uri = f"data:image/png;base64,{base64.b64encode(raw).decode()}"

    repo = AsyncMock()
    repo.find_by_id = AsyncMock(
        return_value=MagicMock(qr_logos=[], storage_prefix="pref")
    )
    repo.add_qr_logo = AsyncMock(return_value=False)
    r2 = MagicMock()
    r2.is_configured = True
    r2.put_object = AsyncMock(return_value="https://r2/new.png")
    svc = QrLogoService(repo, r2_storage=r2, key_secret="sec")

    with pytest.raises(ValidationError, match="up to 20 logos"):
        await svc.add(USER, data_uri, "new")
    repo.add_qr_logo.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_duplicate_race_returns_existing_logo():
    import base64
    import hashlib

    raw = _png_bytes(5, 5)
    digest = hashlib.sha256(raw).hexdigest()
    data_uri = f"data:image/png;base64,{base64.b64encode(raw).decode()}"
    existing = QrLogoDoc(id=digest, url="https://r2/dup.png", name="dup")

    repo = AsyncMock()
    repo.find_by_id = AsyncMock(
        side_effect=[
            MagicMock(qr_logos=[], storage_prefix="pref"),
            MagicMock(qr_logos=[], storage_prefix="pref"),
            MagicMock(qr_logos=[existing], storage_prefix="pref"),
        ]
    )
    repo.add_qr_logo = AsyncMock(return_value=False)
    r2 = MagicMock()
    r2.is_configured = True
    r2.put_object = AsyncMock(return_value="https://r2/dup.png")
    svc = QrLogoService(repo, r2_storage=r2, key_secret="sec")

    result = await svc.add(USER, data_uri, "dup")
    assert result == existing
