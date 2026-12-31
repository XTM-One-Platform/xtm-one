# SPDX-License-Identifier: Apache-2.0

"""The threat package of a case, its reference and its review."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_status, gate_answers, gate_pairs
from app.services.ctem.cases import cases as rules
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events

#: What happened at a gate of the fleet's approval catalog (CTEM-34, #916). ``cancelled``: the wait ended
#: without an answer, its decision withdrawn or the case closed (#4777); it moves no status.
GATE_OUTCOMES: tuple[str, ...] = ("passed_automatically", "waited", "answered", "cancelled")


#: The gate whose outcome is bound to the threat package it was filed for (#4177).
REVIEW_GATE_KEY = "ctem.analyst_review"


#: The head of a package reference stored in the ``issue`` column of a review gate event (#4177).
PACKAGE_REF_LEAD = "package:"


def package_ref(package: dict[str, Any] | None) -> str | None:
    """The reference of a threat package a review gate is bound to (#4177), ``None`` without a Grouping.

    ``package:<grouping uuid>`` then ``@<draft id>`` when the package sits in a
    draft (its page is the draft page). The UUID is the one *package* names,
    its internal id or the UUID of a ``grouping--<uuid>`` it was given as. In
    OpenCTI these are not the same Grouping identity: the standard id is a
    UUIDv5 of the Grouping's contributing properties, and a Grouping created in
    a draft can get another internal id once the draft is validated (#4863).
    The reference is therefore only compared as written here; whether a live
    Grouping of another UUID is the approved one is read in OpenCTI by
    ``threat_package_live.verify_package`` (its standard id).
    """
    if not isinstance(package, dict):
        return None
    found = _GROUPING_ID.match(str(package.get("grouping_id") or "").strip())
    if found is None:
        return None
    ref = f"{PACKAGE_REF_LEAD}{found.group(1).lower()}"
    draft = _DRAFT_ID.search(str(package.get("url") or "").strip())
    return f"{ref}@{draft.group(1).lower()}" if draft else ref


def parse_package_ref(ref: str | None) -> tuple[str, str] | None:
    """``(grouping uuid, draft id or '')`` of a :func:`package_ref`, ``None`` when *ref* is none."""
    text = (ref or "").strip()
    if not text.startswith(PACKAGE_REF_LEAD):
        return None
    grouping, _, draft = text[len(PACKAGE_REF_LEAD) :].partition("@")
    return (grouping, draft) if grouping else None


def same_package(ref: str | None, package: dict[str, Any] | None) -> bool:
    """Whether *package* is the package *ref* was filed for (#4177).

    The same Grouping UUID, and, when both sit in a draft, the same draft: a
    package rebuilt in another draft is another package, even under an equal
    Grouping id. A package validated into the live graph loses its draft page
    and may get another internal id (#4863): this pure comparison then answers
    ``False``; the record-time check (``threat_package_live.verify_package``)
    accepts that live Grouping when its standard id is the approved one's.
    """
    bound = parse_package_ref(ref)
    current = parse_package_ref(package_ref(package))
    if bound is None or current is None:
        return False
    if bound[0] != current[0]:
        return False
    return not (bound[1] and current[1] and bound[1] != current[1])


def gate_package_ref(events: list[Any], gate: dict[str, Any], current: dict[str, Any] | None) -> str | None:
    """The package reference a review gate write is bound to (#4177), ``None`` for any other gate.

    An answer keeps the reference its decision was filed for (its draft
    included), once :func:`review_package_refusal` let it through; a wait or a
    pass is bound to *current*, the package the case records with this write.
    """
    if str(gate.get("key") or "").strip() != REVIEW_GATE_KEY:
        return None
    if str(gate.get("outcome") or "") == "answered":
        asked = _asked_review(events)
        bound = getattr(asked, "issue", None) if asked is not None else None
        if parse_package_ref(bound) is not None:
            return bound
    return package_ref(current)


def _asked_review(events: list[Any]) -> Any | None:
    """The newest wait of the review gate, less the one a merge brought and ended (#7441); ``None`` when none."""
    return next(
        (
            e
            for e in reversed(gate_pairs.without_item_ends(events))
            if e.kind == "gate" and e.from_value == REVIEW_GATE_KEY and e.to_value == "waited"
        ),
        None,
    )


def _recorded_package(events: list[Any]) -> dict[str, Any] | None:
    """The newest ``threat_package`` of *events* as ``{grouping_id, url}``, ``None`` when none."""
    rows = [e for e in events if e.kind == "threat_package" and e.to_value]
    if not rows:
        return None
    newest = rows[-1]
    return {"grouping_id": newest.to_value, "url": newest.evidence}


def review_package_refusal(events: list[Any], gate: dict[str, Any], current: dict[str, Any] | None) -> str | None:
    """Why a write of the review gate is refused for the case's current package (#4177), else ``None``. Pure.

    *events* is the case history before the write, *gate* the gate written and
    *current* the package the case records now (the one this write records
    included). An answer applies only to the package its decision was filed
    for: ``answered`` is refused once the package changed (the reviewed draft is
    gone, or the package was rebuilt). A decision still waiting keeps waiting
    for its person whatever the level now says: ``passed_automatically`` is
    refused while the newest review gate waits on the same package. A gate filed
    before the reference existed carries none and is never refused for it.
    *events* are in history order, oldest first (``case_history.events_of``).
    """
    if str(gate.get("key") or "").strip() != REVIEW_GATE_KEY:
        return None
    outcome = str(gate.get("outcome") or "")
    asked = _asked_review(events)
    own = gate_pairs.without_item_ends(events)
    newest = next((e for e in reversed(own) if e.kind == "gate" and e.from_value == REVIEW_GATE_KEY), None)
    bound = getattr(asked, "issue", None) if asked is not None else None
    # The package the case recorded before this write: a rebuild into another draft shows there first,
    # and a live page written in the same call as the answer carries no draft of its own.
    recorded = _recorded_package(events)
    moved = not same_package(bound, current) or (recorded is not None and not same_package(bound, recorded))
    if outcome == "answered" and parse_package_ref(bound) is not None and moved:
        return (
            "the analyst review (ctem.analyst_review) was filed for another threat package than the one this case "
            f"records now (filed for {bound}, now {package_ref(current) or 'no package'}): an answer applies only to "
            "the package it was filed for, never to a rebuilt or replaced draft. File the review again for the "
            "current package (gate outcome waited, a new decision with the new draft link), or, only when the "
            "fleet's current level runs the review without approval, record it passed_automatically with by "
            "'level' followed by the level, never under the person's name"
        )
    if (
        outcome == "passed_automatically"
        and newest is not None
        and newest.to_value == "waited"
        and parse_package_ref(newest.issue) is not None
        and same_package(newest.issue, current)
    ):
        return (
            "the analyst review (ctem.analyst_review) of this package already waits for a person: a decision "
            "filed under one autonomy level keeps waiting for its person when the level changes, the level in "
            "force at the filing wins for it. Wait for the answer; a new level applies to the reviews filed after it"
        )
    return None


def record_gate(
    db: AsyncSession,
    case: CtemCase,
    *,
    key: str,
    outcome: str,
    by: str = "",
    option: str = "",
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    package: str | None = None,
    history: Iterable[Any] | None = None,
    work_item_id: str | None = None,
) -> CtemCase:
    """Write a loop gate on the case's history (CTEM-34, #916): passed automatically, waited or answered.

    *key* is a gate of the CTEM catalog (``builtin_fleet_docs.CTEM_GATE_KEYS``);
    *by* names what let it run (the autonomy level or the pin) or who answered;
    *option* the option chosen. One ``gate`` event: ``from`` the key, ``to`` the
    outcome, ``reason`` the by, ``evidence`` the option, so the loop trace shows
    every gate, never hides an automatic pass. The gate also moves the case
    status (``case_status.after_gate``, #1503). *package* is the
    :func:`package_ref` a review gate is bound to (#4177), kept in ``issue``
    (a gate names no member): the package the decision was filed for, passed
    or answered for. *history* (the case events before this write) makes a ``waited``
    idempotent (#4839): when the newest event of the gate already waits, unanswered, the
    gate is not asked a second time (the loop, then the SLA breach path, 44 s apart). *work_item_id*
    names the decision item the gate waits or was answered on (#6055): a case may carry several gates of
    one key, and each pairs its own wait and answer. The caller commits.
    """
    from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS

    key = (key or "").strip()
    if key not in CTEM_GATE_KEYS:
        raise rules.CaseRuleError(f"unknown gate {key!r}: one of {', '.join(CTEM_GATE_KEYS)}")
    if outcome not in GATE_OUTCOMES:
        raise rules.CaseRuleError(f"unknown gate outcome {outcome!r}: one of {', '.join(GATE_OUTCOMES)}")
    item_id = str(work_item_id or "").strip()[:36] or None
    if outcome == "waited" and history is not None and gate_answers.unpaired_waited(history, key) is not None:
        # Already asked and not answered yet: one ask, one answer.
        return case
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "gate",
            now or datetime.now(UTC),
            from_value=key,
            to_value=outcome,
            reason=(by or "").strip()[:300] or None,
            evidence=(option or "").strip()[:300] or None,
            issue=(package or "")[:220] if key == REVIEW_GATE_KEY and parse_package_ref(package) else None,
            work_item_id=item_id,
        )
    )
    # The gate moves the case status (#1503): waited parks it on a person, the answer moves it on.
    moved = case_status.after_gate(case, now or datetime.now(UTC), key=key, outcome=outcome, by=by, actor=actor)
    if moved is not None:
        db.add(moved)
    return case


#: An OpenCTI object id: its internal UUID or its STIX id ``grouping--<uuid>`` (CTEM-16-UI, #1115).
_GROUPING_ID = re.compile(
    r"^(?:grouping--)?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)


#: An OpenCTI Grouping page: ``https://host/dashboard/analyses/groupings/<uuid>``.
GROUPING_URL = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/groupings/([0-9a-fA-F-]{36})(?:/[A-Za-z0-9._-]*)?$"
)


#: An OpenCTI draft page: ``https://host/dashboard/data/import/draft/<uuid>`` (#1453). A Grouping
#: drafted inside a draft has no live page until the draft is validated: its link is the draft's.
DRAFT_URL = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/data/import/draft/[0-9a-fA-F-]{36}(?:/[A-Za-z0-9._-]*)?$"
)


#: The draft id of a draft page (#4177).
_DRAFT_ID = re.compile(r"/data/import/draft/([0-9a-fA-F-]{36})(?:/|$)")


def record_threat_package(
    db: AsyncSession,
    case: CtemCase,
    package: dict[str, Any],
    previous: dict[str, Any] | None = None,
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Attach the threat package the review step drafted to the case (CTEM-16-UI, #1115).

    *package* is ``{grouping_id, name, url, coverage_id}``: the OpenCTI Grouping
    the orchestrator drafted (``create_opencti_container``), its name, its
    OpenCTI page (the draft holding it while the package is drafted, #1453;
    the Grouping page once the draft is validated), and the security coverage requested on it
    (``manage_opencti_security_coverage`` action ``create``), when requested.
    One ``threat_package`` event: ``to`` the Grouping id, ``reason`` the name,
    ``evidence`` the url, ``from`` the coverage id; the view serves the name,
    the url and the ids only to a viewer who reads OpenCTI. *previous* is the
    package already attached: the same package again writes nothing. Never
    moves the case state. The caller commits.
    """
    if not isinstance(package, dict):
        raise rules.CaseRuleError("threat_package must be an object with grouping_id, name, url and coverage_id")
    grouping_id = str(package.get("grouping_id") or "").strip()
    found = _GROUPING_ID.match(grouping_id)
    if found is None:
        raise rules.CaseRuleError(
            "threat_package.grouping_id must be the OpenCTI Grouping id (its UUID, or its STIX id: grouping-- then the UUID)"
        )
    url = str(package.get("url") or "").strip()
    match = GROUPING_URL.match(url) if url else None
    drafted = bool(url) and DRAFT_URL.match(url) is not None
    if url and not drafted and (match is None or match.group(1).lower() != found.group(1).lower()):
        raise rules.CaseRuleError(
            "threat_package.url must be the OpenCTI draft page holding the package while it is drafted "
            "(/dashboard/data/import/draft/ then the draft id), or the Grouping page once the draft is validated"
        )
    name = str(package.get("name") or "").strip()[:300]
    coverage_id = str(package.get("coverage_id") or "").strip()[:300]
    stored = {"grouping_id": grouping_id, "name": name or None, "url": url or None, "coverage_id": coverage_id or None}
    if previous and all(previous.get(k) == v for k, v in stored.items()):
        return case
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "threat_package",
            now or datetime.now(UTC),
            from_value=stored["coverage_id"],
            to_value=grouping_id,
            reason=stored["name"],
            evidence=stored["url"],
        )
    )
    moved = case_status.after_triage(case, now or datetime.now(UTC), actor=actor, what="threat package")
    if moved is not None:
        db.add(moved)
    return case
