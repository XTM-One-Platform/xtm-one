"""Microsoft drive sharing: share an item with people or by link, list its permissions, revoke one.

The tools run against a fake Microsoft Graph served through
``httpx.MockTransport`` (documented response shapes, no network, no token).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.integrations import file_delivery
from app.integrations.providers import microsoft as ms
from app.services.integration_read_only import withhold_write_tools
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

DRIVE = "/v1.0/drives/D1"
FOLDER = "/v1.0/me/drive/root:/Legal"
FILE = "/v1.0/me/drive/root:/Legal/Terms.docx"
ORG = "/v1.0/organization"
ME = "/v1.0/me"


class FakeGraph:
    def __init__(self) -> None:
        self.routes: list[tuple[str, str, Any]] = []
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, response: Any) -> None:
        self.routes.insert(0, (method.upper(), path, response))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for method, path, response in self.routes:
            if request.method == method and request.url.path == path:
                answer: httpx.Response = response(request) if callable(response) else response
                return answer
        raise AssertionError(f"no fake route for {request.method} {request.url}")

    def calls(self, method: str, path: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and (not path or r.url.path == path)]


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    async def _public(url: str) -> str:
        return url

    monkeypatch.setattr(file_delivery, "validate_outbound_url_async", _public)
    return fake


def _json(payload: Any, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: httpx.Response(status, json=payload)


def _folder() -> dict[str, Any]:
    return {
        "id": "F1",
        "name": "Legal",
        "folder": {"childCount": 3},
        "webUrl": "https://contoso-my.sharepoint.com/Legal",
        "parentReference": {"driveId": "D1", "id": "ROOT", "path": "/drives/D1/root:"},
    }


def _file() -> dict[str, Any]:
    return {
        "id": "I1",
        "name": "Terms.docx",
        "file": {"mimeType": "x"},
        "webUrl": "https://contoso-my.sharepoint.com/Legal/Terms.docx",
        "parentReference": {"driveId": "D1", "id": "F1", "path": "/drives/D1/root:/Legal"},
    }


OWNER = {
    "id": "OWN",
    "roles": ["owner"],
    "grantedToV2": {"user": {"email": "office@contoso.com", "displayName": "Office"}},
}


def _grant(perm_id: str, email: str, role: str, name: str = "Ana") -> dict[str, Any]:
    return {"id": perm_id, "roles": [role], "grantedToV2": {"user": {"email": email, "displayName": name}}}


def _org(*domains: str) -> Callable[[httpx.Request], httpx.Response]:
    return _json({"value": [{"verifiedDomains": [{"name": d} for d in domains]}]})


def _executor() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    ms.build_tools("tok", executor)
    return executor


async def _call(name: str, executor: CallableToolExecutor | None = None, **arguments: Any) -> ToolResult:
    return await (executor or _executor()).execute_tool(ToolCall(id="c1", name=name, arguments=arguments))


def _sharing(graph: FakeGraph, item_path: str, item: dict[str, Any], granted: list[dict[str, Any]]) -> list[Any]:
    """Route a share of *item*: Graph grants *granted*, then lists them beside the owner."""
    base = f"{DRIVE}/items/{item['id']}"
    graph.on("GET", item_path, _json(item))
    graph.on("GET", base, _json(item))
    perms: list[Any] = [OWNER]

    def _invite(_request: httpx.Request) -> httpx.Response:
        perms.extend(granted)
        return httpx.Response(200, json={"value": granted})

    graph.on("POST", f"{base}/invite", _invite)
    graph.on("GET", f"{base}/permissions", lambda _r: httpx.Response(200, json={"value": list(perms)}))
    return perms


# ── share ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_share_a_folder_read_only_grants_and_reads_the_grant_back(graph: FakeGraph) -> None:
    graph.on("GET", ORG, _org("contoso.com"))
    _sharing(graph, FOLDER, _folder(), [_grant("P9", "ana@contoso.com", "read")])

    result = await _call("share_microsoft_drive_item", recipients=["Ana@Contoso.com"], item_path="Legal")

    assert not result.is_error, result.content
    assert result.content.startswith(
        "Shared the folder (and its content) with 1 person(s) as read (no invitation email)"
    ), result.content
    assert "Ana <ana@contoso.com> | roles: read | direct | id: P9" in result.content
    assert "OWN" not in result.content
    body = json.loads(graph.calls("POST")[0].content)
    assert body == {
        "recipients": [{"email": "ana@contoso.com"}],
        "requireSignIn": True,
        "sendInvitation": False,
        "roles": ["read"],
    }


@pytest.mark.asyncio
async def test_share_a_file_for_write_with_an_invitation_and_message(graph: FakeGraph) -> None:
    graph.on("GET", ORG, _org("contoso.com"))
    _sharing(graph, FILE, _file(), [_grant("P7", "bo@contoso.com", "write", "Bo")])

    result = await _call(
        "share_microsoft_drive_item",
        recipients="bo@contoso.com",
        role="write",
        item_path="Legal/Terms.docx",
        send_invitation=True,
        message="For the review",
    )

    assert result.content.startswith("Shared the file with 1 person(s) as write (invitation email sent)"), (
        result.content
    )
    assert "Bo <bo@contoso.com> | roles: write | direct | id: P7" in result.content
    body = json.loads(graph.calls("POST")[0].content)
    assert body["roles"] == ["write"]
    assert body["sendInvitation"] is True
    assert body["message"] == "For the review"


@pytest.mark.asyncio
async def test_share_outside_the_organization_is_refused_and_nothing_is_written(graph: FakeGraph) -> None:
    graph.on("GET", ORG, _org("contoso.com", "contoso.fr"))
    _sharing(graph, FOLDER, _folder(), [])

    result = await _call(
        "share_microsoft_drive_item", recipients=["ana@contoso.com", "eve@gmail.com"], item_path="Legal"
    )

    assert "outside the organization's domains (contoso.com, contoso.fr): eve@gmail.com" in result.content
    assert "nothing was shared" in result.content
    assert graph.calls("POST") == []


@pytest.mark.asyncio
async def test_share_outside_the_organization_with_allow_external(graph: FakeGraph) -> None:
    _sharing(graph, FOLDER, _folder(), [_grant("P5", "eve@gmail.com", "read", "Eve")])

    result = await _call(
        "share_microsoft_drive_item", recipients=["eve@gmail.com"], item_path="Legal", allow_external=True
    )

    assert "Eve <eve@gmail.com> | roles: read | direct | id: P5" in result.content, result.content
    assert graph.calls("GET", ORG) == []


@pytest.mark.asyncio
async def test_share_falls_back_to_the_accounts_own_domain_when_the_organization_is_unreadable(
    graph: FakeGraph,
) -> None:
    graph.on("GET", ORG, _json({"error": {"code": "Authorization_RequestDenied", "message": "denied"}}, 403))
    graph.on("GET", ME, _json({"mail": "office@contoso.com"}))
    _sharing(graph, FOLDER, _folder(), [])

    result = await _call("share_microsoft_drive_item", recipients=["eve@gmail.com"], item_path="Legal")

    assert "outside the organization's domains (contoso.com): eve@gmail.com" in result.content, result.content
    assert graph.calls("POST") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"recipients": ["not-an-email"]}, "is not an email address"),
        ({"recipients": []}, "give recipients"),
        ({"recipients": ["ana@contoso.com"], "role": "owner"}, "role is 'read' or 'write'"),
        ({"recipients": ["ana@contoso.com"], "message": "hi"}, "pass send_invitation=true"),
    ],
)
async def test_share_refuses_bad_arguments_before_any_call(
    graph: FakeGraph, arguments: dict[str, Any], expected: str
) -> None:
    result = await _call("share_microsoft_drive_item", item_path="Legal", **arguments)

    assert expected in result.content, result.content
    assert graph.requests == []


@pytest.mark.asyncio
async def test_share_reports_a_grant_that_does_not_read_back(graph: FakeGraph) -> None:
    graph.on("GET", ORG, _org("contoso.com"))
    graph.on("GET", FOLDER, _json(_folder()))
    graph.on("POST", f"{DRIVE}/items/F1/invite", _json({"value": []}))
    graph.on("GET", f"{DRIVE}/items/F1/permissions", _json({"value": [OWNER]}))

    result = await _call("share_microsoft_drive_item", recipients=["ana@contoso.com"], item_path="Legal")

    assert "no grant reads back for ana@contoso.com" in result.content, result.content


# ── link ──────────────────────────────────────────────────────────────────

LINK_URL = "https://contoso-my.sharepoint.com/:f:/g/abc123"
EXPIRY = "2099-01-31T18:00:00Z"


def _link(link_type: str = "view", scope: str = "organization", **extra: Any) -> dict[str, Any]:
    return {
        "id": "L9",
        "roles": ["write" if link_type == "edit" else "read"],
        "link": {"type": link_type, "scope": scope, "webUrl": LINK_URL},
        **extra,
    }


def _linking(graph: FakeGraph, link: dict[str, Any], status: int = 201) -> list[Any]:
    """Route a createLink on the folder: Graph answers *link* with *status*, then lists it."""
    base = f"{DRIVE}/items/F1"
    graph.on("GET", FOLDER, _json(_folder()))
    perms: list[Any] = [OWNER]

    def _create(_request: httpx.Request) -> httpx.Response:
        perms.append(link)
        return httpx.Response(status, json=link)

    def _delete(_request: httpx.Request) -> httpx.Response:
        perms.remove(link)
        return httpx.Response(204)

    graph.on("POST", f"{base}/createLink", _create)
    graph.on("DELETE", f"{base}/permissions/L9", _delete)
    graph.on("GET", f"{base}/permissions", lambda _r: httpx.Response(200, json={"value": list(perms)}))
    return perms


@pytest.mark.asyncio
async def test_a_link_is_a_view_link_for_the_organization_by_default_and_the_scope_is_sent(graph: FakeGraph) -> None:
    _linking(graph, _link(expirationDateTime="0001-01-01T00:00:00Z"))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal")

    assert not result.is_error, result.content
    assert result.content.startswith("Created a sharing link on the folder (and its content)"), result.content
    assert "Only people signed in to the organization can use it." in result.content
    assert (
        f"sharing link (view, scope organization) | roles: read | direct | id: L9 | no expiry | url: {LINK_URL}"
        in result.content
    )
    assert "Warning" not in result.content
    assert "password" not in result.content
    assert json.loads(graph.calls("POST")[0].content) == {"type": "view", "scope": "organization"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("link_type", "can_change"), [("view", False), ("edit", True)])
async def test_an_anonymous_link_is_made_when_asked_and_says_who_can_open_it(
    graph: FakeGraph, link_type: str, can_change: bool
) -> None:
    _linking(graph, _link(link_type, "anonymous"))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal", scope="anonymous", link_type=link_type)

    assert "Anyone holding this link opens the folder (and its content) without signing in" in result.content
    assert ("and can change it" in result.content) is can_change
    assert json.loads(graph.calls("POST")[0].content) == {"type": link_type, "scope": "anonymous"}


@pytest.mark.asyncio
async def test_an_expiry_is_sent_in_utc_and_read_back(graph: FakeGraph) -> None:
    _linking(graph, _link(expirationDateTime="2099-01-31T18:00:00.0000000Z"))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal", expires_at="2099-01-31T19:00:00+01:00")

    assert json.loads(graph.calls("POST")[0].content)["expirationDateTime"] == EXPIRY
    assert f"| expires {EXPIRY} |" in result.content, result.content
    assert "Warning" not in result.content


@pytest.mark.asyncio
async def test_an_existing_link_without_the_expiry_asked_is_never_reported_as_expiring(graph: FakeGraph) -> None:
    _linking(graph, _link(), status=200)

    result = await _call("create_microsoft_drive_item_link", item_path="Legal", expires_at=EXPIRY)

    assert result.content.startswith("No new link was created: Microsoft Graph returned a sharing link that already")
    assert f"not the link asked for: expires {EXPIRY} was asked, the link has no expiry" in result.content
    assert "revoke this one with remove_microsoft_drive_item_permission" in result.content
    assert "id: L9 | no expiry |" in result.content


@pytest.mark.asyncio
async def test_a_link_of_another_type_and_scope_is_reported_as_different(graph: FakeGraph) -> None:
    _linking(graph, _link("edit", "anonymous"))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal")

    assert "type view was asked, the link has edit" in result.content, result.content
    assert "scope organization was asked, the link has anonymous" in result.content
    assert "without signing in, outside the organization included, and can change it." in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"password": "secret"}, "only on a personal OneDrive"),
        ({"scope": "users"}, "Use share_microsoft_drive_item"),
        ({"scope": ""}, "scope is 'organization' or 'anonymous'"),
        ({"link_type": "embed"}, "link_type is 'view' or 'edit'"),
        ({"expires_at": "2020-01-01T00:00:00Z"}, "is in the past"),
        ({"expires_at": "next week"}, "is not a date and time with its offset"),
        ({"expires_at": "2099-01-31"}, "is not a date and time with its offset"),
    ],
)
async def test_a_link_with_bad_arguments_is_refused_before_any_call(
    graph: FakeGraph, arguments: dict[str, Any], expected: str
) -> None:
    result = await _call("create_microsoft_drive_item_link", item_path="Legal", **arguments)

    assert result.is_error
    assert expected in result.content, result.content
    assert "no link was created" in result.content
    assert graph.requests == []


def test_the_link_tool_offers_no_password() -> None:
    definitions = {d.name: d for d in ms.build_tools("tok", CallableToolExecutor())}

    assert "password" not in definitions["create_microsoft_drive_item_link"].input_schema["properties"]


@pytest.mark.asyncio
async def test_a_policy_refusal_keeps_graphs_error_and_makes_no_other_link(graph: FakeGraph) -> None:
    _linking(graph, _link())
    refusal = {"error": {"code": "accessDenied", "message": "Sharing is disabled for this site"}}
    graph.on("POST", f"{DRIVE}/items/F1/createLink", _json(refusal, 403))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal", scope="anonymous")

    assert result.is_error
    assert "Sharing is disabled for this site" in result.content, result.content
    assert "No link was created, and no narrower one was made instead" in result.content
    assert "sharing policy may forbid links of scope 'anonymous'" in result.content
    assert "scope 'organization'" in result.content
    assert len(graph.calls("POST")) == 1


@pytest.mark.asyncio
async def test_a_server_error_never_says_that_no_link_was_created(graph: FakeGraph) -> None:
    _linking(graph, _link())
    graph.on("POST", f"{DRIVE}/items/F1/createLink", _json({}, 500))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal")

    assert "Whether a link was created is not known" in result.content, result.content
    assert "No link was created" not in result.content


@pytest.mark.asyncio
async def test_a_link_that_does_not_read_back_is_an_error_that_still_names_it(graph: FakeGraph) -> None:
    _linking(graph, _link())
    graph.on("GET", f"{DRIVE}/items/F1/permissions", _json({"value": [OWNER]}))

    result = await _call("create_microsoft_drive_item_link", item_path="Legal")

    assert result.is_error
    assert "it was not read back (the item's permissions do not list it)" in result.content, result.content
    assert f"id: L9 | no expiry | url: {LINK_URL}" in result.content


@pytest.mark.asyncio
async def test_a_created_link_is_revoked_with_the_id_answered(graph: FakeGraph) -> None:
    perms = _linking(graph, _link())
    await _call("create_microsoft_drive_item_link", item_path="Legal")

    result = await _call("remove_microsoft_drive_item_permission", permission_id="L9", item_path="Legal")

    assert result.content.startswith("Removed the permission; read back: it no longer lists"), result.content
    assert perms == [OWNER]


@pytest.mark.asyncio
async def test_the_links_url_is_not_written_to_the_logs(graph: FakeGraph, caplog: pytest.LogCaptureFixture) -> None:
    _linking(graph, _link("view", "anonymous"))

    with caplog.at_level("DEBUG"):
        result = await _call("create_microsoft_drive_item_link", item_path="Legal", scope="anonymous")

    assert LINK_URL in result.content
    assert LINK_URL not in caplog.text


# ── list ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_names_direct_inherited_and_link_permissions(graph: FakeGraph) -> None:
    graph.on("GET", FILE, _json(_file()))
    inherited = {**_grant("P2", "ana@contoso.com", "read"), "inheritedFrom": {"path": "/drives/D1/root:/Legal"}}
    link = {"id": "L1", "roles": ["read"], "link": {"type": "view", "scope": "organization"}}
    graph.on("GET", f"{DRIVE}/items/I1/permissions", _json({"value": [OWNER, inherited, link]}))

    result = await _call("list_microsoft_drive_item_permissions", item_path="Legal/Terms.docx")

    assert result.content.startswith("3 permission(s) on the item."), result.content
    assert "Office <office@contoso.com> | roles: owner | direct | id: OWN" in result.content
    assert "Ana <ana@contoso.com> | roles: read | inherited from Legal | id: P2" in result.content
    assert "sharing link (view, scope organization) | roles: read | direct | id: L1" in result.content


@pytest.mark.asyncio
async def test_list_answers_the_url_and_expiry_of_each_link(graph: FakeGraph) -> None:
    graph.on("GET", FILE, _json(_file()))
    people = {
        **_link("edit", "users", hasPassword=True),
        "id": "L2",
        "grantedToIdentitiesV2": [{"user": {"email": "ana@contoso.com", "displayName": "Ana"}}],
    }
    value = [OWNER, _link(expirationDateTime=EXPIRY), people]
    graph.on("GET", f"{DRIVE}/items/I1/permissions", _json({"value": value}))

    result = await _call("list_microsoft_drive_item_permissions", item_path="Legal/Terms.docx")

    assert f"id: L9 | expires {EXPIRY} | url: {LINK_URL}" in result.content, result.content
    assert (
        "Ana <ana@contoso.com> | roles: write | direct | id: L2 | by sharing link (edit, scope users) "
        f"| no expiry | password required | url: {LINK_URL}"
    ) in result.content
    assert "id: OWN\n" in result.content


# ── revoke ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_revokes_a_direct_grant_and_reads_it_gone(graph: FakeGraph) -> None:
    graph.on("GET", FOLDER, _json(_folder()))
    perms: list[Any] = [OWNER, _grant("P9", "ana@contoso.com", "read")]
    graph.on("GET", f"{DRIVE}/items/F1/permissions", lambda _r: httpx.Response(200, json={"value": list(perms)}))

    def _delete(_request: httpx.Request) -> httpx.Response:
        perms.pop()
        return httpx.Response(204)

    graph.on("DELETE", f"{DRIVE}/items/F1/permissions/P9", _delete)

    result = await _call("remove_microsoft_drive_item_permission", permission_id="P9", item_path="Legal")

    assert result.content.startswith("Removed the permission; read back: it no longer lists"), result.content
    assert "Ana <ana@contoso.com> | roles: read | direct | id: P9" in result.content
    assert len(graph.calls("DELETE")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ({**_grant("P2", "ana@contoso.com", "read"), "inheritedFrom": {"path": "/drives/D1/root:"}}, "inherited"),
        ({**OWNER, "id": "P2"}, "owner's permission is never removed"),
    ],
)
async def test_remove_refuses_inherited_and_owner_permissions(
    graph: FakeGraph, permission: dict[str, Any], expected: str
) -> None:
    graph.on("GET", FILE, _json(_file()))
    graph.on("GET", f"{DRIVE}/items/I1/permissions", _json({"value": [permission]}))

    result = await _call("remove_microsoft_drive_item_permission", permission_id="P2", item_path="Legal/Terms.docx")

    assert expected in result.content, result.content
    assert graph.calls("DELETE") == []


@pytest.mark.asyncio
async def test_remove_refuses_an_unknown_permission_id(graph: FakeGraph) -> None:
    graph.on("GET", FILE, _json(_file()))
    graph.on("GET", f"{DRIVE}/items/I1/permissions", _json({"value": [OWNER]}))

    result = await _call("remove_microsoft_drive_item_permission", permission_id="P404", item_path="Legal/Terms.docx")

    assert "holds no permission with that id" in result.content
    assert graph.calls("DELETE") == []


# ── read-only binding and classification ──────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool",
    ["share_microsoft_drive_item", "create_microsoft_drive_item_link", "remove_microsoft_drive_item_permission"],
)
async def test_a_read_only_binding_withholds_the_sharing_writes(tool: str) -> None:
    executor = CallableToolExecutor()
    definitions = withhold_write_tools(ms.build_tools("tok", executor), executor, integration_label="Microsoft")

    names = {definition.name for definition in definitions}
    assert tool not in names
    assert "list_microsoft_drive_item_permissions" in names
    result = await _call(tool, executor, item_path="Legal", recipients=["ana@contoso.com"], permission_id="P9")
    assert result.is_error
    assert result.content.startswith(f"Refused: {tool}")


@pytest.mark.parametrize(
    ("tool", "kind"),
    [
        ("share_microsoft_drive_item", "write"),
        ("create_microsoft_drive_item_link", "write"),
        ("remove_microsoft_drive_item_permission", "write"),
        ("list_microsoft_drive_item_permissions", "read"),
    ],
)
def test_sharing_tools_are_classified(tool: str, kind: str) -> None:
    assert infer_tool_type(tool) == kind
