# SPDX-License-Identifier: Apache-2.0

"""Recording a validation result on a case."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CLOSED_STATES, INCONCLUSIVE_RESULT, OPEN_STATES, VALIDATION_RESULTS, CtemCase
from app.services.ctem.assets import case_assets, case_check_evidence, signal_facts
from app.services.ctem.cases import (
    case_asset_table,
    case_status,
    case_topics,
    check_source,
    close_cancel,
    drift_titles,
    exposure_paths,
    pass_coverage,
    text_cut,
    undone_close,
)
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import clock, reopened_proof, validation_contract
from app.services.ctem.core.check_results import (
    ACTIVE_SOURCE,
    BEFORE_REOPENING,
    PASSING_RESULTS,
    RESCAN_KIND,
    RUN_ORDER_MAX,
    VALIDATION_EVIDENCE,
    VERSION_REMEDIATIONS,
)
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import accepted_risk_fixed, case_events
from app.services.ctem.scoping import acceptance_restore, case_history, pending_events
from app.services.inventory.record_links import link_bases

logger = logging.getLogger(__name__)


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
    if repeat and last.get(BEFORE_REOPENING) and not entry.get(BEFORE_REOPENING):
        # #7343: the case was reopened since: a new proof, the one before stays in the list.
        return [*validations, entry], False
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
    kept = text_cut.cut_whole(own, limit)
    lines = [kept] if kept else []
    for prefix, ids in generated:
        used = len("\n".join(lines))
        budget = limit - used - (len("\n- ") if lines else len("- "))
        if budget <= 0:
            break
        part = text_cut.part_within(prefix, ids, budget - 1)
        if part:
            lines.append(f"- {part}.")
    return {"note": "\n".join(lines), "truncated": len(kept) < len(own), "kept": len(kept), "total": len(own)}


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
    mapped = bool(exposure_paths.TECHNIQUE_ID.match(technique))
    if not (mapped or inject_id or title):
        return None
    return {
        **({"technique": technique} if mapped else {}),
        "status": str(raw.get("status") or "").upper()[:40],
        **({"inject_id": inject_id} if inject_id else {}),
        **({"title": title} if title else {}),
        **({"technique_played": True} if mapped and raw.get("technique_played") is True else {}),
    }


#: Why a passing test leaves a patch or upgrade case open (#7345), as the history says it.
TEST_PROVES_NO_FIX = "a passing test does not show that the fix is installed"
#: The same with what to send next, for the caller of the API or the tool alone.
TEST_PROVES_NO_FIX_NEXT = f"{TEST_PROVES_NO_FIX}: record evidence_type remediation once it is, on every device"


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
    devices = await case_asset_table.device_rows(db, case)
    sure = pass_coverage.names_a_device(entry)
    if devices is None:
        return {**pass_coverage.left_open((), held=sure), "unread": True}
    left = {d.name: d for d in devices if d.exposed}
    if not left:
        return None
    organization_id = case.organization_id
    named = await case_asset_table.named_by(db, organization_id, devices, entry)
    if not named and not sure:
        return pass_coverage.left_open(left, held=False)
    left = {name: d for name, d in left.items() if name not in named}
    for past in reversed(case.validations or []):
        if not left:
            return None
        failed = isinstance(past, Mapping) and case_check_evidence.proves_exposure(past)
        if not failed and not pass_coverage.proves(past, mitigation=bool(entry.get("mitigation_only"))):
            continue
        about = await case_asset_table.named_by(db, organization_id, devices, past)
        # #7343: a pass says nothing of a device the case was reopened for since.
        about -= {d.name for d in devices if reopened_proof.overruled_for(past, (d.name, *d.names))}
        at = case_check_evidence.own_date(past)
        if failed:
            # Nothing older clears a device this check found exposed.
            left = {
                name: replace(d, seen=max(d.seen or "", str(at))) if name in about else d for name, d in left.items()
            }
        else:
            left = {n: d for n, d in left.items() if n not in about or case_check_evidence.is_before(at, d.seen)}
    return pass_coverage.left_open(left, held=True) if left else None


async def _failed_on(db: AsyncSession, case: CtemCase, entry: Mapping[str, Any]) -> set[str] | None:
    """Every name of the devices the failed check *entry* names (#7343); ``None``: it may be about any of the case."""
    if not any(pass_coverage.names_of(entry)) or not any(
        pass_coverage.proves(v, mitigation=True) for v in case.validations or []
    ):
        return None
    devices = await case_asset_table.device_rows(db, case) or []
    named = await case_asset_table.named_by(db, case.organization_id, devices, entry)
    return {n for d in devices if d.name in named for n in (d.name, *d.names)} or None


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
    source: Mapping[str, Any] | None = None,
    actor: str = SYSTEM_ACTOR,
    actor_kind: str = "system",
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase:
    """Write a validation reference on *case* and move it: a pass proves, a fail reopens.

    ``run`` (#6849): what the platform needs to read the run it launched for the case
    (``ctem.validation.retest``), kept on the pending entry and on the final one of the same reference. An
    entry of a validation platform other than the native one is ``validation`` evidence whatever the
    writer said, never a source re-scan, and ``mitigation_only`` when that platform tests controls.

    ``source`` (#7475): the record of the platform the check was read on, ``{platform, type, id, url}``, kept as
    ``check_source.parse`` checks it. One that names no record is dropped; the check is recorded all the same.

    ``weakness`` (#4790), set by the agent that read the check: false when the check confirms
    the observation but finds no weakness in it (TLS 1.2 accepted beside TLS 1.3, under a rule
    that does not count TLS 1.2 as one). Such a check is written ``not_exposed`` with
    ``validation`` evidence: a ``failed`` result is refused with it, naming that path, so a
    benign confirmation never sends the case to remediation and its decision gate. Kept on the
    entry when given.

    ``control`` (#4772): the reachability control of a port check as
    ``reachability_control.parse_control`` returns it, kept on the entry; ``answered`` is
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
    cancelled (``close_cancel.cancel_on_close``, *actor_kind* ``user``, ``agent``
    or ``system``), an item a run holds kept for that run.

    ``running_versions`` (#2980): the ``{asset, product, version}`` the check read on the
    hosts, kept on the entry (:func:`running_version_rows`); a conclusive exposure or
    remediation entry that carries them verifies the case's running version
    (``validated_versions.validated_versions``) and its history event names them.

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
    such a pass is judged again.

    A reopening overrules the passes recorded before it (#7343): a failed check for the devices it names, else for the
    whole case. Evidence older than the reopening is recorded and closes nothing. The caller commits.
    """
    if result not in VALIDATION_RESULTS:
        raise rules.CaseRuleError(f"unknown validation result {result!r}")
    if not (provider or "").strip() or not (ref or "").strip():
        raise rules.CaseRuleError("a validation reference needs its provider and its id")

    platform = validation_contract.platform_of(provider)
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
        "note": text_cut.cut_whole(note or "", VALIDATION_NOTE_MAX) or None,
    }
    known_run = run or _run_of(case.validations or [], entry)
    if known_run:
        entry["run"] = dict(known_run)
    if (protocol_mismatch or "").strip():
        entry["protocol_mismatch"] = text_cut.cut_whole(protocol_mismatch or "", VALIDATION_DETAIL_MAX)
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
                t
                for t in _untested_ids(partial_scenario.get("not_tested"))
                if exposure_paths.TECHNIQUE_ID.match(t.upper())
            ],
            "summary": text_cut.cut_whole(str(partial_scenario.get("summary") or ""), VALIDATION_DETAIL_MAX) or None,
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
    if source and (record := check_source.parse(source, await link_bases(db))):
        entry[check_source.SOURCE] = record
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
            entry.setdefault("not_conclusive_reason", TEST_PROVES_NO_FIX_NEXT)
    elif evidence_type is not None:
        entry["evidence_type"] = evidence_type
    if conclusive is not None:
        entry["conclusive"] = bool(conclusive)
    order = [str(name).strip()[:120] for name in (run_order or []) if str(name).strip()][:RUN_ORDER_MAX]
    if order:
        entry["run_order"] = order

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
        entry[case_check_evidence.CHECKED_ASSETS] = dropped
    before = pass_coverage.same_reference(case.validations, entry)
    overruled = pass_coverage.overruled_by(case.validations, before, entry)
    if overruled:
        entry[BEFORE_REOPENING] = dict(overruled)
    # A pass that would close the case, or move it to mitigated (#7279).
    closes = (
        not overruled
        and pass_coverage.proves(entry, mitigation=True)
        and (case.state in OPEN_STATES or (case.state == "mitigated_watching" and not mitigation_only))
    )
    left: dict[str, Any] | None = None
    if closes:
        pass_coverage.keep_names(before, entry)
        left = await _left_open(db, case, entry)
        if left:
            entry[pass_coverage.LEFT_OPEN] = left
    held = bool(left and left["held"])
    kept, repeat = _upsert_validation(case.validations or [], entry)
    known = len(case_check_evidence.proven_devices(case.validations, case.remediation_kind))
    case.validations = kept[-50:]
    if len(case_check_evidence.proven_devices(case.validations, case.remediation_kind)) > known:
        # #7484: the check puts devices on the case: the next pass routes its owner over all of them.
        case.owner_routed = ""
    case.validation_plan = True
    if repeat and not (closes and before is not None and _judged_again(before, entry, held=held)):
        # The same outcome on the same reference again: the entry is refreshed, nothing moves (#1692).
        return case
    read = "; ".join(" ".join(p for p in (v["asset"], v["product"], v["version"]) if p) for v in versions)
    reasons = [
        pass_coverage.history_line(left) if left and held else "",
        pass_coverage.reopened_line(overruled) if overruled else "",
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
    elif entry.get("not_conclusive_reason"):
        reasons.append(TEST_PROVES_NO_FIX)
    reason_text = "; ".join(r for r in reasons if r)
    db.add(
        case_events.case_event(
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
    if case.state == "accepted_risk" and result in PASSING_RESULTS and conclusive is not False and not overruled:
        # #6841: a check that would resolve an open case resolves an accepted one, once all it was accepted for is fixed.
        accepted_fixed = not mitigation_only and await _accepted_risk_fixed(db, case, observed=observed, now=now)
    if result in PASSING_RESULTS and conclusive is False:
        pass  # inconclusive: recorded, the case keeps its state and its remediation (#1458)
    elif held or overruled:
        # #7279: a device this pass leaves out is still exposed. #7343: the case was reopened after this evidence.
        pass  # recorded, the case keeps its state
    elif result in PASSING_RESULTS:
        if mitigation_only and case.state in (*OPEN_STATES, "resolved"):
            if case.state != "mitigated_watching":
                db.add(case_history.transition(case, "mitigated_watching", now, evidence=evidence, actor=actor))
                case.resolution_kind = None
        elif case.state in (*OPEN_STATES, "mitigated_watching") or accepted_fixed:
            db.add(case_history.transition(case, "resolved", now, evidence=evidence, actor=actor))
            case.resolution_kind = "not_exposed" if result == "not_exposed" else "fixed"
            if accepted_fixed:
                await accepted_risk_fixed.end_entry(db, case, actor=actor, at=now, evidence=evidence)
            if events is not None:
                events.add(
                    case_topics.CASE_RESOLVED,
                    pending_events.case_data(case),
                    pending_events.event_id_of(case_topics.CASE_RESOLVED, case, at),
                )
        if (state_before in OPEN_STATES or accepted_fixed) and case.state in CLOSED_STATES:
            # The loop's own close waits on nobody, as a person's close (#3337).
            await close_cancel.cancel_on_close(db, case, state=case.state, actor=actor, actor_kind=actor_kind, now=now)
    elif result == "failed" and case.state in ("resolved", "mitigated_watching"):
        about = await _failed_on(db, case, entry)
        target, why = case_status.reopen_target(case), f"re-test failed: {evidence}"
        await undone_close.reopen_with_case(db, case, target, actor=actor, now=now)
        db.add(case_history.transition(case, target, now, reason=why, actor=actor, devices=about))
        case.resolution_kind = None
        if events is not None:
            events.add(
                case_topics.CASE_REOPENED,
                pending_events.case_data(case),
                pending_events.event_id_of(case_topics.CASE_REOPENED, case, at),
            )
    else:
        # A pending re-test puts the case in validation; a failed one on an open case back to remediation (#1503).
        moved = case_status.after_validation(case, now, result=result, actor=actor, evidence=evidence)
        if moved is not None:
            db.add(moved)
    if result == "failed":
        # #6700: a case titled "no open port seen yet" says what the check read.
        await drift_titles.retitle_drift_case(db, case, now=now)
    if events is not None:
        events.frame(case, "validation", now)
    return case


async def _accepted_risk_fixed(db: AsyncSession, case: CtemCase, *, observed: datetime | None, now: datetime) -> bool:
    """Whether a conclusive check, observed at *observed*, leaves nothing open of what *case* was accepted for (#6841)."""
    accepted_at = clock.as_utc(case.state_since)
    if observed is not None and accepted_at is not None and observed < accepted_at:
        why: str | None = "the check is older than the acceptance"
    else:
        why = await acceptance_restore.left_open(db, case, now=now, checked=True)
    if why:
        logger.info("CTEM #6841: a passing check leaves case %s accepted: %s", case.id, why)
    return why is None
