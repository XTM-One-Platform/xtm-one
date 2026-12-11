# SPDX-License-Identifier: Apache-2.0

"""OpenAEV distributor of exposure findings (#4647): the capability check, the pure plan and the run.

The fixtures follow the contract of OpenAEV-Platform/openaev#10472 (head 9af8de5d): ``ExternalFindingIngestInput``,
``ExternalFindingCloseInput``, ``ExternalFindingResult`` and the ``platform_external_findings_ingest`` setting.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import exposure_distribution_openaev as aev
from app.services import exposure_distribution_opencrq as shared

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
#: The session is only handed to the patched finding read and retention stamp.
DB = cast(AsyncSession, None)

ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-host": [
        {
            "name": "web-01",
            "category": "host",
            "hostname": "web-01.acme.local",
            "ip": ["10.0.0.5"],
            "mac": ["00:11:22:33:44:55"],
            "source": "tenable",
        }
    ],
    "a-cloud": [{"name": "i-0abc", "cloud_resource_id": "aws:ec2:i-0abc", "source": "wiz"}],
    "a-bare": [{"name": "nameless", "external_id": "bare-1", "source": "manual"}],
}

#: ``GET /api/settings`` of a release carrying openaev#10472, and of one before it.
SETTINGS_SUPPORTED = {"platform_version": "2.1.0", "platform_external_findings_ingest": True}
SETTINGS_OLD = {"platform_version": "2.0.9"}


def finding(
    fid: str, *, asset_key: str = "web-01.acme.local", key: str = "CVE-2026-1001", **extra: Any
) -> dict[str, Any]:
    return {
        "id": fid,
        "source_provider": "tenable",
        "asset_key": asset_key,
        "finding_key": key,
        "title": "OpenSSL overflow",
        "state": "open",
        "last_seen_at": "2026-12-10T10:00:00+00:00",
        "identity_keys": [],
        **extra,
    }


class FakeOpenAEV:
    """The two routes and the settings of openaev#10472, or an OpenAEV without them."""

    def __init__(self, settings: Any = None, *, route_status: int = 200, settings_err: str | None = None) -> None:
        self.settings = SETTINGS_SUPPORTED if settings is None else settings
        self.route_status = route_status
        self.settings_err = settings_err
        self.calls: list[tuple[str, str, Any]] = []

    async def __call__(self, method: str, path: str, action: str, body: Any) -> tuple[int, Any, str | None]:
        self.calls.append((method, path, body))
        if path == "/api/settings":
            return (0, None, self.settings_err) if self.settings_err else (200, self.settings, None)
        if self.route_status != 200:
            return self.route_status, None, f"Error: OpenAEV returned HTTP {self.route_status}"
        if path == aev.INGEST_PATH:
            return (
                200,
                [
                    {"external_id": f["external_id"], "finding_id": "f", "asset_id": "e", "outcome": "created"}
                    for f in body["findings"]
                ],
                None,
            )
        return 404, None, "Error: OpenAEV resource not found"

    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[1] != "/api/settings"]


@pytest.fixture
def findings(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def read(db: Any, organization_id: Any, filters: Any) -> tuple[list[dict[str, Any]], bool]:
        return list(rows), True

    async def mark(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(shared, "read_findings", read)
    monkeypatch.setattr(aev, "_mark_used", mark)
    return rows


def test_the_settings_flag_says_whether_openaev_serves_the_push() -> None:
    assert aev.supported(SETTINGS_SUPPORTED)
    assert not aev.supported(SETTINGS_OLD)  # absent: a release before #10472
    assert not aev.supported({"platform_external_findings_ingest": False})
    assert not aev.supported(None)


def test_a_finding_is_one_passive_occurrence_keyed_on_source_and_id_with_its_asset_identity() -> None:
    plan = aev.plan_findings([finding("f1"), finding("f1")], ASSETS, {})
    source = "tenable via XTM One"
    assert list(plan.push) == [source]
    [(key, asset_id, body)] = plan.push[source]
    assert key == f"aevf:{source}:f1" and asset_id == "a-host"
    assert body == {
        "external_id": "f1",
        "cve": "CVE-2026-1001",
        "asset_name": "web-01",
        "hostname": "web-01.acme.local",
        "ips": ["10.0.0.5"],
        "mac_addresses": ["00:11:22:33:44:55"],
        "name": "OpenSSL overflow",
        "observed_at": "2026-12-10T10:00:00+00:00",
    }
    cloud = aev.plan_findings([finding("f2", asset_key="aws:ec2:i-0abc")], ASSETS, {})
    assert cloud.push[source][0][2]["cloud_id"] == "aws:ec2:i-0abc"


def test_a_finding_without_cve_asset_or_identity_stays_home_and_is_counted() -> None:
    plan = aev.plan_findings(
        [
            finding("f1", key="check:tenable-1234"),
            finding("f2", asset_key="unknown-host"),
            finding("f3", asset_key="bare-1"),
        ],
        ASSETS,
        {},
    )
    assert plan.count == 0
    assert plan.skipped == {"no_cve": 1, "asset_unresolved": 1, "asset_without_identity": 1}


def test_a_finding_pushed_again_is_refreshed_and_one_no_longer_read_is_stale_never_after_a_cut_read() -> None:
    """#4943: nothing is withdrawn; the plan names what it refreshes and what it lets decay."""
    previous = {"aevf:tenable via XTM One:gone": "a-host", "aevf:tenable via XTM One:f1": "a-host"}
    plan = aev.plan_findings([finding("f1"), finding("f2", key="CVE-2026-1002")], ASSETS, previous)
    assert plan.refresh == ["aevf:tenable via XTM One:f1"]
    assert plan.stale == ["aevf:tenable via XTM One:gone"]
    assert plan.summary()["push"] == 2 and plan.summary()["refresh"] == 1 and "withdraw" not in plan.summary()
    assert aev.plan_findings([finding("f1")], ASSETS, previous, complete=False).stale == []
    assert aev.parse_key("aevf:tenable via XTM One:gone") == ("tenable via XTM One", "gone")


def test_the_push_path_has_no_close_route() -> None:
    """#4943: the module names no close route, and its source never calls one."""
    import inspect

    assert not hasattr(aev, "CLOSE_PATH")
    assert "/close" not in inspect.getsource(aev.run_findings)


def test_the_finding_keys_live_apart_from_the_ai_target_ids() -> None:
    others, found = aev.split_ids({"llm gateway": "t-1", "aevf:s:f1": "a-host"})
    assert others == {"llm gateway": "t-1"} and found == {"aevf:s:f1": "a-host"}


@pytest.mark.asyncio
async def test_supported_the_findings_are_pushed_in_batches_and_the_ids_kept(findings: list[dict[str, Any]]) -> None:
    findings.extend(finding(f"f{i}", key=f"CVE-2026-{1000 + i}") for i in range(aev.PUSH_BATCH + 5))
    fake = FakeOpenAEV()
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous={}, call=fake, apply=True
    )
    assert plan.state == "ready" and not plan.error
    writes = fake.writes()
    assert [len(b["findings"]) for _, _, b in writes] == [aev.PUSH_BATCH, 5]
    assert all(b["source"] == "tenable via XTM One" and b["origin"] == "xtm_one" for _, _, b in writes)
    assert len(ids) == aev.PUSH_BATCH + 5


@pytest.mark.asyncio
async def test_supported_a_rejected_finding_is_not_kept_and_a_gone_one_is_never_closed(
    findings: list[dict[str, Any]],
) -> None:
    findings.append(finding("f1"))
    fake = FakeOpenAEV()

    async def call(method: str, path: str, action: str, body: Any) -> tuple[int, Any, str | None]:
        if path == aev.INGEST_PATH:
            fake.calls.append((method, path, body))
            return 200, [{"external_id": "f1", "outcome": "rejected"}], None
        return await fake(method, path, action, body)

    previous = {"aevf:tenable via XTM One:gone": "a-host"}
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous=previous, call=call, apply=True
    )
    assert plan.skipped.get("rejected") == 1
    assert ids == {}
    assert [p for _, p, _ in fake.writes()] == [aev.INGEST_PATH]  # no close call (#4943)


@pytest.mark.asyncio
async def test_a_finding_absent_on_the_next_run_is_left_to_decay_with_its_last_seen(
    findings: list[dict[str, Any]],
) -> None:
    """#4943: run N pushes f1 and f2 with their last seen; run N+1 reads only f1: it re-sends f1 alone,
    so OpenAEV keeps f2's last seen from run N, and no call closes f2."""
    findings.extend([finding("f1"), finding("f2", key="CVE-2026-1002", last_seen_at="2026-12-09T08:00:00+00:00")])
    fake = FakeOpenAEV()
    _, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous={}, call=fake, apply=True
    )
    assert set(ids) == {"aevf:tenable via XTM One:f1", "aevf:tenable via XTM One:f2"}
    findings[:] = [finding("f1", last_seen_at="2026-12-11T10:00:00+00:00")]
    fake.calls.clear()
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous=ids, call=fake, apply=True
    )
    writes = fake.writes()
    assert [p for _, p, _ in writes] == [aev.INGEST_PATH]
    [sent] = writes[0][2]["findings"]
    assert sent["external_id"] == "f1" and sent["observed_at"] == "2026-12-11T10:00:00+00:00"
    assert plan.refresh == ["aevf:tenable via XTM One:f1"] and plan.stale == ["aevf:tenable via XTM One:f2"]
    assert ids == {"aevf:tenable via XTM One:f1": "a-host"}


@pytest.mark.asyncio
async def test_switched_off_the_run_sends_and_closes_nothing(findings: list[dict[str, Any]]) -> None:
    """#4943: the push off (an empty selection) stops the refresh; nothing is closed in OpenAEV."""
    fake = FakeOpenAEV()
    previous = {"aevf:tenable via XTM One:f1": "a-host"}
    plan, ids = await aev.run_findings(
        DB,
        organization_id=ORG,
        filters={"finding_kinds": ["none"]},
        assets=ASSETS,
        previous=previous,
        call=fake,
        apply=True,
    )
    assert fake.writes() == [] and plan.stale == list(previous) and ids == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [SETTINGS_OLD, {"platform_external_findings_ingest": False}])
async def test_not_supported_flag_absent_or_false_pushes_nothing_and_counts_no_error(
    findings: list[dict[str, Any]], settings: dict[str, Any]
) -> None:
    findings.append(finding("f1"))
    fake = FakeOpenAEV(settings)
    previous = {"aevf:tenable via XTM One:old": "a-host"}
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous=previous, call=fake, apply=True
    )
    assert plan.state == aev.NOT_SUPPORTED and plan.error == ""
    assert fake.writes() == [] and ids == previous
    assert plan.summary()["state"] == aev.NOT_SUPPORTED


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 405])
async def test_not_supported_a_missing_route_is_the_same_state_never_an_error(
    findings: list[dict[str, Any]], status: int
) -> None:
    findings.append(finding("f1"))
    fake = FakeOpenAEV(route_status=status)
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous={}, call=fake, apply=True
    )
    assert plan.state == aev.NOT_SUPPORTED and plan.error == ""
    assert len(fake.writes()) == 1 and ids == {}  # one probe-like call, no retry


@pytest.mark.asyncio
async def test_the_next_cycle_checks_again_and_lights_up_once_openaev_ships(findings: list[dict[str, Any]]) -> None:
    findings.append(finding("f1"))
    old = FakeOpenAEV(SETTINGS_OLD)
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous={}, call=old, apply=True
    )
    assert plan.state == aev.NOT_SUPPORTED and ids == {}
    shipped = FakeOpenAEV()
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous=ids, call=shipped, apply=True
    )
    assert plan.state == "ready" and list(ids) == ["aevf:tenable via XTM One:f1"]


@pytest.mark.asyncio
async def test_an_unreadable_settings_answer_is_an_error_and_writes_nothing(findings: list[dict[str, Any]]) -> None:
    fake = FakeOpenAEV(settings_err="Error: OpenAEV server error (503)")
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous={}, call=fake, apply=True
    )
    assert plan.error.startswith("OpenAEV settings:") and fake.writes() == [] and ids == {}


@pytest.mark.asyncio
async def test_a_failed_push_stops_the_run_and_keeps_the_ids(findings: list[dict[str, Any]]) -> None:
    findings.append(finding("f1"))
    fake = FakeOpenAEV(route_status=429)
    previous = {"aevf:tenable via XTM One:gone": "a-host"}
    plan, ids = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous=previous, call=fake, apply=True
    )
    assert "429" in plan.error and ids == previous
    assert [p for _, p, _ in fake.writes()] == [aev.INGEST_PATH]


@pytest.mark.asyncio
async def test_the_preview_plans_without_writing(findings: list[dict[str, Any]]) -> None:
    findings.append(finding("f1"))
    fake = FakeOpenAEV()
    plan, _ = await aev.run_findings(
        DB, organization_id=ORG, filters={"findings": True}, assets=ASSETS, previous={}, call=fake, apply=False
    )
    assert plan.count == 1 and fake.writes() == []
