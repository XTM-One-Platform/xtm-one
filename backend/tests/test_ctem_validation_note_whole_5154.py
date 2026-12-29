# SPDX-License-Identifier: Apache-2.0

"""#5154: the caller's validation note is kept whole and first, never behind the generated text.

- A partial scenario (16 techniques, 9 played, 7 untested of which 5 have no template) and a 400-character
  caller note: the entry keeps the whole caller note, and the untested ids in their own fields, in full.
- No stored note ends partway through a token; a generated list too long ends in "and N more".
- #5496: a 650-character caller note is stored whole; the schema states the cap on ``note``; a note over the
  cap is refused with the cap named and nothing is written.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_publish, text_cut, validation_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.validation import validation_scenario as scenario_mod
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

UNTESTED = ["T1078.002", "T1021.002", "T1059.001", "T1003.001", "T1547.001", "T1070.004", "T1110.003"]
NO_TEMPLATE = UNTESTED[:5]
CALLER = (
    "**Prevented 6 of 9 played techniques, detected 8.** "
    + "- Credential dumping was blocked by the EDR on every host of the sample. " * 5
).strip()[:400]


async def _no_publish(_pending: pending_events.PendingEvents) -> None:
    return None


def _partial(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake(_events: list[Any], _ref: str | None = None, **_kw: Any) -> dict[str, Any]:
        return {
            "note": "partial scenario: 9 of 16 techniques played; not tested: 7 without a payload ("
            + ", ".join(UNTESTED)
            + ").",
            "ids": list(UNTESTED),
            "conclusive": False,
            "played": 9,
            "total": 16,
        }

    monkeypatch.setattr(scenario_mod, "partial_validation", _fake)
    monkeypatch.setattr(case_publish, "publish_pending", _no_publish)


@pytest.mark.asyncio
async def test_the_caller_note_stays_whole_on_a_partial_scenario(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _partial(monkeypatch)
    assert len(CALLER) == 400
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="sim-5154",
            result="failed",
            conclusive=True,
            not_tested=NO_TEMPLATE,
            note=CALLER,
        )
    )
    entry = env.case.validations[-1]
    assert entry["note"].startswith(CALLER)
    assert entry["not_tested"] == NO_TEMPLATE
    assert entry["partial_scenario"]["played"] == 9 and entry["partial_scenario"]["total"] == 16
    assert entry["partial_scenario"]["not_tested"] == UNTESTED
    assert len(entry["note"]) <= validation_record.VALIDATION_NOTE_MAX
    assert "note_truncated" not in body
    assert body["partial_scenario"]["not_tested"] == UNTESTED


@pytest.mark.asyncio
async def test_a_650_character_note_is_stored_whole(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(case_publish, "publish_pending", _no_publish)
    note = ("**Inconclusive.** " + "expired, not detected on the sample; " * 17).strip()
    note = note + " - Source: the collector read by the remediation agent."
    assert len(note) >= 650
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="sim-5496-whole",
            result="failed",
            note=note,
        )
    )
    assert env.case.validations[-1]["note"] == note
    assert "note_truncated" not in body


@pytest.mark.asyncio
async def test_a_caller_note_over_the_cap_is_refused_with_the_cap_named(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(case_publish, "publish_pending", _no_publish)
    before = list(env.case.validations or [])
    long_note = "verdict " + "detected-by-edr " * 200
    answer = await env.call(
        "record_ctem_case_validation",
        case_id=str(env.case.id),
        provider="openaev",
        ref="sim-5496-long",
        result="failed",
        note=long_note,
    )
    assert answer.startswith("Refused:")
    assert str(validation_record.VALIDATION_NOTE_MAX) in answer and str(len(long_note.strip())) in answer
    assert list(env.case.validations or []) == before


def test_the_schema_states_the_note_cap(env: SimpleNamespace) -> None:  # noqa: F811
    tool = next(d for d in env.defs if d.name == "record_ctem_case_validation")
    note = tool.input_schema["properties"]["note"]
    assert note["maxLength"] == validation_record.VALIDATION_NOTE_MAX


def test_a_generated_list_too_long_ends_in_and_n_more() -> None:
    ids = [f"T{1000 + i}.{i:03d}" for i in range(80)]
    composed = validation_record.compose_validation_note("x" * 300, [("not tested (no template)", ids)], limit=500)
    note = composed["note"]
    assert note.startswith("x" * 300) and len(note) <= 500
    last = note.splitlines()[-1]
    assert last.startswith("- not tested (no template): T1000.000") and " more." in last
    assert composed["truncated"] is False


def test_no_cut_ever_lands_inside_a_token() -> None:
    text = " ".join(f"T1{i:03d}.{i:03d}" for i in range(200))
    cut = text_cut.cut_whole(text, validation_record.VALIDATION_DETAIL_MAX)
    assert len(cut) <= validation_record.VALIDATION_DETAIL_MAX
    assert text.startswith(cut) and text[len(cut)] == " "
    assert cut.split()[-1] in text.split()


def test_the_caller_note_comes_before_every_generated_part() -> None:
    composed = validation_record.compose_validation_note(
        "**Blocked.**", [("protocol mismatch: 161/udp read over 161/tcp", []), ("not tested (no template)", ["T1"])]
    )
    lines = composed["note"].splitlines()
    assert lines[0] == "**Blocked.**"
    assert lines[1].startswith("- protocol mismatch") and lines[2] == "- not tested (no template): T1."
