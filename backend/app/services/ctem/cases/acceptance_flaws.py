# SPDX-License-Identifier: Apache-2.0

"""The flaws a risk acceptance covers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.ctem.risks import accepted_risks as ctem_accepted_risks

if TYPE_CHECKING:
    from app.services.ctem.cases.cases import AcceptedFlaws


def flaws_of(entry: ctem_accepted_risks.Entry) -> AcceptedFlaws:
    """What *entry* covers for a source recompute: its CVEs, and the issues it was accepted on (pure)."""
    from app.services.ctem.cases import cases as rules

    places: dict[str, frozenset[str] | None] = {}
    for item in entry.items:
        for cve in item.cves:
            held = places.get(cve, frozenset())
            if item.where == ctem_accepted_risks.EVERYWHERE or held is None:
                places[cve] = None
            else:
                places[cve] = held | {ctem_accepted_risks.fold(name) for name in item.devices.names}
    return rules.AcceptedFlaws(places, frozenset(issue for item in entry.items for issue in item.issues))
