# SPDX-License-Identifier: Apache-2.0

"""Which devices of a CTEM case have no running version read, and what is asked about them (#6705).

The "version not read" marker of a case was case-wide: one signal without a version marked the whole
case whatever else was known of its device, and one device read cleared it for every other. Here the
question is asked per device, once, for every reader (the Cases list, the case page, the agents):

- a **mark** is a device an open member names without a running version (``name`` ``None``: the member
  names no device);
- a **reading** is a running version somebody read: another member of the case (open or closed), an
  OpenCTI issue, a conclusive validation, a source's finding, the inventory;
- a reading clears a mark when it is about the same device and the same product. Same device and same
  CVE is the same product; the names are compared only when both sides give one, with the comparison the
  asset table uses (``case_products.is_case_product``);
- an open evidence request that asks for a version names the machine to read. It stands for the members
  that name a code repository or no device at all: a repository runs nothing, the machine does.

:func:`marks_of` reads the members (pure); :func:`clear` applies what the inventory, the findings and the
requests add (pure); :func:`read_facts` reads them in a fixed number of statements for a whole page. The
facts hold nothing that depends on who reads: the names shown come from the viewer's own members.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The key a case row carries its marks under until they are reconciled; never served.
MARKS = "_version_marks"
#: ``version_unverified_code``: no running version was reported, or OpenCTI cannot place the one reported.
NOT_REPORTED = "not_reported"
NOT_KNOWN = "not_known"
#: The most devices ``version_missing`` names; ``device_count`` counts them all.
MAX_DEVICES = 5
#: The longest request text served beside the devices.
REQUEST_TEXT_MAX = 200
#: A name several inventory assets carry, with no source id to choose: it proves nothing.
AMBIGUOUS = "ambiguous"

VALIDATION = "validation"
OPENCTI = "opencti"
SIGNAL = "signal"

#: The words a source writes where it has no version (``Windows unknown``, ``N/A``, ``not reported``).
_PLACEHOLDERS = frozenset(
    {"unknown", "n/a", "na", "none", "null", "nil", "undefined", "unspecified", "unavailable", "not", "tbd", "?"}
)
_CVE = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def is_reported(version: Any) -> bool:
    """Whether *version* is a running version, never a placeholder (pure).

    A list (``unknown, 1.2``) is reported when one of its parts is. A real version
    ``ctem_fixed_version.parse_version`` cannot order (``Tahoe 26.7``, ``Windows 11 23H2``) holds a number
    and no placeholder word.
    """
    from app.services.ctem.assets.fixed_version import parse_version

    for part in str(version or "").split(","):
        text = part.strip()
        if not text:
            continue
        if {w.strip("()[].:;") for w in text.casefold().split()} & _PLACEHOLDERS:
            continue
        if parse_version(text) is not None or any(c.isdigit() for c in text):
            return True
    return False


def _names(raw: Any) -> list[str]:
    return [str(n) for n in raw or () if _key(n)]


def _devices_of(issue: Any) -> list[str]:
    """The devices a member names, those the inventory lacks included (#2890: kept out of ``assets``) (pure)."""
    return _names([*(getattr(issue, "assets", None) or ()), *(getattr(issue, "assets_not_in_inventory", None) or ())])


def _cves_of(issue: Any) -> list[str]:
    named = [*(getattr(issue, "cves", None) or ()), getattr(issue, "cve", None)]
    return list(dict.fromkeys(str(c).strip().upper() for c in named if _key(c)))


def _products_of(issue: Any) -> list[str]:
    product = str(getattr(issue, "product", None) or "").strip()
    vendor = str(getattr(issue, "vendor", None) or "").strip()
    if product and vendor and not _key(product).startswith(_key(vendor)):
        product = f"{vendor} {product}"
    return list(dict.fromkeys(_names([*(getattr(issue, "products", None) or ()), product])))


def same_product(left: Iterable[str], right: Iterable[str]) -> bool:
    """Whether two sides are about one product: compared only when both name one (pure)."""
    from app.services.ctem.assets.case_products import is_case_product

    a, b = _names(left), _names(right)
    if not a or not b:
        return True
    return any(is_case_product({"software": x, "software_product": x}, b) for x in a) or any(
        is_case_product({"software": x, "software_product": x}, a) for x in b
    )


def _is_repository(name: str | None, issue: Any) -> bool:
    """Whether the device a member names is a code repository, which runs no version itself (pure)."""
    return bool(name) and ("/" in str(name) or _key(name) == _key(getattr(issue, "repository", None)))


def _reported_outcomes(issue: Any) -> tuple[list[str], list[str]]:
    """``(every running version OpenCTI was asked about, those it cannot place)``, placeholders left out (pure)."""
    from app.services.ctem.assets import source_issue

    facts = [f for f in source_issue.version_facts(getattr(issue, "version_outcomes", None)) if is_reported(f.version)]
    return (
        [str(f.version).strip() for f in facts],
        [str(f.version).strip() for f in facts if _key(f.outcome) == "unknown"],
    )


def _reading(source: str, name: str | None, version: str, **more: Any) -> dict[str, Any]:
    return {"source": source, "name": name, "device": None, "cves": [], "products": [], "version": version, **more}


def _member_readings(issue: Any) -> list[dict[str, Any]]:
    """The running versions one member of the case gives, one per device it names (pure)."""
    source = getattr(issue, "source", None)
    if source not in {SIGNAL, OPENCTI}:
        return []
    version = str(getattr(issue, "installed_version", None) or "")
    if not is_reported(version):
        outcomes = _reported_outcomes(issue)[0] if source == OPENCTI else []
        version = ", ".join(outcomes)
        if not version and not (source == OPENCTI and getattr(issue, "not_affected", None)):
            return []
    names: list[str | None] = [*_devices_of(issue)] or [None]
    return [
        _reading(
            str(source),
            name,
            version,
            device=getattr(issue, "device_id", None),
            cves=_cves_of(issue),
            products=_products_of(issue),
        )
        for name in names
    ]


def _validation_readings(validations: Any) -> list[dict[str, Any]]:
    from app.services.ctem.assets.validated_versions import validated_versions

    return [
        _reading(VALIDATION, row["asset"] or None, row["version"], products=_names([row["product"]]), at=row["at"])
        for row in validated_versions(validations)
        if is_reported(row["version"])
    ]


def _devices_for(issue: Any, open_members: Iterable[Any]) -> list[tuple[str, bool]]:
    """``(device, whether it is a repository)`` the other open members give for *issue*, which names none (pure).

    An OpenCTI issue is about a product, not a device: it is read on the devices the case has for its CVE, else on
    every device of the case.
    """
    named: list[tuple[str, bool, bool]] = []
    own = set(_cves_of(issue))
    for member in open_members:
        shared = bool(own & set(_cves_of(member)))
        named += [(n, _is_repository(n, member), shared) for n in _devices_of(member)]
    kept = [row for row in named if row[2]] or named
    return list({_key(name): (name, repository) for name, repository, _shared in kept}.values())


def _marks(open_members: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(the devices named without a version, the versions OpenCTI cannot place)`` of the open members (pure)."""
    marks: list[dict[str, Any]] = []
    not_known: set[str] = set()
    for issue in open_members:
        source = getattr(issue, "source", None)
        if source == OPENCTI:
            if getattr(issue, "not_affected", None):
                continue
            reported, unknown = _reported_outcomes(issue)
            not_known.update(unknown)
            if reported or is_reported(getattr(issue, "installed_version", None)):
                continue
        elif source != SIGNAL or not _cves_of(issue) or is_reported(getattr(issue, "installed_version", None)):
            continue
        found: list[tuple[str | None, bool]] = [(name, _is_repository(name, issue)) for name in _devices_of(issue)]
        if not found and source == OPENCTI:
            found = [*_devices_for(issue, open_members)]
        marks += [
            {
                "source": source,
                "name": name,
                "device": getattr(issue, "device_id", None),
                "repository": repository,
                "cves": _cves_of(issue),
                "products": _products_of(issue),
            }
            for name, repository in found or [(None, False)]
        ]
    return marks, sorted(not_known)


def marks_of(
    open_members: Iterable[Any],
    members: Iterable[Any],
    validations: Any = None,
    *,
    products: Iterable[str] = (),
    several_products: bool = False,
    restricted: int = 0,
) -> dict[str, Any]:
    """What a case's members leave unread, per device (pure).

    *open_members* mark the case, *members* (closed ones included) and *validations* give readings.
    *products* are the case's product names, one product under several names unless *several_products*.
    *restricted* is how many open members this viewer cannot see: they are counted, never named.
    """
    marks, not_known = _marks(list(open_members))
    every = list(members) if marks else []
    out = {
        "marks": marks,
        "not_known": not_known,
        "readings": [r for m in every for r in _member_readings(m)]
        + _validation_readings(validations if marks else ()),
        # The members this viewer cannot see may sit on other devices: the case is then never a one-device case.
        "devices": len({_key(n) for m in every for n in _devices_of(m)}) + restricted,
        "products": list(dict.fromkeys(_names(products))),
        "several_products": several_products,
        "restricted": restricted,
        "requests": [],
        # #6688: per name the case gives a device its source names by id, the inventory asset it is.
        "assets": {_key(n): asset_id for m in every for n, asset_id in getattr(m, "asset_ids", None) or ()},
        # Per name, the other names the members give that device: they may tell which asset a shared name is.
        "aliases": _aliases_of(every),
    }
    out["marks"] = _unread_marks(out, {"assets": out["assets"]})
    return out


def _aliases_of(members: Iterable[Any]) -> dict[str, list[str]]:
    """Per folded device name, the other folded names *members* give that device (pure)."""
    out: dict[str, dict[str, None]] = {}
    for member in members:
        for name, aliases in getattr(member, "asset_aliases", None) or ():
            out.setdefault(_key(name), {}).update(dict.fromkeys(k for a in aliases if (k := _key(a))))
    return {name: list(aliases) for name, aliases in out.items() if name and aliases}


def _products_wanted(mark: Mapping[str, Any], state: Mapping[str, Any]) -> list[str]:
    """The names a reading's product may have for *mark*: its own, and the case's when it has one product (pure)."""
    own = list(mark["products"])
    return own if own and state["several_products"] else [*own, *state["products"]]


def _asset_of(item: Mapping[str, Any], names: Mapping[str, Any]) -> str | None:
    """The inventory asset *item* sits on, :data:`AMBIGUOUS`, or ``None`` when the inventory has none (pure)."""
    if item.get("asset_id"):
        return str(item["asset_id"])
    found = (names.get("assets") or {}).get(_key(item.get("name")))
    if found == AMBIGUOUS:
        # A source device id decides alone: one the inventory does not hold is a device it does not know (#6688).
        settled, by = ("devices", item["device"]) if item.get("device") else ("settled", _key(item.get("name")))
        return (names.get(settled) or {}).get(str(by)) or AMBIGUOUS
    return str(found) if found else None


def _settled(names: Mapping[str, Any], aliases: Mapping[str, list[str]]) -> dict[str, str]:
    """Per shared name, the asset the case settled it on (``ambiguous_names.settle_ambiguous``, the page's rule; pure)."""
    from app.services.ctem.assets.ambiguous_names import settle_ambiguous

    assets = names.get("assets") or {}
    out: dict[str, str] = {}
    for name, several in (names.get("shared") or {}).items():
        given = [name, *aliases.get(name, ())]
        certain = {n: (str(a), n) for n in given if (a := assets.get(n)) and a != AMBIGUOUS}
        if hit := settle_ambiguous(given, certain, {name: [(i, name) for i in several["asset_ids"]]}).get(name):
            out[name] = hit[0]
    return out


def _stand_ins(item: Mapping[str, Any], names: Mapping[str, Any]) -> list[dict[str, Any]]:
    """*item* once per asset its shared name may be, ``[]`` when that is not the question (pure, #6705).

    Nobody knows which of them *item* is about: its version is read once the version of every one is. Not asked of
    an item its source names by id, nor when the inventory lists more assets of that name than the read keeps.
    """
    if item.get("device") or _asset_of(item, names) != AMBIGUOUS:
        return []
    several = (names.get("shared") or {}).get(_key(item.get("name"))) or {}
    ids = several.get("asset_ids") or ()
    return [{**item, "asset_id": i} for i in ids] if len(ids) == several.get("count") else []


def same_device(left: Mapping[str, Any], right: Mapping[str, Any], names: Mapping[str, Any]) -> bool:
    """Whether two items are about one device (pure).

    The inventory asset decides once *names* resolved it; a name several assets carry proves nothing. Before
    that, or out of the inventory, the name decides, unless each side carries its own source device id.
    """
    a, b = _asset_of(left, names), _asset_of(right, names)
    own = left.get("device"), right.get("device")
    if AMBIGUOUS in {a, b}:
        return bool(all(own) and own[0] == own[1])
    if a and b:
        return a == b
    if all(own) and own[0] != own[1] and not (a or b):
        return False
    return bool(_key(left.get("name"))) and _key(left.get("name")) == _key(right.get("name"))


def _identities(item: Mapping[str, Any], names: Mapping[str, Any]) -> set[str]:
    """What an item may be found under: its inventory asset, its name, its source device id (pure)."""
    asset, name, device = _asset_of(item, names), _key(item.get("name")), item.get("device")
    return {k for k, v in ((f"asset:{asset}", asset), (f"name:{name}", name), (f"device:{device}", device)) if v}


def _unread_marks(state: Mapping[str, Any], names: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The marks of *state* no reading answers (pure): each compared with the readings of its device alone."""
    index: dict[str, list[Mapping[str, Any]]] = {}
    for reading in state["readings"]:
        for identity in _identities(reading, names) or {""}:
            index.setdefault(identity, []).append(reading)

    def is_read(mark: Mapping[str, Any]) -> bool:
        near = state["readings"] if mark["name"] is None else index.get("", [])
        same = (r for identity in _identities(mark, names) for r in index.get(identity, ()))
        if any(_answers(r, mark, state, names) for group in (near, same) for r in group):
            return True
        several = _stand_ins(mark, names)
        return bool(several) and all(is_read(m) for m in several)

    return [m for m in state["marks"] if not is_read(m)]


def _answers(
    reading: Mapping[str, Any], mark: Mapping[str, Any], state: Mapping[str, Any], names: Mapping[str, Any]
) -> bool:
    """Whether *reading* gives the version *mark* misses (pure)."""
    if mark["name"] is None and mark["source"] == SIGNAL:
        # The signal names no device: only a check made on a case that names none at all answers it.
        if state["devices"] or reading["source"] != VALIDATION:
            return False
    elif mark["name"] is None or (reading["name"] is None and not reading.get("asset_id")):
        # One side speaks for the product, not for a device: enough only when the case has one device.
        if state["devices"] > 1:
            return False
    elif not same_device(mark, reading, names):
        return False
    if set(mark["cves"]) & set(reading["cves"]):
        return True
    return same_product(_products_wanted(mark, state), reading["products"])


# --------------------------------------------------------------------------- the open evidence requests

_VERSION_WORD = re.compile(r"\b(?:versions?|versi[oó]n(?:es)?|builds?)\b|バージョン", re.IGNORECASE)
#: The version a fix brings is no running version.
_FIX_VERSION = re.compile(
    r"\b(?:fix(?:ed)?|patched|target|vendor|corrig[ée]e?|corregida)\s+(?:versions?|versi[oó]n|builds?)\b"
    r"|\bversi[oó]n(?:es)?\s+(?:corrig[ée]e?s?|corregidas?)\b",
    re.IGNORECASE,
)
_ASKS = re.compile(
    r"\b(?:read|which|what|report|collect|get|give|provide|find|determine|identify|confirm|verify|check|exact|current"
    r"|running|installed|deployed|lire|quelle|relever|confirmer|v[ée]rifier|installée|leer|qu[ée]|cu[áa]l|confirmar"
    r"|verificar|comprobar|instalada)\b|確認|稼働",
    re.IGNORECASE,
)
#: What another request asks for: a person, an approval.
_OTHER_ASK = re.compile(
    r"\b(?:owners?|owns?|ownership|owned|approv\w*|accept\w*|responsib\w*|contacts?|propri[ée]taires?|responsables?"
    r"|propietari\w*|aprob\w*)\b|所有者|担当者",
    re.IGNORECASE,
)
_ASKED_VERSION = re.compile(
    r"\b(?:which|what|exact|running|installed|current|deployed)\s+(?:\w+\s+){0,2}(?:versions?|builds?)\b(?!\s*v?\d)",
    re.IGNORECASE,
)


def asks_version(text: Any) -> bool | None:
    """Whether an evidence request asks for a running version; ``None`` when it cannot be told for sure (pure).

    Requests carry no type: only their words tell. A request about an owner or an approval is not one, even when
    it quotes a version; one that asks for both is unsure, and its words are then never shown.
    """
    said = _FIX_VERSION.sub(" ", str(text or "").replace("_", " "))
    if not _VERSION_WORD.search(said):
        return False
    if _OTHER_ASK.search(said):
        return None if _ASKED_VERSION.search(said) else False
    return True if _ASKS.search(said) else None


def request_text(text: Any) -> str | None:
    """A request as a person reads it, at most :data:`REQUEST_TEXT_MAX` characters, else ``None`` (pure).

    ``ctem_case_header_text.header_text`` cleans it (no id, no tool name); it is cut at the end of a sentence,
    else of a word.
    """
    from app.services.ctem.core.case_header_text import header_text, sentence_ends

    shown = header_text(text)
    if shown is None or len(shown) <= REQUEST_TEXT_MAX:
        return shown
    ends = [end for end in sentence_ends(shown) if end <= REQUEST_TEXT_MAX]
    if ends:
        return shown[: ends[-1]]
    return shown[: REQUEST_TEXT_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,:;.-") + "\u2026"


def version_requests(events: Iterable[Any]) -> list[dict[str, Any]]:
    """The case's evidence requests about a running version, oldest first (pure).

    ``{open, hosts, text, at}`` each: *hosts* the machines it names (``ctem_case_assets.evidence_host_parts``),
    *text* ``None`` when it is not sure to ask for a version. An answered one is kept: the version read since on
    its machine still answers what it was asked for. *events* are the case events in any order, ``evidence``
    read as such or, on the list's slim rows, as ``asked_on``.
    """
    from app.services.ctem.assets.case_assets import evidence_host_parts

    asked: dict[str, dict[str, Any]] = {}
    rows = [e for e in events if getattr(e, "kind", None) == "evidence_request"]
    for event in sorted(rows, key=lambda e: _stamp(getattr(e, "at", None))):
        what = str(getattr(event, "reason", "") or "").strip()
        key = _key(what)
        if getattr(event, "to_value", None) == "answered":
            if key in asked:
                asked[key]["open"] = False
            continue
        sure = asks_version(what)
        if sure is False or not key:
            continue
        on = getattr(event, "asked_on", None) or getattr(event, "evidence", None)
        asked[key] = {
            "open": True,
            "hosts": list(dict.fromkeys(evidence_host_parts(on)[0])),
            "text": request_text(what) if sure else None,
            "at": _stamp(getattr(event, "at", None)),
        }
    return list(asked.values())


def _stamp(value: Any) -> str:
    """A moment as sortable UTC text, ``""`` when there is none (pure)."""
    from datetime import UTC, datetime

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return ""
    if not isinstance(value, datetime):
        return ""
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def with_requests(rows: Iterable[dict[str, Any]], events_of: Mapping[Any, Iterable[Any]]) -> None:
    """Put each marked case row's version requests beside its marks (in place). *events_of* is keyed by case id."""
    for row in rows:
        state = row.get(MARKS)
        if state and state["marks"]:
            events = events_of.get(uuid.UUID(str(row["id"]))) or ()
            state["requests"] = version_requests(events)


def _host_is_read(host: str, request: Mapping[str, Any], state: Mapping[str, Any], names: Mapping[str, Any]) -> bool:
    """Whether the version asked for on *host* was read (pure).

    A conclusive check on that machine made since the request answers it whatever it calls the product; any
    other reading answers when it is about the case's CVE or product.
    """
    asked = {
        "source": OPENCTI,
        "name": host,
        "device": None,
        "cves": sorted({c for m in state["marks"] for c in m["cves"]}),
        "products": [],
    }
    for reading in state["readings"]:
        if reading["name"] is None and not reading.get("asset_id"):
            continue
        since = reading["source"] == VALIDATION and _stamp(reading.get("at")) >= request["at"]
        if since and (_key(reading["name"]) == _key(host) or same_device(asked, reading, names)):
            return True
        if _answers(reading, asked, state, names):
            return True
    several = _stand_ins(asked, names)
    return bool(several) and all(any(_answers(r, a, state, names) for r in state["readings"]) for a in several)


# --------------------------------------------------------------------------- the verdict


def clear(
    state: dict[str, Any], facts: Mapping[str, Any] | None = None, inventory: Mapping[str, Any] | None = None
) -> None:
    """Drop the marks of *state* a reading answers (in place, pure).

    *facts* are the case's :func:`read_facts` (its findings, the inventory asset of each name); *inventory* is
    :func:`inventory_versions` of the case's inventory answer.
    """
    facts = facts or {}
    state["readings"] = [
        *state["readings"],
        *(f for f in facts.get("findings") or () if is_reported(f["version"])),
        *(
            _reading("inventory", None, version, asset_id=str(asset), products=_names([product]))
            for asset, versions in (inventory or {}).items()
            for product, version in versions
        ),
    ]
    names = dict(facts.get("names") or {})
    # A name of the case's own is its device's, never the asset the inventory knows by that name (#6688).
    names["assets"] = {**(names.get("assets") or {}), **state["assets"]}
    names["settled"] = _settled(names, state["aliases"])
    state["marks"] = _unread_marks(state, names)
    unread: list[str] = []
    for request in state["requests"]:
        left = [h for h in request["hosts"] if not _host_is_read(h, request, state, names)]
        if request["open"]:
            unread += left
        if request["hosts"] and not left:
            # Its machine was read: that is the version the members naming no machine were missing.
            asked = [{"name": h, "device": None} for h in request["hosts"]]
            state["marks"] = [
                m for m in state["marks"] if not (_stands_for(m) or any(same_device(m, a, names) for a in asked))
            ]
    state["machines"] = list({_key(h): h for h in unread}.values())


def _stands_for(mark: Mapping[str, Any]) -> bool:
    """Whether the machine of a version request stands for *mark*: it names a repository, or no device (pure)."""
    return bool(mark["repository"]) or (mark["name"] is None and mark["source"] == SIGNAL)


def inventory_versions(answer: Mapping[str, Any] | None) -> dict[str, list[tuple[str | None, str]]]:
    """Per asset id, the ``(product, version)`` pairs of an inventory answer read ``with_devices`` (pure).

    A patch case's answer names the product before each version (``Microsoft Edge 149.0``,
    ``ctem_case_versions.merge_product_answers``); an upgrade case's is about its one product, ``None`` here.
    A placeholder is no version, and what a validation or a signal reports is not the inventory's.
    """
    answer = answer or {}
    labels = {str(r["product"]) for r in answer.get("versions") or () if r.get("product")}
    if labels:
        labels |= {str(p) for p in answer.get("fixed_versions") or ()}
    longest_first = sorted(labels, key=len, reverse=True)
    out: dict[str, list[tuple[str | None, str]]] = {}
    for asset, device in (answer.get("devices") or {}).items():
        sources = {str(s) for s in device.get("sources") or ()}
        if sources and not sources - {VALIDATION, SIGNAL}:
            continue
        for text in map(str, device.get("versions") or ()):
            product = next((p for p in longest_first if text.startswith(p + " ")), None)
            version = text[len(product) + 1 :] if product else text
            if is_reported(version):
                out.setdefault(str(asset), []).append((product, version))
    # #6721: an OS build on no release line of the case is read all the same, only its fix is not known.
    for asset, pairs in (answer.get("builds_off_line") or {}).items():
        out.setdefault(str(asset), []).extend((product, build) for product, build in pairs if is_reported(build))
    return out


def missing_of(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the marker says is missing, ``None`` when nothing is (pure).

    ``devices`` (at most :data:`MAX_DEVICES` names) of ``device_count``; ``no_device`` when a member names none
    and no request says which machine; ``versions`` OpenCTI cannot place; ``request`` the words of the open
    request, when it surely asks for a version; ``restricted_issues`` the open issues this viewer cannot see.
    """
    if state["not_known"]:
        return _missing([], versions=state["not_known"])
    if not state["marks"]:
        return None
    machines = list(state.get("machines") or ())
    named = [m for m in state["marks"] if m["name"] and not (machines and _stands_for(m))]
    devices = {_key(n): str(n) for n in [*machines, *(m["name"] for m in named)]}
    unnamed = any(m["name"] is None and m["source"] == SIGNAL for m in state["marks"])
    request = next((r["text"] for r in state["requests"] if r["open"] and r["text"]), None)
    return _missing(
        list(devices.values()),
        no_device=unnamed and not machines,
        request=request,
        restricted=int(state["restricted"]),
    )


def _missing(
    devices: list[str],
    *,
    no_device: bool = False,
    versions: Iterable[str] = (),
    request: str | None = None,
    restricted: int = 0,
) -> dict[str, Any]:
    return {
        "devices": devices[:MAX_DEVICES],
        "device_count": len(devices),
        "no_device": no_device,
        "versions": list(versions),
        "request": request,
        "restricted_issues": restricted,
    }


# --------------------------------------------------------------------------- the reads of a page


def wanted_names(state: Mapping[str, Any]) -> set[str]:
    """The folded device names :func:`clear` compares for a case (pure)."""
    items = [*state["marks"], *state["readings"]]
    found = {_key(i["name"]) for i in items} | {_key(h) for r in state["requests"] for h in r["hosts"]}
    return (found | {a for n in found for a in state["aliases"].get(n, ())}) - {""}


async def read_facts(
    db: AsyncSession, cases: Mapping[str, Any], names: Mapping[str, set[str]]
) -> dict[str, dict[str, Any]]:
    """Per case id of *cases*, its findings and the inventory asset of each of its *names* (#6705).

    A fixed number of statements for the page, whatever its size: the signals' source ids, their findings
    (``case_findings.findings_by_signal``, a finding of a replaced record read on the computer's current
    one), the names, then the source device ids of the ambiguous ones. A store that cannot be read raises: the
    rows then say they were not read.
    """
    from app.services.ctem.assets import case_assets as ctem_case_assets
    from app.services.ctem.assets import case_versions as ctem_case_versions

    out: dict[str, dict[str, Any]] = {
        case_id: {"names": {"assets": {}, "devices": {}}, "findings": []} for case_id in cases
    }
    by_organization: dict[Any, list[str]] = {}
    for case_id, case in cases.items():
        by_organization.setdefault(getattr(case, "organization_id", None), []).append(case_id)
    for organization_id, ids in by_organization.items():
        if organization_id is None:
            continue
        products = [p for case_id in ids for p in ctem_case_versions.patch_products(cases[case_id])]
        await _read_findings(db, organization_id, ids, products, out)
        asked = sorted(set().union(*(names.get(case_id) or set() for case_id in ids)))
        if not asked:
            continue
        found = await ctem_case_assets.lookup_names(db, organization_id, asked)
        if found is None:
            raise RuntimeError("the inventory names of the page could not be read")
        single, several = found
        assets: dict[str, str | None] = {
            n: single[n[:300]]["asset_id"] if n[:300] in single else AMBIGUOUS if n[:300] in several else None
            for n in asked
        }
        devices = await _assets_by_device(db, organization_id, ids) if several else {}
        for case_id in ids:
            own = names.get(case_id) or set()
            out[case_id]["names"] = {
                "assets": {n: assets[n] for n in own},
                "devices": devices,
                "shared": {n: several[n[:300]] for n in own if assets[n] == AMBIGUOUS},
            }
    return out


async def _read_findings(
    db: AsyncSession, organization_id: uuid.UUID, ids: list[str], products: list[Any], out: dict[str, dict[str, Any]]
) -> None:
    from sqlalchemy import func

    from app.models.ctem_signal import CtemSignal as S
    from app.services.ctem.assets import case_findings, case_products

    found = await db.execute(
        select(S.case_id, func.lower(S.source_provider), S.source_external_id).where(
            S.organization_id == organization_id, S.case_id.in_([uuid.UUID(i) for i in ids])
        )
    )
    cases_of: dict[tuple[str, str], set[str]] = {}
    for case_id, provider, external in found.all():
        if provider and external:
            cases_of.setdefault((str(provider), str(external)), set()).add(str(case_id))
    for pairs, finding in await case_findings.findings_by_signal(db, organization_id, list(cases_of), products):
        version = str(finding.get("installed_version") or "")
        named = " ".join(str(finding.get(k) or "") for k in ("finding_key", "main_value", "title", "external_id"))
        reading = _reading(
            "finding",
            str(finding.get("asset_name") or finding.get("asset_key") or "") or None,
            version,
            asset_id=finding.get("asset_id"),
            device=str(finding["asset_key"]) if case_products.is_raw_id(finding.get("asset_key")) else None,
            cves=sorted({c.upper() for c in _CVE.findall(named)}),
            products=_names([case_products.finding_product(finding)]),
        )
        for case_id in sorted(set().union(*(cases_of[p] for p in pairs))):
            out[case_id]["findings"].append(reading)


async def _assets_by_device(db: AsyncSession, organization_id: uuid.UUID, ids: list[str]) -> dict[str, str]:
    """Per source device id the cases' signals carry, the one inventory asset it belongs to (#5987)."""
    from app.models.ctem_signal import CtemSignal as S
    from app.services.ctem.assets import case_assets as ctem_case_assets

    device = S.evidence["device_id"].astext
    found = await db.execute(
        select(device)
        .where(S.organization_id == organization_id, S.case_id.in_([uuid.UUID(i) for i in ids]), device.is_not(None))
        .distinct()
    )
    held = await ctem_case_assets._assets_by_device_id(db, organization_id, [str(d) for d in found.scalars() if d])
    return {str(d): str(asset[0]) for d, asset in held.items()}
