# SPDX-License-Identifier: Apache-2.0

"""CTEM cases as the record of the loop (#857): opened from signals, updated on events, closed on proof.

The third brick of the spine: signal (``ctem_signals``) -> reconcile and scope
gate (``ctem_scope_gate``) -> case. Rules here, no model call:

- :func:`open_from_signal`: a confirmed signal whose decision outcome is
  ``case`` opens the case of its fix, or joins the open case of the same fix
  (one case per remediation, every origin signal attached as a ``signal``
  member). Severity, SLA and risk scenarios come from the decision record; the
  signal moves to ``case_opened``.
- :func:`record_validation`: a validation result (OpenAEV run, re-test,
  provider re-scan) is written on the case as a reference; a pass resolves the
  case (or ``mitigated_watching`` when only the mitigation is proven), a fail
  reopens a resolved or watched case. No manual recompute.
- :func:`sweep`: the scheduled pass (``services/autonomous.py``): opens the
  cases of confirmed signals still waiting, escalates every SLA breach once,
  and raises every open case that waits on nobody (``ctem_case_stall``, #1736).

Every opening, reopen, resolve and SLA breach raises a platform event
(:data:`CASE_EVENTS`) once the caller has committed (:func:`publish_pending`),
so the seeded fleets can start a run from a case.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import (
    CLOSED_STATES,
    INCONCLUSIVE_RESULT,
    OPEN_STATES,
    REMEDIATION_KINDS,
    VALIDATION_RESULTS,
    CtemCase,
    CtemCaseEvent,
    CtemCaseIssue,
)
from app.models.ctem_signal import CtemSignal
from app.services import ctem_case_check_evidence as case_checks
from app.services import ctem_case_due as case_due
from app.services import ctem_case_status as case_status
from app.services import ctem_cases as rules
from app.services.ctem.assets import signal_facts
from app.services.ctem.assets.signal_facts import CVE_ID, MAX_FIX_LINES, PRODUCT_KEYS
from app.services.ctem.cases import pass_coverage
from app.services.ctem.core import evidence_scores
from app.services.ctem.core.case_tickets import keep_listed
from app.services.ctem.core.check_results import (
    ACTIVE_SOURCE,
    PASSING_RESULTS,
    RESCAN_KIND,
    RUN_ORDER_MAX,
    VALIDATION_EVIDENCE,
    VERSION_REMEDIATIONS,
)
from app.services.ctem.core.folded_text import fold
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.signals.case_link import SIGNAL_SOURCE
from app.services.ctem.signals.rollback import member_closed_by_rollback, waits_for_case

if TYPE_CHECKING:
    from app.services.ctem_case_devices import CaseDevices, CaseSignal
    from app.services.ctem_sweep_round import PassRun

logger = logging.getLogger(__name__)

#: The platform events a case raises (registered in ``platform_events.PLATFORM_EVENTS``).
CASE_OPENED = "ctem_case.opened"
CASE_REOPENED = "ctem_case.reopened"
CASE_RESOLVED = "ctem_case.resolved"
CASE_SLA_BREACHED = "ctem_case.sla_breached"
CASE_STALLED = "ctem_case.stalled"
#: A retarget flagged open decisions filed for the old fixed version (#3882): the case's run refiles them.
CASE_RETARGETED = "ctem_case.retargeted"
#: An open post-quantum readiness case covers a requirement whose deadline is at risk or passed (#3975).
CASE_DEADLINE_AT_RISK = "ctem_case.deadline_at_risk"
#: A case changed owner (#4053): a person (Start, a reassignment) or the fleet that runs it.
CASE_OWNER_CHANGED = "ctem_case.owner_changed"
#: A person or a supervising run asked the loop to run again on one open case (#4353), e.g. an approved re-scope.
CASE_RESCOPE_REQUESTED = "ctem_case.rescope_requested"
#: The case history kind written with it: actor, reason.
LOOP_REQUESTED = "loop_requested"
#: A second ask on the same case within this window raises nothing and writes nothing (#4353).
LOOP_REQUEST_WINDOW = timedelta(minutes=10)
#: Signals joining a case within this window of one another ask the loop once (#6580).
JOIN_BURST_WINDOW = timedelta(minutes=1)
#: ``owner_kind`` of :data:`CASE_OWNER_CHANGED`: the person owning the case, or the fleet running it.
OWNER_KIND_PERSON = "person"
OWNER_KIND_FLEET = "fleet"
CASE_EVENTS: tuple[str, ...] = (
    CASE_OPENED,
    CASE_REOPENED,
    CASE_RESOLVED,
    CASE_SLA_BREACHED,
    CASE_STALLED,
    CASE_RETARGETED,
    CASE_DEADLINE_AT_RISK,
    CASE_OWNER_CHANGED,
    CASE_RESCOPE_REQUESTED,
)

#: SLA per severity when the decision record carries none (dev-docs/ctem-scope-gate.md section 4).
DEFAULT_SLA_HOURS: dict[str, int] = {"P1": 24, "P2": 72, "P3": 720}
#: The most SLA breaches one sweep raises, the most urgent first (#6869): each can start an agent run, and an
#: upgrade that clears old breach marks must not raise them all at once. The next sweep raises the rest.
SLA_BREACHES_PER_SWEEP = 25

#: Which fix a signal's trigger path asks for when its subject names no product to upgrade.
PATH_REMEDIATION: dict[str, str] = {
    "new_vulnerability": "patch",
    "relevant_threat": "manual",
    "code_flaw": "patch",
    "proven_exploitable": "patch",
    "new_exposure": "close_exposure",
    "stale_asset": "decommission",
    "surface_drift": "close_exposure",
    "mitigation_regression": "restore_control",
    "control_decay": "restore_control",
    "credential_leak": "rotate_credential",
    "third_party_event": "supplier_action",
    "blind_spot": "restore_coverage",
}

_TITLES: dict[str, str] = {
    "patch": "Patch {subject}",
    "manual": "Respond to {subject}",
    "close_exposure": "Close the exposure of {subject}",
    "decommission": "Decommission {subject}",
    "restore_control": "Restore the control on {subject}",
    "rotate_credential": "Rotate the credential of {subject}",
    "supplier_action": "Act with the supplier {subject}",
    "restore_coverage": "Restore coverage of {subject}",
    "migrate_cryptography": "Migrate the cryptography of {subject}",
}

#: The remediation kind of a signal whose evidence says the subject's cryptography is quantum-vulnerable (#3824).
MIGRATE_CRYPTOGRAPHY = "migrate_cryptography"
#: The evidence flag that asks for it: a certificate, a TLS endpoint or a key on an algorithm a quantum computer breaks.
QUANTUM_VULNERABLE_FACT = "quantum_vulnerable"
#: The remediation kinds a case opens with a validation plan whatever its path: closed only on a passing retest.
RETEST_REMEDIATIONS: tuple[str, ...] = (MIGRATE_CRYPTOGRAPHY,)


def quantum_vulnerable(evidence: Any) -> bool:
    """Whether a signal's evidence flags quantum-vulnerable cryptography (#3824, pure).

    Only a JSON ``true`` (or the strings ``true`` / ``yes``) counts: a missing, false or unknown flag
    keeps the signal on its trigger path's own fix.
    """
    if not isinstance(evidence, dict):
        return False
    flag = evidence.get(QUANTUM_VULNERABLE_FACT)
    if isinstance(flag, bool):
        return flag
    return isinstance(flag, str) and flag.strip().lower() in ("true", "yes")


#: The action a ``control_decay`` signal asks for, by its evidence state (#2069): a control never
#: measured has nothing to restore. Titled on the asset name; the reason stays on the signal.
#: ``never_measured`` says nothing about a missing control, only that no test evidence exists yet:
#: the action is a first measurement (#2352), rolled up per group (#3202, :func:`first_measurement_fix`).
_CONTROL_DECAY_TITLES: dict[str, str] = {
    "attested_only": "Measure the control on {asset} (attested only)",
    "expired": "Re-test the control on {asset}",
}
#: The evidence state of an asset OpenCRQ never measured (#2352, #3202).
NEVER_MEASURED = "never_measured"
#: The key of a first-measurement roll-up case (#3202): one case per group, every never-measured asset a member.
FIRST_MEASUREMENT_PREFIX = "restore_control:first_measurement/"
#: The key of a per-asset ``control_decay`` case (``expired``, ``attested_only``, the per-asset cases before #3202).
PER_ASSET_CONTROL_PREFIX = "restore_control:asset/"
#: The group of a never-measured signal whose scope names no primary asset and no risk scenario.
UNSCOPED_GROUP = "unscoped"
#: Longest group name a roll-up title carries: the title keeps its never_measured tail.
_GROUP_MAX = 150
#: The tail every first-measurement title ends with (``ctem_control_measurement.NEVER_MEASURED_TITLE_TAIL``).
_FIRST_MEASUREMENT_TAIL = "for the first time (no test evidence yet)"
_FIRST_MEASUREMENT_TITLE = re.compile(
    r"^Measure \d+ assets? of (?P<group>.+) for the first time \(no test evidence yet\)$", re.DOTALL
)
#: Why the sweep folded a per-asset first-measurement case into its group case (#3202).
FIRST_MEASUREMENT_MERGE_REASON = "first measurements rolled up per group (#3202)"
#: The validation kind written when every asset of a first-measurement case was measured (#3202).
FIRST_MEASUREMENT_KIND = "first_measurement"
#: Most per-asset first-measurement cases one sweep folds (#3202): the rest waits for the next sweep.
FIRST_MEASUREMENT_MERGE_BATCH = 500

#: Most signals the sweep opens cases for in one pass.
SWEEP_BATCH = 500
#: Most never-announced cases one sweep announces.
ANNOUNCE_BATCH = 200
#: Width of ``CtemCase.title`` and ``CtemCaseEvent.to_value`` (the opening event carries the key).
COLUMN_MAX = 300
_KEY_SPACES = re.compile(r"\s+")
#: Why the sweep folded an open case into another one (#2558).
DUPLICATE_MERGE_REASON = "duplicate open case of the same fix (#2558)"

#: #5587: the key of a coverage roll-up case: one case per cause (source, state), every device a member.
COVERAGE_CAUSE_PREFIX = "restore_coverage:cause/"
#: The key a per-device coverage case was opened on before #5587.
PER_ASSET_COVERAGE_PREFIX = "restore_coverage:asset/"
#: The blind-spot states that roll up per cause, with what the title says of the cause and the noun it counts.
COVERAGE_CAUSES: dict[str, tuple[str, str]] = {
    "version_unknown": ("OS version unreadable", "device"),
    "no_source": ("no source reports", "asset"),
    # #6393: the sensor-coverage pass of the inventory evaluation (``ctem_sensor_coverage``).
    "no_sensor": ("no sensor reports", "device"),
    "sensor_silent": ("sensor silent", "device"),
    # #6395: a device whose sensor reports under a possible match the inventory kept apart: one reconciliation case.
    "merge_candidate": ("sensor on an unmerged duplicate asset", "device"),
}
#: The display name of a source in a coverage roll-up title.
_COVERAGE_SOURCE_NAMES: dict[str, str] = {"opencrq": "OpenCRQ", "xtm_one": "EDR"}
#: #6393: the evidence event of a sensor-coverage finding, whose cause is its ``detail``, not a ``state``.
SENSOR_COVERAGE_EVENT = "sensor_coverage_gap"
#: Why the sweep folded a per-device coverage case into its cause's case (#5587).
COVERAGE_MERGE_REASON = "blind spots rolled up per cause (#5587)"
#: Most per-device coverage cases one sweep folds (#5587): the rest waits for the next sweep.
COVERAGE_MERGE_BATCH = 500
#: Why a coverage member closed: the merged XTM One inventory holds what the source missed (#5587).
COVERED_BY_INVENTORY = "the XTM One inventory holds the OS version from another source"
#: #6497: why a coverage member closed: OpenCRQ reads the version itself now (XTM One's push, a connector).
VERSION_READ_BY_SOURCE = "OpenCRQ now reads the OS version"
#: #6497: why an earlier coverage member closed: a newer signal says the same of the same device.
REPLACED_BY_NEWER_READING = "replaced by a newer reading of the same device"
#: #6682: why the platform rewrote a coverage title.
COVERAGE_RETITLED = "the devices the open members name"
#: #6682: the count that ends a coverage title.
_COUNTED_TITLE = re.compile(r" on (\d{1,9}) [a-z]+$")
#: #5600: who settles a waiting coverage signal on the decision record (never a person's name).
COVERAGE_SETTLED_BY = "the platform"
#: #5600: the gate states of a blind-spot signal still waiting for a case (no case id yet).
WAITING_SIGNAL_STATES: tuple[str, ...] = ("new", "confirmed", "to_validate", "watchlist")
#: #5600: why the waiting blind spots of a cause closed not relevant were set aside with it.
COVERAGE_CAUSE_CLOSED = "its coverage case was closed with no action"


@dataclass
class CaseFix:
    """The fix a signal asks for: one case per key."""

    key: str
    kind: str
    title: str
    #: The version that fixes it, when the signal names one (an upgrade case keys and titles on it).
    fixed_version: str | None = None
    #: ``{platform: version}`` when the source names the fix of each platform (#1572); on a CVE case
    #: ``{product: version}`` (#2883), or ``{product: [version, ...]}`` when the product is fixed on
    #: several release lines (#3954).
    fixed_versions: dict[str, Any] = field(default_factory=dict)
    #: Other spellings of the same key an open case may already hold (#2558): the signal joins it.
    aliases: tuple[str, ...] = ()
    #: The ``upgrade:<repository>/<package>@`` (or ``upgrade:-/<package>@``) prefix of a dependency upgrade
    #: (#3197): an open upgrade case of the same prefix is joined whatever fixed version it names.
    family: str = ""
    #: Keys the case also holds once the signal opens or joins it (#5572): a single-CVE device signal naming a
    #: plain fix adds the fix key, so a second CVE of that fix on the device joins the same case.
    extra_keys: tuple[str, ...] = ()


@dataclass
class PendingEvents:
    """Platform events to raise after the caller's commit, in order.

    ``verticals`` names the verticals whose case membership changed (a case
    opened, a signal joined one): their cached viewer views are dropped after
    the commit, so the case shows on the board and its page at once instead of
    after the view TTL.
    """

    items: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)
    verticals: set[str] = field(default_factory=set)
    #: Live frames for the web app (``ctem_case_update``, CTEM-03-UI #892): ids and states only.
    frames: list[dict[str, str]] = field(default_factory=list)

    def add(self, name: str, data: dict[str, Any], event_id: str) -> None:
        self.items.append((name, data, event_id))

    def frame(self, case: CtemCase, event_kind: str, at: datetime) -> None:
        if getattr(case, "demo", False) and not getattr(case, "demo_live", False):
            # A frame goes to every active user's channel; a demo case (#3475) is read by administrators
            # alone. A copy gone live (#3528) refreshes its page as in production, on their channels only.
            return
        from app.services.ctem_loop_stream import ADMINS_ONLY, case_frame

        frame = case_frame(str(case.id), case.state, event_kind, at.isoformat())
        if getattr(case, "demo", False):
            frame[ADMINS_ONLY] = "1"
        self.frames.append(frame)


def _norm(value: str | None) -> str:
    return _KEY_SPACES.sub(" ", (value or "").strip().lower())


def _bounded_key(key: str) -> str:
    """*key* within :data:`COLUMN_MAX`; a longer one keeps its head and a digest of the whole, so two keys stay apart."""
    if len(key) <= COLUMN_MAX:
        return key
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return f"{key[: COLUMN_MAX - len(digest) - 1]}#{digest}"


def fix_of(signal: CtemSignal) -> CaseFix:
    """The remediation a signal opens: a CVE or software subject keys on the product, else on path and subject.

    A second signal about the same subject and path lands on the same key and
    joins the open case (one case per fix).
    """
    path = signal.trigger_path
    subject = (signal.subject_label or signal.subject_ref or "").strip()
    kind = PATH_REMEDIATION.get(path, "manual")
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    named = source_fix_of(evidence)
    if named is not None:
        return named
    family = finding_family_fix(signal)
    if family is not None:
        # #4557: an OpenAEV weakness is one remediation across its hosts, every host a member.
        return family
    if quantum_vulnerable(evidence) and (signal.subject_ref or "").strip():
        # #3824: quantum-vulnerable cryptography is one migration per subject, whatever path reported it,
        # so the OpenCTI certificate and the OpenAEV TLS result on one host meet on one case.
        return CaseFix(
            key=_bounded_key(f"{MIGRATE_CRYPTOGRAPHY}:{signal.subject_kind}/{_norm(signal.subject_ref)}"),
            kind=MIGRATE_CRYPTOGRAPHY,
            title=_TITLES[MIGRATE_CRYPTOGRAPHY].format(subject=subject)[:COLUMN_MAX],
        )
    package = str(evidence.get("affected_package") or "").strip()
    fixed = str(evidence.get("fixed_version") or "").strip()[:100]
    repository = str(evidence.get("repository") or "").strip()
    if kind == "patch" and package and fixed and repository:
        # A dependency alert on one repository (a Dependabot alert, #1331): the upgrade is
        # made in that repository, so the case keys and titles on it too.
        family = f"upgrade:{_norm(repository)}/{_norm(package)}@"
        return CaseFix(
            key=_bounded_key(f"{family}{_norm(fixed)}"),
            kind="upgrade",
            title=f"Upgrade {package} to {fixed} in {repository}"[:COLUMN_MAX],
            fixed_version=fixed,
            family=family if len(family) < COLUMN_MAX else "",
        )
    if kind == "patch" and package and fixed:
        # A source that names the package and the version that fixes it (an Aikido dependency
        # issue, CTEM-25): the upgrade case keys and titles on that version.
        family = f"upgrade:-/{_norm(package)}@"
        return CaseFix(
            key=_bounded_key(f"{family}{_norm(fixed)}"),
            kind="upgrade",
            title=f"Upgrade {package} to {fixed}"[:COLUMN_MAX],
            fixed_version=fixed,
            family=family if len(family) < COLUMN_MAX else "",
        )
    if signal.subject_kind == "software" and kind == "patch":
        legacy = _bounded_key(f"upgrade:-/{_norm(signal.subject_ref)}@latest")
        # #2755: keyed and titled on the product the signal reports, never on a composite subject
        # reference; an open case on the reference's key is still joined.
        product = signal_product(signal)
        if not product:
            return CaseFix(key=legacy, kind="upgrade", title=f"Upgrade {subject} to a fixed version"[:COLUMN_MAX])
        # The title keeps a plain subject's own words; a composite one is shown by the product.
        shown = (
            subject
            if signal_facts.plain_name(subject) and not signal_facts.evidence_values(evidence, PRODUCT_KEYS)
            else product
        )
        if fixed:
            key = _bounded_key(f"upgrade:-/{_norm(product)}@{_norm(fixed)}")
            title = f"Upgrade {shown} to {fixed}"
        else:
            key = _bounded_key(f"upgrade:-/{_norm(product)}@latest")
            title = f"Upgrade {shown} to a fixed version"
        return CaseFix(
            key=key,
            kind="upgrade",
            title=title[:COLUMN_MAX],
            fixed_version=fixed or None,
            aliases=(legacy,) if legacy != key else (),
        )
    from app.services.ctem.assets.finding_reference import finding_ref_id

    finding = finding_ref_id(signal.subject_ref)
    # #4418: an OpenAEV finding that names no asset keys on the finding, never on the asset axis.
    axis = "finding" if finding else signal.subject_kind
    key = _bounded_key(f"{kind}:{axis}/{_norm(finding or signal.subject_ref)}")
    threat = opencti_threat_key(signal, kind)
    if threat:
        # #4953: one OpenCTI threat is one case whatever name or alias it is delivered under, keyed on its
        # internal id; an open case on the former name key (its name, its label or one of its aliases) is
        # still joined, and gets the id key added there.
        names = [signal.subject_ref, signal.subject_label, *(evidence.get("threat_aliases") or [])]
        former = [_bounded_key(f"{kind}:{axis}/{_norm(n)}") for n in names if isinstance(n, str) and _norm(n)]
        # #6138: a PIR desk signal that named another object (the report it read) as its source keys on its
        # threat; a case opened on that source key before is still joined, and gets the threat key added.
        former += opencti_source_aliases(signal, kind)
        return CaseFix(
            key=threat,
            kind=kind,
            title=_TITLES.get(kind, "Remediate {subject}").format(subject=subject)[:COLUMN_MAX],
            aliases=tuple(dict.fromkeys(k for k in former if k != threat)),
        )
    canonical_threat = normalized_threat_key(key) if signal.subject_kind == "threat" else key
    if canonical_threat != key:
        # #5088: a threat subject that is an OpenCTI id, from any source, keys on threat/opencti:<id>, the
        # key the OpenCTI writers use; a case opened on the bare key before is still joined.
        return CaseFix(
            key=_bounded_key(canonical_threat),
            kind=kind,
            title=_TITLES.get(kind, "Remediate {subject}").format(subject=subject)[:COLUMN_MAX],
            aliases=(key,),
        )
    if kind == "manual" and signal.subject_kind == "vulnerability":
        exposure = _manual_exposure_key(signal)
        if exposure:
            # #2700: one (CVE, product, asset) exposure is one manual case whatever the subject spelling;
            # an open case on the former spelling is still joined.
            aliases = (key,) if key != exposure else ()
            return _with_product_fixes(
                CaseFix(
                    key=exposure, kind=kind, title=_TITLES[kind].format(subject=subject)[:COLUMN_MAX], aliases=aliases
                ),
                evidence,
            )
    cve = ""
    if kind == "patch" and signal.subject_kind == "vulnerability":
        cve = signal_facts.signal_cve(signal)
    elif kind == "patch" and signal.subject_kind == "asset" and not finding:
        # #5409: a device exposed to exactly one CVE joins that CVE's patch case, the device a member of it;
        # a device signal naming several CVEs keeps its own case (each CVE needs its own decision).
        cves = signal_cves(signal)
        cve = cves[0] if len(cves) == 1 else ""
        named_fix = device_fix_of(signal) if cves else None
        shared = named_fix if len(cves) > 1 else None
        if cve and named_fix is not None:
            # #5572 (#5573 carry-over): a single-CVE device signal naming a plain fix keys on its CVE case, joins
            # the open case of that fix when no CVE case is open, and leaves the fix key on the case it lands on,
            # so the next CVE closed by the same fix on any device meets it: one case, one decision.
            canonical = _bounded_key(f"patch:vulnerability/{cve.lower()}")
            return _with_product_fixes(
                CaseFix(
                    key=canonical,
                    kind=kind,
                    title=f"Patch {cve}"[:COLUMN_MAX],
                    aliases=(named_fix.key,),
                    extra_keys=(named_fix.key,),
                ),
                evidence,
            )
        if shared is not None:
            # #5558: several CVEs closed by one named fix are one decision: the devices that need that fix
            # meet on one case keyed and titled on the fix, each device a member. Without a named fix the
            # device keeps its own case, as before.
            return _with_product_fixes(shared, evidence)
    if cve:
        # #2558: one CVE is one patch case, whether its subject is the CVE id, its STIX id or a name.
        canonical = _bounded_key(f"patch:vulnerability/{cve.lower()}")
        # #5409: a device signal never joins through its former per-device key: that case may hold other
        # CVEs (each needs its own decision). The CVE case opens and the sweep folds a single-CVE per-device case.
        aliases = (key,) if key != canonical and signal.subject_kind == "vulnerability" else ()
        # A subject that is only a STIX id, or a device, is titled on the CVE; any other keeps its own words.
        named_subject = signal.subject_kind == "vulnerability" and not subject.startswith("vulnerability--")
        shown = subject if subject and named_subject else cve
        return _with_product_fixes(
            CaseFix(key=canonical, kind=kind, title=f"Patch {shown}"[:COLUMN_MAX], aliases=aliases), evidence
        )
    control = control_fix_of(signal)
    if control is not None:
        # #5584: a decayed control is one case per control, or per the fleet-wide fix that restores it.
        return control
    asset = (signal.subject_ref or "").strip()
    cause = coverage_cause_fix(signal)
    if cause is not None:
        # #5587: blind spots of one cause are one action on the source, never one case per device.
        return cause
    if path == "control_decay" and str(evidence.get("state") or "") == NEVER_MEASURED and asset:
        # #3202: a first measurement is one action for every never-measured asset of a group.
        return first_measurement_fix(signal)
    decay = _CONTROL_DECAY_TITLES.get(str(evidence.get("state") or "")) if path == "control_decay" else None
    if decay and asset:
        return CaseFix(key=key, kind=kind, title=decay.format(asset=asset)[:COLUMN_MAX])
    if kind in NO_VERSION_REMEDIATIONS and asset and subject.startswith(f"{asset}:"):
        # #5584: a control or coverage case is titled on its subject, never on the reason the source
        # appended to the label ("<device>: the version is unknown"): no version text on these cases.
        subject = asset
    if kind == "close_exposure":
        # #6700: a new asset is no exposure: its case is titled on what was read on it, never on the source's label.
        from app.services.ctem_exposure_title import opening_title

        observed = opening_title(signal)
        if observed is not None:
            return CaseFix(key=key, kind=kind, title=observed)
    title = _TITLES.get(kind, "Remediate {subject}").format(subject=subject)[:COLUMN_MAX]
    return CaseFix(key=key, kind=kind, title=title)


#: #5088: a bare threat key on an OpenCTI id (``<kind>:threat/<id>``), never written since: the fold rewrites it.
BARE_OPENCTI_THREAT_KEY = re.compile(
    r"^(?P<kind>[a-z_]+):threat/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)


def normalized_threat_key(key: object) -> str:
    """*key* with a bare ``<kind>:threat/<OpenCTI id>`` written ``<kind>:threat/opencti:<id>`` (pure, #5088)."""
    text_ = str(key or "")
    match = BARE_OPENCTI_THREAT_KEY.match(text_.strip().lower())
    return f"{match['kind']}:threat/opencti:{match['id']}" if match else text_


#: #4953: the OpenCTI types of a threat object (the relevant_threat listener's types), keyed on their internal id.
OPENCTI_THREAT_TYPES = frozenset({"intrusion-set", "threat-actor", "threat-actor-group", "campaign", "malware"})


def opencti_threat_key(signal: Any, kind: str) -> str:
    """#4953: the case key of an OpenCTI threat object on its internal id, ``""`` for any other signal (pure).

    The signal's ``source_external_id`` is the OpenCTI internal id (#2505), which a rename, a
    merge or a delivery under another alias keeps; its name is not. An indicator sighting is
    not a threat object (its external id is the sighting's own) and keeps its subject key.
    """
    if str(getattr(signal, "source_provider", "") or "").lower() != "opencti":
        return ""
    if getattr(signal, "subject_kind", None) != "threat":
        return ""
    evidence = getattr(signal, "evidence", None)
    stix_type = str(evidence.get("stix_type") or "").lower() if isinstance(evidence, dict) else ""
    desk = pir_desk_threat_id(signal)
    # #6138: a PIR desk hunt or hits signal keys on the threat it names, whatever its source external id
    # holds (the desk may fill it with the report it read); any other signal keys on its source external id.
    internal = desk or str(getattr(signal, "source_external_id", "") or "").strip()
    if (stix_type not in OPENCTI_THREAT_TYPES and not desk) or not internal:
        return ""
    return _bounded_key(f"{kind}:threat/opencti:{internal.lower()}")


def pir_desk_threat_id(signal: Any) -> str:
    """The OpenCTI id of the threat a PIR desk hunt or hits signal names, ``""`` for any other signal (pure).

    #4968: a hunt signal names it in its dedupe key (``pir-desk:hunt:`` then the id); #5178: a hits
    signal's dedupe key names the rule and its subject is the threat's id.
    """
    from app.services.ctem_scope_gate import PIR_DESK_HUNT_PREFIX, pir_desk_hits, pir_desk_hunt

    dedupe = str(getattr(signal, "dedupe_key", "") or "").strip()
    provider, subject_kind = getattr(signal, "source_provider", ""), getattr(signal, "subject_kind", None)
    if pir_desk_hunt(provider, subject_kind, dedupe):
        return dedupe[len(PIR_DESK_HUNT_PREFIX) :].strip()
    if pir_desk_hits(provider, subject_kind, dedupe):
        return str(getattr(signal, "subject_ref", "") or "").strip()
    return ""


def opencti_source_aliases(signal: Any, kind: str) -> list[str]:
    """#6138: the threat key a PIR desk signal's source external id spelled before, when it names another object.

    A hunt or hits signal that carried the report it was read from as its source external id opened its
    case on that report's key; the signal now keys on its threat, and the former key is an alias so that
    open case is joined (and gets the threat key) instead of a second case opening.
    """
    desk = pir_desk_threat_id(signal)
    source = str(getattr(signal, "source_external_id", "") or "").strip()
    if not desk or not source or source.lower() == desk.lower():
        return []
    return [_bounded_key(f"{kind}:threat/opencti:{source.lower()}")]


def coverage_cause(signal: Any) -> tuple[str, str] | None:
    """``(provider, state)`` of a blind-spot signal that rolls up per cause (#5587, pure), else ``None``."""
    if getattr(signal, "trigger_path", None) != "blind_spot" or getattr(signal, "subject_kind", None) != "asset":
        return None
    evidence = getattr(signal, "evidence", None)
    state = str(evidence.get("state") or "") if isinstance(evidence, dict) else ""
    if not state and isinstance(evidence, dict) and evidence.get("event") == SENSOR_COVERAGE_EVENT:
        # #6393: a sensor-coverage finding names its cause (no_sensor, sensor_silent) as its detail.
        state = str(evidence.get("detail") or "")
    provider = _norm(getattr(signal, "source_provider", None) or "")
    if state not in COVERAGE_CAUSES or not provider:
        return None
    return provider, state


def coverage_cause_key(provider: str, state: str) -> str:
    """The key of the coverage roll-up case of one cause (#5587, pure)."""
    return _bounded_key(f"{COVERAGE_CAUSE_PREFIX}{_norm(provider)}/{state}")


def coverage_cause_title(provider: str, state: str, count: int) -> str:
    """``Restore OpenCRQ coverage: OS version unreadable on <N> devices`` (#5587, pure)."""
    words, noun = COVERAGE_CAUSES.get(state, (state.replace("_", " "), "asset"))
    count = max(int(count), 1)
    source = _COVERAGE_SOURCE_NAMES.get(_norm(provider), provider)
    return f"Restore {source} coverage: {words} on {count} {noun if count == 1 else noun + 's'}"[:COLUMN_MAX]


def coverage_cause_fix(signal: Any) -> CaseFix | None:
    """The roll-up fix of a blind-spot signal of a known cause (#5587, pure), else ``None``."""
    cause = coverage_cause(signal)
    if cause is None:
        return None
    provider, state = cause
    return CaseFix(
        key=coverage_cause_key(provider, state), kind="restore_coverage", title=coverage_cause_title(provider, state, 1)
    )


def _cause_of_key(keys: Iterable[Any]) -> tuple[str, str] | None:
    for key in keys or ():
        text_ = str(key)
        if text_.startswith(COVERAGE_CAUSE_PREFIX):
            provider, _, state = text_[len(COVERAGE_CAUSE_PREFIX) :].partition("/")
            if provider and state:
                return provider, state
    return None


def _coverage_reading(signal: CaseSignal, devices: CaseDevices) -> tuple[str, tuple[str, ...]] | None:
    """The device and the cause a coverage member reports, ``None`` when either is not certain (#6497, #6682, pure).

    The device is the source's own asset ids, else the one inventory asset the signal is about for certain: two
    source records are two blind spots, each closed by its own id. The cause is :func:`coverage_cause`, else the
    path, source and state of a member of another kind (a control never measured), so two causes of one device
    never replace one another.
    """
    ids = signal.evidence.get("opencrq_asset_ids")
    own = sorted({str(i) for i in ids if i}) if isinstance(ids, list) else []
    asset = None if own else devices.asset_of(signal.id)
    if not own and asset is None:
        return None
    cause: tuple[str, ...] | None = coverage_cause(signal)
    if cause is None:
        state = str(signal.evidence.get("state") or signal.evidence.get("detail") or "")
        if not state:
            return None
        cause = (str(signal.trigger_path or ""), _norm(signal.source_provider or ""), state)
    return f"source:{'|'.join(own)}" if own else f"inventory:{asset}", cause


def replace_earlier_readings(db: AsyncSession, case: CtemCase, devices: CaseDevices, *, now: datetime) -> int:
    """Close the earlier open members of each device and cause of a coverage roll-up (#6497); how many.

    A blind spot is keyed on the date of its last evidence, so one device raises a new signal each time
    that date moves. The newest reading stays the device's one open member; the earlier signals keep
    their case and the history says why each member closed. A member whose device or cause is not certain
    (:func:`_coverage_reading`) neither closes nor closes another.
    """
    oldest = datetime.min.replace(tzinfo=UTC)
    newest_first = sorted(
        devices.open_signals(),
        key=lambda m: (rules.as_utc(m[1].last_seen_at) or oldest, rules.as_utc(m[1].first_seen_at) or oldest, m[1].id),
        reverse=True,
    )
    held: set[tuple[str, tuple[str, ...]]] = set()
    closed = 0
    for issue, signal in newest_first:
        reading = _coverage_reading(signal, devices)
        if reading is None or reading not in held:
            if reading is not None:
                held.add(reading)
            continue
        issue.open = False
        closed += 1
        db.add(
            _event(
                case.id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{issue.source}:{issue.external_id}",
                reason=REPLACED_BY_NEWER_READING,
            )
        )
    return closed


async def settle_coverage_case(db: AsyncSession, case: CtemCase, *, now: datetime) -> int:
    """Bring one coverage roll-up to one open member per device and cause, and its title to its devices.

    How many members closed (#6497, #6682). Any other case is left as is. The caller commits.
    """
    if _cause_of_key(case.keys or []) is None:
        return 0
    from app.services.ctem_case_devices import case_devices

    devices = await case_devices(db, case)
    closed = replace_earlier_readings(db, case, devices, now=now)
    await retitle_coverage_cause(db, case, now=now, devices=devices)
    from app.services.ctem_case_title_count import recount_title

    # #6683: a title someone set that ends with a device count follows the same count.
    await recount_title(db, case, now=now, devices=devices)
    return closed


async def coverage_case_ids(
    db: AsyncSession, *, organization_id: uuid.UUID, provider: str, after: uuid.UUID | None = None
) -> list[uuid.UUID]:
    """The open coverage roll-ups of *provider* past the case *after*, in id order."""
    query = select(CtemCase.id, CtemCase.keys).where(
        CtemCase.organization_id == organization_id,
        CtemCase.trigger_path == "blind_spot",
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.demo.is_(False),
    )
    if after is not None:
        query = query.where(CtemCase.id > after)
    rows = (await db.execute(query.order_by(CtemCase.id))).all()
    causes = ((case_id, _cause_of_key(keys or [])) for case_id, keys in rows)
    return [case_id for case_id, cause in causes if cause is not None and cause[0] == _norm(provider)]


async def settle_coverage_member(
    db: AsyncSession, case_id: uuid.UUID, *, events: PendingEvents | None = None, now: datetime
) -> int:
    """Settle one open coverage roll-up (:func:`settle_coverage_case`), read locked; how many members closed."""
    case = await locked_case(db, case_id)
    if case is None or case.state not in OPEN_STATES:
        return 0
    title = case.title
    replaced = await settle_coverage_case(db, case, now=now)
    if events is not None and (replaced or case.title != title):
        events.verticals.add(case.vertical)
        events.frame(case, "issue_closed", now)
    return replaced


async def settle_coverage_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> int:
    """Settle every open coverage roll-up of *provider* (:func:`settle_coverage_case`); how many members closed.

    The repair of the cases that counted signals (#6497, #6682), with no new signal. A case never loses its last
    member here. Idempotent. The caller commits.
    """
    now = now or datetime.now(UTC)
    closed = 0
    for case_id in await coverage_case_ids(db, organization_id=organization_id, provider=provider):
        closed += await settle_coverage_member(db, case_id, events=events, now=now)
    return closed


def mixed_coverage_title(count: int) -> str:
    """``Restore coverage on <N> devices``: the title of a roll-up whose open members have several causes (#6682, pure)."""
    count = max(int(count), 1)
    return f"Restore coverage on {count} {'device' if count == 1 else 'devices'}"


def is_coverage_title(title: object, cause: tuple[str, str]) -> bool:
    """Whether the platform wrote *title* on a coverage roll-up keyed on *cause* (#6682, pure).

    The words of a cause (:func:`coverage_cause_title`) or of several (:func:`mixed_coverage_title`), with any
    count. Any other title was set by someone and is never replaced.
    """
    text_ = str(title or "")
    counted = _COUNTED_TITLE.search(text_)
    if counted is None:
        return False
    count = int(counted[1])
    return text_ == mixed_coverage_title(count) or any(
        text_ == coverage_cause_title(provider, state, count)
        for provider in {cause[0], *_COVERAGE_SOURCE_NAMES}
        for state in {cause[1], *COVERAGE_CAUSES}
    )


def is_coverage_case(case: Any) -> bool:
    """Whether *case* restores coverage: its titles count its open devices (#6682, #6683, pure)."""
    return getattr(case, "remediation_kind", None) == "restore_coverage" or _cause_of_key(case.keys or []) is not None


async def _title_set_by_someone(db: AsyncSession, case: CtemCase) -> bool:
    """Whether the title *case* carries is one a person or an agent set (``update_ctem_case``), per its history.

    #6683: whatever its device count, which the platform keeps current.
    """
    from app.services.ctem_case_title_count import recounted_title

    def words(title: str | None) -> str:
        return recounted_title(title or "", 10**9) or title or ""

    event = CtemCaseEvent
    query = select(event.to_value).where(event.case_id == case.id, event.kind == "title", event.actor != SYSTEM_ACTOR)
    held = words(case.title)
    return any(words(title) == held for title in (await db.execute(query)).scalars())


async def retitle_coverage_cause(
    db: AsyncSession,
    case: CtemCase,
    *,
    now: datetime,
    devices: CaseDevices | None = None,
    rolled_up: bool = False,
) -> None:
    """Bring the title of a coverage roll-up to the devices of its open members (#5587, #6497, #6682).

    The number is the ``open_asset_count`` of the case page (:mod:`app.services.ctem_case_devices`). The words name
    the cause the open members share, none when they have several. Kept as it is: the title of any other case, a
    title someone set (its final device count follows apart, #6683), and any title while the devices cannot all be
    read (its count would go up and back). One ``title`` event per change, and the open decisions follow.

    *rolled_up*: the case has just become the roll-up of its cause, so its title still names one device. It is
    replaced unless someone set it, on the names as given when the inventory cannot be read; the next pass
    corrects the count.
    """
    keyed = _cause_of_key(case.keys or [])
    if keyed is None:
        return
    if not is_coverage_title(case.title, keyed) and (not rolled_up or await _title_set_by_someone(db, case)):
        return
    if devices is None:
        from app.services.ctem_case_devices import case_devices

        devices = await case_devices(db, case)
    if not devices.countable and not rolled_up:
        return
    count = devices.open_count()
    if not count:
        return
    causes = {coverage_cause(signal) for _issue, signal in devices.open_signals()}
    shared = next(iter(causes)) if len(causes) == 1 else None
    title = coverage_cause_title(*shared, count) if shared is not None else mixed_coverage_title(count)
    from app.services.ctem_patch_case_title import set_case_title

    await set_case_title(db, case, title, actor=SYSTEM_ACTOR, reason=COVERAGE_RETITLED, now=now)


#: #5584: the remediation kinds that never carry a version, in their title or anywhere else.
NO_VERSION_REMEDIATIONS: frozenset[str] = frozenset({"restore_control", "restore_coverage"})
#: #5584: the key of a control case: one decayed control (a configuration check, a control id), every device a member.
CONTROL_KEY_PREFIX = "restore_control:control/"
#: #5584: the key of a control case keyed on the one fleet-wide fix that restores it (a policy, a profile).
CONTROL_FIX_KEY_PREFIX = "restore_control:fix/"
#: #5584: the key of an OpenCRQ decayed-evidence case (expired, attested only) per risk scenario and state.
CONTROL_SCENARIO_PREFIX = "restore_control:scenario/"
#: #5584: the evidence keys a signal names its control or check under, first found wins.
_CONTROL_ID_KEYS: tuple[str, ...] = ("control_id", "check_id", "configuration_id", "scid", "control", "check")
#: #5584: the evidence keys a signal names the fleet-wide fix of its control under, first found wins.
_CONTROL_FIX_KEYS: tuple[str, ...] = ("fleet_fix", "control_fix", "recommended_fix", "fix", "policy")
#: #5584: the readable name of the control, when the evidence carries one.
_CONTROL_NAME_KEYS: tuple[str, ...] = ("control_name", "check_name", "configuration_name")
#: #5584: a Defender configuration assessment id (``scid-5091``) written anywhere in the evidence text.
_SCID = re.compile(r"\bscid-\d+\b", re.IGNORECASE)
#: #5584: the title of an OpenCRQ decayed-evidence case per scenario, by evidence state.
_CONTROL_SCENARIO_TITLES: dict[str, str] = {
    "attested_only": "Measure the attested controls of {scenario}",
    "expired": "Re-test the controls of {scenario}",
}
#: #5584 reopen 2: the EDR sensor health states a silent-sensor ``control_decay`` reports, longest first,
#: with their words. Each is one control across devices (``restore_control:control/sensor-health-<state>``).
SENSOR_HEALTH_STATES: dict[str, str] = {
    "nosensordataimpairedcommunication": "no sensor data and impaired communication",
    "impairedcommunication": "impaired communication",
    "nosensordata": "no sensor data",
    "inactive": "inactive",
}
#: #5584 reopen 2: the evidence keys a sensor health state is written under, first found wins.
_SENSOR_HEALTH_KEYS: tuple[str, ...] = ("health_status", "healthStatus", "sensor_health", "health")
#: #5584 reopen 2: a sensor health state written in prose (``health NoSensorData``, ``healthStatus: Inactive``).
_SENSOR_HEALTH_TEXT = re.compile(
    r"\bhealth(?:[ _]?status)?\s*[:=]?\s*\"?(" + "|".join(sorted(SENSOR_HEALTH_STATES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
#: #5584 reopen 2: the key prefix of a sensor health control case, one per health state.
SENSOR_HEALTH_CONTROL = "sensor-health-"
#: #5584 reopen 2: the evidence keys a control reading lists the devices failing it under, first found wins.
_CONTROL_DEVICE_KEYS: tuple[str, ...] = (
    "failing_devices",
    "failing_assets",
    "affected_devices",
    "affected_assets",
    "devices",
    "machines",
)
#: #5584 reopen 2: most devices read from one control reading.
CONTROL_MEMBERS_MAX = 500
#: #5584 reopen 2: most member signals one fold records; the next sweep records the rest (each is deduped).
CONTROL_MEMBERS_PER_FOLD = 200


def sensor_health_state(evidence: Any) -> str:
    """The EDR sensor health state a ``control_decay`` evidence reports, lower case, ``""`` when none (pure).

    #5584 reopen 2: a silent-sensor signal names no check but a health state (``health NoSensorData``):
    a plain value under :data:`_SENSOR_HEALTH_KEYS`, else the state written in one of its text values,
    nested ones included. ``Active`` and unknown states are no failing control.
    """
    if not isinstance(evidence, dict):
        return ""
    for name in _SENSOR_HEALTH_KEYS:
        value = evidence.get(name)
        word = value.strip().lower() if isinstance(value, str) else ""
        if word in SENSOR_HEALTH_STATES:
            return word
    return _health_in(evidence)


def _health_in(value: Any, depth: int = 0) -> str:
    if isinstance(value, str):
        found = _SENSOR_HEALTH_TEXT.search(value)
        return found.group(1).lower() if found else ""
    if depth > 3:
        return ""
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    for item in items:
        state = _health_in(item, depth + 1)
        if state:
            return state
    return ""


def control_devices(evidence: Any, depth: int = 0) -> list[str]:
    """The devices a control reading lists as failing its control, in order, at most :data:`CONTROL_MEMBERS_MAX` (pure).

    #5584 reopen 2: a list of names (or of objects with ``name`` / ``device`` / ``hostname``) under
    :data:`_CONTROL_DEVICE_KEYS`, nested readings included (``reading.failing_devices``). A count alone
    ("165 of 165 Macs") names no device: nothing is invented.
    """
    if not isinstance(evidence, dict) or depth > 3:
        return []
    for name in _CONTROL_DEVICE_KEYS:
        raw = evidence.get(name)
        if isinstance(raw, list):
            names: list[str] = []
            for item in raw:
                if isinstance(item, dict):
                    item = item.get("name") or item.get("device") or item.get("hostname") or item.get("asset")
                text_ = " ".join(str(item).split())[:200] if isinstance(item, str) else ""
                if text_:
                    names.append(text_)
            found = list(dict.fromkeys(names))[:CONTROL_MEMBERS_MAX]
            if found:
                return found
    for value in evidence.values():
        nested = value if isinstance(value, list) else [value]
        for item in nested:
            found = control_devices(item, depth + 1) if isinstance(item, dict) else []
            if found:
                return found
    return []


def signal_control(evidence: Any) -> str:
    """The control or check a ``control_decay`` evidence names, ``""`` when none (#5584, pure).

    A plain short value under :data:`_CONTROL_ID_KEYS`, else the first Defender configuration id
    (``scid-NNNN``) written in one of its text values (an agent's side finding names it in prose).
    """
    if not isinstance(evidence, dict):
        return ""
    for name in _CONTROL_ID_KEYS:
        value = _plain_fix(evidence.get(name)) if isinstance(evidence.get(name), str) else ""
        if value:
            return value
    return _scid_in(evidence)


def _scid_in(value: Any, depth: int = 0) -> str:
    """The first Defender configuration id (``scid-NNNN``) in the text of *value*, nested values included (#5584).

    A reading or a side finding nests its prose (``reading.summary``, ``findings[0].text``): the
    reopened #5584 case named its check only there. ``""`` when none, past three levels too.
    """
    if isinstance(value, str):
        found = _SCID.search(value)
        return found.group(0).lower() if found else ""
    if depth > 3:
        return ""
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    for item in items:
        found_id = _scid_in(item, depth + 1)
        if found_id:
            return found_id
    return ""


def control_fix_of(signal: Any) -> CaseFix | None:
    """The case of a decayed control across devices (#5584, pure); ``None`` for any other signal.

    A ``control_decay`` signal in any state but ``never_measured`` (the #3202 roll-up keeps those):
    keyed on the fleet-wide fix its evidence names (one policy, one profile), else on the control or
    check it reports, else, for an OpenCRQ evidence state, on its risk scenario and state. Every
    device lands on that one case as a member; the title names the fix, control or scenario, never a
    device. A signal naming none of them keeps its per-asset case.
    """
    if getattr(signal, "trigger_path", None) != "control_decay":
        return None
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    state = str(evidence.get("state") or "")
    if state == NEVER_MEASURED:
        return None
    for name in _CONTROL_FIX_KEYS:
        fix = _plain_fix(evidence.get(name))
        if fix:
            return CaseFix(
                key=_bounded_key(f"{CONTROL_FIX_KEY_PREFIX}{_norm(fix)}"),
                kind="restore_control",
                title=f"Restore the control: {fix}"[:COLUMN_MAX],
            )
    control = signal_control(evidence)
    if control:
        label = next((v for n in _CONTROL_NAME_KEYS if (v := _plain_fix(evidence.get(n)))), "")
        shown = f"{label} ({control})" if label and fold(control) not in fold(label) else label or control
        return CaseFix(
            key=_bounded_key(f"{CONTROL_KEY_PREFIX}{_norm(control)}"),
            kind="restore_control",
            title=f"Restore the control {shown}"[:COLUMN_MAX],
        )
    health = sensor_health_state(evidence)
    if health:
        # #5584 reopen 2: a silent sensor is one control per health state across devices.
        return CaseFix(
            key=_bounded_key(f"{CONTROL_KEY_PREFIX}{SENSOR_HEALTH_CONTROL}{health}"),
            kind="restore_control",
            title=f"Restore the EDR sensors: {SENSOR_HEALTH_STATES[health]}"[:COLUMN_MAX],
        )
    scenario = " ".join(str(evidence.get("risk_scenario") or "").split())[:_GROUP_MAX]
    template = _CONTROL_SCENARIO_TITLES.get(state)
    if scenario and template:
        return CaseFix(
            key=_bounded_key(f"{CONTROL_SCENARIO_PREFIX}{state}/{_norm(scenario)}"),
            kind="restore_control",
            title=template.format(scenario=scenario)[:COLUMN_MAX],
        )
    return None


def is_device_control_case(case: Any) -> bool:
    """Whether *case* is a control case keyed on a device alone (``restore_control:asset/`` keys only, #5584)."""
    keys = list(getattr(case, "keys", None) or [])
    return (
        getattr(case, "remediation_kind", None) == "restore_control"
        and bool(keys)
        and all(str(k).startswith(PER_ASSET_CONTROL_PREFIX) for k in keys)
        and not is_first_measurement_case(case)
    )


def first_measurement_group(signal: Any) -> str:
    """The group a never-measured signal rolls up into (#3202, pure).

    The OpenCRQ risk scenario its evidence names (the scenario the evidence health pass
    read it in), else the first risk scenario of its scope, else the first primary asset
    its scope reaches that is not the asset itself, else :data:`UNSCOPED_GROUP`.

    The scenario comes first (#3202 reopened): a supporting asset registered as a primary
    asset of its own (a repository, a CI workflow) named a group of one, so a resync of a
    large inventory still opened one case per asset. A pass reads at most
    ``ctem_evidence_health.MAX_SCENARIOS`` scenarios, which bounds the roll-ups.
    """
    decision = getattr(signal, "decision", None)
    scope = decision.get("scope") if isinstance(decision, dict) else None
    scope = scope if isinstance(scope, dict) else {}
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    own = {_norm(getattr(signal, "subject_ref", None) or ""), _norm(getattr(signal, "subject_label", None) or "")}
    names: list[object] = [evidence.get("risk_scenario")]
    names.extend(s.get("name") or s.get("id") for s in scope.get("risk_scenarios") or () if isinstance(s, dict))
    names.extend(
        s.get("name")
        for s in scope.get("sources") or ()
        if isinstance(s, dict) and s.get("from") == "primary_asset" and _norm(s.get("name") or "") not in own
    )
    for name in names:
        text = " ".join(str(name or "").split()) if isinstance(name, str) else ""
        if text:
            return text[:_GROUP_MAX]
    return UNSCOPED_GROUP


def first_measurement_title(group: str, assets: int) -> str:
    """``Measure <N> asset(s) of <group> for the first time (no test evidence yet)`` (#3202, pure)."""
    count = max(int(assets), 1)
    noun = "asset" if count == 1 else "assets"
    return f"Measure {count} {noun} of {group[:_GROUP_MAX]} {_FIRST_MEASUREMENT_TAIL}"


def first_measurement_key(group: str) -> str:
    """The key of the first-measurement case of *group* (#3202, pure)."""
    return _bounded_key(f"{FIRST_MEASUREMENT_PREFIX}{_norm(group)}")


def first_measurement_fix(signal: Any) -> CaseFix:
    """The roll-up fix of a never-measured ``control_decay`` signal (#3202, pure).

    One case per group (:func:`first_measurement_group`), each never-measured asset a
    signal member; the title counts the assets still waiting and is kept current as
    signals join or are measured (:func:`retitle_first_measurement`).
    """
    group = first_measurement_group(signal)
    return CaseFix(key=first_measurement_key(group), kind="restore_control", title=first_measurement_title(group, 1))


def is_first_measurement_case(case: Any) -> bool:
    """Whether *case* is a first-measurement case, per asset (before #3202) or rolled up (pure)."""
    if getattr(case, "trigger_path", None) != "control_decay":
        return False
    return str(getattr(case, "title", "") or "").strip().endswith(_FIRST_MEASUREMENT_TAIL)


async def retitle_first_measurement(db: AsyncSession, case: CtemCase, group: str | None = None) -> None:
    """Count the assets a first-measurement roll-up still waits on in its title (#3202).

    *group* names the group of a case whose title does not carry it yet (a per-asset case
    turned into its group's case); any other case keeps the group its title names, and a
    case that is not a roll-up is left as is. The count is the case's open members.
    A changed title is carried onto the case's open decisions, their title and ask (#4227):
    an answered or finished decision keeps what it asked.
    """
    found = _FIRST_MEASUREMENT_TITLE.match(case.title or "")
    label = group or (found.group("group") if found else None)
    if not label:
        return
    from sqlalchemy import func

    await db.flush()
    count = (
        await db.execute(
            select(func.count())
            .select_from(CtemCaseIssue)
            .where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
        )
    ).scalar_one()
    title = first_measurement_title(label, int(count or 0))
    if title != case.title:
        old = case.title or ""
        case.title = title
        from app.services.ctem_decision_retitle import refresh_open_decisions

        await refresh_open_decisions(db, case.id, old, title)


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


#: Longest fix name a device patch case keys and titles on (#5558): a longer text is an advisory, not a name.
_FIX_NAME_MAX = 120
#: A sentence break, a link or a CVE id in a fix value marks an advisory paragraph, never a fix name (#5558).
_ADVISORY_TEXT = re.compile(r"[.!?;:]\s|https?://|\bCVE-\d{4}-\d+", re.IGNORECASE)
#: The prefix of a case keyed on one named fix across devices (#5558).
FIX_KEY_PREFIX = "patch:fix/"


def _plain_fix(value: object) -> str:
    """*value* on one line when it is a plain, short fix name (a KB id, a version, an update), else ``""`` (#5558, pure)."""
    if not isinstance(value, str) or "\n" in value.strip():
        return ""
    text = " ".join(value.split())
    if not text or len(text) > _FIX_NAME_MAX or text.casefold() == "unknown" or _ADVISORY_TEXT.search(text):
        return ""
    return text


def device_fix_of(signal: Any) -> CaseFix | None:
    """The patch case of the fix a device signal names, keyed across devices (#5558, pure); ``None`` when none.

    The fix is the evidence's ``recommended_update`` when it is a plain short value (a Defender
    advisory paragraph is not), else its ``fixed_version`` together with the product the signal
    reports (:func:`signal_product`). The key is ``patch:fix/<product>/<fix>`` (``-`` for no product),
    so every device that needs the fix lands on one case; the title names the fix, never the device.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    product = signal_product(signal)
    update = _plain_fix(evidence.get("recommended_update"))
    if update:
        if not product or fold(product) in fold(update):
            title = update
        elif " " in update:
            title = f"{update} ({product})"
        else:
            # A bare identifier (a KB id, a version) reads as the fix to apply to the product.
            title = f"Apply {update} to {product}"
        key = _bounded_key(f"{FIX_KEY_PREFIX}{_norm(product) or '-'}/{_norm(update)}")
        return CaseFix(key=key, kind="patch", title=title[:COLUMN_MAX])
    fixed = _plain_fix(evidence.get("fixed_version"))
    if fixed and product:
        key = _bounded_key(f"{FIX_KEY_PREFIX}{_norm(product)}/{_norm(fixed)}")
        return CaseFix(key=key, kind="patch", title=f"Apply {fixed} to {product}"[:COLUMN_MAX])
    return None


#: The evidence keys that name a signal's assets and products (the scope gate reads the same, #2171).
_ASSET_KEYS: tuple[str, ...] = ("assets", "asset", "hostnames", "urls", "ips")


def signal_exposure(signal: Any) -> tuple[str, list[str], list[str]]:
    """``(cve, products, assets)`` a signal reports, folded; empty parts when it names none (#2700, pure)."""
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    products = signal_facts.evidence_values(evidence, PRODUCT_KEYS)
    if getattr(signal, "subject_kind", None) == "software" and fold(getattr(signal, "subject_ref", None)):
        products.insert(0, fold(signal.subject_ref))
    return (
        signal_facts.signal_cve(signal),
        list(dict.fromkeys(products)),
        signal_facts.evidence_values(evidence, _ASSET_KEYS),
    )


def _manual_exposure_key(signal: Any) -> str:
    """``manual:vulnerability/<cve>:<products>:<assets>`` of a CVE signal, ``""`` when it names no CVE (#2700)."""
    cve, products, assets = signal_exposure(signal)
    if not cve:
        return ""
    return _bounded_key(f"manual:vulnerability/{cve.lower()}:{','.join(sorted(products))}:{','.join(sorted(assets))}")


#: The prefix of a case key on one device alone (#5409).
DEVICE_KEY_PREFIX = "patch:asset/"


def join_keys(case: Any) -> list[str]:
    """The keys a signal may join *case* through (#5572 addendum point 3, pure).

    A case that holds a CVE or fix key besides the ``patch:asset/<device>`` keys it took in a fold
    is joined through those keys only: a later device signal about another product on a folded
    device opens its own case instead of landing on this one. A case keyed on devices alone keeps them.
    """
    keys = [k for k in getattr(case, "keys", None) or [] if isinstance(k, str)]
    kept = [k for k in keys if not k.startswith(DEVICE_KEY_PREFIX)]
    return kept or keys


def text_cves(evidence: Any) -> list[str]:
    """The CVE ids written anywhere in the text of *evidence* (nested values included), in order (#5572, pure)."""

    def walk(value: Any, depth: int) -> list[str]:
        if isinstance(value, str):
            return [m.group(0).upper() for m in CVE_ID.finditer(value)]
        if depth > 3:
            return []
        items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        return [cve for item in items for cve in walk(item, depth + 1)]

    return list(dict.fromkeys(walk(evidence, 0)))


def canonical_key(key: str) -> str:
    """The spelling of a case key two open cases of one fix share (#2558): a vulnerability patch on its CVE."""
    if key.startswith("patch:vulnerability/"):
        found = CVE_ID.search(key)
        if found:
            return f"patch:vulnerability/{found.group(0).lower()}"
    return key


#: Why a software signal with nothing to install opens no upgrade case (#2047).
NOTHING_TO_UPGRADE = (
    "no CVE, no affected version range and no fixed version: nothing to install (a vendor fix made "
    "service-side); kept to validate, no upgrade case"
)
#: Evidence keys any one of which names something an upgrade can act on.
_UPGRADE_FACTS: tuple[str, ...] = (
    "cve",
    "cve_id",
    "cves",
    "vulnerable_range",
    "affected_versions",
    "affected_packages",
    "fixed_version",
    "patched_versions",
)


def nothing_to_upgrade(signal: CtemSignal, fix: CaseFix) -> bool:
    """Whether *fix* is an ``@latest`` upgrade the signal gives nothing to act on (pure, #2047).

    True only for an ``upgrade:...@latest`` key from a signal that names no CVE (subject or evidence),
    no affected range and no fixed version. A signal with any of them keeps its upgrade case.
    """
    if fix.kind != "upgrade" or not fix.key.endswith("@latest") or fix.fixed_version:
        return False
    for ref in (signal.subject_ref, signal.subject_label):
        if str(ref or "").strip().upper().startswith("CVE-"):
            return False
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    return not any(evidence.get(k) for k in _UPGRADE_FACTS)


#: #4557: the OpenAEV finding types one remediation groups across hosts (a named weakness): one case per family.
FAMILY_FINDING_TYPES: frozenset[str] = frozenset({"vulnerability", "weakness"})
#: #4557: the TLS post-quantum readiness ids the ``tls-pqc`` injector reports as a weakness value.
_PQC_FINDING = re.compile(r"^TLS-PQC-[A-Z0-9-]+$", re.IGNORECASE)
#: #4557: a TLS-PQC id anywhere in a finding value (``... [TLS-PQC-CLASSICAL-KEY-EXCHANGE]``).
_PQC_FINDING_IN_VALUE = re.compile(r"(?<![A-Z0-9-])TLS-PQC-[A-Z0-9]+(?:-[A-Z0-9]+)*", re.IGNORECASE)
#: #4557: the weakness tag a finding value ends with (``host:443: ... floor [key below transition floor]``).
_FINDING_TAG = re.compile(r"\[([^\[\]]+)\]\s*$")
#: #4557: the words a known TLS-PQC id is titled with; any other id is titled from its own words.
_PQC_FINDING_TITLES: dict[str, str] = {"TLS-PQC-CLASSICAL-KEY-EXCHANGE": "Classical-only TLS key exchange"}
#: #4557: the axis of the family key (``<kind>:finding/<family>``, ``migrate_cryptography:tls/<id>``).
FINDING_FAMILY_AXES: tuple[str, ...] = (":finding/", f"{MIGRATE_CRYPTOGRAPHY}:tls/")
_FAMILY_LABEL_MAX = 120


def finding_family_of_value(value: str) -> str:
    """#4557: the weakness a finding value names, never its host, port or certificate (pure).

    A TLS-PQC id anywhere in the value (upper-cased), else the trailing bracketed tag
    (``[key below transition floor]``), else the value itself: the ``tls-pqc`` injector writes
    ``<host>:<port>: certificate '<name>' ... [<tag>]``, so the tag is what every host shares.
    """
    text = (value or "").strip()
    found = _PQC_FINDING_IN_VALUE.search(text)
    if found:
        return found.group(0).upper()
    tag = _FINDING_TAG.search(text)
    if tag and tag.group(1).strip():
        return f"[{tag.group(1).strip()}]"
    return text[:200]


def finding_family(evidence: Any) -> str:
    """#4557: the weakness an OpenAEV finding names (its tag or TLS-PQC id), ``""`` for any other signal (pure).

    Only a ``vulnerability`` / ``weakness`` finding has a family: a CVE keeps its patch case, a note,
    a passive or an orphan finding never reaches a case (``ctem_scope_gate.finding_class``). The
    family is read from the value by :func:`finding_family_of_value`, so two hosts or two
    certificates with the same weakness share it.
    """
    if not isinstance(evidence, dict) or str(evidence.get("resource_type") or "").strip().lower() != "finding":
        return ""
    if str(evidence.get("finding_type") or "").strip().lower() not in FAMILY_FINDING_TYPES:
        return ""
    return finding_family_of_value(str(evidence.get("finding_value") or ""))


def finding_family_label(family: str) -> str:
    """#4557: the words a case title names a weakness family with (pure).

    A known TLS-PQC id by its words (``Classical-only TLS key exchange``), another TLS-PQC id from
    its own words, any other value without its brackets and with a capital first letter.
    """
    text = family.strip()
    if _PQC_FINDING.match(text):
        known = _PQC_FINDING_TITLES.get(text.upper())
        if known:
            return known
        return "TLS " + text[len("TLS-PQC-") :].replace("-", " ").lower()
    text = text.strip("[]() ").strip() or family.strip()
    return (text[:1].upper() + text[1:])[:_FAMILY_LABEL_MAX]


def finding_family_title(label: str, hosts: int, host: str = "") -> str:
    """#4557: ``<weakness> on <host>`` for one host, ``<weakness> on <N> hosts`` for more (pure)."""
    if hosts <= 1 and host:
        return f"{label} on {host}"[:COLUMN_MAX]
    count = max(int(hosts), 1)
    return f"{label} on {count} {'host' if count == 1 else 'hosts'}"[:COLUMN_MAX]


def finding_family_fix(signal: Any) -> CaseFix | None:
    """#4557: the remediation of an OpenAEV weakness finding, keyed on its family, never on its host (pure).

    ``<kind>:finding/<family>`` (``migrate_cryptography:tls/<id>`` for a TLS-PQC id): every host the
    weakness is found on joins one case, under the key's lock, so a burst of one family opens one case.
    ``None`` for any other signal.
    """
    if str(getattr(signal, "source_provider", "") or "") != "openaev":
        return None
    evidence = getattr(signal, "evidence", None)
    family = finding_family(evidence)
    if not family:
        return None
    host = (getattr(signal, "subject_label", None) or getattr(signal, "subject_ref", None) or "").strip()
    label = finding_family_label(family)
    if _PQC_FINDING.match(family):
        key = f"{MIGRATE_CRYPTOGRAPHY}:tls/{_norm(family)}"
        kind = MIGRATE_CRYPTOGRAPHY
    else:
        kind = PATH_REMEDIATION.get(getattr(signal, "trigger_path", ""), "manual")
        key = f"{kind}:finding/{_norm(family)}"
    return CaseFix(key=_bounded_key(key), kind=kind, title=finding_family_title(label, 1, host))


def is_finding_family_key(key: str) -> bool:
    """#4557: whether a case key is the key of an OpenAEV weakness family (pure)."""
    return any(axis in key for axis in FINDING_FAMILY_AXES) and not key.startswith(
        "migrate_cryptography:pqc_readiness/"
    )


async def retitle_finding_family(db: AsyncSession, case: CtemCase) -> None:
    """#4557: count the hosts a weakness family case holds in its title (``<weakness> on <N> hosts``).

    The weakness words are the title's own (the part before its last `` on ``); the count is the
    case's open members. A changed title is carried onto the case's open decisions (#4227).
    """
    title = case.title or ""
    if " on " not in title:
        return
    from sqlalchemy import func

    await db.flush()
    count = (
        await db.execute(
            select(func.count())
            .select_from(CtemCaseIssue)
            .where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
        )
    ).scalar_one()
    count = int(count or 0)
    if count <= 1:
        return
    new = finding_family_title(title.rsplit(" on ", 1)[0], count)
    if new != title:
        case.title = new
        from app.services.ctem_decision_retitle import refresh_open_decisions

        await refresh_open_decisions(db, case.id, title, new)


def source_fix_of(evidence: dict[str, Any]) -> CaseFix | None:
    """The remediation a source reader named on its signal (#1529), else ``None``.

    The OpenCTI and OpenAEV readers record one signal per source issue with the
    remediation key the case rules group it on (``ctem_cases.remediation_of``),
    so the signals of one fix open or join one case, the case a recompute
    built before signals included.
    """
    fix = evidence.get("case_fix")
    if not isinstance(fix, dict):
        return None
    key = str(fix.get("key") or "").strip()
    kind = str(fix.get("kind") or "").strip()
    title = str(fix.get("title") or "").strip()
    if not key or not title or kind not in REMEDIATION_KINDS:
        return None
    fixed = str(fix.get("fixed_version") or "").strip()[:100] or None
    return CaseFix(
        key=_bounded_key(key),
        kind=kind,
        title=title[:COLUMN_MAX],
        fixed_version=fixed,
        fixed_versions=platform_fixes_of(fix.get("fixed_versions")),
    )


def _with_product_fixes(fix: CaseFix, evidence: dict[str, Any], runs: Iterable[str] = ()) -> CaseFix:
    """*fix* of a CVE case with the fixed version of each product its signal's ``fixes`` names (#2883).

    ``fixed_versions`` then holds ``{product: version}`` (a CVE case is never an upgrade case, so no
    inventory comparison reads it per platform), or ``{product: [version, ...]}`` for a product
    fixed on several release lines (#3954, lowest line first); ``fixed_version`` is set when every
    product has one line and they share one version. Without ``fixes`` the fix is returned unchanged.
    *runs*: see :func:`~app.services.ctem.assets.signal_facts.signal_fixes_of`.
    """
    fixes = signal_facts.signal_fixes_of(evidence, runs)
    if not fixes:
        return fix
    lines: dict[str, list[str]] = {}
    for f in fixes:
        lines.setdefault(f["product"], []).append(f["fixed_version"])
    by_product: dict[str, Any] = {p: v[0] if len(v) == 1 else v for p, v in lines.items()}
    versions = {v for vs in lines.values() for v in vs}
    fix.fixed_versions = by_product
    single = len(versions) == 1 and all(len(v) == 1 for v in lines.values())
    fix.fixed_version = next(iter(versions)) if single else None
    return fix


def merged_product_fixes(held: Any, offered: Any, runs: Iterable[str] = ()) -> dict[str, Any]:
    """The ``{product: version | [version, ...]}`` fixes of a CVE case with those a joining signal offers (#3954, pure).

    Per product, every release line either side names is kept, the higher fix of a line wins, so a
    case stored with one collapsed fix (the highest line) takes the other lines when a signal names
    them. ``{}`` when neither side holds a fix. What the case holds comes first when the products are bounded, after
    the releases of *runs*, the builds its devices run (#6721).
    """
    from app.services.ctem_fixed_version import fixes_of_product

    entries: list[dict[str, Any]] = []
    for side in (held, offered):
        for product, value in (side or {}).items() if isinstance(side, dict) else ():
            entries += [{"product": str(product), "fixed_version": v} for v in fixes_of_product(value)]
    fixes = signal_facts.signal_fixes_of({"fixes": entries}, runs)
    out: dict[str, list[str]] = {}
    for f in fixes:
        out.setdefault(f["product"], []).append(f["fixed_version"])
    return {p: v[0] if len(v) == 1 else v for p, v in out.items()}


def case_product_fixes(
    held: Any, signals: list[Any], opencti: Mapping[str, Any] | None = None, runs: Iterable[str] = ()
) -> dict[str, Any]:
    """The per-product fixes of a CVE patch case: what it holds, its signals' and OpenCTI's (#4331, pure).

    *held* is the case's ``fixed_versions``; each of *signals* offers the products its
    ``evidence.fixes`` names (#2883); *opencti* maps a CVE id to the ``{product, fixed_version}``
    entries of the Software OpenCTI says ``remediates`` it, and only the CVEs the signals name are
    read from it. Every product keeps one fix per release line (#3954), bounded by
    :data:`~app.services.ctem.assets.signal_facts.MAX_FIXED_PLATFORMS`; the products the case holds come first, so a bound never drops one, except for a
    Windows release of *runs*, the builds the devices run (#6721).
    """
    fixes = dict(held) if isinstance(held, dict) else {}
    cves: list[str] = []
    for signal in signals:
        evidence = getattr(signal, "evidence", None)
        if isinstance(evidence, dict) and signal_facts.signal_fixes_of(evidence):
            offered = _with_product_fixes(CaseFix(key="", kind="patch", title=""), evidence, runs).fixed_versions
            fixes = merged_product_fixes(fixes, offered, runs)
        if (cve := signal_facts.signal_cve(signal)) and cve not in cves:
            cves.append(cve)
    entries = [e for cve in cves for e in (opencti or {}).get(cve) or () if isinstance(e, dict)]
    if entries:
        offered = _with_product_fixes(CaseFix(key="", kind="patch", title=""), {"fixes": entries}, runs).fixed_versions
        fixes = merged_product_fixes(fixes, offered, runs)
    return fixes


def fix_count(fixes: Any) -> int:
    """How many fixes a ``{product: version | [version, ...]}`` map holds, one per product and release line (pure)."""
    from app.services.ctem_fixed_version import fixes_of_product

    return sum(len(fixes_of_product(v)) for v in fixes.values()) if isinstance(fixes, Mapping) else 0


async def builds_past_bound(db: AsyncSession, organization_id: Any, offered: int) -> list[str]:
    """#6721: the system builds the organization's devices run, read only when *offered* fixes may pass the bound."""
    if offered <= min(signal_facts.MAX_FIXED_PLATFORMS, MAX_FIX_LINES):
        return []
    from app.services.ctem_case_versions import system_builds

    return await system_builds(db, organization_id)


def fixes_change(before: Any, after: Any, *, labels: tuple[str | None, str | None] | None = None) -> tuple[str, str]:
    """The ``(before, after)`` values of a history note on a change of a case's fixes (pure).

    Both maps as JSON when they fit the column; #6721: else how many fixes each holds and how many were added,
    never a cut JSON. *labels*: the case's product label before and after, said first.
    """
    from app.services.ctem_fixed_version import fixes_of_product

    heads = [f"{label or '-'}: " for label in labels] if labels else ["", ""]
    values = [head + json.dumps(held, sort_keys=True) for head, held in zip(heads, (before, after), strict=True)]
    if all(len(v) <= COLUMN_MAX for v in values):
        return values[0], values[1]

    def pairs(held: Any) -> set[tuple[str, str]]:
        return {(str(p), f) for p, v in held.items() for f in fixes_of_product(v)}

    def said(held: Any) -> str:
        return f"{fix_count(held)} fixes on {len(held)} products"

    added = len(pairs(after) - pairs(before))
    heads = [h if len(h) <= COLUMN_MAX - 80 else f"{h[: COLUMN_MAX - 83]}...: " for h in heads]
    return heads[0] + said(before), f"{heads[1]}{said(after)}, {added} added or raised"


def platform_fixes_of(raw: Any) -> dict[str, str]:
    """``{platform: version}`` read from evidence, bounded and cleaned (#1572); ``{}`` when it holds none."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for platform, version in raw.items():
        p, v = str(platform or "").strip()[:80], str(version or "").strip()[:100]
        if p and v:
            out[p] = v
    if len(out) > signal_facts.MAX_FIXED_PLATFORMS:
        logger.info(
            "CTEM fixes: %d platforms past the %d kept",
            len(out) - signal_facts.MAX_FIXED_PLATFORMS,
            signal_facts.MAX_FIXED_PLATFORMS,
        )
    return dict(list(out.items())[: signal_facts.MAX_FIXED_PLATFORMS])


def severity_of(decision: dict[str, Any] | None) -> tuple[str | None, int | None, list[str]]:
    """Severity, SLA hours and risk scenario ids read from a scope gate decision record."""
    decision = decision or {}
    severity = decision.get("severity")
    severity = severity if severity in DEFAULT_SLA_HOURS else None
    hours = decision.get("sla_hours")
    if not isinstance(hours, int) or hours <= 0:
        hours = DEFAULT_SLA_HOURS.get(severity) if severity else None
    scope = decision.get("scope") or {}
    scenarios = [str(s.get("id")) for s in scope.get("risk_scenarios") or [] if isinstance(s, dict) and s.get("id")]
    return severity, hours, scenarios


_SEVERITY_RANK = {"P1": 0, "P2": 1, "P3": 2}


def severity_rank(severity: str | None) -> int:
    """0 for P1 (most urgent) to 2 for P3; 9 for no severity."""
    return _SEVERITY_RANK.get(severity or "", 9)


def case_data(case: CtemCase) -> dict[str, Any]:
    """The payload of a case event: the case id and its routing, nothing else (#933).

    Severity, SLA, owner, risk scenarios, the signal and the validation stay on
    the case, read with ``get_ctem_case`` under the run's own view. The event
    reaches only subscribers whose run-as user sees the case
    (``platform_events.can_read_object``). A resolved case also carries its
    ``resolution_kind`` (#3979), so a subscriber filters on how it closed.
    """
    data: dict[str, Any] = {
        "case_id": str(case.id),
        "vertical": case.vertical,
        "state": case.state,
        "trigger_path": case.trigger_path,
        "object_type": "ctem_case",
        "object_id": str(case.id),
        "participant_agent_ids": [],
    }
    if case.state == "resolved":
        data["resolution_kind"] = getattr(case, "resolution_kind", None)
    return data


def opened_data(case: CtemCase) -> dict[str, Any]:
    """The payload of ``ctem_case.opened``: :func:`case_data` dated at the case's creation.

    The event is raised after the writer's commit, which can come long after the case was
    written (a long source read, the scheduled backfill): ``occurred_at`` stays the creation time
    (ctem-case-opened-event-backfill-delay), the dispatch time is the run's own ``triggered_at``.
    """
    created = rules.as_utc(getattr(case, "created_at", None)) or rules.as_utc(getattr(case, "state_since", None))
    data = case_data(case)
    if created is not None:
        data["occurred_at"] = created.isoformat()
    return data


def _event_id(name: str, case: CtemCase, marker: str) -> str:
    digest = hashlib.sha256(f"{name}\n{case.id}\n{marker}".encode()).hexdigest()[:32]
    return f"ctem-case-{digest}"


#: The stable event id of a case event, shared with the case store (``ctem_cases_store``).
case_event_id = _event_id


def _event(case_id: uuid.UUID, actor: str, kind: str, at: datetime, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case_id, actor=actor, kind=kind, at=at, **kw)


def queue_retargeted(
    events: PendingEvents | None, case: CtemCase, *, old: str | None, new: str | None, flagged: list[Any]
) -> bool:
    """Queue ``ctem_case.retargeted`` when a retarget flagged open decisions of *case* (#3882); whether queued.

    The flag alone (#3484) left the stale decision open until someone noticed: the event starts the
    case's run, which cancels each flagged decision and files it again for *new*. No flagged
    decision, no event; the id is one per case and new version, so a replayed retarget raises none.
    """
    if events is None or not flagged or not new:
        return False
    data = case_data(case)
    data["from_version"] = old or None
    data["to_version"] = new
    data["decision_ids"] = sorted(str(getattr(item, "id", "")) for item in flagged if getattr(item, "id", None))
    events.add(CASE_RETARGETED, data, _event_id(CASE_RETARGETED, case, new))
    return True


def recent_loop_request(
    history: list[Any], now: datetime, *, window: timedelta = LOOP_REQUEST_WINDOW
) -> datetime | None:
    """When the newest ``loop_requested`` row of *history* was written, if within *window* of *now*."""
    newest: datetime | None = None
    for event in history:
        if getattr(event, "kind", None) != LOOP_REQUESTED:
            continue
        at = rules.as_utc(getattr(event, "at", None))
        if at is not None and (newest is None or at > newest):
            newest = at
    if newest is None or now - newest >= window:
        return None
    return newest


def request_loop(
    db: AsyncSession,
    events: PendingEvents | None,
    case: CtemCase,
    *,
    actor: str,
    reason: str,
    history: list[Any],
    now: datetime,
    window: timedelta = LOOP_REQUEST_WINDOW,
) -> bool:
    """Ask the loop to run again on one open *case* (#4353); whether asked.

    A state change alone raises no event, and a case whose remediation decision a person keeps
    open is never raised ``stalled``: an approved re-scope had no way to start the loop. This
    writes one ``loop_requested`` row (actor, reason) and queues ``ctem_case.rescope_requested``,
    raised by the caller's ``publish_pending`` after its commit. A second ask within
    *window* (a retry, a double click) writes and raises nothing. The caller
    has checked the case is open and readable by *actor*.
    """
    if recent_loop_request(history, now, window=window) is not None:
        return False
    text = " ".join((reason or "").split())[:2000]
    db.add(_event(case.id, actor, LOOP_REQUESTED, now, reason=text or None))
    if events is not None:
        data = case_data(case)
        data["requested_by"] = actor
        events.add(CASE_RESCOPE_REQUESTED, data, _event_id(CASE_RESCOPE_REQUESTED, case, now.isoformat()))
    return True


def queue_owner_changed(
    events: PendingEvents | None,
    case: CtemCase,
    *,
    from_owner: str | None,
    to_owner: str | None,
    owner_kind: str,
    at: datetime,
    owner_fleet: str | None = None,
    from_team: str | None = None,
    to_team: str | None = None,
) -> bool:
    """Queue ``ctem_case.owner_changed`` for *case* (#4053); whether queued.

    Nothing when *events* is None or the owner and its team are written unchanged. The id is one
    per case, kind, change and time, so a replayed publish of the same write is one delivery.
    *owner_fleet* stamps the new owning fleet of a fleet switch (a person change is stamped
    with the case's current fleet at publish, ``ctem_case_routing.stamp_owners``). A person change
    carries ``from_team`` / ``to_team`` (#5246): the platform group owning the case before and after;
    a team owner has no person (#5271), so ``from_owner`` / ``to_owner`` are then ``None``.
    """
    same_team = (from_team or None) == (to_team or None)
    if events is None or ((from_owner or None) == (to_owner or None) and same_team):
        return False
    data = case_data(case)
    data["from_owner"] = from_owner or None
    data["to_owner"] = to_owner or None
    data["owner_kind"] = owner_kind
    if owner_kind == OWNER_KIND_PERSON:
        data["from_team"] = from_team or None
        data["to_team"] = to_team or None
    if owner_fleet:
        data["owner_fleet"] = owner_fleet
    marker = f"{owner_kind}\n{from_owner or ''}\n{to_owner or ''}\n{at.isoformat()}"
    if not same_team:
        marker += f"\n{from_team or ''}\n{to_team or ''}"
    events.add(CASE_OWNER_CHANGED, data, _event_id(CASE_OWNER_CHANGED, case, marker))
    return True


def _is_postgres(db: AsyncSession) -> bool:
    """Whether *db* runs on PostgreSQL, the only database the advisory locks exist on."""
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return False
    try:
        return bool(get_bind().dialect.name == "postgresql")
    except Exception:  # a session with no bind: nothing to serialise against
        return False


async def hold_key_lock(db: AsyncSession, organization_id: uuid.UUID, vertical: str, key: str) -> None:
    """Take the transaction-scoped advisory lock of one case key (#2558), PostgreSQL only.

    Two transactions that open the case of one fix (a listener delivery, a drain pass, a source
    recompute) meet here: the second waits for the first's commit, then finds its case and joins
    it, so one fix never opens two cases. Released at the commit or the rollback.
    """
    if not _is_postgres(db):
        return
    from sqlalchemy import text

    lock = f"ctem-case-key:{organization_id}:{vertical}:{canonical_key(key)}"
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": lock})


#: #6221: the open cases of each organization and vertical, read once per decision pass (:func:`open_cases_per_pass`).
#: ``None`` outside a pass: every read goes to the database, as before.
_PASS_OPEN_CASES: ContextVar[dict[tuple[uuid.UUID, str], list[CtemCase]] | None] = ContextVar(
    "ctem_pass_open_cases", default=None
)


@contextmanager
def open_cases_per_pass() -> Iterator[None]:
    """#6221: inside the block, the open cases of an organization and vertical are read once.

    The new-signal recheck joined every held row to its covering case (:func:`join_held_signal`) with one
    read of every open case of the organization per row (0.15-0.25 s a row on ctem.one, 19 Dec 2026). A pass
    now reads them once; a case this pass opens is added (:func:`open_from_signal`) and a join's key change
    is on the same object, so the next row sees both. A row whose savepoint rolled back drops the read
    (:func:`forget_pass_open_cases`): its objects may be expired and are read again, never lazily.
    """
    token = _PASS_OPEN_CASES.set({})
    try:
        yield
    finally:
        _PASS_OPEN_CASES.reset(token)


def forget_pass_open_cases() -> None:
    """#6221: drop the open cases this pass holds (a savepoint rolled back); the next row reads them again."""
    held = _PASS_OPEN_CASES.get()
    if held is not None:
        held.clear()


def _forget_open_cases(organization_id: uuid.UUID, vertical: str) -> None:
    """#6221: drop the pass's read of one organization's open cases; its next :func:`_open_cases` reads them fresh."""
    held = _PASS_OPEN_CASES.get()
    if held is not None:
        held.pop((organization_id, vertical), None)


def _remember_open_case(case: CtemCase) -> None:
    """#6221: a case opened inside a pass joins the open cases the pass holds for its organization."""
    held = _PASS_OPEN_CASES.get()
    if held is None:
        return
    rows = held.get((case.organization_id, case.vertical))
    if rows is not None and all(row is not case for row in rows):
        rows.append(case)


async def _open_cases(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> list[CtemCase]:
    held = _PASS_OPEN_CASES.get()
    if held is not None and (organization_id, vertical) in held:
        # A case this pass moved out of the open states (a resolve, a merge) is no longer joinable.
        return [case for case in held[(organization_id, vertical)] if case.state in OPEN_STATES]
    rows = list(
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    # A demo case (#3475) takes no signal and no loop step.
                    CtemCase.demo.is_(False),
                )
                # #7243: a case this session loaded earlier shows the keys it holds now, not the ones it had then.
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if held is not None:
        held[(organization_id, vertical)] = rows
    return list(rows)


async def _add_keys(db: AsyncSession, case: CtemCase, *keys: str) -> bool:
    """Add *keys* to an open *case*, to the keys its row holds now, read again under its lock (#7243).

    ``keys`` is written back whole, so a copy read before another transaction committed (a merge, a pass that
    holds its open cases) would erase what that one added. False when the case was merged away or closed
    meanwhile: nothing was written, and the pass reads its open cases again.
    """
    held = await locked_case(db, case.id)
    if held is None or held.state not in OPEN_STATES:
        _forget_open_cases(case.organization_id, case.vertical)
        return False
    missing = [k for k in dict.fromkeys(keys) if k not in (held.keys or [])]
    if missing:
        held.keys = [*(held.keys or []), *missing]
    return True


async def _open_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, key: str, aliases: tuple[str, ...] = ()
) -> CtemCase | None:
    rows = await _open_cases(db, organization_id, vertical)
    for case in rows:
        if key in join_keys(case):
            return case
    # #2558: the same CVE under another spelling (its STIX id, a name) joins the open case and adds the key.
    wanted = {canonical_key(key), *aliases}
    for case in rows:
        if any(k in wanted or canonical_key(k) in wanted for k in join_keys(case)):
            if not await _add_keys(db, case, key):  # its keys are on another case now, or on none
                return await _open_case_for_key(db, organization_id, vertical, key, aliases)
            return case
    # The same fix of the same product under another spelling (vendor present or absent, label case)
    # joins the open case and adds its key there, so one fix never holds two SLAs (#2037).
    for case in rows:
        if any(rules.same_product_key(key, k) for k in join_keys(case)):
            if not await _add_keys(db, case, key):
                return await _open_case_for_key(db, organization_id, vertical, key, aliases)
            return case
    return None


async def _open_case_for_family(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    fix: CaseFix,
    *,
    now: datetime,
    events: PendingEvents | None = None,
) -> CtemCase | None:
    """The open upgrade case of *fix*'s repository and package under another fixed version, joined (#3197).

    Two dependency alerts on one package of one repository that name different patched
    versions are one fix: upgrading to the higher version fixes both. The case keeps every
    key it receives, and its ``fixed_version`` and title move to the highest comparable
    version (never lowered; a version that cannot be compared leaves them as they are).
    ``None`` when *fix* has no family or no open case holds a key of it. A retarget that flags open
    decisions queues ``ctem_case.retargeted`` on *events* (#3882).
    """
    if not fix.family:
        return None
    from app.services.ctem_fixed_version import compare_versions, parse_version

    # The oldest open case of the family is joined, so duplicates opened before #3197 resolve the same way on every pass.
    candidates = sorted(
        await _open_cases(db, organization_id, vertical),
        key=lambda c: rules.as_utc(getattr(c, "created_at", None)) or datetime.max.replace(tzinfo=UTC),
    )
    for case in candidates:
        if case.remediation_kind != "upgrade" or not any(k.startswith(fix.family) for k in case.keys or []):
            continue
        if fix.key not in (case.keys or []) and not await _add_keys(db, case, fix.key):
            return await _open_case_for_family(db, organization_id, vertical, fix, now=now, events=events)
        held, offered = case.fixed_version or "", fix.fixed_version or ""
        higher = compare_versions(offered, held)
        if higher is None:
            # Only a readable version replaces an unreadable one; an unreadable offer never moves the target.
            higher = 1 if parse_version(offered) is not None and parse_version(held) is None else 0
        if higher > 0:
            case.fixed_version = offered
            case.title = fix.title
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "retargeted",
                    now,
                    from_value=held[:COLUMN_MAX] or None,
                    to_value=fix.key[:COLUMN_MAX],
                    reason="a higher fixed version of the same package in the same repository (#3197)",
                )
            )
            # Its open decisions were filed for the old target: each says so and is marked stale (#3484).
            from app.services.ctem_decision_retarget import flag_open_decisions

            flagged = await flag_open_decisions(db, case, old=held or None, new=offered, now=now)
            # The flag asks for a refile; the event starts the run that does it (#3882).
            queue_retargeted(events, case, old=held or None, new=offered, flagged=flagged)
        return case
    return None


def _case_products(case: Any) -> set[str]:
    """The folded product names an upgrade case stands for: its label, and each upgrade key's product (#2700)."""
    names = {fold(getattr(case, "product_label", None))}
    for key in case.keys or []:
        parts = rules.upgrade_key_parts(key)
        if parts is not None:
            vendor, product, _version = parts
            names.add(product)
            if vendor != "-" and not product.startswith(vendor + " "):
                names.add(f"{vendor} {product}")
    return {n for n in names if n}


def _same_product(left: str, right: str) -> bool:
    """Whether two folded product names name one product, one behind its publisher (``chrome``, ``google chrome``)."""
    from app.services.ctem_case_versions import product_keys

    return left == right or left in product_keys(right) or right in product_keys(left)


async def _exposure_case(db: AsyncSession, signal: CtemSignal, vertical: str) -> CtemCase | None:
    """The open case that already holds the exposure a manual signal reports, else ``None`` (#2700).

    A patch case of the signal's CVE holds it; so does an upgrade case of one of the signal's
    products (the version it upgrades to set aside) whose running assets include every asset the
    signal names. A signal that names no CVE and no product, or an asset no such case runs on,
    finds none and opens its own case, as before.
    """
    cve, products, assets = signal_exposure(signal)
    if not cve and not products:
        return None
    rows = await _open_cases(db, signal.organization_id, vertical)
    if cve:
        patch = f"patch:vulnerability/{cve.lower()}"
        for case in rows:
            if any(canonical_key(k) == patch for k in case.keys or []):
                return case
    if not products:
        return None
    from app.services.ctem.assets.signal_assets import asset_names
    from app.services.ctem_case_versions import running_asset_names

    wanted = set(assets) | set(asset_names(signal))
    for case in rows:
        if case.remediation_kind != "upgrade":
            continue
        held = _case_products(case)
        if not any(_same_product(p, h) for p in products for h in held):
            continue
        if wanted and not wanted <= {fold(n) for n in await running_asset_names(db, case)}:
            continue
        return case
    return None


#: #6328: why a signal did not join the upgrade case of its fix: none of its assets runs the case's product.
UPGRADE_ASSET_NOT_RUNNING_CODE = "upgrade_asset_not_running_product"


def signal_member_assets(signal: Any) -> list[str]:
    """The folded inventory assets *signal* would bring to a case (#6328, pure).

    The assets its gate decision proved (:func:`ctem_primary_assets.decision_assets`, a name-only hop
    left out) and the assets its evidence names.
    """
    from app.services.ctem_primary_assets import decision_assets

    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    names = [*decision_assets(getattr(signal, "decision", None)), *signal_facts.evidence_values(evidence, _ASSET_KEYS)]
    return list(dict.fromkeys(fold(n) for n in names if fold(n)))


async def upgrade_join_refused(db: AsyncSession, signal: Any, case: Any) -> bool:
    """Whether *signal* must not join the upgrade *case* its fix key found (#6328).

    An ``upgrade:<vendor>/<product>`` case is one product's upgrade: a signal joins it only when one of
    its assets (:func:`signal_member_assets`) runs that product, as the inventory reads it
    (``ctem_case_versions.running_asset_names``: software rows or the OS family). A CVE shared with
    another product (a hardware SKU, a repository reached by a name match) never makes a member alone.
    Doubt never refuses: a case that is not an upgrade case, a dependency signal (a package in a
    repository: Dependabot, Aikido, a language package CVE, whose asset is the repository the inventory
    lists no software row for), a signal that names no asset, or a case whose running assets cannot be
    read (no product label, inventory unreadable) joins as before.
    """
    if getattr(case, "remediation_kind", None) != "upgrade" or _dependency_signal(signal):
        return False
    if not signal_member_assets(signal):
        return False
    from app.services.ctem_case_versions import running_asset_names

    return runs_none_of(signal, await running_asset_names(db, case))


def reached_assets(signal: Any) -> list[str]:
    """Every folded asset a chain hop of *signal*'s decision reached, proven or not (#6328, pure).

    A one-word ``name`` match (``cc`` inside ``siemens desigo_cc 10.0``) is among them: it is how a
    member joined an upgrade case before #6329, and what the boot repair reads to move it out.
    """
    decision = getattr(signal, "decision", None)
    if not isinstance(decision, dict):
        return []
    raw_reconcile, raw_scope = decision.get("reconcile"), decision.get("scope")
    reconcile: dict[str, Any] = raw_reconcile if isinstance(raw_reconcile, dict) else {}
    scope: dict[str, Any] = raw_scope if isinstance(raw_scope, dict) else {}
    reached, sources = reconcile.get("primary_assets"), scope.get("sources")
    hops: list[Any] = list(reached) if isinstance(reached, list) else []
    for entry in sources if isinstance(sources, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("chain"), list):
            hops += entry["chain"]
    names = [hop.get("asset") for hop in hops if isinstance(hop, dict) and isinstance(hop.get("asset"), str)]
    return list(dict.fromkeys(fold(n) for n in names if fold(n)))


def runs_none_of(signal: Any, running: Any, *, reached: bool = False) -> bool:
    """Whether none of *signal*'s assets is among *running*, the assets running an upgrade case's product (#6328, pure).

    The assets are :func:`signal_member_assets`; with *reached*, a signal that has none is read by its
    :func:`reached_assets` (the boot repair of the members joined before #6329). False on doubt: a
    dependency signal, a signal that names no asset, or no running asset read.
    """
    if _dependency_signal(signal):
        return False
    assets = signal_member_assets(signal) or (reached_assets(signal) if reached else [])
    folded = {fold(n) for n in running or ()} - {""}
    if not assets or not folded:
        return False
    return not any(a in folded for a in assets)


def _dependency_signal(signal: Any) -> bool:
    """Whether *signal* reports a package of a repository rather than a product an asset runs (#6328, pure)."""
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    fix = evidence.get("case_fix")
    if isinstance(fix, dict) and fix.get("language_package"):
        return True
    return any(str(evidence.get(k) or "").strip() for k in ("affected_package", "repository"))


def park_not_running(signal: Any, case: Any) -> None:
    """Keep *signal* out of the upgrade *case* none of its assets runs, to validate with the reason (#6328)."""
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    held_key = str((getattr(case, "keys", None) or [""])[0])[:COLUMN_MAX]
    signal.state = "to_validate"
    signal.decision = {
        **decision,
        "outcome": "review",
        "state": "to_validate",
        "reason": f"none of the signal's assets runs the product of the open upgrade case {held_key}"[:COLUMN_MAX],
        "reason_code": UPGRADE_ASSET_NOT_RUNNING_CODE,
        "reason_params": {"case_key": held_key, "case_id": str(getattr(case, "id", "") or "")},
    }


async def open_from_signal(
    db: AsyncSession,
    signal: CtemSignal,
    *,
    vertical: str = "cyber",
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase | None:
    """Open (or join) the case of a confirmed, in-scope signal; ``None`` when the signal opens none.

    While an administrator paused case opening for *vertical* (#1951) it opens and joins nothing:
    the signal stays confirmed with ``case_id`` null. The switch is read here, fresh, whatever the
    caller checked before (#2536): the single choke point no automatic path can pass.

    A signal that already names a case opens none, unless a rollback closed its member there (#7277): it joins that
    case again while another member keeps it open, and leaves it for a new one once it is closed.

    The caller commits, then calls :func:`publish_pending` with *events*.
    """
    decision = signal.decision or {}
    if signal.state != "confirmed" or decision.get("outcome") != "case":
        return None
    if signal.case_id is not None and not await db.scalar(
        select(member_closed_by_rollback()).where(CtemSignal.id == signal.id)
    ):
        return None
    from app.services import ctem_case_opening as case_opening

    if not await case_opening.is_on(db, vertical):
        return None
    now = now or datetime.now(UTC)
    # #4026: a drift on a host the inventory declares by now opens no case; the signal is discarded.
    from app.services.ctem_case_drift_declared import drop_if_declared

    if await drop_if_declared(db, signal, now=now):
        return None
    fix = fix_of(signal)
    if nothing_to_upgrade(signal, fix):
        # #2047: no CVE, no affected range, no fixed version: a vendor fix made service-side leaves nothing to
        # install, so no upgrade case opens; the signal is kept and parked for a person to validate.
        signal.state = "to_validate"
        signal.decision = {**decision, "outcome": "review", "state": "to_validate", "reason": NOTHING_TO_UPGRADE}
        return None
    severity, hours, scenarios = severity_of(decision)
    if fix.key.startswith("migrate_cryptography:pqc_readiness/"):
        # #3939: a readiness case is high on a classical-only key exchange or TLS below 1.2, medium on certificate debt.
        from app.services import ctem_pqc_readiness

        severity = ctem_pqc_readiness.case_severity(signal.evidence, severity)
    # #2558: the lookup and the insert under the key's lock, so two openings of one fix meet.
    if fix.family:
        # #3197: two fixed versions of one package in one repository meet on the family's lock first.
        await hold_key_lock(db, signal.organization_id, vertical, fix.family)
    await hold_key_lock(db, signal.organization_id, vertical, fix.key)
    # #6221: the lookup that decides between joining and opening reads the open cases fresh, under the key lock,
    # never the per-pass read of :func:`open_cases_per_pass`: a case another worker opened since must be joined.
    _forget_open_cases(signal.organization_id, vertical)
    # #5935: a device a person accepted as a risk for this CVE or fix joins no case while the acceptance
    # holds: the sighting goes on the accepted case, so no open case counts it and no card names it again. A signal
    # that names a device no acceptance covers goes on (#6703).
    from app.services.ctem_accepted_device import hold_on_accepted

    if await hold_on_accepted(db, signal, fix, vertical=vertical, now=now) is not None:
        return None
    case = await locked_case(db, signal.case_id) if signal.case_id is not None else None
    if case is not None and case.state not in OPEN_STATES:
        signal.case_id = case = None
    while case is None or case.id != signal.case_id:
        case = await _open_case_for_key(db, signal.organization_id, vertical, fix.key, fix.aliases)
        if case is not None and await upgrade_join_refused(db, signal, case):
            # #6328: an upgrade case is joined only by a signal whose assets run its product.
            park_not_running(signal, case)
            return None
        # #5572: the fix a single-CVE device signal names stays on its case, so the next CVE of that fix joins it.
        # #7243: added before the join writes anything, so a case merged away or closed meanwhile is looked up again.
        extra = [k for k in fix.extra_keys if case is not None and k not in (case.keys or [])]
        if case is None or not extra or await _add_keys(db, case, *extra):
            break
    if case is None and fix.family:
        case = await _open_case_for_family(db, signal.organization_id, vertical, fix, now=now, events=events)
    if case is None and hold_unjoined_hits(signal):
        # #5178: PIR desk hits join their threat's open case; they never open one of their own.
        return None
    if case is None and fix.kind == "manual":
        # #2700: an exposure an open patch or upgrade case already holds joins that case, its key added there.
        case = await _exposure_case(db, signal, vertical)
        while case is not None and fix.key not in (case.keys or []) and not await _add_keys(db, case, fix.key):
            case = await _exposure_case(db, signal, vertical)
    if case is None:
        # #6400: a blind spot or control decay keyed on its device alone, whose primary asset or asset group an open
        # restore_control or restore_coverage case already works, joins that case (no case opens, no Loop run). A key
        # match came first; a signal whose key names its cause, control or fix goes to that fix's case (#6828).
        from app.services.ctem_scoped_join import scoped_case, scoped_path

        if scoped_path(signal):
            case = await scoped_case(db, signal, await _open_cases(db, signal.organization_id, vertical))
    if case is None:
        # #5618: a passive sighting with no new fact on the key of a resolved case opens nothing: watchlist,
        # the sighting recorded on the resolved case, no gate and no SLA.
        from app.services.ctem_resolved_sighting import hold_on_resolved

        keys = (fix.key, canonical_key(fix.key), *fix.aliases)
        if await hold_on_resolved(db, signal, vertical=vertical, keys=keys, now=now) is not None:
            return None
        # #5902: a signal with no new fact on a key scoping settled below the relevance bar (newest resolved
        # case not_relevant with a not-relevant record) opens nothing either, active or passive. A device signal
        # naming several CVEs is held only when each of them is settled (#6438).
        from app.services.ctem_settled_relevance import hold_on_settled

        if await hold_on_settled(db, signal, vertical=vertical, keys=keys, now=now) is not None:
            return None
        # #5961: a signal with no new fact (no KEV, PIR, proof, score rise or new fixed version) on a key whose
        # newest resolved case a person closed by decision opens nothing either, active or passive, while it names
        # only the devices decided (#6703).
        from app.services.ctem_decided_hold import hold_on_decided

        if await hold_on_decided(db, signal, vertical=vertical, keys=keys, now=now) is not None:
            return None
    if case is None and not await case_opening.take_opening_token(vertical):
        # #2570: the per-minute opening budget of the vertical is spent: the signal stays confirmed
        # with no case and opens on a next pass (the paced pass of the autonomous tick, the sweep).
        return None
    created = case is None
    if case is None:
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=signal.organization_id,
            vertical=vertical,
            title=fix.title,
            remediation_kind=fix.kind if fix.kind in REMEDIATION_KINDS else "manual",
            keys=list(dict.fromkeys((fix.key, *fix.extra_keys))),
            pinned_issues=[],
            state="new",
            state_since=now,
            trigger_path=signal.trigger_path,
            risk_scenario_ids=scenarios,
            severity=severity,
            sla_due_at=now + timedelta(hours=hours) if hours else None,
            due_at=now + timedelta(hours=hours) if hours else None,
            tickets=[],
            validations=[],
            validation_plan=signal.trigger_path in ("proven_exploitable", "mitigation_regression")
            or fix.kind in RETEST_REMEDIATIONS,
            fixed_version=fix.fixed_version,
            fixed_versions=dict(fix.fixed_versions),
            # #4331: a patch case whose fix map names several products names them all.
            product_label=products_label(fix.fixed_versions, _product_label(signal))
            if fix.kind == "patch"
            else _product_label(signal),
            created_at=now,
        )
        db.add(case)
        await db.flush()
        _remember_open_case(case)
        db.add(_event(case.id, SYSTEM_ACTOR, "created", now, to_value=fix.key, reason=f"signal {signal.id}"))
        # #2560: the majority asset group's owner, else a primary asset's, the default, the CTEM decider;
        # never the device user. The reason and the contributors go on the owner event.
        from app.services import ctem_case_owner

        route = await ctem_case_owner.route_for_signal(db, signal, case)
        if not route.empty:
            # One owner (#5271): a person, or a platform group owning the case as a team (#2577), never both.
            case.owner_user_id = route.owner
            case.owner_group_id = route.team_id
            db.add(ctem_case_owner.owner_event(case.id, route, now=now, actor=SYSTEM_ACTOR))
    else:
        # A second signal on the same fix: the most urgent severity and the earliest SLA win.
        urgency = case_due.urgency_of(case)
        if severity and (case.severity is None or _SEVERITY_RANK[severity] < _SEVERITY_RANK.get(case.severity, 9)):
            case.severity = severity
        if hours:
            due = now + timedelta(hours=hours)
            current = rules.as_utc(case.sla_due_at)
            if current is None or current > due:
                case_due.move_sla(case, due)
        if (moved := case_due.moved_event(case, urgency, now)) is not None:
            db.add(moved)
        case.risk_scenario_ids = sorted(set(case.risk_scenario_ids or []) | set(scenarios))
        if not case.product_label:  # #2755: a case opened without its product takes the one a joining signal names
            case.product_label = _product_label(signal)
        elif (weighted := cve_evidence_product(signal)) and _replaces_label(case, weighted):
            # #3949: a label set from one unverified relation gives way to the product the CVE's evidence
            # resolved in inventory, so the label, the title and the fix map name one product.
            case.product_label = weighted[:200]
        # #2883: the per-product fixes a joining CVE signal names; an upgrade case keeps its per-platform map.
        if case.remediation_kind != "upgrade" and not case.fixed_versions and fix.fixed_versions:
            case.fixed_versions = dict(fix.fixed_versions)
            case.fixed_version = case.fixed_version or fix.fixed_version
        elif case.remediation_kind == "patch" and case.fixed_versions and fix.fixed_versions:
            # #3954: a joining signal naming more release lines widens the case's fixes, one per line;
            # #4331: a product it names that the case lacks is added with its own fix.
            merged = merged_product_fixes(case.fixed_versions, fix.fixed_versions)
            if merged != dict(case.fixed_versions):
                case.fixed_versions = merged
                if not shares_one_fix(merged):
                    case.fixed_version = None
                case.product_label = products_label(merged, case.product_label)
    folded = await _link(db, signal, case, vertical=vertical, events=events, now=now, created=created)
    if not created and not folded:
        await flag_decisions_on_join(db, signal, case, events=events, now=now)
    if not created and fix.key.startswith(FIRST_MEASUREMENT_PREFIX):
        # #3202: the roll-up title counts the assets the joining signal adds.
        await retitle_first_measurement(db, case)
    elif not created and is_finding_family_key(fix.key):
        # #4557: a weakness family case counts the hosts the joining signal adds.
        await retitle_finding_family(db, case)
    elif not created and _cause_of_key(case.keys or []) is None:
        # #5640: a CVE patch case names its CVEs and the device count the joining signal adds.
        # #6683: any other title that ends with a device count follows it.
        from app.services.ctem_case_title_count import follow_devices

        await follow_devices(db, case, now=now)
    if not created:
        # #5587, #6497: a cause roll-up counts its devices; a newer reading of one replaces the earlier member.
        # #6682: a signal of another kind that joins it changes the count and the words too.
        await settle_coverage_case(db, case, now=now)
    if created and await _resolved_on_inventory(db, case, events=events, now=now):
        return case
    if created and events is not None:
        events.add(CASE_OPENED, opened_data(case), _event_id(CASE_OPENED, case, "open"))
    return case


async def _resolved_on_inventory(
    db: AsyncSession, case: CtemCase, *, events: PendingEvents | None, now: datetime
) -> bool:
    """Resolve a new upgrade case the inventory already shows fixed on every asset, before the loop starts.

    The installed versions are read when the case opens, not after the review: a
    case whose every asset runs the fixed version or later is not affected, so it
    closes on that deterministic check (``fixed``, with the inventory as evidence)
    and raises ``ctem_case.resolved`` instead of ``ctem_case.opened``. No threat
    package is drafted and no gate reaches a person. An unknown or uncomparable
    version, a platform without its fix, or a case that needs its validation
    proof keeps the case open (doubt moves forward, #1606).
    """
    if case.remediation_kind != "upgrade" or not case.fixed_version or case.validation_plan:
        return False
    from app.services import ctem_case_versions as case_versions

    running = await case_versions.for_case(db, case)
    if not case_versions.all_on_fixed(running):
        return False
    assets = int((running or {}).get("assets_on_fixed") or 0)
    evidence = f"{rules.FIXED_IN_INVENTORY}: {assets} asset(s) on {case.fixed_version} or later"
    db.add(_transition(case, "resolved", now, reason="not affected at opening", evidence=evidence[:500]))
    case.resolution_kind = "fixed"
    from app.services.ctem_cases_store import cancel_on_close

    # A case closed by the loop waits on nobody (#3337); a case resolved at opening rarely has any work yet.
    await cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
    if events is not None:
        events.add(CASE_RESOLVED, case_data(case), _event_id(CASE_RESOLVED, case, "open"))
        events.frame(case, "state", now)
    return True


async def join_case(
    db: AsyncSession,
    signal: CtemSignal,
    case: CtemCase,
    *,
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> bool:
    """Join a confirmed, in-scope signal to the case that already holds its fix, whatever the case's state (#1529).

    A source reader's signal about an issue a case already groups joins that
    case instead of opening a second one; ``False`` when the signal opens no case,
    while case opening is paused for the case's vertical (#2536), and when *case* is
    accepted as a risk for other flaws (#6726).
    """
    decision = signal.decision or {}
    if signal.state != "confirmed" or decision.get("outcome") != "case" or signal.case_id is not None:
        return False
    from app.services import ctem_case_opening as case_opening

    if not await case_opening.is_on(db, case.vertical):
        return False
    at = now or datetime.now(UTC)
    if case.state == "accepted_risk":
        from app.services.ctem_accepted_risks import takes

        # #6726: an accepted case takes no flaw its entry does not cover.
        if not await takes(db, case, signal, now=at):
            return False
    if not await _link(db, signal, case, vertical=case.vertical, events=events, now=at, created=False):
        await flag_decisions_on_join(db, signal, case, events=events, now=at)
    return True


#: #4840: the watchlist reasons an open case that already covers the fix overrides: admission thresholds
#: decide whether a fix deserves a case, not whether a CVE belongs to a case that is already open.
ADMISSION_HOLD_CODES: frozenset[str] = frozenset({"score_missing", "score_below_policy", "dev_dependency"})
#: #4840: the ``reason_code`` of a held signal that joined the open case covering its fix.
JOINED_OPEN_CASE_CODE = "joined_open_case"
#: #5618: the ``reason_code`` of a passive sighting with no new fact on the key of a resolved case.
RESOLVED_NO_NEW_FACT_CODE = "resolved_no_new_fact"
#: #5902: the ``reason_code`` of a signal with no new fact on a key settled below the relevance bar.
SETTLED_NOT_RELEVANT_CODE = "settled_not_relevant"
#: #6685: held on devices a case closed as not relevant already covered, its score not settled.
NOT_RELEVANT_SAME_DEVICES_CODE = "not_relevant_same_devices"
#: #6685: several CVEs, some held on a settled score and the others on the devices already covered.
NOT_RELEVANT_SEVERAL_CODE = "not_relevant_several_cases"
#: #5961: the ``reason_code`` of a member's signal with no new fact on a key a person closed by decision.
DECIDED_NO_NEW_FACT_CODE = "decided_no_new_fact"
#: #6703: the same for a flaw or its fix, held on the devices the closed case covered.
DECIDED_SAME_DEVICES_CODE = "decided_same_devices"


def cve_case_keys(signal: Any) -> set[str]:
    """The ``patch:vulnerability/<cve>`` keys of the CVEs *signal* names, canonical (#5760, pure).

    Read from its fix key and its evidence and subject (:func:`signal_cves`).
    """
    fix_key = str(getattr(fix_of(signal), "key", "") or "")
    cves = [*signal_cves(signal), *(m.group(0).upper() for m in CVE_ID.finditer(fix_key))]
    return {canonical_key(f"patch:vulnerability/{cve}") for cve in cves}


def _covers_cve(case: CtemCase, wanted: set[str]) -> bool:
    """Whether *case* is an open patch case keyed on one of the CVE keys *wanted* (#5760, pure)."""
    if case.remediation_kind != "patch" or not wanted:
        return False
    return any(canonical_key(k) in wanted for k in case.keys or [] if k.startswith("patch:vulnerability/"))


def _found_on(signal: Any) -> str:
    evidence = getattr(signal, "evidence", None)
    return str(evidence.get("found_on_case") or "").strip() if isinstance(evidence, dict) else ""


async def covering_case(db: AsyncSession, signal: CtemSignal, *, vertical: str = "cyber") -> CtemCase | None:
    """The open case that already covers *signal*'s fix, ``None`` when none does (#4840, #5760).

    An upgrade case holds the fix's key, one of its aliases, or a key of its family (the same package
    in the same repository, #3197), and its target ``fixed_version`` is at or above the version the
    signal needs: upgrading to the case's target fixes the signal too. A version that cannot be
    compared never matches (doubt opens nothing).

    #5760: a patch case keyed ``patch:vulnerability/<cve>`` covers any signal naming that CVE (its
    fix key or its CVEs), whatever ``fixed_version`` holds: a CVE case is one remediation for every
    device it names. The case a side finding was found on (``evidence.found_on_case``) wins when it
    is such a case. Reads only; the caller joins.
    """
    cases = await _open_cases(db, signal.organization_id, vertical)
    cve_keys = cve_case_keys(signal)
    if cve_keys:
        found_on = _found_on(signal)
        covering = [c for c in cases if _covers_cve(c, cve_keys)]
        for case in covering:
            if found_on and str(case.id) == found_on:
                return case
        if covering:
            return covering[0]
    fix = fix_of(signal)
    if fix.kind != "upgrade" or not fix.fixed_version:
        return None
    from app.services.ctem_fixed_version import compare_versions

    wanted = {fix.key, canonical_key(fix.key), *fix.aliases}
    for case in cases:
        if case.remediation_kind != "upgrade" or not case.fixed_version:
            continue
        keys = case.keys or []
        same = any(k in wanted or canonical_key(k) in wanted for k in keys)
        if not same and not (fix.family and any(k.startswith(fix.family) for k in keys)):
            continue
        if compare_versions(fix.fixed_version, case.fixed_version) in (-1, 0):
            return case
    return None


async def join_held_signal(
    db: AsyncSession,
    signal: CtemSignal,
    *,
    vertical: str = "cyber",
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase | None:
    """Join a signal the gate held on an admission threshold to the open case covering its fix (#4840).

    A signal held only on ``score_missing``, ``score_below_policy`` or ``dev_dependency`` whose fix an
    open upgrade case, or an open CVE patch case (#5760), already covers (:func:`covering_case`) is
    the same remediation: it joins that case (its CVE then shows among the case's CVEs through the
    signal row) instead of the watchlist, and its decision says so. Joining a CVE case, the signal
    records the CVE scores the case's members already hold (``case_scores``, #5760), so the case never
    reads "no score read" for a CVE it scored. Any other hold, a signal already in a case, no covering
    case, or case opening paused for *vertical* (#1951) leaves the signal as the gate decided it. The
    caller commits.
    """
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    held = decision.get("reason_code")
    # A gate row the caller built without a case link (a recheck or test stand-in) reads as not in a case.
    in_case = getattr(signal, "case_id", None) is not None
    if in_case or decision.get("outcome") != "watchlist" or held not in ADMISSION_HOLD_CODES:
        return None
    from app.services import ctem_case_opening as case_opening

    if not await case_opening.is_on(db, vertical):
        return None
    case = await covering_case(db, signal, vertical=vertical)
    if case is None or await upgrade_join_refused(db, signal, case):
        # #6328: a held signal whose assets do not run the upgrade case's product stays as the gate decided it.
        return None
    fix = fix_of(signal)
    # #5935: a device accepted as a risk for this CVE or fix joins no covering case either: the held signal
    # stays on the watchlist, now on the acceptance, and the accepted case records the sighting.
    from app.services.ctem_accepted_device import hold_on_accepted

    if await hold_on_accepted(db, signal, fix, vertical=vertical, now=now or datetime.now(UTC)) is not None:
        return None
    cve_join = case.remediation_kind == "patch"
    # A CVE case keeps its own keys (#5760): a device's patch key would title nothing on it.
    if not cve_join and fix.key not in (case.keys or []) and not await _add_keys(db, case, fix.key):
        return None  # merged away or closed meanwhile: the signal stays held, the next pass joins it
    held_key = (case.keys or [fix.key])[0]
    extra: dict[str, Any] = {}
    if cve_join and (scores := await case_scores(db, case)):
        extra["case_scores"] = scores
    signal.decision = {
        **decision,
        **extra,
        "outcome": "case",
        "state": "confirmed",
        "reason": f"joined open case {held_key}; admission thresholds not applied"[:COLUMN_MAX],
        "reason_code": JOINED_OPEN_CASE_CODE,
        "reason_params": {"case_key": held_key[:COLUMN_MAX], "held_on": held},
    }
    at = now or datetime.now(UTC)
    if not await _link(db, signal, case, vertical=vertical, events=events, now=at, created=False):
        await flag_decisions_on_join(db, signal, case, events=events, now=at)
    return case


async def case_scores(db: AsyncSession, case: CtemCase) -> dict[str, Any]:
    """The highest CVSS and EPSS the signals of *case* hold, with their sources (#5760).

    Read from each member signal's own facts (``ctem_cases_source.signal_own_facts``); a score no
    member holds is left out (#2225: unknown, never 0). ``{}`` when the store cannot be read.
    """
    from app.services.ctem_cases_source import signal_own_facts

    try:
        async with db.begin_nested():
            rows = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    except Exception:  # a score read never refuses a join
        logger.info("CTEM case scores unreadable for case %s", getattr(case, "id", None), exc_info=True)
        return {}
    out: dict[str, Any] = {}
    for row in rows:
        facts = signal_own_facts(getattr(row, "evidence", None), getattr(row, "decision", None))
        for name in ("cvss", "epss"):
            value = facts.get(name)
            if value is not None and (out.get(name) is None or value > out[name]):
                out[name] = value
                out[f"{name}_source"] = facts.get(f"{name}_source") or "case"
    return out


async def join_threat_hits(
    db: AsyncSession,
    signal: CtemSignal,
    *,
    vertical: str = "cyber",
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase | None:
    """Join PIR desk hits on a threat to that threat's open case, asset match or not (#5178).

    A ``pir-desk:hits:`` signal (``ctem_scope_gate.pir_desk_hits``) is evidence of the hunt on its
    threat: the accounts, IPs and hosts it names stay in its evidence and the signal joins the open
    case keyed on the threat's OpenCTI id (#4953), whatever the gate resolved. ``None`` when the
    signal is not such hits, is already in a case, was discarded (contradicted, excluded, disabled
    account), no open case holds its threat, or case opening is paused (#1951): hits alone never
    open a case. The caller commits.
    """
    from app.services.ctem_scope_gate import pir_desk_hits

    if not pir_desk_hits(
        getattr(signal, "source_provider", ""), getattr(signal, "subject_kind", None), getattr(signal, "dedupe_key", "")
    ):
        return None
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    if getattr(signal, "case_id", None) is not None or decision.get("outcome") == "discarded":
        return None
    from app.services import ctem_case_opening as case_opening

    if not await case_opening.is_on(db, vertical):
        return None
    fix = fix_of(signal)
    if not fix.key.startswith(f"{fix.kind}:threat/opencti:"):
        return None
    await hold_key_lock(db, signal.organization_id, vertical, fix.key)
    case = await _open_case_for_key(db, signal.organization_id, vertical, fix.key, fix.aliases)
    if case is None:
        return None
    held_key = fix.key if fix.key in (case.keys or []) else (case.keys or [fix.key])[0]
    signal.decision = {
        **decision,
        "outcome": "case",
        "state": "confirmed",
        "reason": f"joined open case {held_key}: PIR desk hits join their threat's case, asset match not required"[
            :COLUMN_MAX
        ],
        "reason_code": JOINED_OPEN_CASE_CODE,
        "reason_params": {"case_key": held_key[:COLUMN_MAX], "held_on": str(decision.get("reason_code") or "")},
    }
    at = now or datetime.now(UTC)
    if not await _link(db, signal, case, vertical=vertical, events=events, now=at, created=False):
        await flag_decisions_on_join(db, signal, case, events=events, now=at)
    return case


def hold_unjoined_hits(signal: CtemSignal) -> bool:
    """Keep PIR desk hits no open case of their threat holds out of a new case (#5178); whether it held them.

    Hits whose evidence resolved an asset are decided ``case`` by the gate; with no open case of
    their threat they would open one of their own. Hits alone never open a case: the signal waits
    ``to_validate`` with ``pir_desk_hits_no_case`` and joins once the threat's case is open.
    """
    from app.services.ctem_scope_gate import PIR_DESK_HITS_NO_CASE_CODE, pir_desk_hits

    if not pir_desk_hits(
        getattr(signal, "source_provider", ""), getattr(signal, "subject_kind", None), getattr(signal, "dedupe_key", "")
    ):
        return False
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "to_validate"
    signal.decision = {
        **decision,
        "outcome": "to_validate",
        "state": "to_validate",
        "reason": "PIR desk hits on this threat: no open case of the threat to join; hits alone open no case",
        "reason_code": PIR_DESK_HITS_NO_CASE_CODE,
        "reason_params": {},
    }
    return True


async def flag_decisions_on_join(
    db: AsyncSession, signal: CtemSignal, case: CtemCase, *, events: PendingEvents | None = None, now: datetime
) -> list[Any]:
    """Flag the open decisions of *case* a joining *signal* outdates (#5169); the flagged items.

    A signal joining a case that waits on a person changes the facts its open
    ``ctem:`` decisions were asked on: each gets a stamped note naming the signal
    and ``stale_evidence`` in its payload, as a retarget flags them (#3484), so
    the case page shows it and a close answered on it is not applied. #6580: a join
    that flags one asks the loop to run at once, one ask per burst of joins; the
    callers skip a signal that folded into a member, which brings no new fact.
    """
    from app.services.ctem_decision_retarget import flag_on_join, request_recheck

    flagged = await flag_on_join(db, case, signal_id=str(signal.id), now=now)
    if flagged and events is not None:
        await request_recheck(db, case, events, signals=[str(signal.id)], decisions=flagged, now=now)
    return flagged


async def _link(
    db: AsyncSession,
    signal: CtemSignal,
    case: CtemCase,
    *,
    vertical: str,
    events: PendingEvents | None,
    now: datetime,
    created: bool,
) -> bool:
    """Attach *signal* to *case*; whether it folded into an open member. One ``signal`` member and one history row, unless an open member has its identity.

    #6301: one case issue per CVE x asset. A joining signal whose source, CVEs and assets an open member
    of the case already has folds into that member as a sighting (``ctem_case_issue_fold``): no new issue
    row, no new "A signal joined the case" row; the signal is still linked to the case. #6580: a finding
    known by its GHSA id alone folds on its advisory identity.
    """
    from app.services import ctem_case_issue_fold as issue_fold

    # #7277: the signal joins again the case where a rollback closed its member: the same row opens again.
    own = await issue_fold.member_of(db, signal) if signal.case_id == case.id else None
    member = None if created or own is not None else await issue_fold.open_member_like(db, signal, case.id)
    if own is not None:
        own.open = True
        reason = "seen again after the rollback, confirmed by the scope gate"
        issue = f"{SIGNAL_SOURCE}:{own.external_id}"
        db.add(_event(case.id, SYSTEM_ACTOR, "issue_reopened", now, issue=issue, reason=reason))
    elif member is not None:
        issue_fold.fold_into_member(member, signal, now=now)
    else:
        db.add(CtemCaseIssue(case_id=case.id, source=SIGNAL_SOURCE, external_id=str(signal.id), open=True))
        db.add(_event(case.id, SYSTEM_ACTOR, "signal", now, issue=f"{SIGNAL_SOURCE}:{signal.id}"))
    signal.state = "case_opened"
    signal.case_id = case.id
    signal.updated_at = now
    if events is not None:
        events.verticals.add(vertical)
        events.frame(case, "created" if created else "signal", now)
    return member is not None


def _product_label(signal: CtemSignal) -> str | None:
    """The product a case opened from *signal* is about (the inventory version check reads it, #1252).

    A source reader's fix names it (``case_fix.product_label``); a signal recorded without one
    (a tool call, #2755) gives it by its evidence's ``software`` / ``products``, else by the
    software subject when that is a plain name, never a composite reference. A dependency
    alert (Dependabot, #3485) names none of them: its ``affected_package`` is the product,
    an npm scope (``@scope/name``) kept as is.
    """
    evidence = getattr(signal, "evidence", None)
    fix = evidence.get("case_fix") if isinstance(evidence, dict) else None
    label = str(fix.get("product_label") or "").strip() if isinstance(fix, dict) else ""
    label = label or cve_evidence_product(signal)
    return (label or signal_product(signal) or signal_facts.affected_package(evidence))[:200] or None


def cve_evidence_product(signal: Any) -> str:
    """The product a ``new_vulnerability`` signal's CVE evidence points at in inventory, ``""`` when none (#3949, pure).

    The scope gate records the typed software rows the CVE's references resolved to
    (``decision.reconcile.products``) and the software OpenCTI says has the CVE
    (``reconcile.cve_software``). The triggering relation's source (``evidence.software``) is
    one reference among them: it names the case only when it is itself one of the resolved
    products. Otherwise the resolved product most of the CVE's references name wins (ties
    keep the gate's order), so one low-confidence ``has`` relation never labels the case.
    """
    if getattr(signal, "trigger_path", None) != "new_vulnerability":
        return ""
    decision = getattr(signal, "decision", None)
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    if not isinstance(reconcile, dict):
        return ""
    raw_products = reconcile.get("products")
    products = (
        [" ".join(p.split()) for p in raw_products if isinstance(p, str) and p.strip()]
        if isinstance(raw_products, list)
        else []
    )
    from app.services.ctem_primary_assets import is_family_word

    products = [p for p in dict.fromkeys(products) if not is_family_word(p)]
    if not products:
        return ""
    reported = fold(signal_product(signal))
    for product in products:
        if fold(product) == reported:
            return product
    raw_refs = reconcile.get("cve_software")
    refs = [r for r in raw_refs if isinstance(r, str) and r.strip()] if isinstance(raw_refs, list) else []
    if not refs:
        return products[0]
    from app.services.ctem_scope_gate import _product_matches

    weights = [sum(1 for ref in refs if _product_matches(product, ref)) for product in products]
    best = max(range(len(products)), key=lambda i: (weights[i], -i))
    return products[best]


def _replaces_label(case: CtemCase, weighted: str) -> bool:
    """Whether a joining signal's evidence product replaces *case*'s label (#3949, pure).

    Only when the case's fix map names the weighted product and not the current label: the
    label then disagrees with the fixed versions the case reads, so it came from an outlier.
    A label that lists the products of the map (#4331, :func:`products_label`) already agrees.
    """
    keys = {fold(k) for k in (case.fixed_versions or {})}
    keys |= {fold(shown) for shown in _label_names(case.fixed_versions or {}).values()}
    parts = {fold(p) for p in str(case.product_label or "").split(PRODUCTS_LABEL_SEPARATOR)} - {""}
    return (
        fold(weighted) != fold(case.product_label)
        and fold(weighted) in keys
        and fold(case.product_label) not in keys
        and not (len(parts) > 1 and parts <= keys)
    )


#: #4331: how a patch case's label lists the products it fixes.
PRODUCTS_LABEL_SEPARATOR = ", "


def shares_one_fix(fixes: Mapping[str, Any]) -> bool:
    """#4331: whether every product of a fix map has one line and they share one version (pure)."""
    if any(isinstance(v, list) for v in fixes.values()):
        return False
    return len({str(v) for v in fixes.values()}) <= 1


def _label_names(fixes: Mapping[str, Any]) -> dict[str, str]:
    """Per product of a fix map, the name a label says: a system once for several releases of it (#6721, pure)."""
    from app.services.ctem_case_versions import os_family_of

    products = [str(p) for p in fixes if str(p).strip()]
    families = {p: family for p in products if (family := os_family_of(p))}
    said = list(families.values())
    return {p: families[p] if said.count(families.get(p, "")) > 1 else p for p in products}


def products_label(fixes: Mapping[str, Any], current: str | None) -> str | None:
    """The label of a patch case whose fix map names *fixes* (#4331, pure).

    One product keeps *current*; several are listed, *current* first when it is one of them and
    the others in the map's order, cut to the column (200), so the label, the title and the map
    agree. A *current* label the map does not name is kept: the #3949 rule replaces it. #6721: several
    releases of one operating system are said once (``Windows``), never listed.
    """
    names = _label_names(fixes)
    products = list(names)
    folded = {fold(p): shown for p, shown in names.items()}
    folded |= {fold(shown): shown for shown in names.values()}
    # A label that already lists products leads with its first one.
    lead = fold(str(current or "").split(PRODUCTS_LABEL_SEPARATOR)[0])
    if len(products) < 2 or lead not in folded:
        return current
    ordered = list(dict.fromkeys([folded[lead], *names.values()]))
    label = ""
    for product in ordered:
        candidate = f"{label}{PRODUCTS_LABEL_SEPARATOR}{product}" if label else product
        if len(candidate) > 200:
            break
        label = candidate
    return label or current


def signal_product(signal: Any) -> str:
    """The product name a signal reports, as written, ``""`` when none (#2755, pure).

    The first evidence ``software`` / ``products`` value, else the reference or label of a
    software subject when it is a plain name.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    for name in PRODUCT_KEYS:
        raw = evidence.get(name)
        for item in raw if isinstance(raw, list) else [raw]:
            if found := signal_facts.plain_name(item):
                return found
    if getattr(signal, "subject_kind", None) == "software":
        for value in (getattr(signal, "subject_ref", None), getattr(signal, "subject_label", None)):
            if found := signal_facts.plain_name(value):
                return found
    return ""


async def locked_case(db: AsyncSession, case_id: uuid.UUID) -> CtemCase | None:
    """The case row read locked until the caller's commit (#2373), its attributes refreshed.

    Every write of a case reads it this way before it decides from its state:
    a concurrent write of the same case (a tool call, the API, a loop pass)
    waits for this one's commit, then reads the state it left, so a ``state``
    event never carries a ``from`` the case had already left.
    """
    return await db.get(CtemCase, case_id, with_for_update=True, populate_existing=True)


def _transition(
    case: CtemCase,
    target: str,
    at: datetime,
    *,
    reason: str | None = None,
    evidence: str | None = None,
    actor: str = SYSTEM_ACTOR,
) -> CtemCaseEvent:
    row = _event(case.id, actor, "state", at, from_value=case.state, to_value=target, reason=reason, evidence=evidence)
    case.state = target
    case.state_since = at
    if target not in ("accepted_risk",):
        case.accepted_reason = None
        case.accepted_until = None
    return row


#: What a validation reference proves, as the agent says it: the fix in place (a version inventory), or a test.
REMEDIATION_EVIDENCE = "remediation"
#: A passive read that confirms the exposure (a version inventory below the fixed build, a configuration read)
#: (#2118): written with ``failed`` (still exposed) or ``pending``, never with a pass.
EXPOSURE_EVIDENCE = "exposure"
EVIDENCE_TYPES: tuple[str, ...] = (REMEDIATION_EVIDENCE, VALIDATION_EVIDENCE, EXPOSURE_EVIDENCE)
PASSIVE_SOURCE = "passive"
SOURCE_MODES: tuple[str, ...] = (ACTIVE_SOURCE, PASSIVE_SOURCE)
#: How far ahead of the write a source's own observation time may be (clock skew), never more.
OBSERVED_AT_SKEW = timedelta(hours=1)
#: Where a validation ran (#3023): the case's own assets, the whole group(s), a sample, or assets named.
VALIDATION_SCOPES: tuple[str, ...] = ("case_assets", "default", "sample", "custom")


def _run_of(validations: list[dict[str, Any]], entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The run a validation of the same reference was launched as (#6849), newest first."""
    for v in reversed(validations):
        if isinstance(v, dict) and v.get("provider") == entry["provider"] and v.get("ref") == entry["ref"]:
            found = v.get("run")
            return found if isinstance(found, Mapping) else None
    return None


def _upsert_validation(validations: list[dict[str, Any]], entry: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """*validations* with *entry* written once per ``(provider, ref)`` (#1692), and whether it repeats.

    The newest entry of the same reference is replaced when it is pending or
    says the same outcome (the second answer is a repeat); any other outcome
    (a pass after a fail, a re-test) is a new entry, so the history keeps it.
    """
    same = [
        i
        for i, v in enumerate(validations)
        if isinstance(v, dict) and v.get("provider") == entry["provider"] and v.get("ref") == entry["ref"]
    ]
    if not same:
        return [*validations, entry], False
    last = validations[same[-1]]
    repeat = (
        last.get("result") == entry["result"]
        and last.get("result") != "pending"
        and bool(last.get("mitigation_only")) == bool(entry.get("mitigation_only"))
    )
    if last.get("result") != "pending" and not repeat:
        return [*validations, entry], False
    if repeat and pass_coverage.is_held(last) and pass_coverage.adds_names(entry, last):
        # #7279: the two answers prove other devices, each at its own date: both are kept.
        return [*validations, entry], True
    rest = [v for i, v in enumerate(validations) if i != same[-1]]
    return [*rest, entry], repeat


def parse_observed_at(raw: Any) -> datetime | None:
    """The source's own observation time of a validation (#4303) as an aware datetime (pure).

    A datetime or an ISO-8601 text (a date alone reads as midnight UTC, a naive time as UTC);
    empty is ``None``; anything else is refused.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, datetime):
        value = raw
    else:
        text = str(raw).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(text)
        except ValueError as exc:
            raise rules.CaseRuleError(f"observed_at {raw!r} is not an ISO-8601 date or time") from exc
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def passive_exposure_max_age_days() -> int:
    """The age bound of a conclusive passive exposure read, in days (#4303; 0 or less: none is)."""
    from app.core.config import settings

    return max(0, int(getattr(settings, "ctem_passive_exposure_max_age_days", 7)))


def passive_exposure_reason(
    observed: datetime | None, now: datetime, max_age_days: int, *, passing: bool = False
) -> str | None:
    """Why a passive read proves nothing (#4303, #5508), or ``None`` when it is recent enough (pure).

    A passive source (a cached banner, an inventory sync, a telemetry query) is only as fresh
    as its own observation: with no observation date, or one older than *max_age_days*, the
    read is stored not conclusive. *passing*: the read says the exposure is gone (#5508).
    """
    what = "passive read" if passing else "passive exposure read"
    proof = (
        "an active check of the host proves the exposure gone"
        if passing
        else "an active scan of the host proves the exposure"
    )
    if observed is None:
        return f"{what} with no source observation date (observed_at): recorded as not conclusive; {proof}"
    age = now - observed
    if age <= timedelta(days=max_age_days):
        return None
    return (
        f"{what} observed {age.days} days ago, older than the {max_age_days}-day bound: "
        f"recorded as not conclusive; {proof}"
    )


#: Words of a validation's provider, kind or reference that name an inventory or telemetry read (#5508):
#: an EDR inventory sync, an advanced-hunting or vulnerability-management query, a connector sync.
#: Such a read never ran against the host, so it is passive whatever the writer said.
PASSIVE_READ_MARKERS: tuple[str, ...] = ("inventory", "telemetry", "hunting", "tvm")
PASSIVE_READ_TOKENS: frozenset[str] = frozenset({"sync", "synced", "kql"})
#: An ISO 8601 date and time inside a reference (#5508), e.g. ``inventory-edr-sync-2026-12-14T06:46:30Z``.
_REF_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")


def passive_read_marker(provider: str | None, kind: str | None, ref: str | None) -> str | None:
    """The inventory or telemetry word a validation's provider, kind or reference carries (#5508), else ``None``."""
    text = f"{provider or ''} {kind or ''} {ref or ''}".lower()
    for word in PASSIVE_READ_MARKERS:
        if word in text:
            return word
    for token in re.split(r"[^a-z0-9]+", text):
        if token in PASSIVE_READ_TOKENS:
            return token
    return None


def observed_at_from_ref(ref: str | None) -> datetime | None:
    """The ISO 8601 date and time a reference carries (#5508), as an aware datetime, else ``None`` (pure)."""
    found = _REF_TIMESTAMP.search(ref or "")
    if found is None:
        return None
    try:
        return parse_observed_at(found.group(0))
    except rules.CaseRuleError:
        return None


#: The most running versions one validation keeps (#2980), the cap of a signal's fix facts.
MAX_VALIDATION_RUNNING_VERSIONS = signal_facts.MAX_FIX_RUNNING_VERSIONS


def running_version_rows(raw: Any) -> list[dict[str, str]]:
    """The ``{asset, product, version}`` rows a validation read (#2980): cleaned, deduplicated, capped (pure).

    A row without a version is left out; asset and product may be empty strings.
    """
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in raw or ():
        if not isinstance(item, dict):
            continue
        version = " ".join(str(item.get("version") or "").split())[:80]
        if not version:
            continue
        asset = " ".join(str(item.get("asset") or "").split())[:120]
        product = " ".join(str(item.get("product") or "").split())[:120]
        key = (asset.casefold(), product.casefold(), version.casefold())
        if key in seen:
            continue
        seen.add(key)
        rows.append({"asset": asset, "product": product, "version": version})
    return rows[:MAX_VALIDATION_RUNNING_VERSIONS]


#: The longest note a validation entry keeps (#5154): the caller's verdict first, generated parts after it.
#: 2,000 characters since #5496, as the other case texts; the tool schema states it and refuses a longer note.
VALIDATION_NOTE_MAX = 2000
#: The longest protocol mismatch or partial scenario summary a validation entry keeps (#5154, #4623).
VALIDATION_DETAIL_MAX = 500
#: The untested ids a validation entry keeps in its own fields (#5154), each at most 40 characters.
VALIDATION_UNTESTED_MAX = 100


def cut_whole(text: str, limit: int) -> str:
    """*text* within *limit* characters, cut at a whitespace and never inside a token (pure, #5154)."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = text[: limit + 1]
    space = max(head.rfind(" "), head.rfind("\n"))
    cut = head[:space] if space > 0 else text[:limit]
    return cut.rstrip(" ,;:-\n")


def _part_within(prefix: str, ids: list[str], budget: int) -> str:
    """``prefix: ids`` within *budget*, the ids that fit then "and N more"; empty when nothing fits (pure, #5154)."""
    if not ids:
        return prefix if len(prefix) <= budget else ""
    for shown in range(len(ids), -1, -1):
        more = len(ids) - shown
        listed = ", ".join(ids[:shown])
        tail = f" and {more} more" if more and shown else (f" {more} techniques" if more else "")
        text = f"{prefix}: {listed}{tail}" if shown else f"{prefix}:{tail}"
        if len(text) <= budget:
            return text
    return ""


def compose_validation_note(
    caller: str | None, generated: list[tuple[str, list[str]]], limit: int = VALIDATION_NOTE_MAX
) -> dict[str, Any]:
    """The note a validation entry stores: the caller's text whole and first, generated parts after (pure, #5154).

    *generated* holds ``(prefix, ids)`` parts in priority order; each becomes one ``- `` bullet after the
    caller's text, its ids shortened to those that fit plus "and N more", a part that cannot fit at all
    left out (the entry keeps the ids in their own fields). Only a caller text longer than *limit* is cut,
    at a whitespace: ``{note, truncated, kept, total}`` says so, so the tool answer can report it.
    """
    own = (caller or "").strip()
    kept = cut_whole(own, limit)
    lines = [kept] if kept else []
    for prefix, ids in generated:
        used = len("\n".join(lines))
        budget = limit - used - (len("\n- ") if lines else len("- "))
        if budget <= 0:
            break
        part = _part_within(prefix, ids, budget - 1)
        if part:
            lines.append(f"- {part}.")
    return {"note": "\n".join(lines), "truncated": len(kept) < len(own), "kept": len(kept), "total": len(own)}


#: A MITRE ATT&CK technique id (#5574: the only id a scenario's untested part keeps).
_TECHNIQUE_ID = re.compile(r"^T\d{4}(?:\.\d{3})?$")


def _untested_ids(ids: list[Any] | None) -> list[str]:
    """The untested ids kept on a validation entry (#5154): stripped, deduplicated, bounded (pure)."""
    seen: list[str] = []
    for raw in ids or []:
        value = str(raw).strip()[:40]
        if value and value not in seen:
            seen.append(value)
    return seen[:VALIDATION_UNTESTED_MAX]


def _not_executed_row(raw: Any) -> dict[str, Any] | None:
    """One step that did not execute as a validation entry keeps it (pure, #5720, #6590).

    ``{technique, status, inject_id, title, technique_played}``, each absent when not known: a step with no
    ATT&CK technique is kept with its inject id or title. ``None`` when nothing names the step.
    """
    if not isinstance(raw, dict):
        return None
    technique = str(raw.get("technique") or "").strip().upper()
    inject_id = str(raw.get("inject_id") or "").strip()[:80]
    title = " ".join(str(raw.get("title") or "").split())[:200]
    mapped = bool(_TECHNIQUE_ID.match(technique))
    if not (mapped or inject_id or title):
        return None
    return {
        **({"technique": technique} if mapped else {}),
        "status": str(raw.get("status") or "").upper()[:40],
        **({"inject_id": inject_id} if inject_id else {}),
        **({"title": title} if title else {}),
        **({"technique_played": True} if mapped and raw.get("technique_played") is True else {}),
    }


def _judged_again(before: Mapping[str, Any], entry: Mapping[str, Any], *, held: bool) -> bool:
    """Whether a pass repeated on its reference moves the case (pure, #7279).

    It does when it names a device the first answer did not, or when the first one closed nothing and this one does.
    """
    return pass_coverage.adds_names(before, entry) or (pass_coverage.is_held(before) and not held)


async def _left_open(db: AsyncSession, case: CtemCase, entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """The devices of *case* still exposed that the pass *entry* leaves out (#7279); ``None`` when there is none.

    ``held``: the case stays open for them. A pass that names no device closes as before, and only says which are left.
    Read before *entry* is on the case, so it never clears a device it does not name. An earlier pass covers a device
    until a source lists it again or a later check proves it exposed.
    """
    from app.services import ctem_case_asset_table as table

    devices = await table.device_rows(db, case)
    sure = pass_coverage.names_a_device(entry)
    if devices is None:
        return {**pass_coverage.left_open((), held=sure), "unread": True}
    left = {d.name: d for d in devices if d.exposed}
    if not left:
        return None
    organization_id = case.organization_id
    named = await table.named_by(db, organization_id, devices, entry)
    if not named and not sure:
        return pass_coverage.left_open(left, held=False)
    left = {name: d for name, d in left.items() if name not in named}
    for past in reversed(case.validations or []):
        if not left:
            return None
        failed = isinstance(past, Mapping) and case_checks.proves_exposure(past)
        if not failed and not pass_coverage.proves(past, mitigation=bool(entry.get("mitigation_only"))):
            continue
        about = await table.named_by(db, organization_id, devices, past)
        at = case_checks.own_date(past)
        if failed:
            # Nothing older clears a device this check found exposed.
            left = {
                name: replace(d, seen=max(d.seen or "", str(at))) if name in about else d for name, d in left.items()
            }
        else:
            left = {n: d for n, d in left.items() if n not in about or case_checks.is_before(at, d.seen)}
    return pass_coverage.left_open(left, held=True) if left else None


async def reopen_on_sighting(db: AsyncSession, signal: CtemSignal, *, events: PendingEvents | None = None) -> bool:
    """Reopen the case of *signal* when the pass that closed it left out a device a source lists since (#7279).

    Only a case closed by a check that names devices, and by no person: the devices it names stay covered. Each case
    takes one token of the per-minute opening budget, so a sync that lists many of them starts no burst of runs; the
    next sighting reopens the others. Once open, a case has nothing more to reopen. The caller commits.
    """
    from app.services import ctem_case_opening as case_opening

    if signal.state != "case_opened" or signal.case_id is None:
        return False
    try:
        case = await db.get(CtemCase, signal.case_id)
        # Most sightings stop here: their case is open, or no pass closed it.
        if case is None or case.demo or case.state not in ("resolved", "mitigated_watching"):
            return False
        if not any(pass_coverage.proves(v, mitigation=True) for v in case.validations or []):
            return False
        async with db.begin_nested():
            left = await _listed_since_close(db, case, signal)
            if not left or not await case_opening.take_opening_token(case.vertical):
                return False
            closed_at = case.state_since
            if await locked_case(db, case.id) is None or case.state in OPEN_STATES or case.state_since != closed_at:
                return False
            now = datetime.now(UTC)
            why = f"listed again since the check that closed the case, which did not name it: {pass_coverage.device_list(left)}"
            db.add(_transition(case, case_status.reopen_target(case), now, reason=why[:500]))
            case.resolution_kind = None
            await db.flush()
    except Exception:  # a sighting is recorded whatever happens here; the next one is read again
        logger.warning("CTEM #7279: sighting %s not read against its closed case", signal.id, exc_info=True)
        return False
    logger.info("CTEM case %s reopened: %s", case.id, why)
    if events is not None:
        events.add(CASE_REOPENED, case_data(case), _event_id(CASE_REOPENED, case, now.isoformat()))
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)
    return True


async def _listed_since_close(db: AsyncSession, case: CtemCase, signal: CtemSignal) -> dict[str, Any] | None:
    """The devices the pass that closed *case* left out and a source lists since, ``None`` when there is none."""
    from app.models.user import User
    from app.services import ctem_case_asset_table as table
    from app.services.ctem_accepted_risks import person_id
    from app.services.ctem_case_devices import NAMES_NO_ASSET

    if str(signal.source_provider or "").lower() in NAMES_NO_ASSET:
        return None
    newest = (
        select(CtemCaseEvent)
        .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "state")
        .order_by(CtemCaseEvent.at.desc())
        .limit(1)
    )
    close = (await db.execute(newest)).scalars().first()
    entry = (
        pass_coverage.closing_pass(case.validations, close.evidence) if close and close.to_value == case.state else None
    )
    if close is None or entry is None or not any(pass_coverage.names_of(entry)):
        return None
    since = str(entry["at"])
    if not case_checks.is_before(since, (signal.observed_at or signal.last_seen_at).isoformat()):
        return None
    actor = person_id(close.actor)
    if actor is not None and await db.scalar(select(User.id).where(User.id == actor)) is not None:
        return None
    devices = await table.device_rows(db, case, sighted=signal.id)
    named = await table.named_by(db, case.organization_id, devices or [], entry)
    if not named and not pass_coverage.names_a_device(entry):
        return None
    left = [d.name for d in devices or [] if d.exposed and d.name not in named and case_checks.is_before(since, d.seen)]
    return pass_coverage.left_open(left, held=False) if left else None


async def record_validation(
    db: AsyncSession,
    case: CtemCase,
    *,
    provider: str,
    kind: str,
    ref: str,
    result: str,
    mitigation_only: bool = False,
    note: str | None = None,
    run_order: list[str] | None = None,
    conclusive: bool | None = None,
    evidence_type: str | None = None,
    running_versions: list[Any] | None = None,
    scope: str | None = None,
    asset_count: int | None = None,
    scope_label: str | None = None,
    source_mode: str | None = None,
    observed_at: datetime | str | None = None,
    weakness: bool | None = None,
    control: dict[str, Any] | None = None,
    not_tested: list[Any] | None = None,
    partial_scenario: dict[str, Any] | None = None,
    protocol_mismatch: str | None = None,
    open_ports: list[str] | None = None,
    run: Mapping[str, Any] | None = None,
    actor: str = SYSTEM_ACTOR,
    actor_kind: str = "system",
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase:
    """Write a validation reference on *case* and move it: a pass proves, a fail reopens.

    ``run`` (#6849): what the platform needs to read the run it launched for the case
    (``ctem.validation.retest``), kept on the pending entry and on the final one of the same reference. An
    entry of a validation platform other than the native one is ``validation`` evidence whatever the
    writer said, never a source re-scan, and ``mitigation_only`` when that platform tests controls.

    ``weakness`` (#4790), set by the agent that read the check: false when the check confirms
    the observation but finds no weakness in it (TLS 1.2 accepted beside TLS 1.3, under a rule
    that does not count TLS 1.2 as one). Such a check is written ``not_exposed`` with
    ``validation`` evidence: a ``failed`` result is refused with it, naming that path, so a
    benign confirmation never sends the case to remediation and its decision gate. Kept on the
    entry when given.

    ``control`` (#4772): the reachability control of a port check as
    ``ctem_reachability_control.parse_control`` returns it, kept on the entry; ``answered`` is
    ``None`` on a pending entry, and the final write of the same reference reads its target back.

    ``source_mode`` and ``observed_at`` (#4303): how the evidence was read (``active`` or
    ``passive``) and the source's own observation time, kept on the entry and named in the
    history event. An ``exposure`` entry read passively with no ``observed_at``, or one older
    than ``CTEM_PASSIVE_EXPOSURE_MAX_AGE_DAYS``, is stored ``conclusive: false`` with its
    ``not_conclusive_reason``, whatever the writer said: a cached banner never re-confirms an
    exposure. Its state effect is unchanged (a failed entry still reopens a resolved case).
    #5508: the same bound holds for a passive pass (``passed`` / ``not_exposed``), stored
    inconclusive so the case keeps its state; an ``active`` entry whose provider, kind or ref
    names an inventory or telemetry read is stored ``passive`` with ``source_mode_corrected``;
    with no ``observed_at``, an ISO 8601 time in the ref is taken (``observed_at_derived``).

    A pass that moves an open case into ``resolved`` or ``mitigated_watching`` closes
    it as a person's close does (#3337): its open ``ctem:`` items and armed timers are
    cancelled (``ctem_cases_store.cancel_on_close``, *actor_kind* ``user``, ``agent``
    or ``system``), an item a run holds kept for that run.

    ``running_versions`` (#2980): the ``{asset, product, version}`` the check read on the
    hosts, kept on the entry (:func:`running_version_rows`); a conclusive exposure or
    remediation entry that carries them verifies the case's running version
    (``ctem_version_match.validated_versions``) and its history event names them.

    ``result``: ``passed`` (the exposure is gone), ``not_exposed`` (it never
    was), ``failed`` (still exposed) or ``pending``. ``mitigation_only``: the
    pass proves a mitigation, not the permanent fix, so the case goes to
    ``mitigated_watching`` and the re-test stays on. ``run_order``: the target
    asset groups in the order they were tested (at most 20 names); a name that
    resolves to one canonical asset attaches it to the case (``assets``, provenance
    ``name_match_inferred``), one that does not is kept in ``unresolved`` (#2395). ``conclusive``
    (#1458), set by the agent that read the check: false when a pass proves
    nothing (the case stays open with its remediation), true when the check
    proves the exposure gone, None when the writer did not say (a scanner
    closing the finding at source). The platform never derives it from what the
    inject is (#1810). ``evidence_type`` (#1500):
    ``remediation`` (the fix in place: a version inventory showing every
    in-scope endpoint at or above the fixed build) or ``validation`` (a
    detection or behaviour test) or ``exposure`` (#2118: a read that confirms
    a weakness on the case, written as ``failed``; ``conclusive`` then says the
    read proves its claim; a read that confirms the observation but finds no
    weakness is ``validation`` evidence written ``not_exposed``, #4790). A pass that proves nothing is stored as
    ``inconclusive`` (``reported_result`` keeps the word given), in the entry
    and the history event (#1692); one entry per ``(provider, ref)`` replaces a
    pending one, and the same outcome repeated only refreshes it. A patch or upgrade case resolves only on
    remediation evidence; when the writer does not say, a provider re-scan and
    a conclusive check (the fixed version read) count as remediation, anything
    else as validation, recorded and never resolving. ``scope`` (#3023): where it ran,
    ``case_assets``, ``default``, ``sample`` or ``custom``, with ``asset_count`` and
    ``scope_label`` (the group or sample named), kept on the entry so the case reads
    "Validated on 1 asset (sample: Windows sample)". ``not_tested`` and ``partial_scenario`` (#5154):
    the requested ids that were not tested and the scenario's played part (``played``, ``total``, its
    untested ids, its steps that did not execute and summary) and ``protocol_mismatch`` (#4623, the reason
    a check proves nothing about the exposed port), kept in their own fields so the note keeps the caller's verdict whole;
    the note is cut at ``VALIDATION_NOTE_MAX`` at a whitespace, never inside a token. ``open_ports`` (#6700): the ports
    a ``failed`` check read open; the title of a new-asset case then names them.

    A pass that names devices closes nothing while it leaves out one that is still exposed (#7279): it is recorded with
    them (``left_open``), named in the history, and the case keeps its state. Several passes add up, and a repeat of
    such a pass is judged again. The caller commits.
    """
    if result not in VALIDATION_RESULTS:
        raise rules.CaseRuleError(f"unknown validation result {result!r}")
    if not (provider or "").strip() or not (ref or "").strip():
        raise rules.CaseRuleError("a validation reference needs its provider and its id")
    from app.services.ctem.validation.contract import platform_of

    platform = platform_of(provider)
    if platform is not None and not platform.native:
        evidence_type = VALIDATION_EVIDENCE if evidence_type != EXPOSURE_EVIDENCE else evidence_type
        kind = "retest" if (kind or "").strip() == RESCAN_KIND else kind
        mitigation_only = mitigation_only or platform.controls_only
    now = now or datetime.now(UTC)
    at = now.isoformat()
    entry: dict[str, Any] = {
        "provider": provider.strip()[:40],
        "kind": (kind or "validation").strip()[:40],
        "ref": ref.strip()[:300],
        "result": result,
        "at": at,
        "mitigation_only": bool(mitigation_only),
        "note": cut_whole(note or "", VALIDATION_NOTE_MAX) or None,
    }
    known_run = run or _run_of(case.validations or [], entry)
    if known_run:
        entry["run"] = dict(known_run)
    if (protocol_mismatch or "").strip():
        entry["protocol_mismatch"] = cut_whole(protocol_mismatch or "", VALIDATION_DETAIL_MAX)
    if open_ports and result == "failed":
        entry["open_ports"] = [str(p)[:20] for p in open_ports][:50]
    untested_ids = _untested_ids(not_tested)
    if untested_ids:
        entry["not_tested"] = untested_ids
    if isinstance(partial_scenario, dict):
        entry["partial_scenario"] = {
            "played": partial_scenario.get("played"),
            "total": partial_scenario.get("total"),
            # #5574: the scenario's untested part holds technique ids only, never a raw inject id.
            "not_tested": [
                t for t in _untested_ids(partial_scenario.get("not_tested")) if _TECHNIQUE_ID.match(t.upper())
            ],
            "summary": cut_whole(str(partial_scenario.get("summary") or ""), VALIDATION_DETAIL_MAX) or None,
        }
        # #5720: the launched steps that did not execute, with their execution status.
        not_executed = [row for r in partial_scenario.get("not_executed") or [] if (row := _not_executed_row(r))]
        if not_executed:
            entry["partial_scenario"]["not_executed"] = not_executed[:200]
    versions = running_version_rows(running_versions)
    if versions:
        entry["running_versions"] = versions
    if scope is not None and scope not in VALIDATION_SCOPES:
        raise rules.CaseRuleError(f"unknown validation scope {scope!r}")
    if scope:
        entry["scope"] = scope
    if asset_count is not None:
        if asset_count < 0:
            raise rules.CaseRuleError("asset_count cannot be negative")
        entry["asset_count"] = int(asset_count)
    if (scope_label or "").strip():
        entry["scope_label"] = scope_label.strip()[:200]
    if evidence_type is not None and evidence_type not in EVIDENCE_TYPES:
        raise rules.CaseRuleError(f"unknown evidence type {evidence_type!r}")
    if evidence_type == EXPOSURE_EVIDENCE and result in PASSING_RESULTS:
        raise rules.CaseRuleError(
            "exposure evidence confirms the exposure: write it as failed (still exposed), never as a pass"
        )
    if weakness is False and result == "failed":
        # #4790: a check that confirms the observation but finds no weakness is not a failure.
        raise rules.CaseRuleError(
            "the check found no weakness: write it as not_exposed with evidence_type validation "
            "and a note naming what it confirmed, never as failed"
        )
    if weakness is not None:
        entry["weakness"] = bool(weakness)
    mode = (source_mode or "").strip().lower() or None
    if mode is not None and mode not in SOURCE_MODES:
        raise rules.CaseRuleError(f"unknown source_mode {source_mode!r}: active or passive")
    observed = parse_observed_at(observed_at)
    if observed is not None and observed > now + OBSERVED_AT_SKEW:
        raise rules.CaseRuleError("observed_at is in the future: give the source's own observation time")
    derived = observed_at_from_ref(entry["ref"]) if observed is None else None
    if derived is not None and derived <= now + OBSERVED_AT_SKEW:
        # #5508: the reference names the source's own time; it is the observation date.
        observed = derived
        entry["observed_at_derived"] = "ref"
    if mode == ACTIVE_SOURCE and (marker := passive_read_marker(entry["provider"], entry["kind"], entry["ref"])):
        # #5508: an inventory or telemetry read never ran against the host: it is passive.
        mode = PASSIVE_SOURCE
        entry["source_mode_corrected"] = (
            f"recorded passive, not active: the provider, kind or reference names a {marker} read; "
            "active needs the run of an injector, scan or simulation"
        )
    if mode:
        entry["source_mode"] = mode
    if observed is not None:
        entry["observed_at"] = observed.isoformat()
    if control and str(control.get("target") or "").strip():
        entry["control"] = {
            "target": str(control["target"]).strip()[:200],
            "answered": control.get("answered") if isinstance(control.get("answered"), bool) else None,
            "source": str(control.get("source") or "profile")[:40],
        }
    passing = result in PASSING_RESULTS
    stale_reason = (
        passive_exposure_reason(observed, now, passive_exposure_max_age_days(), passing=passing)
        if mode == PASSIVE_SOURCE and (evidence_type == EXPOSURE_EVIDENCE or passing)
        else None
    )
    if stale_reason:
        # A stale or undated passive read proves nothing, whatever the writer said (#4303),
        # and a passing one never resolves the case (#5508).
        conclusive = False
        entry["not_conclusive_reason"] = stale_reason[:300]
    if (case.remediation_kind or "") in VERSION_REMEDIATIONS:
        if evidence_type is None:
            proven = conclusive is True or entry["kind"] == RESCAN_KIND
            evidence_type = REMEDIATION_EVIDENCE if proven else VALIDATION_EVIDENCE
        entry["evidence_type"] = evidence_type
        if evidence_type == VALIDATION_EVIDENCE and result in PASSING_RESULTS:
            # A detection or behaviour test never resolves a patch or upgrade case (#1500).
            conclusive = False
    elif evidence_type is not None:
        entry["evidence_type"] = evidence_type
    if conclusive is not None:
        entry["conclusive"] = bool(conclusive)
    order = [str(name).strip()[:120] for name in (run_order or []) if str(name).strip()][:RUN_ORDER_MAX]
    if order:
        entry["run_order"] = order
        from app.services import ctem_case_assets as case_assets

        # The hosts the validation ran on become case assets with their provenance (#2395).
        resolved = await case_assets.resolve_names(db, getattr(case, "organization_id", None), order)
        if resolved is not None:
            case_assets.attach_run_order(entry, order, resolved, actor=actor, at=at)
    if result in PASSING_RESULTS and conclusive is False:
        # A pass that proves nothing is stored, shown and measured as inconclusive (#1692).
        entry["result"] = INCONCLUSIVE_RESULT
        entry["reported_result"] = result
    stored = entry["result"]
    if dropped := pass_coverage.dropped_names(running_versions, run_order, entry):
        entry[case_checks.CHECKED_ASSETS] = dropped
    before = pass_coverage.same_reference(case.validations, entry)
    # A pass that would close the case, or move it to mitigated (#7279).
    closes = pass_coverage.proves(entry, mitigation=True) and (
        case.state in OPEN_STATES or (case.state == "mitigated_watching" and not mitigation_only)
    )
    left: dict[str, Any] | None = None
    if closes:
        pass_coverage.keep_names(before, entry)
        left = await _left_open(db, case, entry)
        if left:
            entry[pass_coverage.LEFT_OPEN] = left
    held = bool(left and left["held"])
    kept, repeat = _upsert_validation(case.validations or [], entry)
    case.validations = kept[-50:]
    case.validation_plan = True
    if repeat and not (closes and before is not None and _judged_again(before, entry, held=held)):
        # The same outcome on the same reference again: the entry is refreshed, nothing moves (#1692).
        return case
    read = "; ".join(" ".join(p for p in (v["asset"], v["product"], v["version"]) if p) for v in versions)
    reasons = [
        pass_coverage.history_line(left) if left and held else "",
        f"running versions read: {read}" if read else "",
    ]
    if mode or observed is not None:
        # The source of the evidence, named in the history with its validation (#4303).
        seen = f", observed {entry['observed_at']}" if observed is not None else ", no observation date"
        if entry.get("observed_at_derived"):
            seen += " (read from the reference)"
        reasons.append(f"source {mode or 'unstated'}{seen}")
    if entry.get("source_mode_corrected"):
        reasons.append(entry["source_mode_corrected"])
    if stale_reason:
        reasons.append(stale_reason)
    reason_text = "; ".join(r for r in reasons if r)
    db.add(
        _event(
            case.id,
            actor,
            "validation",
            now,
            to_value=stored,
            evidence=f"{entry['provider']}:{entry['ref']}",
            # The running versions the check read, named in the history with their validation (#2980).
            reason=reason_text[:500] or None,
        )
    )
    evidence = pass_coverage.close_evidence(entry)
    state_before = case.state
    accepted_fixed = False
    if case.state == "accepted_risk" and result in PASSING_RESULTS and conclusive is not False:
        # #6841: a check that would resolve an open case resolves an accepted one, once all it was accepted for is fixed.
        accepted_fixed = not mitigation_only and await _accepted_risk_fixed(db, case, observed=observed, now=now)
    if result in PASSING_RESULTS and conclusive is False:
        pass  # inconclusive: recorded, the case keeps its state and its remediation (#1458)
    elif held:
        pass  # #7279: a device this pass leaves out is still exposed: recorded, the case keeps its state
    elif result in PASSING_RESULTS:
        if mitigation_only and case.state in (*OPEN_STATES, "resolved"):
            if case.state != "mitigated_watching":
                db.add(_transition(case, "mitigated_watching", now, evidence=evidence, actor=actor))
                case.resolution_kind = None
        elif case.state in (*OPEN_STATES, "mitigated_watching") or accepted_fixed:
            db.add(_transition(case, "resolved", now, evidence=evidence, actor=actor))
            case.resolution_kind = "not_exposed" if result == "not_exposed" else "fixed"
            if accepted_fixed:
                from app.services.ctem_accepted_risk_fixed import end_entry

                await end_entry(db, case, actor=actor, at=now, evidence=evidence)
            if events is not None:
                events.add(CASE_RESOLVED, case_data(case), _event_id(CASE_RESOLVED, case, at))
        if (state_before in OPEN_STATES or accepted_fixed) and case.state in CLOSED_STATES:
            # The loop's own close waits on nobody, as a person's close (#3337).
            from app.services.ctem_cases_store import cancel_on_close

            await cancel_on_close(db, case, state=case.state, actor=actor, actor_kind=actor_kind, now=now)
    elif result == "failed" and case.state in ("resolved", "mitigated_watching"):
        db.add(
            _transition(case, case_status.reopen_target(case), now, reason=f"re-test failed: {evidence}", actor=actor)
        )
        case.resolution_kind = None
        if events is not None:
            events.add(CASE_REOPENED, case_data(case), _event_id(CASE_REOPENED, case, at))
    else:
        # A pending re-test puts the case in validation; a failed one on an open case back to remediation (#1503).
        moved = case_status.after_validation(case, now, result=result, actor=actor, evidence=evidence)
        if moved is not None:
            db.add(moved)
    if result == "failed":
        # #6700: a case titled "no open port seen yet" says what the check read.
        from app.services.ctem_exposure_title import retitle_drift_case

        await retitle_drift_case(db, case, now=now)
    if events is not None:
        events.frame(case, "validation", now)
    return case


async def _accepted_risk_fixed(db: AsyncSession, case: CtemCase, *, observed: datetime | None, now: datetime) -> bool:
    """Whether a conclusive check, observed at *observed*, leaves nothing open of what *case* was accepted for (#6841)."""
    from app.services.ctem_accepted_risk_fixed import left_open

    accepted_at = rules.as_utc(case.state_since)
    if observed is not None and accepted_at is not None and observed < accepted_at:
        why: str | None = "the check is older than the acceptance"
    else:
        why = await left_open(db, case, now=now, checked=True)
    if why:
        logger.info("CTEM #6841: a passing check leaves case %s accepted: %s", case.id, why)
    return why is None


#: What a ticket reference's status may say, mapped from the ITSM's own workflow by the writer.
TICKET_STATUSES: tuple[str, ...] = ("open", "in_progress", "done", "cancelled")
#: Where a synced ticket stands against its case (#917): written by ``services/ctem_ticketing.py``.
TICKET_SYNC_STATES: tuple[str, ...] = ("linked", "in_sync", "out_of_date", "error")


def record_ticket(
    db: AsyncSession,
    case: CtemCase,
    *,
    integration: str,
    key: str,
    url: str | None = None,
    status: str = "open",
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    sync: dict[str, Any] | None = None,
    gated: bool = False,
) -> CtemCase:
    """Write or update a ticket reference on *case* (#891).

    A ticket in flight moves an open case to ``remediating``; a ticket done on a
    case with a re-test plan moves it to ``validating`` (#1503). One entry per
    ``(integration, key)``: a second write of the same ticket updates its status
    and url in place, so a rerun never lists a ticket twice. The case closes on
    proof (a validation reference), not on a ticket. The caller commits.

    *sync* (#917) is the sync record of a ticket the sync layer manages:
    ``{state, since, error, fix, provider, correlation, external_status}``; it
    replaces the stored one and alone never raises a ``ticket`` event.

    *gated* (#4974): the case waits on an open gate (``ctem_gate_order.waits_on_gate``); the
    ``ticket`` event is still written, the case stays in ``waiting_decision``.
    """
    integration = (integration or "").strip()[:80]
    key = (key or "").strip()[:120]
    if not integration or not key:
        raise rules.CaseRuleError("a ticket reference needs its integration and its key")
    if status not in TICKET_STATUSES:
        raise rules.CaseRuleError(f"unknown ticket status {status!r}: one of {', '.join(TICKET_STATUSES)}")
    now = now or datetime.now(UTC)
    entry: dict[str, Any] = {
        "integration": integration,
        "key": key,
        "url": (url or "").strip()[:500] or None,
        "status": status,
        "at": now.isoformat(),
    }
    if sync is not None:
        state = sync.get("state")
        if state not in TICKET_SYNC_STATES:
            raise rules.CaseRuleError(f"unknown ticket sync state {state!r}: one of {', '.join(TICKET_SYNC_STATES)}")
        entry["sync"] = {k: v for k, v in sync.items() if v not in (None, "")}
    tickets = [dict(t) for t in (case.tickets or [])]
    previous = next((t for t in tickets if (t.get("integration"), t.get("key")) == (integration, key)), None)
    if previous is not None:
        # A new link alone (#3924: a Jira link moved from the API gateway to the site) is
        # written in place, never a ``ticket`` event: the ticket did not move.
        same_status = previous.get("status") == status
        if "sync" not in entry and previous.get("sync"):
            entry["sync"] = previous["sync"]
        entry["url"] = entry["url"] or previous.get("url")
        if same_status and entry.get("sync") == previous.get("sync") and entry["url"] == previous.get("url"):
            return case
        if same_status:
            entry["at"] = previous.get("at", entry["at"])
            case.tickets = keep_listed([entry if t is previous else t for t in tickets], written=entry)
            return case
        tickets = [entry if t is previous else t for t in tickets]
    else:
        tickets.append(entry)
    case.tickets = keep_listed(tickets, written=entry)
    db.add(
        _event(
            case.id,
            actor,
            "ticket",
            now,
            from_value=previous.get("status") if previous else None,
            to_value=status,
            evidence=f"{integration}:{key}",
        )
    )
    moved = case_status.after_ticket(
        case, now, status=status, actor=actor, evidence=f"{integration}:{key}", gated=gated
    )
    if moved is not None:
        db.add(moved)
    return case


#: The exposure classes OpenCRQ's topology rule reads (CTEM-24); anything else is ``unknown``.
EXPOSURES: tuple[str, ...] = ("internet_facing", "internal", "unknown")
#: Supporting assets one exploitation write keeps (the tool lists 30 a read).
EXPLOITATION_MAX = 30
_TECHNIQUES_MAX = 12
#: An ATT&CK technique id, alone or leading a label ("T1190 Exploit Public-Facing Application").
_TECHNIQUE_ID = re.compile(r"^(T\d{4}(?:\.\d{3})?)\b")


def _exposure(value: object) -> str:
    word = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return word if word in EXPOSURES else "unknown"


def _techniques(value: object) -> list[str]:
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        match = _TECHNIQUE_ID.match(str(item or "").strip().upper())
        if match and match.group(1) not in out:
            out.append(match.group(1))
    return out[:_TECHNIQUES_MAX]


def record_exploitation(
    db: AsyncSession,
    case: CtemCase,
    entries: list[dict[str, Any]],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Write how the CVE would be exploited on the scenario's assets (CTEM-24, #936).

    *entries* is the triage step's ``exploitation`` array (from
    ``get_opencrq_cve_exploitation``): per supporting asset, the ATT&CK
    techniques in attack order, the exposure and the reading. The list is
    replaced whole (the newest read is the truth); an entry with no valid
    technique is dropped. One ``exploitation`` event when it changed, its
    evidence the technique ids alone (the history is served to every viewer,
    the asset names are not). A new case moves to ``analyzing`` (#1503). The
    caller commits.
    """
    now = now or datetime.now(UTC)
    kept: list[dict[str, Any]] = []
    for raw in entries if isinstance(entries, list) else []:
        if not isinstance(raw, dict):
            continue
        techniques = _techniques(raw.get("techniques"))
        asset = str(raw.get("asset") or "").strip()[:200]
        if not techniques or not asset:
            continue
        kept.append(
            {
                "risk_scenario_id": str(raw.get("risk_scenario_id") or "").strip()[:100] or None,
                "asset": asset,
                "exposure": _exposure(raw.get("exposure")),
                "techniques": techniques,
                "reading": str(raw.get("reading") or "").strip()[:500],
            }
        )
    if len(kept) > EXPLOITATION_MAX:
        kept = kept[:EXPLOITATION_MAX]
    if not kept:
        raise rules.CaseRuleError("an exploitation reading needs at least one asset with an ATT&CK technique id")
    previous = [{k: v for k, v in e.items() if k != "at"} for e in (case.exploitation or [])]
    if previous == kept:
        return case
    case.exploitation = [{**e, "at": now.isoformat()} for e in kept]
    ids = sorted({t for e in kept for t in e["techniques"]})
    db.add(
        _event(
            case.id,
            actor,
            "exploitation",
            now,
            from_value=str(len(previous)) if previous else None,
            to_value=str(len(kept)),
            evidence=", ".join(ids)[:300],
        )
    )
    moved = case_status.after_triage(case, now, actor=actor, what="exploitation reading")
    if moved is not None:
        db.add(moved)
    return case


#: Hops and reached assets one attack-path write keeps (the tool lists 40 a read).
ATTACK_PATH_MAX = 40
#: Primary assets behind one attack-path write keeps.
ATTACK_PATH_PRIMARY_MAX = 20
#: How a hop is known: shown by an OpenAEV execution, or inferred (CTEM-23).
HOP_NATURES: tuple[str, ...] = ("proven", "inferred")


def _asset_name(value: object) -> str:
    return str(value or "").strip()[:200]


#: A simulation page a hop links to: an absolute http(s) URL, nothing else (UX round 1 on #1296, B2).
_HOP_URL = re.compile(r"^https?://[^\s/?#]+[^\s]*$")


def _hop_url(value: object) -> str | None:
    url = str(value or "").strip()[:500]
    return url if _HOP_URL.match(url) else None


def _hop_date(value: object) -> str | None:
    """The ISO date of the execution that showed a hop, or None when it is not one."""
    text = str(value or "").strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat() if text else None
    except ValueError:
        return None


def record_attack_path(
    db: AsyncSession,
    case: CtemCase,
    reading: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Write what a finding on the affected asset reaches (CTEM-23, #1289).

    *reading* is the triage step's ``attack_path`` object (from
    ``get_opencrq_attack_path_reach``): ``origin`` {asset, exposure}, ``hops``
    [{from, to, nature, simulation, simulation_name, simulation_url, seen_at}]
    nearest first (the simulation id is kept for the trace, never drawn: its
    name, page and date are), ``reached`` [{asset, depth,
    criticality}] and ``primary`` (the primary asset names behind). Replaced
    whole (the newest read is the truth); a hop with no end is dropped, a
    nature other than proven is inferred. An origin with no hop is a reading
    too: no attack path leaves the asset. One ``attack_path`` event when it
    changed, its evidence the counts alone (the history is served to every
    viewer, the asset names are not). Never moves the case state. The caller
    commits.
    """
    now = now or datetime.now(UTC)
    raw: dict[str, Any] = reading if isinstance(reading, dict) else {}

    def _list(key: str) -> list[Any]:
        value = raw.get(key)
        return value if isinstance(value, list) else []

    origin_value = raw.get("origin")
    origin_raw: dict[str, Any] = origin_value if isinstance(origin_value, dict) else {}
    origin = _asset_name(origin_raw.get("asset"))
    if not origin:
        raise rules.CaseRuleError("an attack-path reading needs its origin asset")
    hops: list[dict[str, Any]] = []
    for hop in _list("hops"):
        if not isinstance(hop, dict):
            continue
        source, target = _asset_name(hop.get("from")), _asset_name(hop.get("to"))
        if not source or not target:
            continue
        nature = str(hop.get("nature") or "").strip().lower()
        hops.append(
            {
                "from": source,
                "to": target,
                "nature": nature if nature in HOP_NATURES else "inferred",
                "simulation": str(hop.get("simulation") or "").strip()[:100] or None,
                "simulation_name": str(hop.get("simulation_name") or "").strip()[:200] or None,
                "simulation_url": _hop_url(hop.get("simulation_url")),
                "seen_at": _hop_date(hop.get("seen_at")),
            }
        )
    reached: list[dict[str, Any]] = []
    for asset in _list("reached"):
        if not isinstance(asset, dict) or not _asset_name(asset.get("asset")):
            continue
        depth = asset.get("depth")
        reached.append(
            {
                "asset": _asset_name(asset.get("asset")),
                "depth": depth if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0 else None,
                "criticality": str(asset.get("criticality") or "").strip().lower()[:20] or None,
            }
        )
    primary: list[str] = []
    for name in _list("primary"):
        label = _asset_name(name)
        if label and label not in primary:
            primary.append(label)
    hops, reached, primary = hops[:ATTACK_PATH_MAX], reached[:ATTACK_PATH_MAX], primary[:ATTACK_PATH_PRIMARY_MAX]
    kept: dict[str, Any] = {
        "origin": {"asset": origin, "exposure": _exposure(origin_raw.get("exposure"))},
        "hops": hops,
        "reached": reached,
        "primary": primary,
    }
    previous = {k: v for k, v in (case.attack_path or {}).items() if k != "at"}
    if previous == kept:
        return case
    case.attack_path = {**kept, "at": now.isoformat()}
    proven = sum(1 for h in hops if h["nature"] == "proven")
    db.add(
        _event(
            case.id,
            actor,
            "attack_path",
            now,
            from_value=str(len(previous.get("hops") or [])) if previous else None,
            to_value=str(len(hops)),
            evidence=f"{len(hops)} hop(s), {proven} proven, {len(reached)} reached, {len(primary)} primary",
        )
    )
    moved = case_status.after_triage(case, now, actor=actor, what="attack path")
    if moved is not None:
        db.add(moved)
    return case


#: What happened at a gate of the fleet's approval catalog (CTEM-34, #916). ``cancelled``: the wait ended
#: without an answer, its decision withdrawn or the case closed (#4777); it moves no status.
GATE_OUTCOMES: tuple[str, ...] = ("passed_automatically", "waited", "answered", "cancelled")

#: The gate whose outcome is bound to the threat package it was filed for (#4177).
REVIEW_GATE_KEY = "ctem.analyst_review"
#: The head of a package reference stored in the ``issue`` column of a review gate event (#4177).
PACKAGE_REF_LEAD = "package:"


def package_ref(package: dict[str, Any] | None) -> str | None:
    """The reference of a threat package a review gate is bound to (#4177), ``None`` without a Grouping.

    ``package:<grouping uuid>`` then ``@<draft id>`` when the package sits in a
    draft (its page is the draft page). The UUID is the one *package* names,
    its internal id or the UUID of a ``grouping--<uuid>`` it was given as. In
    OpenCTI these are not the same Grouping identity: the standard id is a
    UUIDv5 of the Grouping's contributing properties, and a Grouping created in
    a draft can get another internal id once the draft is validated (#4863).
    The reference is therefore only compared as written here; whether a live
    Grouping of another UUID is the approved one is read in OpenCTI by
    ``ctem_threat_package_live.verify_package`` (its standard id).
    """
    if not isinstance(package, dict):
        return None
    found = _GROUPING_ID.match(str(package.get("grouping_id") or "").strip())
    if found is None:
        return None
    ref = f"{PACKAGE_REF_LEAD}{found.group(1).lower()}"
    draft = _DRAFT_ID.search(str(package.get("url") or "").strip())
    return f"{ref}@{draft.group(1).lower()}" if draft else ref


def parse_package_ref(ref: str | None) -> tuple[str, str] | None:
    """``(grouping uuid, draft id or '')`` of a :func:`package_ref`, ``None`` when *ref* is none."""
    text = (ref or "").strip()
    if not text.startswith(PACKAGE_REF_LEAD):
        return None
    grouping, _, draft = text[len(PACKAGE_REF_LEAD) :].partition("@")
    return (grouping, draft) if grouping else None


def same_package(ref: str | None, package: dict[str, Any] | None) -> bool:
    """Whether *package* is the package *ref* was filed for (#4177).

    The same Grouping UUID, and, when both sit in a draft, the same draft: a
    package rebuilt in another draft is another package, even under an equal
    Grouping id. A package validated into the live graph loses its draft page
    and may get another internal id (#4863): this pure comparison then answers
    ``False``; the record-time check (``ctem_threat_package_live.verify_package``)
    accepts that live Grouping when its standard id is the approved one's.
    """
    bound = parse_package_ref(ref)
    current = parse_package_ref(package_ref(package))
    if bound is None or current is None:
        return False
    if bound[0] != current[0]:
        return False
    return not (bound[1] and current[1] and bound[1] != current[1])


def gate_package_ref(events: list[Any], gate: dict[str, Any], current: dict[str, Any] | None) -> str | None:
    """The package reference a review gate write is bound to (#4177), ``None`` for any other gate.

    An answer keeps the reference its decision was filed for (its draft
    included), once :func:`review_package_refusal` let it through; a wait or a
    pass is bound to *current*, the package the case records with this write.
    """
    if str(gate.get("key") or "").strip() != REVIEW_GATE_KEY:
        return None
    if str(gate.get("outcome") or "") == "answered":
        asked = next(
            (
                e
                for e in reversed(events)
                if e.kind == "gate" and e.from_value == REVIEW_GATE_KEY and e.to_value == "waited"
            ),
            None,
        )
        bound = getattr(asked, "issue", None) if asked is not None else None
        if parse_package_ref(bound) is not None:
            return bound
    return package_ref(current)


def _recorded_package(events: list[Any]) -> dict[str, Any] | None:
    """The newest ``threat_package`` of *events* as ``{grouping_id, url}``, ``None`` when none."""
    rows = [e for e in events if e.kind == "threat_package" and e.to_value]
    if not rows:
        return None
    newest = rows[-1]
    return {"grouping_id": newest.to_value, "url": newest.evidence}


def review_package_refusal(events: list[Any], gate: dict[str, Any], current: dict[str, Any] | None) -> str | None:
    """Why a write of the review gate is refused for the case's current package (#4177), else ``None``. Pure.

    *events* is the case history before the write, *gate* the gate written and
    *current* the package the case records now (the one this write records
    included). An answer applies only to the package its decision was filed
    for: ``answered`` is refused once the package changed (the reviewed draft is
    gone, or the package was rebuilt). A decision still waiting keeps waiting
    for its person whatever the level now says: ``passed_automatically`` is
    refused while the newest review gate waits on the same package. A gate filed
    before the reference existed carries none and is never refused for it.
    *events* are in history order, oldest first (``ctem_cases_store.events_of``).
    """
    if str(gate.get("key") or "").strip() != REVIEW_GATE_KEY:
        return None
    outcome = str(gate.get("outcome") or "")
    asked = next(
        (
            e
            for e in reversed(events)
            if e.kind == "gate" and e.from_value == REVIEW_GATE_KEY and e.to_value == "waited"
        ),
        None,
    )
    newest = next((e for e in reversed(events) if e.kind == "gate" and e.from_value == REVIEW_GATE_KEY), None)
    bound = getattr(asked, "issue", None) if asked is not None else None
    # The package the case recorded before this write: a rebuild into another draft shows there first,
    # and a live page written in the same call as the answer carries no draft of its own.
    recorded = _recorded_package(events)
    moved = not same_package(bound, current) or (recorded is not None and not same_package(bound, recorded))
    if outcome == "answered" and parse_package_ref(bound) is not None and moved:
        return (
            "the analyst review (ctem.analyst_review) was filed for another threat package than the one this case "
            f"records now (filed for {bound}, now {package_ref(current) or 'no package'}): an answer applies only to "
            "the package it was filed for, never to a rebuilt or replaced draft. File the review again for the "
            "current package (gate outcome waited, a new decision with the new draft link), or, only when the "
            "fleet's current level runs the review without approval, record it passed_automatically with by "
            "'level' followed by the level, never under the person's name"
        )
    if (
        outcome == "passed_automatically"
        and newest is not None
        and newest.to_value == "waited"
        and parse_package_ref(newest.issue) is not None
        and same_package(newest.issue, current)
    ):
        return (
            "the analyst review (ctem.analyst_review) of this package already waits for a person: a decision "
            "filed under one autonomy level keeps waiting for its person when the level changes, the level in "
            "force at the filing wins for it. Wait for the answer; a new level applies to the reviews filed after it"
        )
    return None


def record_gate(
    db: AsyncSession,
    case: CtemCase,
    *,
    key: str,
    outcome: str,
    by: str = "",
    option: str = "",
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    package: str | None = None,
    history: Iterable[Any] | None = None,
    work_item_id: str | None = None,
) -> CtemCase:
    """Write a loop gate on the case's history (CTEM-34, #916): passed automatically, waited or answered.

    *key* is a gate of the CTEM catalog (``builtin_fleet_docs.CTEM_GATE_KEYS``);
    *by* names what let it run (the autonomy level or the pin) or who answered;
    *option* the option chosen. One ``gate`` event: ``from`` the key, ``to`` the
    outcome, ``reason`` the by, ``evidence`` the option, so the loop trace shows
    every gate, never hides an automatic pass. The gate also moves the case
    status (``ctem_case_status.after_gate``, #1503). *package* is the
    :func:`package_ref` a review gate is bound to (#4177), kept in ``issue``
    (a gate names no member): the package the decision was filed for, passed
    or answered for. *history* (the case events before this write) makes a ``waited``
    idempotent (#4839): when the newest event of the gate already waits, unanswered, the
    gate is not asked a second time (the loop, then the SLA breach path, 44 s apart). *work_item_id*
    names the decision item the gate waits or was answered on (#6055): a case may carry several gates of
    one key, and each pairs its own wait and answer. The caller commits.
    """
    from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS
    from app.services.ctem_gate_answer import unpaired_waited

    key = (key or "").strip()
    if key not in CTEM_GATE_KEYS:
        raise rules.CaseRuleError(f"unknown gate {key!r}: one of {', '.join(CTEM_GATE_KEYS)}")
    if outcome not in GATE_OUTCOMES:
        raise rules.CaseRuleError(f"unknown gate outcome {outcome!r}: one of {', '.join(GATE_OUTCOMES)}")
    item_id = str(work_item_id or "").strip()[:36] or None
    if outcome == "waited" and history is not None and unpaired_waited(history, key) is not None:
        # Already asked and not answered yet: one ask, one answer.
        return case
    db.add(
        _event(
            case.id,
            actor,
            "gate",
            now or datetime.now(UTC),
            from_value=key,
            to_value=outcome,
            reason=(by or "").strip()[:300] or None,
            evidence=(option or "").strip()[:300] or None,
            issue=(package or "")[:220] if key == REVIEW_GATE_KEY and parse_package_ref(package) else None,
            work_item_id=item_id,
        )
    )
    # The gate moves the case status (#1503): waited parks it on a person, the answer moves it on.
    moved = case_status.after_gate(case, now or datetime.now(UTC), key=key, outcome=outcome, by=by, actor=actor)
    if moved is not None:
        db.add(moved)
    return case


#: The states of an evidence request on a case (#2798): asked, or answered (the fact read or confirmed).
EVIDENCE_REQUEST_STATES: tuple[str, ...] = ("open", "answered")


def record_evidence_request(
    db: AsyncSession,
    case: CtemCase,
    request: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    history: list[Any] | None = None,
) -> CtemCase:
    """Write an evidence request on the case (#2798): a fact scoping could not read, asked instead of a close.

    *request* is ``{what, assets, status, reader, agent, next_try_at}``: what to confirm, on which assets,
    and ``open`` (asked, the default) or ``answered`` (the fact was read or confirmed; *what* names the
    request it answers). ``reader`` (#4849) says who answers an open request: ``person`` (the default) or
    ``agent``, a fleet member reading it through a bound integration, with that ``agent`` and the loop's
    ``next_try_at``; an agent read never parks the case on a decision. ``none`` (#4877): no connected source
    reads the fact; it names the ``sources`` checked and the ``remediation`` proposed (what to do and the
    readable proof of it), never parks the case on a person and goes to the ``ctem.mobilize`` gate instead.
    One ``evidence_request`` event: ``to`` the status, ``reason`` what, ``evidence`` the assets, ``from``
    the reader of an agent read (``ctem_gate_order.evidence_reader_value``). While a
    request is open, the case goes to no close gate at scoping (``ctem_gate_order.close_at_scoping_refusal``).
    With *history* (the case events before this write), the request also moves the case status
    (``ctem_case_status.after_evidence_request``): an open request parks a case in scoping on the person
    asked (``waiting_decision``), the last answer sends it back to ``analyzing``. The caller commits.
    """
    from app.services.ctem_gate_order import EVIDENCE_READERS, NO_READER, evidence_reader_value

    if not isinstance(request, dict):
        raise rules.CaseRuleError("evidence_request must be an object with what, assets and status")
    what = str(request.get("what") or "").strip()[:2000]
    assets = str(request.get("assets") or "").strip()[:2000]
    status = str(request.get("status") or "open").strip()
    if status not in EVIDENCE_REQUEST_STATES:
        raise rules.CaseRuleError(f"evidence_request.status must be one of {', '.join(EVIDENCE_REQUEST_STATES)}")
    if not what:
        raise rules.CaseRuleError("evidence_request needs what to confirm")
    if status == "open" and not assets:
        raise rules.CaseRuleError("an open evidence_request names the assets the fact is confirmed on")
    reader = str(request.get("reader") or "person").strip()
    if reader not in EVIDENCE_READERS:
        raise rules.CaseRuleError(f"evidence_request.reader must be one of {', '.join(EVIDENCE_READERS)}")
    next_try = request.get("next_try_at")
    if next_try and rules.as_utc(_parse_when(next_try)) is None:
        raise rules.CaseRuleError("evidence_request.next_try_at must be an ISO-8601 date and time")
    remediation = str(request.get("remediation") or "").strip()
    if status == "open" and reader == NO_READER and not remediation:
        raise rules.CaseRuleError(
            "an evidence_request no connected source reads (reader none) names the remediation proposed and the "
            "readable proof of it; file it as the ctem.mobilize gate, never as a person's question"
        )
    from_value = (
        evidence_reader_value(
            reader,
            str(request.get("agent") or "").strip() or None,
            _iso(_parse_when(next_try)) if next_try else None,
            sources=str(request.get("sources") or "").strip() or None,
            remediation=remediation or None,
        )
        if status == "open"
        else None
    )
    at = now or datetime.now(UTC)
    row = _event(
        case.id,
        actor,
        "evidence_request",
        at,
        from_value=from_value,
        to_value=status,
        reason=what,
        evidence=assets or None,
    )
    db.add(row)
    if status == "open" and reader == NO_READER:
        # The case says it in plain words on its history (#4877): not readable, sources checked, remediation.
        from app.services.ctem_gate_order import evidence_reader, unreadable_reason

        db.add(
            _event(case.id, actor, "note", at, reason=unreadable_reason({"what": what, **evidence_reader(from_value)}))
        )
    if history is not None:
        moved = _evidence_move(case, [*history, row], at, actor=actor)
        if moved is not None:
            db.add(moved)
    return case


def _parse_when(value: object) -> datetime | None:
    """An ISO-8601 date and time (a ``Z`` suffix read as UTC), else ``None``."""
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    at = rules.as_utc(value)
    return at.isoformat() if at else None


def _evidence_move(
    case: CtemCase, events: list[Any], at: datetime, *, actor: str, routed: bool = True
) -> CtemCaseEvent | None:
    """The status move the case's evidence requests imply, from its whole history (*events*); ``None``: none.

    Only the requests a person answers park a case (#4849); a case parked while its open requests are
    all agent reads goes back to ``analyzing``, its reason naming the read, the agent and the next try.
    *routed* ``False`` (#6222): no open decision item asks the person, so the case is never parked and
    a case parked on its requests goes back to ``analyzing`` (``ctem_case_status.after_evidence_request``).
    """
    from app.services.ctem_gate_order import agent_evidence_wait, person_evidence_requests, unreadable_evidence

    ordered = sorted(events, key=lambda e: rules.as_utc(e.at) or at)
    return case_status.after_evidence_request(
        case,
        at,
        pending=person_evidence_requests(ordered),
        parked=case_status.parked_on_evidence(case, events),
        actor=actor,
        agent_read=agent_evidence_wait(ordered),
        unreadable=unreadable_evidence(ordered),
        routed=routed,
    )


#: How long a case parked on an evidence request may wait for its ``ctem:evidence:<case>`` item (#6222):
#: the agent that writes the request files the item in the same run; past it the sweep sends the case back.
EVIDENCE_ITEM_GRACE = timedelta(minutes=15)


def _evidence_park_at(events: list[Any]) -> datetime | None:
    """When the case was last parked on an evidence request (its newest such move), else ``None``. Pure."""
    moves = [
        rules.as_utc(e.at)
        for e in events
        if getattr(e, "kind", None) == "state"
        and getattr(e, "to_value", None) == "waiting_decision"
        and str(getattr(e, "reason", "") or "").startswith(case_status.EVIDENCE_WAIT_LEAD)
    ]
    return max((m for m in moves if m is not None), default=None)


def evidence_routed(case: CtemCase, events: list[Any], *, has_decision: bool, now: datetime) -> bool:
    """Whether *case* may wait on its evidence requests (#6222). Pure.

    An open decision item of the case asks the person (*has_decision*), or the case was parked on its
    requests less than :data:`EVIDENCE_ITEM_GRACE` ago (the writer files the item in the same run).
    """
    if has_decision:
        return True
    if case.state != "waiting_decision":
        return False
    parked = _evidence_park_at(events)
    return parked is not None and now - parked < EVIDENCE_ITEM_GRACE


async def _cases_with_open_decision(db: AsyncSession, cases: list[CtemCase]) -> set[uuid.UUID]:
    """The ids of *cases* with an open decision item (#6222): the batched read of ``ctem_gate_order.open_gate_item_keys``.

    An open ``needs_human`` ``ctem:`` item whose key ends with the case id, or one grouped or parked behind
    another card; read without a viewer's visibility, the same read as the stall sweep.
    """
    from sqlalchemy import or_

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_decision_groups import GROUPED_REASON_LEAD
    from app.services.ctem_execution_failure_link import PARKED_REASON_LEAD

    by_id = {str(case.id): case.id for case in cases}
    if not by_id:
        return set()
    rows = await db.execute(
        select(WorkItem.correlation_key).where(
            or_(
                WorkItem.needs_human.is_(True),
                WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%"),
                WorkItem.blocked_reason.like(f"{PARKED_REASON_LEAD}%"),
            ),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            or_(*(WorkItem.correlation_key.like(f"ctem:%{case_id}") for case_id in by_id)),
        )
    )
    found: set[uuid.UUID] = set()
    for key in rows.scalars().all():
        text = str(key or "")
        for case_id, case_uuid in by_id.items():
            if text.startswith("ctem:") and text.endswith(case_id):
                found.add(case_uuid)
    return found


#: The result an evidence question item is cancelled with once no person is asked anything (#4877).
UNREADABLE_QUESTION_RESULT = (
    "cancelled: no connected source reads the fact and no person is asked to collect it; "
    "the case goes to the remediation proposed (ctem.mobilize)"
)


async def cancel_unreadable_evidence_question(
    db: AsyncSession, case: CtemCase, events: list[Any], *, now: datetime | None = None
) -> int:
    """Cancel the open ``ctem:evidence:<case>`` item once no open request is a person's (#4877); how many.

    A request no connected source reads is answered by a remediation, never by a person: the card that
    asked the person is withdrawn, its decision rows cancelled. A case still holding a person's request
    keeps its card. The caller commits.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_gate_order import person_evidence_requests, unreadable_evidence
    from app.services.ctem_mobilize_premise import _cancel_decision_rows

    ordered = sorted(events, key=lambda e: rules.as_utc(e.at) or datetime.now(UTC))
    if person_evidence_requests(ordered) or unreadable_evidence(ordered) is None:
        return 0
    at = now or datetime.now(UTC)
    items = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.correlation_key == f"{EVIDENCE_ITEM_PREFIX}{case.id}",
                    WorkItem.status.notin_(list(WORK_ITEM_TERMINAL_STATUSES)),
                )
            )
        )
        .scalars()
        .all()
    )
    for item in items:
        item.status = "cancelled"
        item.needs_human = False
        item.completed_at = at
        item.last_activity_at = at
        item.result = UNREADABLE_QUESTION_RESULT
        await _cancel_decision_rows(db, item.id, "no connected source reads the fact (#4877)")
    return len(items)


#: Most cases one sweep moves on their evidence requests.
EVIDENCE_WAIT_BATCH = 200


async def sweep_evidence_waits(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Move the open cases their evidence requests disagree with; how many. The caller commits.

    A case in scoping (``new``, ``analyzing``) with an open evidence request a person answers waits
    on the person asked (``waiting_decision``); a case parked there by evidence requests that are all
    answered, or all agent reads (#4849), goes back to ``analyzing``. It migrates the cases parked
    before the move existed, repairs the cases an agent read parked before #4849 (idempotent: a case
    back in ``analyzing`` is never parked again by a read) and catches an answer written by any other
    path. No platform event: the board reads the status. A case whose open requests are all facts no
    connected source reads (#4877) has its open ``ctem:evidence:<case>`` card cancelled: no person collects.

    A question nobody holds any more is answered first (#4847): when the case has no open
    ``ctem:evidence:<case>`` item but one ended (cancelled or done without an answer event),
    every request asked at or before that item was filed gets ``answered`` with
    :data:`WITHDRAWN_EVIDENCE_REQUEST`, so the case is never parked on it again and a case
    parked on it goes back to ``analyzing``. A request asked after it, or with no item ever
    filed, is untouched.

    A case never waits for a decision nobody was asked (#6222): a case is parked only while an open
    decision item of the case asks the person, and a case parked on its requests with no open decision
    item past :data:`EVIDENCE_ITEM_GRACE` goes back to ``analyzing`` (:func:`evidence_routed`), so the
    cases parked before the fix are repaired by this sweep after the upgrade.
    """
    now = now or datetime.now(UTC)
    asked = exists().where(CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind == "evidence_request")
    cases = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.state.in_((*case_status.EVIDENCE_PARK_FROM, "waiting_decision")),
                    CtemCase.demo.is_(False),
                    asked,
                )
                .order_by(CtemCase.updated_at.asc())
                .limit(EVIDENCE_WAIT_BATCH)
            )
        )
        .scalars()
        .all()
    )
    withdrawn_by = await _withdrawn_evidence_bounds(db, cases)
    decided = await _cases_with_open_decision(db, cases)
    moved_count = 0
    for case in cases:
        events = list((await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id))).scalars().all())
        if case.id in withdrawn_by:
            events += answer_withdrawn_evidence_requests(db, case, events, withdrawn_by[case.id], now=now)
        else:
            await cancel_unreadable_evidence_question(db, case, events, now=now)
        routed = evidence_routed(case, events, has_decision=case.id in decided, now=now)
        moved = _evidence_move(case, events, now, actor=SYSTEM_ACTOR, routed=routed)
        if moved is not None:
            db.add(moved)
            moved_count += 1
    return moved_count


#: The answer written on an evidence request whose question item ended unanswered (#4847).
WITHDRAWN_EVIDENCE_REQUEST = "obsolete: question withdrawn"

#: The correlation key prefix of a case's evidence question item (#2876).
EVIDENCE_ITEM_PREFIX = "ctem:evidence:"


async def _withdrawn_evidence_bounds(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, datetime]:
    """Per case of *cases* with no open evidence question item but an ended one: when the newest ended was filed.

    A requeue stamped on the payload counts as the filing (``ctem_case_delete.filed_at``). A case
    with an open ``ctem:evidence:<case>`` item, or with none ever filed, is absent (#4847).
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_case_delete import filed_at

    keys = {f"{EVIDENCE_ITEM_PREFIX}{case.id}": case.id for case in cases}
    if not keys:
        return {}
    rows = (
        await db.execute(
            select(WorkItem.correlation_key, WorkItem.status, WorkItem.payload, WorkItem.created_at).where(
                WorkItem.correlation_key.in_(list(keys))
            )
        )
    ).all()
    open_cases: set[uuid.UUID] = set()
    ended: dict[uuid.UUID, datetime] = {}
    for key, status, payload, created in rows:
        case_id = keys.get(key)
        if case_id is None:
            continue
        if status not in WORK_ITEM_TERMINAL_STATUSES:
            open_cases.add(case_id)
            continue
        filed = filed_at(created, payload)
        if filed is not None and (case_id not in ended or filed > ended[case_id]):
            ended[case_id] = filed
    return {case_id: at for case_id, at in ended.items() if case_id not in open_cases}


def answer_withdrawn_evidence_requests(
    db: AsyncSession, case: CtemCase, events: list[Any], filed: datetime, *, now: datetime
) -> list[CtemCaseEvent]:
    """Answer the open requests of *case* asked at or before *filed*, as withdrawn (#4847); the rows added.

    *events* is the case history; *filed* when its ended evidence question item was filed. One
    ``evidence_request`` ``answered`` event per request, actor system, evidence
    :data:`WITHDRAWN_EVIDENCE_REQUEST`. The caller commits.
    """
    from app.services.ctem_gate_order import open_evidence_requests_asked_by

    ordered = sorted(events, key=lambda e: rules.as_utc(e.at) or now)
    rows = [
        _event(
            case.id,
            SYSTEM_ACTOR,
            "evidence_request",
            now,
            to_value="answered",
            reason=what,
            evidence=WITHDRAWN_EVIDENCE_REQUEST,
        )
        for what in open_evidence_requests_asked_by(ordered, filed)
    ]
    for row in rows:
        db.add(row)
    return rows


#: How an applied change was carried out (#2061): the ``kind`` of an ``applied_change`` event.
APPLIED_CHANGE_KINDS: tuple[str, ...] = ("ioc_prevention", "detection_rule", "configuration", "control_restored")


def record_applied_change(
    db: AsyncSession,
    case: CtemCase,
    change: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    gated: bool = False,
) -> CtemCase:
    """Write a change applied through a bound integration under ``ctem.production_change`` (#2061).

    *change* is ``{integration, kind, pushed, ids, rollback}``: the integration that
    carried it, one of :data:`APPLIED_CHANGE_KINDS`, what was pushed (the indicators
    with their prevention action, scope and expiry; the rule; the setting), the ids
    the integration returned and how to revert it. The ids are required (#2843): a
    change drafted but never pushed has none, and is a proposal the coordinator
    outputs as ``proposed_change``, never written here. One ``applied_change`` event:
    ``from`` the integration, ``to`` the kind, ``reason`` what was pushed,
    ``evidence`` ``{ids, rollback}`` as JSON. The rollback is required: a change
    nobody can revert is refused. An open case moves to ``remediating``, unless it
    waits on an open gate (*gated*, #5115: the event is written, the case stays). The
    gate itself is written by :func:`record_gate`. The caller commits.
    #6043: the ATT&CK techniques it covers (``technique``, else the ids written in ``pushed``) and its
    ``asset`` scope join the evidence, so a detection gap of the same technique is recognised as covered.
    """
    import json

    from app.services.ctem_cases_view import techniques_in
    from app.services.ctem_detection_platform import detection_platform

    if not isinstance(change, dict):
        raise rules.CaseRuleError("applied_change must be an object with integration, kind, pushed and rollback")
    integration = str(change.get("integration") or "").strip()[:300]
    kind = str(change.get("kind") or "").strip()
    pushed = str(change.get("pushed") or "").strip()[:4000]
    rollback = str(change.get("rollback") or "").strip()[:2000]
    if kind not in APPLIED_CHANGE_KINDS:
        raise rules.CaseRuleError(f"applied_change.kind must be one of {', '.join(APPLIED_CHANGE_KINDS)}")
    if not integration or not pushed or not rollback:
        raise rules.CaseRuleError("applied_change needs the integration, what was pushed and the rollback")
    raw_ids = change.get("ids") or []
    if not isinstance(raw_ids, list):
        raise rules.CaseRuleError("applied_change.ids must be the list of ids the integration returned")
    ids = [str(i).strip()[:200] for i in raw_ids if str(i).strip()][:200]
    if not ids:
        raise rules.CaseRuleError(
            "an applied change needs the ids the integration returned; a change not pushed is a proposal"
        )
    at = now or datetime.now(UTC)
    detail: dict[str, Any] = {"ids": ids, "rollback": rollback}
    # #6381: one key per platform, whatever words the run wrote it in; the text stays the event's ``from``.
    platform = detection_platform(integration)
    if platform:
        detail["platform"] = platform
    techniques = techniques_in(change.get("technique")) or techniques_in(pushed)
    if techniques:
        detail["techniques"] = techniques
    asset = str(change.get("asset") or "").strip()[:120]
    if asset:
        detail["asset"] = asset
    # #6381: the ids this change replaced on its platform (removed there): no longer deployed coverage.
    raw_replaces = change.get("replaces") or []
    if not isinstance(raw_replaces, list):
        raise rules.CaseRuleError("applied_change.replaces must be the list of rule ids this change replaced")
    replaces = [str(i).strip()[:200] for i in raw_replaces if str(i).strip() and str(i).strip() not in ids][:200]
    if replaces:
        detail["replaces"] = replaces
    # #6475: the answered decision whose run applied it, so no second run applies that answer.
    from app.services.work_item_run import current_run_item

    decision = current_run_item()
    if decision:
        detail["decision_item_id"] = decision
    db.add(
        _event(
            case.id,
            actor,
            "applied_change",
            at,
            from_value=integration,
            to_value=kind,
            reason=pushed,
            evidence=json.dumps(detail),
        )
    )
    moved = case_status.after_applied_change(case, at, actor=actor, evidence=f"{kind} via {integration}", gated=gated)
    if moved is not None:
        db.add(moved)
    return case


#: An OpenCRQ treatment plan page: ``https://host/<tenant>/treatment-plans/<uuid>`` (CTEM-18-UI, #1068).
_PLAN_URL = re.compile(r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/treatment-plans/([0-9a-fA-F-]{36})$")


def record_treatment_plan(
    db: AsyncSession,
    case: CtemCase,
    plan: dict[str, Any],
    previous: dict[str, Any] | None = None,
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    gated: bool = False,
) -> CtemCase:
    """Attach the OpenCRQ treatment plan a remediation decision created to the case (CTEM-18-UI, #1068).

    *plan* is ``{id, name, url}`` as ``create_opencrq_treatment_plan`` answered it:
    the id a UUID, the url the plan's OpenCRQ page for that id. One
    ``treatment_plan`` event: ``to`` the plan id, ``reason`` the name,
    ``evidence`` the url; the view serves the name and the url only to a viewer
    who reads OpenCRQ. *previous* is the plan already attached (the newest
    event): the same plan again writes nothing. A new plan moves an open case to
    ``remediating`` (#1503), unless it waits on an open gate (*gated*, #5115). The caller commits.
    """
    if not isinstance(plan, dict):
        raise rules.CaseRuleError("treatment_plan must be an object with id, name and url")
    plan_id = str(plan.get("id") or "").strip().lower()
    try:
        uuid.UUID(plan_id)
    except ValueError:
        raise rules.CaseRuleError("treatment_plan.id must be the OpenCRQ plan UUID") from None
    url = str(plan.get("url") or "").strip()
    match = _PLAN_URL.match(url) if url else None
    if url and (match is None or match.group(1).lower() != plan_id):
        raise rules.CaseRuleError("treatment_plan.url must be the OpenCRQ page of that plan (its treatment-plans page)")
    name = str(plan.get("name") or "").strip()[:300]
    if (
        previous
        and previous.get("id") == plan_id
        and previous.get("name") == (name or None)
        and previous.get("url") == (url or None)
    ):
        return case
    db.add(
        _event(
            case.id,
            actor,
            "treatment_plan",
            now or datetime.now(UTC),
            from_value=(previous or {}).get("id"),
            to_value=plan_id,
            reason=name or None,
            evidence=url or None,
        )
    )
    moved = case_status.after_remediation_plan(
        case, now or datetime.now(UTC), actor=actor, evidence=url or plan_id, gated=gated
    )
    if moved is not None:
        db.add(moved)
    return case


#: The stages a case's risk figures are recorded at (#3068): priced (before any treatment), planned (the
#: treatment plan's simulated move), repriced (the scenario re-priced after the passing re-test).
RISK_STAGES: tuple[str, ...] = ("priced", "planned", "repriced")
_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")


def _amount(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise rules.CaseRuleError(f"risk.{name} must be a number of at least 0")
    return float(value)


def record_risk(
    db: AsyncSession,
    case: CtemCase,
    risk: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Record the case's expected loss as risk quantification read it (#3068).

    *risk* is ``{stage, scenario_id, currency, expected_loss_before, expected_loss_after, sources,
    scenario_url, plan_id}``: the figures in the currency they were read in (ISO 4217, never a
    relabel), each figure given naming its source (the scenario run, the what-if or the plan) in
    ``sources``, as a remediation option's figures (#2935). One ``risk`` event: ``to`` the stage,
    ``from`` the scenario id, ``evidence`` the record as JSON. The view serves it, with the loss
    avoided, only to a viewer who reads the risk product. The caller commits.
    """
    if not isinstance(risk, dict):
        raise rules.CaseRuleError("risk must be an object with stage, scenario_id, currency and the figures")
    stage = str(risk.get("stage") or "").strip()
    if stage not in RISK_STAGES:
        raise rules.CaseRuleError(f"risk.stage must be one of {', '.join(RISK_STAGES)}")
    scenario = str(risk.get("scenario_id") or "").strip()[:200]
    if not scenario:
        raise rules.CaseRuleError("risk.scenario_id must name the risk scenario the figures were read from")
    currency = str(risk.get("currency") or "").strip().upper()
    if not _CURRENCY_CODE.match(currency):
        raise rules.CaseRuleError("risk.currency must be the ISO 4217 code the figures were read in (e.g. USD)")
    before = _amount(risk.get("expected_loss_before"), "expected_loss_before")
    after = _amount(risk.get("expected_loss_after"), "expected_loss_after")
    if before is None and after is None:
        raise rules.CaseRuleError("risk needs expected_loss_before or expected_loss_after")
    raw_sources = risk.get("sources")
    sources: dict[str, Any] = raw_sources if isinstance(raw_sources, dict) else {}
    for name, value in (("expected_loss_before", before), ("expected_loss_after", after)):
        if value is not None and not str(sources.get(name) or "").strip():
            raise rules.CaseRuleError(
                f"risk.{name} has no source: name the scenario run, what-if or plan it was read from in risk.sources"
            )
    record = {
        "stage": stage,
        "scenario_id": scenario,
        "scenario_url": str(risk.get("scenario_url") or "").strip()[:500] or None,
        "plan_id": str(risk.get("plan_id") or "").strip()[:200] or None,
        "currency": currency,
        "expected_loss_before": before,
        "expected_loss_after": after,
        "sources": {
            k: str(v)[:300] for k, v in sources.items() if k in ("expected_loss_before", "expected_loss_after") and v
        },
    }
    db.add(
        _event(
            case.id,
            actor,
            "risk",
            now or datetime.now(UTC),
            from_value=scenario,
            to_value=stage,
            evidence=json.dumps(record, sort_keys=True),
        )
    )
    return case


#: An OpenCTI object id: its internal UUID or its STIX id ``grouping--<uuid>`` (CTEM-16-UI, #1115).
_GROUPING_ID = re.compile(
    r"^(?:grouping--)?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
#: An OpenCTI Grouping page: ``https://host/dashboard/analyses/groupings/<uuid>``.
_GROUPING_URL = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/groupings/([0-9a-fA-F-]{36})(?:/[A-Za-z0-9._-]*)?$"
)
#: An OpenCTI draft page: ``https://host/dashboard/data/import/draft/<uuid>`` (#1453). A Grouping
#: drafted inside a draft has no live page until the draft is validated: its link is the draft's.
_DRAFT_URL = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/data/import/draft/[0-9a-fA-F-]{36}(?:/[A-Za-z0-9._-]*)?$"
)
#: The draft id of a draft page (#4177).
_DRAFT_ID = re.compile(r"/data/import/draft/([0-9a-fA-F-]{36})(?:/|$)")


def record_threat_package(
    db: AsyncSession,
    case: CtemCase,
    package: dict[str, Any],
    previous: dict[str, Any] | None = None,
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Attach the threat package the review step drafted to the case (CTEM-16-UI, #1115).

    *package* is ``{grouping_id, name, url, coverage_id}``: the OpenCTI Grouping
    the orchestrator drafted (``create_opencti_container``), its name, its
    OpenCTI page (the draft holding it while the package is drafted, #1453;
    the Grouping page once the draft is validated), and the security coverage requested on it
    (``manage_opencti_security_coverage`` action ``create``), when requested.
    One ``threat_package`` event: ``to`` the Grouping id, ``reason`` the name,
    ``evidence`` the url, ``from`` the coverage id; the view serves the name,
    the url and the ids only to a viewer who reads OpenCTI. *previous* is the
    package already attached: the same package again writes nothing. Never
    moves the case state. The caller commits.
    """
    if not isinstance(package, dict):
        raise rules.CaseRuleError("threat_package must be an object with grouping_id, name, url and coverage_id")
    grouping_id = str(package.get("grouping_id") or "").strip()
    found = _GROUPING_ID.match(grouping_id)
    if found is None:
        raise rules.CaseRuleError(
            "threat_package.grouping_id must be the OpenCTI Grouping id (its UUID, or its STIX id: grouping-- then the UUID)"
        )
    url = str(package.get("url") or "").strip()
    match = _GROUPING_URL.match(url) if url else None
    drafted = bool(url) and _DRAFT_URL.match(url) is not None
    if url and not drafted and (match is None or match.group(1).lower() != found.group(1).lower()):
        raise rules.CaseRuleError(
            "threat_package.url must be the OpenCTI draft page holding the package while it is drafted "
            "(/dashboard/data/import/draft/ then the draft id), or the Grouping page once the draft is validated"
        )
    name = str(package.get("name") or "").strip()[:300]
    coverage_id = str(package.get("coverage_id") or "").strip()[:300]
    stored = {"grouping_id": grouping_id, "name": name or None, "url": url or None, "coverage_id": coverage_id or None}
    if previous and all(previous.get(k) == v for k, v in stored.items()):
        return case
    db.add(
        _event(
            case.id,
            actor,
            "threat_package",
            now or datetime.now(UTC),
            from_value=stored["coverage_id"],
            to_value=grouping_id,
            reason=stored["name"],
            evidence=stored["url"],
        )
    )
    moved = case_status.after_triage(case, now or datetime.now(UTC), actor=actor, what="threat package")
    if moved is not None:
        db.add(moved)
    return case


async def close_signal_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_id: str,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    note: str | None = None,
    state: str = "fixed",
) -> int:
    """The source closed its object: close the case members of the signals it recorded for it.

    How many members were closed. A case whose last open member closes is
    resolved on a passing provider re-scan reference (:func:`record_validation`,
    kind :data:`~app.services.ctem.core.check_results.RESCAN_KIND`), so the proof rule and the events stay those of
    any validation. A case already closed, or with members still open, only
    records the closed member. #6580: a member other signals folded into closes once
    the source closed every one of them; until then a note says how many it waits for. *note* (#4207): the evidence the close read (the
    version pinned and the commit), written on the event and the validation. #6858: *state* is what the object became;
    one ignored or deleted proves no fix, so a case that closes with it is resolved ``closed_at_source``, with no
    validation, and an accepted risk stays. The caller commits.
    """
    if not (provider or "").strip() or not (external_id or "").strip():
        return 0
    now = now or datetime.now(UTC)
    if note is None and state != "fixed":
        note = f"closed at source, {state} there: {provider} {external_id}"
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.source_external_id == external_id,
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    from app.services import ctem_case_issue_fold as issue_fold
    from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE

    closed = 0
    # Each signal is marked first: two of one source object may stand behind one member (#6580).
    fresh = {s.id for s in signals if not (s.decision or {}).get(CLOSED_AT_SOURCE)}
    for signal in signals:
        issue_fold.mark_source_state(signal, closed_at=now, state=state)
    await db.flush()
    for signal in signals:
        case_id = signal.case_id
        if case_id is None:
            continue
        # The case lock first: two folded signals closing at once must each see the other's mark.
        await locked_case(db, case_id)
        member = await issue_fold.member_of(db, signal)
        if member is None or not member.open:
            continue
        waiting = await issue_fold.open_at_source(db, member)
        if waiting:
            if signal.id in fresh:
                reason = (
                    f"closed at source: {provider} {external_id}; {waiting} finding(s) of the same issue still open"
                )
                db.add(
                    _event(
                        case_id,
                        SYSTEM_ACTOR,
                        "note",
                        now,
                        issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                        reason=reason[:300],
                    )
                )
            continue
        member.open = False
        closed += 1
        db.add(
            _event(
                case_id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                reason=(note or f"closed at source: {provider} {external_id}")[:300],
            )
        )
        await db.flush()
        case = await locked_case(db, case_id)
        if case is not None and case.state == "accepted_risk" and state != "fixed":
            continue  # #6858: nothing proves the accepted risk is gone
        if case is not None and case.state == "accepted_risk":
            # #6841: what a person accepted as a risk is fixed: the case resolves, the accepted risk ends with it.
            from app.services.ctem_accepted_risk_fixed import close_if_fixed

            written = note or "closed at source"
            await close_if_fixed(db, case, now=now, note=written, provider=provider, ref=external_id, events=events)
            continue
        if case is None or case.state not in OPEN_STATES:
            continue
        still_open = (
            await db.execute(
                select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)).limit(1)
            )
        ).first()
        if still_open is None:
            # #4493: a source close is the platform's word; a person's open decision or a version
            # still read below the fix keeps the case as it is, the rescan stored inconclusive.
            hold = await source_close_hold(db, case)
            written = (note or "closed at source")[:300]
            if unfixed := await issue_fold.case_ended_unfixed(db, case.id):
                if hold:
                    db.add(_event(case.id, SYSTEM_ACTOR, "note", now, reason=f"{hold}: {written}"[:300]))
                    continue
                from app.services.ctem_accepted_risk_fixed import resolve

                if state == "fixed":
                    written = f"closed at source, another finding of the case {unfixed} there"
                await resolve(db, case, now=now, evidence=written, kind=rules.CLOSED_AT_SOURCE_KIND, events=events)
                continue
            passed_before = any(
                (v.get("provider"), v.get("ref"), v.get("result")) == (provider, external_id, "passed")
                for v in case.validations or ()
                if isinstance(v, dict)
            )
            await record_validation(
                db,
                case,
                provider=provider,
                kind=RESCAN_KIND,
                ref=external_id,
                result="passed",
                note=f"{hold}; {written}"[:300] if hold else written,
                conclusive=False if hold else None,
                events=events,
                now=now,
            )
            if hold:
                db.add(_event(case.id, SYSTEM_ACTOR, "note", now, reason=f"{hold}: {written}"[:300]))
            elif passed_before and case.state in OPEN_STATES:
                # #6858: closed, reopened and closed again: the same reference is a repeat and moves nothing (#1692).
                from app.services.ctem_accepted_risk_fixed import resolve

                await resolve(db, case, now=now, evidence=written, events=events)
    return closed


#: The lead of the note a source close leaves on a case whose remediation decision waits on a person (#4493).
CLOSE_PROPOSED = "close proposed: the source closed every member, the open remediation decision decides"
#: The lead of the note a source close leaves on a case whose running versions are still below the fix (#4493).
CLOSE_HELD_BELOW_FIXED = "close held: the running versions still read {count} asset(s) below the fixed version"


#: What holds the close of an accepted case whose gates or running versions could not be read (#6841).
CLOSE_HELD_UNREAD = "close held: the open decisions or the running versions could not be read"


async def source_close_hold(db: AsyncSession, case: CtemCase, *, strict: bool = False) -> str | None:
    """Why a source close must not resolve *case* (#4493), ``None`` when it may.

    * an open ``ctem.remediation.decision`` item of the case (``ctem:remediation:<id>``): the
      person's decision is not taken from them; the note proposes the close (:data:`CLOSE_PROPOSED`);
    * a patch or upgrade case whose running versions (``ctem_case_versions.for_case``) still read
      an asset below the fixed version: the code says the fix is not in (:data:`CLOSE_HELD_BELOW_FIXED`).

    A read that fails holds nothing: the close keeps its earlier behaviour. *strict* (an accepted risk, #6841): it
    holds the close.
    """
    from app.services import ctem_gate_order

    case_id = str(case.id)
    try:
        # A savepoint, so a failed read never aborts the close's transaction.
        async with db.begin_nested():
            keys = await ctem_gate_order.open_gate_item_keys(db, case_id)
    except Exception:  # the gate read never breaks a close
        logger.info("CTEM source close: open gates of case %s not read", case_id, exc_info=True)
        if strict:
            return CLOSE_HELD_UNREAD
        keys = set()
    if f"ctem:remediation:{case_id}" in keys:
        return CLOSE_PROPOSED
    if (case.remediation_kind or "") not in VERSION_REMEDIATIONS:
        return None
    from app.services import ctem_case_versions as case_versions

    try:
        async with db.begin_nested():
            running = await case_versions.for_case(db, case)
    except Exception:  # the inventory never breaks a close
        logger.info("CTEM source close: running versions of case %s not read", case_id, exc_info=True)
        return CLOSE_HELD_UNREAD if strict else None
    below = (running or {}).get("assets_below_fixed") if isinstance(running, dict) else None
    if isinstance(below, int) and below > 0:
        return CLOSE_HELD_BELOW_FIXED.format(count=below)
    return None


#: The reason a member reopens on when its source reopens the object (#4363).
REOPENED_AT_SOURCE = "reopened at source"


async def _closed_by_source(db: AsyncSession, case: CtemCase) -> bool:
    """Whether *case* is resolved by a source close (#4363): the platform's provider re-scan, nothing else.

    The newest state event moved it to ``resolved`` as the system, and the newest validation
    entry is a passing :data:`~app.services.ctem.core.check_results.RESCAN_KIND`. A person's close (accepted risk, a resolve by hand)
    or a check that proved the fix is never undone by a source reopening its object. #6858: a case whose findings the
    source ignored or deleted has no such entry; its state event says it closed at source.
    """
    from app.services.ctem_source_reopen import SOURCE_CLOSE

    if case.state != "resolved":
        return False
    validations = [v for v in (case.validations or []) if isinstance(v, dict)]
    rescan = bool(validations) and validations[-1].get("kind") == RESCAN_KIND
    unfixed = case.resolution_kind == rules.CLOSED_AT_SOURCE_KIND
    if not unfixed and not (rescan and validations[-1].get("result") == "passed"):
        return False
    last = (
        await db.execute(
            select(CtemCaseEvent)
            .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "state")
            .order_by(CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last is None or last.to_value != "resolved" or last.actor != SYSTEM_ACTOR:
        return False
    return not unfixed or str(last.evidence or "").startswith(SOURCE_CLOSE)


async def reopen_signal_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_id: str,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    note: str | None = None,
    source_closed_only: bool = False,
) -> int:
    """The source reopened its object: reopen the closed case members of its signals (#4363).

    The mirror of :func:`close_signal_members`. Each closed member a signal recorded
    for *external_id* holds is set open again with an ``issue_reopened`` event whose
    reason is *note* (the delivery). A case resolved by a source close
    (:func:`_closed_by_source`) reopens to ``ctem_case_status.reopen_target`` and
    raises ``ctem_case.reopened``; any other closed case (accepted risk, a person's
    resolve) keeps its state, the member counting under ``open_at_source_count``. A
    member already open writes nothing. *source_closed_only* (#6632, a sync that lists the object again): a member
    whose newest close is not a source close (a person's, another module's) stays closed. How many members
    reopened. The caller commits.
    """
    if not (provider or "").strip() or not (external_id or "").strip():
        return 0
    now = now or datetime.now(UTC)
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.source_external_id == external_id,
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    from app.services import ctem_case_issue_fold as issue_fold
    from app.services.ctem_source_reopen import closed_by_source

    reopened = 0
    for signal in signals:
        case_id = signal.case_id
        if case_id is None:
            continue
        issue_fold.mark_source_state(signal, closed_at=None)
        # #6580: a signal folded into a member reopens that member.
        member = await issue_fold.member_of(db, signal)
        if member is None or member.open:
            continue
        case = await locked_case(db, case_id)
        if case is None:
            continue
        if source_closed_only and not await closed_by_source(db, member):
            continue
        member.open = True
        reopened += 1
        reason = (note or f"{REOPENED_AT_SOURCE}: {provider} {external_id}")[:300]
        db.add(
            _event(
                case_id,
                SYSTEM_ACTOR,
                "issue_reopened",
                now,
                issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                reason=reason,
            )
        )
        if case.state in OPEN_STATES or not await _closed_by_source(db, case):
            await db.flush()
            continue
        from app.services.ctem_accepted_risk_fixed import restore

        if await restore(db, case, now=now, events=events):
            # #6841: accepted until a date a person gave, and nothing new: the same acceptance goes on.
            await db.flush()
            continue
        db.add(_transition(case, case_status.reopen_target(case), now, reason=reason))
        case.resolution_kind = None
        logger.info("CTEM case %s reopened: %s", case.id, reason)
        if events is not None:
            events.add(
                CASE_REOPENED,
                case_data(case),
                _event_id(CASE_REOPENED, case, f"source-reopen:{signal.id}:{now.isoformat()}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
        await db.flush()
    return reopened


#: The case event kind of a source that says fixed while the code still pins the vulnerable version (#4207).
SOURCE_CONTRADICTION = "source_contradiction"


async def record_source_contradiction(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_id: str,
    reason: str,
    evidence: Mapping[str, Any] | None = None,
    kind: str = SOURCE_CONTRADICTION,
    now: datetime | None = None,
) -> int:
    """The source closed its object but the code says otherwise: keep the members open, tell the case (#4207).

    *kind* ``note`` (#6849): the source says something of its object that proves no fix (no longer observed), told
    the same way, once per *evidence* too: the same words about another run are news.

    One :data:`SOURCE_CONTRADICTION` event per open member of the signals *provider*
    recorded for *external_id*; nothing closes and the case state does not move. A member
    whose latest contradiction already carries the same *reason* gets no new event, so a
    sync that sees the same verdict on every run leaves the case history unchanged. How
    many events were written. The caller commits.
    """
    if not (provider or "").strip() or not (external_id or "").strip():
        return 0
    now = now or datetime.now(UTC)
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.source_external_id == external_id,
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    written = 0
    for signal in signals:
        if signal.case_id is None:
            continue
        member = (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == signal.case_id,
                    CtemCaseIssue.source == SIGNAL_SOURCE,
                    CtemCaseIssue.external_id == str(signal.id),
                    CtemCaseIssue.open.is_(True),
                )
            )
        ).scalar_one_or_none()
        if member is None:
            continue
        issue = f"{SIGNAL_SOURCE}:{signal.id}"
        stored = json.dumps(dict(evidence or {}), default=str)[:2000]
        last = (
            await db.execute(
                select(CtemCaseEvent.reason, CtemCaseEvent.evidence)
                .where(
                    CtemCaseEvent.case_id == signal.case_id,
                    CtemCaseEvent.kind == kind,
                    CtemCaseEvent.issue == issue,
                )
                .order_by(CtemCaseEvent.at.desc())
                .limit(1)
            )
        ).one_or_none()
        if last is not None and last.reason == reason[:300] and (kind != "note" or last.evidence == stored):
            continue
        db.add(
            _event(
                signal.case_id,
                SYSTEM_ACTOR,
                kind,
                now,
                issue=issue,
                reason=reason[:300],
                evidence=stored,
            )
        )
        written += 1
    return written


def _first_measured_asset_ids(signal: CtemSignal) -> list[str]:
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    return [str(i) for i in evidence.get("opencrq_asset_ids") or () if str(i or "").strip()]


async def close_first_measured(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    measured_asset_ids: set[str],
    provider: str = "opencrq",
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> int:
    """Close the first-measurement members whose asset OpenCRQ has now measured (#3202); how many closed.

    *measured_asset_ids*: the supporting assets the evidence health pass read in a state
    other than ``never_measured`` (a first measurement booked, the #2461 contract). An asset
    the pass did not read stays open: absence is not a measurement. The member of the
    asset's never-measured signal closes on its case; a roll-up case whose last member
    closes resolves on a passing ``first_measurement`` reference (:func:`record_validation`),
    one with members left is retitled with the count still waiting. The caller commits.
    """
    if not measured_asset_ids:
        return 0
    now = now or datetime.now(UTC)
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.trigger_path == "control_decay",
                    CtemSignal.dedupe_key.like(f"control_decay:{provider}:asset:%:{NEVER_MEASURED}:%"),
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    touched: dict[uuid.UUID, list[str]] = {}
    closed = 0
    for signal in signals:
        assets = _first_measured_asset_ids(signal)
        if not assets or not set(assets) <= measured_asset_ids or signal.case_id is None:
            continue
        member = (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == signal.case_id,
                    CtemCaseIssue.source == SIGNAL_SOURCE,
                    CtemCaseIssue.external_id == str(signal.id),
                    CtemCaseIssue.open.is_(True),
                )
            )
        ).scalar_one_or_none()
        if member is None:
            continue
        member.open = False
        closed += 1
        db.add(
            _event(
                signal.case_id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{signal.id}",
                reason=f"first measurement booked in OpenCRQ: {signal.subject_ref}"[:300],
            )
        )
        touched.setdefault(signal.case_id, []).append(str(signal.subject_ref or ""))
    for case_id, names in touched.items():
        await db.flush()
        case = await locked_case(db, case_id)
        if case is None or case.state not in OPEN_STATES:
            continue
        still_open = (
            await db.execute(
                select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)).limit(1)
            )
        ).first()
        if still_open is None:
            await record_validation(
                db,
                case,
                provider=provider,
                kind=FIRST_MEASUREMENT_KIND,
                ref=f"first-measurement:{now.date().isoformat()}",
                result="passed",
                note=f"every asset measured for the first time ({len(names)} in this pass)",
                events=events,
                now=now,
            )
        else:
            await retitle_first_measurement(db, case)
            if events is not None:
                events.verticals.add(case.vertical)
                events.frame(case, "issue_closed", now)
    return closed


async def close_covered(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    covered_asset_ids: set[str],
    provider: str = "opencrq",
    state: str = "version_unknown",
    reason: str = COVERED_BY_INVENTORY,
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> int:
    """Close the coverage members whose device the XTM One inventory now covers (#5587); how many closed.

    *covered_asset_ids*: the source's asset ids whose missing fact (the OS version) another
    inventory source holds, or that the source now reads itself (*reason*, #6497). The member of each
    such blind-spot signal closes on its case; a case whose last member closes resolves (``fixed``, its
    work cancelled); one with members left is retitled with the count. The caller commits.
    """
    if not covered_asset_ids:
        return 0
    now = now or datetime.now(UTC)
    # #5600: a covered device's blind spot that opened no case yet (the opening budget, the per-pass
    # cap) is set aside too, else the next case-opening pass opens the cause's case again.
    await settle_waiting_coverage(
        db,
        organization_id=organization_id,
        provider=provider,
        state=state,
        asset_ids=covered_asset_ids,
        reason=reason,
        now=now,
    )
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.trigger_path == "blind_spot",
                    CtemSignal.dedupe_key.like(f"blind_spot:{provider}:asset:%:{state}:%"),
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    touched: set[uuid.UUID] = set()
    closed = 0
    for signal in signals:
        assets = _first_measured_asset_ids(signal)
        if not assets or not set(assets) <= covered_asset_ids or signal.case_id is None:
            continue
        member = (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == signal.case_id,
                    CtemCaseIssue.source == SIGNAL_SOURCE,
                    CtemCaseIssue.external_id == str(signal.id),
                    CtemCaseIssue.open.is_(True),
                )
            )
        ).scalar_one_or_none()
        if member is None:
            continue
        member.open = False
        closed += 1
        db.add(
            _event(
                signal.case_id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{signal.id}",
                reason=f"{reason}: {signal.subject_ref}"[:300],
            )
        )
        touched.add(signal.case_id)
    for case_id in touched:
        await db.flush()
        case = await locked_case(db, case_id)
        if case is not None and case.state == "accepted_risk":
            from app.services.ctem_accepted_risk_fixed import close_if_fixed

            await close_if_fixed(db, case, now=now, note=reason, events=events)  # #6841
            continue
        if case is None or case.state not in OPEN_STATES:
            continue
        still_open = (
            await db.execute(
                select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)).limit(1)
            )
        ).first()
        if still_open is None:
            db.add(_transition(case, "resolved", now, reason=reason[:300]))
            case.resolution_kind = "fixed"
            from app.services.ctem_cases_store import cancel_on_close

            await cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
            if events is not None:
                events.add(CASE_RESOLVED, case_data(case), _event_id(CASE_RESOLVED, case, "covered"))
                events.verticals.add(case.vertical)
                events.frame(case, "state", now)
        else:
            await retitle_coverage_cause(db, case, now=now)
            if events is not None:
                events.verticals.add(case.vertical)
                events.frame(case, "issue_closed", now)
    return closed


async def settle_waiting_coverage(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    state: str,
    reason: str,
    asset_ids: set[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Set aside the blind-spot signals of one cause still waiting for a case (#5600); how many.

    A waiting signal (a gate state, no case id) of the ``(provider, state)`` cause is moved to
    ``discarded`` with a dismissal record by the platform and *reason*, so no case-opening pass
    opens its case again; a restore decides it again. With *asset_ids*, only the signals whose
    measured assets are all among them. A signal already in a case is the case's to close. The
    caller commits.
    """
    from app.services.ctem_scope_gate_store import dismissal_record

    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.trigger_path == "blind_spot",
                    or_(
                        CtemSignal.dedupe_key.like(f"blind_spot:{provider}:asset:%:{state}:%"),
                        # #6393: the sensor-coverage pass keys ``blind_spot:<provider>:<cause>:<device>``.
                        CtemSignal.dedupe_key.like(f"blind_spot:{provider}:{state}:%"),
                    ),
                    CtemSignal.case_id.is_(None),
                    CtemSignal.state.in_(WAITING_SIGNAL_STATES),
                )
            )
        )
        .scalars()
        .all()
    )
    settled = 0
    for signal in rows:
        if asset_ids is not None:
            assets = _first_measured_asset_ids(signal)
            if not assets or not set(assets) <= asset_ids:
                continue
        record = dismissal_record(signal, by=COVERAGE_SETTLED_BY, at=now)
        record["reason"] = f"dismissed by {COVERAGE_SETTLED_BY}: {reason}"[:300]
        signal.decision = record
        signal.state = "discarded"
        signal.updated_at = now
        settled += 1
    return settled


async def settle_waiting_of_closed_cause(db: AsyncSession, case: CtemCase, *, now: datetime) -> int:
    """#5600: a coverage roll-up closed with no action sets aside its cause's waiting blind spots; how many.

    Any other case is left as is (0), a stand-in without keys included.
    """
    cause = _cause_of_key(getattr(case, "keys", None) or [])
    if cause is None:
        return 0
    return await settle_waiting_coverage(
        db,
        organization_id=case.organization_id,
        provider=cause[0],
        state=cause[1],
        reason=COVERAGE_CAUSE_CLOSED,
        now=now,
    )


async def merge_coverage_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Fold the per-device coverage cases into their cause's roll-up case (#5587); how many folded.

    The repair of the burst opened before the roll-up: every open ``blind_spot`` case whose
    signals all share one cause (:func:`coverage_cause`) and that carries no cause key yet is
    grouped by that cause. The cause's open roll-up case takes it (``merge_cases``: keys,
    members, history and signals move, its loop work cancelled, no notification); with none,
    the case holding the most signals becomes the roll-up (a case a person already folded the
    burst into by hand is kept, re-keyed and retitled). Idempotent: a second sweep finds no case
    without its cause key. The caller commits.
    """
    from app.services import ctem_cases_store as store

    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemCase.trigger_path == "blind_spot",
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in rows])))).scalars().all()
    causes: dict[uuid.UUID, set[tuple[str, str] | None]] = {}
    held: dict[uuid.UUID, int] = {}
    for signal in signals:
        if signal.case_id is None:
            continue
        causes.setdefault(signal.case_id, set()).add(coverage_cause(signal))
        held[signal.case_id] = held.get(signal.case_id, 0) + 1
    roll_ups: dict[tuple[uuid.UUID, tuple[str, str]], CtemCase] = {}
    pending: dict[tuple[uuid.UUID, tuple[str, str]], list[CtemCase]] = {}
    for case in rows:
        keyed = _cause_of_key(case.keys or [])
        if keyed is not None:
            roll_ups.setdefault((case.organization_id, keyed), case)
            continue
        found = causes.get(case.id) or set()
        cause = next(iter(found)) if len(found) == 1 else None
        if cause is None:
            continue
        pending.setdefault((case.organization_id, cause), []).append(case)
    merged = 0
    budget = COVERAGE_MERGE_BATCH
    for (organization_id, cause), cases in pending.items():
        if budget <= 0:
            break
        if _past_deadline(deadline):
            _cut(run)
            break
        key = coverage_cause_key(*cause)
        cases.sort(
            key=lambda c: (
                -held.get(c.id, 0),
                rules.as_utc(c.created_at) or datetime.max.replace(tzinfo=UTC),
                str(c.id),
            )
        )
        survivor = roll_ups.get((organization_id, cause))
        rolled_up = survivor is None
        others = cases if survivor is not None else cases[1:]
        survivor = survivor or cases[0]
        others = others[:budget]
        try:
            async with db.begin_nested():
                await hold_key_lock(db, organization_id, vertical, key)
                if others:
                    await store.merge_cases(
                        db,
                        organization_id=organization_id,
                        vertical=vertical,
                        target_id=survivor.id,
                        source_ids=[c.id for c in others],
                        actor=SYSTEM_ACTOR,
                        reason=COVERAGE_MERGE_REASON,
                        now=now,
                    )
                elif not await _held_for_rekey(db, survivor):
                    continue
                # The per-device keys leave the roll-up: a device's own later gap joins by the cause key.
                keys = [
                    k
                    for k in survivor.keys or []
                    if not str(k).startswith((PER_ASSET_COVERAGE_PREFIX, COVERAGE_CAUSE_PREFIX))
                ]
                survivor.keys = [key, *keys]
                await retitle_coverage_cause(db, survivor, now=now, rolled_up=rolled_up)
        except Exception:
            logger.warning("CTEM coverage cases of %s not rolled up; the next sweep retries", cause, exc_info=True)
            continue
        roll_ups[(organization_id, cause)] = survivor
        merged += len(others)
        budget -= len(others)
        if events is not None:
            events.verticals.add(vertical)
            events.frame(survivor, "merge", now)
    return merged


async def merge_first_measurement_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Fold every open per-asset first-measurement case into its group's roll-up case (#3202); how many folded.

    The repair of the cases opened before the roll-up: each open ``control_decay`` case
    titled as a first measurement and keyed per asset is grouped by its never-measured
    signal (:func:`first_measurement_group`). The group's open roll-up case takes it
    (``ctem_cases_store.merge_cases``: keys, members, history and signals move, a system
    ``merge`` event, no notification); with none, the oldest per-asset case of the group
    becomes the roll-up. The per-asset keys are dropped from the roll-up, so a later
    ``expired`` or ``attested_only`` signal of one asset opens its own case. Idempotent:
    a second sweep finds no per-asset first-measurement case. The caller commits.
    """
    from app.services import ctem_cases_store as store

    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemCase.trigger_path == "control_decay",
                )
            )
        )
        .scalars()
        .all()
    )
    rows = [c for c in rows if is_first_measurement_case(c)]
    if not rows:
        return 0
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in rows])))).scalars().all()
    # The group of each case: the one most of its never-measured signals name today (#3202 reopened).
    votes: dict[uuid.UUID, dict[str, int]] = {}
    for signal in signals:
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        if signal.case_id is not None and evidence.get("state") == NEVER_MEASURED:
            tally = votes.setdefault(signal.case_id, {})
            group = first_measurement_group(signal)
            tally[group] = tally.get(group, 0) + 1
    group_of = {case_id: max(sorted(tally), key=lambda g: tally[g]) for case_id, tally in votes.items()}

    def in_place(case: CtemCase) -> bool:
        group = group_of.get(case.id)
        return group is not None and first_measurement_key(group) in (case.keys or [])

    # A roll-up already keyed on the group its signals name today is a survivor; every other
    # first-measurement case is folded: a per-asset case (before #3206), or a roll-up of a
    # group of one its own primary asset named (#3202 reopened) while untouched (new, no ticket).
    roll_ups: dict[tuple[uuid.UUID, str], CtemCase] = {}
    for case in rows:
        if in_place(case):
            roll_ups.setdefault((case.organization_id, first_measurement_key(group_of[case.id])), case)
    per_asset = [
        c
        for c in rows
        if c.id in group_of
        and not in_place(c)
        and (
            not any(str(k).startswith(FIRST_MEASUREMENT_PREFIX) for k in c.keys or [])
            or (c.state == "new" and not c.tickets)
        )
    ][:FIRST_MEASUREMENT_MERGE_BATCH]
    if not per_asset:
        return 0
    by_group: dict[tuple[uuid.UUID, str], list[CtemCase]] = {}
    for case in per_asset:
        by_group.setdefault((case.organization_id, group_of[case.id]), []).append(case)
    merged = 0
    for (organization_id, group), cases in by_group.items():
        if _past_deadline(deadline):
            # #4094: the groups left wait for the next sweep.
            _cut(run)
            break
        key = first_measurement_key(group)
        cases.sort(key=lambda c: (rules.as_utc(c.created_at) or datetime.max.replace(tzinfo=UTC), str(c.id)))
        survivor = roll_ups.get((organization_id, key))
        others = cases if survivor is not None else cases[1:]
        survivor = survivor or cases[0]
        try:
            async with db.begin_nested():
                await hold_key_lock(db, organization_id, vertical, key)
                if others:
                    await store.merge_cases(
                        db,
                        organization_id=organization_id,
                        vertical=vertical,
                        target_id=survivor.id,
                        source_ids=[c.id for c in others],
                        actor=SYSTEM_ACTOR,
                        reason=FIRST_MEASUREMENT_MERGE_REASON,
                        now=now,
                    )
                elif not await _held_for_rekey(db, survivor):
                    continue
                # The per-asset keys and the keys of the groups folded away leave the roll-up.
                keys = [
                    k
                    for k in survivor.keys or []
                    if not str(k).startswith((PER_ASSET_CONTROL_PREFIX, FIRST_MEASUREMENT_PREFIX))
                ]
                survivor.keys = [key, *keys]
                await retitle_first_measurement(db, survivor, group)
        except Exception:
            logger.warning(
                "CTEM first-measurement cases of %s not rolled up; the next sweep retries", group, exc_info=True
            )
            continue
        roll_ups[(organization_id, key)] = survivor
        merged += len(others)
        if events is not None:
            events.verticals.add(vertical)
            events.frame(survivor, "merge", now)
    return merged


def breached(case: CtemCase, now: datetime) -> bool:
    """True the first time an open case is past its SLA (the breach note is raised once).

    Never while the SLA is provisional (#4312): an unproven case has an indicative date only.
    """
    due = rules.as_utc(case.sla_due_at)
    return (
        case.state in OPEN_STATES
        and not getattr(case, "sla_provisional", False)
        and due is not None
        and due <= now
        and case.sla_breached_at is None
    )


#: The verdicts of the scoping phase.
SCOPING_UNPROVEN = "unproven"
SCOPING_NOT_AFFECTED = "proven not affected"
SCOPING_AFFECTED = "proven affected"
#: Every verdict a scoping note may state, in the order a refusal names them (#7076).
SCOPING_VERDICTS: tuple[str, ...] = (SCOPING_AFFECTED, SCOPING_NOT_AFFECTED, SCOPING_UNPROVEN)
_ANY_SCOPING_VERDICT = "|".join(SCOPING_VERDICTS)
#: The scoping verdict a case note states (``Verdict scoping: <verdict>``), the case's own newest one
#: holding over a folded case's (``ctem_case_scoping_origin.current_scoping``, #6450).
_SCOPING_VERDICT = re.compile(rf"verdict\s+scoping\s*:\s*`?\s*({_ANY_SCOPING_VERDICT})", re.I)
#: The same with Markdown bold around the label or the verdict (#7076).
_SCOPING_VERDICT_BOLD = re.compile(rf"verdict\s+scoping[\s*]*:[\s*`]*({_ANY_SCOPING_VERDICT})", re.I)


def scoping_verdict(note: str | None) -> str | None:
    """The scoping verdict *note* states, lower-case, else None (#4312).

    The bold forms are read only when the note states no plain one, so a note read before #7076 keeps its verdict.
    """
    found = _SCOPING_VERDICT.search(note or "") or _SCOPING_VERDICT_BOLD.search(note or "")
    return found.group(1).lower() if found else None


def scoping_verdict_required(field: str) -> str:
    """Why *field* is refused beside a note that states no scoping verdict, naming the ones accepted (#7076)."""
    *others, last = (f'"Verdict scoping: {verdict}"' for verdict in SCOPING_VERDICTS)
    return (
        f"{field} goes with the note that states the scoping verdict: {', '.join(others)} or {last}. "
        "Not relevant is said by relevance.relevant, not here; when a fact stays unread the verdict is "
        f"{SCOPING_UNPROVEN}"
    )


def apply_scoping_verdict(case: CtemCase, verdict: str | None) -> bool:
    """Make the case's SLA follow its newest scoping verdict (#4312); True when the case changed.

    ``unproven``: the SLA is provisional (indicative date, no breach, no escalated mark) and a
    breach already raised is cleared. ``proven not affected``: the SLA holds no breach either.
    ``proven affected``: the SLA runs (a later breach writes one note). The caller commits.
    """
    if verdict is None:
        return False
    provisional = verdict == SCOPING_UNPROVEN
    changed = bool(getattr(case, "sla_provisional", False)) != provisional
    case.sla_provisional = provisional
    if verdict in (SCOPING_UNPROVEN, SCOPING_NOT_AFFECTED) and case.sla_breached_at is not None:
        case.sla_breached_at = None
        changed = True
    return changed


#: The analyst's relevance figures of a scoping verdict (#5329): one ``relevance`` event written in the
#: same write as its ``Verdict scoping:`` note, at the same instant, ``evidence`` the record as JSON.
RELEVANCE_KIND = "relevance"
#: The figures a relevance record holds: the relevance score and bar, and the PIR score and bar when
#: the analyst read a PIR. Never parsed from the note: the analyst's finalize output is the source.
_RELEVANCE_FIGURES: tuple[str, ...] = ("score", "bar", "pir_score", "pir_bar")


def _figure(value: Any, name: str) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise rules.CaseRuleError(f"relevance.{name} must be a number from 0 to 100")
    return int(value) if float(value).is_integer() else float(value)


#: The rules that make a threat relevant (#5355): its score reaches the bar, a PIR scores it at or
#: above the PIR bar, or it is exploited in the wild with our exposure proven (the floor of #3948).
RELEVANCE_RULES: tuple[str, ...] = ("score_bar", "pir_bar", "exploited_exposed")
#: The longest one-line reason a recorded factor keeps (#5355): the panel shows one line per factor.
_FACTOR_REASON_MAX = 300
_SCORER_FIELDS: tuple[str, ...] = ("agent_id", "agent_name", "run_id")
#: A whole CVE id (#5355), apart from the case-insensitive search ``_CVE_ID`` of #2558.
_CVE_ID_WHOLE = re.compile(r"^CVE-\d{4}-\d{4,}$")


def _factors(value: Any) -> list[dict[str, Any]]:
    """The analyst's factors of a relevance record (#5355), checked against the fixed set and weights.

    One entry per factor of ``CTEM_RELEVANCE_WEIGHTS``, named once, ``score`` an integer from 0 to
    100, ``applicable`` a boolean (true when left out), ``reason`` one line. The ``weight`` is the
    platform's own: a weight given that is not the fixed one is refused, never stored.
    """
    from app.agents.builtin_agents import CTEM_RELEVANCE_WEIGHTS

    if not isinstance(value, list) or not value:
        raise rules.CaseRuleError("relevance.factors must be a list of the scored factors")
    factors: list[dict[str, Any]] = []
    for factor in value:
        if not isinstance(factor, dict):
            raise rules.CaseRuleError("relevance.factors entries must be objects with name, score and reason")
        name = factor.get("name")
        if name not in CTEM_RELEVANCE_WEIGHTS or any(f["name"] == name for f in factors):
            raise rules.CaseRuleError(
                f"relevance.factors names each of {', '.join(CTEM_RELEVANCE_WEIGHTS)} at most once"
            )
        score = factor.get("score")
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
            raise rules.CaseRuleError(f"relevance.factors {name} score must be an integer from 0 to 100")
        weight = CTEM_RELEVANCE_WEIGHTS[name]
        given = factor.get("weight")
        if given is not None and given != weight:
            raise rules.CaseRuleError(f"relevance.factors {name} weight is {weight}, the fixed weight")
        applicable = factor.get("applicable", True)
        if not isinstance(applicable, bool):
            raise rules.CaseRuleError(f"relevance.factors {name} applicable must be true or false")
        reason = factor.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise rules.CaseRuleError(f"relevance.factors {name} reason must be one line of text")
        line = " ".join((reason or "").split())[:_FACTOR_REASON_MAX]
        factors.append({"name": name, "score": score, "weight": weight, "applicable": applicable, "reason": line})
    return factors


def _scorer(value: Any) -> dict[str, Any]:
    """Who scored the threat (#5355): the analyst agent, its run and when, each a short string."""
    if not isinstance(value, dict):
        raise rules.CaseRuleError("relevance.scorer must be an object with agent_id, agent_name, run_id and at")
    scorer: dict[str, Any] = {}
    for name in _SCORER_FIELDS:
        field = value.get(name)
        if field is not None and (not isinstance(field, str) or len(field) > 200):
            raise rules.CaseRuleError(f"relevance.scorer.{name} must be a string")
        scorer[name] = (field.strip() or None) if isinstance(field, str) else None
    at = value.get("at")
    if at is not None:
        try:
            at = rules.as_utc(datetime.fromisoformat(str(at))).astimezone(UTC).isoformat()
        except (TypeError, ValueError) as exc:
            raise rules.CaseRuleError("relevance.scorer.at must be an ISO-8601 time") from exc
    scorer["at"] = at
    if scorer["agent_id"] is None and scorer["agent_name"] is None:
        raise rules.CaseRuleError("relevance.scorer names the agent that scored the threat")
    return scorer


def _name_match_cves(value: Any) -> list[dict[str, Any]]:
    """The CVEs a source linked to the threat by a name match alone (#5355), with the link's confidence."""
    if not isinstance(value, list):
        raise rules.CaseRuleError("relevance.name_match_cves must be a list of {cve, confidence}")
    links: list[dict[str, Any]] = []
    for link in value:
        cve = link.get("cve") if isinstance(link, dict) else None
        if not isinstance(cve, str) or not _CVE_ID_WHOLE.match(cve.strip().upper()):
            raise rules.CaseRuleError("relevance.name_match_cves entries name a CVE id")
        confidence = link.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, int) or not 0 <= confidence <= 100:
            raise rules.CaseRuleError(f"relevance.name_match_cves {cve} confidence must be an integer from 0 to 100")
        links.append({"cve": cve.strip().upper(), "confidence": confidence})
    return links


def _rule(value: Any, record: dict[str, Any]) -> str:
    """The rule that qualified the threat (#5355), checked against the recorded figures."""
    if value not in RELEVANCE_RULES:
        raise rules.CaseRuleError(f"relevance.rule must be one of {', '.join(RELEVANCE_RULES)}")
    if value == "score_bar" and record["score"] < record["bar"]:
        raise rules.CaseRuleError("relevance.rule score_bar needs the score at or above the bar")
    if value == "pir_bar" and (
        record["pir_score"] is None or record["pir_bar"] is None or record["pir_score"] < record["pir_bar"]
    ):
        raise rules.CaseRuleError("relevance.rule pir_bar needs pir_score at or above pir_bar")
    return str(value)


#: The most signals, or branches, one relevance record names (#6580).
RELEVANCE_COVERAGE_MAX = 200


def _coverage(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list) or len(value) > RELEVANCE_COVERAGE_MAX:
        raise rules.CaseRuleError(f"relevance.{name} must be a list of at most {RELEVANCE_COVERAGE_MAX} entries")
    return value


def _branch_name(value: Any, where: str) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > 200:
        raise rules.CaseRuleError(f"relevance.{where} must be a branch name")
    return text


def _counted_signals(value: Any) -> list[dict[str, Any]]:
    """The case signals a score counts (#6580): ``[{id, branch}]``, ``branch`` null when it is not known."""
    counted: list[dict[str, Any]] = []
    for entry in _coverage(value, "signals"):
        given = entry if isinstance(entry, dict) else {"id": entry}
        try:
            signal_id = str(uuid.UUID(str(given.get("id"))))
        except ValueError as exc:
            raise rules.CaseRuleError("relevance.signals entries need the id of a signal of the case") from exc
        branch = given.get("branch")
        counted.append({"id": signal_id, "branch": _branch_name(branch, "signals.branch") if branch else None})
    return counted


def relevance_record(relevance: Any) -> dict[str, Any]:
    """The relevance record a scoping verdict stores (#5329, #5355), checked.

    ``{score, bar, relevant, pir_score, pir_bar}`` always, and when the analyst's answer carries them
    (#5355): ``factors`` (``[{name, score, weight, applicable, reason}]``, the fixed set and weights),
    ``rule`` (``score_bar``, ``pir_bar`` or ``exploited_exposed``, consistent with the figures),
    ``scorer`` (``{agent_id, agent_name, run_id, at}``, the analyst run that scored it), ``pir_id``
    (the decisive PIR) and ``name_match_cves`` (``[{cve, confidence}]``, the CVEs a source linked to
    the threat by a name match alone), ``mapped_cves`` (``[{cve, basis, source}]``, the CVEs the case's
    advisory id maps to, #6263), ``below_bar_settled`` (#6415: the finalize step's flag on a threat not
    relevant, true when no unread fact can lift the score to the bar; the close guard of
    ``ctem_cases.not_relevant_close_refusal`` reads it), ``signals`` (``[{id, branch}]``, the case signals the
    score counts) and ``branches`` (the repository branches it covers), read to settle a close held for joined
    signals (#6580, ``ctem_held_close``). *relevance* is the Threat Relevance Analyst's answer for the
    case's threat, after its finalize step (``ctem_relevance_score``): ``score`` and ``bar``
    required, ``relevant`` a boolean when given, the PIR figures when the analyst read a PIR.
    Raises :class:`ctem_cases.CaseRuleError`.
    """
    if not isinstance(relevance, dict):
        raise rules.CaseRuleError("relevance must be an object with score and bar")
    record: dict[str, Any] = {name: _figure(relevance.get(name), name) for name in _RELEVANCE_FIGURES}
    if record["score"] is None or record["bar"] is None:
        raise rules.CaseRuleError("relevance needs score and bar, as the Threat Relevance Analyst returned them")
    relevant = relevance.get("relevant")
    if relevant is not None and not isinstance(relevant, bool):
        raise rules.CaseRuleError("relevance.relevant must be true or false")
    record["relevant"] = relevant
    settled = relevance.get("below_bar_settled")
    if settled is not None:
        if not isinstance(settled, bool):
            raise rules.CaseRuleError("relevance.below_bar_settled must be true or false")
        record["below_bar_settled"] = settled
    if relevance.get("factors") is not None:
        record["factors"] = _factors(relevance["factors"])
    if relevance.get("rule") is not None:
        record["rule"] = _rule(relevance["rule"], record)
    if relevance.get("scorer") is not None:
        record["scorer"] = _scorer(relevance["scorer"])
    pir_id = relevance.get("pir_id")
    if pir_id is not None:
        if not isinstance(pir_id, str) or not pir_id.strip() or len(pir_id) > 100:
            raise rules.CaseRuleError("relevance.pir_id must be the OpenCTI id of the PIR read")
        record["pir_id"] = pir_id.strip()
    if relevance.get("name_match_cves") is not None:
        record["name_match_cves"] = _name_match_cves(relevance["name_match_cves"])
    if relevance.get("mapped_cves"):
        # #6263: the CVEs the analyst mapped the case's advisory id to, recorded on the case as well.
        record["mapped_cves"] = cve_mappings(relevance["mapped_cves"], "relevance.mapped_cves")
    if relevance.get("signals"):
        record["signals"] = _counted_signals(relevance["signals"])
    if relevance.get("branches"):
        record["branches"] = [_branch_name(b, "branches") for b in _coverage(relevance["branches"], "branches")]
    return record


def relevance_explained(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the relevance panel shows of a stored record (#5355), ``None`` without a record.

    The recorded figures and fields as stored, plus what the platform derives from them: the
    ``rule`` the figures satisfy when none was recorded (score at the bar first, then the PIR), the
    exact ``weighted_sum`` of the factors (one decimal; over the fixed weights of the applicable
    factors, a factor of the set left out scoring 0, as ``ctem_relevance_score`` sums them), its
    ``rounding`` (``half_up``) and whether the recorded score is that sum rounded (``sum_matches``),
    and the ``decisive`` factor: ``pir`` under the PIR rule, else the applicable factor that adds the
    most to the sum. A record without factors serves them ``None``: the panel says they were not
    recorded. Pure.
    """
    from app.agents.builtin_agents import CTEM_RELEVANCE_WEIGHTS

    if not record:
        return None
    score, bar = record.get("score"), record.get("bar")
    pir_score, pir_bar = record.get("pir_score"), record.get("pir_bar")
    rule = record.get("rule")
    if rule not in RELEVANCE_RULES:
        rule = None
        if isinstance(score, (int, float)) and isinstance(bar, (int, float)) and score >= bar:
            rule = "score_bar"
        elif isinstance(pir_score, (int, float)) and isinstance(pir_bar, (int, float)) and pir_score >= pir_bar:
            rule = "pir_bar"
    raw = record.get("factors")
    factors = [f for f in raw if isinstance(f, dict)] if isinstance(raw, list) and raw else None
    weighted_sum: float | None = None
    rounded: int | None = None
    decisive: str | None = None
    if factors:
        applicable = [f for f in factors if f.get("applicable", True)]
        left_out = {f.get("name") for f in factors if not f.get("applicable", True)}
        total = sum(weight for name, weight in CTEM_RELEVANCE_WEIGHTS.items() if name not in left_out)
        weighted = sum(int(f["score"]) * int(f["weight"]) for f in applicable)
        if total > 0:
            weighted_sum = round(weighted / total, 1)
            # Half up in integers, exactly as ctem_relevance_score rounds it.
            rounded = (2 * weighted + total) // (2 * total)
        if rule == "pir_bar" and any(f.get("name") == "pir" for f in factors):
            decisive = "pir"
        elif applicable:
            decisive = max(applicable, key=lambda f: int(f["score"]) * int(f["weight"]))["name"]
    matches = rounded is not None and score is not None and rounded == score
    return {
        "relevant": record.get("relevant"),
        "pir_score": pir_score,
        "pir_bar": pir_bar,
        "rule": rule,
        "rule_recorded": record.get("rule") in RELEVANCE_RULES,
        "factors": factors,
        "weighted_sum": weighted_sum,
        "rounding": "half_up" if weighted_sum is not None else None,
        "sum_matches": matches,
        "decisive": decisive,
        "scorer": record.get("scorer") if isinstance(record.get("scorer"), dict) else None,
        "pir_id": record.get("pir_id"),
        "pir": None,
        "name_match_cves": record.get("name_match_cves") or [],
    }


def relevance_of(evidence: str | None) -> dict[str, Any] | None:
    """The stored relevance record of a ``relevance`` event (#5329), ``None`` when unreadable."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


#: What the agent read to state its exposure verdict (#5355): one ``exposure_read`` event written in the
#: same write as its ``Verdict scoping:`` note, at the same instant, ``evidence`` the record as JSON.
EXPOSURE_READ_KIND = "exposure_read"
#: The most sources, or unreadable sources, one record keeps; the longest text of one of its fields.
EXPOSURE_READ_MAX_ITEMS = 20
EXPOSURE_READ_TEXT_MAX = 200


def _read_text(item: dict[str, Any], name: str, where: str, *, required: bool) -> str | None:
    value = item.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise rules.CaseRuleError(f"exposure_read.{where}.{name} is required")
        return None
    if not isinstance(value, str):
        raise rules.CaseRuleError(f"exposure_read.{where}.{name} must be a text")
    text = " ".join(value.split())
    if len(text) > EXPOSURE_READ_TEXT_MAX:
        raise rules.CaseRuleError(f"exposure_read.{where}.{name}: at most {EXPOSURE_READ_TEXT_MAX} characters")
    return text


def _read_items(value: Any, where: str, fields: tuple[tuple[str, bool], ...]) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise rules.CaseRuleError(f"exposure_read.{where} must be a list")
    if len(value) > EXPOSURE_READ_MAX_ITEMS:
        raise rules.CaseRuleError(f"exposure_read.{where}: at most {EXPOSURE_READ_MAX_ITEMS} entries")
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise rules.CaseRuleError(f"exposure_read.{where} entries must be objects")
        items.append({name: _read_text(item, name, where, required=required) for name, required in fields})
    return items


def exposure_read_record(exposure_read: Any) -> dict[str, Any]:
    """The exposure read a scoping verdict stores (#5355), checked: ``{sources, unreadable}``.

    ``sources`` the sources the agent read, each ``{name, read_at, window, result}`` (``name`` and
    ``result`` required; ``read_at`` an ISO-8601 time; ``window`` the period read, e.g. "30 days");
    ``unreadable`` the sources it could not read, each ``{name, reason}``. At least one entry.
    Raises :class:`ctem_cases.CaseRuleError`.
    """
    if not isinstance(exposure_read, dict):
        raise rules.CaseRuleError("exposure_read must be an object with sources and/or unreadable")
    sources = _read_items(
        exposure_read.get("sources"),
        "sources",
        (("name", True), ("read_at", False), ("window", False), ("result", True)),
    )
    for source in sources:
        if source["read_at"] is not None:
            try:
                datetime.fromisoformat(source["read_at"].replace("Z", "+00:00"))
            except ValueError as exc:
                raise rules.CaseRuleError("exposure_read.sources.read_at must be an ISO-8601 time") from exc
    unreadable = _read_items(exposure_read.get("unreadable"), "unreadable", (("name", True), ("reason", True)))
    if not sources and not unreadable:
        raise rules.CaseRuleError("exposure_read needs at least one source read or one source not readable")
    return {"sources": sources, "unreadable": unreadable}


def exposure_read_of(evidence: str | None) -> dict[str, Any] | None:
    """The stored record of an ``exposure_read`` event (#5355), ``None`` when unreadable."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    sources = record.get("sources") if isinstance(record.get("sources"), list) else []
    unreadable = record.get("unreadable") if isinstance(record.get("unreadable"), list) else []
    return {
        "sources": [s for s in sources if isinstance(s, dict)],
        "unreadable": [u for u in unreadable if isinstance(u, dict)],
    }


def scoping_headline(note: str | None, relevance: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What the case header needs of a scoping verdict (#5128, #5329), else None.

    ``{verdict, score, bar}``: the verdict the ``Verdict scoping:`` note states, and the relevance
    score and bar of the structured *relevance* record written with it (``None`` without one). The
    figures are never read from the note's wording: free text named the PIR score first, or said
    "scores 44 against a bar of 50", and the header showed a wrong or empty figure (#5329).
    """
    verdict = scoping_verdict(note)
    if verdict is None:
        return None
    record = relevance or {}
    return {"verdict": verdict, "score": record.get("score"), "bar": record.get("bar")}


#: The case events that change its facts (#4312): a validation result, a new signal or member, a
#: member reopened, a fix target moved, another case merged in (#5636: a fold brings its members, and
#: ``merge_cases`` keeps the moved events' own times, so its ``merge`` event is the only new one), a
#: change applied through a bound integration (#6037: the outcome of the step a person approved). A
#: person's cancel or answer of a decision holds until one of them, a new risk record
#: (:data:`RISK_FACT_KIND`), or a reopen.
FACT_EVENT_KINDS: tuple[str, ...] = (
    "validation",
    "signal",
    "issue_added",
    "issue_reopened",
    "retargeted",
    "merge",
    "applied_change",
)
#: A risk record is a fact change only at a scenario and stage the case had no record for (#6037): the
#: scenario a preparatory answer asked to create and price, or the plan's or re-test's new stage. The same
#: scenario recorded again at the same stage moves nothing, so a re-record never lifts a hold (#4312).
RISK_FACT_KIND = "risk"


def _event_order(event: CtemCaseEvent) -> datetime:
    return rules.as_utc(event.at) or datetime.min.replace(tzinfo=UTC)


def last_fact_change(events: list[CtemCaseEvent]) -> datetime | None:
    """When the case's facts last changed (#4312): its newest fact event, new risk record or reopen, else None."""
    newest: datetime | None = None
    priced: set[tuple[str | None, str | None]] = set()
    for event in sorted(events, key=_event_order):
        reopen = event.kind == "state" and event.from_value in CLOSED_STATES and event.to_value in OPEN_STATES
        fact = event.kind in FACT_EVENT_KINDS or reopen
        if event.kind == RISK_FACT_KIND:
            pair = (event.from_value, event.to_value)
            fact = pair not in priced
            priced.add(pair)
        if fact:
            at = rules.as_utc(event.at)
            if at is not None and (newest is None or at > newest):
                newest = at
    return newest


async def held_decision(
    db: AsyncSession, case: CtemCase, key: str, events: list[CtemCaseEvent]
) -> tuple[str, datetime] | None:
    """The newest decision *key* a person cancelled or answered since the facts last changed (#4312).

    ``(status, completed_at)`` of that work item, else None. Such a decision is not filed
    again by ``sla_breached``, ``stalled`` or a later run until a new validation result, a new
    signal or member, another case merged in (#5636), a change applied or a risk recorded at a new
    scenario or stage (#6037: the outcome of a preparatory or approved step), or a reopen.

    A cancel the platform asked for never holds: one it wrote itself (#4388), and the cancel of a
    decision the executor re-scope flagged (``payload.agent_not_in_use``, #4391), which the platform
    asks the loop to cancel and file again with executor options (#4435).
    """
    from sqlalchemy import or_

    from app.models.work_item import WorkItem
    from app.services.ctem_decision_executor import FLAG_KEY
    from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY

    row = (
        await db.execute(
            select(WorkItem.status, WorkItem.completed_at)
            .where(
                WorkItem.correlation_key == key,
                WorkItem.status.in_(("done", "cancelled")),
                WorkItem.completed_at.is_not(None),
                # A cancel the platform wrote (#4388) is never a person's.
                WorkItem.payload[PLATFORM_CANCEL_KEY].as_string().is_(None),
                # Nor the cancel of a decision the re-scope asked to refile (#4391, #4435).
                or_(WorkItem.status == "done", WorkItem.payload[FLAG_KEY].as_string().is_(None)),
            )
            .order_by(WorkItem.completed_at.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    completed = rules.as_utc(row[1])
    changed = last_fact_change(events)
    if completed is None or (changed is not None and changed >= completed):
        return None
    return str(row[0]), completed


async def sweep(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    events: PendingEvents | None = None,
    now: datetime | None = None,
    deadline: float | None = None,
    min_steps: int = 0,
    progress: dict[str, Any] | None = None,
) -> dict[str, int]:
    """The scheduled pass: open the cases of waiting confirmed signals, close the cases of retired assets,
    escalate SLA breaches.

    Without *deadline* (a manual or test call) every step runs and the caller commits.

    With *deadline* (a ``time.monotonic()`` value, #2774, #4063) the sweep is a list of steps
    (:data:`SWEEP_STEPS`) read against the deadline before each one: each step is committed and its
    events raised as soon as it ends, so a stop or a cancellation never rolls back the steps done; past
    the deadline the sweep stops, keeps the next step in the Redis cursor :data:`SWEEP_STEP_KEY` and
    answers ``stopped_at_step`` in its counts; the next sweep resumes from that step and wraps round to
    the steps before it. A step still marked running at the next sweep (cancelled past the grace) is
    run last, after the others, so one slow step never starves the rest. The opening step also reads
    the deadline before every waiting signal.

    *min_steps* (#4084): the first *min_steps* steps run even past the deadline, so a caller whose
    earlier work spent the budget still moves the cursor on every call and every step runs in turn.

    *progress* (#6628, when given, with a deadline) is kept current with the ``step`` under way and the
    ``steps_done``, so a sweep cancelled past its budget still says where it was. The control fold before the
    first step is named ``control fold`` and is no step.

    While an administrator paused case opening (#1951, services/ctem_case_opening.py) the
    waiting signals stay confirmed with no case; the SLA, announce and stall passes still run.
    """
    from app.services import ctem_case_opening as case_opening
    from app.services.ctem_case_asset_retire import close_retired_asset_cases
    from app.services.ctem_case_demo import expire_demo_cards
    from app.services.ctem_case_drift_declared import close_declared_drift_cases
    from app.services.ctem_case_owner import backfill_owners
    from app.services.ctem_case_stall import sweep_stalled
    from app.services.ctem_sweep_round import PLACE_SECONDS, Place, go_on, keep_place, read_place

    now = now or datetime.now(UTC)
    counts = {
        "opened": 0,
        "joined": 0,
        "skipped": 0,
        "sla_breached": 0,
        "announced": 0,
        "stalled": 0,
        "retired": 0,
        "unaffected": 0,
        "declared": 0,
        "owned": 0,
        "merged": 0,
        "labelled": 0,
        "repaired": 0,
        "evidence_waits": 0,
        "deadline_risks": 0,
        "data_context_read": 0,
        "demo_cards_expired": 0,
        "titles_recounted": 0,
        "exposures_retitled": 0,
    }
    postgres = _is_postgres(db)
    # #2558: every writer that takes several key locks (this sweep, a drain pass, a recompute) holds the
    # vertical's writer lock first, so their key locks never cross; a listener takes one key lock only.
    # The try form (#2555): when a drain pass or a recompute holds it, the sweep never waits on it; the
    # opening and duplicate passes wait for the next tick and the other passes run now.
    # #4063: with a deadline each step commits, which releases the transaction-scoped lock, so the
    # opening and merge steps take it again for their own transaction.
    writer = True
    if deadline is None:
        writer = not postgres or await case_opening.try_vertical_lock(db, vertical)
        if not writer:
            logger.info(
                "CTEM sweep of %s: the writer lock is busy, opening and duplicate merge wait for the next tick",
                vertical,
            )

    async def _writer() -> bool:
        if deadline is None or not postgres:
            return writer
        taken = await case_opening.try_vertical_lock(db, vertical)
        if not taken:
            logger.info("CTEM sweep of %s: the writer lock is busy, this step waits for the next sweep", vertical)
        return taken

    async def _opening() -> None:
        if await _writer() and await case_opening.may_open_waiting(db, vertical):
            await open_waiting(db, vertical=vertical, events=events, now=now, counts=counts, deadline=deadline)

    # #6596, #6914: the steps that stopped at their deadline with work left. Every step bounded by its deadline says
    # so here but the opening: the paced opening pass opens the signals it left within the minute.
    cut: set[str] = set()
    # #6914: where the steps run as a round go on, kept once the step is committed, and the steps run so.
    places: dict[str, Place] = {}
    rounds: set[str] = set()

    async def _round(step: str, *passes: Callable[[PassRun], Awaitable[None]]) -> None:
        """Run the passes of *step* from where the last sweep was cut (without a deadline: all of them).

        A round that took several sweeps and ended waits for this sweep to complete before the next one starts:
        started again at once, it would take the time of the other steps and no sweep would ever complete.
        """
        place = await read_place(vertical, step) if step_deadline[0] is not None else None
        rounds.add(step)
        if place is not None and place.ended(len(passes)):
            return
        stopped = await go_on(place, passes)
        if stopped is not None:
            cut.add(step)
            places[step] = stopped
        elif place is not None:
            places[step] = Place(len(passes))

    async def _owners() -> None:
        # #2452, #2560: an open case never waits with no owner, and the system-set owners are re-routed
        # to the asset group owner once (capped batch, no platform event).
        # #6596: bounded by the step's deadline, each case committed as it is routed.
        counts["owned"] = await backfill_owners(db, now=now, actor=SYSTEM_ACTOR, deadline=step_deadline[0])
        # Its batch says nothing of the cases left: past the deadline, some may be.
        if _past_deadline(step_deadline[0]):
            cut.add("owners")

    async def _retired() -> None:
        from app.services.ctem_accepted_risk_fixed import close_fixed_acceptances
        from app.services.ctem_case_unaffected_close import close_unaffected_patch_cases

        async def _assets(run: PassRun) -> None:
            # ctem-autoresolve-archived-asset: a case on an asset the inventory archived or removed closes, its
            # decisions cancelled, before the SLA pass escalates it.
            # #4094: bounded by the step's deadline, like the declared step.
            counts["retired"] = await close_retired_asset_cases(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _unaffected(run: PassRun) -> None:
            # #5772: a patch case no member of which is exposed (product not seen, on the fix, or stale past
            # the profile's threshold with no live twin) resolves not relevant, its decisions cancelled.
            counts["unaffected"] = await close_unaffected_patch_cases(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _accepted(run: PassRun) -> None:
            # #6841: a case accepted as a risk with nothing left open, whenever its members closed, resolves too.
            fixed = await close_fixed_acceptances(db, events=events, now=now, deadline=step_deadline[0], run=run)
            if fixed:
                logger.info("CTEM: %d case(s) accepted as a risk resolved, nothing left open", fixed)

        # #6914: the three share the step's deadline, so the step goes on at the pass it was cut in.
        await _round("retired", _assets, _unaffected, _accepted)

    async def _declared() -> None:
        async def _hosts(run: PassRun) -> None:
            # #4026: a drift case on a host the inventory declares since closes (or proposes its close to its gate).
            # #4084: bounded by the step's deadline and never waiting on a case row another writer holds.
            counts["declared"] = await close_declared_drift_cases(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )

        await _round("declared", _hosts)

    async def _sla() -> None:
        rows = (
            (
                await db.execute(
                    select(CtemCase)
                    .where(
                        CtemCase.state.in_(OPEN_STATES),
                        # No SLA runs on a demo case (#3475).
                        CtemCase.demo.is_(False),
                        CtemCase.sla_due_at.is_not(None),
                        CtemCase.sla_due_at <= now,
                        CtemCase.sla_breached_at.is_(None),
                        # An unproven case's SLA is indicative only (#4312).
                        CtemCase.sla_provisional.is_(False),
                    )
                    .order_by(CtemCase.severity.asc().nulls_last(), CtemCase.sla_due_at.asc(), CtemCase.id)
                    .limit(SLA_BREACHES_PER_SWEEP)
                )
            )
            .scalars()
            .all()
        )
        for case in rows:
            if not breached(case, now):
                continue
            case.sla_breached_at = now
            db.add(_event(case.id, SYSTEM_ACTOR, "sla_breached", now, to_value=case.severity, reason="SLA breached"))
            counts["sla_breached"] += 1
            if events is not None:
                # #6869: one id per SLA date, so the breach of a later SLA is never dropped as a repeat.
                sla = rules.as_utc(case.sla_due_at)
                marker = f"sla:{sla.isoformat()}" if sla else "sla"
                events.add(CASE_SLA_BREACHED, case_data(case), _event_id(CASE_SLA_BREACHED, case, marker))
                events.frame(case, "sla_breached", now)

    async def _merge() -> None:
        # #6914: a merged case leaves the list, so a cut pass needs no case to go on after.
        # #4094: the merges stop before the next group past the step's deadline.
        async def _duplicates(run: PassRun) -> None:
            counts["merged"] = await merge_open_duplicates(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _first_measurements(run: PassRun) -> None:
            # #3202: the per-asset first-measurement cases opened before the roll-up join their group's case.
            counts["merged"] += await merge_first_measurement_cases(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _coverage(run: PassRun) -> None:
            # #5587: the per-device coverage cases opened before the roll-up join their cause's case.
            counts["merged"] += await merge_coverage_cases(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        if await _writer():
            await _round("merge", _duplicates, _first_measurements, _coverage)

    async def _labels() -> None:
        counts["labelled"] = await backfill_product_labels(db)
        # #4213: the open CVE cases stored before #3949 / #3954 take the label and per-line fixes of their signals.
        counts["repaired"] = await repair_cve_cases(db, vertical=vertical, now=now)
        # #4331: every open CVE patch case takes one fix per affected product (signals and OpenCTI).
        counts["repaired"] += await repair_product_fixes(db, vertical=vertical, now=now)

    async def _announce() -> None:
        counts["announced"] = await announce_unannounced(db, events=events, now=now)

    async def _evidence_waits() -> None:
        # A case parked on an evidence request waits on a person, never in Analyzing; an answered one resumes.
        counts["evidence_waits"] = await sweep_evidence_waits(db, now=now)

    async def _stall() -> None:
        # #1736: an open case no gate and no reminder waits on is raised once per stall window.
        counts["stalled"] = await sweep_stalled(db, events=events, now=now, actor=SYSTEM_ACTOR)
        # #4385: a demo copy's gate card left unanswered past its lifetime is cancelled with a note on the copy.
        counts["demo_cards_expired"] = await expire_demo_cards(db, now=now)

    async def _data_context() -> None:
        async def _read(run: PassRun) -> None:
            # #5473: the open cryptography migration cases read their data context from the owner's sources.
            counts["data_context_read"] = await _sweep_data_context(
                db, vertical=vertical, now=now, deadline=step_deadline[0], run=run
            )

        await _round("data context", _read)

    async def _deadline_risks() -> None:
        # #3975: an open post-quantum readiness case covering a requirement at risk or overdue raises a decision.
        counts["deadline_risks"] = await _sweep_deadline_risks(db, events=events, now=now)

    async def _titles() -> None:
        # #6683: a title that ends with a device count follows the case, the inventory's later merges included.
        from app.services.ctem_case_title_count import recount_open_titles
        from app.services.ctem_exposure_title import retitle_open_drift_cases

        async def _exposures(run: PassRun) -> None:
            # #6700: first, since it is a few reads and the recount may use the whole deadline.
            counts["exposures_retitled"] = await retitle_open_drift_cases(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _counts(run: PassRun) -> None:
            counts["titles_recounted"] = await recount_open_titles(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        await _round("titles", _exposures, _counts)

    # #4084: the deadline the step running now reads (the sweep's own, or a forced step's floor).
    step_deadline: list[float | None] = [deadline]

    steps = {
        "opening": _opening,
        "owners": _owners,
        "retired": _retired,
        "declared": _declared,
        "sla": _sla,
        "merge": _merge,
        "labels": _labels,
        "announce": _announce,
        "evidence waits": _evidence_waits,
        "stall": _stall,
        "data context": _data_context,
        "deadline risks": _deadline_risks,
        "titles": _titles,
    }
    if deadline is None:
        for step in steps.values():
            await step()
        return counts

    def _at(step: str, done: int) -> None:
        if progress is not None:
            progress.update(step=step, steps_done=done)

    # #5584 reopen: the per-device control cases fold onto their control before the steps, on a floor of
    # their own, so a sweep that stops partial at its deadline still completes that repair (what the floor
    # leaves, the next sweep folds first again).
    _at("control fold", 0)
    if await _writer():
        folded = await merge_device_control_cases(
            db, vertical=vertical, events=events, now=now, deadline=time.monotonic() + CONTROL_FOLD_SECONDS
        )
        if folded:
            counts["merged"] += folded
            await db.commit()
            await publish_pending(events)
    order, stale, skipped = await _sweep_order(vertical)
    if skipped is not None:
        counts["skipped_step"] = skipped
    for position, index in enumerate(order):
        at = time.monotonic()
        # #4084: a step forced past the deadline (min_steps) gets a short floor of its own, so a step that
        # reads its deadline does some work instead of none, and still ends well inside the pass grace.
        step_deadline[0] = max(deadline, at + FORCED_STEP_SECONDS) if at >= deadline else deadline
        if position >= min_steps and at >= deadline:
            await _write_sweep_step(index, "next", vertical)
            counts["stopped_at_step"] = index
            counts["steps_done"] = position
            logger.info(
                "CTEM sweep of %s stopped at its deadline before step '%s' (%d of %d done); the next sweep resumes there",
                vertical,
                SWEEP_STEPS[index],
                position,
                len(order),
            )
            return counts
        _at(SWEEP_STEPS[index], position)
        # #4094: the stale step run again is marked so, so a second cancellation inside it skips it next time.
        await _write_sweep_step(index, STEP_RUNNING_AGAIN if index == stale else "running", vertical)
        await steps[SWEEP_STEPS[index]]()
        await db.commit()
        # The step is done once committed: a cancellation from here on counts it.
        _at(SWEEP_STEPS[index], position + 1)
        if (place := places.get(SWEEP_STEPS[index])) is not None:
            # #6914: only now, or a cancelled step would skip the cases whose close was rolled back. The mark of an
            # ended round lasts one cadence at most, so a sweep that never completes still runs the step again.
            lasts = PLACE_SECONDS if SWEEP_STEPS[index] in cut else sweep_seconds()
            await keep_place(vertical, SWEEP_STEPS[index], place, seconds=lasts)
        await publish_pending(events)
    left = next((index for index in order if SWEEP_STEPS[index] in cut), None)
    if left is not None:
        # #6596, #6914: run last and out of time, a step has work left: the sweep is not complete, so the next
        # cycle goes on with it instead of one cadence later.
        await _write_sweep_step(left, "next", vertical)
        counts["stopped_at_step"] = left
        counts["steps_done"] = len(order)
        logger.info(
            "CTEM sweep of %s: step '%s' was cut at the deadline with work left; the next sweep goes on there",
            vertical,
            SWEEP_STEPS[left],
        )
        return counts
    await _clear_sweep_step(vertical)
    for step_name in rounds:
        await keep_place(vertical, step_name, None)
    # #4084: a complete sweep says so in its counts, so its log line proves every step ran.
    counts["steps_done"] = len(order)
    return counts


#: #4063: the steps of a sweep with a deadline, in their order; the cursor names a step by its index.
SWEEP_STEPS = (
    "opening",
    "owners",
    "retired",
    "declared",
    "sla",
    "merge",
    "labels",
    "announce",
    "evidence waits",
    "stall",
    "data context",
    "deadline risks",
    "titles",
)
#: #4084: the time a step forced past the sweep's deadline (``min_steps``) may still spend, for the steps
#: that read a deadline; well under the pass grace (ctem_background_passes.PASS_GRACE_SECONDS).
FORCED_STEP_SECONDS = 5.0
#: #4094: the cursor state of a stale step run again: cancelled inside it once more, it is skipped next time.
STEP_RUNNING_AGAIN = "running-again"
#: #4063: the cursor of a sweep stopped at its deadline (``<vertical>`` field: ``<index>:next``, ``<index>:running``
#: or ``<index>:running-again``).
SWEEP_STEP_KEY = "ctem:cases:sweep-step:{vertical}"
#: How long a cursor is kept: past it the next sweep starts from the first step.
SWEEP_STEP_SECONDS = 6 * 3600


async def _sweep_order(vertical: str) -> tuple[list[int], int | None, int | None]:
    """#4063: the step indexes the sweep runs, from the cursor's step round to the one before it.

    A step left ``running`` (its sweep was cancelled inside it) is moved to the end, so the other
    steps run first. A step left ``running-again`` (#4094: cancelled inside it on two sweeps in a
    row) is skipped this time, so the other steps complete and the cursor clears; the next sweep
    runs it again from the start. Without Redis or a cursor: every step from the first.

    Answers the order, the stale step run again last (``None`` when none) and the skipped step.
    """
    count = len(SWEEP_STEPS)
    start, stale, skipped = 0, None, None
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        raw = await client.get(SWEEP_STEP_KEY.format(vertical=vertical))
        if raw is not None:
            text_value = raw.decode() if isinstance(raw, bytes) else str(raw)
            index_text, _sep, state = text_value.partition(":")
            index = int(index_text)
            if 0 <= index < count:
                start = index
                if state == "running":
                    stale = index
                elif state == STEP_RUNNING_AGAIN:
                    skipped = index
    except Exception:
        logger.debug("CTEM sweep cursor unreadable; the sweep starts from its first step", exc_info=True)
    order = [(start + offset) % count for offset in range(count)]
    if stale is not None:
        logger.warning(
            "CTEM sweep of %s: step '%s' did not end within the last sweep's budget; it runs last this time",
            vertical,
            SWEEP_STEPS[stale],
        )
        order = [*order[1:], stale]
    if skipped is not None:
        logger.warning(
            "CTEM sweep of %s: step '%s' was cancelled inside it on two sweeps in a row; it is skipped this time "
            "and the next sweep runs it again",
            vertical,
            SWEEP_STEPS[skipped],
        )
        order = [i for i in order if i != skipped]
    return order, stale, skipped


def _past_deadline(deadline: float | None) -> bool:
    """#4094: whether a step's ``time.monotonic()`` deadline has passed (``None``: never)."""
    return deadline is not None and time.monotonic() >= deadline


def _cut(run: PassRun | None) -> None:
    """#6914: tell the sweep, when it runs the pass, that the pass stopped at its deadline with work left."""
    if run is not None:
        run.cut = True


async def _write_sweep_step(index: int, state: str, vertical: str = "cyber") -> None:
    """#4063: keep the sweep's cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(SWEEP_STEP_KEY.format(vertical=vertical), f"{index}:{state}", ex=SWEEP_STEP_SECONDS)
    except Exception:
        logger.debug("CTEM sweep cursor not kept: Redis unavailable", exc_info=True)


async def _clear_sweep_step(vertical: str = "cyber") -> None:
    """#4063: a sweep that ran every step leaves no cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(SWEEP_STEP_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM sweep cursor not cleared: Redis unavailable", exc_info=True)


async def _sweep_data_context(
    db: AsyncSession, *, vertical: str, now: datetime, deadline: float | None, run: PassRun | None = None
) -> int:
    """The data context pass (#5473) in a savepoint: a failure is logged, the rest of the sweep stands."""
    from app.services import ctem_data_context_loop as data_loop

    try:
        if _is_postgres(db):
            async with db.begin_nested():
                return await data_loop.sweep(db, vertical=vertical, now=now, deadline=deadline, run=run)
        return await data_loop.sweep(db, vertical=vertical, now=now, deadline=deadline, run=run)
    except Exception:
        logger.exception("CTEM sweep: the data context pass failed, it runs again at the next tick")
        return 0


async def _sweep_deadline_risks(db: AsyncSession, *, events: PendingEvents | None, now: datetime) -> int:
    """The post-quantum deadline pass (#3975) in a savepoint: a failure is logged, the rest of the sweep stands."""
    from app.services import ctem_pqc_compliance as compliance

    pending = PendingEvents() if events is not None else None
    try:
        if _is_postgres(db):
            async with db.begin_nested():
                raised = await compliance.sweep_deadline_risks(db, events=pending, now=now)
        else:
            raised = await compliance.sweep_deadline_risks(db, events=pending, now=now)
    except Exception:
        logger.exception("CTEM sweep: the post-quantum deadline pass failed, it runs again at the next tick")
        return 0
    if events is not None and pending is not None:
        events.items.extend(pending.items)
        events.frames.extend(pending.frames)
        events.verticals.update(pending.verticals)
    return raised


#: Most open upgrade cases one sweep labels from their signals (#3485).
LABEL_BACKFILL_BATCH = 200


async def backfill_product_labels(db: AsyncSession, *, batch: int = LABEL_BACKFILL_BATCH) -> int:
    """Name the product of the open upgrade cases opened without one, from their signals (#3485).

    A dependency case opened from a Dependabot alert before #3485 has ``product_label`` null, so
    its version match reads no inventory row. Only a case with a signal that names an
    ``affected_package`` is read (capped at *batch*); the label is that package, scope kept.
    Answers how many cases were labelled. The caller commits.
    """
    from app.services.ctem_case_versions import product_label_of

    package = CtemSignal.evidence["affected_package"]
    # Only a JSON string with content names a package: a malformed value never holds a batch slot.
    names_package = (
        select(CtemSignal.id)
        .where(
            CtemSignal.case_id == CtemCase.id,
            func.json_typeof(package) == "string",
            func.btrim(package.astext) != "",
        )
        .exists()
    )
    cases = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.remediation_kind == "upgrade",
                    CtemCase.product_label.is_(None),
                    names_package,
                )
                .order_by(CtemCase.created_at, CtemCase.id)
                .limit(batch)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        return 0
    evidences: dict[uuid.UUID, list[Mapping[str, Any]]] = {}
    rows = await db.execute(
        select(CtemSignal.case_id, CtemSignal.evidence).where(CtemSignal.case_id.in_([c.id for c in cases]))
    )
    for case_id, evidence in rows.all():
        if isinstance(evidence, Mapping):
            evidences.setdefault(case_id, []).append(evidence)
    labelled = 0
    for case in cases:
        if label := product_label_of(evidences.get(case.id, [])):
            case.product_label = label
            labelled += 1
    return labelled


#: Most open CVE cases one sweep re-reads for the #4213 repair.
CVE_REPAIR_BATCH = 200
#: #4213: where the repair pass resumes (``<created_at ISO>|<case id>``), or ``done`` once a full scan ended.
CVE_REPAIR_CURSOR_KEY = "ctem:cases:cve-repair-4213:{vertical}"
#: How long a finished scan is not run again; the pass is idempotent, so a later scan only re-reads.
CVE_REPAIR_DONE_SECONDS = 24 * 3600
#: The reason of the history note a repaired case carries.
CVE_REPAIR_REASON = "repair #4213"


def repaired_cve_case(case: Any, signals: list[Any]) -> tuple[str, str] | None:
    """Re-derive an open CVE case's product label and per-line fixes from its attached signals (#4213, pure).

    #3949 and #3954 correct a case only when a signal joins it; a case opened before them keeps
    an outlier label and one collapsed fix. The same rules are replayed over every attached
    signal: the fixes their ``evidence.fixes`` name are merged per release line (a patch case
    only), then the CVE evidence product replaces the label when the fix map names it and not the
    label. ``fixed_version`` is cleared when a product has several lines, and a title that quotes
    the old label quotes the new one. Answers ``(before, after)`` summaries when the case changed,
    ``None`` when nothing did, so a second pass is a no-op. An upgrade case is never read.
    """
    if case.remediation_kind == "upgrade":
        return None
    before_label, before_fixes = case.product_label, dict(case.fixed_versions or {})
    fixes = before_fixes
    if case.remediation_kind == "patch":
        for signal in signals:
            evidence = getattr(signal, "evidence", None)
            if isinstance(evidence, dict) and signal_facts.signal_fixes_of(evidence):
                offered = _with_product_fixes(CaseFix(key="", kind="patch", title=""), evidence).fixed_versions
                fixes = merged_product_fixes(fixes, offered)
    if fixes != before_fixes:
        case.fixed_versions = fixes
        if any(isinstance(v, list) for v in fixes.values()):
            case.fixed_version = None
    if case.product_label:
        for signal in signals:
            if (weighted := cve_evidence_product(signal)) and _replaces_label(case, weighted):
                case.product_label = weighted[:200]
                break
    if case.product_label == before_label and fixes == before_fixes:
        return None
    if before_label and case.product_label != before_label and before_label in (case.title or ""):
        case.title = case.title.replace(before_label, case.product_label)[:COLUMN_MAX]

    return fixes_change(before_fixes, fixes, labels=(before_label, case.product_label))


async def _cve_repair_cursor(vertical: str) -> str | None:
    """#4213: the stored cursor of the repair pass, ``None`` without one or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(CVE_REPAIR_CURSOR_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM CVE case repair cursor unreadable; the pass starts from the oldest case", exc_info=True)
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def _write_cve_repair_cursor(vertical: str, value: str, seconds: int) -> None:
    """#4213: keep the repair pass's cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(CVE_REPAIR_CURSOR_KEY.format(vertical=vertical), value, ex=seconds)
    except Exception:
        logger.debug("CTEM CVE case repair cursor not kept: Redis unavailable", exc_info=True)


async def repair_cve_cases(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    now: datetime | None = None,
    batch: int = CVE_REPAIR_BATCH,
) -> int:
    """Replay the #3949 label and #3954 per-line fixes on the open CVE cases stored before them (#4213).

    Reads up to *batch* open ``new_vulnerability`` or ``patch`` cases (never an upgrade case), oldest
    first from a Redis cursor, with their attached signals, and applies :func:`repaired_cve_case`;
    each changed case gets one ``note`` event (old and new label and fixes, reason ``repair #4213``).
    A scan that reaches the last case is not run again for a day. Answers how many cases changed.
    The caller commits.
    """
    from sqlalchemy import and_, or_

    now = now or datetime.now(UTC)
    cursor = await _cve_repair_cursor(vertical)
    if cursor == "done":
        return 0
    query = select(CtemCase).where(
        CtemCase.vertical == vertical,
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.remediation_kind != "upgrade",
        or_(CtemCase.trigger_path == "new_vulnerability", CtemCase.remediation_kind == "patch"),
    )
    after_at, _sep, after_id = (cursor or "").partition("|")
    try:
        at, case_id = datetime.fromisoformat(after_at), uuid.UUID(after_id)
    except ValueError:
        at, case_id = None, None
    if at is not None and case_id is not None:
        query = query.where(or_(CtemCase.created_at > at, and_(CtemCase.created_at == at, CtemCase.id > case_id)))
    cases = list((await db.execute(query.order_by(CtemCase.created_at, CtemCase.id).limit(batch))).scalars().all())
    if len(cases) < batch:
        await _write_cve_repair_cursor(vertical, "done", CVE_REPAIR_DONE_SECONDS)
    else:
        last = cases[-1]
        await _write_cve_repair_cursor(vertical, f"{last.created_at.isoformat()}|{last.id}", SWEEP_STEP_SECONDS)
    if not cases:
        return 0
    signals: dict[uuid.UUID, list[CtemSignal]] = {}
    rows = await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in cases])))
    for signal in rows.scalars().all():
        if signal.case_id is not None:
            signals.setdefault(signal.case_id, []).append(signal)
    repaired = 0
    for case in cases:
        attached = signals.get(case.id)
        if not attached or (change := repaired_cve_case(case, attached)) is None:
            continue
        before, after = change
        db.add(_event(case.id, SYSTEM_ACTOR, "note", now, from_value=before, to_value=after, reason=CVE_REPAIR_REASON))
        repaired += 1
    return repaired


#: #4331: where the per-product fix pass resumes (``<created_at ISO>|<case id>``), or ``done``.
PRODUCT_FIX_CURSOR_KEY = "ctem:cases:product-fixes-4331:{vertical}"
#: How long a finished scan is not run again: a case opened since is read within this delay (its
#: signals' own fixes are folded at once, on open and on join; OpenCTI's within this delay).
PRODUCT_FIX_DONE_SECONDS = 3600
#: Most open patch cases one sweep re-reads for the #4331 pass.
PRODUCT_FIX_BATCH = 100
#: The reason of the history note a case whose per-product fixes changed carries.
PRODUCT_FIX_REASON = "repair #4331: one fix per affected product"


def repaired_product_fixes(
    case: Any, signals: list[Any], opencti: Mapping[str, Any] | None, runs: Iterable[str] = ()
) -> tuple[str, str] | None:
    """Fold every product a CVE patch case's signals and OpenCTI fix into its map (#4331, pure).

    :func:`case_product_fixes` over the attached *signals* and the OpenCTI ``remediates``
    Software of their CVEs; the label then lists every product (:func:`products_label`) and a
    title that quotes the old label quotes the new one. ``fixed_version`` is cleared once the map
    holds several products or lines. Answers ``(before, after)`` summaries when the case changed,
    ``None`` when nothing did, so a second pass is a no-op. Any other case is never read. *runs*: the builds the
    devices run, kept first when the products are bounded (#6721).
    """
    if case.remediation_kind != "patch":
        return None
    before_label, before_fixes = case.product_label, dict(case.fixed_versions or {})
    fixes = case_product_fixes(before_fixes, signals, opencti, runs)
    label = products_label(fixes, before_label)
    if fixes == before_fixes and label == before_label:
        return None
    case.fixed_versions = fixes
    if not shares_one_fix(fixes):
        case.fixed_version = None
    case.product_label = label
    if before_label and label != before_label and before_label in (case.title or ""):
        case.title = case.title.replace(before_label, label or "", 1)[:COLUMN_MAX]

    return fixes_change(before_fixes, fixes, labels=(before_label, label))


async def _product_fix_cursor(vertical: str) -> str | None:
    """#4331: the stored cursor of the per-product fix pass, ``None`` without one or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(PRODUCT_FIX_CURSOR_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM product fix cursor unreadable; the pass starts from the oldest case", exc_info=True)
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def _write_product_fix_cursor(vertical: str, value: str, seconds: int) -> None:
    """#4331: keep the per-product fix pass's cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(PRODUCT_FIX_CURSOR_KEY.format(vertical=vertical), value, ex=seconds)
    except Exception:
        logger.debug("CTEM product fix cursor not kept: Redis unavailable", exc_info=True)


async def _opencti_product_fixes(db: AsyncSession, cves: list[str]) -> Mapping[str, Any]:
    """#4331: per CVE, the products and fixes OpenCTI's ``remediates`` Software give, ``{}`` when unread.

    Read with the account that reads the platform's system signals (``default_scenario_reader``),
    once for the batch's CVEs; a read that fails or has no reader answers ``{}``, so the pass
    still folds the signals' own fixes. Never raises.
    """
    if not cves:
        return {}
    try:
        from app.services import ctem_cve_software
        from app.services.ctem_scope_gate_store import default_scenario_reader

        async with db.begin_nested():
            reader = await default_scenario_reader(db)
        found: dict[str, Any] = {}
        for start in range(0, len(cves), ctem_cve_software.MAX_CVES):
            chunk, how = await ctem_cve_software.cve_product_fixes(
                db, reader, cves[start : start + ctem_cve_software.MAX_CVES]
            )
            if how != ctem_cve_software.LOOKUP_READ:
                logger.info("CTEM product fix pass: OpenCTI not read (%s); signal fixes only", how)
                break
            found.update(chunk)
        return found
    except Exception:
        logger.info("CTEM product fix pass: OpenCTI read failed; signal fixes only", exc_info=True)
        return {}


async def repair_product_fixes(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    now: datetime | None = None,
    batch: int = PRODUCT_FIX_BATCH,
) -> int:
    """Give every open CVE patch case one fix per affected product (#4331).

    Reads up to *batch* open ``patch`` cases, oldest first from a Redis cursor, their attached
    signals, and once for the batch the products and fixes OpenCTI's ``remediates`` Software give
    for their CVEs (read before any write), then applies :func:`repaired_product_fixes`; each
    changed case gets one ``note`` event (old and new label and fixes, reason
    :data:`PRODUCT_FIX_REASON`). A scan that reaches the last case rests for
    :data:`PRODUCT_FIX_DONE_SECONDS`, so a case opened since is read within that delay. Answers
    how many cases changed. The caller commits.
    """
    from sqlalchemy import and_, or_

    now = now or datetime.now(UTC)
    cursor = await _product_fix_cursor(vertical)
    if cursor == "done":
        return 0
    query = select(CtemCase).where(
        CtemCase.vertical == vertical,
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.remediation_kind == "patch",
    )
    after_at, _sep, after_id = (cursor or "").partition("|")
    try:
        at, case_id = datetime.fromisoformat(after_at), uuid.UUID(after_id)
    except ValueError:
        at, case_id = None, None
    if at is not None and case_id is not None:
        query = query.where(or_(CtemCase.created_at > at, and_(CtemCase.created_at == at, CtemCase.id > case_id)))
    cases = list((await db.execute(query.order_by(CtemCase.created_at, CtemCase.id).limit(batch))).scalars().all())
    if len(cases) < batch:
        await _write_product_fix_cursor(vertical, "done", PRODUCT_FIX_DONE_SECONDS)
    else:
        last = cases[-1]
        await _write_product_fix_cursor(vertical, f"{last.created_at.isoformat()}|{last.id}", SWEEP_STEP_SECONDS)
    if not cases:
        return 0
    signals: dict[uuid.UUID, list[CtemSignal]] = {}
    rows = await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in cases])))
    for signal in rows.scalars().all():
        if signal.case_id is not None:
            signals.setdefault(signal.case_id, []).append(signal)
    cves = list(dict.fromkeys(c for s in (x for v in signals.values() for x in v) if (c := signal_facts.signal_cve(s))))
    opencti = await _opencti_product_fixes(db, cves)
    repaired = 0
    builds: dict[Any, list[str]] = {}
    for case in cases:
        attached = signals.get(case.id)
        if not attached:
            continue
        named = {c for s in attached if (c := signal_facts.signal_cve(s))}
        offered = fix_count(case.fixed_versions) + sum(len(opencti.get(c) or ()) for c in named)
        offered += sum(len(signal_facts.signal_fixes_of(getattr(s, "evidence", None))) for s in attached)
        if case.organization_id not in builds and (runs := await builds_past_bound(db, case.organization_id, offered)):
            builds[case.organization_id] = runs
        runs = builds.get(case.organization_id, [])
        if (change := repaired_product_fixes(case, attached, opencti, runs)) is not None:
            before, after = change
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    from_value=before,
                    to_value=after,
                    reason=PRODUCT_FIX_REASON,
                )
            )
            repaired += 1
        repaired += await _record_set_apart(db, case, attached, now=now)
    return repaired


#: #4331: the reason of the history note that names the members no affected product runs on.
SET_APART_REASON = "set apart #4331: no affected product read on these members"


def set_apart_note(names: list[str], last: str | None) -> str | None:
    """#4331: the ``to_value`` of the set-apart note for *names*, ``None`` when *last* already says it (pure)."""
    text = (", ".join(sorted(dict.fromkeys(names), key=fold)) or "none")[:COLUMN_MAX]
    return None if text == (last or ("none" if not names else None)) else text


async def _record_set_apart(db: AsyncSession, case: CtemCase, signals: list[Any], *, now: datetime) -> int:
    """#4331: one ``note`` event naming the members of a patch case no affected product runs on, when it changed.

    #7056: the members are those the case's table sets apart, read by its own rule
    (``ctem_case_unaffected_close.set_apart_members``), so the history and the table name the same devices. A read that
    is not whole writes nothing: the next pass does.
    Nothing is removed from the signal links. Answers 1 when a note was written. Never raises.
    """
    from app.services import ctem_case_unaffected_close as unaffected_close
    from app.services import ctem_case_versions as case_versions

    if not case_versions.patch_products(case):
        return 0
    try:
        async with db.begin_nested():
            apart = await unaffected_close.set_apart_members(db, case, signals)
            if apart is None:
                return 0
            last = (
                await db.execute(
                    select(CtemCaseEvent.to_value)
                    .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.reason == SET_APART_REASON)
                    .order_by(CtemCaseEvent.at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    except Exception:  # the inventory never breaks the sweep
        logger.info("CTEM set-apart read unavailable for case %s", case.id, exc_info=True)
        return 0
    text = set_apart_note(apart, last)
    if text is None:
        return 0
    db.add(_event(case.id, SYSTEM_ACTOR, "note", now, to_value=text, reason=SET_APART_REASON))
    return 1


async def open_waiting(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None,
    now: datetime,
    counts: dict[str, int],
    deadline: float | None = None,
) -> bool:
    """Open the cases of up to ``SWEEP_BATCH`` waiting confirmed signals, oldest sighting first; adds to *counts*.

    True when the pass stopped on the per-minute opening budget (#2570,
    ``ctem_case_opening.take_opening_token``): the rest waits for the next pass.

    The caller checked :func:`ctem_case_opening.may_open_waiting` and commits. The switch is read
    again before every signal: an administrator who pauses case opening mid-pass stops the pass at
    the next signal, not after the batch (#2536).
    """
    from app.services import ctem_case_opening as case_opening

    waiting = (
        (
            await db.execute(
                select(CtemSignal).where(waits_for_case()).order_by(CtemSignal.last_seen_at.asc()).limit(SWEEP_BATCH)
            )
        )
        .scalars()
        .all()
    )
    for signal in waiting:
        if deadline is not None and time.monotonic() >= deadline:
            logger.info("CTEM case opening of %s: the pass reached its deadline; the rest of the batch waits", vertical)
            break
        if not await case_opening.is_on(db, vertical):
            logger.info("CTEM case opening paused for %s mid-pass; the rest of the batch waits", vertical)
            break
        if await case_opening.budget_left(vertical) == 0:
            logger.info("CTEM case opening of %s: the per-minute budget is spent; the rest waits", vertical)
            return True
        before = len(events.items) if events is not None else 0
        frames_before = len(events.frames) if events is not None else 0
        # Read before the savepoint: its rollback expires the signal, and a lazy refresh on an
        # AsyncSession raises MissingGreenlet inside the handler, which would stop the whole pass.
        signal_id = signal.id
        # One savepoint per signal: a signal that cannot be opened is skipped, never the whole pass.
        try:
            async with db.begin_nested():
                case = await open_from_signal(db, signal, vertical=vertical, events=events, now=now)
        except Exception:
            if events is not None:
                del events.items[before:]
                del events.frames[frames_before:]
            counts["skipped"] += 1
            logger.warning("CTEM case not opened for signal %s; skipped this sweep", signal_id, exc_info=True)
            continue
        if case is None:
            continue
        opened = events is not None and len(events.items) > before
        counts["opened" if opened else "joined"] += 1
    return False


def duplicate_groups(cases: list[Any]) -> list[list[Any]]:
    """The open cases that hold one fix, grouped, oldest first, groups of two or more only (#2558, pure).

    Two cases hold one fix when, once each key is spelled canonically (:func:`canonical_key`), they
    share their primary key (``keys[0]``), or share a key and the same ``remediation_kind``; sharing is
    transitive, so three cases joined two by two are one group. #6408: a key one case holds only as a
    secondary key (left by an earlier fold or join) never groups it with a case of another fix kind,
    so a per-cause coverage case is never folded into a control case that merely carries its cause key.
    """
    parent: dict[int, int] = {i: i for i in range(len(cases))}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[tuple[str, str], int] = {}

    def join(index: int, slot: tuple[str, str]) -> None:
        if slot in owner:
            parent[root(index)] = root(owner[slot])
        else:
            owner[slot] = index

    for index, case in enumerate(cases):
        keys = list(case.keys or [])
        if keys:
            join(index, ("primary", canonical_key(keys[0])))
        kind = str(getattr(case, "remediation_kind", None) or "")
        for key in keys:
            join(index, (f"kind:{kind}", canonical_key(key)))
    groups: dict[int, list[Any]] = {}
    for index, case in enumerate(cases):
        groups.setdefault(root(index), []).append(case)

    def age(case: Any) -> tuple[datetime, str]:
        created = rules.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
        return created, str(case.id)

    return [sorted(g, key=age) for g in groups.values() if len(g) > 1]


def duplicate_refile_note(waiting: list[Any]) -> str:
    """The survivor's note when a merged duplicate was waiting for a decision (#6408): which cases, and why."""
    named = ", ".join(f"{c.id} ({(getattr(c, 'title', None) or '').strip()[:80]})" for c in waiting[:5])
    more = f" and {len(waiting) - 5} more" if len(waiting) > 5 else ""
    return (
        f"{len(waiting)} merged duplicate case(s) were waiting for a remediation decision: {named}{more} (#6408). "
        "Their open decision cards ended with the merge; one decision naming every member of this case is "
        "filed again. Answers already given are kept."
    )


async def merge_open_duplicates(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    fold_counts: dict[str, int] | None = None,
    run: PassRun | None = None,
) -> int:
    """Fold every open case of a fix another open case already holds into the oldest one; how many folded (#2558).

    The repair of the cases two concurrent openings wrote before the key lock
    (:func:`hold_key_lock`): ``ctem_cases_store.merge_cases`` moves the keys, members,
    history and signals to the survivor, which keeps its state, owner and SLA, and
    records a system ``merge`` event. The caller commits.

    #6408: a merged duplicate that was waiting for a decision loses its card with the merge, so the
    survivor's open remediation decisions are superseded and its loop asked again
    (:func:`supersede_after_fold`), never a bare cancel.

    #5409: then an open per-device patch case (``patch:asset/...`` keys only) whose signals name exactly
    one CVE is folded into the open patch case of that CVE (or, with none, the per-device cases of one
    CVE into the oldest, re-keyed on the CVE); the most urgent severity and the earliest SLA are kept,
    and the tickets follow ``merge_cases``, so one CVE holds one ticket.

    #5558: last, an open per-device patch case whose signals name two CVEs or more and one common
    named fix (:func:`device_fix_of`) is folded into the open case of that fix (or, with none, the
    per-device cases of one fix into the oldest, re-keyed and retitled on the fix), the same way.

    #5572: after each per-device patch fold the survivor's open remediation decisions are superseded
    and the loop asked again (:func:`supersede_after_fold`), so one card names every member device;
    *fold_counts* (the boot repair's) receives the cards superseded and the loop requests written.
    """
    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    by_org: dict[uuid.UUID, list[CtemCase]] = {}
    for case in rows:
        by_org.setdefault(case.organization_id, []).append(case)
    merged = 0
    for organization_id, cases in by_org.items():
        gone: set[uuid.UUID] = set()
        for group in duplicate_groups(cases):
            if _past_deadline(deadline):
                # #4094: the groups left wait for the next sweep.
                _cut(run)
                return merged
            survivor, others = group[0], group[1:]
            # #6408: read before the fold removes them: a merged case waiting for a decision has its card
            # cancelled by the merge, so the survivor's loop is asked to decide again for the moved members.
            waiting = [c for c in others if getattr(c, "state", None) == "waiting_decision"]
            if not await _fold_cases(db, organization_id, vertical, survivor, others, DUPLICATE_MERGE_REASON, now):
                continue
            gone.update(c.id for c in others)
            merged += len(others)
            logger.info("CTEM case %s took %s duplicate open case(s) of its fix", survivor.id, len(others))
            if waiting:
                await supersede_after_fold(
                    db, survivor, len(others), events, now, fold_counts, note=duplicate_refile_note(waiting)
                )
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5409: an open per-device patch case whose only relevant CVE has an open patch case is folded into it.
        # #5606: a CVE scoping placed below the bar is never a fold target, and a survivor an earlier sweep
        # re-keyed on one is folded again; the CVEs a device's other signals name count too.
        left = [c for c in cases if c.id not in gone]
        below_bar = await below_bar_cves(db, organization_id, vertical)
        candidates = [c for c in left if fold_candidate(c, below_bar)]
        device_cves, device_fixes = await _device_patch_case_reads(db, candidates)
        related, related_fixes, kev = await device_related_reads(db, candidates)
        for case in candidates:
            own = device_cves.get(case.id) or []
            if not relevant_cves(own, below_bar) and related.get(case.id):
                device_cves[case.id] = list(dict.fromkeys([*own, *related[case.id]]))
            if case.id not in device_fixes and case.id in related_fixes:
                device_fixes[case.id] = related_fixes[case.id]
        for survivor, others, cve in device_patch_folds(left, device_cves, below_bar, kev):
            if _past_deadline(deadline):
                _cut(run)
                return merged
            rekey = fold_candidate(survivor, below_bar)
            if not await _fold_keeping_urgency(
                db, organization_id, vertical, survivor, others, DEVICE_MERGE_REASON, now
            ):
                continue
            gone.update(c.id for c in others)
            if rekey:
                # No open case of the CVE: the oldest per-device case becomes it, its device keys kept as aliases.
                key = _bounded_key(f"patch:vulnerability/{cve.lower()}")
                rest = drop_below_bar_keys([k for k in survivor.keys or [] if k != key], below_bar)
                survivor.keys = [key, *rest]
                survivor.title = f"Patch {cve}"[:COLUMN_MAX]
                note_rekeyed_cves(db, survivor, [cve], kev, now)
                # #5640: the rekeyed survivor names its devices too, once its title is a rule's again.
                from app.services.ctem_patch_case_title import retitle_patch_case

                await retitle_patch_case(db, survivor, now=now)
            await supersede_after_fold(db, survivor, len(others), events, now, fold_counts)
            merged += len(others)
            logger.info("CTEM case %s took %s per-device patch case(s) of its CVE", survivor.id, len(others))
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5606: single-CVE cases (CVE-keyed included) one named fix closes become one case of that fix.
        left = [c for c in cases if c.id not in gone]
        single = [c for c in left if is_single_cve_case(c) is not None]
        fix_cases = [c for c in left if any(str(k).startswith(FIX_KEY_PREFIX) for k in c.keys or [])]
        # A fold needs two cases of one fix: one single-CVE case alone with no fix case reads nothing.
        case_fixes = await _cve_case_fix_reads(db, single) if len(single) + len(fix_cases) > 1 and single else {}
        for survivor, others, fix in cve_fix_folds(left, case_fixes, below_bar):
            if _past_deadline(deadline):
                _cut(run)
                return merged
            rekey = fix.key not in (survivor.keys or [])
            if not await _fold_keeping_urgency(
                db, organization_id, vertical, survivor, others, CVE_FIX_MERGE_REASON, now
            ):
                continue
            gone.update(c.id for c in others)
            if rekey:
                survivor.keys = [fix.key, *(k for k in survivor.keys or [] if k != fix.key)]
                old = survivor.title or ""
                survivor.title = fix.title
                from app.services.ctem_decision_retitle import refresh_open_decisions

                await refresh_open_decisions(db, survivor.id, old, fix.title)
            await supersede_after_fold(db, survivor, len(others), events, now, fold_counts)
            merged += len(others)
            logger.info("CTEM case %s took %s single-CVE case(s) of its fix (#5606)", survivor.id, len(others))
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5558: an open per-device patch case of several CVEs closed by one named fix joins that fix's case.
        left = [c for c in cases if c.id not in gone]
        for survivor, others, fix in device_fix_folds(left, device_cves, device_fixes, below_bar):
            if _past_deadline(deadline):
                _cut(run)
                return merged
            rekey = fold_candidate(survivor, below_bar)
            if not await _fold_keeping_urgency(db, organization_id, vertical, survivor, others, FIX_MERGE_REASON, now):
                continue
            if rekey:
                # No open case of the fix: the oldest per-device case becomes it, its device keys kept as aliases.
                rest = drop_below_bar_keys([k for k in survivor.keys or [] if k != fix.key], below_bar)
                survivor.keys = [fix.key, *rest]
                survivor.title = fix.title
            gone.update(c.id for c in others)
            await supersede_after_fold(db, survivor, len(others), events, now, fold_counts)
            merged += len(others)
            logger.info("CTEM case %s took %s per-device patch case(s) of its fix", survivor.id, len(others))
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5584: an open per-device control case joins the case of its control or fleet-wide fix.
        left = [c for c in cases if c.id not in gone]
        folded = await _fold_device_controls(
            db, organization_id, vertical, left, events=events, now=now, deadline=deadline, fold_counts=fold_counts
        )
        if folded is None:
            _cut(run)
            return merged
        merged += folded
    return merged


async def merge_device_control_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    fold_counts: dict[str, int] | None = None,
) -> int:
    """Fold or re-key the open per-device control cases of *vertical* on their control (#5584 reopen).

    The control part of :func:`merge_open_duplicates` alone: the budgeted sweep runs it before its
    steps (:data:`CONTROL_FOLD_SECONDS`), so a sweep that stops partial at its deadline still brings
    the per-device control cases onto their control case; a deadline hit leaves the rest to the next
    sweep, which runs it first again. Answers how many cases were folded or re-keyed. The caller commits.
    """
    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    by_org: dict[uuid.UUID, list[CtemCase]] = {}
    for case in rows:
        by_org.setdefault(case.organization_id, []).append(case)
    done = 0
    for organization_id, cases in by_org.items():
        if not any(is_device_control_case(c) or control_case_key(c) for c in cases):
            continue
        folded = await _fold_device_controls(
            db, organization_id, vertical, cases, events=events, now=now, deadline=deadline, fold_counts=fold_counts
        )
        if folded is None:
            break
        done += folded
    return done


async def _fold_device_controls(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    cases: list[CtemCase],
    *,
    events: PendingEvents | None,
    now: datetime,
    deadline: float | None,
    fold_counts: dict[str, int] | None,
) -> int | None:
    """The #5584 control folds of one organization's open cases; how many cases folded or re-keyed.

    ``None`` when the deadline passed before a fold (the folds left wait for the next sweep). A fold
    with no other case (a lone per-device case, #5584 reopen) re-keys and retitles the case on its
    control or fix: the devices failing that control join it as their signals arrive, by the key.
    After every fold or re-key the case's open remediation card is superseded and the loop asked
    once for one card naming every member device (:func:`supersede_after_fold`); an answered card
    and an accepted-risk case are never touched.
    """
    devices = [c for c in cases if is_device_control_case(c)]
    controls = await _device_control_case_reads(db, devices) if devices else {}
    done = 0
    seen: set[uuid.UUID] = set()
    for survivor, others, fix in device_control_folds(cases, controls):
        if _past_deadline(deadline):
            return None
        rekey = is_device_control_case(survivor)
        if others and not await _fold_keeping_urgency(
            db, organization_id, vertical, survivor, others, CONTROL_MERGE_REASON, now
        ):
            continue
        if rekey:
            # No open case of the control: the oldest per-device case becomes it, its device keys kept.
            await hold_key_lock(db, organization_id, vertical, fix.key)
            if not others and not await _held_for_rekey(db, survivor):
                continue
            survivor.keys = [fix.key, *(k for k in survivor.keys or [] if k != fix.key)]
            old = survivor.title or ""
            survivor.title = fix.title
            from app.services.ctem_decision_retitle import refresh_open_decisions

            await refresh_open_decisions(db, survivor.id, old, fix.title)
            db.add(
                _event(
                    survivor.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    to_value=fix.key[:COLUMN_MAX],
                    reason=f"{CONTROL_REKEY_REASON}: {old[:200]} -> {fix.title}",
                )
            )
        seen.add(survivor.id)
        joined = await _join_loose_control_signals(db, organization_id, survivor, fix, events=events, now=now)
        joined += await _record_control_members(db, survivor, fix, now=now, deadline=deadline)
        await supersede_after_fold(db, survivor, len(others) + joined, events, now, fold_counts)
        done += len(others) or 1
        logger.info(
            "CTEM case %s took %s per-device control case(s) of its control%s (#5584)",
            survivor.id,
            len(others),
            ", re-keyed on it" if rekey else "",
        )
        if events is not None:
            events.verticals.add(vertical)
            events.frame(survivor, "merge", now)
    # #5584 review: a case already keyed on its control (re-keyed by an earlier build, or opened on the
    # key) is never a fold candidate; its reading's devices are recorded here, every sweep, until all
    # are members (each pass adds at most CONTROL_MEMBERS_PER_FOLD, a recorded device is skipped).
    for case in cases:
        if case.id in seen:
            continue
        key = control_case_key(case)
        if key is None:
            continue
        if _past_deadline(deadline):
            return None
        fix = CaseFix(key=key, kind="restore_control", title=case.title or "")
        recorded = await _record_control_members(db, case, fix, now=now, deadline=deadline)
        if not recorded:
            continue
        await supersede_after_fold(db, case, recorded, events, now, fold_counts)
        done += 1
        logger.info("CTEM case %s took %s member device(s) of its control reading (#5584)", case.id, recorded)
        if events is not None:
            events.verticals.add(vertical)
            events.frame(case, "merge", now)
    return done


def control_case_key(case: Any) -> str | None:
    """The control or fleet-wide fix key an open control case is keyed on, else ``None`` (#5584 review, pure)."""
    if getattr(case, "remediation_kind", None) != "restore_control" or is_first_measurement_case(case):
        return None
    for key in getattr(case, "keys", None) or []:
        if str(key).startswith((CONTROL_KEY_PREFIX, CONTROL_FIX_KEY_PREFIX)):
            return str(key)
    return None


#: Why the sweep folded a per-device control case into the case of its control or fix (#5584).
CONTROL_MERGE_REASON = "per-device control case of the same control (#5584)"
#: The history note of a per-device control case re-keyed on its control or fix (#5584 reopen).
CONTROL_REKEY_REASON = "re-keyed from one device to its control or fleet-wide fix (#5584)"
#: #5584 reopen: the time the budgeted sweep gives the control folds before its steps.
CONTROL_FOLD_SECONDS = 5.0
#: #5584 reopen: the case history kinds whose text may name the control of a per-device case.
_CONTROL_EVENT_KINDS: tuple[str, ...] = ("side_finding", "note", "signal", "created")


#: #5584 reopen: most loose control signals one control fold reads to join its case.
LOOSE_CONTROL_BATCH = 500


async def _join_loose_control_signals(
    db: AsyncSession,
    organization_id: uuid.UUID,
    case: CtemCase,
    fix: CaseFix,
    *,
    events: PendingEvents | None,
    now: datetime,
) -> int:
    """Join to *case* the confirmed ``control_decay`` signals of other devices naming its control; how many.

    #5584 reopen: a device whose signal waits outside any case (opening paused, a drain not run yet)
    becomes a member of the control's case at the fold, as a new signal would by the case key. The
    join is :func:`join_case`'s: a signal that opens no case, or a vertical whose opening is paused,
    stays as it is. Never raises (logged); the caller commits.
    """
    try:
        rows = list(
            (
                await db.execute(
                    select(CtemSignal)
                    .where(
                        CtemSignal.organization_id == organization_id,
                        CtemSignal.trigger_path == "control_decay",
                        CtemSignal.state == "confirmed",
                        CtemSignal.case_id.is_(None),
                    )
                    .order_by(CtemSignal.created_at.asc())
                    .limit(LOOSE_CONTROL_BATCH)
                )
            )
            .scalars()
            .all()
        )
        joined = 0
        matching = [s for s in rows if (named := control_fix_of(s)) is not None and named.key == fix.key]
        if not matching:
            return 0
        async with db.begin_nested():
            for signal in matching:
                if await join_case(db, signal, case, events=events, now=now):
                    joined += 1
        return joined
    except Exception:
        logger.warning("CTEM case %s: loose control signals not joined (#5584)", case.id, exc_info=True)
        return 0


#: #5584 reopen 2: the source of the member signals a control reading's device list records.
CONTROL_MEMBER_SOURCE = "ctem-control-reading"


def control_member_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """The evidence of one member signal recorded from a control reading (#5584 reopen 2, pure).

    The reading's evidence without its device lists (each member names itself), marked as taken
    from the reading: :func:`control_fix_of` reads the same control, fix or health state from it,
    so the member lands on the control's case by its key. The case the reading itself was found on is
    left out too (#6543): the member names the case that records it.
    """

    def strip(value: Any, depth: int = 0) -> Any:
        if isinstance(value, dict) and depth <= 3:
            return {k: strip(v, depth + 1) for k, v in value.items() if k not in _CONTROL_DEVICE_KEYS}
        if isinstance(value, list) and depth <= 3:
            return [strip(v, depth + 1) for v in value]
        return value

    kept: dict[str, Any] = {k: strip(v, 1) for k, v in evidence.items() if k not in _CONTROL_DEVICE_KEYS}
    kept.pop("found_on_case", None)
    kept["member_of_control_reading"] = True
    return kept


async def _members_held_elsewhere(
    db: AsyncSession, case: CtemCase, fix: CaseFix, recorded: dict[str, list[uuid.UUID]]
) -> set[str]:
    """The devices of *recorded* (device: the signals its side findings name) to record again on *case* (#6543).

    A device recorded on the case is a member of it only when its signal is: one whose every signal is
    attached to another case, none of them under the key of this control, was taken by another control's
    case before the key named the control. A signal in no case yet (the gate, the opening) still counts,
    and so does one already recorded under this control's key: recording it again would change nothing
    and add one more history event each sweep. No read when *recorded* is empty.
    """
    from app.services import ctem_signals

    ids = {signal_id for named in recorded.values() for signal_id in named}
    if not ids:
        return set()
    rows = (
        await db.execute(
            select(CtemSignal.id, CtemSignal.case_id, CtemSignal.dedupe_key).where(
                CtemSignal.organization_id == case.organization_id, CtemSignal.id.in_(ids)
            )
        )
    ).all()
    stored = {signal_id: (case_id, key) for signal_id, case_id, key in rows}
    control = fix.key.partition(":")[2]
    out: set[str] = set()
    for device, named in recorded.items():
        own_key = ctem_signals.control_member_key(device, control)
        held = [stored[signal_id] for signal_id in named if signal_id in stored]
        if held and all(at is not None and at != case.id and key != own_key for at, key in held):
            out.add(device)
    return out


def _signal_ref_id(ref: Any) -> uuid.UUID | None:
    """The signal id of a ``signal:<id>`` history reference, else ``None`` (pure)."""
    kind, _, value = str(ref or "").partition(":")
    try:
        return uuid.UUID(value) if kind == SIGNAL_SOURCE else None
    except ValueError:
        return None


#: #5584 reopen 4: member records one control fold still tries past its deadline, so a late source read moves.
CONTROL_MEMBERS_PAST_DEADLINE = 20
#: #5584 reopen 4: the floor the member records of one control case get after its source read.
CONTROL_MEMBER_SECONDS = 4.0


async def _record_control_members(
    db: AsyncSession, case: CtemCase, fix: CaseFix, *, now: datetime, deadline: float | None = None
) -> int:
    """Record one member signal per device the control reading of *case* lists as failing; how many (#5584 reopen 2).

    The reading is the evidence of a signal of the case, or of a side finding in its history, that
    names *fix* (:func:`control_fix_of`) and lists devices (:func:`control_devices`). Each device
    with no signal yet is recorded as a side finding of the case (a ``control_decay`` signal on
    the asset, the reading's control in its evidence): the gate decides it and it joins the case
    by the control's key, as a new device of the source would. A device already recorded is a
    re-sighting and adds nothing, unless its signal is attached to another control's case
    (:func:`_members_held_elsewhere`, #6543): it is then recorded again, as this control's own.
    A count with no device list adds nothing. Never raises (logged).

    #5584 reopen 4: with *deadline* (a ``time.monotonic()`` value) the recording stops once it and a
    floor of :data:`CONTROL_MEMBER_SECONDS` have passed and :data:`CONTROL_MEMBERS_PAST_DEADLINE`
    members were tried, so the fold ends inside
    the sweep's budget and its commit keeps them; the next sweep records the rest.
    """
    from app.services import ctem_case_side_findings as side

    try:
        readings: list[dict[str, Any]] = []
        signals = (
            await db.execute(select(CtemSignal.evidence, CtemSignal.subject_ref).where(CtemSignal.case_id == case.id))
        ).all()
        members = {str(ref or "").strip().lower() for _evidence, ref in signals}
        readings += [e for e, _ref in signals if isinstance(e, dict)]
        history = (
            await db.execute(
                select(CtemCaseEvent.reason, CtemCaseEvent.to_value, CtemCaseEvent.issue).where(
                    CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == side.EVENT_KIND
                )
            )
        ).all()
        attached = set(members)
        elsewhere: dict[str, list[uuid.UUID]] = {}
        refused: dict[str, int] = {}
        for reason, *rest in history:
            to_value = rest[0] if rest else side.RECORDED
            try:
                data = json.loads(reason or "{}")
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("source") or "") == CONTROL_MEMBER_SOURCE:
                # #5584 reopen 4: only a RECORDED member counts; a refused one is tried again here, at
                # most CONTROL_MEMBER_RETRIES times, so a device the intake keeps refusing adds no event each sweep.
                subject = str(data.get("subject") or "").strip().lower()
                if to_value != side.UNRECORDED:
                    members.add(subject)
                    signal_id = _signal_ref_id(rest[1] if len(rest) > 1 else None)
                    if signal_id is not None and subject not in attached:
                        elsewhere.setdefault(subject, []).append(signal_id)
                else:
                    refused[subject] = refused.get(subject, 0) + 1
            elif isinstance(data.get("evidence"), dict):
                readings.append(data["evidence"])
        members -= await _members_held_elsewhere(db, case, fix, elsewhere)
        from types import SimpleNamespace

        changed = 0
        details: dict[str, dict[str, str]] = {}
        listed: list[tuple[list[str], dict[str, Any]]] = []
        for evidence in readings:
            devices = control_devices(evidence)
            named = control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=evidence))
            if devices and named is not None and named.key == fix.key:
                listed.append((devices, control_member_evidence(evidence)))
                break
        if not listed:
            # #5584 reopen 3: no reading lists its devices (a count alone): they are read from the source.
            from app.services import ctem_control_source_members as source_members

            source_evidence = source_members.member_evidence(fix.key)
            if source_evidence is not None:
                answer = await source_members.read_source(db, fix.key)
                if answer is not None and answer.lookback_days:
                    # #6852: the kept answer holds the activity; the threshold is this organization's own.
                    from app.services.ctem.assets.live_devices import stale_after_days

                    stale_days = await stale_after_days(db, case.organization_id)
                    answer = source_members.within_threshold(answer, fix.key, stale_days, now=now)
                if answer is not None and not answer.pending:
                    await _note_source_read(db, case, fix.key, answer, now=now)
                    if answer.read:
                        await _retitle_control_case(db, case, fix.key, answer, now=now)
                if answer is not None and answer.read:
                    # #5987: the read is the members' truth: recovered members close, returning ones reopen.
                    changed += await _reconcile_control_members(db, case, fix.key, answer, now=now)
                if answer is not None and answer.read and answer.devices:
                    listed.append((list(answer.devices), source_evidence))
                    details = dict(getattr(answer, "details", None) or {})
        recorded = 0
        tried = 0
        # A source read can spend the fold's floor waiting: the members get a short floor of their own.
        members_deadline = None if deadline is None else max(deadline, time.monotonic() + CONTROL_MEMBER_SECONDS)
        for devices, member_evidence in listed:
            for device in devices:
                if recorded >= CONTROL_MEMBERS_PER_FOLD:
                    break
                if tried >= CONTROL_MEMBERS_PAST_DEADLINE and _past_deadline(members_deadline):
                    logger.info(
                        "CTEM case %s: %s member device(s) recorded before the fold deadline; the next sweep "
                        "records the rest (#5584)",
                        case.id,
                        recorded,
                    )
                    break
                if device.lower() in members or refused.get(device.lower(), 0) >= CONTROL_MEMBER_RETRIES:
                    continue
                members.add(device.lower())
                tried += 1
                finding = side.SideFinding(
                    subject=device,
                    subject_kind="asset",
                    trigger_path="control_decay",
                    source=CONTROL_MEMBER_SOURCE,
                    evidence=control_device_facts(member_evidence, details.get(device.lower()), now=now),
                )
                _event_row, why = await side.record(db, case, finding, actor=SYSTEM_ACTOR, now=now)
                if why is None:
                    recorded += 1
        if recorded:
            # #5987: a device newly listed joins the case now (the gate confirmed it), not only as a side finding.
            changed += await _join_loose_control_signals(db, case.organization_id, case, fix, events=None, now=now)
        return recorded + changed
    except Exception:
        logger.warning("CTEM case %s: control reading members not recorded (#5584)", case.id, exc_info=True)
        return 0


#: #5584 reopen 4: how many times a member the intake refused is recorded again before it is left out.
CONTROL_MEMBER_RETRIES = 3
#: #5987: the ``reason`` lead of a member closed because the control read shows it healthy.
CONTROL_MEMBER_RECOVERED = "recovered on the control read"
#: #6852: the ``reason`` lead of a sensor health member the read closed: its sensor sent activity within the
#: threshold, or its health state changed. Neither says the sensor reports now, so it is never called recovered.
SENSOR_MEMBER_LEFT = "left the case on the control read"
#: #5987: the ``reason`` lead of a closed member the control read lists failing again.
CONTROL_MEMBER_FAILING_AGAIN = "failing again on the control read"
#: #6544: the ``reason`` lead of a coverage gap an earlier control read closed without measuring it.
COVERAGE_GAP_NOT_MEASURED = "reopened, a control read does not measure coverage"


def _days_since(value: str, now: datetime) -> int | None:
    """Whole days from the ISO 8601 *value* to *now*, ``None`` when it is not a time (#5987, pure)."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0, (now - at).days)


def control_device_facts(evidence: dict[str, Any], info: dict[str, str] | None, *, now: datetime) -> dict[str, Any]:
    """*evidence* with what the control read knows of one device (#5987, pure).

    ``device_id`` (the source's machine id, the asset is resolved by it), ``last_seen`` (a check-in),
    ``sensor_last_event`` (its last sensor activity), ``days_silent`` since that activity and, on a sensor
    health control, the line saying the stale-device policy does not apply. With no activity known,
    ``sensor_activity`` says so and no silence is counted: a check-in is no activity (#6852).
    """
    from app.services import ctem_control_source_members as source_members

    out = dict(evidence)
    info = info or {}
    for key in ("device_id", "last_seen", "sensor_last_event"):
        if info.get(key):
            out[key] = str(info[key])[:100]
    since = out.get("sensor_last_event")
    days = _days_since(str(since), now) if since else None
    if days is not None:
        out["days_silent"] = days
        out.pop("sensor_activity", None)
    elif info:
        out.pop("days_silent", None)
        none_in = info.get("no_activity_days")
        out["sensor_activity"] = f"none in the last {none_in} days" if none_in else "not known"
    if out.get("health_status"):
        out["stale_policy"] = source_members.STALE_POLICY_LINE
    return out


async def _closed_by_control_reconcile(db: AsyncSession, case: CtemCase, issues: list[str]) -> set[str]:
    """The member *issues* of *case* whose latest close or reopen event is a control reconcile's close (#5987).

    Only those may reopen: when a read lists their device again, or once for a coverage gap the read
    never measured (#6544). A member another pass closed (the retired-asset pass of
    ``ctem_case_asset_retire`` for an archived, retired or decommissioned asset, a person) stays closed
    even when the source still lists the device. One read, none when *issues* is empty.
    """
    if not issues:
        return set()
    rows = (
        await db.execute(
            select(CtemCaseEvent.issue, CtemCaseEvent.reason)
            .where(
                CtemCaseEvent.case_id == case.id,
                CtemCaseEvent.kind.in_(("issue_closed", "issue_reopened")),
                CtemCaseEvent.issue.in_(issues),
            )
            .order_by(CtemCaseEvent.at.asc())
        )
    ).all()
    latest: dict[str, str] = {}
    for issue, reason in rows:
        latest[str(issue)] = str(reason or "")
    return {i for i, reason in latest.items() if reason.startswith((CONTROL_MEMBER_RECOVERED, SENSOR_MEMBER_LEFT))}


def control_read_measures(signal: Any, case: Any, key: str) -> bool:
    """Whether a read of the control *key* says anything about *signal*, a member of *case* (#6544, pure).

    The scoped join (#6400) puts coverage gaps, and before #6828 signals of other controls, on a control case: the
    read never measured those. It speaks for a ``control_decay`` signal whose evidence names its control
    (:func:`control_fix_of`), and for one naming no control that the case was keyed on before it was
    re-keyed on its control (its per-device key is kept in the case's keys).
    """
    if getattr(signal, "trigger_path", None) != "control_decay":
        return False
    named = control_fix_of(signal)
    if named is not None:
        return named.key == key
    own = fix_of(signal).key
    return own.startswith(PER_ASSET_CONTROL_PREFIX) and own in (getattr(case, "keys", None) or [])


def control_read_ends(signal: Any, case: Any) -> bool:
    """Whether the read of a control of *case* closes its member *signal* once healthy (pure, #7240)."""
    from app.services import ctem_control_source_members as source_members

    keys = getattr(case, "keys", None) or []
    return any(source_members.member_evidence(k) is not None and control_read_measures(signal, case, k) for k in keys)


async def _reconcile_control_members(db: AsyncSession, case: CtemCase, key: str, answer: Any, *, now: datetime) -> int:
    """Close the members *answer* (a control read) shows healthy, reopen those it lists again; how many (#5987).

    A member is an asset signal of *case* the read measures (:func:`control_read_measures`, #6544): a
    coverage gap or a signal of another control that joined by scope is left to its own source or a
    person, and never counts as a member. One the read no longer lists closes its member issue with the
    read as evidence (source, time, status), and so does one whose sensor sent activity within the silence
    threshold, with the time of that activity (#6852); a closed one the read lists again reopens. A read cut at
    the source's page cap, or one that would close every open member (the control passing: the
    validation decides that), closes nothing. A closed member reopens only when this reconcile closed
    it (:func:`_closed_by_control_reconcile`): a retired asset the source still lists stays closed.
    A ``blind_spot`` issue an earlier reconcile closed reopens once, whatever the read lists (#6544).
    Each member listed gets the read's facts on its
    evidence. Never raises (logged); the caller commits.
    """
    from app.services import ctem_control_source_members as source_members

    try:
        failing = {str(d).strip().lower() for d in answer.devices}
        details = dict(getattr(answer, "details", None) or {})
        signals = (
            (
                await db.execute(
                    select(CtemSignal).where(CtemSignal.case_id == case.id, CtemSignal.subject_kind == "asset")
                )
            )
            .scalars()
            .all()
        )
        issues = {
            str(m.external_id): m
            for m in (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.source == SIGNAL_SOURCE)
                )
            )
            .scalars()
            .all()
        }
        held = [(s, issues[str(s.id)]) for s in signals if str(s.id) in issues]
        rows = [(s, m) for s, m in held if control_read_measures(s, case, key)]
        gaps = [(s, m) for s, m in held if s.trigger_path == "blind_spot" and not m.open]
        recovered = [(s, m) for s, m in rows if m.open and str(s.subject_ref or "").strip().lower() not in failing]
        open_count = sum(1 for _s, m in rows if m.open)
        # #6852: the cap is on what the source lists, the devices left out of the members included.
        capped = answer.listed >= source_members.MAX_DEVICES
        if capped or (recovered and len(recovered) >= open_count):
            recovered = []
        control = key[len(CONTROL_KEY_PREFIX) :] if key.startswith(CONTROL_KEY_PREFIX) else key
        read_at = getattr(answer, "tried_at", "") or now.isoformat()
        left_out = {d.strip().lower() for d in answer.left_out}
        changed = 0
        for signal, member in recovered:
            member.open = False
            changed += 1
            name = str(signal.subject_ref or "").strip().lower()
            read = f"{source_members.SOURCE_LABEL} read at {read_at}"
            if name in left_out:
                reason = (
                    f"{SENSOR_MEMBER_LEFT}: last sensor activity {details[name]['sensor_last_event']}, within the "
                    f"{answer.threshold_days}-day silence threshold of {control}, {read}, {signal.subject_ref}"
                )
            elif control.startswith(source_members.SENSOR_HEALTH_CONTROL):
                reason = (
                    f"{SENSOR_MEMBER_LEFT}: {read} no longer lists it for {control}, which alone does not show "
                    f"sensor activity, {signal.subject_ref}"
                )
            else:
                reason = f"{CONTROL_MEMBER_RECOVERED}: {read} shows {signal.subject_ref} not listed for {control}"
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_closed",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{signal.id}",
                    reason=reason[:300],
                )
            )
        reopenable = await _closed_by_control_reconcile(
            db,
            case,
            [
                f"{SIGNAL_SOURCE}:{s.id}"
                for s, m in rows
                if not m.open and str(s.subject_ref or "").strip().lower() in failing
            ]
            + [f"{SIGNAL_SOURCE}:{s.id}" for s, _m in gaps],
        )
        for signal, member in gaps:
            if f"{SIGNAL_SOURCE}:{signal.id}" not in reopenable:
                continue
            member.open = True
            changed += 1
            reason = (
                f"{COVERAGE_GAP_NOT_MEASURED}: the {source_members.SOURCE_LABEL} read of {control} that closed "
                f"this issue says nothing about the coverage gap of {signal.subject_ref}"
            )
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{signal.id}",
                    reason=reason[:300],
                )
            )
        for signal, member in rows:
            name = str(signal.subject_ref or "").strip().lower()
            if name not in failing:
                continue
            evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
            refreshed = control_device_facts(evidence, details.get(name), now=now)
            if refreshed != evidence:
                signal.evidence = refreshed
            if member.open or f"{SIGNAL_SOURCE}:{signal.id}" not in reopenable:
                continue
            member.open = True
            changed += 1
            reason = f"{CONTROL_MEMBER_FAILING_AGAIN}: {source_members.SOURCE_LABEL} read at {read_at} lists {signal.subject_ref} for {control}"
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{signal.id}",
                    reason=reason[:300],
                )
            )
        if changed:
            logger.info(
                "CTEM case %s: %s member(s) reconciled with the control read of %s (#5987)", case.id, changed, control
            )
        return changed
    except Exception:
        logger.warning("CTEM case %s: control members not reconciled (#5987)", case.id, exc_info=True)
        return 0


#: #5584 reopen 4: the ``from_value`` of the one note a control case keeps about its source read.
SOURCE_READ_NOTE = "control source read"


def source_read_text(key: str, answer: Any) -> str:
    """The plain words a control case shows about its source read (#5584 reopen 4, pure)."""
    from app.services import ctem_control_source_members as source_members

    control = key[len(CONTROL_KEY_PREFIX) :] if key.startswith(CONTROL_KEY_PREFIX) else key
    label = source_members.SOURCE_LABEL
    tried = f" Last tried {answer.tried_at}." if getattr(answer, "tried_at", "") else ""
    if answer.read:
        count = len(answer.devices)
        noun = "device" if count == 1 else "devices"
        text_ = f"{label} reports {count} {noun} failing {control}"
        if answer.telemetry_error:
            # In the first sentence: the history row shows that one alone.
            return f"{text_}, none left out as the last sensor activity was not read: {answer.telemetry_error}.{tried}"
        if not answer.threshold_days:
            return f"{text_}.{tried}"
        # #6852: what the source lists, what was left out and why.
        window = min(answer.threshold_days, answer.lookback_days)
        text_ += (
            f": {answer.listed} listed, {len(answer.left_out)} left out with sensor activity in the last {window} days, "
            f"{count} silent."
        )
        if window < answer.threshold_days:
            text_ += (
                f" The silence threshold is {answer.threshold_days} days, but only {window} days of activity are kept: "
                f"a device with none in that time counts as silent."
            )
        return f"{text_}{tried}"
    return f"The failing devices of {control} could not be read from {label}: {answer.error}.{tried}"


async def _note_source_read(db: AsyncSession, case: CtemCase, key: str, answer: Any, *, now: datetime) -> None:
    """Keep ONE note on *case* saying how its source was last read (#5584 reopen 4). Never raises.

    The note is written once and refreshed in place (its time and words), so the case page shows the
    source, the failing count or the reason it was not read, and when it was last tried, without one
    more history line per sweep.
    """
    try:
        text_ = source_read_text(key, answer)
        row = (
            (
                await db.execute(
                    select(CtemCaseEvent).where(
                        CtemCaseEvent.case_id == case.id,
                        CtemCaseEvent.kind == "note",
                        CtemCaseEvent.from_value == SOURCE_READ_NOTE,
                    )
                )
            )
            .scalars()
            .first()
        )
        state = "read" if answer.read else "not read"
        if row is None:
            db.add(
                _event(case.id, SYSTEM_ACTOR, "note", now, from_value=SOURCE_READ_NOTE, to_value=state, reason=text_)
            )
        elif row.reason != text_ or row.to_value != state:
            row.reason, row.to_value, row.at = text_, state, now
    except Exception:
        logger.warning("CTEM case %s: source read note not written (#5584)", case.id, exc_info=True)


def control_case_title(key: str, answer: Any) -> str:
    """The readable title of a control case read from its source (#5584 reopen 4, pure).

    The control's name (the source's configuration name) and its failing device count; the control id
    stands in only when the source names nothing. Never a device alias.
    """
    control = key[len(CONTROL_KEY_PREFIX) :] if key.startswith(CONTROL_KEY_PREFIX) else key
    name = " ".join(str(getattr(answer, "name", "") or "").split()) or control
    count = len(getattr(answer, "devices", None) or [])
    noun = "device" if count == 1 else "devices"
    return f"Restore the control {name} ({count} {noun} failing)"[:COLUMN_MAX]


async def _retitle_control_case(db: AsyncSession, case: CtemCase, key: str, answer: Any, *, now: datetime) -> None:
    """Retitle a configuration control case from its source read, and its open card (#5584 reopen 4). Never raises.

    Only a Defender configuration check (``scid-NNNN``) is retitled: its name and count come from the
    source. The open decision cards are rewritten on the new title (:func:`refresh_open_decisions`).
    """
    from app.services import ctem_control_source_members as source_members

    found = source_members.source_control(key)
    if found is None or found[0] != "scid":
        return
    title = control_case_title(key, answer)
    old = case.title or ""
    if title == old:
        return
    try:
        from app.services.ctem_decision_retitle import refresh_open_decisions

        case.title = title
        await refresh_open_decisions(db, case.id, old, title)
    except Exception:
        logger.warning("CTEM case %s: control title not refreshed (#5584)", case.id, exc_info=True)


async def _device_control_case_reads(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, CaseFix]:
    """``{case id: fix}``: the one control fix the signals of a per-device control case name (#5584).

    A signal naming none (:func:`control_fix_of`) is left out (#5584 reopen: the expiry signal of the
    device names no check, its reading does); two signals naming different ones leave the case
    absent. A case whose signals name none reads its control from the text of its history (a side
    finding, a note, the opening reason: :data:`_CONTROL_EVENT_KINDS`), the same way, one control only.
    """
    if not cases:
        return {}
    from types import SimpleNamespace

    rows = (
        await db.execute(
            select(CtemSignal.case_id, CtemSignal.trigger_path, CtemSignal.evidence).where(
                CtemSignal.case_id.in_([c.id for c in cases])
            )
        )
    ).all()
    fixes: dict[uuid.UUID, list[CaseFix]] = {}
    for case_id, path, evidence in rows:
        fix = control_fix_of(SimpleNamespace(trigger_path=path, evidence=evidence))
        if fix is not None:
            fixes.setdefault(case_id, []).append(fix)
    unnamed = [c.id for c in cases if c.id not in fixes]
    if unnamed:
        events = (
            await db.execute(
                select(CtemCaseEvent.case_id, CtemCaseEvent.reason, CtemCaseEvent.evidence).where(
                    CtemCaseEvent.case_id.in_(unnamed), CtemCaseEvent.kind.in_(_CONTROL_EVENT_KINDS)
                )
            )
        ).all()
        for case_id, reason, evidence in events:
            fix = control_fix_of_text(reason, evidence)
            if fix is not None:
                fixes.setdefault(case_id, []).append(fix)
    return {case_id: named[0] for case_id, named in fixes.items() if len({f.key for f in named}) == 1}


def control_fix_of_text(*texts: Any) -> CaseFix | None:
    """The control fix the text of a case history event names, ``None`` when none (#5584 reopen, pure).

    A side finding event holds its finding as JSON (its evidence then reads as for a signal); any
    other text is read for a Defender configuration id (``scid-NNNN``) alone.
    """
    from types import SimpleNamespace

    for value in texts:
        if not value:
            continue
        evidence: Any = value
        if isinstance(value, str) and value.lstrip().startswith("{"):
            try:
                data = json.loads(value)
            except ValueError:
                data = None
            if isinstance(data, dict):
                evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else data
        if not isinstance(evidence, dict):
            evidence = {"summary": evidence}
        fix = control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=evidence))
        if fix is not None:
            return fix
    return None


def device_control_folds(cases: list[Any], controls: dict[Any, CaseFix]) -> list[tuple[Any, list[Any], CaseFix]]:
    """``(survivor, [per-device control cases], fix)`` the sweep folds (#5584, pure).

    A per-device control case (:func:`is_device_control_case`) whose signals name one control or fix
    (*controls*) joins the open case keyed on it (the oldest when several hold it). With none, the
    per-device cases of one control fold into the oldest, which the caller re-keys and retitles; a lone
    one is re-keyed alone (``others`` empty, #5584 reopen), so the next device failing the control
    joins it by its key instead of opening its own case.
    """

    def age(case: Any) -> tuple[datetime, str]:
        created = rules.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
        return created, str(case.id)

    ordered = sorted(cases, key=age)
    prefixes = (CONTROL_KEY_PREFIX, CONTROL_FIX_KEY_PREFIX, CONTROL_SCENARIO_PREFIX)
    by_key: dict[str, Any] = {}
    for case in ordered:
        for key in case.keys or []:
            if str(key).startswith(prefixes):
                by_key.setdefault(key, case)
    groups: dict[str, list[Any]] = {}
    fix_of_key: dict[str, CaseFix] = {}
    for case in ordered:
        fix = controls.get(case.id)
        if fix is None or not is_device_control_case(case):
            continue
        groups.setdefault(fix.key, []).append(case)
        fix_of_key.setdefault(fix.key, fix)
    folds: list[tuple[Any, list[Any], CaseFix]] = []
    for key, devices in groups.items():
        target = by_key.get(key)
        if target is not None:
            folds.append((target, devices, fix_of_key[key]))
        else:
            folds.append((devices[0], devices[1:], fix_of_key[key]))
    return folds


#: Why the sweep folded a per-device patch case into the patch case of its CVE (#5409).
DEVICE_MERGE_REASON = "per-device patch case of the same CVE (#5409)"
#: Why the sweep folded a per-device patch case into the case of the one fix its CVEs share (#5558).
FIX_MERGE_REASON = "per-device patch case of the same fix (#5558)"
#: The prefix of the remediation decision a fold supersedes on its survivor (#5572).
REMEDIATION_DECISION_PREFIX = "ctem:remediation:"
#: The result of a survivor's open remediation decision a device fold superseded (#5572).
SUPERSEDED_DECISION_RESULT = (
    "Cancelled by the platform: per-device case(s) were folded into this case (#5572); one decision naming "
    "every member device is filed again by the case loop."
)
#: The ``loop_requested`` reason written on a survivor after a device fold (#5572).
FOLD_REFILE_REASON = "per-device case(s) folded in: one remediation decision naming every member device (#5572)"


async def supersede_after_fold(
    db: AsyncSession,
    survivor: CtemCase,
    folded: int,
    events: PendingEvents | None,
    now: datetime,
    counts: dict[str, int] | None = None,
    note: str | None = None,
) -> int:
    """After a device fold, supersede the survivor's open remediation decisions and ask the loop again (#5572).

    The survivor's open ``ctem:remediation:<id>`` cards were asked before the members joined: each is
    cancelled by the platform (never a person's cancel, ``work_item_case_decision_fold.platform_cancel``)
    and one ``loop_requested`` row asks the loop to file one decision naming every member device. A card
    a person answered is no longer open and is never touched; a card a run holds is left to it. A note on
    the survivor names what was folded (*note* replaces it: the boot repair of a fold made before the
    upgrade names why). Answers how many cards were superseded; never raises.
    """
    from app.services import ctem_cases_store as store
    from app.services.ctem_decision_retarget import open_decisions
    from app.services.work_item_case_decision_fold import platform_cancel

    superseded = 0
    try:
        async with db.begin_nested():
            for item in await open_decisions(db, str(survivor.id)):
                key = str(getattr(item, "correlation_key", None) or "")
                if key != f"{REMEDIATION_DECISION_PREFIX}{survivor.id}":
                    continue
                if getattr(item, "status", None) in ("claimed", "in_progress") and getattr(
                    item, "claimed_by_run_id", None
                ):
                    continue
                platform_cancel(item, SUPERSEDED_DECISION_RESULT, now)
                superseded += 1
            db.add(
                _event(
                    survivor.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    reason=note
                    or (
                        f"{folded} per-device case(s) folded into this case (#5572); "
                        f"{superseded} open remediation decision(s) superseded, one decision naming every member "
                        "device is filed again. Answers already given are kept."
                    ),
                )
            )
            history = (await store.events_of(db, [survivor.id])).get(survivor.id, [])
            asked = request_loop(
                db, events, survivor, actor=SYSTEM_ACTOR, reason=FOLD_REFILE_REASON, history=history, now=now
            )
    except Exception:
        logger.warning("CTEM case %s: decisions not superseded after a fold", survivor.id, exc_info=True)
        return 0
    if counts is not None:
        counts["superseded"] = counts.get("superseded", 0) + superseded
        counts["requested"] = counts.get("requested", 0) + int(asked)
    return superseded


async def _fold_keeping_urgency(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    survivor: CtemCase,
    others: list[CtemCase],
    reason: str,
    now: datetime,
) -> bool:
    """:func:`_fold_cases`, then, as for any join, the most urgent severity and the earliest SLA win (#5409).

    #6450: a folded case scoped ``proven not affected`` gives neither, as in ``merge_cases``.
    """
    from app.services.ctem_case_scoping_origin import not_affected_cases

    settled = await not_affected_cases(db, [c.id for c in others])
    joined = [survivor, *(c for c in others if c.id not in settled)]
    severities = [c.severity for c in joined if c.severity in _SEVERITY_RANK]
    slas = [due for c in joined if (due := rules.as_utc(c.sla_due_at)) is not None]
    if not await _fold_cases(db, organization_id, vertical, survivor, others, reason, now):
        return False
    urgency = case_due.urgency_of(survivor)
    if severities:
        survivor.severity = min(severities, key=severity_rank)
    if slas:
        case_due.move_sla(survivor, min(slas))
    if (moved := case_due.moved_event(survivor, urgency, now)) is not None:
        db.add(moved)
    return True


async def _held_for_rekey(db: AsyncSession, case: CtemCase) -> bool:
    """Lock and read again an open case a sweep re-keys with no other case folded into it (#7243).

    A fold does it in ``merge_cases``. False (logged) leaves the case to the next sweep: another transaction
    holds it past the lock wait, merged it away or closed it. In a savepoint, so the pass goes on.
    """
    from app.services import ctem_cases_store as store

    try:
        async with db.begin_nested():
            held = await store.locked_cases(db, [case.id], organization_id=case.organization_id, vertical=case.vertical)
    except Exception:
        logger.warning("CTEM case %s not re-keyed; the next sweep retries", case.id, exc_info=True)
        return False
    return case.id in held and case.state in OPEN_STATES


async def _fold_cases(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    survivor: CtemCase,
    others: list[CtemCase],
    reason: str,
    now: datetime,
) -> bool:
    """Merge *others* into *survivor* under every key's lock, in a savepoint; False when it failed (logged)."""
    from app.services import ctem_cases_store as store

    try:
        async with db.begin_nested():
            for key in sorted({canonical_key(k) for c in [survivor, *others] for k in c.keys or []}):
                await hold_key_lock(db, organization_id, vertical, key)
            await store.merge_cases(
                db,
                organization_id=organization_id,
                vertical=vertical,
                target_id=survivor.id,
                source_ids=[c.id for c in others],
                actor=SYSTEM_ACTOR,
                reason=reason,
                now=now,
            )
    except Exception:
        logger.warning("CTEM duplicate cases of %s not merged; the next sweep retries", survivor.id, exc_info=True)
        return False
    return True


def is_device_patch_case(case: Any) -> bool:
    """Whether *case* is a patch case keyed on a device alone (``patch:asset/...`` keys only, #5409, pure)."""
    keys = list(case.keys or [])
    return (
        getattr(case, "remediation_kind", None) == "patch"
        and bool(keys)
        and all(k.startswith("patch:asset/") for k in keys)
    )


async def _device_patch_case_reads(
    db: AsyncSession, cases: list[CtemCase]
) -> tuple[dict[uuid.UUID, list[str]], dict[uuid.UUID, CaseFix]]:
    """``({case id: [CVE, ...]}, {case id: fix})`` of the per-device patch cases, from their signals.

    The first map holds the distinct CVEs the signals of each case name (#5409); the second the one
    fix every signal of a case names (:func:`device_fix_of`, #5558), absent when one names none or
    two signals name different fixes.
    """
    if not cases:
        return {}, {}
    from types import SimpleNamespace

    rows = (
        await db.execute(
            select(CtemSignal.case_id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label).where(
                CtemSignal.case_id.in_([c.id for c in cases])
            )
        )
    ).all()
    found: dict[uuid.UUID, list[str]] = {}
    fixes: dict[uuid.UUID, list[CaseFix | None]] = {}
    for case_id, evidence, ref, label in rows:
        signal = SimpleNamespace(evidence=evidence, subject_ref=ref, subject_label=label, subject_kind="asset")
        # #5572: a side finding recorded before S1 names its CVE in the evidence text only.
        named = signal_cves(signal) or text_cves(evidence)
        found[case_id] = list(dict.fromkeys([*found.get(case_id, []), *named]))
        fixes.setdefault(case_id, []).append(device_fix_of(signal))
    common: dict[uuid.UUID, CaseFix] = {}
    for case_id, named_fixes in fixes.items():
        keys = {f.key if f is not None else None for f in named_fixes}
        first = named_fixes[0]
        if first is not None and len(keys) == 1:
            common[case_id] = first
    return found, common


def _case_age(case: Any) -> tuple[datetime, str]:
    created = rules.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
    return created, str(case.id)


def cve_of_key(key: str) -> str | None:
    """The CVE id a ``patch:vulnerability/<cve>`` key names, upper case, else ``None`` (#5606, pure)."""
    if not isinstance(key, str) or not key.startswith("patch:vulnerability/"):
        return None
    found = CVE_ID.search(key)
    return found.group(0).upper() if found else None


def relevant_cves(
    named: list[str], below_bar: frozenset[str] | set[str], kev: frozenset[str] | set[str] = frozenset()
) -> list[str]:
    """*named* without the CVEs scored below the bar, the known-exploited ones first, order kept (#5606, pure)."""
    kept = [c for c in named if c not in below_bar]
    return [c for c in kept if c in kev] + [c for c in kept if c not in kev]


def is_below_bar_survivor(case: Any, below_bar: frozenset[str] | set[str]) -> bool:
    """Whether *case* is a per-device patch case an earlier sweep re-keyed on a below-bar CVE (#5606, pure).

    Before #5606 the #5409 fold re-keyed the oldest per-device case on whichever single CVE its signals
    still named, scored or not: such a case holds device keys and CVE keys only, every CVE of them
    below the bar (no fix key). It is folded again like a per-device case.
    """
    if not below_bar or getattr(case, "remediation_kind", None) != "patch":
        return False
    keys = [k for k in case.keys or [] if isinstance(k, str)]
    devices = [k for k in keys if k.startswith(DEVICE_KEY_PREFIX)]
    others = [k for k in keys if not k.startswith(DEVICE_KEY_PREFIX)]
    cves = [cve_of_key(k) for k in others]
    return bool(devices) and bool(others) and all(c is not None and c in below_bar for c in cves)


def fold_candidate(case: Any, below_bar: frozenset[str] | set[str] = frozenset()) -> bool:
    """A per-device patch case (#5409), or one an earlier sweep re-keyed on a below-bar CVE (#5606, pure)."""
    return is_device_patch_case(case) or is_below_bar_survivor(case, below_bar)


def drop_below_bar_keys(
    keys: list[str], below_bar: frozenset[str] | set[str], keep: set[str] | None = None
) -> list[str]:
    """*keys* without the ``patch:vulnerability`` keys of a below-bar CVE, except those in *keep* (#5606, pure)."""
    kept = keep or set()
    return [k for k in keys if k in kept or (cve_of_key(k) or "") not in below_bar]


def device_patch_folds(
    cases: list[Any],
    device_cves: dict[Any, list[str]],
    below_bar: frozenset[str] | set[str] = frozenset(),
    kev: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[Any, list[Any], str]]:
    """``(survivor, [per-device patch cases], CVE)`` the sweep folds (#5409, pure).

    A per-device patch case (:func:`fold_candidate`) whose signals name exactly one CVE that passed
    scoping (the case row records none: the CVE is read from its signals; #5606: a CVE in *below_bar*
    is never a fold target, so a case naming one relevant CVE beside below-bar ones still qualifies)
    joins the open patch case keyed on that CVE (the oldest when several hold it). With no such case,
    two or more per-device cases of one CVE fold into the oldest of them, which the caller re-keys on
    the CVE. One naming two relevant CVEs or none stays as it is (the fix fold may take it).
    """
    by_cve: dict[str, Any] = {}
    for case in sorted(cases, key=_case_age):
        for key in case.keys or []:
            canonical = canonical_key(key)
            if canonical.startswith("patch:vulnerability/cve-") and not fold_candidate(case, below_bar):
                by_cve.setdefault(canonical, case)
    groups: dict[str, list[Any]] = {}
    for case in sorted(cases, key=_case_age):
        if not fold_candidate(case, below_bar):
            continue
        named = relevant_cves(device_cves.get(case.id) or [], below_bar, kev)
        if len(named) != 1:
            continue
        groups.setdefault(named[0], []).append(case)
    folds: list[tuple[Any, list[Any], str]] = []
    for cve, devices in groups.items():
        target = by_cve.get(f"patch:vulnerability/{cve.lower()}")
        if target is not None:
            folds.append((target, devices, cve))
        elif len(devices) > 1:
            folds.append((devices[0], devices[1:], cve))
    return folds


def device_fix_folds(
    cases: list[Any],
    device_cves: dict[Any, list[str]],
    device_fixes: dict[Any, CaseFix],
    below_bar: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[Any, list[Any], CaseFix]]:
    """``(survivor, [per-device patch cases], fix)`` the sweep folds (#5558, pure).

    A per-device patch case (:func:`fold_candidate`) whose signals name two CVEs or more and
    one common named fix (*device_fixes*, read from its signals) joins the open case keyed on that
    fix (the oldest when several hold it). With no such case, two or more per-device cases of one fix
    fold into the oldest of them, which the caller re-keys and retitles on the fix. A case naming one
    relevant CVE (the #5409 fold) or no common fix stays as it is. #5606: a case whose CVEs were all
    scored below the bar (*below_bar*) joins its fix's case too, never a case keyed on such a CVE.
    """
    ordered = sorted(cases, key=_case_age)
    by_key: dict[str, Any] = {}
    for case in ordered:
        for key in case.keys or []:
            if key.startswith(FIX_KEY_PREFIX):
                by_key.setdefault(key, case)
    groups: dict[str, list[Any]] = {}
    fix_of_key: dict[str, CaseFix] = {}
    for case in ordered:
        fix = device_fixes.get(case.id)
        if fix is None or not fold_candidate(case, below_bar):
            continue
        named = device_cves.get(case.id) or []
        # A case of one relevant CVE is the #5409 fold's, unless it also names a below-bar CVE (#5606):
        # then the CVE fold found no open case of the relevant CVE and the fix is the next target.
        if not named or (len(relevant_cves(named, below_bar)) == 1 and not set(named) & set(below_bar)):
            continue
        groups.setdefault(fix.key, []).append(case)
        fix_of_key.setdefault(fix.key, fix)
    folds: list[tuple[Any, list[Any], CaseFix]] = []
    for key, devices in groups.items():
        target = by_key.get(key)
        others = [d for d in devices if d is not target]
        if target is not None and others:
            folds.append((target, others, fix_of_key[key]))
        elif target is None and len(devices) > 1:
            folds.append((devices[0], devices[1:], fix_of_key[key]))
    return folds


def is_single_cve_case(case: Any) -> str | None:
    """The CVE of an open patch case keyed on one CVE (device and fix keys aside), else ``None`` (#5606, pure)."""
    if getattr(case, "remediation_kind", None) != "patch":
        return None
    keys = [k for k in case.keys or [] if isinstance(k, str) and not k.startswith(DEVICE_KEY_PREFIX)]
    cves = {c for k in keys if (c := cve_of_key(k))}
    if len(cves) != 1 or any(cve_of_key(k) is None and not k.startswith(FIX_KEY_PREFIX) for k in keys):
        return None
    return next(iter(cves))


def cve_fix_folds(
    cases: list[Any],
    case_fixes: dict[Any, CaseFix],
    below_bar: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[Any, list[Any], CaseFix]]:
    """``(survivor, [single-CVE cases], fix)``: the single-CVE cases one named fix closes, folded (#5606, pure).

    An open patch case keyed on one CVE that passed scoping (:func:`is_single_cve_case`, CVE-keyed
    cases included) whose signals name one common fix (*case_fixes*) joins the open case holding that
    fix's key (the oldest); with none, the cases of one fix fold into the oldest of them, which the
    caller re-keys and retitles on the fix. One CVE per case: a fix spanning several CVEs is one case.
    """
    ordered = sorted(cases, key=_case_age)
    by_key: dict[str, Any] = {}
    for case in ordered:
        for key in case.keys or []:
            if isinstance(key, str) and key.startswith(FIX_KEY_PREFIX):
                by_key.setdefault(key, case)
    groups: dict[str, list[Any]] = {}
    fix_of_key: dict[str, CaseFix] = {}
    for case in ordered:
        cve = is_single_cve_case(case)
        fix = case_fixes.get(case.id)
        if cve is None or cve in below_bar or fix is None:
            continue
        groups.setdefault(fix.key, []).append(case)
        fix_of_key.setdefault(fix.key, fix)
    folds: list[tuple[Any, list[Any], CaseFix]] = []
    for key, members in groups.items():
        target = by_key.get(key) or members[0]
        others = [c for c in members if c is not target]
        if others:
            folds.append((target, others, fix_of_key[key]))
    return folds


#: The event a re-keyed survivor records its CVEs in (#5606): ``evidence`` ``{cve_ids, kev_cve_ids}`` as JSON.
CVE_RECORD_KIND = "cve_record"


def note_rekeyed_cves(
    db: AsyncSession, survivor: Any, cves: list[str], kev: frozenset[str] | set[str], now: datetime
) -> None:
    """Record on *survivor* the CVEs it was re-keyed on, the known-exploited ones apart (#5606).

    A per-device case's rows may carry no CVE (the signal named it in prose only): the case read adds
    these to its ``cve_ids`` / ``kev_cve_ids`` so a case keyed on a CVE never reads as CVE-less.
    """
    ids = [c.upper() for c in cves if c]
    record = {"cve_ids": ids, "kev_cve_ids": [c for c in ids if c in kev]}
    db.add(
        _event(
            survivor.id,
            SYSTEM_ACTOR,
            CVE_RECORD_KIND,
            now,
            to_value=",".join(ids)[:300],
            reason="case re-keyed on its CVE by the duplicate sweep (#5606)",
            evidence=json.dumps(record),
        )
    )


def recorded_cves(events: list[Any]) -> dict[str, list[str]]:
    """``{cve_ids, kev_cve_ids}`` the ``cve_record`` events of a case hold, each CVE once (#5606, pure)."""
    cves: list[str] = []
    kev: list[str] = []
    for row in events or []:
        if getattr(row, "kind", None) != CVE_RECORD_KIND:
            continue
        try:
            record = json.loads(getattr(row, "evidence", None) or "")
        except (TypeError, ValueError):
            continue
        if isinstance(record, dict):
            cves += [str(c) for c in record.get("cve_ids") or [] if isinstance(c, str)]
            kev += [str(c) for c in record.get("kev_cve_ids") or [] if isinstance(c, str)]
    return {"cve_ids": list(dict.fromkeys(cves)), "kev_cve_ids": list(dict.fromkeys(kev))}


#: The CVEs one write may map an advisory to (#6263).
MAPPED_CVES_MAX = 20
_MAPPING_BASIS_MAX = 300
_MAPPING_SOURCE_MAX = 100


def cve_mappings(value: Any, field: str = "cves") -> list[dict[str, str]]:
    """The CVEs a vendor advisory id maps to (#6263), checked: ``[{cve, basis, source}]``, CVE ids only.

    ``basis`` says why the advisory is that CVE (an alias read in OpenCTI, the advisory's own page),
    ``source`` where it was read. An advisory id (``GHSA-...``, ``AIKIDO-...``) is refused: the case
    records the CVE it maps to, never the advisory. Raises :class:`ctem_cases.CaseRuleError`.
    """
    if not isinstance(value, list) or not value:
        raise rules.CaseRuleError(f"{field} must be a list of {{cve, basis, source}}")
    if len(value) > MAPPED_CVES_MAX:
        raise rules.CaseRuleError(f"{field} holds at most {MAPPED_CVES_MAX} CVEs per write")
    out: list[dict[str, str]] = []
    for entry in value:
        cve = entry.get("cve") if isinstance(entry, dict) else None
        if not isinstance(cve, str) or not _CVE_ID_WHOLE.match(cve.strip().upper()):
            raise rules.CaseRuleError(
                f"{field} entries name a CVE id (CVE-YYYY-NNNN); {cve!r} is not one: record the CVE the "
                "advisory maps to, never the advisory id"
            )
        basis = entry.get("basis")
        if not isinstance(basis, str) or not basis.strip():
            raise rules.CaseRuleError(f"{field} {cve.strip().upper()} needs a basis (why the advisory is this CVE)")
        source = entry.get("source")
        if source is not None and not isinstance(source, str):
            raise rules.CaseRuleError(f"{field} {cve.strip().upper()} source must be a string")
        mapping = {
            "cve": cve.strip().upper(),
            "basis": " ".join(basis.split())[:_MAPPING_BASIS_MAX],
            "source": " ".join((source or "").split())[:_MAPPING_SOURCE_MAX],
        }
        # #6263 point 6: the fix the advisory names (product and fixed version), learned after opening.
        product, fixed = entry.get("product"), entry.get("fixed_version")
        if fixed is not None or product is not None:
            if not (isinstance(product, str) and product.strip() and isinstance(fixed, str) and fixed.strip()):
                raise rules.CaseRuleError(f"{field} {mapping['cve']}: product and fixed_version go together")
            mapping["product"] = " ".join(product.split())[:200]
            mapping["fixed_version"] = fixed.strip()[:_MAPPING_SOURCE_MAX]
        out.append(mapping)
    # #6694: one entry per CVE and fix, so an advisory fixed on two release lines keeps both; the first basis wins.
    kept: list[dict[str, str]] = []
    for mapping in out:
        same = [m for m in kept if m["cve"] == mapping["cve"]]
        fix = {k: mapping[k] for k in ("product", "fixed_version") if k in mapping}
        if not same:
            kept.append(mapping)
        elif fix and "product" not in same[0]:
            same[0].update(fix)
        elif fix and not any(fix.items() <= m.items() for m in same):
            kept.append(mapping)
    return kept


def _one_product(left: str | None, right: str | None) -> bool:
    """Whether two labels are one product: the same name, or two names of one operating system (pure, #6694)."""
    from app.services.inventory import systems

    family = systems.bare(left)
    return bool(left and right) and (fold(left) == fold(right) or bool(family and family == systems.bare(right)))


def record_mapped_fixes(
    db: AsyncSession,
    case: Any,
    mappings: list[dict[str, str]],
    *,
    actor: str | None,
    now: datetime,
    runs: Iterable[str] = (),
) -> bool:
    """Fold the fixes a patch *case*'s advisory mappings name into its ``fixed_versions`` (#6263, point 6).

    So the inventory read of the Affected assets card runs once the loop learned the fix after opening.
    Merged per product and release line (:func:`merged_product_fixes`, never lowered), one ``note``
    event with the before and after map; ``False`` when nothing changed or the case is not a patch case.
    :func:`refused_fixes` then says which fix was not stored, and why. *runs*: see :func:`~app.services.ctem.assets.signal_facts.signal_fixes_of`.
    """
    if getattr(case, "remediation_kind", None) != "patch":
        return False
    offered = [(m["product"], m["fixed_version"]) for m in mappings if m.get("product") and m.get("fixed_version")]
    if not offered:
        return False
    held = dict(case.fixed_versions or {})
    runs = [*runs, *(fixed for _product, fixed in offered)]  # what a person or an agent records is kept first
    fixes = merged_product_fixes(held, {}, runs)
    # The case's one fix when it is of a product the map does not hold: it is never replaced by another product's.
    apart = case.fixed_version if case.fixed_version not in held.values() else None
    if not held and apart and any(_one_product(p, case.product_label) for p, _fix in offered):
        # The fix the case keeps beside its label is a line of the same product: it stays (#6694).
        fixes, apart = {case.product_label: apart}, None
    for product, fixed in offered:
        # One fold per entry (#6694): two fixes of one product in one call are two release lines, never the last one.
        fixes = merged_product_fixes(fixes, {product: fixed}, runs)
    if fixes == held:
        return False
    case.fixed_versions = fixes
    case.fixed_version = (apart or next(iter(fixes.values()))) if shares_one_fix(fixes) else None
    before, after = fixes_change(held, fixes)
    db.add(
        _event(
            case.id,
            actor or SYSTEM_ACTOR,
            "note",
            now,
            from_value=before,
            to_value=after,
            reason="fixed version of the case's advisory, learned after opening (#6263)",
        )
    )
    return True


def refused_fixes(case: Any, mappings: list[dict[str, str]]) -> list[dict[str, str]]:
    """The fixes of *mappings* a *case* does not hold after :func:`record_mapped_fixes`, each with why (pure, #6721).

    ``[{product, fixed_version, reason}]``: never a fix dropped without a word. A fix the case holds is not listed.
    """
    from app.services.ctem_fixed_version import product_fixes, same_version
    from app.services.ctem_version_verdict import fix_for_line

    held = product_fixes(getattr(case, "fixed_versions", None))
    out: list[dict[str, str]] = []
    for mapping in mappings:
        product, fixed = mapping.get("product"), mapping.get("fixed_version")
        if not product or not fixed:
            continue
        named = " ".join(product.split())[:80]
        own = [f for p, fixes in held.items() if _one_product(p, named) for f in fixes]
        if any(f == fixed or same_version(f, fixed) for f in own):
            continue
        if getattr(case, "remediation_kind", None) != "patch":
            reason = f"a {getattr(case, 'remediation_kind', None) or 'manual'} case holds no fix per product"
        elif not own:
            reason = f"the case already holds the fixes of {len(held)} products, its limit"
        elif higher := fix_for_line(fixed, own):
            reason = f"a higher fix of this release line is recorded: {higher}"
        else:
            reason = f"the case already holds {len(own)} release lines of this product, its limit"
        entry = {"product": product, "fixed_version": fixed, "reason": reason}
        if entry not in out:
            out.append(entry)
    return out


def mapped_cves(evidence: str | None) -> list[str]:
    """The CVE ids a ``cve_record`` event maps an advisory to (#6263), ``[]`` for a re-key record (pure)."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return []
    mapped = record.get("mapped") if isinstance(record, dict) else None
    if not isinstance(mapped, list):
        return []
    return list(
        dict.fromkeys(
            str(m["cve"]).upper()
            for m in mapped
            if isinstance(m, dict) and isinstance(m.get("cve"), str) and _CVE_ID_WHOLE.match(m["cve"].upper())
        )
    )


def record_mapped_cves(
    db: AsyncSession,
    case: Any,
    mappings: list[dict[str, str]],
    *,
    actor: str | None,
    history: list[Any],
    now: datetime,
    reason: str = "CVEs the case's advisory id maps to (#6263)",
) -> list[str]:
    """Record on *case* the CVEs its advisory maps to as one ``cve_record`` event (#6263); the CVEs written.

    A CVE the case already records is not written again, so a retry or a repair records once. The
    case read adds them to ``cve_ids`` and its signal members are enriched from OpenCTI with them.
    #6694: a CVE given with several fixes is one entry of the event, its fixes listed under ``fixes``.
    """
    held = set(recorded_cves(history)["cve_ids"])
    by_cve: dict[str, dict[str, Any]] = {}
    for m in mappings:
        if m["cve"] in held:
            continue
        entry = by_cve.setdefault(m["cve"], dict(m))
        fix = {k: m[k] for k in ("product", "fixed_version") if k in m}
        if fix and "product" not in entry:
            entry.update(fix)
        elif fix and not fix.items() <= entry.items():
            first = {k: entry[k] for k in ("product", "fixed_version")}
            fixes = entry.setdefault("fixes", [first])
            if fix not in fixes:
                fixes.append(fix)
    if not by_cve:
        return []
    ids, new = list(by_cve), list(by_cve.values())
    db.add(
        _event(
            case.id,
            actor or SYSTEM_ACTOR,
            CVE_RECORD_KIND,
            now,
            to_value=",".join(ids)[:300],
            reason=reason[:1000],
            evidence=json.dumps({"cve_ids": ids, "kev_cve_ids": [], "mapped": new}),
        )
    )
    return ids


#: Why the sweep folded a single-CVE case into the case of the one fix it shares with others (#5606).
CVE_FIX_MERGE_REASON = "single-CVE patch case of the same fix (#5606)"


async def _cve_case_fix_reads(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, CaseFix]:
    """``{case id: fix}``: the one fix the signals of a single-CVE case name (#5606).

    A signal naming no fix (an advisory, a software read) is not counted; two signals naming
    different fixes leave the case out.
    """
    if not cases:
        return {}
    from types import SimpleNamespace

    ids = {c.id for c in cases}
    rows = (
        await db.execute(
            select(CtemSignal.case_id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label).where(
                CtemSignal.case_id.in_(list(ids))
            )
        )
    ).all()
    fixes: dict[uuid.UUID, dict[str, CaseFix]] = {}
    for case_id, evidence, ref, label in rows:
        if case_id not in ids:
            continue
        fix = device_fix_of(
            SimpleNamespace(evidence=evidence, subject_ref=ref, subject_label=label, subject_kind="asset")
        )
        if fix is not None:
            fixes.setdefault(case_id, {}).setdefault(fix.key, fix)
    return {case_id: next(iter(named.values())) for case_id, named in fixes.items() if len(named) == 1}


async def below_bar_cves(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> frozenset[str]:
    """The CVEs of one organization that scoping placed below the bar (#5606).

    A CVE is below the bar when a patch case keyed on it was closed ``not_relevant``, or when the
    newest relevance record of a case keyed on it says not relevant (or, with no verdict, scores
    under its bar); a CVE any case records as relevant is never below the bar.
    """
    below: set[str] = set()
    relevant: set[str] = set()
    closed = (
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.vertical == vertical,
                    CtemCase.resolution_kind == rules.NOT_RELEVANT,
                )
            )
        )
        .scalars()
        .all()
    )
    for case in closed:
        if getattr(case, "resolution_kind", None) != rules.NOT_RELEVANT:
            continue
        below.update(c for k in case.keys or [] if (c := cve_of_key(k)))
    records = (
        (
            await db.execute(
                select(CtemCaseEvent)
                .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
                .where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.vertical == vertical,
                    CtemCaseEvent.kind == RELEVANCE_KIND,
                )
                .order_by(CtemCaseEvent.at.asc())
            )
        )
        .scalars()
        .all()
    )
    from app.services.ctem_case_scoping_origin import merged_from

    newest: dict[Any, dict[str, Any]] = {}
    # #6450: a case's own records come after those of the cases folded into it, so its own newest holds.
    for row in sorted(records, key=lambda r: merged_from(r) is None):
        if getattr(row, "kind", None) != RELEVANCE_KIND:
            continue
        record = relevance_of(getattr(row, "evidence", None))
        if record is not None:
            newest[row.case_id] = record
    if newest:
        keyed = (await db.execute(select(CtemCase).where(CtemCase.id.in_(list(newest))))).scalars().all()
        for case in keyed:
            record = newest.get(case.id)
            if record is None:
                continue
            score, bar, verdict = record.get("score"), record.get("bar"), record.get("relevant")
            if verdict is None and isinstance(score, (int, float)) and isinstance(bar, (int, float)):
                verdict = score >= bar
            if verdict is None:
                continue
            cves = {c for k in case.keys or [] if (c := cve_of_key(k))}
            (relevant if verdict else below).update(cves)
    return frozenset(below - relevant)


async def device_related_reads(
    db: AsyncSession, cases: list[CtemCase]
) -> tuple[dict[uuid.UUID, list[str]], dict[uuid.UUID, CaseFix], frozenset[str]]:
    """``(related CVEs, related fix, KEV CVEs)`` of the per-device cases, from every signal of their devices (#5606).

    A device's signals filed on its other cases name the CVEs a stored row lost (before #5593 a
    sighting kept only the latest CVE): *related CVEs* lists them per case, *related fix* the one fix
    they name. *KEV CVEs* are the CVEs a signal of these devices flags known exploited.
    """
    if not cases:
        return {}, {}, frozenset()
    from types import SimpleNamespace

    from sqlalchemy import or_

    ids = {c.id for c in cases}
    device_of: dict[str, set[uuid.UUID]] = {}
    for case in cases:
        for key in case.keys or []:
            if isinstance(key, str) and key.startswith(DEVICE_KEY_PREFIX):
                device_of.setdefault(key.removeprefix(DEVICE_KEY_PREFIX).casefold(), set()).add(case.id)
    statement = select(CtemSignal.case_id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label)
    if device_of:
        statement = statement.where(
            or_(
                CtemSignal.case_id.in_(list(ids)),
                (CtemSignal.subject_kind == "asset") & func.lower(CtemSignal.subject_ref).in_(list(device_of)),
            )
        )
    else:
        statement = statement.where(CtemSignal.case_id.in_(list(ids)))
    rows = (await db.execute(statement)).all()
    related: dict[uuid.UUID, list[str]] = {}
    fixes: dict[uuid.UUID, dict[str, CaseFix]] = {}
    kev: set[str] = set()
    for case_id, evidence, ref, label in rows:
        signal = SimpleNamespace(evidence=evidence, subject_ref=ref, subject_label=label, subject_kind="asset")
        named = signal_cves(signal) or text_cves(evidence)
        if evidence_scores.known_exploited(evidence):
            kev.update(named)
        if case_id is None or case_id in ids:
            continue
        owners = device_of.get(str(ref or "").casefold(), set())
        fix = device_fix_of(signal)
        for owner in owners:
            related[owner] = list(dict.fromkeys([*related.get(owner, []), *named]))
            if fix is not None:
                fixes.setdefault(owner, {}).setdefault(fix.key, fix)
    common = {owner: next(iter(named.values())) for owner, named in fixes.items() if len(named) == 1}
    return related, common, frozenset(kev)


async def announce_unannounced(db: AsyncSession, *, events: PendingEvents | None, now: datetime | None = None) -> int:
    """Raise ``ctem_case.opened`` once for every open case never announced; answers how many. The caller commits.

    The backfill of the cases a source read or a manual split wrote before
    they raised their own event (dev-docs/ctem-cases.md section 4.3): a case
    is announced when it holds an ``announced`` event, or a ``created`` event
    from a signal (``open_from_signal`` raised it). Idempotent: the written
    ``announced`` event keeps the case out of every later pass.
    """
    if events is None:
        return 0
    from sqlalchemy import exists, or_

    from app.services import ctem_cases_store as store

    done = exists().where(
        CtemCaseEvent.case_id == CtemCase.id,
        or_(
            CtemCaseEvent.kind == store.ANNOUNCED,
            (CtemCaseEvent.kind == "created") & CtemCaseEvent.reason.like("signal %"),
        ),
    )
    rows = (
        (
            await db.execute(
                select(CtemCase)
                .where(CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False), ~done)
                .order_by(CtemCase.created_at.asc())
                .limit(ANNOUNCE_BATCH)
            )
        )
        .scalars()
        .all()
    )
    for case in rows:
        store.announce(db, case, events, now or datetime.now(UTC), reason="backfill")
    return len(rows)


#: The cadence of the scheduled sweep when ``CTEM_CASE_SWEEP_SECONDS`` is not set.
DEFAULT_SWEEP_SECONDS = 3600


def sweep_seconds() -> int:
    """``CTEM_CASE_SWEEP_SECONDS`` (at least 60), else hourly."""
    import os

    try:
        value = int(os.environ.get("CTEM_CASE_SWEEP_SECONDS") or DEFAULT_SWEEP_SECONDS)
    except ValueError:
        value = DEFAULT_SWEEP_SECONDS
    return max(60, value)


#: The Redis slot of the scheduled sweep: taken for one cadence window by the tick that runs it.
SWEEP_SLOT_KEY = "ctem:cases:sweep"


async def sweep_due() -> bool:
    """Take the sweep slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(SWEEP_SLOT_KEY, "1", nx=True, ex=sweep_seconds()))
    except Exception:  # no Redis: every tick sweeps; the sweep is idempotent
        return True


async def release_sweep_slot() -> None:
    """#4049: give the slot back after a sweep that did not complete, so the next tick runs it again. Never raises."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(SWEEP_SLOT_KEY)
    except Exception:  # no Redis: no slot was held
        logger.debug("CTEM case sweep slot not released: Redis unavailable", exc_info=True)


async def publish_pending(events: PendingEvents | None) -> int:
    """Drop the stale viewer views, then raise the live frames and the collected case events (after the commit); how many events were published.

    The views go first: a web app that refetches on a live frame reads the case at once.
    """
    if not events:
        return 0
    if events.verticals:
        from app.services.ctem_cases_view import forget_all_views

        for vertical in sorted(events.verticals):
            await forget_all_views(vertical)
        events.verticals.clear()
    if events.frames:
        from app.services.ctem_loop_stream import publish_case_updates

        frames, events.frames = events.frames, []
        await publish_case_updates(frames)
    if not events.items:
        return 0
    from app.services.ctem_case_demo import drop_demo_events

    # A demo case raises no case event (#3475): no listener, no loop step, no notification.
    events.items = await drop_demo_events(events.items)
    if not events.items:
        return 0
    from app.services.ctem_case_routing import stamp_owners
    from app.services.platform_events import publish

    # Exactly one fleet hears each case event: its owner, computed now (#1390).
    await stamp_owners(data for _name, data, _eid in events.items)
    published = 0
    for name, data, event_id in events.items:
        if await publish(name, data, event_id=event_id):
            published += 1
    events.items.clear()
    return published
