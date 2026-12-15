# SPDX-License-Identifier: Apache-2.0
"""#5662: a validation gate whose verdict is read outside OpenAEV scoring keeps its recommendation.

Pinned without a database and without OpenAEV:
- ``payload.verdict_source`` other than ``openaev_score`` lists the failing collector and keeps the
  agent's recommendation, with no "moved by the platform" line;
- the same gate without a verdict source moves as before (#5302) and shows "Agent recommended A: ..."
  next to the move line;
- the whole-scope test reads the agent's words only: the platform's closing sentences
  (``PARTIAL_RUN``) and negated scope words never count, and an option naming its own injects is bounded;
- a launch whose label says "every endpoint" is still moved.
"""

from __future__ import annotations

from typing import Any

from app.services import ctem_validation_healthcheck as healthcheck
from app.services.ctem_validation_scenario import PARTIAL_RUN

_ERROR = ["security_system_collector"]
_ASK: dict[str, Any] = {
    "question": "Run the re-test on the scenario's whole scope?",
    "context": "The verdict is read directly in the EDR about one hour after the last step.",
    "options": [
        {"key": "A", "label": "Launch on the whole scope", "effect": "Runs on the scenario's targets."},
        {"key": "B", "label": "Reject and clean up", "effect": "Deletes the scenario."},
        {"key": "C", "label": "Validate manually", "effect": "A person tests the threat outside this scenario."},
    ],
    "recommendation": "A",
}


def _full(ask: Any) -> str:
    return str(ask.get("context_full") or ask["context"])


def test_a_declared_edr_verdict_keeps_the_recommendation() -> None:
    payload = {"verdict_source": "edr_direct"}
    out = healthcheck.apply_errors(_ASK, _ERROR, payload=payload)
    full = _full(out)
    assert str(out["context"]).startswith(healthcheck.HEALTHCHECK_LEAD)
    assert out["recommendation"] == "A"
    assert healthcheck.MOVED_LEAD not in full
    assert healthcheck.VERDICT_LEAD in full and "direct read in the EDR" in full
    assert healthcheck.apply_errors(out, _ERROR, payload=payload) == out


def test_every_declared_source_outside_openaev_keeps_it() -> None:
    for source in ("edr_direct", "manual_check", "external", " EDR_DIRECT "):
        out = healthcheck.apply_errors(_ASK, _ERROR, payload={"verdict_source": source})
        assert out["recommendation"] == "A", source


def test_no_or_unknown_source_moves_and_shows_the_agent_recommendation() -> None:
    for payload in (None, {}, {"verdict_source": "openaev_score"}, {"verdict_source": "guess"}):
        out = healthcheck.apply_errors(_ASK, _ERROR, payload=payload)
        full = _full(out)
        assert out["recommendation"] == "C"
        assert f"{healthcheck.MOVED_LEAD} from A to C" in full
        assert f"{healthcheck.AGENT_LEAD} A: Launch on the whole scope." in full
        assert healthcheck.VERDICT_LEAD not in full


def test_the_agent_reason_is_read_from_the_payload_and_the_move_is_idempotent() -> None:
    payload = {"recommendation_reason": "The EDR read decides the case within the hour"}
    once = healthcheck.apply_errors(_ASK, _ERROR, payload=payload)
    assert f"{healthcheck.AGENT_LEAD} A: The EDR read decides the case within the hour." in _full(once)
    twice = healthcheck.apply_errors(once, _ERROR, payload=payload)
    assert twice == once
    assert _full(twice).count(healthcheck.AGENT_LEAD) == 1


def test_a_move_written_before_the_source_was_declared_is_undone() -> None:
    moved = healthcheck.apply_errors(_ASK, _ERROR)
    assert moved["recommendation"] == "C"
    kept = healthcheck.apply_errors(moved, _ERROR, payload={"verdict_source": "edr_direct"})
    assert kept["recommendation"] == "A"
    assert healthcheck.MOVED_LEAD not in _full(kept)
    assert healthcheck.AGENT_LEAD not in _full(kept)


def test_the_platform_partial_run_caveat_is_not_a_whole_scope_word() -> None:
    bounded = {
        "key": "A",
        "label": "Run the 7 untested steps on WS-0042, once",
        "effect": f"Runs the 7 approved steps on one workstation. Not tested: T1003 (see the context). {PARTIAL_RUN}",
    }
    assert not healthcheck.runs_whole_scope(bounded)
    ask = {**_ASK, "options": [bounded, *_ASK["options"][1:]]}
    out = healthcheck.apply_errors(ask, _ERROR)
    assert out["recommendation"] == "A"
    assert healthcheck.MOVED_LEAD not in _full(out)


def test_negated_scope_words_do_not_count() -> None:
    option = {"key": "A", "label": "Launch the playable steps", "effect": "Runs on 2 assets, never the whole fleet."}
    assert not healthcheck.runs_whole_scope(option)
    option = {"key": "A", "label": "Launch the playable steps", "effect": "Not every endpoint: 2 assets only."}
    assert not healthcheck.runs_whole_scope(option)


def test_an_option_naming_its_injects_or_assets_is_bounded() -> None:
    base = {"key": "A", "label": "Launch on the whole scope", "effect": "Runs on the scenario's targets."}
    assert healthcheck.runs_whole_scope(base)
    assert not healthcheck.runs_whole_scope({**base, "approved_inject_ids": ["i1", "i2"]})
    assert not healthcheck.runs_whole_scope({**base, "asset_ids": ["a1"]})
    assert healthcheck.runs_whole_scope({**base, "inject_ids": []})


def test_a_launch_on_every_endpoint_is_still_moved() -> None:
    every = {"key": "A", "label": "Launch on every endpoint", "effect": f"Runs on 85 assets. {PARTIAL_RUN}"}
    assert healthcheck.runs_whole_scope(every)
    ask = {**_ASK, "options": [every, *_ASK["options"][1:]]}
    assert healthcheck.apply_errors(ask, _ERROR)["recommendation"] == "C"
