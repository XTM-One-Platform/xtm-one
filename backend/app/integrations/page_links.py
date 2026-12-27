# SPDX-License-Identifier: Apache-2.0

"""What a link opens, told by the provider that serves the page.

A decision card words the button of a source link from the object it opens (a pull
request, an issue, a ticket, a page, a document), and a work item tracks references by
repository and number. Each provider registers the reader of its own addresses when it
is imported, so the generic layer holds no host name and no URL shape.

Light on purpose (no model, no service import), like ``reference_state``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class PageLink:
    """The object a link opens."""

    #: ``pull_request``, ``issue``, ``ticket``, ``page`` or ``document``.
    kind: str
    #: What names it in its system (a number, a ticket key), ``""`` when the address names nothing.
    value: str
    #: The label stored with the link. A stored label is compared with it: never reworded.
    label: str


#: An ``http(s)`` address and its lower-cased host -> the object it opens, ``None`` for another system's page.
PageLinkReader = Callable[[str, str], PageLink | None]
#: ``(repo, kind, number)`` -> the address of a pull request or an issue; *kind* is ``pull_request`` or ``issue``.
ReferenceAddress = Callable[[str, str, int], str]

_READERS: dict[str, PageLinkReader] = {}
_ADDRESSES: dict[str, ReferenceAddress] = {}


def register_page_link_reader(provider: str, reader: PageLinkReader) -> None:
    """Register *provider*'s reader. Idempotent (last wins)."""
    _READERS[provider] = reader


def page_link_readers() -> dict[str, PageLinkReader]:
    """Every registered reader, by provider."""
    return dict(_READERS)


def register_reference_address(provider: str, address: ReferenceAddress) -> None:
    """Register how *provider* addresses a pull request or an issue. Idempotent (last wins)."""
    _ADDRESSES[provider] = address


def reference_addresses() -> dict[str, ReferenceAddress]:
    """Every registered address, by provider."""
    return dict(_ADDRESSES)
