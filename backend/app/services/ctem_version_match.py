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
import hashlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_version_missing as version_missing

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
#: names (``ctem_signals.provider_names``): the keys only a validation stores (#4818).
_PROVIDER_NAMES = {
    "openaev": "OpenAEV",
    "opencti": "OpenCTI",
    "opencrq": "OpenCRQ",
}


def reader_provider_name(key: object) -> str:
    """The name a person reads on a card for a validation provider key, never the raw key (#3262, #4818).

    A known key reads as its product, a signal provider its ``ctem_signals.provider_names`` name, a vendor
    or product form read through ``ctem_signals.canonical_provider`` (#5629: ``microsoft_defender`` and
    ``microsoft_defender_tvm`` read "Microsoft Defender XDR", the integration's name); an unknown lower-case key is humanized,
    underscores and dashes to spaces in title case (``some_tool`` reads "Some Tool"); a name
    already written with capitals reads as written. A source several providers saw reads each
    name, comma-separated. Pure.
    """
    from app.services.ctem_signals import canonical_provider, provider_keys, provider_names

    text = _clean(key)
    names: list[str] = []
    signal_names = provider_names()
    for part in provider_keys(text) if "+" in text else [text]:
        known = _PROVIDER_NAMES.get(part.casefold()) or signal_names.get(canonical_provider(part))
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
        # #6705: the case reaches assets it does not list, and the product is not on the fix everywhere.
        and running.get("product_on_fixed") is not False
        # #6705: nor while a name of the case is several assets and only some of them were read.
        and not running.get("shared_name_unread")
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


def _without_removed(
    read: list[dict[str, str]], validations: Any, table: Mapping[str, Any] | None
) -> list[dict[str, str]]:
    """*read* without the versions of a device a newer check proved clean with no version to give (pure, #6839).

    The rule is the one of the case's asset *table* (``ctem_case_check_evidence.clearing_check``). With no table the
    size of the case is not known, and only a check that names the device counts. A mitigation removes no version.
    """
    from app.services import ctem_case_check_evidence as evidence

    rows = list((table or {}).get("rows") or [])
    by_name: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        for name in (row.get("name"), *(row.get("aliases") or ())):
            by_name.setdefault(evidence.name_key(name), row)
    total = evidence.assets_of_table(table) if table else None
    gone: dict[str, bool] = {"": False}
    for name in {evidence.name_key(r["asset"]) for r in read} - set(gone):
        row = by_name.get(name)
        check = evidence.clearing_check(
            validations, row or {"name": name}, total=total if row else None, case_names=by_name
        )
        gone[name] = check is not None and check["result"] != evidence.MITIGATED
    return [r for r in read if not gone[evidence.name_key(r["asset"])]]


def with_validated_versions(
    running: Mapping[str, Any] | None,
    validations: Any,
    *,
    remediation_kind: str | None = None,
    table: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """*running* (``ctem_case_versions.for_case``) completed with what conclusive validations read (pure, #2980).

    The inventory's answer is kept as is; the validated rows are served under ``validated``
    and, when the inventory knows no version, become ``versions`` (one per version, its asset
    count, ``sources`` ``["validation"]``), so :func:`version_match` is no longer blind on the
    running side. Those rows and the totals keep the shape ``ctem_case_versions.for_case``
    serves (``sources`` a list, ``version_count``, ``more_versions``): the case page reads
    every row's ``sources`` (#3316). ``None`` stays ``None`` when no validation read a version.

    #6839: on a patch or upgrade case (*remediation_kind*), a version a newer check proved gone from its device is not
    running any more; *table* is the case's asset table, which says which devices the case holds
    (:func:`_without_removed`).
    """
    from app.services.ctem.core.check_results import VERSION_REMEDIATIONS

    read = validated_versions(validations)
    if read and str(remediation_kind or "") in VERSION_REMEDIATIONS:
        read = _without_removed(read, validations, table)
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


def verdict(state: Mapping[str, Any] | None) -> dict[str, Any]:
    """The marker fields of a case row from its marks (``ctem_version_missing.marks_of``; pure, #2004, #6705).

    ``version_unverified`` and ``version_unverified_reason`` are the agents' reading; the screens read
    ``version_unverified_code`` (``not_reported`` or ``not_known``) and ``version_missing``, what is missing.
    """
    missing = version_missing.missing_of(state) if state else None
    if missing is None:
        return {
            "version_unverified": False,
            "version_unverified_reason": None,
            "version_unverified_code": None,
            "version_missing": None,
        }
    not_known = missing["versions"]
    return {
        "version_unverified": True,
        "version_unverified_reason": (
            f"{UNVERIFIED_NOT_KNOWN} {', '.join(not_known)}" if not_known else UNVERIFIED_NOT_REPORTED
        ),
        "version_unverified_code": version_missing.NOT_KNOWN if not_known else version_missing.NOT_REPORTED,
        "version_missing": missing,
    }


def unverified_reason(issues: Any, validations: Any = None) -> str | None:
    """Why the running version of a case with these open members is not verified, else ``None`` (pure, #2004).

    An installed version OpenCTI cannot place (outcome ``unknown``), or a device a member names with no running
    version that no other member and no conclusive validation (#2980) gives (#6705, per device). Nothing is
    discarded and nothing is derived from versions: membership, priority and SLA are unchanged.
    """
    members = list(issues or ())
    reason = verdict(version_missing.marks_of(members, members, validations))["version_unverified_reason"]
    return str(reason) if reason else None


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

#: #6303: seconds the case read waits for the same answers: it serves one case, not a page.
CASE_READ_BUDGET_SECONDS = 10.0

#: #6247: ``memo key -> (monotonic time, answer)`` of the reads that answered. Shared by every viewer: a key
#: names everything its answer depends on, and nothing in an answer depends on who reads.
_read_memo: dict[tuple[str, str], tuple[float, Any]] = {}
#: #6247: the read of each memo key in flight on this worker, shared by every read that wants it. One read may
#: answer several keys (the facts of a page, #6705): it answers ``{key: answer}``.
_reads_in_flight: dict[tuple[str, str], asyncio.Task[dict[tuple[str, str], Any]]] = {}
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


def _held(key: tuple[str, str], now: float) -> tuple[bool, Any]:
    held = _read_memo.get(key)
    if held is None or now - held[0] >= READ_MEMO_SECONDS:
        return False, None
    return True, held[1]


def _keep(key: tuple[str, str], answer: Any) -> None:
    if key not in _read_memo and len(_read_memo) >= _READ_MEMO_MAX:
        _read_memo.clear()
    _read_memo[key] = (time.monotonic(), answer)


def _read_later(
    keys: list[tuple[str, str]], read: Callable[[AsyncSession], Awaitable[dict[tuple[str, str], Any]]]
) -> asyncio.Task[dict[tuple[str, str], Any]]:
    """The read answering *keys*, one per memo key on this worker, in its own session (#6247).

    It outlives the request that started it: its answers are kept for the next read. A failure is
    never kept, so the next read tries again.
    """

    async def run() -> dict[tuple[str, str], Any]:
        async with _slots(), _open_session() as own:
            answers = await read(own)
        for key, answer in answers.items():
            _keep(key, answer)
        return answers

    task = asyncio.create_task(run(), name=f"ctem-list-inventory-read:{keys[0][0]}")
    for key in keys:
        _reads_in_flight[key] = task

    def done(t: asyncio.Task[dict[tuple[str, str], Any]]) -> None:
        for key in keys:
            _reads_in_flight.pop(key, None)
        if not t.cancelled() and t.exception() is not None:
            logger.warning(
                "CTEM cases: version read of case %s (%d reads) failed", keys[0][0], len(keys), exc_info=t.exception()
            )

    task.add_done_callback(done)
    return task


def _inventory_later(key: tuple[str, str], case: SimpleNamespace) -> asyncio.Task[dict[tuple[str, str], Any]]:
    """The inventory read of *case*, its devices included (#6705): the one in flight, else a new one."""
    from app.services import ctem_case_versions as case_versions

    async def read(own: AsyncSession) -> dict[tuple[str, str], Any]:
        answer = await case_versions.for_case(own, case, with_devices=True)
        return {key: await case_versions.with_builds_off_line(own, case, answer)}

    return _reads_in_flight.get(key) or _read_later([key], read)


def _without_fix_later(key: tuple[str, str], case: SimpleNamespace) -> asyncio.Task[dict[tuple[str, str], Any]]:
    """The inventory read of a patch *case* with no known fix, which :func:`_inventory_later` never reads (#6705)."""
    from app.services import ctem_case_versions as case_versions

    async def read(own: AsyncSession) -> dict[tuple[str, str], Any]:
        return {key: await case_versions.versions_without_fix(own, case)}

    return _reads_in_flight.get(key) or _read_later([key], read)


async def shared_for_case(case: Any) -> dict[str, Any] | None:
    """``ctem_case_versions.for_case`` of *case* for the case read, shared with the list reads (#6303).

    The answer kept per case version (``updated_at``) for :data:`READ_MEMO_SECONDS` serves it at once;
    else the one read in flight for that version on this worker is joined, or started in a session of
    its own (:func:`_read_later`, at most :data:`READ_CONCURRENCY` at once), so concurrent opens of a
    case and the list never read the same inventory twice nor hold the request's connection through it.
    The case read waits for the answer (it serves the versions); a failed read raises, as ``for_case``
    did on the request session, and is never kept. The caller gets a copy it may change.
    """
    from app.services.ctem_case_versions import without_devices

    snapshot = _case_snapshot(case)
    key = _memo_key(snapshot)
    hit, answer = _held(key, time.monotonic())
    if not hit:
        answer = (await asyncio.shield(_inventory_later(key, snapshot)))[key]
    return copy.deepcopy(without_devices(answer))


def _facts_key(case: Any, names: set[str]) -> tuple[str, str]:
    """The memo key of a case's facts: they depend on the names asked for, which are the viewer's (#6705)."""
    case_id, stamp = _memo_key(case)
    return case_id, f"{stamp}|facts|{hashlib.sha256(chr(0).join(sorted(names)).encode()).hexdigest()}"


async def reconcile_rows_unverified(
    db: AsyncSession, rows: list[dict[str, Any]], *, budget: float | None = None
) -> list[str]:
    """Clear on the rows the devices whose running version the inventory or a finding gives (in place, #5903, #6705).

    A row computes its marks from its members and validations alone (``ctem_cases_view.summary``, under
    ``ctem_version_missing.MARKS``, taken off here). Both list reads (``list_ctem_cases`` and the REST list) call
    this on the page they return, and both case reads on their one case, so a case reads the same everywhere.
    Only the marked rows are read: their cases in one query on *db*, then the facts of the whole page
    (``ctem_version_missing.read_facts``: their findings in one statement) and the inventory of each case.

    #6247: those reads never run on *db* nor once per request: each answer is kept per case version
    (``updated_at``) for :data:`READ_MEMO_SECONDS` and shared by every concurrent read (one read in flight per
    case on the worker), each in a session of its own, at most :data:`READ_CONCURRENCY` at once. The page waits
    *budget* seconds (:data:`READ_BUDGET_SECONDS`) at most. A row still marked with a read that failed or did not
    answer says so: ``version_inventory_unread`` (:data:`UNREAD_FAILED` or :data:`UNREAD_PENDING`). Answers the
    ids of those rows, which the response lists (``versions_unread``).
    """
    states = [(row, state) for row in rows if (state := row.pop(version_missing.MARKS, None)) and row.get("id")]
    if not states:
        return []
    from sqlalchemy import select

    from app.models.ctem_case import CtemCase
    from app.services.ctem_case_versions import patch_products

    ids = [uuid.UUID(str(row["id"])) for row, _state in states]
    cases = {
        str(c.id): _case_snapshot(c) for c in (await db.execute(select(CtemCase).where(CtemCase.id.in_(ids)))).scalars()
    }
    found = [(row, state, case) for row, state in states if (case := cases.get(str(row["id"]))) is not None]
    now = time.monotonic()
    held: dict[tuple[str, str], Any] = {}
    pending: dict[tuple[str, str], asyncio.Task[dict[tuple[str, str], Any]]] = {}

    def wanted(key: tuple[str, str]) -> bool:
        """Whether *key* is still to read: neither kept, nor in flight, nor asked by another row."""
        hit, answer = _held(key, now)
        if hit:
            held[key] = answer
        elif key in _reads_in_flight:
            pending[key] = _reads_in_flight[key]
        return key not in held and key not in pending

    # The facts first: one read for the page, never behind the inventory reads of its cases.
    asked = {str(case.id): version_missing.wanted_names(state) for _row, state, case in found}
    facts_keys = {case_id: _facts_key(cases[case_id], names) for case_id, names in asked.items()}
    missing = {case_id: key for case_id, key in facts_keys.items() if wanted(key)}
    if missing:

        async def read_facts(own: AsyncSession) -> dict[tuple[str, str], Any]:
            answers = await version_missing.read_facts(own, {c: cases[c] for c in missing}, asked)
            return {missing[case_id]: answer for case_id, answer in answers.items()}

        task = _read_later(list(missing.values()), read_facts)
        pending.update(dict.fromkeys(missing.values(), task))
    inventory_keys: dict[str, tuple[str, str]] = {}
    for _row, _state, case in found:
        case_id, stamp = _memo_key(case)
        no_fix = case.remediation_kind == "patch" and not patch_products(case)
        key = inventory_keys[case_id] = (case_id, f"{stamp}|no-fix" if no_fix else stamp)
        if wanted(key):
            pending[key] = (_without_fix_later if no_fix else _inventory_later)(key, case)
    if pending:
        # ``asyncio.wait`` never cancels on its timeout: a read past the budget goes on and serves the next read.
        await asyncio.wait(set(pending.values()), timeout=READ_BUDGET_SECONDS if budget is None else budget)
    unread: list[str] = []
    for row, state, case in found:
        case_id = str(case.id)
        answers: list[Any] = []
        why: str | None = None
        for key in (facts_keys[case_id], inventory_keys[case_id]):
            answer = held.get(key)
            task_of = pending.get(key)
            if task_of is not None:
                if not task_of.done():
                    why = UNREAD_PENDING
                elif task_of.cancelled() or task_of.exception() is not None:
                    why = why or UNREAD_FAILED
                else:
                    answer = task_of.result().get(key)
            answers.append(answer)
        version_missing.clear(state, answers[0], version_missing.inventory_versions(answers[1]))
        row.update(verdict(state))
        if why and row["version_unverified"]:
            row["version_inventory_unread"] = why
            unread.append(str(row["id"]))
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
    running = with_validated_versions(running, validations, remediation_kind=case.remediation_kind)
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
