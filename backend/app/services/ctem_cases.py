# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: grouping by shared remediation, recompute and the state machine (#11545).

Design: ``dev-docs/ctem-cases.md`` sections 4 to 6.

- :func:`remediation_key` reads the key of one open issue from its data, first
  rule that answers wins: R1 a course of action, R2 a product and its fixed
  version (or ``@latest`` when the data names the product but no fixed
  version), R3 an OpenAEV CVE finding joins the key of the OpenCTI
  vulnerability with the same CVE, R4 nothing: no case, counted in "no known
  fix". Nothing is guessed.
- :func:`plan_recompute` merges what ONE user sees into the shared cases
  (#11613) without touching state, owner, due date or notes: new keys become
  cases in ``new``, an issue the user sees open is added or reopened,
  an issue is resolved only when that user's source read confirms it closed
  (never on absence from a narrower view), a case whose members are all
  resolved is resolved by the system, a resolved case whose issues return is
  reopened. A case accepted as a risk is planned the same way; the store
  resolves it only once all its accepted risk covers is proven fixed, and puts it
  back under that risk when the flaw returns (``ctem_accepted_risk_fixed``, #6841).
- :func:`check_transition` is the state machine: accepted risk needs an owner,
  a reason and an expiry and is refused to an agent; resolved needs evidence;
  a person moving a case to remediating names its owner. :func:`expired_acceptance`
  returns a case whose acceptance expired to ``new``. The loop's own moves
  between the open statuses are ``ctem_case_status`` (#1503).

Pure functions over plain data: the API and the agent tools persist what they
return (``ctem_cases_store``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.ctem_case import CASE_STATES, DEFAULT_RESOLUTION_KIND, OPEN_STATES, RESOLUTION_KINDS
from app.services.ctem_case_assets import asset_key
from app.services.ctem_fixed_version import (
    compare_versions,
    fold_by_platform,
    smallest_fixing_every,
)
from app.services.ctem_version_verdict import FIXED, build_line, case_verdict

#: Actor of the transitions recompute and the expiry sweep make.
SYSTEM_ACTOR = "system"
#: The ``to`` of a ``signal`` event whose signal joined nothing: the case held it and stays closed (#6714).
SIGNAL_HELD_CLOSED = "held_closed"
#: The same on a case accepted as a risk: the risk stays accepted (#6714).
SIGNAL_HELD_ACCEPTED = "held_accepted"
#: Every ``to`` of a ``signal`` event that is no join: a new hold value goes here, so no reader counts it (#6729).
SIGNAL_HELD: tuple[str, ...] = (SIGNAL_HELD_CLOSED, SIGNAL_HELD_ACCEPTED)
#: How long an accepted risk lasts when the person named no date; a later date, or none, is theirs to give (#6744).
DEFAULT_MAX_ACCEPTANCE = timedelta(days=90)
#: The refusal of an agent's ``accepted_risk`` with no person's answered accept behind it (#6001).
ONLY_A_PERSON_ACCEPTS = "only a person accepts risk"
#: The states a recompute may resolve: an accepted risk too, once the store read its proof (#6841).
_RESOLVABLE: tuple[str, ...] = (*OPEN_STATES, "accepted_risk")
#: Evidence recorded when every member issue closed at source.
CLOSED_AT_SOURCE = "every member issue closed at source"
#: The evidence of an upgrade case the asset inventory shows fixed on every asset (#1252).
FIXED_IN_INVENTORY = "every asset running the product runs the fixed version or later (asset inventory)"
#: The evidence of one issue whose known fixed version is at or below every running version (#2047).
FIXED_BELOW_RUNNING = "fixed version at or below every version the asset inventory shows running"
#: The evidence of a case whose every issue is fixed below every running version (#2047).
ALL_FIXED_BELOW_RUNNING = (
    "every issue of the case is fixed in a version at or below every version running (asset inventory)"
)

#: The resolution of a case a person dropped at a gate (#2252): never an agent's own call.
DISMISSED = "dismissed"
#: An agent closing a case as out of scope at scoping (#2675): no validation is owed then.
NOT_RELEVANT = "not_relevant"
#: The source recompute closed the case because every member closed at source (#3979).
CLOSED_AT_SOURCE_KIND = "closed_at_source"
#: Every member of the case was retired by a source re-key (#3979).
RETIRED_KIND = "retired"
#: The trigger path of a case on a control whose evidence is missing or stale (#2937).
CONTROL_DECAY_PATH = "control_decay"
#: The option key of a CTEM gate ask that rejects and closes the case as not relevant (#2252).
CLOSE_OPTION = "reject_and_close"
#: The option key of a CTEM gate ask a person answers to close the case on their word (#4636), e.g. after an
#: all-filtered port check: "Expected: the host drops every probe, close as not exposed".
CLOSE_NOT_EXPOSED_OPTION = "close_not_exposed"
#: The gate a person answers to close a case without its passing re-test (#1675).
CLOSE_WITHOUT_RETEST_GATE = "ctem.close_without_retest"
#: What the history says when the person who closed the case gave no reason (#2252).
NO_REASON_GIVEN = "no reason given"


def signal_joined(event: Any) -> bool:
    """Whether a history *event* says a signal joined the case; one the case only held did not (#6729).

    ``ctem_cases_store.signal_joined_clause`` is the same reading in SQL.
    """
    return getattr(event, "kind", None) == "signal" and getattr(event, "to_value", None) not in SIGNAL_HELD


_SPACES = re.compile(r"\s+")
_OPTION_SEPARATORS = re.compile(r"[\s_-]+")


def closes_case(option: str | None) -> bool:
    """Whether a gate answer is the close option (#2252): its key, or its label as a person reads it."""
    text = _OPTION_SEPARATORS.sub(" ", (option or "").strip().lower())
    return text.startswith(CLOSE_OPTION.replace("_", " "))


def closes_on_word(option: str | None) -> bool:
    """Whether a gate answer is the close-as-not-exposed option (#4636): its key, or its label as a person reads it.

    A person who chose it on any ``ctem:`` gate of the case decided the close: the agent closes without a second
    ``ctem.close_without_retest`` card.
    """
    text = _OPTION_SEPARATORS.sub(" ", (option or "").strip().lower())
    return text.startswith(CLOSE_NOT_EXPOSED_OPTION.replace("_", " ")) or "close as not exposed" in text


#: An option that closes the case, separators read as spaces (#6506): it opens on the close ("Close as not relevant
#: now", "close_not_relevant", "Not relevant, close the case") or is the not-relevant verdict alone. A close of
#: something else ("Close port 443", "Close the ticket") is not the close of the case.
_CLOSE_CHOICE = re.compile(
    r"^(?:[a-z0-9][.):] )?(?:"
    r"(?:(?:reject|not relevant(?: now)?)(?: and|[,:;])* )?(?:close|dismiss)"
    r"(?=$| ?[,.:;(/]| (?:it|now|as|without|proposed|not relevant|not exposed|(?:the |this )?case)\b)"
    r"|(?:mark )?(?:as )?not relevant(?: now)?(?:$|[,:;] no action))"
)
#: A close the option puts off or conditions is not a close chosen now (#6506): "Close the case once patched".
_CLOSE_PUT_OFF = re.compile(r"\b(?:if|unless|until|once|when|after|later)\b")
#: A refusal to close, wherever the label says it (#6506): "Keep it open, do not close as not exposed".
_CLOSE_REFUSED = re.compile(r"\b(?:not|never|don.?t) close\b")


def chooses_close(option: object, label: object = None) -> bool:
    """Whether the option a person chose (its key, or its *label* as they read it) closes the case (#6506). Pure.

    The platform's own close options (:func:`closes_case`, :func:`closes_on_word`), or an option the asking agent
    worded as the close of the case, whatever its key (``A``, "Close as not relevant now"). A wording that puts the
    close off ("Keep it open until patched, then close as not exposed") is not one.
    """
    texts = [_OPTION_SEPARATORS.sub(" ", str(value or "").strip().lower()) for value in (option, label)]
    if any(_CLOSE_REFUSED.search(text) for text in texts):
        return False
    for text in texts:
        if closes_case(text):
            return True
        if (closes_on_word(text) or _CLOSE_CHOICE.search(text)) and not _CLOSE_PUT_OFF.search(text):
            return True
    return False


#: On the ``ctem.close_without_retest`` card alone, an approval of what the card proposes is the close (#6601):
#: "Approve", "Confirm the close", "Accept and close", "Yes, close the case", "Close with the gaps written". An
#: approval of something else ("Approve one more test", "Accept the risk") is not.
_CLOSE_APPROVED = re.compile(
    r"^(?:[a-z0-9][.):] )?(?:"
    r"(?:approved?|accept(?:ed)?|confirm(?:ed)?|agreed?|yes|ok(?:ay)?|go ahead|proceed)"
    r"(?:[ ,.:;!]*$|[ ,.:;]+(?:(?:and|to|with|the|this|that|case|proposed|yes|you can)[ ,.:;]+)*"
    r"(?:clos(?:e|es|ed|ing|ure)|without (?:the |a |its )?(?:passing )?(?:re ?)?test)\b)"
    r"|close (?:with|anyway|despite)\b)"
)
#: A test asked before the close puts it off (#6601): "Yes, but test the untested techniques first".
_CLOSE_TEST_FIRST = re.compile(r"\b(?:first|before|instead)\b")


def approves_close(option: object, label: object = None) -> bool:
    """Whether the option chosen on the ``ctem.close_without_retest`` card approves the close (#6601). Pure.

    Read on that card only, beside :func:`chooses_close`: the card asks for the close, so an approval is the
    close. The *label* is what the person read; the key counts when the card gave none. A refusal, a put-off or a
    test asked first is not an approval.
    """
    texts = [_OPTION_SEPARATORS.sub(" ", str(value or "").strip().lower()) for value in (option, label)]
    if any(p.search(t) for t in texts for p in (_CLOSE_REFUSED, _CLOSE_PUT_OFF, _CLOSE_TEST_FIRST)):
        return False
    return _CLOSE_APPROVED.search(texts[1] or texts[0]) is not None


#: On the ``ctem.scoping.not_relevant`` card alone, an approval of the verdict it proposes is the close (#6646):
#: "Approve: not relevant", "Yes, not relevant", "Not relevant to us". "Not relevant enough, ask the owner" is not.
_NOT_RELEVANT_APPROVED = re.compile(
    r"^(?:[a-z0-9][.):] )?(?:"
    r"(?:approved?|accept(?:ed)?|confirm(?:ed)?|agreed?|yes|ok(?:ay)?)[ ,.:;]+"
    r"(?:(?:and|to|the|this|that|it|is|as|case|threat|verdict|mark|close|closing)[ ,.:;]+)*not relevant"
    r"(?: (?:to|for|in) [a-z0-9 ]+| here| now)?(?=$|[,.:;(])"
    r"|(?:(?:it|this|(?:the|this) (?:case|threat)) is )?not relevant(?: (?:to|for|in) [a-z0-9 ]+| here)"
    r"(?:$|[,.:;] ?(?:close\b|no action)))"
)
#: An answer that keeps the case open on that card, read before any approval (#6646): "Keep open", "Reject: keep the
#: case in analysis". "Reject and close" is the platform's own close.
_CASE_KEPT = re.compile(
    r"^(?:[a-z0-9][.):] )?(?:keep|leave|hold|wait|ask|reopen|declined?|refused?|disagree|not (?:now|yet|sure)"
    r"|no\b(?! action)|reject(?:ed)?\b(?!(?: and|[,:;])* (?:close|dismiss)))\b"
    r"|(?<!not )\b(?:keep|leave)\b(?: \w+){0,4}? (?:open|analysis|analy[sz]ing|scoping)\b"
)
_REJECT_CLOSES = re.compile(r"^(?:[a-z0-9][.):] )?reject(?: and|[,:;])* (?:close|dismiss)")


def approves_not_relevant(option: object, label: object = None) -> bool:
    """Whether the option chosen on the ``ctem.scoping.not_relevant`` card closes the case as not relevant (#6646). Pure.

    The whole reading of that card, beside :func:`approves_close` for the close-without-re-test one: a refusal in
    the key or the label first, then the close itself (:func:`chooses_close`) or an approval of the verdict the card
    proposes. The *label* is what the person read; the key counts when the card gave none.
    """
    key, read = (_OPTION_SEPARATORS.sub(" ", str(value or "").strip().lower()) for value in (option, label))
    texts = [read] if _REJECT_CLOSES.search(read) else [key, read]
    if any(p.search(t) for t in texts for p in (_CLOSE_REFUSED, _CASE_KEPT)):
        return False
    if closes_case(key) or closes_case(read):
        return True
    if any(_CLOSE_PUT_OFF.search(t) for t in texts):
        return False
    if chooses_close(option, label) or approves_close(option, label):
        return True
    return not any(_CLOSE_TEST_FIRST.search(t) for t in texts) and bool(_NOT_RELEVANT_APPROVED.search(read or key))


class CaseRuleError(ValueError):
    """A transition or an edit the state rules refuse; the message says why."""


#: The outcome OpenCTI gives one installed version of an issue (#1783).
VERSION_AFFECTED = "affected"
VERSION_NOT_AFFECTED = "not_affected"
#: No Software of that version in OpenCTI: "version not known to OpenCTI".
VERSION_UNKNOWN = "unknown"
VERSION_OUTCOMES: tuple[str, ...] = (VERSION_AFFECTED, VERSION_NOT_AFFECTED, VERSION_UNKNOWN)
#: Where an installed version was read (#2038): the device inventory (``organization_asset_software``
#: and the assets' OS fields), a Software entity of the asset store, or a row typed in the profile.
VERSION_SOURCE_INVENTORY = "inventory"
VERSION_SOURCE_SOFTWARE = "software"
VERSION_SOURCE_PROFILE = "profile"
VERSION_SOURCES: tuple[str, ...] = (VERSION_SOURCE_INVENTORY, VERSION_SOURCE_SOFTWARE, VERSION_SOURCE_PROFILE)
#: Where a version's fixed version was read: an OpenCTI Software that ``remediates``, or a course of action.
FIX_SOURCE_OPENCTI_SOFTWARE = "opencti_software"
FIX_SOURCE_COURSE_OF_ACTION = "course_of_action"


@dataclass(frozen=True)
class VersionFact:
    """One installed version of an issue's product and what OpenCTI says of it (#1783, typed by #2038).

    ``outcome`` is one of :data:`VERSION_OUTCOMES` (``unknown``: no Software of that version in
    OpenCTI, kept and to validate, never dropped); ``source`` one of :data:`VERSION_SOURCES`;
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


@dataclass(frozen=True)
class Remediation:
    """What one key stands for: the fix a case carries."""

    key: str
    kind: str  # upgrade | course_of_action
    title: str
    product_label: str | None = None
    fixed_version: str | None = None
    #: ``((platform, version), ...)``: the fix of each platform the remediation names (#1572), else ``()``.
    fixed_versions: tuple[tuple[str, str], ...] = ()
    #: The product is a language package (#2223): see :attr:`SourceIssue.language_package`.
    language_package: bool = False


def _norm(value: str | None) -> str:
    return _SPACES.sub(" ", (value or "").strip().lower())


def _product_label(vendor: str | None, product: str) -> str:
    vendor = (vendor or "").strip()
    product = product.strip()
    if vendor and not product.lower().startswith(vendor.lower()):
        return f"{vendor} {product}"
    return product


def remediation_of(issue: SourceIssue) -> Remediation | None:
    """R1 or R2 for one issue read alone; ``None`` when its data names no fix."""
    if issue.course_of_action_id:
        name = (issue.course_of_action_name or "").strip() or issue.course_of_action_id
        return Remediation(
            key=f"coa:{_norm(issue.course_of_action_id)}",
            kind="course_of_action",
            title=name,
            # A course of action that is a plain upgrade names its version (CTEM-11).
            fixed_version=(issue.fixed_version or "").strip() or None,
            fixed_versions=issue.fixed_versions,
        )
    if issue.product and issue.product.strip():
        label = _product_label(issue.vendor, issue.product)
        vendor = _norm(issue.vendor) or "-"
        product = _norm(issue.product)
        version = _norm(issue.fixed_version)
        if version:
            fixed = (issue.fixed_version or "").strip()
            return Remediation(
                key=f"upgrade:{vendor}/{product}@{version}",
                kind="upgrade",
                title=f"Upgrade {label} to {fixed}",
                product_label=label,
                fixed_version=fixed,
                fixed_versions=issue.fixed_versions,
                language_package=issue.language_package,
            )
        return Remediation(
            key=f"upgrade:{vendor}/{product}@latest",
            kind="upgrade",
            title=f"Upgrade {label} to a fixed version",
            product_label=label,
            language_package=issue.language_package,
        )
    return None


@dataclass
class Grouping:
    """The current issues grouped by key, and the ones with no known fix."""

    groups: dict[str, list[SourceIssue]] = field(default_factory=dict)
    remediations: dict[str, Remediation] = field(default_factory=dict)
    no_known_fix: list[SourceIssue] = field(default_factory=list)
    #: Issues OpenCTI does not relate to the declared version (CTEM-11): listed, never a case.
    not_affected: list[SourceIssue] = field(default_factory=list)


def _versions_known(issue: SourceIssue) -> bool:
    """Whether the issue's installed version, or its installed versions (#1783), are known."""
    return bool(issue.installed_version or issue.version_outcomes)


def _fold_upgrades(issues: list[SourceIssue]) -> list[SourceIssue]:
    """One target per product when the profile declares its installed version (CTEM-11).

    The upgrade members of one product whose installed version is declared
    take the smallest version that fixes every one of them, so they share one
    key. Without a declared version nothing changes.
    """
    targets: dict[tuple[str, str], list[str]] = {}
    for issue in issues:
        if issue.course_of_action_id or not (issue.product or "").strip() or not _versions_known(issue):
            continue
        if issue.fixed_version:
            targets.setdefault((_norm(issue.vendor), _norm(issue.product)), []).append(issue.fixed_version.strip())
    target = {k: smallest_fixing_every(v) for k, v in targets.items()}
    # The per-platform fixes fold the same way (#1572); one member without them makes the fold generic.
    per_platform: dict[tuple[str, str], list[dict[str, str]]] = {}
    for issue in issues:
        if issue.course_of_action_id or not (issue.product or "").strip() or not _versions_known(issue):
            continue
        if issue.fixed_version:
            per_platform.setdefault((_norm(issue.vendor), _norm(issue.product)), []).append(dict(issue.fixed_versions))
    platform_target = {k: tuple(sorted(fold_by_platform(v).items())) for k, v in per_platform.items()}
    out: list[SourceIssue] = []
    for issue in issues:
        key = (_norm(issue.vendor), _norm(issue.product))
        fixed = target.get(key)
        if fixed and _versions_known(issue) and issue.fixed_version and not issue.course_of_action_id:
            issue = replace(issue, fixed_version=fixed, fixed_versions=platform_target.get(key, ()))
        out.append(issue)
    return out


def group_issues(all_issues: Iterable[SourceIssue]) -> Grouping:
    """Group open issues by remediation key (R1, R2, then R3 for OpenAEV CVE findings, R4).

    An issue is placed once per key it answers; duplicates of the same
    ``source:external_id`` under one key are kept once. An issue whose declared
    version OpenCTI does not relate to the vulnerability goes to ``not_affected`` (CTEM-11).
    """
    out = Grouping()
    issues: list[SourceIssue] = []
    for issue in all_issues:
        if issue.not_affected:
            out.not_affected.append(issue)
        else:
            issues.append(issue)
    issues = _fold_upgrades(issues)
    cve_keys: dict[str, set[str]] = {}
    pending_aev: list[SourceIssue] = []

    def _add(key: str, issue: SourceIssue) -> None:
        members = out.groups.setdefault(key, [])
        if all(m.member_id != issue.member_id for m in members):
            members.append(issue)

    for issue in issues:
        remediation = remediation_of(issue)
        if remediation is None:
            if issue.source == "openaev" and issue.cve:
                pending_aev.append(issue)
            else:
                out.no_known_fix.append(issue)
            continue
        out.remediations.setdefault(remediation.key, remediation)
        _add(remediation.key, issue)
        if issue.source == "opencti" and issue.cve:
            cve_keys.setdefault(_norm(issue.cve), set()).add(remediation.key)

    # R3: an OpenAEV CVE finding joins every case its CVE is keyed to in OpenCTI.
    for issue in pending_aev:
        keys = sorted(cve_keys.get(_norm(issue.cve), ()))
        if not keys:
            out.no_known_fix.append(issue)
            continue
        for key in keys:
            _add(key, issue)
    return out


@dataclass(frozen=True)
class AcceptedFlaws:
    """What the ledger entry of an accepted case covers of the source issues (#6726, #6744).

    *cves*: upper case, each with the folded asset names it is accepted on, ``None`` for everywhere. *members*: the ids
    of the issues it was accepted on. An asset under another name goes to the scope gate, which reads the inventory.
    """

    cves: Mapping[str, frozenset[str] | None] = field(default_factory=dict)
    members: frozenset[str] = frozenset()

    def covers(self, issue: SourceIssue) -> bool:
        if issue.member_id in self.members:
            return True
        cve = (issue.cve or "").strip().upper()
        if cve not in self.cves:
            return False
        places = self.cves[cve]
        return places is None or {" ".join(a.split()).casefold() for a in issue.assets} <= places


@dataclass
class CaseSnapshot:
    """What recompute reads of an existing case: its keys, state and members (id -> open)."""

    id: str
    keys: list[str]
    state: str
    pinned_issues: list[str] = field(default_factory=list)
    members: dict[str, bool] = field(default_factory=dict)
    #: A case with a validation plan never resolves on absence at source (#857).
    validation_plan: bool = False
    #: An upgrade case whose product the asset inventory shows on the fixed version or later on every
    #: asset that runs it (#1252): it leaves the open cases even while its issues stay open at source.
    fixed_in_inventory: bool = False
    #: The evidence of the decision that resolved the case when a person or an agent resolved it (a gate
    #: answered not exploitable, a passing re-test), ``None`` for a resolution recompute made (#1646): such
    #: a closure holds while the case's issues stay as they were, whatever their state at source.
    decided_closure: str | None = None
    #: Every version of the case's product the asset inventory shows running (#2047), ``None`` when not read or
    #: when no asset runs it. An issue whose known fixed version is at or below all of them leaves the case.
    running_versions: tuple[str, ...] | None = None
    #: The flaws the case's valid acceptance covers (#6726), ``None`` for a case that is not an accepted risk.
    accepted: AcceptedFlaws | None = None


@dataclass
class CasePlan:
    """What one recompute does to one case (an existing one, or a new one when ``case_id`` is ``None``).

    ``add`` are new member ids, ``reopen`` and ``resolve`` member ids whose
    open flag changes; nothing else of a case is ever removed by recompute.
    """

    case_id: str | None
    remediation: Remediation | None
    add: list[str] = field(default_factory=list)
    reopen: list[str] = field(default_factory=list)
    resolve: list[str] = field(default_factory=list)
    new_state: str | None = None  # a system transition, else ``None``
    reason: str | None = None
    evidence: str | None = None
    #: Keys an existing case takes over: a folded upgrade target that moved (CTEM-11).
    add_keys: list[str] = field(default_factory=list)
    #: Members of ``resolve`` (or seen members not added) settled because their fix is below every running
    #: version (#2047): their ``issue_closed`` event carries :data:`FIXED_BELOW_RUNNING`.
    settled: list[str] = field(default_factory=list)
    #: Open issues on a key of an accepted case that its acceptance does not cover (#6726): never added to it.
    leave: list[str] = field(default_factory=list)


def fixed_below_running(issue: SourceIssue, running: Iterable[str] | None) -> bool:
    """Whether *issue* is fixed in a version at or below every running version (pure, #2047).

    Known data only: ``False`` without a fixed version, without a running version, or when one
    running version (or one per-platform fix) cannot be compared. Per-platform fixes count too: the
    highest of them must be at or below every running version. An unknown is never read as fixed.
    """
    from app.services.ctem_case_asset_table import own_lines

    running = [str(v).strip() for v in running or ()]
    fixes = [(issue.fixed_version or "").strip(), *(str(v).strip() for _p, v in issue.fixed_versions)]
    fixes = [f for f in fixes if f]
    if not running or not fixes or not (issue.fixed_version or "").strip():
        return False
    if own_lines(issue.product, fixes):
        # #6694: an operating system keeps several maintained lines: 27.1 is not fixed by the 26.7.3 of another one.
        return all(case_verdict(version, fixes, own_os=True).status == FIXED for version in running)
    for fixed in fixes:
        for version in running:
            if build_line(fixed) is not None and build_line(version) != build_line(fixed):
                return False  # #6721: a fix numbered by a build is the one of its own release line only
            cmp = compare_versions(version, fixed)
            if cmp is None or cmp < 0:
                return False
    return True


def _upgrade_prefix(key: str) -> str | None:
    """``upgrade:<vendor>/<product>@`` for an upgrade key, else ``None``."""
    if not key.startswith("upgrade:") or "@" not in key:
        return None
    return key.rsplit("@", 1)[0] + "@"


def upgrade_key_parts(key: str) -> tuple[str, str, str] | None:
    """``(vendor, product, version)`` of an upgrade key, lower-cased as keys are; ``None`` for another key."""
    if not key.startswith("upgrade:") or "@" not in key or "/" not in key:
        return None
    head, version = key[len("upgrade:") :].rsplit("@", 1)
    vendor, product = head.split("/", 1)
    return vendor.strip().casefold(), product.strip().casefold(), version.strip().casefold()


def same_product_key(left: str, right: str) -> bool:
    """Whether two upgrade keys name one fix of one product under two spellings (#2037).

    Same version, and the product named the same once the vendor is set apart:
    ``-/minio`` and ``minio/minio``, ``-/windows``, ``-/microsoft windows`` and
    ``microsoft/windows``. Two known vendors that differ never match; two
    vendor-less names match only when equal (nothing tells their vendor).
    """
    if left == right:
        return True
    a, b = upgrade_key_parts(left), upgrade_key_parts(right)
    if a is None or b is None or a[2] != b[2]:
        return False
    (va, pa, _), (vb, pb, _) = a, b
    if va != "-" and vb != "-" and va != vb:
        return False

    def bare(vendor: str, product: str) -> str:
        if vendor != "-" and product.startswith(vendor + " "):
            return product[len(vendor) + 1 :].strip()
        return product

    def full(vendor: str, product: str) -> str:
        if vendor == "-" or product == vendor or product.startswith(vendor + " "):
            return product
        return f"{vendor} {product}"

    if va == "-" and vb == "-":
        return pa == pb
    return bare(va, pa) == bare(vb, pb) or full(va, pa) == full(vb, pb)


def _alias_owner(key: str, cases: list[CaseSnapshot]) -> CaseSnapshot | None:
    """The open case whose keys name the same fix of the same product under another spelling (#2037)."""
    for case in cases:
        if case.state in OPEN_STATES and any(same_product_key(key, k) for k in case.keys):
            return case
    return None


def _holder_of(key: str, members: list[SourceIssue], cases: list[CaseSnapshot]) -> CaseSnapshot | None:
    """The existing case of the same product that already holds members of an unowned upgrade key.

    The folded target of a product (section 4.2bis) moves when a member with a
    higher fix appears, when the member that set it is patched, or the first
    time a version is declared on an ``@latest`` case. The case that holds
    those members keeps them and takes the new key, so no second case opens.
    """
    prefix = _upgrade_prefix(key)
    if prefix is None:
        return None
    ids = {m.member_id for m in members}
    best: CaseSnapshot | None = None
    best_count = 0
    for case in cases:
        if not any(k.startswith(prefix) for k in case.keys):
            continue
        count = len(ids & set(case.members))
        if count > best_count:
            best, best_count = case, count
    return best


def _of_fix(key: str, case: CaseSnapshot) -> bool:
    """Whether *case* holds *key*, another target of its upgrade product, or another spelling of it (#6726)."""
    prefix = _upgrade_prefix(key)
    return any(k == key or (prefix and k.startswith(prefix)) or same_product_key(key, k) for k in case.keys)


def _running_of_product(key: str, cases: list[CaseSnapshot]) -> tuple[str, ...] | None:
    """The running versions read on an existing case of the same upgrade product as *key*, else ``None``."""
    prefix = _upgrade_prefix(key)
    if prefix is None:
        return None
    for case in cases:
        if case.running_versions and any(k.startswith(prefix) for k in case.keys):
            return case.running_versions
    return None


def plan_recompute(
    cases: Iterable[CaseSnapshot],
    issues: Iterable[SourceIssue],
    closed: Iterable[str] = (),
) -> list[CasePlan]:
    """Merge one user's view into the shared cases; never writes owner, due date or notes.

    *issues* are the open issues that user sees; *closed* the member ids that
    user's source read confirmed closed (the object is readable, the issue is
    no longer open). An open member that is in neither stays as it is: another
    user may see it, so a narrower view never closes or shrinks a case.
    Pinned issues (a manual split or a manual case) stay in their case and are
    taken out of the automatic groups.

    #6726: on a key an accepted case holds, the flaws its acceptance covers go to it and the others to the
    open case of the key, or to a new one through the scope gate, whatever the order of *cases*.
    """
    cases = list(cases)
    issues = list(issues)
    closed_ids = set(closed)
    by_member = {i.member_id: i for i in issues}
    pinned: dict[str, str] = {}
    leaves: dict[str, set[str]] = {}
    for case in cases:
        for member_id in case.pinned_issues:
            issue = by_member.get(member_id)
            if case.accepted is not None and issue is not None and not case.accepted.covers(issue):
                # #6726: a merge brought it: a pin is no acceptance.
                leaves.setdefault(case.id, set()).add(member_id)
            else:
                pinned[member_id] = case.id
    grouping = group_issues(i for i in issues if i.member_id not in pinned)

    key_owner: dict[str, CaseSnapshot] = {}
    for case in cases:
        for key in case.keys:
            key_owner.setdefault(key, case)

    seen_open: dict[str, set[str]] = {case.id: set() for case in cases}
    for issue in issues:
        if issue.member_id in pinned and not issue.not_affected:
            seen_open[pinned[issue.member_id]].add(issue.member_id)

    plans: list[CasePlan] = []
    taken_keys: dict[str, list[str]] = {}
    retarget: dict[str, Remediation] = {}
    for key, members in grouping.groups.items():
        # #6726: an acceptance keeps the flaws it covers; the others go on as if its case did not hold the key.
        accepting = [c for c in cases if c.accepted is not None and _of_fix(key, c)]
        rest: list[SourceIssue] = []
        for member in members:
            holder = next((c for c in accepting if c.accepted is not None and c.accepted.covers(member)), None)
            if holder is None:
                rest.append(member)
            else:
                seen_open[holder.id].add(member.member_id)
            for case in accepting:
                if case.accepted is not None and not case.accepted.covers(member):
                    leaves.setdefault(case.id, set()).add(member.member_id)
        asking = [c for c in cases if c.accepted is None] if rest else cases
        owner = key_owner.get(key)
        if accepting:
            holding = [c for c in asking if key in c.keys]
            owner = next((c for c in holding if c.state in OPEN_STATES), next(iter(holding), None))
        if owner is None:
            owner = _holder_of(key, rest or members, asking)
            if owner is not None:
                key_owner[key] = owner
                taken_keys.setdefault(owner.id, []).append(key)
                retarget[owner.id] = grouping.remediations[key]
        if not rest:
            continue
        members = rest
        if owner is None:
            # The same fix of the same product under another spelling joins its open case (#2037).
            owner = _alias_owner(key, asking)
            if owner is not None:
                key_owner[key] = owner
                taken_keys.setdefault(owner.id, []).append(key)
        if owner is None:
            # #2047: a new upgrade group whose issues are all fixed below every version the product runs (read
            # on a case of the same product) opens no case; the issues fixed below are left out of it.
            running = _running_of_product(key, cases)
            members = [m for m in members if not fixed_below_running(m, running)]
            if not members:
                continue
            plans.append(
                CasePlan(
                    case_id=None,
                    remediation=grouping.remediations[key],
                    add=list(dict.fromkeys(m.member_id for m in members)),
                )
            )
            continue
        seen_open[owner.id].update(m.member_id for m in members)

    for case in cases:
        plan = CasePlan(case_id=case.id, remediation=retarget.get(case.id), add_keys=taken_keys.get(case.id, []))
        plan.leave = sorted(leaves.get(case.id, set()) - seen_open[case.id])
        # #2047: an issue whose known fix is at or below every running version leaves the active issues
        # (kept in history); an unknown fix or an unknown running version keeps it, to validate.
        settled = {
            m for m in seen_open[case.id] if m in by_member and fixed_below_running(by_member[m], case.running_versions)
        }
        for member_id in sorted(seen_open[case.id] - settled):
            if member_id not in case.members:
                plan.add.append(member_id)
            elif not case.members[member_id]:
                plan.reopen.append(member_id)
        plan.settled = sorted(m for m in settled if case.members.get(m))
        plan.resolve = sorted(
            {
                *(
                    m
                    for m, is_open in case.members.items()
                    if is_open and m in closed_ids and m not in seen_open[case.id]
                ),
                *plan.settled,
            }
        )
        after = dict(case.members)
        after.update({m: True for m in plan.add + plan.reopen})
        after.update({m: False for m in plan.resolve})
        any_open = any(after.values())
        # A member this read sees open with no known fixed version keeps the case open, to validate (#2047).
        unknown_fix = any(
            is_open and m in by_member and not (by_member[m].fixed_version or "").strip()
            for m, is_open in after.items()
        )
        if case.fixed_in_inventory and case.id not in retarget and not unknown_fix:
            # No asset is left below the fix: the case resolves (a validation plan still needs its proof)
            # and is never reopened by issues that stay open at source on a version nobody runs.
            if case.state in _RESOLVABLE and not case.validation_plan:
                plan.new_state = "resolved"
                plan.evidence = FIXED_IN_INVENTORY
        elif after and not any_open and case.state in _RESOLVABLE and not case.validation_plan:
            plan.new_state = "resolved"
            plan.evidence = ALL_FIXED_BELOW_RUNNING if plan.settled else CLOSED_AT_SOURCE
        elif any_open and case.state == "resolved":
            if case.decided_closure is None:
                plan.new_state = "new"
                plan.reason = "reopened: issues open again at source"
            elif plan.add or plan.reopen or case.id in retarget:
                # A decided closure reopens only on a changed issue: a new CVE or asset, an issue that closed
                # and came back, or a moved fixed version; the event names the decision it overrides (#1646).
                plan.new_state = "new"
                plan.reason = f"reopened: issues changed since the closure decision ({case.decided_closure})"[:500]
        plans.append(plan)
    return plans


def as_utc(value: datetime | None) -> datetime | None:
    """A datetime given without an offset is read as UTC; an aware one is kept as it is."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def check_owner(state: str, owner_user_id: object | None) -> None:
    """Raise :class:`CaseRuleError` when the case's state cannot stand without an owner."""
    if owner_user_id is not None:
        return
    if state == "accepted_risk":
        raise CaseRuleError("an accepted risk needs an owner")


#: Validation results that prove the exposure gone (or never there).
PASSING_RESULTS = ("passed", "not_exposed")


def latest_validation(validations: Iterable[dict[str, Any]] | None) -> dict[str, Any] | None:
    """The newest validation reference of a case (the list is kept oldest first), ``None`` when none."""
    items = [v for v in (validations or []) if isinstance(v, dict)]
    return items[-1] if items else None


def derived_resolution_kind(validations: Iterable[dict[str, Any]] | None) -> str:
    """The kind of a case resolved with none given (#2675): a resolved case never has none.

    Backed by the newest validation reference only when it passed (``not_exposed`` or
    ``fixed``); otherwise ``closed_by_decision``, never ``not_exposed`` by default.
    """
    newest = latest_validation(validations)
    if not passing(newest):
        return DEFAULT_RESOLUTION_KIND
    return "not_exposed" if (newest or {}).get("result") == "not_exposed" else "fixed"


def passing(validation: dict[str, Any] | None) -> bool:
    """A pass that proves: an entry marked inconclusive (``conclusive`` false, #1458) proves nothing."""
    return (
        validation is not None
        and validation.get("result") in PASSING_RESULTS
        and validation.get("conclusive") is not False
    )


#: The history note written when a scoping close ends a case's validation plan (#4466).
VALIDATION_PLAN_ENDED = "validation plan ended: closed as not relevant (scoping), no re-test owed"


def ends_validation_plan(validation_plan: bool, target: str, resolution_kind: str | None) -> bool:
    """Whether a move to *target* with *resolution_kind* ends the case's validation plan (#4466, pure).

    A ``resolved`` close as ``not_relevant`` says the case is out of scope: no re-test is owed, so the
    plan ends with the close (a history note names it) and a later reopen starts without one.
    """
    return bool(validation_plan) and target == "resolved" and resolution_kind == NOT_RELEVANT


#: The scoping verdict that proves the case's threat applies (``ctem_case_loop.SCOPING_AFFECTED``).
SCOPING_PROVEN_AFFECTED = "proven affected"
#: What an agent does instead of a refused ``not_relevant`` close (#6415).
NOT_RELEVANT_INSTEAD = (
    "Keep the case in analysis with an evidence request for each fact no source could read, or file a scoping "
    "decision for a person (ctem.scoping.not_relevant pinned to wait, or a decision offering accept risk, close "
    "or keep open). A person's accept is applied as accepted_risk with its decision_item_id, never as not relevant"
)


def not_relevant_close_refusal(scoping: Mapping[str, Any] | None) -> str | None:
    """Why the newest scoping holds an agent's ``resolved`` / ``not_relevant`` close (#6415), else ``None``.

    *scoping* is ``{verdict, score, bar, below_bar_settled}`` of the case's newest ``Verdict scoping:`` note
    and its relevance record. Refused when the verdict is ``proven affected``, or when the relevance
    record says the score is not settled below the bar (``below_bar_settled`` false: a fact no source read
    could lift it to the bar). No scoping, or a record without the flag, refuses nothing here: a proven exposure
    still does (``ctem_not_relevant_close``, #6646). What lifts it and what to do instead are the caller's. Pure.
    """
    if not scoping:
        return None
    if scoping.get("verdict") == SCOPING_PROVEN_AFFECTED:
        return "the newest scoping verdict on this case is proven affected: an agent does not close it as not relevant"
    if scoping.get("below_bar_settled") is False:
        figures = ""
        if scoping.get("score") is not None and scoping.get("bar") is not None:
            figures = f" (score {scoping['score']} against a bar of {scoping['bar']})"
        return (
            f"the newest scoping is below the relevance bar but not settled{figures}: a fact no source read "
            "could lift it to the bar, so an agent does not close it as not relevant"
        )
    return None


def check_transition(
    *,
    current: str,
    target: str,
    actor_kind: str,
    owner_user_id: object | None,
    reason: str | None = None,
    evidence: str | None = None,
    accepted_until: datetime | None = None,
    now: datetime,
    no_end_date: bool = False,
    validation_plan: bool = False,
    validations: Iterable[dict[str, Any]] | None = None,
    resolution_kind: str | None = None,
    close_without_retest_answered: bool = False,
    dismissal_answered: bool = False,
    trigger_path: str | None = None,
    acceptance_answered: bool = False,
    not_relevant_held: str | None = None,
    close_held: str = "",
) -> None:
    """Raise :class:`CaseRuleError` when the transition is refused.

    ``actor_kind`` is ``user``, ``agent`` or ``system``. A person who moves a
    case to ``remediating`` takes or names its owner (#1503; the loop moves it
    there on a ticket or a decision without one). A case with a
    validation plan resolves, or goes to ``mitigated_watching``, only when its
    newest validation reference passed (#857): free-text evidence is not proof,
    unless the close was decided otherwise (#1675; *close_without_retest_answered*): a person's own move, the
    newest answer on the case's close when it chose the close (``ctem_close_decision``, #6601: the
    ``ctem.close_without_retest`` card, or ``close_not_exposed`` on another gate, #4636), or, for ``resolved``
    alone, the autonomy level of the fleet that owns the case. *close_held* says why neither did.
    ``resolution_kind`` ``dismissed`` (#2252) is a person's decision: a
    person's own move, or a gate of the case a person answered with the option
    ``reject_and_close`` (*dismissal_answered*); it closes to ``resolved``
    without evidence or re-test, and an agent never dismisses on its own.
    A ``control_decay`` case (*trigger_path*) says the evidence that a control
    works is missing or stale: an agent resolves it only on a passing
    validation reference or an answered ``ctem.close_without_retest``, never
    on a declared control (#2937); ``not_relevant`` (scoping) stays open to it.
    A ``resolved`` close with ``resolution_kind`` ``not_relevant`` is a scoping verdict, not a fix claim
    (#4466): the validation-plan guard does not apply to it (evidence is still required); the plan ends
    with the close (:func:`ends_validation_plan`).
    ``accepted_risk`` is a person's decision (#6001): a person's own move, or an agent applying a gate
    decision of the case a person answered with an accept (*acceptance_answered*), never an agent on its
    own initiative. An agent's ``not_relevant`` close is refused with *not_relevant_held*, the reason
    ``ctem_not_relevant_close.held`` gives (#6415, #6646): the newest scoping is proven affected or not settled
    below the bar, or a check proved the exposure, and no person decided this close; a person's own close stays
    allowed.
    *no_end_date* (#6744): the person said the accepted risk has none; never a default.
    The same answered accept edits the reason and the review date of a case already in
    ``accepted_risk`` (``accepted_risk`` to ``accepted_risk``, #5966); any other move to the current state
    is refused.
    """
    if target not in CASE_STATES:
        raise CaseRuleError(f"unknown state {target!r}")
    if target == current and not (target == "accepted_risk" and acceptance_answered):
        raise CaseRuleError(f"the case is already {target}")
    if resolution_kind is not None and resolution_kind not in RESOLUTION_KINDS:
        raise CaseRuleError(f"unknown resolution kind {resolution_kind!r}")
    reason = (reason or "").strip()
    evidence = (evidence or "").strip()
    accepted_until = as_utc(accepted_until)
    if target == "remediating" and actor_kind == "user" and owner_user_id is None:
        raise CaseRuleError("a person moving a case to remediating names its owner")
    if target == "waiting_decision" and actor_kind == "user" and not reason:
        raise CaseRuleError("waiting for decision needs what the case waits on (the reason)")
    if resolution_kind == DISMISSED:
        if target != "resolved":
            raise CaseRuleError("a dismissed case is resolved: set state resolved with resolution_kind dismissed")
        if actor_kind != "user" and not dismissal_answered:
            raise CaseRuleError(
                f"only a person dismisses a case: a gate of the case answered with the option {CLOSE_OPTION}"
            )
        return
    if target == "resolved" and not evidence:
        raise CaseRuleError("resolving a case needs evidence (a ticket, a change or a validation run)")
    proven = passing(latest_validation(validations))
    decided = actor_kind == "user" or close_without_retest_answered
    held = f"; {close_held}" if close_held else ""
    scoping_close = target == "resolved" and resolution_kind == NOT_RELEVANT
    if scoping_close and actor_kind == "agent" and not_relevant_held:
        raise CaseRuleError(not_relevant_held)
    if (
        target in ("resolved", "mitigated_watching")
        and validation_plan
        and not proven
        and not decided
        and not scoping_close
    ):
        raise CaseRuleError(f"this case has a validation plan: it closes only on a passing validation reference{held}")
    if (
        target == "resolved"
        and actor_kind == "agent"
        and trigger_path == CONTROL_DECAY_PATH
        and resolution_kind != NOT_RELEVANT
        and not proven
        and not decided
    ):
        raise CaseRuleError(
            "a control_decay case resolves only on a passing validation reference of the control (a declared "
            f"or recorded control is not proof it works): run the validation, or file ctem.close_without_retest{held}"
        )
    if target == "mitigated_watching" and not proven and not decided:
        raise CaseRuleError("mitigated, watching needs a passing validation reference of the mitigation")
    if target == "accepted_risk":
        if actor_kind != "user" and not acceptance_answered:
            raise CaseRuleError(ONLY_A_PERSON_ACCEPTS)
        if owner_user_id is None:
            raise CaseRuleError("accepting risk needs an owner")
        if not reason:
            raise CaseRuleError("accepting risk needs a reason")
        if accepted_until is None and not no_end_date:
            raise CaseRuleError("accepting risk needs an expiry date, or a person saying that it has none")
        if accepted_until is not None and accepted_until <= now:
            raise CaseRuleError("the expiry date must be in the future")
    if (
        target in OPEN_STATES
        and current in ("resolved", "accepted_risk", "mitigated_watching")
        and actor_kind == "agent"
        and not reason
    ):
        raise CaseRuleError("reopening a case needs a reason")


def expired_acceptance(state: str, accepted_until: datetime | None, now: datetime) -> bool:
    """True when an accepted risk has expired and the case returns to ``new``."""
    return state == "accepted_risk" and accepted_until is not None and accepted_until <= now


_PRIORITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def default_priority(members: Iterable[SourceIssue]) -> str:
    """The priority without a prioritization policy: KEV or CVSS >= 9 critical, then CVSS and EPSS."""
    best = "low"
    for issue in members:
        cvss = issue.cvss or 0.0
        epss = issue.epss or 0.0
        if issue.kev or cvss >= 9.0:
            level = "critical"
        elif cvss >= 7.0 or epss >= 0.5:
            level = "high"
        elif cvss >= 4.0 or epss >= 0.1:
            level = "medium"
        else:
            level = "low"
        if _PRIORITY_RANK[level] < _PRIORITY_RANK[best]:
            best = level
    return best


def aggregates(members: Iterable[SourceIssue]) -> dict[str, object]:
    """The counts and maxima a case carries for its list row."""
    members = list(members)
    # #2860: an asset is counted by the folded name the case's ``assets`` list uses, so two members
    # spelling one host differently (case, spacing) count it once and the count matches the list.
    assets = {asset_key(a) for m in members for a in m.assets} - {""}
    # #2396: a primary asset is proven when one member reaches it through a recorded link, else inferred.
    proven: set[str] = set()
    reached: set[str] = set()
    for m in members:
        inferred_here = {asset_key(j) for j in m.inferred_primary_assets}
        for j in m.primary_assets:
            if key := asset_key(j):
                reached.add(key)
                if key not in inferred_here:
                    proven.add(key)
    inferred = reached - proven
    cvss = [m.cvss for m in members if m.cvss is not None]
    # #4442: the member giving the highest CVSS names its version and source (the first such member).
    top = max((m for m in members if m.cvss is not None), key=lambda m: m.cvss or 0.0, default=None)
    epss = [m.epss for m in members if m.epss is not None]
    # #5323: the member giving the highest EPSS names its source (the first such member).
    top_epss = max((m for m in members if m.epss is not None), key=lambda m: m.epss or 0.0, default=None)
    # #4362: the highest advisory severity, the case's word when no member carries a numeric score.
    severities = [s for m in members if (s := (m.advisory_severity or "").lower()) in ADVISORY_SEVERITIES]
    seen = [m.first_seen_at for m in members if m.first_seen_at is not None]
    # #2635: a case that matched no asset and no primary asset says what put it in scope instead.
    unmatched = not assets and not proven and not inferred
    opened_on = list(dict.fromkeys(k for m in members for k in m.scope_kinds)) if unmatched else []
    return {
        "issue_count": len(members),
        "asset_count": len(assets),
        "primary_asset_count": len(proven),
        "inferred_primary_asset_count": len(inferred),
        "opened_on": opened_on,
        "kev_count": sum(1 for m in members if m.kev),
        "max_cvss": max(cvss) if cvss else None,
        "max_cvss_version": top.cvss_version if top else None,
        "max_cvss_source": top.cvss_source if top else None,
        "max_epss": max(epss) if epss else None,
        "max_epss_source": top_epss.epss_source if top_epss else None,
        "max_severity": max(severities, key=ADVISORY_SEVERITIES.index) if severities else None,
        # #4362: every member is a development dependency (none runtime or unknown).
        "development_only": bool(members) and all(m.dependency_scope == "development" for m in members),
        "first_seen_at": min(seen) if seen else None,
    }


#: #4362: the advisory severities, lowest first.
ADVISORY_SEVERITIES: tuple[str, ...] = ("low", "medium", "high", "critical")
