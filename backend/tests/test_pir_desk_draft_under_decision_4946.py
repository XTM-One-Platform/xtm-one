"""#4946: a PIR desk run never extends a draft whose approval card is answered.

Two desk assignments run side by side on one standing draft. A person answered Validate on
the draft's approval card; a triage run that started before the answer kept writing into the
same draft, so the Gate answered run refused to apply content the person never saw and asked
again. Every draft-writing desk prompt now reads the draft's approval item before the first
write and again before each one: a draft under decision is never extended, the run's
additions (delegated hunt and detection tasks included) go into a new draft with its own
approval item, stored as the PIR's pending draft and promoted by the gate answer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

_STAGING_RUNS = ("PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE)


def _seeded(name: str) -> dict[str, Any]:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _flat(name: str) -> str:
    return _seeded(name)["prompt"].replace("\n", " ")


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_a_draft_under_decision_is_never_extended(name: str) -> None:
    flat = _flat(name)
    rule = flat.index("A draft under decision is never extended")
    # The item is read before the first write, by the draft's own approval key, any status.
    assert "Before the first write into the stored draft of a PIR" in flat
    assert f"correlation key {pir.DRAFT_APPROVAL_PREFIX} followed by the draft id, any status" in flat
    # Answered, claimed by a run or closed: nothing written into it, never selected.
    assert "an answer stamped on it, needs_human false, claimed or in progress by a run, done or cancelled" in flat
    assert "write nothing into it and never select it with use_opencti_draft" in flat
    # The run's additions go into a new draft with its own approval item.
    assert "Create a new draft with create_opencti_draft for this run's additions" in flat
    assert "file the new draft's own approval item" in flat
    # The rule is read before the run files or carded anything.
    assert rule < flat.index(f"{pir.DRAFT_APPROVAL_PREFIX} followed by the draft id, created with dedupe true")


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_the_item_is_read_again_before_each_draft_write(name: str) -> None:
    flat = _flat(name)
    assert "Read the item again immediately before each later write into a draft" in flat
    assert "an answer can land during the run" in flat
    assert "moves the rest of this run's writes to a new draft" in flat


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_delegated_hunt_and_detection_tasks_write_into_the_new_draft(name: str) -> None:
    flat = _flat(name)
    assert "name the new draft by its full id in every brief you delegate" in flat
    assert "a hunt or detection task writes into the new draft, never into the one under decision" in flat


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_the_new_draft_is_stored_as_the_pending_draft_of_its_pir(name: str) -> None:
    flat = _flat(name)
    assert (
        f"store its id as the pending_draft_id of that PIR next to the case id in shared state {pir.STATE_KEY}" in flat
    )
    assert "the draft under decision keeps its draft id until the gate answer applies it" in flat
    # The answered-card branch of the refresh rule now names the consequence.
    assert "this run's later writes go into a new draft with its own item, never into it" in flat


def test_the_gate_answer_promotes_the_pending_draft() -> None:
    flat = _seeded("Gate answered")["prompt"].replace("\n", " ")
    applied = flat.index("validate exactly that draft with apply_opencti_draft")
    promoted = flat.index(
        "a pending_draft_id of that PIR (additions staged while this draft was under decision) then becomes its draft id"
    )
    assert applied < promoted
    assert "a pending_draft_id becomes the draft id, decided by its own item" in flat


def test_the_persona_step_5_says_the_same() -> None:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    text = path.read_text(encoding="utf-8")
    step = text[text.index("5. **Validate**") : text.index("6. **Clean up**")]
    assert "**A draft under decision is never extended**" in step
    assert "never select it with `use_opencti_draft`" in step
    assert "`create_opencti_draft`" in step and "`pending_draft_id`" in step
    assert "Read the item again immediately before each later write into a draft" in step
    assert "one `pending_draft_id` while that draft is under decision" in text
