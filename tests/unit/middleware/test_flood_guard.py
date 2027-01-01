"""A flooded link is rejected past its cap while other links keep working."""

from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app.middleware.flood_guard import FloodGuardMiddleware

LIMIT = 3


class _SlowApp:
    """Holds every request open until released."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = 0

    async def __call__(self, scope, receive, send):
        self.started += 1
        await self.release.wait()
        if scope["path"] == "/boom":
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": 302, "headers": []})
        await send({"type": "http.response.body", "body": b""})


@pytest.fixture
def slow_app():
    return _SlowApp()


@pytest.fixture
def client(slow_app):
    transport = ASGITransport(
        app=FloodGuardMiddleware(slow_app, limit=LIMIT), raise_app_exceptions=False
    )
    return AsyncClient(transport=transport, base_url="http://spoo.me")


async def _fill(client, slow_app, path, *, method="GET", count=LIMIT):
    before = slow_app.started
    tasks = [asyncio.create_task(client.request(method, path)) for _ in range(count)]
    while slow_app.started < before + count:
        await asyncio.sleep(0)
    return tasks


async def test_rejects_past_the_cap_without_reaching_the_app(client, slow_app):
    held = await _fill(client, slow_app, "/flooded")

    response = await client.get("/flooded")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert slow_app.started == LIMIT
    slow_app.release.set()
    assert {r.status_code for r in await asyncio.gather(*held)} == {302}


async def test_other_links_and_hosts_are_unaffected(client, slow_app):
    held = await _fill(client, slow_app, "/flooded")

    held += await _fill(client, slow_app, "/other", count=1)
    held += await _fill(client, slow_app, "http://go.example.com/flooded", count=1)

    slow_app.release.set()
    assert {r.status_code for r in await asyncio.gather(*held)} == {302}


@pytest.mark.parametrize("path", ["/flooded", "/boom"])
async def test_link_recovers_once_requests_finish(client, slow_app, path):
    held = await _fill(client, slow_app, path)
    assert (await client.get(path)).status_code == 503

    slow_app.release.set()
    await asyncio.gather(*held, return_exceptions=True)

    assert (await client.get(path)).status_code != 503


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/health"),
        ("GET", "/api/v1/urls"),
        ("POST", "/flooded"),
    ],
)
async def test_only_link_visits_are_capped(client, slow_app, method, path):
    held = await _fill(client, slow_app, path, method=method, count=LIMIT + 2)

    slow_app.release.set()
    assert {r.status_code for r in await asyncio.gather(*held)} == {302}
