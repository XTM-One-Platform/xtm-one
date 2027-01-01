# SPDX-License-Identifier: Apache-2.0

"""CTEM reconcile and scope gate (#847): the two gates between a signal and a case.

Pure rules, no I/O and no model call: :func:`decide` takes a signal, the
other signals on the same subject, the organization profile and, when
OpenCRQ was read, the risk scenarios that hold each supporting asset, and
answers one :class:`Decision`. ``services/ctem/scoping/scope_gate_store.py`` reads
those inputs and writes the decision on the signal. The design, the
severity formula and the decision record are ``dev-docs/ctem-scope-gate.md``.

1. **Reconcile** ("does the signal survive the cross-check?"): the subject
   is resolved to profile assets, asset groups, primary assets or software
   products on stable keys (hostname, IP, URL host, cloud id, external id);
   the lenses that saw the same finding are counted (#7007: on a device,
   never another finding of that device). A verdict that
   contradicts it (``not_exposed``, ``not_affected``, ``false_positive``,
   ``fixed``) or a policy exclusion discards it; a subject nothing resolves
   is ``to_validate``; else it is confirmed and goes to the scope gate.
2. **Scope gate** ("does it land where it matters?"): the subject's
   criticality is the highest of its assets, the primary assets they run and
   the risk scenarios that hold them; at or above
   ``scope_min_criticality`` the outcome is ``case`` (state ``confirmed``,
   the case step opens it), below it ``watchlist`` with the threshold named.
   The policy thresholds (CVSS, EPSS, KEV, internet exposure, primary asset
   criticality, accepted risks, a required risk scenario) route to the
   watchlist with their reason.
3. **Severity** P1 to P3 = scope criticality points + lens confidence
   points (section 4 of the dev-doc), with its SLA from the policy.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from app.services.ctem.assets import finding_subject, signal_facts, stated_versions
from app.services.ctem.assets import primary_assets as ctem_primary_assets
from app.services.ctem.assets.device_versions import DeviceCheck
from app.services.ctem.assets.opaque_ids import is_opaque_identifier
from app.services.ctem.assets.primary_assets import (
    FlawVersions,
    PrimaryAssetIndex,
    ProductIndex,
    Reacher,
    contains_word,
    is_family_word,
    is_generic_word,
    is_placeholder_software,
    is_url_like,
    link_basis,
    match_kind,
    one_word_in_title,
    reference_names,
    version_basis,
)
from app.services.ctem.assets.product_identity import Software
from app.services.ctem.core import declared_signals, evidence_scores
from app.services.ctem.scoping import criticality_rule, exposure_codes, exposure_read
from app.services.ctem.scoping import same_finding as finding_marks
from app.services.ctem.signals import evidence_pass
from app.services.organization.profile import (
    PROFILE_ASSET_CAP,
    AssetEntry,
    OrganizationProfile,
    ShippedProduct,
    groups_of,
    higher_criticality,
    own_criticality,
    stated_criticality,
)

#: Version of the decision record; a reader keys on it.
DECISION_VERSION = 1
#: The chains a primary asset source keeps as examples; ``chain_total`` and ``assets_total`` count them all (#1979).
CHAINS_KEPT = 5
#: Outcomes, and the signal state each one writes.
OUTCOME_STATE: dict[str, str] = {
    "case": "confirmed",
    "watchlist": "watchlist",
    "to_validate": "to_validate",
    "discarded": "discarded",
}
#: The scope scale (the primary-asset criticality of the profile), lowest first.
CRITICALITY_ORDER: tuple[str, ...] = criticality_rule.CRITICALITY_ORDER
#: Profile asset criticality (OpenAEV's scale) read on the scope scale.
ASSET_TO_SCOPE: dict[str, str] = {"low": "low", "medium": "medium", "high": "high", "very_high": "critical"}
#: Points of the severity formula.
CRITICALITY_POINTS: dict[str, int] = {"low": 1, "medium": 2, "high": 3, "critical": 4}
CONFIDENCE_POINTS: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
#: A verdict in a signal's evidence that says the exposure is not there.
CONTRADICTING_VERDICTS: frozenset[str] = frozenset({"not_exposed", "not_affected", "false_positive", "fixed"})
#: A verdict that proves it (a test reached it).
PROVING_VERDICTS: frozenset[str] = frozenset({"exposed", "exploitable", "proven"})
#: The paths whose signal is a proof by itself.
PROVING_PATHS: frozenset[str] = frozenset({"proven_exploitable", "mitigation_regression"})
#: The criticality a risk scenario gives an asset it holds when OpenCRQ names none.
SCENARIO_DEFAULT_CRITICALITY = "high"
#: #2542: how an OpenCTI software read of the gate went (``reconcile.cve_lookup`` / ``threat_lookup``).
#: ``read``: it answered. ``not needed``: the evidence resolved the subject, nothing was read.
#: ``not applicable``: the signal names no CVE (no OpenCTI threat id). ``not read``: needed, not taken
#: by this pass. Any other value is why OpenCTI could not answer (``ctem_cve_software.LOOKUP_*``).
LOOKUP_READ = "read"
LOOKUP_NOT_NEEDED = "not needed"
LOOKUP_NOT_APPLICABLE = "not applicable"
LOOKUP_NOT_READ = "not read"
#: #7323: OpenCTI is not connected: the signal is decided on what is known, and decided again once it is.
LOOKUP_NOT_CONNECTED = "not connected"
#: The lookups that settle a decision; any other one leaves it incomplete (#2542).
LOOKUP_SETTLED: frozenset[str] = frozenset(
    {LOOKUP_READ, LOOKUP_NOT_NEEDED, LOOKUP_NOT_APPLICABLE, LOOKUP_NOT_CONNECTED}
)
#: #7333: the ``reason_code`` of a vulnerability no CVE and no product is known for, and of one another signal follows.
NO_PRODUCT_CODE = "no_product_named"
SAME_VULNERABILITY_CODE = "same_vulnerability"
#: #3044: the version rule a ``version_not_verified`` decision records (``version_rule``). A record of an
#: older rule is decided once more by the lookup retry pass, so a rule change reaches the held backlog.
#: 3044: an exact-version reference no installed version matches falls back to the CVE's fix.
#: 4282: a bare OS family reference is compared with the device's OS build against the fix of its line.
#: 5238: a reach whose every asset runs the named product at a version proven outside the CVE is
#: discarded ``version_not_affected``, never held as unverified.
#: 5700: an endpoint source's finding on the same CVE and asset recording a version below the fix verifies a hop.
#: 6558: an installed row that does not carry the product no longer stops the version check of another row.
#: 6609: macOS is compared on the device's OS version with the fix of its major number, and a decision taken with
#: no fix read is never complete: the signals a re-sighting parked without their fix are decided again.
#: 6750: a version is compared with the affected ranges the sources state, then with the fix of its own release line,
#: by one rule for every product (``ctem_version_verdict``): a release name is no proof of a patch level.
#: 7110: a one-word reference that ends a longer product of the same flaw gives no version verdict, below the fix or
#: not affected, on another product's label.
#: 7269: a CVE is discarded only when every device of the inventory running its products is fixed, linked to a primary
#: asset or not, and no device the signal names is missing from it.
#: 7466: an installed product known to be another one that shares the CVE product's name gives no version verdict.
#: 7491: a product the CVE lists several versions or ranges of is judged on all of them, never on the first one alone.
#: 7547: a longer product name no source names (``Edge Game Assist`` for ``Edge``) gives no version verdict, neither way.
VERSION_RULE = 7547
#: The newest rule that can change a signal held ``version_not_verified``: 7269, 7466 and 7547 only take a verdict
#: away, so raising them does not decide the held signals again. 7491 gives one to an asset on another listed version.
HELD_VERSION_RULE = 7491
#: #5238: the ``reason_code`` of a CVE whose every reached asset runs a version proven not affected.
VERSION_NOT_AFFECTED_CODE = "version_not_affected"
#: #2523: the OpenCTI types a threat signal is recorded from (the ``relevant_threat`` listener).
THREAT_STIX_TYPES: frozenset[str] = frozenset(
    {"intrusion-set", "threat-actor", "threat-actor-group", "campaign", "malware"}
)
#: #4968: the dedupe key prefix of a top threat the PIR intelligence desk builds a hunt package for
#: (``opencti_pir_desk._CASE_JOIN``), followed by the threat's OpenCTI id.
PIR_DESK_HUNT_PREFIX = "pir-desk:hunt:"
#: #4968: the ``reason_code`` of a PIR desk hunt signal opened on the threat alone, its reach unproven.
PIR_DESK_HUNT_CODE = "pir_desk_hunt"
#: #5178: the dedupe key prefix of the hits a PIR desk hunt or baseline query returned on a threat
#: (``opencti_pir_desk._HITS``), followed by the rule's OpenCTI id; the subject is the threat's id.
PIR_DESK_HITS_PREFIX = "pir-desk:hits:"
#: #5178: the ``reason_code`` of PIR desk hits no open case of their threat holds yet: hits alone open none.
PIR_DESK_HITS_NO_CASE_CODE = "pir_desk_hits_no_case"


def pir_desk_hunt(source_provider: object, subject_kind: object, dedupe_key: object) -> bool:
    """#4968: whether a signal is a PIR desk hunt package on an OpenCTI threat (pure).

    The desk records each top threat it hunts with ``dedupe_key`` ``pir-desk:hunt:<OpenCTI id>``:
    an analyst already chose the threat, so its case opens or joins on that id even when the
    threat reaches no asset of the inventory yet (its reach is marked unproven).
    """
    key = str(dedupe_key or "").strip()
    return (
        str(source_provider or "").strip().lower() == "opencti"
        and subject_kind == "threat"
        and key.startswith(PIR_DESK_HUNT_PREFIX)
        and len(key) > len(PIR_DESK_HUNT_PREFIX)
    )


def pir_desk_hits(subject_kind: object, dedupe_key: object) -> bool:
    """#5178: whether a signal carries the hits of a PIR desk hunt rule on an OpenCTI threat (pure).

    #7522: whatever its source. The rows of a hunt are read in the integration the rule ran on, which is the
    signal's source; its key says the rule and its subject the threat.

    The desk records them with ``dedupe_key`` ``pir-desk:hits:<rule id>`` on the threat it hunts, and its own
    triage of them with ``pir-desk:hits:<rule id>:triage`` (#5525), which joins the same case the same way.
    Their evidence often names accounts and IPs only, which never resolve to an asset: they join
    the threat's open case as evidence (``case_join.join_threat_hits``), never open one.
    """
    key = str(dedupe_key or "").strip()
    return subject_kind == "threat" and key.startswith(PIR_DESK_HITS_PREFIX) and len(key) > len(PIR_DESK_HITS_PREFIX)


_CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)


@dataclass(frozen=True)
class SignalFacts:
    """What the gate reads of the signal being decided."""

    trigger_path: str
    lens: str
    subject_kind: str
    subject_ref: str
    source_provider: str = ""
    source_external_id: str | None = None
    subject_label: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    #: #2171: the software (name or CPE) OpenCTI relates by ``has`` to the CVEs the signal names, read
    #: by the store with the recorder's own access when the evidence names no software.
    cve_software: tuple[str, ...] = ()
    #: #2171: how that read went: ``""`` not attempted, ``"read"``, else why it could not answer.
    cve_lookup: str = ""
    #: #2523: the software (name or CPE) OpenCTI says a threat subject targets or uses, read by the
    #: store with the recorder's own access when the evidence alone does not resolve the threat.
    threat_software: tuple[str, ...] = ()
    #: #2523: how that read went: ``""`` not attempted, ``"read"``, else why it could not answer.
    threat_lookup: str = ""
    #: #2631: the CVSS, EPSS and KEV OpenCTI holds on the vulnerabilities the signal names, read by the
    #: store when the policy sets a score minimum and the evidence carries no score.
    cve_cvss: float | None = None
    cve_epss: float | None = None
    cve_kev: bool = False
    #: #2966: where ``cve_cvss`` and ``cve_epss`` were read: ``"opencti"`` (also when empty) or ``"opencrq"``,
    #: the recorder's OpenCRQ CVE knowledge base read for a score OpenCTI does not hold.
    cve_cvss_source: str = ""
    cve_epss_source: str = ""
    #: #4442: the CVSS major version ``cve_cvss`` was read in (``"4"``, ``"3"``, ``"2"``), ``""`` when unknown.
    cve_cvss_version: str = ""
    #: #2631: how that read went: ``""`` not attempted, ``"read"``, else why it could not answer.
    score_lookup: str = ""
    #: #2966: how the OpenCRQ score read went: ``""`` not attempted, ``"read"``, else why it could not answer.
    opencrq_score_lookup: str = ""
    #: #7563: how the read of the integration an administrator chose for signal scoring went: ``"not connected"`` when
    #: none was chosen, so nothing is asked; ``""`` while a module may still hold the score.
    enrichment_score_lookup: str = ""
    #: #7563: where ``cve_kev`` was read when neither the evidence nor OpenCTI says it (the integration's provider key,
    #: or ``"public"``), ``""`` otherwise.
    cve_kev_source: str = ""
    #: #7563: ``"kept"`` when a score of the last decision, read from the public data before that read was removed, is
    #: weighed again, with the date it was read.
    public_score_lookup: str = ""
    public_scores_at: str = ""
    #: #2829: the fixed versions OpenCTI holds on the signal's CVEs (one per release branch), read by the
    #: store when the evidence names none and a CVE reached inventory software with no version proven.
    cve_fixes: tuple[str, ...] = ()
    #: #2829: where they came from: ``opencti_remediates`` or ``course_of_action`` (``""`` when none).
    cve_fix_source: str = ""
    #: #6609: the ``(product, fixed version)`` of each remediating Software OpenCTI names: one CVE often covers
    #: iOS, Safari and macOS, whose versions share a major number, so macOS takes the fixes of macOS alone.
    cve_product_fixes: tuple[tuple[str, str], ...] = ()
    #: #6750: the ``(name, version)`` of each affected Software that states a range (``OpenSSL 3.0.0``, ``<3.0.21``).
    cve_ranges: tuple[tuple[str, str], ...] = ()
    #: #7466: the vendor, CPE and purl of the affected Software, as OpenCTI identifies it; with the ranges.
    cve_products: tuple[Software, ...] = ()
    #: #7466: how a read taken for those alone went (the fixes were known): ``LOOKUP_NOT_READ`` when it did not answer,
    #: ``""`` when none was taken.
    product_lookup: str = ""
    #: #7466: the ``(reference, product key, version)`` of the inventory that are another product than the reference's.
    other_rows: tuple[tuple[str, str, str], ...] = ()
    #: #2829: how that read went: ``""`` not attempted, ``"read"``, else why it could not answer.
    fix_lookup: str = ""
    #: #7333: how the OpenCTI read of a vulnerability another catalogue than CVE names went, the ``LOOKUP_*`` of the
    #: other reads; ``""`` when the signal is not one. Its CVE aliases are in ``evidence``, its software in ``cve_software``.
    vulnerability_lookup: str = ""
    #: #4205: the repository kinds (:data:`REPOSITORY_LEFT_OUT`) the GitHub asset sync leaves out, read by
    #: the store for a GitHub signal whose evidence flags its repository a fork or archived.
    repositories_left_out: tuple[str, ...] = ()
    #: #4968: the signal's dedupe key (a PIR desk hunt package is ``pir-desk:hunt:<OpenCTI id>``).
    dedupe_key: str = ""
    #: #5383: the inventory records the evidence hosts name that the profile's capped asset list does not hold,
    #: read by the store with one keyed lookup when that list is capped. ``None``: not read (absence of an
    #: evidence host then cannot be told, ``unmatched_assets_skipped``); ``()``: read, none found.
    evidence_inventory: tuple[AssetEntry, ...] | None = None
    #: #5986: how the signal was recorded (``api``, ``tool`` or ``listener``); ``""`` when not read. An agent's
    #: ``tool`` row naming hosts with no version fact is a hypothesis (:func:`unversioned_tool_reach`).
    recorded_via: str = ""
    #: #7464: the primary assets linked to the tracked organization a ``third_party`` signal is about, read by the
    #: store from that organization's profile whoever recorded the signal; never taken from the evidence.
    linked_primary_assets: tuple[str, ...] = ()


#: #2171: the evidence keys the gate reads; any other key is kept on the signal but never reconciled.
#: #5525: ``hosts`` is read as ``hostnames``: agents name machines under it, which then resolved nothing.
ASSET_EVIDENCE_KEYS: tuple[str, ...] = ("assets", "asset", "hostnames", "hosts", "urls", "ips")
#: #2701: ``reconcile.scope`` of a signal whose evidence names its assets: those assets are the whole reach.
EVIDENCE_ASSETS_SCOPE = "evidence_assets"
#: #2890: the most unmatched evidence assets a decision record keeps.
UNMATCHED_ASSETS_CAP = 50
#: #3162: the related signal ids a decision record keeps, ``related_signals_total`` counting them all.
RELATED_SIGNALS_KEPT = 10
#: #3162: the primary asset hops a decision record keeps; ``primary_assets_total`` and
#: ``primary_asset_totals`` count them all (a decision stays under 5 KB, never one hop per device: a hop is
#: about 300 bytes, so ten of them, the first of each primary asset among them).
PRIMARY_ASSET_HOPS_KEPT = 10
SOFTWARE_EVIDENCE_KEYS: tuple[str, ...] = ("software", "products", "cpe")


def _kept_hops(hops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hops a decision record keeps (#3162): the first of each primary asset, then the next ones, in order."""
    first: dict[str, int] = {}
    for n, hop in enumerate(hops):
        first.setdefault(str(hop.get("primary_asset_key")), n)
    picked = sorted(first.values())[:PRIMARY_ASSET_HOPS_KEPT]
    taken = set(picked)
    rest = [n for n in range(len(hops)) if n not in taken]
    picked = sorted([*picked, *rest[: max(0, PRIMARY_ASSET_HOPS_KEPT - len(picked))]])
    return [hops[n] for n in picked]


#: #3509: identity keys an evidence names a machine by (an OpenAEV asset's MACs and the EDR or MDM id it
#: was fed with): matched on an inventory row's MACs and external id, never listed as a host not in the inventory.
IDENTITY_EVIDENCE_KEYS: tuple[str, ...] = ("macs", "external_references")


#: #5318: the reason code of an OpenAEV scenario regression (path 8) whose inject targets resolve nowhere.
REGRESSION_TARGETS_UNRESOLVED_CODE = "regression_targets_unresolved"
#: #5318: the evidence flag the receiver writes once it tried to read a degraded scenario's injects
#: (``app.integrations.providers.openaev.deliveries.SCENARIO_TARGETS_READ``, the same key).
SCENARIO_TARGETS_READ = "scenario_targets_read"


def regression_targets_unresolved(facts: SignalFacts) -> bool:
    """#5318: whether *facts* is an OpenAEV scenario's mitigation regression (the subject is a scenario id).

    Its subject never names an asset: the scope gate reaches the inventory through the scenario's inject
    targets only, so when they resolve nowhere the signal is watched with a stated reason, never left
    ``subject_unresolved``. A reachability assertion is path 5 and is not concerned.
    """
    return (
        facts.trigger_path == "mitigation_regression"
        and facts.source_provider == "openaev"
        and str(facts.subject_ref or "").lower().startswith("openaev scenario ")
    )


def evidence_identity_keys(evidence: dict[str, Any]) -> set[str]:
    """#3509: the identity keys of *evidence*: ``mac:<normalized MAC>`` and the external references."""
    from app.services.inventory.asset_identity import normalize_identifier

    out = {f"mac:{m}" for m in (normalize_identifier("mac", v) for v in _evidence_list(evidence, "macs")) if m}
    out |= {k for k in (stable_key(v) for v in _evidence_list(evidence, "external_references")) if k}
    return out


def asset_identity_keys(asset: AssetEntry) -> set[str]:
    """#3509: the keys an inventory row is matched on by an identity evidence: its MACs and external id."""
    from app.services.inventory.asset_identity import normalize_identifier

    out = {f"mac:{m}" for m in (normalize_identifier("mac", v) for v in asset.mac) if m}
    if stable_key(asset.external_id):
        out.add(stable_key(asset.external_id))
    return out


READ_EVIDENCE_KEYS: tuple[str, ...] = (
    *ASSET_EVIDENCE_KEYS,
    *IDENTITY_EVIDENCE_KEYS,
    *SOFTWARE_EVIDENCE_KEYS,
    "cve",
    "cves",
    "primary_assets",
)


def evidence_read_keys(evidence: Any) -> list[str]:
    """The keys of *evidence* the gate reads that hold a value (#2171)."""
    if not isinstance(evidence, dict):
        return []
    return [k for k in READ_EVIDENCE_KEYS if _evidence_list(evidence, k)]


@dataclass(frozen=True)
class RelatedSignal:
    """Another signal of the organization on the same subject (any recorder).

    #7007: on a device it counts only when it is about the same finding (:func:`split_related`), read from the fields
    below. ``evidence`` is ``None`` for one the store read as context: another finding, or dismissed by a person.
    """

    id: str
    lens: str
    source_provider: str
    verdict: str = ""
    trigger_path: str = ""
    subject_label: str | None = None
    source_external_id: str | None = None
    evidence: dict[str, Any] | None = None


@dataclass(frozen=True)
class RiskScenarioRef:
    """A risk scenario that holds a supporting asset (read from OpenCRQ), with the OpenCRQ tenant it lives in."""

    id: str
    name: str
    criticality: str = SCENARIO_DEFAULT_CRITICALITY
    tenant: str = ""


@dataclass
class ScenarioIndex:
    """Risk scenarios by supporting asset id and by lower-cased asset name.

    ``connected`` says whether OpenCRQ was read for this decision; ``note``
    says why not when it was not (the decision record names it).
    ``unanswered`` (#6628): OpenCRQ is connected and did not answer, whole
    (``connected`` false) or in part (``connected`` true, some scenarios missing).
    ``absent`` (#7338): OpenCRQ is not connected on the platform: nothing to read, now or later.
    """

    connected: bool = False
    note: str = "OpenCRQ not read"
    unanswered: bool = False
    absent: bool = False
    by_asset_id: dict[str, list[RiskScenarioRef]] = field(default_factory=dict)
    by_asset_name: dict[str, list[RiskScenarioRef]] = field(default_factory=dict)

    def for_keys(self, asset_ids: list[str], names: list[str], *, tenant: str = "") -> list[RiskScenarioRef]:
        """The scenarios holding one of *asset_ids* or *names*; of *tenant* alone when the signal comes from one (#7326)."""
        refs = [ref for key in asset_ids for ref in self.by_asset_id.get(key, [])]
        refs += [ref for name in names for ref in self.by_asset_name.get(name, [])]
        found: dict[str, RiskScenarioRef] = {}
        for ref in refs:
            if not tenant or not ref.tenant or ref.tenant == tenant:
                found.setdefault(ref.id, ref)
        return list(found.values())


class HighestScenarioIndex(ScenarioIndex):
    """#6628: every asset held by a risk scenario of the highest criticality: what OpenCRQ could answer at most.

    A decision that reads the same with it and with no scenario does not depend on OpenCRQ's answer.
    """

    def __init__(self) -> None:
        super().__init__(connected=True, note="")

    def for_keys(self, asset_ids: list[str], names: list[str], *, tenant: str = "") -> list[RiskScenarioRef]:
        return [RiskScenarioRef(id="any", name="any", criticality="critical")] if asset_ids or names else []


@dataclass
class Decision:
    """The outcome of both gates, with the record stored on the signal."""

    outcome: str
    reason: str
    severity: str | None
    record: dict[str, Any]

    @property
    def state(self) -> str:
        return OUTCOME_STATE[self.outcome]


def verdict_key(decision: Decision) -> tuple[str, Any]:
    """#6628: what two decisions of one signal are compared on: the outcome and its reason (pure).

    Not the severity: a signal confirmed without the scenarios is confirmed, whatever severity they would add.
    """
    return decision.outcome, decision.record.get("reason_code")


# ── keys ───────────────────────────────────────────────────────────────


def stable_key(value: object) -> str:
    """A hostname, IP, URL or name reduced to the key two lenses share.

    ``https://Shop.Example.com:443/login`` and ``shop.example.com.`` give
    ``shop.example.com``; a cloud id or external id is only lower-cased.
    """
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        text = text.split("://", 1)[1]
        text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        text = text.rsplit("@", 1)[-1]
        if text.count(":") == 1:
            text = text.split(":", 1)[0]
    return text.rstrip(".")


def _rank(criticality: str) -> int:
    return CRITICALITY_ORDER.index(criticality) if criticality in CRITICALITY_ORDER else -1


def _highest(values: list[str]) -> str:
    known = [v for v in values if v in CRITICALITY_ORDER]
    return max(known, key=_rank) if known else ""


def _evidence_list(evidence: dict[str, Any], *names: str) -> list[str]:
    out: list[str] = []
    for name in names:
        value = evidence.get(name)
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            out.extend(str(v).strip() for v in value if str(v or "").strip())
    return out


def signal_scores(facts: SignalFacts) -> dict[str, Any]:
    """#2631: the CVSS, EPSS and KEV of a signal, each with where it was read.

    The evidence first (any key of ``evidence_scores.CVSS_KEYS`` / ``EPSS_KEYS``),
    then the vulnerability in OpenCTI, then the OpenCRQ CVE knowledge base (``facts.cve_*``,
    read by the store, #2966); ``None`` when none holds it, never a silent pass.
    """
    out: dict[str, Any] = {}
    for name, keys, remote, source in (
        ("cvss", evidence_scores.CVSS_KEYS, facts.cve_cvss, facts.cve_cvss_source),
        ("epss", evidence_scores.EPSS_KEYS, facts.cve_epss, facts.cve_epss_source),
    ):
        value = evidence_scores.score(facts.evidence, keys)
        if value is not None and (name != "cvss" or value > 0):
            out[name], out[f"{name}_source"] = value, "evidence"
        elif remote is not None:
            out[name], out[f"{name}_source"] = remote, source or "opencti"
        else:
            out[name], out[f"{name}_source"] = None, None
    # #4442: the CVSS major version the score was read in (v4, then v3, then v2), None when unknown.
    if out["cvss_source"] == "evidence":
        out["cvss_version"] = str(facts.evidence.get("cvss_version") or "").strip() or None
    else:
        out["cvss_version"] = facts.cve_cvss_version or None if out["cvss"] is not None else None
    out["kev"] = evidence_scores.known_exploited(facts.evidence) or facts.cve_kev
    return out


#: #4125: the paths whose signal is a vulnerability of a product or a dependency, weighed on its own
#: severity, dependency scope and scores before the asset's criticality can open a case.
VULNERABILITY_PATHS: frozenset[str] = frozenset({"code_flaw", "new_vulnerability"})
#: #4815: the paths whose signal is a coverage gap (a sensor, a source or a control that no longer sees),
#: never a vulnerability: a CVE their evidence cites is context (``inputs.related_cves``), never weighed
#: by the CVE score policy (KEV, CVSS, EPSS, version checks), never ``exploited_in_wild``.
COVERAGE_PATHS: frozenset[str] = frozenset({"blind_spot", "stale_asset", "control_decay"})
#: #4815: the name of the cap on a coverage gap whose primary asset link is inferred only.
COVERAGE_INFERRED_CAP = "coverage_inferred_link"


def is_coverage_path(facts: SignalFacts) -> bool:
    """#4815: whether *facts* is a coverage gap signal (:data:`COVERAGE_PATHS`, pure)."""
    return facts.trigger_path in COVERAGE_PATHS


def matched_cve_ids(facts: SignalFacts) -> list[str]:
    """#4815: the CVEs the gate matches and scores: :func:`signal_cve_ids`, none on a coverage path (pure)."""
    if is_coverage_path(facts):
        return []
    return signal_cve_ids(facts.subject_ref, facts.subject_label, facts.evidence)


def relationship_software(facts: SignalFacts) -> list[str]:
    """#6301: the software an OpenCTI relationship signal starts from, as its evidence names it (pure).

    A ``relationship:has`` delivery says one product has the CVE; its evidence names that product
    (``software``, and the CPEs). Empty for any other signal, and for a placeholder Software (#4514),
    which names no product.
    """
    evidence = facts.evidence if isinstance(facts.evidence, dict) else {}
    if not str(evidence.get("stix_type") or "").strip().lower().startswith("relationship:"):
        return []
    named = _evidence_list(evidence, *SOFTWARE_EVIDENCE_KEYS)
    return [s for s in dict.fromkeys(named) if not is_placeholder_software(s)]


def cve_software_cves(facts: SignalFacts) -> list[str]:
    """#6301: the CVEs whose OpenCTI software the gate reads for *facts* (#2171), none when it needs none (pure).

    A relationship signal naming its own software is decided on that software alone: the rest of the
    CVE's software is another product's relationship, so reading it would prove the CVE on any product
    of the inventory (a vendor's hardware SKU decided in scope through Windows).
    """
    if relationship_software(facts):
        return []
    return matched_cve_ids(facts)


#: #4125: the dependency scopes of a package the product does not ship (Dependabot ``development``).
DEV_DEPENDENCY_SCOPES: frozenset[str] = frozenset({"development", "dev", "test"})
#: #4125: a source's severity word on the scope scale (GitHub advisories write ``moderate``).
SEVERITY_WORDS: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "moderate": "medium",
    "high": "high",
    "critical": "critical",
}


def cvss_severity(cvss: float | None) -> str:
    """#4125: the CVSS v3 qualitative severity of a base score (``""`` for none or 0)."""
    if cvss is None or cvss <= 0:
        return ""
    return "critical" if cvss >= 9 else "high" if cvss >= 7 else "medium" if cvss >= 4 else "low"


def flaw_severity(evidence: dict[str, Any], cvss: float | None) -> tuple[str, str]:
    """#4125: the severity of a flaw and where it was read: the source's word, else its CVSS (pure).

    ``("", "")`` when neither says it.
    """
    word = SEVERITY_WORDS.get(str(evidence.get("severity") or "").strip().lower(), "")
    if word:
        return word, "source"
    from_cvss = cvss_severity(cvss)
    return (from_cvss, "cvss") if from_cvss else ("", "")


def dependency_scope(evidence: dict[str, Any]) -> str:
    """#4125: the dependency scope the source names (``development``, ``runtime``), lower case, else ``""``."""
    return str(evidence.get("scope") or evidence.get("dependency_scope") or "").strip().lower()


#: #7563: the sources a score may come from beside the evidence, by the fact saying how each was read, with the
#: criteria it can answer. A source not configured reads ``LOOKUP_NOT_CONNECTED``; nothing else is ever asked.
SCORE_SOURCES: dict[str, frozenset[str]] = {
    "score_lookup": frozenset({"cvss", "epss"}),
    "opencrq_score_lookup": frozenset({"cvss", "epss"}),
    "enrichment_score_lookup": frozenset({"cvss", "epss"}),
}
#: #7563: the source of a score read from the public KEV and EPSS data before that read was removed (#7338), and how
#: such a score is marked: kept with its date, never read again.
PUBLIC_SCORES = "public"
PUBLIC_SCORES_KEPT = "kept"


def kept_public_scores(record: Any) -> tuple[float | None, bool, str]:
    """#7563: the public EPSS, KEV listing and read date the decision *record* was taken on (pure).

    ``(None, False, "")`` for a decision no public score weighed in.
    """
    if not isinstance(record, dict):
        return None, False, ""
    reconcile = record.get("reconcile")
    how = reconcile.get("score_lookup_public") if isinstance(reconcile, dict) else None
    if how not in (LOOKUP_READ, PUBLIC_SCORES_KEPT):
        return None, False, ""
    epss: float | None = None
    kev = False
    at = ""
    for check in record.get("policy_checks") or ():
        if not isinstance(check, dict):
            continue
        if check.get("rule") == "kev_always_in" and check.get("source", PUBLIC_SCORES) == PUBLIC_SCORES:
            kev = check.get("value") is True
        elif check.get("rule") == "epss_min" and check.get("source") == PUBLIC_SCORES:
            epss = evidence_scores.score({"epss": check.get("value")}, evidence_scores.EPSS_KEYS)
        else:
            continue
        at = str(check.get("read_at") or at)
    if epss is None and not kev:
        return None, False, ""
    return epss, kev, at or str(record.get("decided_at") or "")


def modules_settled(facts: SignalFacts) -> bool:
    """#7338: whether OpenCTI and OpenCRQ have each said what they hold, or are not connected (pure).

    A module that did not answer may still hold the score: it is waited for, and nothing else is asked.
    """
    settled = (LOOKUP_READ, LOOKUP_NOT_CONNECTED)
    return facts.score_lookup in settled and facts.opencrq_score_lookup in settled


def scores_settled(facts: SignalFacts) -> bool:
    """#7563: whether every source of scores has said what it holds, or is not configured (pure)."""
    return all(getattr(facts, lookup) in (LOOKUP_READ, LOOKUP_NOT_CONNECTED) for lookup in SCORE_SOURCES)


def no_score_source(facts: SignalFacts, name: str) -> bool:
    """#7563: whether no configured source can answer the criterion *name* (``cvss``, ``epss``; pure).

    Such a criterion is not evaluated and holds nothing; a source that was read, or did not answer, is configured.
    """
    return all(
        getattr(facts, lookup) == LOOKUP_NOT_CONNECTED for lookup, answers in SCORE_SOURCES.items() if name in answers
    )


def severity_for_cvss(facts: SignalFacts, minimum: float) -> tuple[str, bool] | None:
    """#7338: the source's severity standing for a CVSS no connected module holds, and whether it meets *minimum*.

    The word meets the minimum when it is at or above the CVSS band the minimum falls in (pure). ``None``
    when the source names no severity, or a module may still hold the score.
    """
    if not scores_settled(facts):
        return None
    word, _source = flaw_severity(facts.evidence, None)
    if not word:
        return None
    band = cvss_severity(minimum)
    return word, not band or _rank(word) >= _rank(band)


def held_for_missing_score(policy: Any, facts: SignalFacts) -> bool:
    """#6320: whether the score thresholds of :func:`decide` still hold *facts* ``score_missing`` (pure).

    The same order as :func:`decide`: KEV first, then the CVSS and the EPSS minimum. A score under its minimum
    ends the hold too (the signal is then ``score_below_policy``), so only a missing score met before any
    other answer keeps it. #7563: a criterion no configured source can answer holds nothing, unless no criterion
    could be read at all.
    """
    if policy is None or policy.missing_score != "hold":
        return False
    scores = signal_scores(facts)
    if scores["kev"] and policy.kev_always_in:
        return False
    read = skipped = False
    for name, minimum in (("cvss", policy.cvss_min), ("epss", policy.epss_min)):
        if minimum is None:
            continue
        if scores[name] is None:
            stated = severity_for_cvss(facts, minimum) if name == "cvss" else None
            if stated is None:
                if no_score_source(facts, name):
                    skipped = True
                    continue
                return True
            if not stated[1]:
                return False
        elif scores[name] < minimum:
            return False
        read = True
    return skipped and not read


def score_cve_ids(facts: SignalFacts) -> list[str]:
    """#4125: the CVEs whose scores the gate weighs: :func:`signal_cve_ids`, plus the advisory CVE a
    listener records as ``cve_id`` (Dependabot, repository advisories), which names no software."""
    return case_cve_ids(facts.subject_ref, facts.subject_label, facts.evidence)


def case_cve_ids(subject_ref: str | None, subject_label: str | None, evidence: Any) -> list[str]:
    """:func:`signal_cve_ids` plus the advisory ``cve_id`` / ``cve_ids`` (#4125, #4362), upper case, in order.

    The CVEs whose scores a signal and its case carry: a Dependabot alert's signal names its CVE as
    ``cve_id`` only, read at each view build, so a signal stored before needs no re-ingest.
    """
    found = signal_cve_ids(subject_ref, subject_label, evidence)
    listed = _evidence_list(evidence, "cve_id", "cve_ids") if isinstance(evidence, dict) else []
    extra = _CVE.findall(" ".join(listed))
    return list(dict.fromkeys([*found, *(c.upper() for c in extra)]))


def scores_in_evidence(evidence: dict[str, Any]) -> bool:
    """#2631: whether *evidence* carries both a CVSS and an EPSS (the store then reads nothing)."""
    keys = (evidence_scores.CVSS_KEYS, evidence_scores.EPSS_KEYS)
    return all(evidence_scores.score(evidence, names) is not None for names in keys)


def _verdict(evidence: dict[str, Any]) -> str:
    return str(evidence.get("verdict") or "").strip().lower()


#: #4205: evidence flags of a GitHub signal whose repository is a fork or archived (``ctem_signal_listeners``).
REPOSITORY_FORK = "repository_fork"
REPOSITORY_ARCHIVED = "repository_archived"
#: Each flag and the repository kind it names, the kinds the GitHub asset sync filters leave out by default.
REPOSITORY_LEFT_OUT: dict[str, str] = {REPOSITORY_FORK: "fork", REPOSITORY_ARCHIVED: "archived"}
#: #5173: the reason of a temporary private fork GitHub opens for a security advisory (``<repo>-ghsa-xxxx-xxxx-xxxx``).
ADVISORY_FORK = "advisory_fork"
_ADVISORY_FORK_NAME = re.compile(r"-ghsa(?:-[0-9a-z]{4}){3}$", re.IGNORECASE)


def is_advisory_fork(repository: object) -> bool:
    """#5173: whether *repository* (``owner/name`` or ``name``) is a temporary private GHSA advisory fork (pure).

    GitHub names such a fork after its advisory and deletes it when the advisory is published: it is never an
    asset of the organization, and the integration usually cannot read it (404).
    """
    name = str(repository or "").strip().strip("/").rsplit("/", 1)[-1]
    return bool(name) and _ADVISORY_FORK_NAME.search(name) is not None


def repository_not_imported(facts: SignalFacts) -> str:
    """#4205: ``fork`` or ``archived`` when the signal's repository is of a kind its source's sync never imports.

    Only a source that declares it (``code.LEFT_OUT_DISCARDS_SIGNALS``, #6760), only a flag its evidence
    carries, only a kind the store read as left out by every assets sync of the source (``include_forks`` /
    ``include_archived`` off); ``""`` otherwise.
    """
    from app.services.inventory.connectors import code as code_hosts

    if facts.source_provider not in code_hosts.LEFT_OUT_DISCARDS_SIGNALS:
        return ""
    for flag, kind in REPOSITORY_LEFT_OUT.items():
        if facts.evidence.get(flag) is True and kind in facts.repositories_left_out:
            return kind
    return ""


def _account_disabled(evidence: dict[str, Any]) -> bool:
    """Whether the evidence says the account is disabled (OpenCTI ``is_disabled``, a directory check)."""
    return evidence.get("account_disabled") is True or evidence.get("account_enabled") is False


# ── reconcile ──────────────────────────────────────────────────────────

#: #1505: the subject kinds a hostname names, matched to the owned domains it sits under.
HOST_SUBJECT_KINDS: frozenset[str] = frozenset({"asset"})
#: #5777: the ``reason_code`` of a signal whose host subject no inventory source has seen past the stale threshold.
ASSET_NOT_SEEN_CODE = "asset_not_seen"
#: #5777: the default of ``attack_surface.stale_after_days`` (``live_devices.DEFAULT_STALE_DAYS``).
DEFAULT_STALE_DAYS = 30


def naming_keys(facts: SignalFacts) -> set[str]:
    """The keys that name the machines a signal is about, and so narrow its reach (#2701, #5777; pure).

    The asset values its evidence names, and the subject itself when it is a host (``HOST_SUBJECT_KINDS``):
    a host side finding whose evidence names no host is about that host, never every device running the
    product its CVE names. A CVE, software or threat subject names no machine and keeps the product reach.
    """
    out = {k for k in (stable_key(v) for v in _evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS)) if k}
    if facts.subject_kind in HOST_SUBJECT_KINDS and stable_key(facts.subject_ref):
        out.add(stable_key(facts.subject_ref))
    return out


def _seen_on(value: str) -> date | None:
    """The day of an ISO 8601 ``last_seen`` (``2026-11-01T08:00:00Z`` or ``2026-11-01``), else ``None`` (pure)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def unseen_subject(
    profile: OrganizationProfile, facts: SignalFacts, resolution: Resolution, today: date
) -> dict[str, str | int] | None:
    """#5777: the evidence of a host subject no inventory source has seen past the stale threshold, else ``None``.

    Only a host subject (``HOST_SUBJECT_KINDS``) on a path that is not a coverage gap (``stale_asset`` is that
    fact's own path). The records the subject names among the resolved assets must all carry a ``last_seen``
    older than ``attack_surface.stale_after_days``; a record with no date, or one seen within the threshold,
    keeps the signal live. A record of the same ``device_id`` seen within the threshold under another name or
    source (#5625) keeps it live too. Pure: the profile and the evidence inventory are already read.
    """
    if facts.subject_kind not in HOST_SUBJECT_KINDS or is_coverage_path(facts):
        return None
    subject = stable_key(facts.subject_ref)
    if not subject:
        return None
    named = [a for a in resolution.assets if subject in inventory_asset_names(a)]
    if not named:
        return None
    surface = getattr(profile, "attack_surface", None)
    days = int(getattr(surface, "stale_after_days", DEFAULT_STALE_DAYS) or DEFAULT_STALE_DAYS)
    limit = today - timedelta(days=days)
    seen = [_seen_on(a.last_seen) for a in named]
    if any(s is None or s >= limit for s in seen):
        return None
    devices = {a.device_id.strip().lower() for a in named if a.device_id.strip()}
    if devices:
        for other in (*profile.assets_exposure, *(facts.evidence_inventory or ())):
            if other.device_id.strip().lower() in devices:
                other_seen = _seen_on(other.last_seen)
                if other_seen is not None and other_seen >= limit:
                    return None
    newest = max(s for s in seen if s is not None)
    lead = next(a for a, s in zip(named, seen, strict=True) if s == newest)
    return {
        "asset": lead.name,
        "source": lead.source,
        "last_seen": newest.isoformat(),
        "days": (today - newest).days,
        "stale_after_days": days,
    }


@dataclass
class Resolution:
    """What the subject resolved to in the profile."""

    assets: list[AssetEntry] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    named_primary_assets: list[str] = field(default_factory=list)
    #: #7464: those of them a person linked to the tracked organization: a recorded link, ``proven``.
    linked_primary_assets: list[str] = field(default_factory=list)
    products: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    #: CTEM-29: the owned domain an identity subject belongs to.
    domains: list[str] = field(default_factory=list)
    #: #1505: the owned domain a host subject sits under (``app.corp.example`` under ``corp.example``).
    #: It places the host in the inventory but carries no criticality: such a host goes to the
    #: watchlist, never one case per host, until an asset or a primary asset names it.
    hosted_domains: list[str] = field(default_factory=list)
    #: #1432: the shipped products the software names, each ``{product, by, repositories}``.
    shipped: list[dict[str, Any]] = field(default_factory=list)
    #: #1432: their source repositories (``owner/name``), the subject's assets.
    repositories: list[str] = field(default_factory=list)
    #: #1591 S3: the primary assets reached through the inventory links, each with its chain
    #: (software -> asset or asset group -> primary asset, role, link source).
    primary_assets: list[dict[str, Any]] = field(default_factory=list)
    #: #7389: the same reach asset by asset, before the assets of a chain are folded into one hop.
    asset_hops: list[tuple[Reacher, dict[str, Any]]] = field(default_factory=list)
    #: #1979: per primary asset key, how many inventory assets reach it ``{assets, direct, via_group}``.
    primary_asset_totals: dict[str, dict[str, int]] = field(default_factory=dict)
    #: #1720: the software references the organization's software and shipped products were matched against.
    software_refs: list[str] = field(default_factory=list)
    #: #2701: ``evidence_assets`` when the evidence names the assets: the reach is those assets alone,
    #: the software only labels and version-checks them; ``""`` when the software sets the reach.
    scope: str = ""
    #: #2777: the profile assets joined only because their product list names a typed software row:
    #: they say the product is present, never that an affected version runs.
    product_assets: list[str] = field(default_factory=list)
    #: #2890: the asset values the evidence names that match no profile asset, asset group, primary asset
    #: or inventory asset, each once by its stable key, in the evidence's own spelling. They are a fact
    #: about exposure (a source sees a host the inventory lacks), never a match, so they never resolve.
    unmatched_assets: list[str] = field(default_factory=list)
    #: #6672: the container image of an Aikido finding whose repository is held, that no inventory read.
    images_not_read: list[str] = field(default_factory=list)
    #: #6136: the bare repository names (no owner part, an Aikido issue detail) that more than one non-fork
    #: ``code_repository`` asset carries, each with the ``owner/name`` candidates: never a match.
    ambiguous_repositories: list[dict[str, Any]] = field(default_factory=list)
    #: #6614: the asset names of the evidence several inventory assets share, where only an asset the evidence does
    #: not single out is linked to a primary asset: ``{name, assets, primary_asset_keys}``. Never a reach.
    shared_names: list[dict[str, Any]] = field(default_factory=list)

    @property
    def resolved(self) -> bool:
        return bool(
            self.assets
            or self.groups
            or self.named_primary_assets
            or self.products
            or self.domains
            or self.repositories
            or self.hosted_domains
            or self.primary_assets
        )


def identity_domain(ref: str) -> str:
    """The domain of an account or an email address (``jdoe@corp.example`` gives ``corp.example``)."""
    text = str(ref or "").strip().lower().rstrip(".")
    return text.rsplit("@", 1)[1] if "@" in text else ""


def owned_domain_of(profile: OrganizationProfile, ref: str) -> str:
    """The owned domain of *profile* an identity *ref* is on (a subdomain counts), ``""`` when none."""
    domain = identity_domain(ref)
    if not domain:
        return ""
    return _under_owned(profile, domain)


def _under_owned(profile: OrganizationProfile, domain: str) -> str:
    for owned in profile.owned_domains:
        if domain == owned or domain.endswith(f".{owned}"):
            return owned
    return ""


def host_owned_domain(profile: OrganizationProfile, ref: str) -> str:
    """#1505: the owned domain a hostname or URL *ref* sits under, ``""`` for an IP or no match."""
    host = stable_key(ref)
    if not host or "@" in host or "." not in host or host.replace(".", "").replace(":", "").isdigit():
        return ""
    return _under_owned(profile, host)


def _product_matches(product: str, ref: str, *, profile_row: bool = True) -> bool:
    """A software product named in a software reference (a name, or a CPE's product part).

    #2628: a bare OS or vendor family (``Windows``, ``Linux``) names only itself, never
    ``Windows Server`` or ``Linux Kernel``; #2685: nor does a bare generic word (``Client``).
    #2777: the one-word rule (``one_word_names_reference``) applies to profile software rows
    only; a shipped product and its vendor (``shipped_match``) pass ``profile_row=False``.
    """
    p, r = product.strip().lower(), ref.strip().lower()
    if not p or not r:
        return False
    # #2711: a compound package name or long title names a profile product only by its full name,
    # else ``Mail`` (a profile product) would join the references through ``mail-mcp-bridge``.
    named = reference_names(product, ref)
    if named is not None:
        return named
    if r.startswith("cpe:"):
        parts = r.split(":")
        # #2777: a CPE's product part joins its words with ``_``: ``unified_communications_manager``
        # is named by the profile row ``Unified Communications Manager``.
        r = (parts[4] if len(parts) > 4 else r).replace("_", " ")
        p = p.replace("_", " ")
    if (is_family_word(p) or is_generic_word(p)) and p != r.replace("_", " "):
        return False
    # #2679: a URL or host name label (a web-app shortcut row) names only itself.
    if p != r and (is_url_like(p) or is_url_like(r)):
        return False
    if profile_row and not ref.strip().lower().startswith("cpe:") and not one_word_names_reference(p, ref):
        return False
    return contains_word(p, r)


def one_word_names_reference(product: str, ref: str) -> bool:
    """Whether a one-word profile *product* may name the multi-word reference *ref* (#2777 point 5).

    One word never names a product of two words or more by being one of them: ``unified`` (an npm
    package) is not ``Unified Communications Manager``. It names *ref* only as its whole name, or as
    the product word after the vendor of a two-word name (``Firefox`` in ``Mozilla Firefox``). A
    product of several words, or a reference of one name word (versions left out), keeps the
    whole-word rule.
    """
    words = [w for w in _TOKEN_WORDS.findall(product.strip().lower()) if w]
    if len(words) != 1:
        return True
    # Name words split on spaces: a joined token (``nginx_plus``) stays one word and the whole-word rule.
    named = ["".join(_TOKEN_WORDS.findall(w)) for w in _name_words_of(ref)]
    named = [w for w in named if w and not w.isdigit()]
    if len(named) < 2:
        return True
    return len(named) == 2 and named[-1] == words[0]


#: #2777: the word tokens of a profile product name.
_TOKEN_WORDS = re.compile(r"[a-z0-9]+")


def _name_words_of(ref: str) -> tuple[str, ...]:
    return ctem_primary_assets._name_tokens(str(ref or ""))


#: #2628: the paths whose subject is a vulnerability on software the organization may run.
VERSION_PATHS: frozenset[str] = frozenset({"new_vulnerability"})
#: #2780: the paths whose subject is a threat matched to the inventory by its software names.
THREAT_PATHS: frozenset[str] = frozenset({"relevant_threat"})


def name_only_hop(hop: dict[str, Any]) -> bool:
    """Whether an inventory hop rests on a software name alone (#2780): no version verified, no CPE,
    no vendor and product. A possible exposure that sets no criticality on a threat path."""
    return not hop.get("version_verified") and bool(hop.get("reference")) and hop.get("match") == "name"


def threat_presence_hop(hop: dict[str, Any]) -> bool:
    """Whether a threat-path hop is presence, not exposure (#2780, #4212): a name-only hop, or a ``cpe``
    hop whose CPE names no version (``*``, ``-``, empty) and that no fixed version verified.
    Sets no criticality on a threat path."""
    if name_only_hop(hop):
        return True

    ref = str(hop.get("reference") or "")
    return (
        not hop.get("version_verified")
        and hop.get("match") == "cpe"
        and ctem_primary_assets.reference_versions(ref) is None
    )


def threat_profile_match(product: str, ref: str) -> bool:
    """Whether software *ref* a threat names is the typed profile *product*, beyond one shared word (#2780).

    The product's full name, a CPE, or a reference whose vendor and product words are the product's:
    ``express`` (a profile npm row) is not ``Express 7 0`` (a hardware family), and a profile product
    met only by one word never widens the reach of the threat as a new reference.
    """
    if " ".join(product.split()).casefold() == " ".join(ref.split()).casefold():
        return True
    if not _product_matches(product, ref) or one_word_in_title(product, ref):
        return False
    return match_kind(ref, product) != "name"


def version_not_verified(facts: SignalFacts, resolution: Resolution) -> int:
    """How many inventory assets an unproven CVE match reached, 0 when the match is proven (#2628).

    A ``new_vulnerability`` signal resolved only through the inventory software index
    (no asset key, no typed software row, no shipped product or repository, no proof)
    names a product family at most: when no reached asset reports the product from an
    installed row with a version, nobody verified the running version, so it goes to
    ``to_validate``. A versioned installed row, a typed software row, an asset or
    repository the signal names, or a proving verdict keeps today's path to a case.

    #4876: a signal whose evidence says its running version was inferred (``version_basis``
    ``inferred``, or ``version_verified`` false) is not proven by the host it names either:
    with no versioned installed row on the assets it reached, it goes to ``to_validate`` too.
    """
    if _verdict(facts.evidence) in PROVING_VERDICTS:
        return 0
    if version_unverified_reach(facts, resolution):
        return max(1, reached_assets(resolution))
    if inferred_version_reach(facts, resolution) or unversioned_tool_reach(facts, resolution):
        return max(1, len({a.name for a in resolution.assets}), reached_assets(resolution))
    return 0


def reached_assets(resolution: Resolution) -> int:
    """How many inventory assets the hops of *resolution* reached with no version proven (pure).

    #6609: the devices a bare OS family alone reached count too (131 Macs read "1 asset"); the ones proven not
    affected count only when no other asset was reached, as the assets of a ``version_not_affected`` decision.
    """
    rows = resolution.primary_asset_totals.values()
    open_assets = sum(int(row.get("assets") or 0) + int(row.get("family_only") or 0) for row in rows)
    return open_assets or sum(int(row.get("not_affected") or 0) for row in rows)


def version_not_affected_reach(resolution: Resolution) -> bool:
    """Whether every inventory hop of *resolution* runs the named product at a version proven not affected (#5238).

    Read only on an unproven reach (:func:`version_unverified_reach`): no asset key, no verified hop. One
    hop with an unknown version, or none at all, keeps the signal ``version_not_verified``.
    """
    hops = resolution.primary_assets
    return bool(hops) and all(hop.get("version_not_affected") for hop in hops)


def closes_not_affected(facts: SignalFacts, resolution: Resolution) -> bool:
    """Whether the devices *resolution* reached would close the signal ``version_not_affected`` (#5238, pure)."""
    return (
        _verdict(facts.evidence) not in PROVING_VERDICTS
        and version_unverified_reach(facts, resolution)
        and version_not_affected_reach(resolution)
    )


def rests_on_installed_version(facts: SignalFacts, resolution: Resolution) -> bool:
    """Whether an installed version alone proves the signal: without it nobody verified the version (#7466, pure)."""
    if not any(hop.get("version_verified") for hop in resolution.primary_assets):
        return False
    unproven = {"version_verified": False, "version_not_affected": False}
    without = replace(
        resolution,
        primary_assets=[{**hop, **unproven} for hop in resolution.primary_assets],
        asset_hops=[(reacher, {**hop, **unproven}) for reacher, hop in resolution.asset_hops],
    )
    return bool(version_not_verified(facts, without))


def device_names(facts: SignalFacts) -> tuple[list[str], list[str]]:
    """The hosts a signal names and the identifiers it gives of a device, each once, as written (#7269, pure).

    A host subject is a host. An opaque id, a MAC or an external reference identifies a device and names none. The ids
    a source gives its own finding (its repository, its image) are neither.
    """
    subject = finding_subject.subject_of(facts.source_provider, facts.evidence)
    vendor_ids = subject.ids if subject is not None else frozenset()
    named = _evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS)
    if facts.subject_kind in HOST_SUBJECT_KINDS:
        named.append(str(facts.subject_ref or ""))
    hosts: dict[str, str] = {}
    identifiers: dict[str, str] = {}
    for value in named:
        key = stable_key(value)
        if key and key not in vendor_ids:
            (identifiers if is_opaque_identifier(value) else hosts).setdefault(key, value)
    for value in _evidence_list(facts.evidence, *IDENTITY_EVIDENCE_KEYS):
        if stable_key(value):
            identifiers.setdefault(stable_key(value), value)
    return list(hosts.values()), list(identifiers.values())


def one_device(facts: SignalFacts) -> bool:
    """Whether every name and id the signal gives is of one device (#7269, pure)."""
    return _device_scoped(facts)


def about_devices(
    profile: OrganizationProfile, facts: SignalFacts, devices: Sequence[AssetEntry], *, every: bool
) -> SignalFacts | None:
    """*facts* as if the signal named *devices*, the ones the inventory proves below the fix (#7269, pure).

    A device a policy exclusion leaves out never discards the others with it: it is left out while another remains.
    ``None`` when they are all left out and they are not *every* device below the fix: nothing is then settled.
    """
    kept = [d for d in devices if _excluded(profile, Resolution(assets=[d])) is None]
    if not kept and not every:
        return None
    named = kept or list(devices)
    left = {k: v for k, v in facts.evidence.items() if k not in (*ASSET_EVIDENCE_KEYS, *IDENTITY_EVIDENCE_KEYS)}
    evidence = {**left, "assets": list(dict.fromkeys(d.name for d in named))}
    return replace(facts, evidence=evidence, evidence_inventory=tuple(named))


def stated_below_fix(facts: SignalFacts, software: list[str]) -> str:
    """The running version the evidence states that the CVE affects, ``""`` when it states none (#7269, pure)."""
    flaw = flaw_versions(facts, software)
    for version in stated_versions.evidence_running_versions(facts.evidence):
        if stated_versions.states_version(version) and any(
            version_basis(ref, [version], ref, fixed_version=flaw) in {"exact", "range", "below_fix"}
            for ref in software
        ):
            return version
    return ""


def signal_devices(
    facts: SignalFacts, resolution: Resolution, primary_assets: PrimaryAssetIndex | None = None
) -> DeviceCheck:
    """What the signal alone says of the devices a discard would leave out (#7269, pure).

    The check of a caller that compared no inventory device: a named device nothing matched, a stated version below the
    fix, and a link index that was cut each keep the CVE open.
    """
    missing = list(resolution.unmatched_assets)
    if not missing and resolution.scope != EVIDENCE_ASSETS_SCOPE:
        hosts, identifiers = device_names(facts)
        missing = hosts or identifiers
    return DeviceCheck(
        missing=tuple(missing),
        stated="" if resolution.scope == EVIDENCE_ASSETS_SCOPE else stated_below_fix(facts, resolution.software_refs),
        unread="its links were cut" if primary_assets is not None and primary_assets.truncated else "",
    )


#: #5986: the ``version_basis`` value a decision records for an agent's row that states no version fact at all.
NO_VERSION_BASIS = "none"


def unversioned_tool_reach(facts: SignalFacts, resolution: Resolution) -> bool:
    """Whether an agent's ``new_vulnerability`` row reached assets with no version fact at all (#5986).

    Recorded through the signal tool (``recorded_via`` ``tool``), the evidence states no running or
    installed version and no read basis, and no reached hop is ``version_verified``: the host the
    evidence names proves the host, not the version, so KEV never proves it. A listener or API row
    (a scanner, an EDR) keeps today's path.
    """
    if facts.trigger_path not in VERSION_PATHS or facts.recorded_via != "tool":
        return False
    if stated_versions.has_version_fact(facts.evidence) or stated_versions.version_inferred(facts.evidence):
        return False
    return not any(hop.get("version_verified") for hop in resolution.primary_assets)


def inferred_version_reach(facts: SignalFacts, resolution: Resolution) -> bool:
    """Whether a ``new_vulnerability`` signal with an inferred version reached no versioned installed row (#4876).

    A host the evidence names proves the host, not the version: only a hop ``version_verified`` (an
    installed row with a version on a reached asset) supersedes the recorder's own inference.
    """
    if facts.trigger_path not in VERSION_PATHS or not stated_versions.version_inferred(facts.evidence):
        return False
    return not any(hop.get("version_verified") for hop in resolution.primary_assets)


def name_only_reach(resolution: Resolution, *, typed_products: bool = True) -> bool:
    """Whether *resolution* reached the organization by a software name alone (#2628, #2685).

    Only inventory software chains, each naming the software it matched, none from an
    installed row that reports a version, and no asset key, typed software row (a bare
    family excepted), repository or domain: nobody verified the organization runs it.
    *typed_products* False (#2777) reads a typed software row, and the profile assets it
    joined, as presence only: the hops' ``version_verified`` flags decide.
    """
    if not resolution.primary_assets:
        return False
    named_assets = (
        resolution.assets
        if typed_products
        else [a for a in resolution.assets if a.name not in resolution.product_assets]
    )
    # A typed software row that is a bare family (``Windows``) proves no product either.
    if (
        named_assets
        or resolution.groups
        or resolution.named_primary_assets
        or (typed_products and any(not is_family_word(p) for p in resolution.products))
        or resolution.repositories
        or resolution.domains
        or resolution.hosted_domains
    ):
        return False
    hits = resolution.primary_assets
    if not all(str(hit.get("software") or "") for hit in hits):
        return False
    return not any(hit.get("version_verified") for hit in hits)


def threat_unverified_reach(facts: SignalFacts, resolution: Resolution) -> bool:
    """Whether a threat reached the organization with no hop ``version_verified`` (#6008).

    On a threat path the typed products come from the threat's own software list, not from the
    inventory: they prove nothing about the hosts the hops reached, so the reach is read on the hops
    alone (:func:`name_only_reach` with *typed_products* False). An asset, group, primary asset,
    repository or domain the subject or its evidence names keeps today's path.
    """
    return facts.trigger_path in THREAT_PATHS and name_only_reach(resolution, typed_products=False)


def version_unverified_reach(facts: SignalFacts, resolution: Resolution) -> bool:
    """Whether a CVE reached the organization with no running version proven (#2628, #2777).

    A name-only reach, or on a ``new_vulnerability`` signal a reach through typed software
    rows whose hops are none ``version_verified``: a typed row proves the product is present,
    not that an affected version runs. An asset, group, primary asset, repository or domain
    the subject or its evidence names keeps today's path.
    """
    if facts.trigger_path not in VERSION_PATHS:
        return False
    return (
        name_only_reach(resolution) or name_only_reach(resolution, typed_products=False) or name_only_links(resolution)
    )


def name_only_links(resolution: Resolution) -> bool:
    """Whether every inventory link of *resolution* is a name-only hop (#3949).

    A typed software row resolved elsewhere (``Node.js`` from the CVE's CPEs) says the product is
    present, it never verifies the assets the hops reached: when each hop matched a software name
    alone (``Python`` inside ``python-hyper brotlicffi``) and none is ``version_verified``, nobody
    proved an affected version runs. An asset, group or primary asset the evidence names, or a
    repository or shipped product the software resolved to, keeps today's path.
    """
    hops = resolution.primary_assets
    if not hops or resolution.scope == EVIDENCE_ASSETS_SCOPE:
        return False
    if resolution.named_primary_assets or resolution.groups or resolution.domains or resolution.repositories:
        return False
    if any(a.name not in resolution.product_assets for a in resolution.assets):
        return False
    return all(name_only_hop(hop) for hop in hops)


def _cpe_vendor_product(ref: str) -> tuple[str, str] | None:
    """``(vendor, product)`` of a CPE 2.3 (``cpe:2.3:a:v:p:...``) or 2.2 (``cpe:/a:v:p``) string, else ``None``."""
    text = ref.strip().lower()
    if text.startswith("cpe:2.3:"):
        parts = text.split(":")
        return (parts[3], parts[4]) if len(parts) > 4 and parts[3] and parts[4] else None
    if text.startswith("cpe:/"):
        parts = text[len("cpe:/") :].split(":")
        return (parts[1], parts[2]) if len(parts) > 2 and parts[1] and parts[2] else None
    return None


def _cpe_token(value: str) -> str:
    """A vendor or product name as a CPE writes it (lower case, spaces as underscores)."""
    return re.sub(r"\s+", "_", value.strip().lower())


def shipped_match(entry: ShippedProduct, ref: str) -> str:
    """How a software reference names a shipped product (#1432): ``cpe``, ``product`` or ``""`` (no match).

    By CPE first: a CPE reference whose vendor and product are those of the
    row's CPE (any version). Then by product and vendor: a CPE reference whose
    vendor and product are the row's names, or a name that is the product
    itself, or that names the product and, when the row has one, its vendor.
    """
    text = str(ref or "").strip()
    if not text:
        return ""
    named = _cpe_vendor_product(text)
    own = _cpe_vendor_product(entry.cpe) if entry.cpe else None
    if named and own and named == own:
        return "cpe"
    if named:
        product_ok = named[1] == _cpe_token(entry.product)
        return "product" if product_ok and (not entry.vendor or named[0] == _cpe_token(entry.vendor)) else ""
    if text.lower() == entry.product.lower():
        return "product"
    if not _product_matches(entry.product, text, profile_row=False):
        return ""
    return "product" if entry.vendor and _product_matches(entry.vendor, text, profile_row=False) else ""


#: #1720: the relationships of a threat that name the software it reaches (OpenCTI ``targets``,
#: ``uses``, and ``has`` read from the software side).
THREAT_SOFTWARE_RELATIONSHIPS: frozenset[str] = frozenset({"targets", "uses", "has"})
#: #1720: the evidence keys a threat's targeted or used software is listed under.
THREAT_SOFTWARE_KEYS: tuple[str, ...] = ("targets", "uses", "targeted_software", "targeted_products")
#: #1720: the scorer's matched field naming the products a threat matched, ``products (A, B)``.
_MATCHED_PRODUCTS = re.compile(r"\b(?:tech[ _]stack|software|products?)\s*\(([^()]*)\)", re.IGNORECASE)


def threat_software(evidence: dict[str, Any]) -> list[str]:
    """#1720: the software a threat subject (a campaign, an intrusion set, a malware) names.

    Read from the lists of :data:`THREAT_SOFTWARE_KEYS`, from ``relationships``
    (``{relationship_type, target}`` or ``{type, name}`` objects, kept when the
    type is one of :data:`THREAT_SOFTWARE_RELATIONSHIPS`), and from the
    scorer's ``matched_fields`` (``products (Microsoft 365, GitHub)``). Each
    name is then matched to the organization's software like any software reference.
    """
    found = _evidence_list(evidence, *THREAT_SOFTWARE_KEYS)
    relationships = evidence.get("relationships")
    for rel in relationships if isinstance(relationships, list) else []:
        if not isinstance(rel, dict):
            continue
        kind = str(rel.get("relationship_type") or rel.get("type") or "").strip().lower()
        name = str(rel.get("target") or rel.get("name") or "").strip()
        if kind in THREAT_SOFTWARE_RELATIONSHIPS and name:
            found.append(name)
    for text in _evidence_list(evidence, "matched_fields"):
        for group in _MATCHED_PRODUCTS.findall(text):
            found += [part.strip() for part in group.split(",") if part.strip()]
    return list(dict.fromkeys(found))


def runs_in_profile(profile: OrganizationProfile, name: str) -> list[str]:
    """The software products and assets of *profile* a software or asset *name* names (CTEM-08).

    *name* is the source of an OpenCTI ``has`` relationship (a Software name
    or CPE, an Infrastructure or System name). Empty: the organization does
    not run it, and the "vulnerability on software we run" rule drops it.
    """
    text = str(name or "").strip()
    if not text:
        return []
    found = [
        entry.product
        for entry in profile.software
        if _product_matches(entry.product, text) or (entry.cpe and entry.cpe.lower() == text.lower())
    ]
    key = stable_key(text)
    found += [a.name for a in profile.assets_exposure if key in {stable_key(a.name), stable_key(a.external_id)}]
    return list(dict.fromkeys(found))


def evidence_fixed_version(evidence: dict[str, Any]) -> str | None:
    """The fixed version a signal's evidence carries (its own, else its case fix's), ``None`` when unknown (#2747)."""
    fix = evidence.get("case_fix")
    for value in (evidence.get("fixed_version"), fix.get("fixed_version") if isinstance(fix, dict) else None):
        text = str(value or "").strip()
        if text:
            return text[:100]
    return None


def evidence_branch_fixes(evidence: dict[str, Any]) -> list[str]:
    """Every fixed version the evidence names, one per release branch when OpenCTI knows several (#2777).

    Read from ``fixed_versions`` (a list, or a mapping by platform or branch) of the evidence and
    of its case fix, after the single ``fixed_version``; ``[]`` when none is known.
    """
    found: list[str] = []
    fix = evidence.get("case_fix")
    for holder in (evidence, fix if isinstance(fix, dict) else {}):
        many = holder.get("fixed_versions")
        values = many.values() if isinstance(many, dict) else many if isinstance(many, (list, tuple)) else ()
        # A product fixed on several release lines holds a list of fixes (#3954): each counts.
        flat = [v for value in values for v in (value if isinstance(value, (list, tuple)) else [value])]
        for value in (holder.get("fixed_version"), *flat):
            text = str(value or "").strip()[:100]
            if text and text not in found:
                found.append(text)
    return found


#: #2829: ``reconcile.fixed_version_source`` values: the evidence, OpenCTI's ``remediates`` Software,
#: a Course of Action naming a version, or nothing known.
FIX_SOURCE_EVIDENCE = "evidence"
FIX_SOURCE_REMEDIATES = "opencti_remediates"
FIX_SOURCE_COURSE_OF_ACTION = "course_of_action"
FIX_SOURCE_NONE = "none"


def signal_fixes(facts: SignalFacts) -> tuple[list[str], str]:
    """#2829: the fixed versions the gate checks a versionless reference on, and where they came from (pure).

    The evidence's own (:func:`evidence_branch_fixes`) first; else the ones the store read from
    OpenCTI (``remediates`` Software, else a Course of Action); else ``([], "none")``, and a
    versionless reference stays unverified (#2747).
    """
    found = evidence_branch_fixes(facts.evidence)
    if found:
        return found, FIX_SOURCE_EVIDENCE
    read = [v for v in dict.fromkeys(str(f).strip()[:100] for f in facts.cve_fixes) if v]
    if read and facts.cve_fix_source in {FIX_SOURCE_REMEDIATES, FIX_SOURCE_COURSE_OF_ACTION}:
        return read, facts.cve_fix_source
    return [], FIX_SOURCE_NONE


def _evidence_product_fixes(evidence: dict[str, Any]) -> list[tuple[str, str]]:
    """#6609: the ``(product, fix)`` pairs of the evidence's ``fixed_versions`` mappings; a release branch is no product."""
    fix = evidence.get("case_fix")
    out: list[tuple[str, str]] = []
    for holder in (evidence, fix if isinstance(fix, dict) else {}):
        many = holder.get("fixed_versions")
        for product, value in many.items() if isinstance(many, dict) else ():
            if str(product).strip()[:1].isdigit():
                continue
            for version in value if isinstance(value, (list, tuple)) else [value]:
                if text := str(version or "").strip()[:100]:
                    out.append((str(product), text))
    return out


#: The affected ranges a decision keeps. A list past it is not kept: a cut one would clear a version it left out.
AFFECTED_RANGES_KEPT = 300


def kept_ranges(facts: SignalFacts) -> list[list[str]]:
    """#6750: the ``[name, version]`` of the CVE's affected ranges, as the decision record keeps them (pure)."""
    ranges = facts.cve_ranges or tuple(signal_facts.evidence_ranges(facts.evidence))
    return [list(pair) for pair in ranges] if len(ranges) <= AFFECTED_RANGES_KEPT else []


def flaw_versions(facts: SignalFacts, software: list[str]) -> FlawVersions:
    """#6750: the fixes and the affected ranges of the signal's CVE, each with the product it is of (pure).

    The ranges OpenCTI states, else those the evidence lists.
    """
    fixes, source = signal_fixes(facts)
    named = _evidence_product_fixes(facts.evidence) if source == FIX_SOURCE_EVIDENCE else list(facts.cve_product_fixes)
    ranges = facts.cve_ranges or tuple(signal_facts.evidence_ranges(facts.evidence))
    return FlawVersions(
        tuple(fixes),
        tuple(named),
        ranges,
        tuple(software),
        products=facts.cve_products,
        other_rows=frozenset(facts.other_rows),
    )


def _range_fixes(facts: SignalFacts, resolution: Resolution) -> list[str]:
    flaw = flaw_versions(facts, resolution.software_refs)
    refs = dict.fromkeys(str(hop.get("reference") or "") for hop in resolution.primary_assets)
    return list(dict.fromkeys(fix for ref in refs if ref for fix in flaw.of(ref)[0]))


def resolve(
    profile: OrganizationProfile, facts: SignalFacts, primary_assets: PrimaryAssetIndex | None = None
) -> Resolution:
    """Resolve the subject (and the assets its evidence names) to the profile.

    With *primary_assets* (#1591 S3), the software the signal names and the subject's
    keys are also followed to the inventory assets that run it and the primary assets
    they or their groups support.
    """
    out = Resolution()
    # #4671: the profile's asset keys are read from its index, built once per profile, never per signal.
    index = profile_keys(profile)
    # #5777: a host subject names its machine as an evidence asset does, so it narrows the reach the same way.
    # #6672: the ids such a signal carries (its issue, repository and image) are its source's own.
    subject = finding_subject.subject_of(facts.source_provider, facts.evidence)
    vendor_ids: frozenset[str] = subject.ids if subject is not None else frozenset()
    evidence_keys = set(naming_keys(facts)) - vendor_ids
    keys = [stable_key(facts.subject_ref)]
    keys += [stable_key(facts.source_external_id)] if subject is None else []
    keys += [stable_key(v) for v in _evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS)]
    keys = [k for k in keys if k not in vendor_ids]
    # #3509: an OpenAEV asset's MACs and external reference name the machine another source holds.
    identity_keys = evidence_identity_keys(facts.evidence)
    keys += sorted(identity_keys)
    keys = [k for k in dict.fromkeys(keys) if k]
    out.keys = keys
    wanted = set(keys)
    # #2701: whether an asset, group or primary asset was named by the evidence itself, or (#5777) by a host subject.
    narrow = False
    identified = False
    for position in index.assets_named(wanted, identity_keys):
        asset = profile.assets_exposure[position]
        names = index.names[position]
        by_identity = bool(identity_keys & index.identity[position]) if identity_keys else False
        if names & wanted or by_identity:
            out.assets.append(asset)
            narrow = narrow or bool(names & evidence_keys) or by_identity
            identified = identified or by_identity
    # #5383: an evidence host past the profile's cap, read from the inventory records, is matched the same way.
    listed = {_asset_bucket(a) for a in out.assets}
    for asset in facts.evidence_inventory or ():
        names = inventory_asset_names(asset)
        # #5387 review: a record past the cap named by its MAC or external reference, as in-profile (#3509).
        by_identity = bool(identity_keys & asset_identity_keys(asset)) if identity_keys else False
        if (names & wanted or by_identity) and _asset_bucket(asset) not in listed:
            listed.add(_asset_bucket(asset))
            out.assets.append(asset)
            narrow = narrow or bool(names & evidence_keys) or by_identity
            identified = identified or by_identity
    # #6672: a source's own id matches the rows of that source alone, which then reach by their own name.
    repository_held = False
    if subject is not None:
        rows, repository_held = _resolve_source_rows(index, profile, facts, subject, out)
        narrow = narrow or bool(rows)
        named_by_row = dict.fromkeys(k for a in rows for k in (stable_key(a.name), stable_key(a.hostname)) if k)
        keys += [k for k in named_by_row if k not in wanted]
    for group in profile.asset_groups:
        names = {stable_key(group.name), stable_key(group.external_id)} - {""}
        if names & wanted:
            out.groups.append(group.name)
            narrow = narrow or bool(names & evidence_keys)
    # CTEM-29: the primary assets a tracked organization's services support, named in the evidence.
    named = {n.strip().lower() for n in _evidence_list(facts.evidence, "primary_assets")}
    # #7464: and those linked to that organization in its profile.
    linked = {" ".join(n.split()).casefold() for n in facts.linked_primary_assets}
    for pa in profile.primary_assets:
        if " ".join(pa.name.split()).casefold() in linked:
            out.linked_primary_assets.append(pa.name)
            named.add(pa.name.lower())
        names = frozenset({stable_key(pa.name), *(stable_key(i) for i in pa.known_ids)} - {""})
        if names & wanted or pa.name.lower() in named:
            out.named_primary_assets.append(pa.name)
            narrow = narrow or bool(names & evidence_keys) or pa.name.lower() in named
    if not narrow and evidence_keys and primary_assets is not None:
        # An inventory asset the profile's capped list does not hold still names the reach.
        narrow = any(evidence_keys & r.keys for r in primary_assets.reachers)
    # #6136: a bare repository name no id read turned into ``owner/name`` names the one non-fork repository of that name.
    bare_matched = _resolve_bare_repositories(profile, facts, out)
    narrow = narrow or bool(bare_matched)
    # #3509: a machine matched on its MAC or external reference is in the inventory, whatever its name.
    out.unmatched_assets = [] if identified else _unmatched_evidence_assets(profile, facts, primary_assets)
    # #6306: a device-scoped finding names ONE device by its several identifiers (name, machine id, directory
    # id): once one of them matched an inventory asset, the others are that asset's, never other hosts.
    if out.unmatched_assets and out.assets and _device_scoped(facts):
        out.unmatched_assets = []
    if bare_matched:
        out.unmatched_assets = [a for a in out.unmatched_assets if stable_key(a) not in bare_matched]
    # #6672: the values of one finding are one subject: what is left of it is told apart, not listed.
    if subject is not None:
        out.unmatched_assets, out.images_not_read = finding_subject.split_unmatched(
            subject,
            out.unmatched_assets,
            looked_up=keys,
            matched=[a.name for a in out.assets],
            repository_held=repository_held,
        )
    if narrow:
        out.scope = EVIDENCE_ASSETS_SCOPE
    if facts.subject_kind == "identity":
        owned = owned_domain_of(profile, facts.subject_ref)
        if owned:
            out.domains.append(owned)
    elif facts.subject_kind in HOST_SUBJECT_KINDS and not (out.assets or out.groups or out.named_primary_assets):
        hosted = host_owned_domain(profile, facts.subject_ref)
        if hosted:
            out.hosted_domains.append(hosted)
    software = _evidence_list(facts.evidence, *SOFTWARE_EVIDENCE_KEYS)
    if facts.subject_kind == "software":
        software.insert(0, facts.subject_ref)
    if facts.subject_kind == "threat":
        software += threat_software(facts.evidence)
    # #2171: the software OpenCTI says has the CVEs the signal names; #6301: never for a relationship
    # naming its own software, which is decided on that software alone.
    if not relationship_software(facts):
        software += [s for s in facts.cve_software if str(s or "").strip()]
    # #2523: the software OpenCTI says the threat targets or uses.
    software += [s for s in facts.threat_software if str(s or "").strip()]
    # #4514: a placeholder reference (``n/a n/a (n/a)``) names no product: never matched to the inventory.
    software = [s for s in dict.fromkeys(software) if not is_placeholder_software(s)]
    out.software_refs = software
    # #2780: on a threat path a profile product is resolved by more than one shared word.
    matches = threat_profile_match if facts.trigger_path in THREAT_PATHS else _product_matches
    # #4409 sixth reopen: per profile row, only the references sharing a word with it (or its CPE) are read:
    # 500 rows against a CVE's thousand Software names were half a million matches per resolve.
    by_cpe = {ref.lower() for ref in software}
    refs_index = ProductIndex(software) if software else None
    for entry in profile.software:
        if entry.cpe and entry.cpe.lower() in by_cpe:
            out.products.append(entry.product)
            continue
        if refs_index is None:
            continue
        if any(matches(entry.product, ref) for ref in refs_index.sharing(entry.product)):
            out.products.append(entry.product)
    if not narrow:
        # #2701: named assets are the whole reach; the software adds no repository of its own.
        _resolve_shipped(profile, software, out)
        _resolve_repositories(profile, software, out)
    if primary_assets is not None:
        refs = list(dict.fromkeys([*software, *out.products]))
        # #3198: on a threat path a one-word label (``open``, ``react``) never reaches a multi-word
        # title (``NGINX Open Source``, ``React Server Components``) by one of its words.
        by_word = facts.trigger_path not in THREAT_PATHS
        fixes = flaw_versions(facts, software)
        cves = matched_cve_ids(facts)
        # #5700: the signal's CVEs, so an endpoint finding's running version on the same CVE verifies a hop.
        out.primary_assets = primary_assets.reach(
            refs,
            keys,
            keys_only=narrow,
            fixed_version=fixes,
            titles_by_word=by_word,
            cves=cves,
            running_versions=stated_versions.evidence_running_versions(facts.evidence),
            on_hop=lambda reacher, hop: out.asset_hops.append((reacher, hop)),
        )
        out.primary_asset_totals = primary_assets.totals(
            refs,
            keys,
            keys_only=narrow,
            titles_by_word=by_word,
            fixed_version=fixes,
            cves=cves,
        )
        out.shared_names = _shared_names(facts, keys, evidence_keys, primary_assets)
    if out.products and not narrow:
        # #4671: an asset already listed is found by its name, id and hostname first, then compared:
        # ``asset not in out.assets`` compared every listed asset field by field, 10 million pydantic
        # comparisons for 20 signals on 5,000 assets running a CVE's products (26 s of a 46 s profile).
        listed: dict[tuple[str, str, str], list[Any]] = {}
        for asset in out.assets:
            listed.setdefault(_asset_bucket(asset), []).append(asset)
        for position in index.assets_running({p.lower() for p in out.products}):
            asset = profile.assets_exposure[position]
            same = listed.setdefault(_asset_bucket(asset), [])
            if asset not in same:
                same.append(asset)
                out.assets.append(asset)
                out.product_assets.append(asset.name)
    return out


def _shared_names(
    facts: SignalFacts, keys: list[str], evidence_keys: set[str], primary_assets: PrimaryAssetIndex
) -> list[dict[str, Any]]:
    """#6614: the asset names of the evidence that lend no link, in the evidence's own spelling (pure).

    ``PrimaryAssetIndex.named`` reads every key of the signal, so a device id beside a shared name settles it.
    """
    lent = {k: held for k, held in primary_assets.named(keys)[1].items() if k in evidence_keys}
    if not lent:
        return []
    spelled: dict[str, str] = {}
    for value in [*_evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS), facts.subject_ref]:
        spelled.setdefault(stable_key(value), str(value).strip())
    return [
        {"name": spelled.get(k, k), "assets": held.assets, "primary_asset_keys": list(held.primary_asset_keys)}
        for k, held in lent.items()
    ]


def _asset_bucket(asset: Any) -> tuple[str, str, str]:
    """#4671: the fields two equal assets share, so an equality test reads only the assets that hold them."""
    return (str(asset.name or ""), str(asset.external_id or ""), str(asset.hostname or ""))


@dataclass(frozen=True)
class ProfileKeys:
    """#4671: the keys of a profile's assets, by position in ``assets_exposure``, built once per profile.

    :func:`resolve` read every asset of the profile three times per signal (its names and identity keys,
    the inventory's names and addresses, the products it runs): 5,000 assets folded by :func:`stable_key`
    on every decision, the largest part of the scope gate's resolve on ctem.one (11 to 28 s a pass of
    the signal inbox, build a23c58a). The index answers the same assets, in the profile's order.
    """

    names: tuple[frozenset[str], ...]
    identity: tuple[frozenset[str], ...]
    by_name: dict[str, tuple[int, ...]]
    by_identity: dict[str, tuple[int, ...]]
    by_product: dict[str, tuple[int, ...]]
    known: frozenset[str]

    def assets_named(self, keys: set[str], identity_keys: set[str]) -> list[int]:
        """The positions of the assets one of *keys* names or one of *identity_keys* identifies, in order."""
        found = {i for key in keys for i in self.by_name.get(key, ())}
        found |= {i for key in identity_keys for i in self.by_identity.get(key, ())}
        return sorted(found)

    def assets_running(self, products: set[str]) -> list[int]:
        """The positions of the assets running one of *products* (lower-cased), in order."""
        return sorted({i for product in products for i in self.by_product.get(product, ())})


def _build_profile_keys(assets: list[AssetEntry]) -> ProfileKeys:
    names: list[frozenset[str]] = []
    identity: list[frozenset[str]] = []
    by_name: dict[str, list[int]] = {}
    by_identity: dict[str, list[int]] = {}
    by_product: dict[str, list[int]] = {}
    known: set[str] = set()
    for position, asset in enumerate(assets):
        named = frozenset({stable_key(asset.name), stable_key(asset.external_id), stable_key(asset.hostname)} - {""})
        names.append(named)
        for key in named:
            by_name.setdefault(key, []).append(position)
        keys = frozenset(asset_identity_keys(asset))
        identity.append(keys)
        for key in keys:
            by_identity.setdefault(key, []).append(position)
        for product in {t.lower() for t in asset.products}:
            by_product.setdefault(product, []).append(position)
        known |= {stable_key(asset.name), stable_key(asset.external_id), stable_key(asset.hostname)}
        known |= {stable_key(ip) for ip in asset.ip}
        # #6306: the device id and serial the inventory matcher answers exactly (#5614) name the asset too.
        known |= inventory_device_keys(asset)
    return ProfileKeys(
        names=tuple(names),
        identity=tuple(identity),
        by_name={k: tuple(v) for k, v in by_name.items()},
        by_identity={k: tuple(v) for k, v in by_identity.items()},
        by_product={k: tuple(v) for k, v in by_product.items()},
        known=frozenset(known),
    )


#: #4671: how many asset lists :func:`profile_keys` keeps an index for (the oldest dropped first).
PROFILE_KEYS_KEPT = 8
#: #6299: seconds an asset list keeps its index after its last use. A list a newer one replaced is never read again,
#: so with the count alone the last eight lists of 5,000 assets stayed alive in every worker process.
PROFILE_KEYS_SECONDS = 600.0
#: ``id(asset list)`` to ``(the list, its length, its index, when it was last used)``, least recently used first.
_PROFILE_KEYS: OrderedDict[int, tuple[Any, int, ProfileKeys, float]] = OrderedDict()
_PROFILE_KEYS_LOCK = threading.Lock()
#: #6299: the :class:`AssetEntry` fields :func:`_build_profile_keys` reads: what an index depends on.
PROFILE_KEY_FIELDS: tuple[str, ...] = (
    "name",
    "external_id",
    "hostname",
    "mac",
    "ip",
    "products",
    "device_id",
    "serial",
)
#: #6299: the indexes in use, by the digest of those fields: a sync that only moves ``last_seen`` keeps one index.
_SHARED_PROFILE_KEYS: weakref.WeakValueDictionary[bytes, ProfileKeys] = weakref.WeakValueDictionary()


def _profile_keys_digest(assets: list[AssetEntry]) -> bytes:
    """#6299: the digest of what the index of *assets* is built from, in the list's order (pure)."""
    digest = hashlib.blake2b(digest_size=16)
    for asset in assets:
        digest.update(repr([getattr(asset, name) for name in PROFILE_KEY_FIELDS]).encode())
    return digest.digest()


def profile_keys(profile: OrganizationProfile) -> ProfileKeys:
    """#4671: the :class:`ProfileKeys` of *profile*, built once per asset list.

    Keyed by the identity of the asset list (held, so an id is never reused under the entry) and its
    length: a profile the drain keeps is read by every decision of its passes, from the CPU lane's
    threads (hence the lock); a list grown in place is indexed again. #6299: the list, never the
    profile: each read copies the hydrated profile over the same list, so the last eight copies stayed
    alive here, each with its own index and its own software entries (85,472 on ctem.one). Lists whose assets
    carry the same keys share one index, and a list unused for :data:`PROFILE_KEYS_SECONDS` is dropped.
    """
    assets = profile.assets_exposure
    key = id(assets)
    now = time.monotonic()
    with _PROFILE_KEYS_LOCK:
        held = _PROFILE_KEYS.get(key)
        if held is not None and held[0] is assets and held[1] == len(assets):
            _PROFILE_KEYS[key] = (assets, held[1], held[2], now)
            _PROFILE_KEYS.move_to_end(key)
            _drop_unused_profile_keys(now)
            return held[2]
    digest = _profile_keys_digest(assets)
    with _PROFILE_KEYS_LOCK:
        shared = _SHARED_PROFILE_KEYS.get(digest)
    built = shared if shared is not None else _build_profile_keys(assets)
    with _PROFILE_KEYS_LOCK:
        built = _SHARED_PROFILE_KEYS.setdefault(digest, built)
        _PROFILE_KEYS[key] = (assets, len(assets), built, now)
        _PROFILE_KEYS.move_to_end(key)
        _drop_unused_profile_keys(now)
    return built


def _drop_unused_profile_keys(now: float) -> None:
    """#6299: drop the lists past the count or unused for too long, oldest use first (under the lock)."""
    while _PROFILE_KEYS:
        oldest = next(iter(_PROFILE_KEYS.values()))
        if len(_PROFILE_KEYS) <= PROFILE_KEYS_KEPT and now - oldest[3] < PROFILE_KEYS_SECONDS:
            return
        _PROFILE_KEYS.popitem(last=False)


def unmatched_assets_skipped(profile: OrganizationProfile, facts: SignalFacts | None = None) -> bool:
    """#2890 review: whether the profile's asset list is too short to call an evidence host absent.

    #5383: not when the store read the evidence hosts from the inventory records (``facts.evidence_inventory``).
    """
    if facts is not None and facts.evidence_inventory is not None:
        return False
    return profile_assets_capped(profile)


def profile_assets_capped(profile: OrganizationProfile) -> bool:
    """#5383: whether the profile's asset list was cut at its model cap (more inventory assets than it holds)."""
    return len(profile.assets_exposure) >= PROFILE_ASSET_CAP


def inventory_asset_names(asset: AssetEntry) -> frozenset[str]:
    """#5383: the keys an asset is named by (its name, external id and hostname), as the profile index folds them."""
    return frozenset({stable_key(asset.name), stable_key(asset.external_id), stable_key(asset.hostname)} - {""})


def _device_scoped(facts: SignalFacts) -> bool:
    """#6306: whether the signal's evidence assets are the identifiers of one device, as its source declares (pure)."""
    evidence = facts.evidence if isinstance(facts.evidence, dict) else {}
    return str(evidence.get("event") or "") in declared_signals.ONE_DEVICE_EVENTS


def inventory_device_keys(asset: AssetEntry) -> frozenset[str]:
    """#6306: the device keys an inventory asset is known by (its directory device id and serial), folded.

    The inventory matcher answers both exactly (#5614): an evidence value equal to one names that asset,
    so it is never an evidence host the inventory lacks.
    """
    return frozenset({stable_key(asset.device_id), stable_key(asset.serial)} - {""})


def evidence_hosts_past_cap(profile: OrganizationProfile, facts: SignalFacts) -> list[str]:
    """#5383: the evidence asset values the store reads from the inventory records (pure).

    Only when the profile's asset list is capped, and only the values no profile asset names or addresses:
    each once by :func:`stable_key`, in the evidence's own spelling. Empty below the cap.
    """
    if not profile_assets_capped(profile):
        return []
    known = profile_keys(profile).known
    out: dict[str, str] = {}
    # #6672: a source's own id names no record of another source; the store reads the rows it keys apart.
    subject = finding_subject.subject_of(facts.source_provider, facts.evidence)
    vendor_ids = subject.ids if subject is not None else frozenset()
    for value in _evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS):
        key = stable_key(value)
        if key and key not in known and key not in vendor_ids:
            out.setdefault(key, value)
    return list(out.values())


def _resolve_source_rows(
    index: ProfileKeys,
    profile: OrganizationProfile,
    facts: SignalFacts,
    subject: finding_subject.FindingSubject,
    out: Resolution,
) -> tuple[list[AssetEntry], bool]:
    """#6672: the inventory rows of the finding's source keyed by one of its ids, added to ``out.assets``.

    Such an id is the source's own: a row of another source with the same id is another
    repository. Answers those rows, and whether the finding's repository is held by a row its ``owner/name``
    does not name: one keyed by its id, or a repository row typed under its bare name.
    """
    keyed = [profile.assets_exposure[p] for p in index.assets_named(set(subject.ids), set())]
    rows: list[AssetEntry] = []
    held = False
    listed = {_asset_bucket(a) for a in out.assets}
    for asset in [*keyed, *(facts.evidence_inventory or ())]:
        ids = inventory_asset_names(asset) & subject.ids
        if not ids or asset.source.strip().lower() != subject.source:
            continue
        rows.append(asset)
        held = held or bool(ids & subject.repository_ids)
        if _asset_bucket(asset) not in listed:
            listed.add(_asset_bucket(asset))
            out.assets.append(asset)
    # A finding whose repository is known by its bare name alone: a repository row typed under that name.
    bare = {r for r in subject.repositories if "/" not in r}
    held = held or any(
        stable_key(a.name) in bare and (a.category == "source_code" or a.source.strip().lower() == subject.source)
        for a in out.assets
    )
    return rows, held


def evidence_identities_past_cap(profile: OrganizationProfile, facts: SignalFacts) -> tuple[list[str], list[str]]:
    """#5387 review: the evidence MACs and external references the store reads from the inventory records (pure).

    The identity evidence of #3509 (``macs``, ``external_references``) no profile asset carries, only when the
    profile's asset list is capped: the normalised MACs and the references in the evidence's own spelling, each
    once. Empty below the cap.
    """
    if not profile_assets_capped(profile):
        return [], []
    from app.services.inventory.asset_identity import normalize_identifier

    held = profile_keys(profile).by_identity
    macs = [
        m
        for m in dict.fromkeys(normalize_identifier("mac", v) for v in _evidence_list(facts.evidence, "macs"))
        if m and f"mac:{m}" not in held
    ]
    refs: dict[str, str] = {}
    for value in _evidence_list(facts.evidence, "external_references"):
        key = stable_key(value)
        if key and key not in held:
            refs.setdefault(key, value)
    return macs, list(refs.values())


def _unmatched_evidence_assets(
    profile: OrganizationProfile, facts: SignalFacts, primary_assets: PrimaryAssetIndex | None
) -> list[str]:
    """#2890: the evidence asset values no profile asset, group, primary asset or inventory asset names.

    Each once by :func:`stable_key` (``ghost-1`` and ``GHOST-1`` are one host), in the first spelling
    the evidence gives; the subject reference and the source id are never part of it. Empty when the
    profile's asset list is cut at its model cap: an inventory host past the cap and linked to no primary
    asset is in none of the sets read here, so absence cannot be told (``unmatched_assets_skipped``).
    """
    if unmatched_assets_skipped(profile, facts):
        return []
    # #4671: the assets' names and addresses (#4027) from the profile's index, built once per profile.
    known: set[str] = set(profile_keys(profile).known)
    # #5383: the inventory records read for the evidence hosts past the profile's cap.
    for asset in facts.evidence_inventory or ():
        known |= inventory_asset_names(asset)
        known |= {stable_key(ip) for ip in asset.ip}
        known |= inventory_device_keys(asset)
    for group in profile.asset_groups:
        known |= {stable_key(group.name), stable_key(group.external_id)}
    for pa in profile.primary_assets:
        known |= {stable_key(pa.name), *(stable_key(i) for i in pa.known_ids)}
    reacher_keys: frozenset[str] = frozenset()
    if primary_assets is not None:
        # #4409 fifth reopen: the union of the inventory keys is built once per index, never per signal.
        all_keys = getattr(primary_assets, "all_keys", None)
        reacher_keys = (
            all_keys() if callable(all_keys) else frozenset(k for r in primary_assets.reachers for k in r.keys)
        )
    out: dict[str, str] = {}
    for value in _evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS):
        key = stable_key(value)
        # #6306: an opaque device id (a UUID, a 32 or 40 hex digit machine id) the inventory does not hold is
        # an identifier of a device, never a host: it is not listed as one.
        if key and key not in known and key not in reacher_keys and not is_opaque_identifier(value):
            out.setdefault(key, value)
    return list(out.values())


#: #6136: the evidence key the Aikido listener lists its unresolved bare repository names under
#: (``providers/aikido/repo_names.py``, ``BARE_REPOSITORY_EVIDENCE``).
BARE_REPOSITORY_EVIDENCE = "bare_repository_names"


def _resolve_bare_repositories(profile: OrganizationProfile, facts: SignalFacts, out: Resolution) -> set[str]:
    """#6136: each bare repository name of the evidence to the one non-fork ``code_repository`` asset carrying it.

    An Aikido issue detail names its repository ``connectors``; the GitHub and GitLab imports name it
    ``owner/name``. When the repository id could not be read, a bare name whose folded form
    (:func:`_repository_token`) is the last path segment of exactly one non-fork ``code_repository``
    asset names that asset. Two or more such assets are an ambiguity, listed in
    ``out.ambiguous_repositories`` and never a match. Only when the evidence names no asset already.
    Answers the stable keys of the bare names matched.
    """
    bare = [b for b in _evidence_list(facts.evidence, BARE_REPOSITORY_EVIDENCE) if b and "/" not in b.strip("/")]
    if not bare or out.assets:
        return set()
    by_token: dict[str, list[AssetEntry]] = {}
    for asset in profile.assets_exposure:
        if asset.subcategory != "code_repository" or "fork" in asset.tags or "/" not in asset.name:
            continue
        by_token.setdefault(_repository_token(asset.name.rsplit("/", 1)[-1]), []).append(asset)
    matched: set[str] = set()
    for name in dict.fromkeys(bare):
        candidates = by_token.get(_repository_token(name), [])
        if len(candidates) == 1:
            if candidates[0] not in out.assets:
                out.assets.append(candidates[0])
            matched.add(stable_key(name))
        elif len(candidates) > 1:
            out.ambiguous_repositories.append({"name": name, "candidates": sorted(a.name for a in candidates)[:5]})
    return matched


def _resolve_shipped(profile: OrganizationProfile, software: list[str], out: Resolution) -> None:
    """#1432: a vulnerability on a product the organization ships resolves to its repositories.

    A row matched by CPE wins over a match by product and vendor; each
    repository is the subject's asset, and the profile asset of the same name
    (a repository the GitHub or GitLab import wrote) joins ``out.assets`` with
    its criticality.
    """
    if not software or not profile.shipped_products:
        return
    matches: list[tuple[ShippedProduct, str]] = []
    for entry in profile.shipped_products:
        ways = {shipped_match(entry, ref) for ref in software} - {""}
        if ways:
            matches.append((entry, "cpe" if "cpe" in ways else "product"))
    if any(by == "cpe" for _, by in matches):
        matches = [(entry, by) for entry, by in matches if by == "cpe"]
    for entry, by in matches:
        out.shipped.append({"product": entry.product, "by": by, "repositories": list(entry.repositories)})
        out.repositories += [r for r in entry.repositories if r not in out.repositories]
    wanted = {r.lower() for r in out.repositories}
    for asset in profile.assets_exposure:
        if asset not in out.assets and stable_key(asset.name) in wanted:
            out.assets.append(asset)


def _repository_token(value: str) -> str:
    """A repository or product name folded for comparison: lower case, ``-``, ``_`` and spaces dropped."""
    return re.sub(r"[\s_\-.]+", "", value.strip().lower())


def repository_match(asset: AssetEntry, ref: str) -> bool:
    """Whether a software reference names an imported repository asset (harness gap x12-02, #1774).

    The GitHub and GitLab imports write each repository as an asset of subcategory
    ``code_repository`` named ``owner/name``: a CPE whose product part, or a plain
    name, is the repository's name (case, ``-`` and ``_`` folded) names it. A fork
    never does: the organization does not ship it.
    """
    if asset.subcategory != "code_repository" or "fork" in asset.tags:
        return False
    name = asset.name.rsplit("/", 1)[-1]
    wanted = _repository_token(_repository_name_of(str(ref or "").strip()))
    return bool(wanted) and wanted == _repository_token(name)


def _repository_name_of(text: str) -> str:
    """The repository name a software reference names: a CPE's product part, else the reference itself."""
    named = _cpe_vendor_product(text)
    return named[1] if named else text


def _resolve_repositories(profile: OrganizationProfile, software: list[str], out: Resolution) -> None:
    """A product the organization ships, read from its imported repositories with no typed row (#1774).

    A repository a ``shipped_products`` row already resolved is left to it.
    """
    if not software:
        return
    known = {r.lower() for r in out.repositories}
    # #4409 sixth reopen: the references' repository tokens once, never one match per asset and reference
    # (5,000 assets against a CVE's thousand Software names). The same answer as :func:`repository_match`.
    tokens = {_repository_token(_repository_name_of(str(ref or "").strip())) for ref in software} - {""}
    for asset in profile.assets_exposure:
        if asset.subcategory != "code_repository" or "fork" in asset.tags or asset.name.lower() in known:
            continue
        if _repository_token(asset.name.rsplit("/", 1)[-1]) not in tokens:
            continue
        out.shipped.append({"product": asset.name.rsplit("/", 1)[-1], "by": "repository", "repositories": [asset.name]})
        out.repositories.append(asset.name)
        if asset not in out.assets:
            out.assets.append(asset)


#: #7007: the subject kind that carries several findings at once, so its signals are compared on what they name.
DEVICE_KIND = "asset"


def marks_of(facts: SignalFacts) -> finding_marks.FindingMarks:
    """#7007: what a signal names of its finding (pure). A CVE a coverage gap cites is context (#4815), never named."""
    evidence = facts.evidence if isinstance(facts.evidence, dict) else {}
    return finding_marks.marks_of(
        trigger_path=facts.trigger_path,
        source_provider=facts.source_provider or "",
        subject_ref=facts.subject_ref,
        source_external_id=facts.source_external_id,
        evidence=evidence,
        cves=score_cve_ids(facts),
        reads_flaws=not is_coverage_path(facts),
    )


def split_related(facts: SignalFacts, related: list[RelatedSignal]) -> tuple[list[RelatedSignal], list[RelatedSignal]]:
    """#7007: the signals about the finding of *facts*, and the other signals of its device, each in order (pure).

    Only the first confirm, prove or contradict it. Any other subject (a CVE, a threat, an account) is compared by
    its reference alone, as before: every signal on it is in the first list.
    """
    if facts.subject_kind != DEVICE_KIND:
        return list(related), []
    mine = marks_of(facts)
    same: list[RelatedSignal] = []
    context: list[RelatedSignal] = []
    for other in related:
        about = other.evidence is not None and finding_marks.same_finding(
            mine,
            marks_of(
                SignalFacts(
                    trigger_path=other.trigger_path,
                    lens=other.lens,
                    subject_kind=facts.subject_kind,
                    subject_ref=facts.subject_ref,
                    source_provider=other.source_provider,
                    source_external_id=other.source_external_id,
                    subject_label=other.subject_label,
                    evidence=other.evidence,
                )
            ),
        )
        (same if about else context).append(other)
    return same, context


def _confidence(
    facts: SignalFacts, related: list[RelatedSignal], *, name_only: bool = False
) -> tuple[str, list[str], bool]:
    """``(confidence, lenses, proven)`` of a signal.

    #2685: KEV proves exploitation in the wild, not that the organization runs the product:
    a KEV CVE reached by a software name alone, or not reached (*name_only*), is not proven by its KEV flag.
    """
    lenses = sorted({facts.lens, *(r.lens for r in related if r.verdict not in CONTRADICTING_VERDICTS)})
    proven = (
        facts.trigger_path in PROVING_PATHS
        or _verdict(facts.evidence) in PROVING_VERDICTS
        or any(r.verdict in PROVING_VERDICTS for r in related)
        or (not name_only and (evidence_scores.known_exploited(facts.evidence) or facts.cve_kev))
    )
    if proven or len(lenses) >= 3:
        return "high", lenses, proven
    return ("medium" if len(lenses) == 2 else "low"), lenses, proven


# ── scope gate ─────────────────────────────────────────────────────────


def _primary_assets_of(
    profile: OrganizationProfile, resolution: Resolution, *, threat: bool = False
) -> list[tuple[str, str]]:
    """``(name, criticality)`` of the primary assets the resolved assets and groups run.

    *threat* (#2780): on a threat path a presence hop (:func:`threat_presence_hop`) sets no criticality either.
    """
    names = {a.name.lower() for a in resolution.assets} | {a.group.lower() for a in resolution.assets if a.group}
    # #1773: the groups an asset joins by rule count as its groups too.
    names |= {g.name.lower() for a in resolution.assets for g in groups_of(profile, a)}
    names |= {g.lower() for g in resolution.groups}
    named = {n.lower() for n in resolution.named_primary_assets}
    # #2680: a hop reached only by a bare OS family reference is a possible exposure, never a
    # running product: it sets no scope criticality. #6610: a device the evidence names is not one.
    linked = {
        str(h["primary_asset_key"])
        for h in resolution.primary_assets
        if not h.get("family_only") and not (threat and threat_presence_hop(h))
    }
    out: list[tuple[str, str]] = []
    for pa_row in profile.primary_assets:
        if (
            pa_row.name.lower() in named
            or names & {n.lower() for n in pa_row.asset_names}
            or " ".join(pa_row.name.split()).casefold()[:200] in linked
        ):
            out.append((pa_row.name, pa_row.criticality))
    return out


def own_level(profile: OrganizationProfile, reacher: Reacher) -> str:
    """The own level of an inventory asset on the scope scale (#7389), ``""`` when unknown."""
    groups = [g for m in sorted(reacher.memberships) for g in groups_of(profile, m)]
    return ASSET_TO_SCOPE.get(own_criticality(reacher.stated, groups), "")


@dataclass
class _OwnAndPrimary:
    """One asset of a signal while its two levels are read (#7389)."""

    name: str
    #: The level its inventory asset settled, else the highest its profile rows state.
    stated: str = "unknown"
    settled: bool = False
    groups: list[Any] = field(default_factory=list)
    #: The primary assets it supports, by name, with their criticality; ``""`` holds a derived level (#7321).
    primary: dict[str, str] = field(default_factory=dict)
    #: Whether one of the signal's profile assets is this one.
    listed: bool = False

    @property
    def own(self) -> str:
        return ASSET_TO_SCOPE.get(own_criticality(self.stated, self.groups), "")

    @property
    def levels(self) -> criticality_rule.AssetLevels:
        return criticality_rule.AssetLevels(own=self.own, primary=_highest(list(self.primary.values())))


def _signal_assets(
    profile: OrganizationProfile, resolution: Resolution, *, threat: bool = False
) -> list[_OwnAndPrimary]:
    """The assets of a signal, each once, with its own level and the primary assets it supports (#7389, pure).

    An inventory asset and the profile rows of its records are one asset: matched by external id, else by a name only
    one of the reached assets holds. A hop that sets no criticality (:func:`_primary_assets_of`) brings no asset.
    """

    def fold(value: str) -> str:
        return " ".join(value.split()).casefold()

    linked = {fold(p.name)[:200]: p for p in profile.primary_assets}
    supported: dict[str, list[Any]] = {}
    for row in profile.primary_assets:
        for name in {n.lower() for n in row.asset_names}:
            supported.setdefault(name, []).append(row)
    reached: dict[int, _OwnAndPrimary] = {}
    holders: dict[str, set[int]] = {}
    for reacher, hop in resolution.asset_hops:
        if hop.get("family_only") or (threat and threat_presence_hop(hop)):
            continue
        found = reached.get(id(reacher))
        if found is None:
            found = reached[id(reacher)] = _OwnAndPrimary(
                reacher.name, stated=reacher.stated, settled=reacher.stated != "unknown"
            )
            if not found.settled:
                found.groups = [g for m in sorted(reacher.memberships) for g in groups_of(profile, m)]
            for key in reacher.keys:
                holders.setdefault(key, set()).add(id(reacher))
        target = linked.get(str(hop["primary_asset_key"]))
        if target is not None:
            found.primary[target.name] = target.criticality
    alone: dict[str, _OwnAndPrimary] = {}
    for asset in resolution.assets:
        same = holders.get(fold(asset.external_id), set()) if asset.external_id else set()
        if len(same) != 1:
            same = {n for k in (asset.name, asset.hostname) if k for n in holders.get(fold(k), ())}
        if len(same) == 1:
            found = reached[next(iter(same))]
        else:
            found = alone.setdefault(asset.name.lower(), _OwnAndPrimary(asset.name))
        found.listed = True
        groups = groups_of(profile, asset)
        found.groups += groups
        if not found.settled:
            found.stated = higher_criticality(found.stated, stated_criticality(asset))
        if asset.criticality_derived:
            found.primary[""] = _highest([found.primary.get("", ""), ASSET_TO_SCOPE.get(asset.criticality, "")])
        for name in {asset.name.lower(), asset.group.lower(), *(g.name.lower() for g in groups)} - {""}:
            found.primary.update((p.name, p.criticality) for p in supported.get(name, ()))
    return [*reached.values(), *alone.values()]


def _shared_name_criticalities(profile: OrganizationProfile, resolution: Resolution) -> list[str]:
    """#6614: the criticality of each primary asset only a shared asset name would reach (pure).

    It sets no scope criticality; it only says whether the signal waits for a person instead of the watchlist.
    """
    linked = {str(k) for shared in resolution.shared_names for k in shared["primary_asset_keys"]}
    return [p.criticality for p in profile.primary_assets if " ".join(p.name.split()).casefold()[:200] in linked]


#: #6614: a name several assets share, where only an asset the signal does not single out has a primary asset.
ASSET_NAME_SHARED_CODE = "asset_name_shared"


def _fixed_build_criticalities(profile: OrganizationProfile, resolution: Resolution) -> list[str]:
    """The criticality of each primary asset a named device already at the CVE's fix reaches (#6610, pure).

    Such a hop (``fixed_build``) sets no scope criticality; it only says why the signal waits for a person.
    """
    linked = {str(h["primary_asset_key"]) for h in resolution.primary_assets if h.get("fixed_build")}
    return [p.criticality for p in profile.primary_assets if " ".join(p.name.split()).casefold()[:200] in linked]


def _threshold_source(policy: Any) -> str:
    """Where the scope threshold comes from: ``policy`` when the policy sets one, else ``default``.

    A stored profile is dumped with its defaults (``model_dump``), so every reloaded policy carries
    ``scope_min_criticality`` in ``model_fields_set``: that set alone cannot tell a chosen threshold
    from the default. The threshold is the policy's only when it is set and differs from the field's
    default; a policy holding the default value reads ``default``, which is the value it applies.
    """
    default = type(policy).model_fields["scope_min_criticality"].default
    if "scope_min_criticality" in policy.model_fields_set and policy.scope_min_criticality != default:
        return "policy"
    return "default"


def _primary_asset_basis(sources: list[dict[str, Any]], criticality: str | None) -> str | None:
    """``proven`` or ``inferred``: the link of the primary asset sources at *criticality*, else ``None`` (#2396).

    Several primary assets at that criticality: ``proven`` when one of them is.
    """
    bases = {
        s.get("basis") or "inferred"
        for s in sources
        if s.get("from") == "primary_asset" and criticality and s.get("criticality") == criticality
    }
    if not bases:
        return None
    return "proven" if "proven" in bases else "inferred"


#: Evidence flag of a signal whose label is a display name composed from its own evidence (#3530):
#: the label adds no fact, so the gate does not read identifiers out of it.
DISPLAY_LABEL = "display_label"


def signal_cve_ids(subject_ref: str | None, subject_label: str | None, evidence: Any) -> list[str]:
    """The CVE ids a signal names (its subject, label and evidence ``cve`` / ``cves``), upper case, in order.

    A label the evidence flags :data:`DISPLAY_LABEL` is a display name and is not read (#3530).
    The advisory CVE a listener records as ``cve_id`` names no software and is not read here
    (#4125): :func:`case_cve_ids` adds it where a score or a case fact is wanted.
    """
    listed = _evidence_list(evidence, "cve", "cves") if isinstance(evidence, dict) else []
    display = isinstance(evidence, dict) and evidence.get(DISPLAY_LABEL) is True
    found = _CVE.findall(" ".join([subject_ref or "", "" if display else subject_label or "", *listed]))
    return list(dict.fromkeys(c.upper() for c in found))


def _cve_ids(facts: SignalFacts) -> list[str]:
    return signal_cve_ids(facts.subject_ref, facts.subject_label, facts.evidence)


def threat_opencti_id(facts: SignalFacts) -> str:
    """#2523: the OpenCTI id of a threat signal's subject, ``""`` when it has none (pure).

    Only an OpenCTI-recorded threat of :data:`THREAT_STIX_TYPES` carries one: its
    source external id (the internal id, #2505), else the STIX id of its evidence.
    """
    if facts.subject_kind != "threat" or facts.source_provider != "opencti":
        return ""
    evidence = facts.evidence if isinstance(facts.evidence, dict) else {}
    if str(evidence.get("stix_type") or "").strip().lower() not in THREAT_STIX_TYPES:
        return ""
    return str(facts.source_external_id or evidence.get("stix_id") or "").strip()


def lookup_value(recorded: str, *, applicable: bool, resolved: bool) -> str:
    """#2542: the explicit ``cve_lookup`` / ``threat_lookup`` of a decision, never empty (pure).

    *recorded* is what the store wrote in the facts (``""`` when it took no read);
    *applicable* whether the signal has something to read (a CVE, an OpenCTI threat
    id); *resolved* whether the subject resolved without the read.
    """
    if recorded:
        return recorded
    if not applicable:
        return LOOKUP_NOT_APPLICABLE
    return LOOKUP_NOT_NEEDED if resolved else LOOKUP_NOT_READ


def _excluded(profile: OrganizationProfile, resolution: Resolution) -> dict[str, Any] | None:
    products = {p.lower() for p in resolution.products}
    groups = {g.lower() for g in resolution.groups} | {a.group.lower() for a in resolution.assets if a.group}
    tags = {t.lower() for a in resolution.assets for t in a.tags}
    for rule in profile.prioritization_policy.exclusions:
        value = rule.value.strip().lower()
        pool = {"product": products, "asset_group": groups, "tag": tags}[rule.kind]
        if value in pool:
            return {"kind": rule.kind, "value": rule.value, "reason": rule.reason}
    return None


def _vulnerability_checks(
    policy: Any, facts: SignalFacts, scores: dict[str, Any], checks: list[dict[str, Any]]
) -> tuple[str, str, dict[str, str | int | float]] | None:
    """#4125: the vulnerability side of the policy on a code flaw or a new vulnerability (pure).

    Appends each check to *checks* (value, threshold, passed) and answers the first that stops the
    signal as ``(reason, reason_code, params)``, else ``None``. Weighed on the flaw itself, never on the
    asset: an inferred primary asset of any criticality no longer lifts a low flaw into a case.
    KEV (``kev_always_in``) passes both checks; a critical flaw passes the dependency scope check; an
    EPSS at or above ``epss_min`` passes the severity floor.
    """
    kev = bool(scores.get("kev")) and policy.kev_always_in
    severity, severity_source = flaw_severity(facts.evidence, scores.get("cvss"))
    scope = dependency_scope(facts.evidence)
    if scope in DEV_DEPENDENCY_SCOPES and policy.dev_dependency == "watchlist":
        passed = kev or severity == "critical"
        checks.append(
            {
                "rule": "dev_dependency",
                "value": scope,
                "threshold": "runtime",
                "passed": passed,
                **({"note": "known exploited" if kev else "critical"} if passed else {}),
            }
        )
        if not passed:
            return (
                f"{scope} dependency: not shipped, watched unless known exploited or critical",
                "dev_dependency",
                {"scope": scope},
            )
    floor = policy.vulnerability_severity_min
    if not floor:
        return None
    epss, epss_min = scores.get("epss"), policy.epss_min
    lifted = epss is not None and epss_min is not None and epss >= epss_min
    # A flaw whose severity is read nowhere (no source word, no CVSS) is not held by the floor: the
    # check records "no severity read" and the score minimums (#2631) still apply to it.
    unknown_passes = not severity
    passed = kev or lifted or unknown_passes or (bool(severity) and _rank(severity) >= _rank(floor))
    check: dict[str, Any] = {
        "rule": "vulnerability_severity_min",
        "value": severity or None,
        "threshold": floor,
        "passed": passed,
        "source": severity_source or None,
    }
    if kev:
        check["note"] = "known exploited"
    elif not severity and not lifted:
        check["note"] = "no severity read"
    elif lifted and not (severity and _rank(severity) >= _rank(floor)):
        check["note"] = f"EPSS {epss} at or above {epss_min}"
    checks.append(check)
    if passed:
        return None
    return (
        f"severity {severity} below the policy floor {floor}",
        "below_severity_floor",
        {"severity": severity, "minimum": floor},
    )


def severity_of(criticality: str, confidence: str) -> str:
    """P1 at 5 points or more, P2 at 4, P3 below (dev-doc section 4)."""
    points = CRITICALITY_POINTS.get(criticality, 1) + CONFIDENCE_POINTS.get(confidence, 0)
    return "P1" if points >= 5 else "P2" if points == 4 else "P3"


#: #4243: the attack surface paths whose signal is a host or a port seen from outside.
SURFACE_PATHS: frozenset[str] = frozenset({"surface_drift", "new_exposure"})
#: #4243: the severity a surface signal recording no exposure is capped at (``P1`` < ``P2`` < ``P3`` as
#: strings, so a severity below it is a more urgent one), and the name of the cap.
NO_EXPOSURE_SEVERITY = "P3"
NO_EXPOSURE_CAP = "no_exposure_recorded"


#: #4790: the name of the cap on a passive surface crypto drift (no CVE, not quantum-vulnerable).
CRYPTO_DRIFT_CAP = "crypto_drift"


def is_benign_crypto_drift(facts: SignalFacts) -> bool:
    """#4790: a surface signal raised by a passive TLS posture drift, with no CVE and no quantum flag (pure).

    The attack-surface pass writes ``crypto_change`` and ``passive`` on its crypto findings; a drift
    that carries a CVE or flags quantum-vulnerable cryptography keeps the severity table.
    """
    if facts.trigger_path not in SURFACE_PATHS or not isinstance(facts.evidence, dict):
        return False
    evidence = facts.evidence
    if not str(evidence.get("crypto_change") or "").strip() or evidence.get("quantum_vulnerable") is True:
        return False
    return not _cve_ids(facts)


#: #6698: the name of the cap on a listed web application answering on 80 or 443 alone.
WEB_PORTS_CAP = "web_application_web_ports"


def awaits_open_port(facts: SignalFacts) -> bool:
    """#6698: an asset OpenAEV listed as exposed on which no port, service or CVE was read (pure).

    The listing says the asset exists, not that something answers on it. Any other surface signal (a manual
    one, a ``new_host`` of the attack-surface pass) is decided as before.
    """
    return exposure_read.awaits_port(facts.source_provider, facts.trigger_path, facts.evidence) and not _cve_ids(facts)


def records_no_exposure(facts: SignalFacts) -> bool:
    """#4243: a surface signal whose evidence records its ports and lists none (pure).

    True only on a :data:`SURFACE_PATHS` signal whose evidence carries ``ports`` as an empty list and
    names no port (``port``, ``new_port``), no service and no CVE: a ``new_host`` drift answering on
    nothing. Evidence that does not record ports at all (a manual signal) is not read as no exposure.
    """
    if facts.trigger_path not in SURFACE_PATHS or not isinstance(facts.evidence, dict):
        return False
    ports = facts.evidence.get("ports")
    if not isinstance(ports, list) or any(str(p or "").strip() for p in ports):
        return False
    if _evidence_list(facts.evidence, "port", "new_port", "services"):
        return False
    return not _cve_ids(facts)


#: #4557: what a finding signal is recorded with: its source and the resource type of its evidence.
FINDING_SOURCE = "openaev"
FINDING_RESOURCE = "finding"
#: #7331: the one class that is an exposure: what may open a case, and what the exposure findings layer keeps.
EXPOSURE_CLASS = "weakness"
#: #4557: the OpenAEV finding types that describe a weakness (``ContractOutputType``): the only ones
#: that may open a case on their own. Every other type (``text``, ``number``, ``port``, ``ipv4``, an
#: action output...) is an observation the injector records as a note: context, never a trigger.
WEAKNESS_FINDING_TYPES: frozenset[str] = frozenset(
    {
        "cve",
        "vulnerability",
        "weakness",
        "credentials",
        "account_with_password_not_required",
        "asreproastable_account",
        "kerberoastable_account",
    }
)
#: #4557: the reason code of each finding class that never opens a case on its own.
FINDING_CLASS_CODES: dict[str, str] = {
    "unread": "finding_unread",
    "orphan": "finding_orphan",
    "unlinked": "finding_unlinked",
    "passive": "finding_passive",
    "note": "finding_note",
}
#: #7317: the classes that say why a finding names nothing of the inventory: watched, never an unknown asset.
UNMATCHED_FINDING_CLASSES: tuple[str, ...] = ("unread", "orphan", "unlinked")
#: #4557: the reason line of each of them (for agents; the UI draws the code).
FINDING_CLASS_REASONS: dict[str, str] = {
    "unread": "OpenAEV finding not read yet: held until it is read and decided on its type",
    "orphan": "OpenAEV finding linked to nothing (no asset, no host, no inject): context only",
    "unlinked": "OpenAEV finding on no asset: a host to review, never a case until an exact host match",
    "passive": "passive OpenAEV observation: context only, never a case on its own",
    "note": "OpenAEV {type} note: context only, never a case on its own",
}
#: #4557: the severity a weakness finding's own severity allows when its primary asset link is inferred.
FINDING_SEVERITY_CAP: dict[str, str] = {"critical": "P1", "high": "P2", "medium": "P3", "low": "P3"}
#: #4557: the name of that cap on the decision record.
INFERRED_LINK_CAP = "finding_severity_inferred_link"
#: #5986: the cap of a P1 whose criticality comes from an inferred primary asset link with nothing proven.
INFERRED_BASIS_UNPROVEN_CAP = "inferred_basis_unproven"


def _is_openaev_finding(source_provider: str | None, evidence: Any) -> bool:
    """#4557: whether the evidence was recorded from an OpenAEV ``finding_created`` (pure)."""
    named = str((evidence if isinstance(evidence, dict) else {}).get("resource_type") or "").strip().lower()
    return source_provider == FINDING_SOURCE and named == FINDING_RESOURCE


def finding_class(facts: SignalFacts, *, host_matched: bool = False) -> str:
    """#4557: the class of an OpenAEV finding signal, ``""`` for any other signal (pure).

    ``unread`` (no ``finding_type``: the read failed, nothing is known of it), ``orphan`` (linked to no
    asset, host or inject), ``unlinked`` (a live inject, no asset: a host to review unless
    *host_matched*, its host matched exactly in the inventory), ``passive`` (``finding_observation``
    ``PASSIVE``: third-party lookups only), ``note`` (a type that is no weakness:
    :data:`WEAKNESS_FINDING_TYPES`), else ``weakness``. The first five never open a case on their own;
    an older OpenAEV answering no observation reads as active.
    """
    return evidence_class(facts.source_provider, facts.evidence, host_matched=host_matched)


def evidence_class(source_provider: str | None, evidence: Any, *, host_matched: bool = False) -> str:
    """#7331: :func:`finding_class` of the evidence alone, for a reader that holds no signal (pure)."""
    if not _is_openaev_finding(source_provider, evidence):
        return ""
    kind = str(evidence.get("finding_type") or "").strip().lower()
    if not kind:
        return "unread"
    if evidence.get("finding_orphan") is True:
        return "orphan"
    if evidence.get("finding_unlinked") is True and not host_matched:
        return "unlinked"
    if str(evidence.get("finding_observation") or "").strip().upper() == "PASSIVE":
        return "passive"
    if kind not in WEAKNESS_FINDING_TYPES:
        return "note"
    return "weakness"


def stored_class(source_provider: str | None, evidence: Any) -> str:
    """#7331: the class a finding is stored on in the exposure findings layer (pure).

    The class of the gate, a host the evidence names taken as known: the layer links each finding to the inventory by
    itself. A weakness that names none is ``unlinked``. Only :data:`EXPOSURE_CLASS` is stored.
    """
    named = isinstance(evidence, Mapping) and bool(_evidence_list(dict(evidence), *ASSET_EVIDENCE_KEYS))
    found = evidence_class(source_provider, evidence, host_matched=named)
    return "unlinked" if found == EXPOSURE_CLASS and not named else found


def finding_severity(facts: SignalFacts) -> str:
    """#4557: an OpenAEV finding's own severity on the scope scale, ``""`` when it states none (pure)."""
    evidence = facts.evidence if isinstance(facts.evidence, dict) else {}
    return SEVERITY_WORDS.get(str(evidence.get("finding_severity") or "").strip().lower(), "")


def decide(
    profile: OrganizationProfile,
    facts: SignalFacts,
    *,
    related: list[RelatedSignal] | None = None,
    scenarios: ScenarioIndex | None = None,
    primary_assets: PrimaryAssetIndex | None = None,
    today: date,
    resolution: Resolution | None = None,
    accepted: tuple[str, str, dict[str, Any]] | None = None,
    devices: DeviceCheck | None = None,
    followed_as: str = "",
) -> Decision:
    """Both gates on one signal; the record lists every input it read.

    *primary_assets* (#1591 S3) is the organization's inventory link index
    (``primary_assets.load_index``); every path that decides passes it.
    *resolution* (#4409 second reopen): ``resolve(profile, facts, primary_assets)`` the caller already
    ran, so a bulk pass resolves each signal once; read only, never changed here.
    *related*: the other signals on the subject; those about another finding of a device are kept in the record as
    context and weigh nothing (#7007, :func:`split_related`).
    *devices* (#7269): what the store found on every inventory device running the CVE's products, read when the signal
    would be closed ``version_not_affected``; without it the signal alone is read (:func:`signal_devices`).
    *followed_as* (#7333): the CVE another signal already follows this same vulnerability under.
    """
    related, context = split_related(facts, list(related or []))
    scenarios = scenarios or ScenarioIndex()
    policy = profile.prioritization_policy
    if resolution is None:
        resolution = resolve(profile, facts, primary_assets)
    # #2542: every decision says how each OpenCTI software read went, never None; a read the subject
    # needed and OpenCTI did not answer leaves an unresolved decision incomplete (retried by the store).
    coverage = is_coverage_path(facts)
    # #4815: a coverage gap's cited CVEs are context: never matched, scored or read as KEV.
    matched_cves = [] if coverage else _cve_ids(facts)
    # #6301: a relationship naming its own software takes no CVE software read: not applicable, settled.
    cve_lookup = lookup_value(
        facts.cve_lookup, applicable=bool(matched_cves) and bool(cve_software_cves(facts)), resolved=resolution.resolved
    )
    threat_lookup = lookup_value(
        facts.threat_lookup, applicable=bool(threat_opencti_id(facts)), resolved=resolution.resolved
    )
    record_unread = bool(facts.vulnerability_lookup) and facts.vulnerability_lookup not in LOOKUP_SETTLED
    incomplete = not resolution.resolved and (
        record_unread or any(value not in LOOKUP_SETTLED for value in (cve_lookup, threat_lookup))
    )
    fixes, fix_source = signal_fixes(facts)
    if not fixes and (bounds := _range_fixes(facts, resolution)):
        # #6609, #6750: the ends of the affected ranges the reached products were compared with.
        fixes, fix_source = bounds, FIX_SOURCE_REMEDIATES if facts.cve_ranges else FIX_SOURCE_EVIDENCE
    # #2685: KEV proves the organization runs nothing; an unresolved or name-only subject is not proven by it.
    # #2777: nor is a CVE reached through typed software rows when no hop is version_verified.
    unproven_reach = (
        not resolution.resolved
        or name_only_reach(resolution)
        or version_unverified_reach(facts, resolution)
        or inferred_version_reach(facts, resolution)
        # #5986: nor an agent's row naming a host with no version fact: KEV never proves it.
        or unversioned_tool_reach(facts, resolution)
        # #6008: nor a threat whose hops are none version verified, whatever products its own list names.
        or threat_unverified_reach(facts, resolution)
    )
    confidence, lenses, proven = _confidence(facts, related, name_only=unproven_reach or coverage)
    contradicted = [r.id for r in related if r.verdict in CONTRADICTING_VERDICTS]
    if _verdict(facts.evidence) in CONTRADICTING_VERDICTS:
        contradicted.insert(0, "this signal")
    record: dict[str, Any] = {
        "version": DECISION_VERSION,
        "inputs": {
            "trigger_path": facts.trigger_path,
            "lens": facts.lens,
            "subject": {"kind": facts.subject_kind, "ref": facts.subject_ref},
            "source_provider": facts.source_provider,
            "verdict": _verdict(facts.evidence) or None,
            "cves": matched_cves,
            # #4815: the CVEs a coverage gap cites, kept as context (never matched, scored or KEV).
            **(
                {"related_cves": case_cve_ids(facts.subject_ref, facts.subject_label, facts.evidence)}
                if coverage
                else {}
            ),
            # #3162: ids only, the first ones, and how many there are (contradicted_by names the dissenters).
            "related_signals": [r.id for r in related[:RELATED_SIGNALS_KEPT]],
            "related_signals_total": len(related),
            # #7007: the other signals of the device, about another finding or dismissed: shown, never counted.
            "context_signals": [r.id for r in context[:RELATED_SIGNALS_KEPT]],
            "context_signals_total": len(context),
        },
        "reconcile": {
            "keys": resolution.keys,
            # #2701: "evidence_assets" when the evidence named the assets and the software widened nothing.
            "scope": resolution.scope or None,
            # UX r2 B7 on #1995: each name once, and whether the profile's asset list was cut at its
            # model cap (more assets may match than the list holds: a reader never counts it as the total).
            "assets": list(dict.fromkeys(a.name for a in resolution.assets)),
            "assets_capped": len(profile.assets_exposure) >= PROFILE_ASSET_CAP,
            # #2890: the hosts the evidence names that the inventory lacks, apart from the matched assets,
            # and how many were cut past the cap.
            "unmatched_assets": resolution.unmatched_assets[:UNMATCHED_ASSETS_CAP],
            "unmatched_assets_more": max(0, len(resolution.unmatched_assets) - UNMATCHED_ASSETS_CAP),
            # #6672: a held repository's container image no inventory read: not a missing host, still unverified.
            **({"images_not_read": resolution.images_not_read} if resolution.images_not_read else {}),
            # #2890 review: the list was not computed because the profile's asset list is capped.
            "unmatched_assets_skipped": unmatched_assets_skipped(profile, facts),
            "asset_groups": resolution.groups,
            "primary_assets_named": resolution.named_primary_assets,
            "products": resolution.products,
            "shipped_products": resolution.shipped,
            "repositories": resolution.repositories,
            "software_refs": resolution.software_refs,
            # #2171: the software read from OpenCTI for the signal's CVEs, and how that read went.
            "cve_software": list(facts.cve_software),
            "cve_lookup": cve_lookup,
            # #2523: the software read from OpenCTI for a threat subject, and how that read went.
            "threat_software": list(facts.threat_software),
            "threat_lookup": threat_lookup,
            # #7333: how the read of a vulnerability named by another catalogue than CVE went.
            **({"vulnerability_lookup": facts.vulnerability_lookup} if facts.vulnerability_lookup else {}),
            # #2829: the fixed versions a versionless reference was checked on, where they came from,
            # and how the OpenCTI fix read went ("" when the store took none).
            "fixed_versions": fixes,
            "fixed_version_source": fix_source,
            # #6750: the affected ranges the versions were checked on, which the case reads its devices on too.
            **({"affected_ranges": ranges} if (ranges := kept_ranges(facts)) else {}),
            "fix_lookup": facts.fix_lookup or None,
            "hosted_under": resolution.hosted_domains,
            "primary_assets": _kept_hops(resolution.primary_assets),
            "primary_assets_total": len(resolution.primary_assets),
            "inventory_links_read": bool(primary_assets is not None and primary_assets.loaded),
            # #1979: the real counts behind the chains, and whether the inventory read was cut.
            "primary_asset_totals": resolution.primary_asset_totals,
            "inventory_links_truncated": bool(primary_assets is not None and primary_assets.truncated),
            "lenses": lenses,
            "confidence": confidence,
            "proven": proven,
            # #2685: KEV says exploited in the wild, apart from whether the organization runs it.
            "exploited_in_wild": not coverage
            and bool(evidence_scores.known_exploited(facts.evidence) or facts.cve_kev),
            "contradicted_by": contradicted,
        },
        "scope": None,
        "policy_checks": [],
        "severity": None,
        "sla_hours": None,
        # #2542: an OpenCTI software read the subject needed did not answer; the store retries it.
        "incomplete": incomplete,
    }

    def done(
        outcome: str,
        reason: str,
        severity: str | None = None,
        *,
        code: str,
        params: dict[str, str | int | float] | None = None,
    ) -> Decision:
        """Close the record: ``reason`` is the English line agents read,
        ``reason_code`` and ``reason_params`` the stable key and values the
        frontend translates (dev-docs/ctem-loop-visibility.md section 3)."""
        record["outcome"], record["state"], record["reason"] = outcome, OUTCOME_STATE[outcome], reason
        record["reason_code"], record["reason_params"] = code, dict(params or {})
        if code in {"version_not_verified", VERSION_NOT_AFFECTED_CODE}:
            # #3044: the version rule this decision was taken under; the store decides an older one again.
            record["version_rule"] = VERSION_RULE
        return Decision(outcome=outcome, reason=reason, severity=severity, record=record)

    if resolution.shared_names:
        record["reconcile"]["shared_asset_names"] = resolution.shared_names
    if devices is not None:
        record["reconcile"]["inventory_devices"] = devices.as_record()

    def shared_name_hold() -> Decision:
        """#6614: the link of another asset of the same name is never lent, nor is it hidden: a person validates."""
        shared = resolution.shared_names[0]
        return done(
            "to_validate",
            f"asset name shared: {shared['name']} is the name of {shared['assets']} inventory assets, and the signal "
            "does not identify the one linked to a primary asset",
            code=ASSET_NAME_SHARED_CODE,
            params={"name": str(shared["name"]), "assets": int(shared["assets"])},
        )

    if followed_as:
        # #7333: one vulnerability, one signal: the one its CVE names is kept.
        record["incomplete"] = False
        return done(
            "discarded",
            f"the same vulnerability as {followed_as}, which another signal follows",
            code=SAME_VULNERABILITY_CODE,
            params={"cve": followed_as},
        )
    if contradicted:
        others = [c for c in contradicted if c != "this signal"]
        code = "contradicted_by_signals" if others else "contradicted_by_evidence"
        return done("discarded", f"contradicted by {', '.join(contradicted)}", code=code, params={"count": len(others)})
    exclusion = _excluded(profile, resolution)
    if exclusion:
        record["policy_checks"].append({"rule": "exclusion", **exclusion, "passed": False})
        return done(
            "discarded",
            f"excluded by the policy ({exclusion['kind']} {exclusion['value']})",
            code="excluded_by_policy",
            params={"kind": str(exclusion["kind"]), "value": str(exclusion["value"])},
        )
    unseen = unseen_subject(profile, facts, resolution, today)
    if unseen is not None:
        # #5777: a host no inventory source has seen past the stale threshold is no live exposure: closed, never
        # a remediation decision for a person; the store decides it again once the record is seen (re-sighting
        # or the parked recheck after the inventory sync saves the profile).
        return done(
            "discarded",
            f"not relevant: {unseen['asset']} not seen by {unseen['source']} since {unseen['last_seen']}"
            f" ({unseen['days']} days, threshold {unseen['stale_after_days']})",
            code=ASSET_NOT_SEEN_CODE,
            params=unseen,
        )
    if facts.subject_kind == "identity" and _account_disabled(facts.evidence):
        # CTEM-29: a leaked credential of a disabled account is no way in.
        return done("discarded", "not exposed: the account is disabled", code="account_disabled")
    hunted = pir_desk_hunt(facts.source_provider, facts.subject_kind, facts.dedupe_key)

    def hunt_case() -> Decision:
        """#4968 / #5680: the PIR desk hunt rule: the case opens on the threat's OpenCTI id, reach unproven, P3."""
        record["reconcile"]["reach"] = "unproven"
        record["severity"] = NO_EXPOSURE_SEVERITY
        record["sla_hours"] = getattr(policy.sla_hours, NO_EXPOSURE_SEVERITY.lower())
        # #6237: the hunt opens its case on the threat's id whatever OpenCTI says of its software (the reach is
        # unproven by design): a threat read that did not answer leaves nothing undecided, so the decision is
        # complete and never waits in New for that read.
        record["incomplete"] = False
        return done(
            "case",
            "PIR desk hunt package on this threat: the case opens on its OpenCTI id, reach unproven",
            NO_EXPOSURE_SEVERITY,
            code=PIR_DESK_HUNT_CODE,
        )

    def watch_finding(found: str) -> Decision:
        """#4557: a finding whose class is no weakness of a known host is watched, with the reason of its class."""
        kind = str(facts.evidence.get("finding_type") or "").strip().lower()
        record["finding_class"] = found
        record["policy_checks"].append(
            {"rule": "finding_class", "value": found, "threshold": "weakness", "passed": False}
        )
        return done(
            "watchlist",
            FINDING_CLASS_REASONS[found].format(type=kind or "finding"),
            code=FINDING_CLASS_CODES[found],
            params={"type": kind} if kind else {},
        )

    if not resolution.resolved:
        from app.services.inventory.connectors import code as code_hosts

        if facts.source_provider in code_hosts.ADVISORY_FORK_HOSTS and is_advisory_fork(
            facts.evidence.get("repository")
        ):
            # #5173: a code host's temporary private fork of a security advisory is never an asset of the organization.
            return done(
                "discarded",
                "the repository is a temporary private security advisory fork, deleted when the advisory is published",
                code=ADVISORY_FORK,
            )
        left_out = repository_not_imported(facts)
        if left_out:
            # #4205: a fork or archived repository its source's sync never imports is never in the inventory.
            host = code_hosts.LABELS.get(facts.source_provider, facts.source_provider)
            return done(
                "discarded",
                f"the repository ({left_out}) is left out by the {host} asset sync, never imported",
                code="repository_not_imported",
                params={"reason": left_out},
            )
        if hunted:
            # #4968: a threat the PIR desk hunts opens or joins its case on its OpenCTI id (#4953) even
            # when no asset is reached yet: the hunt is the work, the reach is marked unproven (P3).
            return hunt_case()
        if pir_desk_hits(facts.subject_kind, facts.dedupe_key):
            # #5178: hits naming no asset (accounts, IPs) join the threat's open case after this decision
            # (the store reads it); with no open case they wait here, since hits alone never open one.
            record["reconcile"]["reach"] = "unproven"
            return done(
                "to_validate",
                "PIR desk hits on this threat: no asset resolved and no open case of the threat to join; "
                "hits alone open no case",
                code=PIR_DESK_HITS_NO_CASE_CODE,
            )
        if regression_targets_unresolved(facts):
            # #5318: an OpenAEV scenario's regression names no asset by construction; its inject targets were
            # read at delivery (ctem_openaev_events.stamp_scenario_targets) and none is in the inventory.
            targets = _evidence_list(facts.evidence, *ASSET_EVIDENCE_KEYS, *IDENTITY_EVIDENCE_KEYS)
            read = facts.evidence.get(SCENARIO_TARGETS_READ) is True
            return done(
                "watchlist",
                f"OpenAEV scenario {facts.source_external_id}: "
                + (
                    "its inject targets resolve to no asset of the inventory"
                    if read
                    else "its inject targets were not read"
                ),
                code=REGRESSION_TARGETS_UNRESOLVED_CODE,
                params={
                    "scenario": str(facts.source_external_id or ""),
                    "targets": len(dict.fromkeys(targets)),
                    "read": "yes" if read else "no",
                },
            )
        if facts.subject_kind == "third_party":
            # CTEM-29: a third party no primary asset is linked to is watched, never a case (#7464).
            return done(
                "watchlist",
                "no primary asset is linked to this organization",
                code="no_dependency",
            )
        if resolution.shared_names:
            # #6614: the inventory holds the name, several times: never "not in the inventory".
            return shared_name_hold()
        unmatched_class = finding_class(facts)
        if unmatched_class in UNMATCHED_FINDING_CLASSES:
            # #7317: an address a scan resolved belongs to a provider as often as not: a host to review, never an
            # asset the inventory misses. A finding that names an asset is none of these and stays unresolved.
            return watch_finding(unmatched_class)
        if facts.vulnerability_lookup and not matched_cves and not resolution.software_refs:
            # #7333: neither a CVE nor a product is known: nothing for a person to act on until its record names one.
            return done(
                "watchlist",
                "no CVE and no affected product is known for this vulnerability yet",
                code=NO_PRODUCT_CODE,
            )
        # #5579: a source id the listener could not resolve (an Aikido repository id) is named, so the cause reads.
        unresolved_ids = [str(i) for i in facts.evidence.get("unresolved_source_ids") or [] if i]
        # #6136: a bare repository name two inventory repositories carry is named with its candidates.
        ambiguous = resolution.ambiguous_repositories
        return done(
            "to_validate",
            "subject not resolved to an asset, a primary asset, the software inventory or a shipped product"
            + (f"; source id not resolved: {', '.join(unresolved_ids[:5])}" if unresolved_ids else "")
            + (
                "; ambiguous repository name: "
                + "; ".join(f"{a['name']} ({', '.join(a['candidates'])})" for a in ambiguous[:3])
                if ambiguous
                else ""
            ),
            code="subject_unresolved",
            params={
                "keys": len(resolution.keys),
                "software": len(resolution.software_refs),
                **({"unresolved_source_ids": len(unresolved_ids)} if unresolved_ids else {}),
                **({"ambiguous_repositories": len(ambiguous)} if ambiguous else {}),
            },
        )

    unverified = version_not_verified(facts, resolution)
    if unverified:
        # #2628: a CVE reached only through inventory software whose running version nobody
        # verified (no asset key; #2777: a typed software row proves presence only) is a candidate, never a case.
        # #2829: when the OpenCTI fix read failed, the store retries it (``recheck_lookup_failed``).
        if facts.fix_lookup and facts.fix_lookup not in LOOKUP_SETTLED:
            record["incomplete"] = True
        if facts.product_lookup == LOOKUP_NOT_READ and closes_not_affected(facts, resolution):
            # #7466: nothing says the product found is the CVE's: the signal is never closed on it.
            record["incomplete"] = True
        if stated_versions.version_inferred(facts.evidence):
            # #4876: the recorder said the version was inferred, and no installed row reads it.
            record["reconcile"]["version_basis"] = "inferred"
        if stated_versions.version_inferred(facts.evidence) and not version_unverified_reach(facts, resolution):
            # #4876: a host the evidence names proves the host, not the version: never a case, KEV or not.
            return done(
                "to_validate",
                "version not verified: the signal says its running version was inferred, no installed row reads it",
                code="version_not_verified",
                params={"assets": unverified},
            )
        if unversioned_tool_reach(facts, resolution) and not version_unverified_reach(facts, resolution):
            # #5986: an agent's row names a host and no version: a candidate to read, never a case, KEV or not.
            record["reconcile"]["version_basis"] = NO_VERSION_BASIS
            return done(
                "to_validate",
                "version not verified: the recording agent stated no running version, no installed row reads it",
                code="version_not_verified",
                params={"assets": unverified},
            )
        if closes_not_affected(facts, resolution):
            check = devices if devices is not None else signal_devices(facts, resolution, primary_assets)
            if check.held:
                # #7269: a device the signal names is missing, or one of the inventory is not proven fixed.
                record["reconcile"]["inventory_devices"] = check.as_record()
                return done(
                    "to_validate",
                    f"version not verified: {check.held}",
                    code="version_not_verified",
                    params={"assets": check.open_devices},
                )
            # #5238: every asset the name reached runs the product at or above the CVE's fix (or outside its
            # range): proven not affected, so the signal is closed, never held as an unknown version.
            record["reconcile"]["version_not_affected"] = True
            return done(
                "discarded",
                "not affected: every asset running the product reports a version at or above the CVE's fix",
                code=VERSION_NOT_AFFECTED_CODE,
                params={"assets": unverified},
            )
        return done(
            "to_validate",
            "version not verified: the CVE matched inventory software only, no running version proven",
            code="version_not_verified",
            params={"assets": unverified},
        )

    # Scope criticality: assets, their primary assets, the risk scenarios holding them.
    sources: list[dict[str, Any]] = []
    threat_path = facts.trigger_path in THREAT_PATHS
    signal_assets = _signal_assets(profile, resolution, threat=threat_path)
    # The assets the signal names, and the highest of those its software alone reaches.
    unlisted = sorted((a for a in signal_assets if not a.listed and a.own), key=lambda a: -_rank(a.own))
    for held_asset in [*(a for a in signal_assets if a.listed), *unlisted[:CHAINS_KEPT]]:
        # #1773: an asset of unknown criticality takes the one its groups give their members.
        if held_asset.own:
            given_by = "asset_group" if held_asset.stated == "unknown" else "asset"
            sources.append({"from": given_by, "name": held_asset.name, "criticality": held_asset.own})
        # #7321, #7389: a level derived from the primary assets counts with them; named when it is the higher one.
        derived = held_asset.primary.get("", "")
        if _rank(derived) > _rank(held_asset.own):
            sources.append({"from": "asset", "name": held_asset.name, "criticality": derived, "derived": True})
    pa_rows = _primary_assets_of(profile, resolution, threat=threat_path)
    chains: dict[str, list[dict[str, Any]]] = {}
    for hit in resolution.primary_assets:
        chains.setdefault(str(hit["primary_asset_key"]), []).append(hit)
    for n, c in pa_rows:
        source: dict[str, Any] = {"from": "primary_asset", "name": n, "criticality": c}
        key = " ".join(n.split()).casefold()[:200]
        chain = chains.get(key)
        # #2396: whether a recorded link (manual, OpenCRQ) supports it, read on every chain before the cut.
        # #7464: so is the link of a tracked organization, which passes through no asset.
        source["basis"] = "proven" if n in resolution.linked_primary_assets else link_basis(chain)
        if chain:
            source["chain"] = chain[:CHAINS_KEPT]
            # #1979: the record keeps the first chains and says how many there are, never a silent cut.
            source["chain_total"] = len(chain)
            source["assets_total"] = resolution.primary_asset_totals.get(key, {}).get("assets", 0)
        sources.append(source)
    sources += [
        {"from": "owned_domain", "name": d, "criticality": policy.identity_criticality} for d in resolution.domains
    ]
    # #5263: a merged primary asset whose lead is a typed record keeps its OpenCRQ id in ``external_ids``.
    pa_names = {n for n, _ in pa_rows}
    pa_row_ids = [j.id_in("opencrq") for j in profile.primary_assets if j.name in pa_names and j.id_in("opencrq")]
    asset_ids = [a.external_id for a in resolution.assets if a.source == "opencrq" and a.external_id] + pa_row_ids
    # CTEM-29: the OpenCRQ supporting assets a tracked organization's services are.
    asset_ids += _evidence_list(facts.evidence, "opencrq_asset_ids")
    # #7326: a signal read in one OpenCRQ tenant is scoped by that tenant's risk scenarios, never by a namesake's.
    tenant = str(facts.evidence.get(evidence_pass.TENANT_ID) or "")
    names = [a.name.lower() for a in resolution.assets]
    held = scenarios.for_keys(asset_ids, names, tenant=tenant) if scenarios.connected else []
    sources += [{"from": "risk_scenario", "name": s.name, "criticality": s.criticality} for s in held]
    # #7389: the one rule of the criticality (``criticality_rule.py``), read here and applied after the checks below.
    levels = [a.levels for a in signal_assets]
    carried = {name for a in signal_assets for name in a.primary}
    named_level = _highest([c for n, c in pa_rows if n not in carried])
    if len(levels) == 1 and named_level:
        # The primary assets a signal names beside its one asset are that asset's.
        levels = [replace(levels[0], primary=_highest([levels[0].primary, named_level]))]
        named_level = ""
    context_level = _highest([s["criticality"] for s in sources if s["from"] in {"owned_domain", "risk_scenario"}])
    combined = criticality_rule.CriticalityPolicy.of(profile)
    if any(level.primary for level in levels):
        # A derived level says primary assets exist, whether or not the profile lists them.
        combined = replace(combined, primary_configured=True)
    verdict = criticality_rule.judge(combined, levels, named=named_level, context=context_level)
    criticality = verdict.level or _highest([s["criticality"] for s in sources])
    threshold = verdict.threshold
    basis = _primary_asset_basis(sources, criticality) if verdict.by_primary or not verdict.passed else None
    record["scope"] = {
        "criticality": criticality or None,
        # #2396: when a primary asset sets the scope criticality, whether its link is proven or inferred.
        "primary_asset_basis": basis,
        "sources": sources,
        "threshold": threshold,
        # #7389: a level at or above *threshold* can still be held (the other side lacks its minimum).
        "criticality_met": verdict.passed,
        # #1591 S3: where the threshold comes from (the policy's scope field, else its default).
        "threshold_source": _threshold_source(policy) if threshold == policy.scope_min_criticality else "policy",
        "require_risk_scenario": policy.require_risk_scenario,
        "opencrq": {"connected": scenarios.connected, "note": "" if scenarios.connected else scenarios.note},
        "risk_scenarios": [{"id": s.id, "name": s.name} for s in held],
    }
    # #2780: the threat hops kept as possible exposures, none of which sets the criticality.
    # #4212: a version-less CPE hop no fix verified is presence too.
    name_only = [
        h for h in resolution.primary_assets if threat_path and threat_presence_hop(h) and not h.get("family_only")
    ]
    if name_only:
        record["scope"]["name_only_hops"] = len(name_only)
    # #5889: whether the primary-asset reach is presence only, whatever the other sources say. A risk
    # scenario found from the same hosts sets the scope criticality but proves no reach: read on the
    # overall criticality, such a threat skipped the hunt and validation rules below and failed
    # min_primary_asset_criticality as null (watchlist), a worse outcome than with no scenario.
    presence_only = bool(name_only) and not pa_rows
    if hunted and (
        presence_only
        or (threat_path and unproven_reach and not proven and confidence == "low" and resolution.primary_assets)
    ):
        # #5680: a threat the PIR desk hunts that reaches inventory software by name only (or with no
        # running version proven) opens its case like an unreached one, reach unproven (P3); the
        # name-only hops stay in ``scope.name_only_hops`` as the possible reach, never its criticality.
        return hunt_case()
    if presence_only:
        # Only software-name hops reach the organization's primary assets: a candidate to validate, never a case.
        assets = len({h["asset"] for h in name_only})
        return done(
            "to_validate",
            "version not verified: the threat matched inventory software by name only, no running product proven",
            code="version_not_verified",
            params={"assets": assets, "kind": "name_only_threat_reach"},
        )
    if threat_path and unproven_reach and not proven and confidence == "low" and resolution.primary_assets:
        # #3198: no hop is version verified and the subject and its evidence name no asset, group,
        # primary asset or repository: a threat whose software list only meets products present
        # somewhere (``vendor_product`` hops on presence alone) is a candidate, never a case.
        assets = len({h["asset"] for h in resolution.primary_assets if not h.get("family_only")})
        return done(
            "to_validate",
            "version not verified: the threat matched inventory software with no running version proven",
            code="version_not_verified",
            params={"assets": max(1, assets), "kind": "unverified_threat_reach"},
        )
    checks: list[dict[str, Any]] = record["policy_checks"]

    if accepted:
        # #6744: the accepted-risk ledger covers everything the signal names (``acceptance_cover.covering``).
        reason, code, params = accepted
        checks.append(
            {"rule": "accepted_risk", "owner": params["owner"], "expires_on": params["until"], "passed": False}
        )
        return done("watchlist", reason, code=code, params=params)

    # #4557: an OpenAEV finding opens a case only when it is a weakness, read, active and linked to
    # something; a note, a passive observation, an orphan or an unread finding is context only.
    # An unlinked finding is reconciled only by an exact match of its host in the inventory.
    found_class = finding_class(facts, host_matched=bool(resolution.assets))
    if found_class:
        record["finding_class"] = found_class
    if found_class in FINDING_CLASS_CODES:
        return watch_finding(found_class)
    own_severity = finding_severity(facts) if found_class == "weakness" else ""
    floor = policy.vulnerability_severity_min
    if own_severity and floor:
        passed = _rank(own_severity) >= _rank(floor)
        checks.append(
            {
                "rule": "vulnerability_severity_min",
                "value": own_severity,
                "threshold": floor,
                "passed": passed,
                "source": "finding",
            }
        )
        if not passed:
            return done(
                "watchlist",
                f"severity {own_severity} below the policy floor {floor}",
                code="below_severity_floor",
                params={"severity": own_severity, "minimum": floor},
            )

    # CVE-bearing signals: the score thresholds of the policy, read from the evidence first, then
    # from the vulnerability in OpenCTI (#2631), then from OpenCRQ (#2966), then from the integration an
    # administrator chose for signal scoring (#7563); a CVSS read nowhere is weighed on the source's severity, a
    # criterion no configured source can answer is not evaluated, and a score still unknown follows
    # ``missing_score``.
    scores = signal_scores(facts)
    vulnerability_path = facts.trigger_path in VULNERABILITY_PATHS
    # #4125: a dependency alert names its advisory CVE as ``cve_id`` only; its scores are weighed too.
    score_cves = score_cve_ids(facts) if vulnerability_path else []
    if score_cves:
        record["inputs"]["score_cves"] = score_cves
    if not coverage and (record["inputs"]["cves"] or facts.subject_kind == "vulnerability" or score_cves):
        record["reconcile"]["score_lookup"] = facts.score_lookup or (
            LOOKUP_NOT_NEEDED if scores_in_evidence(facts.evidence) else LOOKUP_NOT_READ
        )
        if facts.opencrq_score_lookup:
            record["reconcile"]["score_lookup_opencrq"] = facts.opencrq_score_lookup
        if facts.enrichment_score_lookup:
            record["reconcile"]["score_lookup_enrichment"] = facts.enrichment_score_lookup
        if facts.public_score_lookup:
            record["reconcile"]["score_lookup_public"] = facts.public_score_lookup
        if scores["kev"] and policy.kev_always_in:
            listed: dict[str, Any] = {"rule": "kev_always_in", "value": True, "passed": True}
            if facts.cve_kev_source and not evidence_scores.known_exploited(facts.evidence):
                listed["source"] = facts.cve_kev_source
                if facts.cve_kev_source == PUBLIC_SCORES and facts.public_scores_at:
                    listed["read_at"] = facts.public_scores_at
            checks.append(listed)
        else:
            read = False
            unanswerable: list[tuple[str, float]] = []
            for rule, name, minimum in (("cvss_min", "cvss", policy.cvss_min), ("epss_min", "epss", policy.epss_min)):
                if minimum is None:
                    continue
                value = scores[name]
                score = name.upper()
                stated = severity_for_cvss(facts, minimum) if value is None and name == "cvss" else None
                if stated is not None:
                    severity, meets = stated
                    checks.append(
                        {
                            "rule": rule,
                            "value": severity,
                            "threshold": minimum,
                            "passed": meets,
                            "source": "severity",
                        }
                    )
                    if not meets:
                        return done(
                            "watchlist",
                            f"severity {severity}, with no CVSS read, below the policy minimum CVSS {minimum}",
                            code="score_below_policy",
                            params={"score": score, "value": severity, "minimum": minimum},
                        )
                    read = True
                    continue
                if value is None and no_score_source(facts, name):
                    # #7563: nothing connected can give this score: the other criteria decide.
                    unanswerable.append((score, minimum))
                    checks.append(
                        {
                            "rule": rule,
                            "value": None,
                            "threshold": minimum,
                            "passed": True,
                            "evaluated": False,
                            "note": "not evaluated: no source connected",
                        }
                    )
                    continue
                if value is None:
                    hold_missing = policy.missing_score == "hold"
                    checks.append(
                        {
                            "rule": rule,
                            "value": None,
                            "threshold": minimum,
                            "passed": not hold_missing,
                            "note": "no score read",
                            "missing_score": policy.missing_score,
                        }
                    )
                    if hold_missing:
                        return done(
                            "watchlist",
                            f"no score read: {score} held for validation (policy minimum {minimum})",
                            code="score_missing",
                            params={"score": score, "minimum": minimum},
                        )
                    continue
                read = True
                passed = value >= minimum
                weighed: dict[str, Any] = {
                    "rule": rule,
                    "value": value,
                    "threshold": minimum,
                    "passed": passed,
                    "source": scores[f"{name}_source"],
                }
                if name == "cvss" and scores.get("cvss_version"):
                    weighed["version"] = scores["cvss_version"]  # #4442
                if weighed["source"] == PUBLIC_SCORES and facts.public_scores_at:
                    weighed["read_at"] = facts.public_scores_at
                checks.append(weighed)
                if not passed:
                    return done(
                        "watchlist",
                        f"{score} {value} below the policy minimum {minimum}",
                        code="score_below_policy",
                        params={"score": score, "value": value, "minimum": minimum},
                    )
            if unanswerable and not read and policy.missing_score == "hold":
                # #7563: no criterion could be read at all, so ``missing_score`` decides.
                score, minimum = unanswerable[0]
                return done(
                    "watchlist",
                    f"no score read: {score} held for validation (policy minimum {minimum})",
                    code="score_missing",
                    params={"score": score, "minimum": minimum},
                )
    # A test that proved the exposure skips the flaw checks; KEV alone does not (``kev_always_in`` decides it).
    tested = (
        facts.trigger_path in PROVING_PATHS
        or _verdict(facts.evidence) in PROVING_VERDICTS
        or any(r.verdict in PROVING_VERDICTS for r in related)
    )
    if vulnerability_path and not tested:
        stopped = _vulnerability_checks(policy, facts, scores, checks)
        if stopped:
            reason, code, params = stopped
            return done("watchlist", reason, code=code, params=params)
    if policy.internet_exposure_required:
        facing = any(a.internet_facing == "yes" for a in resolution.assets) or facts.lens == "outside"
        checks.append({"rule": "internet_exposure_required", "value": facing, "passed": facing})
        if not facing:
            return done(
                "watchlist",
                "no internet-facing asset, and the policy requires internet exposure",
                code="internet_exposure_required",
            )
    # #6614: whether only the primary asset of another asset of the same name would pass the rules below.
    lent = _shared_name_criticalities(profile, resolution)

    def would_pass(added: list[str]) -> bool:
        """Whether the primary assets of *added* levels, if they were the signal's, would let it in."""
        if not added or (policy.require_risk_scenario and not held):
            return False
        raised = [replace(a, primary=_highest([a.primary, *added])) for a in levels]
        named = _highest([named_level, *added]) if not raised else named_level
        return criticality_rule.judge(combined, raised, named=named, context=context_level).passed

    shared_name_only = would_pass(lent)
    # #6610: whether only the primary assets of named devices already at the fix would pass the rules below.
    fixed_build_only = would_pass(_fixed_build_criticalities(profile, resolution))

    def fixed_build_hold() -> Decision:
        """#6610: the source says the device is affected, its reported OS version says it is fixed: a person validates."""
        return done(
            "to_validate",
            "version not verified: the source names the device, whose reported OS version is at or above the CVE's fix",
            code="version_not_verified",
            params={
                "assets": len({h["asset"] for h in resolution.primary_assets if h.get("fixed_build")}),
                "kind": "fixed_build",
            },
        )

    if policy.require_risk_scenario:
        passed = bool(held)
        checks.append({"rule": "require_risk_scenario", "value": len(held), "passed": passed})
        if not passed:
            if scenarios.connected:
                return done("watchlist", "no risk scenario holds the subject", code="no_risk_scenario")
            return done(
                "watchlist",
                f"a risk scenario is required ({scenarios.note})",
                code="risk_scenario_unreadable",
                params={"note": scenarios.note, **({"not_connected": 1} if scenarios.absent else {})},
            )
    # #7389: the criticality, read by the one rule: both levels, both minimums, how they combine and what decided.
    levels_said: dict[str, Any] = {
        "combination": combined.combination,
        "asset": verdict.own or None,
        "asset_minimum": combined.asset_minimum,
        "primary_asset": verdict.primary or None,
        "primary_asset_minimum": combined.primary_minimum or None,
        "primary_assets_configured": combined.primary_configured,
    }
    rule_check: dict[str, Any] = {
        "rule": "criticality",
        "value": criticality or None,
        "threshold": threshold,
        "passed": verdict.passed,
        "decided_by": verdict.decided_by or None,
        # #2396: proven or inferred, the link of the primary asset that gives the value.
        "basis": basis,
        **levels_said,
    }
    if verdict.decided_by == criticality_rule.BY_CONTEXT and resolution.domains:
        # #5628: an account stands for the owned domain it is on, at the policy's identity criticality.
        rule_check |= {"basis": "owned_domain", "domains": list(resolution.domains)}
    checks.append(rule_check)
    if not verdict.passed:
        if shared_name_only:
            return shared_name_hold()
        if fixed_build_only:
            return fixed_build_hold()
        said = criticality_rule.explain(combined, verdict)
        if criticality and not (verdict.own or verdict.primary):
            said = f"{criticality}, below {threshold}"
        if not criticality:
            return done(
                "watchlist",
                f"criticality unknown: {said}",
                code="criticality_unknown",
                params={"threshold": threshold, **levels_said},
            )
        return done(
            "watchlist",
            f"criticality below the policy: {said}",
            code="below_scope_threshold",
            params={"criticality": criticality, "threshold": threshold, **levels_said},
        )
    # #6698: only a signal every rule above lets through is held, so an asset below a threshold, accepted or excluded
    # keeps its own outcome and reason.
    if awaits_open_port(facts) and not proven:
        if exposure_read.awaits_port_name(facts.evidence):
            return done(
                "to_validate",
                "exposure not confirmed: a port scan counted an open port OpenAEV has not named yet",
                code=exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE,
                params={"open_port": "unnamed"},
            )
        clean = exposure_read.clean_read(facts.evidence)
        if clean is None:
            return done(
                "to_validate",
                "exposure not confirmed: OpenAEV listed the asset, no conclusive port scan of it was read yet",
                code=exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE,
            )
        protocols = ", ".join(str(p).upper() for p in clean.get("protocols") or [])
        return done(
            "discarded",
            f"not exposed: a port scan read {clean.get('count')} port(s) over {protocols} and none is open",
            code=exposure_codes.NO_OPEN_PORT_CODE,
            params={"count": int(clean.get("count") or 0), "protocols": protocols},
        )
    severity = severity_of(criticality, confidence)
    if exposure_read.is_listed_asset(facts.source_provider, facts.trigger_path, facts.evidence) and (
        exposure_read.web_ports_only(facts.evidence) and not _cve_ids(facts) and severity < NO_EXPOSURE_SEVERITY
    ):
        # #6698: answering on 80 or 443 is what a web application does; whether it is known is the open question.
        record["severity_uncapped"] = severity
        record["severity_capped_by"] = WEB_PORTS_CAP
        severity = NO_EXPOSURE_SEVERITY
    if records_no_exposure(facts) and severity < NO_EXPOSURE_SEVERITY:
        # #4243: a host answering on no port, service or CVE exposes nothing yet: never P1 or P2 on the
        # criticality of a primary asset alone (an inferred rule link in the case seen), the cap named.
        record["severity_uncapped"] = severity
        record["severity_capped_by"] = NO_EXPOSURE_CAP
        severity = NO_EXPOSURE_SEVERITY
    if is_benign_crypto_drift(facts) and severity < NO_EXPOSURE_SEVERITY:
        # #4790: a passive crypto drift with no CVE confirms no weakness: never P1 or P2 on the
        # criticality of the asset alone until an active check confirms one, the cap named.
        record.setdefault("severity_uncapped", severity)
        record["severity_capped_by"] = CRYPTO_DRIFT_CAP
        severity = NO_EXPOSURE_SEVERITY
    if found_class == "weakness" and record["scope"].get("primary_asset_basis") == "inferred":
        # #4557: an inferred primary asset link never lifts a finding above its own severity (none
        # stated: P3); the record names the cap and the severity it would have had.
        cap = FINDING_SEVERITY_CAP.get(own_severity, NO_EXPOSURE_SEVERITY)
        if severity < cap:
            record.setdefault("severity_uncapped", severity)
            record["severity_capped_by"] = INFERRED_LINK_CAP
            severity = cap
    if coverage and record["scope"].get("primary_asset_basis") == "inferred" and severity < NO_EXPOSURE_SEVERITY:
        # #4815: a coverage gap is scored on the gap: an inferred primary asset link alone never lifts
        # it to P1 or P2 (as #4557 caps a finding stating no severity); the record names the cap.
        record.setdefault("severity_uncapped", severity)
        record["severity_capped_by"] = COVERAGE_INFERRED_CAP
        severity = NO_EXPOSURE_SEVERITY
    if (
        severity == "P1"
        and facts.trigger_path in VERSION_PATHS
        and not proven
        and record["scope"].get("primary_asset_basis") == "inferred"
    ):
        # #5986: a vulnerability signal whose criticality comes from an inferred primary asset link, with no
        # proving fact, never makes a P1; the record names the cap. Exposure paths keep the table (#4243).
        record.setdefault("severity_uncapped", severity)
        record["severity_capped_by"] = INFERRED_BASIS_UNPROVEN_CAP
        severity = "P2"
    record["severity"] = severity
    record["sla_hours"] = getattr(policy.sla_hours, severity.lower())
    return done(
        "case",
        f"in scope: criticality {criticality} at or above {threshold}, {confidence} confidence",
        severity,
        code="in_scope",
        params={"criticality": criticality, "threshold": threshold, "confidence": confidence},
    )
