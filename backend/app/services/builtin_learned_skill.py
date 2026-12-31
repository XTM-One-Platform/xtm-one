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

"""The learned skill of a built-in agent (#914, slice 3).

Each built-in agent owns one customer skill, "<agent> learned for
<organization>": a company-managed :class:`AgentSkill` that belongs to the
customer layer (``services/builtin_customer_layer``), so the seed never
rewrites or deletes it (it carries no ``slug:`` and no ``builtin`` tag).

The agent writes durable lessons into it with the bounded tool
``record_learned_lesson`` (``services/builtin_tools/learned_skill.py``):
one section per topic, appended or revised, every change a
:class:`SkillVersion` whose commit message names the run. The skill is bound
to the agent and pinned ``always`` so each run reads it. An administrator
views, edits, freezes (tag :data:`FROZEN_TAG`) or clears it from the skill
page, and reverts a lesson with the existing skill rollback.

CTEM agents also share one organization skill, "CTEM operator decisions for
<organization>" (tag :data:`OPERATOR_DECISIONS_TAG`): the standing decisions a
person states about how the organization runs its loop ("next time, stop
proposing X"), written with ``scope="organization"`` and bound pinned to every
CTEM agent (a seeded CTEM built-in, or a home member of a CTEM fleet: a seeded
one or a fork whose ``forked_from`` names one; never a tag or a tool group a
person can set), so the member that ranks or words an
action reads what the orchestrator was told. A decision leaves it only because a
person withdrew or changed it, never to make room (#6718): it has its own, larger
limit, no answer asks the agent to shorten or drop a decision, and a revise or
remove answers the text it replaced.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Tag keying the learned skill of an agent: ``learned-for-agent:<agent id>``.
AGENT_TAG_PREFIX = "learned-for-agent:"
#: Tag every learned skill carries, for listing.
LEARNED_TAG = "learned"
#: An administrator sets it to stop the agent writing.
FROZEN_TAG = "learned-frozen"
#: Upper bound of the whole body of an agent's own skill.
LEARNED_SKILL_MAX_CHARS = 12000
#: Upper bound of one lesson section of an agent's own skill.
SECTION_MAX_CHARS = 1500
#: Upper bound of the whole operator-decisions skill, about 6,000 tokens in every CTEM prompt (#6718).
OPERATOR_DECISIONS_MAX_CHARS = 24000
#: Upper bound of one decision section, so a decision grows without dropping words (#6718).
DECISION_SECTION_MAX_CHARS = 6000
#: Upper bound of a section title.
TITLE_MAX_CHARS = 80
#: Share of the cap from which an answer tells the agent to consolidate (#2697).
NEAR_CAP_RATIO = 0.9
#: Tag of the CTEM operator-decisions skill every CTEM agent reads.
OPERATOR_DECISIONS_TAG = "ctem-operator-decisions"
#: Where a lesson goes: the agent's own skill, or the organization's operator decisions.
SCOPES = ("agent", "organization")
#: Sections a cap refusal lists, largest first, so the refusal stays short.
_CAP_SECTIONS_LISTED = 10
#: Largest sections a cap refusal quotes whole, so the agent merges them without another read (#5437).
_CAP_SECTIONS_QUOTED = 2
#: A line that reads as a run diary (a date or a run id first), which the harness may remove (#6078).
_DIARY_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:\d{4}-\d{2}-\d{2}\b|\(?run [0-9a-f]{8})", re.I)
#: A word that makes a dated line a rule or a decision, not a diary: the line is kept (#7530).
_RULE_WORD = re.compile(
    r"\b(?:never|always|must|only|unless|until|should|cannot|avoid|instead|do not|(?:do|does|ca|wo)n['\u2019]t|"
    r"requires?|required|keep|use|skip|treat|ask|prefer|ignore|check|decid\w+|decision|approv\w+|agreed)\b",
    re.I,
)
#: A line that reads on from the one before it, so that one stays (#7530).
_LEANS_BACK = re.compile(
    r"^\W*(?:also|and|but|or|so|then|it|its|this|that|these|those|they|same|otherwise|therefore|however)\b", re.I
)
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
_HEADING = re.compile(r"^#{1,6}\s")
#: A line that introduces the next ones.
_LEAD_IN = re.compile(r":[*_`]*\s*$")
_SENTENCE_END = re.compile(r"[.!?\u2026\u3002][)\]\"'\u2019\u201d*_`]*\s*$")
#: What the answer says near the limit: the agent merges, the harness does not (#7530).
_NEAR_CAP_STEP = (
    "Nothing was shortened. Merge related sections of the list with mode revise, every rule kept whole, or "
    "remove an obsolete one with mode remove, so the next lesson has room."
)
#: What the answer says when the harness removed text to make room (#7530).
_REMOVED_NOTE = (
    "To make room the harness removed the repeated and run-diary lines given in removed, and nothing else. "
    "Read them: when one holds a rule, write it back."
)

_EMPTY_BODY = (
    "Lessons this agent learned while working for this organization. "
    "Each section is one durable lesson; the history keeps who wrote it and in which run.\n"
)


_EMPTY_DECISIONS_BODY = (
    "Standing decisions people made about how this organization runs its CTEM loop. Each section "
    "is one decision: what it covers, who decided and when. They win over the personas' defaults for "
    "judgment choices only, never over the gates, the autonomy level or the quality rules.\n"
)


class LessonError(ValueError):
    """A lesson the rules refuse; the message says why."""


def max_chars(scope: str = "agent") -> int:
    """The limit of the whole skill body of *scope*."""
    return OPERATOR_DECISIONS_MAX_CHARS if scope == "organization" else LEARNED_SKILL_MAX_CHARS


class LessonCapError(LessonError):
    """A lesson refused because the whole skill would pass its limit (:func:`max_chars`, #2697).

    For an agent's own skill the message carries what the agent needs to make
    room in the same turn: the current size, the cap, the characters the lesson
    needs, the room left and the sections largest first, with the way to
    consolidate. For the organization's decisions it names no section and no way
    to make room: it says what to do with the decision that was not written (#6718).
    """

    def __init__(
        self,
        *,
        size: int,
        needed: int,
        sections: list[tuple[str, int]],
        body: str | None = None,
        scope: str = "agent",
    ) -> None:
        self.size = size
        self.needed = needed
        self.room = max(0, max_chars(scope) - size)
        self.sections = sections
        self.quoted: list[tuple[str, str]] = []
        if scope == "organization":
            super().__init__(
                f"the operator decisions are full: they hold {size} of {max_chars(scope)} characters and this "
                f"change needs {needed} more. Every decision there is a person's, so leave them all as they are: "
                "only an administrator makes room, on the skill page. Say that this decision is not recorded, "
                "with its full text and who gave it, in your answer to the person when one is present, otherwise "
                "on the case you are working on, and in your run result; never keep it only in your memory"
            )
            return
        listed = ", ".join(f"{title!r} {chars}" for title, chars in sections[:_CAP_SECTIONS_LISTED])
        more = len(sections) - _CAP_SECTIONS_LISTED
        if more > 0:
            listed += f" and {more} more"
        self.quoted = largest_section_texts(body, _CAP_SECTIONS_QUOTED)
        quoted = "".join(f" Text of {title!r}: {text!r}." for title, text in self.quoted)
        super().__init__(
            f"the skill would pass {LEARNED_SKILL_MAX_CHARS} characters: it holds {size} of "
            f"{LEARNED_SKILL_MAX_CHARS}, this lesson needs {needed} more, {self.room} are free. "
            f"Sections, largest first (characters): {listed or 'none'}.{quoted} "
            "Make room: merge or shorten sections with mode revise, drop obsolete ones with mode remove, "
            "then retry once with the same lesson" + _next_step(sections)
        )


def _next_step(sections: list[tuple[str, int]]) -> str:
    """The exact call that makes room first: a shorter revise of the largest section (#6078)."""
    if not sections:
        return ""
    title, chars = sections[0]
    return (
        f". Next step: call record_learned_lesson with title {title!r} and mode 'revise', its text being "
        f"that section merged and shortened well under {chars} characters with every rule kept, then the same lesson "
        "again; a retry with only a shorter lesson is refused until a revise or remove has made room"
    )


def agent_tag(agent_id: Any) -> str:
    return f"{AGENT_TAG_PREFIX}{agent_id}"


def skill_name(agent_name: str, organization_name: str | None) -> str:
    """``<agent> learned for <organization>``, within the 200-character name column."""
    org = (organization_name or "").strip() or "this organization"
    return f"{agent_name} learned for {org}"[:200]


def is_frozen(skill: Any) -> bool:
    return FROZEN_TAG in (getattr(skill, "tags", None) or [])


def _clean_title(title: str) -> str:
    cleaned = " ".join(str(title or "").split()).strip("# ")
    if not cleaned:
        raise LessonError("a lesson needs a title")
    return cleaned[:TITLE_MAX_CHARS]


def _title_key(title: str) -> str:
    """A title as titles are compared: whitespace collapsed, ``#`` stripped, lower case."""
    return " ".join(title.split()).strip("# ").lower()


def _neutralize_headings(text: str) -> str:
    """*text* with its ``## `` lines one level lower, so a lesson never opens a second section (#6718)."""
    return re.sub(r"(?m)^## ", "### ", text)


def _find_section(body: str, title: str, *, mode: str, scope: str) -> tuple[str, int, int] | None:
    """The section *title* names, or None; raises when several could be meant (#6718).

    The full titles are compared first. A title is stored cut at
    :data:`TITLE_MAX_CHARS`, while an administrator can save a longer one, so
    the cut titles are compared next, and only one candidate is ever taken.
    """
    spans = _section_spans(body)
    wanted = _title_key(title)
    same = [s for s in spans if _title_key(s[0]) == wanted]
    if len(same) > 1:
        exact = [s for s in same if s[0].lower() == title.strip().lower()]
        if len(exact) == 1 or (exact and (scope == "agent" or mode == "append")):
            return exact[0]
        if scope == "agent" or mode == "append":
            return same[0]
        raise LessonError(
            f"{len(same)} sections are named {same[0][0]!r}, so which one is meant is unknown: "
            "an administrator renames one on the skill page"
        )
    if same:
        return same[0]
    cut = _title_key(wanted[:TITLE_MAX_CHARS])
    near = [s for s in spans if _title_key(_title_key(s[0])[:TITLE_MAX_CHARS]) == cut]
    if len(near) == 1 and (len(wanted) <= TITLE_MAX_CHARS or len(_title_key(near[0][0])) <= TITLE_MAX_CHARS):
        return near[0]
    if near:
        listed = ", ".join(repr(s[0]) for s in near)
        raise LessonError(
            f"the first {TITLE_MAX_CHARS} characters of the title are also those of {listed}: name the "
            "section by its full stored title, or a new topic by a title that starts differently"
        )
    return None


def _section_text(body: str, span: tuple[str, int, int]) -> str:
    """The whole text of the section *span* of *body*, its heading line left out."""
    _, _, text = body[span[1] : span[2]].partition("\n")
    return text.strip()


def _section_spans(body: str) -> list[tuple[str, int, int]]:
    """``(title, start, end)`` of every ``## `` section of *body*."""
    heads = [(m.group(1).strip(), m.start()) for m in re.finditer(r"(?m)^## (.+)$", body)]
    spans: list[tuple[str, int, int]] = []
    for i, (title, start) in enumerate(heads):
        end = heads[i + 1][1] if i + 1 < len(heads) else len(body)
        spans.append((title, start, end))
    return spans


def section_sizes(body: str | None) -> list[tuple[str, int]]:
    """``(title, characters)`` of every ``## `` section of *body*, largest first."""
    spans = _section_spans(body or "")
    return sorted(((title, end - start) for title, start, end in spans), key=lambda s: (-s[1], s[0].lower()))


def largest_section_texts(body: str | None, count: int) -> list[tuple[str, str]]:
    """``(title, text)`` of the *count* largest ``## `` sections of *body*, the heading line left out (#5437)."""
    text = body or ""
    spans = sorted(_section_spans(text), key=lambda s: (-(s[2] - s[1]), s[0].lower()))
    quoted: list[tuple[str, str]] = []
    for title, start, end in spans[: max(0, count)]:
        section = text[start:end]
        quoted.append((title, section.split("\n", 1)[1].strip() if "\n" in section else ""))
    return quoted


def size_report(body: str | None, scope: str = "agent") -> dict[str, Any]:
    """The size of a learned skill body against its limit: ``size``, ``max_chars``, ``near_cap``.

    Near the limit it also names the largest sections and asks the agent to merge them itself:
    the harness never shortens a skill that fits (#7530).
    The organization's decisions answer ``room`` instead of ``near_cap``: a guardrail,
    a fork's copy of the old one included, reads ``near_cap`` as "consolidate now" (#6718).
    """
    size = len(body or "")
    if scope == "organization":
        return {"size": size, "max_chars": max_chars(scope), "room": max(0, max_chars(scope) - size)}
    report: dict[str, Any] = {
        "size": size,
        "max_chars": LEARNED_SKILL_MAX_CHARS,
        "near_cap": size >= LEARNED_SKILL_MAX_CHARS * NEAR_CAP_RATIO,
    }
    if report["near_cap"]:
        report["largest_sections"] = [
            {"section": title, "chars": chars} for title, chars in section_sizes(body)[:_CAP_SECTIONS_LISTED]
        ]
        report["next_step"] = _NEAR_CAP_STEP
    return report


def apply_lesson(body: str | None, title: str, text: str, *, mode: str = "append", scope: str = "agent") -> str:
    """The skill body with *text* appended to, or replacing, section *title*.

    ``append`` adds a line to the section (created when absent), ``revise``
    replaces the section's text, ``remove`` drops the section, within the limits
    of *scope*. Pure: the caller stores the result.
    """
    current = body if body is not None else _EMPTY_BODY
    head = _clean_title(title)
    if mode not in {"append", "revise", "remove"}:
        raise LessonError("mode is append, revise or remove")
    lesson = _neutralize_headings((text or "").strip())
    if mode != "remove" and not lesson:
        raise LessonError("a lesson needs a text")
    decisions = scope == "organization"
    section_max = DECISION_SECTION_MAX_CHARS if decisions else SECTION_MAX_CHARS
    second_section = "keep all of it, and write the rest as a second section with a title of its own"
    if len(lesson) > section_max:
        raise LessonError(
            f"a lesson is at most {section_max} characters" + (f": {second_section}" if decisions else "")
        )
    span = _find_section(current, title, mode=mode, scope=scope)
    if span is None:
        if mode == "remove":
            raise LessonError(f"no section named {' '.join(title.split())!r}")
        updated = f"{current.rstrip()}\n\n## {head}\n{lesson}\n"
    else:
        stored, start, end = span
        existing = current[start:end].rstrip()
        if mode == "remove":
            section = ""
        elif mode == "revise":
            section = f"## {stored}\n{lesson}\n"
        else:
            section = f"{existing}\n{lesson}\n"
        if len(section) > section_max + max(TITLE_MAX_CHARS, len(stored)) + 8:
            raise LessonError(
                f"the section would pass {section_max} characters: "
                + (second_section if decisions else "revise it instead")
            )
        gap = "\n" if section else ""
        updated = f"{current[:start]}{section}{gap}{current[end:].lstrip()}".rstrip() + "\n"
    # A change that does not grow the body always passes: an over-cap skill
    # (an administrator's edit, a rollback) can still shrink.
    if len(updated) > max_chars(scope) and len(updated) > len(current):
        raise LessonCapError(
            size=len(current),
            needed=len(updated) - len(current),
            sections=section_sizes(current),
            body=current,
            scope=scope,
        )
    return updated


def _standing_lines(lines: list[str]) -> list[bool]:
    """For each line of a section, whether it stands alone, so taking it out cuts no sentence (#7530).

    A heading, a table row, a quote, code, an indented line, a line that introduces the next ones,
    and a line of a wrapped sentence do not. A wrapped sentence is read from what is around the
    line: the text before it, or the line itself, has no end mark and no list item follows. A line
    right after its own copy is no part of a sentence.
    """
    standing: list[bool] = []
    fenced = False
    for i, line in enumerate(lines):
        fence = line.lstrip().startswith(("```", "~~~"))
        inside, fenced = fenced, fenced != fence
        if i == 0 or fence or inside or not re.search(r"\w", line) or line[0].isspace() or line[0] in "|>":
            standing.append(False)
            continue
        before, after = lines[i - 1], lines[i + 1] if i + 1 < len(lines) else ""
        same = line.rstrip()
        opens = i == 1 or before.rstrip() in ("", same) or _LIST_ITEM.match(line) or _SENTENCE_END.search(before)
        ends = after.rstrip() in ("", same) or _LIST_ITEM.match(after) or _SENTENCE_END.search(line)
        child = next((other for other in lines[i + 1 :] if other.strip()), "")[:1].isspace()
        standing.append(
            bool(opens or _HEADING.match(before))
            and bool(ends or _HEADING.match(after))
            and not child
            and not _HEADING.match(line)
            and not _LEAD_IN.search(line)
        )
    return standing


def _can_leave(lines: list[str], at: int) -> bool:
    """Whether the lines around the standing line *at* still read whole without it (#7530)."""
    before = [i for i in range(at) if lines[i].strip()]
    after = next((line for line in lines[at + 1 :] if line.strip()), "")
    if before == [0]:
        # The first line of the section: another one must stay, a section is never emptied.
        return bool(after) and not _LEANS_BACK.match(after)
    introduced = _HEADING.match(lines[before[-1]]) or _LEAD_IN.search(lines[before[-1]])
    return not introduced and not _LEANS_BACK.match(after)


def _duplicate_line(lines: list[str]) -> int | None:
    """The first line that repeats an earlier one of the section word for word, under the same lead-in."""
    standing = _standing_lines(lines)
    seen: set[tuple[int, str]] = set()
    lead = item_lead = 0
    for i, line in enumerate(lines):
        text = line.rstrip()
        if not standing[i]:
            if _HEADING.match(line) or _LEAD_IN.search(line):
                lead = item_lead = i
            elif text and not line[0].isspace() and not _LIST_ITEM.match(line):
                item_lead = i
            continue
        item = bool(_LIST_ITEM.match(line))
        key = (item_lead if item else lead, text)
        if key in seen and _can_leave(lines, i):
            return i
        seen.add(key)
        if not item:
            item_lead = i
    return None


def _diary_line(lines: list[str]) -> int | None:
    """The first line that only tells what a run did; a dated line that states a rule is kept (#7530)."""
    standing = _standing_lines(lines)
    for i, line in enumerate(lines):
        if standing[i] and _DIARY_LINE.match(line) and not _RULE_WORD.search(line) and _can_leave(lines, i):
            return i
    return None


def consolidate_body(body: str | None, *, target: int, protect: str = "") -> tuple[str, list[dict[str, str]]]:
    """*body* brought to *target* characters by removing only what loses no meaning (#6078, #7530).

    Repeated lines go first, then run-diary lines, one at a time and no further than *target*. No
    other line is touched, none is ever cut, and the section *protect* (the one a revise replaces)
    is left alone, so the result can stay over *target*: the caller then refuses the write. Answers
    the new body and, per section, the removed text. Pure: the caller versions the result.
    """
    text = body or ""
    spans = _section_spans(text)
    sections = [text[start:end].split("\n") for _, start, end in spans]
    removed: list[list[str]] = [[] for _ in spans]
    size = len(text)
    for find in (_duplicate_line, _diary_line):
        for (title, _, _), lines, gone in zip(spans, sections, removed, strict=True):
            if title.lower() == protect.lower():
                continue
            while size > target and (at := find(lines)) is not None:
                size -= len(lines[at]) + 1
                gone.append(lines.pop(at))
    head = text[: spans[0][1]] if spans else text
    report = [
        {"section": title, "text": "\n".join(gone)} for (title, _, _), gone in zip(spans, removed, strict=True) if gone
    ]
    return head + "".join("\n".join(lines) for lines in sections), report


async def find_learned_skill(db: AsyncSession, agent_id: Any) -> Any:
    """The learned skill of *agent_id*, or None."""
    from app.models.agent_skill import AgentSkill

    rows = (await db.execute(select(AgentSkill).where(AgentSkill.is_company_managed.is_(True)))).scalars().all()
    tag = agent_tag(agent_id)
    return next((s for s in rows if tag in (s.tags or [])), None)


def is_seeded_ctem_agent(agent: Any) -> bool:
    """A seeded CTEM agent: a built-in carrying the seed's ``ctem`` tag (tags are not a customer field)."""
    return bool(getattr(agent, "is_builtin", False)) and "ctem" in (getattr(agent, "tags", None) or [])


async def ctem_fleet_agent_ids(db: AsyncSession) -> set[str]:
    """Ids of the home members of a CTEM fleet: a seeded one or a fork of one (``is_ctem_fleet``).

    The provenance is the fleet's own ``forked_from`` the fork wrote, never a tag or
    a tool group a person can set on any agent they own (review of #5193).
    """
    from app.models.fleet import Fleet, FleetMember
    from app.services.organization.profile import is_ctem_fleet

    rows = (
        await db.execute(
            select(FleetMember.agent_id, Fleet.slug, Fleet.is_builtin, Fleet.forked_from)
            .join(Fleet, FleetMember.fleet_id == Fleet.id)
            .where(FleetMember.role == "member")
        )
    ).all()
    return {str(r[0]) for r in rows if is_ctem_fleet(slug=r[1], is_builtin=r[2], forked_from=r[3])}


async def is_ctem_agent(db: AsyncSession, agent: Any) -> bool:
    """A CTEM agent: a seeded CTEM built-in, or a home member of a CTEM fleet (a fork's copy included)."""
    if getattr(agent, "is_builtin", False):
        # A built-in's provenance is its seed: its tags say whether it is a CTEM agent.
        return is_seeded_ctem_agent(agent)
    return str(getattr(agent, "id", "")) in await ctem_fleet_agent_ids(db)


async def keeps_learned_skill(db: AsyncSession, agent: Any) -> bool:
    """Whether *agent* keeps a learned skill: a built-in, or a member of a CTEM fleet fork."""
    return bool(getattr(agent, "is_builtin", False)) or await is_ctem_agent(db, agent)


async def in_ctem_fleet(agent: Any) -> bool:
    """Whether *agent* is a home member of a CTEM fleet, read in its own session; fails closed."""
    from app.core.database import async_session

    try:
        async with async_session() as db:
            return str(getattr(agent, "id", "")) in await ctem_fleet_agent_ids(db)
    except Exception:
        logger.warning(
            "learned skill: the CTEM fleet of agent %s is unreadable", getattr(agent, "id", None), exc_info=True
        )
        return False


def _bind_pinned(agent: Any, skill: Any) -> None:
    """Bind *skill* to *agent* pinned ``always``; a built-in keeps it on its customer layer."""
    from app.services.builtin_customer_layer import record_customer_fields

    sid = str(skill.id)
    ids = [str(s) for s in (agent.skill_ids or [])]
    modes = dict(agent.skill_load_modes or {})
    if sid in ids and modes.get(sid) == "always":
        return
    if sid not in ids:
        agent.skill_ids = [*ids, sid]
    modes[sid] = "always"
    agent.skill_load_modes = modes
    if getattr(agent, "is_builtin", False):
        record_customer_fields(agent, {"skill_ids", "skill_load_modes"})


async def _serialize_writers(db: AsyncSession, key: str) -> None:
    """Hold the learned-skill lock *key* until the transaction ends: one writer creates a skill, the next finds it."""
    await db.execute(sa_text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"learned-skill:{key}"})


async def find_operator_decisions_skill(db: AsyncSession) -> Any:
    """The organization's CTEM operator-decisions skill, or None."""
    from app.models.agent_skill import AgentSkill

    rows = (await db.execute(select(AgentSkill).where(AgentSkill.is_company_managed.is_(True)))).scalars().all()
    return next((s for s in rows if OPERATOR_DECISIONS_TAG in (s.tags or [])), None)


async def ensure_operator_decisions_skill(db: AsyncSession, *, author_id: uuid.UUID | None) -> Any:
    """The CTEM operator-decisions skill, created empty and bound pinned to every CTEM agent."""
    from app.api.v1.helpers import resolve_company_managed_owner_id
    from app.models.agent import Agent
    from app.models.agent_skill import AgentSkill
    from app.services.organizations import get_primary
    from app.services.skill_versioning import create_skill_version

    skill = await find_operator_decisions_skill(db)
    if skill is None:
        primary = await get_primary(db)
        org = (getattr(primary, "name", None) or "").strip() or "this organization"
        skill = AgentSkill(
            user_id=await resolve_company_managed_owner_id(db),
            is_company_managed=True,
            name=f"CTEM operator decisions for {org}"[:200],
            description="Standing decisions people made about how this organization runs its CTEM loop. Read it each run.",
            content=_EMPTY_DECISIONS_BODY,
            tags=[LEARNED_TAG, OPERATOR_DECISIONS_TAG],
            enabled=True,
            hide_from_chat=True,
        )
        db.add(skill)
        await db.flush()
        await create_skill_version(db, skill, author_id=author_id, commit_message="created empty")
    fleet_ids = await ctem_fleet_agent_ids(db)
    for member in (await db.execute(select(Agent))).scalars().all():
        if is_seeded_ctem_agent(member) or str(member.id) in fleet_ids:
            _bind_pinned(member, skill)
    return skill


async def ensure_learned_skill(db: AsyncSession, agent: Any, *, author_id: uuid.UUID | None) -> Any:
    """The learned skill of *agent* (a built-in or a CTEM agent), created empty, bound and pinned ``always``.

    On a built-in the binding goes on the customer layer (``skill_ids``,
    ``skill_load_modes``) and is recorded in ``customer_fields`` so the seed
    keeps it. A CTEM agent is also bound to the operator-decisions skill when
    the organization has one, so a fork made after the first decision reads it.
    """
    from app.api.v1.helpers import resolve_company_managed_owner_id
    from app.models.agent_skill import AgentSkill
    from app.services.organizations import get_primary
    from app.services.skill_versioning import create_skill_version

    if not await keeps_learned_skill(db, agent):
        raise LessonError("only a built-in or a CTEM fleet member has a learned skill")
    skill = await find_learned_skill(db, agent.id)
    if skill is None:
        await _serialize_writers(db, str(agent.id))
        skill = await find_learned_skill(db, agent.id)
    if skill is None:
        primary = await get_primary(db)
        # Owned like every company-managed row (the platform admin), never by the
        # user whose run recorded the first lesson: deleting that user must not
        # cascade to the skill. ``author_id`` stays on the SkillVersion rows only.
        skill = AgentSkill(
            user_id=await resolve_company_managed_owner_id(db),
            is_company_managed=True,
            name=skill_name(agent.name, getattr(primary, "name", None)),
            description=f"Durable lessons {agent.name} recorded for this organization. Read it each run.",
            content=_EMPTY_BODY,
            tags=[LEARNED_TAG, agent_tag(agent.id)],
            enabled=True,
            hide_from_chat=True,
        )
        db.add(skill)
        await db.flush()
        await create_skill_version(db, skill, author_id=author_id, commit_message="created empty")
    _bind_pinned(agent, skill)
    if await is_ctem_agent(db, agent):
        decisions = await find_operator_decisions_skill(db)
        if decisions is not None:
            _bind_pinned(agent, decisions)
    return skill


async def record_lesson(
    db: AsyncSession,
    agent: Any,
    *,
    title: str,
    text: str,
    mode: str,
    run_id: str | None,
    author_id: uuid.UUID | None,
    scope: str = "agent",
) -> dict[str, Any]:
    """Write one lesson into *agent*'s learned skill, or with *scope* ``organization``
    into the CTEM operator decisions every CTEM agent reads, as a new version naming *run_id*."""
    from app.services.skill_versioning import create_skill_version, lock_skill_for_edit

    if scope not in SCOPES:
        raise LessonError("scope is agent or organization")
    if scope == "organization":
        # Before any agent row is written: two first decisions create one skill, and never deadlock.
        await _serialize_writers(db, OPERATOR_DECISIONS_TAG)
    skill = await ensure_learned_skill(db, agent, author_id=author_id)
    if scope == "organization":
        if not await is_ctem_agent(db, agent):
            raise LessonError("scope organization is for the CTEM fleet's agents: write it to your own skill")
        skill = await ensure_operator_decisions_skill(db, author_id=author_id)
    # Locked and read again before the new body is built from it: a run or an administrator
    # that wrote since the first read keeps its text (#6718). Held to the caller's commit.
    await lock_skill_for_edit(db, skill)
    if is_frozen(skill):
        raise LessonError("an administrator froze this learned skill: nothing is written")
    head = _clean_title(title)
    span = _find_section(skill.content or "", title, mode=mode, scope=scope)
    previous = None
    if span is not None:
        head = span[0]
        previous = _section_text(skill.content, span)
    suffix = f" (run {run_id})" if run_id else ""
    consolidated: dict[str, Any] | None = None
    try:
        updated = apply_lesson(skill.content, title, text, mode=mode, scope=scope)
    except LessonCapError as exc:
        # The harness first removes what loses no meaning, so a lesson is not lost at the end of a run (#6078).
        # The organization's operator decisions are people's words: never consolidated.
        if scope == "organization":
            raise
        before = skill.content or ""
        fits = max_chars(scope) - exc.needed
        room, removed = consolidate_body(before, target=fits, protect=head if mode == "revise" else "")
        if len(room) > fits:
            # Not enough: the refusal describes the stored skill, and nothing changes (#7530).
            raise
        updated = apply_lesson(room, title, text, mode=mode)
        skill.content = room
        await create_skill_version(
            db, skill, author_id=author_id, commit_message=f"consolidated by the harness for {head!r}{suffix}"
        )
        consolidated = {
            "from_size": len(before),
            "to_size": len(room),
            "removed": removed,
            "note": _REMOVED_NOTE,
        }
    if updated == skill.content:
        return {"skill_id": str(skill.id), "changed": False, **size_report(updated, scope)}
    skill.content = updated
    message = f"{mode} {head!r}{suffix}"
    version = await create_skill_version(db, skill, author_id=author_id, commit_message=message)
    # A write that fits changes nothing else: near the cap the answer says so, and the agent merges
    # its own sections (#7530).
    outcome: dict[str, Any] = {
        "skill_id": str(skill.id),
        "skill": skill.name,
        "changed": True,
        "version": version.version_number,
        "section": head,
        "mode": mode,
        "scope": scope,
        **size_report(updated, scope),
    }
    if scope == "organization" and mode != "append":
        # Whole, never trimmed: old versions can be pruned, so the answer is what shows a dropped detail (#6718).
        # None: no section had that title, so a revise wrote a new one.
        outcome["previous_text"] = previous
    if consolidated is not None:
        outcome["consolidated"] = consolidated
    return outcome
