"""Fine-tuning (#3428): configuration, data, component state, event ingestion, routes.

Pure tests: the database is a small fake that records what is added, so the
contract of each piece is pinned without Postgres.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from app.models.training import (TrainingComponent, TrainingJob,
                                 TrainingJobMetric)
from app.services.evaluation.training import component as components
from app.services.evaluation.training import jobs as job_service
from app.services.evaluation.training.config import (HYPERPARAMETERS,
                                                     TrainingConfigError,
                                                     check_base_model,
                                                     check_target_modules,
                                                     check_target_parameters,
                                                     resolve_hyperparameters,
                                                     trainer_config)
from app.services.evaluation.training.data import (dpo_row, sft_row,
                                                   split_entries, target_text,
                                                   to_jsonl)
from sqlalchemy import select as sa_select

REPO = Path(__file__).resolve().parents[2]


def _trainer_module(name: str) -> Any:
    path = REPO / "apps" / "trainer" / "src" / "xtm_one_trainer" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_trainer_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Registered first: a dataclass resolves its module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ── Configuration ──────────────────────────────────────────────────────────


def test_the_platform_and_the_trainer_check_the_same_hyperparameters():
    trainer = _trainer_module("config")
    assert trainer.HYPERPARAMETERS == HYPERPARAMETERS
    assert trainer.SCHEDULERS == ("linear", "cosine", "constant", "constant_with_warmup")
    assert set(trainer.METHODS) == {"sft", "dpo"}
    assert set(trainer.ADAPTERS) == {"lora", "qlora"}


def test_a_job_config_is_one_the_trainer_accepts():
    trainer = _trainer_module("config")
    job = SimpleNamespace(
        method="dpo",
        base_model="Qwen/Qwen3-8B",
        adapter="qlora",
        lr_scheduler_type="linear",
        lora_target_modules=["q_proj", "v_proj"],
        hyperparameters=resolve_hyperparameters({"lora_r": 8}),
        lora_target_parameters=["mlp.experts.gate_up_proj"],
        trust_remote_code=True,
    )
    parsed = trainer.parse_config({"job_id": "j", **trainer_config(job)})
    assert parsed.hyperparameters["lora_r"] == 8
    assert parsed.lora_target_modules == ["q_proj", "v_proj"]
    assert parsed.lora_target_parameters == ["mlp.experts.gate_up_proj"]
    assert parsed.trust_remote_code is True
    # A job saved before these fields existed sends the trainer's own defaults.
    legacy = SimpleNamespace(**{**vars(job), "lora_target_parameters": None, "trust_remote_code": False})
    parsed = trainer.parse_config({"job_id": "j", **trainer_config(legacy)})
    assert parsed.lora_target_parameters is None and parsed.trust_remote_code is False


@pytest.mark.parametrize(
    "raw, message",
    [({"lora_r": 0}, "lora_r"), ({"learning_rate": "x"}, "number"), ({"bogus": 1}, "Unknown")],
)
def test_a_bad_hyperparameter_is_refused_by_name(raw, message):
    with pytest.raises(TrainingConfigError, match=message):
        resolve_hyperparameters(raw)


def test_base_model_and_target_modules_are_checked():
    assert check_base_model(" meta-llama/Llama-3.1-8B ") == "meta-llama/Llama-3.1-8B"
    with pytest.raises(TrainingConfigError):
        check_base_model("two words")
    assert check_target_modules(None) == "all-linear"
    assert check_target_modules([" q_proj "]) == ["q_proj"]
    with pytest.raises(TrainingConfigError):
        check_target_modules([])
    assert check_target_parameters(None) is None
    assert check_target_parameters([]) is None
    assert check_target_parameters([" mlp.experts.down_proj "]) == ["mlp.experts.down_proj"]
    for bad in (["two words"], [""], "mlp.experts", [1]):
        with pytest.raises(TrainingConfigError):
            check_target_parameters(bad)


# ── Data ───────────────────────────────────────────────────────────────────


def test_the_split_is_seeded_stable_and_keeps_a_training_entry():
    ids = [str(uuid.UUID(int=i)) for i in range(20)]
    train, held = split_entries(ids, 0.25, 7)
    assert len(held) == 5 and len(train) == 15 and not set(train) & set(held)
    assert split_entries(list(reversed(ids)), 0.25, 7) == (train, held)
    assert split_entries(ids, 0.25, 8)[1] != held
    assert split_entries(ids[:1], 0.5, 7) == (ids[:1], [])


def test_json_answers_are_learnt_in_one_spelling():
    bundle = '{"type": "bundle",  "objects": [{"type": "malware", "name": "X"}]}'
    assert target_text("STIX_BUNDLE", bundle) == '{"objects":[{"name":"X","type":"malware"}],"type":"bundle"}'
    assert target_text("STRUCTURED_JSON", "not json") == "not json"
    assert target_text("PROSE", '{"a": 1}') == '{"a": 1}'


def test_sft_and_dpo_rows_have_the_trainer_shapes(tmp_path):
    entry = SimpleNamespace(input_prompt="Extract STIX", expected_answer='{"type":"bundle","objects":[]}')
    sft = sft_row("You are a CTI analyst.", "STIX_BUNDLE", entry)
    dpo = dpo_row(None, "STIX_BUNDLE", entry, "I cannot")
    data = _trainer_module("data")
    path = tmp_path / "rows.jsonl"
    path.write_bytes(to_jsonl([sft]))
    assert data.read_rows(path, "sft") == [sft]
    path.write_bytes(to_jsonl([dpo]))
    assert data.read_rows(path, "dpo") == [dpo]
    assert [m["role"] for m in sft["messages"]] == ["system", "user", "assistant"]


# ── Component ──────────────────────────────────────────────────────────────


def _component(**over: Any) -> TrainingComponent:
    base: dict[str, Any] = {
        "runner_id": uuid.uuid4(),
        "docker_version": "28.0",
        "installed_version": "1.2.0",
        "installing_version": None,
        "last_install_error": None,
        "running_job_id": None,
        "auto_update": True,
        "last_install_requested_at": None,
        "reported_at": datetime.now(UTC),
    }
    base.update(over)
    return TrainingComponent(**base)


RELEASE = components.TrainerRelease(image="docker.io/xtmone/trainer", version="1.3.0", digest=None, min_version="1.2.0")


@pytest.mark.parametrize(
    "over, state",
    [
        ({"installed_version": "1.3.0"}, "up_to_date"),
        ({}, "update_available"),
        ({"installed_version": "1.1.0"}, "below_minimum"),
        ({"installed_version": None}, "not_installed"),
        ({"installed_version": None, "last_install_error": "boom"}, "failed"),
        ({"installing_version": "1.3.0"}, "installing"),
        ({"docker_version": None}, "no_docker"),
        ({"reported_at": None}, "unknown"),
    ],
)
def test_component_state(over, state):
    assert components.component_state(_component(**over), RELEASE) == state


def test_auto_update_waits_for_the_job_the_lease_and_the_failure_backoff():
    now = datetime.now(UTC)
    assert components._due_for_auto_update(_component(), RELEASE, now)
    assert not components._due_for_auto_update(_component(installed_version="1.3.0"), RELEASE, now)
    assert not components._due_for_auto_update(_component(running_job_id=uuid.uuid4()), RELEASE, now)
    assert not components._due_for_auto_update(_component(auto_update=False), RELEASE, now)
    recent = now - timedelta(minutes=5)
    assert not components._due_for_auto_update(
        _component(installing_version="1.3.0", last_install_requested_at=recent), RELEASE, now
    )
    assert components._due_for_auto_update(
        _component(installing_version="1.3.0", last_install_requested_at=now - timedelta(hours=1)), RELEASE, now
    )
    assert not components._due_for_auto_update(
        _component(last_install_error="preflight", last_install_requested_at=now - timedelta(hours=1)), RELEASE, now
    )


async def test_a_rollback_turns_auto_update_off_so_the_sweep_does_not_undo_it(monkeypatch):
    component = _component(installed_version="1.3.0")
    sent: list[dict[str, Any]] = []

    async def dispatch(_runner: Any, payload: dict[str, Any], _user: Any) -> str:
        sent.append(payload)
        return "cmd"

    async def found(_db: Any, _runner_id: Any) -> TrainingComponent:
        return component

    monkeypatch.setattr(components, "dispatch", dispatch)
    monkeypatch.setattr(components, "get_or_create_component", found)
    assert await components.request_rollback(None, SimpleNamespace(id=component.runner_id), None) == "cmd"  # type: ignore[arg-type]
    assert sent == [{"action": "rollback"}]
    assert not components._due_for_auto_update(component, RELEASE, datetime.now(UTC))


def test_the_expected_release_defaults_to_the_platform_version(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "trainer_version", "")
    monkeypatch.setattr(settings, "trainer_release_version", "")
    monkeypatch.setattr(settings, "app_version", "1.261202.4")
    monkeypatch.setattr(settings, "trainer_min_version", "")
    release = components.expected_release()
    assert release.version == "1.261202.4" and release.min_version == "1.261202.4"


@pytest.mark.parametrize(
    ("trainer_version", "expected"),
    [
        # docker-compose.yml forwards TRAINER_VERSION empty when .env leaves it unset
        ("", "1.261130.812"),
        ("  ", "1.261130.812"),
        # an operator's own version still wins
        ("1.261201.4", "1.261201.4"),
    ],
    ids=["empty", "blank", "operator-set"],
)
def test_the_release_trainer_wins_over_the_platform_version_and_yields_to_the_operator(
    monkeypatch, trainer_version, expected
):
    from app.core.config import settings

    monkeypatch.setattr(settings, "trainer_version", trainer_version)
    monkeypatch.setattr(settings, "trainer_release_version", "1.261130.812")
    monkeypatch.setattr(settings, "app_version", "1.261203.0-dev.abc1234")
    monkeypatch.setattr(settings, "trainer_min_version", "")
    release = components.expected_release()
    assert release.version == expected and release.min_version == expected


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.worker"])
def test_the_images_bake_the_release_trainer_version_in(dockerfile):
    # The release workflow passes the trainer it built or reused as the
    # TRAINER_RELEASE_VERSION build argument; the API and the worker (auto-update
    # sweep) must both read it.
    text = (REPO / dockerfile).read_text(encoding="utf-8")
    assert "\nARG TRAINER_RELEASE_VERSION=\n" in text
    assert "\nENV TRAINER_RELEASE_VERSION=$TRAINER_RELEASE_VERSION\n" in text


class _ComposeLoader(yaml.SafeLoader):
    """Reads the ``!reset`` / ``!override`` tags of the compose overrides as plain values."""


def _untagged(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    assert isinstance(node, yaml.MappingNode)
    return loader.construct_mapping(node, deep=True)


_ComposeLoader.add_multi_constructor("!", _untagged)


def _environment_keys(environment: Any) -> set[str]:
    if isinstance(environment, dict):
        return set(environment)
    return {entry.split("=", 1)[0] for entry in environment or []}


@pytest.mark.parametrize("compose", sorted(path.name for path in REPO.glob("docker-compose*.yml")))
def test_compose_does_not_forward_the_release_trainer_version(compose: str) -> None:
    # An environment entry replaces the image's ENV: forwarded from an unset
    # variable, it would erase the version the release baked in.
    text = (REPO / compose).read_text(encoding="utf-8")
    services = yaml.load(text, Loader=_ComposeLoader).get("services") or {}  # noqa: S506 - SafeLoader subclass
    assert services
    forwarding = sorted(
        name
        for name, service in services.items()
        if "TRAINER_RELEASE_VERSION" in _environment_keys((service or {}).get("environment"))
    )
    assert forwarding == []


# ── Event ingestion ────────────────────────────────────────────────────────


class FakeDb:
    def __init__(self, objects: dict[Any, Any] | None = None):
        self.added: list[Any] = []
        self.objects = objects or {}

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def get(self, _model: Any, key: Any) -> Any:
        return self.objects.get(key)


def _job(status: str = "queued") -> TrainingJob:
    return TrainingJob(
        id=uuid.uuid4(),
        name="j",
        status=status,
        method="sft",
        base_model="m",
        runner_id=uuid.uuid4(),
        progress={},
        log_tail=[],
    )


def _event(event_type: str, **fields: Any) -> dict[str, Any]:
    trainer_events = _trainer_module("events")
    return json.loads(trainer_events.format_event(event_type, **fields)[len(trainer_events.EVENT_PREFIX) :])


async def test_a_report_runs_the_job_and_stores_its_metrics_and_gpus():
    job = _job()
    component = _component(runner_id=job.runner_id)
    db = FakeDb({job.runner_id: component})
    await job_service.ingest_report(
        db,
        job,
        {
            "status": "running",
            "events": [
                _event("started", version="1.3.0"),
                _event("phase", phase="training", total_steps=200),
                _event(
                    "metric",
                    kind="train",
                    step=10,
                    total_steps=200,
                    percentage=5.0,
                    epoch=0.1,
                    values={"loss": 1.5, "lr": 2e-4, "grad_norm": 0.7},
                ),
                _event("metric", kind="eval", step=10, values={"eval_loss": 1.4}),
                _event("gpu", gpus=[{"index": 0, "name": "GB10", "utilization_pct": 97}]),
            ],
            "log_lines": ["loading shards"],
        },
    )
    assert job.status == "running" and job.trainer_version == "1.3.0" and job.phase == "training"
    assert job.progress["loss"] == 1.5 and job.progress["eval_loss"] == 1.4 and job.progress["step"] == 10
    assert job.latest_gpus[0]["utilization_pct"] == 97
    assert job.log_tail == ["loading shards"]
    assert component.running_job_id == job.id
    metrics = [a for a in db.added if isinstance(a, TrainingJobMetric)]
    assert [m.kind for m in metrics] == ["train", "eval", "gpu"]
    assert metrics[0].data["values"]["grad_norm"] == 0.7


class _CommitDb(FakeDb):
    def __init__(self, objects: dict[Any, Any], job: TrainingJob):
        super().__init__(objects)
        self.job = job
        self.committed: list[str] = []

    async def commit(self) -> None:
        self.committed.append(self.job.status)

    async def scalar(self, _query: Any) -> Any:
        return None


def _startable(monkeypatch, dispatch: Any) -> tuple[TrainingJob, _CommitDb]:
    job = _job("draft")
    job.train_rows = 10
    # FakeDb answers by key only: the runner stands for its trainer component too.
    runner = SimpleNamespace(id=job.runner_id, name="dgx", installed_version="1.3.0")
    db = _CommitDb({job.runner_id: runner}, job)
    monkeypatch.setattr(job_service, "is_runner_online", lambda _runner: True)
    monkeypatch.setattr(job_service, "can_start_jobs", lambda _component: None)
    monkeypatch.setattr(job_service, "trainer_config", lambda _job: {})
    monkeypatch.setattr(job_service, "dispatch", dispatch)
    return job, db


async def test_a_start_commits_the_queued_job_before_the_runner_can_receive_it(monkeypatch):
    seen: list[list[str]] = []

    async def dispatch(_runner: Any, _payload: Any, _user: Any) -> str:
        seen.append(list(db.committed))
        return str(uuid.uuid4())

    job, db = _startable(monkeypatch, dispatch)
    await job_service.start_job(db, job, None)  # type: ignore[arg-type]
    assert seen == [["queued"]]
    assert job.status == "queued" and job.start_command_id is not None


async def test_a_start_the_runner_cannot_receive_puts_the_job_back_to_draft(monkeypatch):
    async def dispatch(_runner: Any, _payload: Any, _user: Any) -> str:
        raise RuntimeError("runner gone")

    job, db = _startable(monkeypatch, dispatch)
    with pytest.raises(job_service.TrainingJobError, match="runner gone"):
        await job_service.start_job(db, job, None)  # type: ignore[arg-type]
    assert db.committed == ["queued", "draft"] and job.status == "draft" and job.started_at is None


async def test_the_summary_closes_the_progress_and_keeps_the_last_step_loss():
    job = _job("running")
    db = FakeDb({job.runner_id: _component(runner_id=job.runner_id)})
    await job_service.ingest_report(
        db,
        job,
        {
            "events": [
                _event("metric", kind="train", step=40, total_steps=42, percentage=95.2, values={"loss": 1.04}),
                _event(
                    "metric",
                    kind="summary",
                    step=42,
                    total_steps=42,
                    percentage=100.0,
                    elapsed_s=27.0,
                    throughput_tokens_s=3344.0,
                    values={"train_loss": 1.41},
                ),
            ]
        },
    )
    assert job.progress["step"] == 42 and job.progress["percentage"] == 100.0
    assert job.progress["elapsed_s"] == 27.0 and job.progress["throughput_tokens_s"] == 3344.0
    assert job.progress["loss"] == 1.04


async def test_the_artifact_keeps_what_the_adapter_trains():
    job = _job("running")
    db = FakeDb({job.runner_id: _component(runner_id=job.runner_id)})
    await job_service.ingest_report(
        db,
        job,
        {
            "events": [
                _event(
                    "artifact",
                    kind="lora_adapter",
                    path="/srv/jobs/j/output/adapter",
                    size_bytes=10,
                    base_model="Qwen/Qwen4-35B-A3B-FP8",
                    lora_target_modules="all-linear",
                    lora_target_parameters=["mlp.experts.gate_up_proj"],
                    moe_lora_3d=True,
                    unexpected="x",
                ),
            ]
        },
    )
    assert job.artifact == {
        "kind": "lora_adapter",
        "path": "/srv/jobs/j/output/adapter",
        "size_bytes": 10,
        "base_model": "Qwen/Qwen4-35B-A3B-FP8",
        "lora_target_modules": "all-linear",
        "lora_target_parameters": ["mlp.experts.gate_up_proj"],
        "moe_lora_3d": True,
    }


async def test_a_failed_end_keeps_the_log_tail_as_the_error_and_frees_the_runner():
    job = _job("running")
    component = _component(runner_id=job.runner_id, running_job_id=job.id)
    db = FakeDb({job.runner_id: component})
    await job_service.ingest_report(db, job, {"log_lines": ["CUDA out of memory"], "status": "failed", "exit_code": 1})
    assert job.status == "failed" and "CUDA out of memory" in job.error and job.exit_code == 1
    assert job.finished_at is not None and component.running_job_id is None


async def test_the_trainer_error_wins_and_late_reports_are_ignored():
    job = _job("running")
    db = FakeDb()
    await job_service.ingest_report(
        db,
        job,
        {
            "events": [_event("finished", status="failed", error="ValueError: bad row")],
            "status": "failed",
        },
    )
    assert job.error == "ValueError: bad row"
    await job_service.ingest_report(db, job, {"status": "running", "log_lines": ["late"]})
    assert job.status == "failed" and "late" not in (job.log_tail or [])


async def test_the_log_tail_is_bounded():
    job = _job("running")
    await job_service.ingest_report(FakeDb(), job, {"log_lines": [f"l{i}" for i in range(1000)]})
    assert len(job.log_tail) == job_service.LOG_TAIL_LINES and job.log_tail[-1] == "l999"


async def test_a_job_its_runner_went_silent_on_fails():
    job = _job("running")
    job.last_event_at = datetime.now(UTC) - timedelta(hours=2)
    assert await job_service.reconcile(FakeDb(), job)
    assert job.status == "failed" and "sent nothing" in job.error


async def test_a_queued_job_whose_start_command_failed_fails_with_its_error():
    job = _job("queued")
    job.start_command_id = uuid.uuid4()
    job.last_event_at = datetime.now(UTC)
    command = SimpleNamespace(status="failed", error="training start: no trainer is installed")
    assert await job_service.reconcile(FakeDb({job.start_command_id: command}), job)
    assert job.status == "failed" and "no trainer" in job.error


# ── Routes ─────────────────────────────────────────────────────────────────


def test_the_routes_are_behind_the_evaluation_flag_and_the_runner_credential():
    from app.main import application
    from fastapi.routing import APIRoute

    routes = {r.path: r for r in application.routes if isinstance(r, APIRoute) and "training" in r.path}
    assert "/api/v1/evaluation-training/jobs" in routes
    assert "/api/v1/runners/training/jobs/{job_id}/events" in routes
    for path, route in routes.items():
        deps = {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
        if path.startswith("/api/v1/runners/training"):
            assert "get_current_runner" in deps, path
        else:
            assert "require_admin" in deps, path


def test_training_is_a_runner_capability_with_its_own_command_kind():
    from app.models.runner import COMMAND_KIND_CAPABILITY, RUNNER_CAPABILITIES

    assert "training" in RUNNER_CAPABILITIES
    assert COMMAND_KIND_CAPABILITY["training"] == "training"


# ── Scoring the trained model on its held-out entries (#3873) ─────────────


@pytest.mark.parametrize(
    "pairs, name",
    [
        ([(80, 60), (70, 55)], "much_better"),
        ([(62, 58), (60, 55)], "better"),
        ([(60, 59), (60, 61)], "similar"),
        ([(50, 60), (55, 58)], "worse"),
        # Some entries much better, as many much worse: the mean (0) would hide it.
        ([(90, 50), (10, 50), (60, 60), (60, 60)], "chaotic"),
    ],
)
def test_the_verdict_reads_the_change_entry_by_entry(pairs, name):
    from app.services.evaluation.training.held_out import verdict

    assert verdict(pairs)["verdict"] == name


def test_the_verdict_counts_what_moved_and_needs_an_entry():
    from app.services.evaluation.training.held_out import verdict

    assert verdict([(90, 50), (10, 50), (61, 60)]) == {
        "verdict": "chaotic",
        "mean_delta": 0.33,
        "entries": 3,
        "improved": 2,
        "regressed": 1,
        "swings_up": 1,
        "swings_down": 1,
    }
    assert verdict([]) is None


def _held_out_job(status: str = "running") -> TrainingJob:
    job = _job(status)
    job.evaluation_id = uuid.uuid4()
    job.eval_entry_ids = ["e1", "e2"]
    job.held_out_scoring = {"status": "waiting"}
    return job


def test_an_answer_is_kept_under_its_subject_and_entry_only_when_asked():
    from app.services.evaluation.training import held_out

    job = _held_out_job()
    held_out.record_answer(job, _event("answer", subject="fine_tuned", entry="e1", answer="A", cut=False))
    held_out.record_answer(job, _event("answer", subject="base", entry="e1", answer="x" * 300_000, cut=True))
    # Not a held-out entry, not a subject: dropped.
    held_out.record_answer(job, _event("answer", subject="fine_tuned", entry="nope", answer="A"))
    held_out.record_answer(job, _event("answer", subject="judge", entry="e2", answer="A"))
    assert job.held_out_answers["fine_tuned"] == {"e1": {"answer": "A", "cut": False}}
    assert len(job.held_out_answers["base"]["e1"]["answer"]) == held_out.MAX_ANSWER_CHARS
    assert job.held_out_answers["base"]["e1"]["cut"] is True
    unasked = _job()
    held_out.record_answer(unasked, _event("answer", subject="base", entry="e1", answer="A"))
    assert unasked.held_out_answers is None


def test_the_trainer_answers_the_held_out_entries_only_when_an_evaluation_waits():
    trainer = _trainer_module("config")
    job = SimpleNamespace(
        method="sft",
        base_model="m",
        adapter="lora",
        lr_scheduler_type="cosine",
        lora_target_modules="all-linear",
        lora_target_parameters=None,
        trust_remote_code=False,
        hyperparameters=resolve_hyperparameters({}),
        evaluation_id=uuid.uuid4(),
        eval_entry_ids=["e1"],
    )
    assert trainer.parse_config({"job_id": "j", **trainer_config(job)}).answer_held_out is True
    assert trainer_config(SimpleNamespace(**{**vars(job), "eval_entry_ids": []}))["answer_held_out"] is False
    assert trainer_config(SimpleNamespace(**{**vars(job), "evaluation_id": None}))["answer_held_out"] is False


async def test_a_completed_report_hands_the_answers_to_the_evaluation(monkeypatch):
    from app.services.evaluation.training import held_out

    job = _held_out_job()
    db = FakeDb({job.runner_id: _component(runner_id=job.runner_id)})
    seen: list[tuple[str, str | None]] = []

    async def fake_import(_db: Any, staged_job: TrainingJob, answer_error: str | None = None) -> bool:
        seen.append((staged_job.status, answer_error))
        return True

    monkeypatch.setattr(held_out, "import_held_out", fake_import)
    staged = await job_service.ingest_report(
        db,
        job,
        {
            "events": [
                _event("phase", phase="answering_held_out", entries=2),
                _event("answer", subject="fine_tuned", entry="e1", answer="A"),
            ]
        },
    )
    assert staged is False and job.held_out_answers["fine_tuned"]["e1"]["answer"] == "A"
    staged = await job_service.ingest_report(
        db,
        job,
        {
            "events": [_event("finished", status="completed", answer_error="CUDA out of memory")],
            "status": "completed",
            "final": True,
        },
    )
    assert staged is True and seen == [("completed", "CUDA out of memory")]


@pytest.mark.parametrize(
    "status, answers, error, reason",
    [
        (
            "failed",
            {"fine_tuned": {"e1": {"answer": "A"}}, "base": {"e1": {"answer": "B"}}},
            None,
            "The job did not complete.",
        ),
        ("completed", {"fine_tuned": {"e1": {"answer": "A"}}}, None, "The trainer sent no answers."),
        ("completed", None, "CUDA out of memory", "CUDA out of memory"),
    ],
)
async def test_a_job_that_ends_without_both_answer_sets_is_unanswered(status, answers, error, reason):
    from app.services.evaluation.training import held_out

    job = _held_out_job(status)
    job.held_out_answers = answers
    assert await held_out.import_held_out(FakeDb(), job, error) is False  # type: ignore[arg-type]
    assert job.held_out_scoring == {"status": "unanswered", "error": reason}


async def test_a_job_cancelled_offline_reads_unanswered():
    from app.services.evaluation.training import held_out

    job = _held_out_job("cancelled")
    summary = await held_out.summary(FakeDb(), job)  # type: ignore[arg-type]
    assert (summary["status"], summary["error"], summary["entries"]) == ("unanswered", "The job did not complete.", 2)
    assert await held_out.summary(FakeDb(), _job()) is None  # type: ignore[arg-type]


@pytest.mark.integration
async def test_the_held_out_answers_become_two_scored_runs_of_the_evaluation():
    """A job's answers, imported into the evaluation of its dataset, compared once scored."""
    import app.models  # noqa: F401 - register model metadata
    from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
    from app.models.evaluation import (EXTERNAL_KIND_IMPORTED_ANSWERS,
                                       Evaluation, EvaluationExternalSubject,
                                       EvaluationResult, EvaluationRun)
    from app.models.user import User
    from app.services.evaluation.training import held_out
    from app.services.evaluation.training.data import freeze_split
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with (
        scratch_database("trainheldout", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as s,
    ):
        admin = User(email="a@x.io", full_name="Admin", hashed_password="x", role="admin")
        s.add(admin)
        await s.flush()
        evaluation = Evaluation(name="STIX", family="PROSE", user_id=admin.id)
        dataset = Dataset(name="Reports", family="PROSE")
        s.add_all([evaluation, dataset])
        await s.flush()
        s.add(EvaluationDataset(evaluation_id=evaluation.id, dataset_id=dataset.id))
        s.add_all(
            DatasetEntry(dataset_id=dataset.id, position=i, input_prompt=f"Report {i}", expected_answer="a")
            for i in range(4)
        )
        await s.flush()
        split = await freeze_split(s, dataset, 0.5, 42)
        job = TrainingJob(
            name="STIX SFT",
            status="running",
            method="sft",
            base_model="Qwen/Qwen3-1.7B",
            dataset_id=dataset.id,
            dataset_version=split.dataset_version,
            train_entry_ids=split.train,
            eval_entry_ids=split.eval,
            train_rows=2,
            eval_rows=2,
            progress={},
            log_tail=[],
        )
        s.add(job)
        await s.flush()
        assert [e.id for e in await held_out.evaluations_for_dataset(s, dataset.id)] == [evaluation.id]
        await held_out.check_evaluation(s, evaluation.id, dataset.id)
        with pytest.raises(held_out.HeldOutError, match="does not score"):
            await held_out.check_evaluation(s, evaluation.id, uuid.uuid4())
        held_out.ask(job, evaluation.id)
        for entry in split.eval:
            for subject in held_out.SUBJECTS:
                held_out.record_answer(job, {"subject": subject, "entry": entry, "answer": f"{subject} {entry}"})
        job.status = "completed"
        assert await held_out.import_held_out(s, job) is True
        await s.commit()
        state = dict(job.held_out_scoring)
        runs = {key: await s.get(EvaluationRun, uuid.UUID(state[f"{key}_run_id"])) for key in held_out.SUBJECTS}
        subjects = (
            (
                await s.execute(
                    select_subjects := sa_select(EvaluationExternalSubject).where(
                        EvaluationExternalSubject.evaluation_id == evaluation.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert sorted(x.name for x in subjects) == ["STIX SFT · base", "STIX SFT · fine-tuned"]
        assert {x.kind for x in subjects} == {EXTERNAL_KIND_IMPORTED_ANSWERS}
        assert runs["base"].model_id == "Qwen/Qwen3-1.7B"
        assert runs["fine_tuned"].model_id == "Qwen/Qwen3-1.7B + STIX SFT"
        assert (runs["fine_tuned"].completed_entries, runs["fine_tuned"].total_entries) == (2, 4)
        scoring = await held_out.summary(s, job)
        assert scoring["status"] == "scoring" and scoring["evaluation_name"] == "STIX"

        # The rescore scores them: fine-tuned 80 and 70, base 50 and 60.
        for key, scores in (("fine_tuned", (80.0, 70.0)), ("base", (50.0, 60.0))):
            run = runs[key]
            results = (
                (
                    await s.execute(
                        sa_select(EvaluationResult)
                        .where(EvaluationResult.run_id == run.id)
                        .order_by(EvaluationResult.agent_output)
                    )
                )
                .scalars()
                .all()
            )
            for result, score in zip(results, scores, strict=True):
                result.score = score
            run.status, run.score = "completed", sum(scores) / 2
        await s.commit()
        scored = await held_out.summary(s, job)
        assert scored["status"] == "scored"
        assert scored["runs"]["fine_tuned"]["score"] == 75.0 and scored["runs"]["base"]["score"] == 55.0
        assert scored["comparison"]["verdict"] == "much_better"
        assert scored["comparison"]["mean_delta"] == 20.0

        # A second job with the same name reuses the two subjects.
        again = TrainingJob(
            name="STIX SFT",
            status="completed",
            method="sft",
            base_model="m",
            dataset_id=dataset.id,
            eval_entry_ids=split.eval,
            evaluation_id=evaluation.id,
            progress={},
            log_tail=[],
            held_out_answers={k: {e: {"answer": "x"} for e in split.eval} for k in held_out.SUBJECTS},
        )
        s.add(again)
        await s.flush()
        assert await held_out.import_held_out(s, again) is True
        count = len((await s.execute(select_subjects)).scalars().all())
        assert count == 2
