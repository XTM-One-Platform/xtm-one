# SPDX-License-Identifier: Apache-2.0

"""Exposure findings layer (#4642, distribution S1a of #4639): intake apart from the CTEM routing.

Every reader writes what it read here first (:func:`record`), then applies the
CTEM path routing exactly as before. Three switches, three meanings:

- **intake** (:func:`intake_enabled`, ``exposure_intake``): per integration. Off,
  the integration is never read and its deliveries keep nothing. No row: on, so
  every connected integration keeps feeding on the day this ships.
- **routing** (``signal_sources.excluded``, unchanged): a source off a path keeps
  its findings here and creates no signal on that path.
- **demand** (:func:`source_in_demand`): a polled source is read only when a path
  uses it or a distribution destination asks for it (S2 registers destinations
  through :func:`register_demand`).

A partial or cut read writes nothing and closes nothing: the caller passes
``complete=False`` and :func:`record` returns before any write. Only an asset a
read covered whole has its no-longer-listed findings marked ``fixed``.

The read API (:func:`list_findings`) and the distributors' preview share one
filter (:class:`FindingFilter`, :func:`filter_clauses`). Findings no path and no
destination used for ``exposure_findings_unused_retention_days`` are deleted by
:func:`expire_unused`, unless they are on an inventory asset (#5204, the link is
``exposure_finding_assets``). Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import String, Text, and_, cast, delete, false, func, literal, or_, select, true, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.signal_sources import declared_finding_kind
from app.services import exposure_finding_issues as finding_issues
from app.services.ctem.core import evidence_scores
from app.services.exposure_finding_holds import DeviceActivity, settle_device
from app.services.exposure_finding_page import sent_address
from app.services.software_names import display_software

logger = logging.getLogger(__name__)

_CVE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
_CVE_IN_TEXT = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
#: Identity keys a scope gate resolves without a name match (``<host>:repository:<id>``, MACs, cloud ids).
_STABLE_KEY = re.compile(r"^([a-z0-9.-]+:[a-z_]+:.+|([0-9a-f]{2}:){5}[0-9a-f]{2}|arn:.+|/subscriptions/.+)$", re.I)
#: The kind of a finding by the CTEM path a reader routes it to.
PATH_KINDS: dict[str, str] = {
    "new_vulnerability": "vulnerability",
    "code_flaw": "code_flaw",
    "credential_leak": "secret",
    "new_exposure": "exposure",
    "surface_drift": "exposure",
    "control_decay": "misconfiguration",
    "mitigation_regression": "misconfiguration",
}
#: #5951: the longest description a finding keeps (the source's own text, cut whole at this length).
DESCRIPTION_MAX = 4000
_MAX = {
    "key": 300,
    "title": 300,
    "version": 200,
    "vendor": 200,
    "product": 300,
    "ecosystem": 50,
    "purl": 500,
    "description": DESCRIPTION_MAX,
}
#: #5230: the CWE ids one finding keeps (OpenCRQ's ``REPORTED_CWE_IDS_MAX``, opencrq#788, takes as many).
CWES_MAX = 10
_CWE = re.compile(r"(?:^|/)cwe-0*(\d{1,7})$", re.IGNORECASE)
#: A cap on one read's writes: a finding past it is skipped and counted, never a partial close. #5136: a Defender
#: tenant of 240 devices answers about 200,000 vulnerability rows; the writes are batched per asset, so the cap
#: only bounds memory.
MAX_FINDINGS_PER_READ = 500_000
#: Rows one upsert statement carries (#5136): one statement per row held the sync for minutes and a rollout
#: cut it before its commit, so nothing of the read was ever kept.
UPSERT_BATCH = 500
#: Integration ids a complete read naming its own integration replaces on the same assets (#5062, #5173): an
#: older build's empty id, and the provider-level webhook route's (``signal_sources.OAUTH_DEFAULT_INTEGRATION``).
REPLACED_INTEGRATION_IDS: tuple[str, ...] = ("", "oauth_default")


def _now() -> datetime:
    return datetime.now(UTC)


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def cwe_ids(values: Any) -> tuple[str, ...]:
    """#5230: the CWE ids of *values* as ``CWE-<n>``, in order, deduplicated, capped (pure).

    Reads ``CWE-89``, ``cwe-089`` and a code scanning rule tag ``external/cwe/cwe-089``; anything else is dropped.
    """
    items = values if isinstance(values, list | tuple) else ([] if values in (None, "") else [values])
    out: list[str] = []
    for item in items:
        raw = item.get("cwe_id") if isinstance(item, Mapping) else item
        match = _CWE.search(str(raw or "").strip())
        if match:
            out.append(f"CWE-{int(match.group(1))}")
    return tuple(dict.fromkeys(out))[:CWES_MAX]


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("true", "yes", "1", "y"):
        return True
    if text in ("false", "no", "0", "n"):
        return False
    return None


def _kev(evidence: Mapping[str, Any]) -> bool | None:
    """Whether *evidence* says known exploited under any key; ``None`` when none answers (pure).

    The words of :func:`_bool` are read, so a source's "yes" or "no" is kept as its answer.
    """
    said = {_bool(evidence.get(key)) for key in evidence_scores.KEV_KEYS}
    return True if True in said else (False if False in said else None)


def fingerprint(secret_ref: str) -> str:
    """The sha256 of what a source names a secret by; the value itself is never stored (pure)."""
    return hashlib.sha256(secret_ref.encode("utf-8")).hexdigest()


#: #5242: the prefix of the key of a finding known by the source's own finding id (an OpenAEV port or service).
SOURCE_ID_PREFIX = "id:"

#: #5231: the one severity scale every finding is stored, filtered and sorted on, most severe first.
SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low", "info")
#: #5231: the words sources write for a level of :data:`SEVERITIES`.
_SEVERITY_WORDS: dict[str, str] = {
    "critical": "critical",
    "urgent": "critical",
    "high": "high",
    "important": "high",
    "serious": "high",
    "medium": "medium",
    "moderate": "medium",
    "low": "low",
    "minimal": "low",
    "info": "info",
    "informational": "info",
    "information": "info",
    "none": "info",
    "negligible": "info",
}
#: #5231: a whole level from 1 to 5 (Qualys and the scanners that number their levels), 5 the most severe.
_SEVERITY_LEVELS: dict[int, str] = {5: "critical", 4: "high", 3: "medium", 2: "low", 1: "info", 0: "info"}


def normalize_severity(value: Any) -> str:
    """#5231: *value* on :data:`SEVERITIES`, ``""`` when it names no level (pure).

    A word is mapped (``moderate`` is ``medium``); a whole number from 0 to 5 is a scanner level (Qualys ``4`` is
    ``high``); any other number is a CVSS score (9.0 and up ``critical``, 7.0 ``high``, 4.0 ``medium``, above 0
    ``low``, 0 ``info``).
    """
    text = str(value or "").strip().lower()
    if not text:
        return ""
    word = _SEVERITY_WORDS.get(text.split()[0].strip(".:;,"))
    if word:
        return word
    try:
        number = float(text)
    except ValueError:
        return ""
    if number != number or number < 0 or number > 10:
        return ""
    if number.is_integer() and number <= 5 and "." not in text:
        return _SEVERITY_LEVELS[int(number)]
    if number >= 9:
        return "critical"
    if number >= 7:
        return "high"
    if number >= 4:
        return "medium"
    return "low" if number > 0 else "info"


def advisory_id(evidence: Mapping[str, Any]) -> str:
    """#6859: the advisory a finding without a CVE names (pure): its reader's ``advisory_id``, the id other than a CVE
    its source gives in ``cve_id``, or the GitHub advisory of ``ghsa_id``."""
    named = _text(evidence.get("advisory_id") or evidence.get("cve_id"), 60)
    return ("" if _CVE.match(named) else named) or ghsa_id(evidence.get("ghsa_id"))


def finding_key(evidence: Mapping[str, Any], *, ref: str = "", external_id: str = "") -> str:
    """The one key rule: two flaws of one asset never share a key, one flaw read twice always does (pure).

    CVE, else the scanner's check id, else the source's finding id, else the advisory with its package and location,
    else the source's own issue id (*external_id*), else the code rule and location, else the subject.

    #6859: a package or a file holds several flaws, so neither is a key by itself, and a line moves with its file: a
    flaw with no advisory (a rule in a file, a secret) is known by the issue its source tracks it under. A check on a
    host is the check; a check on a file (a code scanning rule) finds several flaws, each with its issue after ``#``
    (:func:`key_words` reads the key without it).

    #5242: ``source_finding_id`` is the id a source gives one finding of its own (an OpenAEV port, service or host
    it found), so two exposures of one asset are two findings, never one keyed on the asset (pure).
    """
    for candidate in (evidence.get("cve_id"), ref):
        cve = str(candidate or "").strip().upper()
        if _CVE.match(cve):
            return cve
    check = _text(evidence.get("check_id") or evidence.get("plugin_id") or evidence.get("rule_id"), 200)
    if check:
        issue = _text(external_id, 200) if evidence.get("affected_file") else ""
        return f"check:{check[: _MAX['key'] - len('check:#') - len(issue)]}#{issue}" if issue else f"check:{check}"
    # #5228: a cloud posture finding is its policy on its resource (Prisma Cloud ``policy_id``, the signal's ref):
    # two policies on one resource and one policy on two resources of one account are separate rows.
    policy = _text(evidence.get("policy_id"), 200)
    if policy:
        resource = _text(ref, _MAX["key"] - len("check:") - len(policy) - 1)
        return f"check:{policy}@{resource}" if resource else f"check:{policy}"
    own = _text(evidence.get("source_finding_id"), _MAX["key"] - len(SOURCE_ID_PREFIX))
    if own:
        return f"{SOURCE_ID_PREFIX}{own}"
    if advisory := advisory_id(evidence):
        package = _text(evidence.get("affected_package"), 100)
        place = evidence.get("manifest_path") or evidence.get("affected_file") or evidence.get("project")
        named = f"{advisory}/{package}" if package else advisory
        return f"code:{named}@{_text(place, 130)}" if place else f"code:{named}" if package else advisory
    if issue := _text(external_id, _MAX["key"] - len(SOURCE_ID_PREFIX)):
        return f"{SOURCE_ID_PREFIX}{issue}"
    rule = _text(evidence.get("rule") or evidence.get("affected_package") or evidence.get("policy"), 150)
    where = _text(evidence.get("manifest_path") or evidence.get("location") or evidence.get("path"), 140)
    if rule:
        return f"code:{rule}@{where}" if where else f"code:{rule}"
    return _text(ref, _MAX["key"]) or ""


_GHSA = re.compile(r"\bGHSA(?:-[23456789cfghjmpqrvwx]{4}){3}\b", re.IGNORECASE)
#: #5242: the type word a source writes before the value of a finding (OpenAEV ``PORTSCAN 10.0.0.1:443 (http)``).
_TYPE_WORD = re.compile(r"^(?:PORTSCAN|PORT|IPV4|IPV6|COMPUTER|ASSET|TEXT|VULNERABILITY|WEAKNESS)\s+(?=\S)")
#: #5242: the key prefixes that only tell how a key was built, never shown.
_KEY_PREFIXES: tuple[str, ...] = ("check:", "code:", "id:")


def _without_asset(title: str, assets: Iterable[str]) -> str:
    """*title* without its trailing ``on <asset>`` when it names one of *assets* (pure)."""
    lowered = title.lower()
    for asset in sorted({a.strip() for a in assets if a and a.strip()}, key=len, reverse=True):
        cut = lowered.rfind(f" on {asset.lower()}")
        if cut > 0 and lowered[cut + 4 :].startswith(asset.lower()):
            return title[:cut].strip()
    return title.strip()


def key_words(finding: Mapping[str, Any]) -> str:
    """#6859: the key of a :func:`to_dict` row without the source issue that tells two flaws of one check apart (pure)."""
    key = str(finding.get("finding_key") or "").strip()
    issue = str(finding.get("external_id") or "").strip()
    return key.removesuffix(f"#{issue}") if issue else key


def main_value(finding: Mapping[str, Any]) -> str:
    """#5242: what one finding is, its asset aside: the primary line of every findings list (pure).

    A vulnerability: its CVE (or advisory), with its installed version only when no software is named (the
    Software column names the software and its version, #5293: never twice on one row); a
    secret: its type and a short fingerprint; any other kind: the source's own words without the
    ``on <asset>`` it appends and the type word it starts with (``135.148.64.35:443 (http)``), else the
    check, rule or location of its key. Never the asset key, unless the finding names nothing else.
    *finding* is a :func:`to_dict` row.
    """
    key = key_words(finding)
    asset = str(finding.get("asset_key") or "").strip()
    assets = [asset, *(str(a) for a in finding.get("identity_keys") or [])]
    title = _without_asset(str(finding.get("title") or ""), assets)
    kind = str(finding.get("kind") or "")
    if _CVE.match(key):
        # #5293: the Software column names the software and its version; the value keeps the CVE alone then.
        if display_software(finding.get("software_vendor"), finding.get("software_product")):
            return key
        version = str(finding.get("installed_version") or "").strip()
        return " ".join(part for part in (key, version) if part)
    if kind == "secret":
        # Never a server word for a secret without a title: the client labels the kind (UX A1 on #5245).
        stamp = str(finding.get("secret_fingerprint") or "")[:8]
        return f"{title} ({stamp})" if title and stamp else title or stamp
    if title:
        bare = _TYPE_WORD.sub("", title).strip()
        return bare or title
    for prefix in _KEY_PREFIXES:
        if key.startswith(prefix) and prefix != SOURCE_ID_PREFIX:
            return key[len(prefix) :]
    if key and key.lower() != asset.lower() and not key.startswith(SOURCE_ID_PREFIX):
        return key
    # #5284: a key built from the source's own id (``id:1418672846``) is never the value: the asset it sits on is.
    return asset or ("" if key.startswith(SOURCE_ID_PREFIX) else key)


def bare_title(finding: Mapping[str, Any]) -> str:
    """#5245: the source's title without the ``on <asset>`` it appends, the caption under the main value (pure)."""
    asset = str(finding.get("asset_key") or "").strip()
    assets = [asset, *(str(a) for a in finding.get("identity_keys") or [])]
    return _without_asset(str(finding.get("title") or ""), assets)


def ghsa_id(value: Any) -> str:
    """#5173: the first GitHub advisory id in *value* as GitHub writes it (``GHSA-xxxx-xxxx-xxxx``), else ``""`` (pure)."""
    found = _GHSA.search(str(value or ""))
    return "GHSA" + found.group(0)[4:].lower() if found else ""


def provider_key(name: str | None) -> str:
    """#5173: the one provider key a finding is stored, filtered and matched under (pure).

    The CTEM signal source key :func:`ctem_signal_sources.signal_provider_key` reads in the name
    (``microsoft_defender_tvm`` and ``Defender`` give ``defender``, ``GitHub`` gives ``github``), else the
    name folded to lower case, so a reader, a destination's Sources choice and a Loop check never
    disagree on the spelling of one provider.
    """
    from app.services.ctem.signals.signal_sources import signal_provider_key

    folded = str(name or "").strip().lower()
    return (signal_provider_key(folded) or folded)[:40]


def provider_keys(names: Iterable[str | None]) -> tuple[str, ...]:
    """#5173: the stored keys a filter on *names* matches: each normalised key and its folded spelling (pure).

    The folded spelling keeps a row an older build wrote under a vendor form (``microsoft_defender``) in reach
    until its next read rewrites it under the key.
    """
    out: dict[str, None] = {}
    for name in names:
        folded = str(name or "").strip().lower()[:40]
        if folded:
            out[provider_key(folded)] = None
            out[folded] = None
    return tuple(out)


def asset_quality(identity_keys: Iterable[str]) -> str:
    """``stable`` when one key is an identity key a scope gate resolves without a name match; else ``weak``."""
    return "stable" if any(_STABLE_KEY.match(str(k)) for k in identity_keys) else "weak"


@dataclass(frozen=True)
class FindingRow:
    """One finding as a reader saw it, ready to upsert (pure, built by :func:`from_signal_fields`)."""

    asset_key: str
    finding_key: str
    kind: str
    external_id: str = ""
    severity: str = ""
    cvss: float | None = None
    epss: float | None = None
    kev: bool | None = None
    fix_available: bool | None = None
    installed_version: str = ""
    fixed_version: str = ""
    #: #5293: the affected software as its source names it (Defender's vendor and software, a package name).
    software_vendor: str = ""
    software_product: str = ""
    #: #5293: a package's ecosystem (``npm``, ``pip``) and Package URL, when the source names them.
    software_ecosystem: str = ""
    software_purl: str = ""
    cwes: tuple[str, ...] = ()
    title: str = ""
    #: #5951: what the finding is, in the source's words (a rule's or an advisory's description), when it gave one.
    description: str = ""
    source_link: str = ""
    secret_fingerprint: str = ""
    identity_keys: tuple[str, ...] = ()
    trigger_path: str = ""
    #: #6859: the other open issues of the source behind the finding, by id (``exposure_finding_issues``).
    other_issues: Mapping[str, Mapping[str, Any]] | None = None
    #: #6867: when its source first and last detected it, when the source says so and lists it still; ``None``: a
    #: reader that gives no date, the time of the write then stands for both.
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None

    def values(self) -> dict[str, Any]:
        return {
            "asset_key": self.asset_key,
            "finding_key": self.finding_key,
            "kind": self.kind,
            "external_id": self.external_id or None,
            "other_issues": dict(self.other_issues) if self.other_issues else None,
            "severity": self.severity or None,
            "cvss": self.cvss,
            "epss": self.epss,
            "kev": self.kev,
            "fix_available": self.fix_available,
            "installed_version": self.installed_version or None,
            "fixed_version": self.fixed_version or None,
            "software_vendor": self.software_vendor or None,
            "software_product": self.software_product or None,
            "software_ecosystem": self.software_ecosystem or None,
            "software_purl": self.software_purl or None,
            "cwes": list(self.cwes) or None,
            "title": self.title or None,
            "description": self.description or None,
            "source_link": self.source_link or None,
            "secret_fingerprint": self.secret_fingerprint or None,
            "identity_keys": list(self.identity_keys),
            "asset_quality": asset_quality(self.identity_keys),
            "trigger_path": self.trigger_path or None,
        } | {"main_value": self.stored_main_value()}

    def stored_main_value(self) -> str:
        """#5245: :func:`main_value` as the column keeps it, what the Finding column sorts and searches on."""
        return main_value(
            {
                "asset_key": self.asset_key,
                "finding_key": self.finding_key,
                "kind": self.kind,
                "title": self.title,
                "installed_version": self.installed_version,
                "software_vendor": self.software_vendor,
                "software_product": self.software_product,
                "secret_fingerprint": self.secret_fingerprint,
                "identity_keys": list(self.identity_keys),
            }
        )[: _MAX["title"]]


def named_cve(title: Any, assets: Iterable[str] = ()) -> str:
    """#7331: the one CVE the words of a finding name, its asset aside; ``""`` for none or several (pure)."""
    found = {c.upper() for c in _CVE_IN_TEXT.findall(_without_asset(str(title or ""), assets))}
    return found.pop() if len(found) == 1 else ""


def stored_kind(provider: str, trigger_path: str, finding_key: str = "") -> str:
    """The kind a finding *provider* routes to *trigger_path* is stored under (pure): its path's, unless the provider
    declares another (#7468: a cloud configuration finding routed to the code flaw path is a misconfiguration).

    A finding keyed on a CVE keeps the kind of its path, which the pushes read it as a vulnerability by; a secret is
    always a secret, whose fingerprint alone is kept.
    """
    kind = PATH_KINDS[trigger_path]
    if kind == "secret" or _CVE.match(finding_key):
        return kind
    return declared_finding_kind(provider_key(provider), trigger_path) or kind


def from_signal_fields(
    fields: Mapping[str, Any], *, asset_key: str, trigger_path: str, provider: str = "", kind_provider: str = ""
) -> FindingRow | None:
    """The finding a reader's signal fields describe (pure); ``None`` without an asset or a finding key.

    *fields* is what a ``FindingSpec.fields`` or a listener's ``match`` returns (``external_id``, ``ref``,
    ``label``, ``evidence``); nothing is read that the signal does not already carry.

    #7331: a finding the scope gate gives a class (``scope_gate.stored_class``, read with its *provider*) is kept
    only when that class is an exposure: a note, a passive observation or a finding on nothing stays at its source. It
    is keyed on the CVE its words name, so it meets the same CVE another source found; its source's id stays its
    ``external_id``.

    *kind_provider* names the source of a sync read for :func:`stored_kind` alone (#7468): the scope gate gives its
    class to a delivered finding only, whose *provider* is used for both.
    """
    if trigger_path not in PATH_KINDS:
        return None  # a threat, a rating, a stale asset: not an exposure finding of an asset
    from app.services.ctem.scoping import scope_gate

    evidence: Mapping[str, Any] = fields.get("evidence") or {}
    ref = str(fields.get("ref") or "")
    if found := scope_gate.stored_class(provider, evidence):
        if found != scope_gate.EXPOSURE_CLASS:
            return None
        ref = named_cve(fields.get("label"), [asset_key, *(str(a) for a in evidence.get("assets") or [])]) or ref
    key = finding_key(evidence, ref=ref, external_id=str(fields.get("external_id") or ""))
    asset = _text(asset_key, _MAX["key"])
    external = _text(fields.get("external_id"), _MAX["key"] - len(SOURCE_ID_PREFIX))
    if key and key.strip().lower() == asset.lower() and external:
        # #5242: a key that fell back to the asset would fold every finding of the asset into one row.
        key = f"{SOURCE_ID_PREFIX}{external}"
    if not key or not asset:
        return None
    kind = stored_kind(kind_provider or provider, trigger_path, key)
    secret = ""
    if kind == "secret":
        # Only a fingerprint of what the source names the secret by; a value in the evidence is never read.
        secret = fingerprint(str(fields.get("external_id") or key))
    # #5380: a fixed version is a version (or a KB id); an update named in words (Defender) never is one.
    fixed = _text(evidence.get("fixed_version"), _MAX["version"])
    fix_flag = _bool(evidence.get("fix_available"))
    identity = tuple(dict.fromkeys(_text(a, 300) for a in (evidence.get("assets") or []) if _text(a, 300)))
    return FindingRow(
        asset_key=asset,
        finding_key=key[: _MAX["key"]],
        kind=kind,
        external_id=_text(fields.get("external_id"), _MAX["key"]),
        severity=normalize_severity(evidence.get("severity")),
        # A CVSS of 0 is no score, as for the scope gate; an EPSS of 0 is one.
        cvss=evidence_scores.score(evidence, evidence_scores.CVSS_KEYS) or None,
        epss=evidence_scores.score(evidence, evidence_scores.EPSS_KEYS),
        kev=_kev(evidence),
        fix_available=fix_flag if fix_flag is not None else (True if fixed else None),
        installed_version=_text(evidence.get("installed_version"), _MAX["version"]),
        fixed_version=fixed,
        software_vendor=_text(evidence.get("vendor"), _MAX["vendor"]),
        software_product=software_product(evidence),
        software_ecosystem=software_ecosystem(evidence),
        software_purl=_text(evidence.get("purl"), _MAX["purl"]),
        cwes=cwe_ids(evidence.get("cwes")),
        title=_text(fields.get("label") or evidence.get("summary") or evidence.get("check_name"), _MAX["title"]),
        description=_text(fields.get("description"), _MAX["description"]),
        source_link=sent_address(evidence),
        secret_fingerprint=secret,
        identity_keys=identity,
        trigger_path=trigger_path,
    )


def software_product(evidence: Mapping[str, Any]) -> str:
    """#5293: the software a finding's evidence names (pure): Defender's ``software``, else the affected package."""
    named = evidence.get("software")
    first = named[0] if isinstance(named, list | tuple) and named else named
    name = first if isinstance(first, str) and first.strip() else evidence.get("affected_package")
    return _text(name, _MAX["product"])


def software_ecosystem(evidence: Mapping[str, Any]) -> str:
    """#5293: a package's ecosystem (pure): the source's own word (GitHub ``npm``, ``pip``), else its purl's type."""
    named = _text(evidence.get("ecosystem"), _MAX["ecosystem"]).lower()
    if named:
        return named
    from app.services.ctem.assets.product_identity import purl_fields

    found = purl_fields(str(evidence.get("purl") or ""))
    return found[0][: _MAX["ecosystem"]] if found else ""


def rows_of_read(
    findings: Mapping[str, list[dict[str, Any]]],
    fields_of: Callable[[Mapping[str, Any]], dict[str, Any] | None],
    *,
    trigger_path: str,
    provider: str = "",
) -> tuple[dict[str, list[FindingRow]], dict[str, str]]:
    """The finding rows of a sync read (per asset key, each read whole) and each external id's finding key (pure).

    *provider*: the source read, for the kind it declares (:func:`stored_kind`).
    """
    out: dict[str, list[FindingRow]] = {}
    keys: dict[str, str] = {}
    for asset, items in findings.items():
        rows = out.setdefault(str(asset), [])
        for finding in items:
            fields = fields_of(finding)
            if fields is None:
                continue
            row = from_signal_fields(fields, asset_key=str(asset), trigger_path=trigger_path, kind_provider=provider)
            if row is not None:
                rows.append(row)
                keys[str(fields["external_id"])] = row.finding_key
    return out, keys


# ── intake switch ─────────────────────────────────────────────────────────


#: Seconds a read intake map is trusted (as the exclusion maps, ``signal_sources.EXCLUSIONS_TTL_SECONDS``):
#: a catch-up storm of deliveries reads it once; a switch changed here is seen at once (:func:`set_intake`).
INTAKE_TTL_SECONDS = 30.0
_intake_cache: tuple[float, dict[str, bool]] | None = None


def forget_intake() -> None:
    global _intake_cache
    _intake_cache = None


async def intake_states(db: AsyncSession) -> dict[str, bool]:
    """Integration id to its intake switch; an integration with no row is on (absent from the map)."""
    import time

    from app.models.exposure_finding import ExposureIntake

    global _intake_cache
    cached = _intake_cache
    if cached is not None and time.monotonic() - cached[0] <= INTAKE_TTL_SECONDS:
        return cached[1]
    try:
        rows = (await db.execute(select(ExposureIntake.integration_id, ExposureIntake.enabled))).all()
    except Exception:  # a switch that cannot be read never stops a reader
        logger.debug("exposure intake switches not read", exc_info=True)
        return {}
    states = {str(iid).lower(): bool(on) for iid, on in rows}
    _intake_cache = (time.monotonic(), states)
    return states


async def intake_enabled(db: AsyncSession, integration_id: Any) -> bool:
    """Whether *integration_id* feeds the findings layer; on without a row or without an integration."""
    if not integration_id:
        return True
    return (await intake_states(db)).get(str(integration_id).lower(), True)


async def set_intake(
    db: AsyncSession, integration_id: uuid.UUID, *, provider: str, enabled: bool, actor: str | None = None
) -> dict[str, Any]:
    """Switch one integration's intake; the caller commits. Off: its stored findings are kept until retention."""
    from app.models.exposure_finding import ExposureIntake

    row = (
        await db.execute(select(ExposureIntake).where(ExposureIntake.integration_id == integration_id))
    ).scalar_one_or_none()
    if row is None:
        row = ExposureIntake(integration_id=integration_id, provider=provider[:40], enabled=enabled, state={})
        db.add(row)
    else:
        row.enabled = enabled
    row.changed_by = (actor or "")[:64] or None
    await db.flush()
    forget_intake()
    return {"integration_id": str(integration_id), "provider": row.provider, "enabled": row.enabled}


#: The inventory counts a run carries once its findings were reconciled (#5219 S4, ``exposure_finding_assets``).
RECONCILE_COUNTS: tuple[str, ...] = ("matched", "unmatched", "assets_created", "assets_removed")


def run_status(
    started: str,
    *,
    read: int = 0,
    written: int = 0,
    skipped: int = 0,
    error: str = "",
    finished: str = "",
    reconciled: Mapping[str, Any] | None = None,
    running: bool = False,
    routed: int | None = None,
    resume_from: str = "",
    gaps: Mapping[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The last run of a findings reader on one integration, as the Sources row shows it (#5219, pure).

    *reconciled* (S4): the findings matched on an inventory asset, those on none, and the assets the source's
    "Assets from findings" option created and removed; absent when the run did not reach the inventory step.
    #5314: *running* marks a run not ended (#7158: a scanner's is written before its export, then once per page,
    then once per routed batch with *routed*); its ``finished_at`` is then the time of its last step, and
    :func:`last_runs` shows a running run that stopped moving past :data:`RUN_STALE_SECONDS` as an error, never
    as a healthy read.
    #5382: *resume_from* is the start of the cut read this run continues (:func:`resume_point`).
    #6860: *gaps* says, per name of a signal source this read feeds too, what it could not read for it.
    """
    out: dict[str, Any] = {
        "started_at": started,
        "finished_at": finished or _now().isoformat(),
        "read": max(0, int(read)),
        "written": max(0, int(written)),
        "skipped": max(0, int(skipped)),
        "error": _text(error, 300),
    }
    if running:
        out["running"] = True
    if routed is not None:
        out["routed"] = max(0, int(routed))
    if resume_from:
        out["resume_from"] = _text(resume_from, 40)
    if told := {name: items for name, items in (gaps or {}).items() if items}:
        out["gaps"] = told
    if reconciled is not None:
        out.update({k: max(0, int(reconciled.get(k) or 0)) for k in RECONCILE_COUNTS})
    return out


async def record_run(
    db: AsyncSession, integration_id: Any, provider: str, run: Mapping[str, Any], *, key: str = "last_run"
) -> None:
    """Keep *run* as the last findings read of *integration_id* on its intake row (#5219); commits, never raises.

    *key* (#6858): where another pass than the reader keeps its own.

    A reader that ran says so on the Sources row (rows read, written, skipped, its error); the intake switch
    is left as it is (a row created here is on, as no row is).
    """
    from app.models.exposure_finding import ExposureIntake

    try:
        iid = uuid.UUID(str(integration_id))
        row = (
            await db.execute(select(ExposureIntake).where(ExposureIntake.integration_id == iid))
        ).scalar_one_or_none()
        if row is None:
            row = ExposureIntake(integration_id=iid, provider=provider[:40], enabled=True, state={})
            db.add(row)
        row.state = {**(row.state if isinstance(row.state, dict) else {}), key: dict(run)}
        await db.commit()
    except Exception:
        logger.warning("findings reader run of %s not kept on its intake row", provider, exc_info=True)
        try:
            await db.rollback()
        except Exception:
            logger.debug("rollback after a lost reader run failed", exc_info=True)


#: #5314: a run still marked running whose last page or batch is older than this was cut (a worker killed for
#: memory, a rollout): the Sources row says "reader interrupted". The next read starts once the slot expires.
RUN_STALE_SECONDS = 3600
INTERRUPTED_ERROR = "reader interrupted: the run stopped before it finished; the next scheduled read reads it again"


#: #5382: a cut read is continued by the next read started within this window of its start; an older one is read
#: and routed whole again (its signals' sightings would be too old to tell what it routed).
RESUME_WINDOW_SECONDS = 2 * 24 * 3600


def resume_point(run: Mapping[str, Any] | None, *, now: datetime | None = None) -> datetime | None:
    """#5382: the start of the read *run* (the last run kept) was cut in, when the next read should continue it (pure).

    A run cut mid-routing is still marked running (a worker killed, a rollout) or ended on an error after it routed
    some batches; the next read skips the findings routed since that start. A run that resumed one keeps the first
    start (``resume_from``), so a read cut twice still continues. ``None`` for a run that completed, one that routed
    nothing, or one older than :data:`RESUME_WINDOW_SECONDS`.
    """
    if not run:
        return None
    cut = bool(run.get("running")) or (bool(run.get("error")) and run.get("routed") is not None)
    if not cut or (not int(run.get("routed") or 0) and not run.get("resume_from")):
        return None
    try:
        start = datetime.fromisoformat(str(run.get("resume_from") or run.get("started_at") or ""))
    except ValueError:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if (now or _now()) - start > timedelta(seconds=RESUME_WINDOW_SECONDS):
        return None
    return start


def shown_run(run: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The run as the Sources row shows it (#5314, pure): a running run gone quiet is an interrupted read."""
    out = dict(run)
    if not out.get("running") or out.get("error"):
        return out
    try:
        last = datetime.fromisoformat(str(out.get("finished_at") or out.get("started_at")))
    except ValueError:
        last = None
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    if last is None or (now or _now()) - last > timedelta(seconds=RUN_STALE_SECONDS):
        out["error"] = INTERRUPTED_ERROR
    return out


async def last_runs(db: AsyncSession, *, key: str = "last_run") -> dict[str, dict[str, Any]]:
    """Integration id to the last run its findings reader kept (#5219); an integration never read is absent.

    *key* (#6858): the run of another pass, as :func:`record_run` kept it.

    #5314: a run left running past :data:`RUN_STALE_SECONDS` comes back with the interrupted error.
    """
    from app.models.exposure_finding import ExposureIntake

    try:
        rows = (await db.execute(select(ExposureIntake.integration_id, ExposureIntake.state))).all()
    except Exception:  # an unread run never stops the Sources tab
        logger.debug("findings reader runs not read", exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for iid, state in rows:
        run = state.get(key) if isinstance(state, dict) else None
        if isinstance(run, dict):
            out[str(iid).lower()] = shown_run(run)
    return out


def on_an_asset() -> Any:
    """#5820: the clause that leaves out a row an older build wrote with its CVE as asset and no inventory asset.

    An OpenCTI vulnerability signal (the object, its ``has``, its sighting) names no asset; before #5820 it was
    stored with ``asset_key`` = its CVE. The hourly pass deletes them (#6863,
    ``signal_listeners.delete_subject_findings``); the case page and the counts skip them until then.
    """
    from app.models.exposure_finding import ExposureFinding as F

    return or_(F.asset_id.is_not(None), ~func.upper(F.asset_key).like("CVE-%"))


def _midnight_after(at: datetime) -> datetime:
    """The UTC midnight that ends *at*'s day (*at* itself when it is a midnight)."""
    at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    return start if start == at else start + timedelta(days=1)


class IntakeCountsUnavailableError(RuntimeError):
    """#6303: the intake counts could not be read (a statement timeout): the caller answers an error, never zeros."""

    code = "intake_counts_unavailable"


async def intake_counts(db: AsyncSession, organization_id: uuid.UUID, *, days: int = 30) -> dict[str, dict[str, Any]]:
    """Per integration id: its open findings seen in the last *days* and its last sighting (#4640, Sources tab).

    #6303: a statement timeout raises :class:`IntakeCountsUnavailableError` (the API answers 503 with its code), so
    a cancelled read is never shown as sources with no finding.
    """
    from app.core.utils import is_statement_timeout

    try:
        return await _intake_counts(db, organization_id, days=days)
    except Exception as exc:
        if not is_statement_timeout(exc):
            raise
        logger.warning("Exposure intake counts unread: statement timeout (organization %s)", organization_id)
        raise IntakeCountsUnavailableError("The intake counts could not be read in time") from exc


async def _intake_counts(db: AsyncSession, organization_id: uuid.UUID, *, days: int) -> dict[str, dict[str, Any]]:
    """The read of :func:`intake_counts`.

    #5820: a row with its CVE as asset (:func:`on_an_asset`) is not counted.

    #6248: read from the counts kept on write (``exposure_finding_counts``, metric ``open_seen``) for the whole days
    of the window, plus the findings themselves for its first, partial day only (bounded by
    ``ix_exposure_findings_org_last_seen``): the same count whatever the number of findings. The last sighting is
    read from the findings, never from the counts (a same-day sighting does not touch them): per integration, its
    newest open finding on an asset from the start of its latest counted day, one row read backwards on
    ``ix_exposure_findings_org_integration_seen`` (#6303: on ``ix_exposure_findings_org_last_seen`` the walk passed
    every other integration's sightings of the day and hit the statement timeout at production size). Three
    statements whatever the number of findings.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.exposure_finding import ExposureFindingCount as C
    from app.services.exposure_finding_counts import METRIC_OPEN_SEEN

    since = _now() - timedelta(days=days)
    whole_from = _midnight_after(since)
    counted = (
        await db.execute(
            select(C.integration_id, func.sum(C.findings), func.max(C.day))
            .where(
                C.organization_id == organization_id,
                C.metric == METRIC_OPEN_SEEN,
                C.day >= whole_from.date(),
                C.findings > 0,
            )
            .group_by(C.integration_id)
        )
    ).all()
    edge = (
        await db.execute(
            select(F.integration_id, func.count(), func.max(F.last_seen_at))
            .where(
                F.organization_id == organization_id,
                F.state == "open",
                F.last_seen_at >= since,
                F.last_seen_at < whole_from,
                on_an_asset(),
            )
            .group_by(F.integration_id)
        )
    ).all()
    latest: list[Any] = []
    if counted:
        newest = [
            select(
                literal(iid, String).label("integration_id"),
                select(F.last_seen_at)
                .where(
                    F.organization_id == organization_id,
                    F.integration_id == iid,
                    F.state == "open",
                    F.last_seen_at >= datetime.combine(day, time.min, UTC),
                    on_an_asset(),
                )
                .order_by(F.last_seen_at.desc())
                .limit(1)
                .scalar_subquery()
                .label("last_seen_at"),
            )
            for iid, _n, day in counted
            if iid and day is not None
        ]
        if newest:
            latest = [*(await db.execute(union_all(*newest))).all()]
    merged: dict[str, list[Any]] = {}
    for iid, n, _day in counted:
        if iid:
            merged.setdefault(str(iid).lower(), [0, None])[0] += int(n or 0)
    for iid, n, at in edge:
        if iid:
            entry = merged.setdefault(str(iid).lower(), [0, None])
            entry[0] += int(n or 0)
            if at is not None and (entry[1] is None or at > entry[1]):
                entry[1] = at
    for iid, at in latest:
        known = merged.get(str(iid).lower())
        if known is not None and at is not None and (known[1] is None or at > known[1]):
            known[1] = at
    return {iid: {"findings_30d": n, "last_seen_at": at.isoformat() if at else None} for iid, (n, at) in merged.items()}


async def findings_by_day(db: AsyncSession, organization_id: uuid.UUID, *, since: datetime) -> list[dict[str, Any]]:
    """The findings first seen each UTC day since *since*, by kind and provider (#5598, the Overview's findings chart).

    One aggregate, no finding row: rows ``{day, kind, provider, count, closed}``, ``day`` the ISO UTC midnight. Every
    state counts in ``count`` (a finding first seen then fixed was still new that day); ``closed`` counts those of
    them no longer open (#5698), so the Overview's findings tile reconciles the findings first seen with its open
    value (:func:`intake_counts`) instead of drawing their count as a delta of it.

    #6248: read from the counts kept on write (``exposure_finding_counts``, metric ``first_seen``), one statement
    whatever the number of findings; a *since* that is not a UTC midnight reads its partial first day from the
    findings themselves, bounded by ``ix_exposure_findings_org_last_seen``.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.exposure_finding import ExposureFindingCount as C
    from app.services.exposure_finding_counts import METRIC_FIRST_SEEN

    whole_from = _midnight_after(since)
    totals: dict[tuple[datetime, str, str], list[int]] = {}
    counted = (
        await db.execute(
            select(C.day, C.kind, C.source_provider, func.sum(C.findings), func.sum(C.closed))
            .where(C.organization_id == organization_id, C.metric == METRIC_FIRST_SEEN, C.day >= whole_from.date())
            .group_by(C.day, C.kind, C.source_provider)
        )
    ).all()
    for day, kind, provider, number, gone in counted:
        if day is None or not int(number or 0):
            continue
        at = datetime(day.year, day.month, day.day, tzinfo=UTC)
        entry = totals.setdefault((at, kind, provider), [0, 0])
        entry[0] += int(number or 0)
        entry[1] += int(gone or 0)
    if whole_from > (since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)):
        first_day = whole_from - timedelta(days=1)
        edge = (
            await db.execute(
                select(F.kind, F.source_provider, func.count(), func.count().filter(F.state != "open"))
                .where(
                    F.organization_id == organization_id,
                    F.last_seen_at >= since,
                    F.first_seen_at >= since,
                    F.first_seen_at < whole_from,
                )
                .group_by(F.kind, F.source_provider)
            )
        ).all()
        for kind, provider, number, gone in edge:
            entry = totals.setdefault((first_day, kind, provider), [0, 0])
            entry[0] += int(number or 0)
            entry[1] += int(gone or 0)
    return [
        {"day": at.isoformat(), "kind": kind, "provider": provider, "count": number, "closed": gone}
        for (at, kind, provider), (number, gone) in sorted(totals.items(), key=lambda item: item[0])
    ]


# ── demand ────────────────────────────────────────────────────────────────

#: Source keys (``provider:kind``) a distribution destination asks to be read (S2 fills it at start).
_destination_demand: set[str] = set()


def register_demand(source_keys: Iterable[str]) -> None:
    """A destination's sources (S2): they are read even when no CTEM path uses them."""
    _destination_demand.update(str(k) for k in source_keys if k)


def clear_demand() -> None:
    _destination_demand.clear()


def source_in_demand(source_key: str, *, routed: bool) -> bool:
    """A polled source is read when a CTEM path routes it or a destination asks for it (pure but for the registry)."""
    return routed or source_key in _destination_demand


# ── write ─────────────────────────────────────────────────────────────────


@dataclass
class RecordResult:
    written: int = 0
    fixed: int = 0
    #: #6632: gone findings newly held, their fix not proven.
    held: int = 0
    skipped: int = 0
    #: Assets whose write failed (#5136): rolled back alone, counted, never the whole read.
    errors: int = 0
    #: The first reason an asset's write failed, "" when none did.
    error: str = ""
    keys: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, int]:
        return {"written": self.written, "fixed": self.fixed, "skipped": self.skipped, "errors": self.errors}


async def record(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    source_kind: str,
    integration_id: str | None,
    rows: Mapping[str, list[FindingRow]],
    complete: bool = True,
    close_gone: bool = True,
    now: datetime | None = None,
    written_before: int = 0,
    activity: Mapping[str, DeviceActivity] | None = None,
    settled: Mapping[str, Collection[str]] | None = None,
    covers: Callable[[str], bool] | None = None,
    one_asset: bool = False,
) -> RecordResult:
    """Upsert the findings of one read (per asset, each read whole) and mark the gone ones fixed; never raises.

    *complete* false (a cut or partial read): nothing is written and nothing closed. *close_gone* false (a
    webhook delivery carries one finding, never a whole asset): nothing is closed. The caller commits.

    #5136: each asset is written in a savepoint of its own, its rows by batches of :data:`UPSERT_BATCH` per
    statement; an asset whose write fails is rolled back alone and counted in ``errors``, never the whole read.

    #5403: *written_before* is what the earlier chunks of the same read wrote (a read written chunk by chunk,
    ``code_findings.record_findings``): the cap :data:`MAX_FINDINGS_PER_READ` counts them.

    #6632: with *activity* (what the read says of each asset's last data), a gone finding is marked fixed only when
    ``exposure_finding_holds.settle`` proves it gone; else it is held, open. Without it, gone is fixed as before.

    #6688: *settled* names, per asset key, the findings of a replaced EDR record its current record settles
    (``exposure_replaced_records.settled_of_read``), left out of *rows* by the caller: fixed, whatever the activity.

    #6859: an issue read under a new key takes its row with it before anything is closed, a delivery adds its issue
    to its row and a whole read replaces the row's issues (``exposure_finding_issues``).

    #6867: a row that gives its own dates only moves the first one earlier and the last one later, and is stamped
    ``listed_at``. *one_asset* (a delivery): an issue stands on one asset, so one stored under another asset key
    takes its row with it.

    #6860: *covers* tells the source issues the read speaks of, for a source whose alerts come from several lists: an
    issue it refuses is on a list that was not read whole, so it stays open behind its row.
    """
    result = RecordResult()
    if not complete or not rows:
        return result
    from sqlalchemy import case as sql_case
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models.exposure_finding import ExposureFinding

    at = now or _now()
    # #5173: one provider key at write, the key every filter, destination and Loop check reads.
    provider = provider_key(provider) or "xtm_one"
    iid = str(integration_id or "").lower()[:64]
    keep = {"first_seen_at", "created_at", "organization_id", "source_provider", "integration_id"}
    common = {
        "organization_id": organization_id,
        "source_provider": provider,
        "source_kind": source_kind[:20],
        "integration_id": iid,
        "state": "open",
        "first_seen_at": at,
        "last_seen_at": at,
        "fixed_at": None,
        # #6632: listed again, so no longer held.
        "held_at": None,
        "silent_since": None,
        "returned_at": None,
        "created_at": at,
        "updated_at": at,
    }
    written_assets: list[str] = []
    for asset, items in rows.items():
        unique = finding_issues.unique_rows(items)
        room = max(0, MAX_FINDINGS_PER_READ - written_before - result.written)
        if len(unique) > room:
            result.skipped += len(unique) - room
            unique = unique[:room]
        try:
            async with db.begin_nested():
                placed = await finding_issues.place(
                    db,
                    unique,
                    organization_id=organization_id,
                    provider=provider,
                    integration_id=iid,
                    asset_key=asset,
                    whole=close_gone,
                    now=at,
                    covers=covers,
                    one_asset=one_asset,
                )
                unique = placed.rows
                for start in range(0, len(unique), UPSERT_BATCH):
                    batch = [
                        {
                            "id": uuid.uuid4(),
                            **row.values(),
                            **common,
                            "ended_issues": placed.ended.get(row.finding_key) or None,
                            "first_seen_at": min(row.first_seen_at or at, at),
                            "last_seen_at": min(row.last_seen_at or at, at),
                            "listed_at": at if row.last_seen_at else None,
                        }
                        for row in unique[start : start + UPSERT_BATCH]
                    ]
                    stmt = pg_insert(ExposureFinding).values(batch)
                    stmt = stmt.on_conflict_do_update(
                        constraint="uq_exposure_findings_source_asset_finding",
                        set_={
                            k: stmt.excluded[k] for k in batch[0] if k not in keep | {"id", "asset_key", "finding_key"}
                        }
                        # #6859: a finding rebuilt from an older sighting never ages the row it joins.
                        | {
                            "last_seen_at": func.greatest(ExposureFinding.last_seen_at, stmt.excluded.last_seen_at),
                            "listed_at": func.coalesce(stmt.excluded.listed_at, ExposureFinding.listed_at),
                            # #7563: a read that gives no KEV or EPSS keeps the one stored, of the same record alone.
                            **{
                                name: func.coalesce(
                                    stmt.excluded[name],
                                    sql_case(
                                        (
                                            ExposureFinding.external_id == stmt.excluded.external_id,
                                            getattr(ExposureFinding, name),
                                        ),
                                        else_=None,
                                    ),
                                )
                                for name in ("kev", "epss")
                            },
                            # #7485: a sighting without an address keeps the one stored, of the same record alone.
                            "source_link": func.coalesce(
                                stmt.excluded.source_link,
                                sql_case(
                                    (
                                        ExposureFinding.external_id == stmt.excluded.external_id,
                                        ExposureFinding.source_link,
                                    ),
                                    else_=None,
                                ),
                            ),
                        },
                    )
                    await db.execute(stmt)
                for row in unique:
                    if row.first_seen_at is not None:
                        placed.first_seen[row.finding_key] = min(
                            row.first_seen_at, placed.first_seen.get(row.finding_key, row.first_seen_at)
                        )
                for key in placed.first_seen.keys() | placed.last_used.keys():
                    await db.execute(
                        update(ExposureFinding)
                        .where(
                            ExposureFinding.organization_id == organization_id,
                            ExposureFinding.source_provider == provider,
                            ExposureFinding.integration_id == iid,
                            ExposureFinding.asset_key == asset,
                            ExposureFinding.finding_key == key,
                        )
                        # A date not given is null, which ``least`` and ``greatest`` leave out.
                        .values(
                            first_seen_at=func.least(ExposureFinding.first_seen_at, placed.first_seen.get(key)),
                            last_used_at=func.greatest(ExposureFinding.last_used_at, placed.last_used.get(key)),
                        )
                    )
                if close_gone and result.skipped == 0:
                    seen = [row.finding_key for row in unique]
                    unlisted: tuple[Any, ...] = (
                        ExposureFinding.organization_id == organization_id,
                        ExposureFinding.source_provider == provider,
                        ExposureFinding.integration_id == iid,
                        ExposureFinding.asset_key == asset,
                        ExposureFinding.finding_key.not_in(seen) if seen else true(),
                    )
                    if covers is not None and (
                        kept := await finding_issues.keep_uncovered(
                            db, (*unlisted, ExposureFinding.state == "open"), covers, now=at
                        )
                    ):
                        unlisted = (*unlisted, ExposureFinding.id.not_in(kept))
                    if done_with := sorted((settled or {}).get(asset) or ()):
                        ended = await db.execute(
                            update(ExposureFinding)
                            .where(
                                *unlisted, ExposureFinding.state == "open", ExposureFinding.finding_key.in_(done_with)
                            )
                            .values(state="fixed", fixed_at=at, updated_at=at)
                            .values(held_at=None, silent_since=None, returned_at=None)
                        )
                        result.fixed += int(getattr(ended, "rowcount", 0) or 0)
                        unlisted = (*unlisted, ExposureFinding.finding_key.not_in(done_with))
                    if activity is not None:
                        fixed, held = await settle_device(
                            db, unlisted, activity.get(asset), list_empty=not unique, now=at
                        )
                        result.fixed += fixed
                        result.held += held
                    else:
                        gone = await db.execute(
                            update(ExposureFinding)
                            .where(*unlisted, ExposureFinding.state == "open")
                            .values(state="fixed", fixed_at=at, updated_at=at)
                        )
                        result.fixed += int(getattr(gone, "rowcount", 0) or 0)
        except Exception as exc:  # one asset never discards the read (#5136)
            result.errors += 1
            result.error = result.error or f"{type(exc).__name__}: {str(exc)[:200]}"
            logger.warning("exposure findings of %s asset %s not written", provider, asset, exc_info=True)
            continue
        result.written += len(unique)
        written_assets.append(asset)
        for row in items:
            if row.external_id:
                result.keys[row.external_id] = row.finding_key
    if iid and close_gone and result.skipped == 0 and written_assets:
        # #5062: a complete read that names its integration replaces the rows of the same assets an older
        # build wrote without one, so a finding is never held twice nor pushed twice. #5173: and the rows the
        # provider-level webhook route wrote under ``oauth_default`` (a GitHub sync and its deliveries).
        try:
            async with db.begin_nested():
                replaced: tuple[Any, ...] = (
                    ExposureFinding.organization_id == organization_id,
                    ExposureFinding.source_provider == provider,
                    ExposureFinding.integration_id.in_(REPLACED_INTEGRATION_IDS),
                    ExposureFinding.asset_key.in_(written_assets),
                )
                if covers is not None and (kept := await finding_issues.keep_uncovered(db, replaced, covers, now=at)):
                    replaced = (*replaced, ExposureFinding.id.not_in(kept))
                await db.execute(delete(ExposureFinding).where(*replaced))
        except Exception:
            logger.warning("exposure findings of a %s read: legacy rows not replaced", provider, exc_info=True)
    if written_assets and close_gone:
        # #5204: the inventory asset of each asset the read wrote; a failure leaves them to the hourly pass.
        # #6119: a whole read only. A delivery (``close_gone`` false) carries one finding: reading the whole
        # inventory and rewriting every finding of its asset per delivery deadlocked concurrent deliveries on one
        # repository and held one inventory index per request; its rows are linked by the hourly pass
        # (``exposure_finding_assets.link_pending``, never tried rows first).
        from app.services import exposure_finding_assets

        await exposure_finding_assets.link_read(
            db,
            organization_id=organization_id,
            provider=provider,
            integration_id=iid,
            rows=rows,
            assets=written_assets,
            now=at,
        )
    logger.info(
        "exposure findings of a %s read: %d written, %d fixed, %d newly held, %d skipped, %d asset(s) in error",
        provider,
        result.written,
        result.fixed,
        result.held,
        result.skipped,
        result.errors,
    )
    return result


async def record_committed(**kwargs: Any) -> RecordResult:
    """:func:`record` in a session and a transaction of its own, committed (#5136).

    The findings layer is an intake apart from the CTEM routing (#4642): a sync's read is kept once read, even
    when the routing that follows (one signal per finding) is cut by a rollout before the sync's own commit.
    """
    from app.core.database import async_session

    async with async_session() as own:
        done = await record(own, **kwargs)
        try:
            await own.commit()
        except Exception as exc:
            await own.rollback()
            logger.warning("exposure findings of a %s read not committed", kwargs.get("provider"), exc_info=True)
            return RecordResult(errors=len(kwargs.get("rows") or {}), error=f"{type(exc).__name__}: {str(exc)[:200]}")
    return done


async def mark_used(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    finding_keys: Iterable[str],
    now: datetime | None = None,
) -> int:
    """Stamp the findings a CTEM path routed (or a destination took) as used now; never raises."""
    from app.models.exposure_finding import ExposureFinding

    keys = [k for k in dict.fromkeys(finding_keys) if k]
    if not keys:
        return 0
    try:
        done = await db.execute(
            update(ExposureFinding)
            .where(
                ExposureFinding.organization_id == organization_id,
                ExposureFinding.source_provider.in_(provider_keys([provider])),
                ExposureFinding.finding_key.in_(keys),
            )
            .values(last_used_at=now or _now())
        )
        return int(getattr(done, "rowcount", 0) or 0)
    except Exception:
        logger.debug("exposure findings not stamped used", exc_info=True)
        return 0


#: A pushed finding stamped used less than this ago is not stamped again (#6495).
USED_STAMP_EVERY = timedelta(hours=6)


async def mark_ids_used(
    db: AsyncSession, *, organization_id: uuid.UUID, ids: Iterable[str], now: datetime | None = None
) -> int:
    """Stamp the findings a destination took as used now, by their row id; never raises.

    #6495: a destination page stamped by finding key (:func:`mark_used`) wrote every row sharing its CVEs, thousands
    of devices each: the statement passed the 30 s limit by itself, and the row versions it left were walked again
    by the next page read. By id a page writes its own rows at most, and none stamped within
    :data:`USED_STAMP_EVERY`. The savepoint keeps a failed stamp from aborting the caller's transaction.
    """
    from app.models.exposure_finding import ExposureFinding

    at = now or _now()
    try:
        wanted = [uuid.UUID(str(i)) for i in dict.fromkeys(ids) if i]
        if not wanted:
            return 0
        async with db.begin_nested():
            done = await db.execute(
                update(ExposureFinding)
                .where(
                    ExposureFinding.organization_id == organization_id,
                    ExposureFinding.id.in_(wanted),
                    or_(ExposureFinding.last_used_at.is_(None), ExposureFinding.last_used_at < at - USED_STAMP_EVERY),
                )
                .values(last_used_at=at)
                .execution_options(synchronize_session=False)
            )
        return int(getattr(done, "rowcount", 0) or 0)
    except Exception:
        logger.warning("pushed exposure findings not stamped used", exc_info=True)
        return 0


#: #6867: a finding its source still lists is stamped again only this long after its last stamp.
LISTED_STAMP_EVERY = timedelta(hours=6)


async def mark_listed(db: AsyncSession, ids: Collection[uuid.UUID], *, now: datetime | None = None) -> None:
    """#6867: stamp the findings (by row id) their source lists still, unchanged; the caller commits.

    ``last_seen_at`` stays the source's last detection: :func:`expire_unused` reads this stamp beside it.
    """
    from app.models.exposure_finding import ExposureFinding

    at, wanted = now or _now(), list(ids)
    for start in range(0, len(wanted), UPSERT_BATCH):
        await db.execute(
            update(ExposureFinding)
            .where(
                ExposureFinding.id.in_(wanted[start : start + UPSERT_BATCH]),
                or_(ExposureFinding.listed_at.is_(None), ExposureFinding.listed_at < at - LISTED_STAMP_EVERY),
            )
            .values(listed_at=at)
            .execution_options(synchronize_session=False)
        )


async def mark_fixed_at_source(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_ids: Iterable[str],
    now: datetime | None = None,
    state: str = "fixed",
    integration_id: str | None = None,
) -> int:
    """#5229: end the open findings of *provider* its source closed (by their ``external_id``); never raises.

    A closing delivery or a sync's resolved ids name the source's own finding ids: the findings written for them
    leave the open state with a ``fixed_at``, so the next push of a destination withdraws them. #6859: a finding
    several issues stand behind is fixed with the last of them only. #6858: *state* is what they became (``fixed``,
    ``ignored``, ``deleted``) and *integration_id* limits the write to the findings of that integration, when the
    state was read with its credential. The caller commits.
    """
    from app.models.exposure_finding import ExposureFinding

    ids = [str(i).strip() for i in dict.fromkeys(external_ids) if str(i or "").strip()]
    if not ids:
        return 0
    at = now or _now()
    try:
        async with db.begin_nested():
            done = await db.execute(
                update(ExposureFinding)
                .where(
                    ExposureFinding.organization_id == organization_id,
                    ExposureFinding.source_provider.in_(provider_keys([provider])),
                    ExposureFinding.external_id.in_(ids),
                    ExposureFinding.other_issues.is_(None),
                    ExposureFinding.ended_issues.is_(None),
                    ExposureFinding.state == "open",
                    *([] if integration_id is None else [ExposureFinding.integration_id == integration_id]),
                )
                .values(state=state, fixed_at=at, held_at=None, silent_since=None, returned_at=None, updated_at=at)
            )
            shared = await finding_issues.close_issues(
                db,
                organization_id=organization_id,
                providers=provider_keys([provider]),
                ids=ids,
                now=at,
                state=state,
                integration_id=integration_id,
            )
        return int(getattr(done, "rowcount", 0) or 0) + shared
    except Exception:
        logger.warning("exposure findings of %s not marked fixed at source", provider, exc_info=True)
        return 0


async def expire_unused(db: AsyncSession, *, days: int | None = None, now: datetime | None = None) -> int:
    """Delete the findings no path and no destination used for *days* (the setting by default); 0 keeps them.

    #5204: only a finding on no inventory asset, and only once its link was resolved: a finding linked to an
    asset is kept whatever its age, and one the linker has not tried yet is kept until it has (the hourly pass
    links before it expires). A finding whose asset left the inventory is unlinked by that pass, then expires.
    #6867: one its source still lists is kept, however long ago the source last detected it.
    """
    from app.core.config import settings
    from app.models.exposure_finding import ExposureFinding

    window = settings.exposure_findings_unused_retention_days if days is None else days
    if window <= 0:
        return 0
    cut = (now or _now()) - timedelta(days=window)
    done = await db.execute(
        delete(ExposureFinding).where(
            ExposureFinding.last_seen_at < cut,
            or_(ExposureFinding.listed_at.is_(None), ExposureFinding.listed_at < cut),
            or_(ExposureFinding.last_used_at.is_(None), ExposureFinding.last_used_at < cut),
            ExposureFinding.asset_id.is_(None),
            ExposureFinding.asset_linked_at.is_not(None),
        )
    )
    return int(getattr(done, "rowcount", 0) or 0)


# ── case-backed findings (#5062 gate filter) ──────────────────────────────

#: Pairs read per query when matching findings to the signals that opened or joined a case.
CASE_MATCH_BATCH = 500


def of_signals(pairs: Iterable[tuple[str, str]]) -> list[Any]:
    """The clauses matching the findings of signals named by ``(lower-case provider, source_external_id)`` *pairs*.

    #6303: the source ids are bound by themselves too, so ``ix_exposure_findings_org_external`` answers. On the
    pair alone (``lower(source_provider)`` leads it) no index served, and every open of a case with signals read
    each finding of the organization: 3.5 to 14 s on ctem.one. #6859: every issue behind a finding matches it, not
    its lead alone; ``exposure_finding_issues.views`` reads the finding as the issue asked.
    """
    return finding_issues.of_pairs(pairs)


def _findings_by_issue(findings: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], list[str]]:
    """``(lower-case provider, source issue id)`` -> the ids of the *findings* (:func:`to_dict` rows) it stands behind."""
    out: dict[tuple[str, str], list[str]] = {}
    for finding in findings:
        if not finding.get("id"):
            continue
        provider = str(finding.get("source_provider") or "").strip().lower()
        for issue in dict.fromkeys([finding.get("external_id"), *(finding.get("other_issue_ids") or [])]):
            if issue_id := str(issue or "").strip():
                out.setdefault((provider, issue_id), []).append(str(finding["id"]))
    return out


async def case_backed(db: AsyncSession, organization_id: uuid.UUID, findings: Iterable[Mapping[str, Any]]) -> set[str]:
    """The ids of *findings* whose signal passed the scope gate and joined a case (#5062 gate filter).

    A finding is the same observation as the signal its reader recorded: same source provider, and the
    signal's ``source_external_id`` is one of the source issues behind the finding (#6859). A finding with no issue id
    matches no signal, so it is never case-backed. *findings* are :func:`to_dict` rows (``id``, ``source_provider``,
    ``external_id``, ``other_issue_ids``).
    """
    from sqlalchemy import tuple_

    from app.models.ctem_signal import CtemSignal as S

    by_pair = _findings_by_issue(findings)
    pairs = list(by_pair)
    out: set[str] = set()
    for start in range(0, len(pairs), CASE_MATCH_BATCH):
        batch = pairs[start : start + CASE_MATCH_BATCH]
        rows = await db.execute(
            select(func.lower(S.source_provider), S.source_external_id)
            .where(
                S.organization_id == organization_id,
                S.case_id.is_not(None),
                # #7344: bound by themselves too, so ix_ctem_signals_case_external answers, never a read of every signal.
                S.source_external_id.in_(list(dict.fromkeys(issue for _, issue in batch))),
                tuple_(func.lower(S.source_provider), S.source_external_id).in_(batch),
            )
            .distinct()
        )
        for provider, external_id in rows.all():
            out.update(by_pair.get((str(provider), str(external_id)), []))
    return out


# ── read ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FindingFilter:
    """One filter for the read API and the distributors' preview (S2 to S4 read through it)."""

    providers: tuple[str, ...] = ()
    integration_ids: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    states: tuple[str, ...] = ("open",)
    severities: tuple[str, ...] = ()
    kev: bool | None = None
    min_cvss: float | None = None
    min_epss: float | None = None
    stable_assets_only: bool = False
    seen_since: datetime | None = None
    query: str = ""
    #: #6017: part of the asset's name, ANDed with ``query`` (an asset and a CVE name one device / CVE pair): the
    #: asset key, the identity keys the source gave (a weak-quality Defender row keys its asset by a hash and names
    #: the host there only) or, as a fallback, the title.
    asset: str = ""
    #: #5136 (decision recorded on the PR): a ``code_flaw`` whose finding key is a CVE (a Dependabot or GitLab
    #: dependency alert) is read as a vulnerability when ``kinds`` names ``vulnerability``.
    cve_code_flaws_as_vulnerabilities: bool = False
    #: #7468: a finding routed to the code flaw path and stored as a misconfiguration (a cloud configuration finding)
    #: is still taken when ``kinds`` names ``code_flaw``, so a destination filtered on code flaws keeps it.
    configuration_as_code_flaws: bool = False


def filter_clauses(organization_id: uuid.UUID, flt: FindingFilter) -> list[Any]:
    """The WHERE clauses of *flt*: the one filter code the list and the preview share."""
    from app.models.exposure_finding import ExposureFinding as F

    clauses: list[Any] = [F.organization_id == organization_id]
    if flt.providers:
        # #5007: provider keys are written lower-case by every intake; the filter is folded the same way, and the
        # column is compared as stored so its index still serves.
        # #5173: a Sources choice and a stored row meet on one key (provider_key), the folded form kept for rows
        # an older build wrote under a vendor spelling.
        clauses.append(F.source_provider.in_(provider_keys(flt.providers)))
    if flt.integration_ids:
        clauses.append(F.integration_id.in_([i.lower() for i in flt.integration_ids]))
    if flt.kinds:
        taken: list[Any] = [F.kind.in_(flt.kinds)]
        if flt.cve_code_flaws_as_vulnerabilities and "vulnerability" in flt.kinds and "code_flaw" not in flt.kinds:
            taken.append(and_(F.kind == "code_flaw", F.finding_key.like("CVE-%")))
        if flt.configuration_as_code_flaws and "code_flaw" in flt.kinds and "misconfiguration" not in flt.kinds:
            taken.append(and_(F.kind == "misconfiguration", F.trigger_path == "code_flaw"))
        clauses.append(or_(*taken) if len(taken) > 1 else taken[0])
    if flt.states:
        clauses.append(F.state.in_(flt.states))
    if flt.severities:
        # #5231: the stored severity is on :data:`SEVERITIES`; the filter is read on the same scale.
        wanted = [s for s in dict.fromkeys(normalize_severity(v) for v in flt.severities) if s]
        clauses.append(F.severity.in_(wanted) if wanted else false())
    if flt.kev is not None:
        clauses.append(F.kev.is_(flt.kev))
    if flt.min_cvss is not None:
        clauses.append(F.cvss >= flt.min_cvss)
    if flt.min_epss is not None:
        clauses.append(F.epss >= flt.min_epss)
    if flt.stable_assets_only:
        clauses.append(F.asset_quality == "stable")
    if flt.seen_since is not None:
        clauses.append(F.last_seen_at >= flt.seen_since)
    if flt.asset:
        asset_like = f"%{flt.asset.lower()[:100]}%"
        # #6017 (reopened): identity_keys is a JSON list; its text form holds every name the source gave the asset.
        clauses.append(
            or_(
                func.lower(F.asset_key).like(asset_like),
                func.lower(func.coalesce(cast(F.identity_keys, Text), "")).like(asset_like),
                func.lower(func.coalesce(F.title, "")).like(asset_like),
            )
        )
    if flt.query and _CVE.match(flt.query.strip()):
        # #6146: a CVE-shaped query is the finding key itself (finding_key writes a CVE upper-case), read by equality
        # on ix_exposure_findings_org_finding_key: six lowered LIKE scans of the whole table timed out at 30 s.
        clauses.append(F.finding_key == flt.query.strip().upper())
    elif flt.query:
        like = f"%{flt.query.lower()[:100]}%"
        clauses.append(
            or_(
                func.lower(F.finding_key).like(like),
                func.lower(F.asset_key).like(like),
                func.lower(func.coalesce(F.title, "")).like(like),
                func.lower(func.coalesce(F.main_value, "")).like(like),
                func.lower(func.coalesce(F.software_vendor, "")).like(like),
                func.lower(func.coalesce(F.software_product, "")).like(like),
            )
        )
    return clauses


async def open_by_provider(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """#5173: the open findings of the organization per provider key (:func:`provider_key`), largest first.

    What the destination Sources choices and :func:`exposure_distribution.explain_zero` name: a row an older build
    wrote under a vendor spelling counts under its key, so one provider is never listed twice. #5820: a row with its
    CVE as asset (:func:`on_an_asset`) is not counted.
    """
    from app.models.exposure_finding import ExposureFinding as F

    rows = await db.execute(
        select(F.source_provider, func.count())
        .where(F.organization_id == organization_id, F.state == "open", on_an_asset())
        .group_by(F.source_provider)
    )
    out: dict[str, int] = {}
    for provider, n in rows.all():
        key = provider_key(provider)
        if key:
            out[key] = out.get(key, 0) + int(n or 0)
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def to_dict(row: Any) -> dict[str, Any]:
    out = _row_dict(row)
    out["main_value"] = main_value(out)  # #5242: the primary line of every findings list
    # #5293: the software it hits, readable (Defender names it ``google`` / ``chrome``); null: none named.
    out["software"] = display_software(out.get("software_vendor"), out.get("software_product")) or None
    out["title_bare"] = bare_title(out)  # #5245: the caption under it, never ending on the asset
    return out


#: #6632: the dates of a held finding (``exposure_finding_holds``).
HOLD_KEYS = ("held_at", "silent_since", "returned_at")


def _row_dict(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "source_provider": row.source_provider,
        "source_kind": row.source_kind,
        "integration_id": row.integration_id or None,
        "asset_key": row.asset_key,
        "finding_key": row.finding_key,
        "kind": row.kind,
        "severity": row.severity,
        "cvss": row.cvss,
        "epss": row.epss,
        "kev": row.kev,
        "fix_available": row.fix_available,
        "installed_version": row.installed_version,
        "fixed_version": row.fixed_version,
        "software_vendor": row.software_vendor,
        "software_product": row.software_product,
        "software_ecosystem": row.software_ecosystem,
        "software_purl": row.software_purl,
        "cwes": list(row.cwes or []),
        "state": row.state,
        "title": row.title,
        # #5951: a row read before the column existed (or a test double) has none.
        "description": getattr(row, "description", None),
        "source_link": row.source_link,
        "external_id": row.external_id,
        # #6859: the other open issues of the source behind it (a test double has none).
        "other_issue_ids": list(getattr(row, "other_issues", None) or {}),
        "secret_fingerprint": row.secret_fingerprint,
        "identity_keys": list(row.identity_keys or []),
        "asset_quality": row.asset_quality,
        "trigger_path": row.trigger_path,
        "first_seen_at": row.first_seen_at.isoformat() if row.first_seen_at else None,
        "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
        "fixed_at": row.fixed_at.isoformat() if row.fixed_at and row.state == "fixed" else None,
        # #6858: when it left the open state, whatever it ended in.
        "ended_at": row.fixed_at.isoformat() if row.fixed_at else None,
        # #6632: not listed by its source any more, with no proof of a fix (the state stays open).
        **{key: at.isoformat() if (at := getattr(row, key, None)) else None for key in HOLD_KEYS},
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
    }


def after_cursor(cursor: tuple[datetime, uuid.UUID]) -> Any:
    """The clause keeping the findings after *cursor* in ``(last_seen_at, id)`` descending order.

    #6303: a row comparison, which ``ix_exposure_findings_org_last_seen`` starts from. Written as ``a < x OR
    (a = x AND b < y)`` it was only a filter: page N of a destination push walked the N - 1 pages before it again,
    and the OpenCTI push of ctem.one held one transaction 20 minutes before its page hit the statement timeout.
    """
    from sqlalchemy import DateTime, tuple_
    from sqlalchemy.dialects.postgresql import UUID as PG_UUID

    from app.models.exposure_finding import ExposureFinding as F

    at, last = cursor
    return tuple_(F.last_seen_at, F.id) < tuple_(
        literal(at, DateTime(timezone=True)), literal(last, PG_UUID(as_uuid=True))
    )


#: Rows of the ``(last_seen_at, id)`` order one page read of a destination push may walk (#6495).
SCAN_ROWS = 5_000


@asynccontextmanager
async def in_index_order(db: AsyncSession) -> AsyncIterator[None]:
    """The reads of the block follow the index that holds their order, never a sort of every row left (#6495).

    A ``LIMIT`` bounds an ordered index walk, not a sort. Where the planner expects few rows (statistics missing or
    behind, or the end of the table) it reads all that remain through another index and sorts them: 20,300 rows for a
    bound of 1,000. ``enable_sort`` is off for this transaction alone and put back after the block; when a read fails,
    the rollback puts it back.
    """
    previous = (
        await db.execute(select(func.current_setting("enable_sort"), func.set_config("enable_sort", "off", True)))
    ).one()[0]
    yield
    await db.execute(select(func.set_config("enable_sort", previous, True)))


async def scan_end(
    db: AsyncSession, organization_id: uuid.UUID, cursor: tuple[datetime, uuid.UUID] | None, rows: int = SCAN_ROWS
) -> tuple[datetime, uuid.UUID] | None:
    """The position *rows* findings after *cursor*, whatever their state or kind; ``None`` when fewer remain.

    #6495: a page read walks the order until it has filled its page, so a long run of rows its filters reject made
    one statement as long as the run. A read bounded by this position walks *rows* rows at most. Answered from
    ``ix_exposure_findings_org_last_seen`` alone, inside :func:`in_index_order`.
    """
    from app.models.exposure_finding import ExposureFinding as F

    query = select(F.last_seen_at, F.id).where(F.organization_id == organization_id)
    if cursor is not None:
        query = query.where(after_cursor(cursor))
    query = query.order_by(F.last_seen_at.desc(), F.id.desc()).offset(max(rows, 1) - 1).limit(1)
    row = (await db.execute(query)).first()
    return (row[0], row[1]) if row is not None else None


def up_to(end: tuple[datetime, uuid.UUID]) -> Any:
    """The clause keeping the findings down to *end* included, in ``(last_seen_at, id)`` descending order (#6495)."""
    from sqlalchemy import DateTime, tuple_
    from sqlalchemy.dialects.postgresql import UUID as PG_UUID

    from app.models.exposure_finding import ExposureFinding as F

    at, last = end
    return tuple_(F.last_seen_at, F.id) >= tuple_(
        literal(at, DateTime(timezone=True)), literal(last, PG_UUID(as_uuid=True))
    )


async def list_findings(
    db: AsyncSession,
    organization_id: uuid.UUID,
    flt: FindingFilter,
    *,
    limit: int = 100,
    cursor: tuple[datetime, uuid.UUID] | None = None,
    with_total: bool = True,
    count_cap: int | None = None,
    count_timeout_ms: int | None = None,
    scan_rows: int | None = None,
) -> dict[str, Any]:
    """One page, newest sighting first, keyset-paged on ``(last_seen_at, id)``; the next cursor when more remain.

    #6146: *count_cap* counts at most that many matches (``total_capped: true`` past it) and *count_timeout_ms*
    bounds the count alone: past it ``total`` is ``null`` and the page is still answered.

    #6495: *scan_rows* bounds the rows the read walks (:func:`scan_end`): the page may then be short, or empty,
    with a next cursor; only a page without one is the last.
    """
    from app.models.exposure_finding import ExposureFinding as F

    clauses = filter_clauses(organization_id, flt)
    page = select(F).where(*clauses)
    if cursor is not None:
        page = page.where(after_cursor(cursor))
    page = page.order_by(F.last_seen_at.desc(), F.id.desc()).limit(limit + 1)
    end = None
    if scan_rows:
        async with in_index_order(db):
            end = await scan_end(db, organization_id, cursor, scan_rows)
            rows = list((await db.execute(page.where(up_to(end)) if end is not None else page)).scalars().all())
    else:
        rows = list((await db.execute(page)).scalars().all())
    more = len(rows) > limit
    rows = rows[:limit]
    answer: dict[str, Any] = {"findings": [to_dict(r) for r in rows]}
    answer["next_cursor"] = f"{rows[-1].last_seen_at.isoformat()}|{rows[-1].id}" if more and rows else None
    if end is not None and not more:
        answer["next_cursor"] = f"{end[0].isoformat()}|{end[1]}"
    if with_total:
        answer.update(await _total(db, clauses, cap=count_cap, timeout_ms=count_timeout_ms))
    return answer


async def _total(db: AsyncSession, clauses: list[Any], *, cap: int | None, timeout_ms: int | None) -> dict[str, Any]:
    """``{total}`` of *clauses*, or ``{total, total_capped}`` under *cap*; ``{total: None}`` past *timeout_ms* (#6146)."""
    from app.models.exposure_finding import ExposureFinding as F

    if cap is None:
        count = select(func.count()).select_from(F).where(*clauses)
    else:
        count = select(func.count()).select_from(select(F.id).where(*clauses).limit(cap + 1).subquery())
    if timeout_ms is None:
        n = int((await db.execute(count)).scalar() or 0)
    else:
        from app.core.utils import is_statement_timeout

        previous = (await db.execute(select(func.current_setting("statement_timeout")))).scalar()
        try:
            async with db.begin_nested():
                await db.execute(select(func.set_config("statement_timeout", f"{max(1, int(timeout_ms))}ms", True)))
                n = int((await db.execute(count)).scalar() or 0)
        except Exception as exc:
            if not is_statement_timeout(exc):
                raise
            return {"total": None}
        finally:
            # A released savepoint keeps a SET LOCAL to the end of the transaction: put the session's own back.
            await db.execute(select(func.set_config("statement_timeout", str(previous or "0"), True)))
    if cap is not None and n > cap:
        return {"total": cap, "total_capped": True}
    return {"total": n}


#: The time the count of what a cut read left may take (#6495).
COUNT_LEFT_TIMEOUT_MS = 10_000


async def count_after(
    db: AsyncSession, organization_id: uuid.UUID, flt: FindingFilter, cursor: tuple[datetime, uuid.UUID] | None
) -> int:
    """How many findings of *flt* come after *cursor* in :func:`list_findings` order (#5533: what a cut read left).

    #6495: a figure for the card, never worth the run: past :data:`COUNT_LEFT_TIMEOUT_MS` it answers 0, which a cut
    read reports as at least one left.
    """
    clauses = filter_clauses(organization_id, flt)
    if cursor is not None:
        clauses.append(after_cursor(cursor))
    counted = await _total(db, clauses, cap=None, timeout_ms=COUNT_LEFT_TIMEOUT_MS)
    return int(counted["total"] or 0)


# ── one source's findings (#5213, the source page) ─────────────────────────

#: The sortable columns of the source page's Findings table (its column keys).
SOURCE_SORT_KEYS: tuple[str, ...] = (
    "finding",
    "software",
    "kind",
    "trigger_path",
    "severity",
    "asset",
    "state",
    "first_seen",
    "last_seen",
)
#: Most rows one page of the source page's table answers.
SOURCE_PAGE_MAX = 500
_SEVERITY_RANK = {name: rank for rank, name in enumerate(SEVERITIES)}


def finding_sort_column() -> Any:
    """#5245: the Finding column's sort, the stored :func:`main_value`, else the title, else the key."""
    from app.models.exposure_finding import ExposureFinding as F

    return func.lower(func.coalesce(func.nullif(F.main_value, ""), F.title, F.finding_key))


def software_sort_column() -> Any:
    """#5293: the Software column's sort, on the name the column shows, a finding without software last ascending.

    :func:`display_software` leads with the vendor (``google`` / ``chrome`` -> ``Google Chrome``), so the key is
    the vendor then the product, the product alone when no vendor is named (a package), and a finding with no
    product (a vendor alone names no software) last.
    """
    from sqlalchemy import case as sql_case

    from app.models.exposure_finding import ExposureFinding as F

    product = func.nullif(func.trim(F.software_product), "")
    vendor = func.nullif(func.trim(F.software_vendor), "")
    return sql_case(
        (product.is_(None), "\uffff"),
        (vendor.is_(None), func.lower(product)),
        else_=func.lower(vendor + " " + product),
    )


def state_sort_column() -> Any:
    """The Finding state column's sort (#5287, #6858): the order of ``FINDING_STATES``, open first when ascending."""
    from sqlalchemy import case as sql_case

    from app.models.exposure_finding import FINDING_STATES
    from app.models.exposure_finding import ExposureFinding as F

    return sql_case(
        {state: rank for rank, state in enumerate(FINDING_STATES)}, value=F.state, else_=len(FINDING_STATES)
    )


def _source_order(sort: str, direction: str) -> list[Any]:
    """The ORDER BY of one sort key of :data:`SOURCE_SORT_KEYS`, ``id`` last so a page is stable."""
    from sqlalchemy import case as sql_case

    from app.models.exposure_finding import ExposureFinding as F

    severity_rank = sql_case(
        *[(F.severity == name, rank) for name, rank in _SEVERITY_RANK.items()],
        else_=9,
    )
    column: Any = {
        # #5245: what the Finding column shows, so a sort reads in the order of the values on screen.
        "finding": finding_sort_column(),
        # #5293: the Software column, by the product its source names (a finding without one last ascending).
        "software": software_sort_column(),
        "kind": F.kind,
        "trigger_path": func.coalesce(F.trigger_path, ""),
        # Ascending reads most severe first: the rank, never the word.
        "severity": severity_rank,
        "asset": func.lower(F.asset_key),
        "state": state_sort_column(),
        "first_seen": F.first_seen_at,
        "last_seen": F.last_seen_at,
    }.get(sort, F.last_seen_at)
    if direction == "desc":
        return [column.desc(), F.id.desc()]
    return [column.asc(), F.id.asc()]


async def cases_of_findings(
    db: AsyncSession, organization_id: uuid.UUID, findings: Iterable[Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Finding id -> ``{id, title, state}`` of the case its signal joined (#5213), the :func:`case_backed` match.

    A finding is the same observation as the signal its reader recorded: same provider, and its ``external_id``
    is the signal's ``source_external_id``. Several signals in several cases: the most recently updated case.
    """
    every = await all_cases_of_findings(db, organization_id, findings)
    return {finding_id: cases[0] for finding_id, cases in every.items() if cases}


async def all_cases_of_findings(
    db: AsyncSession, organization_id: uuid.UUID, findings: Iterable[Mapping[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """#5596: finding id -> every case its signals joined, most recently updated first, each case once.

    The match of :func:`cases_of_findings` (same provider, the finding's ``external_id`` is the signal's
    ``source_external_id``), read at query time: a case opened before this read counts at once, no backfill.
    """
    from sqlalchemy import tuple_

    from app.models.ctem_case import CtemCase as C
    from app.models.ctem_signal import CtemSignal as S

    by_pair = _findings_by_issue(findings)
    pairs = list(by_pair)
    out: dict[str, list[dict[str, Any]]] = {}
    for start in range(0, len(pairs), CASE_MATCH_BATCH):
        batch = pairs[start : start + CASE_MATCH_BATCH]
        rows = await db.execute(
            select(func.lower(S.source_provider), S.source_external_id, C.id, C.title, C.state)
            .join(C, C.id == S.case_id)
            .where(
                S.organization_id == organization_id,
                C.organization_id == organization_id,
                # #7344: both clauses for ix_ctem_signals_case_external, as in case_backed.
                S.case_id.is_not(None),
                S.source_external_id.in_(list(dict.fromkeys(issue for _, issue in batch))),
                tuple_(func.lower(S.source_provider), S.source_external_id).in_(batch),
            )
            .order_by(C.updated_at.desc())
        )
        for provider, external_id, case_id, title, state in rows.all():
            for finding_id in by_pair.get((str(provider), str(external_id)), []):
                held = out.setdefault(finding_id, [])
                if all(c["id"] != str(case_id) for c in held):
                    held.append({"id": str(case_id), "title": title, "state": state})
    return out


async def asset_names(db: AsyncSession, organization_id: uuid.UUID, rows: Iterable[Any]) -> dict[uuid.UUID, str]:
    """#5596: inventory asset id -> its name, for the linked assets of *rows* (``ExposureFinding`` rows)."""
    from app.models.organization_asset import OrganizationAsset as A

    ids = list({r.asset_id for r in rows if getattr(r, "asset_id", None)})
    if not ids:
        return {}
    found = await db.execute(select(A.id, A.name).where(A.organization_id == organization_id, A.id.in_(ids)))
    return {i: str(n or "") for i, n in found.all()}


def with_asset(row: Any, names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    """#5596: :func:`to_dict` plus the inventory asset it sits on (``asset_id``, ``asset_name``), else nulls.

    An asset id whose asset left the inventory reads as unlinked, as :mod:`exposure_finding_assets` reads it.
    """
    linked = row.asset_id if getattr(row, "asset_id", None) in names else None
    return to_dict(row) | {
        "asset_id": str(linked) if linked else None,
        "asset_name": names.get(linked) or None if linked else None,
    }


async def get_finding(db: AsyncSession, organization_id: uuid.UUID, finding_id: uuid.UUID) -> dict[str, Any] | None:
    """#5596: one finding of *organization_id* for its page: :func:`with_asset`, ``cases`` (every case its signals
    joined) and ``case`` (the first of them, the tables' column); ``None`` when no such finding."""
    from app.models.exposure_finding import ExposureFinding as F

    row = (
        await db.execute(select(F).where(F.organization_id == organization_id, F.id == finding_id))
    ).scalar_one_or_none()
    if row is None:
        return None
    out = with_asset(row, await asset_names(db, organization_id, [row]))
    cases = (await all_cases_of_findings(db, organization_id, [out])).get(out["id"], [])
    out["cases"] = cases
    out["case"] = cases[0] if cases else None
    return out


#: Most findings one case page lists.
CASE_FINDINGS_MAX = 200


async def findings_of_case(
    db: AsyncSession, organization_id: uuid.UUID, case_id: uuid.UUID, *, limit: int = CASE_FINDINGS_MAX
) -> dict[str, Any]:
    """#5596: the findings of one case: those whose signal joined it (the :func:`all_cases_of_findings` match read
    from the case side), open first, newest sighting first; ``{findings, total}``, each row :func:`with_asset`.

    #5820: only findings on an asset (:func:`on_an_asset`): a row an older build wrote with its CVE as asset is not
    listed.
    """
    from app.models.ctem_signal import CtemSignal as S
    from app.models.exposure_finding import ExposureFinding as F

    pairs = (
        await db.execute(
            select(func.lower(S.source_provider), S.source_external_id)
            .where(
                S.organization_id == organization_id,
                S.case_id == case_id,
                S.source_external_id.is_not(None),
            )
            .distinct()
        )
    ).all()
    keys = [(str(p), str(e)) for p, e in pairs if p and e]
    if not keys:
        return {"findings": [], "total": 0}
    by_id: dict[Any, Any] = {}  # #6859: a finding whose issues fall in two batches is read twice, listed once
    for start in range(0, len(keys), CASE_MATCH_BATCH):
        batch = keys[start : start + CASE_MATCH_BATCH]
        found = await db.execute(
            select(F).where(F.organization_id == organization_id, *of_signals(batch), on_an_asset())
        )
        by_id.update({row.id: row for row in found.scalars().all()})
    rows = list(by_id.values())
    rows.sort(key=lambda r: (r.state != "open", -(r.last_seen_at.timestamp() if r.last_seen_at else 0.0), str(r.id)))
    page = rows[: max(1, int(limit))]
    names = await asset_names(db, organization_id, page)
    return {"findings": [with_asset(r, names) for r in page], "total": len(rows)}


async def _source_total(db: AsyncSession, organization_id: uuid.UUID, flt: FindingFilter) -> int:
    """Every finding *flt* keeps.

    #7344: a filter on the source, the integration, the kind and open or not is answered by the counts kept on write
    (``exposure_finding_counts``, metric ``first_seen``: every finding once), a handful of rows whatever the number
    of findings. Any other filter counts the findings.
    """
    from app.models.exposure_finding import FINDING_STATES
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.exposure_finding import ExposureFindingCount as C
    from app.services.exposure_finding_counts import METRIC_FIRST_SEEN

    counted = {
        frozenset[str](): C.findings,
        frozenset(FINDING_STATES): C.findings,
        frozenset({"open"}): C.findings - C.closed,
        frozenset(FINDING_STATES) - {"open"}: C.closed,
    }.get(frozenset(flt.states))
    keyed = FindingFilter(
        providers=flt.providers, integration_ids=flt.integration_ids, kinds=flt.kinds, states=flt.states
    )
    if counted is None or flt != keyed:
        clauses = filter_clauses(organization_id, flt)
        return int((await db.execute(select(func.count()).select_from(F).where(*clauses))).scalar() or 0)
    kept = [C.organization_id == organization_id, C.metric == METRIC_FIRST_SEEN]
    if flt.providers:
        kept.append(C.source_provider.in_(provider_keys(flt.providers)))
    if flt.integration_ids:
        kept.append(C.integration_id.in_([i.lower() for i in flt.integration_ids]))
    if flt.kinds:
        kept.append(C.kind.in_(flt.kinds))
    return int((await db.execute(select(func.sum(counted)).where(*kept))).scalar() or 0)


async def list_source_findings(
    db: AsyncSession,
    organization_id: uuid.UUID,
    flt: FindingFilter,
    *,
    sort: str = "last_seen",
    direction: str = "desc",
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """One page of the findings *flt* keeps (the source page, #5213): sorted on the server, offset-paged, the total
    of every match, each row with the case its signal joined (``case``, else ``None``)."""
    from app.models.exposure_finding import ExposureFinding as F

    clauses = filter_clauses(organization_id, flt)
    limit = max(1, min(int(limit), SOURCE_PAGE_MAX))
    rows = list(
        (
            await db.execute(
                select(F)
                .where(*clauses)
                .order_by(*_source_order(sort, direction))
                .offset(max(0, int(offset)))
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    # #5596: the Asset column names the inventory asset the finding sits on, never the source's raw key.
    names = await asset_names(db, organization_id, rows)
    page = [with_asset(r, names) for r in rows]
    cases = await cases_of_findings(db, organization_id, page)
    for finding in page:
        finding["case"] = cases.get(finding["id"])
    return {"findings": page, "total": await _source_total(db, organization_id, flt)}


def parse_cursor(raw: str | None) -> tuple[datetime, uuid.UUID] | None:
    """The cursor :func:`list_findings` answers, read back; ``ValueError`` on a malformed one."""
    if not raw:
        return None
    at, _, last = raw.partition("|")
    return datetime.fromisoformat(at), uuid.UUID(last)
