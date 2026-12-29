# SPDX-License-Identifier: Apache-2.0

"""The assets an evidence is about."""

from __future__ import annotations

from app.services.ctem.assets import object_references as ctem_object_references


def subject_assets(subject_kind: object, subject_ref: object, decision: object, evidence: object) -> tuple[str, ...]:
    """The asset names the subject of a signal adds to those its gate decision matched (pure).

    A real asset subject is its own name. A reference adds nothing once the decision matched the inventory;
    before, it gives what its evidence names (:func:`evidence_names`), and :data:`UNNAMED_ASSET` for an asset
    nothing names, so its case never reads as naming no device. A finding is never an asset (#4418).
    """
    if subject_kind != "asset" or not subject_ref:
        return ()
    found = ctem_object_references.object_reference(subject_ref)
    if found is None:
        return (str(subject_ref),)
    from app.services.ctem.assets.primary_assets import decision_assets

    if found[0] == ctem_object_references.FINDING or decision_assets(decision):
        return ()
    names = ctem_object_references.evidence_names(subject_ref, evidence)
    return (
        tuple(names) if names or found[0] != ctem_object_references.ASSET else (ctem_object_references.UNNAMED_ASSET,)
    )
