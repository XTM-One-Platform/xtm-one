"""A decision card shows each drafted rule it approves as an artifact, its context a reference (#5742).

The card used to read a drafted rule only as text inside its context (``Folded draft <key>:`` and
``Drafted text:`` lines); the artifact list is read from what the item already keeps, so an item
written before #5742 shows its artifacts with no migration.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from app.api.v1 import decisions as decisions_api
from app.services import decision_artifacts as artifacts
from app.services import work_item_case_decision_fold as fold
from app.services.decision_ask import FULL_CONTEXT_FIELD, MAX_CONTEXT_CHARS, normalize_ask
from app.services.work_item import _decision_artifacts

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
KQL = 'DeviceProcessEvents\n| where FileName =~ "nmap.exe"\n|   project Timestamp, DeviceName'


MARKDOWN_CONTEXT = (
    "The change touches two hosts:\n"
    "- the DMZ web server\n"
    "  - including the backup copy\n"
    "- the jump host\n"
    "\n"
    "The query the analyst used:\n"
    "```kql\n"
    "DeviceNetworkEvents\n"
    "| summarize count()\n"
    "    by DeviceId, RemotePort\n"
    "```"
)


def test_an_ask_context_with_a_fence_and_a_nested_list_round_trips_byte_for_byte() -> None:
    ask = normalize_ask({"question": "Apply the rule?", "context": MARKDOWN_CONTEXT, "options": []})
    assert ask is not None
    assert ask["context"] == MARKDOWN_CONTEXT
    assert FULL_CONTEXT_FIELD not in ask
    # A stored ask read again keeps it as is.
    assert normalize_ask(ask)["context"] == MARKDOWN_CONTEXT


def test_a_long_markdown_context_keeps_its_markdown_in_the_full_context() -> None:
    long = MARKDOWN_CONTEXT + "\n\n" + "\n".join(f"- evidence line {n}\n  - detail {n}" for n in range(60))
    ask = normalize_ask({"question": "Apply the rule?", "context": long, "options": []})
    assert ask is not None
    assert len(ask["context"]) <= MAX_CONTEXT_CHARS
    assert ask["context"].startswith(MARKDOWN_CONTEXT)
    assert ask[FULL_CONTEXT_FIELD] == long
    assert normalize_ask(ask)[FULL_CONTEXT_FIELD] == long


def test_trailing_spaces_go_and_blank_line_runs_collapse_to_one() -> None:
    ask = normalize_ask({"question": "Apply?", "context": "\n\nFirst.   \n\n\n\n  - kept indent  \n\n", "options": []})
    assert ask is not None
    assert ask["context"] == "First.\n\n  - kept indent"


def test_a_production_change_shows_its_own_rule_as_one_artifact() -> None:
    payload = {"technique": "T1046", "rule_draft": KQL, "rule_language": "kql"}
    [own] = artifacts.decision_artifacts(payload, title="Production change: T1046")
    assert own == {"key": "", "title": "Production change: T1046", "technique": "T1046", "language": "kql", "code": KQL}


def test_two_folded_drafts_give_two_artifacts_and_a_briefing_none() -> None:
    payload = {
        "folded_artefacts": [
            {
                "key": "gap:a:T1046:no_rule",
                "title": "Gap T1046",
                "technique": "T1046",
                "text": f"Drafted rule (kql):\n{KQL}",
            },
            {
                "key": "gap:a:T1059:no_rule",
                "title": "Gap T1059",
                "technique": "T1059",
                "rule_draft": "title: x",
                "rule_language": "sigma",
            },
            {"key": "sla", "title": "SLA briefing", "text": "The SLA is 7 days."},
        ]
    }
    shown = artifacts.decision_artifacts(payload)
    assert [(a["key"], a["language"], a["technique"]) for a in shown] == [
        ("gap:a:T1046:no_rule", "kql", "T1046"),
        ("gap:a:T1059:no_rule", "sigma", "T1059"),
    ]
    # The indentation of the rule is kept byte for byte.
    assert shown[0]["code"] == KQL


def test_a_rule_kept_twice_shows_once_and_a_desk_card_reads_its_description() -> None:
    payload = {"rule_draft": KQL, "folded_artefacts": [{"key": "k", "rule_draft": KQL}]}
    assert len(artifacts.decision_artifacts(payload)) == 1
    desk = artifacts.decision_artifacts(
        {"technique": "T1046"},
        title="Gap",
        description=f"Root cause: no_rule.\n\nAdd a rule.\n\nDrafted rule (spl):\n{KQL}",
    )
    assert [(a["language"], a["code"]) for a in desk] == [("spl", KQL)]
    assert artifacts.decision_artifacts({"ctem_case_id": "x"}, description="No rule here.") == []
    assert artifacts.decision_artifacts(None) == []


def test_the_work_item_read_carries_the_artifacts_of_a_waiting_item_only() -> None:
    waiting = SimpleNamespace(
        needs_human=True, payload={"rule_draft": KQL, "rule_language": "kql"}, title="Deploy", description=""
    )
    assert [a["code"] for a in _decision_artifacts(waiting)] == [KQL]
    assert (
        _decision_artifacts(SimpleNamespace(needs_human=False, payload={"rule_draft": KQL}, title="x", description=""))
        == []
    )


def test_the_folded_context_names_the_rule_in_one_line_never_repeats_it() -> None:
    decision = SimpleNamespace(
        id=uuid.uuid4(),
        payload={},
        description="brief",
        title="Production change",
        status="blocked",
        last_activity_at=None,
        ask={"question": "Deploy?", "context": "The case's rule change.", "options": []},
    )
    fold.note_folded_card(
        decision,
        key="openaev:detection-desk:gap:a:T1046:no_rule",
        payload={"technique": "T1046", "root_cause": "no_rule", "rule_draft": KQL, "rule_language": "kql"},
        title="Gap T1046",
        description="brief",
        now=NOW,
    )
    full = decision.ask[FULL_CONTEXT_FIELD]
    assert "nmap.exe" not in full
    assert (
        "Drafted text of openaev:detection-desk:gap:a:T1046:no_rule (kql T1046): shown as an artifact on this card."
        in full
    )
    [shown] = artifacts.decision_artifacts(decision.payload)
    assert shown["code"] == KQL


def test_a_refiled_card_refers_to_its_artifact_and_keeps_a_plain_note_as_text() -> None:
    decision = SimpleNamespace(id=uuid.uuid4(), title="Remediation")
    ask = fold._refiled_ask(
        {"key": "k", "technique": "T1046", "rule_draft": KQL, "rule_language": "kql"}, decision, "answered [A]"
    )
    whole = f"{ask['context']}\n{ask.get(FULL_CONTEXT_FIELD) or ''}"
    assert "nmap.exe" not in whole and "shown as an artifact on this card" in ask["context"]
    plain = fold._refiled_ask({"key": "k", "technique": "T1046", "text": "Block the port."}, decision, "answered [A]")
    assert "Block the port." in f"{plain['context']}\n{plain.get(FULL_CONTEXT_FIELD) or ''}"


class _ItemDb:
    """The one read the link page makes for the artifacts: the decision's work item by id."""

    def __init__(self, item: object | None) -> None:
        self.item = item
        self.reads: list[object] = []

    async def get(self, _model: object, ident: object) -> object | None:
        self.reads.append(ident)
        return self.item


async def test_the_answer_link_page_carries_the_artifacts_its_context_refers_to() -> None:
    item = SimpleNamespace(
        payload={"folded_artefacts": [{"key": "gap:a:T1046:no_rule", "rule_draft": KQL, "rule_language": "kql"}]},
        title="Production change",
        description="brief",
    )
    item_id = uuid.uuid4()
    db = _ItemDb(item)
    row = SimpleNamespace(source_type="work_item", source_id=item_id, status="open")
    [shown] = (await decisions_api._link_item_facts(db, row))["artifacts"]  # type: ignore[arg-type]
    assert (shown["key"], shown["code"]) == ("gap:a:T1046:no_rule", KQL)
    assert db.reads == [item_id]
    # A closed decision, another source or a missing item read nothing more and show none.
    for other in (
        SimpleNamespace(source_type="work_item", source_id=item_id, status="answered"),
        SimpleNamespace(source_type="run", source_id=item_id, status="open"),
    ):
        assert (await decisions_api._link_item_facts(db, other))["artifacts"] == []  # type: ignore[arg-type]
    assert db.reads == [item_id]
    assert (await decisions_api._link_item_facts(_ItemDb(None), row))["artifacts"] == []  # type: ignore[arg-type]
