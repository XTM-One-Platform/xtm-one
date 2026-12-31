# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ distributor of exposure findings (#4646, distribution S2 of #4639).

XTM One's findings (``exposure_findings``, #4642) pushed to OpenCRQ as evidence of the supporting assets
the same outbound sync pushes (#4230), so OpenCRQ needs no connector per scanner. It rides the OpenCRQ
``assets`` outbound sync: ``filters.findings`` on turns it on, the ``finding_*`` filter keys select what
leaves, the sync's owner is the user the push runs as (its OpenCRQ token writes, its rights apply).

Rules (#4639):

- asset first: a finding is pushed only on an asset this run pushed (or plans to, in the preview), matched
  by any identity key one pushed asset alone holds (#5062: the stable-key pre-filter dropped every Defender
  device finding before the match; an unresolved or ambiguous asset is now a counted skip);
- one evidence per asset and CVE: OpenCRQ's ``upsertPushedEvidence`` (OpenCRQ-Platform/opencrq#713) merges
  XTM One as one more source beside its own connectors, idempotent on ``(source, externalId)``; a finding
  with no CVE goes as a ``weakness`` (a code flaw, a misconfiguration) when the connected OpenCRQ's input
  names it (OpenCRQ-Platform/opencrq#762, read from its manifest), else it is a counted ``no_cve`` skip;
- closure: a finding this sync pushed that is fixed, purged or left the filters is withdrawn
  (``withdrawPushedEvidence``, XTM One's report only), never after a cut read or a failed push;
- batches of :data:`PUSH_BATCH`; the first error stops the run (back-pressure, a 429 included) and
  withdraws nothing; a transport failure (no response, a gateway 502/503/504) is first tried again with
  :data:`TRANSPORT_RETRY_DELAYS`, then stops the run at its page, the resume cursor of the next run, and is
  recorded as a connection failure, never as refused findings (#6357);
- an OpenCRQ without opencrq#713 answers :data:`NEEDS_OPENCRQ_EVIDENCE` and the assets still sync.

The pushed findings are kept in the sync's ``outbound_ids`` under :data:`EVIDENCE_PREFIX` keys
(``ev:<source>:<externalId>`` -> the XTM One asset id), apart from the asset ids. The plan is pure.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import exposure_finding_inventory as _assets

logger = logging.getLogger(__name__)

#: OpenCRQ's evidence push and its withdrawal (OpenCRQ-Platform/opencrq#713).
EVIDENCE_PROCEDURE = "supportingAssets.upsertPushedEvidence"
EVIDENCE_WITHDRAW_PROCEDURE = "supportingAssets.withdrawPushedEvidence"
NEEDS_OPENCRQ_EVIDENCE = (
    f"OpenCRQ too old for findings: needs {EVIDENCE_PROCEDURE} (OpenCRQ-Platform/opencrq#713); assets still sync"
)
#: The ``outbound_ids`` key prefix of a pushed finding; an asset id never starts with it.
EVIDENCE_PREFIX = "ev:"
#: Findings per push call (the procedure's ``max``) and the size of a finding page read.
PUSH_BATCH = 200
PAGE_SIZE = 500
#: #5533: a run reads every finding its filters select, page by page to the end; only this time budget stops a
#: read early, and then the findings left are counted (they wait for the next run, nothing is withdrawn).
READ_BUDGET_SECONDS = 600.0
#: #6357: the waits before each new try of a push call that met a transport failure (no response, or a gateway
#: 502/503/504): the evidence and asset upserts are idempotent on ``(source, externalId)``, so a retry is safe.
TRANSPORT_RETRY_DELAYS: tuple[float, ...] = (2.0, 10.0, 30.0)
#: The gateway statuses that mean OpenCRQ never answered the call itself.
TRANSPORT_STATUSES = frozenset({502, 503, 504})
#: The kinds read when the sync names none (#5062: every kind but a secret, which never leaves); what a
#: destination cannot receive yet is a counted skip with its reason, not a finding left unread.
DEFAULT_KINDS: tuple[str, ...] = ("vulnerability", "code_flaw", "misconfiguration", "exposure")
_CVE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
_SOURCE_CHARS = re.compile(r"[^a-z0-9_.-]+")
#: OpenCRQ's cap on a pushed weakness (OpenCRQ-Platform/opencrq#762).
WEAKNESS_MAX = 512
#: #5230 #5232: the optional ``upsertPushedEvidence`` inputs (OpenCRQ-Platform/opencrq#762, #788) a push sends only
#: when the connected OpenCRQ's manifest names them, so an older OpenCRQ gets the body it takes.
WEAKNESS_INPUT = "weakness"
CWES_INPUT = "cwes"
INSTALLED_VERSION_INPUT = "installedVersion"
FIXED_VERSION_INPUT = "fixedVersion"
FIX_AVAILABLE_INPUT = "fixAvailable"
#: #5951: a weakness's readable name (its main value) and every item's description, sent under the same gate.
NAME_INPUT = "name"
DESCRIPTION_INPUT = "description"
OPTIONAL_INPUTS: tuple[str, ...] = (
    WEAKNESS_INPUT,
    CWES_INPUT,
    INSTALLED_VERSION_INPUT,
    FIXED_VERSION_INPUT,
    FIX_AVAILABLE_INPUT,
    NAME_INPUT,
    DESCRIPTION_INPUT,
)
#: #5951: caps on the pushed name (the weakness cap) and description.
NAME_MAX = WEAKNESS_MAX
DESCRIPTION_MAX = 4000
#: OpenCRQ's cap on a pushed version (opencrq#788).
VERSION_MAX = 256
#: #5232: a fixed version is a version (``1.2.3``, ``v2.0.0-rc1``, ``1:2.3-4``), never a sentence such as Defender's
#: recommended update ("Update Microsoft Edge to 122..."), which is not sent.
_VERSION = re.compile(r"^[vV]?\d[0-9A-Za-z.+:~_-]*$")
#: The finding key prefixes of a non-CVE finding (:func:`exposure_findings.finding_key`).
_KEY_PREFIXES: tuple[str, ...] = ("check:", "code:")
_MAX_SCHEMA_WALK = 12


def evidence_inputs(manifest: Any) -> frozenset[str]:
    """The :data:`OPTIONAL_INPUTS` the OpenCRQ *manifest* names in ``upsertPushedEvidence`` (opencrq#762, #788).

    #5951: ``name`` and ``description`` are read on a finding item only (the ``findings`` array's items), never
    on the procedure's own input, since an asset or a wrapper may name either word for something else.
    """
    procedures = getattr(manifest, "procedures", None) or {}
    entry = procedures.get(EVIDENCE_PROCEDURE) if isinstance(procedures, Mapping) else None
    if not isinstance(entry, Mapping):
        return frozenset()
    schema = entry.get("input")
    item = _finding_item_schema(schema)
    out: set[str] = set()
    for name in OPTIONAL_INPUTS:
        if name in (NAME_INPUT, DESCRIPTION_INPUT):
            if item is not None and _direct_property(item, name):
                out.add(name)
        elif _names_property(schema, name, 0):
            out.add(name)
    return frozenset(out)


def _finding_item_schema(schema: Any) -> Mapping[str, Any] | None:
    """#5951: the schema of one pushed finding: the item of the input's ``findings`` array, else the item of the
    input itself when it is an array, else ``None``."""
    if not isinstance(schema, Mapping):
        return None
    props = schema.get("properties")
    holder = props.get("findings") if isinstance(props, Mapping) else schema
    if not isinstance(holder, Mapping):
        return None
    items = holder.get("items")
    return items if isinstance(items, Mapping) else None


def _direct_property(schema: Mapping[str, Any], name: str) -> bool:
    """Whether *schema* (an object, or a union or intersection of objects) declares *name* as its own property."""
    props = schema.get("properties")
    if isinstance(props, Mapping) and name in props:
        return True
    for key in ("allOf", "anyOf", "oneOf"):
        parts = schema.get(key)
        if isinstance(parts, list) and any(isinstance(p, Mapping) and _direct_property(p, name) for p in parts):
            return True
    return False


def pushed_name(finding: Mapping[str, Any]) -> str | None:
    """#5951: the readable name of a weakness: the finding's main value (its title without the ``on <asset>``
    XTM One appends; a code scanning alert's rule description), else ``None`` (pure)."""
    from app.services.exposure_findings import main_value

    text = str(finding.get("main_value") or "").strip() or main_value(finding)
    return text[:NAME_MAX] or None


def pushed_description(finding: Mapping[str, Any]) -> str | None:
    """#5951: the description the finding's source gave, else ``None`` (pure)."""
    return str(finding.get("description") or "").strip()[:DESCRIPTION_MAX] or None


def pushed_fixed_version(finding: Mapping[str, Any]) -> str | None:
    """#5232: the finding's fixed version when it is a version, else ``None`` (a Defender sentence is not one)."""
    text = str(finding.get("fixed_version") or "").strip()
    return text if text and len(text) <= VERSION_MAX and _VERSION.match(text) else None


def _names_property(schema: Any, name: str, depth: int) -> bool:
    if depth > _MAX_SCHEMA_WALK:
        return False
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        if isinstance(props, Mapping) and name in props:
            return True
        return any(_names_property(v, name, depth + 1) for v in schema.values())
    if isinstance(schema, list):
        return any(_names_property(v, name, depth + 1) for v in schema)
    return False


def weakness_of(finding: Mapping[str, Any]) -> str:
    """The ``weakness`` text of a non-CVE finding: ``<source>: <check or rule>``, else its title (pure).

    #5173: a GitHub advisory with no CVE (a Dependabot alert keyed on its package) names its GHSA id first,
    read from its key or its title, so OpenCRQ books the advisory rather than a manifest path.
    """
    from app.services.exposure_findings import SOURCE_ID_PREFIX, ghsa_id, key_words, main_value

    key = key_words(finding)
    if key.startswith(SOURCE_ID_PREFIX) or key.lower() == str(finding.get("asset_key") or "").strip().lower():
        # #5242: a key built from the source's id (or an older row's asset) names nothing; its value does.
        key = main_value(finding)
    ghsa = ghsa_id(key) or ghsa_id(finding.get("title"))
    for prefix in _KEY_PREFIXES:
        if key.startswith(prefix):
            key = key[len(prefix) :]
            break
    what = key or str(finding.get("title") or "").strip()
    if ghsa and ghsa not in what:
        what = f"{ghsa} {what}".strip()
    if not what:
        return ""
    provider = str(finding.get("source_provider") or "").strip().lower()
    return (f"{provider}: {what}" if provider else what)[:WEAKNESS_MAX]


def is_evidence_key(key: str) -> bool:
    return str(key).startswith(EVIDENCE_PREFIX)


def split_ids(ids: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """``(asset ids, evidence ids)`` of a sync's ``outbound_ids``."""
    assets = {k: v for k, v in ids.items() if not is_evidence_key(k)}
    evidence = {k: v for k, v in ids.items() if is_evidence_key(k)}
    return assets, evidence


def _truthy(value: Any) -> bool:
    if isinstance(value, list):
        value = value[0] if value else ""
    return value is True or str(value).strip().lower() in ("1", "true", "yes", "on")


def _values(filters: Mapping[str, Any], key: str) -> tuple[str, ...]:
    raw = filters.get(key)
    items = raw if isinstance(raw, list) else ([] if raw in (None, "") else [raw])
    return tuple(dict.fromkeys(str(v).strip().lower() for v in items if str(v).strip()))


def _number(filters: Mapping[str, Any], key: str) -> float | None:
    try:
        return float(filters[key]) if filters.get(key) not in (None, "") else None
    except (TypeError, ValueError):
        return None


def enabled(filters: Mapping[str, Any] | None) -> bool:
    """Whether the sync pushes findings (``filters.findings``); off by default (#4639 rule 3)."""
    return _truthy((filters or {}).get("findings"))


def finding_filter(filters: Mapping[str, Any] | None) -> Any:
    """The S1a :class:`~app.services.exposure_findings.FindingFilter` of a sync's ``finding_*`` keys.

    Open findings of any asset (#5062: the asset match of :func:`plan_evidence` resolves a device name,
    a machine id or a repository; a finding no pushed asset carries is a counted skip, never a silent
    drop); ``finding_kinds`` (default :data:`DEFAULT_KINDS`),
    ``finding_providers``, ``finding_severities`` (any of), ``finding_kev`` (true keeps the KEV ones),
    ``finding_min_cvss`` and ``finding_min_epss``. A secret never leaves (#4639 rule 8).
    """
    from app.services.exposure_findings import FindingFilter

    f = dict(filters or {})
    kinds = tuple(k for k in (_values(f, "finding_kinds") or DEFAULT_KINDS) if k != "secret") or DEFAULT_KINDS
    return FindingFilter(
        providers=_values(f, "finding_providers"),
        kinds=kinds,
        states=("open",),
        severities=_values(f, "finding_severities"),
        kev=True if _truthy(f.get("finding_kev")) else None,
        min_cvss=_number(f, "finding_min_cvss"),
        min_epss=_number(f, "finding_min_epss"),
        # #5136: a dependency alert named by a CVE is a vulnerability for every destination.
        cve_code_flaws_as_vulnerabilities=True,
        # #7468: a destination that takes code flaws keeps the cloud configuration findings it took as such.
        configuration_as_code_flaws=True,
    )


# #5219: one matcher for every findings push and the inventory reconciliation (``exposure_finding_inventory``).
_norm = _assets.norm
asset_key_index = _assets.asset_key_index
match_asset = _assets.match_asset


def source_name(provider: str) -> str:
    """The OpenCRQ ``source`` of a provider (``[a-z0-9_.-]{1,64}``)."""
    return _SOURCE_CHARS.sub("_", str(provider or "").strip().lower()).strip("_")[:64] or "xtm_one"


def evidence_key(source: str, external_id: str) -> str:
    return f"{EVIDENCE_PREFIX}{source}:{external_id}"


@dataclass
class EvidencePlan:
    """What a run pushes to OpenCRQ's evidence (pure)."""

    #: ``(outbound_ids key, XTM One asset id, body)`` of each finding to push.
    push: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    #: ``outbound_ids`` keys of the findings this sync pushed that leave OpenCRQ.
    withdraw: list[str] = field(default_factory=list)
    #: Why a finding read stayed home, counted.
    skipped: dict[str, int] = field(default_factory=dict)
    #: Whether the read was whole: a cut read withdraws nothing.
    complete: bool = True
    #: #5533: the findings a cut read left for the next run (0 when the read was whole).
    waiting: int = 0
    error: str = ""
    #: The findings the card's filters selected (#5062), before the asset match.
    in_scope: int = 0
    #: #5592: a paged run keeps a sample in ``push`` and counts every finding it planned here.
    planned: int = 0
    #: #5592: where a read cut by its time budget stopped; the next run resumes there ("" for a whole read).
    cursor: str = ""
    #: #6357: the findings OpenCRQ took in this run (None: nothing pushed, a preview).
    taken: int | None = None
    #: #6357: ``connection`` when the run stopped on a transport failure its retries did not clear, else "".
    error_kind: str = ""

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def summary(self) -> dict[str, Any]:
        return {
            "push": self.planned or len(self.push),
            "cursor": self.cursor,
            "withdraw": len(self.withdraw),
            "skipped": dict(sorted(self.skipped.items())),
            "complete": self.complete,
            "waiting": self.waiting,
            "in_scope": self.in_scope,
            "sample": [
                {
                    "cve": b.get("cveId"),
                    "weakness": b.get("weakness"),
                    "source": b["source"],
                    "asset_id": a,
                    "status": b["status"],
                }
                for _, a, b in self.push[:20]
            ],
            "error": self.error,
            "error_kind": self.error_kind,
            "taken": self.taken,
        }


Trpc = Callable[[str, str, dict[str, Any]], Awaitable[tuple[Any, Any]]]


def is_transport_failure(err: Any) -> bool:
    """Whether *err* means the call never got OpenCRQ's answer (#6357), so OpenCRQ refused nothing.

    A :class:`~app.integrations.providers.opencrq._common.TrpcError` with no response (a dropped connection, an
    incomplete chunked read) or with a gateway status; a plain error string is an answer and never one.
    """
    return bool(err) and (bool(getattr(err, "transport", False)) or getattr(err, "status", None) in TRANSPORT_STATUSES)


def retrying(trpc: Trpc) -> Trpc:
    """*trpc* tried again after :data:`TRANSPORT_RETRY_DELAYS` while it meets a transport failure (#6357).

    Any other error, OpenCRQ's refusal included, is answered at once. Wrapping twice adds no retry.
    """
    if getattr(trpc, "retries_transport", False):
        return trpc

    async def call(procedure: str, label: str, body: dict[str, Any]) -> tuple[Any, Any]:
        result, err = await trpc(procedure, label, body)
        for attempt, delay in enumerate(TRANSPORT_RETRY_DELAYS, start=1):
            if not is_transport_failure(err):
                break
            logger.warning(
                "OpenCRQ %s: transport failure (%s), try %d/%d in %.0fs",
                label,
                str(err)[:200],
                attempt,
                len(TRANSPORT_RETRY_DELAYS),
                delay,
            )
            await asyncio.sleep(delay)
            result, err = await trpc(procedure, label, body)
        return result, err

    call.retries_transport = True  # type: ignore[attr-defined]
    return call


def evidence_body(
    finding: Mapping[str, Any], asset_ref: Mapping[str, str], *, inputs: frozenset[str] = frozenset()
) -> dict[str, Any] | None:
    """The ``upsertPushedEvidence`` item of one finding (a :func:`exposure_findings.to_dict` row), or ``None``.

    A CVE finding names its ``cveId``; when the OpenCRQ takes a ``weakness`` (*inputs*, opencrq#762) a finding
    with no CVE names its ``weakness`` instead (exactly one of the two). #5230 #5232: each of ``cwes``,
    ``installedVersion``, ``fixedVersion`` and ``fixAvailable`` in *inputs* (opencrq#788) is sent on every item,
    null or empty when unknown, since OpenCRQ reads one left out as cleared; one not in *inputs* is never sent.
    #5951: ``name`` (a weakness item only: :func:`pushed_name`) and ``description`` (every item, null when
    none: :func:`pushed_description`) follow the same rule; ``weakness`` and ``externalId`` are unchanged.
    """
    weakness = WEAKNESS_INPUT in inputs
    cve = str(finding.get("finding_key") or "").strip().upper()
    finding_id = str(finding.get("id") or "").strip()
    if not finding_id:
        return None
    if _CVE.match(cve):
        named: dict[str, str] = {"cveId": cve}
    elif weakness and (text := weakness_of(finding)):
        named = {"weakness": text}
    else:
        return None
    body: dict[str, Any] = {
        "source": source_name(str(finding.get("source_provider") or "")),
        "externalId": finding_id[:256],
        "asset": dict(asset_ref),
        **named,
        # OpenCRQ takes open or fixed: #6858, one its source ignored or deleted is withdrawn as fixed.
        "status": "open" if finding.get("state") in (None, "open") else "fixed",
        "observedAt": finding.get("last_seen_at") or finding.get("first_seen_at"),
        "severity": (str(finding.get("severity") or "")[:32] or None),
        "externalReference": (str(finding.get("source_link") or "")[:2048] or None),
    }
    installed = str(finding.get("installed_version") or "").strip()
    if installed:
        body["readsVersion"] = True
    if CWES_INPUT in inputs:
        body[CWES_INPUT] = [str(c) for c in finding.get("cwes") or []]
    if INSTALLED_VERSION_INPUT in inputs:
        body[INSTALLED_VERSION_INPUT] = installed[:VERSION_MAX] or None
    if FIXED_VERSION_INPUT in inputs:
        body[FIXED_VERSION_INPUT] = pushed_fixed_version(finding)
    if FIX_AVAILABLE_INPUT in inputs:
        fix = finding.get("fix_available")
        body[FIX_AVAILABLE_INPUT] = fix if isinstance(fix, bool) else None
    # #5951: a weakness names itself (OpenCRQ keys its finding on the name, the weakness when none comes); a CVE
    # is named by its id. Every item states its description, null when the source gave none.
    if NAME_INPUT in inputs and "weakness" in named:
        body[NAME_INPUT] = pushed_name(finding)
    if DESCRIPTION_INPUT in inputs:
        body[DESCRIPTION_INPUT] = pushed_description(finding)
    return body


def plan_evidence(
    findings: Iterable[Mapping[str, Any]],
    index: Mapping[str, str],
    pushed_assets: Mapping[str, str],
    previous: Mapping[str, str],
    *,
    complete: bool = True,
    inputs: frozenset[str] = frozenset(),
    wanted: set[str] | None = None,
) -> EvidencePlan:
    """The findings to push and to withdraw (pure).

    *pushed_assets* is ``{XTM One asset id: OpenCRQ supporting asset id or ""}`` of the assets this run
    pushes; *previous* the evidence keys this sync pushed before. A finding whose asset is not pushed, is
    named by no single asset, or carries no CVE while the OpenCRQ takes no ``weakness`` (*inputs*, the optional
    inputs its manifest names, :func:`evidence_inputs`) is skipped and counted.
    """
    weakness = WEAKNESS_INPUT in inputs
    plan = EvidencePlan(complete=complete)
    # #5592: a paged run passes one *wanted* set across its pages, so a finding met twice is planned once.
    wanted = set() if wanted is None else wanted
    for finding in findings:
        asset_id, reason = match_asset(finding, index)
        if reason:
            plan.skip(reason)
            continue
        if asset_id not in pushed_assets:
            plan.skip("asset_not_pushed")
            continue
        supporting = pushed_assets.get(asset_id) or ""
        ref = {"supportingAssetId": supporting} if _is_uuid(supporting) else {"sourceAssetId": asset_id}
        body = evidence_body(finding, ref, inputs=inputs)
        if body is None:
            # #5173: a GitHub advisory with no CVE is said apart, so the card names why it stayed home.
            from app.services.exposure_findings import ghsa_id

            advisory = ghsa_id(finding.get("finding_key")) or ghsa_id(finding.get("title"))
            plan.skip("ghsa_no_cve" if advisory and not weakness else "no_cve")
            continue
        key = evidence_key(body["source"], body["externalId"])
        if key in wanted:
            continue
        wanted.add(key)
        plan.push.append((key, asset_id, body))
    if complete:
        plan.withdraw = [k for k in previous if k not in wanted]
    return plan


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


def withdraw_item(key: str) -> dict[str, str]:
    """The ``withdrawPushedEvidence`` item of an ``outbound_ids`` evidence key."""
    source, _, external_id = key[len(EVIDENCE_PREFIX) :].partition(":")
    return {"source": source, "externalId": external_id}


async def read_findings(
    db: AsyncSession,
    organization_id: uuid.UUID,
    filters: Mapping[str, Any] | None,
    *,
    budget_seconds: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Every finding the sync's filter selects, keyset-paged to the end; ``(rows, waiting)``.

    #5533: no page cap. Only *budget_seconds* (default :data:`READ_BUDGET_SECONDS`) stops the read early;
    *waiting* is then the number of findings left unread (0 for a whole read), and the caller withdraws nothing.
    """
    pager = finding_pages(db, organization_id, filters, budget_seconds=budget_seconds)
    rows: list[dict[str, Any]] = []
    async for page in pager.pages_iter():
        rows.extend(page)
    return rows, pager.waiting


def finding_pages(
    db: AsyncSession,
    organization_id: uuid.UUID,
    filters: Mapping[str, Any] | None,
    *,
    budget_seconds: float | None = None,
    start: Any = None,
) -> Any:
    """The findings the sync's filter selects, one page of :data:`PAGE_SIZE` at a time (#5592).

    A :class:`~app.services.exposure_distribution.FindingPager` from *start* (a resume cursor, ``None`` for the
    first finding); a source purged from this destination (#4645) is left out of every page.
    """
    from app.services import exposure_findings as ef
    from app.services.exposure_distribution import FindingPager, keep_finding

    flt = finding_filter(filters)

    async def fetch(cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        page = await ef.list_findings(
            db, organization_id, flt, limit=PAGE_SIZE, cursor=cursor, with_total=False, scan_rows=ef.SCAN_ROWS
        )
        nxt = ef.parse_cursor(page["next_cursor"]) if page.get("next_cursor") else None
        return [f for f in page["findings"] if keep_finding(f, filters)], nxt

    async def count_left(cursor: Any) -> int:
        return await ef.count_after(db, organization_id, flt, cursor)

    budget = READ_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    return FindingPager(fetch, count_left, budget_seconds=budget, start=start)


async def run_evidence(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None,
    filters: Mapping[str, Any] | None,
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    pushed_assets: Mapping[str, str],
    previous: Mapping[str, str],
    trpc: Any,
    serves: bool,
    apply: bool,
    inputs: frozenset[str] = frozenset(),
    start: Any = None,
    prepare: Any = None,
    progress: Any = None,
) -> tuple[EvidencePlan, dict[str, str]]:
    """Plan and, with *apply*, push and withdraw; ``(plan, evidence ids after the run)``.

    *inputs*: the optional evidence inputs the OpenCRQ takes (:func:`evidence_inputs`).

    *trpc* is ``async (procedure, label, input) -> (result, err)`` bound to the sync owner's OpenCRQ
    connection and tenant, so the push runs as that user. A transport failure is tried again in the run
    (:func:`retrying`); one its retries do not clear stops the run at its page, which the next run reads
    again (the resume cursor), and is recorded as ``error_kind`` ``connection``, never as refused findings (#6357).

    #5592: the findings are read one page at a time from *start* (the cursor a run cut by its read budget left,
    ``None`` for the first finding), each page planned and pushed before the next is read; *prepare*, when given,
    is ``async (page findings) -> error | None``, run on each page before its evidence (the asset upsert of the
    findings push). Only a whole read from the first finding withdraws.

    #6495: *progress* (:class:`~app.services.exposure_distribution.PushProgress`) keeps each accepted page on the
    sync row, so a run cut after it resumes there.
    """
    out = dict(previous)
    if not serves:
        return EvidencePlan(error=NEEDS_OPENCRQ_EVIDENCE), out
    if organization_id is None:
        return EvidencePlan(), out
    from app.services.exposure_distribution import encode_cursor, gate_filter

    trpc = retrying(trpc)
    # #5592: one page at a time, planned and pushed before the next is read; the run keeps its counters, a sample
    # of what it pushed, and the keys it wanted (for the withdrawals of a whole read), never the findings.
    pager = finding_pages(db, organization_id, filters, start=start)
    index = asset_key_index(assets)
    wanted: set[str] = set()
    plan = EvidencePlan()
    errors: list[str] = []
    taken = [0]
    if progress is not None:
        progress.track(out)
    async for page in pager.pages_iter():
        # #5136 asset scope (all / on inventory assets / opened a case): what it keeps home is a counted skip.
        kept, scope_skips = await gate_filter(db, organization_id, page, filters, assets=assets)
        if progress is not None:
            await progress.release()
        if prepare is not None and not errors:
            # #5592: the assets of this page's findings are upserted before its evidence (the caller's hook adds
            # them to *pushed_assets*); a failed upsert stops the run's writes.
            failure = await prepare(page)
            if failure:
                errors.append(str(failure))
                if is_transport_failure(failure):
                    plan.error_kind = "connection"
                    pager.stop()
        part = plan_evidence(kept, index, pushed_assets, previous, complete=False, inputs=inputs, wanted=wanted)
        plan.in_scope += len(page)
        plan.planned += len(part.push)
        for reason, count in [*part.skipped.items(), *scope_skips.items()]:
            plan.skipped[reason] = plan.skipped.get(reason, 0) + count
        plan.push.extend(part.push[: max(0, 20 - len(plan.push))])  # the sample the card shows
        if apply and not errors:
            failed = await _push_evidence(trpc, part.push, out, errors, taken)
            await _mark_used(db, organization_id, page, out)
            if is_transport_failure(failed):
                # #6357: the connection dropped and the retries did not clear it: the run stops on this page,
                # the next one reads it again (its evidence upsert is idempotent), nothing counts as refused.
                plan.error_kind = "connection"
                pager.stop()
            if progress is not None and not errors:
                await progress.page_done(out, pager.next_cursor)
        del page, kept, part  # nothing of the page outlives it but the counters, the sample and the keys
    plan.waiting = pager.waiting
    plan.cursor = encode_cursor(pager.cursor)
    plan.complete = pager.whole
    if plan.complete:
        plan.withdraw = [k for k in previous if k not in wanted]
    if plan.skipped:
        # #5062: every skip is logged with its reason, the counts the destination card shows.
        logger.info(
            "OpenCRQ findings push: %d in scope in %d page(s), skipped %s",
            plan.in_scope,
            pager.pages,
            dict(sorted(plan.skipped.items())),
        )
    if not apply:
        return plan, out
    plan.taken = taken[0]
    if plan.withdraw and plan.complete and not errors:
        for start in range(0, len(plan.withdraw), PUSH_BATCH):
            keys = plan.withdraw[start : start + PUSH_BATCH]
            _, err = await trpc(
                EVIDENCE_WITHDRAW_PROCEDURE,
                "withdraw evidence",
                {"origin": "xtm_one", "findings": [withdraw_item(k) for k in keys]},
            )
            if err:
                errors.append(str(err))
                if is_transport_failure(err):
                    plan.error_kind = "connection"
                break
            for key in keys:
                out.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    return plan, out


async def _push_evidence(
    trpc: Any,
    push: Sequence[tuple[str, str, dict[str, Any]]],
    out: dict[str, str],
    errors: list[str],
    taken: list[int] | None = None,
) -> Any:
    """Push one page's evidence in batches of :data:`PUSH_BATCH`; the keys OpenCRQ took land in *out*.

    Answers the error that stopped the page (``None`` when every batch went); *taken* counts what OpenCRQ took.
    """
    for begin in range(0, len(push), PUSH_BATCH):
        batch = push[begin : begin + PUSH_BATCH]
        result, err = await trpc(
            EVIDENCE_PROCEDURE, "push evidence", {"origin": "xtm_one", "findings": [b for _, _, b in batch]}
        )
        if err:
            errors.append(str(err))
            return err
        answered = {
            evidence_key(str(i.get("source") or ""), str(i.get("externalId") or ""))
            for i in ((result or {}).get("items") or [] if isinstance(result, Mapping) else result or [])
            if isinstance(i, Mapping) and i.get("outcome") != "asset_unknown"
        }
        for key, asset_id, _ in batch:
            if key in answered:
                out[key] = asset_id
                if taken is not None:
                    taken[0] += 1
    return None


async def _mark_used(
    db: AsyncSession, organization_id: uuid.UUID, findings: Sequence[Mapping[str, Any]], pushed: Mapping[str, str]
) -> None:
    """The pushed findings are in use: the 30-day retention keeps them (#4642)."""
    from app.services import exposure_findings as ef

    ids = [
        str(f.get("id") or "")
        for f in findings
        if evidence_key(source_name(str(f.get("source_provider") or "")), str(f.get("id") or "")) in pushed
    ]
    await ef.mark_ids_used(db, organization_id=organization_id, ids=ids)
