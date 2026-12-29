# SPDX-License-Identifier: Apache-2.0

"""#6683 on PostgreSQL: a title that ends with a device count gives the devices of its case, whoever wrote it.

The inventory, the signals, the merge, the split, the sweep's pass, the case page and the tool are the real ones.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import select

from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAssetSource
from app.models.user import User
from app.services.builtin_tools import build_ctem_case_tools
from app.services.ctem.assets import identifier_index
from app.services.ctem.assets.case_devices import case_devices
from app.services.ctem.cases import case_merge, case_open, title_author
from app.services.ctem.cases import case_title_count as title_count
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases.patch_case_title import set_case_title
from app.services.ctem.scoping import pending_events
from app.services.inventory import asset_store
from app.tools.base import ToolCall
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_coverage_title_devices_6682_postgres import (
    MERGED_AWAY,
    NOW,
    SERVER,
    World,
    _card,
    _case,
    _signal,
    _world,
)

pytestmark = pytest.mark.integration

AGENT = "an-agent"
FLAWS = "Patch 26 flaws with update X"


@asynccontextmanager
async def _open(title: str, kind: str = "upgrade", key: str = "upgrade:x@1") -> AsyncIterator[World]:
    """A case of *kind* an agent titled *title*, over an inventory that holds one server under two names."""
    async with _world("Opened", SERVER) as world:
        async with world.sessions() as session:
            case = await session.get(CtemCase, world.case)
            assert case is not None
            case.remediation_kind, case.keys = kind, [key]
            await set_case_title(session, case, title, actor=AGENT, reason="r", now=NOW)
            await session.commit()
        yield world


async def _sweep(world: World, **kw: Any) -> int:
    async with world.sessions() as session:
        changed = await title_count.recount_open_titles(session, vertical="cyber", now=NOW, **kw)
        await session.commit()
        return changed


async def _title(world: World) -> str:
    return (await world.stored()).title


async def _page(world: World) -> dict[str, Any]:
    async with world.sessions() as session:
        user = await session.get(User, world.admin)
        return await api.get_ctem_case(world.case, Response(), session, user)


async def _recounts(world: World) -> list[tuple[str | None, str | None]]:
    return [(e.from_value, e.to_value) for e in await world.events("title") if e.actor == "system"]


async def _update(world: World, title: str) -> str:
    _defs, executor = build_ctem_case_tools(user_id=str(world.admin), agent_id=str(uuid.uuid4()))
    arguments = {"case_id": str(world.case), "title": title, "reason": "clearer"}
    answer = await executor.execute_tool(ToolCall(id=uuid.uuid4().hex, name="update_ctem_case", arguments=arguments))
    return answer.content if isinstance(answer.content, str) else str(answer.content)


@pytest.mark.parametrize(
    ("kind", "words"), [("upgrade", FLAWS), ("patch", "Patch the runtime flaw CVE-2026-1001"), ("patch", FLAWS)]
)
async def test_the_count_of_an_agents_title_follows_the_case_and_nothing_else_changes(kind: str, words: str) -> None:
    async with _open(f"{words} on 29 devices", kind) as world:
        for n in range(5):
            await world.join(f"host-{n}", opened=n > 0)
        # One server under two names is one device; the member closed at source counts.
        await world.join("srv-1")
        await world.join("srv-1.corp.example")
        assert await _sweep(world) == 1
        assert await _title(world) == f"{words} on 6 devices"
        page = await _page(world)
        assert (page["asset_count"], page["open_asset_count"]) == (6, 5)
        assert await _card(world) == f"Remediation decision: {words} on 6 devices"
        assert await _recounts(world) == [(f"{words} on 29 devices", f"{words} on 6 devices")]
        # A second pass writes nothing.
        assert await _sweep(world) == 0
        assert len(await _recounts(world)) == 1


async def test_a_case_down_to_one_device_still_follows_when_it_grows_back() -> None:
    async with _open(f"{FLAWS} on 29 devices") as world:
        await world.join("host-0")
        await _sweep(world)
        assert await _title(world) == f"{FLAWS} on 1 device"
        for n in range(1, 5):
            await world.join(f"host-{n}")
        await _sweep(world)
        assert await _title(world) == f"{FLAWS} on 5 devices"


async def test_two_names_that_become_one_asset_lower_the_count_with_no_new_signal() -> None:
    async with _open(f"{FLAWS} on 2 devices") as world:
        await world.join("srv-1")
        await world.join("the-old-name")
        assert await _sweep(world) == 0
        async with world.sessions() as session:
            source = (await session.execute(select(OrganizationAssetSource))).scalar_one()
            source.identifiers = {"hostname": ["srv-1.corp.example", "the-old-name"]}
            await session.commit()
        identifier_index._identifier_memo.clear()
        assert await _sweep(world) == 1
        assert await _title(world) == f"{FLAWS} on 1 device"


async def test_a_join_a_merge_and_a_split_move_the_count_at_once() -> None:
    async with _open(f"{FLAWS} on 9 devices") as world:
        await world.join("host-0")
        async with world.sessions() as session:
            joining = _signal(world.org, "host-1", "no_sensor", asset=MERGED_AWAY)
            joining.state = "confirmed"
            joining.trigger_path = "new_vulnerability"
            joining.evidence = {
                "case_fix": {"key": "upgrade:x@1", "kind": "upgrade", "title": "Upgrade X to 1", "fixed_version": "1"}
            }
            session.add(joining)
            await session.flush()
            joined = await case_open.open_from_signal(
                session, joining, events=pending_events.PendingEvents(), now=NOW
            )
            assert joined is not None and joined.id == world.case
            other = _case(world.org, "Another", "upgrade:y@1")
            other.remediation_kind = "upgrade"
            session.add(other)
            await session.commit()
        assert await _title(world) == f"{FLAWS} on 2 devices"
        moved = await world.join("host-2", on=other.id)
        async with world.sessions() as session:
            await case_merge.merge_cases(
                session,
                organization_id=world.org,
                vertical="cyber",
                target_id=world.case,
                source_ids=[other.id],
                actor=AGENT,
                reason="same fix",
                now=NOW,
            )
            await session.commit()
        assert await _title(world) == f"{FLAWS} on 3 devices"
        async with world.sessions() as session:
            await store.create_manual_case(
                session,
                organization_id=world.org,
                vertical="cyber",
                title="Host 2 apart",
                member_ids=[f"signal:{moved}"],
                visible={f"signal:{moved}"},
                actor=AGENT,
                now=NOW,
            )
            await session.commit()
        assert await _title(world) == f"{FLAWS} on 2 devices"


async def _product_member(world: World, *, recorded: bool) -> None:
    async with world.sessions() as session:
        session.add(CtemCaseIssue(case_id=world.case, source="openaev", external_id="finding-1", open=True))
        if recorded:
            signal = _signal(world.org, "CVE-2026-1001", "no_sensor", asset=MERGED_AWAY)
            signal.source_provider, signal.subject_kind = "openaev", "vulnerability"
            signal.trigger_path, signal.case_id = "proven_exploitable", world.case
            signal.evidence = {"source_issue": "openaev:finding-1", "assets": ["host-7", "srv-1.corp.example"]}
            session.add(signal)
        await session.commit()


async def test_the_devices_of_a_products_member_count_and_unknown_ones_change_nothing() -> None:
    async with _open(f"{FLAWS} on 9 devices") as world:
        await world.join("srv-1")
        await _product_member(world, recorded=False)
        assert await _sweep(world) == 0
        assert "could not all be read" in await _update(world, "Check X on 50 laptops")
    async with _open(f"{FLAWS} on 9 devices") as world:
        await world.join("srv-1")
        await _product_member(world, recorded=True)
        assert await _sweep(world) == 1
        assert await _title(world) == f"{FLAWS} on 2 devices"


async def test_an_unreadable_inventory_writes_nothing_and_refuses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _open(f"{FLAWS} on 1 device") as world:
        await world.join("srv-1")
        await world.join("srv-1.corp.example")

        async def unreadable(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("the inventory does not answer")

        with monkeypatch.context() as patched:
            patched.setattr(asset_store, "identifier_index", unreadable)
            identifier_index._identifier_memo.clear()
            assert await _sweep(world) == 0
            assert await _recounts(world) == []
            assert '"updated"' in await _update(world, "Check X on 19 Windows laptops")
        identifier_index._identifier_memo.clear()


async def test_a_coverage_title_an_agent_set_counts_the_open_devices() -> None:
    title = "Enrol the lab machines on 9 devices"
    async with _open(title, "restore_coverage", "restore_coverage:cause/xtm_one/no_sensor") as world:
        await world.join("host-0")
        await world.join("host-1")
        await world.join("host-2", opened=False)
        await world.daily_pass()
        assert await world.title() == "Enrol the lab machines on 2 devices"
        assert await _sweep(world) == 0
        assert len(await _recounts(world)) == 1
        # Recounted, it is still the title an agent set.
        async with world.sessions() as session:
            assert await title_author.title_set_by_someone(session, await world.stored())


async def test_a_pass_is_bounded_and_the_next_one_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    kept: dict[str, str] = {}

    async def cursor(_vertical: str) -> str:
        return kept.get("at", "")

    async def keep(_vertical: str, value: str) -> None:
        kept["at"] = value

    monkeypatch.setattr(title_count, "_cursor", cursor)
    monkeypatch.setattr(title_count, "_keep_cursor", keep)
    async with _open(f"{FLAWS} on 9 devices") as world:
        await world.join("host-0")
        async with world.sessions() as session:
            other = _case(world.org, "Update Y on 9 devices", "upgrade:y@1")
            other.remediation_kind = "upgrade"
            session.add(other)
            await session.commit()
        await world.join("host-1", on=other.id)
        assert [await _sweep(world, batch=1) for _ in range(3)] == [1, 1, 0]
        assert await _sweep(world, deadline=0.0) == 0


async def test_a_title_that_counts_more_devices_than_its_case_is_refused() -> None:
    async with _open("Check X") as world:
        await world.join("srv-1")
        answer = await _update(world, "Check X on 19 Windows laptops using Y")
        assert answer.startswith("Refused: the title counts 19 devices and the case holds 1 (srv"), answer
        assert await _title(world) == "Check X"
        assert await _card(world) == "Remediation decision: Check X"
        assert len(await world.events("title")) == 1


async def test_a_smaller_count_is_accepted_and_the_writer_is_told_what_the_case_holds() -> None:
    async with _open("Check X") as world:
        for n in range(6):
            await world.join(f"host-{n}")
        held = json.loads(await _update(world, "Check X on 2 laptops"))["updated"]["case_devices"]
        assert held["count"] == 6 and held["first"] == [f"host-{n}" for n in range(5)]
        assert "will become" not in held["note"]
        assert '"updated"' in await _update(world, "Patch X on Windows 11 laptops")
        held = json.loads(await _update(world, "Check X on 2 devices"))["updated"]["case_devices"]
        assert "will become 6" in held["note"]
        await _sweep(world)
        assert await _title(world) == "Check X on 6 devices"


async def test_a_case_that_lists_no_device_keeps_any_title() -> None:
    async with _open("Harden Y on 3 devices") as world:
        threat = await world.join("a threat")
        async with world.sessions() as session:
            row = await session.get(CtemSignal, uuid.UUID(threat))
            assert row is not None
            row.subject_kind = "threat"
            await session.commit()
        assert await _sweep(world) == 0
        held = json.loads(await _update(world, "Harden Y on 11 laptops"))["updated"]["case_devices"]
        assert held == {"count": 0, "note": "The case lists no device."}


async def test_the_ids_of_an_aikido_finding_are_no_devices() -> None:
    async with _open("Check X") as world:
        signal = await world.join("srv-1")
        async with world.sessions() as session:
            row = await session.get(CtemSignal, uuid.UUID(signal))
            assert row is not None
            row.source_provider = "aikido"
            row.evidence = {"code_repo_name": "acme/app", "assets": ["acme/app", "4242"]}
            row.decision = {**row.decision, "reconcile": {"unmatched_assets": ["acme/app", "4242"]}}
            await session.commit()
            devices = await case_devices(session, await world.stored())
            assert devices.count() == devices.open_count() == 1
            # The repository the inventory lacks may be a device of the case, its id never.
            assert devices.at_most() == 2
