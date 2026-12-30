# SPDX-License-Identifier: Apache-2.0

"""The findings watched because they name nothing of the inventory, as SQL (#7317).

A finding that was not read, is linked to nothing, or sits on a host the inventory does not hold goes to the
watchlist with its own reason (``scope_gate.UNMATCHED_FINDING_CLASSES``). Leaving ``to_validate`` takes it out of the
rechecks, the retention rule and the health count written for the parked signals: each of them reads the clauses here.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, case, exists, func, literal_column, or_, select

from app.models.ctem_signal import CtemSignal
from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping.lens_verdict import UNRESOLVED_REASON
from app.services.ctem.signals import signals

#: The reason of a finding on a host the inventory does not hold.
UNLINKED_REASON = gate.FINDING_CLASS_CODES["unlinked"]
#: The reasons of the findings that name nothing of the inventory.
UNMATCHED_REASONS: tuple[str, ...] = tuple(gate.FINDING_CLASS_CODES[c] for c in gate.UNMATCHED_FINDING_CLASSES)
#: The scheme, the credentials, the port and the path of a URL, dropped as ``scope_gate.stable_key`` drops them.
_URL = r"^[a-z][a-z0-9+.-]*://([^/?#@]*@)?([^/?#:]+).*$"


def _evidence(key: str) -> Any:
    return func.lower(func.coalesce(CtemSignal.evidence[key].as_string(), ""))


def _weakness_type() -> Any:
    return _evidence("finding_type").in_(sorted(gate.WEAKNESS_FINDING_TYPES))


def unmatched_finding() -> Any:
    """A finding its source linked to no asset, or that was never read. Never NULL, so it can be negated."""
    flagged = [_evidence(key) == "true" for key in ("finding_orphan", "finding_unlinked")]
    return and_(
        CtemSignal.source_provider == gate.FINDING_SOURCE,
        _evidence("resource_type") == gate.FINDING_RESOURCE,
        or_(*flagged, _evidence("finding_type") == ""),
    )


def parked_unmatched_finding() -> Any:
    """One an earlier build parked as an unknown asset. Its next decision moves it, so it is selected once."""
    return and_(
        CtemSignal.source_provider == gate.FINDING_SOURCE,
        CtemSignal.state == "to_validate",
        signals.reason_code_condition(UNRESOLVED_REASON),
        unmatched_finding(),
    )


def watched_unlinked() -> Any:
    """A watched finding on a host the inventory did not hold when it was decided."""
    return and_(CtemSignal.state == "watchlist", signals.reason_code_condition(UNLINKED_REASON))


def watched_weakness() -> Any:
    """The ones of them that are a weakness: a change of the profile or of the software may place them."""
    return and_(watched_unlinked(), _weakness_type())


def possible_weakness() -> Any:
    """A watched finding that is, or may be, a weakness nobody could place. Never NULL.

    Parked, such a signal was never deleted (#4282): watched, it is kept the same way. One never read has no type.
    """
    reason = func.coalesce(CtemSignal.decision["reason_code"].as_string(), "")
    return and_(reason.in_(UNMATCHED_REASONS), or_(_weakness_type(), _evidence("finding_type") == ""))


def host_in_inventory(decided_before: Any) -> Any:
    """An asset record names one of the signal's hosts, and *decided_before* (of the record's last write) holds.

    The record's name, its full host name or its host label equals the subject or a host of the evidence, as
    ``scope_gate.resolve`` compares them. An address an asset only holds names no machine, there as here.
    """
    record, identifier = OrganizationAssetRecord, OrganizationAssetIdentifier

    def held(value: Any, *read_from: Any) -> Any:
        text = func.rtrim(func.lower(value), ".")
        keys = (text, func.regexp_replace(text, _URL, r"\2"))
        return or_(
            exists()
            .where(
                record.organization_id == CtemSignal.organization_id,
                record.name_key.in_(keys),
                decided_before(record.updated_at),
            )
            .correlate(CtemSignal, *read_from),
            exists()
            .where(
                identifier.organization_id == CtemSignal.organization_id,
                identifier.kind.in_(("fqdn", "hostname")),
                identifier.value.in_(keys),
                record.id == identifier.record_id,
                decided_before(record.updated_at),
            )
            .correlate(CtemSignal, *read_from),
        )

    def listed(key: str) -> Any:
        values = CtemSignal.evidence[key]
        empty: Any = literal_column("'[]'::json")
        items = func.json_array_elements_text(case((func.json_typeof(values) == "array", values), else_=empty))
        hosts = items.table_valued("value", name=f"named_{key}")
        return select(hosts.c.value).where(held(hosts.c.value, hosts)).correlate(CtemSignal).exists()

    return or_(held(CtemSignal.subject_ref), *(listed(key) for key in gate.ASSET_EVIDENCE_KEYS))
