# SPDX-License-Identifier: Apache-2.0

"""Links from the product to the public XTM documentation.

The documentation is served at :data:`DOCS_BASE_URL`, never by the platform
itself: a link rendered in the UI must be absolute, or the browser resolves it
against the platform host, which has no ``/docs`` route (#1348).
:func:`docs_url` builds one from a page of the documentation and, when the
page has it, a heading anchor; :func:`absolute_docs_link` resolves a link stored
before #1348 as a path relative to the platform host (``/docs/<page>#<anchor>``).
"""

from __future__ import annotations

#: Where the public documentation of the latest release is served.
DOCS_BASE_URL = "https://filigran.io/docs/"
#: The prefix of a documentation link stored relative to the platform host before #1348.
_LEGACY_PREFIX = "/docs/"
#: The page that replaced the pages a legacy link named. The new page has no section per checker, so the link drops its anchor.
_LEGACY_PAGES: dict[str, str] = {
    "administration/health": "xtm-one/administer/platform-health",
    "administration/platform-health": "xtm-one/administer/platform-health",
}


def docs_url(page: str, anchor: str = "") -> str:
    """The public URL of ``page`` (a path of the documentation, without ``.md``), at ``anchor`` when given.

    A page is served as a directory: ``xtm-one/administer/platform-health`` is
    ``<base>xtm-one/administer/platform-health/``.
    """
    path = page.strip("/").removesuffix(".md")
    url = f"{DOCS_BASE_URL}{path}/" if path else DOCS_BASE_URL
    return f"{url}#{anchor}" if anchor else url


def absolute_docs_link(link: str) -> str:
    """``link`` as an absolute documentation URL; a link that is not a legacy relative one is kept."""
    if not link.startswith(_LEGACY_PREFIX):
        return link
    page, _, anchor = link.removeprefix(_LEGACY_PREFIX).partition("#")
    page = page.strip("/")
    if page in _LEGACY_PAGES:
        return docs_url(_LEGACY_PAGES[page])
    return docs_url(page, anchor)
