# SPDX-License-Identifier: Apache-2.0

"""Where the Grouping of a CTEM threat package really is in OpenCTI (#1547).

A threat package recorded with the Grouping page reads ``validated``
(``ctem_cases_view.threat_package_state``), so that page is only true once the
Grouping resolves in OpenCTI's live graph. A Grouping still inside an open
draft has no live page: its package must carry the draft page and read
``drafted``. This module reads it with an acting user's own OpenCTI access
(``ctem_metrics_collector._user_creds``, never a system token):

- :func:`grouping_placement`: ``live``, ``draft`` (with the open draft holding
  it), ``absent`` (not in the live graph nor in an open draft the user reads)
  or ``unknown`` (OpenCTI did not answer, or no access).
- :func:`verify_package`: the record-time check of ``update_ctem_case``: a
  Grouping page is kept when live, replaced by the draft page when the
  Grouping sits in an open draft, refused otherwise.
- :func:`repair_stored_packages`: the one-off administrator repair of the
  packages already stored with a Grouping page (dry run by default).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.integrations.providers.opencti._common import _DRAFT_HEADER, _graphql
from app.integrations.providers.opencti.capabilities import attach_probe
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import ctem_cases as rules
from app.services.ctem_metrics_collector import _user_creds

logger = logging.getLogger(__name__)

LIVE = "live"
DRAFT = "draft"
ABSENT = "absent"
UNKNOWN = "unknown"

#: Most open drafts searched for one Grouping.
DRAFT_SEARCH_CAP = 25
#: Most stored packages one repair call re-reads.
REPAIR_CAP = 500

_GROUPING = "query CtemGroupingPlacement($id: String!) { grouping(id: $id) { id } }"
_GROUPING_STANDARD_ID = "query CtemGroupingStandardId($id: String!) { grouping(id: $id) { id standard_id } }"
_DRAFT_STATUS = "query CtemPackageDraftStatus($id: String!) { draftWorkspace(id: $id) { id draft_status } }"
_OPEN_DRAFTS = (
    "query CtemOpenDrafts { draftWorkspaces(filters: { mode: and, filters: "
    '[{ key: "draft_status", values: ["open"] }], filterGroups: [] }) { edges { node { id } } } }'
)


@dataclass(frozen=True)
class Placement:
    """Where one Grouping is: :data:`LIVE`, :data:`DRAFT`, :data:`ABSENT` or :data:`UNKNOWN`."""

    where: str
    base_url: str = ""
    draft_id: str = ""
    detail: str = ""

    @property
    def draft_page(self) -> str:
        return f"{self.base_url.rstrip('/')}/dashboard/data/import/draft/{self.draft_id}" if self.draft_id else ""


async def _resolves(
    client: Any, base_url: str, headers: dict[str, str], grouping_id: str, *, draft_id: str = ""
) -> bool | None:
    """Whether *grouping_id* resolves in the live graph (no *draft_id*) or inside that draft; ``None`` unread.

    The headers carry the capability probe (``attach_probe``) as every background
    CTEM read does: a read the user's role cannot pass is never sent.
    """
    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    if draft_id:
        sent[_DRAFT_HEADER] = draft_id
    probed = attach_probe(sent, base_url)
    data, err = await _graphql(client, base_url, probed, _GROUPING, {"id": grouping_id}, live=not draft_id)
    if err:
        logger.info("CTEM threat package: Grouping read failed (draft %s): %s", draft_id or "live", err)
        return None
    return bool(((data or {}).get("grouping") or {}).get("id"))


async def grouping_placement(
    db: AsyncSession, user_id: str, grouping_id: str, *, draft_first: bool = False
) -> Placement:
    """Where *grouping_id* is for *user_id*'s own OpenCTI read (see the module docstring).

    *draft_first* (#1573): an open draft holding the Grouping wins over the live
    graph, for a package whose review did not approve it: an entity that exists
    live and is edited in a draft is still a drafted package.

    The caller's transaction stays open (#4864): ``update_ctem_case`` reads the
    placement in the middle of its write, so releasing the connection here would
    commit the writes staged before a refusal that answers "Nothing was changed".
    """
    try:
        cred = await _user_creds(db, user_id, "opencti", release=False)
    except Exception as exc:
        logger.info("CTEM threat package: OpenCTI access unreadable: %s", format_exception_message(exc))
        cred = None
    if cred is None:
        return Placement(UNKNOWN, detail="no OpenCTI access for this user")
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            live = await _resolves(client, base_url, headers, grouping_id)
            if live and not draft_first:
                return Placement(LIVE, base_url)
            if live is None:
                return Placement(UNKNOWN, base_url, detail="OpenCTI did not answer the live graph read")
            data, err = await _graphql(
                client, base_url, attach_probe(dict(headers), base_url), _OPEN_DRAFTS, {}, live=True
            )
            if err:
                return Placement(UNKNOWN, base_url, detail="OpenCTI did not list its open drafts")
            edges = ((data or {}).get("draftWorkspaces") or {}).get("edges") or []
            drafts = [str((e or {}).get("node", {}).get("id") or "") for e in edges][:DRAFT_SEARCH_CAP]
            for draft_id in filter(None, drafts):
                if await _resolves(client, base_url, headers, grouping_id, draft_id=draft_id):
                    return Placement(DRAFT, base_url, draft_id=draft_id)
    except Exception as exc:
        logger.warning("CTEM threat package: OpenCTI read failed: %s", format_exception_message(exc))
        return Placement(UNKNOWN, base_url, detail="OpenCTI could not be read")
    return Placement(LIVE if live else ABSENT, base_url)


def _grouping_page_of(package: dict[str, Any]) -> bool:
    from app.services import ctem_case_loop as loop

    url = str(package.get("url") or "").strip()
    return bool(url) and loop._DRAFT_URL.match(url) is None and loop._GROUPING_URL.match(url) is not None


def _not_approved(review: str | None) -> bool:
    from app.services import ctem_cases_view as view_of

    return review in (view_of.REVIEW_WAITING, view_of.REVIEW_REJECTED, view_of.REVIEW_REPLAN)


#: The refusal of a live Grouping the approved review did not cover (#4177).
NOT_THE_APPROVED_PACKAGE = (
    "threat_package.url is the Grouping page of {current}, but the case's analyst review (ctem.analyst_review) "
    "approved {approved}: an approval covers only the package it was filed for. File the review again for this "
    "package (gate outcome waited, a new decision with its draft link), or, only when the fleet's current level "
    "runs the review without approval, record it passed_automatically for this package, then record the page"
)


def _refuse_unapproved_grouping(
    package: dict[str, Any], approved: str | None, previous: dict[str, Any] | None = None
) -> None:
    """Refuse a live Grouping the approved review is not bound to (#4177); an unbound approval passes.

    A live page carries no draft, so the draft is read on *previous*, the package
    the case recorded before this one: a Grouping drafted in another draft than
    the approved one (a rebuild under the same id) is refused too.
    """
    from app.services import ctem_case_loop as loop

    bound = loop.parse_package_ref(approved)
    current = loop.parse_package_ref(loop.package_ref(package))
    if bound is None or current is None:
        return
    if bound[0] == current[0]:
        before = loop.parse_package_ref(loop.package_ref(previous))
        if not bound[1] or before is None or before[0] != current[0] or not before[1] or before[1] == bound[1]:
            return
        current_name, approved_name = f"draft {before[1]}", f"draft {bound[1]}"
    else:
        current_name, approved_name = f"Grouping {current[0]}", f"Grouping {bound[0]}"
    raise rules.CaseRuleError(NOT_THE_APPROVED_PACKAGE.format(current=current_name, approved=approved_name))


async def _standard_id_of(
    client: Any, base_url: str, headers: dict[str, str], grouping_id: str, *, draft_id: str = ""
) -> str:
    """The ``standard_id`` (``grouping--<uuid5>``) of *grouping_id*, live or inside *draft_id*; ``''`` unread."""
    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    if draft_id:
        sent[_DRAFT_HEADER] = draft_id
    data, err = await _graphql(
        client, base_url, attach_probe(sent, base_url), _GROUPING_STANDARD_ID, {"id": grouping_id}, live=not draft_id
    )
    if err:
        return ""
    return str(((data or {}).get("grouping") or {}).get("standard_id") or "").strip().lower()


async def _draft_status_of(client: Any, base_url: str, headers: dict[str, str], draft_id: str) -> str:
    """The ``draft_status`` of *draft_id* (``open``, ``validated``...), ``''`` when unread or gone."""
    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    data, err = await _graphql(
        client, base_url, attach_probe(sent, base_url), _DRAFT_STATUS, {"id": draft_id}, live=True
    )
    if err:
        return ""
    return str(((data or {}).get("draftWorkspace") or {}).get("draft_status") or "").strip().lower()


async def _validated_from_approved_draft(
    db: AsyncSession,
    user_id: str,
    package: dict[str, Any],
    approved: str | None,
    previous: dict[str, Any] | None,
) -> bool:
    """Whether a live Grouping of another internal id is the approved package once its draft was applied (#4863).

    OpenCTI can give a Grouping created in a draft a new internal id when the
    draft is validated; its ``standard_id`` (``grouping--<uuid5>``) survives.
    The live Grouping is the approved one when its standard id equals the
    approved Grouping's (read in the approved draft, then live). When either
    standard id cannot be read, it is the approved one only when the package
    recorded before (*previous*) sat in the approved draft and that draft is no
    longer open: the review follows its draft once applied. A package recorded
    in another draft than the approved one is never accepted (#4177), whatever
    its standard id.
    """
    from app.services import ctem_case_loop as loop

    bound = loop.parse_package_ref(approved)
    current = loop.parse_package_ref(loop.package_ref(package))
    if bound is None or current is None or bound[0] == current[0]:
        return False
    before = loop.parse_package_ref(loop.package_ref(previous))
    if before is not None and before[1] and bound[1] and before[1] != bound[1]:
        return False
    try:
        # Inside the caller's write (#4864): never commit it.
        cred = await _user_creds(db, user_id, "opencti", release=False)
    except Exception as exc:
        logger.info("CTEM threat package: OpenCTI access unreadable: %s", format_exception_message(exc))
        cred = None
    if cred is None:
        return False
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            live_standard = await _standard_id_of(client, base_url, headers, current[0])
            approved_standard = ""
            if bound[1]:
                approved_standard = await _standard_id_of(client, base_url, headers, bound[0], draft_id=bound[1])
            if not approved_standard:
                approved_standard = await _standard_id_of(client, base_url, headers, bound[0])
            if live_standard and approved_standard:
                return live_standard == approved_standard
            if not bound[1] or before is None or before[0] != bound[0] or before[1] != bound[1]:
                return False
            status = await _draft_status_of(client, base_url, headers, bound[1])
            return bool(status) and status != "open"
    except Exception as exc:
        logger.warning("CTEM threat package: OpenCTI read failed: %s", format_exception_message(exc))
        return False


async def verify_package(
    db: AsyncSession,
    user_id: str,
    package: Any,
    review: str | None = None,
    approved: str | None = None,
    previous: dict[str, Any] | None = None,
) -> Any:
    """*package* as it may be recorded: a Grouping page only once the Grouping is live.

    A Grouping found inside an open draft is recorded with that draft's page
    (``drafted``); one OpenCTI cannot place is refused (:class:`CaseRuleError`),
    so a Grouping page is never stored on trust. Anything but a Grouping page
    is returned as given (``record_threat_package`` validates it). *review* is
    the case's ``ctem_cases_view.review_outcome`` (#1573): while the review
    waits, was refused or asked for a re-plan, an open draft holding the
    Grouping wins over the live graph, and a Grouping found in none is refused.
    Until the review approved, no gate written yet included (#2089), a package
    with a draft page or no page is read too: its Grouping found in the live
    graph and in no open draft was written live before any approval, and is
    refused (create a draft first). *approved* is the package reference the
    approved review is bound to (``ctem_cases_view.approved_package``, #4177):
    a live Grouping page is kept only for that Grouping, validated from that
    draft when the approval named one (*previous*, the package recorded before,
    names the draft it was validated from); an approval written before the
    binding carries none and keeps the former rule. A live Grouping whose
    internal id changed when the approved draft was applied is the approved
    package (#4863): same ``standard_id``, or, unread, the previous package sat
    in the approved draft and that draft is validated.
    """
    if not isinstance(package, dict):
        return package
    held = _not_approved(review)
    if not _grouping_page_of(package):
        grouping_id = str(package.get("grouping_id") or "").strip()
        if (held or review is None) and grouping_id:
            await _refuse_live_before_review(db, user_id, grouping_id)
        return package
    placement = await grouping_placement(db, user_id, str(package.get("grouping_id") or "").strip(), draft_first=held)
    if placement.where == DRAFT:
        return {**package, "url": placement.draft_page}
    if placement.where == LIVE and held:
        raise rules.CaseRuleError(
            "threat_package.url is the Grouping page but the case's analyst review (ctem.analyst_review) did not "
            "approve the package: record the draft page while the review waits, is refused or asks for a re-plan, "
            "and the Grouping page once the review is approved and the draft applied"
        )
    if placement.where == LIVE:
        try:
            _refuse_unapproved_grouping(package, approved, previous)
        except rules.CaseRuleError:
            if not await _validated_from_approved_draft(db, user_id, package, approved, previous):
                raise
        return package
    if placement.where == ABSENT:
        raise rules.CaseRuleError(
            "threat_package.url is the Grouping page but the Grouping is neither in OpenCTI's live graph nor in "
            "an open draft you can read: record the draft page (/dashboard/data/import/draft/ then the draft id) "
            "while the package is drafted, and the Grouping page once the draft is validated"
        )
    raise rules.CaseRuleError(
        "threat_package.url is the Grouping page but whether the Grouping is in OpenCTI's live graph could not "
        f"be read ({placement.detail}): record the draft page while the package is drafted, or try again"
    )


#: The refusal of a package written live before its review approved it (#2089).
LIVE_BEFORE_REVIEW = (
    "threat_package.grouping_id is in OpenCTI's live graph and in no open draft, but the case's analyst review "
    "(ctem.analyst_review) has not approved the package: create a draft first (create_opencti_draft), write "
    "the package in it and record the draft page; the package reaches the live graph only when the approved "
    "review validates the draft (apply_opencti_draft)"
)


async def _refuse_live_before_review(db: AsyncSession, user_id: str, grouping_id: str) -> None:
    """Refuse a Grouping placed in the live graph alone while the review is held (#2089).

    Draft first: a Grouping inside an open draft passes, whether or not it also
    exists live (an edit of a live object is still a drafted package). One
    OpenCTI cannot place passes as given: the draft page or the empty page
    keeps the package ``drafted``, and an unreadable OpenCTI never blocks a case.
    """
    placement = await grouping_placement(db, user_id, grouping_id, draft_first=True)
    if placement.where == LIVE:
        raise rules.CaseRuleError(LIVE_BEFORE_REVIEW)


async def is_case_package_draft(db: AsyncSession, draft_id: str) -> bool:
    """Whether *draft_id* holds the threat package a CTEM case records now (#2089).

    True when the newest ``threat_package`` event of a case of the primary
    organization carries that draft's page (``/data/import/draft/<draft_id>``).
    It bounds what a gated CTEM run may discard with ``delete_opencti_draft``:
    the draft of a case's own package, never an analyst's or another draft.
    """
    did = (draft_id or "").strip().lower()
    try:
        uuid.UUID(did)
    except ValueError:
        return False
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return False
    suffix = f"/data/import/draft/{did}"
    found = await db.execute(
        select(CtemCaseEvent.case_id)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(
            CtemCase.organization_id == primary.id,
            CtemCaseEvent.kind == "threat_package",
            CtemCaseEvent.evidence.ilike(f"%{suffix}%"),
        )
        .distinct()
    )
    case_ids = found.scalars().all()
    for case_id in case_ids:
        newest = (
            await db.execute(
                select(CtemCaseEvent.evidence)
                .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "threat_package")
                .order_by(CtemCaseEvent.at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        page = str(newest or "").strip().lower().rstrip("/")
        if page.endswith(suffix) or f"{suffix}/" in page:
            return True
    return False


async def repair_stored_packages(
    db: AsyncSession, organization_id: uuid.UUID, user_id: str, *, dry_run: bool = True, now: datetime | None = None
) -> dict[str, Any]:
    """Re-read every case's newest package stored with a Grouping page and correct the wrong ones (#1547, #1573).

    Read with *user_id*'s own OpenCTI access (the administrator who runs it). A
    Grouping inside an open draft gets a new ``threat_package`` event with the
    draft page; one absent from the live graph and from every open draft gets
    one with no page (both read ``drafted``); a live one, or one that cannot be
    read, is left as it is (``unreadable`` counts those). A case whose analyst
    review did not approve the package (waiting, refused, re-plan; #1573) is
    read draft first, and a live Grouping with no draft gets no page either:
    its page was never the approved one. ``review`` names that outcome per
    case. A demo copy (#3475) is never read or written: its copied history stays static.
    *dry_run* writes nothing. The caller commits.
    """
    from app.services import ctem_cases_view as view_of

    rows = (
        await db.execute(
            select(CtemCaseEvent)
            .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.demo.is_(False),
                CtemCaseEvent.kind.in_(("threat_package", "gate")),
            )
            .order_by(CtemCaseEvent.at.asc())
        )
    ).scalars()
    newest: dict[uuid.UUID, CtemCaseEvent] = {}
    gates: dict[uuid.UUID, list[CtemCaseEvent]] = {}
    for row in rows:
        if row.kind == "gate":
            gates.setdefault(row.case_id, []).append(row)
        elif row.kind == "threat_package":
            newest[row.case_id] = row
    candidates = [row for row in newest.values() if row.to_value and _grouping_page_of({"url": row.evidence})]
    corrected: list[dict[str, Any]] = []
    unreadable = 0
    at = now or datetime.now(UTC)
    for row in candidates[:REPAIR_CAP]:
        review = view_of.review_outcome(gates.get(row.case_id, []))
        held = _not_approved(review)
        placement = await grouping_placement(db, user_id, str(row.to_value), draft_first=held)
        if placement.where == UNKNOWN or (placement.where == LIVE and not held):
            unreadable += placement.where == UNKNOWN
            continue
        page = placement.draft_page or None
        corrected.append(
            {
                "case_id": str(row.case_id),
                "grouping_id": row.to_value,
                "placement": placement.where,
                "review": review,
                "url": page,
            }
        )
        if not dry_run:
            db.add(
                CtemCaseEvent(
                    case_id=row.case_id,
                    actor=rules.SYSTEM_ACTOR,
                    kind="threat_package",
                    at=at,
                    from_value=row.from_value,
                    to_value=row.to_value,
                    reason=row.reason,
                    evidence=page,
                )
            )
    return {
        "dry_run": dry_run,
        "checked": min(len(candidates), REPAIR_CAP),
        "remaining": max(len(candidates) - REPAIR_CAP, 0),
        "corrected": len(corrected),
        "unreadable": unreadable,
        "cases": corrected[:200],
    }
