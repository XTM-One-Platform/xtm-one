# SPDX-License-Identifier: Apache-2.0
"""Recording one lesson never cuts the text of the others in a learned skill (#7530).

A: a write that fits changes no other section and answers near_cap with the largest sections.
B: no pass cuts a sentence, or removes a line that is neither a repeat nor a run diary.
C: a write that does not fit is written when repeats and diary lines make the room, else nothing changes.
D: what the harness removed is in the answer, per section.
E: the frictions, frozen skills and operator decisions of #6078 and #6718 are pinned by their own tests.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.services import builtin_learned_skill as learned
from tests.test_learned_skill_harness_consolidation_6078 import _patch, _tool

RULE = "Never launch while a question is open on the case."


def _skill(content: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), name="Triage learned", content=content, tags=[])


def _rules_body(target: int, *extra: str) -> str:
    """A body of *target* characters: long one-line sections that each end with their rule, then *extra*."""
    body = learned.apply_lesson(None, "Two lines", RULE + "\n" + "w" * 1000 + ".")
    reserved = sum(len(section) + 10 for section in extra)
    i = 0
    while target - len(body) - reserved > 1400:
        body = learned.apply_lesson(body, f"Rule {i}", f"{'r' * 980} {i}. {RULE}")
        i += 1
    for section in extra:
        title, _, text = section.partition("\n")
        body = learned.apply_lesson(body, title, text)
    filler = target - len(body) - len("\n## Written\n\n")
    body = learned.apply_lesson(body, "Written", "o" * filler)
    assert len(body) == target
    return body


def _section(*lines: str) -> str:
    return "## Topic\n" + "\n".join(lines) + "\n"


def _clean(*lines: str) -> tuple[list[str], list[str]]:
    """The lines left and the lines removed by a pass that removes all it can."""
    out, removed = learned.consolidate_body(_section(*lines), target=0)
    gone = removed[0]["text"].split("\n") if removed else []
    return out.rstrip("\n").split("\n")[1:], gone


async def test_a_revise_that_fits_leaves_every_other_section_unchanged(monkeypatch) -> None:
    before = _rules_body(11000)
    skill = _skill(before)
    agent, versions, _, _ = _patch(monkeypatch, skill)
    kept = before[: before.index("## Written")]
    text = "n" * (11107 - len(kept) - len("## Written\n\n"))
    out = json.loads(await _tool(agent)(title="Written", text=text, mode="revise"))
    assert len(skill.content) == 11107 and skill.content == kept + f"## Written\n{text}\n"
    assert out["near_cap"] is True and "consolidated" not in out and len(versions) == 1
    sizes = [s["chars"] for s in out["largest_sections"]]
    assert sizes == sorted(sizes, reverse=True) and out["largest_sections"][0]["section"]
    assert "mode revise" in out["next_step"]


async def test_c_a_write_that_cannot_fit_is_refused_and_nothing_changes(monkeypatch) -> None:
    # One diary line is there, too short to make the room: it stays as well.
    before = _rules_body(11900, "Notes\n2026-12-10 the run read 4 cases.\nThe VPN pool is noise.")
    skill = _skill(before)
    agent, versions, recorded, _ = _patch(monkeypatch, skill)
    answer = await _tool(agent)(title="New", text="n" * 600)
    assert answer.startswith("Refused: the skill would pass") and "it holds 11900 of 12000" in answer
    assert skill.content == before and versions == [] and len(recorded) == 1


@pytest.mark.parametrize("mode", ["append", "revise"])
async def test_c_d_a_write_fits_once_the_repeats_and_the_diary_are_gone(monkeypatch, mode) -> None:
    repeat = "The VPN pool is noise. " + "v" * 300 + "."
    diary = "2026-12-10 the run read " + "c" * 310 + "."
    before = _rules_body(11900, f"Notes\n{repeat}\n{diary}\n{repeat}", f"Later\n{RULE}\n{diary}")
    skill = _skill(before)
    agent, versions, recorded, _ = _patch(monkeypatch, skill)
    out = json.loads(await _tool(agent)(title="New", text="n" * 600, mode=mode))
    # The repeat, then one diary line: the second diary line stays, the write already fits.
    assert out["consolidated"]["removed"] == [{"section": "Notes", "text": f"{repeat}\n{diary}"}]
    assert out["consolidated"]["from_size"] == 11900 and "write it back" in out["consolidated"]["note"]
    expected = before.replace(f"{repeat}\n{diary}\n{repeat}", repeat) + "\n## New\n" + "n" * 600 + "\n"
    assert skill.content == expected and out["size"] == len(expected) <= 12000
    assert len(versions) == 2 and recorded == []


async def test_c_a_diary_in_the_section_appended_to_makes_room(monkeypatch) -> None:
    diary = "2026-12-10 the run read " + "c" * 600 + "."
    skill = _skill(_rules_body(11900, f"Notes\n{diary}\n{RULE}"))
    agent, _, _, _ = _patch(monkeypatch, skill)
    out = json.loads(await _tool(agent)(title="Notes", text="n" * 500))
    assert out["consolidated"]["removed"] == [{"section": "Notes", "text": diary}]
    assert f"## Notes\n{RULE}\n{'n' * 500}\n" in skill.content


def test_b_a_pass_removes_repeats_and_diary_lines_and_no_other_line() -> None:
    left, gone = _clean(
        "2026-12-10 the run read 4 cases.",
        RULE,
        "- (run 1a2b3c4d) closed 2 cases.",
        "The VPN pool is noise.",
        RULE,
    )
    assert left == [RULE, "The VPN pool is noise."]
    assert gone == [RULE, "2026-12-10 the run read 4 cases.", "- (run 1a2b3c4d) closed 2 cases."]
    assert _clean("no end mark", "no end mark") == (["no end mark"], ["no end mark"])


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param(["2026-12-10 the run read 4 cases."], id="the only line of a section"),
        pytest.param([RULE, "2026-12-10: Sam decided that prod is out."], id="a dated decision"),
        pytest.param([RULE, "2026-12-10, run 1a2b3c4d: never launch on prod."], id="a dated rule"),
        pytest.param([RULE, "2026-12-10: don\u2019t launch on prod."], id="a dated rule, curly apostrophe"),
        pytest.param([RULE, "The window opened on", "2026-12-10 and closed the same day."], id="wrapped before"),
        pytest.param([RULE, "2026-12-10 the run read 4 cases and", "never closed one."], id="wrapped after"),
        pytest.param([RULE, "2026-12-10 the VPN pool was noise.", "Also the guest Wi-Fi."], id="read on from"),
        pytest.param([RULE, "Dates of the freeze:", "2026-12-10 to 2026-12-12."], id="introduced"),
        pytest.param([RULE, "- 2026-12-10 the run read 4 cases.", "  - Prod is out."], id="with a sub-item"),
        pytest.param(["If a case is open,", RULE, "", RULE], id="a repeat of a part of a sentence"),
        pytest.param(["In prod:", "- Restart.", "In the lab:", "- Restart."], id="same item, other lead-in"),
        pytest.param(["Not in prod.", "- Restart.", "Fine in the lab.", "- Restart."], id="same item, other text"),
        pytest.param(["### Prod", "Ask first.", RULE, "### Lab", "Ask first.", RULE], id="other sub-heading"),
        pytest.param(["```", "run 1a2b3c4d", "exit", "exit", "```"], id="code"),
        pytest.param(["| a |", "|---|", "| 1 |", "| 1 |"], id="table"),
        pytest.param(["one long line " + "x" * 900 + ". " + RULE], id="a long line"),
    ],
)
def test_b_a_line_the_text_needs_is_kept(lines) -> None:
    assert _clean(*lines) == (lines, [])


def test_b_untouched_sections_keep_their_blank_lines_and_the_revised_one_is_left_alone() -> None:
    body = "Intro\n\n## A\n\nOne.\n\n\nTwo.\n\n## B\nSame.\nSame.\n\n## C\nSame.\nSame."
    out, removed = learned.consolidate_body(body, target=0, protect="b")
    assert out == "Intro\n\n## A\n\nOne.\n\n\nTwo.\n\n## B\nSame.\nSame.\n\n## C\nSame."
    assert removed == [{"section": "C", "text": "Same."}]
    assert learned.consolidate_body(None, target=0) == ("", [])
