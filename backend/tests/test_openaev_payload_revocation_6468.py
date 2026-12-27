"""Agents revoke a threat arsenal action, lift the revocation, and see both (xtm-one #6468).

OpenAEV revokes a payload version on a tenant-prefixed route and reports it on
the action's versions; its status stops nothing. The fake below holds the
revocations the way ``PayloadRevocationService`` does.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import (
    autonomous,
    build_tools,
    core,
    injects,
    testing,
    threat_arsenal,
)
from app.integrations.providers.openaev._common import PlatformCapabilities
from app.integrations.providers.openaev.run_policy import RUN_POLICY
from app.services.builtin_tools import filtering
from app.tools.base import CallableToolExecutor, ToolCall, call_is_read_only

TOKEN = "https://demo.openaev.io||test-token"
TENANT = "t1"
_ARSENAL = "/api/threat_arsenals"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _OpenAEV:
    """Actions a1..a3 run payloads p1..p3; ``nmap`` is a native injector action."""

    def __init__(self, revoked: dict[str, str] | None = None, *, catalogue: tuple[str, ...] = ()) -> None:
        self.revoked = dict(revoked or {})
        self.catalogue = catalogue
        self.write_errors: dict[str, str] = {}
        self.versions_error = ""
        self.ignores_writes = False
        self.calls: list[tuple[str, str, Any, str]] = []

    @property
    def writes(self) -> list[tuple[str, str, Any, str]]:
        return [c for c in self.calls if c[0] != "get" and not c[1].endswith("/search")]

    def _row(self, action_id: str) -> dict[str, Any]:
        payload = action_id.replace("a", "p")
        return {
            "payload_id": payload,
            "payload_action_id": action_id,
            "payload_version": "1.0.0",
            "payload_revoked": payload in self.revoked,
            "payload_revoked_by_catalogue": payload in self.catalogue,
            "payload_revocation_reason": self.revoked.get(payload),
        }

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[Any, Any]:
        self.calls.append((method, path, kw.get("json"), kw.get("tenant_id", "")))
        if path.endswith("/versions"):
            action_id = path.split("/")[-2]
            if self.versions_error or action_id == "nmap":
                return None, self.versions_error or "HTTP 404: This action has no payload"
            # Another version of the same payload, revoked: never read as this action's own.
            other = {**self._row(action_id), "payload_id": "old", "payload_action_id": "older", "payload_revoked": True}
            return _Resp([other, self._row(action_id)]), None
        if path.endswith("/revocation"):
            payload = path.split("/")[-2]
            if payload in self.write_errors:
                return None, self.write_errors[payload]
            if not self.ignores_writes:
                if method == "post":
                    self.revoked[payload] = kw["json"]["payload_revocation_reason"]
                else:
                    self.revoked.pop(payload)
            return _Resp(None), None
        if path.endswith("/usages"):
            usage = {"usage_id": "i1", "usage_type": "inject", "usage_name": "Step", "usage_scenario_id": "s1"}
            return _Resp({"payload_usages": [usage], "payload_usages_hidden_count": 0}), None
        if path == f"{_ARSENAL}/search":
            rows = [
                {
                    "injector_contract_id": a,
                    "action_labels": {"en": a},
                    "action_payload": {"payload_id": p, "payload_type": "Command", "payload_status": "UNVERIFIED"},
                    "action_payload_revoked": p in self.revoked,
                }
                for a, p in (("a1", "p1"), ("a2", "p2"))
            ]
            return _Resp({"content": rows, "totalElements": 2}), None
        if path.startswith(f"{_ARSENAL}/"):
            action_id = path.split("/")[-1]
            if action_id == "nmap":
                return _Resp({"action_id": "nmap", "action_labels": {"en": "Nmap"}}), None
            return _Resp(
                {
                    "action_id": action_id,
                    "action_labels": {"en": action_id},
                    "action_source": "MANUAL",
                    "action_status": "VERIFIED",
                    "action_expectations": ["DETECTION"],
                }
            ), None
        return None, f"HTTP 404: unexpected {method} {path}"


async def _call(monkeypatch: pytest.MonkeyPatch, api: _OpenAEV, tool: str, arguments: dict[str, Any]) -> str:
    async def tenant_id(self: PlatformCapabilities) -> str:
        return TENANT

    monkeypatch.setattr(PlatformCapabilities, "tenant_id", tenant_id)
    for module in (autonomous, core, injects, testing, threat_arsenal):
        monkeypatch.setattr(module, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    return (await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))).content


async def _arsenal(monkeypatch: pytest.MonkeyPatch, api: _OpenAEV, **arguments: Any) -> str:
    return await _call(monkeypatch, api, "manage_openaev_threat_arsenal", arguments)


async def test_revoke_posts_on_the_tenant_route_and_reports_the_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    content = await _arsenal(monkeypatch, api, action="revoke", action_id="a1", reason=" Cleanup is incomplete ")
    assert api.writes == [
        ("post", "/api/payloads/p1/revocation", {"payload_revocation_reason": "Cleanup is incomplete"}, TENANT)
    ]
    assert content.startswith("revoke: 1 of 1 action(s) done, 0 not done.")
    assert "revoked, read back (payload p1, version 1.0.0; reason: Cleanup is incomplete)" in content
    assert "1 usage(s) of the action a1" in content


@pytest.mark.parametrize("arguments", [{"action_id": "a1"}, {"action_id": "a1", "reason": "  "}, {"reason": "Wrong"}])
async def test_revoke_without_a_reason_or_an_action_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    api = _OpenAEV()
    content = await _arsenal(monkeypatch, api, action="revoke", **arguments)
    assert "is required for action 'revoke'" in content
    assert api.calls == []


async def test_a_write_openaev_did_not_keep_is_never_reported_as_done(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    api.ignores_writes = True
    content = await _arsenal(monkeypatch, api, action="revoke", action_id="a1", reason="Wrong")
    assert "0 of 1 action(s) done, 1 not done" in content
    assert "reads back not revoked" in content


async def test_lift_deletes_and_reads_back(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV({"p1": "Wrong"})
    content = await _arsenal(monkeypatch, api, action="lift_revocation", action_id="a1")
    assert api.writes == [("delete", "/api/payloads/p1/revocation", None, TENANT)]
    assert "1 of 1 action(s) done" in content
    assert "revocation lifted, read back" in content


async def test_a_catalogue_revocation_answers_openaevs_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV({"p1": "Withdrawn"}, catalogue=("p1",))
    api.write_errors["p1"] = "HTTP 400: Revoked by Filigran: cannot be lifted"
    content = await _arsenal(monkeypatch, api, action="lift_revocation", action_id="a1")
    assert "0 of 1 action(s) done" in content
    assert "a tenant cannot lift that" in content
    assert "Revoked by Filigran: cannot be lifted" in content


async def test_a_state_already_reached_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV({"p1": "Wrong"})
    assert "already revoked" in await _arsenal(monkeypatch, api, action="revoke", action_id="a1", reason="Again")
    assert "nothing to lift" in await _arsenal(monkeypatch, api, action="lift_revocation", action_id="a2")
    assert api.writes == []


async def test_one_failure_in_a_batch_hides_neither_success(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    api.write_errors["p2"] = "HTTP 500: boom"
    content = await _arsenal(
        monkeypatch, api, action="revoke", action_id="a1", action_ids=["a1", "a2", "a3"], reason="Replaced"
    )
    assert content.startswith("revoke: 2 of 3 action(s) done, 1 not done.")
    assert "- a1: revoked, read back" in content
    assert "- a2: failed: HTTP 500: boom" in content
    assert "- a3: revoked, read back" in content
    assert set(api.revoked) == {"p1", "p3"}


async def test_a_batch_over_the_cap_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    content = await _arsenal(
        monkeypatch, api, action="revoke", action_ids=[f"a{n}" for n in range(51)], reason="Replaced"
    )
    assert "at most 50 actions" in content
    assert api.calls == []


async def test_a_native_action_is_refused_with_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    content = await _arsenal(monkeypatch, api, action="revoke", action_id="nmap", reason="Wrong")
    assert "native injector action: it has no payload" in content
    assert api.writes == []


async def test_an_unreadable_version_is_not_called_native(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    api.versions_error = "HTTP 503: unavailable"
    content = await _arsenal(monkeypatch, api, action="revoke", action_id="a1", reason="Wrong")
    assert "could not be read (HTTP 503: unavailable)" in content
    assert "native" not in content
    assert api.writes == []


async def test_a_403_names_the_missing_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    api.write_errors["p1"] = "HTTP 403: Forbidden"
    content = await _arsenal(monkeypatch, api, action="revoke", action_id="a1", reason="Wrong")
    assert "REVOKE_THREAT_ARSENALS" in content


async def test_list_and_get_show_the_status_and_the_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV({"p1": "Cleanup is incomplete"})
    first, second = (await _arsenal(monkeypatch, api, action="list")).split("[Action] ")[1:]
    assert "Status: UNVERIFIED" in first
    assert "REVOKED: do not use" in first
    assert "Status: UNVERIFIED" in second
    assert "Revoked: no" in second

    got = await _arsenal(monkeypatch, api, action="get", action_id="a1")
    assert "Status: VERIFIED" in got
    assert "REVOKED: do not use" in got
    assert "reason: Cleanup is incomplete" in got
    assert "Revoked: no" in await _arsenal(monkeypatch, api, action="get", action_id="a2")


async def test_get_says_when_the_revocation_was_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV()
    api.versions_error = "HTTP 503: unavailable"
    assert "Revoked: unknown" in await _arsenal(monkeypatch, api, action="get", action_id="a1")
    assert "Revoked:" not in await _arsenal(monkeypatch, api, action="get", action_id="nmap")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("manage_openaev_inject", {"action": "create", "scope": "scenario", "parent_id": "s1"}),
        ("add_openaev_inject_to_scenario", {"scenario_id": "s1"}),
        ("create_openaev_atomic_testing", {}),
        ("manage_openaev_atomic_testing", {"action": "create"}),
        ("author_openaev_attack_path_step", {"run_id": "r1"}),
    ],
)
async def test_an_inject_on_a_revoked_action_is_refused_before_any_write(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    api = _OpenAEV({"p1": "Cleanup is incomplete"})
    content = await _call(monkeypatch, api, tool, {**arguments, "title": "Step", "injector_contract_id": "a1"})
    assert content.startswith("Refused: the action a1 is REVOKED (reason: Cleanup is incomplete)")
    assert api.writes == []


def test_revoke_and_lift_are_writes() -> None:
    tools = {t.name: t for t in build_tools(TOKEN, CallableToolExecutor())}
    arsenal = tools["manage_openaev_threat_arsenal"]
    enum = arsenal.input_schema["properties"]["action"]["enum"]
    for action in ("revoke", "lift_revocation"):
        assert action in enum
        assert not call_is_read_only(arsenal, {"action": action})
        assert action in RUN_POLICY.library.write_actions
    assert filtering.is_product_write_tool(arsenal)


@pytest.mark.parametrize("read_only", [True, False])
async def test_a_consulted_specialist_cannot_revoke(monkeypatch: pytest.MonkeyPatch, read_only: bool) -> None:
    api = _OpenAEV()
    advisory = filtering.set_advisory_writes(True)
    consult = filtering.set_advisory_arsenal_read_only(read_only)
    try:
        content = await _arsenal(monkeypatch, api, action="revoke", action_id="a1", reason="Wrong")
    finally:
        filtering.reset_advisory_arsenal_read_only(consult)
        filtering.reset_advisory_writes(advisory)
    assert "not allowed for a consulted specialist" in content
    assert api.calls == []


async def test_the_orchestrator_revokes_only_what_its_run_created(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filtering, "orchestrator_may_delete_action", lambda action_id: action_id == "a1")
    api = _OpenAEV()
    content = await _arsenal(monkeypatch, api, action="revoke", action_ids=["a1", "a2"], reason="Wrong")
    assert content.startswith("Refused to revoke a2")
    assert api.calls == []
