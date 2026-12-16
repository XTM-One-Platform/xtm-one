# SPDX-License-Identifier: Apache-2.0

"""CTEM control cases: the devices failing a control, read from its source (#5584 reopen 3).

A control case (``restore_control:control/<control>``) lists every device failing its control as a
member. The readings the loop records on it often carry a count alone ("165 of 165 Macs fail
scid-5091", "health NoSensorData"), and a count names no device: on ctem.one after #5634 the
``scid-5091`` case kept 1 member out of 165 and the silent-sensor case 1 out of 6. When no reading
lists the devices, they are read here from the source that reports the control:

* a Defender configuration assessment (``scid-NNNN``): the devices whose latest assessment of that
  configuration is applicable and not compliant (``DeviceTvmSecureConfigurationAssessment``, the
  Defender for Endpoint advanced query API);
* an EDR sensor health state (``sensor-health-<state>``): the Defender machines in that health
  state (``/machines`` filtered on ``healthStatus``).

Read on the platform's connected Defender integrations, as the scanner sync reads them; nothing is
written to Defender. Each answer is kept :data:`CACHE_SECONDS` (a failed read :data:`RETRY_SECONDS`), so
the case sweep, which runs every few minutes, reads the source at most once per control per window.
Never raises: a source that cannot be read answers no device, and the case keeps its members.

#5584 reopen 4: the read answers a :class:`SourceRead` (devices, the control's name, the error and when it
was tried), so the case shows why its members did not fill (the permission named when Defender refuses
the advanced query) and its title names the control and its failing count. A refused or failed advanced
query falls back on the secure configuration export (``SecureConfigurationsAssessmentByMachine``, the
``Vulnerability.Read.All`` permission the scanner sync already holds), streamed page by page.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PROVIDER = "defender"
#: The key prefix of a control case (``ctem_case_loop.CONTROL_KEY_PREFIX``).
CONTROL_KEY_PREFIX = "restore_control:control/"
#: The control of a sensor health case (``ctem_case_loop.SENSOR_HEALTH_CONTROL``).
SENSOR_HEALTH_CONTROL = "sensor-health-"
#: A Defender configuration assessment id, the whole control.
_SCID = re.compile(r"^scid-\d{1,9}$")
#: The Defender ``healthStatus`` value of each sensor health state a control case keys on.
HEALTH_STATUS: dict[str, str] = {
    "nosensordataimpairedcommunication": "NoSensorDataImpairedCommunication",
    "impairedcommunication": "ImpairedCommunication",
    "nosensordata": "NoSensorData",
    "inactive": "Inactive",
}
#: Most devices one read answers (the members are recorded by bounded folds, each deduped).
MAX_DEVICES = 2000
#: How long an answer is kept, and a failed read before it is tried again.
CACHE_SECONDS = 1800.0
RETRY_SECONDS = 600.0
#: The time one source read may take (#5584 reopen 4: 15 s cut the advanced query of a large tenant).
READ_TIMEOUT_SECONDS = 45.0

ADVANCED_QUERY_PATH = "/advancedqueries/run"
#: #5584 reopen 4: the per-device secure configuration export, read when the advanced query is refused.
CONFIGURATION_EXPORT_PATH = "/machines/SecureConfigurationsAssessmentByMachine?pageSize=50000"
#: #5584 reopen 4: the permission the advanced query needs, named when Defender refuses it.
ADVANCED_QUERY_PERMISSION = "AdvancedQuery.Read.All"
#: #5584 reopen 4: the permission the configuration export needs.
EXPORT_PERMISSION = "Vulnerability.Read.All"
#: The name of the source in what the case shows.
SOURCE_LABEL = "Microsoft Defender for Endpoint"


@dataclass
class SourceRead:
    """What the source answered for one control (#5584 reopen 4): its failing devices, name and error."""

    devices: list[str] = field(default_factory=list)
    #: The control's readable name (the Defender configuration name), ``""`` when the source names none.
    name: str = ""
    #: Why the source was not read, in plain words; ``""`` when read.
    error: str = ""
    #: When the read was tried (UTC ISO 8601).
    tried_at: str = ""
    #: The read still runs past the sweep's wait (#5584 reopen 4): the next sweep takes its answer.
    pending: bool = False
    #: #5987: per device (folded name), what the source knows of it: ``device_id`` (the Defender machine id),
    #: ``last_seen`` (the machine's lastSeen) and ``sensor_last_event`` (its last advanced hunting event).
    details: dict[str, dict[str, str]] = field(default_factory=dict)
    #: #5987: the devices left out because the EDR's own telemetry shows them reporting.
    reporting: list[str] = field(default_factory=list)
    #: #5987: why the telemetry cross-check did not run, ``""`` when it ran (the devices are then kept).
    telemetry_error: str = ""

    @property
    def read(self) -> bool:
        return not self.error and not self.pending


_CACHE: dict[str, tuple[float, SourceRead]] = {}
#: #5584 reopen 4: the reads still running, by case key; a read outlives the sweep that started it.
_PENDING: dict[str, asyncio.Task[SourceRead]] = {}
#: #5584 reopen 4: how long the case sweep waits on a read before it goes on (the read carries over).
SWEEP_WAIT_SECONDS = 8.0


def source_control(key: str) -> tuple[str, str] | None:
    """``("scid", "scid-5091")`` or ``("health", "nosensordata")`` for a control case key, else ``None`` (pure).

    Only a control the source can list devices for answers: a fleet-wide fix, a scenario or any
    other control id has no source read here.
    """
    if not str(key or "").startswith(CONTROL_KEY_PREFIX):
        return None
    control = str(key)[len(CONTROL_KEY_PREFIX) :].strip().lower()
    if _SCID.match(control):
        return "scid", control
    if control.startswith(SENSOR_HEALTH_CONTROL):
        state = control[len(SENSOR_HEALTH_CONTROL) :]
        if state in HEALTH_STATUS:
            return "health", state
    return None


def member_evidence(key: str) -> dict[str, Any] | None:
    """The evidence of a member signal read from the source for *key* (pure); ``None`` when *key* has no source read.

    It names the same control (:func:`ctem_case_loop.control_fix_of` reads the same key from it), so
    the member lands on the control's case by its key.
    """
    found = source_control(key)
    if found is None:
        return None
    kind, value = found
    evidence: dict[str, Any] = {"state": "failed", "source_read": PROVIDER, "member_of_control_reading": True}
    if kind == "scid":
        evidence["check_id"] = value
        evidence["summary"] = f"Defender reports {value} applicable and not compliant on this device"
    else:
        evidence["health_status"] = value
        evidence["summary"] = f"Defender reports health {HEALTH_STATUS[value]} on this device"
    return evidence


def assessment_query(scid: str) -> str:
    """The KQL that lists the devices failing configuration *scid*, latest assessment per device (pure).

    *scid* is checked against ``scid-<digits>`` before it is written into the query. #5584 reopen 4: each
    row also carries the configuration's name (``DeviceTvmSecureConfigurationAssessmentKB``).
    """
    if not _SCID.match(scid):
        raise ValueError(f"not a configuration id: {scid!r}")
    return (
        "DeviceTvmSecureConfigurationAssessment"
        f' | where ConfigurationId == "{scid}"'
        " | summarize arg_max(Timestamp, *) by DeviceId"
        " | where IsApplicable == 1 and IsCompliant == 0"
        " | join kind=leftouter (DeviceTvmSecureConfigurationAssessmentKB"
        " | project ConfigurationId, ConfigurationName) on ConfigurationId"
        " | project DeviceName, ConfigurationName"
        f" | take {MAX_DEVICES}"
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


#: #5987: a device with an EDR event this recent is reporting, so it is no member of a sensor health case.
TELEMETRY_WINDOW = "1h"
#: #5987: a Defender machine id, checked before it is written into a query.
_MACHINE_ID = re.compile(r"^[0-9a-f]{16,64}$")
#: #5987: the line a sensor health member says, so it is never read as a stale-device case.
STALE_POLICY_LINE = (
    "The device is on but sends no EDR data: the stale-device policy does not apply "
    "(it applies only when every source stops reporting)."
)


def telemetry_query(machine_ids: list[str]) -> str:
    """The KQL of the last EDR event of each of *machine_ids* within :data:`TELEMETRY_WINDOW` (#5987, pure).

    Each id is checked against a hexadecimal machine id before it is written into the query.
    """
    ids = [i for i in machine_ids if _MACHINE_ID.match(i)]
    if not ids:
        raise ValueError("no machine id")
    listed = ", ".join(f'"{i}"' for i in ids)
    return (
        f"DeviceInfo | where Timestamp > ago({TELEMETRY_WINDOW}) | where DeviceId in ({listed})"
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


def without_reporting(
    devices: list[str], details: dict[str, dict[str, str]], last_events: dict[str, str]
) -> tuple[list[str], list[str]]:
    """*devices* split into (silent, reporting) by the EDR's last event per machine id (#5987, pure).

    A device whose machine id has an event in the window is reporting; the event time is kept on its details.
    """
    silent: list[str] = []
    reporting: list[str] = []
    for device in devices:
        info = details.get(device.lower()) or {}
        event = last_events.get(str(info.get("device_id") or "").lower())
        if event:
            info["sensor_last_event"] = event
            reporting.append(device)
        else:
            silent.append(device)
    return silent, reporting


def _names(values: list[Any]) -> list[str]:
    out = [" ".join(str(v).split())[:200] for v in values if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(out))[:MAX_DEVICES]


async def read_defender(bearer: str, kind: str, value: str, *, client: Any = None) -> SourceRead:
    """What Defender reports failing the control: devices, name and error (``""`` when read). Never raises.

    #5584 reopen 4: a configuration check is read by the advanced query; when Defender refuses it
    (the permission missing) or it fails, the secure configuration export is read instead, and an
    error names both reasons in plain words.
    """
    from urllib.parse import quote

    from app.core.egress import egress_client
    from app.services.inventory.connectors import microsoft as mde

    headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
    own = client is None
    http = client or egress_client(timeout=READ_TIMEOUT_SECONDS)
    try:
        if own:
            http = await http.__aenter__()
        if kind == "health":
            odata = quote(f"healthStatus eq '{HEALTH_STATUS[value]}'")
            url = f"{mde.MDE_BASE}/machines?$filter={odata}"
            machines, _cut, err = await mde._paged(http, url, headers, mde.DEFENDER, MAX_DEVICES)
            if err:
                return SourceRead(error=err)
            # #5987: by machine id, so name variants of one machine are one device; its id and lastSeen kept.
            details = machine_details(machines, mde.defender_machine_row)
            devices = _names(_first_names(machines, mde.defender_machine_row))
            last_events, telemetry_error = await _last_events(
                http, headers, [str(v.get("device_id") or "").lower() for v in details.values()]
            )
            silent, reporting = without_reporting(devices, details, last_events)
            return SourceRead(devices=silent, details=details, reporting=reporting, telemetry_error=telemetry_error)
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


async def _last_events(http: Any, headers: dict[str, str], machine_ids: list[str]) -> tuple[dict[str, str], str]:
    """The last EDR event per machine id within the window, and why it was not read (#5987). Never raises.

    A read that fails keeps every device (``({}, why)``): a device is never dropped on a guess.
    """
    from app.services.inventory.connectors import microsoft as mde

    ids = [i for i in machine_ids if _MACHINE_ID.match(i)]
    if not ids:
        return {}, ""
    try:
        resp = await http.post(
            f"{mde.MDE_BASE}{ADVANCED_QUERY_PATH}", headers=headers, json={"Query": telemetry_query(ids)}
        )
    except Exception as exc:
        return {}, f"{SOURCE_LABEL}: the telemetry query failed ({type(exc).__name__})"
    if resp.status_code in (401, 403):
        return {}, refused_message(resp.status_code, ADVANCED_QUERY_PERMISSION)
    if resp.status_code >= 400:
        return {}, f"{SOURCE_LABEL}: the telemetry query answered HTTP {resp.status_code}"
    out: dict[str, str] = {}
    for row in (resp.json() or {}).get("Results") or []:
        if isinstance(row, dict) and row.get("DeviceId") and row.get("LastEvent"):
            out[str(row["DeviceId"]).lower()] = str(row["LastEvent"])
    return out, ""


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


async def _bearers(db: AsyncSession) -> list[str]:
    """A Defender for Endpoint bearer per connected Defender integration of the platform."""
    import uuid

    from app.models.integration import Integration
    from app.services import exposure_findings
    from app.services.ctem_signal_sources import platform_connected_ids
    from app.services.integration_tools import _get_token
    from app.services.inventory.connectors.microsoft import mde_token

    out: list[str] = []
    connected = await platform_connected_ids(db, (PROVIDER,))
    # #4642: an integration whose intake is off is never read.
    intake = await exposure_findings.intake_states(db)
    for integration_id in sorted(connected.get(PROVIDER) or set()):
        if not intake.get(str(integration_id).lower(), True):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, PROVIDER, user_id=owner, integ=integration)
        if not token:
            continue
        bearer, _reason = await mde_token(str(token).strip(), integration_id)
        if bearer:
            out.append(bearer)
    return out


async def read_source(db: AsyncSession, key: str, *, now: float | None = None) -> SourceRead | None:
    """What the source reports for the control of case key *key* (#5584 reopen 4). Never raises.

    ``None`` for a key with no source read. A read that failed answers its error in plain words (no
    connected Defender integration, the permission refused, a timeout) and is tried again after
    :data:`RETRY_SECONDS`; a read kept :data:`CACHE_SECONDS`.
    """
    from datetime import UTC, datetime

    found = source_control(key)
    if found is None:
        return None
    clock = time.monotonic() if now is None else now
    kept = _CACHE.get(key)
    if kept is not None and kept[0] > clock:
        return kept[1]
    task = _PENDING.get(key)
    if task is None:
        try:
            bearers = await _bearers(db)
        except Exception as exc:
            bearers = []
            logger.warning("CTEM control %s: Defender credentials not read: %s", key, type(exc).__name__)
        task = asyncio.create_task(_read_all(bearers, found))
        _PENDING[key] = task
    done, _running = await asyncio.wait({task}, timeout=SWEEP_WAIT_SECONDS)
    if not done:
        return SourceRead(pending=True)
    _PENDING.pop(key, None)
    try:
        answer = task.result()
    except Exception as exc:
        answer = SourceRead(error=f"{SOURCE_LABEL}: the read failed ({type(exc).__name__})")
    answer.tried_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    if not answer.read:
        # #5584 reopen 4: a warning, not an info line: the case shows it too.
        logger.warning("CTEM control %s: failing devices not read from the source: %s", key, answer.error)
        _CACHE[key] = (clock + RETRY_SECONDS, answer)
        return answer
    _CACHE[key] = (clock + CACHE_SECONDS, answer)
    return answer


async def _read_all(bearers: list[str], found: tuple[str, str]) -> SourceRead:
    """The first readable answer across the Defender integrations, else the last error. Never raises."""
    answer = SourceRead(error=f"no {SOURCE_LABEL} integration is connected with its intake on")
    for bearer in bearers:
        try:
            answer = await asyncio.wait_for(read_defender(bearer, *found), READ_TIMEOUT_SECONDS)
        except TimeoutError:
            answer = SourceRead(error=f"{SOURCE_LABEL}: the read took longer than {int(READ_TIMEOUT_SECONDS)} s")
        except Exception as exc:
            answer = SourceRead(error=f"{SOURCE_LABEL}: the read failed ({type(exc).__name__})")
        if answer.read:
            break
    return answer


async def failing_devices(db: AsyncSession, key: str, *, now: float | None = None) -> list[str]:
    """The devices the source reports failing the control of case key *key* (#5584 reopen 3). Never raises.

    ``[]`` for a key with no source read, no connected Defender integration, or a read that failed.
    """
    answer = await read_source(db, key, now=now)
    return list(answer.devices) if answer is not None and answer.read else []
