"""The GitHub dataset import's agent tools (#3420): each calls its dataset route as the
calling administrator and hands the model a readable answer or refusal.

The routes are replaced by fakes recording what they were given; the routes
themselves are covered by ``tests/test_github_dataset_import.py``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import app.services.evaluation.github_dataset_tools as tools_module
import pytest
from app.api.v1 import datasets as datasets_api
from app.services.builtin_tool_wiring import PLATFORM_ADMIN_FUNCTIONS
from app.services.builtin_tools.evaluations import (EVALUATION_TOOL_NAMES,
                                                    build_evaluation_tools)
from app.services.hitl_whitelist_default import SHIPPED_DEFAULT_WHITELIST
from app.tools.base import ToolCall
from fastapi import HTTPException

pytestmark = pytest.mark.usefixtures("evaluation_enabled", "code_interpreter_enabled")

COMMIT = "b" * 40
NAMES = tools_module.GITHUB_DATASET_TOOL_NAMES


class _Session:
    def __init__(self, user):
        self.user = user

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, _query):
        return SimpleNamespace(scalar_one_or_none=lambda: self.user)


@pytest.fixture
def caller(monkeypatch):
    """The calling user (an administrator unless a test says otherwise)."""
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=True)
    monkeypatch.setattr(tools_module, "async_session", lambda: _Session(user))
    return user


def _executor(user_id: str):
    _defs, executor = build_evaluation_tools(db=object(), user_id=user_id)  # type: ignore[arg-type]
    return executor


async def _call(user, tool: str, **arguments):
    return await _executor(str(user.id)).execute_tool(ToolCall(id="1", name=tool, arguments=arguments))


def test_the_tools_are_evaluation_tools_for_administrators_and_never_whitelisted():
    assert NAMES <= EVALUATION_TOOL_NAMES
    assert NAMES <= PLATFORM_ADMIN_FUNCTIONS
    # Each reaches GitHub or runs code: a person approves it.
    assert not NAMES & SHIPPED_DEFAULT_WHITELIST


@pytest.mark.parametrize("name", sorted(NAMES))
async def test_a_caller_who_is_not_an_administrator_is_refused(caller, name):
    caller.is_admin = False
    arguments = {"repository": "o/r", "commit": COMMIT, "path": "a", "paths": ["a"], "code": "x"}

    result = await _call(caller, name, **arguments)

    assert result.is_error and "only admins" in result.content


async def test_inspect_lists_the_files_under_a_prefix(caller, monkeypatch):
    seen = {}

    async def fake_tree(*, repository, ref, _user):
        seen.update(repository=repository, ref=ref, user=_user)
        return {
            "repository": "o/r",
            "ref": "main",
            "commit": COMMIT,
            "default_branch": "main",
            "license": None,
            "truncated": False,
            "files": [
                {"path": "README.md", "size": 3},
                {"path": "Dataset/a.json", "size": 5},
                {"path": "Dataset/b.json", "size": 7},
                {"path": "Datasets/c.json", "size": 1},
            ],
        }

    monkeypatch.setattr(datasets_api, "github_tree", fake_tree)

    result = await _call(caller, "inspect_github_repository", repository="o/r", path_prefix="Dataset/", limit=1)

    answer = json.loads(result.content)
    assert seen == {"repository": "o/r", "ref": None, "user": caller}
    assert answer["commit"] == COMMIT and answer["license"] is None
    assert answer["readmes"] == ["README.md"]
    assert (answer["file_count"], answer["total_bytes"], answer["files_omitted"]) == (2, 12, 1)
    assert answer["files"] == [{"path": "Dataset/a.json", "size": 5}]


async def test_a_route_refusal_reaches_the_model(caller, monkeypatch):
    async def refused(**_kwargs):
        raise HTTPException(status_code=404, detail="GitHub has no repository o/r (or it is private).")

    monkeypatch.setattr(datasets_api, "github_file", refused)

    result = await _call(caller, "read_github_file", repository="o/r", commit=COMMIT, path="README.md")

    assert result.is_error and "GitHub has no repository" in result.content


async def test_a_preview_passes_the_script_and_returns_the_route_answer(caller, monkeypatch):
    seen = {}

    async def fake_preview(*, body, user, db, _ai_gate):
        seen.update(body=body, user=user)
        return {"error": None, "validation_error": "Unknown dataset family: X", "entry_count": 0}

    monkeypatch.setattr(datasets_api, "github_preview", fake_preview)

    result = await _call(
        caller,
        "preview_github_dataset_conversion",
        repository="o/r",
        commit=COMMIT,
        paths=["a.json"],
        code="write_dataset([])",
        preview_entries=99,
    )

    assert json.loads(result.content)["validation_error"] == "Unknown dataset family: X"
    assert seen["user"] is caller
    assert (seen["body"].paths, seen["body"].code, seen["body"].preview_entries) == (
        ["a.json"],
        "write_dataset([])",
        50,
    )


async def test_a_malformed_request_is_named(caller):
    result = await _call(
        caller,
        "preview_github_dataset_conversion",
        repository="o/r",
        commit="main",
        paths=["a"],
        code="x",
    )

    assert result.is_error and "commit" in result.content


async def test_an_import_answers_with_the_dataset_and_its_source_without_the_script(caller, monkeypatch):
    async def fake_import(*, body, user, db, _ai_gate):
        assert (body.name, body.ref) == ("STIXnet", "main")
        return {
            "id": "d1",
            "name": "STIXnet",
            "family": "STIX_BUNDLE",
            "entry_count": 52,
            "current_version": 1,
            "import_source": {"kind": "github", "repository": "o/r", "commit": COMMIT, "script": "long"},
        }

    monkeypatch.setattr(datasets_api, "github_import_dataset", fake_import)

    result = await _call(
        caller,
        "import_github_dataset",
        repository="o/r",
        commit=COMMIT,
        paths=["a.json"],
        code="x",
        ref="main",
        name="STIXnet",
    )

    answer = json.loads(result.content)
    assert answer["dataset_id"] == "d1" and answer["entry_count"] == 52
    assert answer["import_source"] == {"kind": "github", "repository": "o/r", "commit": COMMIT}


@pytest.mark.parametrize("interpreter_off", [False, True])
def test_the_conversion_tools_are_withheld_while_the_code_interpreter_is_off(monkeypatch, interpreter_off):
    """The conversion runs in the code interpreter's sandbox: with it off, the model is
    offered only what can work, reading the repository."""
    from app.core.config import settings
    from app.services.builtin_tool_catalog import withhold_evaluation_tools
    from app.services.evaluation.github_dataset_tools import \
        GITHUB_CONVERSION_TOOL_NAMES

    monkeypatch.setattr(settings, "disable_code_interpreter", interpreter_off)
    offered = {d.name for d in build_evaluation_tools(db=object(), user_id="u")[0]}  # type: ignore[arg-type]
    listed = {d["name"] for d in withhold_evaluation_tools({"platform": [{"name": n} for n in NAMES]})["platform"]}
    registry = {d.name for d in build_evaluation_tools(db=object(), user_id="u", include_withheld=True)[0]}  # type: ignore[arg-type]

    reading = NAMES - GITHUB_CONVERSION_TOOL_NAMES
    expected = reading if interpreter_off else NAMES
    assert offered & NAMES == expected
    assert listed == expected
    assert registry >= NAMES
