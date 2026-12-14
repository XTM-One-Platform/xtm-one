"""No legacy + safety for the KB read/write access model.

Two guards:

1. The keys of the first knowledge-base model (``use_knowledge_bases``,
   ``write_knowledge_base_enabled``, ``target_knowledge_base_id``) are refused on
   create, update and import (#5257, release 1212, no legacy): they are never
   mapped onto ``read_knowledge_base_ids`` / ``write_knowledge_base_ids``.
   Modern clients (which send the new fields, or omit everything) are untouched.

2. ``store_knowledge`` must not resolve an ambiguous KB *name* (KB names aren't
   unique) to an arbitrary KB - an ambiguous name is rejected with an id list.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.agent_import import _refuse_former_kb_keys_in_assignments
from app.api.v1.schemas.agent import CreateAgentRequest, UpdateAgentRequest
from app.api.v1.schemas.assignment import (
    FORMER_KB_KEYS,
    AssignmentResponse,
    CreateAssignmentRequest,
    UpdateAssignmentRequest,
)
from app.models.assignment import Assignment
from app.services.builtin_tools import build_kb_store_tool
from app.tools.base import ToolCall

_CREATE = {"agent_id": "a", "name": "n", "trigger_type": "manual", "prompt": "p"}

# ── The former KB keys are refused ──────────────────────────────────────


@pytest.mark.parametrize("key", FORMER_KB_KEYS)
@pytest.mark.parametrize("value", [True, False, None, "kb-1"])
def test_create_refuses_a_former_kb_key(key, value):
    with pytest.raises(ValidationError) as exc:
        CreateAssignmentRequest.model_validate({**_CREATE, key: value})
    assert f"{key} is no longer accepted" in str(exc.value)


@pytest.mark.parametrize("key", FORMER_KB_KEYS)
@pytest.mark.parametrize("value", [True, False, None])
def test_update_refuses_a_former_kb_key(key, value):
    with pytest.raises(ValidationError) as exc:
        UpdateAssignmentRequest.model_validate({key: value})
    assert f"{key} is no longer accepted" in str(exc.value)


def test_import_refuses_a_former_kb_key_and_names_the_assignment():
    with pytest.raises(HTTPException) as exc:
        _refuse_former_kb_keys_in_assignments(
            [{"name": "ok"}, {"name": "Triage", "write_knowledge_base_enabled": True}]
        )
    assert exc.value.status_code == 422
    assert "Imported assignment 'Triage'" in exc.value.detail
    assert "write_knowledge_base_enabled is no longer accepted" in exc.value.detail
    _refuse_former_kb_keys_in_assignments([{"name": "ok", "write_knowledge_base_ids": []}])


def test_the_former_kb_keys_are_gone_from_the_model_and_the_response():
    columns = set(Assignment.__table__.columns.keys())
    for key in FORMER_KB_KEYS:
        assert key not in columns
        assert key not in AssignmentResponse.model_fields
        assert key not in CreateAssignmentRequest.model_fields
        assert key not in UpdateAssignmentRequest.model_fields


def test_modern_client_defaults_are_untouched():
    """A client that sends no KB field keeps the NULL = inherit-all defaults."""
    req = CreateAssignmentRequest(**_CREATE)
    assert req.read_knowledge_base_ids is None
    assert req.write_knowledge_base_ids is None


def test_explicit_new_fields_pass():
    req = CreateAssignmentRequest(**_CREATE, write_knowledge_base_ids=["kb-9"])
    assert req.write_knowledge_base_ids == ["kb-9"]
    assert UpdateAssignmentRequest(write_knowledge_base_ids=[]).write_knowledge_base_ids == []


def test_update_request_modern_partial_untouched():
    """A partial update that doesn't touch KB fields must leave them NULL."""
    req = UpdateAssignmentRequest(name="renamed")
    assert req.write_knowledge_base_ids is None
    assert req.read_knowledge_base_ids is None


# ── store_knowledge ambiguous-name safety ───────────────────────────────────


@pytest.mark.asyncio
async def test_store_knowledge_rejects_ambiguous_name():
    """Two writable KBs share the name "Docs"; resolving by that name must be
    rejected (with both ids offered) rather than silently writing to one."""
    result = build_kb_store_tool(
        None, "user-1", [("id-A", "Docs"), ("id-B", "Docs")]
    )
    assert result is not None
    _, executor = result
    out = await executor.execute_tool(
        ToolCall(
            id="x",
            name="store_knowledge",
            arguments={"title": "t", "content": "c", "knowledge_base": "Docs"},
        )
    )
    assert "is not a writable knowledge base" in out.content
    assert "id-A" in out.content and "id-B" in out.content


def test_store_knowledge_multi_description_lists_ids():
    """KB names are not unique, so the multi-KB store_knowledge description must
    surface each KB's id alongside its name to let the agent target by id."""
    result = build_kb_store_tool(
        None, "user-1", [("id-A", "Docs"), ("id-B", "Docs")]
    )
    assert result is not None
    definitions, _ = result
    description = definitions[0].description
    assert "id-A" in description and "id-B" in description


# ── knowledge_base_permissions value validation ─────────────────────────────


def test_create_agent_accepts_read_and_write_permissions():
    req = CreateAgentRequest(
        name="A", knowledge_base_permissions={"kb-1": "read", "kb-2": "write"}
    )
    assert req.knowledge_base_permissions == {"kb-1": "read", "kb-2": "write"}


def test_create_agent_normalizes_permission_case():
    """A client sending 'Write'/'READ' round-trips to the canonical lowercase
    union the rest of the code keys off (Agent.writable_knowledge_base_ids
    checks == 'write')."""
    req = CreateAgentRequest(
        name="A", knowledge_base_permissions={"kb-1": "Write", "kb-2": "READ"}
    )
    assert req.knowledge_base_permissions == {"kb-1": "write", "kb-2": "read"}


def test_create_agent_rejects_unknown_permission():
    with pytest.raises(ValidationError) as exc:
        CreateAgentRequest(
            name="A", knowledge_base_permissions={"kb-1": "admin"}
        )
    assert "must be 'read' or 'write'" in str(exc.value)


def test_update_agent_rejects_unknown_permission():
    with pytest.raises(ValidationError):
        UpdateAgentRequest(knowledge_base_permissions={"kb-1": "owner"})


def test_update_agent_none_permissions_untouched():
    req = UpdateAgentRequest(name="renamed")
    assert req.knowledge_base_permissions is None
