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

"""CTEM Cases tools (#11545, slice S2; #891): list, read, create and update cases from an agent.

Offered to the built-in CTEM agents that work a case (``dev-docs/ctem-cases.md``
section 8): the two loop orchestrators, the Remediation Coordinator and the
Mobilization Analyst, in XTM One mode, as the person
the turn or run acts for. The rules are ``services/ctem/cases/cases.py``'s, the
writes ``services/ctem/cases/cases_store.py``'s: an agent never accepts risk,
resolves only with evidence, and every write is a case event with the agent
as actor. The answers are the API's own shapes (``api/v1/ctem_cases.py``).
"""

from __future__ import annotations

import dataclasses
import functools
import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pool_share import PoolShare
from app.models.ctem_case import CASE_PRIORITIES, CASE_STATES, CLOSED_STATES, RESOLUTION_KINDS
from app.models.ctem_signal import TRIGGER_PATHS
from app.services.ctem.assets.fixed_version import fixes_of_product
from app.services.ctem.cases.detection_gap_merge import GAP_DEPLOY
from app.services.ctem.decisions import remediation_decision as _rd
from app.services.ctem.validation import copy_simulation as copy_sim
from app.services.decision_ask import MAX_EFFECT_CHARS as _MAX_EFFECT_CHARS
from app.services.time_after_write import times_after, write_note
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger
from .ctem_accepted_risks import LOOP_TOOL_NAMES, build_accepted_risk_tools
from .ctem_case_list import ASSET_COUNT_KEYS, CASE_SORTS, CATCH_UP_KEYS, VERSION_KEYS, case_list_options
from .ctem_retest import RETEST_TOOL, build_retest_tools

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.core.pool_share import Turn
    from app.services.ctem.reporting.case_history import HistoryRead


def _option_text(name: str) -> dict[str, Any]:
    """A remediation option text in the tool schema, its room read from the rule (#3609)."""
    return {"type": "string", "maxLength": _rd.TEXT_LIMITS[name]}


CTEM_CASE_TOOL_NAMES: tuple[str, ...] = (
    "list_ctem_cases",
    "get_ctem_case",
    "create_ctem_case",
    "update_ctem_case",
    "record_ctem_case_validation",
    "record_ctem_case_ticket",
    "decide_ctem_case_remediation",
    "sync_ctem_case_ticket",
    "bulk_update_ctem_cases",
    "merge_ctem_cases",
    "delete_ctem_cases",
    "clone_ctem_case",
    "record_ctem_case_detection_gap",
    "rescope_ctem_cases",
    "list_ctem_case_header_texts",
    "rewrite_ctem_case_header_texts",
    "find_ctem_case_owner",
    *LOOP_TOOL_NAMES,
    RETEST_TOOL,
)
_SOURCE = "builtin:ctem_cases"
#: #7325: the detection gap calls' share of the connection pool (a call holds one and files its item on another).
_GAP_CALLS = PoolShare()
#: Seconds one ``bulk_update_ctem_cases`` call spends on cases (#4579), below the agent tool limit:
#: each case commits on its own, so the ids not reached are answered ``pending`` instead of the
#: whole answer being lost with the cut. A close costs about a second (its items, timers, plan).
_BULK_TIME_BUDGET_SECONDS = 150.0
#: The clock the budget reads (monotonic; a test replaces it).
_bulk_clock = time.monotonic
#: ``cases.check_transition``'s refusal of a move to the state the case is in (#4579).
_ALREADY_IN_STATE = "the case is already {state}"
#: Why a reason sent alone on an accepted case was not written (#6126): the person whose words it is.
REASON_BY_NEEDED = (
    "a reason alone edits an accepted case's reason in a person's own words: "
    "name that person with reason_by (their user id)"
)
#: The built-in agents that carry the tools (design section 8): the two loop
#: orchestrators run a case from ``ctem_case.opened`` to its proof (#891).
CTEM_CASE_AGENT_SLUGS: frozenset[str] = frozenset(
    {
        "ctem-vuln-prioritization-orchestrator",
        "ctem-threat-response-orchestrator",
        "ctem-remediation-coordinator",
        "ctem-mobilization-analyst",
    }
)
#: The root causes a detection gap carries (#2393), the gap analyst's causes but ``none``.
#: ``no_response`` (#5025): the detection exists, the prevention or response action is missing.
_GAP_ROOT_CAUSES: tuple[str, ...] = (
    "no_rule",
    "no_log",
    "broken_collector",
    "matching_defect",
    "no_response",
    "unknown",
)
#: The causes that say the detection itself is missing (#5025): never on a gap whose detection fired.
_DETECTION_ABSENT_CAUSES: tuple[str, ...] = ("no_rule", "no_log", "broken_collector")
#: The causes a detection rule fixes (#6045): a Done is recorded only with the rule read back in the EDR.
_RULE_READ_BACK_CAUSES: tuple[str, ...] = ("no_rule", "matching_defect")
#: The option of a gap card that accepts its missing controls as residual risk (#5025).
GAP_ACCEPT_UNMET = "accept_unmet"
#: #5530: a no_response gap whose detection rule a member holds is one production change on that
#: rule: the response action is added under the gate ctem.production_change, never a person's fix.
PRODUCTION_CHANGE_GATE = "ctem.production_change"
#: The option of that decision: the change is applied through the gate, read back, then re-tested.
GAP_APPLY = "apply"
#: Most characters of a drafted rule a gap keeps; a longer one is never deployed cut (#7546).
_RULE_DRAFT_CHARS = 20000
#: The answers by which a person said not to deploy a gap's rule: its next draft is asked, whatever the gate (#7546).
_NOT_DEPLOYED_ANSWERS = frozenset({GAP_ACCEPT_UNMET, "declined", "deferred"})
#: The key of the decision of one rule: every technique and case needing a change on the rule joins it.
PRODUCTION_CHANGE_RULE_PREFIX = "ctem:production-change:rule:"
#: How many changes one rule decision lists in its payload.
_RULE_CHANGES_CAP = 50
#: #6100: a defect found on another detection rule while settling a gap (an alert title that appends to an
#: old resolved alert, a grouping, a query): the root cause of that rule's production change, and the
#: ``kind`` of its entry in the decision's ``changes``. It has no gap of its own on the case.
RULE_DEFECT = "rule_defect"
#: ``rule NAME`` in a gap's free text, NAME holding a digit: a rule the text names (#6100).
_RULE_NAMED = re.compile(r"\brule\s+(?:id\s+)?([A-Za-z0-9][\w.:-]{0,79})", re.IGNORECASE)


def production_change_rule_key(rule_id: object) -> str:
    """The decision key of the production change on one detection rule (#5530), ``""`` without a rule. Pure."""
    rule = "-".join(str(rule_id or "").strip().lower().split())[:150]
    return f"{PRODUCTION_CHANGE_RULE_PREFIX}{rule}" if rule else ""


#: Most characters of a decision title (the Tasks list shows it whole up to that).
_DECISION_TITLE_CHARS = 200


def _words(value: object, limit: int) -> str | None:
    """*value* on one line when a person reads it (no id, no hex), at most *limit* characters, else ``None``."""
    from app.services.decision_ask import fit, unreadable_reasons

    text = " ".join(str(value or "").split())
    return fit(text, limit) if text and not unreadable_reasons(text) else None


def rule_change_texts(rule_id: object, action: object, case_title: object) -> tuple[str, str]:
    """(question, title) of the production change decision of one rule (#5530, #5558 S5). Pure.

    The question names the rule, else the case, so two waiting rule decisions never read
    the same in the waiting list; the action is quoted, never put after a second verb
    ("add Add ..."). The title is cut on a word with the cut mark, never mid-word.
    """
    from app.services.decision_ask import fit

    rule = _words(rule_id, 120)
    named = _words(action, 150)
    what = f'the response action "{named}"' if named else "the response action"
    if rule:
        where = f"the detection rule {rule}"
    elif case := _words(case_title, 150):
        where = f"the existing detection rule of case {case}"
    else:
        where = "the existing detection rule"
    question = fit(f"Apply {what} to {where}?", 500)
    title = fit(f"Production change on {where}: {change_phrase(action)}".strip(), _DECISION_TITLE_CHARS)
    return question, title


def rule_defect_texts(rule_id: object, change: object, case_title: object) -> tuple[str, str]:
    """(question, title) of the production change decision of a rule found defective (#6100). Pure."""
    from app.services.decision_ask import fit

    rule = _words(rule_id, 120)
    if rule:
        where = f"the detection rule {rule}"
    elif case := _words(case_title, 150):
        where = f"a detection rule of case {case}"
    else:
        where = "a detection rule"
    named = _words(change, 200)
    question = fit(f'Change {where}: "{named}"?' if named else f"Change {where} to fix its defect?", 500)
    title = fit(f"Production change on {where}: fix its defect", _DECISION_TITLE_CHARS)
    return question, title


def other_rule_named(text: object, rule_id: object) -> str | None:
    """The first rule a gap's free text names that is not the gap's own *rule_id*, else ``None`` (#6100). Pure.

    A defect found on another rule while settling a gap is that rule's own production change
    (action ``rule_change``), never only a sentence of the gap's card.
    """
    own = " ".join(str(rule_id or "").lower().split())
    for match in _RULE_NAMED.finditer(str(text or "")):
        token = match.group(1).rstrip(".:-")
        if not any(c.isdigit() for c in token):
            continue
        if own and (token.lower() in own or own in token.lower()):
            continue
        return token
    return None


def with_warning(answer: str, warning: str | None) -> str:
    """*answer* (a JSON object) with *warning* added, else unchanged (#6100). Pure."""
    if not warning:
        return answer
    try:
        parsed = json.loads(answer)
    except (TypeError, ValueError):
        return answer
    if not isinstance(parsed, dict):
        return answer
    parsed["warning"] = warning
    return json.dumps(parsed, ensure_ascii=False, default=str)


def warns_on_other_rule(handler: Any) -> Any:
    """*handler* (record_ctem_case_detection_gap) whose ``propose`` answer warns when its remediation names
    another rule than its ``rule_id`` (#6100). The signature is kept (``functools.wraps``), so the executor
    still forwards only the declared arguments."""

    @functools.wraps(handler)
    async def wrapped(**kwargs: Any) -> str:
        answer = str(await handler(**kwargs))
        if str(kwargs.get("action") or "propose") != "propose":
            return answer
        return with_warning(answer, other_rule_warning(kwargs.get("remediation"), kwargs.get("rule_id")))

    return wrapped


def other_rule_warning(remediation: object, rule_id: object) -> str | None:
    """The warning a proposal gets when its remediation names another rule (#6100), else ``None``. Pure."""
    other = other_rule_named(remediation, rule_id)
    if not other:
        return None
    return (
        f"The remediation names rule {other}, not this gap's rule: a defect on that rule is its own production "
        "change. File it with action rule_change (rule_id, remediation: the change, rollback); a gap's card "
        "never carries it as text alone."
    )


def change_phrase(action: object) -> str:
    """The change as a phrase: the action as written when it starts with "add", else "add" and the action. Pure."""
    verb = " ".join(str(action or "").split())
    return verb if verb.lower().startswith("add ") else f"add {verb}".strip()


def merge_rule_changes(stored: object, change: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """The changes of one rule decision with *change* reconciled in (#5530), and whether it was new. Pure.

    One entry per case and gap: the same gap seen again replaces its entry (its newest action and
    simulation), another technique or case on the same rule is appended.
    """
    kept = [dict(c) for c in (stored if isinstance(stored, list) else []) if isinstance(c, dict)]
    same = next(
        (
            i
            for i, c in enumerate(kept)
            if (c.get("case_id"), c.get("gap")) == (change.get("case_id"), change.get("gap"))
        ),
        None,
    )
    if same is not None:
        kept[same] = {**kept[same], **change}
        return kept, False
    return [*kept, change][-_RULE_CHANGES_CAP:], True


#: #6052: a no_response gap whose fix is an endpoint prevention control (not a response action on the
#: rule that fired) is one production change on that control: the key of its one decision.
PRODUCTION_CHANGE_CONTROL_PREFIX = "ctem:production-change:control:"
#: The endpoint prevention controls the loop proposes itself under ctem.production_change (#6052), vendor
#: neutral: the member holding the security platform maps each to its own object (an EDR custom indicator,
#: a web or network block, an attack surface rule, a host firewall rule). The card reads the kind's words.
PREVENTION_CONTROL_KINDS: tuple[str, ...] = ("indicator", "network_block", "attack_surface_rule", "firewall_rule")
#: Most values one prevention change lists (domains, URLs, IPs, hashes, rule ids).
_CONTROL_VALUES_CAP = 50


def normalize_prevention_change(value: object) -> tuple[dict[str, Any] | None, str]:
    """The structured prevention change of a no_response gap (#6052), or why it is refused. Pure.

    ``kind`` is one of :data:`PREVENTION_CONTROL_KINDS`; ``values`` the indicator values or the rule
    ids (at least one); ``action`` (default Block), ``scope``, ``expiration`` and ``rollback`` are
    kept as written. Nothing given answers ``(None, "")``.
    """
    if value in (None, "", {}):
        return None, ""
    if not isinstance(value, dict):
        return None, "prevention_change is an object {kind, values, action, scope, expiration, rollback}."
    kind = str(value.get("kind") or "").strip().lower()
    if kind not in PREVENTION_CONTROL_KINDS:
        return None, f"prevention_change.kind is one of {', '.join(PREVENTION_CONTROL_KINDS)}."
    raw = value.get("values")
    listed = raw if isinstance(raw, list) else [raw]
    values: list[str] = []
    for item in listed:
        text = " ".join(str(item or "").split())[:300]
        if text and text not in values:
            values.append(text)
    if not values:
        return None, "prevention_change.values lists the indicator values or rule ids it applies (one at least)."
    change: dict[str, Any] = {"kind": kind, "values": values[:_CONTROL_VALUES_CAP]}
    change["action"] = " ".join(str(value.get("action") or "Block").split())[:60]
    for name, cap in (("scope", 200), ("expiration", 60), ("rollback", 300)):
        text = " ".join(str(value.get(name) or "").split())[:cap]
        if text:
            change[name] = text
    return change, ""


def production_change_control_key(change: object) -> str:
    """The decision key of one prevention change (#6052): its kind and a digest of its values, action and scope. Pure.

    Two gaps, of any technique or case, needing the same control on the same values join one decision;
    ``""`` for a change :func:`normalize_prevention_change` refuses.
    """
    import hashlib

    found, _why = normalize_prevention_change(change)
    if found is None:
        return ""
    basis = "|".join(
        [
            ",".join(sorted(v.lower() for v in found["values"])),
            found["action"].lower(),
            str(found.get("scope") or "").lower(),
        ]
    )
    digest = hashlib.sha256(basis.encode()).hexdigest()[:16]
    return f"{PRODUCTION_CHANGE_CONTROL_PREFIX}{found['kind'].replace('_', '-')}:{digest}"


def control_change_texts(change: dict[str, Any], case_title: object) -> tuple[str, str]:
    """(question, title) of the production change decision of one prevention control (#6052). Pure."""
    from app.services.decision_ask import fit

    what = str(change.get("kind") or "prevention control").replace("_", " ")
    values = [v for v in (_words(v, 80) for v in change.get("values") or []) if v]
    shown = ", ".join(values[:3]) + (f" and {len(values) - 3} more" if len(values) > 3 else "")
    action = _words(change.get("action"), 40) or "Block"
    on = f" on {shown}" if shown else ""
    where = f" for case {case}" if (case := _words(case_title, 120)) and not shown else ""
    question = fit(f"Apply the {what} ({action}){on}{where}?", 500)
    title = fit(f"Production change: {what} ({action}){on}{where}", _DECISION_TITLE_CHARS)
    return question, title


#: Every case state, read from the model so a new state reaches the counts and the enum (#857).
_STATES: tuple[str, ...] = CASE_STATES
#: The ``signal_type`` values of ``list_ctem_cases`` (#4208): the REST list's, a trigger path or
#: ``none`` (``cases_view.NO_SIGNAL_TYPE``) for a case with no signal the caller sees.
_SIGNAL_TYPE_VALUES: tuple[str, ...] = (*TRIGGER_PATHS, "none")
#: History events one ``get_ctem_case`` answer carries.
_HISTORY_PAGE = 20
#: Issues one ``get_ctem_case`` answer lists at most (#2092): a 700-issue case answered 300k characters.
_ISSUE_PAGE = 100
#: Characters one ``get_ctem_case`` answer stays under (#2681), below the 150,000-character tool cap:
#: a page of heavy rows (many assets and installed versions) stops filling here.
_ANSWER_BUDGET = 120_000
#: The issue rows a size-cut page always carries, however small the budget left.
_MIN_PAGE_ROWS = 1
#: Entries each issue row lists per unbounded list (#2681), the rest counted in ``more_<field>``.
_ROW_LIST_CAPS: dict[str, int] = {
    "assets": 20,
    "primary_assets": 20,
    "primary_asset_links": 20,
    "version_outcomes": 10,
}
#: The fields of a row read with ``issue_fields="compact"`` (#2681).
_COMPACT_FIELDS: tuple[str, ...] = (
    "source",
    "external_id",
    "name",
    "cve",
    "cvss",
    "epss",
    "kev",
    "open",
    "details_unavailable",
    "sources_disconnected",
    "restricted",
)
#: What ``issue_fields`` takes.
_ISSUE_FIELDS: tuple[str, ...] = ("full", "compact")
#: A case read slower than this is logged with its size (#2092).
_SLOW_READ_SECONDS = 5.0
#: A version-looking token in a validation note (#2980): only to say the note is not parsed.
_NOTE_VERSION = re.compile(r"\b\d+\.\d+(?:\.[0-9x]+)*\b")
NOTE_NOT_PARSED = "note not parsed: give running_versions to clear 'to validate'"


def note_not_parsed_hint(remediation_kind: str | None, note: str | None) -> str | None:
    """The hint that a validation note's version was not read, on a case that checks versions only (#4704).

    A case whose fix is no version (``close_exposure``, ``config``, ``restore_control``) is never
    "to validate" for a running version: an IP address or a scanner version in its note is no hint.
    """
    from app.services.ctem.decisions import remediation_decision as decision_rules

    if not decision_rules.checks_versions(remediation_kind):
        return None
    return NOTE_NOT_PARSED if _NOTE_VERSION.search(note or "") else None


def offers_ctem_case_tools(agent_slug: str | None, *, is_builtin: bool) -> bool:
    """Whether a turn or run of this agent is offered the case tools (XTM One mode only)."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    return bool(is_builtin and (agent_slug or "") in CTEM_CASE_AGENT_SLUGS)


def _signal_type_values(value: list[str] | str | None) -> tuple[list[str], str | None]:
    """The trigger paths of a ``signal_type`` argument, or the refusal naming the allowed values (#4208)."""
    raw = [value] if isinstance(value, str) else list(value or [])
    wanted = [str(v).strip() for v in raw if v is not None and str(v).strip()]
    unknown = sorted({v for v in wanted if v not in _SIGNAL_TYPE_VALUES})
    if unknown:
        return [], (
            f"Unknown signal_type {', '.join(unknown)}: a trigger path ({', '.join(TRIGGER_PATHS)}) or none. "
            "Nothing was listed."
        )
    return list(dict.fromkeys(wanted)), None


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip()) if value else None
    except ValueError:
        return None


#: The refusal of a change naming a person and a team as owner (#5399), the API's one-owner rule (#5271).
OWNER_BOTH_MESSAGE = "give the owner as a person (owner_user_id) or a team (owner_group_id), not both"


async def owner_kind_error(db: AsyncSession, person: uuid.UUID | None, team: uuid.UUID | None) -> str | None:
    """The refusal of an owner id of the wrong kind (#5399), read before any visibility check.

    A platform group's id passed as ``owner_user_id`` is named a team, a user's id passed as
    ``owner_group_id`` a person, so the agent retries with the right field instead of reading
    "the owner must be able to see" about an id that is no person at all.
    """
    from app.models.group import Group
    from app.models.user import User

    if person is not None and await db.get(User, person) is None and await db.get(Group, person) is not None:
        return f"{person} is a team: pass it as owner_group_id"
    if team is not None and await db.get(Group, team) is None and await db.get(User, team) is not None:
        return f"{team} is a person: pass it as owner_user_id"
    return None


#: People and teams ``find_ctem_case_owner`` answers at most, each (#5399).
OWNER_SEARCH_LIMIT = 20


async def find_case_owners(db: AsyncSession, query: str) -> dict[str, Any]:
    """The teams and people a case can be given to whose name holds *query* (#5399).

    The same reach the case page's owner picker gives any signed-in person, admin or not
    (#5246): the platform groups by name (``GET /groups`` is readable by every user) and the
    active people by name or email (``GET /users/directory?q=``), each capped. The acting
    person is kept, so "give it to me" resolves too. No role, membership or activity is answered.
    """
    from sqlalchemy import func, or_, select

    from app.models.group import Group
    from app.models.user import User
    from app.services.global_search import escape_like

    like_escape = "\\"  # the escape character escape_like writes
    term = f"%{escape_like(query.strip().lower())}%"
    teams = (
        await db.execute(
            select(Group.id, Group.name)
            .where(func.lower(Group.name).like(term, escape=like_escape))
            .order_by(Group.name)
            .limit(OWNER_SEARCH_LIMIT)
        )
    ).all()
    people = (
        await db.execute(
            select(User.id, User.full_name, User.email)
            .where(
                User.is_active.is_(True),
                or_(
                    func.lower(User.full_name).like(term, escape=like_escape),
                    func.lower(User.email).like(term, escape=like_escape),
                ),
            )
            .order_by(User.full_name)
            .limit(OWNER_SEARCH_LIMIT)
        )
    ).all()
    return {
        "groups": [{"owner_group_id": str(gid), "name": name} for gid, name in teams],
        "people": [{"owner_user_id": str(uid), "name": name or "", "email": email} for uid, name, email in people],
    }


#: The answer for an asset id no inventory asset has and no case read for this person holds (#6873). One text
#: whether a case they cannot see holds it or none does: it never tells the two apart.
UNKNOWN_ASSET_ID = (
    "No asset with this id in the inventory or on a case you can see. Nothing was listed: try the asset's name, "
    "which an asset merged or imported again keeps."
)


async def _asset_filter(
    db: AsyncSession, organization_id: uuid.UUID, cases: list[Any], view: Any, text: str
) -> tuple[str | None, list[tuple[str, str]] | None, str | None]:
    """The list's ``asset`` as ``(name, inventory assets, refusal)``: a name, or an inventory id (#6873).

    A name on a visible case comes first, so a device named like an id is found by its name. An id is looked up
    in the inventory, then on the visible cases: the view keeps the id of an asset deleted or merged since it was
    built. The next build reads the ids again, and the case is then found by the asset's name alone, or by the id
    when a check of the case holds it (#7472): a check keeps the ids it was recorded with.
    """
    from app.services.ctem.assets.asset_keys import asset_key
    from app.services.ctem.reporting import cases_view as view_of
    from app.services.inventory import asset_store

    wanted = _uuid(text)
    if wanted is None or any(view_of.names_asset(members, view, text) for _case, members in cases):
        return text or None, None, None
    try:
        return None, list(await asset_store.assets_by_id(db, organization_id, asset_id=wanted)), None
    except asset_store.UnknownInventoryIdError:
        pass
    if any(view_of.about_assets(members, view, {str(wanted)}, ()) for _case, members in cases):
        return None, [(str(wanted), "")], None
    # After the inventory: a check also keeps the text it was asked with, which can be the id of a known asset.
    held = {asset_key(text), str(wanted)}
    if any(view_of.check_on_assets(case, members, view, names=held, ids={str(wanted)}) for case, members in cases):
        return None, [(str(wanted), "")], None
    if await asset_store.holds_name(db, organization_id, text) or any(
        view_of.check_on_assets(case, members, view, names=held) for case, members in cases
    ):
        return text, None, None
    return None, None, UNKNOWN_ASSET_ID


#: What a case tool answers for a case id that is neither an id nor an 8+ hex prefix (#4245).
CASE_ID_HINT = "case_id is the id list_ctem_cases answers, or its first 8+ characters."


def case_id_shape_error(value: object, name: str = "case_id") -> str:
    """``""`` when *value* is a full case id or an 8+ hex prefix, else the refusal (#4245); reads nothing."""
    from app.services.inventory.asset_store import id_prefix

    text = str(value or "").strip()
    if _uuid(text) is not None or id_prefix(text) is not None:
        return ""
    return CASE_ID_HINT.replace("case_id", name, 1)


async def resolve_case_id(
    db: AsyncSession, case_id: str, organization_id: uuid.UUID, *, follow_merge: bool = True
) -> tuple[uuid.UUID | None, str]:
    """The case *case_id* names: a full id, or a hex prefix of 8+ characters naming one case (#2103).

    Answers ``(id, "")`` or ``(None, why)``: an ambiguous prefix lists the ids it matches.
    A write passes ``follow_merge=False`` (#4245): a merged-away prefix is then refused with
    its survivor named, as the merged-away full id is, never written on the survivor.
    """
    from app.services.ctem.cases import cases_store as store

    full = _uuid(case_id)
    if full is not None:
        return full, ""
    found = await store.case_ids_with_prefix(db, str(case_id or ""), organization_id=organization_id, limit=5)
    if len(found) == 1:
        return found[0], ""
    if found:
        return None, f"case_id {case_id!r} matches several cases: {', '.join(str(f) for f in found)}. Pass the full id."
    # A merged-away case's prefix names its old id (#2289): the read then answers the survivor.
    merged = await store.merged_with_prefix(db, str(case_id or ""), organization_id=organization_id, limit=5)
    if len(merged) == 1:
        if not follow_merge:
            return None, merged[0].answer()
        return merged[0].case_id, ""
    if merged:
        ids = ", ".join(str(m.case_id) for m in merged)
        return None, f"case_id {case_id!r} matches several merged cases: {ids}. Pass the full id."
    # A deleted case's prefix answers its tombstone (#2880), as its full id does (#2328).
    from app.services.ctem.cases.case_delete import deleted_case_answer, deleted_with_prefix

    deleted = await deleted_with_prefix(db, str(case_id or ""))
    if len(deleted) == 1:
        answer = await deleted_case_answer(db, deleted[0])
        if answer:
            return None, answer
    if deleted:
        ids = ", ".join(str(d) for d in deleted)
        return None, f"case_id {case_id!r} matches several deleted cases: {ids}. Pass the full id."
    return None, f"No case {case_id}. {CASE_ID_HINT}"


async def write_case_id(
    db: AsyncSession, case_id: object, organization_id: uuid.UUID | None
) -> tuple[uuid.UUID | None, str]:
    """The case a write names by its id or an 8+ hex prefix (#4245), as ``(id, "")`` or ``(None, why)``.

    A prefix that names no single live case refuses the write before any change: an
    ambiguous prefix lists the ids it matches, a merged-away prefix names its survivor, a
    deleted one answers its tombstone. A full id is taken as given: the write then reads it
    and answers a miss as it always did. Without an organization only a full id passes.
    """
    full = _uuid(case_id)
    if full is not None:
        return full, ""
    if organization_id is None:
        return None, f"No case {case_id}."
    return await resolve_case_id(db, str(case_id or ""), organization_id, follow_merge=False)


async def resolve_write_case_ids(
    db: AsyncSession, values: list[str], organization_id: uuid.UUID | None
) -> tuple[list[uuid.UUID], str]:
    """Each case id or 8+ hex prefix of a list write resolved (#4245); the first miss refuses them all."""
    out: list[uuid.UUID] = []
    for value in values:
        found, why = await write_case_id(db, value, organization_id)
        if found is None:
            return [], why
        out.append(found)
    return out, ""


async def missing_case_answer(
    db: AsyncSession, case_id: object, wanted: uuid.UUID | None, organization_id: uuid.UUID | None
) -> str:
    """What a case tool answers when *wanted* names no case the caller sees (#2289).

    A case merged into another answers the survivor, when and by whom, so the caller
    follows it; an id never created (or deleted) keeps ``No case <id>.``.
    """
    from app.services.ctem.cases import cases_store as store

    if wanted is not None and organization_id is not None:
        merged = await store.merged_into(db, wanted, organization_id=organization_id)
        if merged is not None:
            return merged.answer()
    if wanted is not None:
        # Every case tool answers a deleted case's tombstone (#2880), not only the reads (#2328).
        from app.services.ctem.cases.case_delete import deleted_case_answer

        deleted = await deleted_case_answer(db, wanted)
        if deleted:
            return deleted
    return f"No case {case_id}."


def _when(value: object) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))


def case_page_url(case_id: object) -> str:
    """The case page on the XTM One host (#3063), empty when ``FRONTEND_URL`` is not set.

    Built here so an agent copies it: a model composing the link from a base URL in its
    context put the case on an OpenCTI host, where the page does not exist.
    """
    from app.core.config import settings

    base = (getattr(settings, "frontend_url", "") or "").rstrip("/")
    # The app route of work_item_ctem_case.case_path, which the frontend serves.
    return f"{base}/ctem/cases/{case_id}" if base and case_id else ""


#: Output schema keyword (#3784): ``{"when": {field: value}, "field": "<object key>"}`` on an
#: array's ``items`` says that, in each item matching *when*, ``<field>.url`` is a CTEM case
#: page: the platform writes it from the run's own case reads, never takes the model's.
CASE_LINK_KEYWORD = "x-xtm-case-link"

_CASE_TOOLS = frozenset({"list_ctem_cases", "get_ctem_case"})
_CASE_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def _tool_payload(content: str) -> Any:
    """The first JSON object of a tool answer, ``None`` when it holds none."""
    start = content.find("{")
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(content, start)[0]
    except ValueError:
        return None


def cases_read(messages: list[Any]) -> dict[str, str]:
    """Case id -> title of every case ``list_ctem_cases`` / ``get_ctem_case`` served in *messages* (#3784)."""
    found: dict[str, str] = {}
    for message in messages or []:
        name = str(getattr(message, "name", None) or "")
        if getattr(message, "role", None) != "tool" or not any(
            name == t or name.endswith(f"__{t}") for t in _CASE_TOOLS
        ):
            continue
        payload = _tool_payload(str(getattr(message, "content", "") or ""))
        if not isinstance(payload, dict):
            continue
        listed = payload.get("cases")
        rows: list[Any] = listed if isinstance(listed, list) else [payload]
        for row in rows:
            if isinstance(row, dict) and _CASE_ID_RE.fullmatch(str(row.get("id") or "")):
                found[str(row["id"]).lower()] = str(row.get("title") or "")
    return found


def _ground_ref(ref: dict[str, Any], cases: dict[str, str]) -> None:
    """*ref*'s ``url`` set to the page of the case it names (by id in the url, else by title), or removed."""
    ids = [m.lower() for m in _CASE_ID_RE.findall(str(ref.get("url") or ""))]
    case_id = next((i for i in ids if i in cases), None)
    if case_id is None:
        label = " ".join(str(ref.get("label") or "").split()).casefold()
        titled = [i for i, title in cases.items() if label and " ".join(title.split()).casefold() == label]
        case_id = titled[0] if len(titled) == 1 else None
    url = case_page_url(case_id) if case_id else ""
    if url:
        ref["url"] = url
    else:
        ref.pop("url", None)


def _ground_node(data: Any, schema: Any, cases: dict[str, str], depth: int = 0) -> None:
    if depth > 32 or not isinstance(schema, dict):
        return
    if isinstance(data, dict):
        for key, sub in (schema.get("properties") or {}).items():
            if key in data:
                _ground_node(data[key], sub, cases, depth + 1)
    elif isinstance(data, list) and isinstance(schema.get("items"), dict):
        items = schema["items"]
        rule = items.get(CASE_LINK_KEYWORD)
        for item in data:
            if isinstance(rule, dict) and isinstance(item, dict):
                when = rule.get("when") or {}
                ref = item.get(str(rule.get("field") or ""))
                if all(item.get(k) == v for k, v in when.items()) and isinstance(ref, dict):
                    _ground_ref(ref, cases)
            _ground_node(item, items, cases, depth + 1)


def ground_case_links(text: str | None, schema: dict[str, Any] | None, messages: list[Any]) -> str | None:
    """*text* (a structured JSON result) with every case link its *schema* marks built, not trusted (#3784).

    Each link :data:`CASE_LINK_KEYWORD` marks is overwritten with :func:`case_page_url` of the case
    it names among those the run read (*messages*), or removed when it names none: a model that
    writes a case link by hand doubles the host or leaves code in it. *text* is returned unchanged
    when the schema marks nothing, it is not JSON, or nothing changed. Never raises.
    """
    if not text or not isinstance(schema, dict) or CASE_LINK_KEYWORD not in json.dumps(schema):
        return text
    try:
        payload = json.loads(text)
        before = json.dumps(payload, sort_keys=True)
        _ground_node(payload, schema, cases_read(messages))
        if json.dumps(payload, sort_keys=True) == before:
            return text
        return json.dumps(payload, indent=2, ensure_ascii=False)
    except Exception:
        logger.warning("Case link grounding failed; the result is kept as written", exc_info=True)
        return text


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


async def _write_failed(exc: BaseException, case_id: object, what: str) -> str:
    """The answer of a case write that failed before its commit, by class of failure (#2517).

    A lock wait (another transaction held the case row past the lock timeout) is
    busy and retryable (naming the source recompute when it is the holder, #4592); any other
    failure keeps the generic answer and names whether the database or something else failed, so a caller never guesses a cause.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.db_availability import POOL_BUSY_WRITE_ANSWER, is_pool_timeout
    from app.services.ctem.cases import case_locks, recompute_answer

    if case_locks.is_lock_wait(exc):
        return await recompute_answer.busy_answer_now(case_id)
    # No pooled connection became free in time (#2561): busy too, never a failure.
    if is_pool_timeout(exc):
        return POOL_BUSY_WRITE_ANSWER
    kind = "a database error" if isinstance(exc, SQLAlchemyError) else "an unexpected error"
    return f"Error: {what} right now ({kind}). Say so; nothing was changed."


#: The card room of a detection gap's context: the case and the opening of its remediation (#3333).
GAP_CONTEXT_CHARS = 400
#: How many times a new sighting rebuilds its note when the gap item moves under it (#6542).
GAP_NOTE_ATTEMPTS = 5

#: What stands in place of a remediation sentence left off the card for an id it holds (#5531).
GAP_ID_SENTENCE = "(Detail with its id in the item description.)"


def _gap_ask_texts(title: object, remediation: object) -> tuple[str, str]:
    """The card context of a detection gap and its whole readable text, in whole sentences (#3333, #5531). Pure.

    A sentence holding an id is replaced in place by :data:`GAP_ID_SENTENCE` (consecutive
    ones by a single mark), so the sentences around it are never joined into one. The
    card keeps whole sentences within :data:`GAP_CONTEXT_CHARS` and ends with
    ``CUT_MARK`` when some are left out; a first sentence too long alone is cut on a
    word boundary by ``fit``, marked too. The second text is the whole readable
    remediation, kept as the card's "Full context".
    """
    from app.services.decision_ask import CUT_MARK, fit, unreadable_reasons

    head = f"CTEM case {str(title or '').strip()}"
    if unreadable_reasons(head):
        head = "This CTEM case"
    text = " ".join(str(remediation or "").split())
    sentences = [s for s in re.split(r"(?<=[.!?;])\s+", text) if s]
    readable: list[str] = []
    for sentence in sentences:
        if not unreadable_reasons(sentence):
            readable.append(sentence)
        elif not readable or readable[-1] != GAP_ID_SENTENCE:
            readable.append(GAP_ID_SENTENCE)
    if sentences and all(s == GAP_ID_SENTENCE for s in readable):
        readable = ["The remediation and its ids are in the item description."]
    full = f"{head}: {' '.join(readable)}" if readable else head
    if len(full) <= GAP_CONTEXT_CHARS:
        return full, full
    shown = f"{head}:"
    for sentence in readable:
        if len(f"{shown} {sentence} {CUT_MARK}") > GAP_CONTEXT_CHARS:
            break
        shown = f"{shown} {sentence}"
    if shown == f"{head}:":
        return fit(f"{head}: {readable[0]}", GAP_CONTEXT_CHARS), full
    return f"{shown} {CUT_MARK}", full


def gap_ask_context(title: object, remediation: object) -> str:
    """The decision card context of a detection gap: the case and its remediation, in readable sentences (#3333).

    The remediation is the desk's free text and often names a simulation, an
    inject or a rule by id, which the card refuses (``normalize_ask``). Each
    sentence holding such a token is replaced in place by a pointer to the item's
    description, where ids belong; a remediation past the card room ends on a whole
    sentence and the cut mark (#5531).
    """
    return _gap_ask_texts(title, remediation)[0]


def gap_ask(title: object, remediation: object, base: dict[str, Any]) -> dict[str, Any]:
    """*base* with the gap's card context, and its whole readable text as ``context_full`` when cut (#5531). Pure."""
    from app.services.decision_ask import with_full_context

    context, full = _gap_ask_texts(title, remediation)
    return with_full_context({**base, "context": context}, full)


def control_change_decision(
    prevention: dict[str, Any], change: dict[str, Any], case_title: object, remediation: object
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """(title, description, payload, ask) of the decision of one prevention control (#6052). Pure.

    Shared by the tool (:func:`_file_control_change`) and the re-file of a folded change (#5611), so a
    folded endpoint-control change comes back as this decision, never as a person's gap card.
    """
    rollback = prevention.get("rollback") or "remove the indicator or revert the policy"
    options = [
        {
            "key": GAP_APPLY,
            "label": "Apply the change",
            "effect": (
                "The prevention control is applied through its security platform, read back (it exists with its "
                f"action and assignment), its rollback ({rollback}) noted, then the gap is re-tested."
            )[:_MAX_EFFECT_CHARS],
        }
    ]
    controls = [str(c) for c in change.get("missing") or []]
    if controls:
        options.append(
            {
                "key": GAP_ACCEPT_UNMET,
                "label": "Accept as residual risk",
                "effect": f"Accept the missing {' and '.join(controls)} as residual risk; recorded on the case, "
                "no re-test.",
            }
        )
    options.append(
        {"key": "declined", "label": "Declined", "effect": "The control is not applied; the gap stays open."}
    )
    question, title = control_change_texts(prevention, case_title)
    ask = {
        "question": question,
        "context": gap_ask_context(
            case_title,
            "Production change on one endpoint prevention control: the detection fired and no response "
            "action on its rule applies. " + str(remediation or ""),
        ),
        "options": options,
        "recommendation": GAP_APPLY,
    }
    payload: dict[str, Any] = {
        "gate": PRODUCTION_CHANGE_GATE,
        "prevention_change": prevention,
        "root_cause": "no_response",
        "ctem_case_id": change.get("case_id"),
        "simulation_id": change.get("simulation_id"),
        "asset_id": change.get("asset_id"),
        "technique": change.get("technique"),
        "inject_id": change.get("inject_id"),
        "changes": [change],
    }
    body = [
        f"Production change on an endpoint prevention control: {prevention['kind']}, action "
        f"{prevention['action']}, values {', '.join(prevention['values'])}"
        + (f", scope {prevention['scope']}" if prevention.get("scope") else "")
        + (f", expiration {prevention['expiration']}" if prevention.get("expiration") else "")
        + f". Rollback: {rollback}.",
        f"CTEM case {change.get('case_id')}, gap {change.get('gap')}.",
        str(remediation or "").strip(),
    ]
    return title, "\n\n".join(b for b in body if b), payload, ask


#: What a case read answers on a failure that is not a pool timeout.
CASE_READ_FAILED = "Error: the case could not be read right now. Say so; do not guess it."


def case_read_failed(exc: BaseException, log_line: str, generic: str) -> str:
    """The answer of a case read that failed (#2561): busy on a pool timeout, else *generic*.

    A pool checkout timeout is transient load, so the agent is told to retry
    rather than report a failure; anything else keeps the generic answer.
    """
    from app.core.db_availability import POOL_BUSY_ANSWER, is_pool_timeout

    if is_pool_timeout(exc):
        logger.info("%s: no pooled connection became free in time", log_line)
        return POOL_BUSY_ANSWER
    logger.warning(log_line, exc_info=True)
    return generic


def _bounded_row(row: dict[str, Any], fields: str) -> dict[str, Any]:
    """One issue row as a page serves it (#2681): its lists capped with a ``more_<field>`` count, or compact."""
    if fields == "compact":
        return {k: row[k] for k in _COMPACT_FIELDS if k in row}
    out = dict(row)
    for field, cap in _ROW_LIST_CAPS.items():
        values = out.get(field)
        if isinstance(values, list) and len(values) > cap:
            out[field] = values[:cap]
            out[f"more_{field}"] = len(values) - cap
    return out


def _cve_rollups(rendered: dict[str, Any], issues: list[dict[str, Any]]) -> dict[str, Any]:
    """Case-level CVE rollups from every issue row, whatever the page cut (#2681).

    ``cve_ids`` and ``kev_cve_ids`` list the CVEs of the open rows, ``lead_cve`` the KEV one
    first then the highest CVSS and EPSS. A closed case (#6304) reads every visible row: its
    members read ``open: false`` once the decision lands, and its CVEs still say what it was
    about. When the signal facts were not read (``members_facts_unread``) and nothing restricts
    the aggregates, ``kev_count``, ``max_cvss`` and ``max_epss`` stay null (#2225: unknown, never a number read as exact)
    and the rows answer ``rows_kev_count``, ``rows_max_cvss`` and ``rows_max_epss``,
    lower bounds of the case that ``rows_facts`` names as such.
    """
    closed = rendered.get("state") in CLOSED_STATES
    open_rows = [r for r in issues if (closed or r.get("open")) and r.get("cve")]
    # A signal row names every KEV CVE of its signal in ``kev_cves`` (#2755), not only its first.
    named_kev = {str(c) for r in open_rows for c in (r.get("kev_cves") or ())}
    # #5606: the CVEs the duplicate sweep re-keyed the case on, recorded on the case.
    raw = rendered.get("recorded_cves")
    recorded: dict[str, Any] = raw if isinstance(raw, dict) else {}
    recorded_ids = {str(c) for c in recorded.get("cve_ids") or []}
    recorded_kev = {str(c) for c in recorded.get("kev_cve_ids") or []}
    cves = sorted({str(r["cve"]) for r in open_rows} | named_kev | recorded_ids | recorded_kev)
    kev = sorted(
        {str(r["cve"]) for r in open_rows if r.get("kev") and not r.get("kev_cves")} | named_kev | recorded_kev
    )
    lead = max(
        open_rows,
        key=lambda r: (bool(r.get("kev")), float(r.get("cvss") or 0), float(r.get("epss") or 0)),
        default=None,
    )
    out: dict[str, Any] = {"cve_ids": cves, "kev_cve_ids": kev, "lead_cve": lead["cve"] if lead else None}
    if rendered.get("members_facts_unread") and not rendered.get("aggregates_restricted") and open_rows:
        cvss = [float(r["cvss"]) for r in open_rows if r.get("cvss") is not None]
        epss = [float(r["epss"]) for r in open_rows if r.get("epss") is not None]
        out.update(
            {
                "rows_kev_count": len(kev),
                "rows_max_cvss": max(cvss) if cvss else None,
                "rows_max_epss": max(epss) if epss else None,
                "rows_facts": (
                    "lower bounds from the open issue rows; the unread signal CVEs may raise them, "
                    "so kev_count, max_cvss and max_epss stay unknown"
                ),
            }
        )
    return out


def issue_page_options(issues_limit: object, issue_fields: object) -> tuple[int, str, str]:
    """``(limit, fields, why)`` of a case read's page options (#2681); *why* is set on a bad value."""
    fields = str(issue_fields or "full").strip().lower() or "full"
    if fields not in _ISSUE_FIELDS:
        return 0, "", "issue_fields is 'full' or 'compact'."
    try:
        limit = int(str(issues_limit or _ISSUE_PAGE).strip())
    except (TypeError, ValueError):
        return 0, "", f"issues_limit is a whole number from 1 to {_ISSUE_PAGE}."
    return max(1, min(_ISSUE_PAGE, limit)), fields, ""


def _bounded_issues(
    rendered: dict[str, Any],
    offset: int = 0,
    *,
    limit: int = _ISSUE_PAGE,
    fields: str = "full",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """*rendered* with one page of issues from *offset*, the total, a truncated flag and *extra* (#2092, #2681).

    The issues come ranked (``cases_view.hydrate``), Restricted rows last, so
    the page keeps the ones that matter; the counts and scores stay those of the case.
    A page holds at most *limit* rows (:data:`_ISSUE_PAGE` at most) and stops filling
    before the whole answer passes :data:`_ANSWER_BUDGET` characters (``page_cut_by``
    ``"size"``); each row's lists are capped (:data:`_ROW_LIST_CAPS`). ``issues_next_offset``
    reads the next page (#2103), ``None`` on the last one, so chained pages serve every
    issue exactly once. The CVE rollups are computed on every row, never the page alone.
    """
    issues = list(rendered.get("issues") or [])
    start = max(0, int(offset or 0))
    cap = max(1, min(_ISSUE_PAGE, int(limit or _ISSUE_PAGE)))
    head = {k: v for k, v in rendered.items() if k != "issues"}
    head.update(_cve_rollups(rendered, issues))
    head.update(extra or {})
    # The envelope fields added below stay under 200 characters.
    budget = _ANSWER_BUDGET - len(_dump(head)) - 200
    page: list[dict[str, Any]] = []
    used = 2  # the list's brackets
    cut_by_size = False
    for row in issues[start : start + cap]:
        served = _bounded_row(row, fields)
        size = len(_dump(served)) + 2  # the separator
        if len(page) >= _MIN_PAGE_ROWS and used + size > budget:
            cut_by_size = True
            break
        page.append(served)
        used += size
    end = start + len(page)
    more = len(issues) > end
    return {
        **head,
        "issues": page,
        "issues_total": len(issues),
        "issues_offset": start,
        "issues_truncated": start > 0 or more,
        "issues_next_offset": end if more else None,
        "page_cut_by": ("size" if cut_by_size else "count") if more else None,
        "issue_fields": fields,
    }


def case_answer(
    rendered: dict[str, Any], offset: int, *, limit: int, fields: str, extra: dict[str, Any]
) -> dict[str, Any]:
    """The body every ``get_ctem_case`` handler answers: one bounded page, its head counts from its table (#6338).

    The case tools' read and the ``ctem`` group's enriched read (``ctem_read.build_case_read``) both end
    here, so the head and ``asset_table`` agree whatever group serves the tool. The head counts are taken
    once per answer: a second pass would overwrite ``open_at_source_issue_count`` with the table's count.
    """
    from app.services.ctem.cases.case_asset_table import with_head_counts

    return with_head_counts(_bounded_issues(rendered, offset, limit=limit, fields=fields, extra=extra))


def _same_gate(events: list[Any], gate: dict[str, Any]) -> bool:
    """Whether the newest ``gate`` event of this gate key already records this decision (#2092).

    An identical decision written again (a retried call after a timeout) is not
    recorded twice. An ``answered`` write is matched on the answer alone, never on
    who answered (#4774): the platform records a person's answer with their user id
    (``gate_answer.apply_answer``) and the "Gate answered" run writes it again
    with a name or its own id. The newest event of the gate already ``answered``
    (no ``waited`` after it) with the same option, or with no option (a free-text
    answer the run maps to one), is that decision; another option is a new answer. A write naming its
    decision item (``work_item_id``, #6055) is never matched against the answer of another gate of the
    same key answered with the same option (re-tests, a refiled gate). Once an event names that item, the
    waits of the other items are left out too (#7249): the wait of the next decision never makes the answer
    of this one new again. A ``waited`` write is decided by :func:`_gate_unchanged`.
    """
    from app.services.ctem.cases.gate_pairs import of_brought, without_item_ends

    key = str(gate.get("key") or "").strip()
    item_id = str(gate.get("work_item_id") or "").strip()
    # The wait of a merged case the platform ended is no decision of this one (#7441).
    every = [e for e in events if e.kind == "gate" and e.from_value == key]
    of_gate = without_item_ends(every)
    if item_id and (brought := of_brought(every, item_id)):
        # The card of a merged case, answered: its answer is already recorded, whatever this case waits on.
        of_gate = brought
    elif item_id:
        named = any(getattr(e, "work_item_id", None) == item_id for e in of_gate)
        of_gate = [
            e
            for e in of_gate
            if getattr(e, "work_item_id", None) in (None, "", item_id) or (e.to_value == "waited" and not named)
        ]
    newest = of_gate[-1] if of_gate else None
    if newest is None:
        return False
    outcome = str(gate.get("outcome") or "")
    if outcome == "answered" and newest.to_value == "answered":
        recorded = (newest.evidence or "").strip().casefold()
        option = str(gate.get("option") or "").strip()[:300].casefold()
        return not recorded or recorded == option
    return (
        (newest.to_value or "") == str(gate.get("outcome") or "")
        and (newest.reason or "") == (str(gate.get("by") or "").strip()[:300])
        and (newest.evidence or "") == (str(gate.get("option") or "").strip()[:300])
    )


async def _gate_unchanged(db: Any, case_id: str, events: list[Any], gate: dict[str, Any]) -> str | None:
    """Why this ``gate`` write adds nothing to the case, for ``unchanged_why``; ``None`` when it is written.

    A ``waited`` write (#7249) is held back by a wait still open on the gate, its own or another decision's
    (one ask, one answer, #4839: the rule ``record_gate`` applies), or because the decision it names no
    longer waits (a late retry after the answer). The ended wait of another decision never holds it back.
    """
    from app.services.ctem.cases.gate_answers import unpaired_waited
    from app.services.ctem.cases.open_gates import gate_item_ended

    if str(gate.get("outcome") or "") != "waited":
        return "this decision is already recorded on the gate" if _same_gate(events, gate) else None
    key = str(gate.get("key") or "").strip()
    item_id = str(gate.get("work_item_id") or "").strip()
    waited = unpaired_waited(events, key)
    if waited is None and item_id:
        # This decision's own wait, with the answer of another one written after it (#6055).
        own = unpaired_waited(events, key, item_id)
        waited = own if getattr(own, "work_item_id", None) == item_id else None
    if waited is not None:
        holder = str(getattr(waited, "work_item_id", None) or "")
        if item_id and holder and holder != item_id:
            return (
                f"the gate already has a wait with no answer yet, recorded for the decision {holder}: "
                "a second one is not written while it is open"
            )
        return "the gate already has this wait, with no answer yet"
    item = _uuid(item_id)
    if item is not None and await gate_item_ended(db, case_id, item):
        return "the decision named no longer waits for an answer, so the case is not put back to wait on it"
    return None


def _inconclusive_why(
    remediation_kind: str | None,
    evidence_type: str | None,
    *,
    protocol_mismatch: bool = False,
    partial_run: bool = False,
    partial_note: str = "",
) -> str:
    """Why a passing result was recorded inconclusive and what would resolve the case (#6601). Pure.

    The version sentences are said only of a case whose remediation is a version (``VERSION_REMEDIATIONS``).
    """
    from app.services.ctem.core.check_results import VERSION_REMEDIATIONS

    if protocol_mismatch:
        return (
            "recorded as inconclusive: the case stays open; only a check that read the exposed port(s) over their "
            "own protocol (an Nmap -sU or service UDP probe for a UDP port) resolves it"
        )
    if (remediation_kind or "") in VERSION_REMEDIATIONS:
        if evidence_type == "validation":
            return (
                "recorded as inconclusive validation evidence: a patch or upgrade case resolves only on remediation "
                "evidence (a version inventory showing every in-scope endpoint at or above the fixed build, "
                "evidence_type remediation)"
            )
        return (
            "recorded as inconclusive: the case stays open with its remediation; only a check proving the fixed "
            "version resolves it"
        )
    if partial_run:
        named = f" ({partial_note.strip()})" if partial_note.strip() else ""
        return (
            f"recorded as inconclusive: the run covers only part of the threat{named}; the case stays open. A run "
            "that plays every technique, with none left untested, is conclusive"
        )
    return (
        "recorded as inconclusive: the case stays open with its remediation; only a conclusive passing check of the "
        "exposure resolves it"
    )


def _written(event: Any) -> dict[str, Any]:
    """One history entry a write added, as the compact update answer names it (#2092).

    A threat package row stores the coverage id in ``from`` and the Grouping id in ``to``
    (``threat_package.record_threat_package``): it is named field by field (#2429), so no
    reader takes the coverage id for a previous value.
    """
    # The id get_ctem_case reads the entry back by (#6473).
    entry_id = str(event.id) if getattr(event, "id", None) else None
    if event.kind == "threat_package":
        return {
            "id": entry_id,
            "kind": event.kind,
            "grouping_id": event.to_value,
            "coverage_id": event.from_value,
            "url": event.evidence,
            "reason": (event.reason or "")[:300] or None,
        }
    return {
        "id": entry_id,
        "kind": event.kind,
        "from": event.from_value,
        "to": event.to_value,
        # #6286: an evidence request is echoed whole, so its answer can name it.
        "reason": (event.reason or "")[: None if event.kind == "evidence_request" else 300] or None,
    }


async def case_read_extra(
    db: AsyncSession, case: Any, rendered: dict[str, Any], running: dict[str, Any] | None, *, user_id: str
) -> dict[str, Any]:
    """The fields every ``get_ctem_case`` handler adds to the case (#2825), in one place.

    The case tools' read and the ``ctem`` group's enriched read (``ctem_read.build_case_read``)
    both call it, so a field added here reaches every agent whatever group serves the tool:
    the running versions, what a proposal may claim from them (#1472), the catch-up place of a
    case not asked yet (#2345), the open decisions the case waits on (#2782) and the case page's
    per-asset table with its provenance (#6307).
    """
    from app.services.ctem.assets import case_versions
    from app.services.ctem.assets import version_match as matching
    from app.services.ctem.cases import case_routing as routing
    from app.services.ctem.cases import case_stall as stall
    from app.services.ctem.decisions import gate_order as ctem_gate_order
    from app.services.ctem.reporting import case_waits

    if case.remediation_kind == "upgrade" and (not running or not running.get("versions")):
        # No asset reports the product: the case's own signals may name the running version (#3244),
        # and the package of a case opened with no product label (#3485), as match_for_case reads them.
        signal = await case_versions.signal_versions_for_case(db, case)
        if signal:
            history = (running or {}).get("history")
            running = {**signal, "history": history} if history is not None else signal
    from app.services.ctem.cases import case_asset_table as ctem_case_asset_table

    # #6307: one row per asset with the live state per source, and the signals per source, folded as
    # the case page folds them; ``issues`` and ``assets`` stay served (additive) for the existing readers.
    folded = await ctem_case_asset_table.agent_read(db, case, rendered)
    # The running versions a conclusive check read on the hosts (#2980): served and matched.
    running = matching.with_validated_versions(
        running,
        getattr(case, "validations", None),
        remediation_kind=getattr(case, "remediation_kind", None),
        table=folded.get("asset_table"),
    )
    match = (
        matching.version_match(
            running,
            # #3485: a case opened with no product label is named by the package its signals name.
            product_label=(running or {}).get("product_label") or case.product_label,
            fixed_version=case.fixed_version,
            # The running versions OpenCTI places as affected or not (#1783), never a range.
            affected=matching.affected_from_outcomes(rendered.get("issues")),
            # A conclusive exposure validation is the proof the card names (#3245).
            validations=getattr(case, "validations", None),
        )
        if case.remediation_kind == "upgrade"
        else None
    )
    extra: dict[str, Any] = {"running_versions": running, "version_match": match}
    # #4827, #6705: the inventory's and the findings' versions clear their devices, as the case page reads it.
    await matching.reconcile_rows_unverified(db, [rendered], budget=matching.CASE_READ_BUDGET_SECONDS)
    # The case page on the XTM One host (#3063): an agent links it as served, never composes it.
    extra["url"] = case_page_url(case.id)
    # A case the catch-up has not asked yet names its place in the backlog (#2345).
    place = (await routing.catch_up_places(db, [case.id])).get(str(case.id))
    if place is not None:
        extra["catch_up"] = place
    # The open decisions the case waits on, whatever their key (#2782): the agent sees what the page shows.
    extra["pending_decisions"] = await ctem_gate_order.pending_decisions(
        str(case.id),
        user_id=user_id,
        state=getattr(case, "state", None),
        fixed_version=getattr(case, "fixed_version", None),
    )
    # #5740: with no gate waited, ``waiting_on`` names the open decisions, as the case page reads it.
    if not (rendered.get("waiting_on") or {}).get("gate") and extra["pending_decisions"]:
        extra["waiting_on"] = ctem_gate_order.decisions_wait(
            rendered.get("waiting_on"),
            [{**p, "waiting": True, "asked_at": None} for p in extra["pending_decisions"]],
            getattr(case, "owner_user_id", None),
        )
    from app.services.ctem.validation import validation_scopes as ctem_validation_scopes

    # The scopes a validation offers, with their counts, read without opening a gate (#3052).
    extra["validation_scopes"] = await ctem_validation_scopes.for_case(db, case, rendered)
    # #5620: when the case's tickets are next asked about, from the stale-ticket window, never the SLA.
    follow_up = await _ticket_follow_up(db, case)
    if follow_up is not None:
        extra["ticket_follow_up"] = follow_up
    # #7226: the armed reminder the case page shows, and the one reading of what the case waits on.
    row = {**rendered, **extra, "id": str(case.id)}
    await stall.with_next_check(db, [row])
    if row.get("next_check"):
        extra["next_check"] = row["next_check"]
    await case_waits.with_waits(db, [row], getattr(case, "organization_id", None))
    extra["waits_on"] = row["waits_on"]
    extra.update(folded)
    return extra


async def _ticket_follow_up(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """The case's ``ticket_follow_up`` (#5620); ``None`` when it holds no open ticket or the read fails."""
    from app.services.ctem.ticketing import ticket_behaviors as tb
    from app.services.ctem.ticketing import ticketing as tk

    if not isinstance(getattr(case, "tickets", None), list) or not tk.managed_tickets(case):
        return None
    try:
        behaviors = await tb.load(db, getattr(case, "organization_id", None))
    except Exception as exc:  # the read never fails the case read
        logger.info("CTEM case %s: ticket behaviours not read (%s)", getattr(case, "id", ""), exc)
        behaviors = None
    return tk.ticket_follow_up(case, behaviors, datetime.now(UTC))


#: Most devices named to the writer of a case title (#6683).
_TITLE_DEVICES_NAMED = 5


async def _title_devices(
    db: AsyncSession, case: Any, title: str, rendered: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """What the case holds, for the writer of its *title*, and why the title is refused, else ``None`` (#6683).

    The count reads every member; the devices named are those of the members *rendered* for the person.
    """
    from app.services.ctem.assets.asset_keys import asset_key
    from app.services.ctem.assets.case_devices import case_devices
    from app.services.ctem.cases import case_title_count as title_count
    from app.services.ctem.scoping import claimed_devices

    unread = {"count": None, "note": "The devices of the case could not all be read: the title was not checked."}
    try:
        async with db.begin_nested():
            devices = await case_devices(db, case)
    except Exception:
        logger.info("CTEM case %s: its devices could not be read for its title", case.id, exc_info=True)
        return unread, None
    if not devices.countable:
        return unread, None
    names = devices.names()
    if not names:
        return {"count": 0, "note": "The case lists no device."}, None
    seen = {asset_key(name) for issue in rendered.get("issues") or [] for name in issue.get("assets") or []}
    first = [name for name in names if asset_key(name) in seen][:_TITLE_DEVICES_NAMED]
    if title_count.too_many_devices(title, devices):
        named = f" ({', '.join(first)}{', ...' if len(names) > len(first) else ''})" if first else ""
        return {}, (
            f"Refused: the title counts {claimed_devices.claimed_devices(title)} devices and the case holds "
            f"{len(names)}{named}. A title never counts more devices than its case: other devices belong on their "
            "own signal or case. Nothing was changed."
        )
    kept = title_count.title_devices(case, devices) or 0
    whole = "the open devices of the case" if title_count.counts_open_devices(case) else "every device of the case"
    note = f"A final 'on 9 devices' is kept equal to {whole}: end a title about a part of the case another way."
    if kept and title_count.recounted_title(title, kept) is not None:
        note = f"The final device count of this title will become {kept}. {note}"
    return {"count": len(names), "first": first, "note": note}, None


async def _compact_write(
    db: AsyncSession, case: Any, *, state_before: str | None, known: set[Any], **recorded: Any
) -> dict[str, Any]:
    """The compact answer of a validation or ticket write (#2473), never the whole case re-read.

    The case id, title and state after the write, whether that state moved, what this call
    recorded (*recorded*) and the history events it added; ``get_ctem_case`` reads the rest.
    A history read that fails after the commit leaves ``history_written`` empty.
    """
    from app.services.ctem.scoping import case_history as ctem_case_history

    written: list[dict[str, Any]] = []
    try:
        after = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
        written = [_written(e) for e in after if e.id not in known]
    except Exception:
        logger.info("CTEM case write: written events unreadable for %s", case.id, exc_info=True)
    answer: dict[str, Any] = {
        "id": str(case.id),
        "title": case.title,
        "state": case.state,
        "state_changed": case.state != state_before,
    }
    if case.state != state_before:
        answer["previous_state"] = state_before
        answer["resolution_kind"] = getattr(case, "resolution_kind", None)
    answer.update(recorded)
    answer["history_written"] = written
    return answer


def _validation_scope(scope: Any) -> dict[str, Any]:
    """``record_validation`` keywords from the tool's ``scope`` object (#3023): kind, asset count, label.

    ``assets`` is a count or the list of assets the validation ran on (its length is the count).
    """
    if not isinstance(scope, dict):
        return {}
    kind = str(scope.get("kind") or "").strip() or None
    assets = scope.get("assets")
    count = len(assets) if isinstance(assets, list) else assets if isinstance(assets, int) else None
    label = str(scope.get("label") or "").strip() or None
    return {"scope": kind, "asset_count": count, "scope_label": label}


def _recorded_validation(case: Any, provider: str, ref: str) -> dict[str, Any] | None:
    """The stored validation entry of *(provider, ref)* with its index, as the write keeps it (#2473)."""
    wanted = ((provider or "").strip()[:40], (ref or "").strip()[:300])
    entries = list(getattr(case, "validations", None) or [])
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if (entry.get("provider"), entry.get("ref")) == wanted:
            shown = {
                k: entry.get(k)
                for k in (
                    "provider",
                    "kind",
                    "ref",
                    "result",
                    "reported_result",
                    "conclusive",
                    "evidence_type",
                    "source_mode",
                    "source_mode_corrected",
                    "observed_at",
                    "observed_at_derived",
                    "not_conclusive_reason",
                    "at",
                )
                if entry.get(k) is not None
            }
            if entry.get("mitigation_only"):
                shown["mitigation_only"] = True
            if entry.get("run_order"):
                shown["run_order"] = entry["run_order"]
            if entry.get("running_versions"):
                shown["running_versions"] = entry["running_versions"]
            if isinstance(entry.get("control"), dict):
                # #4772: the reachability control, ``answered`` null while the check is pending.
                shown["control"] = entry["control"]
            return {"index": index, **shown}
    return None


def _recorded_ticket(case: Any, integration: str, key: str) -> dict[str, Any] | None:
    """The stored ticket reference of *(integration, key)*, as the write keeps it (#2473)."""
    wanted = ((integration or "").strip()[:80], (key or "").strip()[:120])
    for entry in reversed(list(getattr(case, "tickets", None) or [])):
        if (entry.get("integration"), entry.get("key")) == wanted:
            return {k: entry.get(k) for k in ("integration", "key", "url", "status", "at") if entry.get(k) is not None}
    return None


def _deploy_in_flight(gap: dict[str, Any] | None, draft: object) -> bool:
    """Whether the gate already let this very draft deploy and no answer is recorded yet (#7546). Pure."""
    from app.services.ctem.reporting.cases_view import rule_draft_digest

    held = gap or {}
    return bool(held.get("deploy_passed")) and rule_draft_digest(held.get("rule_draft")) == rule_draft_digest(draft)


def _in_flight_answer(gap_key: str) -> str:
    """What a second proposal of a draft whose deploy already passed is told (#7546). Pure."""
    return (
        f"The deploy of this very rule already passed {PRODUCTION_CHANGE_GATE} for gap {gap_key} and is not recorded "
        "yet: never start a second one. Read the rule on its platform first. It exists: record action answer, outcome "
        "deployed, with rule_id and evidence. It does not exist and no member is deploying it: that pass still "
        "stands, deploy it once, then record the answer. Nothing was written."
    )


def _gap_decision_state(gap: dict[str, Any] | None) -> tuple[object, ...]:
    """What decides a gap's deploy, compared before and after the case lock (#7546). Pure."""
    from app.services.ctem.reporting.cases_view import rule_draft_digest

    held = gap or {}
    return (
        rule_draft_digest(held.get("rule_draft")),
        str(held.get("decision_item_id") or ""),
        str((held.get("answer") or {}).get("outcome") or ""),
        bool(held.get("deploy_passed")),
        str((held.get("deployed_rule") or {}).get("rule_id") or ""),
    )


def _answered_deploy(item: dict[str, Any]) -> bool:
    """Whether a person answered ``deploy`` on this decision item (#7546). Pure."""
    answer = (item.get("payload") or {}).get("answer")
    return isinstance(answer, dict) and answer.get("option") == GAP_DEPLOY


def _draft_approved(item: dict[str, Any], draft: object, language: object) -> bool:
    """Whether *draft* is one of the rules the item's card shows, in the same language when both name one (#7546). Pure."""
    from app.services.ctem.reporting.cases_view import rule_draft_digest
    from app.services.decision_artifacts import decision_artifacts

    wanted, spoken = rule_draft_digest(draft), str(language or "").strip().lower()
    if not wanted:
        return False
    for shown in decision_artifacts(item.get("payload"), description=item.get("description")):
        written = str(shown.get("language") or "").strip().lower()
        if rule_draft_digest(shown["code"]) == wanted and (not spoken or not written or spoken == written):
            return True
    return False


def build_ctem_case_tools(*, user_id: str, agent_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The four case tools, acting for *user_id*; every write is recorded with *agent_id* as actor.

    A side finding becomes a signal recorded for *user_id* (#5723), the agent in ``recorded_by_agent_id``:
    the scope gate reads its scores with that person's OpenCTI and OpenCRQ access, never an agent id's.

    They render every case through the acting user's own source read (#11613,
    ``services/ctem/reporting/cases_view.py``): a case with no issue that user sees does
    not exist for the agent, an issue they cannot see is a Restricted row, and
    a new owner must see the case too. Without a user there is no case.
    """
    from app.services.ctem.cases.validation_record import VALIDATION_NOTE_MAX

    scope = _uuid(user_id)

    async def _context(db: AsyncSession) -> tuple[uuid.UUID | None, str]:
        from app.services.ctem.core.verticals import normalize_vertical
        from app.services.organizations import get_primary

        if scope is None:
            return None, ""
        primary = await get_primary(db)
        if primary is None:
            return None, ""
        from app.models.user import User

        user = await db.get(User, scope)
        return primary.id, normalize_vertical(getattr(user, "ctem_vertical", None))

    async def _shown(
        db: AsyncSession,
        case_id: uuid.UUID,
        org_id: uuid.UUID,
        vertical: str,
        *,
        lock: bool = False,
        history: HistoryRead | None = None,
    ) -> Any:
        """(stored case, members, rendering) for the acting user, ``None`` when they see none of it.

        With *history* (#6473) the rendering is the history it asks and nothing else, or the words of a miss.
        *lock* (#2373): a write reads the case row locked until its commit, so a
        concurrent write of the same case waits and then reads what this one wrote.
        """
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of

        found = await store.get_case(db, case_id, organization_id=org_id, for_update=lock)
        if found is None:
            return None
        case, rows, events = found
        if getattr(case, "demo", False):
            # A demo copy (#3475) is read and written by administrators alone, as on the API.
            from app.models.user import User

            actor = await db.get(User, scope) if scope is not None else None
            if actor is None or not getattr(actor, "is_admin", False):
                return None
        # This case's members only (#2092): an older view or the case's own read answers while
        # a drain rebuilds the whole view, never a whole build on the call.
        members = [f"{r.source}:{r.external_id}" for r in rows]
        view = await view_of.viewer_view(db, str(scope), vertical, members=members)
        # The plan, the package and its review from the whole history, the served page cut (#2429).
        from app.services.ctem.reporting import validation_steps

        view = await validation_steps.readable_sources(db, str(scope), case, view)
        rendered = view_of.hydrate(case, rows, events, view, history_page=_HISTORY_PAGE)
        if rendered is None:
            return None
        await validation_steps.with_links(db, str(scope), case, rendered, view)
        from app.services.ctem.reporting import case_history

        if history is not None:
            # The history alone (#6473), on a case this person is served.
            return case, rows, case_history.history_answer(case, events, view, history, budget=_ANSWER_BUDGET)
        rendered.update(case_history.first_page_facts(events, _HISTORY_PAGE))
        from app.services.ctem.assets import case_version_history as version_history

        # The list's asset-count rule on the single read (#1704), on every event of the case.
        version_history.with_asset_count(rendered, events)
        from app.services.ctem.ticketing import ticketing as ctem_ticketing

        # Jira ticket links stored on the API gateway are served on the Jira site (#3924).
        await ctem_ticketing.person_ticket_links(db, [rendered])
        # #6024: the opening PIR match and the decisive PIR named, as the case page reads them.
        await view_of.with_case_pir(db, rendered, case)
        # The detection gaps from the whole history (#2393), never the newest page alone.
        rendered["detection_gaps"] = view_of.detection_gaps_of(events)
        from app.services.ctem.decisions.gate_order import pending_evidence_requests

        # #6286: the open evidence requests by id and full text, whatever the history page.
        rendered["pending_evidence_requests"] = pending_evidence_requests(events)
        # #5659: the collector misses (product defects) and the detection figure counting direct reads.
        rendered["product_defects"] = view_of.product_defects_of(events)
        rendered["detection_coverage"] = view_of.detection_coverage_of(events)
        # The controls accepted as unmet (#4384): a later simulation's gap on them asks nobody.
        rendered["accepted_controls"] = view_of.accepted_controls_of(events)
        from app.services.ctem.assets import case_assets

        # Each attached host's module ids, rows stored before #2448 included: asset_id is the inventory id.
        await case_assets.enrich_source_ids(db, rendered.get("assets"))
        # The hosts the issues name, resolved to their inventory id and module ids in one lookup (#2492).
        await case_assets.resolve_named_rows(
            db,
            getattr(case, "organization_id", None),
            rendered.get("assets"),
            # #5987: a control member resolves by the source device id it carries, never an ambiguous name.
            device_ids=await case_assets.case_device_ids(db, getattr(case, "id", None)),
        )
        # #4829: each inventory row's owner, read at answer time, so an owner notice never names from a note.
        await case_assets.enrich_owners(db, rendered.get("assets"))
        if rendered.get("assets_not_in_inventory"):
            # #4417: a host several inventory assets carry is held, never listed as not in the inventory.
            rendered["assets_not_in_inventory"] = await case_assets.drop_ambiguous_names(
                db, getattr(case, "organization_id", None), rendered["assets_not_in_inventory"]
            )
        return case, rows, rendered

    async def _view_only(db: AsyncSession, rows: list[Any], vertical: str) -> str | None:
        """The refusal of a write on a case the acting person sees only through a CTEM view right (#1748)."""
        from app.services.ctem.core import access as ctem_access
        from app.services.ctem.reporting import cases_view as view_of

        if await view_of.acts_on_case(db, str(scope), rows, vertical):
            return None
        reason = await ctem_access.refusal(db, str(scope), write=True)
        return f"Refused: {reason or ctem_access.VIEW_ONLY_MESSAGE} Nothing was changed."

    async def _reason_alone(
        db: AsyncSession, case: Any, rows: list[Any], reason: str, reason_by: str, vertical: str, agent_id: str
    ) -> str | None:
        """A reason sent with no state (#6126): the accepted reason's edit, or why it was not written.

        Written only on a case in ``accepted_risk``, in the words of the person *reason_by* names, who
        acts on the case (its owner or a writer); the agent is named in the event's evidence. ``None``
        when written, else the plain reason it was not, for ``unchanged_why``.
        """
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of

        if case.state != "accepted_risk":
            return store.REASON_NEEDS_STATE.format(state=case.state)
        person = _uuid(reason_by)
        if person is None:
            return REASON_BY_NEEDED
        if not await view_of.acts_on_case(db, str(person), rows, vertical) or not view_of.owner_sees(
            rows, await view_of.viewer_view(db, str(person), vertical)
        ):
            return "reason_by does not act on this case (its owner or a writer of the case edits the reason)"
        if store.edit_accepted_reason(db, case, reason, person=str(person), relayed_by=agent_id or None):
            await store.follow_accepted_reason(db, case, person=str(person), now=datetime.now(UTC))
        else:
            return "the accepted reason already reads this"
        return None

    async def _list(
        state: str = "",
        priority: str = "",
        owner_user_id: str = "",
        limit: int = 20,
        offset: int = 0,
        asset: str = "",
        signal_type: list[str] | str | None = None,
        owner_group_id: str = "",
        state_since_from: str = "",
        resolution_kind: str = "",
        remediation_kind: str = "",
        sort: str = "",
        compact: bool = False,
        fields: list[str] | str | None = None,
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.ctem.scoping import case_history as ctem_case_history

        if state and state not in _STATES:
            return f"Unknown state {state!r}: one of {', '.join(_STATES)}."
        if priority and priority not in CASE_PRIORITIES:
            return f"Unknown priority {priority!r}: one of {', '.join(CASE_PRIORITIES)}. Nothing was listed."
        # A malformed owner id is refused (#6873): dropping the filter listed every owner's cases.
        person, group = str(owner_user_id or "").strip(), str(owner_group_id or "").strip()
        owner, team = _uuid(person), _uuid(group)
        if person and owner is None:
            return "owner_user_id must be a user id. Nothing was listed."
        if group and team is None:
            return "owner_group_id must be a group id. Nothing was listed."
        # The trigger paths of the REST list's signal_type (#4208): OR inside, none for no signal.
        signal_types, refusal = _signal_type_values(signal_type)
        if refusal:
            return refusal
        # The closing filters, the sort and the short form (#6996).
        options, refusal = case_list_options(
            state_since_from=state_since_from,
            resolution_kind=resolution_kind,
            remediation_kind=remediation_kind,
            sort=sort,
            compact=compact,
            fields=fields,
        )
        if refusal:
            return refusal
        page_size = max(1, min(int(limit or 20), 50))
        start = max(0, int(offset or 0))
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No organization is set up yet: there are no cases."
                cases = await store.list_cases(db, organization_id=org_id, vertical=vertical)
                try:
                    view = await view_of.viewer_view(db, str(scope), vertical, stale_ok=True)
                except view_of.ViewRebuildingError as exc:
                    # Never a whole view build on the call (#2092): say when to retry.
                    return f"Not available yet: {exc} Nothing is wrong with the cases; do not guess them."
                # A case deleted between the case read and the view read is gone, never hidden (#2113).
                cases = await view_of.drop_gone(db, cases, view)
                asset_name, assets, refusal = await _asset_filter(db, org_id, cases, view, str(asset or "").strip())
                if refusal:
                    return refusal
                undated: list[str] = []
                # Every row matching the filters, then the page (#4208): matched is the filtered total.
                matching, counts = view_of.list_for_viewer(
                    cases,
                    view,
                    state=state or None,
                    priority=priority or None,
                    owner_user_id=str(owner) if owner else None,
                    # A team owns a case alone (#5271): the cases of one team.
                    owner_group_id=str(team) if team else None,
                    # The cases on one asset (#2103): a duplicate check reads them all in one call.
                    asset=asset_name,
                    # Its inventory id (#6873), as the REST list's asset_id.
                    assets=assets,
                    signal_type=signal_types or None,
                    resolution_kind=resolution_kind or None,
                    remediation_kind=remediation_kind or None,
                    state_since_from=options.state_since_from,
                    undated=undated,
                    latest_state_first=sort == "state_since",
                    limit=len(cases) + 1,
                    offset=0,
                )
                rows = matching[start : start + page_size]
                from app.services.ctem.assets import case_version_history as version_history

                # #6996: a read whose keys the answer leaves out is not made, so a short answer is a cheap one.
                versions_wanted = options.wants(VERSION_KEYS)
                # Issues that name no asset: the inventory count, else "unknown" with its reason (#1694).
                history: dict[uuid.UUID, list[Any]] = {}
                if versions_wanted or options.wants(ASSET_COUNT_KEYS):
                    history = await ctem_case_history.events_of(db, [uuid.UUID(row["id"]) for row in rows])
                for row in rows:
                    version_history.with_asset_count(row, history.get(uuid.UUID(row["id"]), []))
                    # The case page on the XTM One host (#3063), as get_ctem_case serves it.
                    row["url"] = case_page_url(row["id"])
                from app.services.ctem.assets import version_match, version_missing

                # #6705: the machines the open evidence requests ask the version of, as the case read says them.
                version_missing.with_requests(rows, history)
                # #5903: the inventory's running versions clear "no running version reported", as get_ctem_case reads it.
                # #6247: a row whose inventory read failed or is still running says so (version_inventory_unread).
                versions_unread = await version_match.reconcile_rows_unverified(db, rows) if versions_wanted else []
                from .ctem_signals import case_signal_scope

                # Which signal rule applied, so an empty list is never read as no case (#1359), and the
                # open cases this person is refused (hidden) or the view could not judge now (unjudged,
                # #2113), each a count only with the view's condition, so a page is never the org total.
                scope_block = await case_signal_scope(db, scope, view.signals)
                scope_block.update(view_of.list_visibility(cases, view))
                from app.services.ctem.cases import case_routing as routing

                # A case the catch-up has not asked yet names its place in the backlog (#2345).
                places: dict[str, dict[str, Any]] = {}
                if options.wants(CATCH_UP_KEYS):
                    places = await routing.catch_up_places(db, [row["id"] for row in rows])
                for row in rows:
                    if row["id"] in places:
                        row["catch_up"] = places[row["id"]]
                return _dump(
                    {
                        "vertical": vertical,
                        "counts": {s: counts.get(s, 0) for s in _STATES},
                        # The cases matching every filter before paging (#4208): no paging to count them.
                        "matched": len(matching),
                        # #6996: the cases the date filter could not place in time, so the list is never read as whole.
                        **({"left_out_undated": len(undated)} if options.state_since_from else {}),
                        "cases": [options.row(row) for row in rows],
                        "scope": scope_block,
                        # #6247: the rows whose inventory versions were not read now: say so, never guess them.
                        **({"versions_unread": versions_unread} if versions_unread else {}),
                    }
                )
        except Exception as exc:
            return case_read_failed(
                exc, "CTEM case list failed", "Error: the cases could not be read right now. Say so; do not guess them."
            )

    async def _get(
        case_id: str = "",
        issues_offset: int = 0,
        issues_limit: int = 0,
        issue_fields: str = "",
        history_offset: int = 0,
        history_limit: int = 0,
        history_kind: str = "",
        history_id: str = "",
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.reporting.case_history import history_options

        if not str(case_id or "").strip():
            return CASE_ID_HINT
        limit, fields, bad = issue_page_options(issues_limit, issue_fields)
        if bad:
            return bad
        history, bad = history_options(history_offset, history_limit, history_kind, history_id)
        if bad:
            return bad
        started = time.perf_counter()
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return f"No case {case_id}."
                wanted, why = await resolve_case_id(db, case_id, org_id)
                if wanted is None:
                    return why
                shown = await _shown(db, wanted, org_id, vertical, history=history)
                if shown is None:
                    from app.services.ctem.cases.case_delete import deleted_case_answer

                    # A deleted case says so, from its audit row (#2328): never a bare miss.
                    return await deleted_case_answer(db, wanted) or await missing_case_answer(
                        db, case_id, wanted, org_id
                    )
                if history is not None:
                    return shown[2] if isinstance(shown[2], str) else _dump(shown[2])
                from app.services.ctem.assets import case_versions

                # The versions the case's product runs on the assets (#1252), and
                # what a proposal may claim from them (#1472): blind when unknown.
                running = await case_versions.for_case(db, shown[0])
                if running is not None:
                    from app.services.ctem.assets import case_version_history as version_history
                    from app.services.ctem.scoping import case_history as ctem_case_history

                    # The asset count agrees with the running versions this read serves (#2225).
                    version_history.with_live_asset_count(shown[2], running, at=datetime.now(UTC))

                    # Why the versions moved, per device (#1694): before, after, when, source, reason.
                    events = (await ctem_case_history.events_of(db, [shown[0].id])).get(shown[0].id, [])
                    running = {**running, "history": version_history.history_of(events)}
                # The fields both get_ctem_case handlers add (#2825): version match, catch-up, decisions.
                extra = await case_read_extra(db, shown[0], shown[2], running, user_id=str(scope))
                from app.services.ctem.cases import signals_read as reads

                # #7456: what this read showed, given back with a write.
                extra["signals_read"] = await reads.shown(shown[0].id, shown[1])
                # One page under the answer budget (#2681), whatever the size of each row; head counts from the table.
                rendered = case_answer(shown[2], issues_offset, limit=limit, fields=fields, extra=extra)
                elapsed = time.perf_counter() - started
                if elapsed > _SLOW_READ_SECONDS:
                    logger.info(
                        "CTEM case read of %s took %.1f s (%d issues)", wanted, elapsed, rendered["issues_total"]
                    )
                from app.services.ctem.reporting import validation_steps

                return _dump(validation_steps.without_records(rendered, shown[0], shown[2]))
        except Exception as exc:
            return case_read_failed(exc, "CTEM case read failed", CASE_READ_FAILED)

    async def _create(
        title: str = "", issue_ids: list[str] | None = None, reason: str = "", inherit: bool = True
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import case_publish
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.ctem.scoping import pending_events

        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No organization is set up yet: no case can be created."
                from app.services.ctem.core import access as ctem_access

                view = await view_of.viewer_view(db, str(scope), vertical)
                visible = set(view.open_ids)
                refused = await ctem_access.refusal(db, scope, write=True)
                if refused is not None:
                    # Checked at call time for the person the turn or run acts for (#1748, #2441).
                    return f"Refused: {refused} Nothing was changed."
                from app.services.ctem.cases.case_split_inherit import Inheritance

                pending = pending_events.PendingEvents()
                inherited = Inheritance()
                case = await store.create_manual_case(
                    db,
                    organization_id=org_id,
                    vertical=vertical,
                    title=title,
                    member_ids=[str(i) for i in (issue_ids or [])],
                    visible=visible,
                    actor=agent_id,
                    reason=(reason or "").strip() or None,
                    events=pending,
                    inherit=inherit is not False,
                    report=inherited,
                    # #5690: the new case takes the priority of the issues it holds, as the caller reads them.
                    issues=view.issues,
                )
                await db.commit()
                await case_publish.publish_pending(pending)
                shown = await _shown(db, case.id, org_id, vertical)
                created = shown[2] if shown else {"id": str(case.id), "title": case.title}
                # What the split carried from its source cases, and what they differ on (#3111).
                return _dump({"created": created, "inheritance": inherited.answer()})
        except rules.CaseRuleError as exc:
            return f"Refused: {exc}."
        except Exception as exc:
            logger.warning("CTEM case create failed", exc_info=True)
            return await _write_failed(exc, store.SPLIT_SOURCE, "the case could not be created")

    async def _update(
        case_id: str = "",
        state: str = "",
        owner_user_id: str = "",
        due_at: str = "",
        reason: str = "",
        evidence: str = "",
        note: str = "",
        relevance: dict[str, Any] | None = None,
        owner_group_id: str = "",
        exposure_read: dict[str, Any] | None = None,
        resolution_kind: str = "",
        exploitation: list[dict[str, Any]] | None = None,
        attack_path: dict[str, Any] | None = None,
        gate: dict[str, Any] | None = None,
        treatment_plan: dict[str, Any] | None = None,
        threat_package: dict[str, Any] | None = None,
        applied_change: dict[str, Any] | None = None,
        scenario: dict[str, Any] | None = None,
        evidence_request: dict[str, Any] | None = None,
        risk: dict[str, Any] | None = None,
        request_loop: bool = False,
        expected_state: str = "",
        side_findings: list[dict[str, Any]] | None = None,
        title: str = "",
        decision_item_id: str = "",
        reason_by: str = "",
        cves: list[dict[str, Any]] | None = None,
        priority: str = "",
        check_result: dict[str, Any] | None = None,
        signals_read: str = "",
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import (
            case_check,
            case_facts,
            case_fixes,
            case_publish,
            change_record,
            cve_mappings,
            evidence_waits,
            exposure_paths,
            mapped_cves,
            open_gates,
            product_fix_repair,
            review_gate,
            side_finding_record,
        )
        from app.services.ctem.cases import case_side_findings as side
        from app.services.ctem.cases import case_write_guard as write_guard
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.cases import patch_case_title as case_title
        from app.services.ctem.cases import signals_read as reads
        from app.services.ctem.cases import threat_package as ctem_threat_package
        from app.services.ctem.cases.coverage_cases import SIGNALS_SET_ASIDE
        from app.services.ctem.core import check_results
        from app.services.ctem.core.system_actor import SYSTEM_ACTOR
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.ctem.scoping import case_history as ctem_case_history
        from app.services.ctem.scoping import loop_requests, pending_events, same_upgrade

        if expected_state and expected_state not in _STATES:
            return f"Unknown expected_state {expected_state!r}: one of {', '.join(_STATES)}."
        if request_loop and not reason.strip():
            return (
                "Refused: request_loop needs a reason (what changed, e.g. an approved re-scope). Nothing was changed."
            )
        bad_id = case_id_shape_error(case_id)
        if bad_id:
            return bad_id
        wanted = _uuid(case_id)
        if state and state not in _STATES:
            return f"Unknown state {state!r}: one of {', '.join(_STATES)}."
        # #5640: a title no rule keeps current is set here, with a reason, audited on the history.
        if title and (bad_title := case_title.set_title_error(title)):
            return f"Refused: {bad_title}. Nothing was changed."
        if title and not reason.strip():
            return "Refused: a title needs a reason (why the old one is wrong). Nothing was changed."
        if owner_user_id and _uuid(owner_user_id) is None:
            return "owner_user_id must be a user id."
        if reason_by and _uuid(reason_by) is None:
            return "reason_by must be the user id of the person whose words the reason are."
        if owner_group_id and _uuid(owner_group_id) is None:
            return "owner_group_id must be a group id."
        if owner_user_id and owner_group_id:
            # One owner (#5271, #5399): a team owns the case alone, a person alone.
            return f"Refused: {OWNER_BOTH_MESSAGE}. Nothing was changed."
        try:
            due = _when(due_at)
        except ValueError:
            return "due_at must be an ISO-8601 date and time."
        try:
            # #4994: a side finding is checked against the signal rules before any write.
            findings = side.parse(side_findings)
        except side.SideFindingError as exc:
            return f"Refused: {exc}. Nothing was changed."
        try:
            # #6263: the CVEs a vendor advisory id maps to, CVE ids only, checked before any write.
            mapped = cve_mappings.cve_mappings(cves) if cves not in (None, []) else []
        except rules.CaseRuleError as exc:
            return f"Refused: {exc}. Nothing was changed."
        mapped_written: list[str] = []
        fixes_written = False
        committed = False
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id and scope:
                    # A unique 8+ hex prefix names the case on a write too (#4245).
                    wanted, why = await write_case_id(db, case_id, org_id)
                    if wanted is None:
                        return why
                shown = await _shown(db, wanted, org_id, vertical, lock=True) if org_id and scope and wanted else None
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id if scope else None)
                case, rows, _ = shown
                refused = await _view_only(db, rows, vertical)
                if refused:
                    return refused
                if (
                    isinstance(gate, dict)
                    and str(gate.get("outcome") or "") == "answered"
                    and not state
                    and case.state in CLOSED_STATES
                ):
                    # A closed case waits on nobody (#2494): an answer that arrives after the
                    # close is not applied, so no ticket, launch or move follows it.
                    return (
                        f"Refused: case {case.id} is closed ({case.state}); the answer to gate "
                        f"{str(gate.get('key') or '')!r} is not applied and its decision was cancelled "
                        "at the close. Run nothing it covered; reopen the case first if the work must go on. "
                        "Nothing was changed."
                    )
                title_devices: dict[str, Any] | None = None
                if title:
                    # #6683: a title never counts more devices than its case, and its writer is told what it holds.
                    title_devices, too_many = await _title_devices(db, case, title, shown[2])
                    if too_many:
                        return too_many
                before = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                # #4580: a write decided on a stale read never reverses a person's close.
                target = str(state or "").strip()
                people = await write_guard.people_among(db, before)
                for guard_refusal in (
                    write_guard.stale_state_refusal(expected_state, case.state, before, people),
                    write_guard.person_close_refusal(case.state, target, before, people, case.validations),
                    write_guard.closed_gate_refusal(case.state, target, gate),
                ):
                    if guard_refusal:
                        raise rules.CaseRuleError(guard_refusal)
                if (
                    isinstance(evidence_request, dict)
                    and str(evidence_request.get("status") or "").strip() == "answered"
                ):
                    from app.services.ctem.decisions.gate_order import answered_evidence_request

                    # #6286: an answer names one open request (by id, text or the refusal's prefix) and is
                    # written with that request's full text, so every reader pairing by text clears it;
                    # an answer naming none is refused with the open ids, never written as an orphan.
                    answered_what, unmatched = answered_evidence_request(before, evidence_request)
                    if unmatched:
                        raise rules.CaseRuleError(unmatched)
                    evidence_request = {**evidence_request, "what": answered_what}
                known = {e.id for e in before}
                state_before = case.state
                # #7456: what joined since the read this write is based on, named in the answer.
                joined = await reads.joined_since(db, case.id, signals_read, rows, shown[2])
                person_closes = False
                unchanged: list[str] = []
                not_read_parts: list[str] = []
                exposure_warning: str | None = None
                unchanged_why: dict[str, str] = {}
                fixes_not_stored: list[dict[str, str]] = []
                # #6126: True once a reason sent alone edited the accepted reason (listed in changed).
                reason_edited = False
                if isinstance(gate, dict) and str(gate.get("outcome") or "") in ("waited", "passed_automatically"):
                    from app.services.ctem.decisions.gate_order import (
                        close_at_scoping_refusal,
                        evidence_pending_refusal,
                        pending_evidence_requests,
                    )

                    # #2798: the end-of-loop close is never the scoping close, and a case waiting on an
                    # evidence request goes to no close gate; nothing is written.
                    gate_key = str(gate.get("key") or "").strip()
                    order_refusal = close_at_scoping_refusal(gate_key, case.state, {str(e.kind) for e in before})
                    if not order_refusal:
                        pending = pending_evidence_requests(before)
                        if (
                            isinstance(evidence_request, dict)
                            and str(evidence_request.get("status") or "").strip() == "answered"
                        ):
                            # The request this same call answers (its full text, resolved above, #6286)
                            # no longer holds the close.
                            answered = " ".join(str(evidence_request.get("what") or "").lower().split())
                            pending = [p for p in pending if " ".join((p["what"] or "").lower().split()) != answered]
                        order_refusal = evidence_pending_refusal(gate_key, case.state, pending)
                    if order_refusal:
                        raise rules.CaseRuleError(order_refusal)
                # The review gate is bound to the threat package it was filed for (#4177): the package
                # this call records, else the one the case records now.
                current_package = (
                    threat_package if isinstance(threat_package, dict) else case_facts.threat_package_of(before)
                )
                if isinstance(gate, dict):
                    bound_refusal = ctem_threat_package.review_package_refusal(before, gate, current_package)
                    if bound_refusal:
                        raise rules.CaseRuleError(bound_refusal)
                if isinstance(gate, dict) and str(gate.get("outcome") or "") == "waited":
                    from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS
                    from app.services.ctem.decisions import gate_order as ctem_gate_order

                    if str(gate.get("key") or "").strip() not in CTEM_GATE_KEYS:
                        raise rules.CaseRuleError(
                            f"unknown gate {str(gate.get('key') or '')!r}: one of {', '.join(CTEM_GATE_KEYS)}"
                        )

                    # A gate waits only on its decision (#1954): no open decision item, no waited event,
                    # checked before any write of this call so a refusal changes nothing.
                    refusal = ctem_gate_order.waited_refusal(
                        str(gate.get("key") or "").strip(),
                        str(case.id),
                        await open_gates.open_gate_item_keys(db, str(case.id)),
                    )
                    if refusal:
                        raise rules.CaseRuleError(refusal)
                elif str(state or "").strip() == "waiting_decision" and case.state != "waiting_decision":
                    from app.services.ctem.decisions import gate_order as ctem_gate_order

                    # An agent's move to waiting_decision names a decision the page can show (#2782):
                    # one open needs_human item keyed ctem:<x>:<case id>, checked before any write.
                    refusal = ctem_gate_order.waiting_state_refusal(
                        str(case.id), await open_gates.open_gate_item_keys(db, str(case.id))
                    )
                    if refusal:
                        raise rules.CaseRuleError(refusal)
                from app.services.ctem.decisions import gate_order as ctem_gate_order

                wait_warning: str | None = None
                if note and ctem_gate_order.announces_person_wait(note):
                    # A note that announces a person's decision with no open card (#5873) is written as it is;
                    # the answer says no card is open (#7190). A plain note reads no decision key.
                    wait_warning = ctem_gate_order.announced_wait_warning(
                        note, str(case.id), await open_gates.open_gate_item_keys(db, str(case.id))
                    )
                owner = _uuid(owner_user_id)
                team_id = _uuid(owner_group_id)
                # #5399: the id's kind is read before any visibility check, so a team passed as a
                # person (or the reverse) is named as such instead of "the owner must see".
                kind_error = await owner_kind_error(db, owner, team_id)
                if kind_error:
                    raise rules.CaseRuleError(kind_error)
                if owner and owner != case.owner_user_id:
                    owner_view = await view_of.viewer_view(db, str(owner), vertical)
                    if not view_of.owner_sees(rows, owner_view):
                        raise rules.CaseRuleError(
                            "the owner must be able to see this case's issues in the source products"
                        )
                team = None
                if team_id is not None:
                    # The API's rule (#5246, #5271): a team with an active manager or member, one of
                    # whom sees the case's issues; it owns the case alone, the person cleared.
                    from app.api.v1.ctem_cases import NO_ACTIVE_MEMBER_MESSAGE, check_team_sees
                    from app.services.ctem.cases import case_owner as owner_of

                    team = await owner_of.team_of(db, team_id)
                    if team is None:
                        raise rules.CaseRuleError(NO_ACTIVE_MEMBER_MESSAGE)
                    if team.id != getattr(case, "owner_group_id", None):
                        await check_team_sees(db, rows, team.id, vertical)
                # A reassignment by the agent raises ctem_case.owner_changed after the commit (#4053).
                owner_events = pending_events.PendingEvents()
                side_written: list[dict[str, Any]] = []
                # #6001: accepted_risk is applied only from a person's answered accept, in that person's name
                # and words; checked before any write of this call, so a refusal changes nothing.
                accept_actor, accept_reason, accept_until, accept_owner = agent_id, reason or None, None, None
                accepting = str(state or "").strip() == "accepted_risk"
                acceptance = None
                if accepting:
                    from app.services.ctem.decisions.gate_answer import ANSWERED_ACCEPT_EVIDENCE, answered_acceptance

                    accept_reason, accept_until, acceptance = await answered_acceptance(
                        db, case, decision_item_id, now=datetime.now(UTC)
                    )
                    person = acceptance.by
                    accept_actor = str(person)
                    accept_owner = None if (case.owner_user_id or getattr(case, "owner_group_id", None)) else person
                    evidence = ANSWERED_ACCEPT_EVIDENCE.format(agent=agent_id, person=person, item=acceptance.item)
                # #6279: a close (dismissed, or without its re-test) a person decided in their own words is applied
                # from that answered decision, checked for provenance only; the agent read the words by meaning.
                # #6506, #6601: the close option they chose counts the same for a resolved close: it never stands
                # for the passing re-test of a mitigated case.
                from app.services.ctem.decisions import close_decision

                decided_in_words_by: str | None = None
                applied_decision: str | None = None
                resolving = str(state or "").strip() == "resolved"
                not_relevant = resolving and str(resolution_kind or "").strip() == same_upgrade.NOT_RELEVANT
                owes_retest = str(resolution_kind or "").strip() not in (same_upgrade.NOT_RELEVANT, rules.DISMISSED)
                if (
                    not accepting
                    and str(decision_item_id or "").strip()
                    and str(state or "").strip() in ("resolved", "mitigated_watching")
                ):
                    from app.services.ctem.decisions.gate_answer import ANSWERED_ACCEPT_EVIDENCE, answered_close

                    closer, in_words, decided = await answered_close(
                        db, case, decision_item_id, not_relevant=not_relevant
                    )
                    applied_decision = str(decided.id)
                    person_closes = bool(closer)
                    if closer and (in_words or resolving):
                        # #6601, #6646: an older close never survives a newer answer that declined it.
                        superseded = None
                        if owes_retest:
                            superseded = await close_decision.superseded_refusal(db, case, decided)
                        elif not_relevant:
                            superseded = await close_decision.not_relevant_superseded(db, case, decided, before)
                        if superseded:
                            raise rules.CaseRuleError(superseded)
                        decided_in_words_by = closer
                    if closer and resolving:
                        # The history names the person and the decision, after the agent's own evidence.
                        by = ANSWERED_ACCEPT_EVIDENCE.format(agent=agent_id, person=closer, item=decided.id)
                        evidence = f"{evidence.strip()[:1700]} ({by})" if evidence.strip() else by
                # #6601: a close without its re-test the fleet's own level lets run. The platform computes it for
                # the fleet that owns the case, pins included; the outcome an agent writes is never trusted, and
                # one the conditions do not support is refused here, before anything is written.
                level_by = close_held = ""
                level_gate = (
                    isinstance(gate, dict)
                    and str(gate.get("key") or "").strip() == rules.CLOSE_WITHOUT_RETEST_GATE
                    and str(gate.get("outcome") or "") == "passed_automatically"
                )
                unproven = (
                    resolving
                    and owes_retest
                    and case.state != "resolved"
                    and (
                        bool(getattr(case, "validation_plan", False))
                        or getattr(case, "trigger_path", None) == rules.CONTROL_DECAY_PATH
                    )
                    and not check_results.passing(rules.latest_validation(getattr(case, "validations", None)))
                )
                if level_gate and state and not resolving:
                    raise rules.CaseRuleError(
                        f"{rules.CLOSE_WITHOUT_RETEST_GATE} passed automatically closes a case as resolved only, "
                        f"never {state}"
                    )
                if level_gate or (
                    unproven and not decided_in_words_by and not await store.close_without_retest_answered(db, case)
                ):
                    level = await close_decision.level_close(
                        db,
                        case,
                        history=before,
                        gate_state=lambda: _gate_state(db, case, rules.CLOSE_WITHOUT_RETEST_GATE),
                        order_checked=level_gate,
                    )
                    if level_gate and level.refusal:
                        raise rules.CaseRuleError(
                            f"{rules.CLOSE_WITHOUT_RETEST_GATE} did not pass automatically: {level.refusal}"
                        )
                    if level_gate:
                        gate = {**(gate or {}), "by": level.by}
                    if unproven and not decided_in_words_by:
                        level_by, close_held = level.by, level.refusal
                        if level_by and evidence.strip():
                            evidence = f"{evidence.strip()[:1700]} (closed without a re-test by {level_by})"
                # A close without its re-test that ran under no level here is the one a person answered.
                person_closes = person_closes or accepting or (unproven and not level_by and not close_held)
                own_close = reads.is_close(state_before, target) and not person_closes
                if own_close and joined is not None and (unseen := joined.refusal()):
                    # #7456: an agent's own close never covers a signal it was not shown.
                    raise rules.CaseRuleError(unseen)
                if findings:
                    # #4994: recorded as signals at once, before a close this call asks for reads them.
                    outcomes: list[Any] = []
                    for finding in findings:
                        # #6375: each outcome (recorded, signal, case opened, refusal and its reason) answered.
                        await side_finding_record.record(
                            db,
                            case,
                            finding,
                            actor=agent_id or SYSTEM_ACTOR,
                            now=datetime.now(UTC),
                            recorded_via="tool",
                            agent_id=agent_id,
                            recorded_by=str(scope) if scope else None,
                            pending=outcomes,
                            report=side_written,
                        )
                    side.merge_pending(owner_events, outcomes)
                    await db.flush()
                await store.update_case(
                    db,
                    case,
                    # An applied accept is written as the person who answered (#6001), the agent named in evidence.
                    actor=accept_actor,
                    actor_kind="agent",
                    state=state or None,
                    resolution_kind=resolution_kind or None,
                    owner_user_id=_uuid(owner_user_id) or accept_owner,
                    team=team,
                    set_team=team is not None,
                    due_at=due,
                    # #6126: a reason with no state is handled below (the accepted reason's edit), never here.
                    reason=accept_reason if state else None,
                    evidence=evidence or None,
                    accepted_until=accept_until,
                    note=note or None,
                    relevance=relevance,
                    exposure_read=exposure_read,
                    decided_in_words_by=decided_in_words_by,
                    decision_item_id=applied_decision,
                    closed_by_level=level_by,
                    close_held=close_held,
                    events=owner_events,
                    recorded_for=str(scope) if scope else None,
                    acceptance_answered=accepting,
                    accepted=acceptance,
                    acting_agent=agent_id,
                    # #6375: the close guard's side findings are answered with this call's own.
                    side_report=side_written,
                )
                if accepting and case.state != "accepted_risk":
                    # #7465: what the card covered is in the ledger; the note just written names what it left out.
                    unchanged.append("state")
                    unchanged_why["state"] = (
                        "the risk is accepted in part: a check proved more devices exposed than the card covered. The "
                        "case stays open on them (named in history_written): file the decision again, its card covers "
                        "them too"
                    )
                if title and not await case_title.set_case_title(
                    db, case, title, actor=agent_id, reason=reason, now=datetime.now(UTC)
                ):
                    unchanged.append("title")
                if priority:
                    # #7180: the agent's own judgement of the case, with its reason, whatever its signals gave.
                    if await store.set_priority(db, case, priority, actor=agent_id, reason=reason):
                        owner_events.verticals.add(case.vertical)
                    else:
                        unchanged.append("priority")
                # #6263: the analyst's mapped CVEs (validated by the relevance record above) join `cves`.
                analyst_mapped = (
                    cve_mappings.cve_mappings(relevance["mapped_cves"], "relevance.mapped_cves")
                    if isinstance(relevance, dict) and relevance.get("mapped_cves")
                    else []
                )
                if mapped or analyst_mapped:
                    mapped_written = mapped_cves.record_mapped_cves(
                        db, case, mapped + analyst_mapped, actor=agent_id, history=before, now=datetime.now(UTC)
                    )
                    fixes_offered = case_fixes.fix_count(case.fixed_versions) + len(mapped) + len(analyst_mapped)
                    fixes_written = mapped_cves.record_mapped_fixes(
                        db,
                        case,
                        mapped + analyst_mapped,
                        actor=agent_id,
                        now=datetime.now(UTC),
                        runs=await product_fix_repair.builds_past_bound(db, case.organization_id, fixes_offered),
                    )
                    # #6721: a fix the case did not take is always named, with why, even when its CVE was recorded.
                    fixes_not_stored = mapped_cves.refused_fixes(case, mapped + analyst_mapped)
                    if mapped_written and vertical:
                        # The view's signal members are enriched with them at the next build: drop the views.
                        owner_events.verticals.add(vertical)
                    # #6694: a fix stored for a CVE already recorded is a change: the answer names `fixed_versions`.
                    if mapped and not fixes_written and not {m["cve"] for m in mapped} & set(mapped_written):
                        unchanged.append("cves")
                        unchanged_why["cves"] = "every CVE given is already recorded on the case"
                if reason.strip() and not state and not title and not priority and not request_loop:
                    # #6126: a reason alone is never dropped: it edits an accepted case's reason in the
                    # words of the person reason_by names, or it is listed in unchanged with why.
                    reason_why = await _reason_alone(db, case, rows, reason, reason_by, vertical, agent_id)
                    if reason_why:
                        unchanged.append("reason")
                        unchanged_why["reason"] = reason_why
                    else:
                        reason_edited = True
                if exploitation is not None:
                    exposure_paths.record_exploitation(db, case, exploitation, actor=agent_id)
                if attack_path is not None:
                    if not isinstance(attack_path, dict):
                        raise rules.CaseRuleError("attack_path must be an object with its origin")
                    exposure_paths.record_attack_path(db, case, attack_path, actor=agent_id)
                if level_by and not level_gate:
                    # #6601: the history names the level or the pin that closed the case, whatever the agent wrote.
                    passed = {"key": rules.CLOSE_WITHOUT_RETEST_GATE, "outcome": "passed_automatically", "by": level_by}
                    if not _same_gate(before, passed):
                        ctem_threat_package.record_gate(
                            db, case, key=passed["key"], outcome=passed["outcome"], by=level_by, actor=agent_id
                        )
                if gate is not None and not isinstance(gate, dict):
                    raise rules.CaseRuleError("gate must be an object with key and outcome")
                gate_why = await _gate_unchanged(db, str(case.id), before, gate) if gate is not None else None
                if gate_why:
                    # The same decision again (a retry after a timeout, #2092): recorded once.
                    unchanged.append("gate")
                    unchanged_why["gate"] = gate_why
                elif gate is not None:
                    ctem_threat_package.record_gate(
                        db,
                        case,
                        key=str(gate.get("key") or ""),
                        outcome=str(gate.get("outcome") or ""),
                        by=str(gate.get("by") or ""),
                        option=str(gate.get("option") or ""),
                        actor=agent_id,
                        package=ctem_threat_package.gate_package_ref(before, gate, current_package),
                        history=before,
                        work_item_id=str(gate.get("work_item_id") or "") or None,
                    )
                gated = False
                if applied_change is not None or treatment_plan is not None:
                    from app.services.ctem.decisions.gate_order import waits_on_gate

                    # #5115: a plan or an applied change under an open gate never takes the case out of
                    # waiting_decision; the event is written and the gate's answer sets the next state.
                    gated = await waits_on_gate(db, case)
                if applied_change is not None:
                    change_record.record_applied_change(db, case, applied_change, actor=agent_id, gated=gated)
                if evidence_request is not None:
                    from app.services.ctem.assets.case_assets import evidence_host_parts
                    from app.services.ctem.cases.evidence_requests import NO_READER
                    from app.services.ctem.decisions.gate_order import unconfirmed_warning

                    # The request parks the case on the person asked, its last answer resumes scoping.
                    evidence_waits.record_evidence_request(db, case, evidence_request, actor=agent_id, history=before)
                    # #6430: the assets parts not read as hosts are answered, never dropped silently.
                    not_read_parts = evidence_host_parts(evidence_request.get("assets"))[1]
                    if evidence_request.get("reader") == NO_READER and evidence_request.get("status") != "answered":
                        exposure_warning = unconfirmed_warning(before)
                    if (
                        str(evidence_request.get("status") or "").strip() == "answered"
                        and case.state == "waiting_decision"
                    ):
                        from app.services.ctem.decisions.gate_answer import hand_back_after_evidence

                        # #5892: a case parked by a gate already answered goes back once nothing a person owes is left.
                        history = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                        await hand_back_after_evidence(db, case, history, now=datetime.now(UTC))
                if treatment_plan is not None:
                    history = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                    change_record.record_treatment_plan(
                        db, case, treatment_plan, view_of.treatment_plan_of(history), actor=agent_id, gated=gated
                    )
                if risk is not None:
                    change_record.record_risk(db, case, risk, actor=agent_id)
                if check_result is not None:
                    await case_check.record_result(
                        db, case, check_result, actor=agent_id, history=before, now=datetime.now(UTC)
                    )
                if request_loop:
                    # #4353: the supported way to run the loop again on one open case.
                    if case.state in CLOSED_STATES:
                        raise rules.CaseRuleError(
                            f"case {case.id} is closed ({case.state}): reopen it with a state and a reason instead"
                        )
                    if not loop_requests.request_loop(
                        db,
                        owner_events,
                        case,
                        actor=agent_id,
                        reason=reason,
                        history=before,
                        now=datetime.now(UTC),
                        window=case_check.hand_over_window(before, agent_id),
                    ):
                        unchanged.append("request_loop")
                if threat_package is not None:
                    from app.services.ctem.validation import threat_package_live as package_live

                    # A Grouping page is recorded only once the Grouping is in OpenCTI's live
                    # graph, read with the acting user's own access (#1547), and only once the
                    # case's analyst review approved the package (#1573).
                    history = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                    threat_package = await package_live.verify_package(
                        db,
                        str(scope),
                        threat_package,
                        review_gate.review_outcome(history),
                        approved=view_of.approved_package(history),
                        previous=case_facts.threat_package_of(history),
                    )
                    ctem_threat_package.record_threat_package(
                        db, case, threat_package, case_facts.threat_package_of(history), actor=agent_id
                    )
                if scenario is not None:
                    from app.services.ctem.validation import validation_scenario as case_scenario

                    history = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                    case_scenario.record_scenario(
                        db, case, scenario, case_scenario.scenario_of(history), actor=agent_id
                    )
                # #6088: the times later than this write are named to the agent in the answer, never refused
                # and never written to the case history: only the agent knows a plan from an observation (#6496).
                written_at = datetime.now(UTC)
                late_times = times_after("\n".join(t for t in (evidence, note, reason) if t), written_at)
                late_note = write_note(late_times, written_at)
                await db.commit()
                committed = True
                await case_publish.publish_pending(owner_events)
                held_answers: list[dict[str, Any]] = []
                if relevance is not None:
                    from app.services.ctem.decisions.held_close import apply_held_answers

                    # #6580: a close held for joined signals applies once this score says nothing changed.
                    held_answers = await apply_held_answers(case.id)
                if applied_change is not None:
                    # #6043: a gap card filed just before this change was recorded is settled, never deployed twice.
                    from app.services.work_item_case_decision_fold import settle_gaps_after_applied_change

                    await settle_gaps_after_applied_change(case.id)
                # A compact answer (#2092): what this call wrote, never the whole case re-read
                # (300k characters and a view build on a 700-issue case); get_ctem_case reads it.
                written: list[dict[str, Any]] = []
                others: list[dict[str, Any]] = []
                set_aside: int | None = None
                try:
                    after = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                    new = [e for e in after if e.id not in known]
                    written = [_written(e) for e in new]
                    # #7548: the waiting signals of the cause this close set aside, none of them on the case.
                    set_aside = next((int(e.to_value or 0) for e in new if e.kind == SIGNALS_SET_ASIDE), None)
                    applied = next((str(e.id) for e in new if e.kind == "applied_change"), None)
                    if applied:
                        others = view_of.same_technique_changes(view_of.applied_detection_changes_of(after), applied)
                except Exception:
                    logger.info("CTEM case update: written events unreadable for %s", wanted, exc_info=True)
                if isinstance(applied_change, dict) and str(applied_change.get("kind") or "").strip() == (
                    "detection_rule"
                ):
                    # #6051: a re-filed folded rule this applied change covers closes now, as after a gap answer.
                    from app.services.work_item_case_decision_fold import settle_refiled_after_answer

                    await settle_refiled_after_answer(case.id)
                from app.services.ctem.cases.case_due import due_of

                warned = [w for w in (exposure_warning, wait_warning) if w]
                return _dump(
                    {
                        "updated": {
                            "id": str(case.id),
                            "title": case.title,
                            "state": case.state,
                            "owner_user_id": str(case.owner_user_id) if case.owner_user_id else None,
                            # A team owns a case alone (#5271): its group id, the person then null.
                            "owner_group_id": str(gid) if (gid := getattr(case, "owner_group_id", None)) else None,
                            "due_at": due_of(case),
                            **({"priority": case.severity} if priority else {}),
                            "changed": sorted(
                                name
                                for name, value in (
                                    ("state", state),
                                    ("owner_user_id", owner_user_id),
                                    ("owner_group_id", owner_group_id),
                                    ("due_at", due_at),
                                    ("note", note),
                                    ("relevance", relevance),
                                    ("exposure_read", exposure_read),
                                    ("exploitation", exploitation),
                                    ("attack_path", attack_path),
                                    ("gate", gate),
                                    ("treatment_plan", treatment_plan),
                                    ("threat_package", threat_package),
                                    ("applied_change", applied_change),
                                    ("scenario", scenario),
                                    ("evidence_request", evidence_request),
                                    ("risk", risk),
                                    ("request_loop", request_loop or None),
                                    ("side_findings", side_findings or None),
                                    ("check_result", check_result),
                                    ("title", title),
                                    ("priority", priority),
                                    ("cves", mapped or None),
                                    # #6126: a reason sent alone, as the accepted reason's edit; one not
                                    # written is in unchanged. A reason sent with a state, a title or a
                                    # loop request is part of that change and is not listed apart (#4353).
                                    ("reason", reason.strip() if reason_edited else ""),
                                )
                                if value not in (None, "") and name not in unchanged
                            ),
                            "unchanged": unchanged,
                            **({"unchanged_why": unchanged_why} if unchanged_why else {}),
                            **({"fixes_not_stored": fixes_not_stored} if fixes_not_stored else {}),
                            **({"case_devices": title_devices} if title_devices else {}),
                            # #7456: how many signals the case holds, what joined since the read, how wide a close is.
                            "signal_count": shown[2].get("signal_count"),
                            **(joined.answer() if joined else {}),
                            **(
                                {"closed_with": reads.closed_with(rows, shown[2])}
                                if reads.is_close(state_before, case.state)
                                else {}
                            ),
                            **({"signals_set_aside": set_aside} if set_aside else {}),
                            "history_written": written,
                            # #6430: the request's asset parts not read as hosts, never dropped silently.
                            **({"evidence_assets_not_read": not_read_parts} if not_read_parts else {}),
                            **({"warning": "; ".join(warned)} if warned else {}),
                            # applied: the answer is on its way to the owner's run, no card to cancel or file.
                            **({"held_answers": held_answers} if held_answers else {}),
                            **({"side_findings": side_written} if side_written else {}),
                            **({"cves_recorded": mapped_written} if mapped_written else {}),
                            **({"fixed_versions": case.fixed_versions} if fixes_written else {}),
                            # #6694: the title is kept as set; the answer says when it names another version.
                            **({"title_note": note_} if (note_ := case_title.title_version_note(case)) else {}),
                            **({"time_after_write": late_times, "time_note": late_note} if late_times else {}),
                            # #6381: facts, never a verdict: the agent compares the rules, asks or leaves them.
                            **({"other_changes_same_technique": others} if others else {}),
                        }
                    }
                )
        except rules.CaseRuleError as exc:
            return f"Refused: {exc}. Nothing was changed."
        except Exception as exc:
            logger.warning("CTEM case update failed", exc_info=True)
            if committed:
                # The write is in (#2092): never report a failure for a committed change.
                return _dump({"updated": {"id": str(wanted), "committed": True}})
            return await _write_failed(exc, wanted, "the case could not be changed")

    async def _validation(
        case_id: str,
        provider: str = "",
        ref: str = "",
        result: str = "",
        kind: str = "retest",
        mitigation_only: bool = False,
        note: str = "",
        run_order: list[str] | None = None,
        conclusive: bool | None = None,
        not_tested: list[str] | None = None,
        evidence_type: str = "",
        running_versions: list[Any] | None = None,
        scope: dict[str, Any] | None = None,
        control: dict[str, Any] | None = None,
        source_mode: str = "",
        observed_at: str = "",
        weakness: bool | None = None,
        signals_read: str = "",
        source: dict[str, Any] | None = None,
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import case_publish, check_source, validation_record
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.cases import signals_read as reads
        from app.services.ctem.cases.pass_coverage import LEFT_OPEN, reopened_line
        from app.services.ctem.cases.pass_coverage import answer as pass_answer
        from app.services.ctem.core.check_results import BEFORE_REOPENING, PASSING_RESULTS
        from app.services.ctem.scoping import exposure_rescan as rescan
        from app.services.ctem.scoping import pending_events
        from app.services.ctem.signals.signals import canonical_provider
        from app.services.ctem.validation import reachability_control as reach

        # #5629: a vendor or product form of an integration (``microsoft_defender_tvm``, ``mde``) is stored
        # under the integration's key, so the case page draws its name and logo; any other name as written.
        written = (provider or "").strip()
        canonical = canonical_provider(written)
        provider = canonical if canonical != written.lower() else written
        # #4623: control.ports names the ports the check read, number/protocol (161/udp).
        checked_ports = control.get("ports") if isinstance(control, dict) else None
        if isinstance(control, dict):
            control = {k: v for k, v in control.items() if k != "ports"}
        try:
            # #4772: a pending check keeps its control's target with no answer yet; the final write's
            # target and source come from that pending entry, read under the case lock below.
            checked = reach.parse_control(control, result=result) if result == reach.PENDING_RESULT else None
        except reach.ControlError as exc:
            return f"Refused: {exc}. Nothing was changed."
        own_note = (note or "").strip()
        if len(own_note) > VALIDATION_NOTE_MAX:
            # #5496: an over-long note is refused, never cut, so the caller rewrites it whole.
            return (
                f"Refused: note is {len(own_note)} characters, at most {VALIDATION_NOTE_MAX}: "
                "shorten it (verdict first). Nothing was changed."
            )
        untested = [str(i).strip() for i in (not_tested or []) if str(i).strip()]
        bad_id = case_id_shape_error(case_id)
        if bad_id:
            return bad_id
        wanted = _uuid(case_id)
        pending = pending_events.PendingEvents()
        committed = False
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                # The ``scope`` argument (#3023) shadows the acting user here: _context already
                # answers no organization when there is no acting user.
                if org_id is None:
                    return f"No case {case_id}."
                # A unique 8+ hex prefix names the case on a write too (#4245).
                wanted, why = await write_case_id(db, case_id, org_id)
                if wanted is None:
                    return why
                shown = await _shown(db, wanted, org_id, vertical, lock=True)
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                if result != reach.PENDING_RESULT:
                    known = reach.pending_control(shown[0].validations, provider, ref)
                    if known is not None and not control and result in PASSING_RESULTS:
                        # #4772: a pass proven by the pending entry's control needs that control's answer.
                        return (
                            f"Refused: the pending entry of this reference carries reachability control "
                            f"{known['target']}: pass control {{answered}} (true or false). Nothing was changed."
                        )
                    try:
                        checked = reach.parse_control(control, result=result, known=known)
                    except reach.ControlError as exc:
                        return f"Refused: {exc}. Nothing was changed."
                if checked is not None:
                    # #4305: the control names why the scan is or is not conclusive, on the case page.
                    note = reach.control_note(checked, note)
                    if checked["answered"] is True and result in PASSING_RESULTS and conclusive is None:
                        conclusive = True
                partial = None
                coverage: list[tuple[str, list[str]]] | None = None
                listed = list(untested)
                dropped = 0
                # The case history before the write, read once (#4817): the scenario's untested part and
                # the events this call writes are both taken from it, so the post-commit read stays the
                # only other history read and its failure never fails the answer (#2473).
                history_before: list[Any] | None = None
                from app.services.ctem.validation import validation_scenario as scenario_mod

                if scenario_mod.runs_scenario(provider):
                    from app.services.ctem.scoping import case_history as ctem_case_history

                    # #4817: a run of a scenario playable in part names what it did not test and never
                    # reads as a validation of the whole threat.
                    history_before = (await ctem_case_history.events_of(db, [shown[0].id])).get(shown[0].id, [])
                    # #5432: the techniques of the launch this validation refers to (its simulation id).
                    # #5720: what that launch executed, read now from its inject statuses: an inject that
                    # ended in ERROR or TIMEOUT, or never started, is not played.
                    from app.services.ctem.validation import validation_window as window_mod

                    launch = scenario_mod.launch_of(history_before, ref)
                    executions, unread = await window_mod.executions_at_record(
                        db, user_id, (launch or {}).get("simulation_id")
                    )
                    partial = scenario_mod.partial_validation(
                        history_before, ref, executions=executions, executions_unread=unread
                    )
                    coverage = scenario_mod.coverage_parts(
                        history_before, ref, listed, executions=executions, executions_unread=unread
                    )
                    # #5574: an inject id the caller lists stands for its techniques; an unknown id is dropped.
                    dropped = scenario_mod.unmapped_count(history_before, ref, untested)
                    untested = scenario_mod.untested_of(history_before, ref, untested)
                rows = (partial or {}).get("not_executed") or []
                # #5154: the caller's note stays whole and first; the generated parts go after it, their ids
                # in their own fields on the entry, never in front of the verdict.
                generated: list[tuple[str, list[str]]] = []
                if coverage is not None:
                    # #6590: a launched step that failed is "not executed" with its status, whoever listed it;
                    # "no template" is said only of an id that has no step, and nothing when that is unknown.
                    generated.extend(coverage)
                elif untested:
                    # #1458: an id with no template was not tested; no negative is ever recorded for it.
                    generated.append(("not tested (no template)", untested))
                if dropped:
                    # #5574: a listed id that maps to no inject of the launch is dropped, never stored raw.
                    generated.append((f"not tested: {dropped} listed id(s) matched no inject of the launch", []))
                if listed and result in PASSING_RESULTS:
                    # The caller qualified the result, whatever each id matched: it stays non-conclusive.
                    conclusive = False
                if partial is not None and partial["played"] is not None and not partial["ids"] and rows:
                    # #6590: every technique played, and the failed steps are named by their own part above.
                    if partial["total"]:
                        summary = f"partial scenario: {partial['played']} of {partial['total']} techniques played"
                        generated.append((summary, []))
                elif partial is not None:
                    played = (
                        f"partial scenario: {partial['played']} of {partial['total']} techniques played; not tested"
                        if partial["played"] is not None
                        # #5529: the played set is unknown: never the scenario's playability as a played count.
                        else f"partial scenario: played set unknown of {partial['total']} techniques; not playable"
                    )
                    generated.append((played, partial["ids"]))
                if partial is not None and partial["conclusive"] is False and result in PASSING_RESULTS:
                    conclusive = False
                if checked is not None and checked["answered"] is False:
                    # #4305: a scanner egress fault is not a case result: the case is untouched.
                    alerted = await reach.alert_scanner_egress(db, provider=provider, control=checked)
                    await db.commit()
                    return _dump(
                        {"not_recorded": reach.EGRESS_FAULT_ANSWER, "alert": "sent" if alerted else "already sent"}
                    )
                from app.services.ctem.scoping import case_history as ctem_case_history

                case = shown[0]
                named_ports = rescan.parse_ports(checked_ports if isinstance(checked_ports, list) else [checked_ports])
                mismatch = ""
                if result in PASSING_RESULTS and case.remediation_kind == rescan.CLOSE_EXPOSURE:
                    # #4623: a check that never read the exposed port's protocol proves nothing about it.
                    mismatch = rescan.protocol_mismatch(
                        await rescan.case_ports(db, case),
                        named_ports or None,
                    )
                    if mismatch:
                        conclusive = False
                        generated.insert(0, (mismatch, []))
                composed = validation_record.compose_validation_note(note, generated)
                state_before = case.state
                if history_before is None:
                    history_before = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                known_ids: set[Any] = {e.id for e in history_before}
                joined = await reads.joined_since(db, case.id, signals_read, shown[1], shown[2])
                await validation_record.record_validation(
                    db,
                    shown[0],
                    provider=provider,
                    kind=kind,
                    ref=ref,
                    result=result,
                    mitigation_only=bool(mitigation_only),
                    note=composed["note"] or None,
                    not_tested=untested or None,
                    protocol_mismatch=mismatch or None,
                    # #6700: the one port a failed check read is the one it read open; of several, not said which.
                    open_ports=sorted(named_ports) if result == "failed" and len(named_ports) == 1 else None,
                    partial_scenario=(
                        {
                            "played": partial["played"],
                            "total": partial["total"],
                            "not_tested": partial["ids"],
                            "summary": partial["note"],
                            # #5720: the launched steps that did not execute, with their status.
                            **({"not_executed": rows} if rows else {}),
                        }
                        if partial is not None
                        else None
                    ),
                    # #5720: a step that did not execute leaves the played run order.
                    run_order=scenario_mod.played_run_order(run_order, partial),
                    conclusive=conclusive if isinstance(conclusive, bool) else None,
                    evidence_type=(evidence_type or "").strip() or None,
                    running_versions=running_versions if isinstance(running_versions, list) else None,
                    **_validation_scope(scope),
                    source_mode=(source_mode or "").strip() or None,
                    observed_at=(observed_at or "").strip() or None,
                    weakness=weakness if isinstance(weakness, bool) else None,
                    control=checked,
                    source=source,
                    actor=agent_id,
                    actor_kind="agent",
                    events=pending,
                )
                closes = reads.is_close(state_before, case.state)
                if joined is not None and closes and (unseen := joined.refusal()):
                    # #7456: this result would close signals the agent was not shown; nothing is committed.
                    raise rules.CaseRuleError(unseen)
                await db.commit()
                committed = True
                await case_publish.publish_pending(pending)
                # A compact answer (#2473): what this call wrote, never the whole case re-read.
                recorded = _recorded_validation(case, provider, ref)
                answer: dict[str, Any] = {
                    "updated": await _compact_write(
                        db, case, state_before=state_before, known=known_ids, validation=recorded
                    )
                }
                answer.update(joined.answer() if joined else {})
                if closes:
                    answer["closed_with"] = reads.closed_with(shown[1], shown[2])
                newest = recorded or {}
                if check_source.of_check(newest) is None and check_source.untyped_openaev_id(newest) is None:
                    # #7475: recorded all the same; the case page has no page to open for it.
                    answer["source_missing"] = check_source.MISSING
                if left := newest.get(LEFT_OPEN):
                    # #7279: the devices still exposed that this pass does not name.
                    answer[LEFT_OPEN] = pass_answer(left)
                if marked := newest.get(BEFORE_REOPENING):
                    # #7343: the evidence is older than the reopening of the case.
                    answer[BEFORE_REOPENING] = reopened_line(marked)
                if untested:
                    answer["not_tested"] = untested
                if dropped:
                    answer["not_tested_dropped"] = dropped
                if partial is not None:
                    answer["partial_scenario"] = {"not_tested": partial["ids"], "note": partial["note"]}
                    if rows:
                        answer["partial_scenario"]["not_executed"] = rows
                if mismatch:
                    answer["protocol_mismatch"] = mismatch
                if composed["truncated"]:
                    # #5154: the caller's text was cut at the note cap: say how much was kept.
                    answer["note_truncated"] = True
                    answer["note_kept_characters"] = composed["kept"]
                    answer["note_total_characters"] = composed["total"]
                if newest.get("not_conclusive_reason"):
                    # A stale or undated passive read (#4303, #5508): why it proves nothing.
                    answer["not_conclusive"] = newest["not_conclusive_reason"]
                if newest.get("source_mode_corrected"):
                    # #5508: an inventory or telemetry read labelled active is recorded passive.
                    answer["source_mode_corrected"] = newest["source_mode_corrected"]
                if newest.get("observed_at_derived"):
                    # #5508: no observed_at given, the reference's own timestamp is the observation date.
                    answer["observed_at_derived"] = (
                        f"observed_at {newest.get('observed_at')} read from the reference; pass observed_at "
                        "when the source states it"
                    )
                from app.services.ctem.validation.execution_failure_link import open_failure_ids

                try:
                    faults = await open_failure_ids(db, case.id)
                except Exception:
                    # The validation is recorded: an unreadable fault list never fails its answer.
                    logger.warning("CTEM case validation: open execution faults unreadable", exc_info=True)
                    faults = []
                if faults:
                    # #4682: an open injector fault holds the case's next re-run, whatever recorded this one.
                    answer["blocked_by_execution_faults"] = {
                        "work_item_ids": faults,
                        "why": "the case's next re-run gate is parked behind these faults until each is "
                        "answered fixed or accepted",
                    }
                kept_versions = newest.get("running_versions") or []
                if kept_versions:
                    answer["running_versions_recorded"] = kept_versions
                elif hint := note_not_parsed_hint(case.remediation_kind, note):
                    answer["note_not_parsed"] = hint
                if result in PASSING_RESULTS and newest.get("conclusive") is False:
                    covered_part = (partial is not None and partial["conclusive"] is False) or bool(listed)
                    answer["inconclusive"] = _inconclusive_why(
                        case.remediation_kind,
                        newest.get("evidence_type"),
                        protocol_mismatch=bool(mismatch),
                        partial_run=covered_part,
                        partial_note=str((partial or {}).get("note") or ""),
                    )
                return _dump(answer)
        except rules.CaseRuleError as exc:
            return f"Refused: {exc}. Nothing was changed."
        except Exception as exc:
            logger.warning("CTEM case validation failed", exc_info=True)
            if committed:
                # The write is in (#2473): never report a failure for a committed validation.
                return _dump({"updated": {"id": str(wanted), "committed": True}})
            return await _write_failed(exc, wanted, "the validation could not be recorded")

    async def _ticket(case_id: str, integration: str = "", key: str = "", url: str = "", status: str = "open") -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.cases import ticket_record

        bad_id = case_id_shape_error(case_id)
        if bad_id:
            return bad_id
        wanted = _uuid(case_id)
        committed = False
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return f"No case {case_id}."
                # A unique 8+ hex prefix names the case on a write too (#4245).
                wanted, why = await write_case_id(db, case_id, org_id)
                if wanted is None:
                    return why
                shown = await _shown(db, wanted, org_id, vertical, lock=True)
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                from app.services.ctem.scoping import case_history as ctem_case_history

                case = shown[0]
                state_before = case.state
                known = {e.id for e in (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])}
                from app.services.ctem.ticketing import ticketing as ctem_ticketing

                # The declared ticketing integration is stored by its id, so the sync adopts the ticket (#3112).
                integration = await ctem_ticketing.declared_integration_key(db, case, integration)
                from app.services.ctem.decisions.gate_order import waits_on_gate

                # #4974: a ticket written under an open gate leaves the case in waiting_decision.
                ticket_record.record_ticket(
                    db,
                    case,
                    integration=integration,
                    key=key,
                    url=url or None,
                    status=status,
                    actor=agent_id,
                    gated=await waits_on_gate(db, case),
                )
                await db.commit()
                committed = True
                # A compact answer (#2473): the ticket recorded, never the whole case re-read.
                recorded = _recorded_ticket(case, integration, key)
                return _dump(
                    {"updated": await _compact_write(db, case, state_before=state_before, known=known, ticket=recorded)}
                )
        except rules.CaseRuleError as exc:
            return f"Refused: {exc}. Nothing was changed."
        except Exception as exc:
            logger.warning("CTEM case ticket failed", exc_info=True)
            if committed:
                # The write is in (#2473): never report a failure for a committed ticket reference.
                return _dump({"updated": {"id": str(wanted), "committed": True}})
            return await _write_failed(exc, wanted, "the ticket reference could not be recorded")

    async def _remediation(
        case_id: str = "",
        options: list[dict[str, Any]] | None = None,
        recommendation: str = "",
        answered_by: str = "",
        answered_option: str = "",
        currency: str = "",
        summary: str = "",
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import cancel_holds, decision_notes, risk_facts
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.cases import threat_package as ctem_threat_package
        from app.services.ctem.decisions import remediation_decision as decision_rules
        from app.services.ctem.risks import case_events
        from app.services.ctem.scoping import case_history as ctem_case_history

        bad_id = case_id_shape_error(case_id)
        if bad_id:
            return bad_id
        wanted = _uuid(case_id)
        try:
            # The case facts lead the card a person decides on (#4793): required, before anything is read.
            facts = decision_rules.case_summary(summary)
            parsed = decision_rules.parse_options(options)
            decision_rules.recommended(parsed, recommendation)
            decision_rules.figure_currency(currency, "")
            if not answered_option:
                parsed = decision_rules.with_accept_dates(parsed, now=datetime.now(UTC))
        except decision_rules.DecisionInputError as exc:
            return f"Refused: {exc}. Nothing was changed."
        # Set once the case is read and visible: a failure after it leaves a note on the case (#2930).
        seen_case: uuid.UUID | None = None
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id and scope:
                    # A unique 8+ hex prefix names the case on a write too (#4245).
                    wanted, why = await write_case_id(db, case_id, org_id)
                    if wanted is None:
                        return why
                shown = await _shown(db, wanted, org_id, vertical, lock=True) if org_id and scope and wanted else None
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id if scope else None)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                case = shown[0]
                seen_case = case.id
                # An option citing a version the case does not carry needs its source (partner 0ae1fa2e),
                # on a case whose fix is a version only (#2898).
                # A product fixed on several release lines holds a list (#3954): each line's fix counts.
                fixed = [
                    case.fixed_version or "",
                    *(v for value in (case.fixed_versions or {}).values() for v in fixes_of_product(value)),
                ]
                unbacked = (
                    decision_rules.unverified_versions(options, fixed)
                    if decision_rules.checks_versions(case.remediation_kind)
                    else []
                )
                if unbacked and not answered_option:
                    return (
                        f"Refused: the options cite version(s) {', '.join(unbacked)} that this case does not "
                        f"carry (fixed version: {case.fixed_version or 'unknown'}). Read the fixed version from "
                        "the advisory or release notes and give it as version_source on that option, or "
                        "word the option without a version. Nothing was changed."
                    )
                figures = await _opencrq_readable(db)
                if answered_option:
                    chosen = decision_rules.recommended(parsed, answered_option)
                    ctem_threat_package.record_gate(
                        db,
                        case,
                        key=decision_notes.GATE_KEY,
                        outcome="answered",
                        by=(answered_by or "a person")[:300],
                        option=chosen.key,
                        actor=agent_id,
                    )
                    answered = decision_rules.Decision(
                        False, f"answered by {answered_by or 'a person'}", chosen=chosen.key, figures_shown=figures
                    )
                    db.add(
                        case_events.case_event(
                            case.id,
                            agent_id,
                            "note",
                            datetime.now(UTC),
                            reason=decision_rules.outcome_note(answered, parsed),
                        )
                    )
                    await db.commit()
                    return _dump({"decided": True, "option": chosen.key, "by": answered_by or "a person"})
                waits, by, level = await _gate_state(db, case)
                history: list[Any] | None = None
                if figures:
                    from app.services.ctem.reporting.cases_view import risk_of

                    # #5564: never a gate on pricing. A risk record already on the case prices the
                    # recommended option; none at all means the Risk step was skipped, and the card says so.
                    history = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                    pricing = decision_rules.price_from_case_risk(parsed, recommendation, currency, risk_of(history))
                    parsed, currency = pricing.options, pricing.currency
                # The figures keep the currency they were read in; the threshold compares only
                # through the profile's reference rate, never a relabel (#3068).
                money = await _figure_currency(db, org_id, currency)
                decision = decision_rules.decide(
                    parsed,
                    recommendation,
                    gate_waits=waits,
                    gate_by=by,
                    approval_threshold=await _approval_threshold(db, org_id),
                    figures_visible=figures,
                    level=level,
                    threshold_rate=money.rate,
                )
                item_id = ""
                notes: list[str] = []
                if decision.waits:
                    if history is None:
                        history = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                    # A person's cancel or answer holds (#4312), never a card its agent withdrew unanswered
                    # (#7462): the decision is not filed again until
                    # the case's facts change (a new validation result, signal or member, a case merged in, a
                    # reopen). A fold that brings members is a fact change (#5636): the re-file it asks passes;
                    # so is the outcome of a preparatory or approved step: a change applied, or a risk recorded
                    # at a new scenario or stage (#6037).
                    held = await risk_facts.held_decision(
                        db,
                        case,
                        f"ctem:remediation:{case.id}",
                        history,
                    )
                    if held is not None:
                        return cancel_holds.refusal(case.id, *held)
                    item_id, parsed, notes, already = await _park(
                        case,
                        parsed,
                        recommendation,
                        decision,
                        money.code,
                        await _gate_recipient(db, case),
                        money.line,
                        facts,
                    )
                    if already is not None:
                        # The open card is not rewritten (#7462): the answer and the case history say what it shows.
                        from app.services.ctem.cases import gate_answers

                        if (
                            already.get("needs_human")
                            and already.get("ask")
                            and gate_answers.unpaired_waited(history, decision_notes.GATE_KEY) is None
                        ):
                            # Reopened by hand, its wait was not on the case yet.
                            ctem_threat_package.record_gate(
                                db,
                                case,
                                key=decision_notes.GATE_KEY,
                                outcome="waited",
                                by=decision.case_reason[:300],
                                actor=agent_id,
                                history=history,
                            )
                            db.add(
                                case_events.case_event(
                                    case.id,
                                    agent_id,
                                    "note",
                                    datetime.now(UTC),
                                    reason=decision_rules.open_card_note(already["ask"]),
                                )
                            )
                            await db.commit()
                        return _dump(decision_rules.already_open(already))
                ctem_threat_package.record_gate(
                    db,
                    case,
                    key=decision_notes.GATE_KEY,
                    outcome="waited" if decision.waits else "passed_automatically",
                    by=decision.case_reason[:300],
                    option=decision.chosen,
                    actor=agent_id,
                    history=history,
                )
                db.add(
                    case_events.case_event(
                        case.id,
                        agent_id,
                        "note",
                        datetime.now(UTC),
                        reason=decision_rules.outcome_note(decision, parsed),
                    )
                )
                await db.commit()
                return _dump(
                    {
                        "decided": not decision.waits,
                        "option": decision.chosen or None,
                        "reason": decision.reason,
                        "decision_item_id": item_id or None,
                        "figures_shown": decision.figures_shown,
                        **({"notes": notes} if notes else {}),
                    }
                )
        except (rules.CaseRuleError, decision_rules.DecisionInputError) as exc:
            return f"Refused: {exc}. Nothing was changed."
        except Exception as exc:
            logger.warning("CTEM remediation decision failed", exc_info=True)
            answer = await _write_failed(exc, wanted, "the remediation decision could not be recorded")
            if seen_case is None or not answer.startswith("Error:"):
                return answer  # no case read, or busy and retryable: nothing to trace
            noted = await _note_failed_remediation(seen_case, exc)
            owed = "a note on the case says the decision is still owed" if noted else "nothing was changed"
            return (
                f"{answer.removesuffix(' Say so; nothing was changed.')} Say so; {owed}. A decision filed by hand "
                f"instead is keyed ctem:remediation:{seen_case}, so the case page shows it."
            )

    async def _note_failed_remediation(case_uuid: uuid.UUID, exc: BaseException) -> bool:
        """Write on the case that its remediation decision could not be recorded (#2930), in its own session.

        The decision's transaction is rolled back, so without it the case reads as
        waiting on nothing. Best effort: ``False`` when the note itself fails.
        """
        from sqlalchemy.exc import SQLAlchemyError

        from app.core.database import async_session
        from app.services.ctem.cases import decision_notes
        from app.services.ctem.risks import case_events

        # A refusal a person can read is quoted; any other failure is named by its class only.
        why = str(exc).strip() if type(exc) is ValueError else ""
        kind = "a database error" if isinstance(exc, SQLAlchemyError) else "an unexpected error"
        reason = (
            f"The remediation decision ({decision_notes.GATE_KEY}) could not be recorded "
            f"({why or kind}); the case still waits for it."
        )
        try:
            async with async_session() as db:
                db.add(case_events.case_event(case_uuid, agent_id, "note", datetime.now(UTC), reason=reason[:1000]))
                await db.commit()
            return True
        except Exception:
            logger.warning("CTEM remediation failure note not written", exc_info=True)
            return False

    async def _opencrq_readable(db: AsyncSession) -> bool:
        """Whether the acting user may read OpenCRQ figures (the option figures are left out otherwise)."""
        from app.services.inventory.opencrq_primary_assets import _opencrq_connection

        try:
            return not isinstance(await _opencrq_connection(db, str(scope)), str)
        except Exception:
            logger.warning("Risk figures access check failed", exc_info=True)
            return False

    async def _gate_state(db: AsyncSession, case: Any, gate_key: str = "") -> tuple[bool, str, str | None]:
        """Whether *gate_key* (``ctem.remediation.decision`` by default) waits on *case*, what decides it, and the level.

        The autonomy is the one of the fleet that owns the case (its trigger path, #3611), never the
        caller's: a caller in a looser fleet cannot pass a gate the owner holds. The caller's home
        fleet is read only for a case no fleet owns. Nothing resolved, an unreadable catalog, or a
        fleet that does not declare the gate: it waits (fail closed). The level lets only Full
        autonomous pass an irreversible option or one with preconditions (#2947).
        """
        from app.services.ctem.cases import case_routing as ctem_case_routing
        from app.services.ctem.cases import decision_notes
        from app.services.fleet_autonomy import effective_level, fleet_autonomy_for_run, gate_waits
        from app.services.fleet_runs import home_fleet_defaults_of

        owner = await ctem_case_routing.owner_view(db, case)
        fleet_id = owner.get("fleet_id")
        # The source is appended with a comma, never nested parentheses: the decision wraps this text
        # in parentheses and the gate records read a runbook name up to the last one.
        name = str(owner.get("name") or owner.get("slug") or "").replace("(", "").replace(")", "")
        source = f"fleet {name}"
        if not fleet_id:
            homes = await home_fleet_defaults_of(db, [agent_id])
            home = next(iter(homes.values()), None)
            fleet_id = home.fleet_id if home else None
            source = "the caller's home fleet, no fleet owns the case"
        if not fleet_id:
            return True, "no owning fleet resolved", None
        found = await fleet_autonomy_for_run(db, fleet_id)
        if not found:
            return True, f"no fleet catalog read, {source}", None
        level, gates = found
        wanted = gate_key or decision_notes.GATE_KEY
        gate = next((g for g in gates if g.get("key") == wanted), None)
        if gate is None:
            return True, f"gate not declared, {source}", None
        pin = gate.get("pin")
        by = f"pin {pin}" if pin else f"level {level}"
        return gate_waits(level, gate), f"{by}, {source}", effective_level(level)

    async def _approval_threshold(db: AsyncSession, org_id: uuid.UUID | None) -> float | None:
        from app.services.organization import profile as org_context

        row = await org_context.current_version(db, org_id)
        return org_context.parse_profile(org_context.profile_json(row)).risk_appetite.approval_threshold

    async def _currency(db: AsyncSession, org_id: uuid.UUID | None) -> str:
        """The organization profile's currency the option figures read in (#1598); empty when it names none."""
        from app.services.organization import profile as org_context

        try:
            row = await org_context.current_version(db, org_id)
            return org_context.parse_profile(org_context.profile_json(row)).currency or ""
        except Exception:  # the card is written whatever the profile answers
            logger.info("Organization currency unavailable for the remediation ask", exc_info=True)
            return ""

    async def _figure_currency(db: AsyncSession, org_id: uuid.UUID | None, given: str) -> Any:
        """The figures' currency (*given*, else the profile's) and its reference rate into the profile's (#3068)."""
        from app.services.ctem.decisions import remediation_decision as decision_rules
        from app.services.organization import profile as org_context

        profile = await _currency(db, org_id)
        rate = None
        if given and profile and given.strip().upper() != profile:
            try:
                row = await org_context.current_version(db, org_id)
                rate = org_context.reference_rate(org_context.parse_profile(org_context.profile_json(row)), given)
            except Exception:  # no rate read: the threshold comparison is unknown, never made
                logger.info("Reference rate unavailable for the remediation decision", exc_info=True)
        return decision_rules.figure_currency(given, profile, rate)

    async def _gate_recipient(db: AsyncSession, case: Any = None) -> str | None:
        """Who the case's decision card waits for.

        #5151: the case owner first, then its owning group's deciders, the Decision fallback and the CTEM
        Operators (``ctem_decision_routing``). A route that finds nobody keeps the routing of #1748: the CTEM
        decide groups for a company agent, ``None`` (the run's person) otherwise.
        """
        from sqlalchemy import select

        from app.models.agent import Agent
        from app.services.ctem.cases import decision_route
        from app.services.ctem.core import access as ctem_access

        if case is not None:
            route = await decision_route.route_decision(db, case)
            if route.recipient:
                return route.recipient
        try:
            company = (
                await db.execute(select(Agent.is_company_managed).where(Agent.id == agent_id))
            ).scalar_one_or_none()
        except Exception:  # unreadable: today's routing, never a widening
            logger.info("CTEM gate recipient: agent unreadable", exc_info=True)
            return None
        return await ctem_access.gate_recipient(db) if company is True else None

    async def _park(
        case: Any,
        parsed: list[Any],
        recommendation: str,
        decision: Any,
        currency: str = "",
        recipient: str | None = None,
        rate_line: str = "",
        summary: str = "",
    ) -> tuple[str, list[Any], list[str], dict[str, Any] | None]:
        """One work item for a person with the unified decision ask; the existing one when it is still open.

        Answers its id, *parsed* with the end dates its card shows (#7270), what its write says (#7282), and the
        item itself when it was already open: nothing was filed then (#7462).

        *recipient* addresses it to the CTEM decide groups (#1748); ``None`` keeps today's routing.
        *summary* is the case facts (#4793): they lead the card and the item description, the gate's
        internals (its key, level and fleet) stay in one trailing references line.
        """
        from app.services.company_managed_writes import agent_writer
        from app.services.ctem.cases import decision_notes
        from app.services.ctem.decisions import remediation_decision as decision_rules
        from app.services.work_item import create_work_item

        ask = decision_rules.decision_ask(
            case.title,
            parsed,
            recommendation,
            figures=decision.figures_shown,
            reason=decision.ask_reason,
            currency=currency,
            severity=str(getattr(case, "severity", None) or ""),
            sla_due_at=getattr(case, "sla_due_at", None),
            rate_line=rate_line,
            summary=summary,
            case_url=case_page_url(case.id),
        )
        item = await create_work_item(
            user_id=str(scope),
            title=f"Remediation decision: {case.title}"[:200],
            description=decision_rules.decision_description(summary, case_page_url(case.id), case.id, decision),
            owner_agent_id=agent_id,
            created_by_agent_id=agent_id,
            priority="high",
            correlation_key=f"ctem:remediation:{case.id}",
            payload={"ctem_case_id": str(case.id), "gate": decision_notes.GATE_KEY},
            # #5115: the deadline is also the item's due date, so the platform's past-due rule flags it stale
            # once it passes (the stale rule and the past-due tick read due_at); nobody is reminded (#5292).
            due_at=decision_rules.decision_due_at(ask),
            needs_human=True,
            ask=ask,
            recipient=recipient,
            dedupe=True,
            dedupe_by="key",
            writer=agent_writer(is_company_managed=False, agent_id=agent_id),
        )
        dated = decision_rules.dated_as_card(parsed, item.get("ask"))
        already = item if item.get("deduplicated") else None
        return str(item.get("id") or ""), dated, list(item.get("warnings") or []), already

    def _relink_args(relink_key: object, recreate: object) -> dict[str, Any]:
        """The relink arguments of sync_one (#3174), only when asked: a plain sync passes none.

        #6225: a key alone adds that ticket and keeps a live one followed; a key with *recreate* replaces it.
        """
        key = str(relink_key or "").strip()
        if key:
            return {"relink_key": key, "replace": True} if recreate else {"relink_key": key}
        return {"recreate": True} if recreate else {}

    def _move_args(move_to: str, adopt_url: str) -> dict[str, Any]:
        """The move or adopt argument of sync_one (#5541), only when asked: a plain sync passes none."""
        if move_to:
            return {"move_to": move_to}
        return {"adopt_url": adopt_url} if adopt_url else {}

    async def _sync_ticket(
        case_id: str,
        create: bool = False,
        relink_key: str = "",
        recreate: bool = False,
        steps: Any = None,
        detach: bool = False,
        move_to: str = "",
        adopt_url: str = "",
        decision_item_id: str = "",
    ) -> str:
        """#917 slice 4: the Mobilization role works the ticket through the sync layer only.

        #3174: *relink_key* links an existing ticket in place of the managed one, read on the behaviour of the
        repository it names (#6564) or on the default one, *recreate* opens a new one; the old ticket stays in the
        case history. #6225: *relink_key* alone keeps a
        live managed ticket followed status-only beside the new one (retired only when gone); with *recreate*
        too, it is replaced and retired. The answer's notes say which ticket stays followed.
        #4801, #6005: a ticket the call opens carries the answered option's own steps, else the *steps* given,
        else the decision's flat list; the answer names ``steps_source``. A sync, a relink or an adoption with
        *steps* rewrites the steps section of a ticket the sync created and puts them in one comment on any other
        (#6448, ``steps_rewritten``, ``steps_commented``), or its notes say why nothing was written.
        #4935: *detach* takes the managed ticket out of the sync without linking or opening another.
        #6637: the call counts as the person's only when the newest Mobilize answer chose an option that approves,
        or when *decision_item_id* names that decision, answered in words the caller read as an approval. Otherwise
        the policy and the cap apply, and the *steps* are not written as approved.
        """
        if detach and (create or recreate or str(relink_key or "").strip()):
            return "Refused: detach goes alone, without create, relink_key or recreate."
        moving = str(move_to or "").strip()
        adopting = str(adopt_url or "").strip()
        if (moving or adopting) and (
            (moving and adopting) or detach or create or recreate or str(relink_key or "").strip()
        ):
            return "Refused: move_to and adopt_url each go alone, without create, relink_key, recreate or detach."
        from app.core.database import async_session
        from app.services.ctem.cases import case_publish, remediation_preconditions
        from app.services.ctem.cases.cases import CaseRuleError
        from app.services.ctem.scoping import pending_events
        from app.services.ctem.ticketing import ticketing as ctem_ticketing

        bad_id = case_id_shape_error(case_id)
        if bad_id:
            return bad_id
        wanted = _uuid(case_id)
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return f"No case {case_id}."
                # A unique 8+ hex prefix names the case on a write too (#4245).
                wanted, why = await write_case_id(db, case_id, org_id)
                if wanted is None:
                    return why
                shown = await _shown(db, wanted, org_id, vertical)
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                pending = pending_events.PendingEvents()
                if detach:
                    answer = await ctem_ticketing.sync_one(
                        db,
                        shown[0],
                        events=pending,
                        detach=True,
                        actor=agent_id,
                    )
                    await db.commit()
                    await case_publish.publish_pending(pending)
                    return _dump(answer)
                # #2901: the daily cap and the policy bind an agent's create (a recreate too, #3174), unless a
                # person approved it at the case's Mobilize gate (#6637). #5149: no create_on rule, any case stage.
                # #5541: a move opens the new team's ticket as a create does.
                opens = bool(create) or bool(moving) or (bool(recreate) and not str(relink_key or "").strip())
                given = ctem_ticketing.clean_steps(steps)
                applying = str(decision_item_id or "").strip()
                standing = (
                    await ctem_ticketing.mobilize_standing(db, shown[0].id)
                    if opens or given or applying
                    else ctem_ticketing.MobilizeStanding()
                )
                if applying:
                    await ctem_ticketing.apply_written_approval(db, shown[0], applying, standing, given)
                approved_by_person = standing.approved or bool(applying)
                if given and not approved_by_person:
                    given = ctem_ticketing.ProposedSteps(given)
                # #2947: the chosen option's preconditions go into the ticket the create or recreate opens.
                preconditions = (
                    await remediation_preconditions.remediation_preconditions(db, shown[0].id) if opens else []
                )
                # #6005: the answered option's own steps win, then the caller's, then the decision's flat list,
                # which ties no step to an option (#4801 made the argument a fallback only).
                approved = standing.opening_plan()
                plan, source = ctem_ticketing.pick_plan(approved, standing.source, given) if opens else ([], "")
                answer = await ctem_ticketing.sync_one(
                    db,
                    shown[0],
                    create=bool(create),
                    events=pending,
                    by_person=opens and approved_by_person,
                    preconditions=preconditions,
                    steps=plan,
                    # #5645: the priority the case shows; a case with no loop severity is ticketed at it.
                    shown_priority=str((shown[2] or {}).get("priority") or ""),
                    **_move_args(moving, adopting),
                    **_relink_args(relink_key, recreate),
                    rewrite_with=given if not opens else [],
                )
                # #6005 review: named only when a ticket was opened with the plan, never on a refusal or on
                # the case's existing ticket answered again (its body is unchanged).
                wrote = isinstance(answer, dict) and answer.get("created") and not answer.get("refused")
                if opens and wrote and plan:
                    answer["steps_source"] = source
                await db.commit()
                await case_publish.publish_pending(pending)
                return _dump(answer)
        except CaseRuleError as exc:
            return str(exc)
        except Exception:
            logger.warning("CTEM case ticket sync failed", exc_info=True)
            return "Error: the ticket could not be synced right now. Say so; the scheduled sync retries it."

    async def _bulk_update(
        case_ids: list[str] | None = None, signals_read: dict[str, str] | None = None, **change: Any
    ) -> str:
        """One change on several cases (#1723): each case is checked and written as update_ctem_case does.

        ``resolution_kind`` (#4200) goes to each case's update: an unknown kind fails per case
        with update_ctem_case's reason, none keeps the kind a resolve derives.

        Each case commits on its own, so the answer must come back before the tool limit cuts the
        call (#4579): past :data:`_BULK_TIME_BUDGET_SECONDS` the cases not reached are answered in
        ``pending``, never started. A case already in the requested state is ``unchanged``: its
        update is refused before any write (no second close), and a retry after a cut reads clean.

        ``signals_read`` (#7456) holds the value of each case by its id. ``signals`` answers, per case, what joined
        since that read and how wide a close was.
        """
        if signals_read is not None and not isinstance(signals_read, dict):
            return "Refused: signals_read must be an object, case id to its value. Nothing was changed."
        read_of = signals_read or {}
        ids = list(dict.fromkeys(case_ids or []))
        if not 1 <= len(ids) <= 200:
            return "case_ids must hold 1 to 200 case ids."
        if change.get("owner_user_id") and change.get("owner_group_id"):
            # One owner (#5399): refused once, before any case is touched.
            return f"Refused: {OWNER_BOTH_MESSAGE}. Nothing was changed."
        already = f"Refused: {_ALREADY_IN_STATE.format(state=change['state'])}." if change.get("state") else None
        updated: list[str] = []
        failed: list[dict[str, str]] = []
        unchanged: list[str] = []
        pending: list[str] = []
        signals: dict[str, dict[str, Any]] = {}
        started = _bulk_clock()
        for index, one in enumerate(ids):
            if _bulk_clock() - started >= _BULK_TIME_BUDGET_SECONDS:
                pending = ids[index:]
                break
            answer = await _update(case_id=one, signals_read=str(read_of.get(one) or ""), **change)
            if answer.startswith("{"):
                updated.append(one)
                wrote = json.loads(answer).get("updated") or {}
                if said := {k: wrote[k] for k in ("joined_since_read", "closed_with") if k in wrote}:
                    signals[one] = said
            elif already and answer.startswith(already):
                unchanged.append(one)
            else:
                failed.append({"id": one, "reason": answer})
        return _dump(
            {
                "updated": updated,
                "failed": failed,
                "unchanged": unchanged,
                "pending": pending,
                **({"signals": signals} if signals else {}),
            }
        )

    async def _merge(target_id: str = "", case_ids: list[str] | None = None, reason: str = "") -> str:
        """Fold duplicate cases into *target_id* on the rules of POST /ctem-cases/merge (#2037).

        Every case named must be one the acting person sees and acts on; the
        survivor keeps its state, owner and scoping verdict and takes the keys,
        members, history and signals of the others, so a reconcile maps them to
        it. It takes the most urgent priority and its earliest SLA, except from a
        case scoped proven not affected (#5690, #6450). What an accepted survivor
        does not cover is named and goes back to the scope gate (#6726).
        """
        from app.core.database import async_session
        from app.models.user import User
        from app.services.ctem.cases import case_merge
        from app.services.ctem.cases import cases as rules
        from app.services.ctem.cases import signals_read as reads

        raw = [str(c) for c in case_ids or []]
        bad_id = case_id_shape_error(target_id, "target_id") or next(
            (case_id_shape_error(c, "case_ids") for c in raw if case_id_shape_error(c)), ""
        )
        if not raw or bad_id:
            return bad_id or "case_ids must name at least one case: " + CASE_ID_HINT
        if len(raw) > 50:
            return "At most 50 cases at once."
        target: uuid.UUID | None = _uuid(target_id)
        left: list[dict[str, Any]] = []
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No organization is set up yet: there are no cases."
                # Every id or unique 8+ hex prefix resolved before any write (#4245).
                resolved, why = await resolve_write_case_ids(db, [str(target_id), *raw], org_id)
                if not resolved:
                    return why
                target, sources = resolved[0], resolved[1:]
                held: set[str] = set()
                for one in [target, *sources]:
                    shown = await _shown(db, one, org_id, vertical)
                    if shown is None:
                        return await missing_case_answer(db, one, one, org_id)
                    if one == target:
                        held = reads.open_signals(shown[1])
                    refused = await _view_only(db, shown[1], vertical)
                    if refused:
                        return refused
                await case_merge.merge_cases(
                    db,
                    organization_id=org_id,
                    vertical=vertical,
                    target_id=target,
                    source_ids=[s for s in sources if s],
                    actor=agent_id,
                    reason=(reason or "").strip() or None,
                    # #2880: one audit row per merged-away case, for the person the agent acts for.
                    audit_user=await db.get(User, scope) if scope else None,
                    # #4379: an agent's merge leaves an item a run holds to that run.
                    actor_kind="agent",
                    not_covered=left,
                )
                await db.commit()
                shown = await _shown(db, target, org_id, vertical)
                answer = {"merged": [str(s) for s in sources], "into": shown[2] if shown else {"id": str(target)}}
                if shown:
                    # #7456: the signals the merge brought, as a write names those that joined.
                    brought = await reads.brought(target, held, shown[1], shown[2])
                    answer.update(brought.answer())
                if left:
                    answer["not_covered"] = {
                        "count": len(left),
                        "issues": [{**i, "devices": i["devices"][:20]} for i in left[:20]],
                        "note": "Outside the accepted risk: each goes back to the scope gate and is decided on its own.",
                    }
                return _dump(answer)
        except rules.CaseRuleError as exc:
            return f"Refused: {exc}. Nothing was changed."
        except Exception as exc:
            logger.warning("CTEM case merge failed", exc_info=True)
            return await _write_failed(exc, target, "the cases could not be merged")

    async def _delete(
        case_ids: list[str] | None = None,
        states: list[str] | None = None,
        opened_by: str = "",
        reason: str = "",
        dry_run: bool = True,
    ) -> str:
        """Delete cases as the acting administrator (#1723); a dry run (default) writes nothing."""
        from app.core.database import async_session
        from app.models.user import User
        from app.services.ctem.cases import case_delete

        raw = [str(c) for c in case_ids or []]
        bad_id = next((case_id_shape_error(c, "case_ids") for c in raw if case_id_shape_error(c)), "")
        if bad_id:
            return bad_id
        ids: list[uuid.UUID] = []
        if len(raw) > case_delete.MAX_CASES:
            return f"At most {case_delete.MAX_CASES} cases at once."
        bad = [s for s in states or [] if s not in _STATES]
        if bad:
            return f"Unknown state {bad[0]!r}: one of {', '.join(_STATES)}."
        if opened_by and opened_by not in ("legacy", "signal", "split"):
            return "opened_by is legacy, signal or split."
        if not raw and not states and not opened_by:
            return "Name the cases (case_ids) or a filter (states, opened_by)."
        try:
            async with async_session() as db:
                user = await db.get(User, scope) if scope else None
                if user is None or not getattr(user, "is_admin", False):
                    return "Refused: deleting CTEM cases needs an administrator as the acting person."
                org_id, _vertical = await _context(db)
                if org_id is None:
                    return "No organization is set up yet: there are no cases."
                # Every id or unique 8+ hex prefix resolved before any delete (#4245).
                ids, why = await resolve_write_case_ids(db, raw, org_id)
                if why:
                    return why
                cases, unknown = await case_delete.select_cases(
                    db,
                    organization_id=org_id,
                    case_ids=ids,
                    states=states or [],
                    opened_by=opened_by or None,
                )
                result = await case_delete.delete_cases(
                    db, cases, actor=user, reason=reason or f"by agent {agent_id}", dry_run=bool(dry_run)
                )
                await db.commit()
                # Same hand-off as the REST route: released signals decided again after the commit (#1950).
                return _dump({**case_delete.hand_off_released(result), "unknown": unknown})
        except Exception:
            logger.warning("CTEM case delete failed", exc_info=True)
            return "Error: the cases could not be deleted right now. Say so; nothing was changed."

    async def _rescope(
        trigger_path: list[str] | None = None,
        states: list[str] | None = None,
        case_ids: list[str] | None = None,
        reason: str = "",
        cursor: str = "",
        dry_run: bool = True,
    ) -> str:
        """Re-scope open cases as the acting administrator (#4181), as POST /ctem-cases/rescope."""
        from app.core.database import async_session
        from app.models.user import User
        from app.services.ctem.cases import case_publish, case_rescope_run
        from app.services.ctem.cases import case_rescope as rescope

        raw = [str(c) for c in case_ids or []]
        bad_id = next((case_id_shape_error(c, "case_ids") for c in raw if case_id_shape_error(c)), "")
        if bad_id:
            return bad_id
        ids: list[uuid.UUID] = []
        if len(raw) > rescope.ID_CAP:
            return f"At most {rescope.ID_CAP} cases at once."
        try:
            async with async_session() as db:
                user = await db.get(User, scope) if scope else None
                if user is None or not getattr(user, "is_admin", False):
                    return "Refused: re-scoping CTEM cases needs an administrator as the acting person."
                org_id, _vertical = await _context(db)
                if org_id is None:
                    return "No organization is set up yet: there are no cases."
                # Every id or unique 8+ hex prefix resolved before any re-scope (#4245).
                ids, why = await resolve_write_case_ids(db, raw, org_id)
                if why:
                    return why
                try:
                    from app.services.ctem.cases import stale_signal_rescope as caseless

                    # #4283: the stale_asset signals that opened no case, first page (the route pages them).
                    signals = (
                        await caseless.rescope_signals(
                            db, organization_id=org_id, dry_run=bool(dry_run), seconds=rescope.DEADLINE_SECONDS / 2
                        )
                        if caseless.wanted(list(trigger_path or []), ids)
                        else None
                    )
                    result = await case_rescope_run.rescope(
                        db,
                        organization_id=org_id,
                        trigger_paths=list(trigger_path or []),
                        states=list(states or []),
                        case_ids=ids,
                        dry_run=bool(dry_run),
                        cursor=cursor or None,
                        reason=reason or f"by agent {agent_id}",
                        actor=agent_id,
                    )
                except ValueError as exc:
                    return f"Refused: {exc}. Nothing was changed."
                if not dry_run:
                    await db.commit()
                pending = result.pop("pending", None)
                if signals is not None:
                    result["caseless_signals"] = signals
            if pending is not None:
                await case_publish.publish_pending(pending)
            return _dump(result)
        except Exception:
            logger.warning("CTEM case re-scope failed", exc_info=True)
            return "Error: the cases could not be re-scoped right now. Say so; nothing was changed."

    async def _clone(case_id: str = "", title: str = "", reset_to_gate: str = "") -> str:
        """#3475: a demo copy of a case as the acting administrator; the source is not changed.

        #3517: *reset_to_gate* starts the copy on that gate pending, with its own card.
        """
        from app.core.database import async_session
        from app.models.user import User
        from app.services.ctem.cases import case_demo as ctem_case_demo
        from app.services.ctem.cases import cases_store as store

        bad_id = case_id_shape_error(case_id)
        if bad_id:
            return bad_id
        wanted = _uuid(case_id)
        try:
            async with async_session() as db:
                user = await db.get(User, scope) if scope else None
                if user is None or not getattr(user, "is_admin", False):
                    return "Refused: cloning a CTEM case needs an administrator as the acting person."
                org_id, _vertical = await _context(db)
                if org_id is None:
                    return "No organization is set up yet: there are no cases."
                # A unique 8+ hex prefix names the case on a write too (#4245).
                wanted, why = await write_case_id(db, case_id, org_id)
                if wanted is None:
                    return why
                found = await store.get_case(db, wanted, organization_id=org_id)
                if found is None:
                    return f"No case {case_id}."
                try:
                    clone = await ctem_case_demo.clone_case(
                        db,
                        found[0],
                        actor=str(agent_id or user.id),
                        title=title,
                        reset_to_gate=reset_to_gate,
                        user_id=user.id,
                    )
                except (ctem_case_demo.CloneBusyError, ctem_case_demo.ResetGateError) as exc:
                    await db.rollback()
                    return f"Refused: {exc}. Nothing was changed."
                await db.commit()
                return _dump(
                    {
                        "id": str(clone.id),
                        "source_id": str(wanted),
                        "demo": True,
                        "state": clone.state,
                        "title": clone.title,
                        "reset_to_gate": ctem_case_demo.reset_gate_key(reset_to_gate),
                    }
                )
        except Exception:
            logger.warning("CTEM case clone failed", exc_info=True)
            return "Error: the case could not be cloned right now. Say so; nothing was changed."

    async def _detection_gap(
        action: str = "propose",
        case_id: str = "",
        decision_key: str = "",
        validation_provider: str = "",
        simulation_id: str = "",
        inject_id: str = "",
        asset_id: str = "",
        technique: str = "",
        root_cause: str = "",
        remediation: str = "",
        evidence: str = "",
        rule_draft: str = "",
        rule_language: str = "",
        recommendation: str = "done",
        outcome: str = "",
        by: str = "",
        missing: list[str] | None = None,
        until: str = "",
        rule_id: str = "",
        response_action: str = "",
        control: str = "",
        control_scope: str = "",
        prevention_change: dict[str, Any] | None = None,
        rollback: str = "",
    ) -> str:
        """#2393: a detection gap of the desk proposed on the case its simulation validates, or its answer.

        #6100: ``rule_change`` files a defect found on another rule (``rule_id``, the change as
        ``remediation``, ``rollback``) as that rule's own production change (:func:`_rule_defect_change`);
        a ``propose`` whose remediation names another rule than its ``rule_id`` is answered with a warning.

        #5671: ``control`` (the control "Done" applies) and ``control_scope`` (the device, or tenant-wide) name the
        fix on the card's "Done" option, else the remediation's first sentence does.

        #4384: ``accept`` records the controls a person accepted as unmet on the case (a residual
        risk); a later ``propose`` whose every missing control is accepted files no decision item.
        #5530: a ``no_response`` gap naming the existing detection rule and the response action to
        add is a production change on that rule (:func:`_propose_rule_change`), never a person's fix.
        #6052: a ``no_response`` gap with ``prevention_change`` (an endpoint prevention control: an EDR
        indicator, a network block, an attack surface rule, a firewall block) is a production change on that
        control (:func:`_propose_control_change`), one decision per control, never a person's fix.
        #5659: a ``matching_defect`` or ``broken_collector`` gap is the collector's miss, never a person's
        card: with ``evidence`` naming the alert the desk read from the security platform directly (and
        ``collector N/M``, the collector's score of the simulation) the inject is recorded detected with that
        source and the miss as one product defect event of the case (:func:`_record_product_defect`);
        without it the proposal is refused (reclassify no_rule / no_log).
        A gap whose remediation another open gap of the case shares joins that gap's one decision item.
        #7546: a ``no_rule`` gap with ``recommendation`` ``deploy`` (a member of the fleet can deploy the
        draft) is a production change: the gate answers ``apply_now``, or its card offers ``deploy``.
        """
        from app.core.database import async_session
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of

        if action not in ("propose", "answer", "accept", "rule_change"):
            return "action is propose, answer, accept or rule_change."
        inject, asset = str(inject_id or "").strip()[:120], str(asset_id or "").strip()[:120]
        if action == "rule_change":
            return await _rule_defect_change(
                case_id, simulation_id, asset, technique, rule_id, remediation, rollback, evidence
            )
        deploy = action == "propose" and str(recommendation or "").strip() == GAP_DEPLOY
        if deploy and root_cause != "no_rule":
            return "recommendation deploy is for a no_rule gap with a drafted rule. Nothing was written."
        if action == "propose" and len(str(rule_draft or "").strip()) > _RULE_DRAFT_CHARS:
            # Whatever the recommendation: a later proposal can deploy the draft the gap holds.
            return (
                f"rule_draft is over {_RULE_DRAFT_CHARS} characters and is never kept cut: pass a shorter rule, or "
                "propose the gap without rule_draft. Nothing was written."
            )
        controls, bad = _gap_controls(missing)
        if bad:
            return f"missing holds controls among {', '.join(view_of.GAP_CONTROLS)}; not {', '.join(bad)}."
        prevention, refused_prevention = normalize_prevention_change(prevention_change)
        if refused_prevention and action == "propose":
            return f"{refused_prevention} Nothing was written."
        if prevention is not None and action == "propose" and root_cause != "no_response":
            return "prevention_change is the fix of a no_response gap only (the detection fired). Nothing was written."
        if action == "accept":
            return await _accept_controls(case_id, asset, str(technique or "").strip(), controls, evidence, by, until)
        if not inject or not asset:
            return "inject_id and asset_id name the gap (the ids of its desk item key)."
        # #4380: a gap is what a person fixes, one detection on one host for one technique and cause;
        # the inject and the simulation are evidence. No technique named: the inject keeps it apart.
        gap_key = _gap_identity(asset, technique or f"inject-{inject}", root_cause) if root_cause else ""
        if action == "propose" and root_cause not in _GAP_ROOT_CAUSES:
            return f"root_cause must be one of {', '.join(_GAP_ROOT_CAUSES)}."
        incoherent = _incoherent_cause(root_cause, controls) if action == "propose" else ""
        if incoherent:
            return incoherent
        if action == "propose" and root_cause in view_of.PRODUCT_DEFECT_CAUSES and not str(evidence or "").strip():
            return (
                f"root_cause {root_cause} says the detection fired and the collector missed it: a product defect, "
                "never a person's card. Read the detection from the security platform directly (the alert "
                "carrying the inject's run key, on the device, in the inject's time window) and pass evidence "
                "naming it (platform and alert id). No such alert: propose the gap again as no_rule or no_log. "
                "Nothing was written."
            )
        if action == "propose" and not str(decision_key or "").strip():
            return "decision_key is the correlation key of the gap's decision item (your gap key)."
        if action == "answer" and not str(outcome or "").strip():
            return "outcome is the answer the person gave (done, declined, deferred)."
        if action == "propose":
            # #6665: a control no registered security platform can score expired unmeasured: never a gap.
            from app.services.ctem.validation.validation_window import measured_gap

            controls, unmeasured = await measured_gap(user_id, validation_provider, inject, controls)
            if unmeasured:
                return unmeasured
        wanted: uuid.UUID | None = None
        filed: dict[str, Any] | None = None
        try:
            # #7325: the decision item is filed on a second connection, and OpenAEV is read with none.
            async with _GAP_CALLS.turn() as turn, async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No case: file today's desk item (no CTEM case is readable for this run)."
                wanted = _uuid(case_id)
                if wanted is None and str(case_id or "").strip():
                    wanted, why = await resolve_case_id(db, case_id, org_id)
                    if wanted is None:
                        return why
                if wanted is None and str(simulation_id or "").strip() and str(validation_provider or "").strip():
                    found = await store.case_ids_for_validation_ref(
                        db,
                        organization_id=org_id,
                        provider=str(validation_provider).strip(),
                        ref=str(simulation_id).strip(),
                        # #4819: the loop often resolves the case before the desk reaches its gaps;
                        # a closed case found here takes the closed-case branch below.
                        include_closed=True,
                    )
                    wanted = found[0] if len(found) == 1 else None
                    if len(found) > 1:
                        return (
                            f"Simulation {simulation_id} validates several cases: "
                            f"{', '.join(str(f) for f in found)}. Pass case_id; nothing was written."
                        )
                copy_of: str | None = None
                if wanted is None and str(simulation_id or "").strip():
                    # #4377: a copy of a case's validation scenario belongs to that case.
                    async with turn.away(db):
                        copy_of, owners = await copy_sim.case_ids_for_copy(db, org_id, str(simulation_id).strip())
                    if len(owners) > 1:
                        return (
                            f"Simulation {simulation_id} copies scenario {copy_of}, which several cases ran: "
                            f"{', '.join(str(c) for c, _s in owners)}. Pass the case_id it belongs to; "
                            "nothing was written."
                        )
                    wanted = owners[0][0] if owners else None
                if wanted is None:
                    if action == "propose":
                        # #4384: a control a case accepted as unmet on this asset is not asked again.
                        settled = await _residual_without_case(db, org_id, asset, technique, controls)
                        if settled is not None:
                            return settled
                    return "No case: this simulation validates no CTEM case. File your own decision item as before."
                shown = await _shown(db, wanted, org_id, vertical)
                if shown is None:
                    return await missing_case_answer(db, case_id or simulation_id, wanted, org_id)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                case = shown[0]
                if copy_of is None and str(case_id or "").strip() and str(simulation_id or "").strip():
                    copy_of = await _copied_scenario(db, case, str(simulation_id).strip(), turn)
                mismatch = "" if copy_of else _simulation_mismatch(case, case_id, simulation_id, validation_provider)
                if mismatch:
                    return mismatch
                now = datetime.now(UTC)
                known = list(shown[2].get("detection_gaps") or [])
                if action == "answer":
                    gap_key, refused = _answered_gap_key(
                        known, gap_key, inject, asset, str(technique or "").strip(), str(outcome).strip()[:40]
                    )
                    if refused:
                        return refused
                    if not gap_key:
                        return (
                            f"No detection gap of inject {inject} on asset {asset} is recorded on case {case.id}: "
                            "pass the technique and root_cause it was proposed with. Nothing was written."
                        )
                    answered_gap = next((g for g in known if str(g.get("key") or "") == gap_key), {})
                    unverified = _rule_not_read_back(answered_gap, str(outcome), rule_id, evidence)
                    if unverified:
                        return unverified
                    undecided = await _deploy_not_decided(db, case, answered_gap, str(outcome), asset)
                    if undecided:
                        return undecided
                    read_back = (
                        {"rule_id": str(rule_id).strip()[:200], "rule_read_back": str(evidence).strip()[:2000]}
                        if str(rule_id or "").strip()
                        else None
                    )
                    if read_back and str(rollback or "").strip():
                        read_back["rollback"] = str(rollback).strip()[:500]
                    db.add(
                        CtemCaseEventRow(
                            case_id=case.id,
                            actor=agent_id,
                            kind=view_of.DETECTION_GAP_KIND,
                            at=now,
                            from_value=gap_key,
                            to_value=f"answered:{str(outcome).strip()[:40]}",
                            reason=(str(by or "").strip()[:300] or None),
                            evidence=json.dumps(read_back, ensure_ascii=False) if read_back else None,
                        )
                    )
                    await db.commit()
                    # #5741: a folded change re-filed before this apply was recorded is not asked again.
                    from app.services.work_item_case_decision_fold import settle_refiled_after_answer

                    await settle_refiled_after_answer(case.id, now=now)
                    refreshed = await _shown(db, wanted, org_id, vertical)
                    gaps = (refreshed[2] if refreshed else {}).get("detection_gaps") or []
                    return _dump({"case_id": str(case.id), "gap": next((g for g in gaps if g["key"] == gap_key), None)})
                detail: dict[str, Any] = {
                    "technique": str(technique or "").strip()[:200] or None,
                    "simulation_id": str(simulation_id or "").strip()[:120] or None,
                    "inject_id": inject,
                    "asset_id": asset,
                    "evidence": str(evidence or "").strip()[:2000] or None,
                    "rule_draft": str(rule_draft or "").strip() or None,
                    "rule_language": str(rule_language or "").strip()[:40] or None,
                }
                if controls:
                    detail["missing"] = controls
                if str(control or "").strip():
                    # #5671: the control "Done" applies and its scope, named on the card.
                    detail["control"] = " ".join(str(control).split())[:300]
                    # Never named ``scope``: that closure variable is the acting user the guard above reads.
                    detail["scope"] = " ".join(str(control_scope or "").split())[:120] or None
                if copy_of:
                    # #4377: the copy is named on the gap, never a validation result of the case.
                    detail["copy_of_scenario"] = copy_of
                if root_cause in view_of.PRODUCT_DEFECT_CAUSES:
                    return await _record_product_defect(db, case, root_cause, remediation, detail, str(evidence))
                if case.state in CLOSED_STATES:
                    # #4377: the case decided already: the gap goes to its history, no new person card.
                    detail["closed_case_state"] = case.state
                    db.add(
                        CtemCaseEventRow(
                            case_id=case.id,
                            actor=agent_id,
                            kind=view_of.DETECTION_GAP_KIND,
                            at=now,
                            from_value=gap_key,
                            to_value=root_cause,
                            reason=str(remediation or "").strip()[:1000] or None,
                            evidence=json.dumps(detail, ensure_ascii=False),
                        )
                    )
                    await db.commit()
                    return _dump(
                        {
                            "case_id": str(case.id),
                            "gap": gap_key,
                            "decision_item_id": None,
                            "recorded": "detection_gap",
                            "case_closed": case.state,
                            "note": "The case is closed: the gap is in its history and no decision item was filed. "
                            "File none for it.",
                        }
                    )
                # #4384: every missing control accepted as unmet on this case: evidence, no decision item.
                accepted = await _accepted_on(db, org_id, asset, technique, controls, case_id=case.id)
                if accepted:
                    detail["accepted"] = [a["key"] for a in accepted]
                    db.add(
                        CtemCaseEventRow(
                            case_id=case.id,
                            actor=agent_id,
                            kind=view_of.ACCEPTED_RESIDUAL_KIND,
                            at=now,
                            from_value=gap_key,
                            to_value=root_cause,
                            reason=str(remediation or "").strip()[:1000] or None,
                            evidence=json.dumps(detail, ensure_ascii=False),
                        )
                    )
                    await db.commit()
                    return _dump(_residual_answer(str(case.id), gap_key, accepted))
                # #6043: a detection change the case deployed or a person approved at Mobilize for this
                # technique and asset is the fix: the gap is linked to it, no second rule is asked for.
                covered, related = (
                    await _covering_fixes(db, case, technique, asset) if root_cause == "no_rule" else ([], [])
                )
                if covered:
                    detail["covered_by"] = covered
                    return await _record_covered_gap(db, case, gap_key, root_cause, remediation, detail, covered, now)
                if related:
                    detail["related_changes"] = related
                rule, response = str(rule_id or "").strip(), str(response_action or "").strip()
                if root_cause == "no_response" and rule and response:
                    item_key = _desk_gap_item_key(str(decision_key).strip(), gap_key, str(case.id))
                    return await _propose_rule_change(db, case, gap_key, item_key, remediation, detail, rule, response)
                if root_cause == "no_response" and prevention is not None:
                    item_key = _desk_gap_item_key(str(decision_key).strip(), gap_key, str(case.id))
                    return await _propose_control_change(db, case, gap_key, item_key, remediation, detail, prevention)
                before = next((g for g in known if g.get("key") == gap_key), None)
                if root_cause == "no_rule" and detail.get("rule_draft"):
                    pending = await _other_draft_approved(before, detail)
                    if pending:
                        return pending
                # #5659: a later simulation that restates no remediation keeps the fix the gap was filed with.
                item_key = _desk_gap_item_key(
                    str(decision_key).strip(),
                    gap_key,
                    str(case.id),
                    remediation=str(remediation or "").strip() or str((before or {}).get("remediation") or ""),
                    asset=asset,
                )
                if deploy:
                    if not detail["rule_draft"] and before:
                        # A later simulation that restates no draft deploys the one the gap holds.
                        detail.update(rule_draft=before.get("rule_draft"), rule_language=before.get("rule_language"))
                        if len(str(detail["rule_draft"] or "")) >= _RULE_DRAFT_CHARS:
                            # A draft stored before #7546 was cut at this length: it may not be whole.
                            return (
                                "The draft this gap holds may have been cut when it was stored: pass rule_draft, the "
                                "whole rule to deploy. Nothing was written."
                            )
                    if not detail["rule_draft"]:
                        return "recommendation deploy needs rule_draft, the exact rule to deploy. Nothing was written."
                    deployed = (before or {}).get("deployed_rule") or {}
                    if deployed and deployed.get("draft") == view_of.rule_draft_digest(detail["rule_draft"]):
                        return (
                            f"This very rule is already deployed for gap {gap_key} (rule {deployed.get('rule_id')}) and "
                            "is never deployed twice. Read it back: it exists and did not match, propose the gap as "
                            "matching_defect; it needs another query, pass the changed rule_draft; it is gone, propose "
                            "without recommendation deploy, so a person is asked. Nothing was written."
                        )
                    if _deploy_in_flight(before, detail["rule_draft"]):
                        return _in_flight_answer(gap_key)
                    detail["gate"] = PRODUCTION_CHANGE_GATE
                    # #6043: with a fix already on the technique, a person says whether this draft adds to it.
                    if not related and not await _deploy_asked_before(before, item_key):
                        waits, by, _level = await _gate_state(db, case, PRODUCTION_CHANGE_GATE)
                        if not waits:
                            return await _deploy_now(db, case, gap_key, item_key, remediation, detail, by, before)
                # #3333: the case event is written first, then the decision item, then the commit,
                # so a decision item never exists that its case does not record.
                event = CtemCaseEventRow(
                    case_id=case.id,
                    actor=agent_id,
                    kind=view_of.DETECTION_GAP_KIND,
                    at=now,
                    from_value=gap_key,
                    to_value=root_cause,
                    reason=str(remediation or "").strip()[:1000] or None,
                    evidence=json.dumps(detail, ensure_ascii=False),
                )
                db.add(event)
                await db.flush()
                try:
                    wanted_option = GAP_DEPLOY if deploy else recommendation
                    filed = await _file_desk_gap(case, item_key, root_cause, remediation, detail, wanted_option)
                except ValueError as exc:
                    # The decision item was refused as written (its ask card, its key): never transient.
                    logger.info("CTEM case detection gap: decision item refused: %s", exc)
                    return (
                        f"Error: the gap's decision item was refused ({exc}). Nothing was changed; "
                        "the same arguments fail again: fix them first."
                    )
                item_id = str(filed.get("id") or "")
                deduplicated = bool(filed.get("deduplicated"))
                folded_into = str(filed.get("folded_into") or "")
                detail["item_id"] = item_id or None
                event.evidence = json.dumps(detail, ensure_ascii=False)
                await db.commit()
                noted = await _note_desk_gap(filed, detail, before) if deduplicated else None
                offers_deploy = deploy or (filed.get("payload") or {}).get("gate") == PRODUCTION_CHANGE_GATE
                filed = None
                answer: dict[str, Any] = {
                    "case_id": str(case.id),
                    "gap": gap_key,
                    "decision_key": item_key,
                    "decision_item_id": item_id,
                    "recorded": "detection_gap",
                }
                if deduplicated:
                    # #4380: the gap was already open: this simulation is evidence on it, never a new card.
                    answer["deduplicated"] = True
                    answer["evidence_noted"] = noted
                if folded_into:
                    # #4950: the case already waits on this person's open decision: the gap is a note on it.
                    answer["folded_into"] = folded_into
                if offers_deploy:
                    answer["gate"] = PRODUCTION_CHANGE_GATE
                    answer["note"] = (
                        "The rule is not deployed: this decision waits for a person. Deploy nothing before it is "
                        "answered deploy, then deploy exactly the rules its payload holds."
                    )
                elif root_cause == "no_rule" and detail.get("rule_draft"):
                    answer["note"] = (
                        "The card asks a person to deploy the rule. When a member of the fleet can deploy it, "
                        "propose the gap again with recommendation deploy: ctem.production_change then decides."
                    )
                return _dump(answer)
        except Exception as exc:
            logger.warning("CTEM case detection gap failed", exc_info=True)
            answer = await _write_failed(exc, wanted, "the detection gap could not be recorded")
            return answer + await _withdraw_desk_gap(filed)

    async def _deploy_asked_before(before: dict[str, Any] | None, item_key: str) -> bool:
        """Whether a person already has, or refused, the deploy of this gap's rule, or one is deployed (#7546).

        An open decision of the gap (waiting, answered and not yet applied, or the case decision its card
        folded into) keeps deciding when the fleet's level changes, and a refusal is never turned into a
        deploy by the gate: the draft is asked again. So is a changed draft once a rule was deployed for the
        gap, or while a deploy the gate let run is not recorded yet. An unreadable item raises, so nothing is deployed.
        """
        from app.models.work_item import WORK_ITEM_OPEN_STATUSES
        from app.services.work_item import get_work_item, list_work_items

        if (before or {}).get("deployed_rule") or (before or {}).get("deploy_passed"):
            return True
        if str(((before or {}).get("answer") or {}).get("outcome") or "").lower() in _NOT_DEPLOYED_ANSWERS:
            return True
        if await list_work_items(user_id=str(scope), correlation_key=item_key, open_only=True, limit=1):
            return True
        decision_id = str((before or {}).get("decision_item_id") or "")
        item = await get_work_item(decision_id, user_id=str(scope)) if decision_id else None
        if not item:
            return False
        if item.get("status") in WORK_ITEM_OPEN_STATUSES:
            return True
        answer = (item.get("payload") or {}).get("answer")
        return isinstance(answer, dict) and str(answer.get("option") or "") in _NOT_DEPLOYED_ANSWERS

    async def _other_draft_approved(before: dict[str, Any] | None, detail: dict[str, Any]) -> str:
        """Why a changed draft waits: a person approved another one whose deploy is not recorded yet (#7546)."""
        from app.models.work_item import WORK_ITEM_OPEN_STATUSES
        from app.services.work_item import get_work_item

        decision_id = str((before or {}).get("decision_item_id") or "")
        if not before or before.get("answer") or not decision_id:
            return ""
        item = await get_work_item(decision_id, user_id=str(scope))
        if not item or item.get("status") not in WORK_ITEM_OPEN_STATUSES or not _answered_deploy(item):
            return ""
        if _draft_approved(item, detail.get("rule_draft"), detail.get("rule_language")):
            return ""
        return (
            f"A person answered {GAP_DEPLOY} on decision item {decision_id} for another draft than this one, and that "
            "deploy is not recorded yet. Deploy exactly the rule the item holds, record action answer, outcome "
            "deployed, then propose the changed draft: it needs its own decision. Nothing was written."
        )

    async def _deploy_not_decided(db: AsyncSession, case: Any, gap: dict[str, Any], outcome: str, asset: str) -> str:
        """Why a deploy answer of a ``no_rule`` gap is refused, empty when its deploy was decided (#7546).

        Decided: the gate let it run (``deploy_passed``, written by :func:`_deploy_now` alone), a person
        answered ``deploy`` on the gap's own decision item for the very draft the gap holds, or a change approved
        or deployed on the case covers it (#6043). The caller's words are never the decision.
        """
        from app.services.work_item import get_work_item

        if gap.get("root_cause") != "no_rule" or outcome.strip().lower() not in (GAP_DEPLOY, "deployed"):
            return ""
        if gap.get("deploy_passed"):
            return ""
        decision_id = str(gap.get("decision_item_id") or "")
        item = await get_work_item(decision_id, user_id=str(scope)) if decision_id else None
        answered = bool(item and _answered_deploy(item))
        if item and answered and _draft_approved(item, gap.get("rule_draft"), gap.get("rule_language")):
            return ""
        covered, _related = await _covering_fixes(db, case, str(gap.get("technique") or ""), asset)
        if covered:
            return ""
        if answered:
            return (
                f"Detection gap {gap.get('key')}: no decision allowed this deploy. Decision item {decision_id} is "
                f"answered {GAP_DEPLOY} for another draft than the one the gap holds. Nothing was written: when the "
                "rule deployed is the one the item holds, propose the gap with that rule_draft, then record this "
                "answer; a changed draft needs its own decision."
            )
        return (
            f"Detection gap {gap.get('key')}: no decision allowed this deploy. {PRODUCTION_CHANGE_GATE} did not pass "
            f"it and its decision item ({decision_id or 'none'}) is not answered {GAP_DEPLOY} for a rule of this gap. "
            "Nothing was written: propose the gap with recommendation deploy, or wait for the answer."
        )

    async def _deploy_now(
        db: AsyncSession,
        case: Any,
        gap_key: str,
        item_key: str,
        remediation: str,
        detail: dict[str, Any],
        by: str,
        before: dict[str, Any] | None,
    ) -> str:
        """A ``no_rule`` gap whose gate does not wait (#7546): recorded on the case, no card, deploy now."""
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.cases import threat_package as ctem_threat_package
        from app.services.ctem.reporting import cases_view as view_of

        # The case was read unlocked: a close, or another proposal of this gap, committed since then
        # must not let a deploy run, or run twice.
        found = await store.get_case(db, case.id, organization_id=case.organization_id, for_update=True)
        if found is None:
            return "The case was removed meanwhile: deploy nothing. Nothing was written."
        case, _rows, events = found
        if case.state in CLOSED_STATES:
            return f"The case was closed meanwhile ({case.state}): deploy nothing. Nothing was written."
        current = next((g for g in view_of.detection_gaps_of(events) if g.get("key") == gap_key), None)
        if _deploy_in_flight(current, detail["rule_draft"]):
            return _in_flight_answer(gap_key)
        if _gap_decision_state(current) != _gap_decision_state(before):
            return (
                f"Detection gap {gap_key} changed meanwhile: deploy nothing. Nothing was written; read the case, "
                "then propose the gap again."
            )
        detail["deploy_passed"] = True
        db.add(
            CtemCaseEventRow(
                case_id=case.id,
                actor=agent_id,
                kind=view_of.DETECTION_GAP_KIND,
                at=datetime.now(UTC),
                from_value=gap_key,
                to_value="no_rule",
                reason=str(remediation or "").strip()[:1000] or None,
                evidence=json.dumps(detail, ensure_ascii=False),
            )
        )
        await db.flush()
        ctem_threat_package.record_gate(
            db,
            case,
            key=PRODUCTION_CHANGE_GATE,
            outcome="passed_automatically",
            by=by,
            option=GAP_DEPLOY,
            actor=agent_id,
        )
        await db.commit()
        return _dump(
            {
                "case_id": str(case.id),
                "gap": gap_key,
                "decision_key": item_key,
                "decision_item_id": None,
                "recorded": "detection_gap",
                "gate": PRODUCTION_CHANGE_GATE,
                "apply_now": True,
                "rule_draft": detail["rule_draft"],
                "rule_language": detail.get("rule_language"),
                "note": "The gate does not wait: have the member holding the rule's platform deploy exactly this "
                "rule_draft now, alert-only, and read it back. Then record action answer, outcome deployed, with "
                "rule_id, evidence and rollback, and create the one re-test item. No person card.",
            }
        )

    async def _propose_rule_change(
        db: AsyncSession,
        case: Any,
        gap_key: str,
        item_key: str,
        remediation: str,
        detail: dict[str, Any],
        rule_id: str,
        response_action: str,
    ) -> str:
        """A ``no_response`` gap as one production change on its detection rule (#5530).

        The detection fired; the fix is one bounded change on the existing rule (add the response
        action), so it goes through the gate ``ctem.production_change`` of the fleet that owns the
        case, never a per-technique card a person fixes. When the gate does not wait, nothing is
        filed: the answer says to apply the change now. When it waits, one decision per rule
        (:func:`production_change_rule_key`) lists every case and technique needing a change on that
        rule: a second gap on the same rule, from another technique or another case, joins it.
        """
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.cases import threat_package as ctem_threat_package
        from app.services.ctem.reporting import cases_view as view_of

        rule_key = production_change_rule_key(rule_id)
        action = response_action[:300]
        detail = {**detail, "rule_id": rule_id[:200], "response_action": action, "production_change_key": rule_key}
        change: dict[str, Any] = {
            "case_id": str(case.id),
            "case_title": str(case.title or "")[:200],
            "gap": gap_key,
            "gap_item_key": item_key,
            "asset_id": detail.get("asset_id"),
            "technique": detail.get("technique"),
            "inject_id": detail.get("inject_id"),
            "simulation_id": detail.get("simulation_id"),
            "missing": list(detail.get("missing") or []),
            "response_action": action,
        }
        event = CtemCaseEventRow(
            case_id=case.id,
            actor=agent_id,
            kind=view_of.DETECTION_GAP_KIND,
            at=datetime.now(UTC),
            from_value=gap_key,
            to_value="no_response",
            reason=str(remediation or "").strip()[:1000] or None,
            evidence=json.dumps(detail, ensure_ascii=False),
        )
        db.add(event)
        await db.flush()
        waits, by, _level = await _gate_state(db, case, PRODUCTION_CHANGE_GATE)
        answer: dict[str, Any] = {
            "case_id": str(case.id),
            "gap": gap_key,
            "decision_key": item_key,
            "recorded": "detection_gap",
            "gate": PRODUCTION_CHANGE_GATE,
            "production_change_key": rule_key,
            "rule_id": rule_id,
            "response_action": action,
        }
        if not waits:
            ctem_threat_package.record_gate(
                db,
                case,
                key=PRODUCTION_CHANGE_GATE,
                outcome="passed_automatically",
                by=by,
                option=GAP_APPLY,
                actor=agent_id,
            )
            await db.commit()
            answer.update(
                decision_item_id=None,
                apply_now=True,
                note="The gate does not wait: apply the response action on the rule now through the member "
                "holding its platform, read it back, note the rollback on the case and create the re-test item. "
                "No person card.",
            )
            return _dump(answer)
        try:
            filed = await _file_rule_change(rule_key, rule_id, change, case, remediation)
        except ValueError as exc:
            logger.info("CTEM case detection gap: production change decision refused: %s", exc)
            return (
                f"Error: the rule's production change decision was refused ({exc}). Nothing was changed; "
                "the same arguments fail again: fix them first."
            )
        item_id = str(filed.get("id") or "")
        detail["item_id"] = item_id or None
        event.evidence = json.dumps(detail, ensure_ascii=False)
        # The case is not parked on this decision: one rule decision may serve several cases, and the
        # gap card it replaces parked none either; the gap event names the decision item.
        await db.commit()
        answer["decision_item_id"] = item_id
        if filed.get("deduplicated"):
            # #5530: the rule already waits on its change: this gap joined that one decision.
            answer["deduplicated"] = True
            answer["joined"] = bool(filed.get("joined"))
        return _dump(answer)

    async def _file_rule_change(
        rule_key: str, rule_id: str, change: dict[str, Any], case: Any, remediation: str
    ) -> dict[str, Any]:
        """The one ``ctem.production_change`` decision of a detection rule, created or joined (#5530).

        ``ValueError`` when the item is refused as written. A rule that already waits on its change
        gets this gap reconciled into the decision's ``changes`` (one entry per case and gap) and a
        note, never a second card.
        """
        from app.services.company_managed_writes import agent_writer
        from app.services.work_item import create_work_item, update_work_item

        writer = agent_writer(is_company_managed=False, agent_id=agent_id)
        action = str(change.get("response_action") or "")
        options = [
            {
                "key": GAP_APPLY,
                "label": "Apply the change",
                "effect": "The response action is added to the existing detection rule through its security "
                "platform, read back with its rollback, then the gap is re-tested.",
            }
        ]
        controls = list(change.get("missing") or [])
        if controls:
            options.append(
                {
                    "key": GAP_ACCEPT_UNMET,
                    "label": "Accept as residual risk",
                    "effect": f"Accept the missing {' and '.join(controls)} as residual risk; recorded on the case, "
                    "no re-test.",
                }
            )
        options.append(
            {"key": "declined", "label": "Declined", "effect": "The rule is not changed; the gap stays open."}
        )
        question, decision_title = rule_change_texts(rule_id, action, case.title)
        ask = {
            "question": question,
            "context": gap_ask_context(
                case.title,
                f"Production change on one detection rule that fired without a response: {change_phrase(action)}. "
                + str(remediation or ""),
            ),
            "options": options,
            "recommendation": GAP_APPLY,
        }
        payload: dict[str, Any] = {
            "gate": PRODUCTION_CHANGE_GATE,
            "rule_id": rule_id,
            "response_action": action,
            "root_cause": "no_response",
            "ctem_case_id": change["case_id"],
            "simulation_id": change.get("simulation_id"),
            "asset_id": change.get("asset_id"),
            "technique": change.get("technique"),
            "inject_id": change.get("inject_id"),
            "changes": [change],
        }
        body = [
            f"Production change on detection rule {rule_id}: {change_phrase(action)}.",
            f"CTEM case {change['case_id']}, gap {change['gap']}.",
            str(remediation or "").strip(),
        ]
        item = dict(
            await create_work_item(
                user_id=str(scope),
                title=decision_title,
                description="\n\n".join(b for b in body if b),
                owner_agent_id=agent_id,
                created_by_agent_id=agent_id,
                priority="high",
                correlation_key=rule_key,
                payload=payload,
                needs_human=True,
                ask=ask,
                dedupe=True,
                dedupe_by="key",
                writer=writer,
            )
            or {}
        )
        if not item.get("deduplicated"):
            return item
        stored = dict(item.get("payload") or {})
        changes, new = merge_rule_changes(stored.get("changes"), change)
        lines = [
            f"{'Joined' if new else 'Seen again'}: case {change['case_id']}, gap {change['gap']}, "
            f"simulation {change.get('simulation_id') or 'unknown'}, response action {action}."
        ]
        if stored.get("response_action") and stored.get("response_action") != action:
            lines.append(
                f"This gap asks {action}, the decision asked {stored['response_action']}: "
                "the change applies both on the rule."
            )
        try:
            await update_work_item(
                str(item["id"]),
                user_id=str(scope),
                payload={**stored, "changes": changes},
                note="\n".join(lines),
                stamp_note=True,
                writer=writer,
            )
        except Exception:
            logger.warning("CTEM rule change: decision %s not reconciled", item.get("id"), exc_info=True)
        else:
            if new:
                # #5558: the joined case's cards filed before the join fold into the decision now.
                from app.services.work_item_case_decision_fold import absorb_joined_case

                await absorb_joined_case(item.get("id"), change.get("case_id"))
        item["joined"] = new
        return item

    async def _rule_defect_change(
        case_id: str,
        simulation_id: str,
        asset: str,
        technique: str,
        rule_id: str,
        change_text: str,
        rollback: str,
        evidence: str,
    ) -> str:
        """A defect found on another detection rule while settling a gap, as that rule's production change (#6100).

        The desk read, while settling one gap, that a different rule is wrong (its alerts append to an old
        resolved alert, its grouping or its query): a change no gap card, fold or re-file carries. It goes
        through the gate ``ctem.production_change`` like a response action (#5530): when the gate does not
        wait nothing is filed and the answer says to apply it now; when it waits it files or joins the one
        decision of that rule (:func:`production_change_rule_key`), an entry of kind :data:`RULE_DEFECT` in
        its ``changes``. It opens no gap on the case, so answering, folding or re-filing a gap never ends it.
        """
        from app.core.database import async_session
        from app.services.ctem.cases import threat_package as ctem_threat_package

        rule = str(rule_id or "").strip()[:200]
        what = " ".join(str(change_text or "").split())[:1000]
        undo = " ".join(str(rollback or "").split())[:500]
        if not str(case_id or "").strip() or not rule or not what or not undo:
            return (
                "rule_change needs case_id, rule_id (the rule found defective), remediation (the change) and "
                "rollback. Nothing was written."
            )
        wanted: uuid.UUID | None = None
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No case: no CTEM case is readable for this run."
                wanted = _uuid(case_id)
                if wanted is None:
                    wanted, why_not = await resolve_case_id(db, case_id, org_id)
                    if wanted is None:
                        return why_not
                shown = await _shown(db, wanted, org_id, vertical)
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                case = shown[0]
                rule_key = production_change_rule_key(rule)
                change: dict[str, Any] = {
                    "kind": RULE_DEFECT,
                    "case_id": str(case.id),
                    "case_title": str(case.title or "")[:200],
                    "gap": f"{RULE_DEFECT}:{rule_key.removeprefix(PRODUCTION_CHANGE_RULE_PREFIX)}",
                    "rule_id": rule,
                    "change": what,
                    "rollback": undo,
                    "found_on_asset": asset or None,
                    "found_with_technique": str(technique or "").strip()[:200] or None,
                    "simulation_id": str(simulation_id or "").strip()[:120] or None,
                    "evidence": str(evidence or "").strip()[:2000] or None,
                }
                waits, by, _level = await _gate_state(db, case, PRODUCTION_CHANGE_GATE)
                answer: dict[str, Any] = {
                    "case_id": str(case.id),
                    "recorded": RULE_DEFECT,
                    "gate": PRODUCTION_CHANGE_GATE,
                    "production_change_key": rule_key,
                    "rule_id": rule,
                }
                if not waits:
                    ctem_threat_package.record_gate(
                        db,
                        case,
                        key=PRODUCTION_CHANGE_GATE,
                        outcome="passed_automatically",
                        by=by,
                        option=GAP_APPLY,
                        actor=agent_id,
                    )
                    await db.commit()
                    answer.update(
                        decision_item_id=None,
                        apply_now=True,
                        note="The gate does not wait: apply the change on the rule now through the member holding "
                        "its platform (alert-only), read it back and note the rollback on the case. No person card.",
                    )
                    return _dump(answer)
            filed = await _file_rule_defect(rule_key, rule, change, case)
        except ValueError as exc:
            logger.info("CTEM rule defect: production change decision refused: %s", exc)
            return (
                f"Error: the rule's production change decision was refused ({exc}). Nothing was changed; "
                "the same arguments fail again: fix them first."
            )
        except Exception as exc:
            logger.warning("CTEM rule defect change failed", exc_info=True)
            return await _write_failed(exc, wanted, "the rule's production change could not be filed")
        answer["decision_item_id"] = str(filed.get("id") or "") or None
        if filed.get("deduplicated"):
            answer["deduplicated"] = True
            answer["joined"] = bool(filed.get("joined"))
        return _dump(answer)

    async def _file_rule_defect(rule_key: str, rule_id: str, change: dict[str, Any], case: Any) -> dict[str, Any]:
        """The one ``ctem.production_change`` decision of a rule, created or joined by a rule defect (#6100)."""
        from app.services.company_managed_writes import agent_writer
        from app.services.work_item import create_work_item, update_work_item

        writer = agent_writer(is_company_managed=False, agent_id=agent_id)
        what, undo = str(change["change"]), str(change["rollback"])
        question, decision_title = rule_defect_texts(rule_id, what, case.title)
        ask = {
            "question": question,
            "context": gap_ask_context(
                case.title,
                f"A defect found on another detection rule while settling a gap: {what} Rollback: {undo}",
            ),
            "options": [
                {
                    "key": GAP_APPLY,
                    "label": "Apply the change",
                    "effect": "The change is made on the rule through its security platform (alert-only), read "
                    "back with its rollback.",
                },
                {
                    "key": GAP_ACCEPT_UNMET,
                    "label": "Accept the defect",
                    "effect": "The rule keeps its defect; recorded on the case, nothing changed.",
                },
                {"key": "declined", "label": "Declined", "effect": "The rule is not changed."},
            ],
            "recommendation": GAP_APPLY,
        }
        payload: dict[str, Any] = {
            "gate": PRODUCTION_CHANGE_GATE,
            "rule_id": rule_id,
            "root_cause": RULE_DEFECT,
            "change": what,
            "rollback": undo,
            "ctem_case_id": change["case_id"],
            "simulation_id": change.get("simulation_id"),
            "changes": [change],
        }
        body = [
            f"Production change on detection rule {rule_id}: {what}",
            f"Rollback: {undo}",
            f"Found on CTEM case {change['case_id']} while settling a gap; this rule has no gap of its own.",
            str(change.get("evidence") or ""),
        ]
        item = dict(
            await create_work_item(
                user_id=str(scope),
                title=decision_title,
                description="\n\n".join(b for b in body if b),
                owner_agent_id=agent_id,
                created_by_agent_id=agent_id,
                priority="high",
                correlation_key=rule_key,
                payload=payload,
                needs_human=True,
                ask=ask,
                dedupe=True,
                dedupe_by="key",
                writer=writer,
            )
            or {}
        )
        if not item.get("deduplicated"):
            return item
        stored = dict(item.get("payload") or {})
        changes, new = merge_rule_changes(stored.get("changes"), change)
        try:
            await update_work_item(
                str(item["id"]),
                user_id=str(scope),
                payload={**stored, "changes": changes},
                note=f"{'Joined' if new else 'Seen again'}: a defect of this rule, found on case {change['case_id']}: "
                f"{what} Rollback: {undo}",
                stamp_note=True,
                writer=writer,
            )
        except Exception:
            logger.warning("CTEM rule defect: decision %s not reconciled", item.get("id"), exc_info=True)
        item["joined"] = new
        return item

    async def _propose_control_change(
        db: AsyncSession,
        case: Any,
        gap_key: str,
        item_key: str,
        remediation: str,
        detail: dict[str, Any],
        prevention: dict[str, Any],
    ) -> str:
        """A ``no_response`` gap as one production change on an endpoint prevention control (#6052).

        The detection fired and no response action on its rule applies; the fix is a prevention control
        (an EDR indicator, a network block, an attack surface rule, a firewall block). It goes through the gate
        ``ctem.production_change`` of the fleet that owns the case, as a rule change does (#5530): when the
        gate does not wait nothing is filed and the answer says to apply it now; when it waits, one decision
        per control (:func:`production_change_control_key`) lists every case and technique needing it.
        """
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.cases import threat_package as ctem_threat_package
        from app.services.ctem.reporting import cases_view as view_of

        control_key = production_change_control_key(prevention)
        detail = {**detail, "prevention_change": prevention, "production_change_key": control_key}
        change: dict[str, Any] = {
            "case_id": str(case.id),
            "case_title": str(case.title or "")[:200],
            "gap": gap_key,
            "gap_item_key": item_key,
            "asset_id": detail.get("asset_id"),
            "technique": detail.get("technique"),
            "root_cause": "no_response",
            "inject_id": detail.get("inject_id"),
            "simulation_id": detail.get("simulation_id"),
            "missing": list(detail.get("missing") or []),
        }
        event = CtemCaseEventRow(
            case_id=case.id,
            actor=agent_id,
            kind=view_of.DETECTION_GAP_KIND,
            at=datetime.now(UTC),
            from_value=gap_key,
            to_value="no_response",
            reason=str(remediation or "").strip()[:1000] or None,
            evidence=json.dumps(detail, ensure_ascii=False),
        )
        db.add(event)
        await db.flush()
        waits, by, _level = await _gate_state(db, case, PRODUCTION_CHANGE_GATE)
        answer: dict[str, Any] = {
            "case_id": str(case.id),
            "gap": gap_key,
            "decision_key": item_key,
            "recorded": "detection_gap",
            "gate": PRODUCTION_CHANGE_GATE,
            "production_change_key": control_key,
            "prevention_change": prevention,
        }
        if not waits:
            ctem_threat_package.record_gate(
                db,
                case,
                key=PRODUCTION_CHANGE_GATE,
                outcome="passed_automatically",
                by=by,
                option=GAP_APPLY,
                actor=agent_id,
            )
            await db.commit()
            answer.update(
                decision_item_id=None,
                apply_now=True,
                note="The gate does not wait: apply the prevention control now through the member holding its "
                "platform, read it back (the indicator or policy exists, with its action and assignment), note "
                "the rollback on the case and create the re-test item. No person card.",
            )
            return _dump(answer)
        try:
            filed = await _file_control_change(control_key, prevention, change, case, remediation)
        except ValueError as exc:
            logger.info("CTEM case detection gap: prevention change decision refused: %s", exc)
            return (
                f"Error: the prevention control's production change decision was refused ({exc}). Nothing was "
                "changed; the same arguments fail again: fix them first."
            )
        item_id = str(filed.get("id") or "")
        detail["item_id"] = item_id or None
        event.evidence = json.dumps(detail, ensure_ascii=False)
        await db.commit()
        answer["decision_item_id"] = item_id
        if filed.get("deduplicated"):
            answer["deduplicated"] = True
            answer["joined"] = bool(filed.get("joined"))
        return _dump(answer)

    async def _file_control_change(
        control_key: str, prevention: dict[str, Any], change: dict[str, Any], case: Any, remediation: str
    ) -> dict[str, Any]:
        """The one ``ctem.production_change`` decision of a prevention control, created or joined (#6052).

        ``ValueError`` when the item is refused as written. A control that already waits on its change
        gets this gap reconciled into the decision's ``changes`` and a note, never a second card.
        """
        from app.services.company_managed_writes import agent_writer
        from app.services.work_item import create_work_item, update_work_item

        writer = agent_writer(is_company_managed=False, agent_id=agent_id)
        decision_title, description, payload, ask = control_change_decision(prevention, change, case.title, remediation)
        item = dict(
            await create_work_item(
                user_id=str(scope),
                title=decision_title,
                description=description,
                owner_agent_id=agent_id,
                created_by_agent_id=agent_id,
                priority="high",
                correlation_key=control_key,
                payload=payload,
                needs_human=True,
                ask=ask,
                dedupe=True,
                dedupe_by="key",
                writer=writer,
            )
            or {}
        )
        if not item.get("deduplicated"):
            return item
        stored = dict(item.get("payload") or {})
        changes, new = merge_rule_changes(stored.get("changes"), change)
        try:
            await update_work_item(
                str(item["id"]),
                user_id=str(scope),
                payload={**stored, "changes": changes},
                note=f"{'Joined' if new else 'Seen again'}: case {change['case_id']}, gap {change['gap']}, "
                f"simulation {change.get('simulation_id') or 'unknown'}.",
                stamp_note=True,
                writer=writer,
            )
        except Exception:
            logger.warning("CTEM control change: decision %s not reconciled", item.get("id"), exc_info=True)
        else:
            if new:
                from app.services.work_item_case_decision_fold import absorb_joined_case

                await absorb_joined_case(item.get("id"), change.get("case_id"))
        item["joined"] = new
        return item

    def _incoherent_cause(root_cause: str, controls: list[str]) -> str:
        """Why the root cause contradicts the missing controls (#5025), empty when it does not.

        ``missing`` lists the controls whose expectation failed, so detection absent from it does
        not prove the detection fired (an inject that carried only a prevention expectation and was
        missed outright has the same ``missing``): a detection-absent cause is never refused on it.
        Detection named in ``missing`` does prove the detection failed, so ``no_response``, which
        says it fired, is refused there.
        """
        if root_cause == "no_response" and "detection" in controls:
            return (
                "root_cause no_response means the detection fired, but missing names detection: "
                f"use one of {', '.join(_DETECTION_ABSENT_CAUSES)} or unknown. Nothing was written."
            )
        return ""

    def _gap_identity(asset: str, technique: str, root_cause: str) -> str:
        from app.services.ctem.cases import case_facts

        return case_facts.detection_gap_key(asset, technique, root_cause)

    def _answered_gap_key(
        known: list[dict[str, Any]], named: str, inject: str, asset: str, technique: str = "", outcome: str = ""
    ) -> tuple[str, str]:
        """The key of the gap an answer is about (#4380) and why the answer is refused (#5535).

        The key named by technique and root cause when the case holds it; else the one gap whose
        sightings name this inject on this asset (and the technique when given), else a gap stored
        under the ``<inject>:<asset>`` key of before #4380. Several gaps matching is refused with
        the candidates, never one picked; a gap already holding this very outcome is refused too,
        so its history never takes a second answer no person gave. The key is empty when the case
        records no such gap.
        """
        from app.services.ctem.cases import case_facts

        by_key = {str(g.get("key") or ""): g for g in known}
        if named and named in by_key:
            return named, _already_answered(by_key[named], outcome)
        prefix = f"{asset}:{case_facts.normalised_technique(technique)}:" if technique else f"{asset}:"
        matches = [
            gap
            for gap in reversed(known)
            if str(gap.get("key") or "").startswith(prefix)
            and any(str((s or {}).get("inject_id") or "") == inject for s in gap.get("sightings") or [])
        ]
        if len(matches) > 1:
            listed = "; ".join(
                f"{g.get('key')} (technique {g.get('technique') or 'none'}, root_cause {g.get('root_cause')}, "
                f"{_answer_state(g)})"
                for g in matches
            )
            return "", (
                f"Inject {inject} on asset {asset} matches {len(matches)} detection gaps: {listed}. "
                "Pass the technique and root_cause of the gap the person answered. Nothing was written."
            )
        if matches:
            return str(matches[0].get("key") or ""), _already_answered(matches[0], outcome)
        legacy = f"{inject}:{asset}"
        if legacy in by_key:
            return legacy, _already_answered(by_key[legacy], outcome)
        return "", ""

    def _rule_not_read_back(gap: dict[str, Any], outcome: str, rule_id: str, evidence: str) -> str:
        """Why a Done on a rule gap is refused until the rule is read back in the EDR (#6045), empty if not.

        A ``no_rule`` or ``matching_defect`` gap is fixed by a new or changed detection rule: a person's
        Done is only their word, so the answer is recorded (and the re-test filed) once the desk read the
        rule back from the security platform and names it (``rule_id``) with what it read (``evidence``:
        exists, enabled, query matching the approved change). Else nothing is written and the gap stays
        open: a re-test would run against no rule, or against the old rule it replaces.
        """
        from app.services.work_item_case_decision_fold import APPLIED_GAP_OUTCOMES

        control = gap.get("prevention_change") if isinstance(gap.get("prevention_change"), dict) else None
        if str(gap.get("root_cause") or "") not in _RULE_READ_BACK_CAUSES and control is None:
            return ""
        if str(outcome or "").strip().lower() not in APPLIED_GAP_OUTCOMES:
            return ""
        if str(rule_id or "").strip() and str(evidence or "").strip():
            return ""
        if control is not None:
            # #6052: the prevention control is read back on its security platform before the re-test.
            return (
                f"Detection gap {gap.get('key')} (no_response) is fixed by a prevention control "
                f"({control.get('kind')}): read it back on its security platform first and answer again with "
                "rule_id (the indicator or policy id read back) and evidence (it exists with its action and "
                "assignment). Nothing was written: the gap stays open and no re-test is filed."
            )
        return (
            f"Detection gap {gap.get('key')} ({gap.get('root_cause')}) is fixed by a detection rule: read the new "
            "or changed rule back in the EDR first (list or get its custom detection rules) and answer again "
            "with rule_id (the rule read back) and evidence (exists, enabled, query matching the approved "
            "change). Nothing was written: the gap stays open and no re-test is filed. Rule not found or "
            "unchanged: put the card back to the person stating the rule was not found in the EDR, or file "
            "its production change."
        )

    def _answer_state(gap: dict[str, Any]) -> str:
        answer = gap.get("answer") or {}
        if not answer:
            return "unanswered"
        return f"answered {answer.get('outcome')} at {answer.get('at')}"

    def _already_answered(gap: dict[str, Any], outcome: str) -> str:
        """Why an answer is refused on a gap that already holds this outcome (#5535), empty if not."""
        answer = gap.get("answer") or {}
        if not answer or str(answer.get("outcome") or "") != outcome:
            return ""
        return (
            f"Detection gap {gap.get('key')} is already {_answer_state(gap)}: "
            "nothing was written. Pass the technique and root_cause of another gap if the person answered that one."
        )

    def _desk_gap_item_key(
        decision_key: str,
        gap_key: str,
        case_id: str,
        *,
        remediation: str = "",
        asset: str = "",
    ) -> str:
        """The correlation key of a gap's decision item (#4380), scoped to its case (#5206).

        A desk key (``openaev:detection-desk:gap:``, not the per-platform configuration key) is
        rewritten to the case and the gap's identity, whatever ids the caller appended, so every
        simulation of the same gap on the same case dedupes on one item, and another case with the
        same asset, technique and root cause files its own; any other key is the caller's own, kept.
        #5659: with a remediation the item is the fix (``<asset>:fix-<fingerprint>:<root cause>``), so the
        techniques of one asset sharing a root cause and a remediation are one card.
        """
        from app.agents.openaev_detection_desk import CONFIGURATION_PREFIX, REMEDIATION_PREFIX
        from app.services.ctem.cases.detection_gap_merge import case_gap_item_key, fix_fingerprint

        if decision_key.startswith(REMEDIATION_PREFIX) and not decision_key.startswith(CONFIGURATION_PREFIX):
            fix = fix_fingerprint(remediation) if asset and str(remediation or "").strip() else ""
            if fix:
                root = gap_key.rsplit(":", 1)[-1]
                return case_gap_item_key(case_id, f"{asset}:{fix}:{root}")
            return case_gap_item_key(case_id, gap_key)
        return decision_key[:200]

    def _fix_of_key(decision_key: str) -> str | None:
        """The fix fingerprint a gap item key carries (#5659), ``None`` for a per-technique key. Pure."""
        parts = str(decision_key or "").split(":")
        return next((p for p in parts if p.startswith("fix-")), None)

    async def _record_product_defect(
        db: AsyncSession,
        case: Any,
        root_cause: str,
        remediation: str,
        detail: dict[str, Any],
        evidence_text: str,
    ) -> str:
        """A collector miss proven by a direct read (#5659): detected with its source, one product defect event.

        The inject is recorded detected (``direct_detection``, its source named) and the miss is one
        ``product_defect`` event per root cause and simulation, each inject adding its technique to it:
        no decision item, no person card, and the case's detection figure counts the direct read.
        """
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.reporting import cases_view as view_of

        now = datetime.now(UTC)
        score, source = view_of.parse_collector_score(evidence_text)
        simulation = detail.get("simulation_id")
        evidence = {**detail, "root_cause": root_cause, "detected_by": source[:300]}
        if score is not None:
            evidence["collector_detected"], evidence["injects_total"] = score
        db.add(
            CtemCaseEventRow(
                case_id=case.id,
                actor=agent_id,
                kind=view_of.DIRECT_DETECTION_KIND,
                at=now,
                from_value=str(detail.get("inject_id") or "")[:200] or None,
                to_value="detected",
                reason=f"Detected, read from {source} (the collector did not attribute it)."[:1000],
                evidence=json.dumps(evidence, ensure_ascii=False),
            )
        )
        defect_key = view_of.product_defect_key(root_cause, simulation)
        db.add(
            CtemCaseEventRow(
                case_id=case.id,
                actor=agent_id,
                kind=view_of.PRODUCT_DEFECT_KIND,
                at=now,
                from_value=defect_key,
                to_value=root_cause,
                reason=str(remediation or "").strip()[:1000] or None,
                evidence=json.dumps(evidence, ensure_ascii=False),
            )
        )
        await db.commit()
        return _dump(
            {
                "case_id": str(case.id),
                "recorded": "product_defect",
                "product_defect": defect_key,
                "detected": True,
                "detected_by": source,
                "decision_item_id": None,
                "note": "The detection fired and the collector missed it: recorded detected with its source and as a "
                "product defect on the case. File no decision item for it.",
            }
        )

    async def _note_desk_gap(filed: dict[str, Any], detail: dict[str, Any], before: dict[str, Any] | None) -> bool:
        """A note on the gap's open decision item naming this simulation (#4380); whether it was written.

        The drafted rule is repeated only when it changed. #6542: while the card waits for its answer, a
        changed draft is also written in its payload, so the person reads the current rule; once answered,
        the rule fields never change. The write is refused when the item moved since it was read (an answer
        landing in between): the item is read again and the note rebuilt from what it holds.
        """
        from app.services.company_managed_writes import agent_writer
        from app.services.work_item import WorkItemMovedError, get_work_item, update_work_item

        item_id = str(filed.get("id"))
        current: dict[str, Any] | None = filed
        try:
            for _attempt in range(GAP_NOTE_ATTEMPTS):
                if current is None:
                    return False
                note, payload, card = _gap_note(current, detail, before)
                try:
                    await update_work_item(
                        item_id,
                        user_id=str(scope),
                        note=note,
                        stamp_note=True,
                        payload=payload,
                        expect_updated_at=current.get("updated_at") if payload is not None else None,
                        writer=agent_writer(is_company_managed=False, agent_id=agent_id),
                        **card,
                    )
                    return True
                except WorkItemMovedError:
                    current = await get_work_item(item_id, user_id=str(scope))
            logger.warning("CTEM case detection gap: item %s kept moving, note not written", item_id)
        except Exception:
            logger.warning("CTEM case detection gap: note on item %s not written", item_id, exc_info=True)
        return False

    def _gap_note(
        filed: dict[str, Any], detail: dict[str, Any], before: dict[str, Any] | None
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
        """The note, the payload and the card fields a new sighting writes on the gap item *filed*, as read."""
        from app.services.ctem.cases.detection_gap_merge import refresh_drafted_rule

        technique = f", technique {detail['technique']}" if detail.get("technique") else ""
        new_rule = False
        lines = [
            f"Seen again by simulation {detail.get('simulation_id') or 'unknown'}, "
            f"inject {detail.get('inject_id')}, asset {detail.get('asset_id')}{technique}."
        ]
        if detail.get("evidence"):
            lines.append(f"Evidence: {detail['evidence']}")
        payload = dict(filed.get("payload") or {}) if isinstance(filed.get("payload"), dict) else None
        rule = detail.get("rule_draft")
        changed = bool(rule and rule != (before or {}).get("rule_draft"))
        heading = "Drafted rule refreshed"
        if payload is not None and rule:
            if filed.get("needs_human") and str(filed.get("status") or "") not in ("done", "cancelled"):
                changed = new_rule = refresh_drafted_rule(payload, detail, filed.get("description"))
            else:
                # Compared on a copy: an answered card keeps the rule the person answered on.
                changed = changed and refresh_drafted_rule(dict(payload), detail, filed.get("description"))
                heading = "Rule drafted after the answer, not the one the person answered on"
        if changed:
            lines.append(f"{heading} ({detail.get('rule_language') or 'rule'}):\n{rule}")
        card: dict[str, Any] = {}
        if payload is not None:
            before_techniques = [str(v) for v in (payload.get("techniques") or []) if v]
            # #5659: a gap of the same fix adds its technique and inject to the one card.
            for name, value in (("techniques", detail.get("technique")), ("injects", detail.get("inject_id"))):
                listed = [str(v) for v in (payload.get(name) or []) if v]
                if value and str(value) not in listed:
                    listed.append(str(value))
                payload[name] = listed
            card = _refreshed_gap_card(filed, payload, detail, before_techniques, new_rule)
        return "\n".join(lines), payload, card

    def _refreshed_gap_card(
        filed: dict[str, Any], payload: dict[str, Any], detail: dict[str, Any], before: list[str], new_rule: bool
    ) -> dict[str, Any]:
        """The title and ask of a gap card a new technique joined (#5671), ``{}`` when nothing changes.

        The title lists the techniques and the "Done" effect names them, the question unchanged (the
        in-place ask update a waiting gate allows); a technique that came with another control is named
        as one "Done" does not cover. #7546: a waiting missing-rule card takes its current texts at every
        sighting (:func:`_refreshed_rule_card`).
        """
        from app.services.ctem.cases.detection_gap_merge import corrected_gap_ask, gap_card_title, gap_done_effect

        technique = str(detail.get("technique") or "").strip()
        if not technique or technique in before:
            return _refreshed_rule_card(filed, payload, detail, filed.get("ask"), new_rule)
        controls = dict(payload.get("controls") or {}) if isinstance(payload.get("controls"), dict) else {}
        controls.setdefault(technique, str(detail.get("control") or ""))
        payload["controls"] = controls
        out: dict[str, Any] = {}
        case_title = str(filed.get("title") or "").split(" on case: ", 1)[-1]
        if case_title:
            out["title"] = gap_card_title(case_title, payload.get("techniques"), payload.get("root_cause"))
        ask = filed.get("ask") if isinstance(filed.get("ask"), dict) else None
        if ask and filed.get("needs_human") and str(filed.get("status") or "") not in ("done", "cancelled"):
            effect = gap_done_effect(payload, payload.get("remediation"))
            options = [dict(o, effect=effect) if o.get("key") == "done" else o for o in ask.get("options") or []]
            # #6099: an undrafted no_response card keeps no Done that confirms a fix is made.
            out["ask"] = corrected_gap_ask({**ask, "options": options}, payload, payload.get("root_cause"))
            out.update(_refreshed_rule_card(filed, payload, detail, out["ask"], new_rule))
        return out

    def _refreshed_rule_card(
        filed: dict[str, Any], payload: dict[str, Any], detail: dict[str, Any], ask: Any, new_rule: bool
    ) -> dict[str, Any]:
        """The ask of a waiting missing-rule card after a new sighting (#7546), ``{}`` when it is unchanged.

        A card a person had to settle turns to ``deploy`` once a member can deploy the rule of every
        technique it lists. What ``deploy`` approves having changed (an option, a rule), the card is
        revised: an answer given on the one read before is refused.
        """
        from app.services.ctem.cases.detection_gap_merge import rule_gap_ask, undrafted_techniques

        if payload.get("root_cause") != "no_rule" or not isinstance(ask, dict):
            return {}
        if not filed.get("needs_human") or str(filed.get("status") or "") in ("done", "cancelled"):
            return {}
        deploy = detail.get("gate") == PRODUCTION_CHANGE_GATE and not undrafted_techniques(payload)
        fresh = rule_gap_ask(ask, payload, deploy=deploy, related=bool(detail.get("related_changes")))
        offers = any(o.get("key") == GAP_DEPLOY for o in fresh.get("options") or [] if isinstance(o, dict))
        if offers:
            payload["gate"] = PRODUCTION_CHANGE_GATE
        revised = offers and (new_rule or fresh.get("options") != (filed.get("ask") or {}).get("options"))
        if fresh == filed.get("ask") and not revised:
            return {}
        return {"ask": fresh, **({"revise_card": True} if revised else {})}

    def _gap_controls(missing: Any) -> tuple[list[str], list[str]]:
        """The gap's missing controls, known ones in order (#4384), and the unknown values named."""
        from app.services.ctem.reporting import cases_view as view_of

        values = [missing] if isinstance(missing, str) else list(missing or [])
        names = [str(v or "").strip().lower() for v in values if str(v or "").strip()]
        known = [n for n in dict.fromkeys(names) if n in view_of.GAP_CONTROLS]
        return known, [n for n in names if n not in view_of.GAP_CONTROLS]

    async def _accepted_on(
        db: AsyncSession,
        org_id: uuid.UUID,
        asset: str,
        technique: str,
        controls: list[str],
        *,
        case_id: uuid.UUID | None = None,
    ) -> list[dict[str, Any]]:
        """The active acceptances covering every missing control of the gap (#4384), empty when one is not.

        The case's own acceptances and those of every other case of the organization on the same
        asset and technique (a copy simulation recorded on a new case honours them too).
        """
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.ctem.scoping import case_history as ctem_case_history

        technique = str(technique or "").strip()
        if not controls or not technique:
            return []
        keys = [view_of.accepted_control_key(asset, technique, c) for c in controls]
        events = list(await store.accepted_control_events(db, organization_id=org_id, keys=keys))
        if case_id is not None:
            events += (await ctem_case_history.events_of(db, [case_id])).get(case_id, [])
        return view_of.accepted_residual(events, asset, technique, controls)

    def _residual_answer(case_id: str | None, gap_key: str, accepted: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "case_id": case_id,
            "gap": gap_key,
            "decision_item_id": None,
            "recorded": "accepted_residual",
            "accepted": [{k: a.get(k) for k in ("key", "reason", "by", "until")} for a in accepted],
            "note": "Every missing control of this gap is accepted as unmet: file no decision item for it.",
        }

    async def _residual_without_case(
        db: AsyncSession, org_id: uuid.UUID, asset: str, technique: str, controls: list[str]
    ) -> str | None:
        """The answer for a case-less gap a case accepted as unmet (#4384), ``None`` when none did.

        The acceptance is recorded as evidence on the newest case that accepted it.
        """
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of

        accepted = await _accepted_on(db, org_id, asset, technique, controls)
        if not accepted:
            return None
        keys = [a["key"] for a in accepted]
        rows = await store.accepted_control_events(db, organization_id=org_id, keys=keys)
        owner = rows[-1].case_id if rows else None
        gap_key = f"{asset}:{str(technique).strip()}"
        if owner is not None:
            db.add(
                CtemCaseEventRow(
                    case_id=owner,
                    actor=agent_id,
                    kind=view_of.ACCEPTED_RESIDUAL_KIND,
                    at=datetime.now(UTC),
                    from_value=gap_key[:300],
                    to_value=None,
                    evidence=json.dumps({"missing": controls, "accepted": keys}, ensure_ascii=False),
                )
            )
            await db.commit()
        return _dump(_residual_answer(str(owner) if owner else None, gap_key, accepted))

    async def _accept_controls(
        case_id: str, asset: str, technique: str, controls: list[str], reason: str, by: str, until: str
    ) -> str:
        """Record the controls a person accepted as unmet on one asset for one technique (#4384).

        Written from a person's decision only (a remediation decision whose option leaves a control
        as residual risk, or a gap card answered ``accepted``): ``by`` names that person, ``evidence``
        carries why. A later simulation's gap on the same controls files no decision item.
        """
        from app.core.database import async_session
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.reporting import cases_view as view_of

        if not str(case_id or "").strip() or not asset or not technique or not controls:
            return "accept needs case_id, asset_id, technique and missing (the controls accepted as unmet)."
        who, why = str(by or "").strip()[:200], str(reason or "").strip()[:1000]
        if not who or not why:
            return "accept records a person's decision: by names the person, evidence says why. Nothing was written."
        end: datetime | None = None
        if str(until or "").strip():
            try:
                end = datetime.fromisoformat(str(until).strip())
            except ValueError:
                return "until is an ISO-8601 date or time. Nothing was written."
            end = end if end.tzinfo else end.replace(tzinfo=UTC)
            if end <= datetime.now(UTC):
                return "until must be in the future. Nothing was written."
        wanted: uuid.UUID | None = None
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No case: no CTEM case is readable for this run."
                wanted = _uuid(case_id)
                if wanted is None:
                    wanted, why_not = await resolve_case_id(db, case_id, org_id)
                    if wanted is None:
                        return why_not
                shown = await _shown(db, wanted, org_id, vertical)
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id)
                refused = await _view_only(db, shown[1], vertical)
                if refused:
                    return refused
                case, now = shown[0], datetime.now(UTC)
                keys = []
                for control in controls:
                    key = view_of.accepted_control_key(asset, technique, control)
                    keys.append(key)
                    db.add(
                        CtemCaseEventRow(
                            case_id=case.id,
                            actor=agent_id,
                            kind=view_of.ACCEPTED_CONTROL_KIND,
                            at=now,
                            from_value=key,
                            to_value=end.isoformat() if end else None,
                            reason=why,
                            evidence=json.dumps(
                                {"asset_id": asset, "technique": technique.upper(), "control": control, "by": who},
                                ensure_ascii=False,
                            ),
                        )
                    )
                await db.commit()
                return _dump(
                    {
                        "case_id": str(case.id),
                        "recorded": "accepted_control",
                        "accepted": keys,
                        "until": end.isoformat() if end else None,
                    }
                )
        except Exception as exc:
            logger.warning("CTEM case accepted control failed", exc_info=True)
            return await _write_failed(exc, wanted, "the accepted control could not be recorded")

    async def _copied_scenario(db: AsyncSession, case: Any, simulation_id: str, turn: Turn) -> str | None:
        """The scenario *simulation_id* copies when *case* ran it in its validation (#4377), else ``None``."""
        from app.services.ctem.cases.case_delete import case_simulations

        if simulation_id in case_simulations(case):
            return None
        async with turn.away(db):
            scenario = await copy_sim.read_scenario(db, simulation_id)
        if not scenario:
            return None
        owners = await copy_sim.scenario_owners(db, scenario, organization_id=getattr(case, "organization_id", None))
        return scenario if any(c == case.id for c, _s in owners) else None

    def _simulation_mismatch(case: Any, case_id: str, simulation_id: str, provider: str | None = None) -> str:
        """Why *simulation_id* cannot record a gap on *case*, empty when it can (#3333).

        Checked only when the caller named both the case and the simulation: the
        simulation must be one the case records (a validation reference or an
        attack-path hop). A copy of the case's scenario launched outside its
        validation gate is not recorded: it is recorded first with
        record_ctem_case_validation, so the case's history shows what was run.
        #5026: a validation whose raw ``ref`` from *provider* is the simulation also counts,
        the rule ``case_ids_for_validation_ref`` applies on the path without a case id.
        A refusal lists the validation references the case holds, raw.
        """
        from app.services.ctem.cases.case_delete import case_simulations

        simulation = str(simulation_id or "").strip()
        if not simulation or not str(case_id or "").strip():
            return ""
        if simulation in case_simulations(case):
            return ""
        wanted = str(provider or "").strip()
        entries = [v for v in getattr(case, "validations", None) or [] if isinstance(v, dict)]
        if wanted and any(v.get("provider") == wanted and v.get("ref") == simulation for v in entries):
            return ""
        refs = [f"{v.get('provider') or '?'}/{v.get('kind') or '?'}/{v.get('ref')}" for v in entries if v.get("ref")]
        named = ", ".join(refs[:5]) if refs else "none"
        return (
            f"Simulation {simulation} is not a validation of case {case.id} "
            f"(the case records, provider/kind/ref: {named}). "
            "If it ran a copy of the case's validation scenario, record it on the case first with "
            "record_ctem_case_validation, then propose again; else pass the case this simulation validates. "
            "Nothing was written; the same arguments fail again."
        )

    async def _withdraw_desk_gap(filed: dict[str, Any] | None) -> str:
        """Cancel the decision item filed for a gap whose case write then failed (#3333).

        Answers the sentence added to the failure: empty when no new item was
        filed (none, or a deduplicated item that existed before this call, which
        is kept), else that it was withdrawn, or its id when the cancel failed too.
        """
        from app.services.company_managed_writes import agent_writer
        from app.services.work_item import complete_work_item

        item_id = str((filed or {}).get("id") or "")
        # A card folded into the case's open decision (#4950) answers that decision: never withdrawn.
        if not item_id or (filed or {}).get("deduplicated") or (filed or {}).get("folded_into"):
            return ""
        try:
            await complete_work_item(
                item_id,
                user_id=str(scope),
                result="Withdrawn: the detection gap could not be recorded on its CTEM case.",
                status="cancelled",
                writer=agent_writer(is_company_managed=False, agent_id=agent_id),
            )
        except Exception:
            logger.warning("CTEM case detection gap: decision item %s not withdrawn", item_id, exc_info=True)
            return f" Its decision item {item_id} was filed and could not be withdrawn: cancel it."
        return " Its decision item was withdrawn."

    async def _covering_fixes(
        db: AsyncSession, case: Any, technique: str, asset: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The case's fixes for a ``no_rule`` gap (#6043): those covering it, and those on its technique elsewhere.

        A fix is a deployed detection change (an ``applied_change`` event naming the technique) or a
        change a person approved in the case's Mobilize decision. Covering: same technique and a scope
        that takes in the gap's asset (tenant-wide or that asset). Related: same technique, another
        asset scope: the card names them and never recommends deploying the draft.
        """
        from app.services.ctem.cases import case_facts
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.ctem.scoping import case_history as ctem_case_history
        from app.services.work_item_case_decision_fold import approved_mobilize_changes

        if not case_facts.techniques_in(technique):
            return [], []
        events = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
        fixes = view_of.applied_detection_changes_of(events) + await approved_mobilize_changes(db, case.id)
        covered = view_of.covering_changes(fixes, technique, asset)
        related = [f for f in view_of.covering_changes(fixes, technique) if f not in covered]
        return covered, related

    def _fix_words(fix: dict[str, Any]) -> str:
        """One fix in words, no id (a card refuses ids): what it is, on which techniques and scope (#6043). Pure."""
        what = (
            "a change approved in the case's Mobilize decision"
            if fix.get("kind") == "approved"
            else f"a deployed {str(fix.get('kind') or 'change').replace('_', ' ')}"
            + (f" via {fix['integration']}" if fix.get("integration") else "")
        )
        scope = f"on {fix['asset']}" if fix.get("asset") else "tenant-wide"
        return f"{what} for {', '.join(fix.get('techniques') or [])} ({scope})"

    async def _record_covered_gap(
        db: AsyncSession,
        case: Any,
        gap_key: str,
        root_cause: str,
        remediation: str,
        detail: dict[str, Any],
        covered: list[dict[str, Any]],
        now: datetime,
    ) -> str:
        """A gap the case already fixed (#6043): its event linked to the fix and answered covered, no card."""
        from app.models.ctem_case import CtemCaseEvent as CtemCaseEventRow
        from app.services.ctem.reporting import cases_view as view_of

        words = "; ".join(_fix_words(c) for c in covered)
        for to_value, reason, evidence in (
            (root_cause, str(remediation or "").strip()[:1000] or None, json.dumps(detail, ensure_ascii=False)),
            (f"answered:{view_of.COVERED_OUTCOME}", f"covered by {words}"[:300], None),
        ):
            db.add(
                CtemCaseEventRow(
                    case_id=case.id,
                    actor=agent_id,
                    kind=view_of.DETECTION_GAP_KIND,
                    at=now,
                    from_value=gap_key,
                    to_value=to_value,
                    reason=reason,
                    evidence=evidence,
                )
            )
        await db.commit()
        return _dump(
            {
                "case_id": str(case.id),
                "gap": gap_key,
                "decision_item_id": None,
                "recorded": "covered",
                "covered_by": covered,
                "note": f"Covered by {words}: file no decision item and deploy no second rule. "
                "Re-test the gap against the change already deployed.",
            }
        )

    async def _file_desk_gap(
        case: Any, decision_key: str, root_cause: str, remediation: str, detail: dict[str, Any], recommendation: str
    ) -> dict[str, Any]:
        """The case-scoped decision of one gap: the caller's own item under its own key, carrying the case (#2393).

        The created (or deduplicated) item; ``ValueError`` when the item is refused as written.
        #6043: a change on the same technique elsewhere on the case (``detail['related_changes']``) is
        named on the card, which then recommends keeping it (``declined``), never deploying the draft.
        #7546: a ``no_rule`` card says the rule is not deployed yet; with *recommendation* ``deploy`` it is
        the gate's decision and offers ``deploy`` instead of Done.
        """

        from app.services.company_managed_writes import agent_writer
        from app.services.ctem.cases.detection_gap_merge import (
            corrected_gap_ask,
            gap_card_title,
            gap_deploy_effect,
            gap_done_effect,
            gap_recommendation,
            rule_gap_texts,
        )
        from app.services.work_item import create_work_item

        technique = detail.get("technique")
        card_fix = {
            "techniques": [t for t in [technique] if t],
            "control": detail.get("control"),
            "scope": detail.get("scope"),
            "controls": {technique: detail.get("control") or ""} if technique else {},
            # #5671: the "Done" effect is rebuilt from it when another technique joins the card.
            "remediation": str(remediation or "").strip()[:1000] or None,
        }
        fix = {
            "no_log": "Repair the missing log source?",
            "no_response": "Add a prevention or response action to the existing detection?",
        }.get(root_cause, "Fix this detection gap?")
        # #5671: "Done" names the control it applies, its scope and the techniques re-tested.
        options = [{"key": "done", "label": "Done", "effect": gap_done_effect(card_fix, remediation)}]
        deploy = recommendation == GAP_DEPLOY
        state_line = ""
        if root_cause == "no_rule":
            fix, state_line = rule_gap_texts(detail, deploy=deploy)
        if deploy:
            options = [{"key": GAP_DEPLOY, "label": "Deploy the rule", "effect": gap_deploy_effect(detail)}]
        controls = list(detail.get("missing") or [])
        if controls:
            # #5025: accepting the missing controls records them on the case (accepted_residual):
            # no re-test, and a later simulation of the same gap files no card.
            options.append(
                {
                    "key": GAP_ACCEPT_UNMET,
                    "label": "Accept as residual risk",
                    "effect": f"Accept the missing {' and '.join(controls)} as residual risk; recorded on the case, "
                    "no re-test.",
                }
            )
        related = [r for r in detail.get("related_changes") or [] if isinstance(r, dict)]
        related_line = (
            f"Already on this technique for the case: {'; '.join(_fix_words(r) for r in related)}. "
            "Keep it; deploy this draft only for what it does not cover."
            if related
            else ""
        )
        declined = (
            "Keep the change already on this technique; the gap stays open on the case, recorded."
            if related
            else "The gap stays open on the case, recorded."
        )
        options.append({"key": "declined", "label": "Declined", "effect": declined})
        keys = [o["key"] for o in options]
        # #6054: a no_response gap with no drafted control never recommends Done.
        wanted = gap_recommendation(root_cause, detail.get("control"), recommendation, keys)
        # #6099: a directly filed no_response card with no drafted control offers no Done either,
        # the same rule as the re-filed card (corrected_gap_ask).
        card_ask = corrected_gap_ask(
            {
                "question": fix,
                "options": options,
                # #6043: a fix already on the technique is never doubled on the card's recommendation.
                "recommendation": "declined" if related and wanted in ("done", GAP_DEPLOY) else wanted,
            },
            {**detail, "root_cause": root_cause},
            root_cause,
        )
        # #5531: whole sentences on the card, the whole readable remediation under "Full context".
        context = " ".join(t for t in (state_line, related_line, str(remediation or "").strip()) if t)
        ask = gap_ask(case.title, context, card_ask)
        body = [
            f"CTEM case {case.id}.",
            f"Root cause: {root_cause}.",
            state_line,
            related_line,
            str(remediation or "").strip(),
        ]
        if detail.get("rule_draft"):
            body.append(f"Drafted rule ({detail.get('rule_language') or 'rule'}):\n{detail['rule_draft']}")
        item = await create_work_item(
            user_id=str(scope),
            title=gap_card_title(case.title, card_fix["techniques"], root_cause),
            description="\n\n".join(b for b in body if b),
            owner_agent_id=agent_id,
            created_by_agent_id=agent_id,
            priority="high",
            correlation_key=decision_key,
            payload={
                "ctem_case_id": str(case.id),
                "simulation_id": detail.get("simulation_id"),
                "root_cause": root_cause,
                # #4380: the gap's identity, read by the upgrade merge of duplicate gap items.
                "asset_id": detail.get("asset_id"),
                "technique": detail.get("technique"),
                "inject_id": detail.get("inject_id"),
                # #5659: one card per fix: its techniques and injects, read by the merge and the case read.
                "fix": _fix_of_key(decision_key),
                "injects": [i for i in [detail.get("inject_id")] if i],
                **card_fix,
                # #6542: the exact rule the person approves, shown as the card's artifact and read by the deploy.
                **{name: detail.get(name) for name in ("rule_draft", "rule_language") if detail.get("rule_draft")},
                # #7546: this card is the gate's decision: only its answer deploys the rule.
                **({"gate": PRODUCTION_CHANGE_GATE} if deploy else {}),
            },
            needs_human=True,
            ask=ask,
            dedupe=True,
            dedupe_by="key",
            writer=agent_writer(is_company_managed=False, agent_id=agent_id),
        )
        return dict(item or {})

    async def _header_texts(only_needing: bool = True, limit: int = 20, offset: int = 0) -> str:
        """The header texts of the cases the acting person sees, open and closed (#5284)."""
        from app.core.database import async_session
        from app.services.ctem.cases import case_header_rewrite as header
        from app.services.ctem.cases import cases_store as store
        from app.services.ctem.reporting import cases_view as view_of
        from app.services.ctem.scoping import case_history as ctem_case_history

        page_size = max(1, min(int(limit or 20), 50))
        start = max(0, int(offset or 0))
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                if org_id is None or scope is None:
                    return "No organization is set up yet: there are no cases."
                cases = await store.list_cases(db, organization_id=org_id, vertical=vertical)
                try:
                    view = await view_of.viewer_view(db, str(scope), vertical, stale_ok=True)
                except view_of.ViewRebuildingError as exc:
                    return f"Not available yet: {exc} Nothing is wrong with the cases; do not guess them."
                seen = {row["id"] for row in view_of.list_for_viewer(cases, view, limit=len(cases) + 1, offset=0)[0]}
                visible = [c for c, _members in cases if str(c.id) in seen]
                history = await ctem_case_history.events_of(db, [c.id for c in visible])
                rows: list[dict[str, Any]] = []
                for case in visible:
                    timer = await header.armed_reminder(db, case.id)
                    texts = header.header_texts(case, history.get(case.id, []), timer.payload if timer else None)
                    if only_needing and not texts["needs_rewrite"]:
                        continue
                    rows.append({"id": str(case.id), "title": case.title, "state": case.state, **texts})
                page = rows[start : start + page_size]
                answer: dict[str, Any] = {"matched": len(rows), "cases": page}
                if start + page_size < len(rows):
                    answer["next_offset"] = start + page_size
                return _dump(answer)
        except Exception as exc:
            return case_read_failed(
                exc,
                "CTEM case header read failed",
                "Error: the cases could not be read right now. Say so; do not guess them.",
            )

    async def _rewrite_header(case_id: str = "", texts: dict[str, Any] | None = None) -> str:
        """Rewrite the header texts of one case, audited on its history (#5284)."""
        from app.core.database import async_session
        from app.services.ctem.cases import case_header_rewrite as header
        from app.services.ctem.scoping import case_history as ctem_case_history

        if not str(case_id or "").strip():
            return CASE_ID_HINT
        changes = {str(k): v for k, v in (texts or {}).items() if v is not None}
        refused = header.refusals(changes)
        if refused:
            return "Refused: " + " ".join(refused) + " Nothing was changed."
        try:
            async with async_session() as db:
                org_id, vertical = await _context(db)
                wanted = None
                if org_id and scope:
                    wanted, why = await write_case_id(db, case_id, org_id)
                    if wanted is None:
                        return why
                shown = await _shown(db, wanted, org_id, vertical, lock=True) if org_id and scope and wanted else None
                if shown is None:
                    return await missing_case_answer(db, case_id, wanted, org_id if scope else None)
                case, rows, _ = shown
                view_only = await _view_only(db, rows, vertical)
                if view_only:
                    return view_only
                events = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                outcome = await header.rewrite(db, case, events, changes, actor=agent_id)
                if outcome["changed"]:
                    await db.commit()
                timer = await header.armed_reminder(db, case.id)
                after = (await ctem_case_history.events_of(db, [case.id])).get(case.id, [])
                now_texts = header.header_texts(case, after, timer.payload if timer else None)
                return _dump({"id": str(case.id), "title": case.title, **outcome, **now_texts})
        except Exception:
            logger.warning("CTEM case header rewrite failed", exc_info=True)
            return "Error: the header texts could not be rewritten right now. Say so; nothing was changed."

    async def _find_owner(query: str = "") -> str:
        """The teams and people whose name holds *query* (#5399): the case page's owner picker reach.

        Readable by any CTEM operator, admin or not: the platform groups and the active people
        directory every signed-in person reads on the case page (#5246), never wider.
        """
        from app.core.database import async_session

        if len(query.strip()) < 2:
            return "query must hold at least 2 characters of a name or an email."
        if scope is None:
            return "No user: there is nobody to give a case to."
        try:
            async with async_session() as db:
                return _dump(await find_case_owners(db, query))
        except Exception:
            logger.warning("CTEM case owner search failed", exc_info=True)
            return "Error: the owner search failed right now. Say so; nothing was changed."

    executor = CallableToolExecutor()
    executor.register("list_ctem_case_header_texts", _header_texts)
    executor.register("rewrite_ctem_case_header_texts", _rewrite_header)
    executor.register("record_ctem_case_detection_gap", warns_on_other_rule(_detection_gap))
    executor.register("bulk_update_ctem_cases", _bulk_update)
    executor.register("rescope_ctem_cases", _rescope)
    executor.register("merge_ctem_cases", _merge)
    executor.register("delete_ctem_cases", _delete)
    executor.register("clone_ctem_case", _clone)
    executor.register("list_ctem_cases", _list)
    executor.register("get_ctem_case", _get)
    executor.register("create_ctem_case", _create)
    executor.register("update_ctem_case", _update)
    executor.register("record_ctem_case_validation", _validation)
    executor.register("record_ctem_case_ticket", _ticket)
    executor.register("decide_ctem_case_remediation", _remediation)
    executor.register("sync_ctem_case_ticket", _sync_ticket)
    executor.register("find_ctem_case_owner", _find_owner)
    state_enum = {"type": "string", "enum": list(_STATES)}
    definitions = [
        ToolDefinition(
            name="list_ctem_cases",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "CTEM cases you can see, top priority first. matched: the filtered total; counts by state: "
                "narrowed by asset only. Null count: unknown (aggregates_reason); scope.hidden_cases: refused; "
                "scope.unjudged_cases: unreadable (scope.view)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "state": state_enum,
                    "priority": {"type": "string", "enum": list(CASE_PRIORITIES)},
                    "owner_user_id": {"type": "string"},
                    "owner_group_id": {"type": "string", "description": "Owning team."},
                    "asset": {
                        "type": "string",
                        "description": "Name or inventory id. listed_by_check: only a check names it.",
                    },
                    "signal_type": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(_SIGNAL_TYPE_VALUES)},
                        "description": "Signal paths (OR); none: no signal.",
                    },
                    "state_since_from": {
                        "type": "string",
                        "description": "ISO-8601: entered its state since. left_out_undated: cases with no date.",
                    },
                    "resolution_kind": {"type": "string", "enum": list(RESOLUTION_KINDS)},
                    "remediation_kind": {"type": "string"},
                    "sort": {"type": "string", "enum": list(CASE_SORTS), "description": "state_since: latest first."},
                    "compact": {"type": "boolean", "description": "id, title, state, state_since, resolution_kind."},
                    "fields": {"type": "array", "items": {"type": "string"}, "description": "Keys to keep."},
                    "limit": {"type": "integer", "description": "Default 20, max 50."},
                    "offset": {"type": "integer"},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_ctem_case",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "One CTEM case: fix, member issues, assets, primary assets, latest "
                "history. Null count: unknown for you. asset_id is the inventory id; source_ids[].external_id "
                "the product's."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string", "description": "Id or its 8+ char prefix."},
                    "issues_offset": {"type": "integer", "description": "From issues_next_offset."},
                    "issues_limit": {"type": "integer", "description": "1 to 100 (default 100)."},
                    "issue_fields": {
                        "type": "string",
                        "enum": list(_ISSUE_FIELDS),
                        "description": "compact: id, name, CVE, scores.",
                    },
                    "history_offset": {
                        "type": "integer",
                        "description": "History alone, from history_next_offset.",
                    },
                    "history_limit": {"type": "integer", "description": "1 to 100 (default 20)."},
                    "history_kind": {"type": "string", "description": "E.g. applied_change."},
                    "history_id": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="create_ctem_case",
            effects=Effects.ADDS,
            description=(
                "Split open issues (get_ctem_case source:external_id) into a manual case; it inherits "
                "the context they agree on."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "issue_ids": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                    "inherit": {"type": "boolean"},
                },
                "required": ["title", "issue_ids"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="update_ctem_case",
            effects=Effects.CHANGES,
            description=(
                "Change a CTEM case; applied_change: gate ctem.production_change. "
                "Needs: resolved evidence (no re-test: fleet level or decision_item_id), reopen reason, dismissed a person, accepted_risk decision_item_id. "
                "Owner: a person or a team (find_ctem_case_owner). reason, evidence <=2000. Busy: retry."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "state": state_enum,
                    "decision_item_id": {"type": "string"},
                    # #6126: a reason alone without reason_by is answered in unchanged_why (REASON_BY_NEEDED).
                    "reason_by": {"type": "string"},
                    "owner_user_id": {"type": "string"},
                    "owner_group_id": {"type": "string"},
                    "due_at": {
                        "type": "string",
                        "description": "ISO-8601; UTC if no offset. It then stays when the SLA moves",
                    },
                    "reason": {"type": "string"},
                    "evidence": {"type": "string"},
                    "note": {"type": "string"},
                    "relevance": {"type": "object"},
                    "exposure_read": {"type": "object"},
                    "resolution_kind": {
                        "type": "string",
                        "description": "resolved: not_relevant = out of scope",
                    },
                    "exploitation": {
                        "type": "array",
                        "description": "Per asset, techniques in order",
                        "items": {
                            "type": "object",
                            "properties": {
                                "risk_scenario_id": {"type": "string"},
                                "asset": {"type": "string"},
                                "exposure": {"type": "string", "enum": ["internet_facing", "internal", "unknown"]},
                                "techniques": {"type": "array", "items": {"type": "string"}},
                                "reading": {"type": "string"},
                            },
                            "required": ["asset", "techniques"],
                        },
                    },
                    "attack_path": {
                        "type": "object",
                        "description": "From get_opencrq_attack_path_reach; replaces",
                        "properties": {
                            "origin": {"type": "object"},
                            "hops": {"type": "array", "items": {"type": "object"}},
                            "reached": {"type": "array", "items": {"type": "object"}},
                            "primary": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["origin"],
                    },
                    "gate": {
                        "type": "object",
                        "description": "Catalog gate outcome; by: level|pin if auto",
                        "properties": {
                            "key": {"type": "string"},
                            "outcome": {"type": "string", "enum": ["passed_automatically", "waited", "answered"]},
                            "by": {"type": "string"},
                            "option": {"type": "string"},
                            "work_item_id": {"type": "string"},
                        },
                        "required": ["key", "outcome"],
                    },
                    "treatment_plan": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "url": {"type": "string"},
                        },
                        "required": ["id"],
                    },
                    "threat_package": {
                        "type": "object",
                        "description": "After analyst approval",
                        "properties": {
                            "grouping_id": {"type": "string"},
                            "name": {"type": "string"},
                            "url": {"type": "string"},
                            "coverage_id": {"type": "string"},
                        },
                        "required": ["grouping_id"],
                    },
                    "scenario": {
                        "type": "object",
                        "description": (
                            "scenario_id, name, url, techniques_total/_playable, playable_tests, "
                            "incompatible_/missing_/disabled_techniques (ids, or {id, reason}; safety-disabled "
                            "is never missing), incompatible_reason, unsafe_steps, completion_ran"
                        ),
                    },
                    "applied_change": {
                        "type": "object",
                        "description": "Fix pushed by an integration",
                        "properties": {
                            "integration": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["ioc_prevention", "detection_rule", "configuration", "control_restored"],
                            },
                            "pushed": {"type": "string"},
                            "ids": {"type": "array", "items": {"type": "string"}},
                            "replaces": {"type": "array", "items": {"type": "string"}},
                            "rollback": {"type": "string"},
                        },
                        "required": ["integration", "kind", "pushed", "ids", "rollback"],
                    },
                    "risk": {
                        "type": "object",
                        "description": (
                            "Loss: stage (priced|planned|repriced), scenario_id, plan_id, currency, "
                            "expected_loss_before/after, sources"
                        ),
                    },
                    "evidence_request": {
                        "type": "object",
                        "description": "Fact to confirm; none: unread",
                        "properties": {
                            "what": {"type": "string"},
                            "id": {"type": "string"},
                            "assets": {
                                "type": "string",
                                "description": "Host names only, comma-separated",
                            },
                            "status": {"type": "string", "enum": ["open", "answered"]},
                            "reader": {"type": "string", "enum": ["person", "agent", "none"]},
                            "agent": {"type": "string"},
                            "next_try_at": {"type": "string"},
                            "sources": {"type": "string"},
                            "remediation": {"type": "string"},
                        },
                    },
                    "request_loop": {
                        "type": "boolean",
                        "description": "Needs reason",
                    },
                    "expected_state": {"type": "string", "description": "Refused if state moved"},
                    # #7456
                    "signals_read": {"type": "string", "description": "As read; names what joined since"},
                    "title": {
                        "type": "string",
                        "description": "A final 'on 9 devices' is the whole case, auto-updated",
                    },
                    "side_findings": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "subject (ONE exact name: device, repo, IP, full sign-in name),subject_kind,"
                        "trigger_path,source,evidence {title: the finding, assets: if several, primary_assets},cves,"
                        "fixed_version,running_version read on it (else version_basis:inferred); one each if versions differ",
                    },
                    "cves": {"type": "array", "description": "Advisory CVEs: cve,basis,source,product,fixed_version"},
                    "priority": {"type": "string", "description": "P1-P3; needs reason"},
                    # The run of a check a person asked for (#7377): its prompt and the refusals name the fields.
                    "check_result": {"type": "object"},
                },
                "required": ["case_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="record_ctem_case_validation",
            effects=Effects.ASKS,
            description=(
                "Record a check: passed or not_exposed resolves (mitigation_only: mitigated) "
                "unless inconclusive or it omits an exposed device; failed reopens."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "provider": {"type": "string"},
                    "ref": {"type": "string"},
                    "source": {"type": "object", "description": "{platform,type,id,url}"},
                    "result": {"type": "string", "enum": ["passed", "not_exposed", "failed", "pending"]},
                    "kind": {"type": "string", "description": "retest (default) or validation."},
                    "mitigation_only": {"type": "boolean"},
                    "note": {"type": "string", "maxLength": VALIDATION_NOTE_MAX},
                    "not_tested": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ids with no step.",
                    },
                    "evidence_type": {
                        "type": "string",
                        "enum": ["remediation", "validation", "exposure"],
                        "description": (
                            "remediation: endpoints at/above the fixed build; validation: a test, "
                            "never resolves a patch; exposure: a weakness confirmed (failed). "
                            "Observation confirmed, no weakness: not_exposed + validation."
                        ),
                    },
                    "conclusive": {
                        "type": "boolean",
                        "description": ("Proves its claim; stale passive reads never do."),
                    },
                    "run_order": {"type": "array", "items": {"type": "string"}},
                    "running_versions": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "[{asset,product,version}]",
                    },
                    "scope": {
                        "type": "object",
                        "description": "{kind:case_assets|default|sample|custom,assets,label}",
                    },
                    "control": {"type": "object", "description": "Port check {target, answered, source}"},
                    "source_mode": {
                        "type": "string",
                        "enum": ["active", "passive"],
                        "description": "Inventory/telemetry: passive + observed_at",
                    },
                    "observed_at": {"type": "string"},
                    "weakness": {"type": "boolean", "description": "false: no weakness; failed refused"},
                    "signals_read": {"type": "string"},
                },
                "required": ["case_id", "provider", "ref", "result"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="record_ctem_case_ticket",
            effects=Effects.ASKS,
            description=("Write a remediation ticket reference on a CTEM case; never changes its state."),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "integration": {"type": "string", "description": "Provider key or id."},
                    "key": {"type": "string", "description": "Key or number."},
                    "url": {"type": "string"},
                    "status": {"type": "string", "enum": ["open", "in_progress", "done", "cancelled"]},
                },
                "required": ["case_id", "integration", "key"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="decide_ctem_case_remediation",
            effects=Effects.ASKS,
            description=(
                "CTEM remediation decision (gate ctem.remediation.decision); waits per gate, "
                "threshold, tenant_wide, irreversible or preconditions."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "options": {
                        "type": "array",
                        "maxItems": _rd.MAX_OPTIONS,
                        "description": f"Figures as read; effect max {_MAX_EFFECT_CHARS} chars.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string"},
                                "label": _option_text("label"),
                                "cost": {"type": "number"},
                                "expected_loss_before": {"type": "number"},
                                "expected_loss_after": {"type": "number"},
                                "residual_risk": _option_text("residual_risk"),
                                "time_to_apply": _option_text("time_to_apply"),
                                "runbook": {
                                    **_option_text("runbook"),
                                    "description": "Who fixes how; on the card.",
                                },
                                "accepted_until": {
                                    "type": "string",
                                    "description": "Accept option: end day its label names, or none.",
                                },
                                "preapproved": {"type": "boolean"},
                                "tenant_wide": {"type": "boolean"},
                                "irreversible": {"type": "boolean"},
                                "preconditions": {
                                    "type": "array",
                                    "maxItems": _rd.MAX_PRECONDITIONS,
                                    "items": {"type": "string", "maxLength": _rd.PRECONDITION_LIMIT},
                                },
                                "sources": {
                                    "type": "object",
                                    "description": "Figure to its what-if or plan; expected_loss: one source.",
                                    "additionalProperties": {"type": "string", "maxLength": _rd.SOURCE_LIMIT},
                                },
                                "version_source": {
                                    "type": "string",
                                    "description": "For a version not on the case.",
                                },
                                "not_priced_reason": _option_text("not_priced_reason"),
                            },
                            "required": ["key", "label"],
                        },
                    },
                    "recommendation": {"type": "string", "description": "An option key."},
                    "summary": {
                        "type": "string",
                        "maxLength": _rd.SUMMARY_LIMIT,
                        "description": (
                            "In plain words: what was observed (source, passive or active, when), what "
                            "validation proved, why decide now."
                        ),
                    },
                    "currency": {"type": "string"},
                    "answered_by": {"type": "string"},
                    "answered_option": {"type": "string", "description": "Key a person chose."},
                },
                "required": ["case_id", "options", "recommendation", "summary"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="sync_ctem_case_ticket",
            effects=Effects.CHANGES,
            description=(
                "Create (Mobilize gate), sync, relink, detach, move or adopt a CTEM ticket. "
                "relink_key (key or owner/repo#N) follows a live ticket; recreate replaces it. "
                "decision_item_id: the approving Mobilize answer."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "create": {"type": "boolean"},
                    "relink_key": {"type": "string"},
                    "recreate": {"type": "boolean"},
                    "detach": {"type": "boolean"},
                    "move_to": {"type": "string"},
                    "adopt_url": {"type": "string"},
                    "steps": {"type": "array", "items": {"type": "string"}},
                    "decision_item_id": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="bulk_update_ctem_cases",
            effects=Effects.CHANGES,
            description=(
                "One change (state+reason, person or team owner, due, note) to 1-200 CTEM cases as "
                "update_ctem_case. Answers updated, failed, unchanged, pending (150 s budget: resend); close <=100 per call."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_ids": {"type": "array", "items": {"type": "string"}},
                    "state": state_enum,
                    "owner_user_id": {"type": "string"},
                    "owner_group_id": {"type": "string"},
                    "due_at": {"type": "string"},
                    "reason": {"type": "string"},
                    "evidence": {"type": "string"},
                    "note": {"type": "string"},
                    "resolution_kind": {"type": "string"},
                    "signals_read": {"type": "object", "description": "{case id: value}"},
                },
                "required": ["case_ids"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="merge_ctem_cases",
            effects=Effects.CHANGES,
            description=(
                "Merge duplicate cases into target_id (held, else oldest): keeps state, owner, verdict; takes "
                "keys, history, priority unless not affected; never reopens."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "case_ids": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
                "required": ["target_id", "case_ids"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="delete_ctem_cases",
            effects=Effects.DELETES,
            description=(
                "Admin: delete CTEM cases by id or filter; cancels items and timers, signals back to the "
                "gate (still matching: reopens, merge duplicates). dry_run (default true) lists."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_ids": {"type": "array", "items": {"type": "string"}},
                    "states": {"type": "array", "items": state_enum},
                    "opened_by": {"type": "string", "enum": ["legacy", "signal", "split"]},
                    "reason": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="clone_ctem_case",
            effects=Effects.ADDS,
            description="Admin: demo copy of a CTEM case and history, off the loop.",
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "title": {"type": "string"},
                    "reset_to_gate": {"enum": ["scoping", "mobilize", "validation"]},
                },
                "required": ["case_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="record_ctem_case_detection_gap",
            effects=Effects.ASKS,
            description=(
                "Case gap: propose, answer (done/declined/deferred), accept unmet; "
                "no_response+rule_id or +prevention_change: one change per rule or control; "
                "rule_change: another rule's defect."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["propose", "answer", "accept", "rule_change"]},
                    "case_id": {"type": "string"},
                    "decision_key": {"type": "string"},
                    "validation_provider": {"type": "string"},
                    "simulation_id": {"type": "string"},
                    "inject_id": {"type": "string"},
                    "asset_id": {"type": "string"},
                    "technique": {"type": "string"},
                    "root_cause": {"type": "string", "enum": list(_GAP_ROOT_CAUSES)},
                    "remediation": {"type": "string"},
                    "evidence": {"type": "string"},
                    "rule_draft": {"type": "string"},
                    "rule_language": {"type": "string"},
                    "recommendation": {"type": "string", "enum": ["done", GAP_DEPLOY, GAP_ACCEPT_UNMET, "declined"]},
                    "outcome": {"type": "string"},
                    "by": {"type": "string"},
                    "missing": {"type": "array"},
                    "until": {"type": "string"},
                    "rule_id": {"type": "string"},
                    "response_action": {"type": "string"},
                    "rollback": {"type": "string"},
                    "control": {"type": "string"},
                    "control_scope": {"type": "string"},
                    "prevention_change": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": list(PREVENTION_CONTROL_KINDS)},
                            "values": {"type": "array"},
                        },
                    },
                },
                "required": ["asset_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="rescope_ctem_cases",
            effects=Effects.ASKS,
            description=(
                "Admin: re-decide open cases on today's inventory; a stale_asset case seen again or a "
                "surface_drift case now declared closes not_relevant. dry_run default true; next_cursor pages."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "trigger_path": {"type": "array", "items": {"type": "string"}},
                    "states": {"type": "array", "items": {"type": "string"}},
                    "case_ids": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                    "cursor": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="list_ctem_case_header_texts",
            effects=Effects.READ,
            answers_data=True,
            description="Header texts of every case and needs_rewrite: fields with an id or loop step.",
            input_schema={
                "type": "object",
                "properties": {
                    "only_needing": {"type": "boolean"},
                    "limit": {"type": "integer"},
                    "offset": {"type": "integer"},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="rewrite_ctem_case_header_texts",
            effects=Effects.ASKS,
            description="Rewrite one case's header texts in plain words (no id, tool name, loop step); audited.",
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "texts": {
                        "type": "object",
                        "description": "product_label, threat_package_name, evidence_read, next_check_action: 200 chars max.",
                    },
                },
                "required": ["case_id", "texts"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="find_ctem_case_owner",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "Groups and people a CTEM case can be given to, by name or email (2+ chars): owner_group_id "
                "or owner_user_id for update_ctem_case."
            ),
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            source=_SOURCE,
        ),
    ]
    # The accepted risks are the precedents of a case's decision (#6744): their reads and the update come with it.
    risk_defs, risk_exec = build_accepted_risk_tools(user_id=user_id, agent_id=agent_id)
    for name in LOOP_TOOL_NAMES:
        executor.register(name, risk_exec.handler(name))  # type: ignore[arg-type]
    definitions += [dataclasses.replace(d, source=_SOURCE) for d in risk_defs if d.name in LOOP_TOOL_NAMES]
    # The re-test on the platform that raised a finding (#6849).
    retest_defs, retest_exec = build_retest_tools(user_id=user_id, agent_id=agent_id)
    executor.register(RETEST_TOOL, retest_exec.handler(RETEST_TOOL))  # type: ignore[arg-type]
    definitions += retest_defs
    return definitions, executor
