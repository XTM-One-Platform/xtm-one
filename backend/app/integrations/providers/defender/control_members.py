# SPDX-License-Identifier: Apache-2.0

"""The devices Defender reports failing a control (#5584): a configuration assessment, or a sensor health state.

A configuration is read by the advanced query, and by the secure configuration export when Defender refuses it. A
sensor health read also asks for the last activity of each device, from the tables the sensor fills (#6852). The case
side (which control a key names, the threshold, the cache) is ``services/ctem/sources/control_source_members.py``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from app.integrations.providers.defender.findings import exchange_token
from app.services.ctem.cases import source_control_reads
from app.services.ctem.cases.source_control_reads import HEALTH_STATUS, SCID, SOURCE_LABEL, ControlReading, SourceRead
from app.services.sensor_activity import ActivityRead, ActivityReading, stamp

logger = logging.getLogger(__name__)

ADVANCED_QUERY_PATH = "/advancedqueries/run"
#: #5584 reopen 4: the per-device secure configuration export, read when the advanced query is refused.
CONFIGURATION_EXPORT_PATH = "/machines/SecureConfigurationsAssessmentByMachine?pageSize=50000"
#: #5584 reopen 4: the permission the advanced query needs, named when Defender refuses it.
ADVANCED_QUERY_PERMISSION = "AdvancedQuery.Read.All"
#: #5584 reopen 4: the permission the configuration export needs.
EXPORT_PERMISSION = "Vulnerability.Read.All"
#: #6852: the days of activity read. Advanced hunting holds no more, so a longer silence threshold is applied as this.
ACTIVITY_LOOKBACK_DAYS = 30
#: #6852: the tables the sensor fills. Never a status table (``DeviceInfo``, ``DeviceNetworkInfo``).
ACTIVITY_TABLES = (
    "DeviceProcessEvents",
    "DeviceNetworkEvents",
    "DeviceFileEvents",
    "DeviceLogonEvents",
    "DeviceImageLoadEvents",
    "DeviceRegistryEvents",
    "DeviceEvents",
)
#: #6852: kept from the read's budget, so a slow activity query ends before the read does and the devices are kept.
ACTIVITY_MARGIN_SECONDS = 2.0
#: #7319: the time one batch of the activity read may take, inside a background pass.
ACTIVITY_READ_SECONDS = 20.0
#: Why an activity answer holding a time that cannot be read is not used.
UNREADABLE_TIME = f"{SOURCE_LABEL}: the activity query answered an unreadable time"
#: #5987: a Defender machine id, checked before it is written into a query.
_MACHINE_ID = re.compile(r"^[0-9a-f]{16,64}$")


def assessment_query(scid: str) -> str:
    """The KQL that lists the devices failing configuration *scid*, latest assessment per device (pure).

    *scid* is checked against ``scid-<digits>`` before it is written into the query. #5584 reopen 4: each
    row also carries the configuration's name (``DeviceTvmSecureConfigurationAssessmentKB``).
    """
    if not SCID.match(scid):
        raise ValueError(f"not a configuration id: {scid!r}")
    return (
        "DeviceTvmSecureConfigurationAssessment"
        f' | where ConfigurationId == "{scid}"'
        " | summarize arg_max(Timestamp, *) by DeviceId"
        " | where IsApplicable == 1 and IsCompliant == 0"
        " | join kind=leftouter (DeviceTvmSecureConfigurationAssessmentKB"
        " | project ConfigurationId, ConfigurationName) on ConfigurationId"
        " | project DeviceName, ConfigurationName"
        f" | take {source_control_reads.MAX_DEVICES}"
    )


def export_failing(rows: list[dict[str, Any]], scid: str) -> tuple[list[str], str]:
    """The devices of one export page failing *scid*, and its name (#5584 reopen 4, pure).

    A row of ``SecureConfigurationsAssessmentByMachine`` is one device and one configuration:
    ``configurationId``, ``isApplicable``, ``isCompliant``, ``deviceName``, ``configurationName``.
    """
    names: list[Any] = []
    label = ""
    for row in rows:
        if str(row.get("configurationId") or "").lower() != scid:
            continue
        label = label or str(row.get("configurationName") or "")
        if row.get("isApplicable") is True and row.get("isCompliant") is False:
            names.append(row.get("deviceName"))
    return _names(names), " ".join(label.split())[:200]


def refused_message(status: int, permission: str) -> str:
    """Why Defender refused a read, the permission it needs named (#5584 reopen 4, pure)."""
    return (
        f"{SOURCE_LABEL} refused the read (HTTP {status}): grant the connected Defender integration "
        f"the permission {permission} and consent it"
    )


def telemetry_query(machine_ids: list[str]) -> str:
    """The KQL of the last sensor activity of each of *machine_ids* in :data:`ACTIVITY_LOOKBACK_DAYS` (#6852, pure).

    Each id is checked against a hexadecimal machine id before it is written into the query.
    """
    ids = [i for i in machine_ids if _MACHINE_ID.match(i)]
    if not ids:
        raise ValueError("no machine id")
    listed = ", ".join(f'"{i}"' for i in ids)
    return (
        f"union {', '.join(ACTIVITY_TABLES)}"
        f" | where Timestamp > ago({ACTIVITY_LOOKBACK_DAYS}d) | where DeviceId in ({listed})"
        " | summarize LastEvent = max(Timestamp) by DeviceId"
    )


def machine_details(machines: list[dict[str, Any]], row_of: Any) -> dict[str, dict[str, str]]:
    """Per folded device name, its Defender machine id and lastSeen (#5987, pure).

    Name variants of one machine id (``X de Y`` / ``X-de-Y``) fold to the first name met.
    """
    out: dict[str, dict[str, str]] = {}
    for machine in machines:
        row = row_of(machine)
        name = " ".join(str(row.get("name") or "").split())[:200]
        if not name:
            continue
        out.setdefault(
            name.lower(),
            {"device_id": str(row.get("external_id") or ""), "last_seen": str(row.get("last_seen") or "")},
        )
    return out


def note_activity(details: dict[str, dict[str, str]], last_events: dict[str, str]) -> None:
    """Write on *details* the last activity of each device read, or the days with none (#6852).

    A device whose id could not be asked for gets neither: its activity is not known.
    """
    for info in details.values():
        ident = str(info.get("device_id") or "").lower()
        if event := last_events.get(ident):
            info["sensor_last_event"] = event
        elif _MACHINE_ID.match(ident):
            info["no_activity_days"] = str(ACTIVITY_LOOKBACK_DAYS)


def _names(values: list[Any]) -> list[str]:
    out = [" ".join(str(v).split())[:200] for v in values if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(out))[: source_control_reads.MAX_DEVICES]


async def read_defender(bearer: str, kind: str, value: str, *, client: Any = None) -> SourceRead:
    """What Defender reports failing the control: devices, name and error (``""`` when read). Never raises.

    #5584 reopen 4: a configuration check is read by the advanced query; when Defender refuses it
    (the permission missing) or it fails, the secure configuration export is read instead, and an
    error names both reasons in plain words. A sensor health read answers every device listed, with its last
    activity; an activity query that is slow, refused or fails answers them with the reason, none judged (#7531).
    """
    from urllib.parse import quote

    from app.core.egress import egress_client
    from app.services.inventory.connectors import microsoft as mde

    headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
    own = client is None
    started = time.monotonic()
    http = client or egress_client(timeout=source_control_reads.READ_TIMEOUT_SECONDS)
    try:
        if own:
            http = await http.__aenter__()
        if kind == "health":
            odata = quote(f"healthStatus eq '{HEALTH_STATUS[value]}'")
            url = f"{mde.MDE_BASE}/machines?$filter={odata}"
            machines, _cut, err = await mde._paged(http, url, headers, mde.DEFENDER, source_control_reads.MAX_DEVICES)
            if err:
                return SourceRead(error=err)
            # #5987: by machine id, so name variants of one machine are one device; its id and lastSeen kept.
            details = machine_details(machines, mde.defender_machine_row)
            devices = _names(_first_names(machines, mde.defender_machine_row))
            left = source_control_reads.READ_TIMEOUT_SECONDS - ACTIVITY_MARGIN_SECONDS - (time.monotonic() - started)
            last_events, telemetry_error = await _last_events(
                http, headers, [str(v.get("device_id") or "").lower() for v in details.values()], timeout=left
            )
            if telemetry_error:
                logger.warning("CTEM sensor health %s: no device judged silent: %s", value, telemetry_error)
                return SourceRead(devices=devices, details=details, telemetry_error=telemetry_error)
            note_activity(details, last_events)
            return SourceRead(devices=devices, details=details, lookback_days=ACTIVITY_LOOKBACK_DAYS)
        query_error = await _advanced_query(http, headers, value)
        if isinstance(query_error, SourceRead):
            return query_error
        exported = await _configuration_export(http, headers, value)
        if exported.read:
            return exported
        return SourceRead(error=f"{query_error}; {exported.error}"[:600])
    except Exception as exc:  # reported, never guessed
        return SourceRead(error=f"{SOURCE_LABEL}: the read failed ({type(exc).__name__})")
    finally:
        if own:
            await http.__aexit__(None, None, None)


def _first_names(machines: list[dict[str, Any]], row_of: Any) -> list[str]:
    """One name per Defender machine id, the first met (#5987, pure)."""
    seen: set[str] = set()
    out: list[str] = []
    for machine in machines:
        row = row_of(machine)
        ident = str(row.get("external_id") or "").lower() or str(row.get("name") or "").lower()
        if ident in seen:
            continue
        seen.add(ident)
        out.append(str(row.get("name") or ""))
    return out


async def _last_events(
    http: Any, headers: dict[str, str], machine_ids: list[str], *, timeout: float
) -> tuple[dict[str, str], str]:
    """The last sensor activity per machine id, and why it was not read (#5987). Never raises.

    A read that fails, outlasts *timeout* or answers a time that cannot be read tells nothing (``({}, why)``): a device
    is never judged on a guess.
    """
    events, error, _status = await _activity_rows(http, headers, machine_ids, timeout=timeout)
    if not error and any(stamp(at) is None for at in events.values()):
        return {}, UNREADABLE_TIME
    return events, error


async def _activity_rows(
    http: Any, headers: dict[str, str], machine_ids: list[str], *, timeout: float
) -> tuple[dict[str, str], str, int]:
    """``(last event per machine id, why it was not read, the HTTP status or 0)`` of one activity query."""
    from app.services.inventory.connectors import microsoft as mde

    ids = [i for i in machine_ids if _MACHINE_ID.match(i)]
    if not ids:
        return {}, "", 0
    try:
        resp = await asyncio.wait_for(
            http.post(f"{mde.MDE_BASE}{ADVANCED_QUERY_PATH}", headers=headers, json={"Query": telemetry_query(ids)}),
            timeout,
        )
        if resp.status_code in (401, 403):
            return {}, refused_message(resp.status_code, ADVANCED_QUERY_PERMISSION), resp.status_code
        if resp.status_code >= 400:
            return {}, f"{SOURCE_LABEL}: the activity query answered HTTP {resp.status_code}", resp.status_code
        rows = resp.json()["Results"]
        return (
            {
                str(row["DeviceId"]).lower(): str(row["LastEvent"])
                for row in rows
                if row.get("DeviceId") and row.get("LastEvent")
            },
            "",
            resp.status_code,
        )
    except TimeoutError:
        return {}, f"{SOURCE_LABEL}: the activity query took too long", 0
    except Exception as exc:
        return {}, f"{SOURCE_LABEL}: the activity query failed ({type(exc).__name__})", 0


async def read_activity(bearer: str, machine_ids: list[str], *, client: Any = None) -> ActivityRead:
    """The last sensor activity of *machine_ids* (#7319). Never raises.

    HTTP 403 is the missing permission; any other failure, an expired token (401) included, may pass.
    """
    from app.core.egress import egress_client

    headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
    ids = [i.lower() for i in machine_ids]
    try:
        if client is not None:
            rows, error, status = await _activity_rows(client, headers, ids, timeout=ACTIVITY_READ_SECONDS)
        else:
            async with egress_client(timeout=ACTIVITY_READ_SECONDS) as http:
                rows, error, status = await _activity_rows(http, headers, ids, timeout=ACTIVITY_READ_SECONDS)
    except Exception as exc:
        return ActivityRead(error=f"{SOURCE_LABEL}: the activity query failed ({type(exc).__name__})")
    if error:
        return ActivityRead(error=error, refused=status == 403)
    events = {device: at for device, value in rows.items() if (at := stamp(value)) is not None}
    if len(events) < len(rows):
        return ActivityRead(events=events, error=UNREADABLE_TIME)
    return ActivityRead(events=events, lookback_days=ACTIVITY_LOOKBACK_DAYS)


async def _advanced_query(http: Any, headers: dict[str, str], scid: str) -> SourceRead | str:
    """The advanced query read of *scid*, or why it failed (#5584 reopen 4)."""
    from app.services.inventory.connectors import microsoft as mde

    try:
        resp = await http.post(
            f"{mde.MDE_BASE}{ADVANCED_QUERY_PATH}", headers=headers, json={"Query": assessment_query(scid)}
        )
    except Exception as exc:
        return f"{SOURCE_LABEL}: the advanced query failed ({type(exc).__name__})"
    if resp.status_code in (401, 403):
        return refused_message(resp.status_code, ADVANCED_QUERY_PERMISSION)
    if resp.status_code >= 400:
        return f"{SOURCE_LABEL}: the advanced query answered HTTP {resp.status_code}"
    rows = [r for r in (resp.json() or {}).get("Results") or [] if isinstance(r, dict)]
    name = next((str(r.get("ConfigurationName")) for r in rows if r.get("ConfigurationName")), "")
    return SourceRead(devices=_names([r.get("DeviceName") for r in rows]), name=" ".join(name.split())[:200])


async def _configuration_export(http: Any, headers: dict[str, str], scid: str) -> SourceRead:
    """The devices failing *scid* in the secure configuration export, page by page (#5584 reopen 4)."""
    from app.services.inventory.connectors import microsoft as mde

    devices: list[str] = []
    name = ""
    try:
        async for page in mde.each_page(http, f"{mde.MDE_BASE}{CONFIGURATION_EXPORT_PATH}", headers, mde.DEFENDER):
            found, label = export_failing(page, scid)
            devices = _names(devices + found)
            name = name or label
    except mde.PageError as exc:
        text_ = str(exc)
        for status in (401, 403):
            if f"HTTP {status}" in text_ or f"({status})" in text_:
                return SourceRead(error=refused_message(status, EXPORT_PERMISSION))
        return SourceRead(error=f"{SOURCE_LABEL}: the configuration export failed ({text_[:200]})")
    return SourceRead(devices=devices, name=name)


CONTROL = ControlReading(read=read_defender, exchange=exchange_token)
ACTIVITY = ActivityReading(read=read_activity, exchange=exchange_token)
