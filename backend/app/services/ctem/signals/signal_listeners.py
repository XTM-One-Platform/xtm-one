# SPDX-License-Identifier: Apache-2.0

"""CTEM signal listeners (#826): integration events mapped to a trigger path by a table.

:data:`LISTENERS` is the declarative table: one row per (provider, event key,
object type) that is a change in exposure, naming its trigger path, lens and
subject kind. The webhook routes hand every delivery to :func:`~app.services.ctem.cases.source_events.note_event`
after its signature check, saying whether it was verified against a
configured webhook secret; an unverified delivery records nothing (a forged
payload never plants a signal, and an unsigned storm writes no row). A
delivery no row matches is ignored, one that
matches records a signal through ``services/signal_record.record_signal``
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
the case on a provider re-scan (``member_close.close_signal_members``). A
Dependabot alert fixed or dismissed closes its members the same way.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem.assets import primary_assets
from app.services.ctem.signals import deliveries, listener

if TYPE_CHECKING:
    from app.services.exposure_findings import FindingRow

logger = logging.getLogger(__name__)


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
#: The GitHub code scanning alert deliveries that record a code flaw's signal (#2436, path 3).
CODE_SCANNING_OPEN_EVENTS: tuple[str, ...] = (
    "code_scanning_alert.created",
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
LISTENERS: tuple[listener.Listener, ...] = (
    listener.Listener(
        "opencti", ("create", "update"), ("vulnerability",), "new_vulnerability", "world", "vulnerability"
    ),
    listener.Listener("opencti", ("create",), ("relationship:has",), "new_vulnerability", "inside", "vulnerability"),
    # #2434: a sighting of a vulnerability in the organization's data (the former "Vulnerability
    # sighted" trigger); the evidence says ``stix_type: sighting``, which the fleet routes on.
    listener.Listener("opencti", ("create",), ("sighting",), "new_vulnerability", "inside", "vulnerability"),
    listener.Listener(
        "opencti",
        ("create", "update"),
        ("intrusion-set", "threat-actor", "threat-actor-group", "campaign", "malware"),
        "relevant_threat",
        "world",
        "threat",
    ),
    # CTEM-25: a leaked secret is a way in with no vulnerability (path 10); the row
    # comes first so an Aikido ``leaked_secret`` issue never lands on path 3.
    listener.Listener("aikido", AIKIDO_ISSUE_EVENTS, ("leaked_secret",), "credential_leak", "world", "code"),
    listener.Listener("aikido", AIKIDO_ISSUE_EVENTS, (), "code_flaw", "inside", "code"),
    listener.Listener("aikido", ("ci_gate_failed", "scan_image_finished"), ("scan",), "code_flaw", "inside", "code"),
    # #1331 slice 2: a Dependabot alert on a repository synced as an asset (path 3, a
    # dependency flaw before production); the repository is the asset the case opens on.
    listener.Listener("github", DEPENDABOT_OPEN_EVENTS, (), "code_flaw", "inside", "code"),
    # #1410: an advisory the organization published on one of its repositories is a new
    # vulnerability in a product it ships (path 1); the repository is the asset it names.
    listener.Listener("github", REPOSITORY_ADVISORY_EVENTS, (), "new_vulnerability", "inside", "vulnerability"),
    # #2436: a secret GitHub found in a repository (path 10; the secret itself is never read) and
    # a code scanning alert (path 3), each off until an administrator switches its source on.
    listener.Listener(
        "github",
        SECRET_SCANNING_OPEN_EVENTS,
        ("secret_scanning",),
        "credential_leak",
        "world",
        "code",
        "secret_scanning",
    ),
    listener.Listener(
        "github", CODE_SCANNING_OPEN_EVENTS, ("code_scanning",), "code_flaw", "inside", "code", "code_scanning"
    ),
    # #2436: a sighting of an indicator in the organization's data is a threat seen inside.
    listener.Listener(
        "opencti", ("create",), ("sighting:indicator",), "relevant_threat", "inside", "threat", "indicator_sighting"
    ),
    # CTEM-26: OpenAEV reports a failed reachability assertion (a target that should not answer
    # answers) as the scenario's SCORE_DEGRADATION; the receiver stamps the assertion flag
    # (ctem_openaev_events.stamp_reachability_assertion), so it is an outside-lens exposure (path 5).
    listener.Listener(
        "openaev", ("scenario_score_degraded",), ("scenario:assertion",), "new_exposure", "outside", "asset"
    ),
    listener.Listener(
        "openaev", ("scenario_score_degraded",), ("scenario",), "mitigation_regression", "inside", "asset"
    ),
    # CTEM-13: a finished simulation whose attack path reached a high or very high criticality
    # asset (path 4). OpenAEV names the simulation only, never the asset: the subject is the run.
    listener.Listener("openaev", ("critical_asset_reached",), ("simulation",), "proven_exploitable", "inside", "asset"),
    # CTEM-27: OpenAEV's freshness job turned an asset STALE (unseen past the tenant's
    # threshold); the provisioned trigger filters on asset_status, so only that transition arrives.
    listener.Listener("openaev", ("asset_stale",), ("asset",), "stale_asset", "outside", "asset"),
    # #2436: a finding OpenAEV created on an asset (path 5) and an asset an OpenAEV scan found
    # (path 7), each off until an administrator switches its source on.
    listener.Listener(
        "openaev", ("finding_created",), ("finding",), "new_exposure", "outside", "asset", "finding_created"
    ),
    listener.Listener("openaev", ("asset_created",), ("asset",), "surface_drift", "outside", "asset", "asset_created"),
    # CTEM-29: an account or an address a leak source wrote into OpenCTI (path 10, the identity
    # as subject). Only the login or address and the disabled flag are kept, never a secret.
    listener.Listener(
        "opencti", ("create", "update"), ("user-account", "email-addr"), "credential_leak", "world", "identity"
    ),
    # #3925: Wiz Automation Rule deliveries, off until an administrator switches each source on.
    # An open vulnerability finding on a workload (path 1, the CVE joins OpenCTI's subject; the
    # fixed version keys an upgrade case), a secret finding (path 10, never the secret), a toxic
    # combination with internet exposure (path 5), a cloud configuration finding (path 3). A threat
    # detection issue is an incident, never an exposure: no row records it.
    listener.Listener(
        "wiz", WIZ_VULNERABILITY_EVENTS, (), "new_vulnerability", "inside", "vulnerability", "vulnerability"
    ),
    listener.Listener("wiz", WIZ_SECRET_EVENTS, (), "credential_leak", "world", "asset", "secret"),
    listener.Listener("wiz", WIZ_ISSUE_EVENTS, ("exposure",), "new_exposure", "outside", "asset", "exposure"),
    listener.Listener("wiz", WIZ_CONFIGURATION_EVENTS, (), "code_flaw", "inside", "asset", "configuration"),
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
    return (primary_assets.software_family(version) or version.strip().lower())[:200]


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
#: identifier out of such a label (``scope_gate.DISPLAY_LABEL``, the same key; #3530).
DISPLAY_LABEL = "display_label"


def delivery_is_xtm_one_authored(provider: str, payload: Mapping[str, Any]) -> bool:
    """#4641: whether a module delivery is about an object XTM One wrote there (the loop guard).

    OpenCTI: the delivered STIX object (``data``), a PIR playbook event included. OpenAEV: the
    normalized event (``_openaev_event``, the finding or asset facts stamped on it). Other
    providers are not destinations of XTM One: never skipped.
    """
    from app.services.xtm_one_authorship import is_xtm_one_authored

    delivered = deliveries.of(provider).delivered_object
    return delivered is not None and is_xtm_one_authored(delivered(payload), provider)


def records_event(provider: str, event_key: str) -> bool:
    """#6119: whether :func:`~app.services.ctem.cases.source_events.note_event` may write anything for this delivery key beyond its delivery stamp (pure).

    A listener row names it, or it closes or reopens at source. The webhook routes queue such a delivery to the
    signal inbox instead of recording it on the request; any other one costs only the stamp.
    """
    hooks = deliveries.of(provider)
    if event_key in hooks.acts_on or (hooks.queues is not None and hooks.queues(event_key)):
        return True
    return any(row.provider == provider and ("*" in row.event_keys or event_key in row.event_keys) for row in LISTENERS)


def match(provider: str, event_key: str, payload: Mapping[str, Any]) -> tuple[listener.Listener, dict[str, Any]] | None:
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


def delivered_finding(
    fields: Mapping[str, Any], *, provider: str, trigger_path: str, subject_kind: str
) -> FindingRow | None:
    """The finding the signal fields of one delivery carry (pure), ``None`` when they name no asset or no exposure."""
    from app.services.exposure_findings import from_signal_fields

    asset = finding_asset(fields, subject_kind)
    if not asset:
        return None
    return from_signal_fields(fields, asset_key=asset, trigger_path=trigger_path, provider=provider)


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
    nothing was written (no asset, no exposure, a replay). The caller checked the integration's intake.

    #5820, #6863: the asset is :func:`finding_asset`; a vulnerability, threat or identity signal whose evidence names
    no asset writes nothing (it stays a signal).
    """
    from app.services import exposure_findings

    if replay:
        return False
    finding = delivered_finding(fields, provider=provider, trigger_path=trigger_path, subject_kind=subject_kind)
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
