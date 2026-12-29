# SPDX-License-Identifier: Apache-2.0

"""The words a check of a case is recorded with, and which of them prove it."""

from __future__ import annotations

from typing import Any

#: The remediation kinds a version inventory resolves (a patch or an upgrade): a test never does.
VERSION_REMEDIATIONS: tuple[str, ...] = ("patch", "upgrade")


#: The asset groups one validation reference names in its run order (CTEM-12-UI).
RUN_ORDER_MAX = 20


VALIDATION_EVIDENCE = "validation"


#: How the evidence was read (#4303): ``active`` (a scan or probe that ran against the host) or
#: ``passive`` (a third-party lookup such as a cached internet-scan banner).
ACTIVE_SOURCE = "active"


#: The validation kind written when the source closed every member of a case (CTEM-25).
RESCAN_KIND = "rescan"


#: Validation results that prove the exposure gone (or never there).
PASSING_RESULTS = ("passed", "not_exposed")


def passing(validation: dict[str, Any] | None) -> bool:
    """A pass that proves: an entry marked inconclusive (``conclusive`` false, #1458) proves nothing."""
    return (
        validation is not None
        and validation.get("result") in PASSING_RESULTS
        and validation.get("conclusive") is not False
    )
