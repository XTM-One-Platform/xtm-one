"""Company split out of Shared on the Operations lists (dev:visibility-filters-consistency).

The Operations lists (Executions, work items, shared state, worksets, files,
background tasks) read the list pages' ``?vis=`` segment, Mine | Shared |
Company | All, and nothing else: the former ``ownership`` and ``scope``
parameters are gone (#5257). These tests pin the mapping and what each
segment compiles to.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.api.v1 import worksets as worksets_api
from app.api.v1.chat import _task_scope_from_vis
from app.api.v1.helpers import resolve_list_ownership
from app.models.shared_state import SharedState
from app.models.work_item import WorkItem
from app.models.workset import Workset
from app.services import shared_state as shared_state_service
from app.services import work_item as work_item_service
from app.services.ownership_scope import ownership_clause


def _sql(model, clause) -> str:
    return str(select(model.id).where(clause).compile(dialect=postgresql.dialect())).lower()


@pytest.mark.parametrize(
    ("vis", "expected"),
    [("mine", "mine"), ("shared", "shared_only"), ("company", "company"), ("all", None), (None, None), ("", None)],
)
def test_vis_resolves_to_the_ownership_filter(vis, expected):
    assert resolve_list_ownership(vis) == expected


@pytest.mark.parametrize("vis", ["min", "company_managed", "own", "everyone", "shared_only"])
def test_an_unknown_or_former_value_is_a_422_never_a_dropped_filter(vis):
    with pytest.raises(HTTPException) as exc:
        resolve_list_ownership(vis)
    assert exc.value.status_code == 422


def test_resolve_list_ownership_takes_vis_alone():
    """#5257: the former ``ownership`` parameter is no argument any more."""
    assert list(inspect.signature(resolve_list_ownership).parameters) == ["vis"]


def _work_item_clause(value, uid=None):
    return ownership_clause(
        value,
        user_uuid=uid or uuid.uuid4(),
        user_column=WorkItem.user_id,
        agent_columns=(WorkItem.owner_agent_id,),
        company_column=WorkItem.is_company_managed,
    )


def test_company_is_company_managed_and_not_mine():
    sql = _sql(WorkItem, _work_item_clause("company"))
    assert "work_items.is_company_managed is true" in sql
    assert sql.count("not (") == 1


def test_shared_only_excludes_company_managed_rows():
    sql = _sql(WorkItem, _work_item_clause("shared_only"))
    assert "work_items.is_company_managed is not true" in sql
    assert sql.count("not (") == 1


def test_a_resource_without_a_company_flag_has_an_empty_company():
    company = ownership_clause(
        "company", user_uuid=uuid.uuid4(), user_column=WorkItem.user_id, agent_columns=()
    )
    shared = ownership_clause(
        "shared_only", user_uuid=uuid.uuid4(), user_column=WorkItem.user_id, agent_columns=()
    )
    assert "false" in _sql(WorkItem, company)
    assert "is_company_managed" not in _sql(WorkItem, shared)


def test_work_items_and_shared_state_pass_their_company_flag():
    uid = uuid.uuid4()
    (clause,) = work_item_service._ownership_clauses("company", uid)
    assert "work_items.is_company_managed is true" in _sql(WorkItem, clause)
    state = shared_state_service._ownership_clause("company", uid)
    assert "is_company_managed is true" in _sql(SharedState, state)


def test_worksets_read_vis():
    user = SimpleNamespace(id=uuid.uuid4())
    (clause,) = worksets_api._owned(user, "company")
    assert "worksets.is_company_managed is true" in _sql(Workset, clause)
    assert worksets_api._owned(user, "all") == []
    assert worksets_api._owned(user, None) == []


@pytest.mark.parametrize(
    ("vis", "is_admin", "expected"),
    [
        ("mine", False, "mine"),
        # An admin's tasks that are not theirs split by the delegating agent.
        ("shared", True, "shared"),
        ("company", True, "company"),
        # A non-admin sees their own tasks only: Shared and Company are empty.
        ("shared", False, None),
        ("company", False, None),
        ("all", True, "all"),
        # All is what a non-admin can see, their own tasks, never a 403.
        ("all", False, "mine"),
        # An omitted vis is Mine.
        (None, False, "mine"),
        (None, True, "mine"),
    ],
)
def test_background_tasks_vis(vis, is_admin, expected):
    assert _task_scope_from_vis(vis, is_admin) == expected
