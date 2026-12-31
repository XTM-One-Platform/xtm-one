# SPDX-License-Identifier: Apache-2.0

"""A case's checks as one viewer reads them (#7475): their step, whether they are current, and the page of their proof.

- **Step** (:func:`steps`): ``exposure`` (the check says whether the weakness is there) or ``retest`` (it was made after
  the fix), from what the check proves and its date, never from ``kind`` alone. ``earlier`` marks a check older than the
  last reopening of the case, except the proof of the exposure that still stands (:func:`_standing_proof`).
- **Access** (:func:`readable_sources`, :func:`shown`, :func:`shown_events`, :func:`without_records`): a viewer who cannot read the platform of a
  check gets no id, reference or link of it, in the API answer itself, history included.
- **Links** (:func:`with_links`): the page of the record the check was read on, else the page of its one device, else the
  agent run that read it.

Display only: nothing here is stored, and no state, result or decision changes.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.suite_products import PRODUCT_IDS
from app.models.ctem_case import CLOSED_STATES
from app.services.ctem.assets import case_assets
from app.services.ctem.assets.asset_keys import asset_key
from app.services.ctem.cases import check_source
from app.services.ctem.cases.case_drift_declared import _newest_conclusive, _shows_exposed
from app.services.ctem.cases.validation_record import REMEDIATION_EVIDENCE
from app.services.ctem.core.check_results import BEFORE_REOPENING
from app.services.ctem.scoping import exposed_service
from app.services.ctem.scoping.exposure_rescan import PLAN_NOTE
from app.services.ctem.signals.signals import BUILT_IN_SOURCES
from app.services.inventory.record_links import link_bases, record_link

EXPOSURE, RETEST = "exposure", "retest"
#: What a check keeps for the platform's own use, never served.
_INTERNAL = (check_source.SOURCE,)
#: The parts of a launched run that name no record.
_RUN_FACTS = ("state", "reported")
#: The words the history writes before a check's provider and reference.
_CHECK_WORDS = "validation "
#: The shortest reference taken out of free text: a shorter one could be a common word.
_MIN_ID = 8


def _at(value: Any) -> datetime | None:
    return exposed_service.aware(value)


def _state_moves(events: Iterable[Any]) -> list[Any]:
    """The state events, oldest first."""
    dated = [e for e in events if e.kind == "state" and _at(e.at) is not None]
    return sorted(dated, key=lambda e: _at(e.at) or datetime.min)


def last_reopening(events: Iterable[Any]) -> tuple[datetime | None, datetime | None]:
    """``(reopened, closed)``: the last time the case was reopened, and the close that reopening ended."""
    closed: datetime | None = None
    found: tuple[datetime | None, datetime | None] = (None, None)
    for event in _state_moves(events):
        if event.to_value in CLOSED_STATES:
            closed = _at(event.at)
        elif event.from_value in CLOSED_STATES:
            # Any status that is not a closed one: an old entry may hold a name no longer in use.
            found = (_at(event.at), closed)
    return found


def is_earlier(check: Mapping[str, Any], reopened: datetime | None, closed: datetime | None) -> bool:
    """Whether *check* belongs to a time before the case was last reopened.

    The check that proved the exposure while the case was closed is why it was reopened: it stays current.
    """
    at = _at(check.get("at"))
    if at is None or reopened is None or at >= reopened:
        return False
    return not (_shows_exposed(dict(check)) and closed is not None and at >= closed)


def _standing_proof(checks: list[Mapping[str, Any]]) -> int | None:
    """The position of the newest conclusive check (#7451) when it proves the exposure, else ``None``.

    No newer check takes it back, so a close and a reopening after it leave it current. A pass counts here even when a
    reopening overruled it (#7343): the proof before it is not the last word on the exposure.
    """
    unmarked = [{k: v for k, v in check.items() if k != BEFORE_REOPENING} for check in checks]
    newest = _newest_conclusive(unmarked, None)
    if newest is None or not _shows_exposed(newest[1]):
        return None
    return next(i for i, check in enumerate(unmarked) if check is newest[1])


def steps(validations: Iterable[Any], events: Iterable[Any]) -> list[dict[str, Any]]:
    """Per check, in the stored order, its ``step`` and ``earlier`` (pure)."""
    events = list(events)
    reopened, closed = last_reopening(events)
    fixes = [at for e in events if e.kind == "applied_change" and (at := _at(e.at)) is not None]
    checks = [v for v in validations or () if isinstance(v, Mapping)]
    standing = _standing_proof(checks)
    marks = [i != standing and is_earlier(v, reopened, closed) for i, v in enumerate(checks)]
    proofs = [
        (at, earlier)
        for v, earlier in zip(checks, marks, strict=True)
        if _shows_exposed(dict(v)) and (at := _at(v.get("at"))) is not None
    ]
    out: list[dict[str, Any]] = []
    for check, earlier in zip(checks, marks, strict=True):
        at = _at(check.get("at"))
        evidence = check.get("evidence_type")
        # A fix of the time before the reopening is not the fix this check comes after.
        fixed = at is not None and any(f <= at and (earlier or reopened is None or f >= reopened) for f in fixes)
        proven = at is not None and any(p < at and past == earlier for p, past in proofs)
        retest = evidence == REMEDIATION_EVIDENCE or fixed or (evidence != EXPOSURE and proven)
        out.append({"step": RETEST if retest else EXPOSURE, "earlier": earlier})
    return out


def contradiction(validations: Any, events: Iterable[Any]) -> dict[str, str] | None:
    """``{closed_at, check_at}`` when the newest conclusive check (#7451) proves the exposure after a close no check made.

    A decision answered before ``closed_at`` is no longer the current answer. ``None`` otherwise.
    """
    newest = _newest_conclusive(validations, None)
    if newest is None or not _shows_exposed(newest[1]):
        return None
    closes = [
        at
        for e in _state_moves(events)
        if e.to_value in CLOSED_STATES
        and not str(e.evidence or "").startswith(_CHECK_WORDS)
        and (at := _at(e.at)) is not None
        and at < newest[0]
    ]
    return {"closed_at": closes[-1].isoformat(), "check_at": newest[0].isoformat()} if closes else None


def _platforms(check: Mapping[str, Any]) -> set[str]:
    """The platforms a viewer must read to see the record of *check*."""
    source = check_source.of_check(check) or {}
    named = {check_source.platform_key(check.get("provider")), str(source.get("platform") or "")}
    return {key for key in named if key and key not in BUILT_IN_SOURCES}


def may_read(check: Mapping[str, Any], view: Any) -> bool:
    """Whether *view* reads the platform of *check*; one that names no known platform has no source to protect."""
    modules = {key for key in PRODUCT_IDS if getattr(view, key, False)}
    return _platforms(check) <= modules | set(getattr(view, "check_sources", ()) or ())


def shown(check: Mapping[str, Any], view: Any) -> dict[str, Any]:
    """*check* as *view* is served it: without its record when the viewer cannot read the platform (pure)."""
    out = {k: v for k, v in check.items() if k not in _INTERNAL}
    if str(out.get("note") or "").startswith(PLAN_NOTE):
        # The platform's own sentence, stored with an issue number before #7475.
        out["note"] = PLAN_NOTE
    if may_read(check, view):
        return out
    # Its device names and versions stay: they are the case's own facts. Their ids in a platform are not.
    if isinstance(run := out.get("run"), Mapping):
        out["run"] = {k: run[k] for k in _RUN_FACTS if k in run}
    if isinstance(out.get("assets"), list):
        out["assets"] = [
            {k: v for k, v in a.items() if k != "source_ids"} if isinstance(a, Mapping) else a for a in out["assets"]
        ]
    source = check_source.of_check(check) or {}
    if isinstance(note := out.get("note"), str):
        for named in (source.get("url"), source.get("id"), str(check.get("ref") or "")):
            if named and len(named) >= _MIN_ID:
                note = note.replace(named, "restricted")
        out["note"] = note
    return {**out, "ref": "", "restricted": True}


def _pairs(validations: Any, events: Iterable[Any], view: Any) -> list[tuple[str, str]]:
    """The ``(provider, reference)`` this viewer is not served, longest reference first.

    The checks no longer kept on the case are read from their own history event.
    """
    checks = [v for v in validations or () if isinstance(v, Mapping)]
    for event in events:
        if event.kind == "validation":
            provider, _, ref = str(event.evidence or "").partition(":")
            checks.append({"provider": provider, "ref": ref})
    hidden = {(str(c.get("provider") or ""), str(c.get("ref") or "")) for c in checks if not may_read(c, view)}
    return sorted((p for p in hidden if p[1]), key=lambda p: (-len(p[1]), p))


def shown_events(
    served: list[dict[str, Any]], validations: Any, events: Iterable[Any], view: Any
) -> list[dict[str, Any]]:
    """The *served* history without the references of the checks this viewer cannot read (pure)."""
    pairs = _pairs(validations, events, view)
    if not pairs:
        return served

    def clean(text: Any) -> Any:
        if not isinstance(text, str):
            return text
        for provider, ref in pairs:
            text = text.replace(f"{_CHECK_WORDS}{provider} {ref}:", f"{_CHECK_WORDS}{provider}:")
            text = text.replace(f"{provider}:{ref}", provider)
            if len(ref) >= _MIN_ID:
                text = text.replace(ref, "restricted")
        return text

    return [{**e, "evidence": clean(e.get("evidence")), "reason": clean(e.get("reason"))} for e in served]


def served_checks(validations: Any, events: Iterable[Any], view: Any) -> list[dict[str, Any]]:
    """The checks of a case read, each with its step (pure)."""
    checks = [v for v in validations or () if isinstance(v, Mapping)]
    marks = steps(checks, events)
    return [{**shown(check, view), **mark} for check, mark in zip(checks, marks, strict=True)]


def without_records(answer: dict[str, Any], case: Any, rendered: Mapping[str, Any]) -> dict[str, Any]:
    """*answer* without the references of the checks *rendered* serves as restricted, wherever a read copied one (pure).

    The device table, the running versions and the version match each name a check by its provider and reference.
    Returns a copy when something is hidden: a kept device list is never changed in place.
    """
    checks = [v for v in getattr(case, "validations", None) or () if isinstance(v, Mapping)]
    hidden = {
        (str(c.get("provider") or "").strip().lower(), str(c.get("ref")).strip())
        for c, served in zip(checks, rendered.get("validations") or (), strict=False)
        if served.get("restricted") and c.get("ref")
    }
    if not hidden:
        return answer

    def clean(value: Any) -> Any:
        if isinstance(value, Mapping):
            out = {k: clean(v) for k, v in value.items()}
            ref = value.get("ref")
            if ref and (str(value.get("provider") or "").strip().lower(), str(ref).strip()) in hidden:
                out["ref"] = ""
            return out
        return [clean(v) for v in value] if isinstance(value, list | tuple) else value

    return {k: clean(v) for k, v in answer.items()}


async def readable_sources(db: AsyncSession, user_id: str, case: Any, view: Any) -> Any:
    """*view* with the platforms of the case's checks this viewer has an integration of. No remote call."""
    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration

    wanted: set[str] = set()
    for check in getattr(case, "validations", None) or ():
        if isinstance(check, Mapping):
            wanted |= _platforms(check) - set(PRODUCT_IDS)
    if not wanted:
        return view
    found = await db.execute(
        select(Integration.provider).where(await integration_visible_filter(db, user_id)).distinct()
    )
    held = {key for provider in found.scalars() for key in (provider, check_source.platform_key(provider))}
    return replace(view, check_sources=frozenset(wanted & held))


async def _runs(db: AsyncSession, user_id: str, refs: Collection[str]) -> set[str]:
    """The agent runs among *refs* this viewer may open."""
    from app.api.v1.helpers import run_visible_filter
    from app.models.assignment import AssignmentRun

    ids = [uuid.UUID(r) for r in refs]
    if not ids:
        return set()
    seen = select(AssignmentRun.id).where(AssignmentRun.id.in_(ids), run_visible_filter(uuid.UUID(str(user_id))))
    return {str(i) for i in (await db.execute(seen)).scalars()}


def _run_ref(check: Mapping[str, Any]) -> str | None:
    """The id of the agent run a check's reference names, else ``None``."""
    ref = str(check.get("ref") or "").strip()
    ref = ref.removeprefix("run:").removeprefix("run ").strip()
    return str(uuid.UUID(ref)) if check_source.is_uuid(ref) else None


def _names(check: Mapping[str, Any], case_assets_served: Any) -> list[str]:
    """The devices *check* names, else the case's only one."""
    named = [
        *(check.get("run_order") or ()),
        *(v.get("asset") for v in check.get("running_versions") or () if isinstance(v, Mapping)),
    ]
    names = [str(n) for n in named if n]
    if names:
        return names
    served = [str(a["name"]) for a in case_assets_served or () if isinstance(a, Mapping) and a.get("name")]
    return served if len(served) == 1 else []


def _device(names: Iterable[str], platform: str, resolved: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The id in *platform* of the one device *names* are, else ``None``: several devices are never guessed between."""
    ids: set[str] = set()
    for name in names:
        rows = (resolved.get(asset_key(name)[:300]) or {}).get("source_ids") or ()
        ids |= {str(r["external_id"]) for r in rows if check_source.platform_key(r.get("source")) == platform}
    return next(iter(ids)) if len(ids) == 1 else None


async def with_links(db: AsyncSession, user_id: str, case: Any, rendered: dict[str, Any], view: Any) -> None:
    """Write on the served checks of *case* the page each one opens: ``link`` ``{url, opens, type, platform}``.

    ``opens`` is ``record`` (the proof itself), ``device`` (only the device it is about) or ``run`` (the agent run that
    read it). A check with no reliable page, or whose platform the viewer cannot read, carries none.
    """
    checks = [v for v in getattr(case, "validations", None) or () if isinstance(v, Mapping)]
    served = rendered.get("validations") or []
    pairs = [(c, s) for c, s in zip(checks, served, strict=False) if may_read(c, view)]
    if not pairs:
        return
    bases = await link_bases(db)
    left: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for check, row in pairs:
        source = check_source.of_check(check)
        link = (
            record_link(
                source["platform"], source.get("type", ""), source.get("id", ""), bases, sent_url=source.get("url")
            )
            if source
            else None
        )
        if link is not None and source is not None:
            row["link"] = {"url": link.url, "opens": link.opens, "type": source["type"], "platform": source["platform"]}
        else:
            left.append((check, row))
    runs = await _runs(db, user_id, {r for c, _ in left if (r := _run_ref(c))})
    named: dict[int, tuple[str, list[str]]] = {}
    for index, (check, row) in enumerate(left):
        if (ref := _run_ref(check)) in runs:
            row["link"] = {"url": f"/operations/executions/{ref}", "opens": "run", "type": "run", "platform": "xtm_one"}
        platform = check_source.platform_key(check.get("provider"))
        # A module's check is a run of its own, never "the device": its page is its record's or none.
        if platform and platform not in BUILT_IN_SOURCES and platform not in PRODUCT_IDS:
            named[index] = (platform, _names(check, rendered.get("assets")))
    names = sorted({n for _, found in named.values() for n in found})
    if not names:
        return
    resolved = await case_assets.resolve_names(db, getattr(case, "organization_id", None), names) or {}
    for index, (platform, of_check) in named.items():
        device = _device(of_check, platform, resolved)
        link = record_link(platform, "device", device, bases) if device else None
        if link is not None:
            row = left[index][1]
            page = {"url": link.url, "opens": link.opens, "type": "device", "platform": platform}
            # Beside the run that read it when there is one: the run says how, the device says on what.
            row["device_link" if row.get("link") else "link"] = page
