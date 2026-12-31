# SPDX-License-Identifier: Apache-2.0

"""The record of another platform a check of a case was read on (#7475, pure).

``validations[].source`` is ``{platform, type, id, url}``: what the writer gave, checked here, or what the stored
reference itself says. It names the proof; it never changes a check's result, and a check without one is recorded as before.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import Any

from app.core.suite_products import Role, product_for
from app.services.ctem.signals.signal_sources import signal_provider_key
from app.services.inventory.record_links import MAX_RECORD_ID, address_of_source
from app.services.inventory.source_catalog import inventory_source

#: The key of the source record on a stored check.
SOURCE = "source"
#: The suite's own validation product: its stored ids may name a record of unknown kind.
OPENAEV: str = product_for(Role.EXPOSURE_VALIDATION).id
SCENARIO, SIMULATION, ATOMIC_TEST = "scenario", "simulation", "atomic_test"
#: The words a writer uses for a kind of record -> the one it is stored under.
_TYPES = {"exercise": SIMULATION, "atomic_testing": ATOMIC_TEST, "inject": ATOMIC_TEST, "machine": "device"}
_TYPE = re.compile(r"[a-z][a-z0-9_]{0,39}")
#: The reference of a planned scan (``scoping.exposure_rescan.scenario_ref``).
_SCENARIO_REF = "scenario:"
#: What the tool answers when a check names no record a person can open.
MISSING = (
    "no record to open: give source {platform, type, id} of the simulation, atomic test, scenario, device or alert read"
)


def platform_key(name: object) -> str:
    """The key of the platform *name* stands for, ``""`` when it names none."""
    text = str(name or "").strip().lower()
    entry = inventory_source(text)
    return entry.key if entry is not None else signal_provider_key(text)


def is_uuid(value: object) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def parse(raw: object, bases: Mapping[str, str]) -> dict[str, str] | None:
    """The source a writer gave, as it is stored, or ``None`` when it names no record. Never raises.

    Its address is kept only when it is http(s) on a host of that platform; the rest of the source stays.
    """
    if not isinstance(raw, Mapping):
        return None
    platform = platform_key(raw.get("platform"))
    kind = re.sub(r"[\s-]+", "_", str(raw.get("type") or "").strip().lower())
    kind = _TYPES.get(kind, kind)
    ident = str(raw.get("id") or "").strip()
    if not platform:
        return None
    if len(ident) > MAX_RECORD_ID or not ident.isprintable():
        ident = ""
    url = address_of_source(platform, str(raw.get("url") or "").strip() or None, bases)
    if not ident and not url:
        return None
    return {
        "platform": platform,
        "type": kind if _TYPE.fullmatch(kind) else "record",
        **({"id": ident} if ident else {}),
        **({"url": url} if url else {}),
    }


def of_check(check: Mapping[str, Any]) -> dict[str, str] | None:
    """The source record of a stored *check*: the one kept with it, else the scenario its reference names."""
    kept = check.get(SOURCE)
    if isinstance(kept, Mapping) and kept.get("platform"):
        return {str(k): str(v) for k, v in kept.items() if v}
    ref = str(check.get("ref") or "")
    if platform_key(check.get("provider")) == OPENAEV and ref.startswith(_SCENARIO_REF):
        ident = ref[len(_SCENARIO_REF) :].strip()
        return {"platform": OPENAEV, "type": SCENARIO, "id": ident} if ident else None
    return None


def untyped_openaev_id(check: object) -> str | None:
    """The OpenAEV id of a stored check whose kind of record is not known yet, else ``None``."""
    if not isinstance(check, Mapping) or SOURCE in check or platform_key(check.get("provider")) != OPENAEV:
        return None
    ref = str(check.get("ref") or "").strip()
    return ref if is_uuid(ref) else None
