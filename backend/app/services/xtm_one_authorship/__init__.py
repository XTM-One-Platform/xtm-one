# SPDX-License-Identifier: Apache-2.0

"""Loop guards of the module listeners (#4641, distribution S0 of #4639).

Before XTM One pushes findings and inventory to OpenCTI, OpenAEV and OpenCRQ, every
reader of those modules must skip what XTM One itself wrote there, or a pushed object
comes back as a signal, an asset or a finding and loops. :func:`is_xtm_one_authored`
is the one test every reader calls, before recording anything.

An object is authored by XTM One when any of these holds:

- an external reference whose source is :data:`XTM_ONE_SOURCE` (``xtm-one``);
- the source tag :data:`XTM_ONE_TAG` among its labels or tags;
- an origin field that names XTM One (:data:`XTM_ONE_ORIGINS`: ``xtm_one``, ``xtm-one``), unless the
  destination proved the object itself since (``Destination.proved_there``, #6867: an origin is set
  at creation and stays);
- its author is XTM One: the identity :data:`XTM_ONE_AUTHOR_NAME` (by name, or on OpenCTI by
  the standard id ``created_by_ref`` carries, #4648), or one of the *author_ids* the caller
  knows (the destination's run-as user, the XTM One connector id);
- an OpenCTI System carrying the description the outbound inventory sync writes
  (``organization_context_opencti_outbound.SYSTEM_DESCRIPTION``, #1982 S3).

Pure: no read, no I/O. Each destination states its own field names (its module of this
package); an object of another source is never skipped.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from app.services.xtm_one_authorship import openaev, opencrq, opencti
from app.services.xtm_one_authorship.destination import Destination, fold

#: The external reference source and the source tag XTM One writes on what it pushes.
XTM_ONE_SOURCE = "xtm-one"
XTM_ONE_TAG = "xtm-one"
#: The origin values a module stores for an object XTM One wrote (OpenAEV, OpenCRQ).
XTM_ONE_ORIGINS: frozenset[str] = frozenset({"xtm_one", "xtm-one", "xtm one"})
#: The author identity XTM One writes as (``createdBy`` in OpenCTI).
XTM_ONE_AUTHOR_NAME = "xtm one"
#: The destinations a guard reads, each stating its own field names (a new one is one line here).
_DESTINATIONS: dict[str, Destination] = {
    d.id: d for d in (opencti.DESTINATION, openaev.DESTINATION, opencrq.DESTINATION)
}
OPENCTI = opencti.DESTINATION.id
OPENAEV = openaev.DESTINATION.id
OPENCRQ = opencrq.DESTINATION.id


def _items(value: Any) -> Iterable[Any]:
    """A list, or a GraphQL connection (``{edges: [{node}]}``), as its items."""
    if isinstance(value, Mapping):
        edges = value.get("edges")
        if isinstance(edges, list):
            return [e.get("node") if isinstance(e, Mapping) else e for e in edges]
        return [value]
    return value if isinstance(value, list | tuple) else []


def _has_reference(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    for field in fields:
        for ref in _items(obj.get(field)):
            if isinstance(ref, Mapping) and fold(ref.get("source_name") or ref.get("sourceName")) == XTM_ONE_SOURCE:
                return True
    return False


def _has_tag(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    for field in fields:
        for tag in _items(obj.get(field)):
            value = tag.get("value") or tag.get("name") or tag.get("tag_name") if isinstance(tag, Mapping) else tag
            if fold(value) == XTM_ONE_TAG:
                return True
    return False


def _names_origin(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    return any(fold(obj.get(field)) in XTM_ONE_ORIGINS for field in fields)


def _names_external_id(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    prefix = f"{XTM_ONE_SOURCE}:"
    return any(fold(obj.get(field)).startswith(prefix) for field in fields)


def _authors(obj: Mapping[str, Any], known: Destination) -> set[str]:
    out = set(known.more_authors(obj))
    for field in known.author_ids:
        value = obj.get(field)
        if isinstance(value, Mapping):
            out |= {fold(value.get("id")), fold(value.get("standard_id"))}
        else:
            out.add(fold(value))
    out.discard("")
    return out


def _author_name(obj: Mapping[str, Any]) -> str:
    created_by = obj.get("createdBy")
    return fold(created_by.get("name")) if isinstance(created_by, Mapping) else ""


def is_xtm_one_authored(obj: Any, destination: str, *, author_ids: Collection[str] = ()) -> bool:
    """True when *obj*, as read from *destination*, was written by XTM One (#4641).

    *obj* is the module's object as the reader holds it: an OpenCTI STIX object or
    GraphQL node, an OpenAEV finding, asset or normalized ``_openaev_event``, an OpenCRQ
    asset or evidence row. *author_ids* are the ids of XTM One's identities in that
    destination (run-as user, connector), when the caller knows them. ``False`` for an
    unknown destination or a value that is not an object: never skips by default.
    """
    known = _DESTINATIONS.get(destination)
    if known is None or not isinstance(obj, Mapping):
        return False
    if _has_reference(obj, known.references):
        return True
    if _has_tag(obj, known.tags):
        return True
    if _names_origin(obj, known.origins) and not known.proved_there(obj):
        return True
    if _names_external_id(obj, known.external_ids):
        return True
    if _author_name(obj) == XTM_ONE_AUTHOR_NAME:
        return True
    authors = _authors(obj, known)
    return bool({fold(i) for i in author_ids} & authors) or known.also_ours(obj, authors)


def opencrq_sources_all_xtm_one(sources: Any) -> bool:
    """True when every evidence source of an OpenCRQ asset is XTM One (its own push), none else.

    The evidence health of an asset only XTM One reports is XTM One's own data coming back:
    no gap is raised on it. ``False`` for no source at all (a real ``no_source`` gap).
    """
    rows = [s for s in _items(sources) if isinstance(s, Mapping)]
    return bool(rows) and all(is_xtm_one_authored(s, OPENCRQ) for s in rows)
