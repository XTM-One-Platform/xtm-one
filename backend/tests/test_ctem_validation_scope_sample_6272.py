# SPDX-License-Identifier: Apache-2.0
"""A bounded case's validation gate offers the configured sample group; a scope refusal never closes (#6272).

Pinned without a database:
- a bounded case whose assets run Windows and macOS, with a Windows sample group of one member in the
  inventory, offers its own assets and the sample (count 1, in the inventory), one recommended with its
  reason; a sample covering every platform is recommended over the case's assets;
- a sample group of another platform, out of the inventory or whose members' executors are all inactive
  is left out with its reason;
- a case asset whose OpenAEV executor is inactive is named and kept out of the recommended run;
- the card gains "Run on the sample (<group>, N devices)" and "Run on another scope", states the
  recommendation and what it leaves out, and is unchanged when completed twice;
- answering the sample run records scope "sample" and its label; a close whose words ask for another
  scope is not applied until the same close is answered again.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.services.ctem.validation import validation_scope_card as card
from app.services.ctem.validation import validation_scopes as scopes

_WIN = {"platform": "Windows", "asset_group_id": "g-win", "name": "Windows sample"}
_LIN = {"platform": "Linux", "asset_group_id": "g-lin", "name": "Linux sample"}
_ASSETS = [{"name": "desk-01", "asset_id": "a1"}, {"name": "mac-02", "asset_id": "a2"}]
_FACTS = {"a1": {"platform": "Windows", "inactive": False}, "a2": {"platform": "macOS", "inactive": False}}
_COUNTS = {"g-win": {"name": "Windows sample", "asset_count": 1}}
_KEY = "ctem:validation:00000000-0000-0000-0000-000000000001"


def _kinds(out: dict[str, Any]) -> list[str]:
    return [s["kind"] for s in out["scopes"]]


def _recommended(out: dict[str, Any]) -> list[str]:
    return [s["kind"] for s in out["scopes"] if s["recommended"]]


def test_a_bounded_case_offers_its_assets_and_the_matching_sample() -> None:
    out = scopes.candidate_scopes(_ASSETS, [_WIN], _COUNTS, asset_facts=_FACTS, active_members={"g-win": 1})
    assert out["bounded"] is True and _kinds(out) == ["case_assets", "sample", "custom"]
    sample = out["scopes"][1]
    assert sample["asset_count"] == 1
    assert sample["groups"] == [
        {
            "platform": "Windows",
            "asset_group_id": "g-win",
            "name": "Windows sample",
            "asset_count": 1,
            "in_inventory": True,
        }
    ]
    # The sample covers Windows only: the macOS asset keeps the run on the case's own assets.
    assert _recommended(out) == ["case_assets"]
    assert out["recommended_because"] == "the sample does not cover macOS, which the case's assets run"
    assert out["rule"] == scopes.BOUNDED_RULE and "organization decision" in out["rule"]


def test_a_sample_covering_every_platform_is_recommended() -> None:
    facts = {"a1": {"platform": "Windows"}, "a2": {"platform": "windows"}}
    out = scopes.candidate_scopes(_ASSETS, [_WIN], _COUNTS, asset_facts=facts, active_members={"g-win": 1})
    assert _recommended(out) == ["sample"]
    assert "covers every platform" in out["recommended_because"]


def test_a_platform_mismatch_and_an_inactive_sample_are_left_out_with_their_reason() -> None:
    counts = {**_COUNTS, "g-lin": {"name": "Linux sample", "asset_count": 2}}
    out = scopes.candidate_scopes(_ASSETS, [_WIN, _LIN], counts, asset_facts=_FACTS, active_members={})
    assert _kinds(out) == ["case_assets", "custom"]
    reasons = {g["name"]: g["reason"] for g in out["left_out"]}
    assert reasons["Windows sample"] == "every member's OpenAEV executor is inactive"
    assert reasons["Linux sample"].startswith("its platform Linux is not one the case's assets run")


def test_unknown_platforms_keep_every_held_sample_but_recommend_the_case_assets() -> None:
    out = scopes.candidate_scopes(_ASSETS, [_WIN, _LIN], {**_COUNTS, "g-lin": {"name": "L", "asset_count": 2}})
    assert _kinds(out) == ["case_assets", "sample", "custom"]
    assert len(out["scopes"][1]["groups"]) == 2 and _recommended(out) == ["case_assets"]


def test_an_asset_with_an_inactive_executor_is_named_and_not_recommended() -> None:
    facts = {"a1": {"platform": "Windows", "inactive": True}, "a2": {"platform": "macOS"}}
    out = scopes.candidate_scopes(_ASSETS, [_WIN], _COUNTS, asset_facts=facts, active_members={"g-win": 1})
    case_scope = out["scopes"][0]
    assert case_scope["inactive_assets"] == ["desk-01"] and case_scope["asset_count"] == 1
    lines = card.scope_lines(out)
    assert any(
        line.startswith("Executor inactive: desk-01") and "not part of the suggested run" in line for line in lines
    )


def test_every_asset_inactive_recommends_the_sample() -> None:
    facts = {"a1": {"platform": "Windows", "inactive": True}, "a2": {"platform": "Windows", "inactive": True}}
    out = scopes.candidate_scopes(_ASSETS, [_WIN], _COUNTS, asset_facts=facts, active_members={"g-win": 1})
    assert _recommended(out) == ["sample"]


def _ask() -> dict[str, Any]:
    return {
        "question": "Run the validation of this case?",
        "context": "The case scenario emulates the threat on the case's two hosts.",
        "options": [
            {
                "key": "A",
                "label": "Approve once on the case assets",
                "effect": "Launch the scenario on the case's assets.",
            },
            {"key": "B", "label": "Ticket instead", "effect": "Do not run: open a ticket."},
            {"key": "C", "label": "Reject and close (not relevant)", "effect": "Close the case as not relevant."},
        ],
        "recommendation": "A",
    }


def test_the_card_offers_the_sample_and_a_rescope_and_states_why() -> None:
    out = scopes.candidate_scopes(_ASSETS, [_WIN, _LIN], _COUNTS, asset_facts=_FACTS, active_members={"g-win": 1})
    ask = card.compose(_ask(), out)
    labels = [o["label"] for o in ask["options"]]
    assert labels[-2:] == ["Run on the sample (Windows sample, 1 device)", "Run on another scope"]
    assert ask["options"][-1]["needs_text"] is True
    assert ask["recommendation"] == "A"
    assert ask["context"].startswith(_ask()["context"])
    assert (
        "\nValidation scope: the platform suggests a run on the case's own assets (2 devices) because" in ask["context"]
    )
    assert "Sample group not offered: Linux sample (Linux), not in the inventory." in ask["context"]
    # Completed again (an update re-runs the completion): nothing doubles.
    again = card.compose(ask, out)
    assert again["options"] == ask["options"] and again["context"] == ask["context"]


def test_the_agent_scope_is_kept_and_the_sample_fills_in_or_covers_an_unheld_launch() -> None:
    facts = {"a1": {"platform": "Windows"}, "a2": {"platform": "Windows"}}
    out = scopes.candidate_scopes(_ASSETS, [_WIN], _COUNTS, asset_facts=facts, active_members={"g-win": 1})
    assert card.compose(_ask(), out)["recommendation"] == "A"
    assert card.compose({**_ask(), "recommendation": None}, out)["recommendation"] == card.SAMPLE_KEY
    # No person holds the launch: a run on production hosts gives way to the sample.
    assert card.compose(_ask(), out, held=False)["recommendation"] == card.SAMPLE_KEY
    assert card.compose({**_ask(), "recommendation": "B"}, out, held=False)["recommendation"] == "B"


def test_a_broad_case_leaves_the_card_as_given() -> None:
    out = scopes.candidate_scopes(None, [_WIN], _COUNTS)
    assert card.compose(_ask(), out) == _ask()


def test_answering_the_sample_run_records_its_scope_and_label() -> None:
    option = {"key": "SAMPLE", "label": "Run on the sample (Windows sample, 1 device)"}
    assert card.answer_scope(option) == {"scope": "sample", "scope_label": "Windows sample", "asset_count": 1}
    assert card.answer_scope({"label": card.RESCOPE_LABEL}) == {"scope": "custom", "rescope": True}
    assert card.answer_scope({"label": "Approve once on the case assets"}) is None


def test_a_long_sample_label_keeps_the_scope_it_records() -> None:
    names = ", ".join(f"Validation sample group number {i}" for i in range(6))
    label = card.sample_option_label(names, 12)
    assert len(label) <= card.MAX_LABEL_CHARS and label.endswith(", 12 devices)")
    found = card.answer_scope({"key": card.SAMPLE_KEY, "label": label})
    assert found is not None and found["scope"] == "sample" and found["asset_count"] == 12
    assert card.sample_option_label("Windows sample", 1) == "Run on the sample (Windows sample, 1 device)"


def test_a_close_asking_for_another_scope_is_not_applied_until_confirmed() -> None:
    item = SimpleNamespace(correlation_key=_KEY, payload={})
    words = "I wanted to run on the sample and it's not proposed"
    assert card.rescope_close(item, "C", "Reject and close (not relevant)", words) is True
    # A close with no scope words, or a re-scope that closes nothing, is applied as before.
    assert card.rescope_close(item, "C", "Reject and close (not relevant)", "duplicate of another case") is False
    assert card.rescope_close(item, "RESCOPE", card.RESCOPE_LABEL, words) is False
    # The same close answered again after the first was held is the person's confirmation.
    item.payload = {"answer": {"option": "C", "not_applied": card.NOT_APPLIED_RESCOPE}}
    assert card.rescope_close(item, "C", "Reject and close (not relevant)", words) is False
    # Another gate is never held.
    other = SimpleNamespace(correlation_key="ctem:remediation:00000000-0000-0000-0000-000000000001", payload={})
    assert card.rescope_close(other, "C", "Reject and close (not relevant)", words) is False
