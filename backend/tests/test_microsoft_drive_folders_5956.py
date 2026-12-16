"""Folders in a named SharePoint document library (#5956).

``create_microsoft_drive_folder`` creates each missing segment in the drive of
the library it is given, ``upload_microsoft_drive_file`` takes the same
``library`` and ``move_microsoft_drive_file`` creates its destination on
``create_folder=true``. A fake Microsoft Graph is served through
``httpx.MockTransport`` (documented response shapes, no network, no token).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.integrations import file_delivery
from app.integrations.providers import microsoft as ms
from app.integrations.providers.microsoft import files
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

SITE = "/v1.0/sites/SITE1"
LIB = "/v1.0/drives/D2"


class FakeDrive:
    """A drive tree held in memory: GET by path, POST children, GET by id."""

    def __init__(self) -> None:
        self.folders: dict[str, str] = {}  # path -> id
        self.files: set[str] = set()
        self.requests: list[httpx.Request] = []
        self.library_found = True

    def _meta(self, path: str) -> dict[str, Any]:
        name = path.rsplit("/", 1)[-1]
        return {
            "id": self.folders[path],
            "name": name,
            "folder": {"childCount": 0},
            "webUrl": f"https://contoso.sharepoint.com/sites/s/Contracts/{path}",
            "parentReference": {"driveId": "D2", "path": "/drives/D2/root:"},
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == f"{SITE}/lists/Contracts/drive":
            if not self.library_found:
                return httpx.Response(404, json={"error": {"code": "itemNotFound", "message": "List not found"}})
            return httpx.Response(200, json={"id": "D2"})
        if request.method == "GET" and path.startswith(f"{LIB}/root:/"):
            rel = path.removeprefix(f"{LIB}/root:/").rstrip(":")
            if rel in self.files:
                return httpx.Response(200, json={"id": "F-" + rel, "name": rel, "file": {}})
            if rel in self.folders:
                return httpx.Response(200, json=self._meta(rel))
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        if request.method == "POST" and path.endswith("/children"):
            parent_id = "root" if path == f"{LIB}/root/children" else path.split("/items/")[1].split("/")[0]
            parent = "" if parent_id == "root" else next(p for p, i in self.folders.items() if i == parent_id)
            body = json.loads(request.content)
            assert body["folder"] == {} and body["@microsoft.graph.conflictBehavior"] == "fail"
            new = f"{parent}/{body['name']}" if parent else body["name"]
            if new in self.folders:
                return httpx.Response(409, json={"error": {"code": "nameAlreadyExists"}})
            self.folders[new] = f"ID{len(self.folders) + 1}"
            return httpx.Response(201, json=self._meta(new))
        if request.method == "GET" and path.startswith(f"{LIB}/items/"):
            item_id = path.removeprefix(f"{LIB}/items/")
            folder = next(p for p, i in self.folders.items() if i == item_id)
            return httpx.Response(200, json=self._meta(folder))
        if request.method == "PUT" and path.startswith(f"{LIB}/root:/"):
            return httpx.Response(
                201,
                json={
                    "id": "U1",
                    "name": "report.pdf",
                    "webUrl": "https://contoso.sharepoint.com/sites/s/Contracts/Beta/2026/report.pdf",
                    "parentReference": {"driveId": "D2"},
                },
            )
        raise AssertionError(f"no fake route for {request.method} {request.url}")

    def writes(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method in ("POST", "PUT", "PATCH", "DELETE")]


@pytest.fixture
def drive(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    fake = FakeDrive()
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


async def _call(name: str, **arguments: Any) -> ToolResult:
    executor = CallableToolExecutor()
    ms.build_tools("tok", executor)
    return await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))


@pytest.mark.asyncio
async def test_create_folder_in_a_named_library_creates_both_levels_and_reads_back(drive: FakeDrive) -> None:
    result = await _call("create_microsoft_drive_folder", site_id="SITE1", library="Contracts", path="Acme/2026")

    assert not result.is_error, result.content
    assert result.content.startswith("Created 2 folder(s) in library 'Contracts'; read back")
    assert "drive D2" in result.content
    assert "https://contoso.sharepoint.com/sites/s/Contracts/Acme/2026" in result.content
    assert set(drive.folders) == {"Acme", "Acme/2026"}
    posts = [r for r in drive.requests if r.method == "POST"]
    assert [r.url.path for r in posts] == [f"{LIB}/root/children", f"{LIB}/items/ID1/children"]


@pytest.mark.asyncio
async def test_create_folder_twice_returns_the_existing_folder(drive: FakeDrive) -> None:
    await _call("create_microsoft_drive_folder", site_id="SITE1", library="Contracts", path="Acme/2026")
    writes_before = len(drive.writes())

    again = await _call("create_microsoft_drive_folder", site_id="SITE1", library="Contracts", path="Acme/2026")

    assert not again.is_error, again.content
    assert again.content.startswith("The folder already exists in library 'Contracts'; nothing was created")
    assert len(drive.writes()) == writes_before


@pytest.mark.asyncio
async def test_create_folder_in_an_unknown_library_writes_nothing(drive: FakeDrive) -> None:
    drive.library_found = False

    result = await _call("create_microsoft_drive_folder", site_id="SITE1", library="Contracts", path="Acme")

    assert "has no document library 'Contracts'" in result.content
    assert "nothing was written" in result.content
    assert drive.writes() == []


@pytest.mark.asyncio
async def test_create_folder_without_parents_refuses_a_missing_parent(drive: FakeDrive) -> None:
    result = await _call(
        "create_microsoft_drive_folder", site_id="SITE1", library="Contracts", path="Acme/2026", create_parents=False
    )

    assert "parent folder 'Acme' does not exist" in result.content
    assert drive.writes() == []


@pytest.mark.asyncio
async def test_create_folder_refuses_a_file_on_the_path(drive: FakeDrive) -> None:
    drive.files.add("Acme")

    result = await _call("create_microsoft_drive_folder", site_id="SITE1", library="Contracts", path="Acme/2026")

    assert "'Acme' is a file, not a folder" in result.content
    assert drive.writes() == []


@pytest.mark.asyncio
async def test_create_folder_library_needs_a_site(drive: FakeDrive) -> None:
    result = await _call("create_microsoft_drive_folder", library="Contracts", path="Acme")

    assert "library needs the site_id" in result.content
    assert drive.requests == []


@pytest.mark.asyncio
async def test_upload_to_a_named_library_lands_in_its_drive(drive: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolved(_file_id: str, _ctx: Any) -> tuple[tuple[bytes, str, str], None]:
        return (b"%PDF-1.7", "report.pdf", "application/pdf"), None

    monkeypatch.setattr(files, "_resolve_platform_file", _resolved)

    result = await _call(
        "upload_microsoft_drive_file", file_id="f1", site_id="SITE1", library="Contracts", folder="Beta/2026"
    )

    assert not result.is_error, result.content
    assert "library 'Contracts' (drive D2)" in result.content
    puts = [r for r in drive.requests if r.method == "PUT"]
    assert [r.url.path for r in puts] == [f"{LIB}/root:/Beta/2026/report.pdf:/content"]


@pytest.mark.asyncio
async def test_upload_to_an_unknown_library_uploads_nothing(drive: FakeDrive, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolved(_file_id: str, _ctx: Any) -> tuple[tuple[bytes, str, str], None]:
        return (b"x", "a.txt", "text/plain"), None

    monkeypatch.setattr(files, "_resolve_platform_file", _resolved)
    drive.library_found = False

    result = await _call("upload_microsoft_drive_file", file_id="f1", site_id="SITE1", library="Contracts")

    assert "has no document library 'Contracts'" in result.content
    assert drive.writes() == []
