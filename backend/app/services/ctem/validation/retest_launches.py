# SPDX-License-Identifier: Apache-2.0

"""One launch approval per scenario and asset for the detection desk's re-tests (#4386).

A person who answers "done" on N detection gaps of one host used to receive N
launch approvals, one per re-test item, each asking to re-run the same
simulation on the same host. What a person approves is one run of one
scenario on one asset, so that is the approval's identity:

- a re-test launch approval is keyed ``openaev:detection-desk:launch:<scenario id>:<asset id>``
  (:func:`scenario_asset_of`); a weekly plan launch keyed by the scenario alone is
  left as it is;
- :func:`join_open_launch`: called where the item is written
  (``work_item.create_work_item``): a re-test filed while an approval with the same
  key still waits for its person joins it (its re-test, gap and inject ids are added to
  the payload, a line to the description, what the run launches to the card) and no second
  card is written. An approval already answered no longer waits, so a gap
  answered after it files a new one;
- the card a join changed carries a higher ``ask.revision`` (#7131): an answer given on
  the card as it was before the join is refused, so nobody approves a test they were not shown;
- :func:`fold_open_launches`: the background twin, idempotent like
  ``decision_groups.consolidate``: open approvals of one owner sharing a key
  (written before this fix) fold into the oldest, the others cancelled with a
  result naming it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.openaev_detection_desk import LAUNCH_PREFIX
from app.services.ctem.validation import copy_simulation as copies
from app.services.decision_ask import (
    MAX_CONTEXT_CHARS,
    REVISION_FIELD,
    card_revision,
    fit,
    full_context,
    shown_text,
    with_full_context,
)

#: The payload lists a launch approval carries: the re-test items and the gaps one run re-tests.
COVERED_LISTS: tuple[str, ...] = ("retest_ids", "gap_keys")
#: A single id an agent may write instead of the list, and the list it goes to.
_SINGULAR: dict[str, str] = {"retest_id": "retest_ids", "gap_key": "gap_keys"}
#: The payload lists a launch approval names its injects in (#5684).
INJECT_LISTS: tuple[str, ...] = ("inject_ids", "approved_inject_ids")
#: The injects named so far by an approval that also covers a re-test naming none (#7131). A launch without
#: ``inject_ids`` runs the whole scenario, so ``inject_ids`` stays unset there: the named few would launch
#: less than the re-tests listed.
NAMED_INJECTS_KEY = "named_inject_ids"
INJECTS_INCOMPLETE_KEY = "inject_list_incomplete"
#: What the platform ends the card's context with once re-tests joined: the added ones, the tests, the gaps.
_ADDED_LEAD = "Added to this approval: "
_UNLISTED_LINE = "At least one re-test does not list its tests, so the run may launch every test of the scenario."
_TESTS_LINE = r"The run launches \d+ tests?\."
_CARD_TAIL = re.compile(
    rf"\s*(?:{_ADDED_LEAD}.*|(?:(?:{_TESTS_LINE}|{re.escape(_UNLISTED_LINE)})\s*)?One run re-tests \d+ gaps\."
    rf"|{_TESTS_LINE}|{re.escape(_UNLISTED_LINE)})$",
    re.DOTALL,
)
#: Room the names of the added re-tests take on the card, and one name's.
_NAMES_CHARS = 360
_NAME_CHARS = 110
#: An id in a re-test's title: a person reads words, never an id.
_ID = re.compile(
    r"[(\[]?\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?=[a-f]*\d)[0-9a-f]{8,})\b[)\]]?",
    re.IGNORECASE,
)
#: The description line that records a joined re-test.
_JOINED_LEAD = "Also re-tests: "
_DESCRIPTION_CHARS = 20000
#: Most open launch approvals one :func:`fold_open_launches` pass reads.
FOLD_BATCH = 500
#: The result of an approval folded into the oldest one of its scenario and asset.
FOLDED_RESULT = "Folded into the launch approval {keeper} for the same scenario and asset (#4386)."


def scenario_asset_of(correlation_key: object) -> tuple[str, str] | None:
    """The scenario id and asset id of a re-test launch key, else ``None`` (pure)."""
    if not isinstance(correlation_key, str) or not correlation_key.startswith(LAUNCH_PREFIX):
        return None
    scenario, sep, asset = correlation_key[len(LAUNCH_PREFIX) :].partition(":")
    scenario, asset = scenario.strip(), asset.strip()
    if not sep or not scenario or not asset or ":" in asset:
        return None
    return scenario, asset


def skips_generic_dedupe(correlation_key: object, needs_human: object) -> bool:
    """Whether a filing skips the generic key dedupe of ``create_work_item`` (pure).

    A re-test launch approval is joined by :func:`join_open_launch`, which merges its ids into the
    approval still waiting; the generic dedupe would return that approval unchanged, or one already
    answered and still open, and the re-test would never be recorded on it.
    """
    return bool(needs_human) and scenario_asset_of(correlation_key) is not None


def covered(payload: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """The re-test and gap ids a payload names, its single ids included (pure)."""
    out: dict[str, list[str]] = {name: [] for name in COVERED_LISTS}
    if not isinstance(payload, Mapping):
        return out
    for name in COVERED_LISTS:
        value = payload.get(name)
        if isinstance(value, list | tuple):
            out[name] += [str(v) for v in value if v not in (None, "")]
    for single, name in _SINGULAR.items():
        value = payload.get(single)
        if value not in (None, ""):
            out[name].append(str(value))
    return {name: list(dict.fromkeys(ids)) for name, ids in out.items()}


def named_injects(payload: Mapping[str, Any] | None) -> list[str]:
    """The inject ids a launch approval names, in order, no duplicate (pure)."""
    if not isinstance(payload, Mapping):
        return []
    out: list[str] = []
    for name in INJECT_LISTS:
        value = payload.get(name)
        if isinstance(value, list | tuple):
            out += [str(v).strip() for v in value if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(out))


def partly_named_injects(payload: Mapping[str, Any] | None) -> list[str]:
    """The injects named by some re-tests of an approval that covers another naming none (pure)."""
    value = payload.get(NAMED_INJECTS_KEY) if isinstance(payload, Mapping) else None
    return [v for v in value if isinstance(v, str) and v] if isinstance(value, list | tuple) else []


def _repeats(kept: Mapping[str, Any] | None, joining: Mapping[str, Any] | None) -> bool:
    """Whether every re-test and gap *joining* names is already on *kept* (pure)."""
    have, more = covered(kept), covered(joining)
    return any(more.values()) and all(set(more[name]) <= set(have[name]) for name in COVERED_LISTS)


def _merge_injects(out: dict[str, Any], joining: Mapping[str, Any] | None) -> None:
    """Add the injects of *joining* to the approval payload *out*, never narrowing the launch (#7131).

    Both sides name their injects: each list name either side uses holds the union, ``inject_ids`` always,
    so a reader of one name misses no test. One side names none: a launch without ``inject_ids`` runs the
    whole scenario, which is what covers it, so no list is kept and what was named stays readable apart.
    """
    kept_named, joining_named = named_injects(out), named_injects(joining)
    union = list(
        dict.fromkeys(
            [*kept_named, *partly_named_injects(out), *joining_named, *partly_named_injects(joining)],
        )
    )
    if not union:
        return
    if kept_named and joining_named:
        for name in INJECT_LISTS:
            if name == INJECT_LISTS[0] or out.get(name) or (joining or {}).get(name):
                out[name] = list(union)
        return
    for name in INJECT_LISTS:
        out.pop(name, None)
    out[NAMED_INJECTS_KEY] = union
    out[INJECTS_INCOMPLETE_KEY] = True


def merged_payload(kept: Mapping[str, Any] | None, joining: Mapping[str, Any] | None) -> dict[str, Any]:
    """*kept* with the re-test, gap and inject ids of *joining* added, order kept, no duplicate (pure)."""
    out = dict(kept or {})
    if not _repeats(kept, joining) or named_injects(joining):
        # The same re-test filed again without its injects says nothing new about them.
        _merge_injects(out, joining)
    have, more = covered(kept), covered(joining)
    for name in COVERED_LISTS:
        ids = list(dict.fromkeys([*have[name], *more[name]]))
        if ids:
            out[name] = ids
    return out


def in_words(title: object) -> str:
    """A re-test's title as the card names it: one line, no id (pure)."""
    words = " ".join(_ID.sub("", str(title or "")).split()).rstrip(" .;:,-")
    return fit(words, _NAME_CHARS) if words else "another re-test"


def joined_titles(description: object) -> list[str]:
    """The re-tests that joined an approval, from the lines its description keeps, in order (pure)."""
    lines = str(description or "").splitlines()
    return list(dict.fromkeys(line[len(_JOINED_LEAD) :].strip() for line in lines if line.startswith(_JOINED_LEAD)))


def _added_line(titles: list[str]) -> str:
    """The added re-tests named within :data:`_NAMES_CHARS`, the rest counted (pure)."""
    named: list[str] = []
    for title in titles:
        words = in_words(title)
        if named and len("; ".join([*named, words])) > _NAMES_CHARS:
            break
        named.append(words)
    left = len(titles) - len(named)
    return f"{_ADDED_LEAD}{'; '.join(named)}{f'; and {left} more' if left else ''}."


def with_count(
    ask: Mapping[str, Any] | None, n: int, *, added: list[str] | None = None, tests: int | None = None
) -> dict[str, Any] | None:
    """The card with its context ending on what the one run covers (pure).

    *n* gaps, the re-tests *added* since it was filed, in words, and the number of *tests* the run
    launches (0: a re-test lists none; ``None``: not said). The agent's own text gives way within the
    card's cap and stays whole under "Full context".
    """
    if not isinstance(ask, Mapping):
        return None
    parts = [_added_line(added)] if added else []
    if tests is not None:
        parts.append(f"The run launches {tests} test{'s' if tests > 1 else ''}." if tests else _UNLISTED_LINE)
    if n > 1:
        parts.append(f"One run re-tests {n} gaps.")
    tail = " ".join(parts)
    whole = _CARD_TAIL.sub("", full_context(dict(ask)))
    room = MAX_CONTEXT_CHARS - (len(tail) + 1 if tail else 0)
    shown = fit(shown_text(whole), room)
    out = {**ask, "context": f"{shown} {tail}".strip()}
    return with_full_context(out, f"{whole} {tail}")


def covering_card(ask: Mapping[str, Any] | None, payload: Any, description: object) -> dict[str, Any] | None:
    """*ask* saying what the approval's *payload* covers once re-tests joined it (pure)."""
    ids = covered(payload)
    return with_count(
        ask,
        len(ids["retest_ids"]) or len(ids["gap_keys"]),
        added=joined_titles(description),
        tests=len(named_injects(payload)),
    )


def rewritten_card(
    before: Mapping[str, Any] | None, ask: Mapping[str, Any] | None, payload: Any, description: object
) -> Any:
    """A card its agent rewrote after a join: still says what the run covers, its revision kept (#7131). Pure.

    A card no re-test joined (revision 0) is the agent's own, unchanged. One widened otherwise keeps its revision alone.
    """
    revision = card_revision(before)
    if not revision or not isinstance(ask, Mapping):
        return ask
    if not any(covered(payload).values()):
        return {**ask, REVISION_FIELD: revision}
    return {**(covering_card(ask, payload, description) or {}), REVISION_FIELD: revision}


def _with_joined_line(description: object, title: str) -> str:
    """*description* recording the joined re-test on its own line, the lines before it kept at the cap (pure)."""
    text = str(description or "")
    kept = [line for line in text.splitlines() if not line.startswith(_JOINED_LEAD)]
    lines = "\n".join(f"{_JOINED_LEAD}{t}" for t in dict.fromkeys([*joined_titles(text), title]))
    lines = lines[-_DESCRIPTION_CHARS:]
    body = "\n".join(kept)[: max(_DESCRIPTION_CHARS - len(lines) - 1, 0)]
    return f"{body}\n{lines}".strip()


def _absorb(keeper: Any, title: str, payload: Mapping[str, Any] | None, now: datetime) -> None:
    """Write the joining re-test onto *keeper*: payload ids, a description line, what the card says it covers."""
    keeper.last_activity_at = now
    merged = merged_payload(keeper.payload, payload)
    if merged == dict(keeper.payload or {}) and _repeats(keeper.payload, payload):
        # The same re-test filed twice adds nothing.
        return
    keeper.payload = merged
    name = " ".join(title.split())[:300]
    if name and name != " ".join(str(keeper.title or "").split())[:300]:
        keeper.description = _with_joined_line(keeper.description, name)
    asked = covering_card(keeper.ask, merged, keeper.description)
    if asked is not None:
        # A card read before this join answers nothing: it did not show what was added.
        keeper.ask = {**asked, REVISION_FIELD: card_revision(keeper.ask) + 1}


def joined_answer(item: Mapping[str, Any]) -> str:
    """What ``create_work_item`` answers a re-test that joined the approval still waiting (#7131). Pure."""
    raw = item.get("payload")
    payload = raw if isinstance(raw, Mapping) else {}
    ids = covered(payload)
    lines = [
        f"Joined: this re-test is part of the launch approval **{item.get('title') or 'untitled'}** (id: "
        f"`{item['id']}`, status: {item.get('status') or 'unknown'}) that already waits for its person for the "
        "same scenario and asset. No second card was filed: one approval covers them all. Its payload now holds:",
        *(f"  - {name}: {', '.join(ids[name]) or 'none'}" for name in COVERED_LISTS),
    ]
    injects = named_injects(payload)
    if injects:
        lines.append(f"  - {INJECT_LISTS[0]}: {', '.join(injects)}")
    else:
        partly = partly_named_injects(payload)
        so_far = f" Named so far ({NAMED_INJECTS_KEY}): {', '.join(partly)}." if partly else ""
        lines.append(
            f"  - {INJECT_LISTS[0]}: not set, since at least one re-test names no inject; a launch without "
            f"{INJECT_LISTS[0]} runs the whole scenario, so no re-test is left out.{so_far}"
        )
    lines.append("Nothing to add by hand. Only check that the card's question covers every test of the run.")
    return "\n".join(lines)


async def _lock(db: AsyncSession, key: str) -> None:
    """Serialise the joins of one scenario and asset (PostgreSQL; other databases skip it)."""
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # a session double without a bind
        return
    if dialect != "postgresql":
        return
    from sqlalchemy import text as sql_text

    await db.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})


async def join_open_launch(
    db: AsyncSession,
    *,
    correlation_key: str,
    user_id: uuid.UUID | None,
    owner_agent_id: uuid.UUID | None,
    workspace_id: uuid.UUID | None,
    title: str,
    payload: Mapping[str, Any] | None,
    now: datetime,
) -> Any | None:
    """The open launch approval a re-test filed now joins, written; ``None`` to file a new one.

    Only an approval that still waits for its person is joined. The caller commits.
    """
    if scenario_asset_of(correlation_key) is None or owner_agent_id is None:
        return None
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    await _lock(db, correlation_key)
    scope = WorkItem.workspace_id == workspace_id if workspace_id is not None else WorkItem.workspace_id.is_(None)
    keeper = (
        await db.execute(
            select(WorkItem)
            .where(
                WorkItem.correlation_key == correlation_key,
                WorkItem.owner_agent_id == owner_agent_id,
                WorkItem.user_id == user_id,
                WorkItem.needs_human.is_(True),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                scope,
            )
            .order_by(WorkItem.created_at)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if keeper is None:
        return None
    _absorb(keeper, title, payload, now)
    return keeper


def scenario_of(correlation_key: object) -> str | None:
    """The scenario id of any desk launch key, the weekly scenario-only key included, else ``None`` (pure)."""
    if not isinstance(correlation_key, str) or not correlation_key.startswith(LAUNCH_PREFIX):
        return None
    return correlation_key[len(LAUNCH_PREFIX) :].partition(":")[0].strip() or None


async def case_launch_refusal(correlation_key: object, payload: Mapping[str, Any] | None) -> str | None:
    """#5684, #5685: why a desk launch approval can never run, else ``None``. Never raises.

    A launch of a case's own validation scenario is a case launch (#4934) and runs only the injects
    the case's re-run gate approved (#5431); a desk approval never widens that set. A card naming an
    inject outside it would spend a person's approval on a launch the guard refuses, so it is refused
    at filing with the case's own path: a re-run gate of the case scoped to those injects. A gate that
    approved no launch refuses every inject (#6101).
    """
    scenario = scenario_of(correlation_key)
    injects = named_injects(payload)
    if scenario is None or not injects:
        return None
    cases = await copies.launching_cases(scenario)
    if not cases:
        return None
    case_id = cases[0]
    nothing = await copies.nothing_approved_refusal(case_id, scenario, await copies.case_gate(case_id), injects)
    if nothing:
        return f"{nothing} Nothing was filed."
    approved = await copies.approved_injects(case_id)
    if approved is None:
        return None
    outside = [i for i in injects if i not in approved]
    if not outside:
        return None
    owner = await copies.case_gate_owner(case_id)
    return (
        f"Refused: scenario {scenario} is the validation scenario of CTEM case {case_id}, so its launch is a "
        f"case launch that runs only the injects the case's re-run gate approved ({', '.join(approved)}); "
        f"inject(s) {', '.join(outside)} are outside that set and a desk launch approval never widens it. "
        + copies.case_gate_request(case_id, scenario, outside, owner)
        + " Nothing was filed."
    )


async def fold_open_launches(db: AsyncSession, *, now: datetime | None = None, limit: int = FOLD_BATCH) -> int:
    """Fold the open launch approvals sharing owner, scenario and asset into the oldest; how many. Idempotent.

    A folded approval is cancelled (no card left, its result names the keeper)
    and its re-test, gap and inject ids move onto the keeper. The caller commits.

    The rows are read under their locks, so an answer given meanwhile is neither overwritten nor widened:
    a row being answered is left to the next pass. Folding does not ask the case's gate again; the
    launch-time guard refuses an inject the gate no longer approves.
    """
    from app.a2a.partner_scope import queued_partner_task
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key.like(f"{LAUNCH_PREFIX}%"),
                    WorkItem.needs_human.is_(True),
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                )
                .order_by(WorkItem.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    keepers: dict[tuple[str, str, str, str], Any] = {}
    folded = 0
    for item in rows:
        if scenario_asset_of(item.correlation_key) is None or item.owner_agent_id is None:
            continue
        if queued_partner_task(item.payload):
            # A partner's card runs within its limits: never folded with another.
            continue
        scope = (str(item.user_id), str(item.owner_agent_id), str(item.workspace_id), str(item.correlation_key))
        keeper = keepers.get(scope)
        if keeper is None:
            keepers[scope] = item
            continue
        _absorb(keeper, str(item.title or ""), item.payload, now)
        item.status = "cancelled"
        item.needs_human = False
        item.waits_for_user_id = None
        item.waits_for_group_ids = None
        item.completed_at = now
        item.result = FOLDED_RESULT.format(keeper=keeper.id)
        item.last_activity_at = now
        folded += 1
    return folded
