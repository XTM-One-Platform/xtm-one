# SPDX-License-Identifier: Apache-2.0

"""Recording a signal."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import INTAKES, CtemSignal
from app.services.ctem.cases import case_rescope, intake_pause
from app.services.ctem.scoping import control_findings, decision_devices, device_places
from app.services.ctem.signals import member_devices as ctem_member_devices
from app.services.ctem.signals import open_devices as ctem_open_devices
from app.services.ctem.signals import signal_refused as ctem_signal_refused
from app.services.ctem.signals import signal_sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals.rollback import seen_since_rollback


async def _corrected_source(db: AsyncSession, clean: ctem_signals.SignalInput, stored: Any) -> str:
    """#7522: the connected integration an agent's sighting corrects the source of its own signal to, else ``""``.

    *stored* is the locked row. A source object id belongs to the source that gave it, so such a signal keeps both.
    """
    named = ctem_signals.corrected_source(clean.trigger_path, stored[4], clean.source_provider)
    if not named or stored[5] != "tool" or stored[6]:
        return ""
    return named if (await signal_sources.connected_integration_ids(db, (named,))).get(named) else ""


async def record_signal(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    signal: ctem_signals.SignalInput,
    recorded_via: str,
    recorded_by: str,
    now: datetime | None = None,
    recorded_by_agent_id: str | None = None,
    recorded_by_run_id: str | None = None,
    check_premise: bool = False,
) -> tuple[CtemSignal, bool]:
    """Record *signal* once per recorder and dedupe key; ``(row, created)``. The caller commits.

    #4803: a ``blind_spot`` signal recorded through a tool or the API whose premise fails is refused with
    :class:`SignalPremiseRefusedError`; *check_premise* (#6375) applies the same check to a listener
    intake that records a claim an agent or a person wrote (a case's side finding retried at close).

    *recorded_by_agent_id* and *recorded_by_run_id* name the agent and the run that recorded it
    through a tool (#2971): stored on the first sighting, never moved by a later one.

    The conflict scope holds the recorder: a caller never reaches, reads or
    overwrites a row another user or a listener recorded under the same key.

    A known key moves ``last_seen_at`` to the later of the stored one and this
    sighting, adds one to ``seen_count`` and merges this sighting's evidence into
    the stored one (:func:`merge_evidence`, #2543: a sighting without PIR data
    never erases the PIR matches nor downgrades the floor); the first sighting's
    recorder, state, decision and case stay. Its source stays too, unless the sighting says
    several providers can see the finding (``joins_sources``, #6855): its provider joins the stored one. #7522: or
    unless an agent, which named a source that cannot produce the finding, now names the connected integration it
    read (:func:`~app.services.ctem.signals.signals.corrected_source`); no state, decision or case follows from it.

    #4282: an OpenCTI ``update`` of an object already recorded is such a sighting, never a
    new row; the row answered carries ``gate_fields_changed`` (not stored), true when the
    sighting changed a field the gate reads (:data:`GATE_EVIDENCE_KEYS`), so
    ``evaluate_after_record`` decides it again. No read beyond the row lock already taken.

    #6728: a sighting of a member of a closed case that names a device the case did not hold is recorded as a
    signal of its own, which is the row answered (:mod:`app.services.ctem.signals.member_devices`). #6739: so is one of a
    member of an open case, unless the source sent its whole list (:mod:`app.services.ctem.signals.open_devices`).

    #7277: a sighting of a signal the rollback of a provider-added pass discarded sends it back to the gate
    (:func:`~app.services.ctem.signals.signals.rolled_back_to_gate`).
    """
    if recorded_via not in INTAKES:
        raise ctem_signals.SignalError(f"recorded_via must be one of: {', '.join(INTAKES)}")

    # #2528: every source records through here, so one check pauses them all while a purge deletes;
    # #2820: the pause ends with the delete step, so live intake runs during the resync.
    by_claim = check_premise or recorded_via in ("tool", "api")
    clean = ctem_signals.normalize(signal, claimed=by_claim)
    if by_claim and clean.trigger_path == "blind_spot":
        # #4803: a coverage gap whose sensor stopped with every other source of the device is a staleness
        # question the stale-asset policy answers, never a coverage case: refused with the reason.
        why = await case_rescope.refused_premise(
            db,
            organization_id,
            trigger_path=clean.trigger_path,
            dedupe_key=clean.dedupe_key or "",
            evidence=clean.evidence,
            observed_at=clean.observed_at,
            now=now,
        )
        if why:
            raise ctem_signals.SignalPremiseRefusedError(
                f"blind_spot refused, its premise does not hold (#4803): {why}"
            )
    hits_key = ctem_signals.pir_desk_triage_rule_key(clean.dedupe_key) if recorded_via in ("tool", "api") else None
    if hits_key is not None:
        # #6413: a triage verdict never claims rows its rule's hits signal says were not reviewed.
        hits = (
            await db.execute(
                select(CtemSignal.evidence).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == (ctem_signals._clean(recorded_by, 64) or ctem_signals.SYSTEM_ACTOR),
                    CtemSignal.dedupe_key == hits_key,
                )
            )
        ).first()
        why = ctem_signals.triage_coverage_refusal(clean.evidence, hits[0] if hits is not None else None)
        if why:
            raise ctem_signals.SignalCoverageRefusedError(why)
    if not intake_pause.RESYNC_BYPASS.get() and await intake_pause.intake_paused():
        # #2821: the refused signal is kept, normalized, and recorded once intake reopens.
        kept = await ctem_signal_refused.keep(
            organization_id,
            clean,
            recorded_via=recorded_via,
            recorded_by=ctem_signals._clean(recorded_by, 64) or ctem_signals.SYSTEM_ACTOR,
            recorded_by_agent_id=recorded_by_agent_id,
            recorded_by_run_id=recorded_by_run_id,
        )
        raise ctem_signals.SignalIntakePausedError(kept=kept)
    at = now or datetime.now(UTC)
    observed = clean.observed_at or at
    recorder = ctem_signals._clean(recorded_by, 64) or ctem_signals.SYSTEM_ACTOR
    # #6416: a finding recorded before its discriminator joined the key is met under its old key.
    clean = await control_findings.same_finding_key(db, organization_id, recorder, clean, claimed=by_claim)
    # #6416: an agent's or a person's claim under a subject key keeps its first summary, and a changed one
    # on a signal in a case is written on that case (back to the gate when the case is closed).
    claimed = by_claim and not clean.source_external_id
    # A label that says what was found stays the first sighting's; any other is the latest one (#3217).
    keep_label = claimed and bool(ctem_signals.label_finding(clean, clean.subject_label))
    values = {
        "id": uuid.uuid4(),
        "organization_id": organization_id,
        "trigger_path": clean.trigger_path,
        "lens": clean.lens,
        "source_provider": clean.source_provider,
        "source_external_id": clean.source_external_id,
        "subject_kind": clean.subject_kind,
        "subject_ref": clean.subject_ref,
        "subject_label": clean.subject_label,
        "observed_at": observed,
        "first_seen_at": observed,
        "last_seen_at": observed,
        "seen_count": 1,
        "evidence": clean.evidence,
        "dedupe_key": clean.dedupe_key,
        "state": "new",
        "recorded_via": recorded_via,
        "recorded_by": recorder,
        "recorded_by_agent_id": ctem_signals._clean(recorded_by_agent_id, 64) or None,
        "recorded_by_run_id": ctem_signals._clean(recorded_by_run_id, 64) or None,
        "created_at": at,
        "updated_at": at,
        # #4972: the recheck clock starts at the first sighting; the re-sighting below never moves it.
        "gate_attempted_at": at,
    }
    insert = pg_insert(CtemSignal).values(**values)
    row = CtemSignal.__table__.c
    known = (
        select(
            CtemSignal.evidence,
            CtemSignal.subject_label,
            CtemSignal.id,
            CtemSignal.case_id,
            CtemSignal.source_provider,
            CtemSignal.recorded_via,
            CtemSignal.source_external_id,
            CtemSignal.last_seen_at,
        )
        .where(CtemSignal.organization_id == organization_id, CtemSignal.recorded_by == values["recorded_by"])
        .with_for_update()
    )
    found: Any = None
    changed = False
    before: Any = None
    claim: tuple[str, str] | None = None
    attempts = 2
    while attempts:
        attempts -= 1
        # #2543: the stored evidence is read under a row lock and merged, never replaced.
        stored = (await db.execute(known.where(CtemSignal.dedupe_key == clean.dedupe_key))).first()
        if stored is None:
            # A first sighting; a writer that inserts the same key meanwhile sends this one to the merge.
            found = (
                await db.execute(
                    insert.on_conflict_do_nothing(constraint="uq_ctem_signals_org_recorder_dedupe").returning(
                        row.id, row.seen_count
                    )
                )
            ).first()
            if found is not None:
                break
            continue
        before = stored[0]
        if claimed:
            claim = ctem_signals.changed_claim(replace(clean, evidence=stored[0] or {}, subject_label=stored[1]), clean)
        merged = ctem_signals.merge_evidence(
            stored[0],
            clean.evidence,
            keep_first_summary=claimed,
            fresh_claim=claim[1] if claim else None,
            read_at=stored[7].isoformat() if stored[7] else "",
        )
        if stored[3] is not None:
            # #6728, #6739: the member of a case keeps its devices; one it does not hold has its own signal.
            placed = await device_places.place(
                db, stored[2], stored[3], stored[0], clean, at=at, claims=claim is not None
            )
            if placed is not None and placed.own is not None:
                clean, attempts, claim = placed.own, 2, None
                insert = pg_insert(CtemSignal).values(
                    **{**values, "evidence": clean.evidence, "dedupe_key": clean.dedupe_key}
                )
                continue
            if placed is not None:
                if placed.some:
                    merged = ctem_open_devices.keep_running_versions(stored[0] or {}, merged)
                merged = ctem_member_devices.keep_devices(stored[0] or {}, merged, clean.evidence, placed.waiting)
        # #6301: read on the merged evidence, so a sighting re-decides the gate only when it adds a product.
        changed = ctem_signals.gate_fields_changed(stored[0], merged)
        source = ""
        if clean.joins_sources:
            source = ctem_signals.joined_source(stored[4], clean.source_provider)
        elif recorded_via == "tool" and not clean.source_external_id:
            source = await _corrected_source(db, clean, stored)
        joined = {"source_provider": source} if source else {}
        statement = insert.on_conflict_do_update(
            constraint="uq_ctem_signals_org_recorder_dedupe",
            set_={
                "last_seen_at": func.greatest(row.last_seen_at, insert.excluded.last_seen_at),
                "observed_at": insert.excluded.observed_at,
                "seen_count": row.seen_count + 1,
                "evidence": merged,
                "subject_label": func.coalesce(row.subject_label, insert.excluded.subject_label)
                if keep_label
                else func.coalesce(insert.excluded.subject_label, row.subject_label),
                "updated_at": insert.excluded.updated_at,
                **joined,
            },
        ).returning(row.id, row.seen_count)
        found = (await db.execute(statement)).one()
        break
    if found is None:
        raise RuntimeError(f"CTEM signal {clean.dedupe_key} neither inserted nor found after a concurrent insert")
    signal_id, seen = found
    stored = await db.get(CtemSignal, signal_id, populate_existing=True)
    if stored is None:  # the row was just written in this transaction
        raise RuntimeError(f"CTEM signal {signal_id} not readable after its upsert")
    # Transient too, reset: one session may answer the same row twice (a bulk record).
    setattr(stored, "joined_case", None)  # noqa: B010
    back_to_gate = False
    rolled_back = seen != 1 and seen_since_rollback(stored)
    if seen != 1 and stored.case_id is not None:
        # #6703: the closed case keeps the devices its decision covered, not those this sighting names.
        await decision_devices.note_covered(db, stored, before, at=at, leaves=claim is not None or rolled_back)
    if claim is not None and seen != 1 and stored.case_id is not None:
        earlier, fresh = claim
        back_to_gate = await ctem_signals._note_changed_evidence(
            db, stored, earlier=earlier, fresh=fresh, actor=recorder, at=at
        )
    if rolled_back:
        await ctem_signals.rolled_back_to_gate(db, stored, at=at)
    # #4282: transient, read by evaluate_after_record; never a column.
    setattr(stored, "gate_fields_changed", (changed or back_to_gate) and seen != 1)  # noqa: B010
    return stored, seen == 1
