"""An allow list naming one workspace tool, saved through the API on a real PostgreSQL (#6784).

The code interpreter group builds its workspace tools only for a turn or a run
that has a workspace, so ``PUT /agents/{id}`` and ``PUT /assignments/{id}``
used to refuse every one of them as an unknown function.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.models.agent import Agent
from tests.test_assignment_update_explicit_null_postgres import _put, _seed, _stored
from tests.test_provisioning_postgres import _temp_database
from tests.test_request_column_limits_postgres import _client

pytestmark = pytest.mark.integration

_SCOPE = {"code_interpreter": ["sandbox_grep"]}
_MISSPELT = {"code_interpreter": ["sandbox_grpe"]}


@pytest.mark.asyncio
async def test_an_agent_and_its_assignment_are_scoped_to_one_workspace_tool():
    async with _temp_database("allow_ws") as sessions:
        user, assignment_id = await _seed(sessions)
        agent_id = (await _stored(sessions, assignment_id)).agent_id

        async with _client(sessions, user) as client:
            saved = await client.put(
                f"/api/v1/agents/{agent_id}",
                json={"builtin_tool_ids": ["code_interpreter"], "builtin_allowed_tools": _SCOPE},
            )
            refused = await client.put(f"/api/v1/agents/{agent_id}", json={"builtin_allowed_tools": _MISSPELT})
        assert saved.status_code == 200, saved.text
        assert saved.json()["builtin_allowed_tools"] == _SCOPE
        assert refused.status_code == 422, refused.text
        assert "sandbox_grpe" in refused.text and "sandbox_grep" in refused.text

        await _put(sessions, user, assignment_id, {"builtin_allowed_tools": _SCOPE})
        with pytest.raises(HTTPException) as exc:
            await _put(sessions, user, assignment_id, {"builtin_allowed_tools": _MISSPELT})
        assert exc.value.status_code == 422 and "sandbox_grep" in exc.value.detail

        assert (await _stored(sessions, assignment_id)).builtin_allowed_tools == _SCOPE
        async with sessions() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None and agent.builtin_allowed_tools == _SCOPE
