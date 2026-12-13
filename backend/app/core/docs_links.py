# SPDX-License-Identifier: Apache-2.0

"""Links from the product to the public XTM documentation.

The documentation is served at :data:`DOCS_BASE_URL`, never by the platform
itself: a link rendered in the UI must be absolute, or the browser resolves it
against the platform host, which has no ``/docs`` route (#1348).
:func:`docs_url` builds one from a page of the documentation and, when the
page has it, a heading anchor. The links stored relative before #1348 were made
absolute by migration ``n5257legacy01`` (#5257).
"""

from __future__ import annotations

#: Where the public documentation of the latest release is served.
DOCS_BASE_URL = "https://filigran.io/docs/"


def docs_url(page: str, anchor: str = "") -> str:
    """The public URL of ``page`` (a path of the documentation, without ``.md``), at ``anchor`` when given.

    A page is served as a directory: ``xtm-one/administer/platform-health`` is
    ``<base>xtm-one/administer/platform-health/``.
    """
    path = page.strip("/").removesuffix(".md")
    url = f"{DOCS_BASE_URL}{path}/" if path else DOCS_BASE_URL
    return f"{url}#{anchor}" if anchor else url
