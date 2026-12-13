"""The Executions feeds refuse an unknown ``vis`` segment.

A filter that fell through every branch used to apply NO filter: a typo
returned everybody's runs, and a bulk "delete all matching" widened to every
visible matching run. The feeds read ``vis`` alone (the former ``ownership``
parameter is gone, #5257); every case here is refused before the database is
touched, so these tests need no database.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import assignments as assignments_api
from app.api.v1.assignments import _filtered_runs_query
from app.api.v1.flow_runs import list_all_flow_runs
from app.api.v1.schemas.assignment import BulkDeleteRunsRequest

BAD_VALUES = ["min", "everyone", "company_managed", "own"]


class _NoDB:
    """A session that fails the test if the handler reaches the database."""

    def __getattr__(self, name):
        raise AssertionError(f"the database was touched ({name}) before validation")


def _user(role: str = "user"):
    return SimpleNamespace(id=uuid.uuid4(), is_admin=role == "admin", role=role)


def _assert_refused(exc: pytest.ExceptionInfo, value: str) -> None:
    assert exc.value.status_code == 422
    assert f"`{value}`" in exc.value.detail


def test_the_query_builder_refuses_a_value_no_segment_maps_to():
    # Shared by the list, the count and the bulk delete; the routes only pass
    # what ``resolve_list_ownership`` answers, so anything else is a bug.
    for value in ("shared", "company_managed", "all"):
        with pytest.raises(ValueError):
            _filtered_runs_query(_user(), ownership=value)


def test_no_filter_is_none():
    user = _user()
    assert str(_filtered_runs_query(user, ownership=None)) == str(_filtered_runs_query(user))


@pytest.mark.parametrize("handler", [assignments_api.list_all_runs, assignments_api.count_runs, list_all_flow_runs])
def test_the_feeds_take_no_ownership_parameter(handler):
    """#5257: ``vis`` is the only visibility parameter of the run feeds."""
    params = inspect.signature(handler).parameters
    assert "vis" in params
    assert "ownership" not in params


def test_every_in_process_caller_of_the_run_feed_passes_only_its_parameters():
    """The bell calls ``list_all_runs`` directly: a removed keyword there is a 500 on
    every page (#5257 lab, ``ownership=None`` left in ``notification_feed``)."""
    import ast
    from pathlib import Path

    from app.services import notification_feed

    accepted = set(inspect.signature(assignments_api.list_all_runs).parameters)
    tree = ast.parse(Path(notification_feed.__file__).read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "list_all_runs"
    ]
    assert calls
    for call in calls:
        assert {k.arg for k in call.keywords} <= accepted


def test_the_bulk_delete_body_has_no_ownership_field():
    assert "ownership" not in BulkDeleteRunsRequest.model_fields
    assert "vis" in BulkDeleteRunsRequest.model_fields


@pytest.mark.asyncio
@pytest.mark.parametrize("value", BAD_VALUES)
async def test_the_flow_run_feed_refuses_before_touching_the_database(value):
    with pytest.raises(HTTPException) as exc:
        await list_all_flow_runs(
            limit=20,
            offset=0,
            status_filter=None,
            search=None,
            vis=value,
            db=_NoDB(),
            user=_user(),
        )
    _assert_refused(exc, value)


@pytest.fixture
def _a2a_scope_must_not_run(monkeypatch):
    async def _scope(_db, _user, _integration_id):
        raise AssertionError("the A2A scope was resolved before the filter was validated")

    monkeypatch.setattr(assignments_api, "_a2a_scope_for", _scope)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_a2a_scope_must_not_run")
@pytest.mark.parametrize("a2a_integration_id", [None, str(uuid.uuid4())], ids=["no-integration", "an-integration"])
async def test_the_assignment_run_list_and_count_refuse_an_unknown_value(
    a2a_integration_id,
):
    # The A2A variant resolves a scope that reads the database; the filter is
    # refused before it, the same way on every variant.
    with pytest.raises(HTTPException) as exc:
        await assignments_api.list_all_runs(
            limit=50,
            offset=0,
            vis="min",
            a2a_integration_id=a2a_integration_id,
            user=_user(),
            db=_NoDB(),
        )
    _assert_refused(exc, "min")

    with pytest.raises(HTTPException) as exc:
        await assignments_api.count_runs(
            vis="min",
            a2a_integration_id=a2a_integration_id,
            user=_user(),
            db=_NoDB(),
        )
    _assert_refused(exc, "min")


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "admin"])
async def test_a_bulk_delete_with_an_unknown_vis_deletes_nothing(role):
    body = BulkDeleteRunsRequest(all_matching_filters=True, vis="sharred")
    with pytest.raises(HTTPException) as exc:
        await assignments_api.bulk_delete_runs(body, user=_user(role), db=_NoDB())
    _assert_refused(exc, "sharred")
