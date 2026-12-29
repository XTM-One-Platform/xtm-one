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


#: The prefix of a case key on one device alone (#5409).
DEVICE_KEY_PREFIX = "patch:asset/"


def canonical_key(key: str) -> str:
    """The spelling of a case key two open cases of one fix share (#2558): a vulnerability patch on its CVE."""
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
