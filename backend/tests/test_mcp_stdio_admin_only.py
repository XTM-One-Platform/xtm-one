"""``STDIO_MCP_SERVERS_ADMIN_ONLY``: who may add a stdio MCP server, where stdio servers may run.

Off by default, and then nothing changes: everyone who may add an MCP server
adds, edits and imports a stdio one. On, only an administrator does; the saved
servers keep starting in both cases, and the Security Audit names those owned
by people who are not administrators.
"""

from __future__ import annotations

import ast
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import mcp_servers, security_audit
from app.api.v1.schemas.mcp_server import ImportMCPServerRequest, MCPServerCreate, MCPServerUpdate
from app.core.config import Settings, settings
from app.core.security_options import SECURITY_OPTIONS
from app.tools import mcp_client
from app.tools.mcp_client import STDIO_ADMIN_ONLY_MESSAGE, stdio_edit_refusal, stdio_server_refusal
from tests.app_sources import modules


@pytest.fixture
def stdio_allowed(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", False)


@pytest.fixture
def admin_only(monkeypatch, stdio_allowed):
    monkeypatch.setattr(settings, "stdio_mcp_servers_admin_only", True)


def _person(*, is_admin: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=is_admin, role="admin" if is_admin else "user")


def _saved(**extra: Any) -> SimpleNamespace:
    fields = {"transport": "stdio", "command": "node", "args": ["server.js"], "env_enc": None}
    return SimpleNamespace(**{**fields, **extra})


def test_the_option_is_off_unless_the_environment_turns_it_on(monkeypatch):
    monkeypatch.delenv("STDIO_MCP_SERVERS_ADMIN_ONLY", raising=False)
    assert Settings().stdio_mcp_servers_admin_only is False
    monkeypatch.setenv("STDIO_MCP_SERVERS_ADMIN_ONLY", "true")
    assert Settings().stdio_mcp_servers_admin_only is True
    assert "stdio_mcp_servers_admin_only" not in SECURITY_OPTIONS


# --- off: what worked before still works -------------------------------------


def test_by_default_anyone_adds_and_edits_a_stdio_server(stdio_allowed):
    assert stdio_server_refusal("stdio", is_admin=False) is None
    changes = {"command": "python", "args": ["other.py"], "env": {"TOKEN": "x"}}
    assert stdio_edit_refusal(_saved(), changes, is_admin=False) is None


async def test_a_saved_server_starts_whoever_owns_it(monkeypatch, admin_only):
    # The option never stops a saved server: only adding and changing one.
    class _SpawnedError(Exception):
        pass

    def _spawn(*_args: Any, **_kwargs: Any) -> None:
        raise _SpawnedError

    monkeypatch.setattr(mcp_client, "stdio_client", _spawn)
    monkeypatch.setattr(mcp_client, "_resolve_stdio_command", lambda command, args: (command, list(args)))
    runtime = mcp_client.MCPServerRuntime(name="Local", transport="stdio", command="node", args=[], server_id="s-1")
    with pytest.raises(_SpawnedError):
        await mcp_client.MCPConnection(runtime).connect(force=True)


# --- on: administrators only -------------------------------------------------


def test_only_an_administrator_adds_a_stdio_server(admin_only):
    assert stdio_server_refusal("stdio", is_admin=False) == STDIO_ADMIN_ONLY_MESSAGE
    assert stdio_server_refusal("stdio", is_admin=True) is None
    for transport in ("sse", "streamable_http"):
        assert stdio_server_refusal(transport, is_admin=False) is None


def test_the_deployment_switch_refuses_administrators_too(monkeypatch, admin_only):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    assert stdio_server_refusal("stdio", is_admin=True) == mcp_client.STDIO_DISABLED_MESSAGE


@pytest.mark.parametrize(
    "changes",
    [
        {"command": "python"},
        {"args": ["other.js"]},
        {"args": []},
        {"env": {"TOKEN": "x"}},
    ],
)
def test_only_an_administrator_changes_what_a_stdio_server_runs(admin_only, changes):
    assert stdio_edit_refusal(_saved(), changes, is_admin=False) == STDIO_ADMIN_ONLY_MESSAGE
    assert stdio_edit_refusal(_saved(), changes, is_admin=True) is None


def test_clearing_the_stored_environment_is_a_change(admin_only):
    assert stdio_edit_refusal(_saved(env_enc="stored"), {"env": {}}, is_admin=False) == STDIO_ADMIN_ONLY_MESSAGE


def test_a_form_sent_back_unchanged_is_accepted(admin_only):
    same = {"transport": "stdio", "command": "node", "args": ["server.js"], "env": {}}
    assert stdio_edit_refusal(_saved(), same, is_admin=False) is None
    assert stdio_edit_refusal(_saved(args=None), {"args": []}, is_admin=False) is None


def test_a_remote_server_is_edited_by_anyone_until_it_becomes_stdio(admin_only):
    remote = _saved(transport="sse", command=None, args=None)
    assert stdio_edit_refusal(remote, {"command": "node"}, is_admin=False) is None
    assert stdio_edit_refusal(remote, {"transport": "stdio"}, is_admin=False) == STDIO_ADMIN_ONLY_MESSAGE


async def test_the_form_and_the_import_refuse_a_new_stdio_server(admin_only):
    with pytest.raises(HTTPException) as created:
        await mcp_servers.create_mcp_server(
            MCPServerCreate(name="Local", transport="stdio", command="node"),
            request=None,
            user=_person(),
            db=None,
            _agentic_gate=None,
        )
    bundle = ImportMCPServerRequest(version=1, mcp_server={"name": "Local", "transport": "stdio", "command": "node"})
    with pytest.raises(HTTPException) as imported:
        await mcp_servers.import_mcp_server(bundle, request=None, user=_person(), db=None)
    for refused in (created, imported):
        assert (refused.value.status_code, refused.value.detail) == (422, STDIO_ADMIN_ONLY_MESSAGE)


async def test_the_form_refuses_another_command_and_leaves_the_server_alone(monkeypatch, admin_only):
    srv = _saved(id=uuid.uuid4(), name="Local")

    async def _entity(*_args: Any, **_kwargs: Any) -> Any:
        return srv

    async def _nothing(*_args: Any, **_kwargs: Any) -> list[str]:
        return []

    monkeypatch.setattr(mcp_servers, "get_manageable_entity", _entity)
    monkeypatch.setattr(mcp_servers, "get_user_group_ids", _nothing)
    monkeypatch.setattr(mcp_servers, "require_vault_writer", _nothing)
    with pytest.raises(HTTPException) as refused:
        await mcp_servers.update_mcp_server(
            str(srv.id), MCPServerUpdate(command="python"), request=None, user=_person(), db=None
        )
    assert (refused.value.status_code, refused.value.detail) == (422, STDIO_ADMIN_ONLY_MESSAGE)
    assert srv.command == "node"


def test_every_check_says_who_is_asking():
    # A call that leaves the person out would refuse administrators while the option is on.
    silent = [
        f"{name}:{node.lineno}"
        for name, module in modules()
        for node in ast.walk(module)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "stdio_server_refusal"
        and "is_admin" not in {keyword.arg for keyword in node.keywords}
    ]
    assert silent == []


# --- the Security Audit ------------------------------------------------------


class _AuditDB:
    def __init__(self, *rows: SimpleNamespace) -> None:
        self._rows = list(rows)

    async def execute(self, _stmt: Any) -> Any:
        return SimpleNamespace(all=lambda: self._rows)


def _row(name: str, *, role: str | None = "user", company: bool = False) -> SimpleNamespace:
    email = f"{name.lower()}@example.com" if role else None
    return SimpleNamespace(id=uuid.uuid4(), name=name, email=email, role=role, is_company_managed=company)


async def _findings(*rows: SimpleNamespace) -> list[security_audit.AuditFinding]:
    findings: list[security_audit.AuditFinding] = []
    await security_audit._check_stdio_mcp_servers(_AuditDB(*rows), findings)
    return findings


async def test_the_audit_names_the_stdio_servers_of_other_people(stdio_allowed):
    theirs = _row("Files")
    finding = (await _findings(theirs, _row("Ops", role="admin"), _row("Shared", company=True)))[0]
    assert (finding.id, finding.severity) == ("tools.stdio_mcp_servers_of_other_people", "warning")
    assert finding.title.startswith("1 stdio MCP server(s)")
    assert f"Files (files@example.com, {theirs.id})" in finding.description
    assert "Ops" not in finding.description
    assert "Shared" not in finding.description
    assert "STDIO_MCP_SERVERS_ADMIN_ONLY=true" in (finding.recommendation or "")


async def test_the_audit_still_names_them_once_the_option_is_on(admin_only):
    finding = (await _findings(_row("Files")))[0]
    assert finding.severity == "warning"
    assert "STDIO_MCP_SERVERS_ADMIN_ONLY" not in (finding.recommendation or "")


async def test_the_audit_passes_when_only_administrators_own_one(stdio_allowed):
    assert [f.severity for f in await _findings(_row("Ops", role="admin"))] == ["pass"]
    assert await _findings() == []


async def test_the_audit_says_nothing_while_no_stdio_server_may_run(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    assert await _findings(_row("Files")) == []
