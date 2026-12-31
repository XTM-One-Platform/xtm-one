# SPDX-License-Identifier: Apache-2.0

"""The fix a signal calls for."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from app.models.ctem_case import REMEDIATION_KINDS
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import (
    finding_reference,
    fixed_version,
    primary_assets,
    signal_facts,
    version_verdict,
)
from app.services.ctem.assets.signal_facts import PRODUCT_KEYS
from app.services.ctem.core.folded_text import fold
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import (
    case_fix,
    control_signals,
    coverage_causes,
    exposure_title,
    finding_families,
    pending_events,
    threat_keys,
)
from app.services.ctem.scoping import join_keys as ctem_join_keys

logger = logging.getLogger(__name__)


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


def fix_of(signal: CtemSignal) -> case_fix.CaseFix:
    """The remediation a signal opens: a CVE or software subject keys on the product, else on path and subject.

    A second signal about the same subject and path lands on the same key and
    joins the open case (one case per fix).
    """
    path = signal.trigger_path
    subject = (signal.subject_label or signal.subject_ref or "").strip()
    kind = case_fix.PATH_REMEDIATION.get(path, "manual")
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    named = source_fix_of(evidence)
    if named is not None:
        return named
    family = finding_families.finding_family_fix(signal)
    if family is not None:
        # #4557: an OpenAEV weakness is one remediation across its hosts, every host a member.
        return family
    if finding_families.quantum_vulnerable(evidence) and (signal.subject_ref or "").strip():
        # #3824: quantum-vulnerable cryptography is one migration per subject, whatever path reported it,
        # so the OpenCTI certificate and the OpenAEV TLS result on one host meet on one case.
        return case_fix.CaseFix(
            key=pending_events.bounded_key(
                f"{finding_families.MIGRATE_CRYPTOGRAPHY}:{signal.subject_kind}/{case_keys.norm(signal.subject_ref)}"
            ),
            kind=finding_families.MIGRATE_CRYPTOGRAPHY,
            title=_TITLES[finding_families.MIGRATE_CRYPTOGRAPHY].format(subject=subject)[: case_events.COLUMN_MAX],
        )
    package = str(evidence.get("affected_package") or "").strip()
    fixed = str(evidence.get("fixed_version") or "").strip()[:100]
    repository = str(evidence.get("repository") or "").strip()
    if kind == "patch" and package and fixed and repository:
        # A dependency alert on one repository (a Dependabot alert, #1331): the upgrade is
        # made in that repository, so the case keys and titles on it too.
        family = f"upgrade:{case_keys.norm(repository)}/{case_keys.norm(package)}@"
        return case_fix.CaseFix(
            key=pending_events.bounded_key(f"{family}{case_keys.norm(fixed)}"),
            kind="upgrade",
            title=f"Upgrade {package} to {fixed} in {repository}"[: case_events.COLUMN_MAX],
            fixed_version=fixed,
            family=family if len(family) < case_events.COLUMN_MAX else "",
        )
    if kind == "patch" and package and fixed:
        # A source that names the package and the version that fixes it (an Aikido dependency
        # issue, CTEM-25): the upgrade case keys and titles on that version.
        family = f"upgrade:-/{case_keys.norm(package)}@"
        return case_fix.CaseFix(
            key=pending_events.bounded_key(f"{family}{case_keys.norm(fixed)}"),
            kind="upgrade",
            title=f"Upgrade {package} to {fixed}"[: case_events.COLUMN_MAX],
            fixed_version=fixed,
            family=family if len(family) < case_events.COLUMN_MAX else "",
        )
    if signal.subject_kind == "software" and kind == "patch":
        legacy = pending_events.bounded_key(f"upgrade:-/{case_keys.norm(signal.subject_ref)}@latest")
        # #2755: keyed and titled on the product the signal reports, never on a composite subject
        # reference; an open case on the reference's key is still joined.
        product = signal_product(signal)
        if not product:
            return case_fix.CaseFix(
                key=legacy, kind="upgrade", title=f"Upgrade {subject} to a fixed version"[: case_events.COLUMN_MAX]
            )
        # The title keeps a plain subject's own words; a composite one is shown by the product.
        shown = (
            subject
            if signal_facts.plain_name(subject) and not signal_facts.evidence_values(evidence, PRODUCT_KEYS)
            else product
        )
        if fixed:
            key = pending_events.bounded_key(f"upgrade:-/{case_keys.norm(product)}@{case_keys.norm(fixed)}")
            title = f"Upgrade {shown} to {fixed}"
        else:
            key = pending_events.bounded_key(f"upgrade:-/{case_keys.norm(product)}@latest")
            title = f"Upgrade {shown} to a fixed version"
        return case_fix.CaseFix(
            key=key,
            kind="upgrade",
            title=title[: case_events.COLUMN_MAX],
            fixed_version=fixed or None,
            aliases=(legacy,) if legacy != key else (),
        )

    finding = finding_reference.finding_ref_id(signal.subject_ref)
    # #4418: an OpenAEV finding that names no asset keys on the finding, never on the asset axis.
    axis = "finding" if finding else signal.subject_kind
    key = pending_events.bounded_key(f"{kind}:{axis}/{case_keys.norm(finding or signal.subject_ref)}")
    threat = threat_keys.opencti_threat_key(signal, kind)
    if threat:
        # #4953: one OpenCTI threat is one case whatever name or alias it is delivered under, keyed on its
        # internal id; an open case on the former name key (its name, its label or one of its aliases) is
        # still joined, and gets the id key added there.
        names = [signal.subject_ref, signal.subject_label, *(evidence.get("threat_aliases") or [])]
        former = [
            pending_events.bounded_key(f"{kind}:{axis}/{case_keys.norm(n)}")
            for n in names
            if isinstance(n, str) and case_keys.norm(n)
        ]
        # #6138: a PIR desk signal that named another object (the report it read) as its source keys on its
        # threat; a case opened on that source key before is still joined, and gets the threat key added.
        former += threat_keys.opencti_source_aliases(signal, kind)
        return case_fix.CaseFix(
            key=threat,
            kind=kind,
            title=_TITLES.get(kind, "Remediate {subject}").format(subject=subject)[: case_events.COLUMN_MAX],
            aliases=tuple(dict.fromkeys(k for k in former if k != threat)),
        )
    canonical_threat = threat_keys.normalized_threat_key(key) if signal.subject_kind == "threat" else key
    if canonical_threat != key:
        # #5088: a threat subject that is an OpenCTI id, from any source, keys on threat/opencti:<id>, the
        # key the OpenCTI writers use; a case opened on the bare key before is still joined.
        return case_fix.CaseFix(
            key=pending_events.bounded_key(canonical_threat),
            kind=kind,
            title=_TITLES.get(kind, "Remediate {subject}").format(subject=subject)[: case_events.COLUMN_MAX],
            aliases=(key,),
        )
    if kind == "manual" and signal.subject_kind == "vulnerability":
        exposure = ctem_join_keys.manual_exposure_key(signal)
        if exposure:
            # #2700: one (CVE, product, asset) exposure is one manual case whatever the subject spelling;
            # an open case on the former spelling is still joined.
            aliases = (key,) if key != exposure else ()
            return with_product_fixes(
                case_fix.CaseFix(
                    key=exposure,
                    kind=kind,
                    title=_TITLES[kind].format(subject=subject)[: case_events.COLUMN_MAX],
                    aliases=aliases,
                ),
                evidence,
            )
    cve = ""
    if kind == "patch" and signal.subject_kind == "vulnerability":
        cve = signal_facts.signal_cve(signal)
        update = _update_of_flaw(signal) if cve else None
        if update is not None:
            # #7356: one update often fixes many CVEs: the case is keyed and titled on the update, as for a device
            # signal, and holds the key of each CVE it works, so an open case of the CVE is still joined.
            canonical = pending_events.bounded_key(f"patch:vulnerability/{cve.lower()}")
            update.aliases = tuple(dict.fromkeys((canonical, key)))
            update.extra_keys = (canonical,)
            return with_product_fixes(update, evidence)
    elif kind == "patch" and signal.subject_kind == "asset" and not finding:
        # #5409: a device exposed to exactly one CVE joins that CVE's patch case, the device a member of it;
        # a device signal naming several CVEs keeps its own case (each CVE needs its own decision).
        cves = case_keys.signal_cves(signal)
        cve = cves[0] if len(cves) == 1 else ""
        named_fix = device_fix_of(signal) if cves else None
        shared = named_fix if len(cves) > 1 else None
        if cve and named_fix is not None:
            # #5572 (#5573 carry-over): a single-CVE device signal naming a plain fix keys on its CVE case, joins
            # the open case of that fix when no CVE case is open, and leaves the fix key on the case it lands on,
            # so the next CVE closed by the same fix on any device meets it: one case, one decision.
            canonical = pending_events.bounded_key(f"patch:vulnerability/{cve.lower()}")
            return with_product_fixes(
                case_fix.CaseFix(
                    key=canonical,
                    kind=kind,
                    title=f"Patch {cve}"[: case_events.COLUMN_MAX],
                    aliases=(named_fix.key,),
                    extra_keys=(named_fix.key,),
                ),
                evidence,
            )
        if shared is not None:
            # #5558: several CVEs closed by one named fix are one decision: the devices that need that fix
            # meet on one case keyed and titled on the fix, each device a member. Without a named fix the
            # device keeps its own case, as before.
            return with_product_fixes(shared, evidence)
    if cve:
        # #2558: one CVE is one patch case, whether its subject is the CVE id, its STIX id or a name.
        canonical = pending_events.bounded_key(f"patch:vulnerability/{cve.lower()}")
        # #5409: a device signal never joins through its former per-device key: that case may hold other
        # CVEs (each needs its own decision). The CVE case opens and the sweep folds a single-CVE per-device case.
        aliases = (key,) if key != canonical and signal.subject_kind == "vulnerability" else ()
        # A subject that is only a STIX id, or a device, is titled on the CVE; any other keeps its own words.
        named_subject = signal.subject_kind == "vulnerability" and not subject.startswith("vulnerability--")
        shown = subject if subject and named_subject else cve
        return with_product_fixes(
            case_fix.CaseFix(
                key=canonical, kind=kind, title=f"Patch {shown}"[: case_events.COLUMN_MAX], aliases=aliases
            ),
            with_range_fixes(signal, evidence),
        )
    control = control_signals.control_fix_of(signal)
    if control is not None:
        # #5584: a decayed control is one case per control, or per the fleet-wide fix that restores it.
        # #7319: a sensor that sends no data is one case, whichever path reports it.
        return coverage_causes.control_case_fix(control)
    asset = (signal.subject_ref or "").strip()
    cause = coverage_causes.coverage_cause_fix(signal)
    if cause is not None:
        # #5587: blind spots of one cause are one action on the source, never one case per device.
        return cause
    if path == "control_decay" and str(evidence.get("state") or "") == control_signals.NEVER_MEASURED and asset:
        # #3202: a first measurement is one action for every never-measured asset of a group.
        return control_signals.first_measurement_fix(signal)
    decay = (
        control_signals.CONTROL_DECAY_TITLES.get(str(evidence.get("state") or "")) if path == "control_decay" else None
    )
    if decay and asset:
        return case_fix.CaseFix(key=key, kind=kind, title=decay.format(asset=asset)[: case_events.COLUMN_MAX])
    if kind in NO_VERSION_REMEDIATIONS and asset and subject.startswith(f"{asset}:"):
        # #5584: a control or coverage case is titled on its subject, never on the reason the source
        # appended to the label ("<device>: the version is unknown"): no version text on these cases.
        subject = asset
    if kind == "close_exposure":
        # #6700: a new asset is no exposure: its case is titled on what was read on it, never on the source's label.
        observed = exposure_title.opening_title(signal)
        if observed is not None:
            return case_fix.CaseFix(key=key, kind=kind, title=observed)
    title = _TITLES.get(kind, "Remediate {subject}").format(subject=subject)[: case_events.COLUMN_MAX]
    return case_fix.CaseFix(key=key, kind=kind, title=title)


#: #5584: the remediation kinds that never carry a version, in their title or anywhere else.
NO_VERSION_REMEDIATIONS: frozenset[str] = frozenset({"restore_control", "restore_coverage"})


#: The prefix of a case keyed on one named fix across devices (#5558).
FIX_KEY_PREFIX = "patch:fix/"


def device_fix_of(signal: Any) -> case_fix.CaseFix | None:
    """The patch case of the fix a device signal names, keyed across devices (#5558, pure); ``None`` when none.

    The fix is the evidence's ``recommended_update`` when it is a plain short value (a Defender
    advisory paragraph is not), else its ``fixed_version`` together with the product the signal
    reports (:func:`signal_product`). The key is ``patch:fix/<product>/<fix>`` (``-`` for no product),
    so every device that needs the fix lands on one case; the title names the fix, never the device.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    product = signal_product(signal)
    update = case_fix.plain_fix(evidence.get("recommended_update"))
    if update:
        if not product or fold(product) in fold(update):
            title = update
        elif " " in update:
            title = f"{update} ({product})"
        else:
            # A bare identifier (a KB id, a version) reads as the fix to apply to the product.
            title = f"Apply {update} to {product}"
        key = pending_events.bounded_key(f"{FIX_KEY_PREFIX}{case_keys.norm(product) or '-'}/{case_keys.norm(update)}")
        return case_fix.CaseFix(key=key, kind="patch", title=title[: case_events.COLUMN_MAX])
    fixed = case_fix.plain_fix(evidence.get("fixed_version"))
    if fixed and product:
        key = pending_events.bounded_key(f"{FIX_KEY_PREFIX}{case_keys.norm(product)}/{case_keys.norm(fixed)}")
        return case_fix.CaseFix(key=key, kind="patch", title=f"Apply {fixed} to {product}"[: case_events.COLUMN_MAX])
    return None


def _update_of_flaw(signal: Any) -> case_fix.CaseFix | None:
    """The one update a vulnerability signal names (:func:`device_fix_of`, #7356, pure), ``None`` when none.

    A signal about several products, or that lists several fixes, speaks of the flaw, not of one update of it.
    #7491: nor does one version when the flaw has an affected range per release branch: it fixes one branch only.
    """
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    if len(signal_facts.evidence_values(evidence, PRODUCT_KEYS)) > 1 or len(signal_facts.signal_fixes_of(evidence)) > 1:
        return None
    update = case_fix.plain_fix(evidence.get("recommended_update")) or case_fix.plain_fix(evidence.get("fixed_version"))
    if fixed_version.parse_version(update) is not None and (
        len(signal_facts.signal_fixes_of(with_range_fixes(signal, evidence))) > 1
    ):
        return None
    return device_fix_of(signal)


def with_range_fixes(signal: Any, evidence: dict[str, Any], *, add: bool = True) -> dict[str, Any]:
    """*evidence* whose ``fixes`` hold the fix of every release branch *signal*'s CVE states a range of (#7491, pure).

    A source often names the fix of one branch (6.2.9) and one affected range per branch: a device on 8.x is fixed in
    8.23.4, the end of its own range, never in 6.2.9. A product with a single range keeps the fix its source names, and
    so does an operating system, whose releases have their own rules. *add*: also the products *evidence* names no fix
    of.
    """
    ranges = signal_facts.signal_ranges(signal)
    if len(ranges) < 2:
        return evidence
    fixes = signal_facts.signal_fixes_of(evidence)
    flaw = primary_assets.FlawVersions(ranges=tuple(ranges))
    stated: dict[str, list[str]] = {}
    for name, version in ranges:
        product, texts = version_verdict.stated_ranges(name, version)
        stated.setdefault(product, []).extend(texts)
    ends: dict[str, list[str]] = {}
    for product in dict.fromkeys(str(f["product"]) for f in fixes):
        own = flaw.of(product)[1]
        ends[product] = version_verdict.range_ends(own)
        for named in own:
            stated.pop(named, None)
    if add:
        ends.update({p: version_verdict.range_ends({p: texts}) for p, texts in stated.items() if p})
    more = [
        {"product": product, "fixed_version": end}
        for product, own_ends in ends.items()
        if len(own_ends) > 1 and not primary_assets.is_operating_system(product)
        for end in own_ends
    ]
    return {**evidence, "fixes": [*fixes, *more]} if more else evidence


def source_fix_of(evidence: dict[str, Any]) -> case_fix.CaseFix | None:
    """The remediation a source reader named on its signal (#1529), else ``None``.

    The OpenCTI and OpenAEV readers record one signal per source issue with the
    remediation key the case rules group it on (``cases.remediation_of``),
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
    return case_fix.CaseFix(
        key=pending_events.bounded_key(key),
        kind=kind,
        title=title[: case_events.COLUMN_MAX],
        fixed_version=fixed,
        fixed_versions=platform_fixes_of(fix.get("fixed_versions")),
    )


def with_product_fixes(fix: case_fix.CaseFix, evidence: dict[str, Any], runs: Iterable[str] = ()) -> case_fix.CaseFix:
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
