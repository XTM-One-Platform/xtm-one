# SPDX-License-Identifier: Apache-2.0

"""The keys that join a signal to a case."""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.assets.signal_facts import CVE_ID

_KEY_SPACES = re.compile(r"\s+")


def norm(value: str | None) -> str:
    return _KEY_SPACES.sub(" ", (value or "").strip().lower())


#: The evidence keys a signal names its CVEs under (#5409).
_CVE_KEYS: tuple[str, ...] = ("cve", "cve_id", "cves")


def signal_cves(signal: Any) -> list[str]:
    """Every distinct CVE id a signal names, upper case, in order (#5409, pure).

    Read from the evidence's ``cve``, ``cve_id`` and ``cves`` (a string or a list each), then the
    subject reference and label.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    values: list[object] = []
    for name in _CVE_KEYS:
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    values += [getattr(signal, "subject_ref", None), getattr(signal, "subject_label", None)]
    found = [m.group(0).upper() for v in values if isinstance(v, str) for m in CVE_ID.finditer(v)]
    return list(dict.fromkeys(found))


#: #7319: the case of the devices whose EDR sensor checks in but sends no data, whichever path reports them.
SILENT_SENSOR_KEY = "restore_coverage:cause/xtm_one/sensor_silent"
#: #7319: the control keys that name the same fault (the health states of a sensor that sends nothing).
SILENT_SENSOR_CONTROLS: tuple[str, ...] = (
    "restore_control:control/sensor-health-nosensordata",
    "restore_control:control/sensor-health-nosensordataimpairedcommunication",
)


#: #7319: the control keys of the sensor states that may be the same fault. The inventory evaluation tells: a device it
#: follows on the silent sensor case has sent no activity within the threshold.
SENSOR_STATE_CONTROLS: tuple[str, ...] = (
    "restore_control:control/sensor-health-inactive",
    "restore_control:control/sensor-health-impairedcommunication",
)


def is_silent_sensor_case(case: Any) -> bool:
    """Whether *case* is the case of the silent sensors, under either spelling of its first key (#7319, pure)."""
    keys = getattr(case, "keys", None) or [""]
    return canonical_key(str(keys[0])) == SILENT_SENSOR_KEY


def follows_sensors(case: Any) -> bool:
    """Whether *case* follows the state of EDR sensors, silent or not (#7319, pure)."""
    keys = [canonical_key(str(k)) for k in getattr(case, "keys", None) or []]
    return any(k == SILENT_SENSOR_KEY or k in SENSOR_STATE_CONTROLS for k in keys)


#: The prefix of a case key on one device alone (#5409).
DEVICE_KEY_PREFIX = "patch:asset/"


def canonical_key(key: str) -> str:
    """The spelling of a case key two open cases of one fix share (#2558): a vulnerability patch on its CVE, a silent
    sensor on its coverage cause (#7319)."""
    if key in SILENT_SENSOR_CONTROLS:
        return SILENT_SENSOR_KEY
    if key.startswith("patch:vulnerability/"):
        found = CVE_ID.search(key)
        if found:
            return f"patch:vulnerability/{found.group(0).lower()}"
    return key


def cve_of_key(key: str) -> str | None:
    """The CVE id a ``patch:vulnerability/<cve>`` key names, upper case, else ``None`` (#5606, pure)."""
    if not isinstance(key, str) or not key.startswith("patch:vulnerability/"):
        return None
    found = CVE_ID.search(key)
    return found.group(0).upper() if found else None
