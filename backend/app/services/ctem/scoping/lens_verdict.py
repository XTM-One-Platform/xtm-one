# SPDX-License-Identifier: Apache-2.0

"""The settled verdict of the has-STIX-type lens."""

from __future__ import annotations

#: The provider and the evidence ``stix_type`` of the signals the rule concerns.
PROVIDER = "opencti"


HAS_STIX_TYPE = "relationship:has"


#: The decision reason of a subject that resolved to nothing of the organization.
UNRESOLVED_REASON = "subject_unresolved"


def settled_lens(provider: object, evidence: object, reason_code: object, lens: str) -> str:
    """The lens an OpenCTI ``has`` signal takes after its decision; any other signal keeps *lens* (pure)."""
    if provider != PROVIDER or not isinstance(evidence, dict) or evidence.get("stix_type") != HAS_STIX_TYPE:
        return lens
    return "world" if reason_code == UNRESOLVED_REASON else "inside"
