"""Stage assessments keep their case references readable (#6287).

The read scrubbed every case id out of the stage prose and left empty bullets and broken sentences;
the stage analysts were never told to name cases. Now the read names a case id from the case store,
a scrub never leaves structure behind, and every stage analyst carries the names rule.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents.builtin_agents import _STAGE_DEFS, _stage_persona, _stage_prompt
from app.api.v1 import ctem_metrics
from app.services.readable_ids import id_tokens, internal_ids, prose_damage, scrub_internal_ids

#: The four verbatim inputs of the issue.
_ISSUE_INPUTS = [
    "11 of the 13 open critical cases have breached their SLA:\n- 96ba1fe7\n- case 3f864b83 (ITS-503)",
    "It carries 1a2b3c4d, 5e6f7a8b9c, and 0d9e8f7a6b.",
    "past their due date under a provisional SLA: 2b3c4d5e6f and 7a8b9c0d1e.",
    "The new one is 9c8b7a6d5e, accepted until 2027-03-18",
]


@pytest.mark.parametrize("text", _ISSUE_INPUTS)
def test_the_scrub_leaves_no_broken_structure(text: str) -> None:
    out = scrub_internal_ids(text)
    assert internal_ids(out) == []
    assert prose_damage(out) == []
    assert "\n- \n" not in out + "\n" and not out.endswith("\n-")
    assert ",," not in out.replace(" ", "")
    assert ": and." not in out
    assert "is," not in out


def test_a_run_of_ids_becomes_a_count() -> None:
    assert scrub_internal_ids(_ISSUE_INPUTS[1]) == "It carries 3 unnamed items."
    assert scrub_internal_ids(_ISSUE_INPUTS[2]) == "past their due date under a provisional SLA: 2 unnamed items."
    assert scrub_internal_ids(_ISSUE_INPUTS[3]) == "The new one is an unnamed item, accepted until 2027-03-18"


def test_list_items_of_ids_collapse_into_one_counting_line() -> None:
    text = "Overdue:\n- 96ba1fe7\n- 3f864b83\n- case 1a2b3c4d\nNext: patch."
    stats: dict[str, int] = {}
    out = scrub_internal_ids(text, stats=stats)
    assert out == "Overdue:\n- 3 unnamed items\nNext: patch."
    assert stats == {"unnamed": 3}


def test_a_named_id_becomes_its_title() -> None:
    names = {
        "96ba1fe7-0000-4000-8000-000000000001": "Chrome RCE on kiosks",
        "3f864b83-0000-4000-8000-000000000002": "OpenSSL on web front",
    }
    out = scrub_internal_ids(_ISSUE_INPUTS[0], names)
    assert out == (
        '11 of the 13 open critical cases have breached their SLA:\n- "Chrome RCE on kiosks"\n'
        '- case "OpenSSL on web front" (ITS-503)'
    )
    assert prose_damage(out) == []


def test_a_public_identifier_is_never_named() -> None:
    names = {"20261253-0000-4000-8000-000000000001": "Should not appear"}
    assert scrub_internal_ids("CVE-2026-125350 on 157.0.8103.50", names) == "CVE-2026-125350 on 157.0.8103.50"


def test_the_damage_guard_names_what_a_broken_text_shows() -> None:
    assert "empty list item" in prose_damage("Breached:\n- \n- ")
    assert "double comma" in prose_damage("It carries,, and.")
    assert "dangling separator" in prose_damage("under a provisional SLA: and.")
    assert "verb without object" in prose_damage("The new one is, accepted")
    assert prose_damage({"url": "x,,y", "assessment": "Fine."}) == []


def test_the_id_tokens_are_the_printed_ones() -> None:
    assert id_tokens("case 96ba1fe7 and 3f864b83, CVE-2026-1234") == ["96ba1fe7", "3f864b83"]


def test_a_stored_assessment_without_names_carries_a_caveat() -> None:
    raw = json.dumps({"stage": "remediation", "assessment": "Overdue:\n- 96ba1fe7\n- 3f864b83", "caveats": ["a"]})
    parsed = ctem_metrics._parse_briefing(raw)
    assert parsed is not None
    assert parsed["assessment"] == "Overdue:\n- 2 unnamed items"
    assert parsed["caveats"][0] == "a"
    assert "2 reference(s) to internal ids could not be named" in parsed["caveats"][1]


# -- The seeded remediation assessment of the acceptance test: 3 overdue cases by id. --

_CASES = {
    uuid.UUID("96ba1fe7-1111-4222-8333-444455556661"): "Chrome RCE on the kiosks",
    uuid.UUID("3f864b83-1111-4222-8333-444455556662"): "OpenSSL on the web front",
    uuid.UUID("1a2b3c4d-1111-4222-8333-444455556663"): "Exchange ProxyShell",
}


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """The runs read first, then the case titles."""

    def __init__(self, runs: list[Any]) -> None:
        self.runs = runs
        self.case_reads = 0

    async def execute(self, query: Any) -> _Result:
        if "ctem_cases" in str(query):
            self.case_reads += 1
            return _Result(list(_CASES.items()))
        return _Result(self.runs)


def _remediation_run() -> Any:
    result = {
        "stage": "remediation",
        "vertical": "cyber",
        "headline": "3 critical cases are past their SLA",
        "assessment": "3 of the open critical cases have breached their SLA:\n- 96ba1fe7\n- 3f864b83\n- 1a2b3c4d",
        "score_read": "at_risk",
        "key_metrics": [{"label": "Overdue critical cases", "value": "3"}],
        "recommended_action": "Patch case 96ba1fe7 first.",
    }
    return SimpleNamespace(
        result_summary=json.dumps(result),
        status="completed",
        trigger_context={},
        auth_failures=None,
        created_at=None,
        id=uuid.uuid4(),
    )


async def test_the_stage_read_names_the_three_overdue_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _reads(_db: Any, _user: Any) -> bool:
        return True

    async def _org(_db: Any) -> uuid.UUID:
        return uuid.uuid4()

    monkeypatch.setattr("app.services.ctem.core.access.reads_organization", _reads)
    monkeypatch.setattr("app.services.organizations.primary_organization_id", _org)
    monkeypatch.setattr(ctem_metrics, "_run_unreadable", lambda _r: False)
    monkeypatch.setattr(ctem_metrics, "_apply_auth_coverage", lambda _r, parsed: parsed)
    db = _Db([_remediation_run()])
    found = await ctem_metrics._recent_vertical_artifacts(cast(Any, db), uuid.uuid4(), uuid.uuid4(), "cyber")
    assert found
    _run, parsed = found[0]
    lines = parsed["assessment"].split("\n")[1:]
    assert lines == [f'- "{title}"' for title in _CASES.values()]
    assert parsed["assessment"].startswith(f"{len(lines)} of the open critical cases")
    assert parsed["recommended_action"] == 'Patch case "Chrome RCE on the kiosks" first.'
    assert internal_ids(json.dumps(parsed)) == []
    assert "caveats" not in parsed
    assert db.case_reads == 1


async def test_a_reader_without_the_case_right_gets_no_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _reads(_db: Any, _user: Any) -> bool:
        return False

    monkeypatch.setattr("app.services.ctem.core.access.reads_organization", _reads)
    monkeypatch.setattr(ctem_metrics, "_run_unreadable", lambda _r: False)
    monkeypatch.setattr(ctem_metrics, "_apply_auth_coverage", lambda _r, parsed: parsed)
    db = _Db([_remediation_run()])
    found = await ctem_metrics._recent_vertical_artifacts(cast(Any, db), uuid.uuid4(), uuid.uuid4(), "cyber")
    _run, parsed = found[0]
    assert parsed["assessment"].endswith("- 3 unnamed items")
    assert db.case_reads == 0
    assert "Exchange" not in json.dumps(parsed)


def test_every_stage_analyst_names_cases_by_title() -> None:
    for d in _STAGE_DEFS:
        for text in (_stage_persona(d), _stage_prompt(d)):
            assert "NAMES, NEVER INTERNAL IDS" in text, d["key"]
            assert "list the case titles" in text, d["key"]
            assert "Public identifiers stay" in text, d["key"]


def test_the_remediation_analyst_reads_cases_by_id_but_writes_titles() -> None:
    d = next(d for d in _STAGE_DEFS if d["key"] == "remediation")
    persona = _stage_persona(d)
    assert "The id is for the tool call only: what you write names the case by its title." in persona
