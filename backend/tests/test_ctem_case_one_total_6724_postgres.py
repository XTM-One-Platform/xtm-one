# SPDX-License-Identifier: Apache-2.0

"""#6724 on PostgreSQL: the case page and ``get_ctem_case`` give one device total, whatever the issues name.

An upgrade case with an issue that names no device lists every asset running the product on that issue (#2047). The page
then counted those assets as devices of the case, and the agents' read did not. Both are read here through the route
function and the tool themselves.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi import Response

from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.models.user import User
from app.services.builtin_tools.ctem_cases import build_ctem_case_tools
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import identifier_index
from app.services.ctem.assets import version_match as ctem_version_match
from app.services.ctem.cases import case_asset_table, view_generation
from app.services.ctem.reporting import case_consistency
from app.services.ctem.reporting import cases_view as ctem_cases_view
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database
from tests.test_ctem_cases_view_cache import FakeRedis
from tests.test_ctem_unaffected_close_hold_6661_postgres import NOW, _org
from tests.test_ctem_upgrade_case_one_device_list_6705_postgres import BELOW, FIX, _case, _device, _signal

pytestmark = pytest.mark.integration

#: The devices running the product: the first ones below the fix, the last ones on it.
RUNNING = {f"host-{n:02d}": BELOW if n < 7 else FIX for n in range(10)}
COUNTS = ("total", "to_act_on", "state_counts", "affected_count", "member_count", "inferred_count")


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    redis = FakeRedis()

    async def own_redis() -> Any:
        return redis

    monkeypatch.setattr(view_generation, "redis", own_redis)
    monkeypatch.setattr(ctem_cases_view, "_revalidate", lambda *_a, **_k: None)
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(ctem_version_match, "_read_memo", {})
    monkeypatch.setattr(ctem_version_match, "_reads_in_flight", {})
    monkeypatch.setattr(ctem_version_match, "_read_slots", None)
    identifier_index._identifier_memo.clear()
    yield
    identifier_index._identifier_memo.clear()


@pytest.fixture
async def db() -> AsyncIterator[ScratchDatabase]:
    async with scratch_database("ctemonetotal6724", tables=ALL_TABLES, extensions=("vector",)) as opened:
        yield opened


async def _world(session: Any) -> tuple[uuid.UUID, User]:
    """An organization whose devices run the product, and an administrator."""
    org = await _org(session)
    for name, version in RUNNING.items():
        await _device(session, org, name, version)
    admin = User(id=uuid.uuid4(), email="admin@test.local", full_name="Admin", hashed_password="x", role="admin")
    session.add(admin)
    await session.flush()
    return org, admin


async def _both(db: ScratchDatabase, session: Any, case: Any, admin: User) -> tuple[dict[str, Any], dict[str, Any]]:
    """*case* as its page and as ``get_ctem_case`` serve it, with the same table."""
    await session.commit()
    async with db.sessions() as own:
        page = await api.get_ctem_case(case.id, Response(), own, await own.get(User, admin.id))
    _defs, executor = build_ctem_case_tools(user_id=str(admin.id), agent_id=str(uuid.uuid4()))
    call = ToolCall(id=uuid.uuid4().hex, name="get_ctem_case", arguments={"case_id": str(case.id)})
    agent = json.loads(str((await executor.execute_tool(call)).content))
    ours, theirs = page["asset_table"], agent["asset_table"]
    assert {k: ours[k] for k in COUNTS} == {k: theirs[k] for k in COUNTS}
    assert (ours["closing"], ours["added"]) == (theirs["closing"], theirs["added"])
    assert page["asset_count"] == agent["asset_count"] == ours["total"]
    return page, agent


def _names(body: dict[str, Any]) -> set[str]:
    return {r["name"] for r in body["asset_table"]["rows"] if r["on_case"]}


async def test_an_issue_that_names_no_device_adds_none_to_a_case_that_names_some(db: ScratchDatabase) -> None:
    async with db.sessions() as session:
        org, admin = await _world(session)
        case = await _case(session, org, names="host-00", assets=[])
        await _signal(session, case, names="host-09")
        page, agent = await _both(db, session, case, admin)

    assert _names(page) == _names(agent) == {"host-00", "host-09"}
    assert (page["asset_table"]["total"], page["asset_table"]["to_act_on"]) == (2, 1)
    # The issue that names none keeps its list, and raises no count of a device of the case.
    (filled,) = [i for i in page["issues"] if i.get("assets_from") == versions.ASSETS_FROM_INVENTORY]
    assert set(filled["assets"]) == set(RUNNING)
    assert {a["name"]: a["issue_count"] for a in page["affected_assets"]["assets"]} == {"host-00": 1, "host-09": 1}
    assert page["affected_assets"]["asset_count"] == 2


async def test_a_case_whose_issues_name_no_device_is_about_every_device_running_the_product(
    db: ScratchDatabase,
) -> None:
    async with db.sessions() as session:
        org, admin = await _world(session)
        case = await _case(session, org, names=None, assets=[])
        # A host only a validation ran on is beside those devices, in both reads.
        ran = {"provider": "scan", "ref": "r1", "result": "inconclusive", "at": NOW.isoformat()}
        case.validations = [{**ran, "assets": [{"asset_id": str(uuid.uuid4()), "name": "lab-1"}]}]
        page, agent = await _both(db, session, case, admin)

    assert _names(page) == _names(agent) == set(RUNNING)
    assert (page["asset_table"]["total"], page["asset_table"]["to_act_on"]) == (10, 7)
    assert page["asset_count_source"] == agent["asset_count_source"] == "inventory"
    assert page["asset_table"]["added"]["total"] == 1


async def test_a_restricted_issue_is_never_filled_and_changes_no_count(db: ScratchDatabase) -> None:
    async with db.sessions() as session:
        org, admin = await _world(session)
        case = await _case(session, org, names="host-00")
        before, _agent = await _both(db, session, case, admin)
        session.add(CtemCaseIssue(case_id=case.id, source="opencti", external_id="not-theirs", open=True))
        after, _agent = await _both(db, session, case, admin)

    assert {"restricted": True} in after["issues"]
    assert not any(i.get("assets_from") for i in after["issues"])
    assert after["asset_table"]["total"] == 1
    assert {k: after["asset_table"][k] for k in COUNTS} == {k: before["asset_table"][k] for k in COUNTS}
    assert after["asset_table"]["closing"] == before["asset_table"]["closing"]


async def test_a_patch_case_reads_as_before(db: ScratchDatabase) -> None:
    async with db.sessions() as session:
        org, admin = await _world(session)
        case = await _case(session, org, names="host-00", assets=[])
        case.remediation_kind, case.fixed_versions = "patch", {"7-Zip": FIX}
        page, _agent = await _both(db, session, case, admin)

    assert not any(i.get("assets_from") for i in page["issues"])
    assert _names(page) == {"host-00"} and page["asset_table"]["total"] == 1
    assert page["asset_table"]["joined_count"] == 6


@pytest.mark.parametrize("answered", [False, True])
async def test_a_host_a_pending_evidence_request_names_is_the_device_of_the_case(
    db: ScratchDatabase, answered: bool
) -> None:
    """#7276: the host the case asks about comes before the gate's name matches, until the request is answered.

    The page once read no gate match when an evidence request named a host, so its table was empty and the agents' not:
    the page, the agents and the consistency report list the same device in both cases.
    """
    async with db.sessions() as session:
        org, admin = await _world(session)
        case = await _case(session, org, names=None, assets=[], primary_assets=[{"asset": "host-03"}])
        case.remediation_kind, case.product_label = "investigate", None
        asked = {"case_id": case.id, "actor": "agent", "kind": "evidence_request", "reason": "which build"}
        session.add(CtemCaseEvent(**asked, at=NOW, to_value="open", evidence="lab-9"))
        if answered:
            session.add(CtemCaseEvent(**asked, at=NOW + timedelta(minutes=1), to_value="answered"))
        page, agent = await _both(db, session, case, admin)
        report = await case_consistency._assets_of(session, case)
        weighed = await case_asset_table.device_rows(session, case)

    expected = "host-03" if answered else "lab-9"
    assert [a["name"] for a in page["assets"]] == ([] if answered else ["lab-9"])
    assert _names(page) == _names(agent) == {expected}
    # #7279: the close reads the same device, and a host no source and no reading proves exposed holds no close.
    assert weighed is not None and [(d.name, d.exposed) for d in weighed if d.row["on_case"]] == [(expected, False)]
    assert report is not None
    assert [a["name"] for a in report["inferred_assets" if answered else "asked_assets"]] == [expected]
    assert (page["asset_table"]["inferred_count"], page["asset_table"]["asked_count"]) == (
        (1, 0) if answered else (0, 1)
    )
    source = "gate_inferred" if answered else "evidence_request"
    assert page["asset_count_source"] == agent["asset_count_source"] == source
