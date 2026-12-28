# SPDX-License-Identifier: Apache-2.0

"""The download of a file anyone may read at the address a platform served.

A signed CDN link or a public endpoint: never sent an account's token, over
HTTPS only, every hop under the outbound URL policy.
"""

from __future__ import annotations

from urllib.parse import urlparse, urlsplit

import httpx

from app.core.egress import egress_client
from app.integrations.file_delivery import FetchedFile, FetchError, fetch_file
from app.integrations.http import PLATFORM_USER_AGENT

#: Largest file a download keeps, the cap of the other integration downloads;
#: past it the answer keeps the link.
MAX_MEDIA_DOWNLOAD_BYTES = 100 * 1024 * 1024

_MAX_REDIRECTS = 5
_DOWNLOAD_TIMEOUT_SECONDS = 120


def is_https(url: str) -> bool:
    try:
        return urlparse(url).scheme == "https" and bool(urlparse(url).hostname)
    except ValueError:
        return False


def https_origin(url: str) -> str:
    """``https://host[:port]`` of an HTTPS URL, ``""`` for anything else.

    The host is lowercased and the default port dropped, so two spellings of
    one origin compare equal; a URL carrying credentials, a bad port or any
    scheme but HTTPS has no origin, so it never compares equal to one.
    """
    try:
        parsed = urlsplit((url or "").strip())
        port = parsed.port
    except ValueError:
        return ""
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not host or parsed.username is not None or parsed.password is not None:
        return ""
    if port == 0:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port not in (None, 443) else "")


async def check_public_url(url: str) -> str:
    """*url* checked against the outbound URL policy (``validate_outbound_url_async``).

    Raises ``ValueError`` for a URL that names a private, loopback, link-local
    or otherwise non-public address.
    """
    from app.services.web_fetch import validate_outbound_url_async

    return await validate_outbound_url_async(url)


class _RefusedHopError(Exception):
    """A request of a download the outbound URL policy refuses."""


async def fetch_public_media(
    url: str,
    *,
    source: str,
    max_bytes: int = MAX_MEDIA_DOWNLOAD_BYTES,
    what: str = "media",
    trusted_origin: str = "",
) -> FetchedFile | FetchError:
    """The file at a URL a platform served, or the answer to give instead.

    The URL is a signed CDN link or a public endpoint: it is fetched without
    the account's token, over HTTPS only, every request - redirects included -
    checked against the outbound URL policy first (:func:`check_public_url`),
    and streamed by ``fetch_file`` up to *max_bytes*. Every refusal keeps the
    link, and the ``FetchError`` keeps what caused it (over the cap, status).

    *trusted_origin* is the origin of a host the administrator configured (a
    self-hosted Bluesky PDS, which may sit on a private network): a request to
    exactly that origin (:func:`https_origin`) is not checked against the URL
    policy while every request before it went there too; its connection is
    still refused on a loopback, link-local or metadata address. A chain that
    starts elsewhere, or once left it, is checked at every hop - a foreign
    host redirecting to the trusted origin included.
    """
    url = (url or "").strip()
    if not is_https(url):
        return FetchError(f"Error: {source} gave no HTTPS link for this {what}.")

    trusted = https_origin(trusted_origin)
    on_trusted_origin = bool(trusted)

    async def check_hop(request: httpx.Request) -> None:
        nonlocal on_trusted_origin
        hop = str(request.url)
        if not is_https(hop):
            raise _RefusedHopError(f"{hop} is not HTTPS")
        on_trusted_origin = on_trusted_origin and https_origin(hop) == trusted
        if on_trusted_origin:
            return
        try:
            await check_public_url(hop)
        except ValueError as exc:
            raise _RefusedHopError(str(exc)) from None

    from app.services.web_fetch import guarded_client_options

    try:
        # Each connection goes to an address checked when it opens (DNS
        # rebinding): public only, the trusted origin under the
        # operator-network policy (private ranges admitted, loopback,
        # link-local and metadata refused).
        async with egress_client(
            timeout=_DOWNLOAD_TIMEOUT_SECONDS,
            follow_redirects=True,
            max_redirects=_MAX_REDIRECTS,
            headers={"User-Agent": PLATFORM_USER_AGENT},
            **guarded_client_options(
                allow_private=False,
                private_origins=(trusted,) if trusted else (),
                event_hooks={"request": [check_hop]},
            ),
        ) as client:
            fetched = await fetch_file(
                client, "GET", url, provider=source, action=f"download the {what}", max_bytes=max_bytes
            )
    except _RefusedHopError as exc:
        return FetchError(f"Error: the {source} {what} link was refused ({exc}).")
    if isinstance(fetched, FetchError):
        return FetchError(
            f"{fetched} Download URL: {url}",
            status=fetched.status,
            too_large=fetched.too_large,
            size=fetched.size,
        )
    return fetched
