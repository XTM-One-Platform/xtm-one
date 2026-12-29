# SPDX-License-Identifier: Apache-2.0

"""What a decision is about."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.services.ctem.assets.settled_devices import Devices, named_devices


def _plain(value: Any) -> str:
    return str(value or "").strip().lower()


def subject_of(kind: Any, ref: Any) -> tuple[str, str]:
    """The comparable ``(kind, ref)`` of a signal subject, ref normalized (pure)."""
    from app.services.ctem.risks import case_keys

    return _plain(kind), case_keys.norm(str(ref or ""))


def fixed_version_of(evidence: Any) -> str:
    """The fixed version a signal's *evidence* names, lower case, ``""`` when none (pure).

    Read from the evidence on both sides (the signal and the decided case's members), so one source
    of the version is compared with itself.
    """
    return _plain(evidence.get("fixed_version")) if isinstance(evidence, dict) else ""


@dataclass(frozen=True)
class Member:
    """What one signal of a closed case carried."""

    about: tuple[str, str]
    cves: frozenset[str]
    devices: Devices
    facts: Mapping[str, Any]
    fixed_version: str = ""


@dataclass(frozen=True)
class Decision:
    """One case a person decided, with its members (``ctem_decided_hold.decided_members``)."""

    case: Any
    members: Mapping[str, Any]
    accepted: bool = False


def member_of(row: Any) -> Member:
    """The :class:`Member` a signal, or a row of its columns, is (pure)."""
    from app.services.ctem.risks import case_keys
    from app.services.ctem.risks.new_facts import signal_facts

    return Member(
        about=subject_of(row.subject_kind, row.subject_ref),
        cves=frozenset(case_keys.signal_cves(row)),
        devices=named_devices(row.subject_kind, row.subject_ref, row.evidence, row.decision),
        # #6885: with who gave each score, so another source's figure is not read as a rise.
        facts=signal_facts(row.evidence, row.decision, row.trigger_path, getattr(row, "source_provider", "")),
        fixed_version=fixed_version_of(row.evidence),
    )
