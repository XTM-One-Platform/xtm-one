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

"""The Teams card of a decision, answered in place (#842, S9; human-gates.md I.1 to I.5).

One renderer, :func:`render_decision_card`, turns a ``decisions`` row (any
source: run HITL, tool approval, flow Ask-user, work item) into an Adaptive
Card for the person who views it:

* the recipient sees the question, the context, the options as one expanded
  choice (the recommendation marked) and a single Send, so Teams' six-action
  limit never drops an option, an optional text field, the
  deadline and the links, and answers with verb ``xtm.decision.answer``;
* any other viewer sees the same content and "Waiting for <name>" in place of
  the buttons (I.5);
* once answered, every viewer sees who answered, when and which option.

An answer goes through :func:`app.services.decision_router.answer_decision`
as the person who clicked, so the recipient rule, the row lock and the audit
are the router's; the surface recorded is the one the caller names
(``teams_card``). Agents never write this JSON: they pass a decision.

Third-party text (the question, labels, names) is rendered as ``TextRun``,
never markdown; the only URLs are the platform's own pages and the ask's
links, which :mod:`app.services.decision_ask` already restricts to http(s).
Card data comes back from the client and only names what to look up.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.decision import Decision
from app.services.channel_notices import notice
from app.services.teams_format import ensure_full_width_card

logger = logging.getLogger(__name__)

CARD_VERSION = "1.4"

#: The one answer verb of a decision card; the run verbs of a pasted run card
#: (``xtm.run.decide``, ``xtm.run.answer``) stay answered for cards already posted.
VERB_DECISION_ANSWER = "xtm.decision.answer"
VERB_REFRESH = "xtm.refresh"
DATA_KIND = "decision"

_MAX_QUESTION = 1500
_MAX_CONTEXT = 2000
_MAX_LABEL = 120
_MAX_EFFECT = 300
_MAX_NAME = 200
_MAX_TEXT = 4000

#: The catalog label of each tool approval option (human-gates.md section 2), so a
#: French or Japanese card never shows the English labels the row stores.
_APPROVAL_LABEL_NOTICE = {
    "approve": "card_approve",
    "approve_always": "card_approve_always",
    "reject": "card_reject",
}

_SOURCE_NOTICE = {
    "hitl": "card_source_run",
    "tool_approval": "card_source_tool_approval",
    "flow_ask": "card_source_flow",
    "work_item": "card_source_work_item",
}


def _clip(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _text(text: str, **style: Any) -> dict[str, Any]:
    """A paragraph never read as markdown (``TextRun``)."""
    return {"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": text, **style}]}


def _runs(template: str, **values: str) -> dict[str, Any]:
    """A catalog sentence whose ``{name}`` values are runs of their own, never formatted into it."""
    inlines: list[dict[str, Any]] = []
    for piece in re.split(r"(\{[a-z_]+\})", template):
        if not piece:
            continue
        key = piece[1:-1] if piece.startswith("{") and piece.endswith("}") else None
        if key in values:
            inlines.append({"type": "TextRun", "text": values[key], "weight": "bolder"})
        else:
            inlines.append({"type": "TextRun", "text": piece})
    return {"type": "RichTextBlock", "inlines": inlines}


def _page_base() -> str:
    return (settings.frontend_url or settings.base_url).rstrip("/")


def _utc(value: str | None) -> str | None:
    """An ISO time as the Adaptive Card DATE / TIME functions read it (UTC)."""
    if not value:
        return None
    from datetime import UTC, datetime

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class DecisionView:
    """What one viewer sees of one decision."""

    decision: Decision
    #: True: the viewer is the recipient; False: another viewer; None: unknown to the platform.
    may_answer: bool | None
    recipient_name: str
    answered_by_name: str | None = None
    agent_name: str | None = None
    page_path: str | None = None
    #: The tool calls a tool approval decides, already redacted for this viewer.
    proposals: tuple[dict[str, Any], ...] = ()


def _data(view: DecisionView, **extra: str) -> dict[str, Any]:
    row = view.decision
    # ``d`` pins the row the card showed: a re-ask opens a new row and the old card answers nothing.
    return {"kind": DATA_KIND, "id": row.public_id, "d": str(row.id), **extra}


def _label(option: dict[str, Any], kind: str, language: str, limit: int = _MAX_LABEL) -> str:
    """An option's label as the viewer reads it: a tool approval's from the catalog."""
    key = str(option.get("key") or "")
    if kind == "tool_approval" and key in _APPROVAL_LABEL_NOTICE:
        return notice(_APPROVAL_LABEL_NOTICE[key], language)
    from app.services.decision_ask import without_recommended_mark

    # An ask stored before the guard of #2799 may carry its own 'recommended' mark: the card adds the one mark.
    return _clip(without_recommended_mark(option.get("label")) or key, limit)


def _option_label(ask: dict[str, Any], key: str | None, kind: str, language: str) -> str | None:
    if not key:
        return None
    for option in ask.get("options") or []:
        if str(option.get("key", "")).casefold() == str(key).casefold():
            return _label(option, kind, language)
    return _clip(key, _MAX_LABEL)


def _header(view: DecisionView, language: str) -> list[dict[str, Any]]:
    source = notice(_SOURCE_NOTICE.get(view.decision.kind, "card_source_run"), language)
    body = [_text(notice("card_header_decision", language), isSubtle=True, size="small")]
    if view.agent_name:
        body.append(_runs(notice("card_from_by", language), source=source, agent=_clip(view.agent_name, _MAX_NAME)))
    else:
        body.append(_runs(notice("card_from", language), source=source))
    return body


def typed_option(ask: dict[str, Any], key: str | None = None) -> dict[str, Any] | None:
    """The option of *ask* answered by a typed value (``needs_text``, #4794): *key*'s, else the first one."""
    from app.services.decision_ask import needs_text

    for option in ask.get("options") or []:
        if needs_text(option) and (key is None or str(option.get("key", "")).casefold() == str(key).casefold()):
            return dict(option)
    return None


def text_field_hint(ask: dict[str, Any], kind: str, language: str, default: str) -> str:
    """How every card words its text field (#4794): the ask's ``text_label``, else "Required with <option>" when
    an option needs the typed value, else the notice *default*. Shared by the Teams, Slack and Google Chat cards."""
    label = str(ask.get("text_label") or "").strip()
    if label:
        return _clip(label, _MAX_LABEL)
    typed = typed_option(ask)
    if typed is not None:
        return notice("card_text_required", language, option=_label(typed, kind, language, 60))
    return notice(default, language)


def missing_typed_value(ask: dict[str, Any], option: str | None, text: str | None) -> bool:
    """Whether *option* needs the typed value and *text* holds none (#4794): the card says so, nothing is sent."""
    return bool(option) and not (text or "").strip() and typed_option(ask, option) is not None


def _recommended(language: str) -> str:
    # No colour: Teams' "good" green is 2.07:1 on the light theme; the Send button carries the emphasis.
    return f"({notice('card_recommended', language)})"


def _proposals_body(view: DecisionView, language: str) -> list[dict[str, Any]]:
    """The tool calls a tool approval decides, as the run card shows them (B4 of UX round 1)."""
    from app.services.teams_link_cards import MAX_TOOLS_SHOWN, argument_lines

    if not view.proposals:
        return []
    if len(view.proposals) > MAX_TOOLS_SHOWN:
        return [_text(notice("card_too_many_tools", language, count=len(view.proposals)))]
    body: list[dict[str, Any]] = [_text(notice("card_tools_awaiting", language), weight="bolder")]
    for proposal in view.proposals:
        body.append(_text(_clip(proposal.get("tool_name") or "?", _MAX_NAME), weight="bolder", fontType="monospace"))
        if view.may_answer:
            for line in argument_lines(proposal.get("arguments")):
                body.append(_text(line, isSubtle=True, fontType="monospace"))
    return body


def _decides_unshown_calls(view: DecisionView) -> bool:
    """A tool approval with more calls than a card lists is decided in XTM One, never here."""
    from app.services.teams_link_cards import MAX_TOOLS_SHOWN

    return view.decision.kind == "tool_approval" and len(view.proposals) > MAX_TOOLS_SHOWN


def _ask_body(ask: dict[str, Any], kind: str, language: str, *, show_effects: bool) -> list[dict[str, Any]]:
    from app.services.decision_ask import without_recommended_mark

    body: list[dict[str, Any]] = [_text(_clip(ask.get("question"), _MAX_QUESTION), weight="bolder", size="medium")]
    context = str(ask.get("context") or "").strip()
    for line in context.splitlines()[:20]:
        body.append(_text(_clip(line, _MAX_CONTEXT), isSubtle=True))
    recommendation = str(ask.get("recommendation") or "")
    for option in ask.get("options") or []:
        if kind == "tool_approval" and not option.get("effect"):
            # The choices already name an approval's options; a bare list would repeat them.
            continue
        inlines: list[dict[str, Any]] = [
            {"type": "TextRun", "text": _label(option, kind, language), "weight": "bolder"}
        ]
        if recommendation and str(option.get("key")) == recommendation:
            inlines.append({"type": "TextRun", "text": f" {_recommended(language)}", "isSubtle": True})
        if show_effects and option.get("effect"):
            effect = without_recommended_mark(option["effect"])
            inlines.append({"type": "TextRun", "text": f": {_clip(effect, _MAX_EFFECT)}"})
        body.append({"type": "RichTextBlock", "inlines": inlines})
    deadline = _utc(ask.get("deadline"))
    if deadline:
        body.append(
            {
                "type": "TextBlock",
                # DATE / TIME render in the viewer's locale; the value is UTC.
                "text": f"{notice('card_label_deadline', language)}: {{{{DATE({deadline}, SHORT)}}}} {{{{TIME({deadline})}}}}",
                "isSubtle": True,
                "wrap": True,
            }
        )
    return body


def _link_actions(view: DecisionView, ask: dict[str, Any], language: str) -> list[dict[str, Any]]:
    from app.services.decision_ask import card_links

    actions: list[dict[str, Any]] = []
    # Teams shows six card actions: Send, three links, Open in XTM One (#1177 keeps three here).
    for link in card_links(ask, language, limit=3):
        actions.append({"type": "Action.OpenUrl", "title": _clip(link["label"], 60), "url": link["url"]})
    if view.page_path:
        actions.append(
            {"type": "Action.OpenUrl", "title": notice("card_open", language), "url": f"{_page_base()}{view.page_path}"}
        )
    return actions


def _answer_actions(
    view: DecisionView, ask: dict[str, Any], language: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The options as one expanded choice, the text field and a single Send (B5 of UX round 1).

    Teams shows at most six card actions and drops the rest silently, so the
    options are inputs in the body, never buttons: the card keeps one Send plus
    at most three links and Open in XTM One, whatever the ask holds. Teams
    merges the inputs (``option``, ``text``) into the Send action's data.
    """
    kind = view.decision.kind
    recommendation = str(ask.get("recommendation") or "")
    choices = []
    for option in ask.get("options") or []:
        key = str(option.get("key") or "")
        if not key:
            continue
        title = _label(option, kind, language, 60)
        if recommendation and key == recommendation:
            title = f"{title} {_recommended(language)}"
        choices.append({"title": title, "value": key})
    body: list[dict[str, Any]] = []
    if choices:
        choice_set: dict[str, Any] = {
            "type": "Input.ChoiceSet",
            "id": "option",
            "style": "expanded",
            "choices": choices,
        }
        if kind == "tool_approval":
            # A tool approval is answered by its choice alone: Teams checks it before sending (B1 of UX round 2).
            choice_set["isRequired"] = True
            choice_set["errorMessage"] = notice("card_choose_approval", language)
        body.append(choice_set)
    text_input: dict[str, Any] = {
        "type": "Input.Text",
        "id": "text",
        "isMultiline": kind != "tool_approval",
        "placeholder": notice("card_reason", language)
        if kind == "tool_approval"
        else text_field_hint(ask, kind, language, "card_answer_text"),
        "maxLength": _MAX_TEXT,
    }
    typed = None if kind == "tool_approval" else typed_option(ask)
    if typed is not None:
        # The field is the answer of that option (#4794): labelled as required for it; Teams cannot make a field
        # required for one choice only, so the Send refuses that choice without text with a banner instead.
        text_input["label"] = text_field_hint(ask, kind, language, "card_answer_text")
        if all(typed_option(ask, str(o.get("key") or "")) is not None for o in ask.get("options") or []):
            text_input["isRequired"] = True
            text_input["errorMessage"] = notice("card_needs_text", language)
    body.append(text_input)
    actions = [
        {
            "type": "Action.Execute",
            "verb": VERB_DECISION_ANSWER,
            "title": notice("card_send", language),
            "style": "positive",
            "data": _data(view),
        }
    ]
    return body, actions


def _refresh(view: DecisionView) -> dict[str, Any]:
    # No ``userIds``: Teams refreshes for every member of a conversation up to 60 people.
    return {"action": {"type": "Action.Execute", "verb": VERB_REFRESH, "data": _data(view)}}


def render_decision_card(
    view: DecisionView, language: str, *, banner: str | None = None, banner_ok: bool = False
) -> dict[str, Any]:
    """The Adaptive Card of *view*'s decision, as its viewer may see and answer it.

    *banner_ok* marks the banner as a success (answer sent), drawn in the default
    colour; any other banner is a refusal or a failure, drawn in attention.
    """
    row = view.decision
    ask = row.ask if isinstance(row.ask, dict) else {}
    body = _header(view, language)
    if banner:
        # A success in the default colour; red (attention) only for a refusal or a failure (B2 of UX round 1).
        style: dict[str, Any] = {"weight": "bolder"} if banner_ok else {"weight": "bolder", "color": "attention"}
        body.append(_text(banner, **style))
    actions: list[dict[str, Any]] = []
    if row.status == "open":
        body.extend(_ask_body(ask, row.kind, language, show_effects=True))
        body.extend(_proposals_body(view, language))
        if view.may_answer and _decides_unshown_calls(view):
            # card_too_many_tools says to decide in XTM One: a card never decides calls it did not show.
            actions = []
        elif view.may_answer:
            answer_body, actions = _answer_actions(view, ask, language)
            body.extend(answer_body)
        elif view.may_answer is False:
            body.append(_runs(notice("card_waiting_for", language), name=_clip(view.recipient_name, _MAX_NAME)))
        else:
            body.append(_text(notice("card_not_linked_decision", language), isSubtle=True))
    else:
        body.extend(_ask_body(ask, row.kind, language, show_effects=False))
        body.extend(_decided_body(view, ask, language))
    card: dict[str, Any] = ensure_full_width_card(
        {
            "type": "AdaptiveCard",
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": CARD_VERSION,
            "refresh": _refresh(view),
            "body": body,
            "actions": [*actions, *_link_actions(view, ask, language)],
        }
    )
    return card


def _approval_verdicts(
    answer: dict[str, Any], ask: dict[str, Any], kind: str, language: str, who: str
) -> dict[str, Any] | None:
    """The outcome of an answered tool approval, said with the catalog labels (B2 of UX round 2).

    The row stores ``{"decisions": {tool_call_id: verdict}}``: one verdict for
    every call reads "Ada chose Approve.", mixed verdicts count each one.
    """
    decisions = answer.get("decisions")
    if kind != "tool_approval" or not isinstance(decisions, dict) or not decisions:
        return None
    counts: dict[str, int] = {}
    for verdict in decisions.values():
        key = str(verdict or "")
        if key:
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return None
    labels = {
        key: notice(_APPROVAL_LABEL_NOTICE[key], language)
        if key in _APPROVAL_LABEL_NOTICE
        else (_option_label(ask, key, kind, language) or key)
        for key in counts
    }
    if len(counts) == 1:
        (only,) = labels.values()
        return _runs(notice("card_decided_option", language), name=who, option=only)
    order = [key for key in _APPROVAL_LABEL_NOTICE if key in counts] + sorted(
        key for key in counts if key not in _APPROVAL_LABEL_NOTICE
    )
    summary = ", ".join(f"{labels[key]} ({counts[key]})" for key in order)
    return _runs(notice("card_decided_tools", language), name=who, verdicts=summary)


def _decided_body(view: DecisionView, ask: dict[str, Any], language: str) -> list[dict[str, Any]]:
    row = view.decision
    if row.status != "answered":
        key = "card_decision_expired" if row.status == "expired" else "card_decision_cancelled"
        return [_text(notice(key, language), isSubtle=True)]
    answer = row.answer if isinstance(row.answer, dict) else {}
    who = _clip(view.answered_by_name or notice("card_someone", language), _MAX_NAME)
    verdicts = _approval_verdicts(answer, ask, row.kind, language, who)
    if verdicts is not None:
        body = [verdicts]
    else:
        label = answer.get("label")
        chosen = _clip(label, _MAX_LABEL) if label else _option_label(ask, answer.get("option"), row.kind, language)
        body = [
            _runs(notice("card_decided_option", language), name=who, option=chosen)
            if chosen
            else _runs(notice("card_answered_by", language), name=who)
        ]
    if answer.get("text"):
        body.append(_text(_clip(answer.get("text"), _MAX_QUESTION), isSubtle=True))
    when = _utc(row.answered_at.isoformat() if row.answered_at else None)
    if when:
        body.append(
            {
                "type": "TextBlock",
                "text": f"{{{{DATE({when}, SHORT)}}}} {{{{TIME({when})}}}}",
                "isSubtle": True,
                "wrap": True,
            }
        )
    return body


# --- Reading a decision as a viewer ------------------------------------------


async def may_answer(db: AsyncSession, decision: Decision, user: Any) -> bool:
    """Whether *user* is the decision's recipient (the one rule of section 6, read side).

    The engine applies its own rule again when the answer is written; this only
    decides whether the card offers buttons or "Waiting for <name>".
    """
    if user is None or not getattr(user, "is_active", True):
        return False
    recipient = str(decision.recipient or "")
    kind, _, ref = recipient.partition(":")
    if recipient == "company":
        return True
    if recipient == "admins":
        return bool(getattr(user, "is_admin", False))
    if kind == "user":
        return ref == str(user.id)
    if kind == "group":
        from app.models.group import GroupMember

        # A decision addressed to several groups names them all in its ask (#1748).
        listed = (decision.ask or {}).get("recipient_groups") if isinstance(decision.ask, dict) else None
        group_ids = []
        for raw in [ref, *(listed or [])]:
            try:
                group_ids.append(uuid.UUID(str(raw)))
            except ValueError:
                continue
        if not group_ids:
            return False
        found = await db.scalar(
            select(GroupMember.id).where(GroupMember.group_id.in_(group_ids), GroupMember.user_id == user.id).limit(1)
        )
        return found is not None
    return False


async def recipient_name(db: AsyncSession, recipient: str, language: str) -> str:
    """Who a decision waits for, in words: a person's name, a group, administrators, everyone."""
    kind, _, ref = str(recipient or "").partition(":")
    if recipient == "company":
        return notice("card_recipient_company", language)
    if recipient == "admins" or not ref:
        return notice("card_recipient_admins", language)
    try:
        uid = uuid.UUID(ref)
    except ValueError:
        return notice("card_recipient_admins", language)
    if kind == "user":
        from app.models.user import User

        return await db.scalar(select(User.full_name).where(User.id == uid)) or notice("card_someone", language)
    from app.models.group import Group

    return await db.scalar(select(Group.name).where(Group.id == uid)) or notice("card_someone", language)


async def _source_meta(db: AsyncSession, decision: Decision) -> tuple[str | None, str | None]:
    """The agent that asked (when one did) and the page the decision opens (I.7)."""
    from app.services.decision_links import decision_link

    if decision.source_type == "run":
        from app.models.agent import Agent
        from app.models.assignment import AssignmentRun

        name = await db.scalar(
            select(Agent.name)
            .join(AssignmentRun, AssignmentRun.agent_id == Agent.id)
            .where(AssignmentRun.id == decision.source_id)
        )
        return name, decision_link("run", decision.source_id)
    if decision.source_type == "flow_run":
        from app.models.flow_run import FlowRun

        flow_id = await db.scalar(select(FlowRun.flow_id).where(FlowRun.id == decision.source_id))
        return None, decision_link("flow_run", decision.source_id, flow_id=flow_id)
    from app.models.agent import Agent
    from app.models.work_item import WorkItem

    name = await db.scalar(
        select(Agent.name)
        .join(WorkItem, WorkItem.created_by_agent_id == Agent.id)
        .where(WorkItem.id == decision.source_id)
    )
    return name, decision_link("work_item", decision.source_id)


async def _proposals(db: AsyncSession, decision: Decision, *, decider: bool) -> tuple[dict[str, Any], ...]:
    """The pending tool calls of an open tool approval, redacted as the run card redacts them.

    The decider reads the arguments with known secrets masked; any other viewer
    gets the proposals without the decider-only fields.
    """
    if decision.kind != "tool_approval" or decision.status != "open" or decision.source_type != "run":
        return ()
    from app.core.redaction import redact_known_secrets_for_display
    from app.models.assignment import AssignmentRun
    from app.tools.approval import redact_proposals

    pending = await db.scalar(select(AssignmentRun.pending_approvals).where(AssignmentRun.id == decision.source_id))
    proposals = [p for p in (pending or []) if isinstance(p, dict)]
    if not proposals:
        return ()
    shown = (
        redact_known_secrets_for_display({"proposals": proposals})["proposals"]
        if decider
        else redact_proposals(proposals)
    )
    return tuple(p for p in (shown or []) if isinstance(p, dict))


async def load_view(db: AsyncSession, decision: Decision, user: Any, language: str) -> DecisionView:
    """The decision as *user* sees it (``None``: a Teams user the platform does not know)."""
    from app.models.user import User

    answered_by = None
    if decision.answered_by is not None:
        answered_by = await db.scalar(select(User.full_name).where(User.id == decision.answered_by))
    agent_name, page_path = await _source_meta(db, decision)
    answers = None if user is None else await may_answer(db, decision, user)
    return DecisionView(
        decision=decision,
        may_answer=answers,
        proposals=await _proposals(db, decision, decider=bool(answers)),
        recipient_name=await recipient_name(db, decision.recipient, language),
        answered_by_name=answered_by,
        agent_name=agent_name,
        page_path=page_path,
    )


async def _row_for(db: AsyncSession, data: dict[str, Any]) -> Decision | None:
    """The decision row the card data names, or ``None``: a client may send anything."""
    from app.services.decision_router import resolve

    try:
        _ref, row = await resolve(db, str(data.get("id") or ""))
    except HTTPException:
        return None
    return row


def is_decision_data(data: object) -> bool:
    return isinstance(data, dict) and data.get("kind") == DATA_KIND


def ai_refusal_key(exc: HTTPException) -> str | None:
    """The notice of an answer refused because agentic AI may not run (#7346), else ``None``. Pure."""
    from app.services import agentic_gate

    code = agentic_gate.refusal_code(exc)
    if code is None:
        return None
    if code == agentic_gate.LICENSE_REQUIRED_CODE:
        return "card_decision_license_required"
    return "card_decision_ai_disabled_group" if agentic_gate.refusal_is_personal(exc) else "card_decision_ai_disabled"


def _refusal_key(exc: HTTPException) -> str:
    blocked = ai_refusal_key(exc)
    if blocked is not None:
        return blocked
    if exc.status_code in (403, 404):
        return "card_decision_refused"
    if exc.status_code == 409:
        return "card_decision_already_answered"
    return "card_decision_failed"


def held_answer_key(result: dict[str, Any] | None) -> str | None:
    """The notice of an answer recorded but not applied (#6580), from ``answer_decision``'s result; else ``None``. Pure."""
    reason = (result or {}).get("answer_warning")
    if not reason:
        return None
    if (result or {}).get("answer_warning_ai_off"):
        # No agent may run (#7417): the notice never says that the case is being checked again.
        return "card_answer_held"
    known = ("stale_evidence", "rescope_requested", "ai_off")
    return f"card_answer_held_{reason}" if reason in known else "card_answer_held"


async def act(
    db: AsyncSession, verb: str, data: dict[str, Any], user: Any, language: str, *, surface: str = "router"
) -> dict[str, Any]:
    """Refresh or answer a decision card as *user*, and answer with their card; an answer is recorded under *surface*."""
    from app.services.decision_ask import card_revision
    from app.services.decision_router import answer_decision

    row = await _row_for(db, data)
    if row is None:
        raise ValueError("card data names no decision")
    if verb == VERB_REFRESH or user is None:
        return render_decision_card(await load_view(db, row, user, language), language)
    if verb != VERB_DECISION_ANSWER:
        raise ValueError("unknown card verb")
    if str(data.get("d") or "") != str(row.id):
        # Asked again since this card was posted: the old card answers nothing.
        return render_decision_card(
            await load_view(db, row, user, language), language, banner=notice("card_changed", language)
        )
    if row.status != "open":
        return render_decision_card(
            await load_view(db, row, user, language),
            language,
            banner=notice("card_decision_already_answered", language),
        )
    option = str(data.get("option") or "").strip() or None
    text = str(data.get("text") or "")[:_MAX_TEXT].strip() or None
    if option is None and row.kind == "tool_approval":
        # A reason never answers an approval: say which choice is missing, not a generic failure.
        return render_decision_card(
            await load_view(db, row, user, language), language, banner=notice("card_choose_approval", language)
        )
    if option is None and text is None:
        return render_decision_card(
            await load_view(db, row, user, language), language, banner=notice("card_answer_empty", language)
        )
    if missing_typed_value(row.ask if isinstance(row.ask, dict) else {}, option, text):
        # The option's answer is the typed value (#4794): say what is missing, nothing is sent.
        return render_decision_card(
            await load_view(db, row, user, language), language, banner=notice("card_needs_text", language)
        )
    # The card names this row: what the row asked is what the person read (#7131).
    public, revision = row.public_id, card_revision(row.ask)
    try:
        result = await answer_decision(
            db, public, user, option=option, text=text, surface=surface, ask_revision=revision
        )
    except HTTPException as exc:
        logger.info("Decision card answer on %s refused: %s", public, exc.status_code)
        await db.rollback()
        row = await _row_for(db, {"id": public})
        if row is None:
            raise ValueError("card data names no decision") from exc
        return render_decision_card(
            await load_view(db, row, user, language), language, banner=notice(_refusal_key(exc), language)
        )
    await db.commit()
    row = await _row_for(db, {"id": public})
    if row is None:
        raise ValueError("card data names no decision")
    held = held_answer_key(result)
    return render_decision_card(
        await load_view(db, row, user, language),
        language,
        banner=notice(held or "card_answer_sent", language),
        banner_ok=held is None,
    )
