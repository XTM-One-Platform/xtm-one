"""#6836: the second pass of an Intune software read on a throttled tenant.

The pass starts while the tenant is still closed: a device throttled again goes back to the end of the
queue until a time budget is spent, so the first ones are no longer left unread on every run. Every wait
runs on a virtual clock: no real sleep.
"""

from __future__ import annotations

import asyncio
import math
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.organization_asset import OrganizationAssetSbom
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store
from app.services.inventory import platform_import as imp
from app.services.inventory.connectors import microsoft
from app.services.organization.profile import AssetEntry
from tests.virtual_time import VirtualTimeLoop

SLACK = {"value": [{"displayName": "Slack", "version": "4", "publisher": "Slack"}]}


class _Resp:
    def __init__(self, status: int, payload: dict[str, Any] | None = None, retry_after: float = 0) -> None:
        self.status_code = status
        self._payload = payload or {}
        self.headers = {"Retry-After": str(retry_after)} if retry_after else {}

    def json(self) -> dict[str, Any]:
        return self._payload


class _Tenant:
    """A tenant of *devices* machines that throttles every software read until *opens_at* seconds."""

    def __init__(self, devices: int, *, opens_at: float, retry_after: float, broken: str = "") -> None:
        self.devices, self.opens_at, self.retry_after, self.broken = devices, opens_at, retry_after, broken
        self.reads: list[tuple[float, str]] = []

    async def get(self, url: str, headers: dict[str, str]) -> _Resp:
        if not url.endswith("/detectedApps"):
            return _Resp(200, {"value": [{"id": f"d{i:03}", "deviceName": f"PC-{i:03}"} for i in range(self.devices)]})
        now, device = asyncio.get_running_loop().time(), url.split("/")[-2]
        self.reads.append((now, device))
        if now < self.opens_at:
            return _Resp(429, retry_after=self.retry_after)
        return _Resp(400) if device == self.broken else _Resp(200, SLACK)


def _first_pass_s(devices: int, retry_after: float) -> float:
    """How long the first pass takes when every one of its reads is throttled past every wait."""
    return math.ceil(devices / microsoft._APP_CONCURRENCY) * microsoft._RETRIES * retry_after


def _read(tenant: _Tenant, monkeypatch: pytest.MonkeyPatch) -> tuple[microsoft.EndpointRead, float]:
    """The read of *tenant* and when it ended, on the virtual clock."""

    async def run() -> tuple[microsoft.EndpointRead, float]:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(microsoft, "time", SimpleNamespace(monotonic=loop.time))
        return await microsoft.read_intune("t", {}, limit=1000, client=tenant), loop.time()

    return asyncio.run(run(), loop_factory=VirtualTimeLoop)


# 90 devices: the tenant observed. 6 and 2: a pass short enough to end before the tenant opens again, had it
# stopped on a round that reads nothing new.
@pytest.mark.parametrize("devices", [90, 6, 2])
def test_every_device_is_read_when_the_tenant_opens_during_the_second_pass(
    devices: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = _Tenant(devices, opens_at=_first_pass_s(devices, 8) + 107, retry_after=8)
    read, _ended = _read(tenant, monkeypatch)
    assert read.error is None
    assert read.software_unread == set() and read.software_error == ""
    assert len(read.software) == read.software_rows == devices


@pytest.mark.parametrize("retry_after", [8, 30])
def test_the_second_pass_ends_within_its_budget_when_the_tenant_never_opens(
    retry_after: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = _Tenant(90, opens_at=math.inf, retry_after=retry_after)
    read, ended = _read(tenant, monkeypatch)
    one_device = microsoft._RETRIES * retry_after
    assert ended - _first_pass_s(90, retry_after) <= microsoft._APP_RETRY_BUDGET_S + one_device
    # Every device is unread, the ones the budget never reached included: none is taken for "no software".
    assert read.software == {} and len(read.software_unread) == 90
    assert read.software_error == "intune: throttled, retry later"


def test_a_device_failing_for_another_reason_in_the_second_pass_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens_at = _first_pass_s(6, 8)
    tenant = _Tenant(6, opens_at=opens_at, retry_after=8, broken="d003")
    read, _ended = _read(tenant, monkeypatch)
    assert read.software_unread == {"d003"} and read.software_error == "intune: HTTP 400"
    assert [device for at, device in tenant.reads if at >= opens_at].count("d003") == 1


def test_the_plan_names_the_unread_devices_up_to_the_sample_size() -> None:
    rows = [
        AssetEntry.model_validate(microsoft.intune_device_row({"id": f"d{i:03}", "deviceName": f"PC-{i:03}"}))
        for i in reversed(range(40))
    ]
    unread = {f"d{i:03}" for i in range(5, 35)}
    read = imp.ReadResult(rows=rows, total=40, software_unread=unread, software_error="intune: throttled, retry later")
    plan = imp.plan_record_import(
        "assets",
        "intune",
        read,
        validate=records.validate_asset,
        stored={},
        names={},
        source_rows=[],
        organization_id=uuid.uuid4(),
    )
    assert len(plan.software_unread) == 30
    assert plan.software_unread_names == [f"PC-{i:03}" for i in range(5, 5 + imp.SAMPLE_SIZE)]


@pytest.mark.asyncio
async def test_an_unread_device_keeps_its_stored_software() -> None:
    stored = [
        OrganizationAssetSbom(anchor_source="intune", anchor_external_id=device, document_key="intune", components=[])
        for device in ("unread", "gone")
    ]
    deleted: list[str] = []

    class _Db:
        async def execute(self, _query: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: stored))

        async def delete(self, row: OrganizationAssetSbom) -> None:
            deleted.append(row.anchor_external_id)

        async def flush(self) -> None:
            return None

    changed = await asset_store.replace_endpoint_software(
        cast(Any, _Db()), uuid.uuid4(), "intune", {}, complete=True, unread={"unread"}
    )
    assert changed == 1 and deleted == ["gone"]
