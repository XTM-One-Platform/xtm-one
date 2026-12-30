# SPDX-License-Identifier: Apache-2.0

"""#7337 on PostgreSQL: a person opens a case by hand, from signals or from nothing.

Every request goes through the API; the signals, cases, members and inventory are real rows. No integration is
connected and no model is called: what is tested here is Community Edition.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.api import deps
from app.api.v1 import ctem_cases as api
from app.core.database import get_db
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset
from app.models.user import User
from app.services.ctem.cases import (
    case_asset_retire,
    case_drift_declared,
    case_open,
    case_rescope,
    case_rescope_run,
    case_unaffected_close,
    signal_record,
)
from app.services.ctem.cases.signal_admission import evaluate_after_record
from app.services.ctem.core import access, sweep_round
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import fix_resolution, open_cases, opening_pause, person_choice
from app.services.ctem.signals import signals
from tests import test_ctem_decision_devices_6703_postgres as decisions
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

CVE, OTHER, NOW = base.CVE, base.OTHER, base.NOW
world = base.world
REASON = "The auditor asked for it"
RIGHTS = {"decide": frozenset({"ctem.cases.decide"}), "view": frozenset({"ctem.cases.view"}), "none": frozenset()}


class _Api:
    """The case API over the world of #6685, called as one person at a time."""

    def __init__(self, world: Any, people: dict[str, User]) -> None:
        self.world, self.people = world, people

    async def call(self, method: str, path: str, *, who: str = "decide", **kwargs: Any) -> httpx.Response:
        app = FastAPI()
        app.include_router(api.router, prefix="/ctem-cases")
        app.dependency_overrides[deps.get_current_user] = lambda: self.people[who]

        async def session() -> AsyncIterator[Any]:
            async with self.world.sessions() as db:
                yield db
                await db.commit()

        app.dependency_overrides[get_db] = session
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, f"/ctem-cases{path}", **kwargs)

    async def open(self, *ids: uuid.UUID, who: str = "decide") -> httpx.Response:
        return await self.call("POST", "", who=who, json={"signal_ids": [str(i) for i in ids], "reason": REASON})

    async def preview(self, *ids: uuid.UUID) -> Any:
        answer = await self.call("POST", "/preview", json={"signal_ids": [str(i) for i in ids]})
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def report(self, title: str, who: str = "decide", **fields: Any) -> httpx.Response:
        return await self.call("POST", "", who=who, json={"title": title, "reason": REASON, "severity": "P2", **fields})


@pytest.fixture
async def by_hand(world: Any, monkeypatch: pytest.MonkeyPatch) -> _Api:
    people = {
        name: User(id=uuid.uuid4(), email=f"{name}@example.com", full_name=f"Person {name}", role="user")
        for name in RIGHTS
    }
    async with world.sessions() as session:
        session.add_all(people.values())
        await session.commit()
        for person in people.values():
            session.expunge(person)
    held = {person.id: RIGHTS[name] for name, person in people.items()}

    async def capabilities(_db: Any, user_id: Any) -> frozenset[str]:
        return held.get(uuid.UUID(str(user_id)), frozenset())

    monkeypatch.setattr(access, "capabilities", capabilities)
    return _Api(world, people)


async def _held(world: Any, *hosts: str, code: str = "criticality_unknown", **over: Any) -> uuid.UUID:
    """A signal the gate keeps on the watchlist."""
    decision: dict[str, Any] = {"outcome": "watchlist", "state": "watchlist", "reason_code": code, "scope": {}}
    async with world.sessions() as session:
        row = world.signal(*hosts, **{"state": "watchlist", "decision": decision, **over})
        session.add(row)
        await session.commit()
        found: uuid.UUID = row.id
        return found


async def _get(world: Any, model: Any, key: Any) -> Any:
    async with world.sessions() as session:
        return await session.get(model, uuid.UUID(str(key)))


async def _events(world: Any, case_id: str, kind: str) -> list[CtemCaseEvent]:
    async with world.sessions() as session:
        query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == uuid.UUID(case_id), CtemCaseEvent.kind == kind)
        return list((await session.execute(query)).scalars())


async def test_a_watchlist_signal_opens_its_case_with_the_person_and_the_reason(world: Any, by_hand: _Api) -> None:
    signal = await _held(world, "srv-a")
    answer = await by_hand.open(signal)
    assert answer.status_code == 200, answer.text
    (case,) = answer.json()["cases"]
    assert case["created"] is True and case["severity"] == "P3" and answer.json()["refused"] == []
    (created,) = await _events(world, case["id"], "created")
    assert (created.actor, created.reason) == (str(by_hand.people["decide"].id), REASON)
    row = await _get(world, CtemSignal, signal)
    assert row.state == "case_opened" and str(row.case_id) == case["id"]
    assert row.decision["reason_code"] == person_choice.OPENED_BY_PERSON_CODE
    kept = row.decision["opened_by_person"]
    assert kept["previous_state"] == "watchlist" and kept["previous_reason_code"] == "criticality_unknown"
    # The person who opened it reads it at once, and nobody else owns it.
    page = await by_hand.call("GET", f"/{case['id']}")
    assert page.status_code == 200, page.text
    assert (await _get(world, CtemCase, case["id"])).owner_user_id == by_hand.people["decide"].id


async def test_the_next_sighting_leaves_the_case_open(world: Any, by_hand: _Api) -> None:
    seen = signals.SignalInput(
        trigger_path="new_vulnerability",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        lens="inside",
        observed_at=NOW,
        evidence={"cve_id": CVE, "cvss": 7.8, "assets": ["srv-a"]},
    )

    async def sight(evidence: dict[str, Any]) -> uuid.UUID:
        async with world.sessions() as session:
            row, created = await signal_record.record_signal(
                session,
                organization_id=world.org,
                signal=replace(seen, evidence={**seen.evidence, **evidence}),
                recorded_via="listener",
                recorded_by="system",
            )
            await evaluate_after_record(session, row, created=created)
            await session.commit()
            found: uuid.UUID = row.id
            return found

    signal = await sight({})
    assert (await _get(world, CtemSignal, signal)).state != "case_opened"
    (case,) = (await by_hand.open(signal)).json()["cases"]
    # Seen again as it was, then with a score that changed: the gate decides neither.
    for evidence in ({}, {"cvss": 3.1}):
        assert await sight(evidence) == signal
        row = await _get(world, CtemSignal, signal)
        assert row.state == "case_opened" and str(row.case_id) == case["id"]
        assert person_choice.opened_by_person(row)
    assert (await _get(world, CtemCase, case["id"])).state == "new"


async def test_one_case_per_fix_said_before_and_nothing_written(world: Any, by_hand: _Api) -> None:
    first, second = await _held(world, "srv-a"), await _held(world, "lap-c")
    other = await _held(world, "srv-a", cve=OTHER)
    said = await by_hand.preview(first, second, other)
    assert [c["created"] for c in said["cases"]] == [True, True]
    assert all(c["id"] is None for c in said["cases"])
    assert await world.count(CtemCase) == 0 and await world.count(CtemCaseEvent) == 0
    assert (await _get(world, CtemSignal, first)).state == "watchlist"

    done = (await by_hand.open(first, second, other)).json()
    assert [(c["title"], sorted(c["signal_ids"])) for c in done["cases"]] == [
        (c["title"], sorted(c["signal_ids"])) for c in said["cases"]
    ]
    assert {tuple(sorted(c["signal_ids"])) for c in done["cases"]} == {
        tuple(sorted((str(first), str(second)))),
        (str(other),),
    }
    assert await world.count(CtemCase) == 2
    # Both signals of a case this request opened say it was opened, never that it was open already.
    for signal in (first, second, other):
        row = await _get(world, CtemSignal, signal)
        assert row.decision["reason_code"] == person_choice.OPENED_BY_PERSON_CODE


def _named(update: str, product: str) -> dict[str, Any]:
    return {"recommended_update": update, "products": [product]}


async def test_the_flaws_of_one_update_are_one_case(world: Any, by_hand: _Api) -> None:
    """#7356: one case per update, and a flaw another update fixes on another product line is a case of its own."""
    old, new = _named("KB5001", "Widget Server 2022"), _named("KB5002", "Widget Server 2025")
    first = await _held(world, "srv-a", evidence=old)
    second = await _held(world, "srv-a", cve=OTHER, evidence=old)
    apart = await _held(world, "lap-c", evidence=new)
    said = await by_hand.preview(first, second, apart)
    done = (await by_hand.open(first, second, apart)).json()
    assert done["refused"] == [] and [c["title"] for c in said["cases"]] == [c["title"] for c in done["cases"]]
    assert {c["title"]: set(c["signal_ids"]) for c in done["cases"]} == {
        "Apply KB5001 to Widget Server 2022": {str(first), str(second)},
        "Apply KB5002 to Widget Server 2025": {str(apart)},
    }
    for case in done["cases"]:
        (created,) = await _events(world, case["id"], "created")
        assert created.to_value == (await _get(world, CtemCase, case["id"])).keys[0]
        (other,) = (await by_hand.call("GET", f"/{case['id']}")).json()["same_flaw_cases"]
        assert other["id"] != case["id"] and other["cves"] == [CVE]


async def test_one_request_takes_the_locks_of_its_fixes_in_one_order(
    world: Any, by_hand: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal holds the lock of its update and of its flaw: opened one by one, two requests could block each other."""
    crossed = [
        await _held(world, "srv-a", cve=max(CVE, OTHER), evidence=_named("KB5001", "Widget Server 2022")),
        await _held(world, "srv-a", cve=min(CVE, OTHER), evidence=_named("KB5002", "Widget Server 2025")),
    ]
    taken: list[str] = []
    hold = open_cases.hold_key_lock

    async def held(db: Any, organization_id: Any, vertical: str, key: str) -> None:
        taken.append(key)
        await hold(db, organization_id, vertical, key)

    monkeypatch.setattr(open_cases, "hold_key_lock", held)
    assert len((await by_hand.open(*crossed)).json()["cases"]) == 2
    order = list(dict.fromkeys(taken))
    assert len(order) == 4 and order == sorted(order)


async def test_an_open_case_of_the_same_fix_is_joined(world: Any, by_hand: _Api) -> None:
    opened = await world.open(world.signal("srv-a"))
    signal = await _held(world, "lap-c")
    (said,) = (await by_hand.preview(signal))["cases"]
    assert said["id"] == str(opened.id) and said["created"] is False
    (case,) = (await by_hand.open(signal)).json()["cases"]
    assert case["id"] == str(opened.id) and case["created"] is False
    joined = [e for e in await _events(world, case["id"], "signal") if e.issue == f"signal:{signal}"]
    assert [(e.actor, e.reason) for e in joined] == [(str(by_hand.people["decide"].id), REASON)]
    # The signal says it was added to an open case, and it is still the person's choice for every later pass.
    row = await _get(world, CtemSignal, signal)
    assert row.decision["reason_code"] == person_choice.JOINED_BY_PERSON_CODE
    assert row.decision["reason_params"] == {"by": "Person decide", "reason": REASON}
    assert row.decision["reason"] == f"added to an open case by Person decide: {REASON}"
    assert person_choice.opened_by_person(row)
    assert await world.count(CtemCase) == 1


@pytest.mark.parametrize("kind", ["not_relevant", "closed_by_decision", "fixed"])
async def test_a_fix_already_closed_opens_again(world: Any, by_hand: _Api, kind: str) -> None:
    await world.closed("srv-a", kind=kind)
    signal = await _held(world, "srv-a", code="not_relevant_same_devices")
    (case,) = (await by_hand.open(signal)).json()["cases"]
    assert case["created"] is True


async def test_a_service_with_nothing_to_upgrade_opens(world: Any, by_hand: _Api) -> None:
    signal = await _held(
        world,
        subject_kind="software",
        subject_ref="Acme Portal",
        subject_label="Acme Portal",
        evidence={"cve_id": None},
    )
    row = await _get(world, CtemSignal, signal)
    assert case_open.nothing_to_upgrade(row, fix_resolution.fix_of(row))
    (case,) = (await by_hand.open(signal)).json()["cases"]
    assert case["created"] is True


async def test_an_accepted_risk_stays_accepted(world: Any, by_hand: _Api) -> None:
    await decisions._accept(world, "srv-a")
    signal, free = await _held(world, "srv-a"), await _held(world, "srv-a", cve=OTHER)
    answer = (await by_hand.open(signal, free)).json()
    assert [(r["signal_id"], r["code"]) for r in answer["refused"]] == [(str(signal), person_choice.ACCEPTED_RISK)]
    assert [c["signal_ids"] for c in answer["cases"]] == [[str(free)]]
    row = await _get(world, CtemSignal, signal)
    assert row.state == "watchlist" and row.decision["reason_code"] == "criticality_unknown"


async def test_the_same_request_twice_is_one_case(world: Any, by_hand: _Api) -> None:
    signal = await _held(world, "srv-a")
    answers = await asyncio.gather(by_hand.open(signal), by_hand.open(signal))
    assert [a.status_code for a in answers] == [200, 200]
    first, second = sorted((a.json() for a in answers), key=lambda a: len(a["refused"]))
    refused = {"signal_id": str(signal), "label": CVE, "code": "already_in_case", "case_id": first["cases"][0]["id"]}
    assert second == {"cases": [], "refused": [refused]}

    reports = await asyncio.gather(by_hand.report("Open share"), by_hand.report("open  share"))
    assert [r.status_code for r in reports] == [200, 200], [r.text for r in reports]
    assert len({r.json()["cases"][0]["id"] for r in reports}) == 1
    assert sorted(r.json()["cases"][0]["created"] for r in reports) == [False, True]
    assert await world.count(CtemCase) == 2


async def test_who_may_open(world: Any, by_hand: _Api) -> None:
    signal = await _held(world, "srv-a")
    for who in ("view", "none"):
        assert (await by_hand.open(signal, who=who)).status_code == 403
        assert (await by_hand.report("Open share", who=who)).status_code == 403
    unknown = await by_hand.open(signal, uuid.uuid4())
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "Signal not found")
    unknown = await by_hand.report("Open share", asset_ids=[str(uuid.uuid4())])
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "Asset not found")
    assert await world.count(CtemCase) == 0 and await world.count(CtemSignal) == 1


async def test_a_pause_opens_nothing_and_says_so(world: Any, by_hand: _Api, monkeypatch: pytest.MonkeyPatch) -> None:
    async def paused(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(opening_pause, "is_on", paused)
    signal = await _held(world, "srv-a")
    ids = {"signal_ids": [str(signal)]}
    answers = [
        await by_hand.open(signal),
        await by_hand.call("POST", "/preview", json=ids),
        await by_hand.report("Open share"),
    ]
    assert [(a.status_code, a.json()["detail"]["code"]) for a in answers] == [(409, person_choice.PAUSED)] * 3
    assert await world.count(CtemCase) == 0 and await world.count(CtemSignal) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"reason": REASON},
        {"title": "Open share"},
        {"title": "Open share", "reason": "  "},
        {"title": "Open share", "reason": REASON, "signal_ids": [str(uuid.uuid4())]},
        {"severity": "P1", "reason": REASON, "signal_ids": [str(uuid.uuid4())]},
    ],
)
async def test_a_request_that_says_two_things_or_nothing_is_refused(by_hand: _Api, body: dict[str, Any]) -> None:
    assert (await by_hand.call("POST", "", json=body)).status_code == 422


async def test_a_case_from_nothing_is_worked_to_its_end_by_a_person(world: Any, by_hand: _Api) -> None:
    async with world.sessions() as session:
        asset = await session.scalar(select(OrganizationAsset.id).where(OrganizationAsset.name == "srv-a"))
    answer = await by_hand.report(
        "Backups are not encrypted", asset_ids=[str(asset)], owner_user_id=str(by_hand.people["view"].id)
    )
    assert answer.status_code == 200, answer.text
    (opened,) = answer.json()["cases"]
    assert opened["title"] == "Backups are not encrypted" and opened["severity"] == "P2" and opened["created"]
    path = f"/{opened['id']}"
    page = (await by_hand.call("GET", path)).json()
    assert page["title"] == opened["title"]
    case = await _get(world, CtemCase, opened["id"])
    assert case.owner_user_id == by_hand.people["view"].id and case.sla_due_at is not None
    assert case.remediation_kind == "manual"
    row = await _get(world, CtemSignal, opened["signal_ids"][0])
    assert row.source_provider == "manual" and row.decision["reconcile"]["assets"] == ["srv-a"]

    done = await by_hand.call("PATCH", path, json={"state": "resolved", "reason": "Encrypted", "evidence": "Checked"})
    assert done.status_code == 200, done.text
    again = await by_hand.call("PATCH", path, json={"state": "remediating", "reason": "One was missed"})
    assert again.status_code == 200, again.text
    assert (await _get(world, CtemCase, opened["id"])).state == "remediating"
    await by_hand.call("PATCH", path, json={"state": "resolved", "reason": "Encrypted", "evidence": "Checked"})
    # Reported again once closed: a new finding, a new case.
    later = await by_hand.report("Backups are not encrypted", asset_ids=[str(asset)])
    assert later.json()["cases"][0]["created"] is True and later.json()["cases"][0]["id"] != opened["id"]


async def test_a_case_with_no_asset_opens(world: Any, by_hand: _Api) -> None:
    (case,) = (await by_hand.report("A customer reported a leak")).json()["cases"]
    assert (await by_hand.call("GET", f"/{case['id']}")).status_code == 200
    async with world.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CtemCaseIssue)) == 1


# The passes that close a case on a judgement leave the one a person opened to that person.


async def _two_drifts(world: Any, by_hand: _Api) -> tuple[uuid.UUID, uuid.UUID]:
    """``(chosen, opened)``: the case a person opened, and the one the gate opened."""
    about: dict[str, Any] = {
        "trigger_path": "surface_drift",
        "subject_kind": "asset",
        "lens": "outside",
        "evidence": {"cve_id": None},
    }
    signal = await _held(world, subject_ref="one.example", subject_label="one.example", **about)
    (case,) = (await by_hand.open(signal)).json()["cases"]
    opened = await world.open(world.signal(subject_ref="two.example", subject_label="two.example", **about))
    return uuid.UUID(case["id"]), opened.id


async def test_the_daily_rescope_proposes_the_close_of_a_case_a_person_opened(
    world: Any, by_hand: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen, opened = await _two_drifts(world, by_hand)
    ended = case_rescope.Verdict(False, case_rescope.DECLARED, "declared since")
    monkeypatch.setattr(case_rescope, "decide_member", lambda *_a, **_k: ended)
    async with world.sessions() as session:
        done = await case_rescope_run.rescope(session, organization_id=world.org, dry_run=False)
        await session.commit()
    assert done["closed"] == 1, done
    assert (await _get(world, CtemCase, chosen)).state == "new"
    assert (await _get(world, CtemCase, opened)).state == "resolved"


async def test_the_unaffected_sweep_proposes_the_close_of_a_case_a_person_opened(
    world: Any, by_hand: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = await _held(world, "srv-a")
    (case,) = (await by_hand.open(signal)).json()["cases"]
    opened = await world.open(world.signal("lap-c", cve=OTHER))

    async def unaffected(*_a: Any, **_k: Any) -> Any:
        return [close_reasons.Verdict("srv-a", close_reasons.NOT_AFFECTED, "srv-a runs the fix")]

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(case_unaffected_close, "decide_case", unaffected)
    monkeypatch.setattr(case_unaffected_close, "close_hold", nothing)
    async with world.sessions() as session:
        for case_id in (uuid.UUID(case["id"]), opened.id):
            held = await session.get(CtemCase, case_id)
            await case_unaffected_close._settle_case(session, held, events=None, now=NOW, cache={})
        await session.commit()
    assert (await _get(world, CtemCase, case["id"])).state == "new"
    assert (await _get(world, CtemCase, opened.id)).state == "resolved"


async def _drift_signals(session: Any) -> list[CtemSignal]:
    query = select(CtemSignal).where(CtemSignal.trigger_path == "surface_drift").order_by(CtemSignal.case_id)
    return list((await session.execute(query)).scalars())


async def test_an_archived_asset_never_closes_the_case_a_person_opened(
    world: Any, by_hand: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen, opened = await _two_drifts(world, by_hand)

    async def archived(_db: Any, _org: Any, keys: list[str]) -> dict[str, Any]:
        return {k: case_asset_retire.Retirement(close_reasons.ARCHIVED, "r1", "scanner", "archived") for k in keys}

    monkeypatch.setattr(case_asset_retire, "_retired", archived)
    async with world.sessions() as session:
        rows, run = await _drift_signals(session), sweep_round.PassRun()
        done = await case_asset_retire._close_batch(session, rows, events=None, now=NOW, deadline=None, run=run)
        await session.commit()
    assert done == 1
    assert (await _get(world, CtemCase, chosen)).state == "new"
    assert (await _get(world, CtemCase, opened)).state == "resolved"


async def test_a_host_declared_since_never_closes_the_case_a_person_opened(
    world: Any, by_hand: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen, opened = await _two_drifts(world, by_hand)
    record = {"name": "one", "source": "manual", "matched_on": "name"}
    monkeypatch.setattr(case_drift_declared, "declared_record", lambda *_a: record)
    async with world.sessions() as session:
        rows, run = await _drift_signals(session), sweep_round.PassRun()
        done = await case_drift_declared._close_declared_batch(
            session, rows, events=None, now=NOW, deadline=None, run=run
        )
        await session.commit()
    assert done == 1
    assert (await _get(world, CtemCase, chosen)).state == "new"
    assert (await _get(world, CtemCase, opened)).state == "resolved"
