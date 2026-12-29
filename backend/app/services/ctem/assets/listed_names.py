# SPDX-License-Identifier: Apache-2.0

"""The assets a signal lists."""

from __future__ import annotations

from app.services.ctem.assets import primary_assets, subject_assets


def listed_assets(subject_kind: object, subject_ref: object, decision: object, evidence: object) -> tuple[str, ...]:
    """The asset names a signal gives its case, as the case page lists them (pure).

    Its subject when it is an asset, then the inventory assets its gate decision matched (#2635),
    read at each count: nothing is stored. An OpenAEV reference is never an affected asset (#4418): the host
    it stands for is (:func:`~app.services.ctem.assets.subject_assets.subject_assets`, #6699).
    """
    own = subject_assets.subject_assets(subject_kind, subject_ref, decision, evidence)
    return tuple(dict.fromkeys([*own, *primary_assets.decision_assets(decision or {})]))
