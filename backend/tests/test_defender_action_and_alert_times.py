"""Defender machine action and alert times reach the agent (#5716).

The machineAction resource names its times ``creationDateTimeUtc`` and
``lastUpdateDateTimeUtc``; the tools read ``creationDateTime`` and printed a
blank for every action. The Graph alert carries ``createdDateTime``, which
``get_defender_alert`` did not print. A time Defender leaves empty is written
"not returned by Defender", never a blank.

The tools run for real against a fake API served through
``httpx.MockTransport`` (documented response shapes, no network, no token).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.integrations.providers import defender
from app.tools.base import CallableToolExecutor, ToolCall

MDE = "api.securitycenter.microsoft.com"
GRAPH = "graph.microsoft.com"

# Shape of the public machineAction JSON sample (Defender for Endpoint API).
ACTION = {
    "id": "5382f7ea-7557-4ab7-9782-d50480024a4e",
    "type": "CollectInvestigationPackage",
    "scope": None,
    "requestor": "Analyst@TestPrd.onmicrosoft.com",
    "requestorComment": "test for docs",
    "requestSource": "Portal",
    "status": "Succeeded",
    "machineId": "7b1f4967d9728e5aa3c06a9e617a22a4a35a17b3",
    "computerDnsName": "desktop-01.contoso.com",
    "creationDateTimeUtc": "2026-12-14T09:35:59.3517441Z",
    "lastUpdateDateTimeUtc": "2026-12-14T09:41:12.0000000Z",
    "cancellationRequestor": None,
    "cancellationComment": None,
    "cancellationDateTimeUtc": None,
    "errorHResult": 0,
    "title": None,
    "externalID": None,
    "relatedFileInfo": None,
}


@pytest.fixture
def routes(monkeypatch) -> dict[tuple[str, str], Any]:
    table: dict[tuple[str, str], Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = table.get((request.url.host, request.url.path))
        if payload is None:
            raise AssertionError(f"no fake route for {request.method} {request.url}")
        return httpx.Response(200, json=payload)

    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(_handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return table


async def _run(name: str, **arguments: Any) -> str:
    executor = CallableToolExecutor()
    defender.build_tools("", executor, token_acquirer=AsyncMock(return_value="tok"))
    result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))
    assert not result.is_error, result.content
    return result.content


@pytest.mark.asyncio
async def test_listed_actions_carry_both_times_and_the_request_source(routes):
    routes[(MDE, "/api/machineactions")] = {"value": [ACTION]}

    out = await _run("list_defender_machine_actions")

    assert "Created: 2026-12-14T09:35:59" in out
    assert "Last updated: 2026-12-14T09:41:12" in out
    assert "Request source: Portal" in out
    assert "not returned by Defender" not in out


@pytest.mark.asyncio
async def test_one_action_carries_both_times_the_source_and_the_set_extras(routes):
    action = {
        **ACTION,
        "status": "Cancelled",
        "cancellationDateTimeUtc": "2026-12-14T09:40:00Z",
        "title": "Collect package after alert",
        "externalID": "ext-42",
        "relatedFileInfo": {"fileIdentifier": "a" * 40, "fileIdentifierType": "Sha1"},
    }
    routes[(MDE, f"/api/machineactions/{ACTION['id']}")] = action

    out = await _run("get_defender_machine_action", action_id=ACTION["id"])

    assert "Created: 2026-12-14T09:35:59 | Last updated: 2026-12-14T09:41:12" in out
    assert "Request source: Portal" in out
    assert "Cancelled: 2026-12-14T09:40:00" in out
    assert "Title: Collect package after alert" in out
    assert "External id: ext-42" in out
    assert f"Related file: {'a' * 40} (Sha1)" in out
    # Null properties print no line.
    assert "Scope:" not in out


@pytest.mark.asyncio
async def test_an_action_without_times_says_so_instead_of_a_blank(routes):
    bare = {k: v for k, v in ACTION.items() if not k.endswith("DateTimeUtc")}
    routes[(MDE, f"/api/machineactions/{ACTION['id']}")] = bare
    routes[(MDE, "/api/machineactions")] = {"value": [bare]}

    one = await _run("get_defender_machine_action", action_id=ACTION["id"])
    listed = await _run("list_defender_machine_actions")

    for out in (one, listed):
        assert "Created: not returned by Defender" in out
        assert "Last updated: not returned by Defender" in out


@pytest.mark.asyncio
async def test_an_action_with_the_older_field_names_still_shows_them(routes):
    legacy = {k: v for k, v in ACTION.items() if not k.endswith("DateTimeUtc")}
    legacy |= {"creationDateTime": "2026-12-01T08:00:00Z", "lastUpdateDateTime": "2026-12-01T08:05:00Z"}
    routes[(MDE, f"/api/machineactions/{ACTION['id']}")] = legacy

    out = await _run("get_defender_machine_action", action_id=ACTION["id"])

    assert "Created: 2026-12-01T08:00:00 | Last updated: 2026-12-01T08:05:00" in out


@pytest.mark.asyncio
async def test_an_alert_carries_its_creation_update_and_resolution_times(routes):
    routes[(GRAPH, "/v1.0/security/alerts_v2/da1")] = {
        "id": "da1",
        "title": "Suspicious PowerShell",
        "severity": "high",
        "status": "resolved",
        "createdDateTime": "2026-12-14T09:30:00.123Z",
        "lastUpdateDateTime": "2026-12-14T10:00:00Z",
        "resolvedDateTime": "2026-12-14T10:00:00Z",
        "firstActivityDateTime": "2026-12-14T09:29:00Z",
        "lastActivityDateTime": "2026-12-14T09:29:30Z",
    }

    out = await _run("get_defender_alert", alert_id="da1")

    assert "Created: 2026-12-14T09:30:00 | Last update: 2026-12-14T10:00:00" in out
    assert "Resolved: 2026-12-14T10:00:00" in out


@pytest.mark.asyncio
async def test_an_alert_without_times_says_so_and_prints_no_resolution(routes):
    routes[(GRAPH, "/v1.0/security/alerts_v2/da2")] = {"id": "da2", "title": "Open alert", "status": "new"}

    out = await _run("get_defender_alert", alert_id="da2")

    assert "Created: not returned by Defender | Last update: not returned by Defender" in out
    assert "Resolved:" not in out


def _evidence(kind: str, **properties: Any) -> dict[str, Any]:
    return {
        "@odata.type": f"#microsoft.graph.security.{kind}",
        "createdDateTime": "2026-12-14T09:30:00Z",
        "verdict": "suspicious",
        **properties,
    }


DEVICE = _evidence("deviceEvidence", deviceDnsName="desktop-01.contoso.com")


async def _alert_with(routes: dict[tuple[str, str], Any], *evidence: dict[str, Any]) -> str:
    routes[(GRAPH, "/v1.0/security/alerts_v2/da3")] = {
        "id": "da3",
        "title": "Credential theft tool",
        "severity": "high",
        "status": "new",
        "evidence": list(evidence),
    }
    out = await _run("get_defender_alert", alert_id="da3")
    assert "Alert: Credential theft tool (id: da3)" in out
    assert "high" in out
    assert f"Evidence ({len(evidence)}):" in out
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "printed"),
    [
        (
            _evidence("processEvidence", userAccount=None, imageFile={"fileName": None, "sha256": "ab" * 32}),
            f"[processEvidence] imageFile.sha256: {'ab' * 32}",
        ),
        (
            _evidence("processEvidence", imageFile=None, userAccount={"accountName": "svc-build"}),
            "[processEvidence] svc-build",
        ),
        (
            _evidence("processEvidence", imageFile=None, userAccount=None, processId=4242),
            "[processEvidence] processId: 4242",
        ),
        (
            _evidence("fileEvidence", fileDetails=None, mdeDeviceId="dev-1"),
            "[fileEvidence] mdeDeviceId: dev-1",
        ),
    ],
)
async def test_evidence_with_a_null_object_leaves_the_alert_readable(
    routes: dict[tuple[str, str], Any], row: dict[str, Any], printed: str
) -> None:
    """A null file, process image or account read as absent; the other rows stay (#6803)."""
    out = await _alert_with(routes, row, DEVICE)

    assert f"  {printed} — verdict: suspicious" in out
    assert "  [deviceEvidence] desktop-01.contoso.com — verdict: suspicious" in out


@pytest.mark.asyncio
async def test_an_evidence_row_without_identifier_names_its_properties_not_their_values(
    routes: dict[tuple[str, str], Any],
) -> None:
    out = await _alert_with(
        routes,
        _evidence("processEvidence", imageFile=None, userAccount=None, processCommandLine="tool /p hunter2"),
    )

    assert (
        "[processEvidence] no identifier returned by Defender (properties set: createdDateTime, processCommandLine)"
    ) in out
    assert "hunter2" not in out


@pytest.mark.asyncio
async def test_evidence_that_already_read_prints_the_same_rows(routes: dict[tuple[str, str], Any]) -> None:
    out = await _alert_with(
        routes,
        _evidence("fileEvidence", fileDetails={"fileName": "a.exe", "sha256": "ab" * 32}),
        _evidence("processEvidence", imageFile={"fileName": "b.exe"}, userAccount=None),
        _evidence("ipEvidence", ipAddress="192.0.2.1"),
        _evidence("urlEvidence", url="https://example.com/x"),
        _evidence("userEvidence", userAccount={"accountName": "jdoe"}),
        DEVICE,
    )

    assert out.split("Evidence (6):\n")[1].splitlines() == [
        "  [fileEvidence] a.exe — verdict: suspicious",
        "  [processEvidence] b.exe — verdict: suspicious",
        "  [ipEvidence] 192.0.2.1 — verdict: suspicious",
        "  [urlEvidence] https://example.com/x — verdict: suspicious",
        "  [userEvidence] jdoe — verdict: suspicious",
        "  [deviceEvidence] desktop-01.contoso.com — verdict: suspicious",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "last"), [(30, None), (34, "  ... and 4 more not listed")])
async def test_a_long_evidence_list_says_how_many_rows_are_not_listed(
    routes: dict[tuple[str, str], Any], count: int, last: str | None
) -> None:
    out = await _alert_with(routes, *([DEVICE] * count))

    assert out.count("[deviceEvidence]") == 30
    if last:
        assert out.splitlines()[-1] == last
    else:
        assert "not listed" not in out
