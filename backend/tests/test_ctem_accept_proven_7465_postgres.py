# SPDX-License-Identifier: Apache-2.0

"""#7465 on PostgreSQL: an accept names every device a check proved exposed, and counts each one once.

The case is opened by one drift signal about one OpenAEV asset, then a check proves the port open on three. The cards
are filed and answered through the work item service, on real signals, cases and inventory rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import String, cast, select

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_table, case_open, case_stall, proven_devices, risk_facts
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.core import folded_text
from app.services.ctem.decisions import gate_answer as answers
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import acceptance_cover
from tests import test_ctem_accept_covers_7282_postgres as covers
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

world = base.world
_platform = covers._platform
_file, _answer, _entry, _line = covers._file, covers._answer, covers._entry, covers._line

THREE = ("srv-a", "lap-c", "lap-d")
ALL = "Accepting covers 3 devices: lap-c, lap-d, srv-a."


def _ref(host: str) -> str:
    return f"openaev asset {uuid.uuid5(uuid.NAMESPACE_DNS, host)}"


def _drift(host: str, **evidence: Any) -> dict[str, Any]:
    """The fields of a surface-drift signal about the OpenAEV asset of *host*."""
    return {
        "trigger_path": "surface_drift", "subject_kind": "asset", "subject_ref": _ref(host),
        "subject_label": host, "source_provider": "openaev", "lens": "outside",
        "evidence": {"cve_id": None, "cvss": None, "epss": None, **evidence},
    }  # fmt: skip


#: The key the first drift signal opened the case on.
KEYS = [f"close_exposure:asset/{_ref('srv-a')}"]


async def _check(world: Any, *hosts: str, result: str = "failed", minutes: int = 0, **over: Any) -> dict[str, Any]:
    """An active check on *hosts*, resolved to the inventory assets as the writer of a validation does."""
    async with world.sessions() as session:
        rows = (await session.execute(select(OrganizationAsset))).scalars().all()
    ids = {folded_text.fold(row.name): str(row.id) for row in rows}
    known = [h for h in hosts if folded_text.fold(h) in ids]
    entry = {
        "provider": "openaev", "kind": "simulation", "ref": uuid.uuid4().hex, "result": result, "conclusive": True,
        "source_mode": "active", "evidence_type": "exposure", "scope": "case_assets", "asset_count": len(hosts),
        "at": (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(), "run_order": list(hosts),
        "assets": [
            {
                "asset_id": ids[folded_text.fold(h)], "name": h, "matched": h,
                "source_ids": [{"source": "openaev", "external_id": _ref(h).rsplit(" ", 1)[1]}],
            }
            for h in known
        ],
    }  # fmt: skip
    if missing := [h for h in hosts if h not in known]:
        entry["unresolved"] = missing
    return {**entry, **over}


async def _case(
    world: Any, *checks: dict[str, Any], kind: str = "close_exposure", signal: dict[str, Any] | None = None
) -> uuid.UUID:
    async with world.sessions() as session:
        case = CtemCase(
            organization_id=world.org, vertical="cyber", title="Close the exposure of three servers",
            remediation_kind=kind, keys=KEYS, state="waiting_decision", state_since=base.NOW,
            validations=list(checks),
        )  # fmt: skip
        session.add(case)
        await session.commit()
        held: uuid.UUID = case.id
    await covers._join(world, held, "srv-a", **(signal or _drift("srv-a")))
    return held


async def _partly(world: Any, *card: Any) -> tuple[uuid.UUID, dict[str, Any]]:
    """A case and its card, filed before a check proved two more servers exposed."""
    case_id = await _case(world)
    item = await _file(world, case_id, *card)
    await _record(world, case_id, await _check(world, *THREE))
    return case_id, item


async def _state(world: Any, case_id: uuid.UUID) -> str:
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        return str(case.state)


async def _record(world: Any, case_id: uuid.UUID, *checks: dict[str, Any]) -> None:
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        case.validations = [*case.validations, *checks]
        await session.commit()


async def _opens(world: Any, host: str, **over: Any) -> bool:
    """Whether a new drift signal about *host* opens a case: no entry holds it."""
    async with world.sessions() as session:
        signal = world.signal(host, **{**_drift(host), **over})
        session.add(signal)
        await session.flush()
        reading = await acceptance_cover.covering(session, signal, vertical="cyber", now=datetime.now(UTC))
        opened = await case_open.open_from_signal(session, signal, now=datetime.now(UTC))
        await session.rollback()
        assert bool(reading.held) == (opened is None)
        return opened is not None


def _names(entry: CtemAcceptedRisk) -> set[str]:
    return {name for raw in entry.covers for name in raw.get("names", [])}


async def test_a_reference_beside_a_hostname_is_no_second_device(world: Any) -> None:
    item = await _file(world, await _case(world))
    assert _line(item["ask"]) == "Accepting covers 1 device: srv-a."
    offer = item["payload"][ledger.OFFER_KEY]
    assert [raw["names"] for raw in offer["items"]] == [["srv-a"]]


async def test_the_first_card_covers_every_proven_server_and_ends_the_case(world: Any) -> None:
    """#7484: a server a check proved exposed is a device of the case, so the card names it with the others."""
    case_id = await _case(world, await _check(world, *THREE))
    item = await _file(world, case_id)
    assert _line(item["ask"]) == ALL and any(ALL in said for said in item["warnings"])
    await _answer(world, item["id"])
    assert _names(await _entry(world)) == set(THREE) and await _state(world, case_id) == "accepted_risk"
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        rows = {d.name: d.row["state"] for d in await case_asset_table.device_rows(session, case) or []}
    assert rows == dict.fromkeys(THREE, "accepted"), "the card, the ledger and the table name the same servers"


async def test_the_ledger_and_the_case_name_the_servers_an_earlier_card_leaves_out(world: Any) -> None:
    case_id, item = await _partly(world)
    assert _line(item["ask"]) == "Accepting covers 1 device: srv-a."

    await _answer(world, item["id"])
    entry = await _entry(world)
    assert _names(entry) == {"srv-a"} and entry.case_id == case_id and entry.reason and entry.expires_at
    assert entry.decision_item_id == uuid.UUID(item["id"])
    assert await _state(world, case_id) == "analyzing", "the case is open on the rest, and waits on nobody"
    async with world.sessions() as session:
        said = (await session.execute(select(CtemCaseEvent.reason).where(CtemCaseEvent.kind == "note"))).scalars().all()
        assert any("a check proved them exposed: lap-c, lap-d" in str(note) for note in said)
        case = await session.get(CtemCase, case_id)
        rows = {d.name: d.row["state"] for d in await case_asset_table.device_rows(session, case) or []}
        assert rows == {"srv-a": "accepted", "lap-c": "exposed", "lap-d": "exposed"}
        await ledger.settle(session, now=datetime.now(UTC))
        await session.commit()
        held = await session.scalar(select(CtemSignal.case_id).where(CtemSignal.subject_ref == _ref("srv-a")))
        assert held == case_id, "the signal of an open case stays on it"
    assert (await _entry(world)).id == entry.id, "the sweep keeps the accepted part of an open case"
    assert not await _opens(world, "srv-a")
    assert await _opens(world, "lap-c") and await _opens(world, "lap-d")


async def test_the_next_card_covers_every_server_left_and_ends_the_case(world: Any) -> None:
    case_id, first = await _partly(world)
    await _answer(world, first["id"])
    second = await _file(world, case_id, covers._ask(question="Accept the risk on the other servers?"))
    assert second["id"] != first["id"]
    assert _line(second["ask"]) == ALL
    await _answer(world, second["id"])
    entry = await _entry(world)
    assert _names(entry) == set(THREE) and entry.origin == "case"
    assert await _state(world, case_id) == "accepted_risk"
    for host in THREE:
        assert not await _opens(world, host)


async def test_a_partly_accepted_decision_is_applied_once_and_never_holds_the_next_card(world: Any) -> None:
    case_id, first = await _partly(world, covers.REMEDIATION_ASK, "remediation")
    await _answer(world, first["id"], "accept_risk")
    key = f"ctem:remediation:{case_id}"
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        with pytest.raises(rules.CaseRuleError, match="accepted a part of the case"):
            await answers.answered_acceptance(session, case, first["id"], now=datetime.now(UTC))
        row = await session.get(WorkItem, uuid.UUID(first["id"]))
        assert row.status == "open", "its owner's run reads the answer and files the next decision"
        row.status, row.completed_at = "done", datetime.now(UTC)
        await session.commit()
        assert await risk_facts.held_decision(session, case, key, []) is None
        row.status = "cancelled"
        await session.commit()
        waits = select(case_stall._waits_on_someone(cast(CtemCase.id, String))).where(CtemCase.id == case_id)
        assert (await session.scalar(waits)) is False, "the sweep sees that the case waits on nobody"
    second = await _file(world, case_id, covers.REMEDIATION_ASK, "remediation")
    await _answer(world, second["id"], "B")
    async with world.sessions() as session:
        row = await session.get(WorkItem, uuid.UUID(second["id"]))
        row.status, row.completed_at = "done", datetime.now(UTC) + timedelta(seconds=1)
        await session.commit()
        case = await session.get(CtemCase, case_id)
        held = await risk_facts.held_decision(session, case, key, [])
        assert held is not None and held[0] == "done", "the answer to the next card holds: no card loops"


async def test_a_server_proven_after_the_card_is_left_out_of_the_answer(world: Any) -> None:
    case_id = await _case(world)
    item = await _file(world, case_id)
    await _record(world, case_id, await _check(world, *THREE))
    await _answer(world, item["id"])
    assert _names(await _entry(world)) == {"srv-a"} and await _state(world, case_id) == "analyzing"


async def test_a_newer_pass_takes_its_server_off_and_a_pending_check_does_not(world: Any) -> None:
    case_id = await _case(
        world,
        await _check(world, *THREE),
        await _check(world, "lap-c", result="passed", minutes=5),
        await _check(world, "lap-d", result="pending", minutes=6),
    )
    line = _line((await _file(world, case_id))["ask"])
    assert line == "Accepting covers 2 devices: lap-d, srv-a."


async def test_a_newer_pass_on_all_of_them_leaves_the_case_as_before(world: Any) -> None:
    failed, passed = await _check(world, *THREE), await _check(world, *THREE, result="passed", minutes=5)
    case_id = await _case(world, failed, passed)
    item = await _file(world, case_id)
    assert _line(item["ask"]) == "Accepting covers 1 device: srv-a."
    await _answer(world, item["id"])
    assert await _state(world, case_id) == "accepted_risk"


@pytest.mark.parametrize(
    ("named", "checked"),
    [
        ({"hostnames": ["LAP-B"]}, "LAP-B.corp.example"),
        ({"hostnames": ["web-1"], "ips": ["203.0.113.7"]}, "203.0.113.7"),
    ],
    ids=["another name", "its address"],
)
async def test_a_server_a_signal_names_otherwise_is_not_left_out(world: Any, named: Any, checked: str) -> None:
    case_id = await _case(world, await _check(world, checked), signal=_drift("lap-b", **named))
    item = await _file(world, case_id)
    assert _line(item["ask"]).startswith("Accepting covers 1 device: ") and "Not covered" not in _line(item["ask"])
    await _answer(world, item["id"])
    assert await _state(world, case_id) == "accepted_risk"


async def test_a_server_the_inventory_does_not_hold_is_named_too(world: Any) -> None:
    case_id = await _case(world, await _check(world, "srv-a", "ghost-1"))
    assert _line((await _file(world, case_id))["ask"]) == "Accepting covers 2 devices: ghost-1, srv-a."


async def test_a_group_a_check_ran_on_is_no_server(world: Any) -> None:
    case_id = await _case(world, await _check(world, "srv-a", "All servers", scope="group"))
    assert _line((await _file(world, case_id))["ask"]) == "Accepting covers 1 device: srv-a."


async def test_a_case_that_names_no_server_of_its_own_offers_the_proven_ones(world: Any) -> None:
    case_id = await _case(world, await _check(world, *THREE))
    async with world.sessions() as session:
        [signal] = (await session.execute(select(CtemSignal))).scalars()
        signal.subject_kind, signal.subject_ref = "identity", "an-account"
        signal.evidence = {"cve_id": None}
        await session.commit()
    line = _line((await _file(world, case_id))["ask"])
    assert "3 devices: lap-c, lap-d, srv-a." in line and "Not covered" not in line


async def test_a_case_not_led_by_its_checks_reads_as_before(world: Any) -> None:
    case_id = await _case(world, await _check(world, *THREE), kind="patch")
    item = await _file(world, case_id)
    assert _line(item["ask"]) == "Accepting covers 1 device: srv-a."
    await _answer(world, item["id"])
    assert await _state(world, case_id) == "accepted_risk"


async def test_a_case_accepted_on_its_page_covers_the_proven_servers_by_name(world: Any) -> None:
    case_id = await _case(world, await _check(world, *THREE))
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        await store.update_case(
            session, case, actor=str(world.person), actor_kind="user", state="accepted_risk", reason="isolated",
            owner_user_id=world.person, accepted_until=datetime.now(UTC) + timedelta(days=30),
        )  # fmt: skip
        await session.commit()
    assert _names(await _entry(world)) == set(THREE) and await _state(world, case_id) == "accepted_risk"


async def test_a_card_that_said_nothing_accepts_no_proven_server(world: Any) -> None:
    case_id = await _case(world, await _check(world, *THREE))
    item = await _file(world, case_id)
    async with world.sessions() as session:
        row = await session.get(WorkItem, uuid.UUID(item["id"]))
        row.payload = {k: v for k, v in row.payload.items() if k != ledger.OFFER_KEY}
        await session.commit()
    await _answer(world, item["id"])
    assert _names(await _entry(world)) == {"srv-a"} and await _state(world, case_id) == "analyzing"


async def test_servers_that_cannot_be_read_are_said_and_nothing_is_accepted(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = await _case(world, await _check(world, *THREE))
    item = await _file(world, case_id)

    async def unread(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(case_asset_table, "device_rows", unread)
    with pytest.raises(Exception, match="could not be read"):
        await _answer(world, item["id"])
    assert await _state(world, case_id) == "waiting_decision"
    other = await _case(world, await _check(world, *THREE))
    filed = await _file(world, other)
    assert "Accepting covers" not in filed["ask"]["context"] and ledger.OFFER_KEY not in filed["payload"]


@pytest.mark.parametrize(
    "evidence",
    [{}, {"hostnames": [], "ips": ["203.0.113.9"]}, {"hostnames": []}],
    ids=["hostname", "address alone", "nothing but the reference"],
)
async def test_an_entry_stored_with_the_reference_still_holds_its_signals(world: Any, evidence: Any) -> None:
    case_id = await _case(world, signal=_drift("srv-a", **evidence))
    await _answer(world, (await _file(world, case_id))["id"])
    async with world.sessions() as session:
        [entry] = (await session.execute(select(CtemAcceptedRisk))).scalars()
        [raw] = entry.covers
        ips = evidence.get("ips") or []
        hosts = [] if "hostnames" in evidence else ["srv-a"]
        entry.covers = [{**raw, "names": [_ref("srv-a"), *hosts], "addresses": ips}]
        await session.commit()
    assert not await _opens(world, "srv-a", evidence=_drift("srv-a", **evidence)["evidence"])


@pytest.mark.parametrize("evidence", [{}, {"hostnames": [], "ips": ["203.0.113.9"]}], ids=["hostname", "address alone"])
async def test_an_entry_on_a_flaw_stored_with_the_reference_still_holds_its_signals(world: Any, evidence: Any) -> None:
    about = {k: v for k, v in _drift("srv-a").items() if k not in ("trigger_path", "evidence")}
    about["evidence"] = {"cve_id": base.CVE, "cvss": 7.8, "epss": 0.02, "hostnames": ["srv-a"], **evidence}
    case_id = await _case(world, kind="patch", signal=about)
    await _answer(world, (await _file(world, case_id))["id"])
    async with world.sessions() as session:
        [entry] = (await session.execute(select(CtemAcceptedRisk))).scalars()
        hosts = [n for n in _names(entry) if n == "srv-a"]
        entry.covers = [
            {**raw, "names": [_ref("srv-a"), *hosts], "addresses": evidence.get("ips") or []} for raw in entry.covers
        ]
        await session.commit()
        signal = world.signal("srv-a", **about)
        reading = await acceptance_cover.covering(session, signal, vertical="cyber", now=datetime.now(UTC))
        assert reading.held and reading.compared


async def test_no_demo_case_is_read(world: Any) -> None:
    async with world.sessions() as session:
        case = CtemCase(remediation_kind="close_exposure", demo=True, validations=[await _check(world, "srv-a")])
        assert await proven_devices.of_case(session, case) == []
