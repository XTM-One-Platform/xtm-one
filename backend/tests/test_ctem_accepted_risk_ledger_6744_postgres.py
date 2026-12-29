# SPDX-License-Identifier: Apache-2.0

"""#6744 on PostgreSQL: one ledger holds the accepted risks, whatever they come from, and the fill writes it once."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.domain_settings import ExposurePolicySettings
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import acceptance_edit
from app.services.ctem.cases import cases_store as store
from app.services.ctem.decisions import gate_answer as answers
from app.services.ctem.risks import accepted_risk_edit as edits
from app.services.ctem.risks import accepted_risk_fill as fill
from app.services.ctem.risks import accepted_risk_view as views
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import accept_answers, acceptance_cover, acceptance_fill, acceptance_reach
from tests import test_ctem_decision_devices_6703_postgres as devices
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

A, B = base.CVE, base.OTHER
NOW = base.NOW
UNTIL = NOW + timedelta(days=90)
world = base.world


async def _direct(world: Any, *items: ledger.Item, until: Any = UNTIL, **over: Any) -> uuid.UUID:
    async with world.sessions() as session:
        row = ledger.add_direct(
            session,
            organization_id=world.org,
            vertical=over.pop("vertical", "cyber"),
            title="Accepted",
            items=items,
            facts=over.pop("facts", {"kev": False, "pir": False, "cvss": 7.8, "epss": 0.02}),
            owner=(None, None, "Security"),
            reason="compensating control",
            expires_at=until,
            accepted=ledger.Acceptance(via="direct"),
            actor="system",
            at=NOW,
        )
        await session.commit()
        held: uuid.UUID = row.id
        return held


async def _entries(world: Any) -> list[CtemAcceptedRisk]:
    async with world.sessions() as session:
        query = select(CtemAcceptedRisk).order_by(CtemAcceptedRisk.created_at)
        return list((await session.execute(query)).scalars())


async def _from_case(world: Any) -> uuid.UUID:
    await devices._accept(world, "srv-a")
    [entry] = await _entries(world)
    return entry.id


async def _from_a_person(world: Any) -> uuid.UUID:
    return await _direct(world, ledger.named_item(A, ["srv-a"]))


ORIGINS = [pytest.param(_from_case, id="case"), pytest.param(_from_a_person, id="direct")]


# ── the one question ────────────────────────────────────────────────────


@pytest.mark.parametrize("origin", ORIGINS)
async def test_an_entry_holds_the_same_whatever_it_comes_from(world: Any, origin: Any) -> None:
    entry = await origin(world)
    same = world.signal("SRV-A")
    assert await world.open(same) is None and same.state == "watchlist"
    assert base._decision(same)["reason_params"]["entry_id"] == str(entry)
    assert await world.open(world.signal("lap-b")) is not None
    assert await world.open(world.signal("srv-a", evidence={"cves": [A, B]})) is not None
    assert await world.open(world.signal("srv-a", kev=True)) is not None


@pytest.mark.parametrize("origin", ORIGINS)
async def test_an_ended_entry_holds_nothing_and_its_signals_are_judged_again(
    world: Any, origin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await origin(world)
    held = world.signal("srv-a")
    assert await world.open(held) is None
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry)
        ledger.end(session, row, actor="agent", at=NOW + timedelta(minutes=1), reason="fixed")
        await session.commit()
    from app.services.ctem.cases import settled_recheck as recheck

    async with world.sessions() as session:
        due = await recheck.accepted_due(session, NOW + timedelta(minutes=2), 10)
        assert [row.id for row in due] == [held.id]
        for case in (await session.execute(select(CtemCase))).scalars():
            case.state = "resolved"  # Ending the entry of a case takes the case with it (ctem_accepted_risk_edit).
        await session.commit()
    assert await world.open(world.signal("srv-a")) is not None


async def test_an_entry_expires_on_its_date_and_one_without_never_does(world: Any) -> None:
    dated = await _direct(world, ledger.named_item(A, ["srv-a"]), until=NOW + timedelta(days=1))
    await _direct(world, ledger.named_item(B, ["srv-a"]), until=None)
    async with world.sessions() as session:
        later = NOW + timedelta(days=4000)
        assert [e.expires_at for e in await ledger.entries_in_force(session, world.org, "cyber", now=later)] == [None]
        assert await ledger.settle(session, now=later) == 1
        row = await session.get(CtemAcceptedRisk, dated)
        assert ledger.status_of(row, later) == "expired" and row.history[-1]["change"] == "expired"
        assert await ledger.settle(session, now=later) == 0


async def test_an_entry_everywhere_holds_a_new_device_until_a_new_fact(world: Any) -> None:
    await _direct(world, ledger.named_item(A, []))
    assert await world.open(world.signal("lap-d")) is None
    assert await world.open(world.signal("lap-d", kev=True)) is not None


async def test_widening_an_entry_holds_the_later_signals_of_other_devices(world: Any) -> None:
    entry = await _from_case(world)
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry)
        wider = [ledger.stored_item(ledger.named_item(A, []))]
        assert ledger.amend(session, row, actor="agent", at=NOW, why="decided for every device", covers=wider)
        await session.commit()
    assert await world.open(world.signal("lap-d")) is None
    [row] = await _entries(world)
    assert row.history[-1]["reason"] == "decided for every device" and row.expires_at == UNTIL


async def test_a_product_covers_each_flaw_of_it(world: Any) -> None:
    await _direct(world, ledger.named_item("Example Server", []))
    decision = {"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}}
    of_it = {**decision, "reconcile": {"products": ["example server"]}}
    both = {**decision, "reconcile": {"products": ["example server", "other"]}}
    assert await world.open(world.signal("srv-a", decision=of_it)) is None
    assert await world.open(world.signal("srv-a", cve=B, decision=both)) is not None


async def test_an_asset_group_is_read_from_what_the_gate_resolved(world: Any) -> None:
    await _direct(world, ledger.named_item(A, ["Laptops"]))
    async with world.sessions() as session:
        inside, across = (frozenset({"lap-b", "laptops"}),), (frozenset({"lap-b", "laptops"}), frozenset({"srv-a"}))
        for reach, held in ((inside, 1), (across, 0)):
            reading = await acceptance_cover.covering(
                session, world.signal("lap-b"), vertical="cyber", now=NOW, reach=reach
            )
            assert len(reading.held) == held


async def test_entries_of_another_vertical_or_organization_hold_nothing(world: Any) -> None:
    await _direct(world, ledger.named_item(A, []), vertical="fraud")
    assert await world.open(world.signal("srv-a")) is not None


async def test_a_subject_that_is_no_flaw_is_covered_on_its_case(world: Any) -> None:
    """A silent device: the subject itself is what the person decided."""

    def silent(name: str) -> CtemSignal:
        fix = {"key": f"restore_coverage:edr/{name}", "kind": "restore_coverage", "title": f"Restore {name}"}
        signal: CtemSignal = world.signal(
            subject_kind="asset", subject_ref=name, subject_label=name, trigger_path="blind_spot",
            evidence={"cve_id": None, "case_fix": fix},
        )  # fmt: skip
        return signal

    await devices._accept(world, keys=["restore_coverage:edr/srv-a"], member=silent("srv-a"))
    again = silent("srv-a")
    assert await world.open(again) is None and base._code(again) == "accepted_no_new_fact"
    assert await world.open(silent("lap-b")) is not None


# ── the case writes its entry ───────────────────────────────────────────


async def _open_case(world: Any, *hosts: str) -> uuid.UUID:
    opened = await world.open(world.signal(*hosts))
    held: uuid.UUID = opened.id
    return held


async def _person(session: Any) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.com", full_name="Alex Doe")
    session.add(user)
    await session.flush()
    return user


async def test_accepting_correcting_and_reopening_a_case_follow_its_entry(world: Any) -> None:
    case_id = await _open_case(world, "srv-a")
    async with world.sessions() as session:
        user, case = await _person(session), await session.get(CtemCase, case_id)
        common: dict[str, Any] = {"actor": str(user.id), "actor_kind": "user", "now": NOW}
        far = NOW + timedelta(days=400)
        await store.update_case(
            session, case, state="accepted_risk", owner_user_id=user.id, reason="isolated", accepted_until=far, **common
        )
        await session.commit()
    [entry] = await _entries(world)
    assert (entry.accepted_by_user_id, entry.accepted_at, entry.accepted_via) == (user.id, NOW, "case")
    assert (entry.expires_at, entry.reason, entry.reason_source) == (far, "isolated", "person")
    assert entry.covers[0]["cves"] == [A] and entry.covers[0]["where"] == "devices"
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        await store.update_case(session, case, state="new", reason="again", **common)
        await session.commit()
    [entry] = await _entries(world)
    assert ledger.status_of(entry, NOW) == "ended" and entry.recheck_at == NOW


async def test_a_risk_with_no_end_date_is_a_person_s_choice(world: Any) -> None:
    case_id = await _open_case(world, "srv-a")
    async with world.sessions() as session:
        user, case = await _person(session), await session.get(CtemCase, case_id)
        said: dict[str, Any] = {"state": "accepted_risk", "owner_user_id": user.id, "reason": "decommissioned"}
        common: dict[str, Any] = {"actor": str(user.id), "actor_kind": "user", "now": NOW}
        with pytest.raises(store.rules.CaseRuleError, match="expiry date"):
            await store.update_case(session, case, **said, **common)
        none = ledger.Acceptance(by=user.id, at=NOW, no_end_date=True)
        await store.update_case(session, case, **said, **common, accepted=none)
        await session.commit()
        assert await store.expire_acceptances(session, now=NOW + timedelta(days=4000)) == 0
    [entry] = await _entries(world)
    assert entry.expires_at is None


def test_an_option_that_names_a_date_stores_that_date() -> None:
    option = {"key": "accept", "label": "Accept until 12 March 2027", "accepted_until": "2027-03-12"}
    assert str(answers.option_until(option)) == "2027-03-12 23:59:59+00:00"
    _, until = answers.option_acceptance("ctem.accept_risk", option, text="ok", accepted_until=None, now=NOW)
    assert until == answers.option_until(option)
    assert (
        answers.option_has_no_end({"accepted_until": "none"})
        and answers.option_until({"accepted_until": "none"}) is None
    )


# ── the one-time fill ───────────────────────────────────────────────────


async def _unfilled(world: Any, *hosts: str, **over: Any) -> uuid.UUID:
    case_id: uuid.UUID = await devices._accept(world, *hosts, **over)
    async with world.sessions() as session:
        await session.execute(delete(CtemAcceptedRisk))
        await session.commit()
    return case_id


async def _fill(world: Any) -> dict[str, int]:
    async with world.sessions() as session:
        counts = await acceptance_fill.fill_cases(session, now=NOW)
        await session.commit()
        return counts


async def test_until_the_fill_ran_nothing_opens_and_nothing_is_decided(world: Any) -> None:
    await _unfilled(world, "srv-a")
    waiting = world.signal("srv-a")
    assert await world.open(waiting) is None and waiting.state == "confirmed"
    assert (await _fill(world))["written"] == 1
    assert await _fill(world) == {}
    assert await world.open(world.signal("srv-a")) is None
    assert await world.open(world.signal("lap-b")) is not None


async def test_a_case_merged_after_the_acceptance_is_reported_and_not_covered(world: Any) -> None:
    case_id = await _unfilled(world, "srv-a")
    key = f"patch:vulnerability/{B.lower()}"
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        case.keys, case.title = [*case.keys, key], "Patch the flaw on 18 devices"
        merged = world.signal("lap-c", cve=B, case_id=case_id, state="case_opened")
        session.add(merged)
        await session.flush()
        # The merged case is older than the acceptance: its events move with their own times.
        session.add_all(
            [
                CtemCaseEvent(case_id=case_id, actor="system", kind="signal", issue=f"signal:{merged.id}",
                              at=NOW - timedelta(days=9)),
                CtemCaseEvent(case_id=case_id, actor="agent", kind="merge", from_value="x", to_value=key, at=NOW),
            ]
        )  # fmt: skip
        await session.commit()
    assert (await _fill(world))["to_confirm"] == 1
    [entry] = await _entries(world)
    assert {cve for item in entry.covers for cve in item.get("cves", [])} == {A} and key not in entry.keys
    assert entry.to_confirm == [
        {"code": fill.MERGED_LATER, "names": [B], "count": 1},
        {"code": fill.DEVICE_COUNT, "said": 18, "held": 1},
    ]


async def test_the_fill_says_who_accepted_and_whose_words_the_reason_is(world: Any) -> None:
    unknown, by_page, by_card = [await _unfilled(world, host) for host in ("srv-a", "lap-b", "lap-c")]
    async with world.sessions() as session:
        user = await _person(session)
        evidence = answers.ANSWERED_ACCEPT_EVIDENCE.format(agent="the platform", person=user.id, item=uuid.uuid4())
        at = NOW - timedelta(days=2)
        for case_id, said in ((by_page, None), (by_card, evidence)):
            session.add(
                CtemCaseEvent(
                    case_id=case_id, actor=str(user.id), kind="state", to_value="accepted_risk", at=at, evidence=said
                )
            )
        case = await session.get(CtemCase, by_card)
        case.accepted_reason = accept_answers.ANSWERED_ACCEPT_REASON.format(gate="ctem.accept_risk")
        await session.commit()
    counts = await _fill(world)
    assert (counts["written"], counts["no_person"], counts["no_reason_source"]) == (3, 1, 1)
    read = {e.case_id: (e.accepted_by_user_id, e.accepted_via, e.reason_source) for e in await _entries(world)}
    assert read == {unknown: (None, None, None), by_page: (user.id, None, "person"), by_card: (user.id, "card", "none")}


@pytest.mark.parametrize("stored", [True, False], ids=["decision kept", "decision gone"])
async def test_an_answer_that_is_no_accept_is_nobody_s_acceptance(world: Any, stored: bool) -> None:
    """#6752: the accept-risk card recorded a close as an accept; the entry is for a person to confirm."""
    case_id = await _unfilled(world, "srv-a")
    async with world.sessions() as session:
        user, item = await _person(session), uuid.uuid4()
        if stored:
            answer = {"option": "close_not_relevant", "text": "old device"}
            session.add(WorkItem(id=item, user_id=user.id, title="Accept", payload={"answer": answer}))
        evidence = answers.ANSWERED_ACCEPT_EVIDENCE.format(agent="the platform", person=user.id, item=item)
        said = {"case_id": case_id, "actor": str(user.id), "at": NOW - timedelta(days=2)}
        gate = {"kind": "gate", "from_value": "ctem.accept_risk", "to_value": "answered"}
        session.add(CtemCaseEvent(**said, **gate, evidence="close_not_relevant"))
        session.add(CtemCaseEvent(**said, kind="state", to_value="accepted_risk", evidence=evidence))
        await session.commit()
    counts = await _fill(world)
    assert (counts["written"], counts["to_confirm"], counts["no_person"]) == (1, 1, 1)
    [entry] = await _entries(world)
    assert (entry.accepted_by_user_id, entry.accepted_at, entry.accepted_via, entry.reason) == (None, None, None, "")
    assert entry.to_confirm == [
        {"code": fill.NOT_ACCEPTED, "option": "close_not_relevant", "decision_item_id": str(item)}
    ]
    # The fill opens nothing: the case keeps holding what it held.
    assert await world.open(world.signal("srv-a")) is None


@pytest.mark.parametrize(
    ("option", "label", "accepts"),
    [
        ("accept", "", True),
        ("accept_90d", "", True),
        ("set_now", "Set it now", True),
        ("B", "Close as accepted risk", True),
        ("B", "Close the case and accept the risk", True),
        ("close_not_relevant", "", False),
        ("dismiss", "Dismiss the case", False),
        ("B", "Close without accepting the risk", False),
        ("A", "Patch now", False),
    ],
)
def test_the_fill_reads_an_accept_only_where_the_option_says_it(option: str, label: str, accepts: bool) -> None:
    assert acceptance_fill.option_accepts(option, label) is accepts


async def test_a_case_whose_history_cannot_be_read_gets_an_entry_all_the_same(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = await _unfilled(world, "srv-a")

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ValueError("unreadable")

    monkeypatch.setattr(acceptance_fill, "fill_case", broken)
    assert (await _fill(world))["written"] == 1
    [entry] = await _entries(world)
    assert entry.case_id == case_id and entry.to_confirm == [{"code": fill.UNREAD}]


async def test_a_list_saved_in_the_policy_by_an_older_instance_moves_once(world: Any) -> None:
    line = {"subject": A.lower(), "scope": "", "owner": "Security", "expires_on": "2027-03-01", "reason": "why"}
    kept = {"subject": "Example", "scope": "", "owner": "Security", "expires_on": "soon", "reason": ""}
    for lines, written, left in (([line], 1, None), ([line, kept], 0, [kept])):
        async with world.sessions() as session:
            row = (await session.execute(select(ExposurePolicySettings))).scalar_one_or_none()
            row = row or ExposurePolicySettings(organization_id=world.org, settings={})
            row.settings = {"prioritization_policy": {"cvss_min": 7.0, "accepted_risks": lines}}
            session.add(row)
            await session.flush()
            assert await fill.fill_policy(session, now=NOW) == written
            await session.commit()
            await session.refresh(row)
            policy = row.settings["prioritization_policy"]
            assert policy["cvss_min"] == 7.0 and policy.get("accepted_risks") == left
    [entry] = await _entries(world)
    assert (entry.origin, entry.accepted_via, entry.owner_name) == ("direct", "policy", "Security")
    assert entry.covers == [{"cves": [A], "where": "everywhere"}] and entry.accepted_by_user_id is None


# ── a change says what it will do, then does it ─────────────────────────


async def _change(world: Any, entry: uuid.UUID, **change: Any) -> edits.Impact:
    """The impact announced, then the change made."""
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry)
        wanted = edits.Change(**change)
        edits.check(row, wanted, revision=None, now=NOW)
        read = await acceptance_reach.impact(session, row, wanted, now=NOW)
        await acceptance_edit.apply(
            session, row, wanted, actor="agent", actor_kind="agent", accepted=ledger.Acceptance(), why="why", now=NOW
        )
        await session.commit()
        return read


async def _sent_back(world: Any, monkeypatch: pytest.MonkeyPatch) -> int:
    """How many held signals the recheck pass sends back to the gate."""
    from app.services.ctem.scoping import scope_gate_store as gate

    sent: list[Any] = []

    async def decide(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        sent.extend(rows)
        return {}

    monkeypatch.setattr(gate, "_decide_again", decide)
    await world.recheck(after=60)
    return len(sent)


async def _two_held(world: Any) -> None:
    for host in ("srv-a", "lap-b"):
        assert await world.open(world.signal(host)) is None


async def test_ending_the_entry_of_a_case_reopens_it_and_judges_its_signals(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = await devices._accept(world, "srv-a", "lap-b")
    await _two_held(world)
    [entry] = await _entries(world)
    read = await _change(world, entry.id, end=True)
    assert (read.held, read.judged_again, read.reopens) == (2, 2, case_id)
    assert await _sent_back(world, monkeypatch) == 2
    async with world.sessions() as session:
        assert (await session.get(CtemCase, case_id)).state == "new"
    [entry] = await _entries(world)
    assert ledger.status_of(entry, NOW) == "ended" and len(entry.history) == 2


async def test_narrowing_judges_again_only_what_is_removed(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a", "lap-b"]))
    await _two_held(world)
    read = await _change(world, entry, items=(ledger.named_item(A, ["srv-a"]),))
    assert (read.held, read.judged_again, read.widens, read.reopens) == (2, 1, False, None)
    assert await _sent_back(world, monkeypatch) == 1


@pytest.mark.parametrize(
    "date",
    [
        pytest.param({"expires_at": NOW + timedelta(days=30)}, id="sooner"),
        pytest.param({"expires_at": NOW + timedelta(days=900)}, id="later"),
        pytest.param({"no_end_date": True}, id="none"),
    ],
)
async def test_narrowing_and_moving_the_date_at_once_judges_again_what_is_removed(
    world: Any, date: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a", "lap-b"]))
    await _two_held(world)
    read = await _change(world, entry, items=(ledger.named_item(A, ["srv-a"]),), **date)
    assert (read.held, read.judged_again) == (2, 1)
    assert await _sent_back(world, monkeypatch) == 1


async def test_an_entry_read_again_is_due_next_on_its_end_date(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import settled_recheck as recheck

    entry = await _direct(world, ledger.named_item(A, ["srv-a", "lap-b"]))
    await _two_held(world)
    until = NOW + timedelta(days=30)
    await _change(world, entry, items=(ledger.named_item(A, []),), expires_at=until)
    assert await _sent_back(world, monkeypatch) == 0
    async with world.sessions() as session:
        assert await recheck.accepted_due(session, NOW + timedelta(minutes=2), 10) == []
        await session.commit()
    [row] = await _entries(world)
    assert row.recheck_at == until
    async with world.sessions() as session:
        assert len(await recheck.accepted_due(session, until, 10)) == 2


async def test_a_date_a_reason_or_an_owner_moves_no_signal(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = await devices._accept(world, "srv-a", "lap-b")
    await _two_held(world)
    [entry] = await _entries(world)
    sooner, later = NOW + timedelta(days=5), NOW + timedelta(days=900)
    for change, wider in (({"expires_at": sooner}, False), ({"expires_at": later}, True), ({"reason": "new"}, False)):
        read = await _change(world, entry.id, **change)
        assert (read.held, read.judged_again, read.widens) == (2, 0, wider)
    assert await _sent_back(world, monkeypatch) == 0
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        assert (case.accepted_until, case.accepted_reason, case.state) == (later, "new", "accepted_risk")


async def test_widening_says_what_it_reaches_and_moves_nothing(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a"]))
    opened = await world.open(world.signal("lap-c"))
    read = await _change(world, entry, items=(ledger.named_item(A, []),))
    assert (read.reaches, read.judged_again, read.widens) == (1, 0, True)
    assert await _sent_back(world, monkeypatch) == 0
    async with world.sessions() as session:
        assert (await session.get(CtemCase, opened.id)).state == "new"


async def test_the_list_filters_counts_and_hides(world: Any) -> None:
    await devices._accept(world, "srv-a", "lap-b")
    await _two_held(world)
    await _direct(world, ledger.named_item("Example Server", []), until=None)
    await _direct(world, ledger.named_item(B, ["lap-c"]), until=NOW + timedelta(days=3))
    async with world.sessions() as session:

        async def listed(sees: bool = True, **wanted: Any) -> tuple[dict[str, Any], int]:
            rows, hidden = await views.read_rows(session, world.org, "cyber", now=NOW, sees=lambda _r: sees)
            page = views.page(rows, wanted, sort="expires_at", order="asc", offset=0, limit=10, now=NOW)
            return page, hidden

        page, hidden = await listed()
        assert hidden == 0 and page["counts"] == {"active": 3, "ending_soon": 1, "ended": 0, "all": 3}
        assert [row["expires_at"] is None for row in page["items"]] == [False, False, True]
        assert [row["signals_held"] for row in page["items"]] == [0, 2, 0]
        for wanted, count in (
            ({"origin": ["case"]}, 1), ({"covers": ["everywhere"]}, 1), ({"ends": ["none"]}, 1), ({"ends": ["14"]}, 1),
            ({"soon": True}, 1), ({"held": True}, 1), ({"search": "example"}, 1), ({"subject": ["named"]}, 1),
            ({"origin": ["direct"], "search": A}, 0),
        ):  # fmt: skip
            assert (await listed(**wanted))[0]["total"] == count, wanted
        page, hidden = await listed(sees=False)
        assert (page["total"], hidden) == (2, 1)


def test_an_ended_or_stale_entry_and_an_empty_place_are_refused() -> None:
    row = CtemAcceptedRisk(covers=[], history=[], expires_at=UNTIL, updated_at=NOW)
    with pytest.raises(edits.StaleRiskError):
        edits.check(row, edits.Change(reason="x"), revision="earlier", now=NOW)
    nowhere = ledger.Item(cves=frozenset({A}), where=ledger.DEVICES)
    for change in (edits.Change(reason=" "), edits.Change(expires_at=NOW), edits.Change(items=(nowhere,))):
        with pytest.raises(edits.RiskChangeError):
            edits.check(row, change, revision=None, now=NOW)
    row.ended_at = NOW
    with pytest.raises(edits.RiskChangeError, match="has ended"):
        edits.check(row, edits.Change(reason="x"), revision=None, now=NOW)
