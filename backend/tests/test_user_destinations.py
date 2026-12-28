"""Where a URL a person or an agent gave may lead (``app.core.user_destinations``).

Real loopback servers, no network: only the resolver is a double. The website
crawl of a knowledge base and the skills fetched from a URL are driven through
the same client.
"""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.api.v1 import security_audit
from app.core import user_destinations
from app.core.config import Settings, settings
from app.core.pinned_transport import is_policy_refusal
from app.core.user_destinations import REFUSED_DETAIL, address_refusal, guarded_client
from app.services import autonomous, kb_sync, skill_source

METADATA = "169.254.169.254"
PUBLIC = "93.184.216.34"
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def public_only(monkeypatch):
    monkeypatch.setattr(settings, "user_urls_public_only", True)


class _Site:
    """A loopback HTTP server: the request lines it got, and what each path answers."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.redirects: dict[str, str] = {}
        self.port = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = (await reader.readline()).decode()
        self.requests.append(line.strip())
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        target = self.redirects.get(line.split(" ")[1])
        head = f"302 Found\r\nLocation: {target}" if target else "200 OK\r\nContent-Type: text/html"
        body = b"<p>internal handbook</p>"
        writer.write(f"HTTP/1.1 {head}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()


@pytest.fixture
async def site() -> AsyncIterator[_Site]:
    served = _Site()
    server = await asyncio.start_server(served.serve, "127.0.0.1", 0)
    served.port = server.sockets[0].getsockname()[1]
    try:
        yield served
    finally:
        server.close()


def _names(monkeypatch, **hosts: str) -> list[str]:
    """Stand in for DNS: ``name_with_dashes="address"``; anything else does not resolve."""
    table = {name.replace("_", "."): address for name, address in hosts.items()}
    lookups: list[str] = []

    async def resolve(host: str, port: int) -> list:
        lookups.append(host)
        if host not in table:
            raise OSError("no such name")
        return [(None, None, None, "", (table[host], port))]

    monkeypatch.setattr(user_destinations, "_resolve", resolve)
    return lookups


# --- the rule -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "by_default", "public_only"),
    [
        (PUBLIC, True, True),
        ("10.0.0.5", True, False),
        ("192.168.1.9", True, False),
        ("100.64.0.7", True, False),
        ("127.0.0.1", True, False),
        ("::1", True, False),
        ("169.254.10.10", True, False),
        (METADATA, False, False),
        ("169.254.170.2", False, False),
        ("100.100.100.200", False, False),
        ("fd00:ec2::254", False, False),
        ("::ffff:169.254.169.254", False, False),
    ],
)
def test_an_internal_address_is_admitted_unless_the_option_says_otherwise(
    monkeypatch, address, by_default, public_only
):
    ip = ipaddress.ip_address(address)
    assert (address_refusal(ip) is None) is by_default
    monkeypatch.setattr(settings, "user_urls_public_only", True)
    assert (address_refusal(ip) is None) is public_only


def test_the_option_is_off_unless_the_environment_turns_it_on(monkeypatch):
    monkeypatch.delenv("USER_URLS_PUBLIC_ONLY", raising=False)
    assert Settings().user_urls_public_only is False
    monkeypatch.setenv("USER_URLS_PUBLIC_ONLY", "true")
    assert Settings().user_urls_public_only is True


# --- the client ---------------------------------------------------------------


async def test_an_internal_site_answers_by_default(monkeypatch, site):
    _names(monkeypatch, wiki_corp="127.0.0.1")
    async with guarded_client() as client:
        assert (await client.get(f"http://wiki.corp:{site.port}/")).status_code == 200
    assert site.requests == ["GET / HTTP/1.1"]


async def test_an_internal_site_is_refused_with_the_option(monkeypatch, site, public_only):
    _names(monkeypatch, wiki_corp="127.0.0.1")
    async with guarded_client() as client:
        with pytest.raises(httpx.ConnectError, match=REFUSED_DETAIL) as refused:
            await client.get(f"http://wiki.corp:{site.port}/")
    assert is_policy_refusal(refused.value)
    assert site.requests == []


async def test_a_redirect_is_followed_to_an_internal_site_and_not_to_a_metadata_address(monkeypatch, site):
    _names(monkeypatch, www_example="127.0.0.1", wiki_corp="127.0.0.1", moved_example=METADATA)
    site.redirects = {
        "/inside": f"http://wiki.corp:{site.port}/page",
        "/named": "http://moved.example/",
        "/spelled": f"http://{METADATA}/",
    }
    async with guarded_client(follow_redirects=True) as client:
        base = f"http://www.example:{site.port}"
        assert (await client.get(f"{base}/inside")).status_code == 200
        for path in ("/named", "/spelled"):
            with pytest.raises(httpx.ConnectError, match=REFUSED_DETAIL):
                await client.get(f"{base}{path}")


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "ALL_PROXY"])
async def test_the_outbound_proxy_still_carries_the_requests(monkeypatch, site, variable):
    """An internal name, and one only the proxy can resolve; not a metadata address."""
    _names(monkeypatch, wiki_corp="10.0.0.5", moved_example=METADATA)
    monkeypatch.setenv(variable, f"http://127.0.0.1:{site.port}")
    async with guarded_client() as client:
        assert (await client.get("http://wiki.corp/")).status_code == 200
        assert (await client.get("http://proxy-only.example/")).status_code == 200
        for url in ("http://moved.example/", f"http://{METADATA}/", "http://2852039166/"):
            with pytest.raises(httpx.ConnectError, match=REFUSED_DETAIL) as refused:
                await client.get(url)
            assert is_policy_refusal(refused.value)
    assert site.requests == ["GET http://wiki.corp/ HTTP/1.1", "GET http://proxy-only.example/ HTTP/1.1"]


async def test_a_host_no_proxy_exempts_is_connected_to_directly(monkeypatch, site):
    _names(monkeypatch, wiki_corp="127.0.0.1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "wiki.corp")
    async with guarded_client() as client:
        assert (await client.get(f"http://wiki.corp:{site.port}/")).status_code == 200


async def test_a_host_with_its_own_proxy_keeps_it(monkeypatch, site):
    _names(monkeypatch)
    monkeypatch.setattr(settings, "outbound_host_proxies", {"wiki.corp": f"http://127.0.0.1:{site.port}"})
    async with guarded_client() as client:
        assert (await client.get("http://wiki.corp/")).status_code == 200
    assert site.requests == ["GET http://wiki.corp/ HTTP/1.1"]


# --- the website sources of a knowledge base ----------------------------------


async def test_a_page_the_platform_does_not_connect_to_is_a_permanent_failure(monkeypatch, site):
    """Asked once, never retried, and never counted as an outage."""
    lookups = _names(monkeypatch, wiki_corp="127.0.0.1", moved_example=METADATA)
    async with guarded_client() as client:
        response, permanent, transient = await kb_sync._fetch_with_retry(client, f"http://wiki.corp:{site.port}/")
        assert (response is not None, permanent, transient) == (True, False, False)
        assert await kb_sync._fetch_with_retry(client, "http://moved.example/") == (None, True, False)
    assert lookups == ["wiki.corp", "moved.example"]


async def test_a_source_that_leads_to_a_metadata_address_fails_and_says_why(monkeypatch, site):
    async def _no_wait(_seconds: float) -> None:
        return None

    _names(monkeypatch, www_example="127.0.0.1")
    monkeypatch.setattr(kb_sync.asyncio, "sleep", _no_wait)
    site.redirects = {"/": f"http://{METADATA}/latest/"}
    kb = SimpleNamespace(id="kb", name="Handbook")
    with pytest.raises(ValueError, match="an address the platform does not connect to"):
        await kb_sync.sync_website(None, kb, f"http://www.example:{site.port}/")
    assert site.requests == ["GET / HTTP/1.1"]


# --- the skills fetched from a URL ----------------------------------------------


async def _first_url_admitted(url: str) -> str:
    """The check of the first URL, which refuses the loopback these servers listen on."""
    return url


async def test_a_skill_url_is_followed_to_an_internal_host_and_not_to_a_metadata_address(monkeypatch, site):
    _names(monkeypatch, www_example="127.0.0.1", git_corp="127.0.0.1")
    monkeypatch.setattr(skill_source, "_validate_skill_url", _first_url_admitted)
    site.redirects = {"/SKILL.md": f"http://git.corp:{site.port}/raw/SKILL.md", "/moved": f"http://{METADATA}/"}
    base = f"http://www.example:{site.port}"
    content, _meta = await skill_source.fetch_skill_content(f"{base}/SKILL.md")
    assert "internal handbook" in content
    with pytest.raises(HTTPException) as refused:
        await skill_source.fetch_skill_content(f"{base}/moved")
    assert (refused.value.status_code, refused.value.detail) == (400, REFUSED_DETAIL)


async def test_the_option_keeps_a_skill_url_to_public_addresses(monkeypatch, site, public_only):
    _names(monkeypatch, git_corp="127.0.0.1")
    monkeypatch.setattr(skill_source, "_validate_skill_url", _first_url_admitted)
    with pytest.raises(HTTPException, match=REFUSED_DETAIL):
        await skill_source.fetch_skill_content(f"http://git.corp:{site.port}/SKILL.md")
    assert site.requests == []


async def test_the_daily_refresh_reads_an_internal_skill_and_not_a_metadata_address(monkeypatch, site):
    """A refused skill keeps its content, and is not counted towards the quarantine of a broken URL."""

    def skill(path: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=path,
            url=f"http://git.corp:{site.port}{path}",
            name=path,
            content="last content",
            fetched_at=None,
            enabled=True,
            description=None,
            compatibility=None,
            refresh_failure_count=0,
            auth_failure_count=0,
        )

    async def nothing(*_args, **_kwargs) -> None:
        return None

    inside, moved = skill("/SKILL.md"), skill("/moved")
    rows = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [inside, moved]))

    async def execute(_statement) -> SimpleNamespace:
        return rows

    _names(monkeypatch, git_corp="127.0.0.1")
    site.redirects = {"/moved": f"http://{METADATA}/"}
    monkeypatch.setattr("app.core.database.release_db_connection_before_loop", nothing)
    monkeypatch.setattr("app.services.skill_versioning.version_skill_if_changed", nothing)
    assert await autonomous._refresh_stale_skills(SimpleNamespace(execute=execute, commit=nothing)) == 1
    assert "internal handbook" in inside.content
    assert (moved.content, moved.refresh_failure_count) == ("last content", 0)


# --- the Security Audit -------------------------------------------------------


async def test_the_audit_warns_while_the_option_is_off(monkeypatch):
    findings: list[security_audit.AuditFinding] = []
    await security_audit._check_user_urls(findings)
    monkeypatch.setattr(settings, "user_urls_public_only", True)
    await security_audit._check_user_urls(findings)
    assert [f.severity for f in findings] == ["warning", "pass"]
    assert "USER_URLS_PUBLIC_ONLY=true" in (findings[0].recommendation or "")
