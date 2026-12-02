# SPDX-License-Identifier: Apache-2.0

"""Decision models (CLMs) — typed classification calls to an LLM provider.

A *classifier language model* (CLM) such as TypeSafe's Jev or Cloudflare's
Clef does not write text: it reads a piece of content, answers typed questions
about it, and returns a probability per allowed answer. That makes it a cheap,
fast and repeatable filter in front of an LLM — sort a SIEM's alerts, keep the
ones that need an analyst, and only those reach an agent.

CLMs are served by the LLM providers the platform already configures, on an
endpoint of their own next to chat completions. Two wire formats exist today,
and each provider class declares the one it speaks
(``BaseLLMProvider.decisions_api``):

* ``system_one`` — TypeSafe's System One API (``POST {base}/systemone``):
  Jev natively, Clef (advertised as Jev-API compatible), OpenRouter.
* ``openai_decisions`` — OpenAI's Decisions API (``POST {base}/decisions``).

Three typed questions, the same in both formats (``DecisionQuestion``), several
per call, each answered by name:

* ``choice`` — options with a description; the answer is the most probable
  option, its probability distribution and a confidence;
* ``score`` — ordered levels, lowest first; the answer is the expected level
  index (the probability-weighted mean, so it may fall between two levels), the
  nearest level, the distribution and a confidence;
* ``predicate`` — a statement about the state (System One calls it ``noul``);
  the answer is the probability that it is true.

The state is text, or a JSON object / array: OpenAI receives it as an
``input_json`` part, System One as compact JSON text. Where a provider sends no
confidence, it is the distribution's normalised margin,
``(p_max - 1/K) / (1 - 1/K)``: 0 for a uniform distribution, 1 for a certain
one, comparable across providers and option counts.

The answer is external input: it is validated against the labels the caller
declared, and anything else raises :class:`DecisionResponseError` rather than
being read as a decision.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.redis import redis_client
from app.core.utils import format_exception_message

if TYPE_CHECKING:
    from openai import AsyncOpenAI

logger = logging.getLogger(__name__)

DECISIONS_SYSTEM_ONE = "system_one"
DECISIONS_OPENAI = "openai_decisions"

DECISIONS_APIS: frozenset[str] = frozenset({DECISIONS_SYSTEM_ONE, DECISIONS_OPENAI})

# The one question every request carries; the answer is read back by this key.
_QUESTION_NAME = "label"

# Both APIs cap a choice question at 255 options.
MAX_CHOICES = 255
# OpenAI caps a score question at 10 levels; System One states no limit.
MAX_SCORE_LEVELS = 10
# OpenAI takes up to 400 questions a call, System One states no limit; a call
# of the platform's own asks far fewer.
MAX_QUESTIONS = 32

QUESTION_CHOICE = "choice"
QUESTION_SCORE = "score"
QUESTION_PREDICATE = "predicate"
QUESTION_TYPES: tuple[str, ...] = (QUESTION_CHOICE, QUESTION_SCORE, QUESTION_PREDICATE)
# System One's name for a predicate.
_SYSTEM_ONE_PREDICATE = "noul"

# A decision takes milliseconds; the provider client's own read timeout is
# sized for long chat generations and would hold a flow step for minutes.
DECISION_TIMEOUT_SECONDS = 30.0


class DecisionsNotSupportedError(Exception):
    """The provider does not serve decision models."""


class DecisionResponseError(Exception):
    """The provider answered, but not with a decision over the declared labels."""


@dataclass(frozen=True)
class ChoiceDecision:
    """The model's answer to one choice question."""

    choice: str
    # 0..1, derived by the provider from the distribution. When the provider
    # sends none, the distribution's normalised margin (``normalized_confidence``).
    confidence: float
    probabilities: dict[str, float] = field(default_factory=dict)
    model: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


def _unit_float(value: Any) -> float | None:
    """A finite float in [0, 1], or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    return number


@dataclass(frozen=True)
class DecisionQuestion:
    """One typed question, as both wire formats ask it.

    ``options`` are ``(value, description)`` pairs: a choice's options, a
    score's levels from lowest to highest; none for a predicate.
    """

    name: str
    type: str
    instructions: str
    options: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class DecisionAnswer:
    """The model's answer to one question; ``refused`` when it declined it."""

    name: str
    type: str
    choice: str | None = None
    # A score: the expected level index, and the level nearest to it.
    score: float | None = None
    level: str | None = None
    # A predicate: the probability that the statement is true.
    probability: float | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    refused: bool = False


@dataclass(frozen=True)
class DecisionResult:
    """Every question's answer, by name, with the model and usage of the call."""

    answers: dict[str, DecisionAnswer]
    model: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


DecisionState = str | dict[str, Any] | list[Any]


def normalized_confidence(probabilities: Mapping[str, float], option_count: int) -> float:
    """``(p_max - 1/K) / (1 - 1/K)`` over *option_count* options, in [0, 1]."""
    if option_count < 2 or not probabilities:
        return 0.0
    floor = 1.0 / option_count
    margin = (max(probabilities.values()) - floor) / (1.0 - floor)
    return min(max(margin, 0.0), 1.0)


def _check_questions(questions: list[DecisionQuestion]) -> None:
    """The limits both formats enforce, refused before anything is sent."""
    if not questions:
        raise ValueError("A decision asks at least one question.")
    if len(questions) > MAX_QUESTIONS:
        raise ValueError(f"A decision asks at most {MAX_QUESTIONS} questions.")
    names = [q.name for q in questions]
    if any(not name for name in names) or len(set(names)) != len(names):
        raise ValueError("Every question needs a name of its own.")
    for q in questions:
        if q.type not in QUESTION_TYPES:
            raise ValueError(f"Question `{q.name}`: unknown type `{q.type}`.")
        values = [value for value, _ in q.options]
        if len(set(values)) != len(values):
            raise ValueError(f"Question `{q.name}`: every option needs a value of its own.")
        if q.type == QUESTION_CHOICE and not 1 <= len(values) <= MAX_CHOICES:
            raise ValueError(f"Question `{q.name}`: a choice takes 1 to {MAX_CHOICES} options.")
        if q.type == QUESTION_SCORE and not 2 <= len(values) <= MAX_SCORE_LEVELS:
            raise ValueError(f"Question `{q.name}`: a score takes 2 to {MAX_SCORE_LEVELS} levels.")
        if q.type == QUESTION_PREDICATE and values:
            raise ValueError(f"Question `{q.name}`: a predicate takes no options.")


def _system_one_question(q: DecisionQuestion) -> dict[str, Any]:
    if q.type == QUESTION_PREDICATE:
        return {"type": _SYSTEM_ONE_PREDICATE, "instructions": q.instructions}
    if q.type == QUESTION_SCORE:
        # System One's levels are labels alone: their descriptions are not sent.
        return {
            "type": QUESTION_SCORE,
            "instructions": q.instructions,
            "criteria": [value for value, _ in q.options],
        }
    return {
        "type": QUESTION_CHOICE,
        "instructions": q.instructions,
        "criteria": {value: (description or None) for value, description in q.options},
    }


def _openai_question(q: DecisionQuestion) -> dict[str, Any]:
    body: dict[str, Any] = {"type": q.type, "name": q.name, "instructions": q.instructions}
    if q.type == QUESTION_CHOICE:
        # The description is required there; the value itself is the best
        # description a caller left empty.
        body["choices"] = [
            {"value": value, "description": description or value}
            for value, description in q.options
        ]
    elif q.type == QUESTION_SCORE:
        body["levels"] = [
            {"label": value, **({"description": description} if description else {})}
            for value, description in q.options
        ]
    return body


def build_decision_request(
    api: str,
    *,
    model: str,
    state: DecisionState,
    questions: list[DecisionQuestion],
) -> tuple[str, dict[str, Any]]:
    """``(path, body)`` of a decision request in *api*'s wire format."""
    _check_questions(questions)
    if api == DECISIONS_SYSTEM_ONE:
        return "/systemone", {
            "model": model,
            "state": state
            if isinstance(state, str)
            else json.dumps(state, separators=(",", ":"), ensure_ascii=False),
            "questions": {q.name: _system_one_question(q) for q in questions},
        }
    if api == DECISIONS_OPENAI:
        return "/decisions", {
            "model": model,
            "input": state
            if isinstance(state, str)
            else [{"role": "user", "content": [{"type": "input_json", "data": state}]}],
            "questions": [_openai_question(q) for q in questions],
        }
    raise DecisionsNotSupportedError(f"Unknown decisions API `{api}`.")


def build_choice_request(
    api: str,
    *,
    model: str,
    state: str,
    instructions: str,
    choices: dict[str, str],
) -> tuple[str, dict[str, Any]]:
    """``(path, body)`` of a single-choice request in *api*'s wire format."""
    if not choices:
        raise ValueError("A choice question needs at least one label.")
    if len(choices) > MAX_CHOICES:
        raise ValueError(f"A choice question takes at most {MAX_CHOICES} labels.")
    return build_decision_request(
        api, model=model, state=state, questions=[_choice_question(instructions, choices)]
    )


def _choice_question(instructions: str, choices: dict[str, str]) -> DecisionQuestion:
    return DecisionQuestion(
        name=_QUESTION_NAME,
        type=QUESTION_CHOICE,
        instructions=instructions,
        options=tuple(choices.items()),
    )


def _payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DecisionResponseError("The response is not a JSON object.")
    # Cloudflare Workers AI wraps every model's output in a `result` envelope.
    if "answers" not in payload and isinstance(payload.get("result"), dict):
        return payload["result"]
    return payload


def _raw_answers(api: str, payload: dict[str, Any], questions: list[DecisionQuestion]) -> dict[str, Any]:
    """``{question name: raw answer}`` from *api*'s response shape."""
    answers = payload.get("answers")
    if api == DECISIONS_SYSTEM_ONE:
        return dict(answers) if isinstance(answers, dict) else {}
    found: dict[str, Any] = {}
    items = answers if isinstance(answers, list) else []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        # Answers come back in question order; a nameless one is read by position.
        if not isinstance(name, str) and index < len(questions):
            name = questions[index].name
        if isinstance(name, str):
            found.setdefault(name, item)
    return found


def _distribution(raw: Any, values: list[str], *, by_index: bool = False) -> dict[str, float]:
    """``{value: probability}`` for the declared *values*, from either shape.

    A score's distribution is keyed by level index (``"0"``, or ``{"value": 0}``),
    read back as the level's label when *by_index*.
    """
    pairs: list[tuple[Any, Any]] = []
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = [
            (item.get("value"), item.get("probability"))
            for item in raw
            if isinstance(item, dict)
        ]
    result: dict[str, float] = {}
    for key, probability in pairs:
        number = _unit_float(probability)
        if number is None:
            continue
        if by_index:
            try:
                index = int(key) if not isinstance(key, bool) else -1
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(values):
                result[values[index]] = number
        elif isinstance(key, str) and key in values:
            result[key] = number
    return result


def _read_answer(api: str, q: DecisionQuestion, raw: Any) -> DecisionAnswer:
    if not isinstance(raw, dict):
        raise DecisionResponseError(f"The response carries no answer to `{q.name}`.")
    if raw.get("type") == "refusal":
        return DecisionAnswer(name=q.name, type=q.type, refused=True)
    values = [value for value, _ in q.options]
    if q.type == QUESTION_PREDICATE:
        key = _SYSTEM_ONE_PREDICATE if api == DECISIONS_SYSTEM_ONE else "probability"
        probability = _unit_float(raw.get(key))
        if probability is None:
            raise DecisionResponseError(f"`{q.name}` was answered without a probability.")
        return DecisionAnswer(name=q.name, type=q.type, probability=probability)
    if q.type == QUESTION_SCORE:
        score = raw.get("score")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(float(score))
            or not 0.0 <= float(score) <= len(values) - 1
        ):
            raise DecisionResponseError(f"`{q.name}` was answered with a score outside its levels.")
        probabilities = _distribution(raw.get("probabilities"), values, by_index=True)
        confidence = _unit_float(raw.get("confidence"))
        return DecisionAnswer(
            name=q.name,
            type=q.type,
            score=float(score),
            level=values[min(len(values) - 1, int(float(score) + 0.5))],
            confidence=confidence
            if confidence is not None
            else normalized_confidence(probabilities, len(values)),
            probabilities=probabilities,
        )
    choice = raw.get("choice")
    if not isinstance(choice, str) or choice not in values:
        raise DecisionResponseError("The model answered with a label that was not offered.")
    probabilities = _distribution(raw.get("probabilities"), values)
    confidence = _unit_float(raw.get("confidence"))
    return DecisionAnswer(
        name=q.name,
        type=q.type,
        choice=choice,
        confidence=confidence
        if confidence is not None
        else normalized_confidence(probabilities, len(values)),
        probabilities=probabilities,
    )


def parse_decision_response(
    api: str, payload: Any, questions: list[DecisionQuestion]
) -> DecisionResult:
    """Read *payload* as the answers to *questions*.

    A refused question is answered ``refused``; a missing answer, or one that is
    not a decision among the question's own options, raises
    :class:`DecisionResponseError`: nothing the model did not decide is read as
    a decision.
    """
    body = _payload(payload)
    raw = _raw_answers(api, body, questions)
    answers = {q.name: _read_answer(api, q, raw.get(q.name)) for q in questions}
    usage = body.get("usage")
    model = body.get("model")
    return DecisionResult(
        answers=answers,
        model=model if isinstance(model, str) else None,
        usage=usage if isinstance(usage, dict) else {},
    )


def parse_choice_response(
    api: str, payload: Any, choices: dict[str, str]
) -> ChoiceDecision:
    """Read *payload* as the answer to a choice question over *choices*.

    Raises :class:`DecisionResponseError` for anything that is not a decision
    among the declared labels — a refusal, a missing answer, an unknown label.
    """
    result = parse_decision_response(api, payload, [_choice_question("", choices)])
    answer = result.answers[_QUESTION_NAME]
    if answer.refused or answer.choice is None:
        raise DecisionResponseError("The model refused to classify this content.")
    return ChoiceDecision(
        choice=answer.choice,
        confidence=answer.confidence or 0.0,
        probabilities=answer.probabilities,
        model=result.model,
        usage=result.usage,
    )


async def decide(
    client: AsyncOpenAI,
    api: str,
    *,
    model: str,
    state: DecisionState,
    questions: list[DecisionQuestion],
    headers: Mapping[str, str] | None = None,
) -> DecisionResult:
    """Send *questions* about *state* through *client* (the provider's own SDK client).

    The provider's client carries its base URL, credentials and retry policy,
    so a decision call goes exactly where the provider's chat calls go; only
    the timeout is the decision's own (:data:`DECISION_TIMEOUT_SECONDS`), and
    *headers* the provider's own for this model (an upstream to pin).
    """
    path, body = build_decision_request(api, model=model, state=state, questions=questions)
    options: dict[str, Any] = {"timeout": DECISION_TIMEOUT_SECONDS}
    if headers:
        options["headers"] = dict(headers)
    payload = await client.post(path, cast_to=object, body=body, options=options)
    return parse_decision_response(api, payload, questions)


async def decide_choice(
    client: AsyncOpenAI,
    api: str,
    *,
    model: str,
    state: str,
    instructions: str,
    choices: dict[str, str],
    headers: Mapping[str, str] | None = None,
) -> ChoiceDecision:
    """Send one choice question through *client*: :func:`decide` with one question."""
    path, body = build_choice_request(
        api, model=model, state=state, instructions=instructions, choices=choices
    )
    options: dict[str, Any] = {"timeout": DECISION_TIMEOUT_SECONDS}
    if headers:
        options["headers"] = dict(headers)
    payload = await client.post(path, cast_to=object, body=body, options=options)
    return parse_choice_response(api, payload, choices)


# Whether a model serves decisions, when the provider tells only when asked
# (OpenAI). A "no" lasts an hour, so access granted to a gated account shows soon.
DECISION_SUPPORT_TTL_SECONDS = {True: 86_400, False: 3_600}

# A settings page or a flow step waits on a provider's decision listing; past
# this it lists nothing for that provider.
DECISION_LISTING_TIMEOUT_SECONDS = 10.0

# A settings page waits on these; a Redis that does not answer is no memo.
_SUPPORT_REDIS_TIMEOUT_SECONDS = 2.0


def _support_key(config_id: str, scope: str, model: str) -> str:
    return f"llm:decision-model:{config_id}:{scope}:{model}"


async def recall_decision_support(
    config_id: str | None, scope: str, models: Iterable[str]
) -> dict[str, bool]:
    """``{model: serves decisions}`` for the *models* checked recently; the others are absent."""
    models = list(models)
    if config_id is None or not models:
        return {}
    try:
        async with asyncio.timeout(_SUPPORT_REDIS_TIMEOUT_SECONDS):
            client = await redis_client()
            values = await client.mget([_support_key(config_id, scope, m) for m in models])
    except Exception as exc:
        logger.debug("Decision model checks not recalled: %s", format_exception_message(exc))
        return {}
    recalled: dict[str, bool] = {}
    for model, value in zip(models, values, strict=True):
        if isinstance(value, bytes):
            value = value.decode("ascii", "replace")
        if value in ("0", "1"):
            recalled[model] = value == "1"
    return recalled


_RELEASE_IF_OWNER_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _round_key(config_id: str, scope: str) -> str:
    return f"llm:decision-model-round:{config_id}:{scope}"


async def claim_decision_round(config_id: str | None, scope: str, ttl_seconds: int) -> str | None:
    """The token that ends this caller's round, ``None`` while another round runs.

    One round per config and scope at a time: concurrent page loads would
    otherwise each ask about every unchecked model. A Redis that does not
    answer lets the round run (the answers are free), with an empty token.
    """
    if config_id is None:
        return ""
    token = uuid.uuid4().hex
    try:
        async with asyncio.timeout(_SUPPORT_REDIS_TIMEOUT_SECONDS):
            client = await redis_client()
            won = await client.set(_round_key(config_id, scope), token, nx=True, ex=ttl_seconds)
            return token if won else None
    except Exception as exc:
        logger.debug("Decision model round not claimed: %s", format_exception_message(exc))
        return ""


async def release_decision_round(config_id: str | None, scope: str, token: str) -> None:
    """End the round *token* claimed, never a later one its expiry let start; the expiry ends it otherwise."""
    if config_id is None or not token:
        return
    try:
        async with asyncio.timeout(_SUPPORT_REDIS_TIMEOUT_SECONDS):
            client = await redis_client()
            await client.eval(_RELEASE_IF_OWNER_LUA, 1, _round_key(config_id, scope), token)
    except Exception as exc:
        logger.debug("Decision model round not released: %s", format_exception_message(exc))


async def remember_decision_support(
    config_id: str | None, scope: str, results: Mapping[str, bool]
) -> None:
    """Remember *results* (:data:`DECISION_SUPPORT_TTL_SECONDS`); a Redis failure only loses them."""
    if config_id is None or not results:
        return
    try:
        async with asyncio.timeout(_SUPPORT_REDIS_TIMEOUT_SECONDS):
            client = await redis_client()
            async with client.pipeline(transaction=False) as pipe:
                for model, serves in results.items():
                    pipe.set(
                        _support_key(config_id, scope, model),
                        "1" if serves else "0",
                        ex=DECISION_SUPPORT_TTL_SECONDS[serves],
                    )
                await pipe.execute()
    except Exception as exc:
        logger.debug("Decision model checks not remembered: %s", format_exception_message(exc))
