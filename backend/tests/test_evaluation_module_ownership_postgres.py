"""Sharing, company-managed and owner transfer of evaluations, datasets and training jobs.

* **To whom.** The Evaluation module is open to administrators only: an entity
  goes to an active administrator, never to anyone else (422).
* **Evaluation.** Its runs act as its owner: the new owner must see every agent
  it evaluates (422, nothing kept); ``keep_access`` leaves the former owner a
  ``config`` grant; giving it to its owner changes nothing.
* **Dataset.** A built-in (the seed sets its owner) and one Platform Health
  built are refused (403) and served ``can_transfer`` false; a read-only one
  changes hands.
* **Training job.** The Training page lists the caller's own jobs, those
  shared with them and the company-managed ones; ``scope=all`` every job. The
  job's ``PATCH`` shares it and makes it company-managed; it is transferred
  whatever its status.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import app.models  # noqa: F401 - registers every table on Base.metadata
import pytest
from app.api.v1 import datasets as datasets_api
from app.api.v1 import evaluation_training as training_api
from app.api.v1 import evaluations as evaluations_api
from app.models.agent import Agent
from app.models.audit_log import AuditLog
from app.models.dataset import Dataset
from app.models.evaluation import Evaluation, EvaluationAgent
from app.models.training import TrainingJob
from app.models.user import User
from app.services.evaluation.ownership import (NEW_OWNER_NOT_ADMIN,
                                               OwnerTransferRequest)
from fastapi import HTTPException
from sqlalchemy import select
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database():
    async with (
        scratch_database("evalowner", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True) as db,
        db.sessions() as session,
    ):
        yield session


async def _user(session, name: str, *, admin: bool = True) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:6]}@example.com",
        full_name=name,
        hashed_password="x",
        role="admin" if admin else "user",
    )
    session.add(user)
    await session.flush()
    return user


def _job(owner: User, name: str = "SFT", **fields) -> TrainingJob:
    fields.setdefault("status", "draft")
    return TrainingJob(user_id=owner.id, name=name, method="sft", base_model="m", progress={}, log_tail=[], **fields)


async def _transfer_evaluation(session, actor: User, evaluation_id: uuid.UUID, to: uuid.UUID, *, keep: bool = False):
    return await evaluations_api.transfer_evaluation(
        evaluation_id=str(evaluation_id),
        body=OwnerTransferRequest(user_id=str(to), keep_access=keep),
        request=None,  # type: ignore[arg-type]
        user=actor,
        db=session,
        _ai_gate=None,
    )


async def test_an_evaluation_goes_to_an_administrator_who_can_run_it() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        carol = await _user(session, "carol", admin=False)
        agent = Agent(id=uuid.uuid4(), user_id=alice.id, name="Analyst", slug=f"analyst-{uuid.uuid4().hex[:6]}")
        evaluation = Evaluation(name="Triage", user_id=alice.id)
        session.add_all([agent, evaluation])
        await session.flush()
        session.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
        await session.commit()
        # A refusal rolls the session back, which expires every row: keep the ids.
        alice_id, bob_id, carol_id, evaluation_id, agent_id = alice.id, bob.id, carol.id, evaluation.id, agent.id

        # Not an administrator: the module would never open for them.
        with pytest.raises(HTTPException) as refused:
            await _transfer_evaluation(session, alice, evaluation_id, carol_id)
        assert refused.value.status_code == 422
        assert refused.value.detail == NEW_OWNER_NOT_ADMIN
        await session.rollback()

        # Bob cannot see Alice's private agent: the runs could not act as him.
        alice = await session.get(User, alice_id)
        with pytest.raises(HTTPException) as hidden:
            await _transfer_evaluation(session, alice, evaluation_id, bob_id)
        assert hidden.value.status_code == 422
        assert "Analyst" in hidden.value.detail
        await session.rollback()
        alice = await session.get(User, alice_id)
        evaluation = await session.get(Evaluation, evaluation_id)
        assert evaluation.user_id == alice_id

        # Once the agent is shared with him, the evaluation is his.
        agent = await session.get(Agent, agent_id)
        agent.shared_user_ids = [str(bob_id)]
        agent.shared_user_permissions = {str(bob_id): "read_only"}
        await session.commit()
        answer = await _transfer_evaluation(session, alice, evaluation_id, bob_id, keep=True)
        assert answer.transferred is True
        assert answer.owner_id == str(bob_id)
        assert answer.owner_name == "bob"
        await session.refresh(evaluation)
        assert evaluation.user_id == bob_id
        assert evaluation.shared_user_ids == [str(alice_id)]
        assert evaluation.shared_user_permissions == {str(alice_id): "config"}
        audit = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "transfer_ownership", AuditLog.entity_type == "evaluation")
            )
        ).scalar_one()
        assert audit.details["new_owner_id"] == str(bob_id)

        # Given to its owner: nothing changes.
        bob = await session.get(User, bob_id)
        again = await _transfer_evaluation(session, bob, evaluation_id, bob_id)
        assert again.transferred is False


async def test_a_dataset_changes_hands_unless_the_platform_owns_it() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        mine = Dataset(name="Reports", user_id=alice.id, is_read_only=True)
        builtin = Dataset(name="OCR", user_id=alice.id, slug="ocr-benchmark", is_company_managed=True)
        concierge = Dataset(name="From production", concierge_built=True)
        session.add_all([mine, builtin, concierge])
        await session.commit()
        alice_id, bob_id = alice.id, bob.id
        mine_id, builtin_id, concierge_id = mine.id, builtin.id, concierge.id

        async def transfer(dataset_id: uuid.UUID):
            return await datasets_api.transfer_dataset(
                dataset_id=str(dataset_id),
                body=OwnerTransferRequest(user_id=str(bob_id)),
                request=None,  # type: ignore[arg-type]
                user=await session.get(User, alice_id),
                db=session,
                _ai_gate=None,
            )

        for refused_id in (builtin_id, concierge_id):
            with pytest.raises(HTTPException) as refused:
                await transfer(refused_id)
            assert refused.value.status_code == 403
            await session.rollback()
            served = await datasets_api._build_dataset_response(session, await session.get(Dataset, refused_id))
            assert served["can_transfer"] is False

        # Read-only locks the entries, not who owns it.
        answer = await transfer(mine_id)
        assert answer.transferred is True
        mine = await session.get(Dataset, mine_id)
        await session.refresh(mine)
        assert mine.user_id == bob_id
        # Without kept access the former owner holds no grant.
        assert not mine.shared_user_ids
        assert (await datasets_api._build_dataset_response(session, mine))["can_transfer"] is True


async def test_training_jobs_are_listed_shared_and_transferred_like_the_module() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        private = _job(alice, "Private")
        company = _job(alice, "Company", is_company_managed=True)
        running = _job(alice, "Running", status="running")
        session.add_all([private, company, running])
        await session.commit()

        async def listed(user: User, scope: str = "visible") -> set[str]:
            rows = await training_api.list_jobs(scope=scope, user=user, db=session)  # type: ignore[arg-type]
            return {row["name"] for row in rows}

        assert await listed(alice) == {"Private", "Company", "Running"}
        assert await listed(bob) == {"Company"}
        assert await listed(bob, "all") == {"Private", "Company", "Running"}

        # Shared with Bob through the job's PATCH, as the Share dialog sends it.
        served = await training_api.update_job(
            job_id=private.id,
            body=training_api.TrainingJobUpdate(
                shared_user_ids=[str(bob.id)], shared_user_permissions={str(bob.id): "read_only"}
            ),
            user=alice,
            db=session,
        )
        assert served["shared_user_ids"] == [str(bob.id)]
        assert served["can_manage"] is True and served["can_transfer"] is True
        assert await listed(bob) == {"Private", "Company"}

        # Company-managed through the same PATCH; the job keeps its owner.
        served = await training_api.update_job(
            job_id=running.id,
            body=training_api.TrainingJobUpdate(is_company_managed=True),
            user=alice,
            db=session,
        )
        assert served["is_company_managed"] is True
        assert served["user_id"] == str(alice.id)
        assert await listed(bob) == {"Private", "Company", "Running"}

        # A running job is transferred too: who owns it is not a training setting.
        answer = await training_api.transfer_job(
            job_id=running.id,
            body=OwnerTransferRequest(user_id=str(bob.id), keep_access=False),
            request=None,  # type: ignore[arg-type]
            user=alice,
            db=session,
            _ai_gate=None,
        )
        assert answer.transferred is True
        await session.refresh(running)
        assert running.user_id == bob.id
        assert running.status == "running"
