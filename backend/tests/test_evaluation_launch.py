"""Every way of starting evaluation runs applies the same checks.

The schedule, the Run button and the API, replay and bulk "Re-run full" refuse
the same launches and record the same snapshot. ``enabled`` pauses the
automatic launches only, never a run a person asks for.
"""

from __future__ import annotations

import logging
import uuid

import app.models  # noqa: F401 - register model metadata
import pytest
from app.api.v1 import evaluations as evaluations_api
from app.api.v1.schemas.evaluation import (RunSearchRequest,
                                           TriggerEvaluationFromRunsRequest)
from app.models.agent import Agent
from app.models.evaluation import Evaluation, EvaluationAgent, EvaluationRun
from app.models.orchestration import OrchestrationExecution
from app.models.user import User
from app.services import autonomous
from app.services.evaluation.resume_secret import stored_trigger_config
from fastapi import HTTPException
from sqlalchemy import func, select
from tests.evaluation_database import \
    _stub_audit_and_groups  # noqa: F401 - autouse fixture
from tests.evaluation_database import _admin, _linked_dataset, _make_db_full
from tests.evaluation_helpers import seed_provider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_SKILLS = {"skill-1": 4}


@pytest.fixture(autouse=True)
def _quiet_launches(monkeypatch):
    async def _no_wake():
        return None

    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", _no_wake)
    # Each test starts with no refusal already logged.
    monkeypatch.setattr(autonomous, "_scheduled_launch_refusals", {}, raising=False)


async def _scheduled(
    s,
    *,
    family="STIX_BUNDLE",
    dataset_family="STIX_BUNDLE",
    model_ids=("model-a",),
    disabled_model_ids=(),
    trigger_config=None,
    enabled=True,
    use_agent_default_model=False,
    agent_fields=None,
):
    """An admin-owned evaluation due on every tick, one agent, one entry, a provider offering ``model-a``."""
    admin = await _admin(s)
    await seed_provider(s, ["model-a", "model-b"])
    agent = Agent(user_id=admin.id, name="Agent", **(agent_fields or {}))
    s.add(agent)
    await s.flush()
    evaluation = Evaluation(
        name=f"E-{uuid.uuid4().hex[:8]}",
        user_id=admin.id,
        family=family,
        model_ids=list(model_ids),
        disabled_model_ids=list(disabled_model_ids),
        use_agent_default_model=use_agent_default_model,
        enabled=enabled,
        trigger_config=trigger_config or {"schedule": "* * * * *"},
    )
    s.add(evaluation)
    await s.flush()
    s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
    await _linked_dataset(s, evaluation, family=dataset_family)
    return admin, agent, evaluation


async def _runs(sm, evaluation_id) -> list[EvaluationRun]:
    async with sm() as s:
        return list(
            (await s.execute(select(EvaluationRun).where(EvaluationRun.evaluation_id == evaluation_id))).scalars()
        )


async def _executions(sm) -> int:
    async with sm() as s:
        return await s.scalar(
            select(func.count(OrchestrationExecution.id)).where(OrchestrationExecution.adapter == "evaluation")
        )


# ── The schedule ─────────────────────────────────────────────────────────────


async def test_a_scheduled_run_leaves_out_disabled_models_and_records_skill_versions(monkeypatch):
    """The schedule runs the enabled models only and records the Run button's snapshot."""

    async def _snapshots(_db, agent_ids):
        return {aid: (1, None, None, dict(_SKILLS)) for aid in agent_ids}

    monkeypatch.setattr("app.services.agent_version_snapshots.resolve_agent_version_snapshots", _snapshots)
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _admin_user, _agent, evaluation = await _scheduled(
                s, model_ids=("model-a", "model-b"), disabled_model_ids=("model-b",)
            )
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 1

        runs = await _runs(sm, evaluation.id)
        assert [r.model_id for r in runs] == ["model-a"]
        assert runs[0].skill_versions == _SKILLS
        assert runs[0].trigger_reason == "schedule"
        assert runs[0].owner_execution_id is not None
    finally:
        await cleanup()


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        pytest.param({"family": None}, "no output family", id="no_family"),
        pytest.param({"dataset_family": None}, "have no family set", id="dataset_without_family"),
        pytest.param({"model_ids": ("gone-model",)}, "Model gone-model", id="model_no_provider_offers"),
        pytest.param(
            {"trigger_config": {"schedule": "* * * * *", "await_callback": True}},
            "needs a resume secret",
            id="callback_without_secret",
        ),
    ],
)
async def test_a_scheduled_launch_the_run_button_refuses_creates_nothing(caplog, setup, reason):
    """No run and no execution, and the reason logged once over two ticks."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _admin_user, _agent, evaluation = await _scheduled(s, **setup)
            await s.commit()
            with caplog.at_level(logging.WARNING, logger=autonomous.logger.name):
                assert await autonomous._process_scheduled_evaluations(s) == 0
                assert await autonomous._process_scheduled_evaluations(s) == 0

        assert await _runs(sm, evaluation.id) == []
        assert await _executions(sm) == 0
        logged = [r.getMessage() for r in caplog.records if "creates no run" in r.getMessage()]
        assert len(logged) == 1
        assert reason in logged[0]
    finally:
        await cleanup()


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        # The agent's own model is whatever it resolves to, never checked against a provider.
        pytest.param(
            {"model_ids": (), "use_agent_default_model": True, "agent_fields": {"llm_model": "own-model"}},
            [("own-model", True)],
            id="agents_own_model",
        ),
        # A model-independent agent calls no model: one run, whatever the models.
        pytest.param(
            {"model_ids": ("gone-model",), "agent_fields": {"skip_llm": True}},
            [("model-independent", False)],
            id="model_independent_agent",
        ),
    ],
)
async def test_a_scheduled_launch_checks_no_model_the_engine_does_not(setup, expected):
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _admin_user, _agent, evaluation = await _scheduled(s, **setup)
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 1

        assert [(r.model_id, r.is_default_model) for r in await _runs(sm, evaluation.id)] == expected
    finally:
        await cleanup()


_OWNER_LOST_ADMIN = [
    pytest.param({"role": "user"}, id="demoted"),
    pytest.param({"is_active": False}, id="deactivated"),
]


@pytest.mark.parametrize("change", _OWNER_LOST_ADMIN)
async def test_a_schedule_stops_once_its_owner_may_no_longer_run_it(caplog, change):
    """The runs act as the owner: an owner no longer an active admin starts none."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            for column, value in change.items():
                setattr(owner, column, value)
            await s.commit()
            with caplog.at_level(logging.WARNING, logger=autonomous.logger.name):
                assert await autonomous._process_scheduled_evaluations(s) == 0

        assert await _runs(sm, evaluation.id) == []
        assert await _executions(sm) == 0
        assert any("no longer an active administrator" in r.getMessage() for r in caplog.records)
    finally:
        await cleanup()


@pytest.mark.parametrize("change", _OWNER_LOST_ADMIN)
async def test_another_admin_s_run_button_refuses_it_too(change):
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            for column, value in change.items():
                setattr(owner, column, value)
            other = User(email="b@x.io", full_name="Other", hashed_password="x", role="admin")
            s.add(other)
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.trigger_evaluation(evaluation_id=str(evaluation.id), body=None, user=other, db=s)

        assert refused.value.status_code == 409
        assert await _runs(sm, evaluation.id) == []
    finally:
        await cleanup()


async def test_an_ownerless_evaluation_has_no_owner_to_check():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _admin_user, _agent, evaluation = await _scheduled(s)
            evaluation.user_id = None
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 1
    finally:
        await cleanup()


@pytest.mark.parametrize("change", _OWNER_LOST_ADMIN)
async def test_a_queued_run_stops_once_its_owner_may_no_longer_run_it(change):
    """Checked again when a worker starts the run: one launched before the
    owner lost the right fails with the launch's reason, its entries unrun."""
    from app.services import evaluation_engine as ee
    from app.services.evaluation.launch import OWNER_CANNOT_RUN

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, agent, evaluation = await _scheduled(s)
            run = EvaluationRun(
                evaluation_id=evaluation.id,
                agent_id=agent.id,
                model_id="model-a",
                status="pending",
                trigger_reason="manual",
            )
            s.add(run)
            for column, value in change.items():
                setattr(owner, column, value)
            await s.commit()
            await ee.execute_evaluation_run(s, str(run.id))

        [stopped] = await _runs(sm, evaluation.id)
        assert (stopped.status, stopped.error, stopped.completed_entries) == ("failed", OWNER_CANNOT_RUN, 0)
    finally:
        await cleanup()


async def test_a_refused_window_starts_once_its_cause_is_fixed():
    """The window stays due: the tick after the family is set starts it."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _admin_user, _agent, evaluation = await _scheduled(s, family=None)
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 0
            stored = await s.get(Evaluation, evaluation.id)
            assert stored.last_triggered_at is None
            stored.family = "STIX_BUNDLE"
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 1

        assert len(await _runs(sm, evaluation.id)) == 1
    finally:
        await cleanup()


async def test_automatic_runs_paused_skips_the_schedule():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _admin_user, _agent, evaluation = await _scheduled(s, enabled=False)
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 0

        assert await _runs(sm, evaluation.id) == []
    finally:
        await cleanup()


# ── A run a person asks for ──────────────────────────────────────────────────


async def test_automatic_runs_paused_never_blocks_the_run_button():
    """``enabled`` pauses automatic runs only: the Run button and the API still start one."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, _agent, evaluation = await _scheduled(s, enabled=False)
            await s.commit()
            created = await evaluations_api.trigger_evaluation(
                evaluation_id=str(evaluation.id), body=None, user=admin, db=s
            )

        assert [r["model_id"] for r in created] == ["model-a"]
    finally:
        await cleanup()


async def _completed_run(s, evaluation, agent, model_id) -> EvaluationRun:
    run = EvaluationRun(
        evaluation_id=evaluation.id,
        agent_id=agent.id,
        model_id=model_id,
        status="completed",
        trigger_reason="manual",
        total_entries=1,
    )
    s.add(run)
    await s.commit()
    return run


@pytest.mark.parametrize("endpoint", ["replay", "bulk_rerun"])
async def test_a_rerun_on_a_model_no_provider_offers_is_refused_up_front(endpoint):
    """Replay and bulk "Re-run full" refuse it with a 422, as the Run button does."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, agent, evaluation = await _scheduled(s)
            run = await _completed_run(s, evaluation, agent, "gone-model")
            if endpoint == "replay":
                call = evaluations_api.replay_run(run_id=str(run.id), user=admin, db=s)
            else:
                call = evaluations_api.trigger_evaluation_from_runs(
                    evaluation_id=str(evaluation.id),
                    body=TriggerEvaluationFromRunsRequest(run_ids=[str(run.id)]),
                    user=admin,
                    db=s,
                )
            with pytest.raises(HTTPException) as exc:
                await call

        assert exc.value.status_code == 422
        assert "gone-model" in exc.value.detail
        assert len(await _runs(sm, evaluation.id)) == 1
    finally:
        await cleanup()


@pytest.mark.parametrize("endpoint", ["replay", "bulk_rerun"])
async def test_a_rerun_on_the_agents_own_model_is_not_checked(endpoint):
    """The agent's own model is whatever it resolves to now, as the engine reads it."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, agent, evaluation = await _scheduled(s)
            run = await _completed_run(s, evaluation, agent, "gone-model")
            run.is_default_model = True
            await s.commit()
            if endpoint == "replay":
                await evaluations_api.replay_run(run_id=str(run.id), user=admin, db=s)
            else:
                await evaluations_api.trigger_evaluation_from_runs(
                    evaluation_id=str(evaluation.id),
                    body=TriggerEvaluationFromRunsRequest(run_ids=[str(run.id)]),
                    user=admin,
                    db=s,
                )

        assert len(await _runs(sm, evaluation.id)) == 2
    finally:
        await cleanup()


async def test_callback_mode_with_a_secret_is_launchable():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            config = stored_trigger_config({"schedule": "* * * * *", "await_callback": True, "resume_secret": "s3cret"})
            await _scheduled(s, trigger_config=config)
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 1
    finally:
        await cleanup()


async def test_the_run_button_reads_the_owners_providers_once(monkeypatch):
    """Extra models are checked against the routing read for them, not a second read."""
    from app.api.v1.schemas.evaluation import TriggerEvaluationRequest
    from app.services import evaluation_engine

    reads: list[object] = []
    real_routing = evaluation_engine.owner_model_routing

    async def _counted(db, owner_id):
        reads.append(owner_id)
        return await real_routing(db, owner_id)

    monkeypatch.setattr(evaluation_engine, "owner_model_routing", _counted)
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, _agent, evaluation = await _scheduled(s)
            await s.commit()
            created = await evaluations_api.trigger_evaluation(
                evaluation_id=str(evaluation.id),
                body=TriggerEvaluationRequest(model_ids=["model-a", "model-b"]),
                user=admin,
                db=s,
            )

        assert sorted(r["model_id"] for r in created) == ["model-a", "model-b"]
        assert len(reads) == 1
    finally:
        await cleanup()


# ── Launches ──────────────────────────────────────────────────────────────────


async def test_two_launches_in_one_minute_are_two_launches():
    """Every run one launch creates shares its launch id, the schedule's and the Run
    button's alike, and two launches never share one, whatever minute they fall in."""
    from app.api.v1.schemas.evaluation import TriggerEvaluationRequest

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, _agent, evaluation = await _scheduled(s, model_ids=("model-a", "model-b"))
            await s.commit()
            assert await autonomous._process_scheduled_evaluations(s) == 1
            for _click in range(2):
                await evaluations_api.trigger_evaluation(
                    evaluation_id=str(evaluation.id),
                    body=TriggerEvaluationRequest(model_ids=["model-a", "model-b"]),
                    user=admin,
                    db=s,
                )

        launches: dict[uuid.UUID | None, list[str]] = {}
        for run in await _runs(sm, evaluation.id):
            launches.setdefault(run.launch_id, []).append(run.trigger_reason)
        assert None not in launches
        assert sorted(sorted(reasons) for reasons in launches.values()) == [
            ["manual", "manual"],
            ["manual", "manual"],
            ["schedule", "schedule"],
        ]
        # The run search serves each run's launch too.
        async with sm() as s:
            found = await evaluations_api.search_runs(
                RunSearchRequest(evaluation_id=str(evaluation.id)), user=admin, db=s
            )
        served = {item["id"]: item["launch_id"] for item in found["runs"]}
        assert served == {str(run.id): str(run.launch_id) for run in await _runs(sm, evaluation.id)}
    finally:
        await cleanup()


async def test_a_replay_is_a_launch_of_its_own_and_a_bulk_rerun_one_launch():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, agent, evaluation = await _scheduled(s, model_ids=("model-a", "model-b"))
            baselines = [await _completed_run(s, evaluation, agent, model) for model in ("model-a", "model-b")]
            baseline_ids = {run.id for run in baselines}
            await evaluations_api.replay_run(run_id=str(baselines[0].id), user=admin, db=s)
            await evaluations_api.trigger_evaluation_from_runs(
                evaluation_id=str(evaluation.id),
                body=TriggerEvaluationFromRunsRequest(run_ids=[str(run.id) for run in baselines]),
                user=admin,
                db=s,
            )

        created = [run for run in await _runs(sm, evaluation.id) if run.id not in baseline_ids]
        replayed = [run for run in created if run.model_id == "model-a"]
        launches = {run.launch_id for run in created}
        # The replay, then the bulk re-run's two runs.
        assert len(created) == 3 and None not in launches
        assert len(launches) == 2
        assert replayed[0].launch_id != replayed[1].launch_id
    finally:
        await cleanup()


# ── Agents its owner may evaluate ────────────────────────────────────────────


async def _colleague(s, *, role="user", email="c@x.io") -> User:
    user = User(email=email, full_name="Colleague", hashed_password="x", role=role)
    s.add(user)
    await s.flush()
    return user


async def _colleague_agent(s, owner: User, *, name="Colleague's agent", **fields) -> Agent:
    agent = Agent(user_id=owner.id, name=name, **fields)
    s.add(agent)
    await s.flush()
    return agent


_REACH = [
    pytest.param(lambda evaluation_owner: {}, False, id="private"),
    pytest.param(lambda evaluation_owner: {"shared_user_ids": [str(evaluation_owner.id)]}, True, id="shared"),
    pytest.param(lambda evaluation_owner: {"is_company_managed": True}, True, id="company-managed"),
]


@pytest.mark.parametrize(("fields", "runs"), _REACH)
async def test_a_schedule_runs_only_agents_its_owner_can_see(caplog, fields, runs):
    """Its runs act as its owner, with what each agent carries: an agent nobody
    shared with the owner stops the whole launch."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            agent = await _colleague_agent(s, await _colleague(s), **fields(owner))
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
            await s.commit()
            with caplog.at_level(logging.WARNING, logger=autonomous.logger.name):
                assert await autonomous._process_scheduled_evaluations(s) == (1 if runs else 0)

        if not runs:
            assert await _runs(sm, evaluation.id) == []
            assert any("can no longer see every agent" in r.getMessage() for r in caplog.records)
    finally:
        await cleanup()


async def test_the_run_button_checks_the_owner_not_who_presses_it():
    from app.services.evaluation.launch import (HiddenSubject,
                                                subject_not_visible)

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _owner, _agent, evaluation = await _scheduled(s)
            other = await _colleague(s, role="admin", email="b@x.io")
            agent = await _colleague_agent(s, await _colleague(s), shared_user_ids=[str(other.id)])
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.trigger_evaluation(evaluation_id=str(evaluation.id), body=None, user=other, db=s)

        assert (refused.value.status_code, refused.value.detail) == (
            409,
            subject_not_visible([HiddenSubject("agent", "agent 'Colleague's agent'")]),
        )
        assert await _runs(sm, evaluation.id) == []
    finally:
        await cleanup()


async def test_a_queued_run_stops_once_an_agent_is_unshared_from_its_owner():
    from app.services import evaluation_engine as ee
    from app.services.evaluation.launch import (HiddenSubject,
                                                subject_not_visible)

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            agent = await _colleague_agent(s, await _colleague(s), shared_user_ids=[str(owner.id)])
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
            run = EvaluationRun(
                evaluation_id=evaluation.id,
                agent_id=agent.id,
                model_id="model-a",
                status="pending",
                trigger_reason="manual",
            )
            s.add(run)
            await s.commit()
            agent.shared_user_ids = []
            await s.commit()
            await ee.execute_evaluation_run(s, str(run.id))

        [stopped] = await _runs(sm, evaluation.id)
        assert (stopped.status, stopped.error, stopped.completed_entries) == (
            "failed",
            subject_not_visible([HiddenSubject("agent", "agent 'Colleague's agent'")]),
            0,
        )
    finally:
        await cleanup()


async def test_the_agent_picker_lists_the_caller_s_own_shared_and_company_managed_agents():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin = await _admin(s)
            colleague = await _colleague(s)
            await _colleague_agent(s, admin, name="Own")
            await _colleague_agent(s, colleague, name="Shared", shared_user_ids=[str(admin.id)])
            await _colleague_agent(s, colleague, name="Company", is_company_managed=True)
            await _colleague_agent(s, colleague, name="Private")
            await s.commit()
            listed = await evaluations_api.list_all_agents_for_evaluations(
                search=None, limit=50, exclude_ids=None, evaluation_id=None, user=admin, db=s
            )

        assert sorted(a["name"] for a in listed) == ["Company", "Own", "Shared"]
    finally:
        await cleanup()


async def test_an_evaluation_is_not_created_with_an_agent_its_owner_cannot_see():
    from app.api.v1.schemas.evaluation import CreateEvaluationRequest

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin = await _admin(s)
            agent = await _colleague_agent(s, await _colleague(s))
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.create_evaluation(
                    body=CreateEvaluationRequest(name="E", agent_ids=[str(agent.id)]),
                    user=admin,
                    db=s,
                    _agentic_gate=None,
                )
            await s.rollback()
            assert refused.value.status_code == 422
            assert await s.scalar(select(func.count(Evaluation.id))) == 0
    finally:
        await cleanup()


async def test_an_agent_added_by_another_admin_must_be_one_the_owner_can_see():
    from app.api.v1.schemas.evaluation import AddAgentsRequest

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            _owner, _agent, evaluation = await _scheduled(s)
            other = await _colleague(s, role="admin", email="b@x.io")
            agent = await _colleague_agent(s, await _colleague(s), shared_user_ids=[str(other.id)])
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.add_agents(
                    evaluation_id=str(evaluation.id),
                    body=AddAgentsRequest(agent_ids=[str(agent.id)]),
                    user=other,
                    db=s,
                    _ai_gate=None,
                )

        assert refused.value.status_code == 422
    finally:
        await cleanup()


async def test_a_copy_runs_as_its_new_owner_and_needs_every_agent_shared_with_them():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            other = await _colleague(s, role="admin", email="b@x.io")
            agent = await _colleague_agent(s, await _colleague(s), shared_user_ids=[str(owner.id)])
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.copy_evaluation(evaluation_id=str(evaluation.id), user=other, db=s, _ai_gate=None)

        assert refused.value.status_code == 422
    finally:
        await cleanup()


@pytest.mark.parametrize("endpoint", ["replay", "bulk_rerun"])
async def test_a_rerun_of_a_run_whose_agent_its_owner_no_longer_sees_is_refused(endpoint):
    """A past run may name an agent the evaluation no longer links: the
    owner removed it, as the refusal says, then replays an old run of it."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            agent = await _colleague_agent(s, await _colleague(s), shared_user_ids=[str(owner.id)])
            run = await _completed_run(s, evaluation, agent, "model-a")
            agent.shared_user_ids = []
            await s.commit()
            if endpoint == "replay":
                call = evaluations_api.replay_run(run_id=str(run.id), user=owner, db=s)
            else:
                call = evaluations_api.trigger_evaluation_from_runs(
                    evaluation_id=str(evaluation.id),
                    body=TriggerEvaluationFromRunsRequest(run_ids=[str(run.id)]),
                    user=owner,
                    db=s,
                )
            with pytest.raises(HTTPException) as refused:
                await call

        assert refused.value.status_code == 409
        assert "agent 'Colleague's agent'" in refused.value.detail
        assert len(await _runs(sm, evaluation.id)) == 1
    finally:
        await cleanup()


async def test_unsharing_one_agent_stops_its_runs_and_leaves_the_others_running():
    from app.services.evaluation.launch import (HiddenSubject, owner_refusal,
                                                subject_not_visible)

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, kept, evaluation = await _scheduled(s)
            lost = await _colleague_agent(s, await _colleague(s), shared_user_ids=[str(owner.id)])
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=lost.id))
            kept_run = await _completed_run(s, evaluation, kept, "model-a")
            lost_run = await _completed_run(s, evaluation, lost, "model-a")
            lost.shared_user_ids = []
            await s.commit()

            assert await owner_refusal(s, evaluation, run=kept_run) is None
            assert await owner_refusal(s, evaluation, run=lost_run) == subject_not_visible(
                [HiddenSubject("agent", "agent 'Colleague's agent'")]
            )
            # A launch still runs every linked subject, so it stops.
            assert await owner_refusal(s, evaluation) == subject_not_visible(
                [HiddenSubject("agent", "agent 'Colleague's agent'")]
            )
    finally:
        await cleanup()


async def test_a_flow_its_owner_cannot_see_stops_the_evaluation_and_its_copy():
    from app.models.flow import Flow
    from app.services.evaluation.launch import (HiddenSubject, owner_refusal,
                                                subject_not_visible)

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            colleague = await _colleague(s)
            flow = Flow(user_id=colleague.id, name="Colleague's flow", graph={"nodes": [], "edges": []})
            s.add(flow)
            await s.flush()
            s.add(EvaluationAgent(evaluation_id=evaluation.id, flow_id=flow.id))
            await s.commit()

            assert await owner_refusal(s, evaluation) == subject_not_visible(
                [HiddenSubject("flow", "flow 'Colleague's flow'")]
            )
            flow.shared_user_ids = [str(owner.id)]
            await s.commit()
            assert await owner_refusal(s, evaluation) is None

            other = await _colleague(s, role="admin", email="b@x.io")
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.copy_evaluation(evaluation_id=str(evaluation.id), user=other, db=s, _ai_gate=None)

        assert refused.value.status_code == 422
        assert "flow 'Colleague's flow'" in refused.value.detail
    finally:
        await cleanup()


async def test_a_deleted_agent_is_counted_beside_a_hidden_one():
    """A deleted id has no row to name: it is counted next to the named ones,
    so resharing those does not leave a refusal the message never mentioned."""
    from app.services.evaluation.launch import HiddenSubject, hidden_subjects

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner = await _colleague(s, email="o@x.io")
            agent = await _colleague_agent(s, await _colleague(s))
            await s.commit()

            assert await hidden_subjects(s, owner.id, agent_ids=[agent.id, uuid.uuid4()]) == [
                HiddenSubject("agent", "agent 'Colleague's agent'"),
                HiddenSubject("agent", "1 agent(s)"),
            ]
            assert await hidden_subjects(s, owner.id, agent_ids=[uuid.uuid4()]) == [
                HiddenSubject("agent", "1 agent(s)")
            ]
    finally:
        await cleanup()


async def test_an_ownerless_evaluation_takes_only_agents_the_person_adding_them_can_see():
    from app.api.v1.schemas.evaluation import AddAgentsRequest

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, _agent, evaluation = await _scheduled(s)
            evaluation.user_id = None
            colleague = await _colleague(s)
            private = await _colleague_agent(s, colleague, name="Private")
            shared = await _colleague_agent(s, colleague, name="Shared", shared_user_ids=[str(admin.id)])
            await s.commit()
            evaluation_id, shared_id = str(evaluation.id), shared.id
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.add_agents(
                    evaluation_id=str(evaluation.id),
                    body=AddAgentsRequest(agent_ids=[str(private.id)]),
                    user=admin,
                    db=s,
                    _ai_gate=None,
                )
            assert refused.value.status_code == 422
            await evaluations_api.add_agents(
                evaluation_id=evaluation_id,
                body=AddAgentsRequest(agent_ids=[str(shared_id)]),
                user=admin,
                db=s,
                _ai_gate=None,
            )
            linked = await s.scalar(
                select(func.count()).select_from(EvaluationAgent).where(EvaluationAgent.agent_id == shared_id)
            )
            assert linked == 1
    finally:
        await cleanup()


async def test_a_platform_health_evaluation_is_not_copied():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, _agent, evaluation = await _scheduled(s)
            sandbox = Agent(user_id=None, name="Sandbox copy", is_sandbox=True)
            s.add(sandbox)
            await s.flush()
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=sandbox.id))
            evaluation.user_id = None
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.copy_evaluation(evaluation_id=str(evaluation.id), user=admin, db=s, _ai_gate=None)

        assert (refused.value.status_code, refused.value.detail) == (422, evaluations_api.SANDBOX_SUBJECT_NOT_COPIED)
    finally:
        await cleanup()


async def test_the_picker_offers_what_the_edited_evaluation_s_owner_may_run():
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            owner, _agent, evaluation = await _scheduled(s)
            other = await _colleague(s, role="admin", email="b@x.io")
            colleague = await _colleague(s)
            await _colleague_agent(s, colleague, name="Shared with the owner", shared_user_ids=[str(owner.id)])
            await _colleague_agent(s, colleague, name="Shared with the editor", shared_user_ids=[str(other.id)])
            await s.commit()
            listed = await evaluations_api.list_all_agents_for_evaluations(
                search="Shared", limit=50, exclude_ids=None, evaluation_id=str(evaluation.id), user=other, db=s
            )

        assert [a["name"] for a in listed] == ["Shared with the owner"]
    finally:
        await cleanup()


async def test_a_platform_health_flow_evaluation_is_not_copied():
    from app.models.flow import Flow

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin, _agent, evaluation = await _scheduled(s)
            sandbox = Flow(user_id=None, name="Sandbox of a flow", graph={"nodes": [], "edges": []}, is_sandbox=True)
            s.add(sandbox)
            await s.flush()
            s.add(EvaluationAgent(evaluation_id=evaluation.id, flow_id=sandbox.id))
            evaluation.user_id = None
            await s.commit()
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.copy_evaluation(evaluation_id=str(evaluation.id), user=admin, db=s, _ai_gate=None)

        assert (refused.value.status_code, refused.value.detail) == (422, evaluations_api.SANDBOX_SUBJECT_NOT_COPIED)
    finally:
        await cleanup()
