"""Training trajectories: an evaluation run's trace read back as the run the
model had, the dataset built from the runs that scored well, and the rows a
training job writes from it (``dev-docs/training.md`` > Trajectories).

Pure tests pin the trace-to-conversation rules, the trace's opt-in and the
rows; one PostgreSQL test walks the selection, the dataset and a job's split.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from app.models.training import TrainingJob
from app.services import langfuse_tracing as lft
from app.services.evaluation.training import data as training_data
from app.services.evaluation.training import jobs as job_service
from app.services.evaluation.training import trajectories
from app.services.evaluation.training.trajectories import (
    NoTrajectoryError, Trajectory, ends_on_scored_answer, pairing_problem,
    trajectory_from_trace)
from app.tools.base import ToolDefinition

REPO = Path(__file__).resolve().parents[2]

LOOKUP = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
SCHEMAS = [
    {"name": "lookup", "description": "Look a name up.", "parameters": LOOKUP},
    {"name": "export", "description": "Return the bundle.", "parameters": {"type": "object", "properties": {}}},
]
#: The same tools as a model call's own trace lists them: no schema.
OFFERED = [{"name": tool["name"], "description": tool["description"]} for tool in SCHEMAS]


def _trainer_data() -> Any:
    """The trainer's row checks, loaded from ``apps/trainer`` as the image runs them."""
    path = REPO / "apps" / "trainer" / "src" / "xtm_one_trainer" / "data.py"
    spec = importlib.util.spec_from_file_location("_trainer_trajectory_data", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _transcript() -> list[dict[str, Any]]:
    """What the run's last model call was sent, as a trace records it."""
    return [
        {"role": "system", "content": "You extract entities."},
        {"role": "user", "content": "The report."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c2", "name": "lookup", "arguments": {"q": "ttp"}},
                {"id": "c1", "name": "lookup", "arguments": {"q": "apt"}},
            ],
        },
        # Out of call order, as the loop may answer them.
        {"role": "tool", "content": "found apt", "tool_call_id": "c1", "name": "lookup"},
        {"role": "tool", "content": "found ttp", "tool_call_id": "c2", "name": "lookup"},
    ]


def _export_call(arguments: str = "{}") -> dict[str, Any]:
    """What a model call that asks for a tool returned, as a trace records it."""
    return {
        "content": "",
        "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "export", "arguments": arguments}}],
    }


# ── A trace as a conversation ───────────────────────────────────────────────


def test_a_trace_reads_back_as_the_conversation_the_model_had():
    trajectory = trajectory_from_trace(_transcript(), "The bundle.", SCHEMAS)
    assert [m["role"] for m in trajectory.messages] == ["system", "user", "assistant", "tool", "tool", "assistant"]
    calls = trajectory.messages[2]
    assert calls["content"] == ""
    assert calls["tool_calls"][0] == {
        "id": "c2",
        "type": "function",
        "function": {"name": "lookup", "arguments": '{"q": "ttp"}'},
    }
    # The results follow their calls, as every provider builder sends them.
    assert [m["tool_call_id"] for m in trajectory.messages[3:5]] == ["c2", "c1"]
    assert trajectory.messages[-1] == {"role": "assistant", "content": "The bundle."}
    assert trajectory.tools[0] == {
        "type": "function",
        "function": {"name": "lookup", "description": "Look a name up.", "parameters": LOOKUP},
    }
    assert (trajectory.assistant_turns, trajectory.called, trajectory.tool_names) == (
        2,
        ["lookup", "lookup"],
        ["lookup"],
    )
    assert trajectory.row() == {"messages": trajectory.messages, "tools": trajectory.tools}


def test_an_answer_keeps_its_text_and_leaves_the_reasoning_out():
    trajectory = trajectory_from_trace(_transcript(), {"content": "The bundle.", "reasoning": "Thinking."}, SCHEMAS)
    assert trajectory.messages[-1] == {"role": "assistant", "content": "The bundle."}


def test_a_run_a_tool_result_ended_stops_on_the_call_of_that_tool():
    """The loop returned the tool's output as the answer and never asked the model again."""
    trajectory = trajectory_from_trace(_transcript(), _export_call(), SCHEMAS, ended_on_tool=True)
    assert trajectory.messages[-1] == {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "export", "arguments": "{}"}}],
    }
    assert trajectory.called == ["lookup", "lookup", "export"]
    # The same call on a run no tool ended stopped unanswered: no ending to learn.
    with pytest.raises(NoTrajectoryError) as refused:
        trajectory_from_trace(_transcript(), _export_call(), SCHEMAS)
    assert refused.value.reason == trajectories.NO_FINAL_ANSWER


def test_a_run_that_used_no_tool_needs_no_tool_schema():
    trajectory = trajectory_from_trace(_transcript()[:2], "The answer.", None)
    assert (trajectory.tools, trajectory.assistant_turns) == ([], 1)


def test_a_run_offered_tools_whose_schemas_were_not_kept_gives_no_trajectory():
    """It called none of them and the model still read them: the row would hide what it was served."""
    with pytest.raises(NoTrajectoryError) as refused:
        trajectory_from_trace(_transcript()[:2], "The answer.", None, offered=OFFERED)
    assert refused.value.reason == trajectories.NO_TOOL_SCHEMAS
    # One schema short is as much: the tool would be missing from the row.
    with pytest.raises(NoTrajectoryError) as refused:
        trajectory_from_trace(_transcript()[:2], "The answer.", SCHEMAS[1:], offered=OFFERED)
    assert refused.value.reason == trajectories.NO_TOOL_SCHEMAS
    kept = trajectory_from_trace(_transcript()[:2], "The answer.", SCHEMAS, offered=OFFERED)
    assert [tool["function"]["name"] for tool in kept.tools] == ["lookup", "export"]


def _no_result(transcript: list[dict[str, Any]]) -> None:
    transcript.pop()


def _a_file_in_a_message(transcript: list[dict[str, Any]]) -> None:
    transcript[1]["content"] = [{"type": "text", "text": "The report."}]


def _an_unknown_role(transcript: list[dict[str, Any]]) -> None:
    transcript[1]["role"] = "developer"


def _nothing(_transcript: list[dict[str, Any]]) -> None:
    return None


@pytest.mark.parametrize(
    ("damage", "output", "schemas", "ended_on_tool", "reason"),
    [
        pytest.param(
            lambda t: t.clear(), "The bundle.", SCHEMAS, False, trajectories.NO_MODEL_CALL, id="no-transcript"
        ),
        pytest.param(
            _a_file_in_a_message, "The bundle.", SCHEMAS, False, trajectories.UNSUPPORTED_CONTENT, id="content-parts"
        ),
        pytest.param(
            _an_unknown_role, "The bundle.", SCHEMAS, False, trajectories.UNSUPPORTED_CONTENT, id="unknown-role"
        ),
        pytest.param(_nothing, "  ", SCHEMAS, False, trajectories.NO_FINAL_ANSWER, id="empty-answer"),
        pytest.param(_nothing, None, SCHEMAS, False, trajectories.NO_FINAL_ANSWER, id="no-answer"),
        pytest.param(_nothing, "The bundle.", None, False, trajectories.NO_TOOL_SCHEMAS, id="schemas-not-kept"),
        pytest.param(
            _nothing,
            "The bundle.",
            [{"name": "lookup", "description": "d"}],
            False,
            trajectories.NO_TOOL_SCHEMAS,
            id="tool-without-parameters",
        ),
        pytest.param(
            _nothing, "The bundle.", SCHEMAS[1:], False, trajectories.UNPAIRED_TOOL_CALLS, id="tool-not-offered"
        ),
        pytest.param(
            _no_result, "The bundle.", SCHEMAS, False, trajectories.UNPAIRED_TOOL_CALLS, id="call-without-result"
        ),
        pytest.param(
            _nothing, _export_call("[1]"), SCHEMAS, True, trajectories.UNSUPPORTED_CONTENT, id="arguments-not-an-object"
        ),
    ],
)
def test_a_trace_that_gives_no_trajectory_says_why(damage, output, schemas, ended_on_tool, reason):
    transcript = _transcript()
    damage(transcript)
    with pytest.raises(NoTrajectoryError) as refused:
        trajectory_from_trace(transcript, output, schemas, ended_on_tool=ended_on_tool)
    assert refused.value.reason == reason


def test_a_run_too_long_to_store_gives_no_trajectory(monkeypatch):
    monkeypatch.setattr(trajectories, "MAX_TRAJECTORY_CHARS", 100)
    with pytest.raises(NoTrajectoryError) as refused:
        trajectory_from_trace(_transcript(), "The bundle.", SCHEMAS)
    assert refused.value.reason == trajectories.TOO_LARGE


def test_only_the_ending_the_evaluation_scored_is_kept():
    answered = trajectory_from_trace(_transcript(), "The  bundle.\n", SCHEMAS)
    assert ends_on_scored_answer(answered, "The bundle.")
    # The turn delivered more than its last call wrote, or less.
    assert ends_on_scored_answer(answered, "First part. The bundle.")
    assert ends_on_scored_answer(trajectory_from_trace(_transcript(), "Note. The bundle.", SCHEMAS), "The bundle.")
    # Answered elsewhere: a callback that resumed the entry, another agent.
    assert not ends_on_scored_answer(answered, "Another answer.")
    assert not ends_on_scored_answer(answered, None)
    # A tool's result that ended the run is the scored answer itself.
    assert ends_on_scored_answer(
        trajectory_from_trace(_transcript(), _export_call(), SCHEMAS, ended_on_tool=True), "{}"
    )


# ── The row is one the trainer accepts ──────────────────────────────────────


def test_a_trajectory_is_a_row_the_trainer_accepts(tmp_path):
    trainer = _trainer_data()
    rows = [
        trajectory_from_trace(_transcript(), "The bundle.", SCHEMAS).row(),
        trajectory_from_trace(_transcript(), _export_call(), SCHEMAS, ended_on_tool=True).row(),
    ]
    path = tmp_path / "train.jsonl"
    path.write_bytes(training_data.to_jsonl(rows))
    assert trainer.read_rows(path, "sft") == rows
    assert trainer.rows_kind(rows, "sft") == training_data.TRAJECTORY == "trajectory"
    assert trainer.ROWS_KINDS == (training_data.SINGLE_TURN, training_data.TRAJECTORY)


def _call(call_id: str, name: str = "lookup") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def _conversation() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
        {"role": "assistant", "content": "", "tool_calls": [_call("c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "r"},
        {"role": "assistant", "content": "a"},
    ]


def _reuse_an_id_in_a_later_turn(messages: list[dict[str, Any]]) -> None:
    messages[3]["tool_calls"][0]["id"] = messages[4]["tool_call_id"] = "c1"


def _twice_the_id_in_a_turn(messages: list[dict[str, Any]]) -> None:
    messages[1]["tool_calls"].append(_call("c1"))
    messages.insert(3, {"role": "tool", "tool_call_id": "c1", "content": "r"})


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        pytest.param(lambda m: None, False, id="a-whole-run"),
        pytest.param(lambda m: m.__delitem__(slice(4, None)), False, id="ends-on-a-call"),
        pytest.param(_reuse_an_id_in_a_later_turn, False, id="id-reused-in-a-later-turn"),
        pytest.param(lambda m: m.pop(2), True, id="call-without-result"),
        pytest.param(lambda m: m[2].update(tool_call_id="c7"), True, id="result-of-no-call"),
        pytest.param(_twice_the_id_in_a_turn, True, id="id-twice-in-a-turn"),
        pytest.param(lambda m: m[1]["tool_calls"][0]["function"].update(name="other"), True, id="tool-not-offered"),
        pytest.param(lambda m: m.pop(), True, id="ends-on-a-result"),
        pytest.param(lambda m: m.insert(2, {"role": "user", "content": "wait"}), True, id="message-before-the-result"),
    ],
)
def test_the_platform_and_the_trainer_refuse_the_same_conversations(change, refused):
    """A trajectory the platform stores is never one the trainer fails the job on."""
    trainer = _trainer_data()
    tools = [{"type": "function", "function": {"name": "lookup", "description": "", "parameters": LOOKUP}}]
    messages = _conversation()
    change(messages)
    assert pairing_problem(messages, tools) is refused
    if refused:
        with pytest.raises(trainer.DataError):
            trainer.check_trajectory({"messages": messages, "tools": tools}, "row")
    else:
        trainer.check_trajectory({"messages": messages, "tools": tools}, "row")


# ── The trace keeps the tool schemas when asked ─────────────────────────────


def _open_trace() -> dict[str, Any]:
    return {
        "trace": None,
        "generation": None,
        "client": None,
        "parent_ctx": None,
        "metadata": {},
        "input_data": {"agent": "Extractor"},
        "local_input": {"agent": "Extractor"},
        "local_spans": [],
        "local_trace_id": uuid.uuid4(),
        "local_source": "agent-chat",
        "local_name": "agent-chat:extractor",
        "local_started_at": datetime.now(UTC),
        "local_metadata": {},
        "local_tags": [],
    }


def _run_two_calls(root: dict[str, Any], tools: list[ToolDefinition]) -> Any:
    """Two model calls, the second offered one more tool; what the closed trace stores as its input."""
    iteration = lft.start_iteration_span(iteration=1, parent_ctx=root)
    for offered in (tools[:1], tools):
        generation = lft.start_llm_generation(iteration, model="m", tools=offered)
        lft.end_generation(generation, output="ok", usage={"input_tokens": 1, "output_tokens": 1}, model="m")
    lft.end_span(iteration, output="done")
    with patch("app.services.tracing.dispatcher.submit_trace_for_flush") as submit:
        lft.end_trace(root, output="done", usage={"input_tokens": 2, "output_tokens": 2}, model="m")
    trace, _spans = submit.call_args.args
    return trace.input


def test_a_trace_keeps_the_tool_schemas_only_when_asked():
    tools = [
        ToolDefinition(name=schema["name"], description=schema["description"], input_schema=schema["parameters"])
        for schema in SCHEMAS
    ]
    assert lft.TOOL_SCHEMAS_KEY not in _run_two_calls(_open_trace(), tools)

    asked = _open_trace()
    lft.keep_tool_schemas(asked)
    stored = _run_two_calls(asked, tools)
    # Each tool once, in the order the run was first offered it, beside the trace's own input.
    assert stored["agent"] == "Extractor"
    assert stored[lft.TOOL_SCHEMAS_KEY] == SCHEMAS
    # What the trace kept is what a trajectory renders the tools from.
    trajectory = trajectory_from_trace(_transcript(), "The bundle.", stored[lft.TOOL_SCHEMAS_KEY])
    assert [tool["function"]["name"] for tool in trajectory.tools] == ["lookup", "export"]


def test_the_turn_an_evaluation_scores_asks_its_trace_to_keep_the_tool_schemas():
    """Without it no evaluation run gives a trajectory: the trace would hold tool names only."""
    source = (REPO / "backend" / "app" / "services" / "agent_chat.py").read_text(encoding="utf-8")
    asks = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "evaluation_mode"
        and any(
            isinstance(call, ast.Call) and getattr(call.func, "id", None) == "keep_tool_schemas"
            for statement in node.body
            for call in ast.walk(statement)
        )
    ]
    assert len(asks) == 1


def test_the_run_ending_tool_is_marked_under_the_key_the_reader_looks_for():
    """One spelling: the loop writes the key a trajectory reads the run's ending from."""
    from app.tools import agent_loop

    assert agent_loop._LF_FINAL_LLM_CALL_SKIPPED_KEY is lft.FINAL_LLM_CALL_SKIPPED_KEY
    assert trajectories.FINAL_LLM_CALL_SKIPPED_KEY is lft.FINAL_LLM_CALL_SKIPPED_KEY


# ── A job's rows ────────────────────────────────────────────────────────────


def _entry(prompt: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), input_prompt=prompt, expected_answer="expected", position=0)


def _sft_job(entries: list[SimpleNamespace], trajectory_ids: dict[str, str] | None) -> TrainingJob:
    return TrainingJob(
        id=uuid.uuid4(),
        name="j",
        status="draft",
        method="sft",
        base_model="m",
        system_prompt="Be brief.",
        dataset_family="PROSE",
        train_entry_ids=[str(e.id) for e in entries],
        eval_entry_ids=[str(e.id) for e in entries],
        trajectory_ids=trajectory_ids,
        hyperparameters={},
        progress={},
        log_tail=[],
    )


async def test_a_job_writes_the_stored_run_of_an_entry_that_holds_one(monkeypatch):
    with_run, plain = _entry("With a run"), _entry("Plain")
    run = trajectory_from_trace(_transcript(), "The bundle.", SCHEMAS).row()
    trajectory_id = str(uuid.uuid4())
    stored = {trajectory_id: run}

    async def entries(_db: Any, _ids: list[str]) -> list[SimpleNamespace]:
        return [with_run, plain]

    async def rows(_db: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
        assert ids == [trajectory_id]
        return dict(stored)

    monkeypatch.setattr(training_data, "_entries", entries)
    monkeypatch.setattr(training_data, "trajectory_rows", rows)
    job = _sft_job([with_run, plain], {str(with_run.id): trajectory_id})

    train = await training_data.build_rows(None, job, "train")  # type: ignore[arg-type]
    # The run as it was, its own system prompt included; the other entry its single-turn row.
    assert train == [run, training_data.sft_row("Be brief.", "PROSE", plain)]  # type: ignore[arg-type]
    held_out = await training_data.build_rows(None, job, "eval")  # type: ignore[arg-type]
    assert held_out[0] == {"id": str(with_run.id), **run}

    assert training_data.rows_kind(job) == "trajectory"
    served = job_service.serialize_job(job)
    assert (served["rows_kind"], served["trajectory_rows"]) == ("trajectory", 1)
    assert training_data.rows_kind(_sft_job([plain], None)) == "single_turn"

    # A trajectory deleted since never becomes the entry's single-turn row: another task.
    stored.clear()
    with pytest.raises(training_data.TrainingDataError, match="no longer stored"):
        await training_data.build_rows(None, job, "train")  # type: ignore[arg-type]


async def test_a_job_of_trajectory_rows_is_not_scored_by_asking_the_bare_model():
    # The one rule the REST routes, the agent tools and the flow nodes share
    # (services/evaluation/training/jobs.py); the routes answer its refusal 422.
    from app.api.v1.evaluation_training import _service_error
    from app.services.evaluation.training import jobs as job_service

    entry = _entry("With a run")
    job = _sft_job([entry], {str(entry.id): str(uuid.uuid4())})
    with pytest.raises(job_service.TrainingJobInvalidError, match="without tools") as refused:
        await job_service.set_held_out_scoring(None, job, uuid.uuid4())  # type: ignore[arg-type]
    assert _service_error(refused.value).status_code == 422
    # Clearing the evaluation stays possible.
    await job_service.set_held_out_scoring(None, job, None)  # type: ignore[arg-type]
    assert job.evaluation_id is None


def test_a_minimum_is_set_on_the_judge_score_or_on_a_quality_metric_where_higher_is_better():
    assert trajectories.check_metric(None) is None
    assert trajectories.check_metric("  ") is None
    with pytest.raises(trajectories.TrajectoryBuildError, match="not a quality metric"):
        trajectories.check_metric("not_a_metric_of_the_registry")


def test_the_routes_are_for_administrators_and_building_needs_the_agentic_licence():
    from app.main import application
    from fastapi.routing import APIRoute

    routes = {r.path: r for r in application.routes if isinstance(r, APIRoute) and "evaluation-training" in r.path}
    dependencies = {
        path: {getattr(d.call, "__name__", "") for d in route.dependant.dependencies} for path, route in routes.items()
    }
    preview = dependencies["/api/v1/evaluation-training/trajectories/preview"]
    build = dependencies["/api/v1/evaluation-training/trajectories/datasets"]
    summary = dependencies["/api/v1/evaluation-training/datasets/{dataset_id}/trajectories"]
    assert all("require_admin" in deps for deps in (preview, build, summary))
    assert "require_agentic_ai" in build


# ── From evaluation runs to a job's rows, on PostgreSQL ─────────────────────


def _span(trace_id: uuid.UUID, position: int, kind: str, span_type: str, **fields: Any) -> Any:
    from app.models.llm_trace import LLMSpan

    metadata = {"observation_kind": kind, **fields.pop("metadata", {})}
    return LLMSpan(
        trace_id=trace_id,
        type=span_type,
        name=kind,
        position=position,
        metadata_json=metadata,
        started_at=datetime.now(UTC),
        **fields,
    )


@pytest.mark.integration
async def test_the_runs_that_scored_well_become_a_dataset_a_job_trains_on():
    import app.models  # noqa: F401 - register model metadata
    from app.models.agent import Agent
    from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
    from app.models.dataset_trajectory import DatasetTrajectory
    from app.models.dataset_version import DatasetVersionEntry
    from app.models.evaluation import (Evaluation, EvaluationResult,
                                       EvaluationResultTrace, EvaluationRun)
    from app.models.llm_trace import LLMTrace
    from app.models.user import User
    from app.services.evaluation.dataset_versioning import bump_version
    from sqlalchemy import select
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with (
        scratch_database("trainingtrajectories", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as s,
    ):
        admin = User(email="a@x.io", full_name="Admin", hashed_password="x", role="admin")
        s.add(admin)
        await s.flush()
        agent = Agent(user_id=admin.id, name="Extractor")
        pool_evaluation = Evaluation(name="Training pool", family="PROSE", user_id=admin.id)
        test_evaluation = Evaluation(name="Mini Golden", family="PROSE", user_id=admin.id)
        pool, golden = Dataset(name="Pool", family="PROSE"), Dataset(name="Golden", family="PROSE")
        s.add_all([agent, pool_evaluation, test_evaluation, pool, golden])
        await s.flush()
        s.add_all(
            [
                EvaluationDataset(evaluation_id=pool_evaluation.id, dataset_id=pool.id, position=0),
                EvaluationDataset(evaluation_id=test_evaluation.id, dataset_id=golden.id, position=0),
            ]
        )
        prompts = ["Report one", "Report two", "Report three", "Report four", "Report  five", "Report six"]
        s.add_all(
            DatasetEntry(dataset_id=pool.id, position=i, input_prompt=prompt, expected_answer=f"gold {i}")
            for i, prompt in enumerate(prompts)
        )
        # The test set holds a copy of one pool entry, spaced differently.
        s.add(DatasetEntry(dataset_id=golden.id, position=0, input_prompt="Report five", expected_answer="gold"))
        await s.flush()
        version = await bump_version(s, pool)
        await bump_version(s, golden)
        frozen = {
            e.input_prompt: e
            for e in (
                await s.execute(select(DatasetVersionEntry).where(DatasetVersionEntry.version_id == version.id))
            ).scalars()
        }
        runs = [
            EvaluationRun(
                evaluation_id=pool_evaluation.id,
                agent_id=agent.id,
                model_id=model,
                status="completed",
                trigger_reason="manual",
            )
            for model in ("first-model", "second-model")
        ]
        s.add_all(runs)
        await s.flush()

        async def result(
            run: EvaluationRun,
            prompt: str,
            score: float,
            *,
            answer: Any = "The bundle.",
            schemas: Any = SCHEMAS,
            ended_on_tool: bool = False,
            scored: str | None = None,
            **fields: Any,
        ) -> EvaluationResult:
            entry = frozen[prompt]
            row = EvaluationResult(
                run_id=run.id,
                entry_id=entry.entry_id,
                version_entry_id=entry.id,
                score=score,
                agent_output=scored if scored is not None else (answer if isinstance(answer, str) else "{}"),
                **fields,
            )
            trace = LLMTrace(
                source="agent-chat",
                name="agent-chat:extractor",
                started_at=datetime.now(UTC),
                input={"agent": "Extractor", **({lft.TOOL_SCHEMAS_KEY: schemas} if schemas else {})},
            )
            s.add_all([row, trace])
            await s.flush()
            s.add(EvaluationResultTrace(result_id=row.id, trace_id=trace.id, trace_role="agent", trace_order=1))
            # An earlier call of the run, then the one that ended it; a tool's own model call is not a turn.
            s.add_all(
                [
                    _span(
                        trace.id,
                        1,
                        lft.LLM_GENERATION_OBSERVATION_KIND,
                        "GENERATION",
                        input={"messages": _transcript()[:2]},
                        output={"content": "", "tool_calls": []},
                    ),
                    _span(
                        trace.id,
                        2,
                        lft.LLM_GENERATION_OBSERVATION_KIND,
                        "GENERATION",
                        input={"messages": _transcript(), "tools": OFFERED},
                        output=answer,
                    ),
                    _span(
                        trace.id,
                        3,
                        "tool",
                        "TOOL",
                        metadata={lft.FINAL_LLM_CALL_SKIPPED_KEY: True} if ended_on_tool else {},
                    ),
                    _span(trace.id, 4, "direct_generation", "GENERATION", input={"messages": []}, output="inner"),
                ]
            )
            return row

        kept_text = await result(runs[0], "Report one", 90)
        await result(runs[1], "Report one", 95, schemas=None)  # the best scored, but its trace kept no schema
        kept_tool = await result(runs[0], "Report two", 85, answer=_export_call(), ended_on_tool=True)
        await result(runs[1], "Report two", 80)
        await result(runs[0], "Report three", 40)
        await result(runs[0], "Report four", 99, scored="Answered by a callback.")
        await result(runs[0], "Report  five", 99)
        await result(runs[0], "Report six", 99, execution_anomaly_kind="platform_error")
        await s.commit()

        selection = await trajectories.collect(
            s, run_ids=[run.id for run in runs], min_score=80, excluded_evaluation_ids=[test_evaluation.id]
        )
        assert {c.result_id for c in selection.kept} == {kept_text.id, kept_tool.id}
        assert selection.skipped == {
            trajectories.ANSWER_NOT_SCORED: 1,
            trajectories.BELOW_MIN_SCORE: 1,
            trajectories.BETTER_FOR_SAME_PROMPT: 1,
            trajectories.EVALUATION_ENTRY: 1,
            trajectories.EXECUTION_ANOMALY: 1,
            trajectories.NO_TOOL_SCHEMAS: 1,
        }
        shown = trajectories.preview(selection)
        assert (shown["results"], shown["kept"], shown["family"], shown["judge_scored"]) == (8, 2, "PROSE", True)
        assert shown["tool_names"] == ["export", "lookup"]
        first = shown["trajectories"][0]
        assert first["skipped"] is None and first["agent_name"] == "Extractor" and first["assistant_turns"] == 2
        # The evaluation the runs come from scores every one of these entries.
        everything = await trajectories.collect(
            s, run_ids=[runs[0].id], min_score=80, excluded_evaluation_ids=[pool_evaluation.id]
        )
        assert set(everything.skipped) == {trajectories.EVALUATION_ENTRY} and not everything.kept
        with pytest.raises(trajectories.TrajectoryBuildError, match="No trajectory"):
            await trajectories.build_dataset(
                s, everything, name="Empty", description=None, user_id=admin.id, metric_key=None
            )

        dataset = await trajectories.build_dataset(
            s, selection, name="Good runs", description=None, user_id=admin.id, metric_key=None
        )
        await s.commit()
        assert (dataset.family, dataset.current_version, dataset.user_id) == ("PROSE", 1, admin.id)
        entries = list((await s.execute(select(DatasetEntry).where(DatasetEntry.dataset_id == dataset.id))).scalars())
        assert {(e.input_prompt, e.expected_answer) for e in entries} == {
            ("Report one", "gold 0"),
            ("Report two", "gold 1"),
        }
        stored = list(
            (await s.execute(select(DatasetTrajectory).where(DatasetTrajectory.dataset_id == dataset.id))).scalars()
        )
        assert {t.entry_id for t in stored} == {e.id for e in entries}
        assert {t.source_result_id for t in stored} == {kept_text.id, kept_tool.id}
        assert {(t.score, t.model, t.agent_name) for t in stored} == {
            (90.0, "first-model", "Extractor"),
            (85.0, "first-model", "Extractor"),
        }
        assert await trajectories.dataset_trajectory_summary(s, dataset.id) == {
            "entries": 2,
            "trajectories": 2,
            "assistant_turns": 4,
            "tool_calls": 5,
            "tool_names": ["export", "lookup"],
            "longest_characters": max(t.characters for t in stored),
        }

        split = await training_data.freeze_split(s, dataset, 0.5, 42)
        assert sorted(split.trajectories) == sorted(split.train + split.eval) and len(split.trajectories) == 2
        assert (await training_data.freeze_split(s, dataset, 0.5, 42, "dpo")).trajectories == {}
        job = TrainingJob(
            name="Runs",
            status="draft",
            method="sft",
            base_model="m",
            dataset_id=dataset.id,
            dataset_version=split.dataset_version,
            dataset_family="PROSE",
            train_entry_ids=split.train,
            eval_entry_ids=split.eval,
            trajectory_ids=split.trajectories,
            hyperparameters={},
            progress={},
            log_tail=[],
        )
        trainer = _trainer_data()
        rows = [*await training_data.build_rows(s, job, "train"), *await training_data.build_rows(s, job, "eval")]
        assert len(rows) == 2 and all(row["tools"] and row["messages"][0]["role"] == "system" for row in rows)
        for row in rows:
            trainer.check_row(json.loads(json.dumps(row)), "sft", "row")
        # A dataset that holds no trajectory trains as before.
        assert (await training_data.freeze_split(s, pool, 0.5, 42)).trajectories == {}
        assert isinstance(selection.kept[0].trajectory, Trajectory)


async def test_a_format2_last_call_gives_the_whole_transcript():
    """#1535: the last call stores only what changed; the trajectory still sees every message."""
    from app.services.evaluation.training import trajectories
    from app.services.tracing import prompt_chain

    root = _open_trace()
    iteration = lft.start_iteration_span(iteration=1, parent_ctx=root)
    first = [{"role": "system", "content": "Extract."}, {"role": "user", "content": "the bundle"}]
    last = [*first, {"role": "assistant", "content": "looking"}, {"role": "user", "content": "go on"}]
    for sent in (first, last):
        gen = lft.start_llm_generation(iteration, model="m", messages=sent)
        lft.end_generation(gen, output="ok", usage={"input_tokens": 1, "output_tokens": 1}, model="m")
    lft.end_span(iteration, output="done")
    with patch("app.services.tracing.dispatcher.submit_trace_for_flush") as submit:
        lft.end_trace(root, output="done", usage={"input_tokens": 2, "output_tokens": 2}, model="m")
    trace, spans = submit.call_args.args
    call = [span for span in spans if span.name == "llm_call"][-1]
    assert prompt_chain.is_format2(call.input) and call.input["prior_message_count"] == 2

    async def span_inputs():
        return {str(span.id): span.input for span in spans}

    full = await trajectories.full_call_input(call.input, trace.input, str(call.id), span_inputs)
    assert full["messages"] == last

    async def without_first():
        return {str(call.id): call.input}

    with pytest.raises(trajectories.NoTrajectoryError):
        await trajectories.full_call_input(call.input, trace.input, str(call.id), without_first)
