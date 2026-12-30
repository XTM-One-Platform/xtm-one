# SPDX-License-Identifier: Apache-2.0

"""#7380: which offline OpenAEV agents warn (dev-docs/platform-health.md 4.4): servers do, laptops never."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev.inventory_reads import openaev_asset
from app.services.health import openaev_agents, openaev_checks
from app.services.health.engine import Measure
from app.services.health.openaev_agents import PERSONAL, SERVER, UNKNOWN, AgentRow, OfflineAgents, judge, kind_of
from app.services.inventory import asset_identity as identity
from app.services.inventory.connectors import (
    crowdstrike,
    microsoft,
    qualys,
    sentinelone,
    servicenow,
    tanium,
    tenable,
)

NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
REGISTRATION = SimpleNamespace(id="reg-1")
SNAPSHOT = {"agents": {"total": 297, "offline": 200}}


def _sync(**kw: Any) -> SimpleNamespace:
    values = {
        "id": "s1",
        "frequency": "hourly",
        "enabled": True,
        "paused_reason": "",
        "last_run_at": NOW - timedelta(minutes=10),
        "last_result": {},
    }
    return SimpleNamespace(**{**values, **kw})


def _row(name: str, seen: timedelta, kind: str = "server", **kw: Any) -> AgentRow:
    values = {"id": name, "asset_id": None, "sync_id": "s1", "asset_type": kind, "asset_type_source": "defender"}
    return AgentRow(name=name, last_seen_at=NOW - seen, **{**values, "server_stated": True, **kw})


def _judge(*rows: AgentRow, syncs: Any = None, now: datetime = NOW) -> OfflineAgents:
    return judge(rows, [_sync()] if syncs is None else syncs, now=now, stale_days=14)


@pytest.mark.parametrize("hours", [14, 62, 13 * 24])
def test_laptops_switched_off_for_a_night_a_weekend_or_a_holiday_never_warn(hours: int) -> None:
    rows = [_row(f"pc-{i}", timedelta(hours=hours), "laptop" if i % 2 else "workstation") for i in range(40)]
    offline = _judge(*rows)
    assert offline.servers == ()
    (result,) = openaev_checks.agents_offline(REGISTRATION, SNAPSHOT, NOW, offline=offline)
    assert not result.failing and not result.not_read


def test_one_finding_names_every_server_with_the_longest_offline_first() -> None:
    offline = _judge(
        _row("srv-b", timedelta(days=2)), _row("srv-a", timedelta(days=4)), _row("pc", timedelta(days=3), "laptop")
    )
    (result,) = openaev_checks.agents_offline(REGISTRATION, SNAPSHOT, NOW, offline=offline)
    assert result.failing and result.severity == "warning"
    values = result.evidence["values"]
    assert [s["name"] for s in values["servers"]] == ["srv-a", "srv-b"]
    assert values["servers"][0]["last_seen_at"] == "2026-12-26T09:00:00+00:00"
    assert (values["servers_offline"], values["user_devices_offline"], values["type_unknown_offline"]) == (2, 1, 0)
    assert "srv-a (last seen 2026-12-26 09:00 UTC), srv-b" in result.recommendation


def test_the_names_are_bounded_and_the_count_is_not() -> None:
    offline = _judge(*[_row(f"srv-{i:02}", timedelta(days=2)) for i in range(25)])
    (result,) = openaev_checks.agents_offline(REGISTRATION, SNAPSHOT, NOW, offline=offline)
    assert result.evidence["values"]["servers_offline"] == 25
    # The size a dismissal with an end date is compared on (#7406): the servers, never the share of agents.
    assert result.measure == Measure(25)
    assert len(result.evidence["values"]["servers"]) == openaev_checks.MAX_NAMED_SERVERS
    assert "and 15 more" in result.recommendation


def test_devices_of_unknown_type_are_counted_and_do_not_warn_alone() -> None:
    offline = _judge(_row("what", timedelta(days=2), ""))
    assert (offline.servers, offline.unknown) == ((), 1)


def test_the_share_alone_is_never_a_warning() -> None:
    (result,) = openaev_checks.agents_offline(REGISTRATION, {"agents": {"total": 10, "offline": 10}}, NOW)
    assert not result.failing
    assert result.evidence["values"] == {"total": 10, "offline": 10}


def test_the_time_since_the_inventory_was_read_is_not_downtime() -> None:
    last_run = NOW - timedelta(hours=23)
    daily = _sync(frequency="daily", last_run_at=last_run)
    online_then = _row("srv", NOW - last_run + timedelta(hours=2))
    assert _judge(online_then, syncs=[daily]).servers == ()
    assert _judge(_row("srv", NOW - last_run + timedelta(hours=25)), syncs=[daily]).servers


@pytest.mark.parametrize(
    ("change", "unread"),
    [
        ({"last_result": {"error": "refused"}}, True),
        ({"paused_reason": "no token"}, True),
        ({"last_run_at": NOW - timedelta(days=9)}, True),
        ({"enabled": False}, False),
        ({"frequency": "once"}, False),
    ],
)
def test_a_sync_that_does_not_read_raises_nothing_from_old_dates(change: dict[str, Any], unread: bool) -> None:
    offline = _judge(_row("srv", timedelta(days=4)), syncs=[_sync(**change)])
    assert (offline.servers, offline.unread) == ((), unread)
    (result,) = openaev_checks.agents_offline(REGISTRATION, SNAPSHOT, NOW, offline=offline)
    # A failed or late sync proves nothing either way: a warning already open stays.
    assert (result.failing, result.not_read) == (False, unread)


def test_no_sync_reads_no_record() -> None:
    assert _judge(_row("srv", timedelta(days=4)), syncs=[]) == OfflineAgents()


def test_a_server_that_is_gone_is_left_out() -> None:
    assert _judge(_row("tagged", timedelta(days=2), tags=["Retired"])).servers == ()
    assert _judge(_row("long-gone", timedelta(days=15))).servers == ()


def test_two_records_of_one_machine_count_once() -> None:
    twice = [_row(n, timedelta(days=2), asset_id="a1") for n in ("srv", "srv.corp")]
    assert len(_judge(*twice).servers) == 1


@pytest.mark.parametrize(
    ("row", "kind"),
    [
        ({"own_type": "workstation", "guessed": True, "os_family": "Windows", "asset_type": "server"}, SERVER),
        ({"own_type": "workstation", "guessed": True, "os_family": "Windows", "asset_type": "workstation"}, PERSONAL),
        # Nobody but OpenAEV knows it: "Windows" may be a Windows Server.
        (
            {
                "own_type": "workstation",
                "guessed": True,
                "os_family": "Windows",
                "asset_type": "workstation",
                "asset_type_source": "openaev",
            },
            UNKNOWN,
        ),
        ({"own_type": "workstation", "guessed": True, "os_family": "macOS", "asset_type": ""}, PERSONAL),
        # Linux alone is no server: people work on Linux computers too.
        (
            {"own_type": "server", "guessed": True, "os_family": "Linux", "asset_type": "", "server_stated": False},
            UNKNOWN,
        ),
        ({"own_type": "server", "guessed": True, "asset_type": "server", "server_stated": False}, UNKNOWN),
        ({"own_type": "server", "guessed": True, "asset_type": "server"}, SERVER),
        ({"own_type": "server", "guessed": True, "asset_type": "laptop", "asset_type_source": "manual"}, PERSONAL),
        ({"own_type": "server", "guessed": True, "os_family": "Linux", "asset_type": "virtual_machine"}, SERVER),
        ({"own_type": "", "asset_type": "virtual_machine"}, UNKNOWN),
        ({"own_type": "", "asset_type": "tablet"}, PERSONAL),
    ],
)
def test_the_kind_of_a_machine(row: dict[str, Any], kind: str) -> None:
    assert kind_of(_row("m", timedelta(days=2), **{"kind": "", **row} if "asset_type" not in row else row)) == kind


# ── A server read from a Linux system alone ───────────────────────────


@pytest.mark.parametrize(
    ("row", "from_os"),
    [
        (microsoft.defender_machine_row({"id": "m", "osPlatform": "Ubuntu"}), True),
        (microsoft.defender_machine_row({"id": "m", "osPlatform": "Debian", "vmMetadata": None}), True),
        (
            microsoft.defender_machine_row(
                {"id": "m", "osPlatform": "Ubuntu", "vmMetadata": {"cloudProvider": "Unknown"}}
            ),
            True,
        ),
        (
            microsoft.defender_machine_row(
                {"id": "m", "osPlatform": "Ubuntu", "vmMetadata": {"cloudProvider": "Azure"}}
            ),
            False,
        ),
        (microsoft.defender_machine_row({"id": "m", "osPlatform": "WindowsServer2022"}), False),
        (microsoft.intune_device_row({"id": "m", "operatingSystem": "Linux"}), True),
        (crowdstrike.host_row({"device_id": "m", "platform_name": "Linux", "product_type_desc": "Workstation"}), True),
        (crowdstrike.host_row({"device_id": "m", "platform_name": "Linux", "product_type_desc": "Server"}), False),
        (sentinelone.agent_row({"id": "m", "osType": "linux", "machineType": "desktop"}), True),
        (sentinelone.agent_row({"id": "m", "osType": "linux", "machineType": "server"}), False),
        (tanium.endpoint_row({"id": "m", "os": {"platform": "Linux"}}), True),
        (servicenow.ci_row({"sys_id": "m", "os": "Linux"}), True),
        (servicenow.ci_row({"sys_id": "m", "os": "Linux"}, ci_class="cmdb_ci_linux_server"), False),
        (tenable.asset_row({"id": "m", "operating_systems": ["Linux Kernel 6.8"]}), True),
        (qualys.host_row({"id": "m", "os": "Ubuntu Linux 24.04"}), True),
        (qualys.host_row({"id": "m", "os": "Ubuntu Linux 24.04", "cloud_resource_id": "i-0123"}), False),
    ],
)
def test_a_source_says_when_a_server_was_read_from_linux_alone(row: dict[str, Any], from_os: bool) -> None:
    assert (row["subcategory"], row["server_from_os"]) == ("server", from_os)


def test_a_server_read_from_linux_keeps_the_type_the_inventory_shows() -> None:
    """Reachability and scoping read the type shown: the mark never changes it, nor shows by itself."""
    marked = _defender("server")
    edr = {**_defender("laptop"), "source": "sentinelone", "external_id": "s1"}
    for others in ((), (_openaev("Linux"),), (edr,), (_openaev("Linux"), edr)):
        assert _shown({**marked, "server_from_os": True}, *others) == _shown(marked, *others)


# ── The type OpenAEV guesses from the platform ────────────────────────


def _openaev(platform: str, **kw: Any) -> dict[str, Any]:
    asset = openaev_asset(
        {"asset_id": "a1", "asset_name": "win-01", "asset_category": "HOST", "endpoint_platform": platform, **kw}
    )
    assert asset is not None
    return asset.model_dump(mode="json")


def _shown(*rows: dict[str, Any], **kw: Any) -> identity.FieldValue:
    records = [identity.section_record("assets", r, index=i) for i, r in enumerate(rows)]
    resolved = identity.resolve_fields(records, **kw)
    assert not {"subcategory_guessed", "server_from_os"} & set(resolved)
    return resolved["subcategory"]


def _defender(subcategory: str, category: str = "host") -> dict[str, Any]:
    return {
        "name": "win-01",
        "source": "defender",
        "external_id": "m1",
        "category": category,
        "subcategory": subcategory,
    }


def test_a_type_guessed_from_the_platform_gives_way_to_one_a_source_states() -> None:
    guess = _openaev("Windows")
    assert guess["subcategory_guessed"] is True
    assert _shown(guess, _defender("server")).value == "server"
    assert _shown(guess, _defender("workstation")).source == "defender"
    assert _shown(guess).value == "workstation"
    assert _shown(guess, _defender("")).value == "workstation"


def test_a_type_openaev_states_keeps_its_rank() -> None:
    stated = _openaev("Windows", asset_subcategory="LAPTOP")
    assert stated["subcategory_guessed"] is False
    assert _shown(stated, _defender("server")).value == "laptop"
    picked = openaev_asset({"asset_id": "a", "asset_name": "n", "endpoint_platform": "Windows"}, "host/workstation")
    assert picked is not None and picked.subcategory_guessed is False


def test_a_guess_keeps_its_rank_over_another_category_and_in_an_order_the_organization_set() -> None:
    guess = _openaev("Windows")
    assert _shown(guess, _defender("smartphone", "mobile_device")).value == "workstation"
    assert _shown(guess, _defender("server"), precedence={"subcategory": ("openaev", "*")}).value == "workstation"


def test_the_offline_delay_is_the_threshold_of_the_finding() -> None:
    offline = _judge(_row("srv", timedelta(days=2)))
    (result,) = openaev_checks.agents_offline(REGISTRATION, SNAPSHOT, NOW, offline=offline)
    assert result.evidence["threshold"] == openaev_agents.OFFLINE_AFTER.total_seconds() == 86_400
