# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The closing filters, the sort and the short form of ``list_ctem_cases`` (#6996).

``compact`` and ``fields`` have the names, the refusals and the behaviour they have on ``list_ctem_signals``
(#4225). They also say which reads the page needs: a read whose keys are not answered is not made, so a short
answer costs less than the full one. Pure: the filters run in ``cases_view.list_for_viewer``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.models.ctem_case import REMEDIATION_KINDS, RESOLUTION_KINDS

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

#: The keys of a row that come from the case history (``case_version_history.with_asset_count``).
ASSET_COUNT_KEYS: frozenset[str] = frozenset(
    {"asset_count", "asset_count_source", "asset_count_as_of", "asset_count_reason"}
)
#: Those the inventory's running versions and the evidence requests of the history settle
#: (``version_match.reconcile_rows_unverified``).
VERSION_KEYS: frozenset[str] = frozenset(
    {
        "version_unverified",
        "version_unverified_reason",
        "version_unverified_code",
        "version_missing",
        "version_inventory_unread",
    }
)
#: The one the routing backlog gives (``case_routing.catch_up_places``).
CATCH_UP_KEYS: frozenset[str] = frozenset({"catch_up"})
#: The ``fields`` a full list may keep: the keys of ``cases_view.summary``, then those the reads above and
#: the tool add. A key a full row leaves out (``catch_up`` of a case that waits for nothing) is left out here too.
CASE_KEYS: tuple[str, ...] = (
    "id",
    "title",
    "remediation_kind",
    "product_label",
    "fixed_version",
    "fixed_versions",
    "fixed_lines",
    "title_version_gap",
    "state",
    "state_since",
    "owner_user_id",
    "owner_group_id",
    "due_at",
    "due_source",
    "accepted_reason",
    "accepted_until",
    "priority",
    "priority_basis",
    "issue_count",
    "open_issue_count",
    "open_at_source_count",
    "restricted_count",
    "members_without_details",
    "aggregates_restricted",
    "aggregates_reason",
    "members_facts_unread",
    "facts_reason",
    "asset_count",
    "open_asset_count",
    "primary_asset_count",
    "inferred_primary_asset_count",
    "primary_asset_basis",
    "opened_on",
    "kev_count",
    "max_cvss",
    "max_cvss_version",
    "max_cvss_source",
    "max_epss",
    "max_epss_source",
    "max_severity",
    "development_only",
    "first_seen_at",
    "created_at",
    "updated_at",
    "signal_count",
    "signal_types",
    "details_unavailable",
    "sources_disconnected",
    "trigger_path",
    "demo",
    "severity",
    "sla_due_at",
    "sla_breached_at",
    "sla_provisional",
    "risk_scenario_ids",
    "risk_expected_loss",
    "risk_currency",
    "tickets",
    "validations",
    "validation_plan",
    "resolution_kind",
    "version_unverified",
    "version_unverified_reason",
    "version_unverified_code",
    "version_missing",
    "asset_count_source",
    "asset_count_as_of",
    "asset_count_reason",
    "version_inventory_unread",
    "url",
    "catch_up",
    "listed_by_check",
)
#: The keys of a ``compact`` row; ``listed_by_check`` only on a case the asset filter keeps for a check alone (#7472).
COMPACT_CASE_KEYS: tuple[str, ...] = ("id", "title", "state", "state_since", "resolution_kind", "listed_by_check")
#: The orders of the list: the default one, or the most recent state change first.
CASE_SORTS: tuple[str, ...] = ("priority", "state_since")


@dataclass(frozen=True)
class CaseListOptions:
    """What one call asked for beyond the older filters, checked."""

    state_since_from: datetime | None = None
    #: The keys each row keeps, ``None`` for the whole row.
    keys: tuple[str, ...] | None = None

    def wants(self, keys: Iterable[str]) -> bool:
        """Whether the answer carries one of *keys*, so the read that gives them is worth making."""
        return self.keys is None or not set(keys).isdisjoint(self.keys)

    def row(self, row: dict[str, Any]) -> dict[str, Any]:
        """*row* with the asked keys alone, in the order asked."""
        return row if self.keys is None else {key: row[key] for key in self.keys if key in row}


def case_list_options(
    *,
    state_since_from: str = "",
    resolution_kind: str = "",
    remediation_kind: str = "",
    sort: str = "",
    compact: bool = False,
    fields: list[str] | str | None = None,
) -> tuple[CaseListOptions, str | None]:
    """The checked options of a call, or the refusal: a bad value is never read as no filter (#6873)."""
    from .ctem_signals import _since

    for name, value, accepted in (
        ("resolution_kind", resolution_kind, RESOLUTION_KINDS),
        ("remediation_kind", remediation_kind, REMEDIATION_KINDS),
        ("sort", sort, CASE_SORTS),
    ):
        if value and value not in accepted:
            return CaseListOptions(), f"Unknown {name} {value!r}: one of {', '.join(accepted)}. Nothing was listed."
    since = _since(state_since_from)
    if state_since_from and since is None:
        return CaseListOptions(), (
            "state_since_from must be an ISO-8601 date or time, e.g. 2026-11-20 or 2026-11-20T08:00:00Z. "
            "Nothing was listed."
        )
    valid = COMPACT_CASE_KEYS if compact else CASE_KEYS
    kept = fields.split(",") if isinstance(fields, str) else [str(f) for f in fields or []]
    kept = [f.strip() for f in kept if f.strip()]
    unknown = [f for f in kept if f not in valid]
    if unknown:
        return CaseListOptions(), (
            f"Refused: unknown fields {', '.join(unknown)}; valid fields: {', '.join(valid)}. Nothing was listed."
        )
    keys = tuple(dict.fromkeys(kept)) or (COMPACT_CASE_KEYS if compact else None)
    return CaseListOptions(state_since_from=since, keys=keys), None
