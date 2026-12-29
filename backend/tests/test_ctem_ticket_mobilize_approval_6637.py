# SPDX-License-Identifier: Apache-2.0
"""#6637: an answered Mobilize decision counts as an approval only when its answer approves.

Before, any answered decision did: after a refusal or an answer in the person's own words, an agent's create
skipped the policy and the daily cap, and the ticket listed the decision's steps as approved at Mobilize.

- An option is read by its key and its label (``approves_mobilize``), for the ticket and for the case's move.
- An answer in words approves nothing by code: the agent that read it names the decision (``decision_item_id``).
- A later answer that approves nothing opens no new ticket and leaves the plan of the ticket the case has.
- Steps no person approved are listed under a heading that does not say they were.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_publish, remediation_preconditions
from app.services.ctem.cases import cases as rules
from app.services.ctem.decisions import gate_answer
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_case_tools import env  # noqa: F401
from tests.test_ctem_gate_answer_by_meaning_6279 import _decision, _Session
from tests.test_ctem_gate_answer_mobilize_handback_5892 import _answer, _no_open_keys, _waited  # noqa: F401
from tests.test_ctem_gate_answer_mobilize_handback_5892 import _case as _waiting_case
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    NOW,
    UNAPPROVED,
    Session,
    Sync,
    Tracker,
    _case,
    _created,
    _no_reads,
    _record,
    sync,
)

#: The readers themselves: the imported fixture replaces them in every test.
APPROVED_STEPS, UNAPPROVED_STEPS = tk.approved_steps, tk.unapproved_steps
FLAT = ["Block on every device"]
PILOT = ["Block on two devices", "Then block on every device"]
APPROVING = [
    ("open_ticket", "Open the ticket"),
    ("create_ticket", None),
    ("ticket_pilot", "Open the ticket for a pilot"),
    ("approve", "Approve"),
    ("A", "Open the ticket, no pilot"),
    ("no_pilot", "No pilot: open the ticket"),
    ("option_b", "Do not reimage: open the ticket"),
    ("patch_now", "Patch now, keep the exclusion"),
    ("a", "a) Yes, open the ticket"),
    ("open_ticket", "Open the ticket and hold the reboot until Monday"),
    ("A", "Open the ticket; the case stays open until the re-test"),
    ("A", "Yes, create a change request and keep the case open"),
    ("open_ticket_case_stays_open", None),
]
REFUSING = [
    "do_not_mobilize",
    "hold",
    "do_not_open",
    "no_ticket",
    "not_yet",
    "keep_open",
    "decline_ticket",
    "dismiss",
    "wait_for_retest",
    "close_not_exposed",
]
REFUSING_LABELS = [
    "Do not mobilize",
    "Don\u2019t open a ticket",
    "Hold until the re-test",
    "No, keep the case open",
    "Not now",
    "Handled by the owner, no ticket",
    "Open later",
    "Close the case",
    "Ask for more evidence",
    "Accept the risk",
    "The case stays open",
    "Handled by the owner, keep the case open",
    "Open ticket stays open",
    "Open no other ticket; the case stays open",
    "Open the case without a ticket and keep it open",
    "Open the ticket if the case stays open",
]


# 1. The rule ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("option", "label"), APPROVING)
def test_an_approving_option_still_approves(option: str, label: str | None) -> None:
    assert gate_answer.approves_mobilize(option, label)


@pytest.mark.parametrize("option", REFUSING)
def test_a_refusing_key_approves_nothing_whatever_its_label(option: str) -> None:
    assert not gate_answer.approves_mobilize(option)
    assert not gate_answer.approves_mobilize(option.replace("_", "-").upper(), "Option B")


@pytest.mark.parametrize("label", REFUSING_LABELS)
def test_a_refusing_label_approves_nothing_whatever_its_key(label: str) -> None:
    assert not gate_answer.approves_mobilize("B", label)


def test_words_without_an_option_approve_nothing_by_code() -> None:
    assert not gate_answer.approves_mobilize(None) and not gate_answer.approves_mobilize(" ", "Yes")


# 2. The case's move --------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("option", REFUSING)
async def test_a_refused_mobilize_never_moves_the_case_to_remediating(option: str) -> None:
    case = _waiting_case()
    db = await _answer(case, [_waited(case, NOW - timedelta(hours=1))], option=option)
    assert case.state == "waiting_decision" and not [r for r in db.added if r.kind == "state"]
    assert [r.to_value for r in db.added if r.kind == "gate"] == ["answered"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("option", "label"), APPROVING)
async def test_an_approved_mobilize_still_starts_the_remediation(option: str, label: str | None) -> None:
    case = _waiting_case()
    await _answer(case, [_waited(case, NOW - timedelta(hours=1))], option=option, label=label)
    assert case.state == "remediating"


# 3. Which decision a ticket reads ------------------------------------------------------------------------------


def _row(answer: dict[str, Any], steps: list[str], **payload: Any) -> tuple[Any, Any, Any, Any]:
    ask = {
        "options": [
            {"key": "open_ticket", "label": "Open the ticket"},
            {"key": "do_not_mobilize", "label": "Do not mobilize"},
            {"key": "B", "label": "Leave it for now"},
        ]
    }
    return uuid.uuid4(), {tk.STEPS_PAYLOAD_KEY: steps, **payload}, ask, answer


APPROVAL = _row({"option": "open_ticket"}, PILOT)
WRITTEN = _row({"text": "already reopened, the decision was not needed"}, FLAT)
REFUSED = _row({"option": "do_not_mobilize"}, FLAT)


def test_an_approval_alone_reads_as_before() -> None:
    standing = tk.standing_of([APPROVAL])
    assert standing.approved and standing.opening_plan() == PILOT and standing.source == tk.STEPS_FROM_PAYLOAD
    keyed = _row({"option": "open_ticket"}, FLAT, **{tk.STEPS_BY_OPTION_PAYLOAD_KEY: {"open_ticket": PILOT}})
    standing = tk.standing_of([keyed])
    assert standing.opening_plan() == [*FLAT, *PILOT] and standing.source == tk.STEPS_FROM_OPTION


@pytest.mark.parametrize("later", [WRITTEN, REFUSED])
def test_a_later_answer_that_approves_nothing_keeps_the_plan_and_opens_nothing(later: Any) -> None:
    standing = tk.standing_of([later, APPROVAL])
    # The ticket the case has keeps the approved plan; a new one may not use it.
    assert standing.steps == PILOT and standing.unapproved == FLAT
    assert not standing.approved and standing.opening_plan() == []


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("answer", [{"option": "do_not_mobilize"}, {"option": "b"}, {"text": "Yes"}, None])
def test_an_answer_that_approves_nothing_approves_no_step(answer: Any, keyed: bool) -> None:
    """*b* refuses by the label the card showed: the answer carries the key alone."""
    payload = {tk.STEPS_BY_OPTION_PAYLOAD_KEY: {"open_ticket": PILOT}} if keyed else {}
    row = _row(answer, FLAT, **payload)
    standing = tk.standing_of([row])
    assert not standing.approved and standing.steps == [] and standing.unapproved == FLAT
    assert tk.plan_of_decision(row[1], row[2], (answer or {}).get("option")) == ([], "")
    assert tk.standing_of([]) == tk.MobilizeStanding()


@pytest.mark.asyncio
async def test_the_readers_share_one_read() -> None:
    db = cast(AsyncSession, _Session([WRITTEN, APPROVAL], [WRITTEN, APPROVAL], [WRITTEN, APPROVAL]))
    assert await tk.approved_plan(db, uuid.uuid4()) == (PILOT, tk.STEPS_FROM_PAYLOAD)
    assert await APPROVED_STEPS(db, uuid.uuid4()) == PILOT
    assert await UNAPPROVED_STEPS(db, uuid.uuid4()) == FLAT


# 4. The agent's tool -------------------------------------------------------------------------------------------


@pytest.fixture
def tool(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """``call(standing, answer, **args)``: the tool's answer and what it asked of the sync layer."""
    asked: list[dict[str, Any]] = []

    async def _sync_one(_db: Any, _case: Any, **kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs)
        return {"connected": True, "created": bool(kwargs.get("create")), "notes": []}

    async def _none(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(tk, "sync_one", _sync_one)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _none)
    monkeypatch.setattr(case_publish, "publish_pending", _none)

    async def call(rows: list[Any], said: dict[str, Any] | None = None, **args: Any) -> tuple[str, dict[str, Any]]:
        asked.clear()
        item, decision = _decision(f"ctem:f2:mobilize:{env.case.id}", said=said or {"text": "Yes, but pilot first"})
        decision.ask = REFUSED[2]
        reads = [(item.id if n == 0 else row[0], *row[1:]) for n, row in enumerate(rows)]
        case_reads = type(env.db).execute.__get__(env.db)

        async def _standing(_db: Any, _case_id: Any) -> tk.MobilizeStanding:
            # From here on, the only reads are those of the named decision.
            env.db.execute = _Session(item, decision).execute
            return tk.standing_of(reads)

        env.db.execute = case_reads
        monkeypatch.setattr(tk, "mobilize_standing", _standing)
        if args.pop("named", False):
            args["decision_item_id"] = str(item.id)
        body = await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), **args)
        return body, dict(asked[0]) if asked else {}

    return call


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[WRITTEN], [REFUSED], [WRITTEN, APPROVAL], [REFUSED, APPROVAL], []])
async def test_without_an_approval_the_create_is_the_agents(tool: Any, rows: list[Any]) -> None:
    _body, asked = await tool(rows, create=True)
    assert asked["by_person"] is False and asked["steps"] == []
    _body, asked = await tool(rows, create=True, steps=FLAT)
    assert asked["by_person"] is False and isinstance(asked["steps"], tk.ProposedSteps)
    _body, asked = await tool(rows, steps=FLAT)
    assert asked["steps"] == [] and isinstance(asked["rewrite_with"], tk.ProposedSteps)


@pytest.mark.asyncio
async def test_an_approved_option_makes_the_create_the_persons(tool: Any) -> None:
    body, asked = await tool([APPROVAL], create=True)
    assert asked["by_person"] is True and asked["steps"] == PILOT
    assert json.loads(body)["steps_source"] == tk.STEPS_FROM_PAYLOAD
    _body, asked = await tool([APPROVAL], steps=PILOT)
    assert asked["rewrite_with"] == PILOT and not isinstance(asked["rewrite_with"], tk.ProposedSteps)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[WRITTEN], [WRITTEN, APPROVAL]])
async def test_a_written_approval_named_by_the_agent_is_the_persons(tool: Any, rows: list[Any]) -> None:
    body, asked = await tool(rows, create=True, steps=PILOT, named=True)
    assert asked["by_person"] is True and asked["steps"] == PILOT
    assert not isinstance(asked["steps"], tk.ProposedSteps)
    assert json.loads(body)["steps_source"] == tk.STEPS_FROM_ARGUMENT


@pytest.mark.asyncio
async def test_a_decision_that_approves_nothing_cannot_be_named(tool: Any) -> None:
    refusal = {"option": "do_not_mobilize", "label": "Do not mobilize"}
    body, asked = await tool([REFUSED], refusal, create=True, steps=FLAT, named=True)
    assert body.startswith("Refused:") and "approves no ticket" in body and not asked
    # The steps of the card are never taken unsaid.
    body, asked = await tool([WRITTEN], create=True, named=True)
    assert "does not say which ones" in body and not asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("why", "key", "newest", "by"),
    [
        ("is not the newest Mobilize answer", "ctem:f1:case-mobilize:{case}", False, True),
        ("is not a Mobilize decision", "ctem:remediation:{case}", True, True),
        ("belongs to another case", "ctem:f1:case-mobilize:6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f", True, True),
        ("was not answered by a person", "ctem:f1:case-mobilize:{case}", True, False),
    ],
)
async def test_the_provenance_of_a_named_decision_is_checked(why: str, key: str, newest: bool, by: bool) -> None:
    case = _case()
    said = {"text": "Yes, open it"}
    item, decision = _decision(key.format(case=case.id), said=said)
    decision.answered_by = decision.answered_by if by else None
    standing = tk.MobilizeStanding(newest_item=str(item.id) if newest else str(uuid.uuid4()))
    db = cast(AsyncSession, _Session(item, decision))
    with pytest.raises(rules.CaseRuleError, match=re.escape(why)):
        await tk.apply_written_approval(db, case, str(item.id), standing, FLAT)


@pytest.mark.asyncio
async def test_only_the_persons_create_passes_the_policy_and_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refusal(*_a: Any, **_k: Any) -> dict[str, str]:
        return {"code": "policy", "reason": "kept for a person"}

    monkeypatch.setattr(tk, "policy_refusal", _refusal)
    for by_person in (False, True):
        case, tracker = _case(), Tracker()
        outcome = await tk.sync_case(
            cast(AsyncSession, Session(case)),
            case,
            cast(Any, tracker),
            tk_sync(),
            integration="jira",
            now=NOW,
            create=True,
            by_person=by_person,
            steps=PILOT,
        )
        assert bool(outcome.refused) is not by_person and outcome.created is by_person


def tk_sync() -> Any:
    from app.services.organization.profile import TicketingSync

    return TicketingSync()


# 5. The heading ------------------------------------------------------------------------------------------------


def test_steps_nobody_approved_do_not_say_they_were() -> None:
    text = tk.draft_of(_case(), tk_sync(), steps=tk.ProposedSteps(FLAT), provider="jira").description
    assert tk.PROPOSED_STEPS_HEADING in text.split("\n") and tk.PROPOSED_STEPS_DONE_LINE in text
    assert "1. Block on every device" in text and "approved" not in text.casefold()
    approved = tk.draft_of(_case(), tk_sync(), steps=FLAT, provider="jira").description
    assert tk.STEPS_HEADING in approved and tk.STEPS_DONE_LINE in approved
    # Neither heading is a line a person wrote: a rewrite replaces one with the other (#6448).
    for old, new in ((text, approved), (approved, text)):
        assert ownership.keep_reason(ownership.RemoteBody(old, True), new, digests=()) == ""


@pytest.mark.asyncio
async def test_the_record_keeps_that_nobody_approved_the_steps(sync: Sync) -> None:  # noqa: F811
    case, tracker = _case(), Tracker()
    await _created(case, tracker, tk.ProposedSteps(FLAT))
    assert _record(case)["plan_proposed"] is True and tk.PROPOSED_STEPS_HEADING in tracker.body.split("\n")
    await sync(case, tracker, NOW)
    assert isinstance(tk.recorded_plan(tk.managed_ticket(case)), tk.ProposedSteps) and tracker.comments == []
    # The same steps, approved since: the section is written again under the heading that says so.
    db = cast(AsyncSession, Session(case))
    done = await tk.deliver_steps(db, case, cast(Any, tracker), tk_sync(), FLAT, now=NOW)
    assert done.rewritten and tk.STEPS_HEADING in tracker.body and not _record(case).get("plan_proposed")
    # And never the other way round.
    done = await tk.deliver_steps(db, case, cast(Any, tracker), tk_sync(), tk.ProposedSteps(FLAT), now=NOW)
    assert not done.rewritten and tk.STEPS_HEADING in tracker.body


@pytest.mark.parametrize("proposed", [True, False])
def test_a_retried_creation_and_a_refused_plan_keep_it_too(proposed: bool) -> None:
    case = _case()
    steps = tk.ProposedSteps(FLAT) if proposed else FLAT
    tk._record_creation(
        case, SimpleNamespace(provider="jira"), "x", tk.TicketingError("down"), integration="jira", now=NOW, steps=steps
    )
    pending = tk.pending_creation(case)
    assert pending is not None and isinstance(tk.pending_plan(pending)[1], tk.ProposedSteps) is proposed
    owed = tk._owed_record(steps)
    assert owed["undelivered_steps"] == FLAT and bool(owed["undelivered_proposed"]) is proposed


# 6. The tickets already written --------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("body_format", [tk.BODY_FORMAT_5688, None])
async def test_a_live_ticket_listing_unapproved_steps_is_left_alone(
    sync: Sync,  # noqa: F811
    body_format: str | None,
) -> None:
    """Its steps came from a decision whose answer approved nothing, and were never recorded on the ticket."""
    case, tracker = _case(), Tracker()
    await _created(case, tracker, FLAT)
    record, before = _record(case), tracker.body
    for key in ("plan_steps", "body_digest", "body_format"):
        record.pop(key, None)
    record |= {"body_format": body_format} if body_format else {}
    UNAPPROVED[case.id] = FLAT
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.body == before and tracker.writes == [] and tracker.comments == []
