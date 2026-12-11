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
    assert "never create a second item for a draft" in prompt
    assert "Read list_work_items with that correlation key first, any status" in prompt
    assert "approval_items" in prompt
    # The draft id is stored next to the case id.
    assert f"Store the draft id next to the case id of its PIR in shared state {pir.STATE_KEY}" in prompt
    # The unfinished-package rule of #2659 is kept on both triage prompts.
    if name != pir.FOLLOWUP_DUE:
        assert pir.FOLLOWUP_PREFIX in prompt


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_a_run_that_extends_a_draft_refreshes_its_open_card_4764(name: str) -> None:
    """#4764: the open approval card of an extended draft is rewritten, marking re-checked."""
    prompt = _seeded(name)
    flat = prompt["prompt"].replace("\n", " ")
    refresh = flat.index("When the draft already has an open approval item, refresh it instead")
    # The marking check runs again on the draft as it stands, before the card is rewritten.
    rerun = flat.index("run the marking check again on the draft as it stands now, after this run's additions")
    rewrite = flat.index("rewrite that item's card with update_work_item and ask")
    assert refresh < rerun < rewrite
    assert "Before you file or refresh a draft's approval item, run check_opencti_draft_markings" in flat
    # The card names the draft now, everything added since it was created and the marking result.
    assert "the question unchanged" in flat
    assert "what the draft holds now (counts by object type) and every object added since the card was created" in flat
    assert "the marking check result" in flat
    assert (
        "the options validate and discard with their effect (the validate effect names those objects), and your recommendation"
        in flat
    )
    assert "a note alone never changes the card" in flat
    # Never a second item; an answered or closed item follows the #4382 rules.
    assert "never create a second item for a draft" in flat
    assert "When its item is no longer open (answered or closed), file nothing for it here" in flat
    # The refresh is counted in the run JSON, declared by the orchestrator's schema.
    assert "each item you refreshed in approval_items_refreshed" in flat
    orchestrator = next(a for a in pir.PIR_DESK_AGENTS if a["slug"] == pir.ORCHESTRATOR)
    assert "approval_items_refreshed" in orchestrator["output_schema"]["properties"]


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_the_refresh_rebuilds_the_card_from_the_draft_read_at_write_time_4928(name: str) -> None:
    """#4928: two runs on one draft: the card names the draft's content, read just before the write."""
    flat = _seeded(name)["prompt"].replace("\n", " ")
    reread = flat.index("immediately before the write, read the draft again with get_opencti_draft_info")
    rewrite = flat.index("rewrite that item's card with update_work_item and ask")
    assert reread < rewrite
    # A conditional write: a card another run refreshed in between is never overwritten blind.
    assert "passing expect_updated_at as the item's updated_at you just read" in flat
    assert "never only from this run's additions" in flat
    assert "the validate effect names those objects" in flat
    assert "read the draft and the item again, rebuild the card from both and write once more" in flat
    assert "what this run added" not in flat


def test_the_persona_refreshes_the_card_from_the_draft_with_a_conditional_write_4928() -> None:
    text = _persona()
    assert "`expect_updated_at`" in text
    assert "never only from this run's additions" in text
    assert "what this run added" not in text


def test_the_persona_refreshes_the_open_card_of_an_extended_draft_4764() -> None:
    text = _persona()
    assert "`approval_items_refreshed`" in text
    assert "`update_work_item` with `ask`" in text
    assert "run the marking check again" in text


def test_the_gate_answered_listener_applies_a_draft_and_a_lost_case() -> None:
    prompt = _seeded("Gate answered")["prompt"]
    assert f"A key under {pir.DRAFT_APPROVAL_PREFIX}" in prompt
    assert "apply_opencti_draft" in prompt and "when the tool is not offered" in prompt
    assert f"A key under {pir.LOST_CASE_PREFIX}" in prompt
    # The indicator revocation keeps its rule.
    assert "revoke exactly the indicator the item names" in prompt


@pytest.mark.parametrize("name", _DESK_RUNS)
def test_a_draft_gone_from_opencti_closes_every_card_that_names_it_4382(name: str) -> None:
    """#4382: a deleted or validated draft closes its approval card and the cards naming it."""
    prompt = _seeded(name)["prompt"]
    flat = prompt.replace("\n", " ")
    # Every open approval card is read, the ones left open before the fix included (the orphans
    # are closed by the first run after the upgrade, no migration).
    assert f"correlation_key_prefix {pir.DRAFT_APPROVAL_PREFIX} and open_only true" in flat
    assert "the cards an earlier run left open included" in flat
    # Only a not found reads gone: an error keeps the cards.
    assert "an error or a timeout is not an answer" in flat
    # The approval card and every other open desk card naming the draft are closed.
    assert f"the item keyed {pir.DRAFT_APPROVAL_PREFIX} followed by its id" in flat
    assert f"every other open item under {pir.KEY_PREFIX} whose key, title or description names that draft id" in flat
    # The lost-case card the same run files is never closed by the sweep.
    assert f"except a key under {pir.LOST_CASE_PREFIX}" in flat
    # Validated: done; deleted: cancelled; each with the reason.
    assert f"status done and the result '{pir.DRAFT_VALIDATED_RESULT}' when its case is in the live data" in flat
    assert f"status cancelled and the result '{pir.DRAFT_GONE_RESULT}'" in flat
    assert "never asked about again" in flat
    # A validated case files no person card, and the cards are closed before the lost-case rule.
    assert "reuse the live case: no person card for it" in flat
    assert prompt.index(pir.DRAFT_GONE_RESULT) < prompt.index(f"{pir.LOST_CASE_PREFIX} followed by the draft id")


def test_the_desk_keys_share_one_namespace_4382() -> None:
    for key in (pir.STATE_KEY, pir.APPROVAL_PREFIX, pir.FOLLOWUP_PREFIX):
        assert key.startswith(pir.KEY_PREFIX)
    assert pir.STATE_KEY == "opencti:pir-desk:state"
    assert pir.FOLLOWUP_PREFIX == "opencti:pir-desk:followup:"


def test_the_persona_closes_the_cards_of_a_gone_draft_4382() -> None:
    text = _persona()
    assert "Close the cards of a draft that is gone" in text
    assert "`correlation_key_prefix`" in text and "`open_only: true`" in text
    assert f"`{pir.DRAFT_VALIDATED_RESULT}`" in text
    assert f"`{pir.DRAFT_GONE_RESULT}`" in text
    assert "no person card for it" in text
    assert "never a `opencti:pir-desk:approval:lost:` one" in text


def test_the_persona_names_the_draft_check_the_approval_item_and_the_draft_id() -> None:
    text = _persona()
    assert "## Check the standing cases first" in text
    assert "get_opencti_draft_info" in text
    assert "`opencti:pir-desk:approval:draft:`" in text
    assert "`opencti:pir-desk:approval:lost:`" in text
    assert "`approval_items`" in text
    assert "one case id and one draft id per PIR" in text
    assert "Never rebuild it silently" in text
