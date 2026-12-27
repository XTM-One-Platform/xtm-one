# SPDX-License-Identifier: Apache-2.0

"""Loop guards of the module listeners (#4641, distribution S0 of #4639).

Before XTM One pushes findings and inventory to OpenCTI, OpenAEV and OpenCRQ, every
reader of those modules must skip what XTM One itself wrote there, or a pushed object
comes back as a signal, an asset or a finding and loops. :func:`is_xtm_one_authored`
is the one test every reader calls, before recording anything.

An object is authored by XTM One when any of these holds:

- an external reference whose source is :data:`XTM_ONE_SOURCE` (``xtm-one``);
- the source tag :data:`XTM_ONE_TAG` among its labels or tags;
- an origin field that names XTM One (:data:`XTM_ONE_ORIGINS`: ``xtm_one``, ``xtm-one``), unless the object is an
  OpenAEV finding a simulation proved since (observation ``ACTIVE``, #6867: the origin is set at creation and stays);
- its author is XTM One: the identity :data:`XTM_ONE_AUTHOR_NAME` (by name, or on OpenCTI by
  the standard id ``created_by_ref`` carries, #4648), or one of the *author_ids* the caller
  knows (the destination's run-as user, the XTM One connector id);
- an OpenCTI System carrying the description the outbound inventory sync writes
  (``organization_context_opencti_outbound.SYSTEM_DESCRIPTION``, #1982 S3).

Pure: no read, no I/O. Each destination reads its own field names; an object of
another source is never skipped.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

#: The external reference source and the source tag XTM One writes on what it pushes.
XTM_ONE_SOURCE = "xtm-one"
XTM_ONE_TAG = "xtm-one"
#: The origin values a module stores for an object XTM One wrote (OpenAEV, OpenCRQ).
XTM_ONE_ORIGINS: frozenset[str] = frozenset({"xtm_one", "xtm-one", "xtm one"})
#: The author identity XTM One writes as (``createdBy`` in OpenCTI).
XTM_ONE_AUTHOR_NAME = "xtm one"
#: The destinations a guard reads.
OPENCTI = "opencti"
OPENAEV = "openaev"
OPENCRQ = "opencrq"
DESTINATIONS: frozenset[str] = frozenset({OPENCTI, OPENAEV, OPENCRQ})
#: The OpenCTI extension of a stream event (``ctem_signal_listeners.OPENCTI_EXTENSION``).
_OPENCTI_EXTENSION = "extension-definition--ea279b3e-5c71-4632-ac08-831c66a786ba"

#: Per destination: the fields that hold external references, tags, origins and authors.
_REFERENCE_FIELDS: dict[str, tuple[str, ...]] = {
    OPENCTI: ("external_references", "externalReferences"),
    OPENAEV: ("external_references",),
    OPENCRQ: ("external_references", "externalReferences"),
}
_TAG_FIELDS: dict[str, tuple[str, ...]] = {
    OPENCTI: ("labels", "objectLabel", "x_opencti_labels"),
    OPENAEV: ("finding_tags", "asset_tags", "tags", "tag_names"),
    OPENCRQ: ("tags", "labels"),
}
_ORIGIN_FIELDS: dict[str, tuple[str, ...]] = {
    OPENCTI: ("x_xtm_origin", "origin"),
    OPENAEV: ("origin", "asset_last_seen_source", "finding_origin", "x_xtm_origin"),
    OPENCRQ: ("origin", "source", "sourceOrigin", "x_xtm_origin"),
}
_EXTERNAL_ID_FIELDS: dict[str, tuple[str, ...]] = {
    OPENCTI: (),
    OPENAEV: ("asset_external_reference", "finding_external_reference"),
    OPENCRQ: ("externalRef", "external_ref"),
}
_AUTHOR_ID_FIELDS: dict[str, tuple[str, ...]] = {
    OPENCTI: ("created_by_ref", "creator_id", "connector_id"),
    OPENAEV: ("created_by", "user_id", "connector_id", "collector_id"),
    OPENCRQ: ("createdBy", "created_by", "connectorId", "connector_id"),
}


def _fold(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold() if isinstance(value, str | int) else ""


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
            if isinstance(ref, Mapping) and _fold(ref.get("source_name") or ref.get("sourceName")) == XTM_ONE_SOURCE:
                return True
    return False


def _has_tag(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    for field in fields:
        for tag in _items(obj.get(field)):
            value = tag.get("value") or tag.get("name") or tag.get("tag_name") if isinstance(tag, Mapping) else tag
            if _fold(value) == XTM_ONE_TAG:
                return True
    return False


def _names_origin(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    return any(_fold(obj.get(field)) in XTM_ONE_ORIGINS for field in fields)


def _proved_there(obj: Mapping[str, Any], destination: str) -> bool:
    """#6867: an OpenAEV finding a simulation observed: OpenAEV's own, whoever created it."""
    return destination == OPENAEV and _fold(obj.get("finding_observation")) == "active"


def _names_external_id(obj: Mapping[str, Any], fields: tuple[str, ...]) -> bool:
    prefix = f"{XTM_ONE_SOURCE}:"
    return any(_fold(obj.get(field)).startswith(prefix) for field in fields)


def _authors(obj: Mapping[str, Any], fields: tuple[str, ...]) -> set[str]:
    out: set[str] = set()
    for field in fields:
        value = obj.get(field)
        if isinstance(value, Mapping):
            out |= {_fold(value.get("id")), _fold(value.get("standard_id"))}
        else:
            out.add(_fold(value))
    ext = (obj.get("extensions") or {}).get(_OPENCTI_EXTENSION) if isinstance(obj.get("extensions"), Mapping) else None
    if isinstance(ext, Mapping):
        out |= {_fold(i) for i in ext.get("creator_ids") or () if isinstance(i, str)}
        out.add(_fold(ext.get("created_by_ref_id")))
    out.discard("")
    return out


def _author_name(obj: Mapping[str, Any]) -> str:
    created_by = obj.get("createdBy")
    return _fold(created_by.get("name")) if isinstance(created_by, Mapping) else ""


def _opencti_author_ref(obj: Mapping[str, Any]) -> bool:
    """An OpenCTI object whose author is the ``XTM One`` identity the outbound sync writes as (#4648).

    Its standard id is derived from its name, so a stream event's ``created_by_ref`` names it
    without the caller knowing any id: a Vulnerability XTM One pushes is skipped on its ``create``.
    """
    from app.services.inventory.outbound_opencti import author_stix_id

    return _fold(author_stix_id()) in _authors(obj, _AUTHOR_ID_FIELDS[OPENCTI])


def _outbound_system(obj: Mapping[str, Any]) -> bool:
    """An OpenCTI System the outbound inventory sync wrote (its description, #1982 S3)."""
    from app.services.inventory.outbound_opencti import SYSTEM_DESCRIPTION

    return _fold(obj.get("description")) == _fold(SYSTEM_DESCRIPTION)


def is_xtm_one_authored(obj: Any, destination: str, *, author_ids: Collection[str] = ()) -> bool:
    """True when *obj*, as read from *destination*, was written by XTM One (#4641).

    *obj* is the module's object as the reader holds it: an OpenCTI STIX object or
    GraphQL node, an OpenAEV finding, asset or normalized ``_openaev_event``, an OpenCRQ
    asset or evidence row. *author_ids* are the ids of XTM One's identities in that
    destination (run-as user, connector), when the caller knows them. ``False`` for an
    unknown destination or a value that is not an object: never skips by default.
    """
    if destination not in DESTINATIONS or not isinstance(obj, Mapping):
        return False
    if _has_reference(obj, _REFERENCE_FIELDS[destination]):
        return True
    if _has_tag(obj, _TAG_FIELDS[destination]):
        return True
    if _names_origin(obj, _ORIGIN_FIELDS[destination]) and not _proved_there(obj, destination):
        return True
    if _names_external_id(obj, _EXTERNAL_ID_FIELDS[destination]):
        return True
    if _author_name(obj) == XTM_ONE_AUTHOR_NAME:
        return True
    known = {_fold(i) for i in author_ids} - {""}
    if known and known & _authors(obj, _AUTHOR_ID_FIELDS[destination]):
        return True
    return destination == OPENCTI and (_opencti_author_ref(obj) or _outbound_system(obj))


def opencrq_sources_all_xtm_one(sources: Any) -> bool:
    """True when every evidence source of an OpenCRQ asset is XTM One (its own push), none else.

    The evidence health of an asset only XTM One reports is XTM One's own data coming back:
    no gap is raised on it. ``False`` for no source at all (a real ``no_source`` gap).
    """
    rows = [s for s in _items(sources) if isinstance(s, Mapping)]
    return bool(rows) and all(is_xtm_one_authored(s, OPENCRQ) for s in rows)
