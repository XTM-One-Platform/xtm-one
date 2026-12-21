# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the version match a remediation or mobilize decision states (#1472).

An upgrade case is a proposal to move a product to a fixed release. Whether the
organization's hosts are vulnerable depends on two facts the loop may not hold:
the version its assets run (the asset inventory, ``ctem_case_versions``) and the
range of versions the vulnerabilities affect. This module states the match, or
its blindness, so a person never approves tickets that assert hosts are
vulnerable when nothing compared a version:

- :func:`version_match`: the three facts (running, affected, fixed) and
  ``blind`` when the running version is unknown, or when neither an affected
  range nor a comparison of the running versions with the fixed version
  decides (#3245);
- :func:`complete_ask`: a decision ask whose context carries the version match
  line, and, when blind, the plain statement and the "verify the running
  version, then upgrade" wording;
- :func:`complete_gate_ask`: the platform completion of a gate card keyed by a
  case (``ctem:remediation:``, ``ctem:f1:case-mobilize:``, ``ctem:f2:mobilize:``
  and the case id) on an upgrade case, called where the work item is written,
  so the line never depends on the prompt.

Never a guessed version: what no source answered is written ``unknown`` with
the reason.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
import uuid
from collections.abc import Mapping
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_cases as rules
from app.services import ctem_fixed_version as fixed_versions

logger = logging.getLogger(__name__)

#: The work item keys of the gates that decide or mobilize a case's remediation,
#: each followed by the case id (builtin_agents.CTEM_*_GATE_PREFIXES).
GATE_KEY_PREFIXES: tuple[str, ...] = (
    "ctem:remediation:",
    "ctem:f1:case-mobilize:",
    "ctem:f2:mobilize:",
)
#: The line every completed card carries, first in its context.
LINE_LEAD = "Version match:"
BLIND_LEAD = "Proposed without version matching:"
#: Never prescribes an upgrade: the card's recommended option may be another treatment (#2174).
BLIND_ACTION = "Verify the running version before acting: the hosts are not known to be vulnerable."
NO_AFFECTED = "unknown: OpenCTI holds no affected versions"
UNKNOWN = "unknown"
#: The proof lines of a card that is not blind for want of an affected range (#3245).
BELOW_FIXED_LEAD = "Vulnerable by version:"
NONE_BELOW_FIXED_LEAD = "Not below the fixed version:"
EXPOSURE_LEAD = "Exposure proven:"
#: The most exposure validations named on a card; the rest are counted.
MAX_PROOFS = 2
#: The most running versions named on the line; the rest are counted.
MAX_LINE_VERSIONS = 3
_MAX_CONTEXT_CHARS = 800


def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


#: The products a validation provider is named by on a card (#3262), over the signal providers'
#: names (``ctem_signals.PROVIDER_NAMES``): the keys only a validation stores (#4818).
_PROVIDER_NAMES = {
    "openaev": "OpenAEV",
    "opencti": "OpenCTI",
    "opencrq": "OpenCRQ",
}


def reader_provider_name(key: object) -> str:
    """The name a person reads on a card for a validation provider key, never the raw key (#3262, #4818).

    A known key reads as its product, a signal provider its ``ctem_signals.PROVIDER_NAMES`` name, a vendor
    or product form read through ``ctem_signals.canonical_provider`` (#5629: ``microsoft_defender`` and
    ``microsoft_defender_tvm`` read "Microsoft Defender XDR", the integration's name); an unknown lower-case key is humanized,
    underscores and dashes to spaces in title case (``some_tool`` reads "Some Tool"); a name
    already written with capitals reads as written. A source several providers saw reads each
    name, comma-separated. Pure.
    """
    from app.services.ctem_signals import PROVIDER_NAMES, canonical_provider, provider_keys

    text = _clean(key)
    names: list[str] = []
    for part in provider_keys(text) if "+" in text else [text]:
        known = _PROVIDER_NAMES.get(part.casefold()) or PROVIDER_NAMES.get(canonical_provider(part))
        if known:
            names.append(known)
        elif part:
            spaced = " ".join(part.replace("_", " ").replace("-", " ").split())
            names.append(spaced.title() if spaced == spaced.lower() else spaced)
    return ", ".join(names)


def _human_day(value: object) -> str:
    """*value* (an ISO-8601 time) as a day a person reads, ``30 Nov 2026``; ``""`` when it is no date (#3262)."""
    from datetime import datetime

    text = _clean(value)
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return f"{moment.day} {moment:%b %Y}"


def _proof_name(proof: Mapping[str, Any]) -> str:
    """A conclusive exposure validation as a person reads it: its product and its day (#3262).

    Never its reference or its stored timestamp: both are ids or machine text the
    card refuses; the case page lists the validations with their references.
    """
    name = reader_provider_name(proof.get("provider"))
    day = _human_day(proof.get("at"))
    parts = [f"by {name}" if name else "", f"on {day}" if day else ""]
    return " ".join(part for part in parts if part)


def _running_text(running: Mapping[str, Any] | None, product_label: str | None) -> tuple[str, bool]:
    """The running versions in words, and whether any comparable version is known."""
    product = _clean(product_label) or "the product"
    if not running or not running.get("versions"):
        return f"unknown: no asset reports {product}", False
    rows = [v for v in running.get("versions") or () if isinstance(v, Mapping)]
    known = [v for v in rows if _clean(v.get("version")) and _clean(v.get("version")) != UNKNOWN]
    parts = [
        f"{_clean(v.get('version'))}"
        + (f" ({_clean(v.get('platform'))})" if _clean(v.get("platform")) else "")
        + f" on {int(v.get('asset_count') or 0)} asset(s)"
        for v in rows
    ]
    more = len(parts) - MAX_LINE_VERSIONS + int(running.get("more_versions") or 0)
    text = ", ".join(parts[:MAX_LINE_VERSIONS]) + (f", {more} more version(s)" if more > 0 else "")
    if not known:
        return f"unknown: {int(running.get('asset_count') or 0)} asset(s) run {product} with no version reported", False
    return text, True


def _fixed_comparison(running: Mapping[str, Any] | None, fixed_known: bool) -> str | None:
    """What the inventory's comparison with the fixed version decides (pure, #3245).

    ``below``: an asset runs a version below the fixed release, so it is vulnerable to the
    advisory that release fixes, whatever range OpenCTI holds. ``none_below``: every asset
    compared runs the fixed release or later (none left uncompared, the fix verified on each
    platform). ``None``: nothing compared, or a part of the assets not compared.
    """
    if not fixed_known or not running or "assets_below_fixed" not in running:
        return None
    if int(running.get("assets_below_fixed") or 0) > 0:
        return "below"
    # #4360: an asset outside every vulnerable range of a package case is not exposed either.
    if (
        int(running.get("assets_on_fixed") or 0) + int(running.get("assets_not_affected") or 0) > 0
        and int(running.get("assets_not_comparable") or 0) == 0
        and not running.get("platform_unverified")
    ):
        return "none_below"
    return None


def version_match(
    running: Mapping[str, Any] | None,
    *,
    product_label: str | None,
    fixed_version: str | None,
    affected: str | None = None,
    validations: Any = None,
) -> dict[str, Any]:
    """The version match of an upgrade case (pure).

    *running* is ``ctem_case_versions.for_case``'s answer (``None`` when no
    asset runs the product); *affected* the range of affected versions a source
    gave, else unknown; *validations* the case's validation entries, whose
    conclusive exposure checks are served as ``exposure_proofs`` (#3245).
    ``blind`` is true when the running version is unknown, or when the affected
    range is unknown and the running versions do not decide against the fixed
    version (``fixed_comparison``, #3245): the proposal is then made without matching.
    """
    running_text, running_known = _running_text(running, product_label)
    affected_text = _clean(affected) or NO_AFFECTED
    fixed_text = _clean(fixed_version) or UNKNOWN
    comparison = _fixed_comparison(running, bool(_clean(fixed_version))) if running_known else None
    blind = not running_known or (not _clean(affected) and comparison is None)
    match: dict[str, Any] = {
        "running": running_text,
        "affected": affected_text,
        "fixed": fixed_text,
        "blind": blind,
    }
    if running_known and running:
        for key in ("assets_below_fixed", "assets_on_fixed", "assets_not_comparable", "assets_not_affected"):
            if key in running:
                match[key] = int(running.get(key) or 0)
        if running.get("platform_unverified"):
            match["platform_unverified"] = True
    if comparison is not None:
        match["fixed_comparison"] = comparison
    proofs = exposure_proofs(validations)
    if proofs:
        match["exposure_proofs"] = proofs
    return match


def affected_from_outcomes(issues: Any) -> str | None:
    """The affected versions OpenCTI placed, in words, from the case's open issues (pure, #1783).

    *issues* are the case view's issue rows; each may carry ``version_outcomes``
    ({``version``, ``outcome``}). ``None`` when OpenCTI placed no running
    version (all unknown, or no outcome): the range stays unknown. No range
    is computed: the outcome of each version is OpenCTI's ``has`` relation.
    """
    affected: set[str] = set()
    not_affected: set[str] = set()
    unknown: set[str] = set()
    for issue in issues or ():
        if not isinstance(issue, Mapping) or issue.get("open") is False:
            continue
        for row in issue.get("version_outcomes") or ():
            if not isinstance(row, Mapping) or not _clean(row.get("version")):
                continue
            version, outcome = _clean(row.get("version")), _clean(row.get("outcome"))
            {"affected": affected, "not_affected": not_affected}.get(outcome, unknown).add(version)
    not_affected -= affected
    unknown -= affected | not_affected
    if not affected and not not_affected:
        return None
    parts = [f"{', '.join(sorted(affected))} per OpenCTI" if affected else "none of the running versions per OpenCTI"]
    if not_affected:
        parts.append(f"not affected: {', '.join(sorted(not_affected))}")
    if unknown:
        parts.append(f"not known to OpenCTI: {', '.join(sorted(unknown))}")
    return "; ".join(parts)


#: The case marker of a version-blind case (#2004): kept, never discarded, the version to validate first.
UNVERIFIED_NOT_KNOWN = "running version not verified: OpenCTI does not know"
UNVERIFIED_NOT_REPORTED = "running version not verified: no running version reported"


#: The evidence types whose conclusive entry verifies a running version it read (#2980).
VERIFYING_EVIDENCE: tuple[str, ...] = ("exposure", "remediation")


def validated_versions(validations: Any) -> list[dict[str, str]]:
    """The running versions conclusive validations read on the hosts, newest entry first (pure, #2980).

    Only an entry with ``conclusive`` true and ``evidence_type`` exposure or remediation
    counts: a detection test or an inconclusive pass never verifies a version. Each row is
    ``{asset, product, version, provider, ref, at}``.
    """
    rows: list[dict[str, str]] = []
    entries = [v for v in validations or () if isinstance(v, Mapping)]
    for entry in sorted(entries, key=lambda v: str(v.get("at") or ""), reverse=True):
        if entry.get("conclusive") is not True or entry.get("evidence_type") not in VERIFYING_EVIDENCE:
            continue
        for row in entry.get("running_versions") or ():
            if not isinstance(row, Mapping) or not _clean(row.get("version")):
                continue
            rows.append(
                {
                    "asset": _clean(row.get("asset")),
                    "product": _clean(row.get("product")),
                    "version": _clean(row.get("version")),
                    "provider": _clean(entry.get("provider")),
                    "ref": _clean(entry.get("ref")),
                    "at": _clean(entry.get("at")),
                }
            )
    return rows


def exposure_proofs(validations: Any) -> list[dict[str, str]]:
    """The conclusive exposure validations of a case, newest first (pure, #3245).

    An entry counts when ``evidence_type`` is exposure and ``conclusive`` is true: a read that
    confirmed the case affected on the hosts (written ``failed``). Each row is
    ``{provider, ref, at}``; an inconclusive read or a detection test proves nothing.
    """
    entries = [v for v in validations or () if isinstance(v, Mapping)]
    return [
        {"provider": _clean(e.get("provider")), "ref": _clean(e.get("ref")), "at": _clean(e.get("at"))}
        for e in sorted(entries, key=lambda v: str(v.get("at") or ""), reverse=True)
        if e.get("conclusive") is True and e.get("evidence_type") == "exposure" and e.get("result") == "failed"
    ]


VALIDATION_SOURCE = "validation"
"""The source of a running version a conclusive validation read (#2980), as the case page lists it."""


def with_validated_versions(running: Mapping[str, Any] | None, validations: Any) -> dict[str, Any] | None:
    """*running* (``ctem_case_versions.for_case``) completed with what conclusive validations read (pure, #2980).

    The inventory's answer is kept as is; the validated rows are served under ``validated``
    and, when the inventory knows no version, become ``versions`` (one per version, its asset
    count, ``sources`` ``["validation"]``), so :func:`version_match` is no longer blind on the
    running side. Those rows and the totals keep the shape ``ctem_case_versions.for_case``
    serves (``sources`` a list, ``version_count``, ``more_versions``): the case page reads
    every row's ``sources`` (#3316). ``None`` stays ``None`` when no validation read a version.
    """
    read = validated_versions(validations)
    if not read:
        return dict(running) if running is not None else None
    out: dict[str, Any] = dict(running or {})
    out["validated"] = read
    _, known = _running_text(running, None)
    if not known:
        assets: dict[str, set[str]] = {}
        for row in read:
            assets.setdefault(row["version"], set()).add(row["asset"] or f"{row['provider']}:{row['ref']}")
        out["versions"] = [
            {"version": version, "asset_count": len(names), "sources": [VALIDATION_SOURCE]}
            for version, names in assets.items()
        ]
        out["asset_count"] = len({name for names in assets.values() for name in names})
        out["version_count"] = len(out["versions"])
        out["more_versions"] = 0
        out["sources"] = [VALIDATION_SOURCE]
    return out


def unverified_reason(issues: Any, validations: Any = None, running: Mapping[str, Any] | None = None) -> str | None:
    """Why a case's running version is not verified, else ``None`` (pure, #2004).

    *issues* are the case's open OpenCTI issues with their details
    (``ctem_cases.SourceIssue``). The case is to validate when one of them has
    an installed version OpenCTI cannot place (outcome ``unknown``) or names no
    running version at all. Nothing is discarded and nothing is derived from
    versions: membership, priority and SLA are unchanged; the marker clears when
    OpenCTI places every running version.

    A signal member that names a CVE (#2041) carries no version outcome: it is
    unverified the same way, unless an OpenCTI issue of the same CVE is in
    *issues* (that issue's outcomes judge it) or the signal reports the running
    version itself (``installed_version``, read from its evidence, #2755).
    Missing data is unverified.

    *validations* (the case's validation entries, #2980): a conclusive exposure or
    remediation validation that recorded a running version (:func:`validated_versions`)
    clears "no running version reported". A version OpenCTI cannot place stays to
    validate: OpenCTI's outcome is read live on every view, so it is always the newer fact.

    *running* (#4827): the case's running versions as the inventory serves them
    (``ctem_case_versions.for_case``). A parsed version the inventory reads for the case's
    product on its in-scope assets is a reported running version: it clears "no running
    version reported" the way a conclusive validation does. "Not known" stays.
    """
    not_known: set[str] = set()
    not_reported = False
    issues = list(issues or ())
    judged = {_clean(getattr(i, "cve", None)).upper() for i in issues if getattr(i, "source", None) == "opencti"}
    for issue in issues:
        source = getattr(issue, "source", None)
        if source == "signal":
            cve = _clean(getattr(issue, "cve", None)).upper()
            if cve and cve not in judged and not _clean(getattr(issue, "installed_version", None)):
                not_reported = True
            continue
        if source != "opencti" or getattr(issue, "not_affected", None):
            continue
        # Typed facts (#2038); a pair stored before it reads the same way.
        outcomes = rules.version_facts(getattr(issue, "version_outcomes", None))
        if not outcomes and not _clean(getattr(issue, "installed_version", None)):
            not_reported = True
            continue
        not_known.update(_clean(f.version) for f in outcomes if _clean(f.outcome) == UNKNOWN and _clean(f.version))
    if not_known:
        return f"{UNVERIFIED_NOT_KNOWN} {', '.join(sorted(not_known))}"
    if not_reported and (validated_versions(validations) or inventory_reports_version(running)):
        return None
    return UNVERIFIED_NOT_REPORTED if not_reported else None


def inventory_reports_version(running: Mapping[str, Any] | None) -> bool:
    """Whether the inventory reads a parsed running version of the case's product (pure, #4827).

    The rows of ``running`` are the in-scope assets running the product (the rows of other
    repositories are set apart as ``elsewhere``); a row read from a validation or a signal is not
    the inventory's.
    """
    if not running:
        return False
    for row in running.get("versions") or ():
        if not isinstance(row, Mapping):
            continue
        version = _clean(row.get("version"))
        sources = {str(s) for s in row.get("sources") or () if s}
        if not version or version == UNKNOWN or not sources - {VALIDATION_SOURCE, "signal"}:
            continue
        if fixed_versions.parse_version(version) is not None:
            return True
    return False


def reconcile_unverified(case_row: dict[str, Any], running: Mapping[str, Any] | None) -> None:
    """Clear "no running version reported" on a case row the inventory answers (in place, #4827).

    The case row computes ``version_unverified`` from its members alone; the read that also
    holds the inventory's running versions calls this so both facts agree.
    """
    if case_row.get("version_unverified_reason") == UNVERIFIED_NOT_REPORTED and inventory_reports_version(running):
        case_row["version_unverified"] = False
        case_row["version_unverified_reason"] = None


#: The remediation kinds whose running versions the inventory reads (``ctem_case_versions.for_case``).
_INVENTORY_KINDS = ("upgrade", "patch")


#: #6247: seconds an inventory answer of a case is reused by the list reads of every viewer on this worker.
#: The key carries the case's ``updated_at``, so a case change is read again at once; an inventory sync
#: reaches the list within this window, as the matcher stack's fresh window (``MATCHER_STACK_TTL_SECONDS``).
READ_MEMO_SECONDS = 300.0
#: #6247: the answers kept at most on this worker (a page holds at most ``ctem_cases_store.MAX_PAGE`` rows).
_READ_MEMO_MAX = 5000
#: #6247: the inventory reads of the list running at once on this worker, across every request: each runs in
#: a database session of its own, so a page never holds more than this many connections for them.
READ_CONCURRENCY = 3
#: #6247: seconds a list read waits for the inventory answers of its page. A read still running then goes on in
#: the background (its answer serves the next read) and the row says ``version_inventory_unread`` ``pending``.
READ_BUDGET_SECONDS = 1.5
#: ``version_inventory_unread`` of a row whose inventory read failed (retried at the next read).
UNREAD_FAILED = "failed"
#: ``version_inventory_unread`` of a row whose inventory read did not answer within the budget.
UNREAD_PENDING = "pending"

#: #6247: ``memo key -> (monotonic time, answer)`` of the inventory reads that answered.
_read_memo: dict[tuple[str, str], tuple[float, Mapping[str, Any] | None]] = {}
#: #6247: the inventory read of each memo key in flight on this worker, shared by every list read that wants it.
_reads_in_flight: dict[tuple[str, str], asyncio.Task[Mapping[str, Any] | None]] = {}
_read_slots: asyncio.Semaphore | None = None


def _slots() -> asyncio.Semaphore:
    global _read_slots
    if _read_slots is None:
        _read_slots = asyncio.Semaphore(READ_CONCURRENCY)
    return _read_slots


def _open_session() -> Any:
    """#6247: a database session of its own for one inventory read, never the request's."""
    from app.core.database import async_session

    return async_session()


def _case_snapshot(case: Any) -> SimpleNamespace:
    """The columns ``ctem_case_versions.for_case`` reads, detached from the request session (#6247)."""
    return SimpleNamespace(**{name: getattr(case, name, None) for name in _CASE_COLUMNS})


_CASE_COLUMNS = (
    "id",
    "organization_id",
    "remediation_kind",
    "product_label",
    "fixed_version",
    "fixed_versions",
    "title",
    "updated_at",
)


def _memo_key(case: Any) -> tuple[str, str]:
    updated = getattr(case, "updated_at", None)
    stamp = updated.isoformat() if isinstance(updated, datetime) else str(updated or "")
    return str(case.id), stamp


def _held(key: tuple[str, str], now: float) -> tuple[bool, Mapping[str, Any] | None]:
    held = _read_memo.get(key)
    if held is None or now - held[0] >= READ_MEMO_SECONDS:
        return False, None
    return True, held[1]


def _keep(key: tuple[str, str], answer: Mapping[str, Any] | None) -> None:
    if key not in _read_memo and len(_read_memo) >= _READ_MEMO_MAX:
        _read_memo.clear()
    _read_memo[key] = (time.monotonic(), answer)


def _read_later(key: tuple[str, str], case: SimpleNamespace) -> asyncio.Task[Mapping[str, Any] | None]:
    """The inventory read of *case*, one per memo key on this worker, in its own session (#6247).

    It outlives the request that started it: its answer is kept for the next read. A failure is
    never kept, so the next read tries again.
    """
    running = _reads_in_flight.get(key)
    if running is not None:
        return running
    from app.services import ctem_case_versions as case_versions

    async def read() -> Mapping[str, Any] | None:
        async with _slots(), _open_session() as own:
            answer = await case_versions.for_case(own, case)
        _keep(key, answer)
        return answer

    task = asyncio.create_task(read(), name=f"ctem-list-inventory-read:{key[0]}")
    _reads_in_flight[key] = task

    def done(t: asyncio.Task[Mapping[str, Any] | None]) -> None:
        _reads_in_flight.pop(key, None)
        if not t.cancelled() and t.exception() is not None:
            logger.warning(
                "CTEM cases: inventory read of case %s failed on a list read", key[0], exc_info=t.exception()
            )

    task.add_done_callback(done)
    return task


async def shared_for_case(case: Any) -> dict[str, Any] | None:
    """``ctem_case_versions.for_case`` of *case* for the case read, shared with the list reads (#6303).

    The answer kept per case version (``updated_at``) for :data:`READ_MEMO_SECONDS` serves it at once;
    else the one read in flight for that version on this worker is joined, or started in a session of
    its own (:func:`_read_later`, at most :data:`READ_CONCURRENCY` at once), so concurrent opens of a
    case and the list never read the same inventory twice nor hold the request's connection through it.
    The case read waits for the answer (it serves the versions); a failed read raises, as ``for_case``
    did on the request session, and is never kept. The caller gets a copy it may change.
    """
    snapshot = _case_snapshot(case)
    key = _memo_key(snapshot)
    hit, answer = _held(key, time.monotonic())
    if not hit:
        answer = await asyncio.shield(_read_later(key, snapshot))
    return copy.deepcopy(dict(answer)) if answer is not None else None


async def reconcile_rows_unverified(
    db: AsyncSession, rows: list[dict[str, Any]], *, budget: float | None = None
) -> list[str]:
    """Clear "no running version reported" on the list rows the inventory answers (in place, #5903).

    The list row computes ``version_unverified`` from its members and validations alone
    (``ctem_cases_view.summary``); the case read reconciles it with the inventory's running
    versions (#4827). Both list reads (``list_ctem_cases`` and the REST list) call this on the
    rows of the page they return, so a case reads the same in the list and in the case read.
    Only the rows whose reason is :data:`UNVERIFIED_NOT_REPORTED` are read: their cases in one
    query on *db*, then the inventory of each.

    #6247: the inventory reads never run on *db* nor once per request: each case's answer is kept
    per case version (``updated_at``) for :data:`READ_MEMO_SECONDS` and shared by every concurrent
    read (one read in flight per case on the worker), each in a session of its own, at most
    :data:`READ_CONCURRENCY` at once. The page waits *budget* seconds (:data:`READ_BUDGET_SECONDS`)
    at most. A row whose read failed or did not answer stays unverified and says so:
    ``version_inventory_unread`` (:data:`UNREAD_FAILED` or :data:`UNREAD_PENDING`). Answers the ids
    of those rows, which the response lists (``versions_unread``).
    """
    wanted = [
        row
        for row in rows
        if row.get("version_unverified_reason") == UNVERIFIED_NOT_REPORTED
        and row.get("remediation_kind") in _INVENTORY_KINDS
        and row.get("id")
    ]
    if not wanted:
        return []
    from sqlalchemy import select

    from app.models.ctem_case import CtemCase

    ids = [uuid.UUID(str(row["id"])) for row in wanted]
    cases = {
        str(c.id): _case_snapshot(c) for c in (await db.execute(select(CtemCase).where(CtemCase.id.in_(ids)))).scalars()
    }
    now = time.monotonic()
    answers: dict[str, Mapping[str, Any] | None] = {}
    pending: dict[str, asyncio.Task[Mapping[str, Any] | None]] = {}
    for row in wanted:
        case = cases.get(str(row["id"]))
        if case is None:
            continue
        key = _memo_key(case)
        hit, answer = _held(key, now)
        if hit:
            answers[str(row["id"])] = answer
        else:
            pending[str(row["id"])] = _read_later(key, case)
    if pending:
        # ``asyncio.wait`` never cancels on its timeout: a read past the budget goes on and serves the next read.
        await asyncio.wait(set(pending.values()), timeout=READ_BUDGET_SECONDS if budget is None else budget)
    unread: list[str] = []
    for row in wanted:
        row_id = str(row["id"])
        if row_id in answers:
            reconcile_unverified(row, answers[row_id])
            continue
        task = pending.get(row_id)
        if task is None:
            continue
        if not task.done():
            row["version_inventory_unread"] = UNREAD_PENDING
        elif task.cancelled() or task.exception() is not None:
            row["version_inventory_unread"] = UNREAD_FAILED
        else:
            reconcile_unverified(row, task.result())
            continue
        unread.append(row_id)
    return unread


def blind_reasons(match: Mapping[str, Any]) -> list[str]:
    """What is unknown, in words: ``running version unknown``, ``affected range unknown``."""
    reasons: list[str] = []
    if str(match.get("running") or "").startswith(UNKNOWN):
        reasons.append("running version unknown")
    if str(match.get("affected") or "").startswith(UNKNOWN):
        reasons.append("affected range unknown")
    return reasons


def _proof_lines(match: Mapping[str, Any]) -> list[str]:
    """What proves or clears the exposure when the affected range is unknown (#3245)."""
    lines: list[str] = []
    fixed = match.get("fixed")
    if str(match.get("affected") or "").startswith(UNKNOWN):
        if match.get("fixed_comparison") == "below":
            below = int(match.get("assets_below_fixed") or 0)
            lines.append(
                f"{BELOW_FIXED_LEAD} {below} asset(s) below the fixed version {fixed} per the asset inventory."
            )
        elif match.get("fixed_comparison") == "none_below":
            lines.append(f"{NONE_BELOW_FIXED_LEAD} no asset below the fixed version {fixed} per the asset inventory.")
    proofs = [p for p in match.get("exposure_proofs") or () if isinstance(p, Mapping)]
    if proofs:
        # Readable by construction (#3262): the product and the day, never the reference or the timestamp.
        named = [name for name in (_proof_name(p) for p in proofs[:MAX_PROOFS]) if name]
        more = len(proofs) - len(named)
        noun = "validation" if len(proofs) == 1 else "validations"
        tail = f", {more} more" if named and more > 0 else (f" ({len(proofs)})" if not named else "")
        what = f" {', '.join(named)}" if named else ""
        lines.append(f"{EXPOSURE_LEAD} conclusive exposure {noun}{what}{tail}.")
    return lines


def card_lines(match: Mapping[str, Any]) -> list[str]:
    """The lines a card carries: the version match, its proof, and when blind the plain statement.

    The action wording "the hosts are not known to be vulnerable" is never written when a
    running version below the fix or a conclusive exposure validation proves them vulnerable
    (#3245).
    """
    lines = [f"{LINE_LEAD} running {match['running']}; affected {match['affected']}; fixed {match['fixed']}."]
    lines.extend(_proof_lines(match))
    if match.get("blind"):
        reasons = blind_reasons(match) or ["versions not compared"]
        lines.append(f"{BLIND_LEAD} {', '.join(reasons)}.")
        if not match.get("exposure_proofs"):
            lines.append(BLIND_ACTION)
    return lines


def has_line(ask: Mapping[str, Any] | None) -> bool:
    """Whether an ask already states a version match (its context names it)."""
    return LINE_LEAD.casefold() in str((ask or {}).get("context") or "").casefold()


def complete_ask(ask: Mapping[str, Any], match: Mapping[str, Any]) -> dict[str, Any]:
    """*ask* with the version match lines first in its context (pure; an ask that has them is kept as is).

    The lines come first so the cut at the context limit takes the agent's
    text, never the version match.
    """
    out = dict(ask)
    if has_line(out):
        return out
    from app.services.decision_ask import fit, full_context, with_full_context

    head = "\n".join(card_lines(match))
    # The agent's own blindness lines say what the head now says: never twice (#1598).
    kept = [line for line in full_context(out).splitlines() if not _states_blindness(line)]
    rest = "\n".join(kept).strip()
    whole = f"{head}\n{rest}" if rest else head
    out["context"] = fit(whole, _MAX_CONTEXT_CHARS)
    # What the cut leaves out stays reachable under "Full context" (#2800).
    return with_full_context(out, whole)


def _states_blindness(line: str) -> bool:
    """Whether a context line repeats the blind statement or the blind action of :func:`card_lines`."""
    text = _clean(line).casefold()
    return text.startswith(BLIND_LEAD.casefold()) or text == BLIND_ACTION.casefold()


def case_id_of(correlation_key: object) -> uuid.UUID | None:
    """The case id of a remediation or mobilize gate key, else ``None`` (pure)."""
    if not isinstance(correlation_key, str):
        return None
    key = correlation_key.strip()
    for prefix in GATE_KEY_PREFIXES:
        if key.startswith(prefix):
            try:
                return uuid.UUID(key[len(prefix) :].strip())
            except ValueError:
                return None
    return None


async def match_for_case(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """The version match of an upgrade *case*, ``None`` for any other case."""
    from app.services import ctem_case_versions as case_versions

    if getattr(case, "remediation_kind", None) != "upgrade":
        return None
    validations = getattr(case, "validations", None)
    running = await case_versions.for_case(db, case)
    if not running or not running.get("versions"):
        # No asset reports the product: the case's own signals may name the running version (#3244).
        running = await case_versions.signal_versions_for_case(db, case) or running
    # #3485: a dependency case opened with no product label is named by the package its signals name.
    label = (running or {}).get("product_label") or case.product_label
    # The running versions a conclusive check read on the hosts complete the inventory's (#2980, #3245).
    running = with_validated_versions(running, validations)
    # No OpenCTI range here: the gate is written without a viewer's OpenCTI read; the comparison
    # with the fixed version and the exposure validations decide instead (#3245). A package case
    # whose signals name their vulnerable ranges (Dependabot, GitHub advisory, GitLab) states them (#4360).
    return version_match(
        running,
        product_label=label,
        fixed_version=case.fixed_version,
        affected=case_versions.affected_text((running or {}).get("fixed_ranges") or ()),
        validations=validations,
    )


async def complete_gate_ask(
    db: AsyncSession, correlation_key: object, ask: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """*ask* completed with the version match when it is a gate card of an upgrade case, else unchanged.

    A card the agent already gave the line keeps its own words. Never fails a
    work item write: a case that cannot be read leaves the ask as given.
    """
    if not ask or has_line(ask):
        return ask
    case_id = case_id_of(correlation_key)
    if case_id is None:
        return ask
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, case_id)
        match = await match_for_case(db, case) if case is not None else None
    except Exception:  # the card is written whatever the inventory answers
        logger.info("CTEM version match unavailable for %s", case_id, exc_info=True)
        return ask
    return ask if match is None else complete_ask(ask, match)
