# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The accepted-risk ledger for the agents (#6744): list, read, record and change its entries.

The entries, the impact of a change and the rights are those of ``/api/v1/ctem-accepted-risks``, read at each call for
the person the turn or run acts for. One rule is the agents' own: a change that accepts less (end, remove, an earlier
date) or accepts nothing (the owner) is made on the agent's reason alone; one that accepts more (record, add, a later
date, no end date) applies a person's answered decision, once, in that person's name
(``gate_answer.answered_acceptance``). A person's words are never rewritten: no argument takes them.
"""

from __future__ import annotations

import json
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_accepted_risk import CtemAcceptedRisk
    from app.services.ctem.risks.accepted_risks import Acceptance, Item

LIST_TOOL = "list_ctem_accepted_risks"
GET_TOOL = "get_ctem_accepted_risk"
RECORD_TOOL = "record_ctem_accepted_risk"
UPDATE_TOOL = "update_ctem_accepted_risk"
#: What the CTEM loop agents hold by their slug; recording an entry of no case is the ``ctem`` tile's.
LOOP_TOOL_NAMES: tuple[str, ...] = (LIST_TOOL, GET_TOOL, UPDATE_TOOL)
_SOURCE = "builtin:ctem"
DEFAULT_LIMIT, MAX_LIMIT = 25, 100
#: The CVEs and the characters of a reason a list row shows; ``get_ctem_accepted_risk`` gives them whole.
ROW_CVES, ROW_REASON = 10, 200
#: The signals one read names; ``signals_held`` counts them all.
SIGNALS_SHOWN = 20
NO_USER = "No user: there are no accepted risks to read."
NOT_FOUND = "No accepted risk with that id that you can see."
BAD_DATE = "{name} must be a day, e.g. 2027-03-31."
NEEDS_ANSWER = (
    "Refused: this accepts more than before, so a person decides it. File a decision keyed ctem:accept-risk:{ref} "
    "that says what is accepted, where and until when, then call again with decision_item_id. Nothing was changed."
)
PAST_ANSWER = "Refused: the person accepted until {until}, not later. Nothing was changed."
FUTURE_FLAWS = "It names a product or a finding: every future flaw of it is accepted too."
#: The fields of a list row, as the entry's own.
_ROW = (
    "id", "title", "subjects", "covers", "accepted_by", "accepted_at", "reason_source", "owner", "expires_at",
    "status", "ending_soon", "end_reason", "origin", "case", "reported", "signals_held",
)  # fmt: skip


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _id(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip())
    except ValueError:
        return None


def _day(value: str, name: str) -> datetime | None:
    """The end of the day *value*, as an accept option carries it; :class:`RiskChangeError` when it is no day."""
    from app.services.ctem.decisions.gate_answer import option_until
    from app.services.ctem.risks.accepted_risk_edit import RiskChangeError

    if not str(value or "").strip():
        return None
    day = option_until({"accepted_until": str(value).strip()})
    if day is None:
        raise RiskChangeError(BAD_DATE.format(name=name))
    return day


def _names(value: Any) -> list[str]:
    values = [value] if isinstance(value, str) else value or []
    return [" ".join(str(v).split()) for v in values if str(v).strip()]


def _items(covers: Any) -> tuple[Item, ...]:
    """The rows an agent gives, where each applies always said; :class:`RiskChangeError` when it is not."""
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.risks.accepted_risk_edit import RiskChangeError

    out: list[Item] = []
    for row in [covers] if isinstance(covers, dict) else covers or []:
        given = row if isinstance(row, dict) else {}
        what, places = _names(given.get("what")), _names(given.get("places"))
        if not what or (given.get("everywhere") is True) == bool(places):
            raise RiskChangeError("Each item gives what is accepted, and where: its places, or everywhere true.")
        out += [ledger.named_item(name, places) for name in what]
    return tuple(out)


def _row(row: dict[str, Any]) -> dict[str, Any]:
    cves, reason = row["cves"], row["reason"] or ""
    return {
        **{name: row[name] for name in _ROW},
        "cves": cves[:ROW_CVES],
        **({"cves_total": len(cves)} if len(cves) > ROW_CVES else {}),
        "reason": reason[:ROW_REASON],
    }


def _named(items: Any) -> dict[str, str]:
    """The note an entry on a product or a finding carries (#6744)."""
    from app.services.ctem.risks import accepted_risks as ledger

    return {"note": FUTURE_FLAWS} if any(k == ledger.NAMED for item in items for k, _ in item.subjects) else {}


def _within_answer(until: datetime | None, no_end_date: bool, accepted: Acceptance, allowed: datetime | None) -> None:
    """Refuse a date past the one the person chose on a card; the date in their own words is read by the agent."""
    from app.models.ctem_accepted_risk import REASON_PERSON
    from app.services.ctem.risks.accepted_risk_edit import RiskChangeError

    if accepted.reason_source == REASON_PERSON or accepted.no_end_date or allowed is None:
        return
    if no_end_date or (until is not None and until > allowed):
        raise RiskChangeError(PAST_ANSWER.format(until=f"{allowed:%Y-%m-%d}"))


def _applied(row: CtemAcceptedRisk, item: Any, answered_at: datetime | None) -> str:
    """Why the decision *item* no longer changes *row*: applied already, or a person changed the entry since (pure)."""
    from app.services.ctem.risks import accepted_risks as ledger

    edits = [line for line in row.history or [] if line.get("change") == "edited"]
    if any(line.get("decision") == str(item) for line in edits):
        return "is applied already"
    since = [line for line in edits if not line.get("agent") and ledger.person_id(line.get("actor"))]
    if answered_at is not None and any(datetime.fromisoformat(line["at"]) > answered_at for line in since):
        return "was answered before the last change made to the entry"
    return ""


def build_accepted_risk_tools(*, user_id: str, agent_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The four functions, acting for *user_id*; *agent_id* is named in the history of what it changes."""
    scope = _id(user_id)

    async def _context(db: AsyncSession) -> tuple[uuid.UUID, str] | str:
        """The organization and vertical, or why nothing is read."""
        from app.models.user import User
        from app.services.ctem.core import access as ctem_access
        from app.services.ctem.core.verticals import normalize_vertical
        from app.services.organizations import get_primary

        primary = await get_primary(db) if scope is not None else None
        if primary is None:
            return NO_USER
        if (reason := await ctem_access.refusal(db, scope, write=False)) is not None:
            return f"Refused: {reason}"
        user = await db.get(User, scope)
        return primary.id, normalize_vertical(getattr(user, "ctem_vertical", None))

    async def _found(db: AsyncSession, raw: str, *, lock: bool = False) -> CtemAcceptedRisk | str:
        """The entry, or the words of a miss: unknown here, or of a case the acting person does not see."""
        from app.models.ctem_accepted_risk import CtemAcceptedRisk
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of

        risk_id, context = _id(raw), await _context(db)
        if isinstance(context, str):
            return context
        organization_id, vertical = context
        query = select(CtemAcceptedRisk).where(
            CtemAcceptedRisk.id == risk_id,
            CtemAcceptedRisk.organization_id == organization_id,
            CtemAcceptedRisk.vertical == vertical,
        )
        row = (await db.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
        if row is None:
            return NOT_FOUND
        if row.case_id is not None:
            found = await store.get_case(db, row.case_id, organization_id=organization_id, for_update=lock)
            rows = found[1] if found else []
            members = [f"{r.source}:{r.external_id}" for r in rows]
            view = await view_of.viewer_view(db, str(scope), vertical, members=members)
            if not view_of.visible_members(rows, view):
                return NOT_FOUND
        return row

    async def _whole(db: AsyncSession, entry: CtemAcceptedRisk, view: Any = None) -> dict[str, Any]:
        from app.services.ctem.risks import accepted_risk_edit as edits
        from app.services.ctem.risks import accepted_risk_view as views
        from app.services.ctem.risks import accepted_risks as ledger

        rows, _ = await views.read_rows(
            db,
            entry.organization_id,
            entry.vertical,
            now=datetime.now(UTC),
            sees=lambda _rows: True,
            only=entry.id,
            view=view,
        )
        detail = views.detail_of(entry, rows[0], await views.names_in(db, entry))
        items = [ledger.item_of(raw) for raw in entry.covers or []]
        # ``items`` says what is covered where: the summary repeats none of its names.
        summary = {"kind": detail["covers"]["kind"], "count": detail["covers"]["count"]}
        refused = await edits.refusal(db, scope, entry)
        return {
            **{**detail, "covers": summary},
            **_named(items),
            "signals": (await views.held_page(db, entry, limit=SIGNALS_SHOWN))[0],
            "change_refusal": refused,
        }

    async def _guarded(call: Any, what: str) -> str:
        """Run *call* on a session: a refusal in plain words, a busy case or a failure said, nothing half written."""
        from app.core.database import async_session
        from app.services.ctem.cases import case_locks
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.reporting.cases_view import ViewRebuildingError
        from app.services.ctem.risks.accepted_risk_edit import RiskChangeError

        try:
            async with async_session() as db:
                answer = await call(db)
                return answer if isinstance(answer, str) else _dump(answer)
        except (RiskChangeError, rules.CaseRuleError) as exc:
            return str(exc)
        except ViewRebuildingError as exc:
            return f"Busy: {exc} Retry; nothing was changed."
        except Exception as exc:
            if case_locks.is_lock_wait(exc):
                return "Busy: this accepted risk or its case is being changed. Retry; nothing was changed."
            logger.warning("CTEM accepted risk %s failed", what, exc_info=True)
            return f"Error: the accepted risk {what} failed right now. Say so; do not guess it."

    async def _list(
        status: Any = None,
        what: str = "",
        place: str = "",
        owner: str = "",
        case_id: str = "",
        expires_before: str = "",
        search: str = "",
        offset: int = 0,
        limit: int = 0,
    ) -> str:
        async def read(db: AsyncSession) -> Any:
            from app.services.ctem.reporting import cases_view as view_of
            from app.services.ctem.risks import accepted_risk_view as views

            context = await _context(db)
            if isinstance(context, str):
                return context
            organization_id, vertical = context
            now = datetime.now(UTC)
            wanted = {
                "status": _names(status) or None,
                "what": what,
                "place": place,
                "owner": _names(owner) or None,
                "case_id": case_id or None,
                "expires_before": _day(expires_before, "expires_before"),
                "search": search,
            }
            view = await view_of.viewer_view(db, str(scope), vertical, stale_ok=True)
            rows, hidden = await views.read_rows(
                db,
                organization_id,
                vertical,
                now=now,
                sees=lambda members: bool(view_of.visible_members(members, view)),
                view=view,
            )
            size = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
            start = max(0, int(offset or 0))
            page = views.page(rows, wanted, sort="expires_at", order="asc", offset=start, limit=size, now=now)
            after = start + size
            return {
                "accepted_risks": [_row(row) for row in page["items"]],
                "total": page["total"],
                "next_offset": after if after < page["total"] else None,
                "counts": page["counts"],
                "hidden": hidden,
            }

        return await _guarded(read, "read")

    async def _get(accepted_risk_id: str = "") -> str:
        async def read(db: AsyncSession) -> Any:
            from app.services.ctem.reporting import cases_view as view_of

            entry = await _found(db, accepted_risk_id)
            if isinstance(entry, str):
                return entry
            # As the page reads it: whether a flaw is known exploited, and what is still reported.
            view = None
            with suppress(view_of.ViewRebuildingError):
                view = await view_of.viewer_view(db, str(scope), entry.vertical, stale_ok=True)
            return await _whole(db, entry, view)

        return await _guarded(read, "read")

    async def _record(
        decision_item_id: str = "",
        title: str = "",
        covers: Any = None,
        expires_at: str = "",
        no_end_date: bool = False,
        owner_user_id: str = "",
        owner_group_id: str = "",
    ) -> str:
        async def write(db: AsyncSession) -> Any:
            from app.models.ctem_accepted_risk import ORIGIN_DIRECT, CtemAcceptedRisk
            from app.models.user import User
            from app.models.work_item import WorkItem
            from app.services.ctem.cases import acceptance_leave, case_publish
            from app.services.ctem.cases.gate_answers import case_decision_key
            from app.services.ctem.decisions.gate_answer import answered_acceptance
            from app.services.ctem.risks import accepted_risk_edit as edits
            from app.services.ctem.risks import accepted_risks as ledger
            from app.services.ctem.scoping import pending_events

            context = await _context(db)
            if isinstance(context, str):
                return context
            organization_id, vertical = context
            if (refused := await edits.refusal(db, scope, None)) is not None:
                return f"Refused: {refused}"
            items, now = _items(covers), datetime.now(UTC)
            if not items or not title.strip():
                return "title and covers are needed: what is accepted, and where."
            item = await db.get(WorkItem, key) if (key := _id(decision_item_id)) else None
            ref = (case_decision_key(item.correlation_key) if item is not None else None) or ("", "")
            # An answer already applied on its case records nothing more here.
            case = SimpleNamespace(id=ref[1])
            reason, allowed, accepted = await answered_acceptance(db, case, decision_item_id, now=now)
            if (refused := await edits.refusal(db, accepted.by, None)) is not None:
                return f"Refused for the person who answered: {refused}"
            earlier = select(CtemAcceptedRisk.id).where(
                CtemAcceptedRisk.organization_id == organization_id,
                CtemAcceptedRisk.origin == ORIGIN_DIRECT,
                CtemAcceptedRisk.decision_item_id == accepted.item,
            )
            if (known := (await db.execute(earlier.limit(1))).scalar_one_or_none()) is not None:
                return f"This decision is recorded already: accepted risk {known}. Nothing was changed."
            given = _day(expires_at, "expires_at")
            if given is not None and no_end_date:
                return "Give an end date or say that it has none, not both."
            _within_answer(given, no_end_date, accepted, allowed)
            until = given or (None if no_end_date or accepted.no_end_date else allowed)
            if until is not None and until <= now:
                return "The end date must be in the future."
            person, team = _id(owner_user_id), _id(owner_group_id)
            entry = ledger.add_direct(
                db,
                organization_id=organization_id,
                vertical=vertical,
                title=title.strip(),
                items=items,
                facts=None,
                owner=(None if team else person or accepted.by, team, ""),
                reason=reason,
                expires_at=until,
                accepted=accepted,
                actor=str(accepted.by),
                at=now,
                trace=_trace(accepted),
            )
            pending = pending_events.PendingEvents()
            await acceptance_leave.leave_open_cases(db, entry, now=now, events=pending)
            await edits.audit(db, await db.get(User, scope), "create", entry, reason, **_trace(accepted))
            await db.commit()
            await case_publish.publish_pending(pending)
            return await _whole(db, entry)

        return await _guarded(write, "write")

    def _trace(accepted: Acceptance) -> dict[str, str]:
        """What the history and the audit name beside the person: the decision applied, and the agent."""
        decision = {"decision": str(accepted.item)} if accepted.item else {}
        return {**decision, **({"agent": agent_id} if agent_id else {})}

    async def _update(
        accepted_risk_id: str = "",
        reason: str = "",
        end: bool = False,
        remove: Any = None,
        add: Any = None,
        expires_at: str = "",
        no_end_date: bool = False,
        owner_user_id: str = "",
        owner_group_id: str = "",
        decision_item_id: str = "",
        dry_run: bool = False,
    ) -> str:
        async def write(db: AsyncSession) -> Any:
            from app.models.user import User
            from app.services.ctem.cases import acceptance_edit, case_publish
            from app.services.ctem.risks import accepted_risk_edit as edits
            from app.services.ctem.risks import accepted_risks as ledger
            from app.services.ctem.scoping import acceptance_reach, pending_events

            entry = await _found(db, accepted_risk_id, lock=True)
            if isinstance(entry, str):
                return entry
            if not reason.strip():
                return "reason is needed: why it changes, kept in its history."
            now = datetime.now(UTC)
            held = tuple(ledger.item_of(raw) for raw in entry.covers or [])
            items: tuple[Item, ...] | None = None
            if remove or add:
                out = remove if isinstance(remove, dict) else {}
                what, places = _names(out.get("what")), _names(out.get("places"))
                if remove and not (what or places):
                    return "remove needs what, places, or both."
                items = (*(edits.without(held, what, places) if remove else held), *_items(add))
            person, team = _id(owner_user_id), _id(owner_group_id)
            change = edits.Change(
                owner=(None if team else person, team, "") if person or team else None,
                expires_at=_day(expires_at, "expires_at"),
                no_end_date=no_end_date,
                items=items,
                end=end,
            )
            if change == edits.Change():
                return "Nothing to change: give end, remove, add, expires_at, no_end_date or an owner."
            edits.check(entry, change, revision=None, now=now)
            if (refused := await edits.refusal(db, scope, entry, items)) is not None:
                return f"Refused: {refused} Nothing was changed."
            accepted = ledger.Acceptance()
            if edits.widens(entry, change) and not (dry_run and not decision_item_id):
                accepted = await _answer(db, entry, decision_item_id, change, now=now)
            read = await acceptance_reach.impact(db, entry, change, now=now)
            impact = {
                "signals_held": read.held,
                "signals_judged_again": read.judged_again,
                "current_signals_covered": read.reaches,
                "counts_are_minimums": read.more or read.reaches_more,
                "case_reopened": str(read.reopens) if read.reopens else None,
                "accepts_more": read.widens,
            }
            if dry_run:
                return {"dry_run": True, "impact": impact, "needs_a_persons_answer": read.widens}
            pending = pending_events.PendingEvents()
            await acceptance_edit.apply(
                db,
                entry,
                change,
                actor=str(accepted.by) if accepted.by else agent_id,
                actor_kind="agent",
                accepted=accepted,
                why=reason.strip()[:2000],
                now=now,
                events=pending,
                trace=_trace(accepted),
            )
            action = "end" if end else "update"
            await edits.audit(db, await db.get(User, scope), action, entry, reason.strip(), **_trace(accepted))
            await db.commit()
            await case_publish.publish_pending(pending)
            await db.refresh(entry)
            whole = await _whole(db, entry)
            kept = ("id", "title", "status", "expires_at", "ended_at", "owner", "covers", "cves", "subjects", "note")
            return {"impact": impact, **{name: whole[name] for name in kept if name in whole}}

        return await _guarded(write, "change")

    async def _answer(
        db: AsyncSession, entry: CtemAcceptedRisk, item: str, change: Any, *, now: datetime
    ) -> Acceptance:
        """The person's answered accept that lets *change* accept more: on the case of *entry*, or on *entry* itself.

        One decision may review several entries: its payload lists them (``accepted_risk_ids``).
        """
        from app.models.work_item import WorkItem
        from app.services.ctem.cases.gate_answers import case_decision_key
        from app.services.ctem.decisions.gate_answer import answered_acceptance
        from app.services.ctem.risks import accepted_risk_edit as edits

        if not item.strip():
            live = await edits.live_case(db, entry)
            raise edits.RiskChangeError(NEEDS_ANSWER.format(ref=live.id if live is not None else entry.id))
        decision = await db.get(WorkItem, key) if (key := _id(item)) else None
        found = case_decision_key(decision.correlation_key) if decision is not None else None
        reviewed = _names((getattr(decision, "payload", None) or {}).get("accepted_risk_ids"))
        ref = found[1] if found is not None and str(entry.id) in (found[1], *reviewed) else entry.case_id
        _, allowed, accepted = await answered_acceptance(db, SimpleNamespace(id=ref), item, now=now, once=False)
        if why := _applied(entry, accepted.item, accepted.at):
            raise edits.RiskChangeError(f"Refused: decision {accepted.item} {why}. Nothing was changed.")
        if (refused := await edits.refusal(db, accepted.by, entry, change.items)) is not None:
            raise edits.RiskChangeError(f"Refused for the person who answered: {refused} Nothing was changed.")
        _within_answer(change.expires_at, change.no_end_date, accepted, allowed)
        return accepted

    strings = {"type": "array", "items": {"type": "string"}}
    text = {"type": "string"}
    owners = {"owner_user_id": text, "owner_group_id": text}
    covers = {
        "type": "array",
        "description": "Each item: what (CVE ids, a product or a finding), and its places (devices, groups) or everywhere.",
        "items": {
            "type": "object",
            "properties": {"what": strings, "places": strings, "everywhere": {"type": "boolean"}},
            "required": ["what"],
        },
    }
    definitions = [
        ToolDefinition(
            name=LIST_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=(
                "Risks people accepted, first to end first. Precedents to read before asking a person. "
                "hidden: entries of cases you do not see."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {"type": "array", "items": {**text, "enum": ["active", "ended", "expired"]}},
                    "what": {**text, "description": "A CVE, product or finding, exact."},
                    "place": {**text, "description": "A device or group, exact; entries covering everywhere included."},
                    "owner": {**text, "description": "User or group id."},
                    "case_id": text,
                    "expires_before": {**text, "description": "Day (YYYY-MM-DD)."},
                    "search": text,
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer", "maximum": MAX_LIMIT},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=GET_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description="One accepted risk whole, with its history and the signals held.",
            input_schema={
                "type": "object",
                "properties": {"accepted_risk_id": text},
                "required": ["accepted_risk_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=RECORD_TOOL,
            effects=Effects.ASKS,
            description=(
                "Record a risk a person accepted outside a case, from their answered decision; administrators only. On "
                "a case, use update_ctem_case. A product or a finding covers its future flaws too."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "decision_item_id": {**text, "description": "The answered ctem: decision."},
                    "title": text,
                    "covers": covers,
                    "expires_at": {
                        **text,
                        "description": "Day the person gave; else the answer's, 90 days by default.",
                    },
                    "no_end_date": {"type": "boolean", "description": "Only when the person said so."},
                    **owners,
                },
                "required": ["decision_item_id", "title", "covers"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=UPDATE_TOOL,
            effects=Effects.CHANGES,
            description=(
                "Correct or end an accepted risk. Alone, with your reason: end, remove, an earlier date, the owner. "
                "add, a later date or no end date need decision_item_id, a person's answered accept. Ending reopens "
                "its case; signals no longer covered are judged again."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "accepted_risk_id": text,
                    "reason": text,
                    "end": {"type": "boolean"},
                    "remove": {
                        "type": "object",
                        "description": "what on places; one alone: everywhere, or all of it there.",
                        "properties": {"what": strings, "places": strings},
                    },
                    "add": {**covers, "description": "As covers: what, places or everywhere."},
                    "expires_at": {**text, "description": "Day (YYYY-MM-DD)."},
                    "no_end_date": {"type": "boolean"},
                    **owners,
                    "decision_item_id": text,
                    "dry_run": {"type": "boolean", "description": "Only the impact."},
                },
                "required": ["accepted_risk_id", "reason"],
            },
            source=_SOURCE,
        ),
    ]
    executor = CallableToolExecutor()
    executor.register(LIST_TOOL, _list)
    executor.register(GET_TOOL, _get)
    executor.register(RECORD_TOOL, _record)
    executor.register(UPDATE_TOOL, _update)
    return definitions, executor


__all__ = [
    "GET_TOOL",
    "LIST_TOOL",
    "LOOP_TOOL_NAMES",
    "RECORD_TOOL",
    "UPDATE_TOOL",
    "build_accepted_risk_tools",
]
