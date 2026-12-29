# SPDX-License-Identifier: Apache-2.0

"""The leads and keys that mark a decision in a record."""

from __future__ import annotations

#: The payload key of the case's fixed version when the decision was filed.
FILED_FOR_KEY = "filed_for_version"


#: The payload key of the version the case moved to.
RETARGETED_TO_KEY = "retargeted_to"


#: The blocked reason of a re-run gate parked behind an execution fault (read by the stall sweep).
PARKED_REASON_LEAD = "Waits for the execution fault "


#: The ``payload.answer`` key of a held answer the platform applied after a re-check.
APPLIED_AFTER_RECHECK_KEY = "applied_after_recheck"


GATE_KEY = "ctem.remediation.decision"


#: The opening words of the outcome note of a decided remediation (#4361), and of a waiting one.
OUTCOME_DECIDED_HEAD = "**Remediation decided:"


#: The SQL LIKE patterns of a decided outcome note.
DECIDED_NOTE_LIKE = (OUTCOME_DECIDED_HEAD + " %",)


#: The line of the outcome note that names the chosen option's preconditions (#2947, #4361);
#: :func:`preconditions_of_note` reads it back for the mobilize ticket.
PRECONDITIONS_NOTE_HEAD = "**Before applying:**"


def preconditions_of_note(text: str | None) -> list[str]:
    """The preconditions an outcome note names for its chosen option (#2947), else empty."""
    for line in (text or "").splitlines():
        if not line.startswith(PRECONDITIONS_NOTE_HEAD):
            continue
        rest = line[len(PRECONDITIONS_NOTE_HEAD) :]
        return [p.strip() for p in rest.split("; ") if p.strip()]
    return []


#: The case history kind of the scenario record.
SCENARIO_KIND = "scenario"
