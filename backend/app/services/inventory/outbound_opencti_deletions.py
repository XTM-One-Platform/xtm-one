# SPDX-License-Identifier: Apache-2.0

"""What a deletion sent to OpenCTI became, and whose object it removes (#7292).

``stixBundlePush`` answers before anything is ingested: a bundle OpenCTI accepted may never be applied. So a
deletion leaves ``outbound_ids`` only when a later read no longer finds the object:

- :data:`DELETION_PREFIX` marks a key whose deletion was sent, with the number of times it was. The mark holds the
  object's id, so it goes with the key once the object is gone (:func:`forget_gone`: confirmed). A deletion sent
  :data:`DELETION_ATTEMPTS` times whose object is still there is refused, and the run says so;
- :data:`SHARED_PREFIX` marks an object OpenCTI already held, written by someone else, when this sync first pushed it.
  The mark outlives its key, as long as the object does: once merged, nothing else says who came first.

OpenCTI merges two writers of one relationship or System (one standard id), and the merged object keeps the traces of
both: each writer's user joins ``creators`` and each external reference stays, while the author is only set when there
was none (or by a higher confidence). :func:`ours_alone` reads those traces: an object with one of someone else is
released, never deleted.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from app.services.xtm_one_authorship import XTM_ONE_AUTHOR_NAME, XTM_ONE_SOURCE
from app.services.xtm_one_authorship.destination import fold

logger = logging.getLogger(__name__)

#: ``deletion:<times sent>|<key>`` in ``outbound_ids``: the deletion of *key* was sent and not confirmed yet.
DELETION_PREFIX = "deletion:"
#: ``shared:<key>`` in ``outbound_ids``: someone else wrote the object of *key* before this sync did.
SHARED_PREFIX = "shared:"
#: A deletion sent this many times whose object is still in OpenCTI is reported as refused.
DELETION_ATTEMPTS = 3
#: How the description of every System XTM One describes starts.
OUR_DESCRIPTION = "pushed by xtm one"
#: Ids per read of the owners.
OWNERS_PAGE = 500


def ids_filter(ids: list[str]) -> dict[str, Any]:
    """The filter of the objects of *ids*: ``ids`` matches an internal id, a standard id or an alias STIX id."""
    return {
        "mode": "and",
        "filters": [{"key": ["ids"], "values": ids, "operator": "eq", "mode": "or"}],
        "filterGroups": [],
    }


# --------------------------------------------------------------------------- the marks kept in outbound_ids


def deletion_attempts(ids: Mapping[str, str]) -> dict[str, int]:
    """``{key: times its deletion was sent}`` of the deletions of *ids* not confirmed yet (pure)."""
    out: dict[str, int] = {}
    for mark in ids:
        if mark.startswith(DELETION_PREFIX):
            times, _, key = mark.removeprefix(DELETION_PREFIX).partition("|")
            out[key] = int(times) if times.isdigit() else 1
    return out


def mark_sent(ids: dict[str, str], keys: Iterable[str], attempts: dict[str, int]) -> int:
    """Count one more deletion sent for each of *keys* still held; how many were marked."""
    marked = 0
    for key in keys:
        if key not in ids:
            continue
        times = attempts.get(key, 0)
        ids.pop(f"{DELETION_PREFIX}{times}|{key}", None)
        ids[f"{DELETION_PREFIX}{times + 1}|{key}"] = ids[key]
        attempts[key] = times + 1
        marked += 1
    return marked


def clear_sent(ids: dict[str, str], key: str, attempts: dict[str, int]) -> None:
    """The object of *key* is wanted again and was sent again: its deletion is no longer awaited."""
    if key in attempts:
        ids.pop(f"{DELETION_PREFIX}{attempts.pop(key)}|{key}", None)


def forget_gone(ids: dict[str, str], current: Collection[str]) -> int:
    """Drop from *ids* what OpenCTI no longer holds; how many of them this sync had asked it to delete."""
    confirmed = sum(1 for key in deletion_attempts(ids) if key in ids and ids[key] not in current)
    for key in [k for k, v in ids.items() if v not in current]:
        ids.pop(key)
    for mark in [m for m in ids if m.startswith(DELETION_PREFIX) and m.partition("|")[2] not in ids]:
        ids.pop(mark)
    return confirmed


def is_shared(key: str, ids: Mapping[str, str], current: Mapping[str, Mapping[str, Any]]) -> bool:
    """Whether the object of *key* is someone else's too, as its mark or its last read owners say (pure)."""
    return f"{SHARED_PREFIX}{key}" in ids or bool((current.get(ids.get(key, "")) or {}).get("shared"))


# --------------------------------------------------------------------------- whose object it is

#: What tells who wrote an object: its creators, its author and the sources of its external references.
_TRACES = (
    "creators { id } createdBy { standard_id name } externalReferences(first: 50) { edges { node { source_name } } }"
)
_OWNERS = (
    "query XtmOutboundOwners($filters: FilterGroup) {\n"
    "  me { id }\n"
    "  systems(first: 500, filters: $filters) { edges { node { id standard_id name description " + _TRACES + " } } }\n"
    "  stixCoreRelationships(first: 500, filters: $filters) { edges { node {\n"
    "    id standard_id relationship_type is_inferred fromId toId " + _TRACES + "\n"
    "    from { ... on BasicObject { standard_id } } to { ... on BasicObject { standard_id } }\n"
    "  } } }\n"
    "  notes(first: 500, filters: $filters) { edges { node { id standard_id x_opencti_stix_ids " + _TRACES + " } } }\n"
    "}\n"
)


def _sources(node: Mapping[str, Any]) -> list[str]:
    edges = (node.get("externalReferences") or {}).get("edges") or []
    return [fold((edge.get("node") or {}).get("source_name")) for edge in edges]


def marked_ours(node: Mapping[str, Any]) -> bool:
    """Whether *node* carries what XTM One writes on it (pure).

    Its author on a relationship or a Note (with its external reference on a ``has``), its description on a System.
    """
    if fold((node.get("createdBy") or {}).get("name")) == XTM_ONE_AUTHOR_NAME:
        return node.get("relationship_type") != "has" or XTM_ONE_SOURCE in _sources(node)
    return fold(node.get("description")).startswith(OUR_DESCRIPTION) and not node.get("relationship_type")


def ours_alone(node: Mapping[str, Any], me: str = "") -> bool:
    """Whether XTM One alone wrote *node*: no trace of another writer, and one of its own (pure).

    *me* is the user this sync writes as. Another creator, another author, an external reference of another source
    or a relationship OpenCTI inferred is someone else's trace. A sole creator who is not *me* is one too, even under
    XTM One's mark: OpenCTI leaves a user of a ``no_creators`` group out of ``creators``, so the mark may have been
    merged onto someone else's object (an integration whose user changed since reads the same way, and is kept).
    XTM One's own is its mark (:func:`marked_ours`) or, for what it writes unmarked, *me* as the only creator.
    """
    creators = {str(c.get("id") or "") for c in node.get("creators") or [] if isinstance(c, Mapping)}
    author = fold((node.get("createdBy") or {}).get("name"))
    if node.get("is_inferred") or creators - {me} or author not in ("", XTM_ONE_AUTHOR_NAME):
        return False
    if any(source != XTM_ONE_SOURCE for source in _sources(node)):
        return False
    return marked_ours(node) or bool(me and creators == {me})


async def read_owners(gql: Any, ids: Iterable[str]) -> tuple[dict[str, dict[str, Any]], str | None]:
    """The objects of *ids* OpenCTI holds, by each of their ids, with their ends and ``shared`` (not ours alone)."""
    wanted = sorted(set(ids))
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(wanted), OWNERS_PAGE):
        data, err = await gql(_OWNERS, {"filters": ids_filter(wanted[start : start + OWNERS_PAGE])})
        if err:
            return found, err
        me = str((data.get("me") or {}).get("id") or "")
        for root in ("systems", "stixCoreRelationships", "notes"):
            for edge in (data.get(root) or {}).get("edges") or []:
                node = dict(edge.get("node") or {})
                node["shared"] = not ours_alone(node, me)
                for known in (node.get("id"), node.get("standard_id"), *(node.get("x_opencti_stix_ids") or [])):
                    if known:
                        found.setdefault(str(known), node)
    return found, None


def annotate(current: dict[str, dict[str, Any]], owners: Mapping[str, dict[str, Any]], asked: Collection[str]) -> None:
    """Add the *owners* read for the ids *asked* to *current*; one no longer answered is left to the next run."""
    for object_id in asked:
        node = owners.get(object_id)
        if node is None:
            current.pop(object_id, None)
        else:
            current[object_id] = {**current.get(object_id, {}), **node}


def ends(node: Mapping[str, Any]) -> tuple[str, str]:
    """``(source, target)`` of a relationship as OpenCTI holds it: the standard ids, else the internal ones (pure)."""
    source, target = node.get("from") or {}, node.get("to") or {}
    return (
        str(source.get("standard_id") or node.get("fromId") or ""),
        str(target.get("standard_id") or node.get("toId") or ""),
    )


# --------------------------------------------------------------------------- the uses nobody can attribute

_USES_COUNT = (
    "query XtmOutboundUses($filters: FilterGroup) {\n"
    '  stixCoreRelationships(first: 1, relationship_type: "uses", filters: $filters) {\n'
    "    pageInfo { globalCount }\n"
    "  }\n"
    "}\n"
)


async def untracked_uses(gql: Any, systems: Iterable[str], tracked: int) -> int | None:
    """How many ``uses`` of *systems* (internal ids) OpenCTI holds beyond the *tracked* ones; ``None``: not read.

    A ``uses`` an earlier version forgot carries no mark of XTM One, so nothing tells it from the one of a connector:
    it is left in OpenCTI and counted.
    """
    wanted = sorted(set(systems))
    total = 0
    for start in range(0, len(wanted), OWNERS_PAGE):
        flt = ids_filter(wanted[start : start + OWNERS_PAGE])
        flt["filters"][0]["key"] = ["fromId"]
        data, err = await gql(_USES_COUNT, {"filters": flt})
        if err:
            logger.info("OpenCTI uses not counted: %s", err)
            return None
        page = (data.get("stixCoreRelationships") or {}).get("pageInfo") or {}
        total += int(page.get("globalCount") or 0)
    return max(total - tracked, 0)
