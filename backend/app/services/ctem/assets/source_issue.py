# SPDX-License-Identifier: Apache-2.0

"""One issue as its source gives it, and what is known of the versions it was found on."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

#: No Software of that version in OpenCTI: "version not known to OpenCTI".
VERSION_UNKNOWN = "unknown"


@dataclass(frozen=True)
class VersionFact:
    """One installed version of an issue's product and what OpenCTI says of it (#1783, typed by #2038).

    ``outcome`` is one of ``ctem_cases.VERSION_OUTCOMES`` (``unknown``: no Software of that version in
    OpenCTI, kept and to validate, never dropped); ``source`` one of ``ctem_cases.VERSION_SOURCES``;
    ``asset_count`` the assets the inventory reports on it (``None`` when not read from the
    inventory); ``fixed_version`` the smallest fix above it OpenCTI holds, with ``fixed_source``
    and the remediating Software ``fixed_by`` when one gave it.
    """

    version: str
    outcome: str
    source: str | None = None
    asset_count: int | None = None
    fixed_version: str | None = None
    fixed_source: str | None = None
    fixed_by: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "outcome": self.outcome,
            "source": self.source,
            "asset_count": self.asset_count,
            "fixed_version": self.fixed_version,
            "fixed_source": self.fixed_source,
            "fixed_by": self.fixed_by,
        }


def version_fact(value: Any) -> VersionFact | None:
    """*value* as a :class:`VersionFact` (pure, tolerant): a fact, a stored mapping, or the
    ``(version, outcome)`` pair stored before #2038; ``None`` when it names no version."""
    if isinstance(value, VersionFact):
        return value
    if isinstance(value, dict):
        version = str(value.get("version") or "").strip()
        if not version:
            return None
        count = value.get("asset_count")
        return VersionFact(
            version=version,
            outcome=str(value.get("outcome") or VERSION_UNKNOWN),
            source=(str(value["source"]) if value.get("source") else None),
            asset_count=int(count) if isinstance(count, int | float) and not isinstance(count, bool) else None,
            fixed_version=(str(value["fixed_version"]) if value.get("fixed_version") else None),
            fixed_source=(str(value["fixed_source"]) if value.get("fixed_source") else None),
            fixed_by=(str(value["fixed_by"]) if value.get("fixed_by") else None),
        )
    if isinstance(value, list | tuple) and len(value) >= 2:
        version = str(value[0] or "").strip()
        return VersionFact(version=version, outcome=str(value[1] or VERSION_UNKNOWN)) if version else None
    return None


def version_facts(values: Any) -> tuple[VersionFact, ...]:
    """*values* as typed facts, the unreadable ones left out (a case stored before #2038 still reads)."""
    return tuple(f for f in (version_fact(v) for v in values or ()) if f is not None)


@dataclass(frozen=True)
class SourceIssue:
    """One open issue read from OpenCTI or OpenAEV, normalized."""

    source: str  # opencti | openaev
    external_id: str
    name: str  # the CVE, or the finding name
    cve: str | None = None
    product: str | None = None
    vendor: str | None = None
    fixed_version: str | None = None
    course_of_action_id: str | None = None
    course_of_action_name: str | None = None
    cvss: float | None = None
    #: #4442: the CVSS major version ``cvss`` was read in (``"3"``, ``"4"``), else ``None`` (unknown).
    cvss_version: str | None = None
    #: #4442: where ``cvss`` comes from: ``opencti`` or ``advisory`` (the signal's own), else ``None``;
    #: #5323: ``opencrq`` when only the OpenCRQ CVE knowledge base the scope gate read holds it.
    cvss_source: str | None = None
    epss: float | None = None
    #: #5323: where ``epss`` comes from: ``opencti``, ``advisory`` (the signal's own) or ``opencrq``, else ``None``.
    epss_source: str | None = None
    #: ``None`` on a signal member whose CVEs were not read from OpenCTI (#2225): unknown, never "not KEV".
    kev: bool | None = False
    #: A signal member (#2041): every CVE it names that OpenCTI marks KEV, upper case, else ``()``.
    kev_cves: tuple[str, ...] = ()
    #: A signal member (#2225): every CVE it names whose facts were not read (OpenCTI unread or silent on it).
    unknown_cves: tuple[str, ...] = ()
    #: A signal member (#4362): the severity its advisory gives (``low`` ... ``critical``), else ``None``.
    advisory_severity: str | None = None
    #: A signal member (#4362): the dependency scope its alert names (``runtime``, ``development``), else ``None``.
    dependency_scope: str | None = None
    assets: tuple[str, ...] = ()
    primary_assets: tuple[str, ...] = ()
    #: The names of ``primary_assets`` reached only through an inferred link (#2396): a rule link, a name
    #: match or a primary asset named in the evidence; the others a manual or OpenCRQ link proves.
    inferred_primary_assets: tuple[str, ...] = ()
    #: A signal member (#2635): what put its gate decision in scope, by kind (``asset_group``,
    #: ``owned_domain``, ``risk_scenario``...), the reason a case that matched no asset was opened.
    scope_kinds: tuple[str, ...] = ()
    #: A signal member (#2890): the hosts its evidence named that the inventory lacks, never in ``assets``.
    assets_not_in_inventory: tuple[str, ...] = ()
    #: How many more such hosts its decision counted past the recorded cap (#2890).
    assets_not_in_inventory_more: int = 0
    #: #4295: per name of ``assets`` that is an inventory asset, the other names the source gave that
    #: same asset (hostname, FQDN, IP), folded away from ``assets``: ``((name, (alias, ...)), ...)``.
    asset_aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: A signal member (#6688): the id its source gives the one device it is about, ``""`` when it names none.
    device_id: str = ""
    #: #6688: per name of ``assets`` a device id decided against its name, the inventory asset it is.
    asset_ids: tuple[tuple[str, str], ...] = ()
    first_seen_at: datetime | None = None
    #: The version the organization profile declares for the matched product (CTEM-11).
    installed_version: str | None = None
    #: Set when OpenCTI relates no vulnerability to the declared version: the reason; no case opens.
    not_affected: str | None = None
    #: What OpenCTI could not tell ("version not known to OpenCTI", "fixed version unknown"), else ``None``.
    version_note: str | None = None
    #: The OpenCTI Software ("<name> <version>") whose ``remediates`` gave ``fixed_version`` (#928), else ``None``.
    fixed_by: str | None = None
    #: ``((platform, version), ...)`` when the remediating Software names its platform (#1572), else ``()``.
    fixed_versions: tuple[tuple[str, str], ...] = ()
    #: With installed versions: whether OpenCTI holds a Software of one of them (#928); ``None`` when none is known.
    declared_version_known: bool | None = None
    #: Each installed version and what OpenCTI says of it (#1783), typed (#2038), else ``()``.
    version_outcomes: tuple[VersionFact, ...] = ()
    #: OpenAEV finding lifecycle (CTEM-14-UI): ``open``, ``not_reproduced`` or ``resolved``;
    #: ``None`` when the source does not carry it (OpenCTI, an OpenAEV older than the lifecycle).
    retest_status: str | None = None
    #: When a re-test last ended on the finding, ISO 8601, else ``None``.
    last_tested_at: str | None = None
    #: A re-test is queued on the finding and has not finished.
    retest_pending: bool = False
    #: Every OpenCTI Software the vulnerability names is a language package (``pkg:pypi``, a ``java``
    #: CPE target): the case's running versions then count repository packages too (#2223).
    language_package: bool = False
    #: A signal member (#6705): the products it reports and every CVE it names, so a version read elsewhere on
    #: its device is told from another product's.
    products: tuple[str, ...] = ()
    cves: tuple[str, ...] = ()
    #: A signal member (#6705): the code repository its evidence names; a repository runs no version itself.
    repository: str | None = None

    def __post_init__(self) -> None:
        # A stored pair or mapping (a view cached before #2038) is read as a typed fact.
        if any(not isinstance(v, VersionFact) for v in self.version_outcomes):
            object.__setattr__(self, "version_outcomes", version_facts(self.version_outcomes))

    @property
    def member_id(self) -> str:
        return f"{self.source}:{self.external_id}"
