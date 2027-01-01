# SPDX-License-Identifier: Apache-2.0

"""#7561 on PostgreSQL: a value an agent sets on a synced asset for an administrator outlives the next syncs.

Every write goes through the agent's own tool, ``upsert_inventory_rows``, and every sync through the record service.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import database
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services import audit
from app.services.builtin_tools import organization_write as tools
from app.services.ctem.cases.device_lifecycle import lifecycle_ended
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

ADMIN = "00000000-0000-4000-8000-000000007561"
ASSET: dict[str, Any] = {
    "name": "srv-1",
    "category": "host",
    "source": "openaev",
    "external_id": "o-1",
    "sync_id": "s",
    "hostname": "srv-1.corp.example",
    "ip": ["192.0.2.10"],
    "mac": ["00:00:5e:00:53:01"],
    "last_seen": "2026-12-01T08:00:00+00:00",
    "tags": ["server"],
}
#: The same record with no sync: an agent loaded it as the source's.
LOADED = {**ASSET, "external_id": "o-2", "name": "srv-2", "sync_id": ""}


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID) -> None:
        self.sessions, self.org = sessions, org
        _defs, executor = tools.build_inventory_write_tools(user_id=ADMIN, caller_is_admin=True, agent_name="Ops")
        self._upsert: Any = executor.handler(tools.ORGANIZATION_UPSERT_ROWS_TOOL)

    async def sync(self, **sent: Any) -> None:
        async with self.sessions() as session:
            await records.upsert_records(session, self.org, [{**ASSET, **sent}], origin="sync:s", actor="sync:s")
            await session.commit()

    async def agent(self, apply: bool = True, rows_format: str = "profile", **row: Any) -> dict[str, Any]:
        return await self.agent_rows([{"external_id": "o-1", **row}], apply=apply, rows_format=rows_format)

    async def agent_rows(
        self, rows: list[dict[str, Any]], apply: bool = True, rows_format: str = "profile"
    ) -> dict[str, Any]:
        answer = await self._upsert(section="assets", source="openaev", rows=rows, rows_format=rows_format, apply=apply)
        return dict(json.loads(answer))

    async def as_before_the_fix(self, **changes: Any) -> None:
        """What the agent's write left before #7561: the row written as the source's own."""
        async with self.sessions() as session:
            row = await self._row(session)
            await records.upsert_records(
                session, self.org, [{**row, **changes}], origin="agent:openaev", actor="agent:Ops"
            )
            await session.commit()

    async def person(self, **changes: Any) -> None:
        async with self.sessions() as session:
            found = await records.asset_rows(session, self.org)
            ids = [r.id for r in found if r.external_id == "o-1"]
            await records.update_record(session, self.org, ids[0], changes, origin="form", actor="form:u")
            await session.commit()

    async def _row(self, session: Any, external_id: str = "o-1") -> dict[str, Any]:
        ref = ("openaev", external_id)
        return (await records.rows_by_ref(session, self.org, "assets", [ref]))[ref]

    async def row(self, external_id: str = "o-1") -> dict[str, Any]:
        async with self.sessions() as session:
            return await self._row(session, external_id)

    async def log(self) -> list[dict[str, Any]]:
        async with self.sessions() as session:
            return await records.changes(session, self.org)

    async def asset(self) -> dict[str, Any]:
        async with self.sessions() as session:
            (found,) = [r for r in await records.asset_rows(session, self.org) if r.external_id == "o-1"]
            assert found.asset_id is not None
            detail = await asset_store.get_asset(session, self.org, found.asset_id)
            assert detail is not None
            return detail


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with scratch_database("agent7561", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org, profile={}))
            await session.commit()

        admin = SimpleNamespace(id=uuid.UUID(ADMIN), is_admin=True, is_active=True)

        class _Session:
            """A scratch session that answers the acting administrator without the person's own tables."""

            def __init__(self) -> None:
                self._session = db.sessions()

            async def __aenter__(self) -> Any:
                session = await self._session.__aenter__()
                read = session.get

                async def get(model: Any, ident: Any, **kwargs: Any) -> Any:
                    return admin if model.__name__ == "User" else await read(model, ident, **kwargs)

                session.get = get
                return session

            async def __aexit__(self, *exc: Any) -> Any:
                return await self._session.__aexit__(*exc)

        async def no_audit(_db: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(database, "async_session", _Session)
        monkeypatch.setattr(audit, "log_audit", no_audit)
        built = _World(db.sessions, org)
        await built.sync()
        yield built


async def test_a_tag_an_agent_adds_is_there_after_two_syncs_and_the_log_names_both(world: _World) -> None:
    answer = await world.agent(tags=["server", "retired"])
    assert (answer["applied"], answer["counts"]["updated"]) == (True, 1)
    await world.sync()
    await world.sync(ip=["192.0.2.11"])
    row = await world.row()
    assert (row["tags"], row["ip"]) == (["server", "retired"], ["192.0.2.11"])
    # What the offline agents warning and the case sweep read.
    assert lifecycle_ended(SimpleNamespace(fields=row))
    (change,) = [c for c in await world.log() if c["actor"].startswith("agent:")]
    assert change["actor"] == f"agent:Ops for {ADMIN}"


async def test_a_level_an_agent_sets_follows_the_order_of_sources(world: _World) -> None:
    await world.agent(criticality="high")
    await world.sync()
    assert (await world.row())["criticality"] == "high"
    await world.sync(criticality="low")
    row = await world.row()
    assert row["set_by_person"]["criticality"] == "high"
    assert row["set_by_person"]["source_criticality"] == "low"
    async with world.sessions() as session:
        precedence = await records.source_precedence(session, world.org)
        typed = {**row, "criticality": "low"}
        typed.pop("set_by_person")
    assert row["criticality"] == records.person_row(typed, {"criticality": "high"}, precedence)["criticality"]


async def test_a_person_takes_over_a_tag_an_agent_wrote_before_the_fix(world: _World) -> None:
    await world.as_before_the_fix(tags=["server", "retired"])
    await world.person(tags=["server", "retired"])
    await world.sync()
    assert (await world.row())["tags"] == ["server", "retired"]


async def test_a_person_removes_a_tag_an_agent_wrote_before_the_fix(world: _World) -> None:
    await world.as_before_the_fix(tags=["server", "retired"])
    await world.person(tags=[])
    # The source's own tag stays: only what no source sent goes.
    assert (await world.row())["tags"] == ["server"]
    await world.sync()
    assert (await world.row())["tags"] == ["server"]


async def test_an_agent_asked_again_makes_its_old_tag_last(world: _World) -> None:
    await world.as_before_the_fix(tags=["server", "retired"])
    answer = await world.agent(tags=["server", "retired"])
    assert answer["changes"] == [{"row": "srv-1", "fields": ["tags"]}]
    await world.sync()
    assert (await world.row())["tags"] == ["server", "retired"]


async def test_a_person_removes_a_tag_an_agent_added(world: _World) -> None:
    await world.agent(tags=["server", "retired"])
    await world.person(tags=["server"])
    await world.sync()
    assert (await world.row())["tags"] == ["server"]


async def test_a_row_of_one_field_changes_that_field_alone_and_the_preview_names_it(world: _World) -> None:
    before = await world.row()
    preview = await world.agent(apply=False, tags=["server", "retired"])
    assert preview["applied"] is False
    assert preview["changes"] == [{"row": "srv-1", "fields": ["tags"]}]
    assert await world.row() == before
    await world.agent(tags=["server", "retired"])
    after = await world.row()
    kept = ("name", "ip", "mac", "hostname", "last_seen", "criticality", "sync_id")
    assert {k: after[k] for k in kept} == {k: before[k] for k in kept}


async def test_a_whole_record_sent_back_with_one_new_tag_is_the_same_change(world: _World) -> None:
    await world.person(criticality="high")
    row = await world.row()
    answer = await world.agent(**{**row, "tags": [*row["tags"], "retired"]})
    assert answer["changes"] == [{"row": "srv-1", "fields": ["tags"]}]
    after = await world.row()
    assert after["set_by_person"]["tags"] == ["retired"]
    assert after["set_by_person"]["source_criticality"] == "unknown"


async def test_a_field_the_source_sends_is_written_as_its_own_and_the_answer_says_how_long(world: _World) -> None:
    await world.person(tags=["server", "pci"])
    answer = await world.agent(hostname="srv-9.corp.example", ip=[])
    (change,) = answer["changes"]
    assert change["fields"] == ["hostname", "ip"] and "next sync" in change["until"]
    row = await world.row()
    assert (row["hostname"], row["ip"], row["tags"]) == ("srv-9.corp.example", [], ["server", "pci"])
    await world.sync()
    assert (await world.row())["hostname"] == ASSET["hostname"]


async def test_a_tag_the_source_sends_stays_and_the_agent_is_told(world: _World) -> None:
    answer = await world.agent(tags=[])
    assert answer["applied"] is False
    assert answer["refused"] == [{"row": "srv-1", "reason": "its source sends tags, which stays as sent"}]
    partly = await world.agent(tags=["retired"])
    assert partly["changes"] == [{"row": "srv-1", "fields": ["tags"], "applies": {"tags": ["server", "retired"]}}]


async def test_a_change_the_record_service_refuses_is_counted_as_refused(world: _World) -> None:
    answer = await world.agent(group="Nowhere")
    assert (answer["applied"], answer["counts"]["updated"], answer["counts"]["refused"]) == (False, 0, 1)
    assert "Nowhere" in answer["refused"][0]["reason"]


async def test_a_refused_change_leaves_the_update_of_a_record_named_alike(world: _World) -> None:
    await world.sync(external_id="o-3", hostname="other.corp.example", ip=["192.0.2.30"], mac=["00:00:5e:00:53:03"])
    answer = await world.agent_rows(
        [{"external_id": "o-3", "ip": ["192.0.2.31"]}, {"external_id": "o-1", "group": "Nowhere"}]
    )
    assert (answer["applied"], answer["updated"]) == (True, ["srv-1"])
    assert [change["fields"] for change in answer["changes"]] == [["ip"]]
    assert [refused["row"] for refused in answer["refused"]] == ["srv-1"]
    assert (await world.row("o-3"))["ip"] == ["192.0.2.31"]


async def test_an_agent_loading_a_source_writes_the_source_s_values(world: _World) -> None:
    created = await world.agent(**LOADED)
    assert created["counts"]["added"] == 1
    await world.agent(external_id="o-2", tags=["retired"], criticality="high")
    row = await world.row("o-2")
    assert (row["tags"], row["criticality"]) == (["retired"], "high")
    assert "set_by_person" not in row


async def test_raw_device_rows_still_update_what_the_source_sends(world: _World) -> None:
    await world.agent(tags=["server", "retired"])
    device: dict[str, Any] = {
        "id": "o-1",
        "deviceName": "srv-renamed",
        "operatingSystem": "Windows",
        "complianceState": "compliant",
    }
    await world.agent(rows_format="intune_device", **device)
    row = await world.row()
    assert row["name"] == "srv-renamed"
    assert "retired" in row["tags"] and row["set_by_person"]["tags"] == ["retired"]


async def test_a_marked_machine_its_source_saw_again_says_so_and_keeps_the_mark(world: _World) -> None:
    await world.agent(tags=["server", "retired"])
    assert "seen_after_mark" not in await world.asset()
    await world.sync(last_seen="2099-01-01T08:00:00+00:00")
    again = (await world.asset())["seen_after_mark"]
    assert (again["tags"], again["source"]) == (["retired"], "openaev")
    assert again["seen_at"].startswith("2099-01-01") and again["marked_at"] < again["seen_at"]
    assert (await world.row())["tags"] == ["server", "retired"]


async def test_a_mark_the_source_sends_later_hides_no_mark_made_by_hand(world: _World) -> None:
    await world.agent(tags=["server", "retired"])
    await world.sync(tags=["server", "archived"], last_seen="2099-01-01T08:00:00+00:00")
    assert sorted((await world.row())["tags"]) == ["archived", "retired", "server"]
    assert (await world.asset())["seen_after_mark"]["tags"] == ["retired"]


async def test_a_mark_a_person_removed_is_not_named(world: _World) -> None:
    await world.agent(tags=["server", "retired"])
    await world.person(tags=["server"])
    await world.sync(tags=["server", "archived"], last_seen="2099-01-01T08:00:00+00:00")
    assert "seen_after_mark" not in await world.asset()


async def test_a_mark_the_source_sends_itself_is_no_contradiction(world: _World) -> None:
    await world.sync(tags=["server", "archived"], last_seen="2099-01-01T08:00:00+00:00")
    assert "seen_after_mark" not in await world.asset()
