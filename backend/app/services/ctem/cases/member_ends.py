# SPDX-License-Identifier: Apache-2.0

"""Whether a rule decides a member of a case again, and what ends an open one (#6544, #7240), pure."""

from __future__ import annotations

from typing import Any

from app.services.ctem.cases import source_control_reads
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import control_signals, coverage_causes, fix_resolution
from app.services.ctem.signals import signal_sources

#: The trigger paths a rule decides again today.
RESCOPED_PATHS: tuple[str, ...] = ("stale_asset", "surface_drift", "blind_spot")
#: The path of the cases the daily inventory evaluation re-scopes by itself (``case_rescope_run.daily_blind_spot_pass``).
DAILY_PATH = "blind_spot"
INVENTORY = "stale_asset:xtm_one:"
SURFACE = "stale_asset:attack_surface:"
DRIFT_HOST = "surface_drift:attack_surface:"
NEW_HOST = ":new_host"
DRIFT_ASSET = "surface_drift:openaev:"
SENSOR_GAP = "blind_spot:xtm_one:"
AGENT_GAP = "blind_spot:openaev-agent:"
#: #5622: an agent-recorded gap that names its device by host (subject kind ``asset``, the default key shape).
ASSET_GAP = "blind_spot:asset:"
#: Evidence fields an OpenAEV agent gap names its asset by.
AGENT_ID_FIELDS: tuple[str, ...] = ("openaev_asset_id", "asset_id")


def sensor_device(key: str) -> tuple[str, str]:
    """``(detail, device key)`` of an EDR pass ``blind_spot`` key, else ``("", "")``."""
    if not key.startswith(SENSOR_GAP):
        return "", ""
    detail, _, device = key[len(SENSOR_GAP) :].partition(":")
    if detail not in ("no_sensor", "sensor_silent", "merge_candidate") or not device.startswith(("asset:", "record:")):
        return "", ""
    return detail, device


def asset_host(key: str) -> str:
    """#5622: the host a ``blind_spot:asset:<host>`` gap names (a CVE tail left out), else ``""``."""
    if not key.startswith(ASSET_GAP):
        return ""
    return key[len(ASSET_GAP) :].split(":cve-")[0].strip()


def agent_refs(key: str, evidence: dict[str, Any]) -> tuple[list[str], str]:
    """The OpenAEV asset ids and the host an OpenAEV agent gap names; ``([], "")`` for another gap."""
    ids = [str(evidence.get(f) or "").strip() for f in AGENT_ID_FIELDS]
    ids = [i for i in dict.fromkeys(ids) if i]
    host = key[len(AGENT_GAP) :].strip() if key.startswith(AGENT_GAP) else ""
    if not key.startswith(AGENT_GAP) and not (ids and str(evidence.get("source") or "").lower() == "openaev"):
        return [], ""
    return ids, host


def has_rule(signal: Any) -> bool:
    """Whether a rule decides *signal* again (pure): ``case_rescope.decide_member`` answers ``NO_RULE`` for any other."""
    key, path = str(signal.dedupe_key or ""), signal.trigger_path
    if path == "control_decay":
        # #7319: a silent sensor ends by the coverage rule, whichever path reported it.
        return coverage_causes.is_silent_sensor(signal)
    if path not in RESCOPED_PATHS:
        return False
    if path == "blind_spot":
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        # OpenCRQ evidence health and every other coverage gap keep their own path.
        return bool(
            signal_sources.signal_provider_named_as_inventory_gap(path, getattr(signal, "subject_ref", None))
            or sensor_device(key)[0]
            or asset_host(key)
            or agent_refs(key, evidence) != ([], "")
        )
    if path == "surface_drift":
        return (key.startswith(DRIFT_HOST) and key.endswith(NEW_HOST)) or key.startswith(DRIFT_ASSET)
    return key.startswith(INVENTORY) or (key.startswith(SURFACE) and key.endswith(":unseen"))


def control_read_measures(signal: Any, case: Any, key: str) -> bool:
    """Whether a read of the control *key* says anything about *signal*, a member of *case* (#6544, pure).

    The scoped join (#6400) puts coverage gaps, and before #6828 signals of other controls, on a control case: the
    read never measured those. It speaks for a ``control_decay`` signal whose evidence names its control
    (``control_signals.control_fix_of``), and for one naming no control that the case was keyed on before it was
    re-keyed on its control (its per-device key is kept in the case's keys).
    """
    if getattr(signal, "trigger_path", None) != "control_decay":
        return False
    named = control_signals.control_fix_of(signal)
    if named is not None:
        return named.key == key
    own = fix_resolution.fix_of(signal).key
    return own.startswith(control_signals.PER_ASSET_CONTROL_PREFIX) and own in (getattr(case, "keys", None) or [])


def control_read_ends(signal: Any, case: Any) -> bool:
    """Whether the read of a control of *case* closes its member *signal* once healthy (pure, #7240)."""
    keys = [k for k in getattr(case, "keys", None) or [] if k not in case_keys.SILENT_SENSOR_CONTROLS]
    return any(
        source_control_reads.member_evidence(k) is not None and control_read_measures(signal, case, k) for k in keys
    )


#: What ends an open member of a case (#7240), the one that asks the most of a person first.
ENDS_BY_VALIDATION = "validation"
ENDS_BY_CONTROL_READ = "control_read"
ENDS_BY_EVALUATION = "evaluation"
MEMBER_ENDS = (ENDS_BY_VALIDATION, ENDS_BY_CONTROL_READ, ENDS_BY_EVALUATION)


def member_end(case: Any, signal: Any) -> str | None:
    """What ends the open member *signal* of *case* (pure, #7240), ``None`` when only a check or a person does.

    A validation plan leaves the whole case to its validation (``case_rescope.case_outcome``). The read of its control
    closes a ``control_decay`` member (:func:`control_read_ends`), never the last open one. The daily inventory
    evaluation closes a coverage gap or a silent sensor (#7319) a rule decides, on the cases it reads
    (``case_rescope_run.daily_blind_spot_pass``).
    """
    if getattr(case, "validation_plan", False):
        return ENDS_BY_VALIDATION
    if control_read_ends(signal, case):
        return ENDS_BY_CONTROL_READ
    if case.trigger_path == DAILY_PATH and has_rule(signal) and signal.trigger_path in (DAILY_PATH, "control_decay"):
        return ENDS_BY_EVALUATION
    return None
