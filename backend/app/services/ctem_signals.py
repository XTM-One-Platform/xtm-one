# SPDX-License-Identifier: Apache-2.0

"""CTEM signals (#826): record, list and read the changes in exposure that start the loop.

Three ways in, one rule: the API (``api/v1/ctem_signals.py``), the agent tools
(``builtin_tools/ctem_signals.py``) and the integration listeners
(``services/ctem_signal_listeners.py``) all go through :func:`record_signal`,
idempotent on ``(organization_id, recorded_by, dedupe_key)``: a signal seen
again by the same recorder moves its
``last_seen_at``, counts the sighting and keeps its latest evidence; its state,
decision and case are never touched by a new sighting.

Visibility: the signals of the organization are read whole by an
administrator; anyone else reads the signals recorded for them (their API
calls and their agents' tool calls). A listener's signal (recorded by
``system``) is an administrator's read only. Design: ``dev-docs/ctem-signals.md``.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, and_, case, cast, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.models.ctem_signal import INTAKES, LENSES, SIGNAL_STATES, SUBJECT_KINDS, TRIGGER_PATHS, CtemSignal
from app.services.ctem.core import evidence_scores
from app.services.ctem.signals import listed_assets
from app.services.ctem.signals.case_link import SIGNAL_HELD_CLOSED
from app.services.ctem.signals.rollback import seen_since_rollback

#: Largest page one list answers.
MAX_PAGE = 200
#: The evidence object a signal keeps, serialized, at most.
MAX_EVIDENCE_CHARS = 8000
#: Who records a listener's signal.
SYSTEM_ACTOR = "system"

#: The platform events a signal raises (#1409; registered in ``platform_events.PLATFORM_EVENTS``):
#: its first sighting, and a later change of the scope gate's verdict. A re-sighting raises nothing.
SIGNAL_RECORDED = "ctem_signal.recorded"
SIGNAL_TRIAGED = "ctem_signal.triaged"
SIGNAL_EVENTS: tuple[str, ...] = (SIGNAL_RECORDED, SIGNAL_TRIAGED)
#: The gate verdicts ``ctem_signal.triaged`` reports (``new`` and ``case_opened`` are no verdict).
VERDICTS: tuple[str, ...] = ("confirmed", "to_validate", "watchlist", "discarded")

#: Each path: its label and the lens that usually sees it (a caller may name another).
PATH_CATALOG: dict[str, tuple[str, str]] = {
    "new_vulnerability": ("New vulnerability on a running version", "world"),
    "relevant_threat": ("Relevant new threat or actor", "world"),
    "code_flaw": ("Code or dependency flaw before production", "inside"),
    "proven_exploitable": ("Proven exploitable to a primary asset", "inside"),
    "new_exposure": ("New exposure", "outside"),
    "stale_asset": ("Stale or orphaned asset", "outside"),
    "surface_drift": ("Attack-surface drift", "outside"),
    "mitigation_regression": ("Mitigation regression", "inside"),
    "control_decay": ("Control or evidence decay", "inside"),
    "credential_leak": ("Credential or secret leak", "world"),
    "third_party_event": ("Third-party or sub-processor event", "world"),
    "blind_spot": ("Blind spot or coverage gap", "inside"),
}

#: #4439: a path's label seen through another lens than its usual one. A CVE's world signal (the
#: vulnerability published) and its inside signal (a product family that runs it) share path 1:
#: only the inside one is on a running version. The filter options keep the path's own label.
PATH_LENS_LABELS: dict[tuple[str, str], str] = {
    ("new_vulnerability", "world"): "New vulnerability published",
}


def signal_path_label(path: str, lens: str | None) -> str:
    """The label of a signal's trigger path through its lens (#4439), else the path's catalog label."""
    return PATH_LENS_LABELS.get((path, lens or "")) or PATH_CATALOG.get(path, ("", ""))[0]


def signal_type_label(path: str) -> str:
    """#6237: the Signal type a row or record shows: its path's catalog label, the Signal type filter's label.

    One label per type, whatever the lens (the cell draws the lens icon) and whatever the gate decided: what
    reconcile found is said by the state and its reason ("State and why", the loop trace), never repeated in the
    type (the #4475 suffixes were removed, Sam, 19 Dec 2026), so filtering, grouping and sorting by type agree.
    """
    return PATH_CATALOG.get(path, ("", ""))[0] or path


#: The subject kinds a path takes (#2797); a path absent here takes any kind of SUBJECT_KINDS.
#: Path 2 is a threat (an intrusion set, actor, campaign, malware or a sighted indicator): a CVE
#: on a running product is path 1, where the case reads the fixed version and verifies the exposure.
PATH_SUBJECT_KINDS: dict[str, tuple[str, ...]] = {
    "relevant_threat": ("threat",),
}
#: Where a subject kind a path refuses belongs, named in the refusal (#2797).
PATH_FOR_SUBJECT_KIND: dict[str, str] = {"vulnerability": "new_vulnerability"}


def subject_kind_error(trigger_path: str, subject_kind: str) -> str | None:
    """Why *subject_kind* does not fit *trigger_path*, naming the path it belongs to; None when it fits."""
    allowed = PATH_SUBJECT_KINDS.get(trigger_path)
    if allowed is None or subject_kind in allowed:
        return None
    message = f"trigger_path {trigger_path} takes subject_kind {' or '.join(allowed)}, not {subject_kind}"
    target = PATH_FOR_SUBJECT_KIND.get(subject_kind)
    if target and target != trigger_path:
        message += (
            f": record a {subject_kind} on {target} (a CVE exposure on a running product is"
            f" {target}, name the threat in evidence)"
        )
    return message


#: Product names of the providers a signal or a validation names by key (#1782); any other key reads as written.
PROVIDER_NAMES: dict[str, str] = {
    "openaev": "OpenAEV",
    "opencti": "OpenCTI",
    "opencrq": "OpenCRQ",
    "aikido": "Aikido Security",
    "wiz": "Wiz",
    "defender": "Microsoft Defender XDR",
    "tenable": "Tenable",
    "cloudflare": "Cloudflare",
    "qualys": "Qualys",
    "rapid7": "Rapid7 InsightVM",
    "crowdstrike": "CrowdStrike Falcon",
    "sentinelone": "SentinelOne",
    "runzero": "runZero",
    "okta": "Okta",
    "snyk": "Snyk",
    "prisma_cloud": "Prisma Cloud",
    "entra": "Microsoft Entra ID",
    "securityscorecard": "SecurityScorecard",
    "shodan": "Shodan",
    "censys": "Censys",
    "gti": "Google Threat Intelligence",
    "intune": "Microsoft Intune",
    "manual": "Manual",
}


def provider_names() -> dict[str, str]:
    """:data:`PROVIDER_NAMES`, and the catalog name of each provider read on the CTEM schedule (#6849)."""
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.services.ctem_signal_sources import SCHEDULED_READERS

    catalog: dict[str, Any] = dict(PROVIDER_CATALOG)
    return {p: str(catalog.get(p, {}).get("name") or p) for p in SCHEDULED_READERS} | PROVIDER_NAMES


#: The separator of a source several providers saw in one pass (the attack-surface pass stores
#: ``shodan+censys``, #4013): the stored value is the providers in order, each read on its own.
PROVIDER_SEPARATOR = "+"


def provider_keys(value: str | None) -> list[str]:
    """The providers a stored source names, in order and once each (#4013).

    ``shodan+censys`` reads ``["shodan", "censys"]``; a single key reads as a one-item list; a
    blank value reads ``[]``. Rows written before #4013 hold the joined value and read the same way.
    """
    keys: list[str] = []
    for part in (value or "").split(PROVIDER_SEPARATOR):
        key = part.strip().lower()
        if key and key not in keys:
            keys.append(key)
    return keys


def provider_name(key: str | None) -> str:
    """The name a person reads for a provider key: the product's name when known, else the key.

    A source several providers saw reads each name, comma-separated ("Shodan, Censys", #4013).
    """
    value = (key or "").strip()
    keys, names = provider_keys(value), provider_names()
    if len(keys) > 1:
        return ", ".join(names.get(canonical_provider(k), k) for k in keys)
    return names.get(canonical_provider(value.lower()), value)


def canonical_provider(value: str | None) -> str:
    """#5629: the stored key of a written provider: its signal source key when it names one, else as written.

    A vendor or product form (``microsoft_defender_tvm``, ``ms-defender``, ``mde``, "microsoft defender
    vulnerability management") reads the key of the configured integration (``defender``) through
    :func:`ctem_signal_sources.signal_provider_key`; each provider of a joined source (``shodan+censys``) is
    read on its own; a string naming no source (``manual``, a webhook name) is kept, lower-cased. A form that
    would read as a module (``opencti_feed``) is kept too: the module's own rules key on its exact name. Pure.
    """
    from app.services.ctem_signal_sources import signal_provider_key

    def one(part: str) -> str:
        key = signal_provider_key(part)
        return key if key and (key == part or key not in MODULE_PROVIDERS) else part

    parts = [p.strip().lower() for p in (value or "").split(PROVIDER_SEPARATOR)]
    return PROVIDER_SEPARATOR.join(one(p) for p in parts if p)


#: #5629: the providers whose own rules key on their exact name; a vendor form never becomes one of them.
MODULE_PROVIDERS: frozenset[str] = frozenset({"opencti", "openaev", "opencrq", "xtm_one"})

#: #6238: the sources that are no integration: a person (``manual``), a configured webhook source, XTM One's
#: own passes and agents (``xtm_one``), an uploaded CBOM (``cbom``).
BUILT_IN_SOURCES: frozenset[str] = frozenset({"manual", "webhook", "xtm_one", "cbom"})
#: #6238: the evidence key the free text a source was written as is kept under, when it named no source.
SOURCE_WRITTEN_EVIDENCE = "source_written"
#: #6238: the longest stored source (the column width); a joined source over it is refused, never cut.
SOURCE_MAX_CHARS = 40
_SOURCE_WORDS = re.compile(r"[^a-z0-9]+")


@functools.cache
def signal_source_keys() -> frozenset[str]:
    """#6238: the closed set a signal's ``source_provider`` takes: every signal source and inventory source key.

    The providers of :data:`ctem_signal_sources.PATH_SOURCES`, the endpoint and inventory sources
    (``asset_identity.BUILTIN_SOURCE_CLASSES``: ``intune``, ``tanium``, ``gitlab``...), the providers
    named in :data:`PROVIDER_NAMES` and :data:`BUILT_IN_SOURCES`. Pure.
    """
    from app.services.ctem_signal_sources import PATH_SOURCES
    from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES

    keys = {s.provider for sources in PATH_SOURCES.values() for s in sources}
    return frozenset(keys | set(BUILTIN_SOURCE_CLASSES) | set(PROVIDER_NAMES) | BUILT_IN_SOURCES)


def _one_source_key(part: str, *, cut: bool = False) -> str:
    """The source key one written provider stands for, ``""`` when none (#6238, pure).

    The key itself, a vendor or product form of a signal source (:func:`signal_provider_key`), else the
    longest run of its words that spells a key ("Microsoft Intune" gives ``intune``, "xtm one" gives
    ``xtm_one``). *cut*: the last word may be the start of a key's word (a value stored cut at 40
    characters, "microsoft intun"), read by the upgrade repair only.
    """
    from app.services.ctem_signal_sources import signal_provider_key

    keys = signal_source_keys()
    if part in keys:
        return part
    key = signal_provider_key(part)
    if key in keys:
        return key
    words = [w for w in _SOURCE_WORDS.split(part.lower()) if w]
    for size in range(len(words), 0, -1):
        for start in range(len(words) - size + 1):
            run = words[start : start + size]
            for candidate in ("_".join(run), "".join(run)):
                if candidate in keys:
                    return candidate
    if cut and words and len(words[-1]) >= 4:
        stem = words[-1]
        found = sorted(k for k in keys if any(w.startswith(stem) for w in k.split("_")) or k.startswith(stem))
        if len(found) == 1:
            return found[0]
    return ""


def signal_source_key(value: str | None, *, cut: bool = False) -> str:
    """#6238: the stored source of a written provider, ``""`` when one of its parts names no source (pure).

    Each provider of a joined source (``shodan+censys``) is read on its own and every one must name a
    key of :func:`signal_source_keys`. Never a free text: an agent names the integration whose data it
    read, else ``xtm_one``; who recorded it goes to the evidence.
    """
    found: list[str] = []
    for part in (p.strip().lower() for p in (value or "").split(PROVIDER_SEPARATOR)):
        if not part:
            continue
        key = _one_source_key(part, cut=cut)
        if not key:
            return ""
        if key not in found:
            found.append(key)
    return PROVIDER_SEPARATOR.join(found)


def agent_source(value: object) -> tuple[str, str | None]:
    """#6238: the source an AGENT's signal is stored under, and the text it wrote when that named no source.

    An agent names the integration whose data it read (``defender``, "Microsoft Intune" gives ``intune``);
    anything else (its own name, a run id, "read by ...", a CVE) is XTM One's own reasoning: ``xtm_one``,
    the written text returned so it is kept in the evidence (:data:`SOURCE_WRITTEN_EVIDENCE`). A source
    over the column width keeps its first providers. Only the agent tools call it: an API or webhook
    caller keeps its free-text source as written. Pure.
    """
    full = " ".join(str(value or "").split()).lower()
    if not full:
        return "", None
    key = signal_source_key(full)
    if key and len(key) <= SOURCE_MAX_CHARS:
        return key, (None if key == full else full[:300])
    if key:
        kept: list[str] = []
        for part in key.split(PROVIDER_SEPARATOR):
            if len(PROVIDER_SEPARATOR.join([*kept, part])) > SOURCE_MAX_CHARS:
                break
            kept.append(part)
        return PROVIDER_SEPARATOR.join(kept), full[:300]
    return "xtm_one", full[:300]


def agent_signal(inp: SignalInput) -> SignalInput:
    """#6238: *inp* as an agent tool records it: :func:`agent_source` for the source, its text in evidence.

    The dedupe key is the one the written form gave before (unless the caller set one), so a signal an
    agent records again after the change moves ``last_seen_at`` on the same row, never adds a second.
    """
    source, written = agent_source(inp.source_provider)
    if not written:
        return replace(inp, source_provider=source)
    evidence = dict(inp.evidence or {})
    evidence.setdefault(SOURCE_WRITTEN_EVIDENCE, written)
    key = inp.dedupe_key
    if not key:
        try:
            key = normalize(inp).dedupe_key
        except SignalError:
            key = None
    return replace(inp, source_provider=source, evidence=evidence, dedupe_key=key)


def provider_condition(providers: list[str] | tuple[str, ...]) -> Any:
    """The signals any of *providers* saw, alone or with others (#4013).

    A filter on ``censys`` keeps ``censys`` and the joined sources that name it (``shodan+censys``,
    ``censys+gti``); the value given whole matches too, so a joined value picked before the fix
    still finds its rows.
    """
    conditions: list[Any] = []
    for wanted in dict.fromkeys(p.strip().lower() for p in providers if p and p.strip()):
        conditions.append(CtemSignal.source_provider == wanted)
        if PROVIDER_SEPARATOR in wanted:
            continue
        escaped = wanted.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sep = PROVIDER_SEPARATOR
        for pattern in (f"{escaped}{sep}%", f"%{sep}{escaped}", f"%{sep}{escaped}{sep}%"):
            conditions.append(CtemSignal.source_provider.like(pattern, escape="\\"))
    return or_(*conditions) if conditions else CtemSignal.source_provider.is_(None)


def stored_provider_keys(value: str | None) -> list[str]:
    """#5629: the canonical keys of a stored source, in order and once each (UX round 1 B1 of #5638).

    A row written before #5629 holds the provider as an agent wrote it (``microsoft_defender_tvm``); it
    reads as the key of its configured integration (``defender``), so the Source facet lists one option
    per integration. A joined source reads each provider on its own (#4013).
    """
    keys: list[str] = []
    for part in provider_keys(value) or ([str(value)] if value else []):
        key = canonical_provider(part) or part
        if key not in signal_source_keys():
            # #6238: one Source option per integration: "microsoft intune" and a value stored cut at 40
            # characters ("microsoft intun") read intune. A free text naming no integration reads as written,
            # and a module form (opencti_feed) stays apart, its rules key on its exact name.
            named = signal_source_key(part, cut=True)
            if named and named not in MODULE_PROVIDERS:
                key = named
        if key not in keys:
            keys.append(key)
    return keys


def joined_source(stored: str | None, seen: str | None) -> str:
    """#6855: the stored source of a signal once the providers of *seen* saw it too. Pure.

    The stored providers first, each once; a placeholder naming no source (``attack_surface``) gives way to a
    provider that does. A provider that would not fit the column is left out whole, never cut.
    """
    keys = provider_keys(f"{stored or ''}{PROVIDER_SEPARATOR}{seen or ''}")
    known = signal_source_keys()
    out = ""
    for key in [k for k in keys if k in known] or keys:
        longer = f"{out}{PROVIDER_SEPARATOR}{key}" if out else key
        if len(longer) <= SOURCE_MAX_CHARS:
            out = longer
    return out


async def _provider_forms(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None, providers: list[str]
) -> list[str]:
    """#5629: *providers* plus every stored source value that names one of them under another spelling.

    A filter on ``defender`` keeps the rows stored before #5629 as ``microsoft_defender_tvm`` or
    "microsoft defender vuln management" (UX round 1 B1 of #5638): the distinct stored values of the
    reader's signals are read once and kept when one of their canonical keys is wanted. No backfill.
    """
    if not providers:
        return []
    wanted = {canonical_provider(p) or p.strip().lower() for p in providers}
    statement = _visible(
        select(CtemSignal.source_provider).distinct(), organization_id=organization_id, recorded_by=recorded_by
    )
    forms = list(providers)
    for (value,) in (await db.execute(statement)).all():
        if value and value not in forms and wanted.intersection(stored_provider_keys(str(value))):
            forms.append(str(value))
    return forms


class SignalError(ValueError):
    """A signal refused before anything is written; the message says which field and why."""


#: The machine code of a refusal while intake is briefly paused (#2820): retry after ``INTAKE_RETRY_AFTER_SECONDS``.
INTAKE_BUSY_CODE = "intake_busy"
#: How long a refused caller waits before it records again (#2820).
INTAKE_RETRY_AFTER_SECONDS = 60
#: What a source or an agent is answered while intake is paused (#2528). Neutral on purpose (#2820): an agent
#: copies it into a case note, so it never names the administrator operation behind it.
INTAKE_PAUSED_DETAIL = (
    f"Signal intake is busy; nothing was recorded. Retry in {INTAKE_RETRY_AFTER_SECONDS} seconds "
    f"(code {INTAKE_BUSY_CODE})."
)
#: The same refusal when the signal was kept (#2821): the platform records it once intake reopens, no retry needed.
INTAKE_KEPT_DETAIL = (
    f"Signal intake is busy; the signal is kept and recorded automatically once intake reopens, "
    f"usually within {INTAKE_RETRY_AFTER_SECONDS} seconds: do not retry it (code {INTAKE_BUSY_CODE})."
)


class SignalPremiseRefusedError(SignalError):
    """#4803: a ``blind_spot`` signal whose premise does not hold (the device is offline, not uncovered).

    A verdict, not a failure (#6375): a side finding refused with it is never retried by the close guard.
    """


class SignalCoverageRefusedError(SignalError):
    """#6413: a PIR desk hits triage verdict claiming every row while rows of the rule were never reviewed.

    A verdict over a sample is recorded partial (``verdict_scope`` partial) or the rest is reviewed first.
    """


#: #6413: the suffix of a PIR desk triage signal's dedupe key, after ``pir-desk:hits:`` and the rule's id.
PIR_DESK_TRIAGE_SUFFIX = ":triage"
#: #6413: the hits dedupe key prefix (``ctem_scope_gate.PIR_DESK_HITS_PREFIX``), kept here to avoid an import cycle.
_PIR_DESK_HITS_PREFIX = "pir-desk:hits:"
#: #6413: the evidence value of a triage verdict that covers only the rows reviewed.
PARTIAL_VERDICT_SCOPE = "partial"


def _row_count(value: object) -> int | None:
    """A non-negative whole count read from evidence (an int or a string of digits), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _rows_not_reviewed(evidence: object) -> tuple[int | None, int | None, int | None]:
    """``(rows_total, rows_reviewed, rows_not_reviewed)`` a hits or triage evidence names, each None when absent."""
    if not isinstance(evidence, dict):
        return None, None, None
    total = _row_count(evidence.get("rows_total"))
    if total is None:
        total = _row_count(evidence.get("row_count"))
    reviewed = _row_count(evidence.get("rows_reviewed"))
    missing = _row_count(evidence.get("rows_not_reviewed"))
    if missing is None and total is not None and reviewed is not None:
        missing = max(total - reviewed, 0)
    return total, reviewed, missing


def pir_desk_triage_rule_key(dedupe_key: object) -> str | None:
    """#6413: the hits dedupe key a PIR desk triage key belongs to (its ``:triage`` suffix dropped), else None."""
    key = str(dedupe_key or "").strip()
    if not key.startswith(_PIR_DESK_HITS_PREFIX) or not key.endswith(PIR_DESK_TRIAGE_SUFFIX):
        return None
    rule = key[: -len(PIR_DESK_TRIAGE_SUFFIX)]
    return rule if len(rule) > len(_PIR_DESK_HITS_PREFIX) else None


def triage_coverage_refusal(triage_evidence: object, hits_evidence: object) -> str | None:
    """#6413: why a PIR desk triage verdict may not be recorded as written, else None (pure).

    A verdict covers only the rows reviewed: when the triage or the rule's hits signal names rows not
    reviewed, the triage must say ``verdict_scope`` partial; a full verdict over a sample is refused with
    the counts. A fully reviewed result, or one that names no counts, records as before.
    """
    triage = triage_evidence if isinstance(triage_evidence, dict) else {}
    if str(triage.get("verdict_scope") or "").strip().lower() == PARTIAL_VERDICT_SCOPE:
        return None
    total, reviewed, missing = _rows_not_reviewed(triage)
    if not missing:
        # The triage names no rows left: the rule's hits signal decides, unless the triage reviewed them all.
        hits_total, hits_reviewed, hits_missing = _rows_not_reviewed(hits_evidence)
        if not hits_missing or (reviewed is not None and hits_total is not None and reviewed >= hits_total):
            return None
        total, reviewed, missing = hits_total, hits_reviewed, hits_missing
    counted = f"{reviewed} of {total} rows reviewed, " if reviewed is not None and total is not None else ""
    return (
        f"a triage verdict covers only the rows reviewed (#6413): {counted}{missing} rows not reviewed. "
        "Review the rest first (next page, or a narrower or aggregated query), or record this verdict with "
        f"verdict_scope {PARTIAL_VERDICT_SCOPE}, rows_reviewed, rows_total and rows_not_reviewed, and open "
        "the rule's hits item for the rows left."
    )


class SignalIntakePausedError(SignalError):
    """Intake is briefly paused (#2528, the destructive step of a purge): nothing is recorded, retry later.

    ``code`` and ``retry_after`` are the machine-readable part (#2820).
    """

    code = INTAKE_BUSY_CODE
    retry_after = INTAKE_RETRY_AFTER_SECONDS

    def __init__(self, detail: str = INTAKE_PAUSED_DETAIL, *, kept: bool = False) -> None:
        super().__init__(INTAKE_KEPT_DETAIL if kept else detail)
        #: True when the signal was kept for the replay at resume (#2821): the caller files nothing.
        self.kept = kept


@dataclass(frozen=True)
class SignalInput:
    """One change in exposure, as a caller describes it."""

    trigger_path: str
    source_provider: str
    subject_kind: str
    subject_ref: str
    lens: str = ""
    source_external_id: str | None = None
    subject_label: str | None = None
    observed_at: datetime | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str | None = None
    #: #6416: the key this sighting had before the finding discriminator (``None`` when the same): a signal
    #: recorded under it for the same finding is met there, never doubled.
    legacy_dedupe_key: str | None = None
    #: #6739: the evidence names every device the source has for this finding, so one it leaves out is gone. Only the
    #: reader of a finding the source keeps under an id of its own sets it; any other sighting takes no device away.
    whole_device_list: bool = False
    #: #6855: several providers can see this one finding, in one pass or in different ones, so a later sighting adds its
    #: provider to the stored source (:func:`joined_source`). Any other re-sighting leaves the stored source as it is.
    joins_sources: bool = False


def _clean(value: object, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


#: A CVE id anywhere in a text (#5572), apart from the whole-id check ``_CVE_ID`` below.
_CVE_IN_TEXT = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
#: The evidence keys a signal names its CVEs under (``ctem_case_loop.signal_cves`` reads the same).
CVE_EVIDENCE_KEYS: tuple[str, ...] = ("cve", "cve_id", "cves")


def evidence_cves(evidence: Any) -> list[str]:
    """Every distinct CVE id the evidence names under its CVE keys, upper case, in order (#5572, pure)."""
    if not isinstance(evidence, dict):
        return []
    values: list[object] = []
    for name in CVE_EVIDENCE_KEYS:
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    found = [m.group(0).upper() for v in values if isinstance(v, str) for m in _CVE_IN_TEXT.finditer(v)]
    return list(dict.fromkeys(found))


#: #6416: an ATT&CK technique id (``T1555``, ``T1555.001``) in a finding's evidence.
_TECHNIQUE_IN_TEXT = re.compile(r"\bT1\d{3}(?:\.\d{3})?\b", re.IGNORECASE)
#: #6416: the evidence keys a finding names its ATT&CK techniques under.
TECHNIQUE_EVIDENCE_KEYS: tuple[str, ...] = (
    "technique",
    "techniques",
    "technique_id",
    "technique_ids",
    "attack_technique",
    "attack_techniques",
    "mitre_technique",
    "mitre_techniques",
)
#: #6416: the evidence keys that say what was found (a title, never the whole summary).
FINDING_TITLE_KEYS: tuple[str, ...] = ("title", "what", "finding")
#: #6416: the evidence key of a finding's prose summary (technique ids are read from it too).
SUMMARY_EVIDENCE = "summary"


#: #6543: the evidence key that marks a member signal recorded from a control reading (one device, one control).
CONTROL_MEMBER_EVIDENCE = "member_of_control_reading"

#: #6416: the subject kinds and trigger paths that already say what was found (a CVE, a threat, a stale asset):
#: a label there names or describes the subject, never a second finding on it.
SELF_NAMED_SUBJECT_KINDS: frozenset[str] = frozenset({"vulnerability", "threat"})
SELF_NAMED_PATHS: frozenset[str] = frozenset({"stale_asset"})


def _self_named(inp: SignalInput) -> bool:
    """#6416: whether the source object, the CVEs, the subject kind or the path already identify the finding. Pure."""
    return bool(
        inp.source_external_id
        or inp.subject_kind in SELF_NAMED_SUBJECT_KINDS
        or inp.trigger_path in SELF_NAMED_PATHS
        or evidence_cves(inp.evidence)
    )


def label_finding(inp: SignalInput, label: str | None) -> str:
    """#6416: *label* when it says what was found on the subject of *inp*, else ``""``. Pure.

    ``""`` when something else already identifies the finding (:func:`_self_named`), and when the label only
    repeats the subject's reference (a display name is no finding).
    """
    if _self_named(inp):
        return ""
    text = _same_text(label)
    return "" if not text or text in _same_text(inp.subject_ref) else str(label)


def finding_discriminator(evidence: Any, label: str = "") -> str:
    """#6416: what a sighting found, as a short key part; ``""`` when it says nothing that identifies it. Pure.

    The ATT&CK technique ids the evidence names (under :data:`TECHNIQUE_EVIDENCE_KEYS`, its title or its
    summary), sorted, ``+`` joined, lower case; else ``f`` and the first 12 hex digits of the SHA-256 of
    its normalised title (:data:`FINDING_TITLE_KEYS`), else of *label* (a claimed finding's subject label,
    :func:`label_finding`). Never the whole summary: a reworded summary of the same finding keeps its key.
    """
    if not isinstance(evidence, dict):
        evidence = {}
    values: list[object] = []
    for name in (*TECHNIQUE_EVIDENCE_KEYS, *FINDING_TITLE_KEYS, SUMMARY_EVIDENCE):
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    ids = sorted({m.group(0).upper() for v in values if isinstance(v, str) for m in _TECHNIQUE_IN_TEXT.finditer(v)})
    if ids:
        return "+".join(ids).lower()
    title = _same_text(_finding_title(evidence) or label)
    return "f" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:12] if title else ""


def control_finding(trigger_path: str, evidence: Any) -> str:
    """#6543: the control a ``control_decay`` evidence names, as its case key without the kind; ``""`` for none. Pure.

    Read as the case loop keys the control's case (``ctem_case_loop.control_fix_of``), so a signal and its
    case always name the same control: ``control/scid-5091``, ``control/sensor-health-inactive``, ``fix/...``.
    """
    from types import SimpleNamespace

    from app.services.ctem_case_loop import control_fix_of

    fix = control_fix_of(SimpleNamespace(trigger_path=trigger_path, evidence=evidence))
    return fix.key.partition(":")[2] if fix is not None else ""


def control_member_finding(trigger_path: str, evidence: Any) -> str:
    """#6543: :func:`control_finding` for a member signal of a control reading, ``""`` for any other signal. Pure."""
    if not isinstance(evidence, dict) or evidence.get(CONTROL_MEMBER_EVIDENCE) is not True:
        return ""
    return control_finding(trigger_path, evidence)


def control_member_key(subject: str, control: str) -> str:
    """#6543: the dedupe key of the member signal of *subject* (a device) for *control* (:func:`control_finding`). Pure.

    The control is always part of it, so a device failing two controls is two signals, one per case.
    """
    return default_dedupe_key("control_decay", "", None, "asset", " ".join(subject.split())[:300], (), control)


def _finding_title(evidence: dict[str, Any]) -> str:
    """#6416: the first title the evidence carries under :data:`FINDING_TITLE_KEYS`, else ``""``. Pure."""
    titles = (evidence.get(name) for name in FINDING_TITLE_KEYS)
    return next((t for t in titles if isinstance(t, str) and t.strip()), "")


def default_dedupe_key(
    trigger_path: str,
    provider: str,
    external_id: str | None,
    kind: str,
    ref: str,
    cves: list[str] | tuple[str, ...] = (),
    finding: str = "",
) -> str:
    """The same change seen again: one path, one source object (else one subject, and its CVEs).

    #5572: a subject key (no source object id) ends with the CVEs the sighting names that its
    reference does not already hold (sorted, ``+`` joined), so one device seen for CVE X then CVE Y
    is two signals; a sighting naming no CVE keeps the key it always had.

    #6416: a subject key naming no CVE ends with *finding* (:func:`finding_discriminator`) when the
    sighting carries one, so a credential dump and a blocked destination on one asset are two signals;
    a sighting that carries none keeps the key it always had.
    """
    tail = f"{provider}:{external_id}" if external_id else f"{kind}:{ref.lower()}"
    extra = sorted({c.upper() for c in cves if c and c.upper() not in ref.upper()}) if not external_id else []
    if extra:
        tail = f"{tail}:{'+'.join(extra).lower()}"
    elif finding and not external_id:
        tail = f"{tail}:{finding.lower()}"
    key = f"{trigger_path}:{tail}"
    if len(key) <= 200:
        return key
    return f"{trigger_path}:sha256:{hashlib.sha256(tail.encode('utf-8')).hexdigest()}"


#: Evidence keys that may hold a credential or secret value (CTEM-29): never stored as given.
SECRET_KEYS: frozenset[str] = frozenset(
    {"password", "secret", "token", "api_key", "apikey", "private_key", "credential", "credentials", "hash"}
)


def fingerprint(value: object) -> str:
    """The SHA-256 fingerprint a secret is kept as, enough to see the same secret twice."""
    return "sha256:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def mask_secrets(evidence: dict[str, Any]) -> dict[str, Any]:
    """*evidence* with every secret value replaced by its fingerprint, at any depth."""

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                if str(key).lower() in SECRET_KEYS and item not in (None, "") and not isinstance(item, dict | list):
                    out[f"{key}_fingerprint"] = fingerprint(item)
                else:
                    out[key] = walk(item)
            return out
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    masked: dict[str, Any] = walk(evidence)
    return masked


def normalize(inp: SignalInput, *, claimed: bool = False) -> SignalInput:
    """The input checked and trimmed, its lens and dedupe key filled; :class:`SignalError` otherwise.

    #6416: with *claimed* (an agent's or a person's claim, never a listener's delivery) the subject label says
    what was found when the evidence names no technique and no title (:func:`label_finding`).
    """
    if inp.trigger_path not in PATH_CATALOG:
        raise SignalError(f"trigger_path must be one of: {', '.join(TRIGGER_PATHS)}")
    lens = inp.lens or PATH_CATALOG[inp.trigger_path][1]
    if lens not in LENSES:
        raise SignalError(f"lens must be one of: {', '.join(LENSES)}")
    if inp.subject_kind not in SUBJECT_KINDS:
        raise SignalError(f"subject_kind must be one of: {', '.join(SUBJECT_KINDS)}")
    mismatch = subject_kind_error(inp.trigger_path, inp.subject_kind)
    if mismatch:
        raise SignalError(mismatch)
    written = _clean(inp.source_provider, 40).lower()
    # #5629: stored under the integration's key, so every reader draws its name and logo; the dedupe key
    # keeps the written form, so a source seen again under its old spelling is never counted twice.
    provider = canonical_provider(written)[:40]
    if not provider:
        raise SignalError("source_provider is required (the product or integration that saw it, or 'manual')")
    ref = _clean(inp.subject_ref, 300)
    if not ref:
        raise SignalError("subject_ref is required (hostname, IP, URL, CPE, CVE id, account, organization...)")
    from app.services.ctem_signal_sources import signal_provider_named_as_inventory_gap

    named = signal_provider_named_as_inventory_gap(inp.trigger_path, ref)
    if named:
        # #4815: a source bound as a signal provider is no inventory source: what it sees and the
        # inventory lacks is no blind spot, and the case it would open could only ask for a Settings change.
        raise SignalError(
            f"blind_spot refused: {named} is a signal source, not an inventory source; software or devices it "
            "sees that the inventory lacks are no coverage gap. Record the finding on its own path (cite related "
            "cases as related_case text)"
        )
    external_id = _clean(inp.source_external_id, 300) or None
    evidence = dict(inp.evidence or {})
    if inp.trigger_path == "credential_leak":
        # CTEM-29: a leak signal keeps a fingerprint and the source link, never the secret.
        evidence = mask_secrets(evidence)
    if len(repr(evidence)) > MAX_EVIDENCE_CHARS:
        raise SignalError(f"evidence is larger than {MAX_EVIDENCE_CHARS} characters: keep the facts and a link")
    observed = inp.observed_at
    if observed is not None and observed.tzinfo is None:
        observed = observed.replace(tzinfo=UTC)
    cves = evidence_cves(evidence)
    subject_label = _clean(inp.subject_label, 300) or None
    said = label_finding(replace(inp, subject_ref=ref, evidence=evidence), subject_label) if claimed else ""
    default = default_dedupe_key(
        inp.trigger_path, written, external_id, inp.subject_kind, ref, cves, finding_discriminator(evidence, said)
    )
    key = _clean(inp.dedupe_key, 200) or default
    # #6416: the key of the same sighting before the finding discriminator, when it differs.
    legacy = _clean(inp.legacy_dedupe_key, 200) or None
    if legacy is None and key == default:
        before = default_dedupe_key(inp.trigger_path, written, external_id, inp.subject_kind, ref, cves)
        legacy = before if before != key else None
    return SignalInput(
        trigger_path=inp.trigger_path,
        source_provider=provider,
        subject_kind=inp.subject_kind,
        subject_ref=ref,
        lens=lens,
        source_external_id=external_id,
        subject_label=subject_label,
        observed_at=observed,
        evidence=evidence,
        dedupe_key=key,
        legacy_dedupe_key=legacy if legacy != key else None,
        whole_device_list=inp.whole_device_list,
        joins_sources=inp.joins_sources,
    )


#: The evidence keys a sighting never takes away from the stored signal (#2543): the PIR matches,
#: the relevance floor and the set of sources that saw it. Every other key is the latest sighting's.
PIR_EVIDENCE = "pir"
PIR_FLOOR_EVIDENCE = "pir_floor_met"
SOURCES_EVIDENCE = "xtm_sources"
#: The integration a listener delivery came on (#3040), stamped by the recording point; every integration that saw
#: the signal is kept in ``xtm_integrations``, so two integrations covering one organization stay one signal.
INTEGRATION_EVIDENCE = "xtm_integration_id"
INTEGRATIONS_EVIDENCE = "xtm_integrations"
#: #3193: set on a signal the purge resync replayed from a listener source; the next live delivery drops it.
REPLAY_EVIDENCE = "xtm_replay"
#: #3162: the software versions OpenCTI related to the signal's CVE (one ``has`` relationship each), merged
#: across sightings: the first :data:`SOFTWARE_VERSIONS_KEPT` kept, ``software_versions_total`` counting all.
SOFTWARE_VERSIONS_EVIDENCE = "software_versions"
SOFTWARE_VERSIONS_TOTAL_EVIDENCE = "software_versions_total"
SOFTWARE_VERSIONS_KEPT = 50
#: #6301: the products (``software``) that delivered a relationship signal's CVE, merged across sightings (one
#: signal per CVE), ``software_total`` counting all. The scope gate decides a relationship signal on this list
#: alone (#6309), so the bound is a row-size guard far above any advisory (127 families on the motivating CVE),
#: never a working cap: a product past it would be left out of scope.
SOFTWARE_PRODUCTS_EVIDENCE = "software"
SOFTWARE_PRODUCTS_TOTAL_EVIDENCE = "software_total"
SOFTWARE_PRODUCTS_KEPT = 2000


def _pir_score(entry: Any) -> float:
    score = entry.get("score_at_delivery") if isinstance(entry, dict) else None
    return float(score) if isinstance(score, int | float) and not isinstance(score, bool) else float("-inf")


def _merge_pirs(stored: Any, incoming: Any) -> list[Any]:
    """The PIR matches of both sightings, one per PIR id, the highest ``score_at_delivery`` kept."""
    merged: dict[str, Any] = {}
    loose: list[Any] = []
    for entry in [*(stored if isinstance(stored, list) else []), *(incoming if isinstance(incoming, list) else [])]:
        pir_id = entry.get("pir_id") if isinstance(entry, dict) else None
        if not pir_id:
            if entry not in loose:
                loose.append(entry)
            continue
        kept = merged.get(str(pir_id))
        if kept is None or _pir_score(entry) >= _pir_score(kept):
            merged[str(pir_id)] = entry
    return [*merged.values(), *loose]


def _seen_values(before: dict[str, Any], incoming: dict[str, Any], many: str, one: str) -> list[str]:
    """Every distinct value of *many* (a list) and *one* (a scalar) in the stored then the incoming evidence. Pure."""
    out: list[str] = []
    for value in (*(before.get(many) or []), before.get(one), *(incoming.get(many) or []), incoming.get(one)):
        if isinstance(value, str) and value and value not in out:
            out.append(value)
    return out


def _merge_versions(before: dict[str, Any], incoming: dict[str, Any], merged: dict[str, Any]) -> None:
    """#3162: the software versions of both sightings into *merged*, capped, with their running total.

    The total counts the distinct versions the kept list saw plus every version past the cap a sighting
    brought (a version past the cap seen twice counts twice: the total is a floor of the deliveries).
    #4888: a sighting the signal inbox folded from many deliveries carries its own total: the deliveries
    past its kept versions count too, so 5,000 folded deliveries read 5,000, never the 50 versions kept.
    """
    kept: list[str] = []
    for value in (*(before.get(SOFTWARE_VERSIONS_EVIDENCE) or []), *(incoming.get(SOFTWARE_VERSIONS_EVIDENCE) or [])):
        if isinstance(value, str) and value and value not in kept:
            kept.append(value)
    stored_total = before.get(SOFTWARE_VERSIONS_TOTAL_EVIDENCE)
    stored_total = stored_total if isinstance(stored_total, int) and not isinstance(stored_total, bool) else 0
    stored_kept = [v for v in before.get(SOFTWARE_VERSIONS_EVIDENCE) or [] if isinstance(v, str) and v]
    added = [
        v for v in incoming.get(SOFTWARE_VERSIONS_EVIDENCE) or [] if isinstance(v, str) and v and v not in stored_kept
    ]
    incoming_kept = [v for v in incoming.get(SOFTWARE_VERSIONS_EVIDENCE) or [] if isinstance(v, str) and v]
    incoming_total = incoming.get(SOFTWARE_VERSIONS_TOTAL_EVIDENCE)
    incoming_total = incoming_total if isinstance(incoming_total, int) and not isinstance(incoming_total, bool) else 0
    beyond = max(0, incoming_total - len(incoming_kept))
    merged[SOFTWARE_VERSIONS_EVIDENCE] = kept[:SOFTWARE_VERSIONS_KEPT]
    merged[SOFTWARE_VERSIONS_TOTAL_EVIDENCE] = max(stored_total, len(stored_kept)) + len(added) + beyond


def _is_relationship(evidence: dict[str, Any]) -> bool:
    return str(evidence.get("stix_type") or "").startswith("relationship:")


def _merge_products(before: dict[str, Any], incoming: dict[str, Any], merged: dict[str, Any]) -> None:
    """#6301: the products of both sightings of a relationship signal into *merged*, capped, with their total.

    One signal per CVE: every product that delivered it stays in ``software`` (stored first, distinct), so
    the scope gate decides on all of them, never on the latest one alone. The total counts the distinct
    products the kept list saw plus every product past the cap a sighting brought (a floor, as the versions).
    """

    def _names(evidence: dict[str, Any]) -> list[str]:
        values = evidence.get(SOFTWARE_PRODUCTS_EVIDENCE)
        return [v for v in values if isinstance(v, str) and v] if isinstance(values, list) else []

    stored_kept = _names(before)
    if not stored_kept and not _names(incoming):
        return
    # Distinct regardless of case: a release named as its own family keeps OpenCTI's spelling.
    seen = {v.lower() for v in stored_kept}
    kept = list(stored_kept)
    added: list[str] = []
    for value in _names(incoming):
        if value.lower() not in seen:
            seen.add(value.lower())
            kept.append(value)
            added.append(value)
    stored_total = before.get(SOFTWARE_PRODUCTS_TOTAL_EVIDENCE)
    stored_total = stored_total if isinstance(stored_total, int) and not isinstance(stored_total, bool) else 0
    merged[SOFTWARE_PRODUCTS_EVIDENCE] = kept[:SOFTWARE_PRODUCTS_KEPT]
    merged[SOFTWARE_PRODUCTS_TOTAL_EVIDENCE] = max(stored_total, len(stored_kept)) + len(added)


#: #4282: the evidence keys the scope gate reads: a sighting that changes one of them is decided again.
GATE_EVIDENCE_KEYS: tuple[str, ...] = (
    *evidence_scores.CVSS_KEYS,
    *evidence_scores.EPSS_KEYS,
    *evidence_scores.KEV_KEYS,
    "cpe",
    "software",
    "fixed_version",
    "fixed_versions",
    "remediates",
)


def gate_fields_changed(stored: dict[str, Any] | None, incoming: dict[str, Any]) -> bool:
    """#4282: whether a sighting brings a value of a field the gate reads that differs from the stored one. Pure.

    A key the sighting does not carry changes nothing (a partial update never reads as a change).
    """
    before = stored or {}
    return any(key in incoming and incoming[key] != before.get(key) for key in GATE_EVIDENCE_KEYS)


#: #6416: the later summaries of a claimed finding, after the first one ``summary`` keeps.
LATER_SUMMARIES_EVIDENCE = "later_summaries"
#: #6416: how many later summaries the evidence keeps (the newest), and the length of each.
LATER_SUMMARIES_KEPT = 5
LATER_SUMMARY_CHARS = 500


def _same_text(value: object) -> str:
    return " ".join(str(value or "").lower().split())


def new_summary(stored: dict[str, Any] | None, incoming: dict[str, Any]) -> str | None:
    """#6416: the summary a sighting brings that the stored evidence never held, else ``None``. Pure.

    Compared without case or spacing against the stored ``summary`` and its :data:`LATER_SUMMARIES_EVIDENCE`;
    ``None`` when either side has no summary (a first summary is no change of evidence).
    """
    before = stored or {}
    first = before.get(SUMMARY_EVIDENCE)
    fresh = incoming.get(SUMMARY_EVIDENCE)
    if not isinstance(first, str) or not first.strip() or not isinstance(fresh, str) or not fresh.strip():
        return None
    later = before.get(LATER_SUMMARIES_EVIDENCE)
    seen = {_same_text(first), *(_same_text(s) for s in (later if isinstance(later, list) else []))}
    # A later summary is kept cut, so a long one is compared cut too.
    return None if seen & {_same_text(fresh), _same_text(fresh[:LATER_SUMMARY_CHARS])} else fresh


def _summary(evidence: dict[str, Any]) -> str:
    value = evidence.get(SUMMARY_EVIDENCE)
    return value if isinstance(value, str) and value.strip() else ""


def changed_claim(stored: SignalInput, incoming: SignalInput) -> tuple[str, str] | None:
    """#6416: the earlier and the new text of a claim re-seen saying something else, else ``None``. Pure.

    A summary the evidence never held (:func:`new_summary`); without a summary on both sides, another finding
    (:func:`finding_discriminator`, the subject label included) than the stored one and the later ones kept.
    A sighting whose subject, path or CVE already says what was found is compared on its summary alone.
    """
    before = stored.evidence
    fresh = new_summary(before, incoming.evidence)
    if fresh is not None:
        return _summary(before), fresh
    if _summary(before) and _summary(incoming.evidence):
        return None
    if _self_named(incoming):
        return None
    was, said = label_finding(stored, stored.subject_label), label_finding(incoming, incoming.subject_label)
    was_key, said_key = finding_discriminator(before, was), finding_discriminator(incoming.evidence, said)
    if not was_key or not said_key or was_key == said_key:
        return None
    fresh = _summary(incoming.evidence) or _finding_title(incoming.evidence) or said or said_key
    later = before.get(LATER_SUMMARIES_EVIDENCE)
    if _same_text(fresh[:LATER_SUMMARY_CHARS]) in {_same_text(s) for s in (later if isinstance(later, list) else [])}:
        return None
    return _summary(before) or _finding_title(before) or was or was_key, fresh


def _keep_first_summary(before: dict[str, Any], merged: dict[str, Any], fresh: str | None) -> None:
    """#6416: *merged* keeps the stored first ``summary``; *fresh* goes to the later summaries (bounded)."""
    first = _summary(before)
    stored_later = before.get(LATER_SUMMARIES_EVIDENCE)
    later = [s for s in (stored_later if isinstance(stored_later, list) else []) if isinstance(s, str)]
    if fresh is not None:
        later = [*later, fresh[:LATER_SUMMARY_CHARS]][-LATER_SUMMARIES_KEPT:]
    if first:
        merged[SUMMARY_EVIDENCE] = first
    if later:
        merged[LATER_SUMMARIES_EVIDENCE] = later


#: #6622: the evidence keys that say which version runs and how it is known: one claim, kept or replaced whole.
VERSION_READING_KEYS: tuple[str, ...] = ("running_version", "installed_version", "version_basis", "version_verified")
#: #6622: the evidence keys that say which version fixes: a sighting naming either replaces both.
FIXED_VERSION_KEYS: tuple[str, ...] = ("fixed_version", "fixed_versions")


def _version_reading(evidence: dict[str, Any]) -> int:
    """#6622: what *evidence* says of the running version: 2 it was read, 1 it is inferred, 0 nothing. Pure."""
    from app.services.ctem.assets.stated_versions import (
        evidence_running_versions,
        has_version_fact,
        states_version,
        version_inferred,
    )

    if version_inferred(evidence):
        return 1
    if has_version_fact(evidence):
        return 2
    return 1 if states_version(evidence_running_versions(evidence)) else 0


def _without_running_versions(fixes: Any) -> Any:
    """#6622: *fixes* with the products and their fixes alone, for a sighting whose running version comes from elsewhere."""
    if not isinstance(fixes, list):
        return fixes
    return [{k: v for k, v in f.items() if k != "running_versions"} if isinstance(f, dict) else f for f in fixes]


def keep_version_facts(before: dict[str, Any], merged: dict[str, Any]) -> dict[str, Any]:
    """#6622: *merged* (a claimed sighting's evidence) with the version facts the stored evidence *before* holds. Pure.

    The running version and its basis are one claim: the sighting's replaces the stored one whole, unless the
    stored one is better known (read over inferred, inferred over nothing). So a text alone, or ``unknown``,
    never erases a version read, and a version read never keeps an old ``inferred``. A fix the sighting does not
    name stays, without the running versions of a claim that was replaced.
    """
    from app.services.ctem.assets.stated_versions import evidence_running_versions, states_version

    said, held = _version_reading(merged), _version_reading(before)
    keep = held > said
    out = dict(merged)
    if keep:
        for key in VERSION_READING_KEYS:
            out.pop(key, None)
            if before.get(key) is not None:
                out[key] = before[key]
        if out.get("fixes"):
            out["fixes"] = _without_running_versions(out["fixes"])
    names_fix = any(out.get(key) for key in FIXED_VERSION_KEYS)
    for key in (*FIXED_VERSION_KEYS, "fixes"):
        if out.get(key) or not before.get(key) or (names_fix and key in FIXED_VERSION_KEYS):
            continue
        replaced = key == "fixes" and said and not keep
        out[key] = _without_running_versions(before[key]) if replaced else before[key]
    if keep and _version_reading(out) < held:
        # The stored version was in the ``fixes`` this sighting replaced.
        out["running_version"] = [v for v in evidence_running_versions(before) if states_version(v)]
    return out


def merge_evidence(
    stored: dict[str, Any] | None,
    incoming: dict[str, Any],
    *,
    keep_first_summary: bool = False,
    fresh_claim: str | None = None,
) -> dict[str, Any]:
    """The evidence a known signal keeps after a new sighting (#2543). Pure.

    #6416: with *keep_first_summary* (a finding an agent or a person claimed, under a subject key) the
    first sighting's ``summary`` stays and a different later one is appended to
    :data:`LATER_SUMMARIES_EVIDENCE` (the newest :data:`LATER_SUMMARIES_KEPT`), so the first finding's
    evidence is never overwritten by another's; *fresh_claim* is the new text of a claim that changed
    without a new summary (:func:`changed_claim`), kept there too. #6622: such a sighting never erases a version
    an earlier one read (:func:`keep_version_facts`).

    The latest sighting's facts win, except what a sighting without PIR data must
    not erase: the PIR matches are merged by PIR id (highest score kept), the
    relevance floor is never downgraded (stored or incoming), every source key
    that saw the signal is kept in ``xtm_sources`` and every integration in
    ``xtm_integrations`` (#3040). Trimmed to :data:`MAX_EVIDENCE_CHARS`
    (the lowest PIR scores first, then the incoming evidence alone with the floor).
    """
    before = dict(stored or {})
    merged = dict(incoming)
    if PIR_EVIDENCE in before or PIR_EVIDENCE in incoming:
        pirs = _merge_pirs(before.get(PIR_EVIDENCE), incoming.get(PIR_EVIDENCE))
        if pirs:
            merged[PIR_EVIDENCE] = pirs
    if PIR_FLOOR_EVIDENCE in before or PIR_FLOOR_EVIDENCE in incoming:
        merged[PIR_FLOOR_EVIDENCE] = before.get(PIR_FLOOR_EVIDENCE) is True or incoming.get(PIR_FLOOR_EVIDENCE) is True
    sources: list[str] = []
    for value in (
        *(before.get(SOURCES_EVIDENCE) or []),
        before.get(SOURCE_KEY_EVIDENCE),
        *(incoming.get(SOURCES_EVIDENCE) or []),
        incoming.get(SOURCE_KEY_EVIDENCE),
    ):
        if isinstance(value, str) and value and value not in sources:
            sources.append(value)
    if len(sources) > 1:
        merged[SOURCES_EVIDENCE] = sources
    else:
        merged.pop(SOURCES_EVIDENCE, None)
    if SOFTWARE_VERSIONS_EVIDENCE in before or SOFTWARE_VERSIONS_EVIDENCE in incoming:
        _merge_versions(before, incoming, merged)
    if _is_relationship(incoming):
        # #6301: other signals keep the latest sighting's ``software`` (latest wins).
        _merge_products(before, incoming, merged)
    # #6698: the ports and scan results read on a listed asset outlive a new delivery of it, which names none.
    listed_assets.carry(before, merged)
    integrations = _seen_values(before, incoming, INTEGRATIONS_EVIDENCE, INTEGRATION_EVIDENCE)
    if len(integrations) > 1:
        merged[INTEGRATIONS_EVIDENCE] = integrations
    else:
        merged.pop(INTEGRATIONS_EVIDENCE, None)
    # #5572: a CVE an earlier sighting named is never taken away by a later one naming another.
    earlier = evidence_cves(before)
    if earlier:
        seen = list(dict.fromkeys([*earlier, *evidence_cves(incoming)]))
        if seen != evidence_cves(incoming):
            merged["cves"] = seen
    if keep_first_summary:
        _keep_first_summary(before, merged, fresh_claim or new_summary(before, incoming))
        merged = keep_version_facts(before, merged)
    kept = merged.get(PIR_EVIDENCE)
    while len(repr(merged)) > MAX_EVIDENCE_CHARS and isinstance(kept, list) and len(kept) > 1:
        kept = sorted(kept, key=_pir_score, reverse=True)[:-1]
        merged[PIR_EVIDENCE] = kept
    if len(repr(merged)) > MAX_EVIDENCE_CHARS:
        merged = dict(incoming)
        listed_assets.carry(before, merged)
        if PIR_FLOOR_EVIDENCE in before or PIR_FLOOR_EVIDENCE in incoming:
            merged[PIR_FLOOR_EVIDENCE] = (
                before.get(PIR_FLOOR_EVIDENCE) is True or incoming.get(PIR_FLOOR_EVIDENCE) is True
            )
        if keep_first_summary:
            if isinstance(before.get(SUMMARY_EVIDENCE), str):
                merged[SUMMARY_EVIDENCE] = before[SUMMARY_EVIDENCE]
            versioned = keep_version_facts(before, merged)
            if len(repr(versioned)) <= MAX_EVIDENCE_CHARS:
                merged = versioned
    return merged


async def record_signal(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    signal: SignalInput,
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
    several providers can see the finding (``joins_sources``, #6855): its provider joins the stored one.

    #4282: an OpenCTI ``update`` of an object already recorded is such a sighting, never a
    new row; the row answered carries ``gate_fields_changed`` (not stored), true when the
    sighting changed a field the gate reads (:data:`GATE_EVIDENCE_KEYS`), so
    ``evaluate_after_record`` decides it again. No read beyond the row lock already taken.

    #6728: a sighting of a member of a closed case that names a device the case did not hold is recorded as a
    signal of its own, which is the row answered (:mod:`app.services.ctem_member_devices`). #6739: so is one of a
    member of an open case, unless the source sent its whole list (:mod:`app.services.ctem_open_devices`).

    #7277: a sighting of a signal the rollback of a provider-added pass discarded sends it back to the gate
    (:func:`_rolled_back_to_gate`).
    """
    if recorded_via not in INTAKES:
        raise SignalError(f"recorded_via must be one of: {', '.join(INTAKES)}")
    from app.services import ctem_signal_purge as purge

    # #2528: every source records through here, so one check pauses them all while a purge deletes;
    # #2820: the pause ends with the delete step, so live intake runs during the resync.
    by_claim = check_premise or recorded_via in ("tool", "api")
    clean = normalize(signal, claimed=by_claim)
    if by_claim and clean.trigger_path == "blind_spot":
        # #4803: a coverage gap whose sensor stopped with every other source of the device is a staleness
        # question the stale-asset policy answers, never a coverage case: refused with the reason.
        from app.services.ctem_case_rescope import refused_premise

        why = await refused_premise(
            db,
            organization_id,
            trigger_path=clean.trigger_path,
            dedupe_key=clean.dedupe_key or "",
            evidence=clean.evidence,
            observed_at=clean.observed_at,
            now=now,
        )
        if why:
            raise SignalPremiseRefusedError(f"blind_spot refused, its premise does not hold (#4803): {why}")
    hits_key = pir_desk_triage_rule_key(clean.dedupe_key) if recorded_via in ("tool", "api") else None
    if hits_key is not None:
        # #6413: a triage verdict never claims rows its rule's hits signal says were not reviewed.
        hits = (
            await db.execute(
                select(CtemSignal.evidence).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == (_clean(recorded_by, 64) or SYSTEM_ACTOR),
                    CtemSignal.dedupe_key == hits_key,
                )
            )
        ).first()
        why = triage_coverage_refusal(clean.evidence, hits[0] if hits is not None else None)
        if why:
            raise SignalCoverageRefusedError(why)
    if not purge.RESYNC_BYPASS.get() and await purge.intake_paused():
        # #2821: the refused signal is kept, normalized, and recorded once intake reopens.
        from app.services import ctem_signal_refused

        kept = await ctem_signal_refused.keep(
            organization_id,
            clean,
            recorded_via=recorded_via,
            recorded_by=_clean(recorded_by, 64) or SYSTEM_ACTOR,
            recorded_by_agent_id=recorded_by_agent_id,
            recorded_by_run_id=recorded_by_run_id,
        )
        raise SignalIntakePausedError(kept=kept)
    at = now or datetime.now(UTC)
    observed = clean.observed_at or at
    recorder = _clean(recorded_by, 64) or SYSTEM_ACTOR
    # #6416: a finding recorded before its discriminator joined the key is met under its old key.
    clean = await _same_finding_key(db, organization_id, recorder, clean, claimed=by_claim)
    # #6416: an agent's or a person's claim under a subject key keeps its first summary, and a changed one
    # on a signal in a case is written on that case (back to the gate when the case is closed).
    claimed = by_claim and not clean.source_external_id
    # A label that says what was found stays the first sighting's; any other is the latest one (#3217).
    keep_label = claimed and bool(label_finding(clean, clean.subject_label))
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
        "recorded_by_agent_id": _clean(recorded_by_agent_id, 64) or None,
        "recorded_by_run_id": _clean(recorded_by_run_id, 64) or None,
        "created_at": at,
        "updated_at": at,
        # #4972: the recheck clock starts at the first sighting; the re-sighting below never moves it.
        "gate_attempted_at": at,
    }
    insert = pg_insert(CtemSignal).values(**values)
    row = CtemSignal.__table__.c
    known = (
        select(
            CtemSignal.evidence, CtemSignal.subject_label, CtemSignal.id, CtemSignal.case_id, CtemSignal.source_provider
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
            claim = changed_claim(replace(clean, evidence=stored[0] or {}, subject_label=stored[1]), clean)
        merged = merge_evidence(
            stored[0], clean.evidence, keep_first_summary=claimed, fresh_claim=claim[1] if claim else None
        )
        if stored[3] is not None:
            from app.services import ctem_member_devices, ctem_open_devices

            # #6728, #6739: the member of a case keeps its devices; one it does not hold has its own signal.
            placed = await ctem_member_devices.place(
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
        changed = gate_fields_changed(stored[0], merged)
        joined = {"source_provider": joined_source(stored[4], clean.source_provider)} if clean.joins_sources else {}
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
        from app.services.ctem_decision_devices import note_covered

        # #6703: the closed case keeps the devices its decision covered, not those this sighting names.
        await note_covered(db, stored, before, at=at, leaves=claim is not None or rolled_back)
    if claim is not None and seen != 1 and stored.case_id is not None:
        earlier, fresh = claim
        back_to_gate = await _note_changed_evidence(db, stored, earlier=earlier, fresh=fresh, actor=recorder, at=at)
    if rolled_back:
        await _rolled_back_to_gate(db, stored, at=at)
    # #4282: transient, read by evaluate_after_record; never a column.
    setattr(stored, "gate_fields_changed", (changed or back_to_gate) and seen != 1)  # noqa: B010
    return stored, seen == 1


async def _same_finding_key(
    db: AsyncSession, organization_id: uuid.UUID, recorder: str, clean: SignalInput, *, claimed: bool = False
) -> SignalInput:
    """#6416: *clean* under its legacy key when a signal holds that key for the same finding, else as is.

    No migration rekeys a stored signal: a sighting whose new key is unknown and whose legacy key holds
    a signal of the same :func:`finding_discriminator` (that finding, recorded before #6416) is that
    signal; a legacy signal of another finding (or of none) stays apart. With *claimed* the subject labels
    are read too (:func:`label_finding`).
    """
    legacy = clean.legacy_dedupe_key
    if not legacy or legacy == clean.dedupe_key:
        return clean
    rows = (
        await db.execute(
            select(CtemSignal.dedupe_key, CtemSignal.evidence, CtemSignal.subject_label).where(
                CtemSignal.organization_id == organization_id,
                CtemSignal.recorded_by == recorder,
                CtemSignal.dedupe_key.in_((clean.dedupe_key, legacy)),
            )
        )
    ).all()
    stored = {key: (evidence or {}, label) for key, evidence, label in rows}
    if clean.dedupe_key in stored or legacy not in stored:
        return clean
    evidence, label = stored[legacy]
    if await _legacy_of_another_control(db, organization_id, recorder, clean, evidence):
        return clean
    was = label_finding(replace(clean, evidence=evidence), label) if claimed else ""
    said = label_finding(clean, clean.subject_label) if claimed else ""
    if finding_discriminator(evidence, was) != finding_discriminator(clean.evidence, said):
        return clean
    return replace(clean, dedupe_key=legacy)


async def _legacy_of_another_control(
    db: AsyncSession, organization_id: uuid.UUID, recorder: str, clean: SignalInput, evidence: Any
) -> bool:
    """#6543: whether the signal under the legacy key of a control member belongs to another control's case.

    True when its evidence names another control, or when it is attached to another case than the one this
    sighting was found on: before #6543 a second control's sighting overwrote the evidence of the first
    case's signal, so the evidence alone may name the new control. Always ``False`` for any other signal.
    """
    control = control_member_finding(clean.trigger_path, clean.evidence)
    if not control:
        return False
    if control_finding(clean.trigger_path, evidence) != control:
        return True
    case_id = await db.scalar(
        select(CtemSignal.case_id).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.recorded_by == recorder,
            CtemSignal.dedupe_key == clean.legacy_dedupe_key,
        )
    )
    return case_id is not None and str(case_id) != str(clean.evidence.get("found_on_case") or "")


#: #6416: the reasons of the ``signal`` case event a claimed finding re-seen with another summary writes.
CHANGED_EVIDENCE_REASON = "signal re-seen with changed evidence: check whether a different finding joined this case"
CHANGED_EVIDENCE_CLOSED_REASON = (
    "signal re-seen with changed evidence after the case closed: the signal goes back to the scope gate"
)


def changed_evidence_event(
    case_id: uuid.UUID,
    signal_id: uuid.UUID,
    *,
    actor: str,
    at: datetime,
    earlier: str,
    fresh: str,
    case_state: str,
) -> Any:
    """#6416: the case history event of a signal re-seen with a summary its case never recorded. Pure.

    ``from_value`` the earlier summary, ``to_value`` the new one (300 characters each), ``issue`` the
    signal, ``evidence`` both summaries whole and the case state as JSON.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCaseEvent

    closed = case_state not in OPEN_STATES
    return CtemCaseEvent(
        case_id=case_id,
        actor=(actor or SYSTEM_ACTOR)[:64],
        kind="signal",
        at=at,
        issue=f"signal:{signal_id}"[:220],
        from_value=_clean(earlier, 300) or None,
        to_value=_clean(fresh, 300),
        reason=CHANGED_EVIDENCE_CLOSED_REASON if closed else CHANGED_EVIDENCE_REASON,
        evidence=json.dumps({"earlier_summary": earlier, "new_summary": fresh, "case_state": case_state}),
    )


async def _note_changed_evidence(
    db: AsyncSession, row: Any, *, earlier: str, fresh: str, actor: str, at: datetime
) -> bool:
    """#6416: write the re-sighting on the signal's case; ``True`` when the case is closed and the signal
    goes back to the gate (state ``new``, no case), which then opens a case or holds it under the rules
    of a resolved or accepted key (#5618, #5902, #5935, #5961).

    The row answered carries ``joined_case`` (not stored): the case, its state, ``back_to_gate``.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase

    case_row = await db.get(CtemCase, row.case_id)
    if case_row is None:
        return False
    closed = case_row.state not in OPEN_STATES
    db.add(
        changed_evidence_event(
            case_row.id, row.id, actor=actor, at=at, earlier=earlier, fresh=fresh, case_state=case_row.state
        )
    )
    setattr(  # noqa: B010
        row, "joined_case", {"case_id": str(case_row.id), "case_state": case_row.state, "back_to_gate": closed}
    )
    if closed:
        _leave_closed_case(row)
    return closed


def _leave_closed_case(row: Any) -> None:
    """*row* goes back to the gate with no case; the closed case keeps its history and its member row."""
    row.state = "new"
    row.case_id = None


#: #7277: the reason of the ``signal`` event a closed case gets when a pass sees its rolled-back signal again.
ROLLED_BACK_SEEN_REASON = "signal seen again after the rollback closed this case: it goes back to the scope gate"


async def _rolled_back_to_gate(db: AsyncSession, row: Any, *, at: datetime) -> None:
    """#7277: a signal a rollback discarded, seen again, is judged like a new one.

    It leaves its case when that case is closed. On a case another member keeps open it stays named there: the
    gate's decision comes first, and a confirmed signal then joins it again (``ctem_case_loop.open_from_signal``).
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent

    case_row = await db.get(CtemCase, row.case_id) if row.case_id is not None else None
    if case_row is None or case_row.state in OPEN_STATES:
        row.state = "new"
        return
    db.add(
        CtemCaseEvent(
            case_id=case_row.id,
            actor=SYSTEM_ACTOR,
            kind="signal",
            at=at,
            issue=f"signal:{row.id}",
            to_value=SIGNAL_HELD_CLOSED,
            reason=ROLLED_BACK_SEEN_REASON,
        )
    )
    _leave_closed_case(row)


#: A whole CVE id: 4 to 19 digits after the year, as the CVE record format bounds it.
_CVE_ID = re.compile(r"^CVE-\d{4}-\d{4,19}$", re.ASCII)


def cve_condition(cve: str) -> Any:
    """The signals that name *cve* (#2880) anywhere in their subject, their label or their evidence text.

    *cve* is a CVE id (``CVE-2021-44228``, any case); anything else is a :class:`SignalError`.
    Wider than :func:`signal_cve_ids`, which the gate decides on: an advisory's CVE, a CVE in a free text
    or in a display label is found here. The ids are read from the indexed ``named_cves`` (#6880); a row
    not filled yet is matched on its texts, on the id followed by a non-digit. Either way CVE-2021-4422
    never matches CVE-2021-44228.
    """
    wanted = str(cve or "").strip().upper()
    if not _CVE_ID.match(wanted):
        raise SignalError("cve must be a CVE id, e.g. CVE-2021-44228")
    # The id, then the end of the text or any character that is not a digit.
    pattern = f"{wanted}([^0-9]|$)"
    return or_(
        CtemSignal.named_cves.contains([wanted]),
        and_(
            CtemSignal.named_cves.is_(None),
            or_(
                CtemSignal.subject_ref.op("~*")(pattern),
                CtemSignal.subject_label.op("~*")(pattern),
                cast(CtemSignal.evidence, String).op("~*")(pattern),
            ),
        ),
    )


def _visible(statement: Any, *, organization_id: uuid.UUID, recorded_by: str | None) -> Any:
    statement = statement.where(CtemSignal.organization_id == organization_id)
    if recorded_by is not None:
        statement = statement.where(CtemSignal.recorded_by == recorded_by)
    return statement


#: The count key of a signal stored ``case_opened`` whose case is closed (#4241). A closed case keeps
#: its signals (a failed retest or a person reopens it, and they count as live work again), but the
#: counts by state never read them as open work: they count under this key, apart from ``case_opened``.
CASE_CLOSED_COUNT = "case_closed"
#: The states a list or a count filters on: the stored states, and :data:`CASE_CLOSED_COUNT` for the
#: ``case_opened`` signals of a closed case, so the count a tab shows opens its own rows (UX r1 B1 on #4262).
SIGNAL_FILTER_STATES: tuple[str, ...] = (*SIGNAL_STATES, CASE_CLOSED_COUNT)
#: The stage views of the home exposure funnel (#4492): a list filter that keeps several counted states
#: at once, so each stage figure opens exactly the rows it counts (frontend ``CTEM_SIGNAL_STAGE_VIEWS``).
SIGNAL_STAGE_VIEWS: dict[str, tuple[str, ...]] = {
    "in_scope": ("to_validate", "watchlist", "confirmed", "case_opened", CASE_CLOSED_COUNT),
    "validated": ("confirmed", "case_opened", CASE_CLOSED_COUNT),
}
#: Every value the list's ``state`` filter takes: a counted state or a stage view (#4492).
SIGNAL_LIST_FILTERS: tuple[str, ...] = (*SIGNAL_FILTER_STATES, *SIGNAL_STAGE_VIEWS)
#: The ``case_state`` values :func:`count_signals` groups by (#4241): ``None`` for a signal in no case.
CASE_STATE_OPEN = "open"
CASE_STATE_CLOSED = "closed"


def _case_open_condition() -> Any:
    """SQL: the signal's case exists and is in an open state (#4241)."""
    from app.models.ctem_case import OPEN_STATES, CtemCase

    return exists().where(CtemCase.id == CtemSignal.case_id, CtemCase.state.in_(OPEN_STATES))


def _counted_state_column() -> Any:
    """The state a signal counts under: its stored state, :data:`CASE_CLOSED_COUNT` for a ``case_opened``
    signal whose case is no longer open (#4241)."""
    return case(
        (and_(CtemSignal.state == "case_opened", ~_case_open_condition()), CASE_CLOSED_COUNT),
        else_=CtemSignal.state,
    )


def _case_state_column() -> Any:
    """``open`` or ``closed`` by the state of the signal's case, ``NULL`` for a signal in no case (#4241)."""
    return case(
        (CtemSignal.case_id.is_(None), None),
        (_case_open_condition(), CASE_STATE_OPEN),
        else_=CASE_STATE_CLOSED,
    )


async def signal_case_state(db: AsyncSession, signal: CtemSignal) -> str | None:
    """``open`` or ``closed`` by the state of the signal's case, ``None`` for a signal in no case (#4277).

    The single-signal read (``GET /ctem-signals/{id}``) says what a list row says (:func:`_case_state_column`):
    a case that is gone or no longer in an open state reads ``closed``.
    """
    if signal.case_id is None:
        return None
    from app.models.ctem_case import OPEN_STATES, CtemCase

    state = (await db.execute(select(CtemCase.state).where(CtemCase.id == signal.case_id))).scalar_one_or_none()
    return CASE_STATE_OPEN if state in OPEN_STATES else CASE_STATE_CLOSED


async def page_case_states(db: AsyncSession, page: list[CtemSignal]) -> dict[uuid.UUID, str]:
    """``open`` or ``closed`` per case the signals of a page are in, by :func:`signal_case_state`'s rule (#6741).

    One read for the whole page, none when no signal of it is in a case.
    """
    ids = {signal.case_id for signal in page if signal.case_id is not None}
    if not ids:
        return {}
    from app.models.ctem_case import OPEN_STATES, CtemCase

    found = await db.execute(select(CtemCase.id).where(CtemCase.id.in_(ids), CtemCase.state.in_(OPEN_STATES)))
    still_open = set(found.scalars())
    return {case_id: CASE_STATE_OPEN if case_id in still_open else CASE_STATE_CLOSED for case_id in ids}


#: The loop stage (``frontend/src/pages/xtm-one/ctem/loop/loop-stages.ts``) an open case status waits at (#4447).
CASE_STATE_STAGE: dict[str, str] = {
    "new": "prioritize",
    "analyzing": "validate",
    "waiting_decision": "decide",
    "remediating": "mobilize",
    "validating": "retest",
}
#: The case event a validation result writes: without one the ``validate`` stage never ran (#5355).
VALIDATION_EVENT_KIND = "validation"
#: The loop stages after ``case opened``, in order (#4447).
CASE_LOOP_STAGES: tuple[str, ...] = ("prioritize", "validate", "decide", "mobilize", "retest", "close")
#: The resolution kinds that end the loop without a remediation: the close stage is a stop with its reason (#4447).
STOP_RESOLUTIONS: frozenset[str] = frozenset({"accepted_risk", "dismissed", "not_relevant"})


def case_progress(case: Any, events: list[Any], *, member: str | None = None) -> dict[str, Any]:
    """Where a signal's case stands in the loop stages after ``case opened`` (#4447), from its status and history.

    ``stage`` is the stage the case waits at (an open status) or ``close`` (a closed one); ``status`` is
    ``current``, ``passed`` (closed by a fix, a source close or a decision) or ``stopped`` (closed with no
    remediation: accepted risk, dismissed, not relevant). ``reached`` names when the case first entered the
    status of each stage, from its ``state`` events (``prioritize`` at the case's opening); a stage the
    case skipped has no time. Read-time only, nothing stored.

    A stage is passed only when it ran (#5355): the case went past ``validate`` with no ``validation``
    event recorded, so ``validate`` has no time and the trace reads it skipped, never passed.

    ``joined_at`` is when the signal *member* (``signal:<id>``) was attached to the case, from its
    earliest join event, and ``case_opened_at`` the case's own opening (#6305): a signal that
    joined a case open for days tells the stages the case reached before it from the ones after.
    An event of a signal the case only held is no join (#6729).
    Both are ``None`` when unknown (no member named, no join event kept for it).
    """
    from app.models.ctem_case import CLOSED_STATES
    from app.services.ctem.signals.case_link import signal_joined

    state = case.state
    reached: dict[str, str | None] = {"prioritize": _iso(getattr(case, "created_at", None))}
    for event in sorted((e for e in events if e.kind == "state"), key=lambda e: e.at):
        target = event.to_value or ""
        stage = "close" if target in CLOSED_STATES else CASE_STATE_STAGE.get(target)
        if stage is not None and stage not in reached:
            reached[stage] = _iso(event.at)
    validated = any(e.kind == VALIDATION_EVENT_KIND for e in events)
    resolution = (
        case.resolution_kind if state == "resolved" else ("accepted_risk" if state == "accepted_risk" else None)
    )
    if state in CLOSED_STATES:
        # The latest close: a case reopened and closed again ends the loop at its last close.
        reached["close"] = _iso(getattr(case, "state_since", None)) or reached.get("close")
        status = "stopped" if resolution in STOP_RESOLUTIONS else "passed"
        stage = "close"
    else:
        stage = CASE_STATE_STAGE.get(state, "prioritize")
        status = "current"
        reached[stage] = _iso(getattr(case, "state_since", None)) or reached.get(stage)
    if stage != "validate" and not validated:
        reached.pop("validate", None)
    joins = sorted(e.at for e in events if member and signal_joined(e) and e.issue == member and e.at)
    return {
        "stage": stage,
        "status": status,
        "case_state": state,
        "resolution_kind": resolution,
        "reached": {key: reached[key] for key in CASE_LOOP_STAGES if key in reached},
        "joined_at": _iso(joins[0]) if joins else None,
        "case_opened_at": _iso(getattr(case, "created_at", None)),
    }


async def signal_case_progress(db: AsyncSession, signal: CtemSignal, *, admin: bool) -> dict[str, Any] | None:
    """The :func:`case_progress` of *signal*'s case for the single-signal read (#4447), ``None`` without one.

    Its reader already holds a CTEM right, so it reads every case-bound signal member
    (``ctem_cases_view.signal_members``) and so the case; a demo copy (#3475) is an
    administrator's read alone, as on ``GET /ctem-cases/{id}``.
    """
    if signal.case_id is None:
        return None
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    found = (await db.execute(select(CtemCase).where(CtemCase.id == signal.case_id))).scalar_one_or_none()
    if found is None or (getattr(found, "demo", False) and not admin):
        return None
    member = f"{SIGNAL_SOURCE}:{signal.id}"
    events = list(
        (
            await db.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.case_id == found.id,
                    or_(
                        CtemCaseEvent.kind.in_(("state", VALIDATION_EVENT_KIND)),
                        and_(CtemCaseEvent.kind == "signal", CtemCaseEvent.issue == member),
                    ),
                )
            )
        ).scalars()
    )
    return case_progress(found, events, member=member)


def _state_condition(state: str) -> Any:
    """SQL: the signals a state filter keeps; ``case_opened`` keeps those of an open case only (#4241).

    A stage view (:data:`SIGNAL_STAGE_VIEWS`, #4492) keeps any of its counted states.
    """
    if state in SIGNAL_STAGE_VIEWS:
        return or_(*(_state_condition(member) for member in SIGNAL_STAGE_VIEWS[state]))
    if state == "case_opened":
        return and_(CtemSignal.state == "case_opened", _case_open_condition())
    if state == CASE_CLOSED_COUNT:
        return and_(CtemSignal.state == "case_opened", ~_case_open_condition())
    return CtemSignal.state == state


def _empty_state_counts() -> dict[str, int]:
    """Every state at 0, with :data:`CASE_CLOSED_COUNT` (#4241)."""
    return {**{s: 0 for s in SIGNAL_STATES}, CASE_CLOSED_COUNT: 0}


#: The sorts the signal list takes (#3158), each a column of ``ctem_signals``; ``last_seen`` is the default.
SIGNAL_SORTS: tuple[str, ...] = ("last_seen", "first_seen", "subject", "path", "lens", "source", "state", "case")
#: The longest search term the list takes.
MAX_SEARCH_CHARS = 200


def _values(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """One value or several as a list of the non-blank ones (a filter that takes several values, #3158)."""
    if value is None:
        return []
    items = [value] if isinstance(value, str) else list(value)
    return [v.strip() for v in items if isinstance(v, str) and v.strip()]


def search_condition(term: str) -> Any:
    """The signals a search term finds (#3158): in the subject label or reference, the source, or the type label.

    Case-insensitive substring, the fields the Signals table searched in the browser: the subject's
    label and reference, the source key or its product name (:func:`provider_names`), the trigger
    path's label (:data:`PATH_CATALOG`). Path and product names are matched in Python, so the SQL
    reads columns only.
    """
    wanted = term.strip()[:MAX_SEARCH_CHARS]
    lowered = wanted.lower()
    escaped = wanted.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    conditions = [
        CtemSignal.subject_label.ilike(pattern, escape="\\"),
        CtemSignal.subject_ref.ilike(pattern, escape="\\"),
        CtemSignal.source_provider.ilike(pattern, escape="\\"),
    ]
    paths = [path for path, (label, _lens) in PATH_CATALOG.items() if lowered in label.lower() or lowered in path]
    if paths:
        conditions.append(CtemSignal.trigger_path.in_(paths))
    providers = [key for key, name in provider_names().items() if lowered in name.lower()]
    if providers:
        conditions.append(provider_condition(providers))
    return or_(*conditions)


def _sort_columns(sort: str | None, direction: str | None) -> list[Any]:
    """The ORDER BY of a list sort (#3158), the id last so a page never repeats or skips a row.

    Both columns run the same direction, so the ``(organization_id, <column>, id)`` indexes of
    migration ``u3158sigidx1`` serve a backward scan for the newest-first default.
    """
    key = sort if sort in SIGNAL_SORTS else "last_seen"
    descending = (direction or ("desc" if key in ("last_seen", "first_seen") else "asc")) == "desc"
    column = {
        "last_seen": CtemSignal.last_seen_at,
        "first_seen": CtemSignal.first_seen_at,
        "subject": func.lower(func.coalesce(CtemSignal.subject_label, CtemSignal.subject_ref)),
        "path": CtemSignal.trigger_path,
        "lens": CtemSignal.lens,
        "source": CtemSignal.source_provider,
        "state": CtemSignal.state,
        "case": CtemSignal.case_id.is_not(None),
    }[key]
    if descending:
        return [column.desc(), CtemSignal.id.desc()]
    return [column.asc(), CtemSignal.id.asc()]


def _filtered(
    statement: Any,
    *,
    trigger_paths: list[str],
    source_providers: list[str],
    lens: str | None,
    case_id: uuid.UUID | None,
    since: datetime | None,
    reason_code: str | None,
    cve: str | None,
    q: str | None,
    recorded_since: datetime | None = None,
) -> Any:
    if recorded_since is not None:
        # The signals created at or after it (#4492): the 72 h number tile opens the rows it counts.
        statement = statement.where(CtemSignal.created_at >= recorded_since)
    if cve and cve.strip():
        statement = statement.where(cve_condition(cve))
    if reason_code and reason_code.strip():
        statement = statement.where(reason_code_condition(reason_code))
    if trigger_paths:
        statement = statement.where(CtemSignal.trigger_path.in_(trigger_paths))
    if lens:
        statement = statement.where(CtemSignal.lens == lens)
    if case_id is not None:
        # The signals that opened or joined one case (CTEM-03-UI #892: its "Opened by" card).
        statement = statement.where(CtemSignal.case_id == case_id)
    if source_providers:
        # Per provider (#4013): a filter on Censys keeps the signals Shodan and Censys saw together.
        statement = statement.where(provider_condition(source_providers))
    if since is not None:
        statement = statement.where(CtemSignal.last_seen_at >= since)
    if q and q.strip():
        statement = statement.where(search_condition(q))
    return statement


def _check_filters(state: str | None, trigger_paths: list[str], lens: str | None) -> None:
    for name, values, allowed in (
        ("state", [state] if state is not None else [], SIGNAL_LIST_FILTERS),
        ("trigger_path", trigger_paths, TRIGGER_PATHS),
        ("lens", [lens] if lens is not None else [], LENSES),
    ):
        if any(value not in allowed for value in values):
            raise SignalError(f"{name} must be one of: {', '.join(allowed)}")


async def list_signals(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    state: str | None = None,
    trigger_path: str | list[str] | None = None,
    lens: str | None = None,
    case_id: uuid.UUID | None = None,
    source_provider: str | list[str] | None = None,
    since: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
    reason_code: str | None = None,
    cve: str | None = None,
    q: str | None = None,
    sort: str | None = None,
    direction: str | None = None,
    compact: bool = False,
    bulk: bool = False,
    recorded_since: datetime | None = None,
) -> tuple[list[Any], int, dict[str, int]]:
    """One page of signals, newest sighting first, the total and the counts by state.

    ``recorded_by`` ``None`` reads the whole organization (an administrator);
    a user id reads only the signals recorded for that user. The counts are of
    the same filters except ``state``. ``trigger_path`` and ``source_provider`` take one value
    or several (any of them, #3158; the provider case-insensitive, as stored lower-case);
    ``since`` keeps the signals last seen at or after it (#1782); ``reason_code`` keeps the
    signals whose gate decision carries it (#2830); ``cve`` the signals that name that CVE
    (:func:`cve_condition`, #2880); ``q`` a search (:func:`search_condition`); ``sort`` one of
    :data:`SIGNAL_SORTS` and ``direction`` ``asc`` or ``desc`` (#3158). ``compact`` answers
    :func:`to_row_dict` shapes instead of rows, the decision record and the evidence never loaded;
    ``bulk`` the shorter :func:`to_compact` ones an agent reads in number (#4225), read the same way.
    ``state`` may name a stage view (:data:`SIGNAL_STAGE_VIEWS`); ``recorded_since`` keeps the
    signals created at or after it (#4492).
    """
    paths = _values(trigger_path)
    _check_filters(state, paths, lens)
    providers = await _provider_forms(
        db, organization_id=organization_id, recorded_by=recorded_by, providers=_values(source_provider)
    )
    base = _filtered(
        _visible(select(CtemSignal), organization_id=organization_id, recorded_by=recorded_by),
        trigger_paths=paths,
        source_providers=providers,
        lens=lens,
        case_id=case_id,
        since=since,
        reason_code=reason_code,
        cve=cve,
        q=q,
        recorded_since=recorded_since,
    )
    # #4241: a case_opened signal of a closed case counts under case_closed, never as live work.
    counted_state = _counted_state_column()
    counted = base.with_only_columns(counted_state, func.count()).group_by(counted_state)
    counts = _empty_state_counts()
    for value, number in (await db.execute(counted)).all():
        counts[value] = int(number)
    page = base.where(_state_condition(state)) if state else base
    total = sum(counts.get(s, 0) for s in SIGNAL_STAGE_VIEWS.get(state, (state,))) if state else sum(counts.values())
    order = _sort_columns(sort, direction)
    page = page.order_by(*order).limit(max(1, min(int(limit), MAX_PAGE))).offset(max(0, int(offset)))
    if compact or bulk:
        # #3158: a list row never loads the decision record (up to ~75 KB with its related signals,
        # primary assets and scope chains) nor the evidence; the few keys a row draws are read in SQL,
        # on the page's ids alone: the JSON columns are parsed for the rows shown, never for the
        # rows an OFFSET skips (448 ms at offset 2,000 of 10,000 signals when they were).
        ids = page.with_only_columns(CtemSignal.id).scalar_subquery()
        # #4241 (UX r1 B1 on #4262): the row says whether its case is still open, so a closed case's
        # signal reads "Case closed", never "Case opened".
        columns = {**(_COMPACT_SUMMARY if bulk else _ROW_SUMMARY), "case_state": _case_state_column()}
        shape = to_compact if bulk else to_row_dict
        summary = [expression.label(name) for name, expression in columns.items()]
        statement = (
            select(CtemSignal, *summary)
            .options(defer(CtemSignal.decision), defer(CtemSignal.evidence))
            .where(CtemSignal.id.in_(ids))
            .order_by(*order)
        )
        found = (await db.execute(statement)).all()
        shaped = [shape(record[0], dict(zip(columns, record[1:], strict=True))) for record in found]
        return shaped, total, counts
    rows = (await db.execute(page)).scalars()
    return list(rows), total, counts


#: The decision and evidence keys a list row draws (#3158), read in SQL so the row never carries the record.
_ROW_SUMMARY: dict[str, Any] = {
    "reason_code": CtemSignal.decision["reason_code"].as_string(),
    "outcome": CtemSignal.decision["outcome"].as_string(),
    "reason_params": CtemSignal.decision["reason_params"],
    "decided_at": CtemSignal.decision["decided_at"].as_string(),
    "incomplete": CtemSignal.decision["incomplete"].as_string(),
    "threat_lookup": CtemSignal.decision[("reconcile", "threat_lookup")].as_string(),
    "cve_lookup": CtemSignal.decision[("reconcile", "cve_lookup")].as_string(),
    "link": CtemSignal.evidence["link"].as_string(),
    "opencti_id": CtemSignal.evidence["opencti_id"].as_string(),
    # #4439: the product family an inside signal names, so the row tells it from the CVE's world signal.
    "software": CtemSignal.evidence[("software", 0)].as_string(),
}


def _row_decision(summary: dict[str, Any]) -> dict[str, Any] | None:
    """The decision a list row carries (#3158): what the state chip and the reason sentence read, nothing else."""
    decision: dict[str, Any] = {}
    for key in ("reason_code", "outcome", "decided_at"):
        if summary.get(key) is not None:
            decision[key] = summary[key]
    params = summary.get("reason_params")
    if isinstance(params, dict) and params:
        decision["reason_params"] = params
    incomplete = summary.get("incomplete")
    if incomplete is not None:
        decision["incomplete"] = str(incomplete).lower() == "true"
    reconcile = {k: summary[k] for k in ("threat_lookup", "cve_lookup") if summary.get(k) is not None}
    if reconcile:
        decision["reconcile"] = reconcile
    # No reason and no outcome: the gate has not decided (the row reads "Waiting for reconcile").
    return decision or None


def to_row_dict(signal: CtemSignal, summary: dict[str, Any]) -> dict[str, Any]:
    """The compact shape of one signal in a list (#3158, ``view=row``): no decision record, no evidence body.

    ``decision`` holds the keys the row's state chip and reason sentence read (``reason_code``,
    ``outcome``, ``reason_params``, the OpenCTI lookup flags); ``evidence`` holds its ``link`` only.
    The whole record is ``GET /ctem-signals/{id}`` (:func:`to_dict`).
    """
    evidence: dict[str, Any] = {"link": summary["link"]} if summary.get("link") else {}
    if summary.get("software"):
        evidence["software"] = [summary["software"]]
    source: dict[str, Any] = {
        "provider": signal.source_provider,
        "providers": provider_keys(signal.source_provider),
        "name": provider_name(signal.source_provider),
        "external_id": signal.source_external_id,
    }
    opencti = {OPENCTI_ID_EVIDENCE: summary["opencti_id"]} if summary.get("opencti_id") else None
    entity_id = module_entity_id(signal.source_provider, signal.source_external_id, opencti)
    if entity_id != signal.source_external_id:
        source["entity_id"] = entity_id
    return {
        "id": str(signal.id),
        "trigger_path": signal.trigger_path,
        "trigger_path_label": signal_type_label(signal.trigger_path),
        "lens": signal.lens,
        "source": source,
        "subject": {"kind": signal.subject_kind, "ref": signal.subject_ref, "label": signal.subject_label},
        "observed_at": _iso(signal.observed_at),
        "first_seen_at": _iso(signal.first_seen_at),
        "last_seen_at": _iso(signal.last_seen_at),
        "seen_count": signal.seen_count,
        "evidence": evidence,
        "state": signal.state,
        "decision": _row_decision(summary),
        "case_id": str(signal.case_id) if signal.case_id else None,
        # #4241: "open" or "closed" by the state of the signal's case, None for a signal in no case.
        "case_state": summary.get("case_state"),
        "recorded_via": signal.recorded_via,
    }


async def signal_facets(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    state: str | None = None,
    trigger_path: str | list[str] | None = None,
    source_provider: str | list[str] | None = None,
    q: str | None = None,
    lens: str | None = None,
    case_id: uuid.UUID | None = None,
    since: datetime | None = None,
    recorded_since: datetime | None = None,
) -> dict[str, dict[str, int]]:
    """The counts the Signals table's Filters panel draws, computed by the server (#3158).

    ``trigger_path``: per trigger path, the signals of *state* under every filter but the path;
    ``source``: per source provider, under every filter but the source (a faceted count: picking
    a value with count N shows N rows); ``state``: per state, under the base filters alone (lens,
    case, since), never the table's path, source or search, so the state tabs keep the totals they
    showed. Three GROUP BY queries, no row read: complete at first paint whatever the volume.
    """
    paths = _values(trigger_path)
    _check_filters(state, paths, lens)
    providers = await _provider_forms(
        db, organization_id=organization_id, recorded_by=recorded_by, providers=_values(source_provider)
    )

    def grouped(
        column: Any,
        *,
        with_paths: bool,
        with_providers: bool,
        with_table: bool = True,
        with_search: bool = True,
    ) -> Any:
        statement = _filtered(
            _visible(select(column, func.count()), organization_id=organization_id, recorded_by=recorded_by),
            trigger_paths=paths if with_paths else [],
            source_providers=providers if with_providers else [],
            lens=lens,
            case_id=case_id,
            since=since,
            reason_code=None,
            cve=None,
            q=q if with_table and with_search else None,
            recorded_since=recorded_since,
        )
        if state and with_table:
            statement = statement.where(_state_condition(state))
        return statement.group_by(column)

    out: dict[str, dict[str, int]] = {"trigger_path": {}, "source": {}, "state": _empty_state_counts()}
    # Every source of the state is listed, at 0 when the path filter or the search keeps none of
    # it, so the Filters panel dims it instead of dropping it (#2578, UX round 1 of #3165).
    if paths or q:
        for value, _number in (
            await db.execute(
                grouped(CtemSignal.source_provider, with_paths=False, with_providers=False, with_search=False)
            )
        ).all():
            for key in stored_provider_keys(str(value)) or [str(value)]:
                out["source"][key] = 0
    for value, number in (
        await db.execute(grouped(CtemSignal.trigger_path, with_paths=False, with_providers=True))
    ).all():
        out["trigger_path"][str(value)] = int(number)
    for value, number in (
        await db.execute(grouped(CtemSignal.source_provider, with_paths=True, with_providers=False))
    ).all():
        # A joined source counts once for each provider it names (#4013): picking Censys with
        # count N shows N rows, those Censys saw alone and those it saw with another provider.
        # A spelling stored before #5629 counts under its integration's key (UX round 1 B1 of #5638).
        for key in stored_provider_keys(str(value)) or [str(value)]:
            out["source"][key] = out["source"].get(key, 0) + int(number)
    for value, number in (
        await db.execute(grouped(_counted_state_column(), with_paths=False, with_providers=False, with_table=False))
    ).all():
        out["state"][str(value)] = int(number)
    return out


#: The dimensions ``count_signals`` groups by (#2830).
COUNT_DIMENSIONS: tuple[str, ...] = (
    "trigger_path",
    "state",
    "reason_code",
    "source",
    "decided_hour",
    "case_state",
    "recorded_hour",
    "recorded_day",
    "lens",
)


def reason_code_column() -> Any:
    """The gate decision's ``reason_code`` as a text column (``NULL`` when the gate has not decided).

    The decision record is read only for a row whose keys are not filled yet (#6880).
    """
    recorded = CtemSignal.decision["reason_code"].as_string()
    return case((CtemSignal.named_cves.is_(None), recorded), else_=CtemSignal.reason_code)


def reason_code_condition(reason_code: str) -> Any:
    """The signals whose gate decision carries *reason_code* (#2830).

    :func:`reason_code_column` compared to it, written as an ``OR`` so that an index serves each side (#6880).
    """
    wanted = reason_code.strip()
    recorded = CtemSignal.decision["reason_code"].as_string()
    return or_(CtemSignal.reason_code == wanted, and_(CtemSignal.named_cves.is_(None), recorded == wanted))


def _decided_at_column() -> Any:
    """When the gate wrote the signal's latest decision (``decision.decided_at``, ISO 8601), ``NULL`` before one."""
    from sqlalchemy import DateTime

    return cast(CtemSignal.decision["decided_at"].as_string(), DateTime(timezone=True))


def _decided_hour_column() -> Any:
    """The UTC hour of the latest gate decision (#3042): decisions per hour, by state and reason code."""
    return func.date_trunc("hour", func.timezone("UTC", _decided_at_column()))


def _recorded_column(unit: str) -> Any:
    """The UTC *unit* (``hour`` or ``day``) the signal was recorded in (#4281): volume per source over time."""
    return func.date_trunc(unit, func.timezone("UTC", CtemSignal.created_at))


async def count_signals(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    group_by: list[str] | tuple[str, ...],
    state: str | None = None,
    trigger_path: str | None = None,
    source_provider: str | None = None,
    reason_code: str | None = None,
    since: datetime | None = None,
    cve: str | None = None,
    decided_since: datetime | None = None,
    recorded_since: datetime | None = None,
    recorded_until: datetime | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The total and one row per combination of *group_by* (``COUNT_DIMENSIONS``), no signal rows (#2830).

    Same visibility and filters as :func:`list_signals`; rows sorted by count, the largest first.
    A signal the gate has not decided yet counts under ``reason_code`` ``None``. ``decided_hour``
    and *decided_since* read the latest decision only (#3042): a signal decided twice counts once,
    at its last decision; there is no transition history. ``state`` counts a ``case_opened`` signal
    of a closed case under :data:`CASE_CLOSED_COUNT` and the ``case_opened`` filter keeps the signals
    of an open case only; ``case_state`` groups by the state of the signal's case (#4241).
    ``recorded_hour`` and ``recorded_day`` (#4281) bucket on the signal's creation time, UTC.
    ``lens`` groups by the signal's lens (inside, outside, world): the home exposure funnel by lens.
    *since* keeps the signals last seen at or after it: ``last_seen_at`` moves forward with every
    re-sighting, so a past ``recorded_hour`` bucket read with *since* grows between reads (#4500).
    *recorded_since* (inclusive) and *recorded_until* (exclusive) filter on the creation time the
    ``recorded_*`` buckets read, so a past bucket stays the same across reads.
    """
    dimensions = list(dict.fromkeys(group_by))
    unknown = [d for d in dimensions if d not in COUNT_DIMENSIONS]
    if unknown or not dimensions:
        raise SignalError(f"group_by takes one or more of: {', '.join(COUNT_DIMENSIONS)}")
    for name, value, allowed in (("state", state, SIGNAL_FILTER_STATES), ("trigger_path", trigger_path, TRIGGER_PATHS)):
        if value is not None and value not in allowed:
            raise SignalError(f"{name} must be one of: {', '.join(allowed)}")
    columns = {
        "trigger_path": CtemSignal.trigger_path,
        "state": _counted_state_column(),
        "reason_code": reason_code_column(),
        "source": CtemSignal.source_provider,
        "decided_hour": _decided_hour_column(),
        "case_state": _case_state_column(),
        "recorded_hour": _recorded_column("hour"),
        "recorded_day": _recorded_column("day"),
        "lens": CtemSignal.lens,
    }
    chosen = [columns[d] for d in dimensions]
    statement = _visible(select(*chosen, func.count()), organization_id=organization_id, recorded_by=recorded_by)
    if state:
        statement = statement.where(_state_condition(state))
    if trigger_path:
        statement = statement.where(CtemSignal.trigger_path == trigger_path)
    if source_provider and source_provider.strip():
        forms = await _provider_forms(
            db, organization_id=organization_id, recorded_by=recorded_by, providers=[source_provider]
        )
        statement = statement.where(provider_condition(forms))
    if reason_code and reason_code.strip():
        statement = statement.where(reason_code_condition(reason_code))
    if since is not None:
        statement = statement.where(CtemSignal.last_seen_at >= since)
    if cve and cve.strip():
        statement = statement.where(cve_condition(cve))
    if decided_since is not None:
        statement = statement.where(_decided_at_column() >= decided_since)
    if recorded_since is not None:
        statement = statement.where(CtemSignal.created_at >= recorded_since)
    if recorded_until is not None:
        statement = statement.where(CtemSignal.created_at < recorded_until)
    rows: list[dict[str, Any]] = []
    for record in (await db.execute(statement.group_by(*chosen))).all():
        *values, number = record
        named = dict(zip(dimensions, values, strict=True))
        for bucket in ("decided_hour", "recorded_hour", "recorded_day"):
            if isinstance(named.get(bucket), datetime):
                named[bucket] = named[bucket].replace(tzinfo=UTC).isoformat()
        rows.append({**named, "count": int(number)})
    rows.sort(key=lambda r: (-r["count"], [str(r[d]) for d in dimensions]))
    return sum(r["count"] for r in rows), rows


async def counts_by_path(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None
) -> dict[str, dict[str, int]]:
    """The signals the reader may see, counted by trigger path then state (CTEM-30, #937).

    Same visibility as :func:`list_signals`, so a path never counts a signal
    the reader cannot open. Every path and state is present, zeros included; a
    ``case_opened`` signal of a closed case counts under :data:`CASE_CLOSED_COUNT` (#4241).
    """
    counted_state = _counted_state_column()
    statement = _visible(
        select(CtemSignal.trigger_path, counted_state, func.count()),
        organization_id=organization_id,
        recorded_by=recorded_by,
    ).group_by(CtemSignal.trigger_path, counted_state)
    counts = {path: _empty_state_counts() for path in TRIGGER_PATHS}
    for path, state, number in (await db.execute(statement)).all():
        if path in counts and state in counts[path]:
            counts[path][state] = int(number)
    return counts


async def activity_by_path(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None, since: datetime
) -> dict[str, dict[str, Any]]:
    """Per trigger path, the signals the reader may see last seen since *since* and the newest sighting (#1189).

    Same visibility as :func:`counts_by_path`. Every path is present:
    ``{"count_30d": 0, "last_signal_at": None}`` for a path with nothing.
    """
    out: dict[str, dict[str, Any]] = {p: {"count_30d": 0, "last_signal_at": None} for p in TRIGGER_PATHS}
    recent = _visible(
        select(CtemSignal.trigger_path, func.count()).where(CtemSignal.last_seen_at >= since),
        organization_id=organization_id,
        recorded_by=recorded_by,
    ).group_by(CtemSignal.trigger_path)
    for path, number in (await db.execute(recent)).all():
        if path in out:
            out[path]["count_30d"] = int(number)
    newest = _visible(
        select(CtemSignal.trigger_path, func.max(CtemSignal.last_seen_at)),
        organization_id=organization_id,
        recorded_by=recorded_by,
    ).group_by(CtemSignal.trigger_path)
    for path, last in (await db.execute(newest)).all():
        if path in out:
            out[path]["last_signal_at"] = _iso(last)
    return out


#: The evidence key a system recording point stamps with its source key (``ctem_signal_sources.source_key``, #2436),
#: so the signal sources view counts each source of a path apart. Stored, never reconciled by the gate.
SOURCE_KEY_EVIDENCE = "xtm_source_key"


async def activity_by_source(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None, since: datetime
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per trigger path and source key, the signals last seen since *since* and the newest sighting (#2436).

    Same visibility as :func:`activity_by_path`. A signal recorded before its
    source stamped :data:`SOURCE_KEY_EVIDENCE` counts under its ``source_provider``;
    a signal several sources saw (``xtm_sources``, #2543) counts under each of them.

    The sources are read from ``source_keys`` (#6303, ``ctem_signal_filter_keys``); the evidence record is read only
    for a row whose keys are not filled yet.
    """
    own = func.coalesce(CtemSignal.evidence[SOURCE_KEY_EVIDENCE].as_string(), CtemSignal.source_provider)
    every = func.coalesce(CtemSignal.evidence[SOURCES_EVIDENCE], func.json_build_array(own))
    recorded = func.array(select(func.json_array_elements_text(every)).correlate(CtemSignal).scalar_subquery())
    sources = case((CtemSignal.source_keys.is_not(None), CtemSignal.source_keys), else_=recorded)
    seen = _visible(
        select(
            CtemSignal.trigger_path.label("trigger_path"),
            func.unnest(sources).label("source"),
            CtemSignal.last_seen_at.label("last_seen_at"),
        ),
        organization_id=organization_id,
        recorded_by=recorded_by,
    ).subquery()
    statement = select(
        seen.c.trigger_path,
        seen.c.source,
        func.count().filter(seen.c.last_seen_at >= since),
        func.max(seen.c.last_seen_at),
    ).group_by(seen.c.trigger_path, seen.c.source)
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for path, source, number, last in (await db.execute(statement)).all():
        out.setdefault(path, {})[str(source)] = {"count_30d": int(number or 0), "last_signal_at": _iso(last)}
    return out


async def activity_by_integration(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None, since: datetime
) -> dict[tuple[str, str], dict[str, Any]]:
    """Per ``(provider, integration id)``: the signals recorded since *since* and the newest sighting (#5598).

    The same definition as the signals tile and the Top sources panel of the signals configuration Overview (created
    at or after *since*, by ``source_provider``), split by the integration that delivered each signal
    (:data:`INTEGRATION_EVIDENCE`, lower-cased; ``""`` when the signal names none). The stored source is kept whole
    here, a joined one included (``shodan+censys``), so each signal is in one entry; the ids of a signal several
    integrations delivered (:data:`INTEGRATIONS_EVIDENCE`) are joined with :data:`INTEGRATION_SEPARATOR`.
    :func:`attribute_signals` counts it for each of them (#6855). Only the signals last seen since *since* are read
    (``ix_ctem_signals_org_last_seen``): a signal recorded in the window was seen in it. ``signals_30d`` counts the
    recorded ones, ``last_signal_at`` the newest sighting.
    """
    # A signal seen once has one integration at most, so its evidence is read for the list only when seen again.
    several = case((CtemSignal.seen_count > 1, CtemSignal.evidence[INTEGRATIONS_EVIDENCE].as_string()))
    integration = func.lower(func.coalesce(several, CtemSignal.evidence[INTEGRATION_EVIDENCE].as_string(), ""))
    provider = func.lower(CtemSignal.source_provider)
    statement = _visible(
        select(
            provider,
            integration,
            func.count().filter(CtemSignal.created_at >= since),
            func.max(CtemSignal.last_seen_at),
        ).where(CtemSignal.last_seen_at >= since),
        organization_id=organization_id,
        recorded_by=recorded_by,
    ).group_by(provider, integration)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for name, iid, number, last in (await db.execute(statement)).all():
        if not name:
            continue
        key = (str(name), _integration_ids(str(iid or "")))
        out[key] = {"signals_30d": int(number or 0), "last_signal_at": _iso(last)}
    return out


#: What joins the integration ids of one signal in a key of :func:`activity_by_integration` (#6855).
INTEGRATION_SEPARATOR = ","


def _integration_ids(value: str) -> str:
    """The integration ids of a signal, joined: *value* is one id, or the JSON list several left. Pure."""
    if not value.startswith("["):
        return value
    try:
        listed = json.loads(value)
    except ValueError:
        return value
    return INTEGRATION_SEPARATOR.join(str(i) for i in listed if i)


def attribute_signals(
    sources: list[tuple[str, str]], activity: dict[tuple[str, str], dict[str, Any]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """The signals of each added source ``(provider, integration id)``, from :func:`activity_by_integration`. Pure.

    A signal naming an integration counts under that source; a signal naming none (or an integration no longer added)
    counts under its provider's source without an integration, else under the provider's only source. A signal several
    providers saw counts once for each of them, whatever spelling it was stored under (:func:`stored_provider_keys`,
    #6855), and one that several integrations of a provider delivered counts on each. So a provider's one source reads
    what the Source filter of the signals list shows, and the rows can add up to more than the distinct signals of the
    tile. Keys of *sources* compare lower-cased.
    """
    keys = [(p.lower(), (i or "").lower()) for p, i in sources]
    out: dict[tuple[str, str], dict[str, Any]] = {k: {"signals_30d": 0, "last_signal_at": None} for k in keys}
    by_provider: dict[str, list[tuple[str, str]]] = {}
    for key in keys:
        by_provider.setdefault(key[0], []).append(key)
    for (stored, iids), seen in activity.items():
        targets: set[tuple[str, str]] = set()
        for provider in stored_provider_keys(stored):
            mine = by_provider.get(provider, [])
            named = {(provider, iid) for iid in iids.split(INTEGRATION_SEPARATOR)}.intersection(mine)
            bare = [k for k in mine if k[1] == ""]
            targets |= named or set(bare or (mine if len(mine) == 1 else []))
        last = seen.get("last_signal_at")
        for target in targets:
            row = out[target]
            row["signals_30d"] += int(seen.get("signals_30d") or 0)
            if last and (row["last_signal_at"] is None or last > row["last_signal_at"]):
                row["last_signal_at"] = last
    return out


#: How long :func:`cached_activity_by_source` keeps one reader's answer (#3158).
SOURCE_ACTIVITY_TTL_SECONDS = 60.0
_source_activity_cache: dict[tuple[str, str | None], tuple[float, dict[str, dict[str, dict[str, Any]]]]] = {}


async def cached_activity_by_source(
    db: AsyncSession, *, organization_id: uuid.UUID, recorded_by: str | None, since: datetime
) -> dict[str, dict[str, dict[str, Any]]]:
    """:func:`activity_by_source`, kept :data:`SOURCE_ACTIVITY_TTL_SECONDS` per organization and reader (#3158).

    That read counts every signal; the Signals page reads ``/ctem-signals/paths`` on every signal update, so with a
    listener recording every few seconds it scanned the whole table about every 5 s. The source
    activity it serves is a 30-day count: a minute late is never a wrong answer.
    """
    import time

    key = (str(organization_id), recorded_by)
    now = time.monotonic()
    kept = _source_activity_cache.get(key)
    if kept is not None and now - kept[0] < SOURCE_ACTIVITY_TTL_SECONDS:
        return kept[1]
    answer = await activity_by_source(db, organization_id=organization_id, recorded_by=recorded_by, since=since)
    if len(_source_activity_cache) > 256:
        _source_activity_cache.clear()
    _source_activity_cache[key] = (now, answer)
    return answer


def source_activity(
    path: str, source: dict[str, Any], activity: dict[str, dict[str, dict[str, Any]]]
) -> dict[str, Any]:
    """The activity of one source of *path* (:func:`activity_by_source`). Pure.

    Its own key first; an unnamed source also takes the signals of its provider
    recorded before #2436, when it is the only unnamed source of that provider on the path.
    """
    from app.services.ctem_signal_sources import PATH_SOURCES

    seen = activity.get(path) or {}
    own = seen.get(source["key"]) or {}
    count = int(own.get("count_30d") or 0)
    last = own.get("last_signal_at")
    provider = source["provider"]
    alone = sum(1 for s in PATH_SOURCES.get(path, ()) if s.provider == provider and not s.name) == 1
    if not source.get("name") and alone:
        legacy = seen.get(provider) or {}
        count += int(legacy.get("count_30d") or 0)
        other = legacy.get("last_signal_at")
        if other and (last is None or other > last):
            last = other
    return {"count_30d": count, "last_signal_at": last}


def _available_here(source: dict[str, Any]) -> bool:
    """A source that is or could be on here: on, off, taken off the path, not set up or in error (#2506)."""
    return bool(
        source.get("bound")
        or source.get("off")
        or source.get("excluded")
        or source.get("available")
        or source.get("not_set_up")
        or source.get("error_count")
    )


async def observed_by_case(
    db: AsyncSession, case_ids: list[uuid.UUID], *, organization_id: uuid.UUID, recorded_by: str | None
) -> dict[uuid.UUID, list[datetime]]:
    """When the signals that opened or joined each case were observed, the reader's own only (CTEM-30, #937)."""
    out: dict[uuid.UUID, list[datetime]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    statement = _visible(
        select(CtemSignal.case_id, CtemSignal.observed_at).where(CtemSignal.case_id.in_(case_ids)),
        organization_id=organization_id,
        recorded_by=recorded_by,
    )
    for case_id, observed in (await db.execute(statement)).all():
        out.setdefault(case_id, []).append(observed)
    return out


async def select_signals(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    ids: list[uuid.UUID] | None = None,
    state: str | None = None,
    trigger_path: str | None = None,
    limit: int = 2000,
    after: uuid.UUID | None = None,
    by_id: bool = False,
) -> list[CtemSignal]:
    """The signals the reader may see, by id or by filter, newest sighting first (#1505 triage).

    *by_id* (or an *after* cursor) orders them by id instead, the ones after *after* only: a
    page chain that a state change cannot reorder, so each signal is read once (#2838).
    """
    statement = _selection(
        select(CtemSignal),
        organization_id=organization_id,
        recorded_by=recorded_by,
        ids=ids,
        state=state,
        trigger_path=trigger_path,
    )
    if after is not None:
        statement = statement.where(CtemSignal.id > after)
    if by_id or after is not None:
        statement = statement.order_by(CtemSignal.id)
    else:
        statement = statement.order_by(CtemSignal.last_seen_at.desc(), CtemSignal.id)
    statement = statement.limit(max(1, int(limit)))
    return list((await db.execute(statement)).scalars())


async def count_selected(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    ids: list[uuid.UUID] | None = None,
    state: str | None = None,
    trigger_path: str | None = None,
) -> int:
    """How many signals :func:`select_signals` matches with no limit and no cursor (#2838 triage pages)."""
    statement = _selection(
        select(func.count()).select_from(CtemSignal),
        organization_id=organization_id,
        recorded_by=recorded_by,
        ids=ids,
        state=state,
        trigger_path=trigger_path,
    )
    return int((await db.execute(statement)).scalar_one() or 0)


def _selection(
    statement: Any,
    *,
    organization_id: uuid.UUID,
    recorded_by: str | None,
    ids: list[uuid.UUID] | None,
    state: str | None,
    trigger_path: str | None,
) -> Any:
    """*statement* narrowed to the signals the reader may see that match the triage selection."""
    statement = _visible(statement, organization_id=organization_id, recorded_by=recorded_by)
    if ids is not None:
        statement = statement.where(CtemSignal.id.in_(ids))
    if state:
        statement = statement.where(CtemSignal.state == state)
    if trigger_path:
        statement = statement.where(CtemSignal.trigger_path == trigger_path)
    return statement


async def get_signal(
    db: AsyncSession, signal_id: uuid.UUID, *, organization_id: uuid.UUID, recorded_by: str | None
) -> CtemSignal | None:
    """One signal of the organization the reader may see, ``None`` otherwise."""
    statement = _visible(
        select(CtemSignal).where(CtemSignal.id == signal_id),
        organization_id=organization_id,
        recorded_by=recorded_by,
    )
    return (await db.execute(statement)).scalar_one_or_none()


#: #6237: what a signal waiting for an OpenCTI read says it waits for (``ctem_scope_gate_store.WAITING_FOR_OPENCTI``).
_WAITING_FOR_OPENCTI = "opencti"


async def opencti_wait(db: AsyncSession, *, organization_id: uuid.UUID) -> dict[str, Any] | None:
    """#6237: the ``new`` signals waiting for an OpenCTI read, and since when; ``None`` when none waits.

    The Signals page says it once, at the page level ("OpenCTI not answering since <time>, N signals waiting"),
    never on each row. ``since`` is the oldest ``waiting_since`` of the waiting rows; ``last_attempt`` the newest
    retry. A failed count answers ``None`` (the page then says nothing rather than a wrong number).
    """
    decision = CtemSignal.decision
    try:
        async with db.begin_nested():
            count, since, last = (
                await db.execute(
                    select(
                        func.count(),
                        func.min(decision["waiting_since"].as_string()),
                        func.max(decision["attempted_at"].as_string()),
                    ).where(
                        CtemSignal.organization_id == organization_id,
                        CtemSignal.state == "new",
                        decision["waiting_for"].as_string() == _WAITING_FOR_OPENCTI,
                    )
                )
            ).one()
    except Exception:
        return None
    if not count:
        return None
    return {"count": int(count), "since": since, "last_attempt": last}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


#: The evidence key that names the OpenCTI object a signal came from when its ``source_external_id`` is a
#: composite dedupe key (path 11: ``<OpenCTI id>:<tracked organization id>``, one signal per organization).
OPENCTI_ID_EVIDENCE = "opencti_id"


def module_entity_id(provider: str | None, external_id: str | None, evidence: Any = None) -> str | None:
    """The id of the signal's object in its source module, the one an "Open in <Module>" link opens.

    ``source_external_id`` is a dedupe key: path 11 stores ``<OpenCTI id>:<tracked organization id>``, so
    the OpenCTI id is the evidence ``opencti_id`` when recorded, else the part before the first colon of an
    OpenCTI key (an OpenCTI internal id or a STIX id never holds one). Any other key is returned as it is.
    """
    value = (external_id or "").strip() or None
    if (provider or "").lower() != "opencti":
        return value
    recorded = evidence.get(OPENCTI_ID_EVIDENCE) if isinstance(evidence, dict) else None
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip()
    if value and ":" in value:
        return value.split(":", 1)[0].strip() or None
    return value


def _source_shape(signal: CtemSignal) -> dict[str, Any]:
    """The signal's source; ``entity_id`` only when the module object's id is not the key itself."""
    shape: dict[str, Any] = {
        "provider": signal.source_provider,
        "providers": provider_keys(signal.source_provider),
        "name": provider_name(signal.source_provider),
        "external_id": signal.source_external_id,
    }
    entity_id = module_entity_id(signal.source_provider, signal.source_external_id, signal.evidence)
    if entity_id != signal.source_external_id:
        shape["entity_id"] = entity_id
    return shape


def to_dict(signal: CtemSignal) -> dict[str, Any]:
    """The API and tool shape of one signal."""
    return {
        "id": str(signal.id),
        "trigger_path": signal.trigger_path,
        "trigger_path_label": signal_type_label(signal.trigger_path),
        "lens": signal.lens,
        "source": _source_shape(signal),
        "subject": {"kind": signal.subject_kind, "ref": signal.subject_ref, "label": signal.subject_label},
        "observed_at": _iso(signal.observed_at),
        "first_seen_at": _iso(signal.first_seen_at),
        "last_seen_at": _iso(signal.last_seen_at),
        "seen_count": signal.seen_count,
        "evidence": signal.evidence or {},
        "dedupe_key": signal.dedupe_key,
        "state": signal.state,
        "decision": signal.decision,
        "case_id": str(signal.case_id) if signal.case_id else None,
        "recorded_via": signal.recorded_via,
        # #2971: who recorded it (the user it was recorded for, the agent and the run of a tool call) and when.
        "recorded_by": {
            "user_id": signal.recorded_by,
            "agent_id": signal.recorded_by_agent_id,
            "run_id": signal.recorded_by_run_id,
        },
        "created_at": _iso(signal.created_at),
    }


#: #4225: the ``fields`` a full list may keep: the top-level keys of :func:`to_dict`, and the
#: ``case_state`` the agent tool adds to each row (#6741).
SIGNAL_KEYS: tuple[str, ...] = (
    "id",
    "trigger_path",
    "trigger_path_label",
    "lens",
    "source",
    "subject",
    "observed_at",
    "first_seen_at",
    "last_seen_at",
    "seen_count",
    "evidence",
    "dedupe_key",
    "state",
    "decision",
    "case_id",
    "recorded_via",
    "recorded_by",
    "created_at",
    "case_state",
)
#: #4225: the keys of :func:`to_compact`, one short row per signal for a bulk read.
COMPACT_SIGNAL_KEYS: tuple[str, ...] = (
    "id",
    "trigger_path",
    "state",
    "decision",
    "case_id",
    "case_state",
    "subject_label",
    "last_seen_at",
    "seen_count",
    "facts",
    "software",
)
#: The evidence keys :func:`routing_facts` reads.
ROUTING_FACT_KEYS: tuple[str, ...] = (
    *evidence_scores.KEV_KEYS,
    *evidence_scores.EPSS_KEYS,
    "stix_type",
    "software",
    "pir",
)
#: What a compact row keeps of a stored value: characters of a string, items of a list, and the
#: characters of ``reason_params`` in all. The whole record is a ``signal_id`` read.
COMPACT_TEXT_CHARS = 60
COMPACT_LIST_ITEMS = 3
COMPACT_PARAMS_CHARS = 200

_SOFTWARE_REFS = CtemSignal.decision[("reconcile", "software_refs")]
#: What :func:`to_compact` reads in SQL (#4225): the short decision, the evidence values the routing
#: facts are computed on (as stored, so a text or boolean score reads as it does on the full evidence)
#: and the software the gate matched, its first name and how many. Neither JSON column is loaded.
_COMPACT_SUMMARY: dict[str, Any] = {
    **{
        key: _ROW_SUMMARY[key]
        for key in (
            "reason_code",
            "outcome",
            "reason_params",
            "decided_at",
            "incomplete",
            "threat_lookup",
            "cve_lookup",
        )
    },
    **{f"evidence_{key}": CtemSignal.evidence[key] for key in ROUTING_FACT_KEYS},
    "exploited_in_wild": CtemSignal.decision[("reconcile", "exploited_in_wild")],
    "software_ref": CtemSignal.decision[("reconcile", "software_refs", 0)].as_string(),
    "software_refs": case(
        (func.json_typeof(_SOFTWARE_REFS) == "array", func.json_array_length(_SOFTWARE_REFS)), else_=0
    ),
}


def _shortened(value: Any) -> Any:
    """*value* with its long strings and lists cut, each cut marked by an ellipsis."""
    if isinstance(value, str) and len(value) > COMPACT_TEXT_CHARS:
        return value[: COMPACT_TEXT_CHARS - 1] + "…"
    if isinstance(value, list):
        kept = [_shortened(item) for item in value[:COMPACT_LIST_ITEMS]]
        return [*kept, f"… +{len(value) - len(kept)}"] if len(value) > len(kept) else kept
    if isinstance(value, dict):
        return {key: _shortened(item) for key, item in value.items()}
    return value


def _compact_decision(summary: dict[str, Any]) -> dict[str, Any] | None:
    """The short decision of a list row (:func:`_row_decision`), bounded whatever wrote it (#4225).

    A ``reason_params`` entry past :data:`COMPACT_PARAMS_CHARS` in all is left out;
    ``reason_params_cut`` is true when any of them was shortened or left out.
    """
    decision = _row_decision(summary)
    if decision is None:
        return None
    params = decision.pop("reason_params", None)
    short: dict[str, Any] = _shortened(decision)
    if params:
        kept: dict[str, Any] = {}
        for key, value in params.items():
            candidate = {**kept, key: _shortened(value)}
            if len(json.dumps(candidate, ensure_ascii=False)) <= COMPACT_PARAMS_CHARS:
                kept = candidate
        short["reason_params"] = kept
        if kept != params:
            short["reason_params_cut"] = True
    return short


def _compact_software(summary: dict[str, Any]) -> dict[str, Any] | None:
    """The first software a signal names and how many it names, ``None`` when it names none (#4225).

    The evidence's own ``software`` first, as the Signals table shows it, else the first reference the
    gate matched: a CVE's or a threat's software read from OpenCTI is in the decision, not the evidence.
    ``names`` counts the longer of the two lists, so a CVE of many products never reads as naming one.
    """
    stored = summary.get("evidence_software")
    values = stored if isinstance(stored, list) else [stored]
    named = list(dict.fromkeys(v.strip() for v in values if isinstance(v, str) and v.strip()))
    first = named[0] if named else str(summary.get("software_ref") or "").strip()
    if not first:
        return None
    return {"first": _shortened(first), "names": max(len(named), int(summary.get("software_refs") or 0), 1)}


def to_compact(signal: CtemSignal, summary: dict[str, Any]) -> dict[str, Any]:
    """One short row of a signal (#4225): the short decision, the routing facts and the first software.

    *summary* holds the values of :data:`_COMPACT_SUMMARY` and ``case_state`` (#6741: ``open`` or ``closed``
    by the state of the signal's case, ``None`` in no case); the evidence and the whole decision never
    travel (``inputs``, the ``reconcile`` lists, ``scope``): they are read with ``signal_id``.
    """
    return {
        "id": str(signal.id),
        "trigger_path": signal.trigger_path,
        "state": signal.state,
        "decision": _compact_decision(summary),
        "case_id": str(signal.case_id) if signal.case_id else None,
        "case_state": summary.get("case_state"),
        "subject_label": signal.subject_label,
        "last_seen_at": _iso(signal.last_seen_at),
        "seen_count": signal.seen_count,
        "facts": routing_facts(
            {key: summary.get(f"evidence_{key}") for key in ROUTING_FACT_KEYS},
            exploited=summary.get("exploited_in_wild"),
        ),
        "software": _compact_software(summary),
    }


def verdict_of(state: str | None) -> str | None:
    """The gate verdict a signal state is, ``None`` for ``new`` and ``case_opened``."""
    return state if state in VERDICTS else None


#: The EPSS score from which a vulnerability counts as a jump (the former trigger's ``min_epss_score``).
EPSS_JUMP = 0.5


def routing_facts(evidence: Any, *, exploited: Any = None) -> dict[str, bool]:
    """The yes/no facts a fleet routes a signal on (#2434), read from its evidence; no value travels.

    ``kev`` (CISA KEV), ``epss_high`` (EPSS at or above :data:`EPSS_JUMP`), ``sighted``
    (an OpenCTI sighting of the vulnerability), ``software_named`` (the delivery names the
    software or asset it starts from) and ``pir_flagged`` (an organization PIR flags it).
    #7278: KEV and EPSS are read as the scope gate reads them (``evidence_scores``). *exploited* is the
    ``exploited_in_wild`` of the gate's decision, which also knows a CVE from OpenCTI or OpenCRQ: ``kev`` is
    true when either says so. A false fact says that nothing read here says yes, never that it was checked.
    """
    ev = evidence if isinstance(evidence, dict) else {}
    epss = evidence_scores.score(ev, evidence_scores.EPSS_KEYS)
    return {
        "kev": evidence_scores.known_exploited(ev) or exploited is True,
        "epss_high": epss is not None and epss >= EPSS_JUMP,
        "sighted": ev.get("stix_type") == "sighting",
        "software_named": bool(ev.get("software")),
        "pir_flagged": bool(ev.get("pir")),
    }


def signal_event_data(
    signal: CtemSignal, *, verdict: str | None = None, triaged: bool = False, previous_verdict: str | None = None
) -> dict[str, Any]:
    """The payload of a signal event: the signal id and its routing, nothing else (#1409).

    Subject, evidence and decision stay on the signal, read the signal with list_ctem_signals signal_id
    under the run's own permissions. The event reaches only subscribers whose
    run-as user reads the signal (``platform_events.can_read_object``).
    *verdict* is the gate's verdict when the state already moved on (a case opened
    from a confirmed signal); else the signal's own. A ``triaged`` payload always
    carries ``previous_verdict`` (``null``: the signal had none yet).
    #7278: ``facts.kev`` of a ``triaged`` payload is also true when the gate's decision says exploited, as in
    a compact row; a ``recorded`` one says what the source delivered, so a subscription to a new KEV flag
    does not start on every sighting of a CVE long known exploited.
    """
    evidence = getattr(signal, "evidence", None) or {}
    decision = getattr(signal, "decision", None) if triaged else None
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    exploited = reconcile.get("exploited_in_wild") if isinstance(reconcile, dict) else None
    data: dict[str, Any] = {
        "signal_id": str(signal.id),
        "trigger_path": signal.trigger_path,
        "lens": signal.lens,
        "source_provider": signal.source_provider,
        "subject_kind": signal.subject_kind,
        "verdict": verdict or verdict_of(signal.state),
        "case_id": str(signal.case_id) if signal.case_id else None,
        # #1678: the relevance floor a seeded run filters on (true only for a relevant threat
        # whose PIR score at delivery reached the policy threshold); no evidence value travels.
        "pir_floor_met": evidence.get("pir_floor_met") is True,
        # #2434: the routing facts a fleet filters on instead of a provisioned trigger of its own.
        "facts": routing_facts(evidence, exploited=exploited),
        "object_type": "ctem_signal",
        "object_id": str(signal.id),
        "participant_agent_ids": [],
    }
    if triaged:
        data["previous_verdict"] = previous_verdict
    return data


def signal_event_id(name: str, signal: CtemSignal, marker: str) -> str:
    """A stable event id: one per signal for ``recorded``, one per verdict change for ``triaged``."""
    digest = hashlib.sha256(f"{name}\n{signal.id}\n{marker}".encode()).hexdigest()[:32]
    return f"ctem-signal-{digest}"


async def user_reads_signal(db: AsyncSession, user_id: str, signal_id: Any) -> bool:
    """Whether *user_id* reads the signal *signal_id*: an administrator or a CTEM view or decide
    right (``services/ctem_access.py``), re-read at delivery time.

    The signal API's rule (#2441): no CTEM without a right, a person's own signals included.
    """
    from app.models.user import User
    from app.services import ctem_access

    try:
        uid = uuid.UUID(str(user_id))
        sid = uuid.UUID(str(signal_id))
    except (ValueError, TypeError):
        return False
    recorded_by = (await db.execute(select(CtemSignal.recorded_by).where(CtemSignal.id == sid))).scalar_one_or_none()
    if recorded_by is None:
        return False
    user = await db.get(User, uid)
    if bool(getattr(user, "is_admin", False)):
        return True
    return user is not None and await ctem_access.group_right(db, uid) is not None


#: Why a path that is on records nothing (#2642), the codes ``silent_reason`` answers.
SILENT_REASONS: dict[str, str] = {
    "never_evaluated": "The inventory has not been evaluated yet; it is evaluated daily",
    "no_asset_past_threshold": "No asset is past the threshold and every synced asset still has its sync",
    "upstream_sync_failed": "An inventory sync failed: the assets it owns are not judged stale until it reads again",
    "inventory_truncated": "No evaluated asset is past the threshold, but the inventory is larger than one evaluation reads",
    "listener_never_fired": "No source of this path has sent an event yet",
}


def silent_reason(row: dict[str, Any], evaluation: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Why a path that is on recorded no signal in 30 days, or ``None`` when it did or is not on (#2642).

    *evaluation* is the last outcome of the path's own evaluation (``ctem_inventory_staleness.last_outcome``
    for path 6): it tells a sync failure from an inventory with nothing past the threshold.
    """
    from app.services.ctem_signal_sources import LIVE_PATH_STATUSES

    if row.get("status") not in LIVE_PATH_STATUSES or int(row.get("count_30d") or 0) > 0:
        return None
    if row["id"] == "stale_asset":
        if not evaluation:
            code = "never_evaluated"
        elif int(evaluation.get("withheld_sync_failed") or 0) or int(evaluation.get("failed_syncs") or 0):
            code = "upstream_sync_failed"
        elif int(evaluation.get("truncated") or 0):
            code = "inventory_truncated"
        else:
            code = "no_asset_past_threshold"
        out: dict[str, Any] = {"code": code, "detail": SILENT_REASONS[code]}
        if evaluation:
            keys = ("at", "evaluated", "truncated", "stale_after_days", "failed_syncs", "withheld_sync_failed")
            out["evaluation"] = {k: evaluation[k] for k in keys if k in evaluation}
        return out
    if not any(s.get("last_signal_at") for s in row.get("sources") or []) and not row.get("last_signal_at"):
        return {"code": "listener_never_fired", "detail": SILENT_REASONS["listener_never_fired"]}
    return None


def path_catalog(
    counts: dict[str, dict[str, int]] | None = None,
    *,
    bound: set[tuple[str, str]] | None = None,
    activity: dict[str, dict[str, Any]] | None = None,
    by_source: dict[str, dict[str, dict[str, Any]]] | None = None,
    webhooks: dict[str, list[dict[str, Any]]] | None = None,
    quiet: dict[str, dict[str, Any]] | None = None,
    evaluations: dict[str, dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """The 12 trigger paths, with their default lens and whether a listener maps an event to them.

    With *quiet* (``ctem_attack_surface.quiet_reasons``), a path with no signal in 30 days carries
    ``quiet_reason``: why its pass raised nothing, as a code and its data (#2634).

    With *counts* (:func:`counts_by_path`), each path also carries its signals
    by state and ``configured``: a listener feeds it or it holds a signal. A
    path that is neither reads "not configured", never 0 (CTEM-30, #937).

    Every path also carries ``description`` and its ``sources``
    (``ctem_signal_sources``), each ``bound`` per *bound*, and ``status``
    (``ctem_signal_sources.path_status``): ``error``, ``connected``,
    ``not_set_up``, ``off``, ``not_connected`` or ``agents_api`` (no source:
    agents and the API only, never connected). With *activity* (:func:`activity_by_path`):
    ``count_30d`` and ``last_signal_at`` (#1189). With *by_source* (:func:`activity_by_source`),
    each source carries its own ``count_30d`` and ``last_signal_at`` (#2436). With *webhooks*
    (``ctem_webhook_sources.path_sources_of``), each path also lists its signed webhook sources (#2506).
    Every path carries ``sources_enabled`` and ``sources_available``: its sources on, and its sources
    that could be on here (a source of a provider with no integration here never counts, #2506).
    With *activity*, a path that is on with no signal in 30 days carries ``silent_reason``
    (:func:`silent_reason`, #2642), read with its own evaluation in *evaluations*.
    """
    from app.services.ctem_signal_listeners import paths_with_listener
    from app.services.ctem_signal_sources import PATH_CAPABILITIES, PATH_DESCRIPTIONS, path_sources, path_status

    listened = paths_with_listener()
    out: list[dict[str, Any]] = []
    for path, (label, lens) in PATH_CATALOG.items():
        sources = path_sources(path, bound) + [dict(w) for w in (webhooks or {}).get(path, [])]
        if by_source is not None:
            for source in sources:
                source.update(source_activity(path, source, by_source))
        row: dict[str, Any] = {
            "id": path,
            "label": label,
            "default_lens": lens,
            "listener": path in listened,
            "description": PATH_DESCRIPTIONS.get(path, ""),
            "sources": sources,
            "status": path_status(sources),
            "capabilities": list(PATH_CAPABILITIES.get(path, ())),
            "sources_enabled": sum(1 for s in sources if s.get("bound")),
            "sources_available": sum(1 for s in sources if _available_here(s)),
        }
        if counts is not None:
            by_state = counts.get(path) or _empty_state_counts()
            row["counts"] = by_state
            row["total"] = sum(by_state.values())
            row["configured"] = row["listener"] or row["total"] > 0
        if activity is not None:
            seen = activity.get(path) or {}
            row["count_30d"] = int(seen.get("count_30d") or 0)
            row["last_signal_at"] = seen.get("last_signal_at")
            # Why a path with no signal raised nothing, when its pass says it (#2634).
            if not row["count_30d"] and (quiet or {}).get(path):
                row["quiet_reason"] = (quiet or {})[path]
            row["silent_reason"] = silent_reason(row, (evaluations or {}).get(path))
        out.append(row)
    return out
