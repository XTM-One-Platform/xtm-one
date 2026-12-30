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

"""A rebase keeps the scope of its checkout (#7414).

The record holds the paths a request resolved to, the small directories its checks need included. Resolved
again at the ref, each one inside another check's directory took that directory whole: a ``frontend`` checkout
came back with all of ``backend/``.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Any

from app.services.sandbox_workspace.checkout import RECORD_NAME, CheckoutRecord, build_record, grown
from app.services.sandbox_workspace.repository import extract_tree
from app.tools.base import CallableToolExecutor, ToolResult
from tests.test_sandbox_workspace_tools import (  # noqa: F401  (fixture)
    _call,
    _compare_tool,
    _composite,
    _file_tool,
    _refs_archive_tool,
    _tar,
    store,
)

_CHECKS = b"""
[check.frontend-unit]
argv = ["yarn", "test"]
cwd = "frontend"
needs = ["backend/app/health", "backend/app/config.py"]

[check.backend-unit]
argv = ["python", "-m", "pytest"]
cwd = "backend"
"""

#: The same repository once its frontend check reads nothing of the backend.
_CHECKS_WITHOUT_NEEDS = _CHECKS.replace(b'needs = ["backend/app/health", "backend/app/config.py"]\n', b"")

_V1 = {
    ".xtm-one/checks.toml": _CHECKS,
    ".github/workflows/ci.yml": b"on: push\n",
    "frontend/package.json": b"{}\n",
    "frontend/src/app.ts": b"export const a = 1\n",
    "backend/pyproject.toml": b"[project]\n",
    "backend/app/config.py": b"C = 1\n",
    "backend/app/health/h.py": b"H = 1\n",
    "backend/app/models.py": b"a\nb\nc\nd\ne\n",
    "backend/app/other.py": b"O = 1\n",
    "backend/tests/test_x.py": b"def test_x(): ...\n",
}
_MAIN = {
    **_V1,
    "frontend/src/app.ts": b"export const a = 2\n",
    "backend/app/health/h.py": b"H = 2\n",
    "backend/app/models.py": b"a\nb\nc\nd\nE\n",
    "backend/app/other.py": b"O = 2\n",
}
_REST_OF_BACKEND = {"backend/app/other.py", "backend/tests/test_x.py"}


async def _checked_out(main: dict[str, bytes], sub_paths: list[str], **arguments: Any) -> tuple[Any, Any]:
    """A checkout of *sub_paths* at v1, in a workspace whose provider also serves *main*."""
    composite, executor = _composite(uuid.uuid4(), uuid.uuid4())
    trees = {ref: ("0a1b2c3", _V1) for ref in ("v1", "0a1b2c3")}
    trees |= {ref: ("9f9f9f9", main) for ref in ("main", "9f9f9f9")}
    trees["later"] = ("7e7e7e7", main)
    composite.add_tools(*_refs_archive_tool(trees, []))
    composite.add_tools(*_file_tool([], _V1))
    done = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/repo",
        ref="v1",
        sub_paths=sub_paths,
        path="repo",
        **arguments,
    )
    assert not done.is_error, done.content
    return composite, executor


async def _rebase(composite: Any, ref: str = "main") -> str:
    result = await _call(composite, "sandbox_checkout_rebase", checkout="repo", ref=ref)
    assert not result.is_error, result.content
    return str(result.content)


async def _grow(composite: Any, *paths: str) -> None:
    done = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/repo",
        path="repo",
        add_paths=list(paths),
    )
    assert not done.is_error, done.content


async def _held(executor: Any) -> set[str]:
    """The repository files the workspace holds under the checkout."""
    entries = await executor.session.entries(refresh=True)
    return {p.removeprefix("repo/") for p in map(str, entries)} - {RECORD_NAME}


async def _record(executor: Any) -> CheckoutRecord:
    return CheckoutRecord.from_json((await executor.session.get_bytes(f"repo/{RECORD_NAME}"))[1], path="repo")


async def _without_request(executor: Any) -> None:
    """Rewrite the record as a platform from before the request was recorded wrote it."""
    old = dataclasses.replace(await _record(executor), requested={})
    assert "requested" not in json.loads(old.to_json())
    await executor.session.put_bytes(f"repo/{RECORD_NAME}", old.to_json())


async def test_a_rebase_onto_the_same_checks_holds_the_same_files(store: Any) -> None:  # noqa: F811
    composite, executor = await _checked_out(_MAIN, ["frontend", ".xtm-one"])
    before, record = await _held(executor), await _record(executor)
    assert {"backend/app/health", "backend/app/config.py"} <= set(record.sub_paths)
    assert not before & _REST_OF_BACKEND
    answer = await _rebase(composite)
    assert await _held(executor) == before
    after = await _record(executor)
    assert (after.sub_paths, after.requested) == (record.sub_paths, {"frontend": False, ".xtm-one": False})
    assert "widened" not in answer
    # What the checkout holds followed the ref, the directory its check needs included.
    assert (await executor.session.get_bytes("repo/frontend/src/app.ts"))[1] == _MAIN["frontend/src/app.ts"]
    assert (await executor.session.get_bytes("repo/backend/app/health/h.py"))[1] == b"H = 2\n"


async def test_a_rebased_exact_file_stays_that_file_with_its_support_files(store: Any) -> None:  # noqa: F811
    composite, executor = await _checked_out(_MAIN, ["backend/app/models.py"], exact_files=True)
    before = await _held(executor)
    assert "backend/app/models.py" in before and not before & _REST_OF_BACKEND
    assert {".xtm-one/checks.toml", "backend/pyproject.toml"} <= before
    await _rebase(composite)
    assert await _held(executor) == before
    assert (await _record(executor)).sub_paths == ("backend/app/models.py",)
    assert (await executor.session.get_bytes("repo/backend/app/models.py"))[1] == _MAIN["backend/app/models.py"]


async def test_an_exact_file_the_ref_removed_does_not_widen_to_its_directory(store: Any) -> None:  # noqa: F811
    main = {path: data for path, data in _MAIN.items() if path != "backend/app/models.py"}
    composite, executor = await _checked_out(main, ["backend/app/models.py"], exact_files=True)
    before = await _held(executor)
    await _rebase(composite)
    assert await _held(executor) == before - {"backend/app/models.py"}


async def test_a_check_directory_the_ref_newly_declares_still_widens(store: Any) -> None:  # noqa: F811
    """The request is resolved at the ref: a check it adds around a requested path takes its directory."""
    docs = {"docs/guide/a.md": b"a\n", "docs/conf.py": b"X = 1\n"}
    main = {
        **_MAIN,
        **docs,
        ".xtm-one/checks.toml": _CHECKS + b'\n[check.docs]\nargv = ["mkdocs", "build"]\ncwd = "docs"\n',
    }
    composite, executor = _composite(uuid.uuid4(), uuid.uuid4())
    composite.add_tools(*_refs_archive_tool({"v1": ("0a1b2c3", {**_V1, **docs}), "main": ("9f9f9f9", main)}, []))
    done = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/repo",
        ref="v1",
        sub_paths=["frontend", "docs/guide"],
        path="repo",
    )
    assert not done.is_error, done.content
    assert "docs/conf.py" not in await _held(executor)
    answer = await _rebase(composite)
    assert "docs/guide widened to docs/ (the directory docs run from at the ref)." in answer
    held = await _held(executor)
    assert "docs/conf.py" in held and not held & _REST_OF_BACKEND
    record = await _record(executor)
    assert "docs" in record.sub_paths and "docs/guide" not in record.sub_paths


async def test_a_record_written_before_the_request_was_kept_is_not_widened(store: Any) -> None:  # noqa: F811
    composite, executor = await _checked_out(_MAIN, ["frontend", ".xtm-one"])
    before, sub_paths = await _held(executor), (await _record(executor)).sub_paths
    await _without_request(executor)
    await _rebase(composite)
    assert await _held(executor) == before
    assert (await _record(executor)).sub_paths == sub_paths
    assert (await executor.session.get_bytes("repo/backend/app/health/h.py"))[1] == b"H = 2\n"


async def test_a_checkout_widened_before_the_fix_keeps_what_it_holds(store: Any) -> None:  # noqa: F811
    composite, executor = await _checked_out(_MAIN, ["frontend", "backend"])
    before = await _held(executor)
    assert before >= _REST_OF_BACKEND
    await _without_request(executor)
    await _rebase(composite)
    assert await _held(executor) == before


async def test_a_file_grown_with_add_paths_survives_a_rebase_edited_or_not(store: Any) -> None:  # noqa: F811
    for edited in (False, True):
        composite, executor = await _checked_out(_MAIN, ["frontend"])
        await _grow(composite, "backend/app/models.py")
        assert (await _record(executor)).requested == {"frontend": False, "backend/app/models.py": True}
        if edited:
            await executor.session.put_bytes("repo/backend/app/models.py", b"A\nb\nc\nd\ne\n")
        before = await _held(executor)
        answer = await _rebase(composite)
        assert "conflict" not in answer.casefold(), answer
        assert await _held(executor) == before
        assert not before & _REST_OF_BACKEND
        merged = b"A\nb\nc\nd\nE\n" if edited else _MAIN["backend/app/models.py"]
        assert (await executor.session.get_bytes("repo/backend/app/models.py"))[1] == merged


async def test_a_branch_file_a_rebase_brought_in_does_not_widen_the_next_one(store: Any) -> None:  # noqa: F811
    feat = {**_V1, "backend/app/other.py": b"O = 'branch'\n"}
    main = {**_MAIN, "backend/app/other.py": _V1["backend/app/other.py"]}
    later = {**main, "frontend/src/app.ts": b"export const a = 3\n"}
    executor: Any
    composite, executor = _composite(uuid.uuid4(), uuid.uuid4())
    trees = {
        "feat": ("fe47fe4", feat),
        "main": ("9f9f9f9", main),
        "later": ("7e7e7e7", later),
        "0a1b2c3d": ("0a1b2c3d", _V1),
    }
    composite.add_tools(*_refs_archive_tool(trees, []))
    composite.add_tools(*_file_tool([], feat))
    definitions, _unused = _compare_tool("0a1b2c3d", [])
    compare = CallableToolExecutor()

    async def compare_github_commits(repo: str, base: str, head: str) -> ToolResult:
        first = head == "fe47fe4"
        files = [{"filename": "backend/app/other.py", "status": "modified"}] if first else []
        structured = {
            "merge_base": "0a1b2c3d" if first else "9f9f9f9",
            "status": "diverged" if first else "behind",
            "files": files,
            "files_capped": False,
        }
        return ToolResult(tool_call_id="", content="compare", structured=structured)

    compare.register("compare_github_commits", compare_github_commits)
    composite.add_tools(definitions, compare)
    done = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/repo",
        ref="feat",
        sub_paths=["frontend"],
        path="repo",
    )
    assert not done.is_error, done.content
    assert "backend/app/other.py" in await _rebase(composite)
    before = await _held(executor)
    assert "backend/app/other.py" in before and "backend/tests/test_x.py" not in before
    await _rebase(composite, "later")
    assert await _held(executor) == before
    assert (await executor.session.get_bytes("repo/backend/app/other.py"))[1] == b"O = 'branch'\n"
    assert (await executor.session.get_bytes("repo/frontend/src/app.ts"))[1] == later["frontend/src/app.ts"]


async def test_a_directory_the_ref_no_longer_needs_stays_in_the_checkout(store: Any) -> None:  # noqa: F811
    composite, executor = await _checked_out({**_MAIN, ".xtm-one/checks.toml": _CHECKS_WITHOUT_NEEDS}, ["frontend"])
    before = await _held(executor)
    assert "backend/app/health/h.py" in before
    await _rebase(composite)
    assert await _held(executor) == before
    assert "backend/app/health" in (await _record(executor)).sub_paths
    assert (await executor.session.get_bytes("repo/backend/app/health/h.py"))[1] == b"H = 2\n"


def test_the_tree_of_a_record_read_again_at_its_commit_is_the_tree_it_was_built_from() -> None:
    """The read ``_recovered`` checks a commit with, and the merge base's: the recorded files, nothing more."""
    data = _tar("0a1b2c3", _V1)
    first = extract_tree(data, sub_paths=["frontend"], max_bytes=1 << 20)
    record = build_record(
        provider="github",
        repository="acme/repo",
        ref="v1",
        commit="0a1b2c3",
        path="repo",
        sub_paths=first.sub_paths,
        files=first.files,
        requested={"frontend": False},
    )
    added = extract_tree(data, sub_paths=["backend/app/models.py"], max_bytes=1 << 20, exact_files=True)
    record = grown(record, sub_paths=added.sub_paths, files=added.files, requested=["backend/app/models.py"])
    record = CheckoutRecord.from_json(record.to_json(), path="repo")
    for held in (record, dataclasses.replace(record, requested={})):
        again = extract_tree(data, max_bytes=1 << 20, recorded=held)
        assert {path for path, _data in again.files} == set(record.files)
        assert set(again.sub_paths) == set(record.sub_paths)
        assert again.widened == []


def test_the_record_keeps_its_version_and_reads_a_malformed_request_as_none() -> None:
    """An older platform reads the record and ignores the key; a bump would make every checkout unusable."""
    record = build_record(
        provider="github",
        repository="acme/repo",
        ref="v1",
        commit="0a1b2c3",
        path="repo",
        sub_paths=["frontend"],
        files=[("frontend/a.ts", b"a\n")],
        requested={"frontend": False, "backend/x.py": True},
    )
    payload = json.loads(record.to_json())
    assert payload["version"] == 1
    assert CheckoutRecord.from_json(record.to_json(), path="repo").requested == {
        "frontend": False,
        "backend/x.py": True,
    }
    payload["requested"] = ["frontend"]
    assert CheckoutRecord.from_json(json.dumps(payload).encode(), path="repo").requested == {}
