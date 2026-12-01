"""#3256: the PIR desk's standing case is staged in an OpenCTI draft; every draft is asked about once.

The OpenCTI integration stages every write of the desk in a draft, so the standing
case, a hunt package and a detection set lived only in a draft nothing ever asked a
person to validate, and were lost with it. Every desk prompt now starts with a case
check (stored draft and live case read, a lost case cleared, named in
``missing_context`` and filed once), and every staged draft gets one ``needs_human``
approval item keyed by its draft id, counted in ``approval_items``, with the draft id
stored next to the case id.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

_DESK_RUNS = (
    "PIR match created",
    pir.REPORT_CONTAINED,
    pir.FOLLOWUP_DUE,
    "Weekly PIR answer",
    "Half-year threat landscape",
    "Stale indicator clean-up",
)
_STAGING_RUNS = ("PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE)


def _seeded(name: str) -> dict[str, Any]:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _persona() -> str:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    return path.read_text(encoding="utf-8")


def test_the_new_keys_sit_under_the_approval_prefix_and_never_under_the_followup_one() -> None:
    assert pir.DRAFT_APPROVAL_PREFIX == "opencti:pir-desk:approval:draft:"
    assert pir.LOST_CASE_PREFIX == "opencti:pir-desk:approval:lost:"
    for prefix in (pir.DRAFT_APPROVAL_PREFIX, pir.LOST_CASE_PREFIX):
        # The Gate answered listener hears every key under APPROVAL_PREFIX.
        assert prefix.startswith(pir.APPROVAL_PREFIX)
        assert not prefix.startswith(pir.FOLLOWUP_PREFIX)
    gate = _seeded("Gate answered")
    assert pir.APPROVAL_PREFIX in repr(gate["trigger_config"])


@pytest.mark.parametrize("name", _DESK_RUNS)
def test_every_desk_run_starts_with_the_case_check(name: str) -> None:
    prompt = _seeded(name)["prompt"]
    check = prompt.index("Before anything else, check the standing case")
    assert pir.STATE_KEY in prompt and "get_opencti_draft_info" in prompt
    # The lost case: ids cleared, named in missing_context, one item per draft id, no silent rebuild.
    assert "clear its case id and draft id" in prompt
    assert "missing_context" in prompt
    assert f"{pir.LOST_CASE_PREFIX} followed by the draft id" in prompt
    assert "never more than one per draft id" in prompt
    assert "do not rebuild it silently" in prompt.replace("\n", " ")
    # A validated draft: the live case is reused, no new draft for it.
    assert "reuse the live case" in prompt
    # The check is read before the run's own work.
    assert check < prompt.index("Answer with the run JSON")


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_every_staging_run_files_one_approval_item_per_draft(name: str) -> None:
    prompt = _seeded(name)["prompt"]
    assert f"{pir.DRAFT_APPROVAL_PREFIX} followed by the draft id" in prompt
    assert "dedupe true" in prompt and "needs_human true" in prompt
    # A second run on the same draft emits none: the key is read first, any status.
    assert "a draft that already has its item gets no second one" in prompt
    assert "Read list_work_items with that correlation key first, any status" in prompt
    assert "approval_items" in prompt
    # The draft id is stored next to the case id.
    assert f"Store the draft id next to the case id of its PIR in shared state {pir.STATE_KEY}" in prompt
    # The unfinished-package rule of #2659 is kept on both triage prompts.
    if name != pir.FOLLOWUP_DUE:
        assert pir.FOLLOWUP_PREFIX in prompt


def test_the_gate_answered_listener_applies_a_draft_and_a_lost_case() -> None:
    prompt = _seeded("Gate answered")["prompt"]
    assert f"A key under {pir.DRAFT_APPROVAL_PREFIX}" in prompt
    assert "apply_opencti_draft" in prompt and "when the tool is not offered" in prompt
    assert f"A key under {pir.LOST_CASE_PREFIX}" in prompt
    # The indicator revocation keeps its rule.
    assert "revoke exactly the indicator the item names" in prompt


def test_the_persona_names_the_draft_check_the_approval_item_and_the_draft_id() -> None:
    text = _persona()
    assert "## Check the standing cases first" in text
    assert "get_opencti_draft_info" in text
    assert "`opencti:pir-desk:approval:draft:`" in text
    assert "`opencti:pir-desk:approval:lost:`" in text
    assert "`approval_items`" in text
    assert "one case id and one draft id per PIR" in text
    assert "Never rebuild it silently" in text
