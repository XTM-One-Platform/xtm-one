# SPDX-License-Identifier: Apache-2.0

"""What the events of the connected sources do to cases."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping
from typing import Any

from app.services.ctem.scoping import pir_floor
from app.services.ctem.signals import deliveries
from app.services.ctem.signals import signal_listeners as ctem_signal_listeners

logger = logging.getLogger(__name__)


async def note_event(
    provider: str,
    event_key: str,
    payload: Mapping[str, Any],
    *,
    verified: bool,
    session_factory: Any = None,
    integration_id: str | None = None,
    replay: bool = False,
) -> bool:
    """Record the signal a webhook delivery carries, if any; never raises. ``True`` when one was recorded.

    XTM One mode only, once an organization is set up, and only for a delivery
    *verified* against a configured webhook secret: the route accepts an
    unsigned delivery when no secret is set, and such a delivery is never
    trusted with a signal. *session_factory* opens the session (the queued
    intake passes its own engine's, #2584); the web pool's by default.
    *integration_id* names the integration the delivery came on (``oauth_default`` for the
    provider-level route): an integration an administrator took off the source records
    nothing for it (#2736). ``None``: no integration filter, as before. Every verified delivery
    of a named integration stamps its last delivery time, whatever it records (#2736).
    *replay*: the purge resync replays the delivery (#3193); the evidence says so, the source key
    stays the listener's for the exclusions, and the last delivery time is not stamped.
    """
    from app.core.config import settings
    from app.services.ctem.signals.signal_inbox import record_step

    if not verified or settings.is_copilot_like or not isinstance(payload, Mapping):
        return False
    # #4671: each step of a recording is added to the record phase of the inbox pass under way.
    lap = time.monotonic()
    if integration_id and not replay:
        from app.services.ctem.signals.signal_sources import note_delivery

        await note_delivery(provider, integration_id, session_factory=session_factory)
        lap = record_step("delivery stamp", lap)
    hooks = deliveries.of(provider)
    if hooks.act is not None and hooks.acts(event_key):
        await hooks.act(event_key, payload, integration_id, replay)
        return False
    if hooks.reopened_id is not None and event_key in hooks.reopens_on and not replay:
        # #4363: the re-sighting below raises nothing on a signal that holds a case (#1409): the
        # members a closing delivery closed reopen here, then the signal is re-sighted as before.
        # A resync replay (#3193) never reopens: the delivery may predate a later close.
        reopened_id = hooks.reopened_id(event_key, payload)
        await _reopen_at_source(
            provider,
            reopened_id,
            note=f"reopened at source: {event_key} {reopened_id}",
            session_factory=session_factory,
        )
    if hooks.complete is not None and event_key in hooks.completes:
        payload = await hooks.complete(payload, integration_id)
        lap = record_step(f"{provider} issue detail", lap)
    found = ctem_signal_listeners.match(provider, event_key, payload)
    lap = record_step("match", lap)
    if found is None:
        return False
    row, fields = found
    if hooks.name_subject is not None:
        await hooks.name_subject(fields, payload, integration_id)
        lap = record_step(f"{provider} repository", lap)
    from app.core.database import async_session
    from app.services.ctem.cases import signal_record
    from app.services.ctem.core.loop_stream import publish_signal_update
    from app.services.ctem.signals import signals as ctem_signals
    from app.services.organizations import primary_for_signal

    open_session = session_factory or async_session
    from app.services.ctem.signals.signal_sources import (
        cached_exclusions,
        cached_integration_exclusions,
        excluded_integrations,
        excluded_sources,
        integration_excluded,
        is_excluded,
        remember_exclusions,
        remember_integration_exclusions,
    )

    # A delivery of the provisioned PIR playbook is the playbook source, any other the listener (#1445).
    kind = "pir_playbook" if payload.get("xtm_source") == "pir_playbook" else "listener"
    # #2583 point 7: a delivery of a source excluded from its path records no signal (cached map). #4642: the
    # routing no longer drops the finding itself: it is kept in the exposure findings layer below.
    cached = cached_exclusions()
    routed = not (cached is not None and is_excluded(cached[1], row.trigger_path, provider, kind, row.source))
    cached_ids = cached_integration_exclusions() if integration_id else None
    if cached_ids is not None and integration_excluded(cached_ids[1], provider, kind, row.source, integration_id):
        routed = False

    try:
        async with open_session() as db:
            # #5043: created when missing, the organization context is optional; a failure is logged.
            primary = await primary_for_signal(db, f"a {provider} {event_key} delivery")
            if primary is None:
                return False
            from app.services.exposure_findings import intake_enabled

            # #4642: an integration whose intake is off keeps nothing: no finding, no signal.
            if not await intake_enabled(db, integration_id):
                logger.info("CTEM %s %s delivery not kept: the integration's intake is off", provider, event_key)
                return False
            lap = record_step("session and organization", lap)
            if routed and (cached is None or cached[0] != primary.id):
                excluded = await excluded_sources(db, primary.id)
                remember_exclusions(primary.id, excluded)
                if is_excluded(excluded, row.trigger_path, provider, kind, row.source):
                    routed = False
            if routed and integration_id and (cached_ids is None or cached_ids[0] != primary.id):
                # #2736: a delivery of an integration taken off this source records nothing for it.
                by_integration = await excluded_integrations(db, primary.id)
                remember_integration_exclusions(primary.id, by_integration)
                if integration_excluded(by_integration, provider, kind, row.source, integration_id):
                    routed = False
            # #4642: the finding first, whatever the routing.
            lap = record_step("exclusions", lap)
            kept = await ctem_signal_listeners._keep_finding(
                db,
                primary.id,
                provider,
                kind,
                row.trigger_path,
                fields,
                integration_id,
                used=routed,
                replay=replay,
                subject_kind=row.subject_kind,
            )
            lap = record_step("finding", lap)
            from app.services.ctem.cases import exposure_settle

            # #6698: a port read open decides the listed asset it is on again, whatever the finding's own routing.
            woken = await exposure_settle.note_port_finding(
                db, primary.id, provider, fields["evidence"], integration_id=integration_id
            )
            if not routed:
                if kept or woken:
                    await db.commit()
                await exposure_settle.publish(db, woken)
                return False
            if row.trigger_path in ("relevant_threat", "new_vulnerability") and fields["evidence"].get("pir"):
                from app.services.ctem.scoping.trigger_rules import PIR_FLOOR_KEY

                # #2434: a vulnerability's floor too, so its fleet routes on the event, not a trigger.
                floor = "threat" if row.trigger_path == "relevant_threat" else "vulnerability"
                fields["evidence"][PIR_FLOOR_KEY] = await pir_floor.pir_floor(
                    db, primary.id, fields["evidence"].get("pir"), kind=floor
                )
            # #2543: a sighting with no PIR data writes no floor; record_signal merges it with the stored one.
            from app.services.ctem.signals.source_paths import source_key

            # #2436: the source that recorded it, so the signal sources view counts each source apart.
            fields["evidence"][ctem_signals.SOURCE_KEY_EVIDENCE] = source_key(provider, kind, row.source)
            # #3040: the integration the delivery came on, so a source fed by several integrations of one
            # provider says which one produced the signal (every one that saw it is merged, never doubled).
            if integration_id:
                fields["evidence"][ctem_signals.INTEGRATION_EVIDENCE] = integration_id
            if replay:
                # #3193: a resync replay reads as one, never as a live delivery.
                fields["evidence"][ctem_signals.REPLAY_EVIDENCE] = True
            signal, created = await signal_record.record_signal(
                db,
                organization_id=primary.id,
                signal=ctem_signals.SignalInput(
                    trigger_path=row.trigger_path,
                    lens=row.lens,
                    source_provider=provider,
                    source_external_id=fields["external_id"],
                    subject_kind=row.subject_kind,
                    subject_ref=fields["ref"],
                    subject_label=fields["label"],
                    evidence=fields["evidence"],
                    # #3162: a software relationship to a CVE is keyed on (CVE, product family).
                    dedupe_key=fields.get("dedupe_key"),
                    # #6739: a delivery about one finding, under its own id, names every device of it.
                    whole_device_list=bool(fields["external_id"])
                    and not fields.get("dedupe_key")
                    and not fields.get("one_of_several"),
                ),
                recorded_via="listener",
                recorded_by=ctem_signals.SYSTEM_ACTOR,
            )
            lap = record_step("signal", lap)
            from app.services.ctem.cases import case_publish, signal_admission

            pending = await signal_admission.evaluate_after_record(db, signal, created=created)
            lap = record_step("scope gate", lap)
            await db.commit()
            lap = record_step("commit", lap)
            await case_publish.publish_pending(pending)
            await publish_signal_update(db, signal)
            await exposure_settle.publish(db, woken)
            record_step("publish", lap)
            return True
    except Exception:
        logger.warning("CTEM signal from a %s %s delivery not recorded", provider, event_key, exc_info=True)
        return False


async def note_tracked_organizations(
    payload: Mapping[str, Any],
    organization_ids: list[str],
    *,
    verified: bool,
    session_factory: Any = None,
) -> int:
    """CTEM-29: one path 11 signal per tracked organization an OpenCTI report or incident names.

    *organization_ids* are the XTM One organizations ``organization_events.annotate_payload``
    found in the delivery. The subject is the organization's name, so the scope gate
    resolves it to the asset row that names it and, through a primary asset's asset names,
    to the primary asset its services support; no dependency sends it to the watchlist.
    No model call; never raises. How many signals were recorded. *session_factory* opens the
    session (the signal inbox drain passes the intake engine's, #2583 point 5); the web pool's by default.
    """
    from app.core.config import settings

    if not verified or settings.is_copilot_like or not organization_ids or not isinstance(payload, Mapping):
        return 0
    from app.integrations.providers.opencti.deliveries import opencti_internal_id, stix_object

    kind, data = stix_object(payload)
    if kind not in ("report", "incident"):
        return 0
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish, signal_admission, signal_record
    from app.services.ctem.core.loop_stream import publish_signal_update
    from app.services.ctem.signals import signals as ctem_signals
    from app.services.organizations import get_organization, primary_for_signal

    recorded = 0
    internal_id = opencti_internal_id(data)
    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, "an OpenCTI tracked-organization delivery")
            if primary is None:
                return 0
            from app.services.ctem.signals.signal_sources import excluded_sources, is_excluded

            # Path 11 excluded for the OpenCTI listener by an administrator (#1445): nothing is recorded.
            if is_excluded(await excluded_sources(db, primary.id), "third_party_event", "opencti", "listener"):
                return 0
            for raw in organization_ids:
                try:
                    tracked = await get_organization(db, uuid.UUID(str(raw)))
                except ValueError:
                    continue
                if tracked is None or tracked.role == "primary" or tracked.archived_at is not None:
                    continue
                evidence: dict[str, Any] = {
                    "event": ctem_signal_listeners._text(payload.get("type")),
                    "stix_type": kind,
                    "report": ctem_signal_listeners._text(data.get("name"))[:300],
                    "relationship": tracked.relationship or "",
                    "organization_criticality": tracked.criticality,
                    ctem_signals.SOURCE_KEY_EVIDENCE: "opencti:listener",
                }
                # The dedupe key below is per organization; the OpenCTI object the link opens is this id.
                if internal_id:
                    evidence[ctem_signals.OPENCTI_ID_EVIDENCE] = internal_id
                signal, created = await signal_record.record_signal(
                    db,
                    organization_id=primary.id,
                    signal=ctem_signals.SignalInput(
                        trigger_path="third_party_event",
                        lens="world",
                        source_provider="opencti",
                        source_external_id=f"{internal_id}:{tracked.id}" if internal_id else None,
                        subject_kind="third_party",
                        subject_ref=tracked.name,
                        subject_label=tracked.name,
                        evidence=evidence,
                    ),
                    recorded_via="listener",
                    recorded_by=ctem_signals.SYSTEM_ACTOR,
                )
                pending = await signal_admission.evaluate_after_record(db, signal, created=created)
                await db.commit()
                await case_publish.publish_pending(pending)
                await publish_signal_update(db, signal)
                recorded += 1
    except Exception:
        logger.warning("CTEM third-party signal from an OpenCTI %s not recorded", kind, exc_info=True)
    return recorded


async def contradict_at_source(provider: str, external_id: str, reason: str, facts: Mapping[str, Any]) -> int:
    """Record a ``source_contradiction`` on the cases of *external_id*'s signals; never raises (#4207)."""
    from app.core.database import async_session
    from app.services.ctem.cases import source_contradiction
    from app.services.organizations import primary_for_signal

    try:
        async with async_session() as db:
            primary = await primary_for_signal(db, f"a {provider} source contradiction")
            if primary is None:
                return 0
            written = await source_contradiction.record_source_contradiction(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                reason=reason,
                evidence=facts,
            )
            await db.commit()
            return written
    except Exception:
        logger.warning("CTEM source contradiction of %s %s not recorded", provider, external_id, exc_info=True)
        return 0


async def _reopen_at_source(
    provider: str, external_id: str, *, note: str | None = None, session_factory: Any = None
) -> int:
    """Reopen the closed case members of the signals *provider* recorded for *external_id*; never raises (#4363)."""
    return await reopen_at_source(provider, external_id, note=note, session_factory=session_factory) or 0


async def reopen_at_source(
    provider: str,
    external_id: str,
    *,
    integration_id: str | None = None,
    note: str | None = None,
    session_factory: Any = None,
) -> int | None:
    """An object open again at its source: its closed case members reopen; how many, ``None`` when it failed.

    #6858: *integration_id* is given when no delivery records the finding again: its row is then set open here, and
    only the members a source close closed reopen.
    """
    if not external_id:
        return 0
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish, member_reopen
    from app.services.ctem.scoping import pending_events
    from app.services.organizations import primary_for_signal

    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, f"a {provider} reopening at source")
            if primary is None:
                return 0
            pending = pending_events.PendingEvents()
            if integration_id is not None:
                from datetime import UTC, datetime

                from app.services.exposure_finding_issues import reopen_issues

                await reopen_issues(
                    db,
                    organization_id=primary.id,
                    provider=provider,
                    issue_id=external_id,
                    integration_id=integration_id,
                    now=datetime.now(UTC),
                )
            reopened = await member_reopen.reopen_signal_members(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                events=pending,
                note=note,
                source_closed_only=integration_id is not None,
            )
            await db.commit()
            await case_publish.publish_pending(pending)
            return reopened
    except Exception:
        logger.warning("CTEM case members of %s %s not reopened", provider, external_id, exc_info=True)
        return None


async def close_at_source(provider: str, external_id: str, *, note: str | None = None) -> int:
    """Close the case members of the signals *provider* recorded for *external_id*; never raises."""
    return await end_at_source(provider, external_id, note=note) or 0


async def end_at_source(
    provider: str,
    external_id: str,
    *,
    state: str = "fixed",
    integration_id: str | None = None,
    note: str | None = None,
    session_factory: Any = None,
) -> int | None:
    """An object its source closed: its case members close and its finding ends; how many members, ``None`` on failure.

    A case whose last open member closes is resolved on a provider re-scan validation (CTEM-25); *note* names the
    evidence (#4207). #6858: *state* is what the object became (``fixed``, ``ignored``, ``deleted``), and
    *integration_id* the integration whose credential read it.
    """
    if not external_id:
        return 0
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish, member_close
    from app.services.ctem.scoping import pending_events
    from app.services.organizations import primary_for_signal

    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, f"a {provider} closing at source")
            if primary is None:
                return 0
            pending = pending_events.PendingEvents()
            closed = await member_close.close_signal_members(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                events=pending,
                note=note,
                state=state,
            )
            # #5229: the exposure finding the source closed ends too, so a destination withdraws it.
            from app.services.exposure_findings import mark_fixed_at_source

            await mark_fixed_at_source(
                db,
                organization_id=primary.id,
                provider=provider,
                external_ids=[external_id],
                state=state,
                integration_id=integration_id,
            )
            await db.commit()
            await case_publish.publish_pending(pending)
            return closed
    except Exception:
        logger.warning("CTEM case members of %s %s not closed", provider, external_id, exc_info=True)
        return None
