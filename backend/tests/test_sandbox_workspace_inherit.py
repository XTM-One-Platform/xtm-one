"""A background task gets the workspace files its spawning turn names (#6354)."""

from __future__ import annotations

import uuid

import pytest

from app.services.sandbox_workspace import inherit
from app.services.sandbox_workspace import session as session_module
from app.services.sandbox_workspace.inherit import (
    WORKSPACE_INHERIT_KEY,
    copy_for_task,
    copy_paths,
    inherit_metadata,
    parse_paths,
)
from app.services.sandbox_workspace.manifest import Limits
from app.services.sandbox_workspace.session import WorkspaceSession
from app.services.sandbox_workspace.store import MemoryWorkspaceStore, WorkspaceScope

MB = 1024 * 1024


@pytest.fixture(autouse=True)
def _workspace_on(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "code_interpreter_workspace_enabled", True)


@pytest.fixture
def store(monkeypatch) -> MemoryWorkspaceStore:
    memory = MemoryWorkspaceStore()
    monkeypatch.setattr(session_module, "default_store", lambda: memory)
    return memory


def _session(store: MemoryWorkspaceStore, scope: WorkspaceScope) -> WorkspaceSession:
    return WorkspaceSession(scope, store=store, limits=Limits(quota_bytes=64 * MB, max_files=1000))


def test_parse_paths_normalizes_and_refuses():
    assert parse_paths(None) == ([], "")
    assert parse_paths("workspace/x.json") == (["x.json"], "")
    assert parse_paths(["workspace/ai/", "ai", "b.txt"]) == (["ai", "b.txt"], "")
    assert parse_paths([1])[1].startswith("workspace_paths must be")
    assert "'..'" in parse_paths(["../etc/passwd"])[1]
    assert "at most" in parse_paths([f"f{i}" for i in range(inherit.MAX_PATHS + 1)])[1]


def test_inherit_metadata_names_the_spawning_scope():
    run = uuid.uuid4()
    entry = inherit_metadata(["x.json"], conversation_id=None, assignment_run_id=str(run))
    assert entry == {"paths": ["x.json"], "conversation_id": None, "assignment_run_id": str(run)}
    conversation = uuid.uuid4()
    entry = inherit_metadata(["x.json"], conversation_id=str(conversation), assignment_run_id=str(run))
    assert entry["conversation_id"] == str(conversation) and entry["assignment_run_id"] is None
    assert inherit_metadata([], conversation_id=None, assignment_run_id=str(run)) is None


async def test_copy_paths_files_directories_missing_and_kept(store):
    user = uuid.uuid4()
    parent = _session(store, WorkspaceScope(user_id=user, conversation_id=uuid.uuid4()))
    await parent.put_bytes("x.json", b'{"a": 1}')
    await parent.put_bytes("ai/ledger_batch_1.json", b"[1]")
    await parent.put_bytes("ai/ledger_batch_2.json", b"[2]")
    await parent.put_bytes("other.txt", b"no")
    task = _session(store, WorkspaceScope(user_id=user, assignment_run_id=uuid.uuid4()))
    await task.put_bytes("ai/ledger_batch_2.json", b"mine")

    report = await copy_paths(parent, task, ["x.json", "ai", "gone.csv"])

    assert report.files == ["x.json", "ai/ledger_batch_1.json"]
    assert report.kept == ["ai/ledger_batch_2.json"]
    assert report.missing == ["gone.csv"]
    assert (await task.get_bytes("x.json"))[1] == b'{"a": 1}'
    assert (await task.get_bytes("ai/ledger_batch_2.json"))[1] == b"mine"
    assert "other.txt" not in await task.entries(refresh=True)
    # The spawning workspace is only read.
    assert set(await parent.entries(refresh=True)) == {
        "x.json",
        "ai/ledger_batch_1.json",
        "ai/ledger_batch_2.json",
        "other.txt",
    }
    note = report.note()
    assert "workspace/x.json" in note and "Not found" in note and "workspace/gone.csv" in note


async def test_copy_paths_stops_at_the_file_cap(store, monkeypatch):
    monkeypatch.setattr(inherit, "MAX_FILES", 2)
    user = uuid.uuid4()
    parent = _session(store, WorkspaceScope(user_id=user, conversation_id=uuid.uuid4()))
    for i in range(3):
        await parent.put_bytes(f"d/{i}.txt", b"x")
    task = _session(store, WorkspaceScope(user_id=user, assignment_run_id=uuid.uuid4()))
    report = await copy_paths(parent, task, ["d"])
    assert report.files == ["d/0.txt", "d/1.txt"] and report.skipped == ["d/2.txt"]
    assert "Left out" in report.note()


async def test_copy_for_task_parent_writes_task_reads(store):
    """The acceptance: a parent writes workspace/x.json, its task's workspace holds it."""
    user = uuid.uuid4()
    parent_run = uuid.uuid4()
    parent = WorkspaceSession(WorkspaceScope(user_id=user, assignment_run_id=parent_run))
    await parent.put_bytes("workspace/x.json", b"{}")
    task_run = uuid.uuid4()
    metadata = {
        WORKSPACE_INHERIT_KEY: inherit_metadata(["x.json"], conversation_id=None, assignment_run_id=str(parent_run))
    }

    note = await copy_for_task(metadata, user_id=str(user), assignment_run_id=str(task_run))

    task = WorkspaceSession(WorkspaceScope(user_id=user, assignment_run_id=task_run))
    assert (await task.get_bytes("x.json"))[1] == b"{}"
    assert "workspace/x.json" in note
    # A resumed attempt copies nothing again and gives the same list.
    again = await copy_for_task(metadata, user_id=str(user), assignment_run_id=str(task_run))
    assert "workspace/x.json" in again


async def test_copy_for_task_another_person_is_not_copied(store):
    owner = uuid.uuid4()
    parent_run = uuid.uuid4()
    await WorkspaceSession(WorkspaceScope(user_id=owner, assignment_run_id=parent_run)).put_bytes("x.json", b"{}")
    metadata = {
        WORKSPACE_INHERIT_KEY: inherit_metadata(["x.json"], conversation_id=None, assignment_run_id=str(parent_run))
    }
    note = await copy_for_task(metadata, user_id=str(uuid.uuid4()), assignment_run_id=str(uuid.uuid4()))
    assert note.startswith("Workspace files of the spawning run: not copied")


async def test_copy_for_task_nothing_named():
    assert await copy_for_task({}, user_id=str(uuid.uuid4()), assignment_run_id=str(uuid.uuid4())) == ""
    assert await copy_for_task(None, user_id=None, assignment_run_id=None) == ""
