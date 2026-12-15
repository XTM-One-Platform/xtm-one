"""A bare model, and imported answers, as evaluation subjects (#2508).

The way people work without an agent: the entry's prompt and files handed to a
model, nothing else. An evaluation defines the subject itself
(``EvaluationExternalSubject``); a launch gives it one run per model, beside
the agents; the engine calls the model with no persona, autonomous directive or
tool, and scores the answer like any other. The agent path is unchanged.

Imported answers stand for a vendor's chat application, which no API call
reproduces: answers collected there are imported by hand, each import one run
whose stored answers the rescore path scores. Nothing ever runs them.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace

import app.models  # noqa: F401 - register model metadata
import httpx
import pytest
import sqlalchemy as sa
from app.models.evaluation import (EXTERNAL_KIND_BARE_MODEL,
                                   EXTERNAL_KIND_IMPORTED_ANSWERS,
                                   SUBJECT_EXTERNAL, EvaluationAgent,
                                   EvaluationExternalSubject, EvaluationRun)
from app.services.evaluation.constants import (BARE_MODEL_DEFAULT_TEMPERATURE,
                                               BARE_MODEL_EXECUTION_MODE,
                                               BARE_MODEL_OUTPUT_FORMAT_JSON,
                                               IMPORTED_ANSWERS_EXECUTION_MODE,
                                               IMPORTED_ANSWERS_NOT_RUN)
from app.services.evaluation.fingerprint import compute_input_fingerprint
from app.services.evaluation.framing import classify_execution_anomaly
from app.services.evaluation.launch import check_runs_served
from fastapi import FastAPI
from sqlalchemy import select

SUBJECT_ID = "33333333-3333-4333-8333-333333333333"


def _bare(**changes):
    subject = {"id": SUBJECT_ID, "system_prompt": "", "temperature": None, **changes}
    return compute_input_fingerprint(
        agent_id=None,
        external_subject=subject,
        model_id="gpt-x",
        execution_mode=BARE_MODEL_EXECUTION_MODE,
        entry_input="Hello",
    )


def test_a_bare_models_fingerprint_names_what_shapes_its_answer():
    fingerprints = {
        _bare(),
        _bare(id="44444444-4444-4444-8444-444444444444"),
        _bare(system_prompt="Be brief."),
        _bare(temperature=0.2),
        compute_input_fingerprint(
            agent_id=SUBJECT_ID, model_id="gpt-x", execution_mode=BARE_MODEL_EXECUTION_MODE, entry_input="Hello"
        ),
    }
    assert len(fingerprints) == 5
    assert _bare() == _bare()


def test_an_external_subject_is_read_off_its_link_and_its_run():
    subject_id = uuid.UUID(SUBJECT_ID)
    for row in (EvaluationAgent(external_subject_id=subject_id), EvaluationRun(external_subject_id=subject_id)):
        assert (row.subject_kind, row.subject_id) == (SUBJECT_EXTERNAL, subject_id)


def test_a_bare_models_answer_is_checked_for_anomalies():
    # Its answer is a model's, as LLM Only's: a transient error surfaced as text
    # is left out, never judged as an answer.
    kind, _reason = classify_execution_anomaly("Error: Error code: 529 overloaded", BARE_MODEL_EXECUTION_MODE)
    assert kind == "transient_error"


def test_a_bare_model_declared_json_is_another_fingerprint():
    # Its answer is delivered as a JSON producer's: one made as text is not reused.
    as_json = compute_input_fingerprint(
        agent_id=None,
        external_subject={"id": SUBJECT_ID, "system_prompt": "", "temperature": None},
        model_id="gpt-x",
        execution_mode=BARE_MODEL_EXECUTION_MODE,
        entry_input="Hello",
        output_format=BARE_MODEL_OUTPUT_FORMAT_JSON,
    )
    assert as_json != _bare()


# --- JSON output -------------------------------------------------------------


def test_a_bare_model_may_declare_json_output_and_imported_answers_may_not():
    from app.api.v1.schemas.evaluation import CreateExternalSubjectRequest
    from pydantic import ValidationError

    assert CreateExternalSubjectRequest(name="m", output_format="json").output_format == "json"
    assert CreateExternalSubjectRequest(name="m").output_format is None
    # Text is what every subject answered in before: nothing to refuse.
    assert CreateExternalSubjectRequest(name="m", kind="imported_answers", output_format="text").output_format == "text"
    with pytest.raises(ValidationError):
        CreateExternalSubjectRequest(name="m", output_format="markdown")
    with pytest.raises(ValidationError, match="output format"):
        CreateExternalSubjectRequest(name="m", kind="imported_answers", output_format="json")


def test_each_provider_asks_for_json_its_own_way():
    from app.llm.anthropic_provider import AnthropicProvider
    from app.llm.base import BaseLLMProvider
    from app.llm.gemini_provider import GeminiProvider
    from app.llm.lmstudio_provider import LMStudioProvider
    from app.llm.openai_compat import OpenAICompatibleProvider
    from app.llm.openai_provider import OpenAIProvider

    assert BaseLLMProvider.native_json_mode is None
    assert OpenAIProvider.native_json_mode == {"type": "json_object"}
    assert OpenAICompatibleProvider.native_json_mode == {"type": "json_object"}
    # LM Studio documents json_schema only: a schema any object meets, not strict.
    lmstudio = LMStudioProvider.native_json_mode
    assert lmstudio is not None and lmstudio["type"] == "json_schema"
    assert lmstudio["json_schema"] == {"name": "response", "schema": {"type": "object"}}
    assert GeminiProvider.native_json_mode == {"response_mime_type": "application/json"}
    # Anthropic has no schema-less JSON mode.
    assert AnthropicProvider.native_json_mode is None


def test_the_json_mode_is_read_off_the_provider_the_request_goes_to():
    from app.services.structured_output import build_native_json_mode

    mode = {"type": "json_object"}
    plain = SimpleNamespace(native_json_mode=mode, supports_streaming_structured_output=True)
    built = build_native_json_mode(plain)
    assert built == mode and built is not mode  # a copy: a request never edits the class's
    # A failover wrapper: its primary's mode, under the wrapper's own streaming flag.
    wrapper = SimpleNamespace(primary=plain, supports_streaming_structured_output=True)
    assert build_native_json_mode(wrapper) == mode
    assert (
        build_native_json_mode(SimpleNamespace(native_json_mode=mode, supports_streaming_structured_output=False))
        is None
    )
    assert (
        build_native_json_mode(SimpleNamespace(native_json_mode=None, supports_streaming_structured_output=True))
        is None
    )
    assert build_native_json_mode(object()) is None


class _Answers:
    """A provider that streams one fixed answer, or answers it once streaming fails."""

    provider_name = "scripted"
    last_stop_reason = "stop"
    supports_streaming_structured_output = True

    def __init__(self, answer: str, *, streams: bool, json_mode: dict | None):
        self.answer = answer
        self.streams = streams
        self.native_json_mode = json_mode
        self.requests: list[dict] = []

    async def chat_stream(self, messages=None, **kwargs):
        self.requests.append({k: v for k, v in kwargs.items() if k != "usage_sink"})
        if not self.streams:
            raise ConnectionError("stream refused")
        yield self.answer

    async def chat(self, messages=None, **kwargs):
        from app.llm.base import ChatResponse

        self.requests.append(kwargs)
        return ChatResponse(content=self.answer, model="m", stop_reason="end_turn")


async def _bare_output(monkeypatch, subject, provider) -> str:
    from app.services import evaluation_engine as ee
    from app.services import langfuse_tracing

    async def _provider(_db, _model_id, **_kwargs):
        return provider, None

    async def _trace(*_args, **_kwargs):
        return {"trace": None}

    monkeypatch.setattr(ee, "_get_llm_provider_and_model", _provider)
    monkeypatch.setattr(langfuse_tracing, "trace_llm_call", _trace)
    monkeypatch.setattr(langfuse_tracing, "end_trace", lambda *_a, **_k: None)
    monkeypatch.setattr(langfuse_tracing, "get_local_trace_id", lambda *_a, **_k: None)
    output, _trace_ids, _ttft, _traces = await ee._execute_bare_model(None, subject, "m", "Write the bundle.")
    return output


_FENCED = '```json\n{"type": "bundle", "objects": []}\n```'


@pytest.mark.parametrize("streams", [True, False], ids=["streamed", "stream-fallback"])
async def test_a_bare_model_declared_json_asks_the_provider_for_json(monkeypatch, streams):
    """The provider's JSON mode goes with the call, and the answer is delivered as a JSON
    producer's: the fenced bundle a model wrote anyway is scored as the bundle."""
    mode = {"type": "json_object"}
    provider = _Answers(_FENCED, streams=streams, json_mode=mode)
    subject = EvaluationExternalSubject(
        id=uuid.UUID(SUBJECT_ID), kind=EXTERNAL_KIND_BARE_MODEL, name="m", output_format=BARE_MODEL_OUTPUT_FORMAT_JSON
    )
    output = await _bare_output(monkeypatch, subject, provider)
    assert json.loads(output) == {"type": "bundle", "objects": []}
    assert [request.get("structured_output") for request in provider.requests] == [mode] * len(provider.requests)
    assert len(provider.requests) == (1 if streams else 2)


async def test_a_bare_model_on_a_provider_without_json_mode_still_delivers_json(monkeypatch):
    provider = _Answers(_FENCED, streams=True, json_mode=None)
    subject = EvaluationExternalSubject(
        id=uuid.UUID(SUBJECT_ID), kind=EXTERNAL_KIND_BARE_MODEL, name="m", output_format=BARE_MODEL_OUTPUT_FORMAT_JSON
    )
    output = await _bare_output(monkeypatch, subject, provider)
    assert json.loads(output) == {"type": "bundle", "objects": []}
    assert "structured_output" not in provider.requests[0]


async def test_a_text_bare_model_asks_for_nothing_and_keeps_its_answer(monkeypatch):
    provider = _Answers(_FENCED, streams=True, json_mode={"type": "json_object"})
    subject = EvaluationExternalSubject(id=uuid.UUID(SUBJECT_ID), kind=EXTERNAL_KIND_BARE_MODEL, name="m")
    assert await _bare_output(monkeypatch, subject, provider) == _FENCED
    assert "structured_output" not in provider.requests[0]


async def test_a_bare_model_on_an_agents_default_model_is_not_checked():
    # No database read: the agents' default models are what chat resolves.
    await check_runs_served(None, SimpleNamespace(), [(uuid.UUID(SUBJECT_ID), "gpt-x", True)])  # type: ignore[arg-type]


# --- PostgreSQL --------------------------------------------------------------


async def _seed(s, *, with_agent: bool = True, system_prompt: str | None = None, temperature: float | None = None):
    from app.models.agent import Agent
    from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
    from app.models.evaluation import Evaluation

    evaluation = Evaluation(name="Eval", family="PROSE", scorer_selection=None, execution_mode="full_loop")
    dataset = Dataset(name="ds", family="PROSE")
    s.add_all([evaluation, dataset])
    agent = None
    if with_agent:
        agent = Agent(name="Agent", slug=f"a-{uuid.uuid4().hex[:6]}", persona="You are the analyst.")
        s.add(agent)
    await s.flush()
    subject = EvaluationExternalSubject(
        evaluation_id=evaluation.id,
        kind=EXTERNAL_KIND_BARE_MODEL,
        name="GPT bare",
        system_prompt=system_prompt,
        temperature=temperature,
    )
    s.add(subject)
    await s.flush()
    s.add(EvaluationDataset(evaluation_id=evaluation.id, dataset_id=dataset.id))
    s.add_all(
        DatasetEntry(dataset_id=dataset.id, position=i, input_prompt=f"Question {i}", expected_answer="a")
        for i in range(2)
    )
    s.add(EvaluationAgent(evaluation_id=evaluation.id, external_subject_id=subject.id))
    if agent is not None:
        s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
    await s.commit()
    return evaluation, subject, agent


@pytest.mark.integration
async def test_a_launch_gives_a_bare_model_one_run_per_model(monkeypatch):
    from app.services.evaluation import launch
    from tests.scratch_database import ALL_TABLES, scratch_database

    checked: list[str] = []

    async def _served(_db, _evaluation, model_ids, **_kwargs):
        checked.extend(model_ids)

    monkeypatch.setattr(launch, "check_models_served", _served)

    async with (
        scratch_database("evalbarelaunch", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as s,
    ):
        evaluation, subject, agent = await _seed(s)
        plan = await launch.plan_launch(s, evaluation, model_ids=["gpt-x", "gpt-y"], use_default=False)
        await launch.add_launch_runs(s, evaluation, plan, trigger_reason="manual", owner_execution_id=uuid.uuid4())
        await s.commit()
        rows = {
            (run.agent_id, run.external_subject_id, run.model_id, run.is_default_model)
            for run in (await s.execute(select(EvaluationRun))).scalars()
        }

    assert plan.external_subject_ids == [subject.id]
    # Each model, for the agent and bare: "agent on M" reads beside "M bare".
    assert rows == {
        (agent.id, None, "gpt-x", False),
        (agent.id, None, "gpt-y", False),
        (None, subject.id, "gpt-x", False),
        (None, subject.id, "gpt-y", False),
    }
    assert sorted(checked) == ["gpt-x", "gpt-x", "gpt-y", "gpt-y"]


@pytest.mark.integration
async def test_a_bare_model_also_runs_on_the_agents_default_models(monkeypatch):
    from app.llm import agent_model
    from app.services.evaluation import launch
    from tests.scratch_database import ALL_TABLES, scratch_database

    checked: list[str] = []

    async def _served(_db, _evaluation, model_ids, **_kwargs):
        checked.extend(model_ids)

    async def _default(_db, _row):
        return SimpleNamespace(model="agent-model")

    monkeypatch.setattr(launch, "check_models_served", _served)
    monkeypatch.setattr(agent_model, "agent_model_selection", _default)

    async with (
        scratch_database("evalbaredefault", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as s,
    ):
        evaluation, _subject, _agent = await _seed(s)
        plan = await launch.plan_launch(s, evaluation, model_ids=["gpt-x"], use_default=True)

    assert plan.external_models == [("gpt-x", False), ("agent-model", True)]
    # The agent's own model is not checked, for the agent or bare.
    assert sorted(checked) == ["gpt-x", "gpt-x"]


@pytest.mark.integration
async def test_a_placebo_launch_with_a_bare_model_is_refused(monkeypatch):
    from app.services.evaluation import launch
    from tests.scratch_database import ALL_TABLES, scratch_database

    async def _served(*_args, **_kwargs):
        return None

    monkeypatch.setattr(launch, "check_models_served", _served)

    async with (
        scratch_database("evalbareplacebo", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as s,
    ):
        evaluation, _subject, _agent = await _seed(s)
        plan = await launch.plan_launch(s, evaluation, model_ids=["gpt-x"], use_default=False)
        with pytest.raises(launch.LaunchRefusedError) as refused:
            await launch.add_launch_runs(
                s,
                evaluation,
                plan,
                trigger_reason="manual",
                owner_execution_id=uuid.uuid4(),
                comparison=(SimpleNamespace(id=uuid.uuid4()), []),  # type: ignore[arg-type]
            )

    assert refused.value.detail == "A placebo comparison applies to agents only."


@pytest.mark.integration
async def test_a_link_and_a_run_never_name_an_agent_and_an_external_subject():
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with (
        scratch_database("evalbarecheck", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as s,
    ):
        evaluation, subject, agent = await _seed(s)
        ids = {"agent_id": agent.id, "external_subject_id": subject.id}
        for row in (
            EvaluationAgent(evaluation_id=evaluation.id, **ids),
            EvaluationRun(evaluation_id=evaluation.id, model_id="m", trigger_reason="manual", **ids),
        ):
            async with s.begin_nested():
                s.add(row)
                with pytest.raises(sa.exc.IntegrityError, match="one_subject"):
                    await s.flush()


@pytest.mark.integration
async def test_the_engine_hands_each_entry_to_the_model_alone(monkeypatch):
    from app.llm.base import ChatMessage
    from app.models.evaluation import EvaluationResult
    from app.services import evaluation_engine as ee
    from tests.scratch_database import ALL_TABLES, scratch_database

    calls: list[tuple[list[ChatMessage], float, str]] = []

    async def _call(_db, _llm, model_id, messages, *, temperature, **_kwargs):
        calls.append((messages, temperature, model_id))
        timeline = [{"type": "llm", "description": "LLM call", "duration_ms": 50, "outcome": "success"}]
        return f"answer to {messages[-1].content}", [], 12, timeline

    async def _provider(_db, model_id, **_kwargs):
        return object(), model_id

    async def _judge(*_args, **kwargs):
        assert kwargs["available_tools"] == []
        return {"score": 80.0, "sub_scores": {k: 80 for k in ee.SUB_SCORE_WEIGHTS}, "evaluator_reasoning": "ok"}

    async def _served(*_args, **_kwargs):
        return True

    async def _no_price_rows(_db, _model_id):
        return []

    async def _agent_never(*_args, **_kwargs):
        raise AssertionError("a bare model never runs an agent")

    monkeypatch.setattr(ee, "_single_model_call", _call)
    monkeypatch.setattr(ee, "_get_llm_provider_and_model", _provider)
    monkeypatch.setattr(ee, "score_result", _judge)
    monkeypatch.setattr(ee, "run_model_served", _served)
    monkeypatch.setattr(ee, "_build_run_price_rows", _no_price_rows)
    monkeypatch.setattr(ee, "_execute_agent_full_loop", _agent_never)
    monkeypatch.setattr(ee, "_execute_agent_llm_only", _agent_never)

    async with scratch_database("evalbareengine", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as s:
            evaluation, subject, _agent = await _seed(s, with_agent=False)
            run = EvaluationRun(
                evaluation_id=evaluation.id,
                external_subject_id=subject.id,
                model_id="gpt-x",
                trigger_reason="manual",
                status="pending",
            )
            s.add(run)
            await s.commit()
            run_id = run.id

        async with db.sessions() as s:
            await ee.execute_evaluation_run(s, str(run_id))

        async with db.sessions() as s:
            stored = await s.get(EvaluationRun, run_id)
            results = (
                (await s.execute(select(EvaluationResult).where(EvaluationResult.run_id == run_id))).scalars().all()
            )

    assert (stored.status, stored.error, stored.execution_mode) == ("completed", None, BARE_MODEL_EXECUTION_MODE)
    # The entry alone: no system message (no persona, no autonomous directive), the
    # vendors' default temperature, the run's model.
    assert sorted((tuple(m.role for m in msgs), msgs[-1].content, t, model) for msgs, t, model in calls) == [
        (("user",), "Question 0", BARE_MODEL_DEFAULT_TEMPERATURE, "gpt-x"),
        (("user",), "Question 1", BARE_MODEL_DEFAULT_TEMPERATURE, "gpt-x"),
    ]
    assert sorted(r.agent_output for r in results) == ["answer to Question 0", "answer to Question 1"]
    assert {r.score for r in results} == {80.0}
    assert {r.execution_details["execution_mode"] for r in results} == {BARE_MODEL_EXECUTION_MODE}
    assert {tuple(r.execution_details["available_tools"]) for r in results} == {()}
    assert len({r.input_fingerprint for r in results}) == 2


@pytest.mark.integration
async def test_a_bare_models_own_system_prompt_and_temperature_are_sent(monkeypatch):
    from app.services import evaluation_engine as ee
    from tests.scratch_database import ALL_TABLES, scratch_database

    seen: list[tuple[list[tuple[str, str]], float]] = []

    async def _call(_db, _llm, _model_id, messages, *, temperature, **_kwargs):
        seen.append(([(m.role, m.content) for m in messages], temperature))
        return "ok", [], None, []

    async def _provider(_db, model_id, **_kwargs):
        return object(), model_id

    monkeypatch.setattr(ee, "_single_model_call", _call)
    monkeypatch.setattr(ee, "_get_llm_provider_and_model", _provider)

    async with (
        scratch_database("evalbaresystem", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as s,
    ):
        _evaluation, subject, _agent = await _seed(
            s, with_agent=False, system_prompt="Answer in French.", temperature=0.3
        )
        await ee._execute_bare_model(s, subject, "gpt-x", "Question", None)

    assert seen == [([("system", "Answer in French."), ("user", "Question")], 0.3)]


# --- The routes --------------------------------------------------------------


@pytest.fixture
def _no_groups_or_terms(monkeypatch):
    from app.api.v1 import evaluations as evaluations_api
    from app.core.config import settings

    async def _no_groups(_db, _uid):
        return []

    monkeypatch.setattr(evaluations_api, "get_user_group_ids", _no_groups)
    monkeypatch.setattr(settings, "terms_of_use_enabled", False)


@contextlib.asynccontextmanager
async def _routes():
    from app.api import deps
    from app.api.v1 import evaluations as evaluations_api
    from app.core.database import get_db
    from app.core.security import create_access_token
    from app.models.agent import Agent
    from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
    from app.models.evaluation import Evaluation
    from app.models.user import User
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("evalbareroutes", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as s:
            admin = User(email="a@x.io", full_name="Admin", hashed_password="x", role="admin")
            # Company-managed: an evaluation runs only what its owner may see.
            agent = Agent(name="Analyst", slug=f"a-{uuid.uuid4().hex[:6]}", is_company_managed=True)
            s.add_all([admin, agent])
            await s.flush()
            evaluation = Evaluation(name="Eval", family="PROSE", user_id=admin.id)
            dataset = Dataset(name="Reports", family="PROSE")
            s.add_all([evaluation, dataset])
            await s.flush()
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
            s.add(EvaluationDataset(evaluation_id=evaluation.id, dataset_id=dataset.id))
            s.add_all(
                DatasetEntry(
                    dataset_id=dataset.id, position=i, input_prompt=f"Summarise report {i}", expected_answer="a"
                )
                for i in range(2)
            )
            await s.commit()

        api = FastAPI()
        api.include_router(evaluations_api.router, prefix="/api/v1/evaluations")

        async def _get_db():
            async with db.sessions() as session:
                yield session

        api.dependency_overrides[get_db] = _get_db
        api.dependency_overrides[deps.require_ai_enabled] = lambda: None
        token = create_access_token(str(admin.id))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            yield client, db.sessions, evaluation, agent


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
async def test_an_admin_adds_renames_and_removes_a_bare_model():
    async with _routes() as (client, sessions, evaluation, agent):
        base = f"/api/v1/evaluations/{evaluation.id}/external-subjects"
        added = await client.post(base, json={"name": "GPT bare", "system_prompt": "  ", "temperature": 0.5})
        as_json = await client.post(base, json={"name": "GPT JSON", "output_format": "json"})
        as_text = await client.post(base, json={"name": "GPT text", "output_format": "text"})
        subjects = added.json()["external_subjects"]
        subject_id = subjects[0]["id"]
        renamed = await client.patch(f"{base}/{subject_id}", json={"name": "GPT, as people use it"})
        # What shapes the answers is fixed at creation.
        refused = await client.patch(f"{base}/{subject_id}", json={"name": "x", "temperature": 0.1})
        removed = await client.delete(f"{base}/{subject_id}")
        async with sessions() as s:
            still_there = await s.get(EvaluationExternalSubject, uuid.UUID(subject_id))
            links = (await s.execute(select(EvaluationAgent))).scalars().all()

    assert added.status_code == 200
    assert added.json()["agent_ids"] == [str(agent.id)]
    assert [(x["kind"], x["name"], x["system_prompt"], x["temperature"]) for x in subjects] == [
        (EXTERNAL_KIND_BARE_MODEL, "GPT bare", None, 0.5)
    ]
    # The format is served with the subject; text is stored as no format.
    assert [(x["name"], x["output_format"]) for x in as_text.json()["external_subjects"]] == [
        ("GPT bare", None),
        ("GPT JSON", "json"),
        ("GPT text", None),
    ]
    assert as_json.status_code == 200
    assert renamed.json()["external_subjects"][0]["name"] == "GPT, as people use it"
    assert refused.status_code == 422
    assert removed.status_code == 204
    # Removed from the evaluation as an agent is: its runs keep naming it.
    assert still_there is not None
    assert [link.agent_id for link in links if link.external_subject_id is None] == [agent.id]
    assert subject_id not in {str(link.external_subject_id) for link in links}


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
async def test_a_bare_model_can_be_the_baseline_and_is_copied():
    async with _routes() as (client, sessions, evaluation, agent):
        base = f"/api/v1/evaluations/{evaluation.id}"
        subject_id = (await client.post(f"{base}/external-subjects", json={"name": "GPT bare"})).json()[
            "external_subjects"
        ][0]["id"]
        both = await client.put(f"{base}/baseline", json={"agent_id": str(agent.id), "external_subject_id": subject_id})
        baseline = await client.put(f"{base}/baseline", json={"external_subject_id": subject_id})
        detail = (await client.get(base)).json()
        copy = await client.post(f"{base}/copy")
        exported = await client.get(f"{base}/export")
        async with sessions() as s:
            copied = (
                (
                    await s.execute(
                        select(EvaluationExternalSubject).where(
                            EvaluationExternalSubject.evaluation_id == uuid.UUID(copy.json()["id"])
                        )
                    )
                )
                .scalars()
                .all()
            )

    assert both.status_code == 422
    assert baseline.json() == {
        "evaluation_id": str(evaluation.id),
        "baseline_agent_id": None,
        "baseline_external_subject_id": subject_id,
    }
    assert [x["is_baseline"] for x in detail["external_subjects"]] == [True]
    # The copy defines its own subject, with the same setup.
    assert [(x.name, str(x.id) != subject_id) for x in copied] == [("GPT bare", True)]
    assert (exported.status_code, exported.json()["detail"]) == (
        422,
        "An evaluation with a bare-model subject cannot be exported.",
    )


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
async def test_each_bare_model_run_names_its_subject():
    async with _routes() as (client, sessions, evaluation, _agent):
        subject_id = (
            await client.post(f"/api/v1/evaluations/{evaluation.id}/external-subjects", json={"name": "GPT bare"})
        ).json()["external_subjects"][0]["id"]
        async with sessions() as s:
            s.add(
                EvaluationRun(
                    evaluation_id=evaluation.id,
                    external_subject_id=uuid.UUID(subject_id),
                    model_id="gpt-x",
                    trigger_reason="manual",
                    status="completed",
                    execution_mode=BARE_MODEL_EXECUTION_MODE,
                )
            )
            await s.commit()
        runs = (await client.get(f"/api/v1/evaluations/{evaluation.id}/runs")).json()

    assert [(r["subject_kind"], r["external_subject_id"], r["agent_id"], r["agent_name"]) for r in runs] == [
        (SUBJECT_EXTERNAL, subject_id, None, "GPT bare")
    ]


# --- Imported answers --------------------------------------------------------


async def _imported_subject(client, evaluation) -> str:
    response = await client.post(
        f"/api/v1/evaluations/{evaluation.id}/external-subjects",
        json={"kind": EXTERNAL_KIND_IMPORTED_ANSWERS, "name": "ChatGPT app"},
    )
    return response.json()["external_subjects"][0]["id"]


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
async def test_imported_answers_take_no_setup_and_are_never_launched(monkeypatch):
    from app.services.evaluation import launch

    async def _served(*_args, **_kwargs):
        return None

    monkeypatch.setattr(launch, "check_models_served", _served)

    async with _routes() as (client, sessions, evaluation, _agent):
        base = f"/api/v1/evaluations/{evaluation.id}/external-subjects"
        refused = await client.post(
            base, json={"kind": EXTERNAL_KIND_IMPORTED_ANSWERS, "name": "x", "temperature": 0.5}
        )
        await _imported_subject(client, evaluation)
        async with sessions() as s:
            evaluation_row = await s.get(type(evaluation), evaluation.id)
            plan = await launch.plan_launch(s, evaluation_row, model_ids=["gpt-x"], use_default=False)
            # Alone, it leaves nothing to run, and the refusal says why.
            await s.execute(sa.delete(EvaluationAgent).where(EvaluationAgent.agent_id.is_not(None)))
            with pytest.raises(launch.LaunchRefusedError) as nothing:
                await launch.plan_launch(s, evaluation_row, model_ids=["gpt-x"], use_default=False)

    assert refused.status_code == 422
    assert plan.external_subject_ids == []
    assert nothing.value.detail == "Nothing to run: imported answers are scored when they are imported."


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
async def test_an_import_stores_one_run_and_stages_its_scoring():
    from app.models.evaluation import EvaluationResult
    from app.models.orchestration import OrchestrationExecution

    async with _routes() as (client, sessions, evaluation, _agent):
        subject_id = await _imported_subject(client, evaluation)
        base = f"/api/v1/evaluations/{evaluation.id}/external-subjects/{subject_id}"
        sheet = (await client.get(f"{base}/answer-sheet")).json()
        dataset_id = sheet[0]["dataset_id"]
        imported = await client.post(
            f"{base}/answers",
            json={"label": "ChatGPT app, GPT-5", "answers": [{"dataset_id": dataset_id, "position": 1, "answer": "B"}]},
        )
        async with sessions() as s:
            run = await s.get(EvaluationRun, uuid.UUID(imported.json()["id"]))
            results = (
                (await s.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))).scalars().all()
            )
            execution = await s.get(OrchestrationExecution, run.owner_execution_id)

    assert [(e["position"], e["input_prompt"], e["files"]) for e in sheet] == [
        (0, "Summarise report 0", []),
        (1, "Summarise report 1", []),
    ]
    assert imported.status_code == 200
    assert (run.status, run.model_id, run.execution_mode) == (
        "running",
        "ChatGPT app, GPT-5",
        IMPORTED_ANSWERS_EXECUTION_MODE,
    )
    # An import is a launch of its own.
    assert run.launch_id is not None
    # A partial import says what it left out.
    assert (run.completed_entries, run.total_entries) == (1, 2)
    assert run.pinned_dataset_versions == {dataset_id: 1}
    assert [(r.agent_output, r.version_entry_id is not None) for r in results] == [("B", True)]
    assert (execution.payload["kind"], execution.payload["previous_statuses"]) == (
        "rescore_runs",
        {str(run.id): "completed"},
    )


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
@pytest.mark.parametrize(
    ("answers", "detail"),
    [
        ([{"position": 5, "answer": "A"}], "These entries are not in the evaluation's datasets"),
        ([{"position": 0, "answer": "  "}], "is blank"),
        ([{"position": 0, "answer": "A"}, {"position": 0, "answer": "B"}], "Two answers for entry 0"),
    ],
    ids=["unknown-entry", "blank", "duplicate"],
)
async def test_an_import_refuses_what_it_cannot_score(answers, detail):
    async with _routes() as (client, sessions, evaluation, _agent):
        subject_id = await _imported_subject(client, evaluation)
        base = f"/api/v1/evaluations/{evaluation.id}/external-subjects/{subject_id}"
        dataset_id = (await client.get(f"{base}/answer-sheet")).json()[0]["dataset_id"]
        response = await client.post(
            f"{base}/answers",
            json={"label": "app", "answers": [{"dataset_id": dataset_id, **a} for a in answers]},
        )
        async with sessions() as s:
            runs = (await s.execute(select(EvaluationRun))).scalars().all()

    assert response.status_code == 422
    assert detail in response.json()["detail"]
    assert runs == []


@pytest.mark.integration
@pytest.mark.usefixtures("_no_groups_or_terms")
async def test_imported_answers_are_scored_and_never_run_again(monkeypatch):
    from app.models.evaluation import EvaluationResult
    from app.services import evaluation_engine as ee

    async def _judge(*_args, **kwargs):
        assert kwargs["available_tools"] == []
        return {"score": 70.0, "sub_scores": {k: 70 for k in ee.SUB_SCORE_WEIGHTS}, "evaluator_reasoning": "ok"}

    monkeypatch.setattr(ee, "score_result", _judge)

    async with _routes() as (client, sessions, evaluation, _agent):
        subject_id = await _imported_subject(client, evaluation)
        base = f"/api/v1/evaluations/{evaluation.id}/external-subjects/{subject_id}"
        dataset_id = (await client.get(f"{base}/answer-sheet")).json()[0]["dataset_id"]
        run_id = (
            await client.post(
                f"{base}/answers",
                json={
                    "label": "app",
                    "answers": [{"dataset_id": dataset_id, "position": p, "answer": f"answer {p}"} for p in (0, 1)],
                },
            )
        ).json()["id"]
        async with sessions() as s:
            run = await s.get(EvaluationRun, uuid.UUID(run_id))
            scored = await ee.rescore_run(s, run_id, previous_status="completed", execution_id=run.owner_execution_id)
        replay = await client.post(f"/api/v1/evaluations/runs/{run_id}/replay", json={})
        async with sessions() as s:
            stored = await s.get(EvaluationRun, uuid.UUID(run_id))
            scores = (
                (await s.execute(select(EvaluationResult.score).where(EvaluationResult.run_id == stored.id)))
                .scalars()
                .all()
            )
            # Its run never calls a model, whoever starts it.
            again = EvaluationRun(
                evaluation_id=evaluation.id,
                external_subject_id=uuid.UUID(subject_id),
                model_id="app",
                trigger_reason="manual",
                status="pending",
            )
            s.add(again)
            await s.commit()
            again_id = again.id
        async with sessions() as s:
            await ee.execute_evaluation_run(s, str(again_id))
        async with sessions() as s:
            failed = await s.get(EvaluationRun, again_id)

    assert (scored, stored.status, stored.score) == (2, "completed", 70.0)
    assert scores == [70.0, 70.0]
    assert (replay.status_code, replay.json()["detail"]) == (422, IMPORTED_ANSWERS_NOT_RUN)
    assert (failed.status, failed.error) == ("failed", IMPORTED_ANSWERS_NOT_RUN)
