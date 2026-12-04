"""Click export encoders: CSV and JSON, streamed row by row."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncIterable, AsyncIterator
from typing import Any

from app.schemas.dto.responses.clicks import ClickRow

COLUMNS = (
    "clicked_at",
    "click_id",
    "domain",
    "short_code",
    "url_id",
    "destination",
    "country",
    "city",
    "browser",
    "os",
    "device",
    "referrer",
    "bot_name",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "variant_index",
    "trigger",
    "redirect_ms",
)

_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_STARTS):
        return "'" + value
    return value


def _values(row: ClickRow) -> dict[str, Any]:
    data = row.model_dump(mode="json")
    return {c: data[c] for c in COLUMNS}


async def csv_stream(rows: AsyncIterable[ClickRow]) -> AsyncIterator[str]:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    yield _drain(buf)
    async for row in rows:
        writer.writerow([_cell(v) for v in _values(row).values()])
        yield _drain(buf)


async def json_stream(rows: AsyncIterable[ClickRow]) -> AsyncIterator[str]:
    yield "["
    first = True
    async for row in rows:
        prefix = "" if first else ","
        first = False
        yield prefix + json.dumps(_values(row), ensure_ascii=False)
    yield "]"


def _drain(buf: io.StringIO) -> str:
    out = buf.getvalue()
    buf.seek(0)
    buf.truncate()
    return out
