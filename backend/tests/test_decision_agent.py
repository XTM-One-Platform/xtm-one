"""Decision agents: an agent whose turn is one choice question to a decision model.

``Agent.llm_model_source = "decision"`` makes every turn of the agent hand its
input to a decision model (CLM) with ``config.decision.choices`` as the labels
and answer the decision alone, as JSON. These tests pin the configuration
rules, the turn itself (floor, truncation, failures), the agent chat hub that
every chat, consult, intent, A2A and channel path goes through, the
assignment refusal, and the REST and builder validation.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.llm.agent_model import (AgentModelSelection, agent_model_selection,
                                 normalize_llm_model_source)
from app.llm.decisions import ChoiceDecision
from app.services.decision_agent import (MAX_DECISION_CHOICES, UNCERTAIN,
                                         DecisionConfigError,
                                         decision_output_schema,
                                         parse_decision_config,
                                         run_decision_turn)
from app.services.flow_classifier import MAX_STATE_CHARS, ClassifierError

_PID = uuid.UUID("00000000-0000-0000-0000-0000000de515")

_CHOICES = [
    {"label": "still_malicious", "description": "Recent malicious activity is reported."},
    {"label": "not_confirmed", "description": "Nothing recent is reported."},
]


def _config(**decision) -> dict:
    return {"decision": {"choices": _CHOICES, **decision}}


def _agent(**overrides) -> SimpleNamespace:
    defaults = dict(
        id=uuid.UUID("00000000-0000-0000-0000-00000000dec1"),
        name="Triage",
        slug="triage",
        is_builtin=False,
        skip_llm=False,
        prepare_tool_ref=None,
        finalize_tool_ref=None,
        llm_provider=None,
        llm_provider_id=None,
        llm_model=None,
        llm_model_source="decision",
        persona="Is this indicator still malicious?",
        config=_config(),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _patch_platform_model(monkeypatch, model="typesafe/jev-1.13", provider_id=_PID):
    async def _decision_model(_db):
        return model, provider_id

    monkeypatch.setattr("app.services.flow_llm.decision_model", _decision_model)


def _patch_classify(monkeypatch, *, choice="still_malicious", confidence=0.93, error=None):
    calls: list[dict] = []

    async def _classify(_db, **kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return ChoiceDecision(
            choice=choice,
            confidence=confidence,
            probabilities={"still_malicious": confidence, "not_confirmed": 1 - confidence},
        )

    monkeypatch.setattr("app.services.flow_classifier.classify", _classify)
    return calls


# ---------------------------------------------------------------------------
# The configuration
# ---------------------------------------------------------------------------


def test_a_valid_configuration_reads_its_labels_in_order():
    cfg = parse_decision_config(_config(confidence_floor=0.8))

    assert list(cfg.choices) == ["still_malicious", "not_confirmed"]
    assert cfg.choices["not_confirmed"] == "Nothing recent is reported."
    assert cfg.confidence_floor == 0.8
    assert (cfg.model, cfg.provider_id) == (None, None)


def test_a_configuration_can_pin_its_own_model_and_provider():
    cfg = parse_decision_config(_config(model=" tev1:4b ", provider_id=str(_PID)))

    assert (cfg.model, cfg.provider_id) == ("tev1:4b", _PID)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        (None, "needs config.decision.choices"),
        ({}, "needs config.decision.choices"),
        ({"decision": {"choices": "a,b"}}, "must be a list"),
        ({"decision": {"choices": ["a", "b"]}}, "is a {"),
        ({"decision": {"choices": [_CHOICES[0]]}}, "between 2 and"),
        ({"decision": {"choices": [_CHOICES[0], _CHOICES[0]]}}, "declared twice"),
        ({"decision": {"choices": [{"label": "has space"}, _CHOICES[1]]}}, "is not valid"),
        ({"decision": {"choices": [{"label": "_x"}, _CHOICES[1]]}}, "is not valid"),
        ({"decision": {"choices": [{"label": "Uncertain"}, _CHOICES[1]]}}, "under the confidence floor"),
        ({"decision": {"choices": [{"label": "a", "description": 3}, _CHOICES[1]]}}, "must be text"),
        (_config(confidence_floor=1.5), "between 0 and 1"),
        (_config(confidence_floor=True), "between 0 and 1"),
        (_config(model=""), "decision.model must be a model id"),
        (_config(provider_id=str(_PID)), "set both"),
        (_config(model="m", provider_id="nope"), "not a provider config id"),
    ],
)
def test_an_unusable_configuration_is_refused_with_its_reason(config, message):
    with pytest.raises(DecisionConfigError) as exc_info:
        parse_decision_config(config)

    assert message in str(exc_info.value)


def test_a_configuration_takes_at_most_the_served_number_of_labels():
    labels = [{"label": f"l{i}"} for i in range(MAX_DECISION_CHOICES + 1)]

    with pytest.raises(DecisionConfigError):
        parse_decision_config({"decision": {"choices": labels}})
    parse_decision_config({"decision": {"choices": labels[:MAX_DECISION_CHOICES]}})


def test_the_output_schema_names_every_label_and_uncertain():
    schema = decision_output_schema(["a", "b"])

    assert schema["properties"]["decision"]["enum"] == ["a", "b", UNCERTAIN]
    assert schema["required"] == ["decision", "confidence"]


# ---------------------------------------------------------------------------
# The model source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_decision_agent_selects_no_chat_model():
    """Its turns never reach a chat model; a path that still resolves one gets
    the tiers, never a decision model id it could not chat with."""
    selection = await agent_model_selection(None, _agent(llm_model="gpt-5"))

    assert selection == AgentModelSelection(None, None, None)


def test_an_imported_decision_source_is_kept():
    assert normalize_llm_model_source("decision") == "decision"
    assert normalize_llm_model_source("DECISION") is None


# ---------------------------------------------------------------------------
# The turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_asks_the_platform_decision_model_with_the_persona_and_labels(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)

    turn = await run_decision_turn(None, _agent(), state="  indicator bundle  ", user_id="u1")

    assert not turn.error and turn.model_called
    assert json.loads(turn.content) == {
        "decision": "still_malicious",
        "confidence": 0.93,
        "probabilities": {"still_malicious": 0.93, "not_confirmed": 0.07},
    }
    (call,) = calls
    assert call["model"] == "typesafe/jev-1.13"
    assert call["provider_id"] == _PID
    assert call["state"] == "indicator bundle"
    assert call["instructions"] == "Is this indicator still malicious?"
    assert list(call["choices"]) == ["still_malicious", "not_confirmed"]
    assert call["user_id"] == "u1"
    assert call["trace_name"] == "decision_agent"


@pytest.mark.asyncio
async def test_the_agent_model_wins_over_the_platform_one(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)
    agent = _agent(config=_config(model="tev1:4b"))

    await run_decision_turn(None, agent, state="x", user_id=None)

    assert (calls[0]["model"], calls[0]["provider_id"]) == ("tev1:4b", None)


@pytest.mark.asyncio
async def test_a_decision_under_the_floor_answers_uncertain(monkeypatch):
    _patch_platform_model(monkeypatch)
    _patch_classify(monkeypatch, choice="not_confirmed", confidence=0.55)
    agent = _agent(config=_config(confidence_floor=0.8))

    turn = await run_decision_turn(None, agent, state="x", user_id=None)

    answer = json.loads(turn.content)
    assert answer["decision"] == UNCERTAIN
    assert answer["model_choice"] == "not_confirmed"
    assert answer["confidence"] == 0.55


@pytest.mark.asyncio
async def test_a_long_input_is_cut_and_says_so(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)

    turn = await run_decision_turn(None, _agent(), state="y" * (MAX_STATE_CHARS + 10), user_id=None)

    assert len(calls[0]["state"]) == MAX_STATE_CHARS
    assert json.loads(turn.content)["input_truncated"] is True


@pytest.mark.asyncio
async def test_an_empty_persona_asks_a_default_question(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)

    await run_decision_turn(None, _agent(persona="  "), state="x", user_id=None)

    assert calls[0]["instructions"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_kw", "state", "platform_model", "message"),
    [
        ({"config": {}}, "x", "m", "needs config.decision.choices"),
        ({}, "x", None, "No decision model is set"),
        ({}, "   ", "m", "nothing to decide on"),
    ],
)
async def test_a_turn_refused_before_the_model_says_why_and_asks_nothing(
    monkeypatch, agent_kw, state, platform_model, message
):
    _patch_platform_model(monkeypatch, model=platform_model)
    calls = _patch_classify(monkeypatch)

    turn = await run_decision_turn(None, _agent(**agent_kw), state=state, user_id=None)

    assert turn.error and not turn.model_called
    assert message in json.loads(turn.content)["error"]
    assert calls == []


@pytest.mark.asyncio
async def test_a_model_that_brings_no_decision_back_is_an_error(monkeypatch):
    _patch_platform_model(monkeypatch)
    _patch_classify(monkeypatch, error=ClassifierError("The decision model could not be reached."))

    turn = await run_decision_turn(None, _agent(), state="x", user_id=None)

    assert turn.error and turn.model_called
    assert json.loads(turn.content) == {"error": "The decision model could not be reached."}


# ---------------------------------------------------------------------------
# The agent chat hub
# ---------------------------------------------------------------------------


async def _chat(agent, *, error_out=None, on_token=None, handover_context=None):
    import app.services.agent_chat as agent_chat_mod

    get_llm = AsyncMock(side_effect=AssertionError("a decision agent must not resolve a chat model"))
    with (
        patch("app.services.quota.check_agentic_quota", new=AsyncMock()),
        patch("app.services.quota.increment_agentic_usage", new=AsyncMock()),
        patch("app.services.quota.refund_agentic_usage", new=AsyncMock()) as refund,
        patch("app.llm.router.get_llm_for_user", new=get_llm),
    ):
        result = await agent_chat_mod.run_agent_chat(
            db=object(),  # type: ignore[arg-type]
            user_id="anon-participant",
            agent=agent,  # type: ignore[arg-type]
            history=[],
            user_message="the bundle",
            error_out=error_out,
            on_token=on_token,
            handover_context=handover_context,
        )
    get_llm.assert_not_awaited()
    return result, refund


@pytest.mark.asyncio
async def test_agent_chat_answers_a_decision_agent_with_its_decision(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)
    tokens: list[str] = []

    async def _on_token(text):
        tokens.append(text)

    (text, transfer), _refund = await _chat(_agent(), on_token=_on_token)

    assert transfer is None
    assert json.loads(text)["decision"] == "still_malicious"
    assert tokens == [text]
    assert calls[0]["state"] == "the bundle"


@pytest.mark.asyncio
async def test_a_consulted_decision_agent_decides_on_what_the_caller_sent(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)

    await _chat(_agent(), handover_context={"source_agent_response": "the dossier"})

    assert calls[0]["state"] == "the dossier"


@pytest.mark.asyncio
async def test_agent_chat_reports_a_failed_decision_in_the_envelope(monkeypatch):
    from app.services.decision_agent import DECISION_FAILED_CODE

    _patch_platform_model(monkeypatch, model=None)
    _patch_classify(monkeypatch)
    error_out: dict = {}

    (text, _), _refund = await _chat(_agent(), error_out=error_out)

    assert "No decision model is set" in json.loads(text)["error"]
    assert error_out["error_code"] == DECISION_FAILED_CODE
    assert error_out["error"] == text


# ---------------------------------------------------------------------------
# Validation on the REST routes and in the builder
# ---------------------------------------------------------------------------


def test_a_body_takes_the_decision_source():
    from app.api.v1.schemas.agent import CreateAgentRequest, UpdateAgentRequest

    assert CreateAgentRequest(name="Triage", llm_model_source="decision").llm_model_source == "decision"
    assert UpdateAgentRequest(llm_model_source="decision").llm_model_source == "decision"


def test_a_body_refuses_the_decision_source_with_a_model_of_its_own():
    from app.api.v1.schemas.agent import UpdateAgentRequest
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as exc_info:
        UpdateAgentRequest(llm_model_source="decision", llm_model="gpt-5")

    assert "llm_model_source 'decision'" in str(exc_info.value)


def test_the_rest_check_refuses_a_decision_agent_without_labels():
    from app.api.v1.agents import _check_decision_config
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        _check_decision_config("decision", {})
    assert exc_info.value.status_code == 422

    _check_decision_config("decision", _config())
    _check_decision_config(None, {})
    _check_decision_config("routing", {})


@pytest.mark.asyncio
async def test_the_builder_makes_a_decision_agent(monkeypatch):
    from app.models.agent import Agent
    from tests.test_agent_routing_model_source import _builder_update

    agent = Agent(id=uuid.uuid4(), name="Triage", llm_model="gpt-5")

    result, commits = await _builder_update(
        monkeypatch, agent, llm_model_source="decision", config=json.dumps(_config())
    )

    assert not result.is_error, result.content
    assert agent.llm_model_source == "decision"
    assert agent.llm_model is None
    assert commits == 1


@pytest.mark.asyncio
async def test_the_builder_refuses_a_decision_agent_without_labels(monkeypatch):
    from app.models.agent import Agent
    from tests.test_agent_routing_model_source import _builder_update

    agent = Agent(id=uuid.uuid4(), name="Triage", llm_model="gpt-5", config={})

    result, commits = await _builder_update(monkeypatch, agent, llm_model_source="decision")

    assert "needs config.decision.choices" in result.content
    assert commits == 0


# ---------------------------------------------------------------------------
# The bundle_label answer: a playbook "Transform with AI agent" step
# ---------------------------------------------------------------------------

_INDICATOR = {
    "type": "indicator",
    "spec_version": "2.1",
    "id": "indicator--0b8a1c3e-1111-4c1e-9a1e-0b8a1c3e1111",
    "pattern": "[url:value = 'https://example.test/']",
    "labels": ["crowdstrike"],
}
_NOTE = {
    "type": "note",
    "spec_version": "2.1",
    "id": "note--0b8a1c3e-2222-4c1e-9a1e-0b8a1c3e2222",
    "content": "VirusTotal: 12/90 engines flag it.",
    "object_refs": [_INDICATOR["id"]],
}


def _playbook_message(objects, instructions="Decide on the indicator.") -> str:
    """What OpenCTI's AI agent step sends (``buildAgentMessageContent``)."""
    bundle = {"type": "bundle", "id": "bundle--0b8a1c3e-3333-4c1e-9a1e-0b8a1c3e3333", "objects": objects}
    head = f"{instructions}\n\n" if instructions else ""
    return f"{head}--- STIX BUNDLE ---\n{json.dumps(bundle, indent=2)}"


def _bundle_agent(**decision) -> SimpleNamespace:
    return _agent(config=_config(output="bundle_label", **decision))


@pytest.mark.asyncio
async def test_a_bundle_label_agent_answers_the_bundle_with_its_decision_on_the_base_element(monkeypatch):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)
    message = _playbook_message([dict(_INDICATOR), dict(_NOTE)])

    turn = await run_decision_turn(None, _bundle_agent(label_prefix="decay-"), state=message, user_id=None)

    assert not turn.error
    bundle = json.loads(turn.content)
    assert bundle["type"] == "bundle"
    indicator, note = bundle["objects"]
    assert indicator["labels"] == ["crowdstrike", "decay-still_malicious"]
    assert "labels" not in note
    assert {k: v for k, v in indicator.items() if k != "labels"} == {
        k: v for k, v in _INDICATOR.items() if k != "labels"
    }
    # The model reads the instructions and the compact bundle, not its indentation.
    state = calls[0]["state"]
    assert state.startswith("Decide on the indicator.")
    assert '"objects":[{' in state and "\n  " not in state


@pytest.mark.asyncio
async def test_a_bundle_label_agent_labels_the_objects_of_its_types(monkeypatch):
    _patch_platform_model(monkeypatch)
    _patch_classify(monkeypatch, choice="not_confirmed")
    message = _playbook_message([dict(_NOTE), dict(_INDICATOR)], instructions="")

    turn = await run_decision_turn(None, _bundle_agent(label_types=["indicator"]), state=message, user_id=None)

    note, indicator = json.loads(turn.content)["objects"]
    assert indicator["labels"] == ["crowdstrike", "not_confirmed"]
    assert "labels" not in note


@pytest.mark.asyncio
async def test_a_bundle_label_under_the_floor_is_the_uncertain_label(monkeypatch):
    _patch_platform_model(monkeypatch)
    _patch_classify(monkeypatch, confidence=0.4)
    agent = _bundle_agent(label_prefix="decay-", confidence_floor=0.8)

    turn = await run_decision_turn(None, agent, state=_playbook_message([dict(_INDICATOR)]), user_id=None)

    assert json.loads(turn.content)["objects"][0]["labels"][-1] == "decay-uncertain"


@pytest.mark.asyncio
async def test_a_label_already_on_the_object_is_not_added_twice(monkeypatch):
    _patch_platform_model(monkeypatch)
    _patch_classify(monkeypatch)
    indicator = dict(_INDICATOR, labels=["still_malicious"])

    turn = await run_decision_turn(None, _bundle_agent(), state=_playbook_message([indicator]), user_id=None)

    assert json.loads(turn.content)["objects"][0]["labels"] == ["still_malicious"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "decision", "message"),
    [
        ("no bundle here", {}, "carries none"),
        (_playbook_message([]), {}, "it is empty"),
        (_playbook_message([dict(_NOTE)]), {"label_types": ["indicator"]}, "none of type indicator"),
    ],
)
async def test_a_bundle_label_agent_refuses_an_input_it_cannot_label(monkeypatch, state, decision, message):
    _patch_platform_model(monkeypatch)
    calls = _patch_classify(monkeypatch)

    turn = await run_decision_turn(None, _bundle_agent(**decision), state=state, user_id=None)

    assert turn.error and not turn.model_called
    assert message in json.loads(turn.content)["error"]
    assert calls == []


def test_the_bundle_label_settings_are_read_and_checked():
    cfg = parse_decision_config(
        _config(output="bundle_label", label_prefix="decay:", label_types=["indicator", "indicator"])
    )
    assert (cfg.output, cfg.label_prefix, cfg.label_types) == ("bundle_label", "decay:", ("indicator",))
    assert parse_decision_config(_config()).output == "json"

    with pytest.raises(DecisionConfigError) as exc_info:
        parse_decision_config(_config(output="label"))
    assert "decision.output must be one of" in str(exc_info.value)

    for bad, message in [
        ({"label_prefix": "has space"}, "decision.label_prefix"),
        ({"label_prefix": "x" * 33}, "decision.label_prefix"),
        ({"label_types": "indicator"}, "decision.label_types must be a list"),
        ({"label_types": ["Indicator"]}, "is not a STIX object type"),
        ({"label_types": [f"t{i}" for i in range(21)]}, "at most 20"),
    ]:
        with pytest.raises(DecisionConfigError) as exc_info:
            parse_decision_config(_config(output="bundle_label", **bad))
        assert message in str(exc_info.value)
        # In json mode the label settings are never read, so nothing to refuse:
        # a value left behind by a mode switch saves.
        cfg = parse_decision_config(_config(**bad))
        assert (cfg.output, cfg.label_prefix, cfg.label_types) == ("json", "", ())
