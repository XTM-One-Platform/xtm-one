# SPDX-License-Identifier: Apache-2.0

"""CTEM signal listeners (#826): integration events mapped to a trigger path by a table.

:data:`LISTENERS` is the declarative table: one row per (provider, event key,
object type) that is a change in exposure, naming its trigger path, lens and
subject kind. The webhook routes hand every delivery to :func:`note_event`
after its signature check, saying whether it was verified against a
configured webhook secret; an unverified delivery records nothing (a forged
payload never plants a signal, and an unsigned storm writes no row). A
delivery no row matches is ignored, one that
matches records a signal through ``services/ctem_signals.record_signal``
(recorded by ``system``, idempotent on the source object). No model call, no
run, no quota: a signal is data the reconcile and scope gate read next.

Paths with a listener today: 1 (new vulnerability: an OpenCTI Vulnerability,
or a ``has`` relationship to one), 2 (relevant threat: an OpenCTI Intrusion
Set, Threat Actor, Campaign or Malware), 3 (code flaw: a new open Aikido
issue, an SLA breach on one, a failed CI gate, a container image scan with
issues; CTEM-25; a GitHub Dependabot alert on a repository, #1331; a GitHub
repository security advisory the organization published, path 1, #1410), 8
(mitigation regression: an OpenAEV scenario whose score degraded, CTEM-15),
10 (credential leak: an Aikido ``leaked_secret`` issue, CTEM-25; the secret
itself is never stored). The other paths enter through the agent tool and
the API until their products emit an event (design ``dev-docs/ctem-signals.md`` section 4).

An Aikido ``issue.closed`` records no signal: it closes the member of the
signals that issue opened on their case, and the last member closed resolves
the case on a provider re-scan (``ctem_case_loop.close_signal_members``). A
Dependabot alert fixed or dismissed closes its members the same way.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.services.ctem.sources import deliveries

if TYPE_CHECKING:
    from app.services.exposure_findings import FindingRow

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Listener:
    """One event that is a change in exposure."""

    provider: str
    #: The delivery's event key (``create``, ``issue_open_created``...); ``*`` matches any.
    event_keys: tuple[str, ...]
    #: The object type the event is about (OpenCTI STIX type); empty matches any.
    object_types: tuple[str, ...]
    trigger_path: str
    lens: str
    subject_kind: str
    #: The ``name`` of the source this row feeds when its provider has several on the path (#2436).
    source: str = ""


#: The Aikido deliveries about one issue that record (or re-sight) its signal.
#: An SLA breach re-sights the signal of the same issue: same dedupe key, ``seen_count`` + 1.
AIKIDO_ISSUE_EVENTS: tuple[str, ...] = (
    "issue_open_created",
    "issue_open_created_open_source",
    "issue_open_created_sast",
    "issue_sla_breached",
)

#: The GitHub Dependabot alert deliveries that record (or re-sight) the alert's signal (#1331, slice 2).
DEPENDABOT_OPEN_EVENTS: tuple[str, ...] = (
    "dependabot_alert.created",
    "dependabot_alert.reopened",
    "dependabot_alert.auto_reopened",
    "dependabot_alert.reintroduced",
)

#: The GitHub repository advisory deliveries that record a published advisory's signal (#1410).
#: A ``reported`` advisory (a private report still in triage) is never one: the extractor
#: also reads the advisory's own state and keeps ``published`` only.
REPOSITORY_ADVISORY_EVENTS: tuple[str, ...] = ("repository_advisory.published",)

#: The GitHub secret scanning alert deliveries that record a leaked secret's signal (#2436, path 10).
SECRET_SCANNING_OPEN_EVENTS: tuple[str, ...] = ("secret_scanning_alert.created", "secret_scanning_alert.reopened")
SECRET_SCANNING_CLOSING_EVENTS: tuple[str, ...] = ("secret_scanning_alert.resolved",)
#: The GitHub code scanning alert deliveries that record a code flaw's signal (#2436, path 3).
CODE_SCANNING_OPEN_EVENTS: tuple[str, ...] = (
    "code_scanning_alert.created",
    "code_scanning_alert.reopened",
    "code_scanning_alert.reopened_by_user",
)
CODE_SCANNING_CLOSING_EVENTS: tuple[str, ...] = ("code_scanning_alert.fixed", "code_scanning_alert.closed_by_user")
#: #4363: the GitHub deliveries that reopen an alert a closing delivery closed: its closed members reopen.
DEPENDABOT_REOPENING_EVENTS: tuple[str, ...] = (
    "dependabot_alert.reopened",
    "dependabot_alert.auto_reopened",
    "dependabot_alert.reintroduced",
)
SCANNING_REOPENING_EVENTS: tuple[str, ...] = (
    "secret_scanning_alert.reopened",
    "code_scanning_alert.reopened",
    "code_scanning_alert.reopened_by_user",
)

#: #3925: the Wiz Automation Rule deliveries that record (or re-sight) a signal, by object
#: (``integrations/providers/wiz/webhooks.event_key``). A resolved, rejected or deleted one closes.
_WIZ_OPENING = ("created", "reopened", "updated")
WIZ_VULNERABILITY_EVENTS: tuple[str, ...] = tuple(f"wiz_vulnerability_finding_{t}" for t in _WIZ_OPENING)
WIZ_SECRET_EVENTS: tuple[str, ...] = tuple(f"wiz_secret_finding_{t}" for t in _WIZ_OPENING)
WIZ_ISSUE_EVENTS: tuple[str, ...] = tuple(f"wiz_issue_{t}" for t in _WIZ_OPENING)
WIZ_CONFIGURATION_EVENTS: tuple[str, ...] = tuple(f"wiz_configuration_finding_{t}" for t in _WIZ_OPENING)

#: The declarative table. Event keys are the ones the webhook routes compute.
LISTENERS: tuple[Listener, ...] = (
    Listener("opencti", ("create", "update"), ("vulnerability",), "new_vulnerability", "world", "vulnerability"),
    Listener("opencti", ("create",), ("relationship:has",), "new_vulnerability", "inside", "vulnerability"),
    # #2434: a sighting of a vulnerability in the organization's data (the former "Vulnerability
    # sighted" trigger); the evidence says ``stix_type: sighting``, which the fleet routes on.
    Listener("opencti", ("create",), ("sighting",), "new_vulnerability", "inside", "vulnerability"),
    Listener(
        "opencti",
        ("create", "update"),
        ("intrusion-set", "threat-actor", "threat-actor-group", "campaign", "malware"),
        "relevant_threat",
        "world",
        "threat",
    ),
    # CTEM-25: a leaked secret is a way in with no vulnerability (path 10); the row
    # comes first so an Aikido ``leaked_secret`` issue never lands on path 3.
    Listener("aikido", AIKIDO_ISSUE_EVENTS, ("leaked_secret",), "credential_leak", "world", "code"),
    Listener("aikido", AIKIDO_ISSUE_EVENTS, (), "code_flaw", "inside", "code"),
    Listener("aikido", ("ci_gate_failed", "scan_image_finished"), ("scan",), "code_flaw", "inside", "code"),
    # #1331 slice 2: a Dependabot alert on a repository synced as an asset (path 3, a
    # dependency flaw before production); the repository is the asset the case opens on.
    Listener("github", DEPENDABOT_OPEN_EVENTS, (), "code_flaw", "inside", "code"),
    # #1410: an advisory the organization published on one of its repositories is a new
    # vulnerability in a product it ships (path 1); the repository is the asset it names.
    Listener("github", REPOSITORY_ADVISORY_EVENTS, (), "new_vulnerability", "inside", "vulnerability"),
    # #2436: a secret GitHub found in a repository (path 10; the secret itself is never read) and
    # a code scanning alert (path 3), each off until an administrator switches its source on.
    Listener(
        "github",
        SECRET_SCANNING_OPEN_EVENTS,
        ("secret_scanning",),
        "credential_leak",
        "world",
        "code",
        "secret_scanning",
    ),
    Listener("github", CODE_SCANNING_OPEN_EVENTS, ("code_scanning",), "code_flaw", "inside", "code", "code_scanning"),
    # #2436: a sighting of an indicator in the organization's data is a threat seen inside.
    Listener(
        "opencti", ("create",), ("sighting:indicator",), "relevant_threat", "inside", "threat", "indicator_sighting"
    ),
    # CTEM-26: OpenAEV reports a failed reachability assertion (a target that should not answer
    # answers) as the scenario's SCORE_DEGRADATION; the receiver stamps the assertion flag
    # (ctem_openaev_events.stamp_reachability_assertion), so it is an outside-lens exposure (path 5).
    Listener("openaev", ("scenario_score_degraded",), ("scenario:assertion",), "new_exposure", "outside", "asset"),
    Listener("openaev", ("scenario_score_degraded",), ("scenario",), "mitigation_regression", "inside", "asset"),
    # CTEM-13: a finished simulation whose attack path reached a high or very high criticality
    # asset (path 4). OpenAEV names the simulation only, never the asset: the subject is the run.
    Listener("openaev", ("critical_asset_reached",), ("simulation",), "proven_exploitable", "inside", "asset"),
    # CTEM-27: OpenAEV's freshness job turned an asset STALE (unseen past the tenant's
    # threshold); the provisioned trigger filters on asset_status, so only that transition arrives.
    Listener("openaev", ("asset_stale",), ("asset",), "stale_asset", "outside", "asset"),
    # #2436: a finding OpenAEV created on an asset (path 5) and an asset an OpenAEV scan found
    # (path 7), each off until an administrator switches its source on.
    Listener("openaev", ("finding_created",), ("finding",), "new_exposure", "outside", "asset", "finding_created"),
    Listener("openaev", ("asset_created",), ("asset",), "surface_drift", "outside", "asset", "asset_created"),
    # CTEM-29: an account or an address a leak source wrote into OpenCTI (path 10, the identity
    # as subject). Only the login or address and the disabled flag are kept, never a secret.
    Listener("opencti", ("create", "update"), ("user-account", "email-addr"), "credential_leak", "world", "identity"),
    # #3925: Wiz Automation Rule deliveries, off until an administrator switches each source on.
    # An open vulnerability finding on a workload (path 1, the CVE joins OpenCTI's subject; the
    # fixed version keys an upgrade case), a secret finding (path 10, never the secret), a toxic
    # combination with internet exposure (path 5), a cloud configuration finding (path 3). A threat
    # detection issue is an incident, never an exposure: no row records it.
    Listener("wiz", WIZ_VULNERABILITY_EVENTS, (), "new_vulnerability", "inside", "vulnerability", "vulnerability"),
    Listener("wiz", WIZ_SECRET_EVENTS, (), "credential_leak", "world", "asset", "secret"),
    Listener("wiz", WIZ_ISSUE_EVENTS, ("exposure",), "new_exposure", "outside", "asset", "exposure"),
    Listener("wiz", WIZ_CONFIGURATION_EVENTS, (), "code_flaw", "inside", "asset", "configuration"),
)


def paths_with_listener() -> frozenset[str]:
    """The trigger paths at least one listener records."""
    return frozenset(row.trigger_path for row in LISTENERS)


def webhook_events(provider: str, trigger_path: str | None = None, source: str = "") -> list[str]:
    """#6860: the webhook events the listeners of *provider* read, or those of its one *source* on *trigger_path* (pure).

    The one list behind the webhook XTM One creates, the manual steps and the check of an existing one. A delivery key
    is ``<event>.<action>`` when the provider subscribes a webhook event by event; any other key names no such event.
    """
    return sorted(
        {
            key.split(".", 1)[0]
            for row in LISTENERS
            if row.provider == provider
            and (trigger_path is None or (row.trigger_path == trigger_path and row.source == source))
            for key in row.event_keys
            if "." in key
        }
    )


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


#: A CVE id anywhere in a text (#2524).
_CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)


def first_cve(text: object) -> str:
    """#2524: the first CVE id *text* names, upper case, ``""`` when none."""
    found = _CVE.search(text) if isinstance(text, str) else None
    return found.group(0).upper() if found else ""


#: #4888: the payload key under which the signal inbox writes what it folded into a software ``has`` delivery:
#: ``{"versions": [...], "products": [...], "total": N}``, the versions of the folded deliveries (the first
#: ones), the distinct product families of every folded delivery (#6301) and how many deliveries.
FOLDED_VERSIONS_KEY = "_xtm_folded_versions"


def folded_product(version: str) -> str:
    """#6301: the product family a folded software version names (the lower-cased value when no family)."""
    from app.services.ctem_primary_assets import software_family

    return (software_family(version) or version.strip().lower())[:200]


#: #6698: the evidence of a port finding: the OpenAEV ids of its assets, and the protocol its scan read when known.
FINDING_ASSET_IDS = "finding_asset_ids"
FINDING_PROTOCOL = "finding_protocol"
#: #4307: the network-reachable categories, and the noun a label names each with.
ASSET_REACHABLE: dict[str, str] = {
    "HOST": "host",
    "WEB_APPLICATION": "web application",
    "NETWORK_DEVICE": "network device",
    "CLOUD_RESOURCE": "cloud resource",
    "IOT_OT_DEVICE": "device",
}
#: Evidence flag of a signal whose label is composed from its evidence; the scope gate reads no
#: identifier out of such a label (``ctem_scope_gate.DISPLAY_LABEL``, the same key; #3530).
DISPLAY_LABEL = "display_label"


def delivery_is_xtm_one_authored(provider: str, payload: Mapping[str, Any]) -> bool:
    """#4641: whether a module delivery is about an object XTM One wrote there (the loop guard).

    OpenCTI: the delivered STIX object (``data``), a PIR playbook event included. OpenAEV: the
    normalized event (``_openaev_event``, the finding or asset facts stamped on it). Other
    providers are not destinations of XTM One: never skipped.
    """
    from app.services.xtm_one_authorship import OPENAEV, OPENCTI, is_xtm_one_authored

    if provider == OPENCTI:
        return is_xtm_one_authored(payload.get("data"), OPENCTI)
    if provider == OPENAEV:
        return is_xtm_one_authored(payload.get("_openaev_event"), OPENAEV)
    return False


def records_event(provider: str, event_key: str) -> bool:
    """#6119: whether :func:`note_event` may write anything for this delivery key beyond its delivery stamp (pure).

    A listener row names it, or it closes or reopens at source. The webhook routes queue such a delivery to the
    signal inbox instead of recording it on the request; any other one costs only the stamp.
    """
    if event_key in deliveries.of(provider).acts_on:
        return True
    if provider == "github" and event_key in (
        *SECRET_SCANNING_CLOSING_EVENTS,
        *CODE_SCANNING_CLOSING_EVENTS,
    ):
        return True
    if provider == "wiz" and str(event_key or "").startswith("wiz_"):
        return True
    return any(row.provider == provider and ("*" in row.event_keys or event_key in row.event_keys) for row in LISTENERS)


def match(provider: str, event_key: str, payload: Mapping[str, Any]) -> tuple[Listener, dict[str, Any]] | None:
    """The listener row and the extracted signal fields of a delivery, ``None`` when it is not one.

    #4641: an object XTM One itself wrote to the module (``xtm_one_authorship``) is not one:
    a pushed finding, asset or System that comes back through a listener records nothing.
    """
    extract = deliveries.of(provider).signal
    if extract is None:
        return None
    if delivery_is_xtm_one_authored(provider, payload):
        return None
    for row in LISTENERS:
        if row.provider != provider or ("*" not in row.event_keys and event_key not in row.event_keys):
            continue
        found = extract(row, payload)
        if found is not None:
            return row, found
    return None


#: #5820, #6863: the subject kinds whose ``ref`` is what the signal is about (a CVE, a threat, an address or an
#: account), never an asset: such a signal is a finding only when its evidence names the asset.
REF_IS_NO_ASSET: frozenset[str] = frozenset({"vulnerability", "threat", "identity"})


def finding_asset(fields: Mapping[str, Any], subject_kind: str) -> str:
    """The asset key of the finding a signal carries, ``""`` when it names none (pure).

    The first named asset of the evidence, else its repository, else its host; else the signal's ``ref`` only when
    the ref is an asset (a code or asset subject). #5820: an OpenCTI vulnerability, its ``has`` relationship or its
    sighting names a CVE and no asset: it stays a signal, never a finding keyed on its CVE. #6863: so does an address
    or an account seen in OpenCTI, mostly an attacker's: nothing of the organization leaked.
    """
    evidence: Mapping[str, Any] = fields.get("evidence") or {}
    assets = [str(a).strip() for a in (evidence.get("assets") or []) if a and str(a).strip()]
    if assets:
        return assets[0]
    named = str(evidence.get("repository") or evidence.get("host") or "").strip()
    if named or subject_kind in REF_IS_NO_ASSET:
        return named
    return str(fields.get("ref") or "").strip()


def delivered_finding(fields: Mapping[str, Any], *, trigger_path: str, subject_kind: str) -> FindingRow | None:
    """The finding the signal fields of one delivery carry (pure), ``None`` when they name no asset or no finding."""
    from app.services.exposure_findings import from_signal_fields

    asset = finding_asset(fields, subject_kind)
    return from_signal_fields(fields, asset_key=asset, trigger_path=trigger_path) if asset else None


async def _keep_finding(
    db: Any,
    organization_id: Any,
    provider: str,
    kind: str,
    trigger_path: str,
    fields: Mapping[str, Any],
    integration_id: str | None,
    *,
    used: bool,
    replay: bool,
    subject_kind: str = "",
) -> bool:
    """Write the finding one delivery carries to the exposure findings layer (#4642); never raises.

    A delivery carries one finding, never a whole asset: nothing is closed here. A resync replay (#3193) writes
    nothing: what a source still lists is read by its own pass (``exposure_finding_states``, #6867). ``False`` when
    nothing was written (no asset, a replay). The caller checked the integration's intake.

    #5820, #6863: the asset is :func:`finding_asset`; a vulnerability, threat or identity signal whose evidence names
    no asset writes nothing (it stays a signal).
    """
    from app.services import exposure_findings

    if replay:
        return False
    finding = delivered_finding(fields, trigger_path=trigger_path, subject_kind=subject_kind)
    if finding is None:
        return False
    done = await exposure_findings.record(
        db,
        organization_id=organization_id,
        provider=provider,
        source_kind=kind,
        integration_id=integration_id,
        rows={finding.asset_key: [finding]},
        close_gone=False,
        # An issue group's id stands on every asset of the group.
        one_asset=not fields.get("one_of_several"),
    )
    if done.written and used:
        await exposure_findings.mark_used(
            db, organization_id=organization_id, provider=provider, finding_keys=[finding.finding_key]
        )
    return done.written > 0


#: #6863: the findings one statement of :func:`delete_subject_findings` deletes, each batch in its own transaction.
SUBJECT_FINDINGS_BATCH = 500


def subject_finding_clauses(organization_id: uuid.UUID) -> list[Any]:
    """#6863: the stored OpenCTI findings :func:`finding_asset` no longer writes: their asset is only their subject.

    Before #5820 (a CVE, a GHSA id) and #6863 (an address, an account) a delivery that names no asset was stored on its
    ``ref``. Such a row is told by what it holds, never by the shape of its key: OpenCTI wrote it, its evidence named no
    asset (``identity_keys`` is empty), its asset key is the signal's own label (``title``; none for an object OpenCTI
    gives no name, stored on its STIX id), and the linker looked for its inventory asset and found none.
    """
    from sqlalchemy import Text, cast, func

    from app.models.exposure_finding import ExposureFinding as F

    return [
        F.organization_id == organization_id,
        F.source_provider == "opencti",
        F.asset_id.is_(None),
        F.asset_linked_at.is_not(None),
        cast(F.identity_keys, Text) == "[]",
        F.asset_key == func.coalesce(F.title, F.asset_key),
    ]


async def delete_subject_findings(deadline: float, *, batch: int = SUBJECT_FINDINGS_BATCH) -> dict[str, int]:
    """#6863: delete the findings of :func:`subject_finding_clauses`; how many, by kind.

    Run by the hourly findings pass, not once at upgrade: a process of the previous build still writes such rows while
    a rollout ends. *batch* rows per transaction, until none is left or *deadline* (``time.monotonic``) has passed; the
    next hour goes on. Idempotent. The row triggers of ``exposure_finding_counts`` correct every count. The signals and
    the cases are not touched.
    """
    from sqlalchemy import delete, select

    from app.core.database import async_session
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.organization import Organization

    gone: dict[str, int] = {}
    async with async_session() as db:
        organizations = list((await db.execute(select(Organization.id))).scalars())
    for organization_id in organizations:
        # A row a delivery is writing now is left to the next pass.
        rows = select(F.id).where(*subject_finding_clauses(organization_id)).limit(batch)
        statement = delete(F).where(F.id.in_(rows.with_for_update(skip_locked=True))).returning(F.kind)
        while time.monotonic() < deadline:
            async with async_session() as db:
                kinds = list((await db.execute(statement.execution_options(synchronize_session=False))).scalars())
                await db.commit()
            for kind in kinds:
                gone[kind] = gone.get(kind, 0) + 1
            if len(kinds) < batch:
                break
    return gone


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
    from app.services.ctem_signal_inbox import record_step

    if not verified or settings.is_copilot_like or not isinstance(payload, Mapping):
        return False
    # #4671: each step of a recording is added to the record phase of the inbox pass under way.
    lap = time.monotonic()
    if integration_id and not replay:
        from app.services.ctem_signal_sources import note_delivery

        await note_delivery(provider, integration_id, session_factory=session_factory)
        lap = record_step("delivery stamp", lap)
    hooks = deliveries.of(provider)
    if hooks.act is not None and event_key in hooks.acts_on:
        await hooks.act(event_key, payload, integration_id, replay)
        return False
    if provider == "github" and event_key in (*SECRET_SCANNING_CLOSING_EVENTS, *CODE_SCANNING_CLOSING_EVENTS):
        from app.integrations.providers.github.deliveries import scanning_alert_id

        # #2436: a resolved secret or a fixed code alert closes the members its signal holds.
        await close_at_source(provider, scanning_alert_id(payload))
        return False
    if provider == "github" and event_key in (*DEPENDABOT_REOPENING_EVENTS, *SCANNING_REOPENING_EVENTS) and not replay:
        from app.integrations.providers.github.deliveries import dependabot_alert_id, scanning_alert_id

        # #4363: the re-sighting below raises nothing on a signal that holds a case (#1409): the
        # members a closing delivery closed reopen here, then the signal is re-sighted as before.
        # A resync replay (#3193) never reopens: the delivery may predate a later close.
        reopened_id = (
            dependabot_alert_id(payload) if event_key in DEPENDABOT_REOPENING_EVENTS else scanning_alert_id(payload)
        )
        await _reopen_at_source(
            provider,
            reopened_id,
            note=f"reopened at source: {event_key} {reopened_id}",
            session_factory=session_factory,
        )
    if provider == "wiz":
        from app.integrations.providers.wiz.deliveries import object_id
        from app.integrations.providers.wiz.webhooks import is_closing

        if is_closing(event_key):
            # #3925: a resolved, rejected or deleted Wiz finding or issue closes the members it opened.
            await close_at_source(provider, object_id(payload))
            return False
    if hooks.complete is not None and event_key in hooks.completes:
        payload = await hooks.complete(payload, integration_id)
        lap = record_step(f"{provider} issue detail", lap)
    found = match(provider, event_key, payload)
    lap = record_step("match", lap)
    if found is None:
        return False
    row, fields = found
    if hooks.name_subject is not None:
        await hooks.name_subject(fields, payload, integration_id)
        lap = record_step(f"{provider} repository", lap)
    from app.core.database import async_session
    from app.services import ctem_signals
    from app.services.ctem_loop_stream import publish_signal_update
    from app.services.organizations import primary_for_signal

    open_session = session_factory or async_session
    from app.services.ctem_signal_sources import (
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
            kept = await _keep_finding(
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
            from app.services import ctem_exposure_hold

            # #6698: a port read open decides the listed asset it is on again, whatever the finding's own routing.
            woken = await ctem_exposure_hold.note_port_finding(
                db, primary.id, provider, fields["evidence"], integration_id=integration_id
            )
            if not routed:
                if kept or woken:
                    await db.commit()
                await ctem_exposure_hold.publish(db, woken)
                return False
            if row.trigger_path in ("relevant_threat", "new_vulnerability") and fields["evidence"].get("pir"):
                from app.services.ctem_trigger_rules import PIR_FLOOR_KEY

                # #2434: a vulnerability's floor too, so its fleet routes on the event, not a trigger.
                floor = "threat" if row.trigger_path == "relevant_threat" else "vulnerability"
                fields["evidence"][PIR_FLOOR_KEY] = await _pir_floor(
                    db, primary.id, fields["evidence"].get("pir"), kind=floor
                )
            # #2543: a sighting with no PIR data writes no floor; record_signal merges it with the stored one.
            from app.services.ctem_signal_sources import source_key

            # #2436: the source that recorded it, so the signal sources view counts each source apart.
            fields["evidence"][ctem_signals.SOURCE_KEY_EVIDENCE] = source_key(provider, kind, row.source)
            # #3040: the integration the delivery came on, so a source fed by several integrations of one
            # provider says which one produced the signal (every one that saw it is merged, never doubled).
            if integration_id:
                fields["evidence"][ctem_signals.INTEGRATION_EVIDENCE] = integration_id
            if replay:
                # #3193: a resync replay reads as one, never as a live delivery.
                fields["evidence"][ctem_signals.REPLAY_EVIDENCE] = True
            signal, created = await ctem_signals.record_signal(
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
            from app.services import ctem_case_loop, ctem_scope_gate_store

            pending = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
            lap = record_step("scope gate", lap)
            await db.commit()
            lap = record_step("commit", lap)
            await ctem_case_loop.publish_pending(pending)
            await publish_signal_update(db, signal)
            await ctem_exposure_hold.publish(db, woken)
            record_step("publish", lap)
            return True
    except Exception:
        logger.warning("CTEM signal from a %s %s delivery not recorded", provider, event_key, exc_info=True)
        return False


async def _pir_floor(db: Any, organization_id: Any, pirs: object, *, kind: str = "threat") -> bool:
    """#1678: whether a PIR score at delivery reaches the policy's threshold for *kind* (threat, vulnerability).

    The relevance floor of the seeded threat signal run: below it the signal
    is kept for the weekly sweep and starts no run. A profile that cannot be
    read holds the policy defaults.
    """
    from app.services.ctem_trigger_rules import pir_floor_met, threshold_for
    from app.services.organization import profile as org_context

    if not pirs:
        return False
    try:
        _row, profile = await org_context.current_profile(db, organization_id)
    except Exception:
        logger.warning("CTEM relevance floor: the organization profile was not read", exc_info=True)
        profile = None
    policy = getattr(profile, "prioritization_policy", None)
    # Each PIR's own minimum from the Intelligence policy (#2435), the policy's minimum for *kind* otherwise.
    return pir_floor_met(pirs, threshold_for(policy, kind), getattr(profile, "pir_min_scores", None) or {})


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
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals
    from app.services.ctem_loop_stream import publish_signal_update
    from app.services.organizations import get_organization, primary_for_signal

    recorded = 0
    internal_id = opencti_internal_id(data)
    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, "an OpenCTI tracked-organization delivery")
            if primary is None:
                return 0
            from app.services.ctem_signal_sources import excluded_sources, is_excluded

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
                    "event": _text(payload.get("type")),
                    "stix_type": kind,
                    "report": _text(data.get("name"))[:300],
                    "relationship": tracked.relationship or "",
                    "organization_criticality": tracked.criticality,
                    ctem_signals.SOURCE_KEY_EVIDENCE: "opencti:listener",
                }
                # The dedupe key below is per organization; the OpenCTI object the link opens is this id.
                if internal_id:
                    evidence[ctem_signals.OPENCTI_ID_EVIDENCE] = internal_id
                signal, created = await ctem_signals.record_signal(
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
                pending = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
                await db.commit()
                await ctem_case_loop.publish_pending(pending)
                await publish_signal_update(db, signal)
                recorded += 1
    except Exception:
        logger.warning("CTEM third-party signal from an OpenCTI %s not recorded", kind, exc_info=True)
    return recorded


#: The Dependabot signals one read of :func:`rename_dependabot_signals` takes at a time.
RENAME_PAGE = 500
#: How many renames a dry run lists (the count covers them all).
RENAME_SAMPLE = 20


async def rename_dependabot_signals(db: Any, organization_id: Any, *, dry_run: bool = True) -> dict[str, Any]:
    """Name the Dependabot signals recorded before ``dependabot_signal_name`` as it names them (#3530).

    One-off repair an administrator starts: only ``subject_label`` changes, read off the stored
    evidence (package, repository, CVE or GHSA id); the reference, dedupe key, state, case,
    sightings and ``updated_at`` stay as they are, so no list order moves. Idempotent: a signal
    already named so is left alone, and a second run renames nothing. *dry_run* writes nothing
    and answers what it would rename. The caller commits. Answers the counts and a sample.
    """
    from sqlalchemy import cast, func, select, update
    from sqlalchemy.dialects.postgresql import JSON, JSONB

    from app.core.json_sql import when_json_parseable
    from app.integrations.providers.github.deliveries import dependabot_signal_name
    from app.models.ctem_signal import CtemSignal

    event = CtemSignal.evidence["event"].astext
    # The flag is merged into the stored evidence in SQL, never written from this page's
    # snapshot: a webhook sighting committed meanwhile keeps its newer facts.
    # The column is json: merged as jsonb, written back as json; a row PostgreSQL cannot
    # parse as jsonb keeps its evidence as it is (the label is still renamed).
    flagged = func.coalesce(
        when_json_parseable(
            CtemSignal.evidence,
            cast(cast(CtemSignal.evidence, JSONB).op("||")(func.jsonb_build_object(DISPLAY_LABEL, True)), JSON),
            otherwise=None,
        ),
        CtemSignal.evidence,
    )
    renamed = 0
    seen = 0
    sample: list[dict[str, str]] = []
    after: Any = None
    while True:
        statement = select(CtemSignal.id, CtemSignal.subject_label, CtemSignal.evidence).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == "github",
            event.like("dependabot\\_alert.%"),
        )
        if after is not None:
            statement = statement.where(CtemSignal.id > after)
        rows = (await db.execute(statement.order_by(CtemSignal.id).limit(RENAME_PAGE))).all()
        if not rows:
            break
        after = rows[-1].id
        for signal_id, label, evidence in rows:
            seen += 1
            facts = evidence if isinstance(evidence, dict) else {}
            name = dependabot_signal_name(
                facts.get("affected_package"),
                facts.get("repository"),
                cve_id=facts.get("cve_id"),
                ghsa_id=facts.get("ghsa_id"),
            )[:300]
            if not name or (name == (label or "") and facts.get(DISPLAY_LABEL) is True):
                continue
            renamed += 1
            if len(sample) < RENAME_SAMPLE:
                sample.append({"id": str(signal_id), "from": label or "", "to": name})
            if not dry_run:
                # Only while the label is still the one read: a webhook sighting that renamed the
                # signal meanwhile wins over this older snapshot.
                same = CtemSignal.subject_label.is_(None) if label is None else CtemSignal.subject_label == label
                await db.execute(
                    update(CtemSignal)
                    .where(CtemSignal.id == signal_id, same)
                    # updated_at named as itself: the column's onupdate would otherwise move it.
                    .values(
                        subject_label=name,
                        evidence=flagged,
                        updated_at=CtemSignal.updated_at,
                    )
                )
        if len(rows) < RENAME_PAGE:
            break
    logger.info(
        "CTEM Dependabot signal names: %d of %d %s", renamed, seen, "to rename (dry run)" if dry_run else "renamed"
    )
    return {"dry_run": dry_run, "dependabot_signals": seen, "renamed": renamed, "sample": sample}


async def contradict_at_source(provider: str, external_id: str, reason: str, facts: Mapping[str, Any]) -> int:
    """Record a ``source_contradiction`` on the cases of *external_id*'s signals; never raises (#4207)."""
    from app.core.database import async_session
    from app.services import ctem_case_loop
    from app.services.organizations import primary_for_signal

    try:
        async with async_session() as db:
            primary = await primary_for_signal(db, f"a {provider} source contradiction")
            if primary is None:
                return 0
            written = await ctem_case_loop.record_source_contradiction(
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
    from app.services import ctem_case_loop
    from app.services.organizations import primary_for_signal

    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, f"a {provider} reopening at source")
            if primary is None:
                return 0
            pending = ctem_case_loop.PendingEvents()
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
            reopened = await ctem_case_loop.reopen_signal_members(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                events=pending,
                note=note,
                source_closed_only=integration_id is not None,
            )
            await db.commit()
            await ctem_case_loop.publish_pending(pending)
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
    from app.services import ctem_case_loop
    from app.services.organizations import primary_for_signal

    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, f"a {provider} closing at source")
            if primary is None:
                return 0
            pending = ctem_case_loop.PendingEvents()
            closed = await ctem_case_loop.close_signal_members(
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
            await ctem_case_loop.publish_pending(pending)
            return closed
    except Exception:
        logger.warning("CTEM case members of %s %s not closed", provider, external_id, exc_info=True)
        return None
