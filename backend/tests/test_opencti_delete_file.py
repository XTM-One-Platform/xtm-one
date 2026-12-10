"""``delete_opencti_file`` removes one file attached to an entity (#4570).

* Only an entity file id ``import/ENTITY_TYPE/ENTITY_ID/FILE_NAME`` is
  accepted; anything else (an ``export/`` file, a global import, a path with
  ``..``) is refused with no request sent.
* The exact file id is sent to ``deleteImport``; the entity's files are read
  back and the remaining count reported.
* A file the entity does not carry is named and nothing is deleted.
* A GraphQL permission error is reported with the capability it needs, never
  swallowed into a success.
* The tool is a write, never staged in a draft: it is not in
  ``_DRAFT_REQUIRED_TOOLS`` and its description says so.

These drive the real ``_client`` / ``_graphql`` path with
``httpx.AsyncClient.request`` patched, like
``test_opencti_live_writes_labels_drafts.py``.
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.opencti import build_tools
from app.integrations.providers.opencti._common import _DRAFT_REQUIRED_TOOLS
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall

_FILE = "import/Report/r1/wrong.pdf"
_KEPT = "import/Report/r1/kept.pdf"


def _build():
    executor = CallableToolExecutor()
    definitions = build_tools("https://octi.test||static-token", executor)
    return executor, {d.name: d for d in definitions}


async def _drive(executor, arguments, answer):
    sent: list[tuple[str, dict]] = []

    async def _fake(self, method, url, **kwargs):
        body = kwargs.get("json") or {}
        query = body.get("query", "")
        variables = body.get("variables") or {}
        sent.append((query, variables))
        payload = answer(query, variables)
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    with patch.object(httpx.AsyncClient, "request", _fake):
        result = await executor.execute_tool(ToolCall(id="c", name="delete_opencti_file", arguments=arguments))
    return sent, result.content


def _files(ids):
    return {
        "data": {
            "stixCoreObject": {
                "id": "r1",
                "importFiles": {"edges": [{"node": {"id": i, "name": i.rsplit("/", 1)[-1]}} for i in ids]},
            }
        }
    }


def _store(initial):
    files = list(initial)

    def answer(query, variables):
        if "deleteImport" in query:
            name = variables.get("fileName")
            if name in files:
                files.remove(name)
            return {"data": {"deleteImport": True}}
        return _files(files)

    return answer


@pytest.mark.asyncio
async def test_sends_the_exact_file_id_and_reports_the_remaining_count():
    executor, _ = _build()
    sent, text = await _drive(executor, {"file_id": _FILE}, _store([_FILE, _KEPT]))
    deletes = [v for q, v in sent if "deleteImport" in q]
    assert deletes == [{"fileName": _FILE}]
    # The entity read is keyed on the id the file id names.
    assert all(v == {"id": "r1"} for q, v in sent if "deleteImport" not in q)
    assert f"`{_FILE}` deleted from entity r1" in text, text
    assert "Attached files remaining: 1." in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "file_id",
    [
        "export/Report/r1/report.pdf",
        "import/global/a.txt",
        "import/Report/../secret.txt",
        "import/Report/r1/../../x",
        "import/Report/r1/",
        "Report/r1/wrong.pdf",
        "import\\Report\\r1\\wrong.pdf",
        "",
    ],
)
async def test_an_id_that_is_no_entity_import_file_is_refused_with_no_call(file_id):
    executor, _ = _build()
    sent, text = await _drive(executor, {"file_id": file_id}, _store([_FILE]))
    assert sent == []
    assert text.startswith("Error:"), text
    assert "Nothing was deleted." in text


@pytest.mark.asyncio
async def test_a_file_the_entity_does_not_carry_is_named_and_nothing_is_deleted():
    executor, _ = _build()
    sent, text = await _drive(executor, {"file_id": _FILE}, _store([_KEPT]))
    assert not [q for q, _ in sent if "deleteImport" in q]
    assert f"`{_FILE}` is not attached to entity r1" in text, text
    assert "Nothing was deleted." in text


@pytest.mark.asyncio
async def test_an_unknown_entity_is_named_and_nothing_is_deleted():
    executor, _ = _build()

    def answer(query, variables):
        return {"data": {"stixCoreObject": None}}

    sent, text = await _drive(executor, {"file_id": _FILE}, answer)
    assert not [q for q, _ in sent if "deleteImport" in q]
    assert "cannot be found" in text and "Nothing was deleted." in text


@pytest.mark.asyncio
async def test_a_permission_error_is_reported_not_swallowed():
    executor, _ = _build()

    def answer(query, variables):
        if "deleteImport" in query:
            return {
                "errors": [{"message": "You are not allowed to do this.", "extensions": {"code": "FORBIDDEN_ACCESS"}}]
            }
        return _files([_FILE])

    _sent, text = await _drive(executor, {"file_id": _FILE}, answer)
    assert "not allowed" in text.lower(), text
    assert "KNOWLEDGE_KNASKIMPORT" in text
    assert "Nothing was deleted." in text
    assert "deleted from entity" not in text


def test_registered_as_a_write_outside_the_draft_gate():
    executor, definitions = _build()
    assert "delete_opencti_file" in definitions
    assert "delete_opencti_file" in executor._handlers
    assert infer_tool_type("delete_opencti_file") == "write"
    assert "delete_opencti_file" not in _DRAFT_REQUIRED_TOOLS
    assert "never staged in a draft" in definitions["delete_opencti_file"].description
