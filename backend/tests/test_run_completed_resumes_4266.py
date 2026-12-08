# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""``run.completed`` says the real resumes of a run (#4266).

* a completed run resumed once after a graceful stop says ``resumes: 1``, ``resumed: true`` and the
  calls its earlier attempt completed, never ``partial`` or ``lost_to_restarts`` for the resume alone;
* a run that never resumed says ``resumes: 0``, ``resumed: false``, ``completed_calls: 0``;
* failed and cancelled runs keep their meaning (#4228, #3568);
* the engine's publisher reads the resume history for every terminal reason;
* a listener filters ``run.completed`` on ``resumed``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services import assignment_run_resume as resume
from app.services import platform_events as pe
from app.services.background_checkpoint import COMPLETED_CALLS_KEY, HANDED_BACK_KEY, RESUMES_KEY


def _resumed_once(calls: int = 12) -> dict:
    return {"type": "work_item", RESUMES_KEY: [{"attempt": 1, "graceful": True, COMPLETED_CALLS_KEY: calls}]}


def _completed(context: dict) -> dict:
    return pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="completed", prior_work=resume.prior_work(context)
    )


def test_a_completed_run_resumed_once_says_its_resume_and_its_replayed_calls():
    data = _completed(_resumed_once(12))
    assert data["resumes"] == 1
    assert data["resumed"] is True
    assert data["completed_calls"] == 12
    assert data["lost_to_restarts"] is False
    assert data["partial"] is False
    assert data["stop_reason"] is None


def test_a_clean_completed_run_says_no_resume():
    data = _completed({"type": "work_item"})
    assert data["resumes"] == 0
    assert data["resumed"] is False
    assert data["completed_calls"] == 0
    assert data["lost_to_restarts"] is False
    assert data["partial"] is False


def test_a_completed_run_with_a_stop_reason_stays_partial_whatever_its_resumes():
    data = pe.run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="completed",
        stop_reason="deadline",
        prior_work=resume.prior_work(_resumed_once(3)),
    )
    assert data["partial"] is True and data["resumes"] == 1 and data["resumed"] is True


def test_failed_and_cancelled_runs_keep_their_meaning():
    failed = pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", prior_work=resume.prior_work(_resumed_once(5))
    )
    assert failed["resumes"] == 1 and failed["completed_calls"] == 5 and failed["partial"] is True
    assert failed["resumed"] is True and failed["lost_to_restarts"] is False
    cancelled = pe.run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="cancelled",
        cancelled_completed_calls=4,
        prior_work=resume.prior_work({}),
    )
    assert cancelled["completed_calls"] == 4 and cancelled["partial"] is True
    assert cancelled["resumes"] == 0 and cancelled["resumed"] is False and cancelled["cancelled"] is True
    # A cancelled run that resumed says its resume, never partial for it alone.
    resumed_cancel = pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="cancelled", prior_work=resume.prior_work(_resumed_once(2))
    )
    assert resumed_cancel["resumes"] == 1 and resumed_cancel["partial"] is False


def test_a_pending_hand_back_counts_as_one_resume():
    data = _completed({"type": "work_item", HANDED_BACK_KEY: {"attempt": 1}})
    assert data["resumes"] == 1 and data["resumed"] is True and data["partial"] is False


def test_resumed_is_a_filter_key_of_run_completed():
    assert "resumed" in pe.PLATFORM_EVENTS["run.completed"]["filter_keys"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["completed", "failed", "cancelled"])
async def test_the_engine_publishes_the_resume_history_for_every_terminal_reason(monkeypatch, reason):
    from app.services import assignment_engine as ae

    published: list[tuple[str, dict]] = []

    async def publish(name, data):
        published.append((name, data))

    monkeypatch.setattr(pe, "publish", publish)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        parent_run_id=None,
        user_id=None,
        is_company_managed=True,
        stop_reason=None,
        cancelled_completed_calls=None,
        trigger_context=_resumed_once(12),
    )
    await ae.publish_run_event(run, f"run.{'failed' if reason != 'completed' else 'completed'}", reason=reason)
    ((_name, data),) = published
    assert data["resumes"] == 1 and data["resumed"] is True and data["completed_calls"] == 12
