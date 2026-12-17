"""manage_openaev_finding delete and bulk_delete (xtm-one #6018).

OpenAEV #10476 (3.261216.0) added ``DELETE /api/tenants/{id}/findings/{finding}`` and
``POST /api/tenants/{id}/findings/delete``. The tests patch ``_common.safe_request``, the
transport behind ``_api``, answer the settings probe with a version and record every request.
"""

from types import SimpleNamespace

import pytest

from app.integrations.providers.openaev import _common, build_tools
from app.integrations.providers.openaev.findings import (
    FINDING_DELETE_MIN_VERSION,
    _delete_version_refusal,
)
from app.tools.base import CallableToolExecutor, ToolCall

BASE = "https://demo.openaev.io"
NEW = {"default_tenant_id": "t1", "platform_version": "3.261216.0"}
OLD = {"default_tenant_id": "t1", "platform_version": "3.261215.2"}


class _Resp:
    status_code = 200
    headers: dict = {}

    def __init__(self, data):
        self._data = data
        self.content = b"x"
        self.text = "x"

    def json(self):
        return self._data


class _Transport:
    """Answers settings and memberships; the finding routes from a small in-memory store."""

    def __init__(self, settings, *, findings=("f1", "f2"), deny=False):
        self.settings = settings
        self.findings = set(findings)
        self.deny = deny
        self.requests: list[tuple[str, str, object]] = []

    async def __call__(self, client, method, url, provider, action, **kwargs):
        if url == f"{BASE}/api/settings":
            return _Resp(self.settings), None
        if url == f"{BASE}/api/me/tenants":
            return _Resp([{"tenant_id": "t1"}]), None
        self.requests.append((method, url, kwargs.get("json")))
        if self.deny and method in ("delete", "post"):
            return None, (
                f"Error: {provider} access denied while trying to {action} — insufficient "
                "permissions or scopes. The user should check the integration permissions."
            )
        prefix = f"{BASE}/api/tenants/t1/findings/"
        if method == "delete" and url.startswith(prefix):
            fid = url[len(prefix) :]
            if fid not in self.findings:
                return None, f"Error: {provider} resource not found while trying to {action}."
            self.findings.discard(fid)
            return _Resp(None), None
        if method == "post" and url == f"{BASE}/api/tenants/t1/findings/delete":
            ids = kwargs["json"]["finding_ids"]
            deleted = [i for i in ids if i in self.findings]
            self.findings.difference_update(deleted)
            return _Resp(deleted), None
        if method == "get" and url.startswith(prefix):
            fid = url[len(prefix) :]
            if fid not in self.findings:
                return None, f"Error: {provider} resource not found while trying to {action}."
            return _Resp({"finding_id": fid, "finding_value": "v"}), None
        return _Resp({}), None


def _install(monkeypatch, settings, **kwargs):
    transport = _Transport(settings, **kwargs)
    monkeypatch.setattr(_common, "safe_request", transport)
    executor = CallableToolExecutor()
    build_tools(f"{BASE}||test-token", executor)
    return transport, executor


async def _run(executor, arguments):
    result = await executor.execute_tool(
        ToolCall(id="call-finding", name="manage_openaev_finding", arguments=arguments)
    )
    return result.content if hasattr(result, "content") else str(result)


def _writes(transport):
    return [(m, u) for m, u, _ in transport.requests if m in ("delete", "post")]


async def test_delete_removes_the_finding_and_get_then_answers_not_found(monkeypatch):
    transport, executor = _install(monkeypatch, NEW)

    answer = await _run(executor, {"action": "delete", "finding_id": "f1"})
    assert "Deleted finding f1" in answer
    assert _writes(transport) == [("delete", f"{BASE}/api/tenants/t1/findings/f1")]

    after = await _run(executor, {"action": "get", "finding_id": "f1"})
    assert "not found" in after


async def test_bulk_delete_answers_the_ids_deleted_and_names_the_skipped(monkeypatch):
    transport, executor = _install(monkeypatch, NEW)

    answer = await _run(executor, {"action": "bulk_delete", "finding_ids": ["f1", "f2", "nope"]})

    assert transport.requests[-1] == (
        "post",
        f"{BASE}/api/tenants/t1/findings/delete",
        {"finding_ids": ["f1", "f2", "nope"]},
    )
    assert "Deleted 2 of 3 finding(s)" in answer
    assert "Deleted: f1, f2" in answer
    assert "Skipped (unknown or outside the tenant): nope" in answer


async def test_bulk_delete_needs_ids(monkeypatch):
    transport, executor = _install(monkeypatch, NEW)
    answer = await _run(executor, {"action": "bulk_delete", "finding_ids": []})
    assert "finding_ids is required" in answer
    assert _writes(transport) == []


async def test_bulk_delete_refuses_more_than_the_openaev_cap(monkeypatch):
    transport, executor = _install(monkeypatch, NEW)
    answer = await _run(executor, {"action": "bulk_delete", "finding_ids": [f"f{i}" for i in range(1001)]})
    assert "at most 1000" in answer
    assert _writes(transport) == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "delete", "finding_id": "f1"},
        {"action": "bulk_delete", "finding_ids": ["f1"]},
    ],
)
async def test_a_403_names_the_missing_capability(monkeypatch, arguments):
    _, executor = _install(monkeypatch, NEW, deny=True)
    answer = await _run(executor, arguments)
    assert "access denied" in answer
    assert "DELETE_FINDINGS" in answer


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "delete", "finding_id": "f1"},
        {"action": "bulk_delete", "finding_ids": ["f1", "f2"]},
    ],
)
async def test_an_older_openaev_is_refused_with_the_version_and_nothing_sent(monkeypatch, arguments):
    transport, executor = _install(monkeypatch, OLD)
    answer = await _run(executor, arguments)
    assert "3.261215.2" in answer
    assert FINDING_DELETE_MIN_VERSION in answer
    assert "Nothing was sent" in answer
    assert transport.requests == []


async def test_an_unreadable_version_is_refused(monkeypatch):
    transport, executor = _install(monkeypatch, {"default_tenant_id": "t1"})
    answer = await _run(executor, {"action": "delete", "finding_id": "f1"})
    assert "could not be read" in answer
    assert transport.requests == []


def test_the_version_gate():
    assert _delete_version_refusal("3.261216.0") == ""
    assert _delete_version_refusal("3.261216.0-dev.abc1234") == ""
    assert _delete_version_refusal("4.0.0") == ""
    assert "3.261215.9" in _delete_version_refusal("3.261215.9")
    assert "2.4.0" in _delete_version_refusal("2.4.0")
    assert _delete_version_refusal("")


async def test_reads_are_unchanged(monkeypatch):
    transport, executor = _install(monkeypatch, NEW)
    await _run(executor, {"action": "summary", "finding_id": "f1"})
    assert transport.requests[0][:2] == ("get", f"{BASE}/api/tenants/t1/findings/f1/summary")


async def test_unknown_action_lists_the_deletes(monkeypatch):
    _, executor = _install(monkeypatch, NEW)
    answer = await _run(executor, {"action": "update", "finding_id": "f1"})
    assert "get, summary, delete, bulk_delete" in answer


async def test_register_without_capabilities_refuses_deletes(monkeypatch):
    from app.integrations.providers.openaev.findings import register

    transport = _Transport(NEW)
    monkeypatch.setattr(_common, "safe_request", transport)
    executor = CallableToolExecutor()
    register(BASE, SimpleNamespace(), executor)
    answer = await _run(executor, {"action": "delete", "finding_id": "f1"})
    assert "Nothing was sent" in answer
    assert transport.requests == []
