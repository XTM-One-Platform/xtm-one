# SPDX-License-Identifier: Apache-2.0

"""The versions a validation read."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.ctem.core import reopened_proof
from app.services.ctem.core.one_line import one_line

#: The evidence types whose conclusive entry verifies a running version it read (#2980).
VERIFYING_EVIDENCE: tuple[str, ...] = ("exposure", "remediation")


def validated_versions(validations: Any) -> list[dict[str, str]]:
    """The running versions conclusive validations read on the hosts, newest entry first (pure, #2980).

    Only an entry with ``conclusive`` true and ``evidence_type`` exposure or remediation
    counts: a detection test or an inconclusive pass never verifies a version, nor does a pass recorded before
    the case was reopened for that asset (#7343). Each row is
    ``{asset, product, version, provider, ref, at}``.
    """
    rows: list[dict[str, str]] = []
    entries = [v for v in validations or () if isinstance(v, Mapping)]
    for entry in sorted(entries, key=lambda v: str(v.get("at") or ""), reverse=True):
        if entry.get("conclusive") is not True or entry.get("evidence_type") not in VERIFYING_EVIDENCE:
            continue
        for row in entry.get("running_versions") or ():
            if not isinstance(row, Mapping) or not one_line(row.get("version")):
                continue
            if reopened_proof.overruled_for(entry, [str(row.get("asset") or "")]):
                continue
            rows.append(
                {
                    "asset": one_line(row.get("asset")),
                    "product": one_line(row.get("product")),
                    "version": one_line(row.get("version")),
                    "provider": one_line(entry.get("provider")),
                    "ref": one_line(entry.get("ref")),
                    "at": one_line(entry.get("at")),
                }
            )
    return rows
