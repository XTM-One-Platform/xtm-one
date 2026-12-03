"""Typed decision questions: choice, score and predicate, several per call (#3397).

Pins the request each wire format receives (System One ``/systemone``, OpenAI
``/decisions``) for every question type and for a JSON state, the answers read
back from each, the normalised confidence, the request reader shared by the
``decide`` tool and ``POST /api/v1/decision-model/decide``, and both surfaces.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.llm.decisions import (
    DECISIONS_OPENAI,
    DECISIONS_SYSTEM_ONE,
    DecisionQuestion,
    DecisionResponseError,
    DecisionsNotSupportedError,
    build_decision_request,
    normalized_confidence,
    parse_decision_response,
)
from app.services.decision_calls import (
    DecisionRequestError,
    answers_json,
    parse_questions,
    run_decision,
)

_DEPARTMENT = DecisionQuestion(
    name="department",
    type="choice",
    instructions="Which team handles this ticket?",
    options=(("billing", "Payments and refunds"), ("technical", ""), ("sales", "New deals")),
)
_URGENCY = DecisionQuestion(
    name="urgency",
    type="score",
    instructions="How urgent is it?",
    options=(("low", ""), ("medium", "Within the day"), ("high", "Now")),
)
_REFUND = DecisionQuestion(name="refund", type="predicate", instructions="The customer asks for a refund.")
_ALL = [_DEPARTMENT, _URGENCY, _REFUND]


# ── Requests ─────────────────────────────────────────────────────────────────


def test_system_one_asks_every_type_in_one_request():
    path, body = build_decision_request(DECISIONS_SYSTEM_ONE, model="jev", state="My card was charged twice", questions=_ALL)

    assert path == "/systemone"
    assert body["state"] == "My card was charged twice"
    assert body["questions"] == {
        "department": {
            "type": "choice",
            "instructions": "Which team handles this ticket?",
            "criteria": {"billing": "Payments and refunds", "technical": None, "sales": "New deals"},
        },
        # System One's levels are labels alone.
        "urgency": {"type": "score", "instructions": "How urgent is it?", "criteria": ["low", "medium", "high"]},
        "refund": {"type": "noul", "instructions": "The customer asks for a refund."},
    }


def test_openai_asks_every_type_in_one_request():
    path, body = build_decision_request(DECISIONS_OPENAI, model="gpt-6-luna", state="text", questions=_ALL)

    assert path == "/decisions"
    assert body["input"] == "text"
    assert body["questions"] == [
        {
            "type": "choice",
            "name": "department",
            "instructions": "Which team handles this ticket?",
            "choices": [
                {"value": "billing", "description": "Payments and refunds"},
                {"value": "technical", "description": "technical"},
                {"value": "sales", "description": "New deals"},
            ],
        },
        {
            "type": "score",
            "name": "urgency",
            "instructions": "How urgent is it?",
            "levels": [{"label": "low"}, {"label": "medium", "description": "Within the day"}, {"label": "high", "description": "Now"}],
        },
        {"type": "predicate", "name": "refund", "instructions": "The customer asks for a refund."},
    ]


def test_a_json_state_is_input_json_for_openai_and_compact_text_for_system_one():
    state = {"ticket": {"id": 7, "subject": "Remboursement"}}

    _, openai = build_decision_request(DECISIONS_OPENAI, model="m", state=state, questions=[_REFUND])
    _, system_one = build_decision_request(DECISIONS_SYSTEM_ONE, model="m", state=state, questions=[_REFUND])

    assert openai["input"] == [{"role": "user", "content": [{"type": "input_json", "data": state}]}]
    assert system_one["state"] == '{"ticket":{"id":7,"subject":"Remboursement"}}'


@pytest.mark.parametrize(
    ("questions", "message"),
    [
        ([], "at least one question"),
        ([_REFUND, _REFUND], "a name of its own"),
        ([DecisionQuestion(name="x", type="rank", instructions="i")], "unknown type"),
        ([DecisionQuestion(name="x", type="score", instructions="i", options=(("a", ""),))], "2 to 10 levels"),
        ([DecisionQuestion(name="x", type="predicate", instructions="i", options=(("a", ""),))], "takes no options"),
        ([DecisionQuestion(name="x", type="choice", instructions="i", options=(("a", ""), ("a", "")))], "a value of its own"),
    ],
)
def test_a_request_both_formats_would_refuse_is_never_sent(questions, message):
    with pytest.raises(ValueError, match=message):
        build_decision_request(DECISIONS_OPENAI, model="m", state="s", questions=questions)


def test_an_unknown_format_is_refused():
    with pytest.raises(DecisionsNotSupportedError):
        build_decision_request("graphql", model="m", state="s", questions=[_REFUND])


# ── Answers ──────────────────────────────────────────────────────────────────

_SYSTEM_ONE_ANSWERS = {
    "model": "jev",
    "answers": {
        "department": {
            "type": "choice",
            "choice": "billing",
            "confidence": 0.9,
            "probabilities": {"billing": 0.93, "technical": 0.05, "sales": 0.02},
        },
        "urgency": {
            "type": "score",
            "score": 1.4,
            "legend": {"0": "low", "1": "medium", "2": "high"},
            "confidence": 0.56,
            "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5},
        },
        "refund": {"type": "noul", "noul": 0.82},
    },
    "usage": {"input_tokens": 148, "output_tokens": 0},
}

_OPENAI_ANSWERS = {
    "model": "gpt-6-luna",
    "answers": [
        {
            "type": "choice",
            "name": "department",
            "choice": "billing",
            "confidence": 0.9,
            "probabilities": [{"value": "billing", "probability": 0.93}, {"value": "sales", "probability": 0.07}],
        },
        {
            "type": "score",
            "name": "urgency",
            "score": 0.6,
            "confidence": 0.3,
            "probabilities": [
                {"value": 0, "label": "low", "probability": 0.5},
                {"value": 1, "label": "medium", "probability": 0.4},
                {"value": 2, "label": "high", "probability": 0.1},
            ],
        },
        {"type": "predicate", "name": "refund", "probability": 0.82},
    ],
    "usage": {"input_tokens": 42, "output_tokens": 0},
}


def test_a_system_one_answer_is_read_per_type():
    result = parse_decision_response(DECISIONS_SYSTEM_ONE, _SYSTEM_ONE_ANSWERS, _ALL)

    department, urgency, refund = (result.answers[n] for n in ("department", "urgency", "refund"))
    assert (department.choice, department.confidence) == ("billing", 0.9)
    assert department.probabilities == {"billing": 0.93, "technical": 0.05, "sales": 0.02}
    assert (urgency.score, urgency.level, urgency.confidence) == (1.4, "medium", 0.56)
    assert urgency.probabilities == {"low": 0.1, "medium": 0.4, "high": 0.5}
    assert refund.probability == 0.82
    assert (result.model, result.usage["input_tokens"]) == ("jev", 148)


def test_an_openai_answer_is_read_per_type():
    result = parse_decision_response(DECISIONS_OPENAI, _OPENAI_ANSWERS, _ALL)

    urgency = result.answers["urgency"]
    assert (urgency.score, urgency.level) == (0.6, "medium")
    assert urgency.probabilities == {"low": 0.5, "medium": 0.4, "high": 0.1}
    assert result.answers["refund"].probability == 0.82
    assert result.answers["department"].probabilities == {"billing": 0.93, "sales": 0.07}


def test_nameless_openai_answers_are_read_in_question_order():
    payload = {"answers": [{"type": "predicate", "probability": 0.3}]}

    assert parse_decision_response(DECISIONS_OPENAI, payload, [_REFUND]).answers["refund"].probability == 0.3


def test_a_refused_question_is_refused_and_the_others_answered():
    payload = {
        "answers": [
            {"type": "refusal", "name": "department"},
            {"type": "predicate", "name": "refund", "probability": 0.1},
        ]
    }

    result = parse_decision_response(DECISIONS_OPENAI, payload, [_DEPARTMENT, _REFUND])

    assert result.answers["department"].refused
    assert result.answers["refund"].probability == 0.1


@pytest.mark.parametrize(
    ("questions", "payload", "message"),
    [
        ([_REFUND], {"answers": {}}, "no answer to `refund`"),
        ([_REFUND], {"answers": {"refund": {"type": "noul", "noul": 1.4}}}, "without a probability"),
        ([_URGENCY], {"answers": {"urgency": {"type": "score", "score": 2.5}}}, "outside its levels"),
        ([_URGENCY], {"answers": {"urgency": {"type": "score", "score": True}}}, "outside its levels"),
        ([_DEPARTMENT], {"answers": {"department": {"type": "choice", "choice": "legal"}}}, "not offered"),
        ([_REFUND], ["not", "an", "object"], "not a JSON object"),
    ],
)
def test_anything_but_a_decision_among_the_options_is_refused(questions, payload, message):
    with pytest.raises(DecisionResponseError, match=message):
        parse_decision_response(DECISIONS_SYSTEM_ONE, payload, questions)


def test_a_missing_confidence_is_the_normalised_margin():
    payload = {"answers": {"department": {"type": "choice", "choice": "billing", "probabilities": {"billing": 0.998, "technical": 0.001, "sales": 0.001}}}}

    answer = parse_decision_response(DECISIONS_SYSTEM_ONE, payload, [_DEPARTMENT]).answers["department"]

    # The Hugging Face post's worked example: p_max 0.998 over K = 3 is 0.997.
    assert answer.confidence == pytest.approx(0.997)


@pytest.mark.parametrize(
    ("probabilities", "count", "expected"),
    [({"a": 0.5, "b": 0.5}, 2, 0.0), ({"a": 1.0}, 2, 1.0), ({"a": 0.7, "b": 0.3}, 2, 0.4), ({}, 3, 0.0), ({"a": 0.2}, 4, 0.0)],
)
def test_normalised_confidence(probabilities, count, expected):
    assert normalized_confidence(probabilities, count) == pytest.approx(expected)


# ── The request reader shared by the tool and the API ───────────────────────


def test_untrusted_questions_are_read_into_typed_questions():
    questions = parse_questions(
        [
            {"name": " department ", "type": "choice", "instructions": "Team?", "choices": ["billing", {"value": "sales", "description": "Deals"}]},
            {"name": "urgency", "type": "score", "instructions": "Urgency?", "levels": [{"label": "low"}, "high"]},
            {"name": "refund", "type": "predicate", "instructions": "A refund is asked."},
        ]
    )

    assert questions[0] == DecisionQuestion("department", "choice", "Team?", (("billing", ""), ("sales", "Deals")))
    assert questions[1].options == (("low", ""), ("high", ""))
    assert questions[2].options == ()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "non-empty list"),
        ("q", "non-empty list"),
        ([1], "is an object"),
        ([{"type": "predicate", "instructions": "i"}], "name is text"),
        ([{"name": "a", "type": "predicate", "instructions": "i"}] * 2, "asked twice"),
        ([{"name": "a", "type": "rank", "instructions": "i"}], "type is one of"),
        ([{"name": "a", "type": "predicate"}], "needs instructions"),
        ([{"name": "a", "type": "choice", "instructions": "i"}], "lists its choices"),
        ([{"name": "a", "type": "choice", "instructions": "i", "choices": ["x"]}], "2 to 255 choices"),
        ([{"name": "a", "type": "score", "instructions": "i", "levels": [str(i) for i in range(11)]}], "2 to 10 levels"),
        ([{"name": "a", "type": "choice", "instructions": "i", "choices": ["x", "x"]}], "a value of its own"),
        ([{"name": "a", "type": "choice", "instructions": "i", "choices": ["x", 3]}], "a string or"),
    ],
)
def test_unusable_questions_are_refused_with_their_reason(raw, message):
    with pytest.raises(DecisionRequestError, match=message):
        parse_questions(raw)


def test_answers_are_written_with_the_fields_of_their_type():
    result = parse_decision_response(DECISIONS_SYSTEM_ONE, _SYSTEM_ONE_ANSWERS, _ALL)

    assert answers_json(result) == {
        "model": "jev",
        "answers": {
            "department": {
                "type": "choice",
                "choice": "billing",
                "confidence": 0.9,
                "probabilities": {"billing": 0.93, "technical": 0.05, "sales": 0.02},
            },
            "urgency": {
                "type": "score",
                "score": 1.4,
                "level": "medium",
                "confidence": 0.56,
                "probabilities": {"low": 0.1, "medium": 0.4, "high": 0.5},
            },
            "refund": {"type": "predicate", "probability": 0.82},
        },
    }


def _patch_platform_model(monkeypatch, model="jev", provider_id=None):
    async def _decision_model(_db):
        return model, provider_id

    monkeypatch.setattr("app.services.flow_llm.decision_model", _decision_model)


def _patch_decide(monkeypatch, result=None, error=None):
    calls: list[dict] = []

    async def _decide_questions(_db, **kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return result or parse_decision_response(DECISIONS_SYSTEM_ONE, _SYSTEM_ONE_ANSWERS, _ALL)

    monkeypatch.setattr("app.services.flow_classifier.decide_questions", _decide_questions)
    return calls


@pytest.mark.asyncio
async def test_a_decision_runs_on_the_platform_model_unless_one_is_named(monkeypatch):
    pid = uuid.uuid4()
    _patch_platform_model(monkeypatch, "jev", pid)
    calls = _patch_decide(monkeypatch)

    await run_decision(None, state="s", questions=_ALL, user_id="u1")
    await run_decision(None, state={"a": 1}, questions=_ALL, user_id="u1", model="tev1:4b")

    assert (calls[0]["model"], calls[0]["provider_id"], calls[0]["user_id"]) == ("jev", pid, "u1")
    assert (calls[1]["model"], calls[1]["provider_id"], calls[1]["state"]) == ("tev1:4b", None, {"a": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "platform_model", "message"),
    [
        ("  ", "jev", "nothing to decide on"),
        ({}, "jev", "nothing to decide on"),
        (3, "jev", "text, or a JSON object"),
        ("x" * 60_001, "jev", "over 60000 characters"),
        ("s", None, "No decision model is set"),
    ],
)
async def test_a_decision_that_cannot_be_asked_says_why_and_asks_nothing(monkeypatch, state, platform_model, message):
    _patch_platform_model(monkeypatch, platform_model)
    calls = _patch_decide(monkeypatch)

    with pytest.raises(DecisionRequestError, match=message):
        await run_decision(None, state=state, questions=_ALL, user_id=None)
    assert calls == []


@pytest.mark.asyncio
async def test_a_provider_without_decisions_refuses_typed_questions():
    from app.llm.base import BaseLLMProvider

    provider = SimpleNamespace(decisions_api=None, client=object(), provider_name="anthropic")
    with pytest.raises(DecisionsNotSupportedError):
        await BaseLLMProvider.decide(provider, model="m", state="s", questions=[_REFUND])  # type: ignore[arg-type]


# ── The decide tool ──────────────────────────────────────────────────────────


@pytest.fixture
def _no_db(monkeypatch):
    class _Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())


@pytest.mark.asyncio
async def test_the_decide_tool_answers_the_questions_as_json(monkeypatch, _no_db):
    from app.services.builtin_tools import build_decide_tool

    _patch_platform_model(monkeypatch)
    calls = _patch_decide(monkeypatch)
    (definition,), executor = build_decide_tool("u1")

    answer = await executor.handler("decide")(
        state='{"ticket": 7}',
        questions=[{"name": "refund", "type": "predicate", "instructions": "A refund is asked."}],
    )

    assert definition.name == "decide"
    assert json.loads(answer)["answers"]["refund"] == {"type": "predicate", "probability": 0.82}
    # A state sent as JSON text is decided on as the object it holds.
    assert calls[0]["state"] == {"ticket": 7}
    assert calls[0]["user_id"] == "u1"
    assert calls[0]["trace_name"] == "decide_tool"


@pytest.mark.asyncio
async def test_the_decide_tool_answers_an_error_it_can_read(monkeypatch, _no_db):
    from app.services.builtin_tools import build_decide_tool
    from app.services.flow_classifier import ClassifierError

    _patch_platform_model(monkeypatch)
    _patch_decide(monkeypatch, error=ClassifierError("The decision model could not be reached."))
    _, executor = build_decide_tool(None)

    bad = await executor.handler("decide")(state="s", questions=[{"name": "a", "type": "rank", "instructions": "i"}])
    down = await executor.handler("decide")(state="s", questions=[{"name": "a", "type": "predicate", "instructions": "i"}])

    assert bad.startswith("Error: Question `a`: type is one of")
    assert down == "Error: The decision model could not be reached."


# ── POST /api/v1/decision-model/decide ───────────────────────────────────────


@pytest.mark.asyncio
async def test_the_api_answers_the_questions(monkeypatch):
    from app.api.v1.decision_model import DecideRequest, decide

    _patch_platform_model(monkeypatch)
    calls = _patch_decide(monkeypatch)
    user = SimpleNamespace(id=uuid.uuid4())

    answer = await decide(
        DecideRequest(state={"t": 1}, questions=[{"name": "refund", "type": "predicate", "instructions": "i"}]),
        user=user,  # type: ignore[arg-type]
        db=None,  # type: ignore[arg-type]
        _agentic_gate=None,
    )

    assert answer["answers"]["refund"]["probability"] == 0.82
    assert calls[0]["user_id"] == str(user.id)
    assert calls[0]["trace_name"] == "decide_api"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "error", "status"),
    [
        ({"state": "s", "questions": [{"name": "a", "type": "rank", "instructions": "i"}]}, None, 422),
        ({"state": "s", "questions": [{"name": "a", "type": "predicate", "instructions": "i"}], "provider_id": "nope"}, None, 422),
        ({"state": "s", "questions": [{"name": "a", "type": "predicate", "instructions": "i"}]}, "down", 502),
    ],
)
async def test_the_api_refuses_what_it_cannot_ask_and_reports_a_failed_call(monkeypatch, body, error, status):
    from fastapi import HTTPException

    from app.api.v1.decision_model import DecideRequest, decide
    from app.services.flow_classifier import ClassifierError

    _patch_platform_model(monkeypatch)
    _patch_decide(monkeypatch, error=ClassifierError("The decision model could not be reached.") if error else None)

    with pytest.raises(HTTPException) as exc_info:
        await decide(DecideRequest(**body), user=SimpleNamespace(id=uuid.uuid4()), db=None, _agentic_gate=None)  # type: ignore[arg-type]
    assert exc_info.value.status_code == status

