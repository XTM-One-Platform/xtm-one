"""#4957: one hunt package per threat per draft on the PIR desk.

Two PIR Desk Orchestrator runs (two assignments, each ``max_concurrent_runs`` 1, so never
serialised with each other) each delegated a Threat Hunt Creator task for the same threat.
Both children inherited the same standing draft (#2688) and wrote overlapping rules into the
same Grouping. The triage prompts now take a lock before delegating: the follow-up item keyed
``opencti:pir-desk:followup:`` + the entity id, created with dedupe by key and held by the
run. A second run is answered Not created, notes on the first run's item and delegates
nothing; a Grouping already staged for the entity in the draft counts as taken too. In
autonomous mode the Threat Hunt Creator writes into the draft the caller names, updates the
rules a Grouping already holds on the same source indicators (``mode: update``) instead of
adding, and says so in ``missing``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

_TRIAGE = ("PIR match created", pir.REPORT_CONTAINED)
_HUNT = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / "opencti-threat-hunt-creator.md"
_DESK = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"


def _prompt(name: str) -> str:
    seeded = next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)
    return seeded["prompt"].replace("\n", " ")


@pytest.mark.parametrize("name", _TRIAGE)
def test_the_lock_is_taken_before_the_hunt_is_delegated(name: str) -> None:
    flat = _prompt(name)
    rule = flat.index("One hunt package per threat per draft")
    assert f"create the work item keyed {pir.FOLLOWUP_PREFIX} followed by the entity's OpenCTI id" in flat
    assert "dedupe true, dedupe_by key, hold true" in flat
    # The check comes before the unfinished-package and hand-over steps that delegate.
    assert rule < flat.index("the follow-up comes first")
    assert rule < flat.index("A task you delegate with spawn_background_task")


@pytest.mark.parametrize("name", _TRIAGE)
def test_a_taken_package_gets_a_note_and_nothing_is_delegated(name: str) -> None:
    flat = _prompt(name)
    assert "When create_work_item answers Not created" in flat
    assert "the package is taken by another run: add a note on that item" in flat
    assert "delegate nothing for that threat" in flat
    # A Grouping already staged for the entity in the PIR's draft is taken too.
    assert "look for a Grouping already staged for the entity" in flat
    assert "when one exists, the package is taken too: delegate nothing" in flat


@pytest.mark.parametrize("name", _TRIAGE)
def test_the_lock_is_closed_or_becomes_the_followup(name: str) -> None:
    flat = _prompt(name)
    assert "complete the lock item with the Grouping id" in flat
    assert "the lock item is the follow-up item below" in flat
    assert "Name the draft and the existing Grouping by their full ids in every hunt brief" in flat


def test_the_lock_names_tools_the_desk_holds() -> None:
    """The prompt only names tools the orchestrator's integration exposes."""
    from app.integrations.providers.opencti import knowledge

    source = Path(knowledge.__file__).read_text(encoding="utf-8")
    assert 'name="list_opencti_entities"' in source
    flat = _prompt(_TRIAGE[0])
    assert "list_opencti_entities with types Grouping" in flat


def test_the_desk_persona_carries_the_lock() -> None:
    lines = _DESK.read_text(encoding="utf-8").splitlines()
    step3 = next(line for line in lines if line.startswith("3. **Hunt and detect**"))
    lock = step3.index("one hunt package per threat per draft")
    assert lock < step3.index("delegate the hunt package to the OpenCTI Threat Hunt Creator")
    assert "hold true" in step3 and "Not created" in step3
    assert "delegate nothing for that threat" in step3


def _autonomous() -> str:
    text = _HUNT.read_text(encoding="utf-8")
    return text.split("## Autonomous path", 1)[1].split("\n## ", 1)[0]


def test_the_hunt_creator_writes_into_the_draft_the_caller_names() -> None:
    section = _autonomous()
    assert "unless the caller names a draft by its full id" in section
    assert "On the autonomous path, always create a new draft unless the caller names one" in _HUNT.read_text(
        encoding="utf-8"
    )


def test_the_hunt_creator_updates_rather_than_adds() -> None:
    section = _autonomous()
    assert "**One package per threat in a draft.**" in section
    assert "update rather than add" in section
    assert "`mode: update` (match field `source_indicator_ids`)" in section
    assert "never create a second Grouping for the threat" in section
    assert "Say it in `missing`: another package for the same threat was present" in section


def test_the_update_mode_the_persona_names_exists() -> None:
    from app.integrations.providers.opencti import knowledge

    source = Path(knowledge.__file__).read_text(encoding="utf-8")
    assert '"mode": {"type": "string", "enum": ["create", "update"], "default": "create"}' in source


# Two desk runs on one standing draft and one top threat: the second create of the lock is
# answered by the first run's open item, so exactly one package is delegated. Against a real
# PostgreSQL (CI's integration job), like tests/test_work_item_dependencies_postgres.py.


@asynccontextmanager
async def _database() -> AsyncIterator:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("pirlock", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_two_desk_runs_get_one_lock_for_one_threat() -> None:
    import app.models  # noqa: F401 - every table, for ALL_TABLES
    from app.models.user import User
    from app.services import work_item as wi_service
    from app.services.company_managed_writes import person_writer
    from tests.work_item_owner import add_owner, owner_of

    writer = person_writer(is_admin=False)
    entity = "intrusion-set--4d8b1e2a-0000-4000-8000-000000004957"
    key = f"{pir.FOLLOWUP_PREFIX}{entity}"
    async with _database() as sessions:
        user = User(
            id=uuid.uuid4(), email=f"pir-{uuid.uuid4().hex[:8]}@test.local", full_name="Desk", hashed_password="x"
        )
        async with sessions() as db:
            db.add(user)
            await db.commit()
        await add_owner(sessions, user.id)

        async def _lock(title: str) -> dict:
            return await wi_service.create_work_item(
                user_id=str(user.id),
                title=title,
                writer=writer,
                owner_agent_id=owner_of(user.id),
                correlation_key=key,
                dedupe=True,
                dedupe_by="key",
            )

        first = await _lock("Hunt package for the threat (run A, report 1)")
        second = await _lock("Hunt package for the threat (run B, report 2)")
        assert "deduplicated" not in first
        # Run B is answered run A's item: the package is taken, B notes and delegates nothing.
        assert second["id"] == first["id"] and second["deduplicated"] is True
        listed = await wi_service.list_work_items(user_id=str(user.id), correlation_key=key)
        assert [item["id"] for item in listed] == [first["id"]]

        # Once run A's package is filed and its lock completed, a later run takes a new lock.
        await wi_service.complete_work_item(first["id"], user_id=str(user.id), writer=writer)
        later = await _lock("Hunt package for the threat (run C)")
        assert later["id"] != first["id"] and "deduplicated" not in later
