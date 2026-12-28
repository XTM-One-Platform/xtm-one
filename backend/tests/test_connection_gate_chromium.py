"""The connection gate under a real headless Chromium, a profile browser.

Loopback servers only, no network: the resolver is a double. Skipped where
Playwright's Chromium is not installed; ``REQUIRE_CHROMIUM=1`` (the ``Browser
tool (Chromium)`` CI job) turns the skip into a failure.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from app.core import connection_gate
from app.services.browser_profiles import browser
from app.services.browser_profiles.browser import TargetPolicy, profile_browser

pytestmark = pytest.mark.chromium

METADATA = "169.254.169.254"


async def test_a_page_of_a_real_browser_is_held_to_the_rule_at_each_connection(monkeypatch):
    """A page opens; once its name answers another address, a new connection from it is refused."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        requested.append((await reader.readline()).decode())
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    async def admitted(url: str, allow_private: bool = False) -> str:
        return url  # the checks made ahead of the connection, which saw the first answer

    real = browser.address_refusal
    requested: list[str] = []
    answer = ["127.0.0.1"]

    async def resolve(host: str, port: int) -> list:
        return [(None, None, None, "", (answer[0], port))]

    monkeypatch.setattr(browser, "validate_outbound_url_async", admitted)
    monkeypatch.setattr(
        browser,
        "address_refusal",
        lambda host, address, policy: None if address.is_loopback else real(host, address, policy),
    )
    monkeypatch.setattr(connection_gate, "_resolve_as_a_browser", resolve)
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with profile_browser(policy=TargetPolicy(), viewport=(800, 600), pixel_ratio=1) as opened:
            response = await opened.page.goto(f"http://app.example:{port}/")
            assert response is not None and response.status == 200
            fetch = "fetch('/again').then(r => r.status, () => 'refused')"
            assert await opened.page.evaluate(fetch) == 200
            answer[0] = METADATA
            assert await opened.page.evaluate("fetch('/after').then(r => r.status, () => 'refused')") == "refused"
        assert not [line for line in requested if "/after" in line]
    except Exception as exc:
        missing = "Executable doesn't exist" in str(exc) or "playwright install" in str(exc).lower()
        if missing and os.environ.get("REQUIRE_CHROMIUM") != "1":
            pytest.skip("Playwright's Chromium is not installed (python -m playwright install chromium)")
        raise
    finally:
        server.close()
