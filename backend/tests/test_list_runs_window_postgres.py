"""``list_runs`` over a time window, with its counts per status (#7073).

A fleet's weekly review counts each agent's runs per status in one call: the
window is on the creation of the runs (start included, end excluded), the counts
come from one grouped query over the rows the listing shows, and the answer says
when the retention may have deleted some of them.

Against real PostgreSQL: the filters, the grouping and the partner's recursive
walk are SQL.
"""

from __future__ import annotations

import re
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import app.core.database as database
import app.models  # noqa: F401 - registers every table on Base.metadata
from app.a2a.partner_scope import PartnerPrincipal, partner_task_scope
from app.models.a2a import A2AContext, A2AExposure, A2ATask
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.platform_settings import PlatformSettings
from app.models.user import User
from app.services.builtin_tools import build_agent_builder_tool
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PARTNER = "partner-a"
#: The window under test: seven days, well inside the default retention.
END = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
START = END - timedelta(days=7)
WINDOW = {"created_from": START.isoformat(), "created_to": END.isoformat()}


@dataclass
class World:
    sessions: Any
    admin: User
    member: User
    agent_id: uuid.UUID
    other_agent_id: uuid.UUID
    assignment_id: uuid.UUID
    exposure_id: uuid.UUID
    runs: dict[str, uuid.UUID] = field(default_factory=dict)

    async def keep_runs(self, days: int) -> None:
        async with self.sessions() as db:
            db.add(PlatformSettings(coordination_retention={"assignment_run_days": days}))
            await db.commit()


async def _list(user: User | None, **arguments: Any) -> str:
    _, executor = build_agent_builder_tool(None, str(user.id) if user else "anonymous")  # type: ignore[arg-type]
    result = await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name="list_runs", arguments=arguments))
    assert not result.is_error, result.content
    return result.content


def _listed(w: World, text: str) -> list[str]:
    """The names of the runs *text* lists, in its order."""
    names = {str(run_id): name for name, run_id in w.runs.items()}
    return [names[run_id] for run_id in re.findall(r"^• `([0-9a-f-]{36})`", text, re.MULTILINE)]


def _total(text: str) -> int:
    found = re.search(r"Found (\d+) run", text)
    assert found, text
    return int(found.group(1))


def _counts(text: str) -> dict[str, int]:
    found = re.search(r"^By status now: (.+)\.$", text, re.MULTILINE)
    assert found, text
    return {status: int(count) for status, count in (part.split(" ") for part in found.group(1).split(", "))}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with scratch_database(
        "lrwindow", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True, bind_app_sessions=False
    ) as scratch:
        monkeypatch.setattr(database, "async_session", scratch.sessions)
        yield await _seed(scratch.sessions)


async def _seed(sessions: Any) -> World:
    async with sessions() as db:
        admin, member = (
            User(email=f"{name}@example.com", hashed_password="x", full_name=name, role=role)
            for name, role in (("admin", "admin"), ("member", "user"))
        )
        db.add_all([admin, member])
        await db.flush()
        agent = Agent(name="Mail desk", user_id=member.id, slug="mail-desk")
        other = Agent(name="Colleague desk", user_id=admin.id, slug="colleague-desk")
        db.add_all([agent, other])
        await db.flush()
        assignment = Assignment(
            name="Digest", agent_id=agent.id, user_id=member.id, trigger_type="manual", trigger_config={}, prompt="x"
        )
        exposure = A2AExposure(agent_id=other.id, card_token=secrets.token_urlsafe(24), run_as_user_id=admin.id)
        db.add_all([assignment, exposure])
        await db.flush()
        w = World(sessions, admin, member, agent.id, other.id, assignment.id, exposure.id)

        async def _run(name: str, created: datetime, status: str, **values: Any) -> AssignmentRun:
            run = AssignmentRun(
                id=uuid.uuid4(),
                status=status,
                created_at=created,
                started_at=created,
                result_summary=f"summary of {name}",
                trigger_payload={},
                **{"agent_id": agent.id, "user_id": member.id, **values},
            )
            db.add(run)
            await db.flush()
            w.runs[name] = run.id
            return run

        day = timedelta(days=1)
        await _run("before", START - timedelta(microseconds=1), "completed")
        await _run("at_start", START, "completed", assignment_id=assignment.id)
        await _run("failed", START + day, "failed")
        await _run("waiting", START + 2 * day, "awaiting_human")
        await _run("skipped", START + 3 * day, "skipped")
        await _run("last", END - timedelta(microseconds=1), "completed")
        await _run("at_end", END, "completed")
        colleague = {"agent_id": other.id, "user_id": admin.id}
        await _run("colleague", START + 4 * day, "completed", **colleague)
        for name, created, status in (
            ("task_before", START - day, "completed"),
            ("task_in", START + 5 * day, "failed"),
        ):
            run = await _run(name, created, status, **colleague)
            context = A2AContext(client_id=PARTNER, responsible_agent_id=other.id, exposure_id=exposure.id)
            db.add(context)
            await db.flush()
            db.add(
                A2ATask(
                    exposure_id=exposure.id,
                    client_id=PARTNER,
                    run_id=run.id,
                    message_id=f"m-{name}",
                    inbound_parts=[{"kind": "text", "text": "hello"}],
                    context_id=context.id,
                )
            )
        await db.commit()
    return w


async def test_the_window_includes_its_start_and_excludes_its_end(world: World) -> None:
    text = await _list(world.member, **WINDOW)
    assert _listed(world, text) == ["last", "skipped", "waiting", "failed", "at_start"]
    assert f"created from {START.isoformat()} (included) to {END.isoformat()} (excluded)" in text
    assert _counts(text) == {"awaiting_human": 1, "completed": 2, "failed": 1, "skipped": 1}
    assert _total(text) == 5
    assert "may be missing" not in text


async def test_one_bound_leaves_the_other_side_open(world: World) -> None:
    after = await _list(world.member, created_from=END.isoformat())
    assert _listed(world, after) == ["at_end"]
    until = await _list(world.member, created_to=START.isoformat())
    assert _listed(world, until) == ["before"]


async def test_the_counts_cover_the_whole_window_not_the_page(world: World) -> None:
    text = await _list(world.member, limit=1, **WINDOW)
    assert _listed(world, text) == ["last"]
    assert _total(text) == sum(_counts(text).values()) == 5


async def test_the_other_filters_still_apply(world: World) -> None:
    w = world
    by_assignment = await _list(w.member, assignment_id=str(w.assignment_id), **WINDOW)
    assert (_listed(w, by_assignment), _counts(by_assignment)) == (["at_start"], {"completed": 1})
    by_status = await _list(w.member, status="failed", **WINDOW)
    assert (_listed(w, by_status), _counts(by_status)) == (["failed"], {"failed": 1})
    by_agent = await _list(w.admin, scope="all", agent_id=str(w.other_agent_id), **WINDOW)
    assert (_listed(w, by_agent), _counts(by_agent)) == (["task_in", "colleague"], {"completed": 1, "failed": 1})
    everything = await _list(w.admin, scope="all", **WINDOW)
    assert _total(everything) == sum(_counts(everything).values()) == 7


async def test_a_member_never_counts_a_run_they_cannot_see(world: World) -> None:
    text = await _list(world.member, agent_id=str(world.other_agent_id), **WINDOW)
    assert text.startswith("No runs found created from")


async def test_without_dates_the_same_runs_as_before(world: World) -> None:
    text = await _list(world.member)
    assert _listed(world, text) == ["at_end", "last", "skipped", "waiting", "failed", "at_start", "before"]
    assert text.startswith("Found 7 run(s) [visible runs] — showing 1-7, most recent first:\nBy status now: ")
    assert _total(text) == sum(_counts(text).values())
    assert " created from " not in text and "may be missing" not in text


async def test_an_empty_window_is_named(world: World) -> None:
    text = await _list(world.member, created_from="2099-01-01", created_to="2099-01-08")
    assert text == (
        "No runs found created from 2099-01-01T00:00:00+00:00 (included) to 2099-01-08T00:00:00+00:00 (excluded)."
    )


async def test_search_applies_the_window_without_counts(world: World) -> None:
    text = await _list(world.member, search="summary of", **WINDOW)
    assert _listed(world, text) == ["last", "skipped", "waiting", "failed", "at_start"]
    assert f"created from {START.isoformat()}" in text and "By status now" not in text
    missed = await _list(world.member, search="summary of before", **WINDOW)
    assert f"`summary of before` created from {START.isoformat()}" in missed


@pytest.mark.parametrize("name", ["created_from", "created_to"])
@pytest.mark.parametrize("value", ["last week", "2026-13-01", "   ", "0001-01-01T00:00:00+05:00"])
@pytest.mark.parametrize("partner", [False, True])
async def test_an_unreadable_date_is_refused(world: World, name: str, value: str, partner: bool) -> None:
    if partner:
        with partner_task_scope(principal=PartnerPrincipal(exposure_id=world.exposure_id, client_id=PARTNER)):
            text = await _list(None, **{name: value})
    else:
        text = await _list(world.member, **{name: value})
    assert text.startswith(f"Invalid {name} {value!r}. Use an ISO 8601 date or datetime")


async def test_a_window_that_ends_before_it_starts_is_refused(world: World) -> None:
    for end in (START, START - timedelta(days=1)):
        text = await _list(world.member, created_from=START.isoformat(), created_to=end.isoformat())
        assert "must be after created_from" in text and "Found" not in text


async def test_a_date_without_a_zone_is_utc(world: World) -> None:
    text = await _list(world.member, created_from=START.date().isoformat(), created_to=END.date().isoformat())
    assert _listed(world, text) == ["last", "skipped", "waiting", "failed", "at_start"]
    shifted = START.replace(tzinfo=None).isoformat() + "+02:00"
    assert _listed(world, await _list(world.member, created_from=shifted, created_to=START.isoformat())) == ["before"]


@pytest.mark.parametrize(("days", "warned"), [(5, True), (30, False), (0, False)])
async def test_a_window_older_than_the_retention_says_runs_may_be_missing(
    world: World, days: int, warned: bool
) -> None:
    await world.keep_runs(days)
    note = f"Older runs may be missing: finished runs are deleted {days} day(s) after their last activity"
    assert (note in await _list(world.member, **WINDOW)) is warned
    # No start: the window opens at the first run, which any retention may have deleted.
    assert (note in await _list(world.member, created_to=END.isoformat())) is (days > 0)
    if warned:
        empty = await _list(world.member, status="cancelled", **WINDOW)
        assert empty.startswith("No runs found created from") and note in empty


@pytest.mark.parametrize("owner_reads", [False, True])
async def test_a_partner_task_applies_the_window_to_the_runs_it_shows(world: World, owner_reads: bool) -> None:
    w = world
    if owner_reads:
        async with w.sessions() as db:
            exposure = await db.get(A2AExposure, w.exposure_id)
            exposure.partner_owner_reads = True
            await db.commit()
    with partner_task_scope(principal=PartnerPrincipal(exposure_id=w.exposure_id, client_id=PARTNER)):
        text = await _list(None, **WINDOW)
        whole = await _list(None)
        empty = await _list(None, created_from="2099-01-01")
    # The owner's reads add the colleague's run; the partner's own tasks never do.
    expected = {"completed": 1, "failed": 1} if owner_reads else {"failed": 1}
    assert _listed(w, text) == (["task_in", "colleague"] if owner_reads else ["task_in"])
    assert _counts(text) == expected and _total(text) == sum(expected.values())
    assert f"created from {START.isoformat()} (included)" in text
    assert "task_before" in _listed(w, whole) and " created from " not in whole
    assert empty.startswith("No runs") and "created from 2099-01-01T00:00:00+00:00 (included)." in empty
