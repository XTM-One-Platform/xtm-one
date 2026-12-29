# SPDX-License-Identifier: Apache-2.0

"""The scoping verdict of a case."""

from __future__ import annotations

import re
from typing import Any

from app.models.ctem_case import CtemCase

#: The verdicts of the scoping phase.
SCOPING_UNPROVEN = "unproven"


SCOPING_NOT_AFFECTED = "proven not affected"


SCOPING_AFFECTED = "proven affected"


#: Every verdict a scoping note may state, in the order a refusal names them (#7076).
SCOPING_VERDICTS: tuple[str, ...] = (SCOPING_AFFECTED, SCOPING_NOT_AFFECTED, SCOPING_UNPROVEN)


_ANY_SCOPING_VERDICT = "|".join(SCOPING_VERDICTS)


#: The scoping verdict a case note states (``Verdict scoping: <verdict>``), the case's own newest one
#: holding over a folded case's (``ctem_case_scoping_origin.current_scoping``, #6450).
_SCOPING_VERDICT = re.compile(rf"verdict\s+scoping\s*:\s*`?\s*({_ANY_SCOPING_VERDICT})", re.I)


#: The same with Markdown bold around the label or the verdict (#7076).
_SCOPING_VERDICT_BOLD = re.compile(rf"verdict\s+scoping[\s*]*:[\s*`]*({_ANY_SCOPING_VERDICT})", re.I)


def scoping_verdict(note: str | None) -> str | None:
    """The scoping verdict *note* states, lower-case, else None (#4312).

    The bold forms are read only when the note states no plain one, so a note read before #7076 keeps its verdict.
    """
    found = _SCOPING_VERDICT.search(note or "") or _SCOPING_VERDICT_BOLD.search(note or "")
    return found.group(1).lower() if found else None


def scoping_verdict_required(field: str) -> str:
    """Why *field* is refused beside a note that states no scoping verdict, naming the ones accepted (#7076)."""
    *others, last = (f'"Verdict scoping: {verdict}"' for verdict in SCOPING_VERDICTS)
    return (
        f"{field} goes with the note that states the scoping verdict: {', '.join(others)} or {last}. "
        "Not relevant is said by relevance.relevant, not here; when a fact stays unread the verdict is "
        f"{SCOPING_UNPROVEN}"
    )


def apply_scoping_verdict(case: CtemCase, verdict: str | None) -> bool:
    """Make the case's SLA follow its newest scoping verdict (#4312); True when the case changed.

    ``unproven``: the SLA is provisional (indicative date, no breach, no escalated mark) and a
    breach already raised is cleared. ``proven not affected``: the SLA holds no breach either.
    ``proven affected``: the SLA runs (a later breach writes one note). The caller commits.
    """
    if verdict is None:
        return False
    provisional = verdict == SCOPING_UNPROVEN
    changed = bool(getattr(case, "sla_provisional", False)) != provisional
    case.sla_provisional = provisional
    if verdict in (SCOPING_UNPROVEN, SCOPING_NOT_AFFECTED) and case.sla_breached_at is not None:
        case.sla_breached_at = None
        changed = True
    return changed


#: What the agent read to state its exposure verdict (#5355): one ``exposure_read`` event written in the
#: same write as its ``Verdict scoping:`` note, at the same instant, ``evidence`` the record as JSON.
EXPOSURE_READ_KIND = "exposure_read"


def scoping_headline(note: str | None, relevance: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What the case header needs of a scoping verdict (#5128, #5329), else None.

    ``{verdict, score, bar}``: the verdict the ``Verdict scoping:`` note states, and the relevance
    score and bar of the structured *relevance* record written with it (``None`` without one). The
    figures are never read from the note's wording: free text named the PIR score first, or said
    "scores 44 against a bar of 50", and the header showed a wrong or empty figure (#5329).
    """
    verdict = scoping_verdict(note)
    if verdict is None:
        return None
    record = relevance or {}
    return {"verdict": verdict, "score": record.get("score"), "bar": record.get("bar")}
