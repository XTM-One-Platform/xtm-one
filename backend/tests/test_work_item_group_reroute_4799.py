"""#4799: open decisions never wait on a group nobody can answer for.

Deleting a group (admin API or SCIM), or removing its last active member
(admin API, SCIM, SAML sync), reroutes every open ``needs_human`` item routed to
it: to its other live groups, the CTEM decide groups, the fleet owner, its
user, else the administrators, who are told at once. The admin delete refuses
with 409 and the count unless ``force=true``. A SAML auto-created group is
audited.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item_group_reroute as reroute

G1 = str(uuid.uuid4())
G2 = str(uuid.uuid4())
G3 = str(uuid.uuid4())


def _item(groups: list[str], *, user_id: Any = None, owner_agent_id: Any = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        title="Approve the fix version",
        waits_for_group_ids=list(groups),
        waits_for_user_id=None,
        user_id=user_id,
        owner_agent_id=owner_agent_id,
        description="brief",
        last_activity_at=None,
    )


def _patch(monkeypatch: Any, *, live: Any = (), ctem: Any = (), owner: Any = None, active: Any = ()) -> None:
    async def _live(_db: Any, ids: Any) -> set[str]:
        return {str(i) for i in ids if str(i) in set(live)}

    async def _ctem(_db: Any, dead: Any) -> list[str]:
        return [g for g in ctem if g not in dead]

    async def _owner(_db: Any, _agent_id: Any) -> Any:
        return owner

    async def _active(_db: Any, uid: Any) -> Any:
        return uid if uid is not None and str(uid) in {str(a) for a in active} else None

    monkeypatch.setattr(reroute, "groups_with_active_member", _live)
    monkeypatch.setattr(reroute, "_ctem_groups", _ctem)
    monkeypatch.setattr(reroute, "_fleet_owner", _owner)
    monkeypatch.setattr(reroute, "_active_person", _active)


@pytest.mark.asyncio
async def test_another_live_group_of_the_item_keeps_the_decision(monkeypatch: Any) -> None:
    _patch(monkeypatch, live=[G2], ctem=[G3])
    assert await reroute.next_recipient(None, _item([G1, G2]), {G1}) == ("groups", None, [G2])


@pytest.mark.asyncio
async def test_the_ctem_decide_groups_come_next(monkeypatch: Any) -> None:
    _patch(monkeypatch, live=[], ctem=[G1, G3])
    assert await reroute.next_recipient(None, _item([G1]), {G1}) == ("groups", None, [G3])


@pytest.mark.asyncio
async def test_then_the_fleet_owner(monkeypatch: Any) -> None:
    owner = uuid.uuid4()
    _patch(monkeypatch, owner=owner, active=[owner])
    assert await reroute.next_recipient(None, _item([G1], owner_agent_id=uuid.uuid4()), {G1}) == (
        "fleet_owner",
        owner,
        None,
    )


@pytest.mark.asyncio
async def test_then_the_items_own_active_user(monkeypatch: Any) -> None:
    user = uuid.uuid4()
    _patch(monkeypatch, active=[user])
    assert await reroute.next_recipient(None, _item([G1], user_id=user), {G1}) == ("user", user, None)


@pytest.mark.asyncio
async def test_nobody_left_falls_to_the_administrators(monkeypatch: Any) -> None:
    _patch(monkeypatch)
    assert await reroute.next_recipient(None, _item([G1], user_id=uuid.uuid4()), {G1}) == (
        "administrators",
        None,
        None,
    )


def test_a_decision_that_fell_to_the_administrators_is_addressed_to_them() -> None:
    assert reroute.decision_recipient("administrators", "user:abc") == "admins"
    assert reroute.decision_recipient("groups", f"group:{G2}") == f"group:{G2}"


class _Scalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Scalars:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.flushed = 0

    async def execute(self, _query: Any) -> _Scalars:
        return _Scalars(self.rows)

    async def flush(self) -> None:
        self.flushed += 1


@pytest.mark.asyncio
async def test_two_decisions_routed_to_a_deleted_group_get_a_reachable_recipient_and_a_note(monkeypatch: Any) -> None:
    _patch(monkeypatch, ctem=[G3])
    items = [_item([G1]), _item([G1, G2])]
    synced: list[Any] = []
    told: list[Any] = []

    async def _sync(_db: Any, item: Any, to: str) -> None:
        synced.append((item.id, to))

    async def _notify(_db: Any, reroutes: Any, *, why: str) -> list[str]:
        told.extend(r for r in reroutes)
        return []

    monkeypatch.setattr(reroute, "_sync_open_decision", _sync)
    monkeypatch.setattr(reroute, "notify_admins_unreachable", _notify)
    done = await reroute.reroute_off_groups(_Db(items), [G1], why="its group 'Ops' was deleted")
    assert [r.to for r in done] == ["groups", "groups"]
    for item in items:
        assert item.waits_for_group_ids == [G3]
        assert item.description.split("\n", 1)[0].endswith(
            f"Decision rerouted to group(s) {G3}: its group 'Ops' was deleted (#4799)."
        )
    assert len(synced) == 2
    assert told == []
    details = reroute.audit_details(done)
    assert [d["group_ids"] for d in details["rerouted_decisions"]] == [[G3], [G3]]


@pytest.mark.asyncio
async def test_a_decision_with_nobody_to_answer_it_tells_the_administrators_at_once(monkeypatch: Any) -> None:
    _patch(monkeypatch)
    item = _item([G1])
    told: list[Any] = []

    async def _sync(_db: Any, _item: Any, _to: str) -> None:
        return None

    async def _notify(_db: Any, reroutes: Any, *, why: str) -> list[str]:
        told.append((list(reroutes), why))
        return ["admin"]

    monkeypatch.setattr(reroute, "_sync_open_decision", _sync)
    monkeypatch.setattr(reroute, "notify_admins_unreachable", _notify)
    done = await reroute.reroute_off_groups(_Db([item]), [G1], why="its group lost its last active member")
    assert [r.to for r in done] == ["administrators"]
    assert item.waits_for_group_ids is None and item.waits_for_user_id is None
    assert told and told[0][0][0].item_id == str(item.id)


@pytest.mark.asyncio
async def test_no_group_reroutes_nothing() -> None:
    assert await reroute.reroute_off_groups(_Db([]), [], why="x") == []


@pytest.mark.asyncio
async def test_only_groups_left_without_an_active_member_are_rerouted(monkeypatch: Any) -> None:
    async def _live(_db: Any, ids: Any) -> set[str]:
        return {G2} & {str(i) for i in ids}

    calls: list[Any] = []

    async def _off(_db: Any, ids: Any, *, why: str) -> list[reroute.Reroute]:
        calls.append(list(ids))
        return [reroute.Reroute(item_id="i", title="t", to="administrators")]

    monkeypatch.setattr(reroute, "groups_with_active_member", _live)
    monkeypatch.setattr(reroute, "reroute_off_groups", _off)
    out = await reroute.reroute_emptied_groups(_Db([]), [G1, G2], why="w")
    assert calls == [[G1]]
    assert list(out) == [G1]


def test_the_administrators_entry_names_every_decision() -> None:
    one = reroute.unreachable_entry([reroute.Reroute(item_id="a", title="Gate", to="administrators")], why="w")
    assert one["title"].startswith("A decision has nobody to answer it")
    many = reroute.unreachable_entry(
        [reroute.Reroute(item_id=str(i), title=f"Gate {i}", to="administrators") for i in range(12)], why="w"
    )
    assert many["title"] == "12 decisions have nobody to answer them"
    assert "and 2 more" in many["summary"]
    assert len(many["work_items"]) == 12


def test_the_routed_clause_reads_the_json_key_of_each_group() -> None:
    from sqlalchemy.dialects import postgresql

    make_dialect: Any = postgresql.dialect
    dialect = make_dialect()
    sql = str(reroute.routed_to_clause([G1]).compile(dialect=dialect))
    assert "waits_for_group_ids" in sql and "needs_human" in sql
    assert str(reroute.routed_to_clause([]).compile(dialect=dialect)) == "false"


def test_the_paths_that_lose_a_group_reroute() -> None:
    from app.api import auth_sso
    from app.api.v1 import groups, scim

    delete = inspect.getsource(groups.delete_group)
    assert "count_routed_to" in delete and "force" in delete and "HTTP_409_CONFLICT" in delete
    assert "reroute_if_emptied" in inspect.getsource(groups.remove_member)
    assert "reroute_off_groups" in inspect.getsource(scim.delete_group)
    assert "reroute_emptied_groups" in inspect.getsource(scim._change_members)
    sync = inspect.getsource(auth_sso._sync_user_groups)
    assert "_reroute_emptied" in sync
    assert 'action="create"' in sync and 'entity_type="group"' in sync and "from SAML claim" in sync
