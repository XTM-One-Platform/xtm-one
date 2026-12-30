# SPDX-License-Identifier: Apache-2.0

"""What an outbound sync of the inventory writes, and the rows its filters select (#1134 S3), whatever the platform.

:class:`OutboundPlan` is the answer of every push of :mod:`app.services.inventory.outbound`: the rows it creates,
updates and deletes, and what a platform's own push adds. What a platform's summary carries beyond the rows is
the ``push_report`` its source declares.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.services.inventory.source_catalog import BY_KEY, INVENTORY_SOURCES
from app.services.organization.profile import stated_criticality

#: Outbound filter key -> the row attribute it reads (#1982 S1); a key the row does not carry never excludes it.
OUTBOUND_FILTER_FIELDS: dict[str, str] = {
    "category": "category",
    "subcategory": "subcategory",
    "criticality": "criticality",
    "internet_facing": "internet_facing",
    "environment": "environment",
    "platform": "os_family",
    "source": "source",
}
#: The platform of a plan that names none: the one the primary assets are pushed to.
_PRIMARY_ASSETS_PLATFORM: str = next(source.key for source in INVENTORY_SOURCES if "primary_assets" in source.pushes)


@dataclass
class OutboundPlan:
    """What an outbound run writes on the platform; nothing in the profile changes."""

    create: list[tuple[str, str]] = field(default_factory=list)  # (name, criticality)
    update: list[tuple[str, str, str]] = field(default_factory=list)  # (asset id, name, criticality)
    delete: list[tuple[str, str]] = field(default_factory=list)  # (key, asset id)
    skipped: list[str] = field(default_factory=list)  # rows a platform owns (never pushed back)
    error: str = ""
    #: The platform written, a source key.
    platform: str = _PRIMARY_ASSETS_PLATFORM
    #: AI targets: the OpenAEV body of each created or updated row, keyed on the row's name.
    bodies: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Asset groups (#1982 S1): the OpenAEV asset ids each created or updated group holds, keyed on its name.
    members: dict[str, list[str]] = field(default_factory=dict)
    #: Asset groups: ``group name: member name`` of each member with no OpenAEV counterpart (never created).
    unlinked: list[str] = field(default_factory=list)
    #: OpenCTI (#1982 S3): the ``fieldPatch`` edits of each System updated, keyed on the asset's name.
    patches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: OpenCTI: the Software observables to create, ``(key, input)``.
    software: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: OpenCTI: the ``uses`` relationships to create, ``(key, System key, Software key)``.
    relations: list[tuple[str, str, str]] = field(default_factory=list)
    #: OpenCTI: the ``uses`` relationships this sync created that no installation needs any more.
    relations_delete: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCTI: Software keys no asset runs any more, forgotten (the observable is shared, never deleted).
    released: list[str] = field(default_factory=list)
    #: OpenCRQ assets (#4230): ``(XTM One asset id, supporting asset id)`` of each new asset linked to an
    #: existing OpenCRQ asset by a strong identity key, instead of created.
    linked: list[tuple[str, str]] = field(default_factory=list)
    #: Display name of a ``delete`` entry whose key is an id rather than a name (OpenCRQ assets, #4230).
    delete_names: dict[str, str] = field(default_factory=dict)
    #: OpenCRQ assets (OpenCRQ-Platform/opencrq#769): ``(XTM One asset id, stored id, survivor id)`` of each
    #: stored id OpenCRQ merged into another asset, re-pointed before the run writes.
    repointed: list[tuple[str, str, str]] = field(default_factory=list)
    #: OpenCRQ assets: ``(XTM One asset id, stored id)`` of each stored id OpenCRQ no longer holds; the asset
    #: is matched again (``linked`` or ``create``) instead of updated.
    missing: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCRQ assets (#5577): the supporting assets this run withdrew, in slices of at most 200 ids.
    withdrawn: int = 0
    #: OpenCTI findings (#4648): ``(key, System key, finding)`` of each open vulnerability sent as a
    #: Vulnerability and a ``has`` from its System.
    findings: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    #: OpenCTI findings: the ``has`` relationships this sync created whose finding is fixed or gone.
    findings_delete: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCTI: the marking definitions (STIX ids) the administrator set on every object pushed (#4944).
    markings: list[str] = field(default_factory=list)
    #: OpenCTI findings (#4944): the open vulnerabilities matching the filters on a pushed System, new or not.
    findings_matched: int = 0
    #: OpenCTI findings (#5533): the read stopped at its time budget, so no ``has`` is withdrawn by this run, and
    #: how many findings it left for the next run.
    findings_partial: bool = False
    findings_waiting: int = 0
    #: #5592: a paged findings push keeps a sample in ``findings`` and counts here every finding it planned, and
    #: where a read cut by its time budget stopped (the next run resumes there; "" for a read to the end).
    findings_planned: int = 0
    findings_cursor: str = ""
    #: OpenCTI findings (#5062): the open findings the card's filters selected, and why each one stayed home.
    findings_in_scope: int = 0
    findings_skipped: dict[str, int] = field(default_factory=dict)
    #: OpenCTI findings (#5062): the Systems created for the assets of findings outside the inventory (a
    #: repository, a cloud resource), ``(key, name)``, and the ones no pushed finding needs any more.
    finding_systems: list[tuple[str, str]] = field(default_factory=list)
    finding_systems_delete: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCTI (#5082): the folded names of the Systems OpenCTI holds that this plan reuses (never deleted).
    opencti_owned: list[str] = field(default_factory=list)
    #: OpenCRQ assets with findings on (#4646): the evidence push's summary (push, withdraw, skipped, sample).
    evidence: dict[str, Any] | None = None
    #: OpenCTI push (#5270): the kind of ``error`` (timeout, overload, auth, connection, other), the bundles sent
    #: and failed with the errors of the failed ones (``{bundle, error, at}``), the findings and withdrawals their
    #: failed bundles carried, and the volume sent (objects, bytes, findings by source and by kind).
    error_kind: str = ""
    bundles_total: int = 0
    bundles_failed: int = 0
    bundle_errors: list[dict[str, str]] = field(default_factory=list)
    findings_failed: int = 0
    findings_delete_failed: int = 0
    #: OpenCTI deletions (#7292). A push is accepted before it is applied, so each is told apart: the keys whose
    #: deletion this run sent, the ones a read now finds gone, and the objects still there after several sends.
    deletions_sent: int = 0
    deletions_confirmed: int = 0
    deletions_refused: int = 0
    #: The withdrawals of ``findings_delete`` an earlier run had sent already.
    findings_delete_resent: int = 0
    #: The keys released because someone else wrote their object too: left in OpenCTI, forgotten by this sync.
    shared: list[str] = field(default_factory=list)
    #: The ``uses`` of the pushed Systems this sync does not track (a connector's, or its own from before): left.
    untracked_uses: int | None = None
    #: Where the clean-up of the findings closed before #7292 stands (``cursor``, ``done``, ``found``, ``left``).
    orphans: dict[str, Any] = field(default_factory=dict)
    push_objects: int = 0
    push_bytes: int = 0
    push_volume: dict[str, dict[str, int]] = field(default_factory=dict)

    def deletions(self) -> dict[str, int]:
        """What became of the deletions, the counts that are not zero (OpenCTI, #7292)."""
        counts = {
            "sent": self.deletions_sent,
            "confirmed": self.deletions_confirmed,
            "refused": self.deletions_refused,
            "kept_shared": len(self.shared),
            "untracked_uses": self.untracked_uses or 0,
        }
        return {name: count for name, count in counts.items() if count}

    def summary(self) -> dict[str, Any]:
        ref = f"{self.platform}_asset_id"
        report = BY_KEY[self.platform].push_report
        return {
            "create": [{"name": n, "criticality": c} for n, c in self.create],
            "update": [{ref: a, "name": n, "criticality": c} for a, n, c in self.update],
            "delete": [
                {"name": self.delete_names.get(k, k), ref: a, **({"asset_id": k} if report == "matches" else {})}
                for k, a in self.delete
            ],
            "skipped": list(self.skipped),
            **({"unlinked_members": list(self.unlinked)} if self.unlinked else {}),
            **(
                {"linked": [{"asset_id": a, ref: s} for a, s in self.linked]}
                if report == "matches" and self.linked
                else {}
            ),
            **(
                {
                    "repointed": [{"asset_id": a, "from": o, ref: s} for a, o, s in self.repointed],
                    "missing_targets": [{"asset_id": a, ref: o} for a, o in self.missing],
                    **({"withdrawn": self.withdrawn} if self.withdrawn else {}),
                }
                if report == "matches"
                else {}
            ),
            **(
                {
                    "software_create": [dict(body) for _, body in self.software],
                    "installations_create": [k for k, _, _ in self.relations],
                    "installations_delete": [k for k, _ in self.relations_delete],
                    "software_released": list(self.released),
                    "findings_create": [k for k, _, _ in self.findings],
                    "findings_delete": [k for k, _ in self.findings_delete],
                    "findings_matched": self.findings_matched,
                    "findings_planned": self.findings_planned or len(self.findings),
                    "findings_partial": self.findings_partial,
                    "findings_waiting": self.findings_waiting,
                    "findings_cursor": self.findings_cursor,
                    "findings_in_scope": self.findings_in_scope,
                    "findings_skipped": dict(self.findings_skipped),
                    "finding_systems_create": [name for _, name in self.finding_systems],
                    "finding_systems_delete": [k for k, _ in self.finding_systems_delete],
                    "error_kind": self.error_kind,
                    "bundles_total": self.bundles_total,
                    "bundles_failed": self.bundles_failed,
                    "bundle_errors": [dict(e) for e in self.bundle_errors],
                    "findings_failed": self.findings_failed,
                    "deletions": self.deletions(),
                    "push_objects": self.push_objects,
                    "push_bytes": self.push_bytes,
                    "push_volume": dict(self.push_volume),
                }
                if report == "objects"
                else {}
            ),
            **({"evidence": dict(self.evidence)} if self.evidence is not None else {}),
            "error": self.error,
        }


def row_key(name: str) -> str:
    """The key an outbound sync holds a row under: its name, stripped and case-folded."""
    return name.strip().casefold()


def _filter_values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    items = raw if isinstance(raw, list) else ([] if raw in (None, "") else [raw])
    return [str(v).strip().casefold() for v in items if str(v).strip()]


def outbound_row_matches(row: Any, filters: dict[str, Any] | None) -> bool:
    """Whether an XTM One *row* is pushed by an outbound sync whose ``filters`` are *filters* (#1982 S1, no I/O).

    The keys are the import step's, read on the XTM One row: ``tags`` (any of), ``category``,
    ``subcategory``, ``criticality``, ``internet_facing``, ``environment``, ``platform`` (the OS
    family), ``source`` (each any of, case-insensitive) and ``search`` (the name holds it). A key with
    no value, or one the row's kind does not carry (a group has no category), selects every row.
    ``criticality`` reads the level the row states: a derived one alone never starts a push (#7321).
    """
    filters = filters or {}
    tags = set(_filter_values(filters, "tags"))
    if tags and not tags & {str(t).casefold() for t in (getattr(row, "tags", None) or [])}:
        return False
    for key, attribute in OUTBOUND_FILTER_FIELDS.items():
        wanted = _filter_values(filters, key)
        if not wanted or not hasattr(row, attribute):
            continue
        held = stated_criticality(row) if attribute == "criticality" else getattr(row, attribute)
        if str(held or "").casefold() not in wanted:
            return False
    search = str(filters.get("search") or "").strip().casefold()
    return not search or search in str(getattr(row, "name", "") or "").casefold()
