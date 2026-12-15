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
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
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
#: The time one source read may take inside the case sweep.
READ_TIMEOUT_SECONDS = 15.0

ADVANCED_QUERY_PATH = "/advancedqueries/run"

_CACHE: dict[str, tuple[float, list[str]]] = {}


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

    *scid* is checked against ``scid-<digits>`` before it is written into the query.
    """
    if not _SCID.match(scid):
        raise ValueError(f"not a configuration id: {scid!r}")
    return (
        "DeviceTvmSecureConfigurationAssessment"
        f' | where ConfigurationId == "{scid}"'
        " | summarize arg_max(Timestamp, *) by DeviceId"
        " | where IsApplicable == 1 and IsCompliant == 0"
        " | project DeviceName"
        f" | take {MAX_DEVICES}"
    )


def _names(values: list[Any]) -> list[str]:
    out = [" ".join(str(v).split())[:200] for v in values if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(out))[:MAX_DEVICES]


async def read_defender(bearer: str, kind: str, value: str, *, client: Any = None) -> tuple[list[str], str]:
    """The devices Defender reports failing the control, and the error (``""`` when read). Never raises."""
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
                return [], err
            return _names([mde.defender_machine_row(m)["name"] for m in machines]), ""
        resp = await http.post(
            f"{mde.MDE_BASE}{ADVANCED_QUERY_PATH}", headers=headers, json={"Query": assessment_query(value)}
        )
        if resp.status_code in (401, 403):
            return [], mde.missing_scope_message(mde.DEFENDER, resp.status_code)
        if resp.status_code >= 400:
            return [], f"{mde.DEFENDER}: HTTP {resp.status_code}"
        rows = (resp.json() or {}).get("Results") or []
        return _names([r.get("DeviceName") for r in rows if isinstance(r, dict)]), ""
    except Exception as exc:  # reported, never guessed
        return [], f"{mde.DEFENDER}: {type(exc).__name__}"
    finally:
        if own:
            await http.__aexit__(None, None, None)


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


async def failing_devices(db: AsyncSession, key: str, *, now: float | None = None) -> list[str]:
    """The devices the source reports failing the control of case key *key* (#5584 reopen 3). Never raises.

    ``[]`` for a key with no source read, no connected Defender integration, or a read that failed
    (logged; tried again after :data:`RETRY_SECONDS`).
    """
    found = source_control(key)
    if found is None:
        return []
    clock = time.monotonic() if now is None else now
    kept = _CACHE.get(key)
    if kept is not None and kept[0] > clock:
        return list(kept[1])
    devices: list[str] = []
    error = "no connected Defender integration"
    try:
        for bearer in await _bearers(db):
            devices, error = await asyncio.wait_for(read_defender(bearer, *found), READ_TIMEOUT_SECONDS)
            if not error:
                break
    except Exception as exc:
        devices, error = [], type(exc).__name__
    if error:
        logger.info("CTEM control %s: failing devices not read from the source: %s", key, error)
        _CACHE[key] = (clock + RETRY_SECONDS, [])
        return []
    _CACHE[key] = (clock + CACHE_SECONDS, devices)
    return list(devices)
