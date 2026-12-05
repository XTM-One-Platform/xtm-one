# SPDX-License-Identifier: Apache-2.0

"""Data context for post-quantum prioritization (#3879): what data sits behind an asset group.

Harvest now, decrypt later is priced on the data an adversary can record today and
how long it stays sensitive (OpenCRQ risk scenarios: ``sensitivityLifetimeYears``
and ``decryptionHorizonYears``, OpenCRQ-Platform/opencrq#500). A data-security
platform already knows both: its sensitivity labels classify the data, its
retention labels say how long it is kept. This module turns that into a
suggestion per asset group, with its evidence, for the owner to confirm. No model
call, no write: the providers read, the case loop records, the owner confirms.

- :class:`DataContextProvider` is the generic interface a data-security platform
  implements (Microsoft Purview first, ``ctem_data_context_purview``); another
  one plugs in by implementing :meth:`DataContextProvider.read`.
- :func:`store_identifiers` reads the host, FQDN, resource name or cloud resource
  id a data store is reached at from its qualified name.
- :func:`match_stores` maps each data store to the inventory assets that expose
  it on those identifiers; a store that matches nothing is listed as not mapped,
  never attached to a guessed asset.
- :func:`suggest_for_groups` derives, per asset group, the classification (the
  highest sensitivity label) and the sensitivity lifetime (the longest retention
  of the data behind it; a label with no duration falls back to the
  per-sensitivity default table). A group with no labelled data gets no lifetime.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlparse

from app.services.organization_asset_identity import normalize_identifier

#: The longest lifetime or horizon OpenCRQ takes, in years (``DATA_SENSITIVITY_MAX_YEARS``).
MAX_YEARS = 100
#: The decryption horizon suggested with a lifetime when the owner states none: the
#: OpenCRQ harvest-now-decrypt-later template's default (eight years).
DEFAULT_DECRYPTION_HORIZON_YEARS = 8
#: Years a label with no retention duration keeps its data sensitive, by sensitivity
#: rank (:func:`sensitivity_rank`). Rank 0 (public) holds nothing worth harvesting:
#: no lifetime. Overridden by the ``ctem_pqc_lifetime_defaults`` setting.
DEFAULT_LIFETIME_BY_RANK: dict[int, float] = {1: 2, 2: 5, 3: 10, 4: 25, 5: 30}
#: The sensitivity vocabulary the rank reads when a label carries no priority, most sensitive first.
_RANK_WORDS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (5, ("top secret", "secret", "restricted")),
    (4, ("highly confidential", "strictly confidential")),
    (3, ("confidential", "sensitive")),
    (2, ("internal", "private")),
    (1, ("general",)),
    (0, ("public", "non-business", "unrestricted")),
)
#: The rank names the default table and the settings use.
RANK_NAMES: dict[str, int] = {
    "public": 0,
    "general": 1,
    "internal": 2,
    "confidential": 3,
    "highly_confidential": 4,
    "secret": 5,
}


@dataclass(frozen=True)
class DataLabel:
    """A label of a data-security platform: a sensitivity label or a retention label."""

    id: str
    name: str
    kind: str  # "sensitivity" or "retention"
    #: The platform's own order of the sensitivity labels (higher is more sensitive), when it has one.
    priority: int | None = None
    #: How long a retention label keeps its data, in years (``None``: no duration, or not a retention label).
    retention_years: float | None = None


@dataclass(frozen=True)
class DataStore:
    """One data store the platform catalogs (a database, a storage account, a share, a site)."""

    id: str
    name: str
    qualified_name: str = ""
    store_type: str = ""
    #: The ids (or names) of the labels the platform applies to the store or to its content.
    label_ids: tuple[str, ...] = ()


@dataclass
class DataContextRead:
    """What a provider read: the stores and the labels, or why nothing could be read."""

    provider: str
    stores: list[DataStore] = field(default_factory=list)
    labels: dict[str, DataLabel] = field(default_factory=dict)
    error: str | None = None


class DataContextProvider(Protocol):
    """A data-security platform the loop reads the data context from (read-only)."""

    #: The provider key, as the integration names it (``purview``).
    name: str

    async def read(self, *, limit: int = 500) -> DataContextRead:
        """The data stores and their labels; ``error`` set (never raised) when the platform cannot be read."""
        ...


@dataclass(frozen=True)
class InventoryAsset:
    """An inventory asset as matching reads it: its id, name, groups and identifiers."""

    id: str
    name: str
    group_ids: tuple[str, ...] = ()
    #: kind (``fqdn``, ``hostname``, ``cloud_resource_id``) -> raw values.
    identifiers: Mapping[str, Iterable[str]] = field(default_factory=dict)


# ── Sensitivity and lifetime ──────────────────────────────────────────


def sensitivity_rank(label: DataLabel) -> int:
    """The label's rank, 0 (public) to 5 (secret), read from its name; ``-1`` when the name says nothing."""
    text = re.sub(r"[\s_\-]+", " ", label.name.lower()).strip()
    for rank, words in _RANK_WORDS:
        if any(re.search(rf"\b{re.escape(word)}\b", text) for word in words):
            return rank
    return -1


def lifetime_defaults(overrides: Mapping[str, Any] | None = None) -> dict[int, float]:
    """The default table by rank, with *overrides* keyed by rank name (:data:`RANK_NAMES`) applied."""
    table = dict(DEFAULT_LIFETIME_BY_RANK)
    for key, value in (overrides or {}).items():
        rank = RANK_NAMES.get(str(key).strip().lower().replace(" ", "_"))
        try:
            years = float(value)
        except (TypeError, ValueError):
            continue
        if rank is None or years < 0:
            continue
        table[rank] = min(years, MAX_YEARS)
    return table


def _highest_sensitivity(labels: Sequence[DataLabel]) -> DataLabel | None:
    """The most sensitive label: the platform's priority first, then the rank its name reads."""
    sensitivity = [lab for lab in labels if lab.kind == "sensitivity"]
    if not sensitivity:
        return None
    return max(
        sensitivity,
        key=lambda lab: (sensitivity_rank(lab), lab.priority if lab.priority is not None else -1, lab.name),
    )


def store_lifetime(labels: Sequence[DataLabel], defaults: Mapping[int, float]) -> tuple[float | None, str]:
    """How long the store's data stays sensitive, and from what (``retention`` or ``default``).

    The longest retention label with a duration wins; else the default of its highest
    sensitivity label's rank; else ``None`` (no lifetime is invented).
    """
    durations = [lab.retention_years for lab in labels if lab.kind == "retention" and lab.retention_years]
    if durations:
        return min(max(durations), MAX_YEARS), "retention"
    top = _highest_sensitivity(labels)
    if top is None:
        return None, ""
    years = defaults.get(sensitivity_rank(top))
    if not years:
        return None, ""
    return min(float(years), MAX_YEARS), "default"


# ── Matching ──────────────────────────────────────────────────────────

_AZURE_RESOURCE = re.compile(r"/subscriptions/[^\s]+", re.IGNORECASE)


def store_identifiers(store: DataStore) -> dict[str, set[str]]:
    """The normalized identifiers a store is reached at: ``fqdn``, ``hostname``, ``cloud_resource_id``, ``name``.

    Read from the qualified name (``mssql://host.domain/db``, ``https://acct.blob.core.windows.net/c``,
    an Azure resource id) and the store's name; a value that names nothing is left out.
    """
    out: dict[str, set[str]] = {}

    def add(kind: str, value: str) -> None:
        normalized = normalize_identifier(kind, value)
        if normalized:
            out.setdefault(kind, set()).add(normalized)

    qualified = (store.qualified_name or "").strip()
    resource = _AZURE_RESOURCE.search(qualified)
    if resource:
        add("cloud_resource_id", resource.group(0).rstrip("/"))
    elif qualified:
        parsed = urlparse(qualified if "://" in qualified else f"//{qualified}")
        host = (parsed.hostname or "").strip(".")
        if host and not re.fullmatch(r"[\d.]+", host):
            if "." in host:
                add("fqdn", host)
                add("hostname", host.split(".", 1)[0])
            else:
                add("hostname", host)
    if store.name:
        add("name", store.name)
    return out


def _asset_keys(asset: InventoryAsset) -> dict[str, set[str]]:
    keys: dict[str, set[str]] = {}
    for kind, values in asset.identifiers.items():
        for value in values or ():
            normalized = normalize_identifier(kind, value)
            if normalized:
                keys.setdefault(kind, set()).add(normalized)
                if kind == "fqdn":
                    keys.setdefault("hostname", set()).add(normalized.split(".", 1)[0])
    name = normalize_identifier("name", asset.name)
    if name:
        keys.setdefault("name", set()).add(name)
        keys.setdefault("hostname", set()).add(name)
    return keys


#: The identifier kinds a store matches on, the most reliable first: a store matched on
#: a stronger kind never also matches on a weaker one.
MATCH_ORDER: tuple[str, ...] = ("cloud_resource_id", "fqdn", "hostname", "name")


@dataclass
class MatchResult:
    """Which inventory assets expose each store, and the stores nothing exposes."""

    #: store id -> (asset ids, the identifier kind it matched on).
    mapped: dict[str, tuple[list[str], str]] = field(default_factory=dict)
    unmatched: list[DataStore] = field(default_factory=list)


def match_stores(stores: Sequence[DataStore], assets: Sequence[InventoryAsset]) -> MatchResult:
    """Map each store to the assets sharing its strongest identifier; unmatched stores are listed."""
    index: dict[tuple[str, str], list[str]] = {}
    for asset in assets:
        for kind, values in _asset_keys(asset).items():
            for value in values:
                index.setdefault((kind, value), []).append(asset.id)
    result = MatchResult()
    for store in stores:
        ids = store_identifiers(store)
        found: list[str] = []
        how = ""
        for kind in MATCH_ORDER:
            for value in sorted(ids.get(kind, ())):
                for asset_id in index.get((kind, value), []):
                    if asset_id not in found:
                        found.append(asset_id)
            if found:
                how = kind
                break
        if found:
            result.mapped[store.id] = (found, how)
        else:
            result.unmatched.append(store)
    return result


# ── Suggestions ───────────────────────────────────────────────────────


def _labels_of(store: DataStore, labels: Mapping[str, DataLabel]) -> list[DataLabel]:
    by_name = {lab.name.lower(): lab for lab in labels.values()}
    out: list[DataLabel] = []
    for ref in store.label_ids:
        lab = labels.get(ref) or by_name.get(str(ref).lower())
        if lab is not None and lab not in out:
            out.append(lab)
    return out


def suggest_for_groups(
    read: DataContextRead,
    assets: Sequence[InventoryAsset],
    *,
    group_ids: Iterable[str] | None = None,
    defaults: Mapping[int, float] | None = None,
    decryption_horizon_years: float = DEFAULT_DECRYPTION_HORIZON_YEARS,
) -> dict[str, Any]:
    """The suggestion per asset group, with its evidence, and the stores not mapped.

    ``{"provider", "groups": {group_id: {classification, sensitivity_lifetime_years,
    decryption_horizon_years, lifetime_source, evidence: [{store, matched_on, assets,
    labels, lifetime_years, lifetime_source}]}}, "not_mapped": [{store, labels}]}``.
    A group whose data carries no label with a lifetime has ``sensitivity_lifetime_years``
    ``None``: nothing is invented, the manual input stays.
    """
    table = dict(defaults) if defaults is not None else lifetime_defaults()
    wanted = set(group_ids) if group_ids is not None else None
    by_id = {a.id: a for a in assets}
    match = match_stores(read.stores, assets)
    groups: dict[str, dict[str, Any]] = {}
    for store in read.stores:
        if store.id not in match.mapped:
            continue
        asset_ids, how = match.mapped[store.id]
        labels = _labels_of(store, read.labels)
        years, source = store_lifetime(labels, table)
        evidence = {
            "store": store.name,
            "store_id": store.id,
            "qualified_name": store.qualified_name,
            "matched_on": how,
            "assets": [by_id[a].name for a in asset_ids],
            "labels": [{"name": lab.name, "kind": lab.kind} for lab in labels],
            "lifetime_years": years,
            "lifetime_source": source or None,
        }
        touched = {g for a in asset_ids for g in by_id[a].group_ids}
        for group in sorted(touched):
            if wanted is not None and group not in wanted:
                continue
            entry = groups.setdefault(
                group,
                {
                    "classification": None,
                    "_rank": -2,
                    "sensitivity_lifetime_years": None,
                    "lifetime_source": None,
                    "evidence": [],
                },
            )
            entry["evidence"].append(evidence)
            top = _highest_sensitivity(labels)
            if top is not None and sensitivity_rank(top) > entry["_rank"]:
                entry["classification"] = top.name
                entry["_rank"] = sensitivity_rank(top)
            if years is not None and (
                entry["sensitivity_lifetime_years"] is None or years > entry["sensitivity_lifetime_years"]
            ):
                entry["sensitivity_lifetime_years"] = years
                entry["lifetime_source"] = source
    horizon = max(0.0, min(float(decryption_horizon_years), MAX_YEARS))
    for entry in groups.values():
        entry.pop("_rank", None)
        entry["decryption_horizon_years"] = horizon if entry["sensitivity_lifetime_years"] is not None else None
    return {
        "provider": read.provider,
        "groups": groups,
        "not_mapped": [
            {
                "store": s.name,
                "store_id": s.id,
                "qualified_name": s.qualified_name,
                "labels": [lab.name for lab in _labels_of(s, read.labels)],
            }
            for s in match.unmatched
        ],
    }
