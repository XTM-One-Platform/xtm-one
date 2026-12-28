# SPDX-License-Identifier: Apache-2.0
"""The CTEM validation decision and its launch scope (#2482, Sam, 26 Nov 2026; #3023, 29 Nov 2026).

Pinned without a database:
- a bounded case (at most 50 assets) is validated on exactly its own assets with
  no scope decision (#3023 point 1);
- a broad case offers three scopes with their asset counts, default (the whole
  group) first and recommended, the organization's sample group, a custom set
  (#3023 point 2), launched through ``manage_openaev_scenario`` ``asset_ids``;
- the Gate answered prompt launches the scope the answer chose, a plain approve
  being the default (no breaking change for an existing decision);
- autonomous: the validation gate files no decision and the re-test prompts
  launch the default scope when the gate runs, the case's assets on a bounded case.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agents.builtin_agents import CTEM_F1_ASSIGNMENTS, CTEM_F2_ASSIGNMENTS
from app.agents.builtin_fleet_docs import BUILTIN_FLEET_STRUCTURED, CTEM_VALIDATION_GATE
from app.agents.seed import SEED_DATA_DIR
from app.services.fleet_autonomy import waiting_gate_keys

_ORCHESTRATORS = ("ctem-threat-response-orchestrator", "ctem-vuln-prioritization-orchestrator")
_FLEETS = ("ctem-loop", "ctem-vuln-prioritization")


def _persona(name: str) -> str:
    return (SEED_DATA_DIR / "agent_persona" / f"{name}.md").read_text()


def _assignment(assignments: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(a for a in assignments if a["name"] == name)


@pytest.mark.parametrize("persona", _ORCHESTRATORS)
def test_a_bounded_case_is_validated_on_its_own_assets_with_no_scope_decision(persona: str) -> None:
    text = _persona(persona)
    assert "the case's own assets come first" in text
    assert "bounded set of at most 50 is validated on exactly those assets with no scope decision" in text
    assert '"Case assets: N assets"' in text
    assert "a case asset with no OpenAEV asset is named as not tested" in text
    assert text.index("the case's own assets come first") < text.index("**Default**")


@pytest.mark.parametrize("persona", _ORCHESTRATORS)
def test_a_broad_case_offers_default_first_then_the_sample_group_then_custom_with_counts(persona: str) -> None:
    text = _persona(persona)
    assert (
        "offers three scopes, each naming its asset count, default first and the recommended one unless a recorded organization decision says otherwise"
        in text
    )
    default = text.index("**Default**, the scenario's own targets, the whole asset group(s)")
    sample = text.index("**Sample**, the organization's validation sample group")
    custom = text.index("**Custom**, the assets the person names")
    assert default < sample < custom
    assert "`validation_sample_groups`" in text
    assert "else a few assets of the group (3 unless the person says otherwise" in text  # no setting: today's 3
    assert "`launch` without `asset_ids`" in text
    # #4934: the sample and custom scopes run the case scenario itself in place, never a copy.
    assert "Sample and custom launch with `case_id` and their `asset_ids`" in text
    assert "the case scenario itself in place on those assets, never a" in text
    assert "the result measures only those assets" in text
    assert "never more than the group holds" in text
    assert "the case's own asset always included when the case names one" in text
    assert "The person may name the assets in their own words" in text
    assert "keeps it" in text  # the daily repeat keeps the scope chosen
    assert '"does not close the case"' in text
    assert "never widen by yourself" in text


@pytest.mark.parametrize("persona", _ORCHESTRATORS)
def test_the_scope_and_count_are_written_and_a_host_found_outside_is_kept(persona: str) -> None:
    text = _persona(persona)
    assert "`scope` case_assets, default, sample or custom; `asset_count`" in text
    assert '"Validated on 1 asset (sample: Windows sample)"' in text
    assert "outside the case's assets is never dropped" in text
    assert (
        'always launches the default scope, written on the case as passed automatically with scope "default (whole group)"'
        in text
    )
    assert 'on a bounded case the default is the case\'s assets, written with scope "case assets"' in text


@pytest.mark.parametrize("assignments", [CTEM_F1_ASSIGNMENTS, CTEM_F2_ASSIGNMENTS])
def test_gate_answered_launches_the_chosen_scope_and_a_plain_approve_is_the_default(
    assignments: list[dict[str, Any]],
) -> None:
    prompt = _assignment(assignments, "Gate answered")["prompt"]
    assert "a plain approve or the default option launches the default scope" in prompt
    assert "manage_openaev_scenario launch without asset_ids" in prompt
    assert "or on a bounded case its own assets" in prompt
    # #4934: a sample launches the case scenario in place (case_id + the sampled asset_ids), never a copy.
    assert "with case_id and those asset_ids: the case scenario itself on the sampled assets, never a copy" in prompt
    assert "a copy of the scenario, the original unchanged" not in prompt
    assert "Write the scope, the assets, the injects launched and the scenario launched on the case" in prompt
    # #3100: an approval of specific checks launches exactly those injects.
    assert "launches with inject_ids set to exactly those injects, never the whole scenario" in prompt
    assert "scope and asset_count on record_ctem_case_validation" in prompt


@pytest.mark.parametrize("assignments", [CTEM_F1_ASSIGNMENTS, CTEM_F2_ASSIGNMENTS])
def test_the_retest_decision_names_both_scopes_and_leaves_the_recommendation_to_the_agent(
    assignments: list[dict[str, Any]],
) -> None:
    prompt = _assignment(assignments, "Re-test due")["prompt"]
    default = prompt.index("the default scope (the scenario's own target groups)")
    assert prompt.index("on a bounded case its own assets") < default < prompt.index("sample of")
    # #7190: the prompt says what each scope is, never which one to recommend.
    assert "first and recommended" not in prompt
    assert "your recommendation" in prompt
    assert "each with its asset count" in prompt
    assert "launch it now on the default scope (the case's assets on a bounded case)" in prompt


@pytest.mark.parametrize("slug", _FLEETS)
def test_autonomous_files_no_validation_decision(slug: str) -> None:
    """Autonomous: the gate runs, so no sample decision is filed and the default scope launches."""
    gates = BUILTIN_FLEET_STRUCTURED[slug]["gates"]
    assert CTEM_VALIDATION_GATE not in waiting_gate_keys("autonomous", gates)
    assert CTEM_VALIDATION_GATE in waiting_gate_keys("full_gates", gates)
