# SPDX-License-Identifier: Apache-2.0

"""#5154: the caller's validation note is kept whole and first, never behind the generated text.

- A partial scenario (16 techniques, 9 played, 7 untested of which 5 have no template) and a 400-character
  caller note: the entry keeps the whole caller note, and the untested ids in their own fields, in full.
- No stored note ends partway through a token; a generated list too long ends in "and N more".
- A caller note over the cap is cut at a whitespace and the tool answer says so (``note_truncated``).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_loop as loop
from app.services import ctem_validation_scenario as scenario_mod
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

UNTESTED = ["T1078.002", "T1021.002", "T1059.001", "T1003.001", "T1547.001", "T1070.004", "T1110.003"]
NO_TEMPLATE = UNTESTED[:5]
CALLER = (
    "**Prevented 6 of 9 played techniques, detected 8.** "
    + "- Credential dumping was blocked by the EDR on every host of the sample. " * 5
).strip()[:400]


async def _no_publish(_pending: loop.PendingEvents) -> None:
    return None


def _partial(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake(_events: list[Any], _ref: str | None = None) -> dict[str, Any]:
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
    monkeypatch.setattr(loop, "publish_pending", _no_publish)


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
    assert len(entry["note"]) <= loop.VALIDATION_NOTE_MAX
    assert "note_truncated" not in body
    assert body["partial_scenario"]["not_tested"] == UNTESTED


@pytest.mark.asyncio
async def test_a_caller_note_over_the_cap_is_cut_at_a_word_and_reported(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loop, "publish_pending", _no_publish)
    long_note = "verdict " + "detected-by-edr " * 60
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="sim-5154-long",
            result="failed",
            note=long_note,
        )
    )
    stored = env.case.validations[-1]["note"]
    assert len(stored) <= loop.VALIDATION_NOTE_MAX
    assert stored.split()[-1] == "detected-by-edr"
    assert body["note_truncated"] is True
    assert body["note_kept_characters"] == len(stored)
    assert body["note_total_characters"] == len(long_note.strip())


def test_a_generated_list_too_long_ends_in_and_n_more() -> None:
    ids = [f"T{1000 + i}.{i:03d}" for i in range(80)]
    composed = loop.compose_validation_note("x" * 300, [("not tested (no template)", ids)])
    note = composed["note"]
    assert note.startswith("x" * 300) and len(note) <= loop.VALIDATION_NOTE_MAX
    last = note.splitlines()[-1]
    assert last.startswith("- not tested (no template): T1000.000") and " more." in last
    assert composed["truncated"] is False


def test_no_cut_ever_lands_inside_a_token() -> None:
    text = " ".join(f"T1{i:03d}.{i:03d}" for i in range(200))
    cut = loop.cut_whole(text, loop.VALIDATION_NOTE_MAX)
    assert len(cut) <= loop.VALIDATION_NOTE_MAX
    assert text.startswith(cut) and text[len(cut)] == " "
    assert cut.split()[-1] in text.split()


def test_the_caller_note_comes_before_every_generated_part() -> None:
    composed = loop.compose_validation_note(
        "**Blocked.**", [("protocol mismatch: 161/udp read over 161/tcp", []), ("not tested (no template)", ["T1"])]
    )
    lines = composed["note"].splitlines()
    assert lines[0] == "**Blocked.**"
    assert lines[1].startswith("- protocol mismatch") and lines[2] == "- not tested (no template): T1."
