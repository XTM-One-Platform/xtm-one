"""OpenCTI marking definitions and the refs other tools take.

* ``list_opencti_markings`` - read the marking definitions (TLP, PAP,
  statements) with their internal id and STIX id.
* :func:`resolve_markings` / :func:`resolve_author` - turn a ref an agent
  holds (an internal id, a STIX id, or the definition or identity name) into
  the node OpenCTI stores. An ingestion feed keeps ``object_marking_refs``,
  ``markings`` and ``created_by_ref`` exactly as given: a STIX id or a name
  stored there marks nothing and raises no error, so the refs are resolved
  before they are written.

Both resolvers take the caller's ``gql`` coroutine, so a tool keeps its own
client, draft scope and test stub.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Container, Iterable
from typing import Any, NamedTuple

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import _client, _edges, _graphql

_SOURCE = "integration:opencti"

#: ``gql(query, variables) -> (data, error)``, as each provider module builds it.
Gql = Callable[[str, dict[str, Any] | None], Awaitable[tuple[dict[str, Any], str | None]]]

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_STIX_ID = re.compile(r"^[a-z][a-z0-9-]*--[0-9a-f-]{36}$", re.IGNORECASE)

_MARKING_FIELDS = "id standard_id x_opencti_stix_ids definition definition_type x_opencti_order"
_MARKINGS_QUERY = (
    "query MarkingList($first: Int, $search: String) {"
    "  markingDefinitions(first: $first, search: $search) {"
    f"    edges {{ node {{ {_MARKING_FIELDS} }} }} }} }}"
)
_MARKING_QUERY = f"query MarkingGet($id: String!) {{ markingDefinition(id: $id) {{ {_MARKING_FIELDS} }} }}"
_IDENTITY_FIELDS = "id standard_id name entity_type"
_IDENTITY_QUERY = f"query IdentityGet($id: String!) {{ identity(id: $id) {{ {_IDENTITY_FIELDS} }} }}"
_IDENTITIES_QUERY = (
    "query IdentitySearch($search: String, $first: Int) {"
    f"  identities(search: $search, first: $first) {{ edges {{ node {{ {_IDENTITY_FIELDS} }} }} }} }}"
)

#: Markings a platform holds are few; one page covers them all.
_CATALOG_SIZE = 500


def is_object_id(ref: str) -> bool:
    """True for an internal id (UUID) or a STIX id (``type--uuid``)."""
    return bool(_UUID.match(ref) or _STIX_ID.match(ref))


def marking_matches(node: dict[str, Any], ref: str) -> bool:
    """True when *ref* is the node's internal id, one of its STIX ids or its name."""
    key = ref.strip().lower()
    ids = [node.get("id"), node.get("standard_id"), *(node.get("x_opencti_stix_ids") or [])]
    if key in {str(i).lower() for i in ids if i}:
        return True
    return (node.get("definition") or "").strip().lower() == key


def marking_type(node: dict[str, Any]) -> str:
    """The definition type of a marking node (TLP, PAP, statement...), upper-cased; empty when unknown."""
    return str(node.get("definition_type") or "").strip().upper()


def marking_order(node: dict[str, Any]) -> int:
    """How strict a marking is within its type (``x_opencti_order``, 0 when absent)."""
    value = node.get("x_opencti_order")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def marking_label(node: dict[str, Any]) -> str:
    """The definition name of a marking node, else its id."""
    return str(node.get("definition") or node.get("id") or "unknown")


#: Definition types whose markings are ordered, exclusive classification levels
#: (#3913). A statement (a copyright or licence text) or any free-form type has
#: no order and an object may carry several: it is never a level to floor to.
ORDERED_MARKING_TYPES = frozenset({"TLP", "PAP"})


def strictest_by_type(nodes: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The strictest marking of each ordered definition type among *nodes* (highest ``x_opencti_order``).

    Only :data:`ORDERED_MARKING_TYPES` are kept: a statement is not a level (#3913).
    """
    best: dict[str, dict[str, Any]] = {}
    for node in nodes:
        kind = marking_type(node)
        if kind in ORDERED_MARKING_TYPES and (kind not in best or marking_order(node) > marking_order(best[kind])):
            best[kind] = node
    return best


def ordered_raise(
    held: Iterable[dict[str, Any]], added: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """What adding *added* does to the markings of its ordered type among *held* (#4958).

    Returns ``(lower, blocking)``: the markings of the same ordered type
    (TLP, PAP) below *added*, which a raise replaces, and those at its level
    or above, which an add would leave next to it (a downgrade, or two
    contradictory levels), so the add is refused. A statement or any
    unordered type answers ``([], [])``: it is added next to the others.
    """
    kind = marking_type(added)
    if kind not in ORDERED_MARKING_TYPES:
        return [], []
    lower: list[dict[str, Any]] = []
    blocking: list[dict[str, Any]] = []
    for node in held:
        if marking_type(node) != kind or node.get("id") == added.get("id"):
            continue
        (lower if marking_order(node) < marking_order(added) else blocking).append(node)
    return lower, blocking


def marking_floor(
    current: Iterable[dict[str, Any]], sources: dict[str, list[dict[str, Any]]]
) -> list[tuple[dict[str, Any], str]]:
    """The source markings an object must take so it is never marked lower than its sources (#3816).

    Per ordered definition type (TLP, PAP), the strictest marking of
    *sources* (source id -> its markings) is returned with the id of the
    source that carries it, when *current* holds no marking of that type at
    the same order or above. A marking is never lowered: a type *current*
    already holds at least as strictly is left out. Statements and other
    unordered types are never copied (#3913).
    """
    held = strictest_by_type(current)
    raises: dict[str, tuple[dict[str, Any], str]] = {}
    for source_id, nodes in sources.items():
        for kind, node in strictest_by_type(nodes).items():
            floor = held.get(kind)
            if floor is not None and marking_order(floor) >= marking_order(node):
                continue
            if kind in raises and marking_order(raises[kind][0]) >= marking_order(node):
                continue
            raises[kind] = (node, source_id)
    return list(raises.values())


def statements_not_carried(
    marked: dict[str, list[dict[str, Any]]],
    references: list[tuple[str, str, str]],
) -> list[tuple[str, str, dict[str, Any]]]:
    """Unordered markings (statements) of a referenced object its referrer does not carry (#3913).

    Informative only, never a downgrade: each entry is ``(object id,
    referenced id, the marking)``, once per object and marking.
    """
    seen: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}
    for obj, ref, _how in references:
        if obj == ref or obj not in marked or ref not in marked:
            continue
        held = {str(m.get("id")) for m in marked[obj]}
        for node in marked[ref]:
            mid = str(node.get("id"))
            if marking_type(node) in ORDERED_MARKING_TYPES or mid in held:
                continue
            seen.setdefault((obj, mid), (obj, ref, node))
    return list(seen.values())


def stricter_than(
    nodes: Iterable[dict[str, Any]], container: Iterable[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """The markings of *nodes* stricter than *container*'s marking of the same type (#3816).

    Each entry pairs the object's marking with the container's of that type,
    or None when the container carries no marking of that type.
    """
    held = strictest_by_type(container)
    over: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for kind, node in strictest_by_type(nodes).items():
        floor = held.get(kind)
        if floor is None or marking_order(node) > marking_order(floor):
            over.append((node, floor))
    return over


#: Relationship types whose source cites its target, so the source must carry
#: at least the target's markings (#3883).
CITING_RELATIONSHIPS = frozenset({"derived-from", "related-to", "based-on", "indicates"})


def draft_marking_downgrades(
    marked: dict[str, list[dict[str, Any]]],
    references: list[tuple[str, str, str]],
) -> list[tuple[str, dict[str, Any] | None, str, dict[str, Any]]]:
    """Every object marked lower than an object it references, per marking type (#3883).

    *marked* maps an object id to its markings; *references* lists
    ``(object id, referenced id, how)`` pairs (a relationship and its ends, a
    container and its members, a citing relationship's source and target).
    Each entry is ``(object id, its marking of that type or None, referenced
    id, the stricter marking)``, the strictest per object and type. A pair
    whose markings are unknown on either side is left out.
    """
    worst: dict[tuple[str, str], tuple[str, dict[str, Any] | None, str, dict[str, Any]]] = {}
    for obj, ref, _how in references:
        if obj == ref or obj not in marked or ref not in marked:
            continue
        for node, source in marking_floor(marked[obj], {ref: marked[ref]}):
            kind = marking_type(node)
            held = strictest_by_type(marked[obj]).get(kind)
            known = worst.get((obj, kind))
            if known is None or marking_order(node) > marking_order(known[3]):
                worst[(obj, kind)] = (obj, held, source, node)
    return list(worst.values())


#: The draft operations that take an object out of the live data: its references go with it.
DRAFT_DELETE_OPERATIONS = frozenset({"delete", "delete_linked"})


class DraftMismatch(NamedTuple):
    """An object of a draft marked lower than an object it references, and who caused it (#7450).

    ``cause`` is ``created`` (the draft creates the object), ``added`` (the
    draft adds the reference to a live object), ``lowered`` (the draft lowers
    the live object's own marking), ``raised`` (the draft raises the referenced
    live object), ``live`` (the mismatch is already in the live data) or
    ``unknown`` (the live side was not read). ``before`` is the live marking a
    ``lowered`` object or a ``raised`` reference had, None when it had none.
    """

    obj: str
    held: dict[str, Any] | None
    ref: str
    node: dict[str, Any]
    cause: str
    before: dict[str, Any] | None = None


def _level(node: dict[str, Any] | None) -> int:
    """The order of a marking, below every marking when there is none."""
    return -1 if node is None else marking_order(node)


def draft_marking_mismatches(
    marked: dict[str, list[dict[str, Any]]],
    references: Iterable[tuple[str, str, str]],
    created: Container[str],
    before: dict[str, list[dict[str, Any]]],
    added: dict[tuple[str, str, str], bool | None],
) -> list[DraftMismatch]:
    """The mismatches of :func:`draft_marking_downgrades`, each with its cause (#7450).

    *created* holds the ids the draft creates; *before* maps an object to its
    markings without the draft (absent: not read); *added* says, per
    reference, whether the draft adds it (None: not read). The strictest is
    kept per object, marking type and group: what the draft introduces, what
    was already live, and what could not be told are never merged, so an
    object is never asked to rise to a marking the draft did not bring.
    """
    worst: dict[tuple[str, str, str], DraftMismatch] = {}
    for pair in references:
        for obj, held, ref, node in draft_marking_downgrades(marked, [pair]):
            kind = marking_type(node)
            obj_before = strictest_by_type(before.get(obj, [])).get(kind)
            ref_before = strictest_by_type(before.get(ref, [])).get(kind)
            was: dict[str, Any] | None = None
            if obj in created:
                cause = "created"
            elif added.get(pair):
                cause = "added"
            elif obj in before and _level(held) < _level(obj_before):
                cause, was = "lowered", obj_before
            elif ref in before and _level(node) > _level(ref_before):
                cause, was = "raised", ref_before
            elif added.get(pair) is None or obj not in before or ref not in before:
                cause = "unknown"
            else:
                cause = "live"
            group = cause if cause in ("live", "unknown") else "draft"
            known = worst.get((obj, kind, group))
            if known is None or marking_order(node) > marking_order(known.node):
                worst[(obj, kind, group)] = DraftMismatch(obj, held, ref, node, cause, was)
    return list(worst.values())


def draft_marking_raises(
    marked: dict[str, list[dict[str, Any]]], before: dict[str, list[dict[str, Any]]], ids: Iterable[str]
) -> list[tuple[str, dict[str, Any] | None, dict[str, Any]]]:
    """The live objects among *ids* the draft marks more strictly: ``(id, live marking or None, draft marking)`` (#7450)."""
    raised: list[tuple[str, dict[str, Any] | None, dict[str, Any]]] = []
    for oid in ids:
        if oid in marked and oid in before:
            raised.extend((oid, was, node) for node, was in stricter_than(marked[oid], before[oid]))
    return raised


async def fetch_markings(
    gql: Gql, search: str = "", limit: int = _CATALOG_SIZE
) -> tuple[list[dict[str, Any]], str | None]:
    """The marking definitions, filtered by *search* when given."""
    data, err = await gql(_MARKINGS_QUERY, {"first": limit, "search": search or None})
    if err:
        return [], err
    return _edges(data, "markingDefinitions"), None


async def resolve_markings(gql: Gql, refs: Iterable[Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Resolve each ref to its marking definition, in order, without duplicates.

    A ref is an internal id, a STIX id (``marking-definition--...``) or a
    definition name (``TLP:CLEAR``, case-insensitive). The error names every ref
    nothing matches; the caller then writes nothing.
    """
    wanted = [str(r).strip() for r in refs if str(r).strip()]
    if not wanted:
        return [], None
    catalog, err = await fetch_markings(gql)
    if err:
        return [], (
            f"Error: could not read the marking definitions to resolve {', '.join(wanted)}: {err} Nothing was written."
        )
    resolved: list[dict[str, Any]] = []
    missing: list[str] = []
    for ref in wanted:
        node = next((n for n in catalog if marking_matches(n, ref)), None)
        if node is None and is_object_id(ref):
            data, lookup_err = await gql(_MARKING_QUERY, {"id": ref})
            node = None if lookup_err else (data or {}).get("markingDefinition")
        elif node is None and len(catalog) >= _CATALOG_SIZE:
            # A name past the first page: search it rather than call it unknown.
            found, search_err = await fetch_markings(gql, ref)
            node = None if search_err else next((n for n in found if marking_matches(n, ref)), None)
        if node is None:
            missing.append(ref)
        elif all(n.get("id") != node.get("id") for n in resolved):
            resolved.append(node)
    if missing:
        return [], (
            "Error: no marking definition matches "
            + ", ".join(repr(m) for m in missing)
            + ". Give an internal id, a STIX id or a definition name such as TLP:CLEAR "
            "(list_opencti_markings lists them). Nothing was written."
        )
    return resolved, None


async def resolve_author(gql: Gql, ref: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve an author ref (internal id, STIX id or exact identity name).

    An empty ref answers ``(None, None)``. A name shared by several identities
    is an error listing them, never a guess.
    """
    ref = str(ref or "").strip()
    if not ref:
        return None, None
    if is_object_id(ref):
        data, err = await gql(_IDENTITY_QUERY, {"id": ref})
        if err:
            return None, f"Error: could not resolve the author {ref!r}: {err} Nothing was written."
        node = (data or {}).get("identity")
        if not node:
            return None, (
                f"Error: no identity (organization, individual, sector, system) has the id "
                f"{ref!r}. Nothing was written."
            )
        return node, None
    data, err = await gql(_IDENTITIES_QUERY, {"search": ref, "first": 50})
    if err:
        return None, f"Error: could not resolve the author {ref!r}: {err} Nothing was written."
    exact = [n for n in _edges(data, "identities") if (n.get("name") or "").strip().lower() == ref.lower()]
    if len(exact) == 1:
        return exact[0], None
    if not exact:
        return None, (
            f"Error: no identity is named {ref!r}. Give the exact name, the internal id or the "
            "STIX id of an organization or individual. Nothing was written."
        )
    choices = "; ".join(f"{n.get('name')} ({n.get('entity_type')}, id {n.get('id')})" for n in exact)
    return None, (
        f"Error: {len(exact)} identities are named {ref!r}: {choices}. Give the id of the one "
        "to use. Nothing was written."
    )


def register(base_url: str, headers: dict[str, str], executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def _gql(query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        async with _client(headers, timeout=30) as client:
            return await _graphql(client, base_url, headers, query, variables)

    async def list_opencti_markings(search: str = "", limit: int = 100) -> str:
        nodes, err = await fetch_markings(_gql, search, min(max(limit, 1), _CATALOG_SIZE))
        if err:
            return err
        if not nodes:
            return f"No marking definitions match '{search}'." if search else "No marking definitions found."
        nodes = sorted(nodes, key=lambda n: (n.get("definition_type") or "", n.get("x_opencti_order") or 0))
        lines = [f"Marking definitions ({len(nodes)}):"]
        for n in nodes:
            lines.append(
                f"- {n.get('definition')} [{n.get('definition_type')}] "
                f"id: {n.get('id')}, STIX id: {n.get('standard_id')}"
            )
        return "\n".join(lines)

    executor.register("list_opencti_markings", list_opencti_markings)

    return [
        ToolDefinition(
            name="list_opencti_markings",
            effects=Effects.READ,
            description=(
                "List OpenCTI marking definitions (TLP, PAP, statements; read-only) with "
                "their internal id and STIX id. add_opencti_marking and the ingestion feed "
                "tools take the internal id, the STIX id or the name (TLP:CLEAR)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "search": {"type": "string", "description": "Text in the definition, e.g. TLP or PAP."},
                    "limit": {"type": "integer", "default": 100},
                },
                "required": [],
            },
            source=_SOURCE,
        ),
    ]
