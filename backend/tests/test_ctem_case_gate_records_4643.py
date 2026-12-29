# SPDX-License-Identifier: Apache-2.0

"""#4643: the case page draws every open decision ``get_ctem_case`` lists in ``pending_decisions``.

A gate record resolves to the newest open ``needs_human`` item of its gate, so an
older answered or cancelled ``decisions`` row, a missing row (the SLA re-file before
#4326) or an expired row never hides an open decision.
"""

from typing import Any

from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import gate_keys
from app.services.ctem.decisions import case_gate_records as gates

CASE = "33333333-3333-3333-3333-333333333333"
PERSON = "11111111-1111-1111-1111-111111111111"
AGENT = "22222222-2222-2222-2222-222222222222"
OLD = "44444444-4444-4444-4444-444444444444"
NEW = "55555555-5555-5555-5555-555555555555"
REMEDIATION = "ctem.remediation.decision"


def _at(hhmm: str) -> str:
    return f"2026-12-09T{hhmm}:00+00:00"


def _item(
    item_id: str, at: str, *, status: str = "blocked", needs_human: bool = True, key: str = "remediation"
) -> dict[str, Any]:
    correlation_key = f"ctem:{key}:{CASE}"
    return {
        "id": item_id,
        "correlation_key": correlation_key,
        "_gate": gate_keys.item_keys(CASE).get(correlation_key),
        "title": f"Decision {key}",
        "status": status,
        "needs_human": needs_human,
        "created_at": _at(at),
        "created_by_agent_id": AGENT,
        "due_at": None,
        "ask": {
            "question": "Which remediation?",
            "options": [{"key": "A", "label": "Patch"}, {"key": "B", "label": "Accept"}],
        },
    }


def _row(item_id: str, status: str, at: str, **kw: Any) -> dict[str, Any]:
    decision = {
        "id": f"d-{item_id}",
        "public_id": f"work_item:{item_id}",
        "status": status,
        "ask": {"question": "Which remediation?", "options": [{"key": "A", "label": "Patch"}]},
        "recipient": f"user:{PERSON}",
        "answer": {"option": "A"} if status == "answered" else None,
        "answered_by": PERSON if status == "answered" else None,
        "answered_at": _at(at) if status == "answered" else None,
        "surface": "web" if status == "answered" else None,
        "deadline": None,
        "created_at": _at(at),
        **kw,
    }
    return {"gate": REMEDIATION, "work_item_id": item_id, "created_by_agent_id": AGENT, "decision": decision}


def _resolve(
    items: list[dict[str, Any]], rows: list[dict[str, Any]], history: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    return gates.resolve(history or [], rows, open_items=gates.open_gate_items(items))


def test_a_gate_filed_for_another_platform_is_named_by_its_own_title() -> None:
    item = _item(NEW, "10:00", key="validation")
    (own,) = _resolve([item], [])
    assert own["title"] is None  # the page's own label of the gate
    (launch,) = _resolve([{**item, "payload": {"validation_launch": {"provider": "attackiq"}}}], [])
    assert launch["key"] == own["key"] and launch["title"] == "Decision validation"


def _remediation(records: list[dict[str, Any]]) -> dict[str, Any]:
    return next(r for r in records if r["key"] == REMEDIATION)


def test_older_answered_row_never_masks_a_newer_open_item_without_a_row() -> None:
    # Acceptance 1-2: an older item answered, a newer open item the pre-#4326 SLA path filed with no row.
    items = [_item(OLD, "08:00", status="done", needs_human=False), _item(NEW, "10:00")]
    record = _remediation(_resolve(items, [_row(OLD, "answered", "09:00")]))
    assert record["status"] == gates.WAITING
    assert record["work_item_id"] == NEW
    assert record["asked_at"] == _at("10:00")
    assert record["answered_by"] is None and record["option"] is None


def test_open_item_with_no_older_item_and_no_row_reads_waiting() -> None:
    # Acceptance 3: no older item, no decisions row, no gate event on the case.
    record = _remediation(_resolve([_item(NEW, "10:00")], []))
    assert record["status"] == gates.WAITING
    assert record["work_item_id"] == NEW


def test_newer_open_item_wins_over_an_older_cancelled_row_and_an_answered_gate_event() -> None:
    history = audit.annotate(
        [
            {"at": _at("09:05"), "actor": PERSON, "kind": "gate", "issue": None, "from": REMEDIATION, "to": "answered"},
            {"at": _at("08:00"), "actor": AGENT, "kind": "gate", "issue": None, "from": REMEDIATION, "to": "waited"},
        ],
        people=[PERSON],
    )
    items = [_item(OLD, "08:00", status="cancelled", needs_human=False), _item(NEW, "10:00")]
    record = _remediation(_resolve(items, [_row(OLD, "cancelled", "09:00")], history))
    assert record["status"] == gates.WAITING
    assert record["work_item_id"] == NEW


def test_an_expired_row_of_an_open_item_still_reads_waiting() -> None:
    record = _remediation(_resolve([_item(NEW, "10:00")], [_row(NEW, "expired", "10:00")]))
    assert record["status"] == gates.WAITING
    assert record["work_item_id"] == NEW


def test_the_open_items_own_row_is_kept() -> None:
    rows = [_row(OLD, "answered", "09:00"), _row(NEW, "open", "10:00")]
    record = _remediation(_resolve([_item(OLD, "08:00", status="done", needs_human=False), _item(NEW, "10:00")], rows))
    assert record["status"] == gates.WAITING
    assert record["decision_id"] == f"work_item:{NEW}"
    assert record["asked_of"] == {"type": "user", "id": PERSON, "name": None}


def test_without_an_open_item_the_newest_row_still_wins() -> None:
    items = [_item(OLD, "08:00", status="done", needs_human=False)]
    record = _remediation(_resolve(items, [_row(OLD, "answered", "09:00")]))
    assert record["status"] == gates.ANSWERED
    assert record["work_item_id"] == OLD


def test_open_gate_items_reads_open_needs_human_items_only() -> None:
    items = [
        _item(OLD, "08:00", status="done"),
        _item(NEW, "10:00", status="open", needs_human=False),
        {**_item("66666666-6666-6666-6666-666666666666", "11:00"), "_gate": None},
    ]
    assert gates.open_gate_items(items) == {}
    newest = _item(NEW, "10:00")
    assert gates.open_gate_items([_item(OLD, "09:00"), newest]) == {REMEDIATION: newest}


def test_every_pending_decision_is_drawn_by_a_gate_record_or_an_other_decision() -> None:
    # Acceptance 4: the open needs_human items pending_decisions lists, by key, each drawn once on the page.
    evidence = {
        "id": "77777777-7777-7777-7777-777777777777",
        "correlation_key": f"ctem:evidence:{CASE}",
        "title": "Evidence",
        "status": "blocked",
        "needs_human": True,
        "created_at": _at("07:00"),
    }
    catalog = [_item(NEW, "10:00"), _item("88888888-8888-8888-8888-888888888888", "09:30", status="open", key="review")]
    pending = {i["id"] for i in [*catalog, evidence]}
    records = _resolve(catalog, [_row(OLD, "answered", "09:00")])
    others = gates.resolve_others([evidence], {}, case_id=CASE)
    drawn = [r["work_item_id"] for r in [*records, *others] if r["status"] == gates.WAITING]
    assert sorted(drawn) == sorted(pending)
