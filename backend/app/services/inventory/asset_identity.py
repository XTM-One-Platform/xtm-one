# SPDX-License-Identifier: Apache-2.0

"""One real thing across sources: identity matching, field provenance and precedence (#1178, S1).

The organization context reads the same asset from several places (an
endpoint manager, an EDR, OpenAEV, OpenCRQ, a CSV, a person). Rows were keyed
on ``source`` + ``external_id`` (#1134), so the same laptop showed twice and a
second source named like the first was skipped. This module is the pure rule
that turns N source records into canonical things, with no I/O and no model
call; the store of later slices persists what it answers.

1. **Identity** (:func:`match_records`): each record carries identifiers by
   kind. Strong kinds merge, in the order of :data:`DEFAULT_KEY_ORDER`
   (hardware serial, cloud resource id, code repository path, managed device
   id, MAC address, FQDN, normalised hostname), each normalised by :func:`normalize_identifier`
   (placeholder serials and null MAC addresses are dropped). A weak kind (an
   IP address) never merges by itself: it is answered as a possible match.
   Two records are never merged when they come from the same source with
   different ids, when both sides already hold a higher-ranked key and those
   keys differ (a MAC address excepted: each source sees its own adapters, so
   MACs merge on a shared value and never veto, #4229), or when an
   administrator split them. A strong-key match a higher-ranked key refused is
   answered as a possible match of that kind, so the pair can be merged by hand; so is a shared
   serial, device id or MAC address refused because one source lists both ids (#6616), never a
   hostname alone. A pair an administrator split is never a possible match. An administrator's merge
   wins over the keys. Every canonical thing says why it was merged
   ("merged on serial") and the order of the records never changes the answer.
   One exception to "one source, two ids, two things" (#6627, :func:`replacement_chain`): the records an
   EDR lists in turn under one device id, each one's last report at or before the next one's first, are
   one computer it recorded again.
   A device id that is only the id a source gave its own record (#7442, :data:`OWN_RECORD_ID`) is no device id: the
   record and the copies other sources hold of it are one thing, it refuses nothing, and a match on a name or a MAC
   address it no longer refuses needs a proof of its own.
   A website and a device are never one thing on a short host name alone (#7272): a record of category
   ``web_application`` joins one of another category on a shared FQDN or a stronger key only, and the pair
   is a possible match. A shared name is matched among the other records first, then its websites, so a
   website read first never hides a machine from another. A record whose category says nothing joins
   either side, a device before a website. Only a dotted name that is a host name carries its first label.
2. **Fields** (:func:`resolve_fields`): each field keeps its value per
   source; the value shown follows a per-field precedence of source classes
   (:data:`DEFAULT_PRECEDENCE`, customisable). A local field (an enrichment a
   person sets) is taken from hand sources first, then from the synced record
   the person enriched (a sync never sends it), so no sync overwrites it.
3. **Software** (:func:`merge_software`): one entry per vendor, product and
   version across sources, with its sources and first and last seen; an
   unknown version is ``unknown``, never empty.
4. **Sections** (:func:`dedupe_section`): asset groups and the name-keyed
   sections (software, primary assets, PIRs, tracked
   organizations) use the same matching with their own identifiers.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from heapq import merge
from itertools import islice, pairwise
from typing import Any

from app.services.inventory.source_catalog import BARE_REPOSITORY_HOST, BY_KEY, INVENTORY_SOURCES
from app.services.organization.profile import (
    ASSET_CRITICALITIES,
    ASSET_SUBCATEGORIES,
    CRITICALITY_DERIVED,
    HAND_SOURCES,
    PLATFORM_SOURCES,
    SERVER_FROM_OS,
    SET_BY_PERSON,
    SUBCATEGORY_GUESSED,
    stated_criticality,
)

# ── Identifiers ───────────────────────────────────────────────────────

#: Strong identifier kinds, the most reliable first: a key earlier in the list
#: overrules a later one (two records with different serials never merge on a hostname).
DEFAULT_KEY_ORDER: tuple[str, ...] = (
    "serial",
    "cloud_resource_id",
    "repository",
    "device_id",
    "mac",
    "fqdn",
    "hostname",
)
#: Identifier kinds that never merge by themselves (shared, recycled, translated).
WEAK_KINDS: frozenset[str] = frozenset({"ip"})
#: Strong kinds that merge on a shared value but never veto a lower-ranked match (#4229): each source
#: sees its own subset of a machine's adapters (the wireless one, a sibling, a dock), so two MAC lists
#: with no value in common are no proof of two machines, the way two different serials are.
MERGE_ONLY_KINDS: frozenset[str] = frozenset({"mac"})
#: Kinds naming exactly one machine: two groups holding different values are two machines, so a
#: merge-only kind shared by them is a possible match, never a merge (#5617), whatever the key order.
DEVICE_ID_KINDS: tuple[str, ...] = ("serial", "device_id")
#: Kinds of a machine's own hardware or enrolment (#6616): two things sharing a value stay possible matches
#: even when one source lists both ids (a re-enrolled laptop), which a shared hostname never proves.
MACHINE_KINDS: tuple[str, ...] = (*DEVICE_ID_KINDS, "mac")
#: Device ids that name no machine (an unjoined Entra device answers the null GUID): never a possible match.
NO_DEVICE_IDS: frozenset[str] = frozenset({"00000000-0000-0000-0000-000000000000"})
#: The link an OpenAEV asset holds to the EDR record it was read from (#6627): the EDR's machine id. Never a merge
#: key: it only brings the asset along when that EDR record is part of a :func:`replacement_chain`.
EDR_REFERENCE = "edr_reference"
#: A record's own id its source repeated where the device id belongs (#7442: Intune answers it as ``azureADDeviceId``
#: for some devices), and the copies of it other sources hold. It names that record, so those are one thing; it says
#: nothing of the directory's device id, which stays unknown, so it never tells two things apart.
OWN_RECORD_ID = "own_record_id"
#: Kinds two records of one replacement chain may not differ on (#6627): different values are two machines.
CHAIN_VETO_KINDS: tuple[str, ...] = ("serial", "cloud_resource_id")
#: Most possible matches one thing names per shared value (#5458, #6616): a VPN adapter's fixed MAC address or a
#: name can sit on thousands of machines.
MAX_VALUE_MATCHES = 10
#: ``reason`` of a possible match kept apart because one source lists both under different ids (#6616).
SAME_SOURCE = "same_source"
IDENTIFIER_KINDS: tuple[str, ...] = (*DEFAULT_KEY_ORDER, *sorted(WEAK_KINDS))
#: The key a website and a device can share by accident (#7272): only the first label of a full name.
SHORT_NAME = "hostname"
#: The category whose short name is a label of a public address, never the name of a machine (#7272).
WEB_APPLICATION = "web_application"
#: The category the inventory gives a record whose source states none: it says nothing of what the thing is.
UNTYPED_CATEGORY = "generic_asset"
#: Plain-language name of each kind, for the merge explanation.
KIND_LABELS: dict[str, str] = {
    "serial": "serial",
    "cloud_resource_id": "cloud resource id",
    "repository": "repository",
    "device_id": "device id",
    "mac": "MAC address",
    "fqdn": "FQDN",
    "hostname": "hostname",
    "ip": "IP address",
    "external_reference": "external reference",
    EDR_REFERENCE: "EDR record",
    OWN_RECORD_ID: "source record id",
    "name": "name",
    "cpe": "CPE",
    "product": "vendor and product",
    "platform_id": "platform id",
}

#: Serial numbers firmware writes when none was set: they name no machine.
_PLACEHOLDER_SERIALS: frozenset[str] = frozenset(
    {
        "",
        "0",
        "00000000",
        "0000000000",
        "1234567890",
        "123456789",
        "NA",
        "N/A",
        "NONE",
        "NULL",
        "UNKNOWN",
        "DEFAULT",
        "DEFAULTSTRING",
        "TOBEFILLEDBYOEM",
        "SYSTEMSERIALNUMBER",
        "CHASSISSERIALNUMBER",
        "NOTSPECIFIED",
        "NOTAPPLICABLE",
        "INVALID",
    }
)
_HEX = re.compile(r"^[0-9a-f]{12}$")
_SPACES = re.compile(r"[\s\-_.]+")
_HOST_LABEL = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
#: Apostrophes of every kind: a device name keeps them, the hostname derived from it drops them
#: (macOS: "Amani’s MacBook Pro" -> LocalHostName "Amanis-MacBook-Pro").
_APOSTROPHES = re.compile("['\u2018\u2019\u02bc\u0060\u00b4]")
#: Blanks and underscores, which a hostname spells as a hyphen.
_HOST_BLANKS = re.compile(r"[\s_]+")


def _serial(value: str) -> str:
    compact = _SPACES.sub("", value).upper()
    return "" if compact in _PLACEHOLDER_SERIALS or len(set(compact)) == 1 else compact


#: MAC prefixes of virtual interfaces (container bridges, hypervisors): the same value sits on many
#: machines, so it never names one and never merges two (Docker, VMware, VirtualBox, Hyper-V,
#: QEMU/KVM, Parallels, Xen).
_VIRTUAL_MAC_PREFIXES: tuple[str, ...] = (
    "0242",
    "005056",
    "000c29",
    "000569",
    "001c14",
    "080027",
    "0a0027",
    "00155d",
    "525400",
    "001c42",
    "00163e",
)


def _mac(value: str) -> str:
    digits = re.sub(r"[^0-9a-fA-F]", "", value).lower()
    if not _HEX.match(digits) or digits in ("000000000000", "ffffffffffff"):
        return ""
    if digits.startswith(_VIRTUAL_MAC_PREFIXES):
        return ""
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def _is_ip_shaped(name: str) -> bool:
    """An address, or a dotted value whose last label is all digits (RFC 3696: never a top-level label)."""
    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        return "." in name and name.rsplit(".", 1)[-1].isdigit()
    return True


def _fqdn(value: str) -> str:
    name = value.strip().lower().rstrip(".")
    if "." not in name or _is_ip_shaped(name):
        return ""
    return name if all(_HOST_LABEL.match(part) for part in name.split(".")) else ""


def split_host_name(value: str) -> tuple[str, str]:
    """``(first label, full name)`` of a dotted host name, ``(value, "")`` for any other name (#7272).

    A dot does not make a domain: ``sam.doe_AndroidForWork_11/2/2026`` is a display name, and read as a
    domain it would name the device ``sam``, like another machine. An underscore is accepted in the first
    label alone, as Windows accepts it in a computer name.
    """
    label, _, domain = value.partition(".")
    return (label, value) if domain and _fqdn(f"{label.replace('_', '-')}.{domain}") else (value, "")


def _hostname(value: str) -> str:
    name = value.strip().lower().rstrip(".")
    if "\\" in name:  # DOMAIN\HOST
        name = name.rsplit("\\", 1)[1]
    if _is_ip_shaped(name):  # an address is the weak ip key, never a hostname
        return ""
    name = split_host_name(name)[0]
    # A device name ("Amani’s MacBook Pro") and the hostname the OS derives from it
    # ("Amanis-MacBook-Pro") are one key: apostrophes dropped, blanks and underscores as hyphens.
    name = re.sub(r"-{2,}", "-", _HOST_BLANKS.sub("-", _APOSTROPHES.sub("", name))).strip("-")
    return name if _HOST_LABEL.match(name) and name not in ("localhost", "unknown") else ""


#: The host a bare ``owner/repo`` path names: the only one guessed, and only for two segments.
DEFAULT_REPOSITORY_HOST = BARE_REPOSITORY_HOST
_REPO_SEGMENT = re.compile(r"^[a-z0-9_.][a-z0-9_.-]{0,254}$")
_SSH_REMOTE = re.compile(r"^[a-z0-9_.-]+@([a-z0-9.-]+):(.+)$")


def _repository(value: str) -> str:
    """A code repository as ``host/owner/repo`` (GitLab ``host/group/subgroup/project``), or ``""``.

    Reads a web URL, a clone URL (``https``, ``ssh://``, ``git@host:path``) or a bare
    ``owner/repo``: lower-case, scheme, credentials, port, ``www.``, ``.git`` and the trailing
    ``/`` dropped, and a web sub-page (``/tree/main``, GitLab's ``/-/...``) cut. A bare path is
    read on :data:`DEFAULT_REPOSITORY_HOST` only with exactly two segments, so a GitLab
    ``group/subgroup/project`` without its host never takes a guessed one.
    """
    text = value.strip().lower()
    host = ""
    if ssh := _SSH_REMOTE.match(text):
        host, text = ssh.group(1), ssh.group(2)
    elif "://" in text:
        text = text.split("://", 1)[1]
        authority, _, text = text.partition("/")
        host = authority.rsplit("@", 1)[-1].split(":", 1)[0]
    text = text.split("?", 1)[0].split("#", 1)[0].strip("/")
    parts = [p for p in text.split("/") if p]
    if not host and parts and "." in parts[0] and len(parts) >= 3:
        host, parts = parts[0], parts[1:]  # github.com/owner/repo without a scheme
    if "-" in parts:  # GitLab web sub-page: /group/project/-/tree/main
        parts = parts[: parts.index("-")]
    host = host.removeprefix("www.")
    if not host:
        if len(parts) != 2:
            return ""
        host = DEFAULT_REPOSITORY_HOST
    elif host == DEFAULT_REPOSITORY_HOST:
        parts = parts[:2]  # github.com/owner/repo/tree/main, /pulls, ...
    if parts:
        parts[-1] = parts[-1].removesuffix(".git")
    if len(parts) < 2 or not all(_REPO_SEGMENT.match(p) and p not in (".", "..") for p in parts):
        return ""
    if not _fqdn(host) and host != "localhost":
        return ""
    return "/".join([host, *parts])


def _ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return ""
    return "" if address.is_loopback or address.is_unspecified or address.is_link_local else address.compressed


def _plain(value: str) -> str:
    return value.strip().lower()


def _device_id(value: str) -> str:
    """A device id, or ``""`` for the all-zero one (#6627): an unjoined device answers it, so it names no machine."""
    key = _plain(value)
    return "" if not key.strip("0-{}") else key


_NORMALIZERS: dict[str, Callable[[str], str]] = {
    "serial": _serial,
    "mac": _mac,
    "fqdn": _fqdn,
    "hostname": _hostname,
    "ip": _ip,
    "repository": _repository,
    "device_id": _device_id,
}


def normalize_identifier(kind: str, value: Any) -> str:
    """*value* of identifier *kind* in its comparable form, or ``""`` when it names nothing."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return _NORMALIZERS.get(kind, _plain)(text)[:300]


# ── Records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RecordRef:
    """A record's address: the source it comes from and its id there."""

    source: str
    external_id: str

    def label(self) -> str:
        return f"{self.source}:{self.external_id}"


@dataclass
class SourceRecord:
    """What one source says about one thing.

    ``identifiers`` maps a kind (:data:`IDENTIFIER_KINDS`, or a section's own
    kinds) to its raw values; ``fields`` holds the attributes as the source
    sends them; ``software`` the software it reports on the thing.
    """

    source: str
    external_id: str
    identifiers: dict[str, list[str]] = field(default_factory=dict)
    fields: dict[str, Any] = field(default_factory=dict)
    software: list[dict[str, Any]] = field(default_factory=list)
    last_seen: datetime | None = None
    #: When the source first saw it (#6627), ``None`` when the source does not say.
    first_seen: datetime | None = None

    def __post_init__(self) -> None:
        self.source = (self.source or "").strip().lower() or "manual"
        self.external_id = str(self.external_id or "").strip()

    @property
    def ref(self) -> RecordRef:
        return RecordRef(self.source, self.external_id)

    @property
    def category(self) -> str:
        """What the source itself says the thing is, ``""`` when it says nothing (:data:`UNTYPED_CATEGORY`)."""
        value = str(self.fields.get("category") or "").strip().lower()
        return "" if value == UNTYPED_CATEGORY else value

    def keys(self, kind: str) -> set[str]:
        values = self.identifiers.get(kind) or []
        if isinstance(values, str):
            values = [values]
        return {key for key in (normalize_identifier(kind, v) for v in values) if key}


@dataclass
class Canonical:
    """One real thing: its records, why they were merged, and the weak matches left apart."""

    id: str
    records: list[SourceRecord]
    #: How each record after the first joined: ``{"record", "kind", "value"}``, or kind ``manual``.
    merged_on: list[dict[str, str]] = field(default_factory=list)
    #: Matches with other canonical things, never merged: ``{"kind", "value", "with"}``, one per other thing,
    #: kind and value, plus ``reason`` (:data:`SAME_SOURCE`) when one source lists both under different ids.
    possible_matches: list[dict[str, str]] = field(default_factory=list)

    @property
    def sources(self) -> list[str]:
        return sorted({r.source for r in self.records})

    def explanation(self) -> str:
        """``merged on serial`` / ``merged on serial and hostname`` / ``merged by an administrator`` / ``one source``."""
        kinds = list(dict.fromkeys(m["kind"] for m in self.merged_on))
        if not kinds:
            return "one source"
        keys = [KIND_LABELS.get(k, k) for k in kinds if k != "manual"]
        manual = "manual" in kinds
        if not keys:
            return "merged by an administrator"
        return "merged on " + " and ".join(keys) + (" and by an administrator" if manual else "")


@dataclass(frozen=True)
class Decisions:
    """An administrator's merge and split decisions, applied over the keys."""

    #: Groups of records that are one thing whatever their keys say.
    merges: tuple[frozenset[RecordRef], ...] = ()
    #: Pairs of records that are never one thing.
    splits: frozenset[frozenset[RecordRef]] = frozenset()


def split_pairs[K: Hashable](things: Mapping[K, Iterable[RecordRef]], decisions: Decisions | None) -> dict[K, set[K]]:
    """Each of *things* (key -> its records) with the others an administrator split it from (#6616).

    One split between any record of each is enough, as in :func:`match_records`. A thing with no split is absent.
    """
    apart: dict[K, set[K]] = {}
    if decisions is None or not decisions.splits:
        return apart
    holder = {ref: key for key, refs in things.items() for ref in refs}
    for pair in decisions.splits:
        held = {holder[ref] for ref in pair if ref in holder}
        for key in held:
            if len(held) > 1:
                apart.setdefault(key, set()).update(held - {key})
    return apart


def host_names(name: Any, hostnames: Any) -> set[str]:
    """The host names a record goes by: its *name* and its *hostnames*, normalised as identity does (#6616)."""
    return {key for value in (name, *_as_list(hostnames)) if (key := normalize_identifier("hostname", value))}


def _picked_matches(
    holders: Sequence[int], names: Mapping[int, set[str]], apart: Mapping[int, set[int]]
) -> dict[int, list[int]]:
    """For each of the *holders* of one value, the others it names: at most :data:`MAX_VALUE_MATCHES`.

    Those sharing one of its *names* first, then the first *holders* in order, never one it is split from.
    Every scan stops at the bound, so the cost is linear in the holders.
    """
    by_name: dict[str, list[int]] = {}
    order = {holder: n for n, holder in enumerate(holders)}
    for holder in holders:
        for name in names[holder]:
            by_name.setdefault(name, []).append(holder)
    out: dict[int, list[int]] = {}
    for here in holders:
        skip = {here} | apart.get(here, set())
        same: set[int] = set()
        for name in names[here]:
            same.update(islice((h for h in by_name[name] if h not in skip), MAX_VALUE_MATCHES))
        picked = sorted(same, key=order.__getitem__)[:MAX_VALUE_MATCHES]
        skip |= same
        picked += islice((h for h in holders if h not in skip), MAX_VALUE_MATCHES - len(picked))
        out[here] = picked
    return out


def _cross_matches(
    here: Iterable[int], there: Iterable[int], sources: Mapping[int, frozenset[str]], apart: Mapping[int, set[int]]
) -> Iterator[tuple[int, int]]:
    """``(thing, other)`` for each thing of *here* and at most :data:`MAX_VALUE_MATCHES` of *there*, in order (#7272).

    Never two things one source lists, nor a pair an administrator split. *there* is grouped by its sources, so
    the cost is linear in the things whatever the name they share.
    """
    listed = list(dict.fromkeys(there))
    order = {thing: n for n, thing in enumerate(listed)}
    by_sources: dict[frozenset[str], list[int]] = {}
    for thing in listed:
        by_sources.setdefault(sources[thing], []).append(thing)
    for thing in dict.fromkeys(here):
        pools = [held for listed_by, held in by_sources.items() if not listed_by & sources[thing]]
        skip = {thing} | apart.get(thing, set())
        others = (other for other in merge(*pools, key=order.__getitem__) if other not in skip)
        yield from ((thing, other) for other in islice(others, MAX_VALUE_MATCHES))


def _in_turn(records: Iterable[SourceRecord]) -> list[tuple[datetime, datetime, SourceRecord]]:
    """``(first seen, last seen, record)`` in the order their source saw them; missing or contradicting dates: left out."""
    dated = [
        (r.first_seen, r.last_seen, r) for r in records if r.first_seen and r.last_seen and r.first_seen <= r.last_seen
    ]
    return sorted(dated, key=lambda d: (d[0], d[1], d[2].external_id))


def is_edr(source: str) -> bool:
    """Whether *source* is an EDR (:data:`BUILTIN_SOURCE_CLASSES`)."""
    return source in EDR_SOURCES


def _references_edr_records(source: str) -> bool:
    """Whether an asset of *source* names the EDR record of its machine, as the source catalog declares."""
    entry = BY_KEY.get(source)
    return entry is not None and entry.references_edr_records


def replacement_chain(records: Sequence[SourceRecord]) -> bool:
    """Whether *records*, all of one EDR and one device id, are one computer recorded again and again (#6627, pure).

    Compared together: every record has its first and last report, and each one's last is at or before the next
    one's first. A missing date or any overlap (two live clones of one image) answers ``False``.
    """
    chain = _in_turn(records)
    return len(chain) == len(records) > 1 and all(last <= first for (_f, last, _r), (first, _l, _n) in pairwise(chain))


def replaced_refs(records: Sequence[SourceRecord]) -> set[RecordRef]:
    """Of the records of ONE thing, those a later record replaced (#6627, pure).

    An EDR record whose last report is at or before the first report of another record of the same EDR, and the
    OpenAEV asset that references such a record. Read on the thing as it is, so an administrator's merge of
    records that followed each other answers the same as a chain. Their software and state are out of date, and
    their fields only stand where no current record says anything.
    """
    by_source: dict[str, list[SourceRecord]] = {}
    for record in records:
        if is_edr(record.source):
            by_source.setdefault(record.source, []).append(record)
    out: set[RecordRef] = set()
    for listed in by_source.values():
        chain = _in_turn(listed)
        for n, (_first, last, record) in enumerate(chain):
            if any(last <= later for later, _l, _r in chain[n + 1 :]):
                out.add(record.ref)
    if not out:
        return out
    gone = {normalize_identifier(EDR_REFERENCE, ref.external_id) for ref in out}
    return out | {r.ref for r in records if _references_edr_records(r.source) and r.keys(EDR_REFERENCE) & gone}


def repeats_own_id(source: Any, external_id: Any, device_id: Any) -> bool:
    """Whether *device_id* is only the id *source* gave its own record (#7442, pure).

    A person or a file picks the ids of its rows, so a row typed or imported with a real device id as its id keeps it.
    """
    key = normalize_identifier("device_id", device_id)
    given = str(source or "manual").strip().lower() or "manual"
    return bool(key) and given not in HAND_SOURCES and key == normalize_identifier("device_id", external_id)


def own_record_ids(records: Iterable[SourceRecord]) -> set[str]:
    """The device ids of *records* that are in fact the id of one of them (#7442, pure): see :data:`OWN_RECORD_ID`.

    Read on the ids alone, so a copy is recognised whether or not the record it copies still repeats its id.
    """
    known: set[str] = set()
    ids: set[str] = set()
    asked: set[str] = set()
    for record in records:
        known |= record.keys(OWN_RECORD_ID)
        asked |= record.keys("device_id")
        if record.source not in HAND_SOURCES:
            ids.add(normalize_identifier("device_id", record.external_id))
    return known | (asked & ids)


def own_ids_apart(records: Sequence[SourceRecord]) -> list[SourceRecord]:
    """*records* with each device id of :func:`own_record_ids` held as :data:`OWN_RECORD_ID` instead (#7442, pure)."""
    own = own_record_ids(records)
    if not own:
        return list(records)
    out: list[SourceRecord] = []
    for record in records:
        held = record.keys("device_id") & own
        if not held:
            out.append(record)
            continue
        ids = {kind: _as_list(values) for kind, values in record.identifiers.items()}
        ids["device_id"] = [v for v in ids["device_id"] if normalize_identifier("device_id", v) not in held]
        ids[OWN_RECORD_ID] = sorted(held | record.keys(OWN_RECORD_ID))
        fields = dict(record.fields)
        if normalize_identifier("device_id", fields.get("device_id")) in held:
            fields["device_id"] = ""
        out.append(replace(record, identifiers=ids, fields=fields))
    return out


def canonical_id(refs: Iterable[RecordRef]) -> str:
    """A stable id for a set of records: the same records give the same id, whatever their order."""
    first = min(refs, key=lambda r: (r.source, r.external_id))
    return hashlib.sha256(first.label().encode()).hexdigest()[:32]


def _copy_refs(record: SourceRecord) -> set[tuple[str, str]]:
    """*record*'s source and id when it repeats the own id of another record (:data:`OWN_RECORD_ID`), else empty."""
    own = record.keys(OWN_RECORD_ID)
    if not own or normalize_identifier("device_id", record.external_id) in own:
        return set()
    return {(record.source, record.external_id)}


class _Groups:
    """Union-find over record indexes, each group knowing its keys, sources and members."""

    def __init__(self, records: Sequence[SourceRecord], kinds: Sequence[str]) -> None:
        self.parent = list(range(len(records)))
        self.members: dict[int, list[int]] = {i: [i] for i in range(len(records))}
        self.keys: dict[int, dict[str, set[str]]] = {
            i: {kind: r.keys(kind) for kind in kinds} for i, r in enumerate(records)
        }
        self.ids: dict[int, dict[str, set[str]]] = {i: {r.source: {r.external_id}} for i, r in enumerate(records)}
        #: Of those ids, the records that repeat another record's own id (#7442): copies of what that source says.
        self.copies: dict[int, set[tuple[str, str]]] = {i: _copy_refs(r) for i, r in enumerate(records)}
        #: The categories the records themselves state, never the one the merged thing shows (#7272).
        self.categories: dict[int, set[str]] = {i: {r.category} - {""} for i, r in enumerate(records)}

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int) -> int:
        ra, rb = sorted((self.find(a), self.find(b)))
        if ra == rb:
            return ra
        self.parent[rb] = ra
        self.members[ra] += self.members.pop(rb)
        for kind, values in self.keys.pop(rb).items():
            self.keys[ra][kind] |= values
        for source, ids in self.ids.pop(rb).items():
            self.ids[ra].setdefault(source, set()).update(ids)
        self.copies[ra] |= self.copies.pop(rb)
        self.categories[ra] |= self.categories.pop(rb)
        return ra


def told_apart(
    mine: Mapping[str, set[str]],
    theirs: Mapping[str, set[str]],
    kind: str,
    key_order: Sequence[str] = DEFAULT_KEY_ORDER,
) -> bool:
    """Whether two things sharing a *kind* value are two all the same, by their more reliable keys (pure).

    *mine* and *theirs* are their normalised keys per kind. One source listing both, and what an administrator
    decided, are told elsewhere.
    """
    for higher in key_order[: key_order.index(kind)]:
        if higher in MERGE_ONLY_KINDS:
            continue  # a partial list: merges on a shared value, never vetoes (#4229)
        held, other = mine.get(higher), theirs.get(higher)
        if held and other and not (held & other):
            return True
    if kind in MERGE_ONLY_KINDS:
        # #5617: a shared MAC never joins two groups that each hold a device id of their own (two
        # machines behind one dock or adapter): a device id is one machine, whatever its rank.
        for higher in DEVICE_ID_KINDS:
            held, other = mine.get(higher), theirs.get(higher)
            if held and other and not (held & other):
                return True
    return False


def device_id_unknown(mine: Mapping[str, set[str]], theirs: Mapping[str, set[str]]) -> bool:
    """Whether two things were both given a device id and that of one is only a record's own id (#7442, pure).

    Nothing then says they differ, nor that they are one: a shared name or MAC address alone proves neither.
    """
    given = [(held.get("device_id"), held.get(OWN_RECORD_ID)) for held in (mine, theirs)]
    return all(real or own for real, own in given) and any(own and not real for real, own in given)


def _chains(records: Sequence[SourceRecord], ordered: Sequence[int]) -> list[tuple[str, list[int], dict[int, str]]]:
    """Per device id an EDR recorded in turn (#6627): the id, every record holding it, the OpenAEV assets linked to it.

    Every EDR that lists the id more than once must list it in turn: live clones seen by any of them leave the
    id alone. Linear in the records.
    """
    holders: dict[str, list[int]] = {}
    linked: dict[str, list[int]] = {}
    for i in ordered:
        for value in records[i].keys("device_id"):
            holders.setdefault(value, []).append(i)
        if _references_edr_records(records[i].source):
            for value in records[i].keys(EDR_REFERENCE):
                linked.setdefault(value, []).append(i)
    out: list[tuple[str, list[int], dict[int, str]]] = []
    for value, held in sorted(holders.items()):
        by_edr: dict[str, list[int]] = {}
        for i in held:
            if is_edr(records[i].source):
                by_edr.setdefault(records[i].source, []).append(i)
        repeated = [listed for listed in by_edr.values() if len(listed) > 1]
        if not repeated or not all(replacement_chain([records[i] for i in listed]) for listed in repeated):
            continue
        references: dict[int, str] = {}
        for n in (n for listed in repeated for n in listed):
            key = normalize_identifier(EDR_REFERENCE, records[n].external_id)
            references.update({i: key for i in linked.get(key, ()) if i not in held})
        out.append((value, held, references))
    return out


def _names_of_websites(
    records: Sequence[SourceRecord], ordered: Sequence[int]
) -> dict[str, tuple[list[int], list[int]]]:
    """Each short name a website shares with a record of another category (#7272): its websites, its other records."""
    held: dict[str, tuple[list[int], list[int]]] = {}
    typed: set[str] = set()
    for i in ordered:
        site = records[i].category == WEB_APPLICATION
        for name in records[i].keys(SHORT_NAME):
            held.setdefault(name, ([], []))[0 if site else 1].append(i)
            if records[i].category and not site:
                typed.add(name)
    return {name: sides for name, sides in held.items() if name in typed and sides[0]}


def match_records(
    records: Sequence[SourceRecord],
    *,
    key_order: Sequence[str] = DEFAULT_KEY_ORDER,
    weak_kinds: Iterable[str] = WEAK_KINDS,
    decisions: Decisions | None = None,
) -> list[Canonical]:
    """Group *records* into canonical things (deterministic, explained; see the module docstring).

    *key_order* is the configured list of strong kinds, most reliable first;
    a kind in *weak_kinds* only produces possible matches.
    """
    records = own_ids_apart(records)
    weak = [k for k in weak_kinds if k not in key_order]
    ordered = sorted(range(len(records)), key=lambda i: (records[i].source, records[i].external_id))
    compared = [*key_order, *weak, *CHAIN_VETO_KINDS, "device_id", OWN_RECORD_ID, "fqdn", SHORT_NAME]
    groups = _Groups(records, [*dict.fromkeys(compared)])
    index_of = {records[i].ref: i for i in ordered}
    position = {i: n for n, i in enumerate(ordered)}
    decisions = decisions or Decisions()
    #: Merge events in the order they happened; each names the first record of the group that joined.
    events: list[tuple[int, dict[str, str]]] = []

    def first(root: int) -> int:
        return min(groups.members[root], key=lambda m: position[m])

    def join(a: int, b: int, kind: str, value: str) -> None:
        later = max(groups.find(a), groups.find(b), key=lambda root: position[first(root)])
        joined = first(later)
        groups.union(a, b)
        events.append((joined, {"record": records[joined].ref.label(), "kind": kind, "value": value}))

    def split(a: int, b: int) -> bool:
        ra, rb = groups.find(a), groups.find(b)
        left = [records[i].ref for i in groups.members[ra]]
        right = [records[i].ref for i in groups.members[rb]]
        return any(frozenset((x, y)) in decisions.splits for x in left for y in right)

    def differ(ra: int, rb: int) -> bool:
        """Whether the groups *ra* and *rb* hold different serials or cloud resource ids (#6627)."""
        mine, theirs = groups.keys[ra], groups.keys[rb]
        return any(mine[k] and theirs[k] and not (mine[k] & theirs[k]) for k in CHAIN_VETO_KINDS)

    def same_source(ra: int, rb: int) -> bool:
        """Whether one source lists the groups *ra* and *rb* under two different ids.

        A copy of another record (#7442) next to a record of its own is no second machine: a platform fed with the
        two assets of one computer lists both.
        """
        for source, ids in groups.ids[ra].items():
            other = groups.ids[rb].get(source)
            if not other or source in HAND_SOURCES or ids & other:
                continue
            mine = {(source, i) in groups.copies[ra] for i in ids}
            if mine & {(source, i) in groups.copies[rb] for i in other}:
                return True
        return False

    def site_and_device(ra: int, rb: int) -> bool:
        """Whether one group is a website, the other something else, and no FQDN says they are one (#7272)."""
        kinds = groups.categories[ra], groups.categories[rb]
        if {WEB_APPLICATION} not in kinds or not all(kinds) or kinds[0] & kinds[1]:
            return False
        return not groups.keys[ra]["fqdn"] & groups.keys[rb]["fqdn"]

    def conflict(a: int, b: int, rank: int) -> str:
        """Why *a* and *b* are not one thing: ``source``, ``key`` or ``split``; empty when nothing says so."""
        ra, rb = groups.find(a), groups.find(b)
        if same_source(ra, rb):
            return "source"  # one source, two different ids: two things
        if told_apart(groups.keys[ra], groups.keys[rb], key_order[rank], key_order):
            return "key"  # a more reliable key says they differ
        if key_order[rank] == SHORT_NAME and site_and_device(ra, rb):
            return "key"
        return "split" if split(a, b) else ""

    def id_unknown(root: int) -> bool:
        """Whether the only device id the group *root* was given is a record's own id (#7442)."""
        return bool(groups.keys[root][OWN_RECORD_ID]) and not groups.keys[root]["device_id"]

    def id_refused(rank: int) -> bool:
        """Whether two different device ids refuse a match on the kind of *rank*: a lower key, or a MAC address."""
        kind = key_order[rank]
        return "device_id" in key_order and (kind in MERGE_ONLY_KINDS or "device_id" in key_order[:rank])

    def single_device(rank: int) -> set[str]:
        """The values of *rank* a group with no known device id holds and that name one device only (#7442).

        No source lists two things under the value, and nothing tells any two of its holders apart. Read before the
        value joins anything, so the answer never depends on the order of the records.
        """
        kind = key_order[rank]
        if not id_refused(rank):
            return set()
        asked = {v for i in ordered if id_unknown(groups.find(i)) for v in records[i].keys(kind)}
        holders: dict[str, dict[int, int]] = {}
        for i in ordered if asked else ():
            if records[i].category != WEB_APPLICATION:
                for v in records[i].keys(kind) & asked:
                    holders.setdefault(v, {}).setdefault(groups.find(i), i)
        out: set[str] = set()
        for v, held in holders.items():
            # Two rows a person typed under one name are two things here, though a key may join them.
            listed = [source for root in held for source in groups.ids[root] if source in HAND_SOURCES]
            things = list(held.values())
            if len(listed) == len(set(listed)) and not any(
                conflict(a, b, rank) for n, a in enumerate(things) for b in things[n + 1 :]
            ):
                out.add(v)
        return out

    def unproven(i: int, j: int, rank: int, value: str) -> bool:
        """Whether only a record's own id kept *i* and *j* apart and *value* does not prove them one (#7442).

        A name or a MAC address then has to name one device (*single*); a MAC address, which a dock or an adapter
        lends to the machines it serves (#5617), also has to come with a common host name.
        """
        ra, rb = groups.find(i), groups.find(j)
        mine, theirs = groups.keys[ra], groups.keys[rb]
        if not id_refused(rank) or not device_id_unknown(mine, theirs):
            return False
        if key_order[rank] in MERGE_ONLY_KINDS and not mine[SHORT_NAME] & theirs[SHORT_NAME]:
            return True
        return value not in single

    #: The values of the kind being compared that name one device only (:func:`single_device`).
    single: set[str] = set()
    #: Per strong kind, the matches a more reliable key refused (#4229): answered as possible matches.
    refused: dict[str, list[tuple[int, int, str]]] = {}
    #: Per machine kind and value, every record holding it (#6616): the possible matches are chosen among all of
    #: them once the groups are final, whatever refused the match, not among the first holder alone.
    holding: dict[str, dict[str, list[int]]] = {}

    def compare(i: int, j: int, rank: int, value: str) -> None:
        """Join the records *i* and *j*, which share *value*, unless something says they are two."""
        if j == i or groups.find(i) == groups.find(j):
            return
        kind = key_order[rank]
        why = conflict(i, j, rank) or ("key" if unproven(i, j, rank, value) else "")
        if why == "key" and kind not in MACHINE_KINDS:
            refused.setdefault(kind, []).append((i, j, value))
        if not why:
            join(i, j, kind, value)

    for group in decisions.merges:
        present = sorted(index_of[ref] for ref in group if ref in index_of)
        for i in present[1:]:
            if groups.find(i) != groups.find(present[0]):
                join(present[0], i, "manual", "")

    for value, held, linked in _chains(records, ordered) if "device_id" in key_order else ():
        members = sorted({groups.find(i) for i in (*held, *linked)}, key=lambda root: position[first(root)])
        pairs = [(a, b) for n, a in enumerate(members) for b in members[n + 1 :]]
        if any(split(a, b) or differ(a, b) for a, b in pairs):
            continue  # an administrator, a serial or a cloud resource id says they are two
        for i in held[1:]:
            if groups.find(i) != groups.find(held[0]):
                join(held[0], i, "device_id", value)
        for i, reference in linked.items():
            if groups.find(i) != groups.find(held[0]):
                join(held[0], i, EDR_REFERENCE, reference)

    #: Per short name a website shares with a device (#7272), its websites and its other records.
    shared = _names_of_websites(records, ordered) if SHORT_NAME in key_order else {}
    for rank, kind in enumerate(key_order):
        owner: dict[str, int] = {}
        single = single_device(rank)
        for i in ordered:
            # #7442: a record's own id and the copies of it are compared where a device id is, and join them alone.
            own = records[i].keys(OWN_RECORD_ID) if kind == "device_id" else set()
            for value in sorted(records[i].keys(kind) | own):
                if kind == SHORT_NAME and value in shared and records[i].category == WEB_APPLICATION:
                    continue  # compared below, once the other records of the name are matched
                if kind in MACHINE_KINDS and value not in NO_DEVICE_IDS:
                    holding.setdefault(kind, {}).setdefault(value, []).append(i)
                compare(i, owner.setdefault(value, i), rank, value)
        for value, (sites, others) in sorted(shared.items()) if kind == SHORT_NAME else ():
            by_fqdn: dict[str, int] = {}
            untyped: dict[int, int] = {}
            for i in others:
                for fqdn in records[i].keys("fqdn"):
                    by_fqdn.setdefault(fqdn, i)
                if groups.categories[groups.find(i)] <= {WEB_APPLICATION}:
                    untyped.setdefault(groups.find(i), i)
            nearest = [sites[0], *islice(untyped.values(), MAX_VALUE_MATCHES)]
            for i in sites:
                same = [by_fqdn[fqdn] for fqdn in sorted(records[i].keys("fqdn")) if fqdn in by_fqdn]
                for j in (*same, *nearest):
                    compare(i, j, rank, value)

    roots = sorted({groups.find(i) for i in range(len(records))})
    canon: dict[int, Canonical] = {}
    for root in roots:
        members = sorted(groups.members[root], key=lambda m: position[m])
        mine = set(members)
        canon[root] = Canonical(
            id=canonical_id(records[m].ref for m in members),
            records=[records[m] for m in members],
            merged_on=[event for joined, event in events if joined in mine],
        )

    apart = split_pairs({root: [r.ref for r in thing.records] for root, thing in canon.items()}, decisions)
    names: dict[int, set[str]] = {}
    for kind in key_order:
        for value, indexes in sorted(holding.get(kind, {}).items()):
            holders = sorted({groups.find(i) for i in indexes}, key=lambda root: position[first(root)])
            if len(holders) < 2:
                continue
            for root in holders:
                if root not in names:
                    names[root] = {
                        name
                        for r in canon[root].records
                        for name in host_names(r.fields.get("name"), r.identifiers.get("hostname"))
                    }
            for here, others in _picked_matches(holders, names, apart).items():
                for there in others:
                    hint = {"kind": kind, "value": value, "with": canon[there].id}
                    if same_source(here, there):
                        hint["reason"] = SAME_SOURCE
                    canon[here].possible_matches.append(hint)
        hints: list[tuple[int, int, str]] = []
        for i, j, value in refused.get(kind, ()):
            ra, rb = groups.find(i), groups.find(j)
            if ra != rb and rb not in apart.get(ra, ()):
                hints += [(ra, rb, value), (rb, ra, value)]
        for value, sides in sorted(shared.items()) if kind == SHORT_NAME else ():
            # Chosen among every website and every other record of the name, whichever was compared first.
            left, right = ([groups.find(i) for i in side] for side in sides)
            listed_by = {root: frozenset(groups.ids[root]) - HAND_SOURCES for root in (*left, *right)}
            for one, other in ((left, right), (right, left)):
                hints += [(a, b, value) for a, b in _cross_matches(one, other, listed_by, apart)]
        named: dict[tuple[int, str], set[int]] = {}
        for here, there, value in hints:
            known = named.setdefault((here, value), set())
            if there not in known and len(known) < MAX_VALUE_MATCHES:
                known.add(there)
                canon[here].possible_matches.append({"kind": kind, "value": value, "with": canon[there].id})

    for kind in weak:
        seen: dict[str, int] = {}
        for i in ordered:
            for value in sorted(records[i].keys(kind)):
                j = seen.setdefault(value, i)
                ra, rb = groups.find(i), groups.find(j)
                if ra == rb or rb in apart.get(ra, ()):
                    continue
                for here, there in ((ra, rb), (rb, ra)):
                    hint = {"kind": kind, "value": value, "with": canon[there].id}
                    if hint not in canon[here].possible_matches:
                        canon[here].possible_matches.append(hint)

    return sorted(canon.values(), key=lambda c: (c.records[0].source, c.records[0].external_id))


# ── Fields: provenance and precedence ─────────────────────────────────

#: The class a source falls in when nothing names it: a person, an agent, a suite platform, else ``other``.
HAND_CLASS = "hand"
AGENT_CLASS = "agent"
OTHER_CLASS = "other"
#: Any source an order does not name; the place it holds is always the last.
_ANY = "*"
#: Field -> the place of each class among those whose value wins, 1 the most trusted. ``mdm`` and ``edr`` are the
#: classes an endpoint manager or an EDR source is registered under. A source ranked under its own key declares its
#: places in the source catalog (``InventorySource.ranks``), between these.
CLASS_RANKS: dict[str, dict[str, int]] = {
    "os_family": {"mdm": 1, "edr": 2, HAND_CLASS: 4},
    "os_version": {"mdm": 1, "edr": 2, HAND_CLASS: 4},
    "os_build": {"mdm": 1, "edr": 2, HAND_CLASS: 4},
    "software": {"mdm": 1, "edr": 2},
    "criticality": {HAND_CLASS: 2},
    "internet_facing": {HAND_CLASS: 3},
    "category": {HAND_CLASS: 1, "mdm": 5, "edr": 6},
    "subcategory": {HAND_CLASS: 1, "mdm": 5, "edr": 6},
    #: The asset owner (#5583): the accountable person or group, informational (routing reads the CTEM owner).
    "asset_owner": {HAND_CLASS: 1},
    #: The device user (#5583): an endpoint manager's primary user before the account an EDR saw logged on (#4911).
    "device_user": {"mdm": 1, "edr": 2},
}
#: The same by subcategory (#2703): the source control system is the authority on a code repository's visibility
#: and archival, so its public or archived wins over a scan's "no".
SUBCATEGORY_CLASS_RANKS: dict[str, dict[str, dict[str, int]]] = {
    "code_repository": {"internet_facing": {"scm": 1, HAND_CLASS: 2}, "status": {"scm": 1, HAND_CLASS: 2}},
}


def _precedence(field_key: str, classes: Mapping[str, int]) -> tuple[str, ...]:
    """The order of *field_key*: its *classes* and the sources the catalog ranks for it, then any other source."""
    ranks = {**classes, **{s.key: s.ranks[field_key] for s in INVENTORY_SOURCES if field_key in s.ranks}}
    return (*sorted(ranks, key=ranks.__getitem__), _ANY)


#: Default precedence per field, by source class then source name; ``*`` is any other source.
DEFAULT_PRECEDENCE: dict[str, tuple[str, ...]] = {
    name: _precedence(name, classes) for name, classes in CLASS_RANKS.items()
}
#: The class each endpoint source is registered under (#1251): what ``DEFAULT_PRECEDENCE`` ranks.
BUILTIN_SOURCE_CLASSES: dict[str, str] = {s.key: s.source_class for s in INVENTORY_SOURCES if s.source_class}
#: Precedence of a field not listed above: a person first, then the suite, then anything.
FALLBACK_PRECEDENCE: tuple[str, ...] = _precedence(_ANY, {HAND_CLASS: 1})
#: Default precedence by subcategory, over :data:`DEFAULT_PRECEDENCE` (#2703).
SUBCATEGORY_PRECEDENCE: dict[str, dict[str, tuple[str, ...]]] = {
    kind: {name: _precedence(f"{kind}/{name}", classes) for name, classes in fields.items()}
    for kind, fields in SUBCATEGORY_CLASS_RANKS.items()
}
#: Fields a person sets on a synced thing (local enrichment, #1134): a hand record's value wins; without one, the
#: value kept on the synced record is shown (#1367: the person's edit of a synced asset lives there).
#: ``asset_owner`` is one (#4129, #5583): a person names the owner of a synced asset, and no source's precedence hides it.
DEFAULT_LOCAL_FIELDS: frozenset[str] = frozenset(
    {"environment", "group", "description", "business_service", "asset_owner"}
)
#: What a record says of its own state (#6627): a replaced record's is never the thing's.
STATE_FIELDS: frozenset[str] = frozenset(
    {"status", "sensor_status", "sensor_active_at", "sensor_returned_at", "first_seen", "last_seen"}
)
#: Values that say nothing: never shown over a value another source knows.
_EMPTY: tuple[Any, ...] = (None, "", "unknown", [], {})


#: The sources ranked as an EDR.
EDR_SOURCES: tuple[str, ...] = tuple(sorted(s for s, cls in BUILTIN_SOURCE_CLASSES.items() if cls == "edr"))


def source_class(source: str, classes: Mapping[str, str] | None = None) -> str:
    """The class *source* falls in: the configured one, else hand, agent, the platform's own name, else other."""
    source = (source or "").strip().lower()
    if classes and source in classes:
        return classes[source]
    if source in BUILTIN_SOURCE_CLASSES:
        return BUILTIN_SOURCE_CLASSES[source]
    if source in HAND_SOURCES:
        return HAND_CLASS
    if source.startswith("agent:"):
        return AGENT_CLASS
    if source in PLATFORM_SOURCES:
        return source
    return OTHER_CLASS


def _rank(source: str, order: Sequence[str], classes: Mapping[str, str] | None) -> int:
    cls = source_class(source, classes)
    for position, entry in enumerate(order):
        if entry in (source, cls):
            return position
    return order.index("*") if "*" in order else len(order)


@dataclass
class FieldValue:
    """A field of a canonical thing: the value shown, who set it, and every source's value."""

    value: Any
    source: str
    external_id: str
    candidates: list[dict[str, Any]]
    #: Where a derived criticality comes from (#7321); ``None`` for a value its source states.
    derived: Mapping[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "source": self.source,
            "external_id": self.external_id,
            "candidates": self.candidates,
            **({"derived": dict(self.derived)} if self.derived else {}),
        }


def _level_rank(value: Any) -> int:
    return ASSET_CRITICALITIES.index(value) if value in ASSET_CRITICALITIES else -1


def _raising_record(
    records: Sequence[SourceRecord],
    settled: tuple[SourceRecord, Any],
    replaced: Collection[RecordRef],
    classes: Mapping[str, str] | None,
) -> SourceRecord | None:
    """The record of *records* whose derived criticality is shown over the *settled* one (#7321), else ``None``.

    *settled* is the record and level the precedence picks among what sources state. A person's level that settled it
    stands; else a strictly higher derived one is shown, so a derived level never lowers another, and a person's
    level a source outranks never hides the one that source derives (#7355).
    """
    best, level = settled
    known = level not in _EMPTY
    if known and source_class(best.source, classes) == HAND_CLASS:
        return None
    offers = [
        r
        for r in records
        if r.fields.get(CRITICALITY_DERIVED)
        and not (known and r.ref in replaced)
        and _level_rank(r.fields.get("criticality")) > _level_rank(level if known else "unknown")
    ]
    return min(
        offers,
        key=lambda r: (
            r.ref in replaced,
            -_level_rank(r.fields["criticality"]),
            -(r.last_seen.timestamp() if r.last_seen else 0.0),
            r.source,
            r.external_id,
        ),
        default=None,
    )


def _person_apart(records: Sequence[SourceRecord]) -> list[SourceRecord]:
    """*records* with what a person typed on a synced one as a hand record of its own (#7355).

    The synced record is left with what its source sends, so the precedence weighs the two as it does two records.
    """
    out: list[SourceRecord] = []
    for record in records:
        held = record.fields.get(SET_BY_PERSON)
        if not held:
            out.append(record)
            continue
        sent = {k: v for k, v in record.fields.items() if k != SET_BY_PERSON}
        hand: dict[str, Any] = {}
        if held.get("criticality") not in _EMPTY:
            hand["criticality"] = held["criticality"]
            sent["criticality"] = held.get("source_criticality") or "unknown"
            sent.pop(CRITICALITY_DERIVED, None)
            if held.get("source_derived"):
                sent[CRITICALITY_DERIVED] = held["source_derived"]
        if held.get("tags"):
            # The person's value is the row's (the source's tags and the ones added); the source keeps what it sends.
            hand["tags"] = sent.get("tags") or held["tags"]
            sent["tags"] = [t for t in sent.get("tags") or [] if t not in held["tags"]]
        out.append(replace(record, fields=sent))
        out.append(
            SourceRecord(source="manual", external_id=record.external_id, fields=hand, last_seen=record.last_seen)
        )
    return out


def _without_guesses(records: Sequence[SourceRecord]) -> list[SourceRecord]:
    """*records* without the subcategories guessed from a platform that another record states otherwise (#7380).

    A guess ("Windows" read as a workstation, a Windows Server included) only gives way to a subcategory of its
    own category, so the category and the subcategory shown still fit together.
    """

    def category(record: SourceRecord) -> str | None:
        return ASSET_SUBCATEGORIES.get(str(record.fields["subcategory"] or "").strip().lower())

    stated = {category(r) for r in records if not r.fields.get(SUBCATEGORY_GUESSED)}
    return [r for r in records if not r.fields.get(SUBCATEGORY_GUESSED) or category(r) not in stated]


def resolve_fields(
    records: Sequence[SourceRecord],
    *,
    precedence: Mapping[str, Sequence[str]] | None = None,
    source_classes: Mapping[str, str] | None = None,
    local_fields: Iterable[str] = DEFAULT_LOCAL_FIELDS,
) -> dict[str, FieldValue]:
    """Each field of *records* with the value its precedence picks and every source's value.

    *precedence* overrides :data:`DEFAULT_PRECEDENCE` field by field, on top of
    :data:`SUBCATEGORY_PRECEDENCE` for the subcategory the records resolve to. A value
    that says nothing (empty, ``unknown``) never wins over one that does; a
    field of *local_fields* is taken from hand sources first; when no hand
    record carries a value, from the other records, where a person's local
    enrichment of a synced row is kept (#1134, #1367). Ties go to the
    most recently seen record, then to the source name, so the answer never
    depends on the records' order. A record another one replaced (:func:`replaced_refs`, #6627)
    only gives a value no current record knows, and never its state (:data:`STATE_FIELDS`).

    A derived criticality (#7321) is no statement of its source: the stated levels are settled first, then the
    derived one is shown over them when it is higher and a person's level did not settle it
    (:func:`_raising_record`). An order *precedence* gives for the criticality is followed as it is, derived or not.

    A subcategory guessed from the platform (#7380) gives way to one another source states
    (:func:`_without_guesses`), unless *precedence* orders the subcategory.
    """
    replaced = replaced_refs(records)
    records = _person_apart(records)
    table = {**DEFAULT_PRECEDENCE, **(precedence or {})}
    local = set(local_fields)
    # The subcategory is resolved first: its default precedence may differ (a code repository, #2703).
    names = sorted({name for r in records for name in r.fields}, key=lambda n: (n != "subcategory", n))
    resolved: dict[str, FieldValue] = {}
    for name in names:
        if name in (CRITICALITY_DERIVED, SUBCATEGORY_GUESSED, SERVER_FROM_OS):
            continue  # says how the value it goes with was found, never shown by itself
        if name != "subcategory" and "subcategory" in resolved:
            kind = str(resolved["subcategory"].value or "").strip().lower()
            table = {**DEFAULT_PRECEDENCE, **SUBCATEGORY_PRECEDENCE.get(kind, {}), **(precedence or {})}
        order = tuple(table.get(name, FALLBACK_PRECEDENCE))
        offers = [r for r in records if name in r.fields]
        if name in local:
            hand = [r for r in offers if source_class(r.source, source_classes) == HAND_CLASS]
            if any(r.fields[name] not in _EMPTY for r in hand):
                offers = hand
        candidates = [
            {"source": r.source, "external_id": r.external_id, "value": r.fields[name]}
            for r in sorted(offers, key=lambda r: (r.source, r.external_id))
        ]
        weighed = name == "criticality" and name not in (precedence or {})
        said = {r.ref: stated_criticality(r.fields) if weighed else r.fields[name] for r in offers}
        if name in STATE_FIELDS:
            offers = [r for r in offers if r.ref not in replaced]
        known = [r for r in offers if said[r.ref] not in _EMPTY]
        if name == "subcategory" and name not in (precedence or {}):
            known = _without_guesses(known)
        pool = known or offers
        if not pool:
            continue
        best = min(
            pool,
            key=lambda r: (
                r.ref in replaced,
                _rank(r.source, order, source_classes),
                -(r.last_seen.timestamp() if r.last_seen else 0.0),
                r.source,
                r.external_id,
            ),
        )
        value = said[best.ref]
        if weighed and (raising := _raising_record(offers, (best, value), replaced, source_classes)) is not None:
            best, value = raising, raising.fields[name]
        origin = best.fields.get(CRITICALITY_DERIVED) if name == "criticality" else None
        # A derived record can win on the level it declares: that one is not derived.
        derived = origin if origin and value == best.fields[name] else None
        resolved[name] = FieldValue(value, best.source, best.external_id, candidates, derived)
    return resolved


# ── Software ──────────────────────────────────────────────────────────

UNKNOWN_VERSION = "unknown"


def _spelling(current: str, other: str) -> str:
    """Of two spellings of one name, the cased one ("Chrome" over "chrome"), else the first in order."""
    if not current:
        return other
    if not other:
        return current
    return min(current, other, key=lambda s: (-sum(c.isupper() for c in s), s))


def _software_key(entry: Mapping[str, Any]) -> tuple[str, str, str] | None:
    product = _SPACES.sub(" ", str(entry.get("product") or "")).strip().casefold()
    if not product:
        return None
    vendor = _SPACES.sub(" ", str(entry.get("vendor") or "")).strip().casefold()
    version = str(entry.get("version") or "").strip() or UNKNOWN_VERSION
    return vendor, product, version.casefold()


def manifest_paths(value: Any) -> list[str]:
    """The manifest paths of a software entry (#4827): one per line of a text, or a list's items."""
    items = value.splitlines() if isinstance(value, str) else value if isinstance(value, (list, tuple)) else ()
    return list(dict.fromkeys(p for p in (str(i or "").strip() for i in items) if p))


def merge_software(records: Sequence[SourceRecord]) -> list[dict[str, Any]]:
    """The software of *records*: one entry per vendor, product and version, its sources and seen dates.

    The first source (by name) supplies the display spelling; CPE, PURL,
    install date and the bundling component (``bundled_in``, an SBOM's nesting)
    are filled from the first source that knows them; ``depends_on`` (``product
    version`` labels, an SBOM's dependencies) is the union of the sources; ``first_seen``
    is the earliest and ``last_seen`` the latest any source reported.

    A Store package reported with its signing certificate as publisher and its package identity as
    name (#4148) is read as the readable pair (``software_names.normalize_software``); the strings
    the source reported are kept as ``raw_vendor`` and ``raw_product``. A product reported with a
    trailing ``version <x.y.z>`` (#5870) is read without it, that version standing in when the
    source gave none.
    """
    from app.services.software_names import normalize_software, version_suffix

    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in sorted(records, key=lambda r: (r.source, r.external_id)):
        for reported in record.software:
            # The certificate pair as reported when kept (#4244), so a rebuild applies a newer readable name.
            kept_raw = bool(reported.get("raw_vendor") and reported.get("raw_product"))
            named = normalize_software(
                reported.get("raw_vendor") if kept_raw else reported.get("vendor"),
                reported.get("raw_product") if kept_raw else reported.get("product"),
            )
            # A product reported with its version in the name (#5870) keeps that version when none was reported.
            version = str(reported.get("version") or "").strip()
            if version in ("", UNKNOWN_VERSION):
                version = version_suffix(str(reported.get("raw_product") or reported.get("product") or "")) or version
            raw = {
                **reported,
                "version": version,
                "vendor": named["vendor"],
                "product": named["product"],
                "raw_vendor": str(reported.get("raw_vendor") or named["raw_vendor"]).strip(),
                "raw_product": str(reported.get("raw_product") or named["raw_product"]).strip(),
            }
            key = _software_key(raw)
            if key is None:
                continue
            entry = merged.get(key)
            if entry is None:
                entry = merged[key] = {
                    "vendor": str(raw.get("vendor") or "").strip(),
                    "product": str(raw.get("product") or "").strip(),
                    "version": str(raw.get("version") or "").strip() or UNKNOWN_VERSION,
                    "cpe": "",
                    "purl": "",
                    "raw_vendor": "",
                    "raw_product": "",
                    "install_date": None,
                    "bundled_in": "",
                    "manifest_paths": [],
                    "install_paths": [],
                    "type": "",
                    "depends_on": [],
                    "first_seen": None,
                    "last_seen": None,
                    "sources": [],
                }
            for attr in ("vendor", "product"):
                entry[attr] = _spelling(entry[attr], str(raw.get(attr) or "").strip())
            for attr in ("cpe", "purl", "raw_vendor", "raw_product"):
                if not entry[attr] and raw.get(attr):
                    entry[attr] = str(raw[attr]).strip()
            if entry["install_date"] is None and raw.get("install_date"):
                entry["install_date"] = raw["install_date"]
            if not entry["bundled_in"] and raw.get("bundled_in"):
                entry["bundled_in"] = str(raw["bundled_in"]).strip()
            # The manifests that declare this version on a repository (#4827): the union of the sources.
            for path in manifest_paths(raw.get("manifest_path")):
                if path not in entry["manifest_paths"]:
                    entry["manifest_paths"].append(path)
            # Where the version is installed on the asset (#4872): the union of the sources.
            for path in manifest_paths(raw.get("install_path")):
                if path not in entry["install_paths"]:
                    entry["install_paths"].append(path)
            # A declared type (an SBOM's component type) other than the default wins over none.
            if raw.get("type") and entry["type"] in ("", "application"):
                entry["type"] = str(raw["type"]).strip()
            for target in raw.get("depends_on") or ():
                label = str(target or "").strip()
                if label and label not in entry["depends_on"]:
                    entry["depends_on"].append(label)
            for attr, pick in (("first_seen", min), ("last_seen", max)):
                seen = raw.get(attr) or record.last_seen
                if seen is not None:
                    entry[attr] = seen if entry[attr] is None else pick(entry[attr], seen)
            if record.source not in entry["sources"]:
                entry["sources"].append(record.source)
    return sorted(merged.values(), key=lambda e: (e["vendor"].casefold(), e["product"].casefold(), e["version"]))


# ── CPE resolution of a software ─────────────────────────────────────

#: How sure a CPE is: reported by a source, found by a dictionary lookup, set by an administrator.
CPE_CONFIDENCES: tuple[str, ...] = ("override", "reported", "high", "medium", "low", "unresolved")

#: A CPE lookup (vendor, product, version) -> (cpe, confidence) or None; the store plugs a dictionary in.
CpeResolver = Callable[[str, str, str], tuple[str, str] | None]


def _cpe_with_version(cpe: str, version: str) -> str:
    parts = cpe.split(":")
    if len(parts) >= 6 and parts[0] == "cpe" and version and version != UNKNOWN_VERSION:
        parts[5] = version
    return ":".join(parts)


def resolve_cpe(
    vendor: str,
    product: str,
    version: str,
    *,
    reported: Iterable[str] = (),
    override: str = "",
    resolver: CpeResolver | None = None,
) -> dict[str, str]:
    """The CPE of a product and where it comes from; never guessed.

    An administrator's *override* wins (kept across syncs, its provenance
    ``override``); then a CPE a source *reported* (``reported``); then the
    *resolver* (a dictionary lookup on normalised vendor and product, its
    own confidence); else ``unresolved`` with an empty CPE.
    """
    if override.strip():
        return {"cpe": override.strip(), "confidence": "override"}
    for cpe in sorted({c.strip() for c in reported if c and c.strip()}):
        if _cpe_vendor_product(cpe):
            return {"cpe": cpe, "confidence": "reported"}
    if resolver is not None and product.strip():
        found = resolver(vendor.strip(), product.strip(), version.strip())
        if found and found[0] and found[1] in CPE_CONFIDENCES:
            return {"cpe": _cpe_with_version(found[0], version), "confidence": found[1]}
    return {"cpe": "", "confidence": "unresolved"}


# ── Sections ──────────────────────────────────────────────────────────


def _cpe_vendor_product(cpe: str) -> str:
    parts = cpe.strip().lower().split(":")
    if len(parts) >= 5 and parts[0] == "cpe" and parts[1] == "2.3":
        return f"{parts[3]}:{parts[4]}"
    return ""


def _name_ids(row: Mapping[str, Any], *, name_key: str = "name") -> dict[str, list[str]]:
    return {"name": [str(row.get(name_key) or "")]}


def _tech_ids(row: Mapping[str, Any]) -> dict[str, list[str]]:
    vendor = str(row.get("vendor") or "").strip()
    product = str(row.get("product") or "").strip()
    return {
        "cpe": [_cpe_vendor_product(str(row.get("cpe") or ""))],
        "product": [f"{vendor} {product}".strip()] if vendor else [],
        "name": [product],
    }


def _platform_ids(legacy: str) -> Callable[[Mapping[str, Any]], dict[str, list[str]]]:
    def ids(row: Mapping[str, Any]) -> dict[str, list[str]]:
        return {"platform_id": [str(row.get(legacy) or "")], "name": [str(row.get("name") or "")]}

    return ids


def _group_ids(row: Mapping[str, Any]) -> dict[str, list[str]]:
    return {"external_reference": [str(row.get("external_reference") or "")], "name": [str(row.get("name") or "")]}


def is_code_repository(row: Mapping[str, Any]) -> bool:
    """Whether an asset row is a code repository (category ``source_code``, subcategory ``code_repository``)."""
    return (
        str(row.get("category") or "").strip().lower() == "source_code"
        and str(row.get("subcategory") or "").strip().lower() == "code_repository"
    )


def _repository_ids(row: Mapping[str, Any]) -> list[str]:
    """The repository a code repository row names: its URL, else its name.

    GitHub, GitLab, OpenAEV, a CSV and a hand row spell the same repository differently
    (``https://github.com/Owner/Repo``, ``Owner/Repo``): each reads as one ``repository`` key.
    A row of any other category never carries one, so a host named ``a/b`` stays a host.
    """
    if not is_code_repository(row):
        return []
    for field_name in ("url", "name"):
        values = [v for v in _as_list(row.get(field_name)) if _repository(v)]
        if values:
            return values
    return []


def _asset_ids(row: Mapping[str, Any]) -> dict[str, list[str]]:
    # An empty value names nothing: a row stored with ``hostname=""`` still takes its name as hostname,
    # else its record carries no key and never merges with the same machine of another source.
    ids = {kind: [v for v in _as_list(row.get(kind)) if v.strip()] for kind in IDENTIFIER_KINDS}
    ids["repository"] = _repository_ids(row)
    ids[EDR_REFERENCE] = [v for v in _as_list(row.get(EDR_REFERENCE)) if v.strip()]
    # #7442: the id its source repeated as a device id, in a row written before the connectors told it apart too.
    own = [v for v in ids["device_id"] if repeats_own_id(row.get("source"), row.get("external_id"), v)]
    ids["device_id"] = [v for v in ids["device_id"] if v not in own]
    ids[OWN_RECORD_ID] = [v for v in _as_list(row.get(OWN_RECORD_ID)) if v.strip()] or own
    if not ids["hostname"] and row.get("name"):
        ids["hostname"] = [str(row["name"])]
    return with_hostname_fqdns(ids)


def with_hostname_fqdns(ids: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """*ids* with each FQDN a ``hostname`` value spells added to its ``fqdn`` values (#4627).

    A source that writes the full name in its hostname field (or a dotted name taken as hostname)
    carries that FQDN too: else two machines whose FQDNs differ but share a first label
    (``worker-017.apac-au...`` and ``worker-017.staging...``) merge on the short hostname, the FQDN
    veto of :func:`match_records` never seeing the FQDN of the record that names it only there.
    """
    out = {
        kind: [str(v) for v in ([values] if isinstance(values, str) else values or [])] for kind, values in ids.items()
    }
    fqdns = out.setdefault("fqdn", [])
    fqdns += [v for v in out.get("hostname", []) if _hostname_fqdn(v) and v not in fqdns]
    return out


#: Suffixes a host takes without any DNS domain (mDNS, an unconfigured resolver): a hostname that
#: ends in one names the machine by its short name only, never an FQDN another source could contradict.
_LOCAL_SUFFIXES: tuple[str, ...] = (".local", ".localdomain")


def _hostname_fqdn(value: str) -> str:
    """The FQDN a ``hostname`` value spells (``worker-017.apac-au.example.io``), or ``""``.

    ``Amanis-MacBook-Pro.local`` is the macOS LocalHostName, not a domain: it stays a short hostname.
    """
    name = _fqdn(value)
    return "" if name.endswith(_LOCAL_SUFFIXES) else name


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v is not None]
    return [str(value)]


#: section -> (identifier kinds in order, how a row gives its identifiers, weak kinds).
SECTION_IDENTITY: dict[
    str, tuple[tuple[str, ...], Callable[[Mapping[str, Any]], dict[str, list[str]]], frozenset[str]]
] = {
    "assets": (DEFAULT_KEY_ORDER, _asset_ids, WEAK_KINDS),
    "asset_groups": (("external_reference", "name"), _group_ids, frozenset()),
    "software": (("cpe", "product", "name"), _tech_ids, frozenset()),
    "primary_assets": (("platform_id", "name"), _platform_ids("external_id"), frozenset()),
    "pirs": (("platform_id", "name"), _platform_ids("id"), frozenset()),
    "tracked_organizations": (("name",), _name_ids, frozenset()),
}


def section_record(section: str, row: Mapping[str, Any], *, index: int = 0) -> SourceRecord:
    """A profile row of *section* as a :class:`SourceRecord` (identifiers per :data:`SECTION_IDENTITY`).

    A row with no ``external_id`` (typed by hand) is addressed by its position.
    """
    if section not in SECTION_IDENTITY:
        raise ValueError(f"section must be one of {', '.join(SECTION_IDENTITY)}")
    _kinds, ids, _weak = SECTION_IDENTITY[section]
    if section == "assets" and "owner" in row:
        # A record a release before #5583 wrote: its owner text is the asset owner or the device user.
        from app.services.organization.profile import upgrade_legacy_owner

        row = upgrade_legacy_owner(dict(row))
    source = str(row.get("source") or "manual")
    external_id = str(row.get("external_id") or "") or f"row-{index}"
    software = [dict(s) for s in row.get("software") or [] if isinstance(s, Mapping)]
    fields = {k: v for k, v in row.items() if k not in ("source", "external_id", "sync_id", "software", OWN_RECORD_ID)}
    if section == "assets" and repeats_own_id(source, external_id, fields.get("device_id")):
        fields["device_id"] = ""  # #7442
    return SourceRecord(
        source=source,
        external_id=external_id,
        identifiers=ids(row),
        fields=fields,
        software=software,
        last_seen=_row_last_seen(row.get("last_seen")),
        first_seen=_row_last_seen(row.get("first_seen")),
    )


def _row_last_seen(value: Any) -> datetime | None:
    """A row's ``last_seen`` (ISO 8601, #1134 S4) as an aware datetime, ``None`` when empty or unreadable."""
    if not value or not isinstance(value, str):
        return None
    try:
        seen = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return seen.replace(tzinfo=UTC) if seen.tzinfo is None else seen


def _instant(value: Any) -> datetime | None:
    """A stored date (a column's or a row's text) in UTC, ``None`` when empty, unreadable or out of range."""
    seen = value.isoformat() if isinstance(value, datetime) else value
    parsed = _row_last_seen(seen)
    try:
        return parsed.astimezone(UTC) if parsed else None
    except OverflowError:
        return None


def seen_span(dates: Iterable[tuple[Any, Any]]) -> tuple[datetime | None, datetime | None]:
    """When one thing was first and last seen, from the ``(first seen, last seen)`` of each of its records (#7460).

    The earliest first seen and the latest last seen any source gives, in UTC. A side no source gives is ``None``:
    a last seen date never stands in for a first one, nor does the day the record was imported.
    """
    pairs = [(_instant(first), _instant(last)) for first, last in dates]
    return (
        min((first for first, _ in pairs if first), default=None),
        max((last for _, last in pairs if last), default=None),
    )


def splits_on_rematch(
    records: Sequence[SourceRecord],
    *,
    key_order: Sequence[str] = DEFAULT_KEY_ORDER,
    decisions: Decisions | None = None,
) -> bool:
    """Whether the records of ONE stored asset are no longer one thing under today's rules (#4627).

    Every merge of an asset's records goes through keys its own records carry (and the decisions
    naming them), so matching them alone answers what a rebuild of the organization would: more
    than one canonical thing means the asset was merged by an older rule and needs a rebuild.
    The identifiers are read again through :func:`with_hostname_fqdns`, as a stored record's
    identifiers predate it. Each record keeps its own category, which a website is told by (#7272).
    """
    if len(records) < 2:
        return False
    fresh = [
        SourceRecord(
            source=r.source,
            external_id=r.external_id,
            identifiers=with_hostname_fqdns(r.identifiers),
            fields={"category": r.fields.get("category")},
            last_seen=r.last_seen,
            first_seen=r.first_seen,
        )
        for r in records
    ]
    return len(match_records(fresh, key_order=key_order, decisions=decisions)) > 1


def dedupe_section(
    section: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    key_order: Sequence[str] | None = None,
    decisions: Decisions | None = None,
) -> list[Canonical]:
    """The rows of *section* grouped into real things, with the same rules as assets."""
    kinds, _ids, weak = SECTION_IDENTITY.get(section) or (None, None, frozenset())
    if kinds is None:
        raise ValueError(f"section must be one of {', '.join(SECTION_IDENTITY)}")
    records = [section_record(section, row, index=i) for i, row in enumerate(rows)]
    return match_records(records, key_order=tuple(key_order or kinds), weak_kinds=weak, decisions=decisions)
