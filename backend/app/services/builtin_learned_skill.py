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
action reads what the orchestrator was told. Its own cap keeps harness
workarounds in the per-agent skills from crowding the decisions out.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Tag keying the learned skill of an agent: ``learned-for-agent:<agent id>``.
AGENT_TAG_PREFIX = "learned-for-agent:"
#: Tag every learned skill carries, for listing.
LEARNED_TAG = "learned"
#: An administrator sets it to stop the agent writing.
FROZEN_TAG = "learned-frozen"
#: Upper bound of the whole skill body.
LEARNED_SKILL_MAX_CHARS = 12000
#: Upper bound of one lesson section.
SECTION_MAX_CHARS = 1500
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
#: Share of the cap a harness consolidation brings an agent's skill under (#6078).
CONSOLIDATION_TARGET_RATIO = 0.8
#: A single-line section is cut in half only while its line is longer than twice this.
_CONSOLIDATION_MIN_LINE = 120
#: A line that reads as a run diary (a date or a run id first), dropped before any lesson line (#6078).
_DIARY_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:\d{4}-\d{2}-\d{2}\b|\(?run [0-9a-f]{8})", re.I)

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


class LessonCapError(LessonError):
    """A lesson refused because the whole skill would pass :data:`LEARNED_SKILL_MAX_CHARS` (#2697).

    The message carries what the agent needs to make room in the same turn:
    the current size, the cap, the characters the lesson needs, the room left
    and the sections largest first, with the way to consolidate.
    """

    def __init__(self, *, size: int, needed: int, sections: list[tuple[str, int]], body: str | None = None) -> None:
        self.size = size
        self.needed = needed
        self.room = max(0, LEARNED_SKILL_MAX_CHARS - size)
        self.sections = sections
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
        f"that section merged and shortened well under {chars} characters, then the same lesson "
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


def size_report(body: str | None) -> dict[str, Any]:
    """The size of a learned skill body against the cap: ``size``, ``max_chars``, ``near_cap``."""
    size = len(body or "")
    return {
        "size": size,
        "max_chars": LEARNED_SKILL_MAX_CHARS,
        "near_cap": size >= LEARNED_SKILL_MAX_CHARS * NEAR_CAP_RATIO,
    }


def apply_lesson(body: str | None, title: str, text: str, *, mode: str = "append") -> str:
    """The skill body with *text* appended to, or replacing, section *title*.

    ``append`` adds a line to the section (created when absent), ``revise``
    replaces the section's text, ``remove`` drops the section. Pure: the
    caller stores the result.
    """
    current = body if body is not None else _EMPTY_BODY
    head = _clean_title(title)
    if mode not in {"append", "revise", "remove"}:
        raise LessonError("mode is append, revise or remove")
    lesson = (text or "").strip()
    if mode != "remove" and not lesson:
        raise LessonError("a lesson needs a text")
    if len(lesson) > SECTION_MAX_CHARS:
        raise LessonError(f"a lesson is at most {SECTION_MAX_CHARS} characters")
    span = next((s for s in _section_spans(current) if s[0].lower() == head.lower()), None)
    if span is None:
        if mode == "remove":
            raise LessonError(f"no section named {head!r}")
        updated = f"{current.rstrip()}\n\n## {head}\n{lesson}\n"
    else:
        _, start, end = span
        existing = current[start:end].rstrip()
        if mode == "remove":
            section = ""
        elif mode == "revise":
            section = f"## {span[0]}\n{lesson}\n"
        else:
            section = f"{existing}\n{lesson}\n"
        if len(section) > SECTION_MAX_CHARS + TITLE_MAX_CHARS + 8:
            raise LessonError(f"the section would pass {SECTION_MAX_CHARS} characters: revise it instead")
        gap = "\n" if section else ""
        updated = f"{current[:start]}{section}{gap}{current[end:].lstrip()}".rstrip() + "\n"
    # A change that does not grow the body always passes: an over-cap skill
    # (an administrator's edit, a rollback) can still shrink.
    if len(updated) > LEARNED_SKILL_MAX_CHARS and len(updated) > len(current):
        raise LessonCapError(
            size=len(current), needed=len(updated) - len(current), sections=section_sizes(current), body=current
        )
    return updated


def consolidation_target() -> int:
    """The size a harness consolidation brings an agent's skill under: 80 % of the cap (#6078)."""
    return int(LEARNED_SKILL_MAX_CHARS * CONSOLIDATION_TARGET_RATIO)


def _split_sections(body: str) -> tuple[str, list[list[Any]]]:
    """The text before the first section and ``[title, lines]`` of every section, blank lines left out."""
    spans = _section_spans(body)
    head = body[: spans[0][1]] if spans else body
    sections: list[list[Any]] = []
    for title, start, end in spans:
        lines = body[start:end].rstrip("\n").split("\n")[1:]
        sections.append([title, [line for line in lines if line.strip()]])
    return head, sections


def _join_sections(head: str, sections: list[list[Any]]) -> str:
    out = head.rstrip()
    for title, lines in sections:
        out += f"\n\n## {title}\n" + "\n".join(lines)
    return out + "\n"


def _section_chars(section: list[Any]) -> int:
    return len(section[0]) + sum(len(line) + 1 for line in section[1])


def _shrink_once(sections: list[list[Any]], protect: str) -> bool:
    """One step that makes the body shorter, or False when nothing more can go.

    Largest section first: a run-diary line, then its oldest line while it keeps one, then
    its single line cut in half when long. The section *protect* (the one being written) is
    never touched, and no section is ever dropped whole.
    """
    candidates = sorted(
        (s for s in sections if s[0].lower() != protect.lower() and s[1]), key=lambda s: -_section_chars(s)
    )
    for section in candidates:
        lines = section[1]
        diary = next((i for i, line in enumerate(lines) if _DIARY_LINE.match(line)), None)
        if diary is not None and len(lines) > 1:
            lines.pop(diary)
            return True
    for section in candidates:
        lines = section[1]
        if len(lines) > 1:
            lines.pop(0)
            return True
        if len(lines[0]) > 2 * _CONSOLIDATION_MIN_LINE:
            lines[0] = lines[0][: len(lines[0]) // 2].rstrip() + " ..."
            return True
    return False


def consolidate_body(body: str | None, *, target: int, protect: str = "") -> str:
    """*body* shrunk under *target* characters, deterministically, or as far as it goes (#6078).

    Duplicate lines of a section go first, then run-diary lines, then the oldest lines of the
    largest sections (a section appended to keeps its newest lesson), then a long single line
    cut in half. Pure: the caller versions the result, so the skill rollback restores it.
    """
    head, sections = _split_sections(body or "")
    for section in sections:
        seen: set[str] = set()
        kept: list[str] = []
        for line in section[1]:
            key = " ".join(line.split()).lower()
            if key not in seen:
                seen.add(key)
                kept.append(line)
        section[1] = kept
    text = _join_sections(head, sections)
    while len(text) >= target and _shrink_once(sections, protect):
        text = _join_sections(head, sections)
    return text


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
    from app.services.skill_versioning import create_skill_version

    if scope not in SCOPES:
        raise LessonError("scope is agent or organization")
    skill = await ensure_learned_skill(db, agent, author_id=author_id)
    if scope == "organization":
        if not await is_ctem_agent(db, agent):
            raise LessonError("scope organization is for the CTEM fleet's agents: write it to your own skill")
        skill = await ensure_operator_decisions_skill(db, author_id=author_id)
    if is_frozen(skill):
        raise LessonError("an administrator froze this learned skill: nothing is written")
    head = _clean_title(title)
    suffix = f" (run {run_id})" if run_id else ""
    consolidated: dict[str, Any] | None = None
    try:
        updated = apply_lesson(skill.content, head, text, mode=mode)
    except LessonCapError as exc:
        # The harness makes room instead of leaving it to the model at the end of a run (#6078).
        # The organization's operator decisions are people's words: never consolidated.
        if scope == "organization":
            raise
        before = skill.content or ""
        room = consolidate_body(before, target=consolidation_target() - exc.needed, protect=head)
        if len(room) >= len(before):
            raise
        # Raises again when the pass freed too little: nothing is written then.
        updated = apply_lesson(room, head, text, mode=mode)
        skill.content = room
        await create_skill_version(
            db, skill, author_id=author_id, commit_message=f"consolidated by the harness for {head!r}{suffix}"
        )
        consolidated = {"from_size": len(before), "to_size": len(room)}
    if updated == skill.content:
        return {"skill_id": str(skill.id), "changed": False, **size_report(updated)}
    skill.content = updated
    message = f"{mode} {head!r}{suffix}"
    version = await create_skill_version(db, skill, author_id=author_id, commit_message=message)
    if scope == "agent" and consolidated is None and size_report(updated)["near_cap"]:
        # A write that leaves the skill near the cap is consolidated now, so the next lesson has room.
        room = consolidate_body(updated, target=consolidation_target(), protect=head)
        if len(room) < len(updated):
            skill.content = room
            version = await create_skill_version(
                db, skill, author_id=author_id, commit_message=f"consolidated by the harness after {head!r}{suffix}"
            )
            consolidated = {"from_size": len(updated), "to_size": len(room)}
            updated = room
    outcome: dict[str, Any] = {
        "skill_id": str(skill.id),
        "skill": skill.name,
        "changed": True,
        "version": version.version_number,
        "section": head,
        "mode": mode,
        "scope": scope,
        **size_report(updated),
    }
    if consolidated is not None:
        outcome["consolidated"] = consolidated
    return outcome
