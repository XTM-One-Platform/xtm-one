# SPDX-License-Identifier: Apache-2.0

"""The findings on one control."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services.ctem.scoping import control_signals
from app.services.ctem.signals import signals as ctem_signals


def control_finding(trigger_path: str, evidence: Any) -> str:
    """#6543: the control a ``control_decay`` evidence names, as its case key without the kind; ``""`` for none. Pure.

    Read as the case loop keys the control's case (``control_signals.control_fix_of``), so a signal and its
    case always name the same control: ``control/scid-5091``, ``control/sensor-health-inactive``, ``fix/...``.
    """
    from types import SimpleNamespace

    fix = control_signals.control_fix_of(SimpleNamespace(trigger_path=trigger_path, evidence=evidence))
    return fix.key.partition(":")[2] if fix is not None else ""


def control_member_finding(trigger_path: str, evidence: Any) -> str:
    """#6543: :func:`control_finding` for a member signal of a control reading, ``""`` for any other signal. Pure."""
    if not isinstance(evidence, dict) or evidence.get(ctem_signals.CONTROL_MEMBER_EVIDENCE) is not True:
        return ""
    return control_finding(trigger_path, evidence)


async def same_finding_key(
    db: AsyncSession,
    organization_id: uuid.UUID,
    recorder: str,
    clean: ctem_signals.SignalInput,
    *,
    claimed: bool = False,
) -> ctem_signals.SignalInput:
    """#6416: *clean* under its legacy key when a signal holds that key for the same finding, else as is.

    No migration rekeys a stored signal: a sighting whose new key is unknown and whose legacy key holds
    a signal of the same :func:`finding_discriminator` (that finding, recorded before #6416) is that
    signal; a legacy signal of another finding (or of none) stays apart. With *claimed* the subject labels
    are read too (:func:`label_finding`).
    """
    legacy = clean.legacy_dedupe_key
    if not legacy or legacy == clean.dedupe_key:
        return clean
    rows = (
        await db.execute(
            select(CtemSignal.dedupe_key, CtemSignal.evidence, CtemSignal.subject_label).where(
                CtemSignal.organization_id == organization_id,
                CtemSignal.recorded_by == recorder,
                CtemSignal.dedupe_key.in_((clean.dedupe_key, legacy)),
            )
        )
    ).all()
    stored = {key: (evidence or {}, label) for key, evidence, label in rows}
    if clean.dedupe_key in stored or legacy not in stored:
        return clean
    evidence, label = stored[legacy]
    if await _legacy_of_another_control(db, organization_id, recorder, clean, evidence):
        return clean
    was = ctem_signals.label_finding(replace(clean, evidence=evidence), label) if claimed else ""
    said = ctem_signals.label_finding(clean, clean.subject_label) if claimed else ""
    if ctem_signals.finding_discriminator(evidence, was) != ctem_signals.finding_discriminator(clean.evidence, said):
        return clean
    return replace(clean, dedupe_key=legacy)


async def _legacy_of_another_control(
    db: AsyncSession, organization_id: uuid.UUID, recorder: str, clean: ctem_signals.SignalInput, evidence: Any
) -> bool:
    """#6543: whether the signal under the legacy key of a control member belongs to another control's case.

    True when its evidence names another control, or when it is attached to another case than the one this
    sighting was found on: before #6543 a second control's sighting overwrote the evidence of the first
    case's signal, so the evidence alone may name the new control. Always ``False`` for any other signal.
    """
    control = control_member_finding(clean.trigger_path, clean.evidence)
    if not control:
        return False
    if control_finding(clean.trigger_path, evidence) != control:
        return True
    case_id = await db.scalar(
        select(CtemSignal.case_id).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.recorded_by == recorder,
            CtemSignal.dedupe_key == clean.legacy_dedupe_key,
        )
    )
    return case_id is not None and str(case_id) != str(clean.evidence.get("found_on_case") or "")
