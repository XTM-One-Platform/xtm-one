# SPDX-License-Identifier: Apache-2.0

"""The one rule for a signal subject that is a reference, not a name (#6699).

An OpenAEV signal about an object is stored with the subject ``openaev <kind> <id>``
(``ctem_signal_listeners``). That text feeds the dedupe key and the case key and never changes, but it
names no host: a reader that took it for one listed one server twice and searched OpenAEV for an endpoint
of that name.

- :func:`object_reference` tells a reference from a name;
- :func:`evidence_names` gives the hosts the signal's evidence names behind the reference;
- :func:`subject_assets` is what the subject alone adds to the assets of a case, for every reader that
  lists them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: The object kinds the OpenAEV listener references.
ASSET, FINDING, SCENARIO, SIMULATION = "asset", "finding", "scenario", "simulation"
_REFERENCE = re.compile(rf"openaev ({ASSET}|{SCENARIO}|{SIMULATION}) (\S+)", re.IGNORECASE)
#: The row of an OpenAEV asset nothing names: a sentence a person reads, never the id.
UNNAMED_ASSET = "OpenAEV asset with no name, hostname or address"
#: Where an asset's evidence names it, best first. One value is kept: its name and its hostname may differ,
#: and listing both would count one machine twice.
_ASSET_NAME_KEYS: tuple[str, ...] = ("hostnames", "assets", "ips", "urls")


def object_reference(ref: object) -> tuple[str, str] | None:
    """``(kind, id)`` of the OpenAEV object *ref* points at (pure); ``None`` for a real name."""
    from app.services.ctem.assets.finding_reference import finding_ref_id

    finding = finding_ref_id(ref)
    if finding:
        return FINDING, finding
    found = _REFERENCE.fullmatch(" ".join(str(ref or "").split()))
    return (found[1].lower(), found[2]) if found else None


def _names(evidence: Mapping[str, Any], key: str) -> list[str]:
    from app.services.ctem_primary_assets import is_opaque_identifier

    raw = evidence.get(key)
    out: dict[str, str] = {}
    for value in raw if isinstance(raw, list | tuple) else [raw]:
        text = " ".join(value.split()) if isinstance(value, str) else ""
        if text and not is_opaque_identifier(text) and object_reference(text) is None:
            out.setdefault(text.casefold(), text)
    return list(out.values())


def evidence_names(ref: object, evidence: object) -> list[str]:
    """The hosts the evidence of a signal on the reference *ref* names (pure).

    An asset is one machine, so one name: its hostname, else its name, else its address. A degraded scenario
    has the targets its injects carry (#5318), by hostname, else by name. A simulation, a finding or a real
    name has none here.
    """
    kind = (object_reference(ref) or ("", ""))[0]
    if not isinstance(evidence, Mapping):
        return []
    if kind == ASSET:
        return next((names[:1] for key in _ASSET_NAME_KEYS if (names := _names(evidence, key))), [])
    if kind == SCENARIO:
        return _names(evidence, "hostnames") or _names(evidence, "assets")
    return []


def subject_assets(subject_kind: object, subject_ref: object, decision: object, evidence: object) -> tuple[str, ...]:
    """The asset names the subject of a signal adds to those its gate decision matched (pure).

    A real asset subject is its own name. A reference adds nothing once the decision matched the inventory;
    before, it gives what its evidence names (:func:`evidence_names`), and :data:`UNNAMED_ASSET` for an asset
    nothing names, so its case never reads as naming no device. A finding is never an asset (#4418).
    """
    if subject_kind != "asset" or not subject_ref:
        return ()
    found = object_reference(subject_ref)
    if found is None:
        return (str(subject_ref),)
    from app.services.ctem_primary_assets import decision_assets

    if found[0] == FINDING or decision_assets(decision):
        return ()
    names = evidence_names(subject_ref, evidence)
    return tuple(names) if names or found[0] != ASSET else (UNNAMED_ASSET,)


def is_asset_reference(subject_kind: object, subject_ref: object) -> bool:
    """Whether a signal is about one OpenAEV asset it names by id: every name of its evidence is that asset."""
    return subject_kind == "asset" and (object_reference(subject_ref) or ("",))[0] == ASSET


def reference_evidence() -> Any:
    """The evidence column of a reference signal, ``NULL`` on any other row.

    For a read of many signals that needs the names of the few whose subject is a reference.
    """
    from sqlalchemy import case, func, null

    from app.models.ctem_signal import CtemSignal

    return case((func.lower(CtemSignal.subject_ref).like("openaev %"), CtemSignal.evidence), else_=null()).label(
        "evidence"
    )
