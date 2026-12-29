# SPDX-License-Identifier: Apache-2.0

"""The title of an exposure case says what was read on the asset, never an exposure nobody observed (#6700).

A new asset is a reason to look, not an exposure. A case opened on one was titled ``Close the exposure of New
internet-facing host ... seen by OpenAEV``. Here the title is built from the asset name and from what was read:

- nothing read open: ``Check new host <name>: no open port seen yet``;
- a port an active check read open: ``Close the exposure of <name>: 443/tcp open``;
- an exposure a check proved, no port named: ``Close the exposure of <name>``;
- a port only a passive source reported, or an exposure no conclusive check proved: ``Check new host <name>: 443/tcp
  reported, not confirmed by an active check``.

A check proves the exposure by the rule the case page reads (``ctem_case_check_evidence.proves_exposure``): a
conclusive one does, passive or not.

"Nothing read open" is the scope gate's own answer (``awaits_open_port`` and ``records_no_exposure``). A case follows
what is read later: :func:`retitle_drift_case` when a check is recorded on it, :func:`retitle_open_drift_cases` once
per sweep. Only a title the platform wrote is replaced: it is recognised by building it again from the signal, or by
the platform's own ``title`` event. A title someone set, or the one of a declared host
(``ctem_case_drift_declared``), is kept.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services import ctem_exposure_read as read
from app.services.ctem.signals import listed_assets
from app.services.ctem.signals.listed_assets import OPEN_PORT_UNNAMED

if TYPE_CHECKING:
    from app.services.ctem_case_loop import PendingEvents
    from app.services.ctem_sweep_round import PassRun

logger = logging.getLogger(__name__)

DRIFT_PATH = read.LISTED_PATH
CLOSE_EXPOSURE = "close_exposure"
#: Why the platform wrote such a title again.
RETITLED = "what was read open on the asset"
#: The source of a host the attack-surface pass found.
SURFACE_SOURCE = "attack_surface"
TITLE_MAX = 300
NAME_MAX = 150
#: Ports a title names.
PORTS_NAMED = 3
#: Signals and cases read per statement.
CHUNK = 500

_CLOSE = "Close the exposure of "
_NOT_CONFIRMED = "reported, not confirmed by an active check"
#: How every title this module writes or replaces begins: narrows the sweep's read, never decides.
_LEADS = (_CLOSE, "Check new ", "Check a new ", "Check unknown ", "Check an unknown ")


@dataclass(frozen=True)
class Subject:
    """The asset a title is about."""

    #: ``new host``, ``new web application``, ``unknown asset``.
    noun: str
    #: Its name, empty when the source gave none.
    name: str
    #: What the title says while nothing was read open.
    nothing: str = "no open port seen yet"

    def check(self, tail: str) -> str:
        article = "an" if self.noun.startswith("unknown") else "a"
        shown = f"{self.noun} {self.name}" if self.name else f"{article} {self.noun}"
        return f"Check {shown}: {tail}"[:TITLE_MAX]

    def close(self, tail: str = "") -> str:
        article = "an" if self.noun.startswith("unknown") else "a"
        return f"{_CLOSE}{self.name or f'{article} {self.noun}'}{f': {tail}' if tail else ''}"[:TITLE_MAX]


@dataclass(frozen=True)
class Reading:
    """What was read on the asset of a case."""

    #: Ports an active check read open.
    open_ports: tuple[str, ...] = ()
    #: A conclusive check proved the exposure, passive or not.
    proven: bool = False
    #: Ports only a passive source named.
    reported_ports: tuple[str, ...] = ()
    #: An exposure only an inconclusive check reported.
    reported: bool = False


def _evidence(signal: Any) -> dict[str, Any]:
    evidence = getattr(signal, "evidence", None)
    return evidence if isinstance(evidence, dict) else {}


def _name(signal: Any) -> str:
    """The name of the asset *signal* is about, empty rather than the id of an OpenAEV object (pure)."""
    from app.services.ctem_object_references import evidence_names, object_reference

    ref = " ".join(str(getattr(signal, "subject_ref", None) or "").split())
    if object_reference(ref) is None:
        return ref[:NAME_MAX]
    return next(iter(evidence_names(ref, _evidence(signal))), "")[:NAME_MAX]


def _is_listed(signal: Any) -> bool:
    return read.is_listed_asset(
        getattr(signal, "source_provider", None), getattr(signal, "trigger_path", None), _evidence(signal)
    )


def nothing_read_open(signal: Any) -> bool:
    """Whether no exposure is recorded on *signal*: the two tests of the scope gate (pure)."""
    from app.services import ctem_scope_gate as gate

    facts = gate.SignalFacts(
        trigger_path=str(getattr(signal, "trigger_path", None) or ""),
        lens=str(getattr(signal, "lens", None) or ""),
        subject_kind=str(getattr(signal, "subject_kind", None) or ""),
        subject_ref=str(getattr(signal, "subject_ref", None) or ""),
        source_provider=str(getattr(signal, "source_provider", None) or ""),
        subject_label=getattr(signal, "subject_label", None),
        evidence=_evidence(signal),
    )
    return gate.awaits_open_port(facts) or gate.records_no_exposure(facts)


def subject_of(signal: Any) -> Subject | None:
    """The asset an attack-surface drift is about, ``None`` for a signal this module does not title (pure)."""
    from app.services.ctem_signal_listeners import ASSET_REACHABLE
    from app.services.ctem_signals import provider_name

    if getattr(signal, "trigger_path", None) != DRIFT_PATH or getattr(signal, "subject_kind", None) != "asset":
        return None
    evidence = _evidence(signal)
    if read.is_unknown_asset(evidence):
        source = provider_name(getattr(signal, "source_provider", None))
        return Subject("unknown asset", _name(signal), f"only {source or 'one source'} knows it")
    if _is_listed(signal):
        noun = ASSET_REACHABLE.get(str(evidence.get("asset_category") or "").upper(), "asset")
        return Subject(f"new {noun}", _name(signal))
    if any(evidence.get(key) for key in ("new_port", "port", "crypto_change")) or "ports" not in evidence:
        return None
    return Subject("new host" if evidence.get("source") == SURFACE_SOURCE else "new asset", _name(signal))


def _ports_text(ports: Sequence[str]) -> str:
    shown = ", ".join(ports[:PORTS_NAMED])
    return f"{shown} and {len(ports) - PORTS_NAMED} more" if len(ports) > PORTS_NAMED else shown


def title_of(subject: Subject, reading: Reading) -> str:
    """The title of a case on *subject* once *reading* is known (pure)."""
    if reading.open_ports:
        return subject.close(f"{_ports_text(reading.open_ports)} open")
    if reading.proven:
        return subject.close()
    if reading.reported_ports:
        return subject.check(f"{_ports_text(reading.reported_ports)} {_NOT_CONFIRMED}")
    if reading.reported:
        return subject.check(f"exposure {_NOT_CONFIRMED}")
    return subject.check(subject.nothing)


def reading_of(
    signal: Any,
    *,
    members: Iterable[Any] = (),
    validations: Iterable[Any] = (),
    found: Iterable[Mapping[str, Any]] = (),
) -> Reading:
    """What was read on the asset of *signal* (pure).

    *members*: the other signals of its case; *validations*: the checks recorded on the case; *found*: the open ports
    of the active OpenAEV findings on the asset, as ``ctem_exposure_hold.finding_ports`` gives them. The ports on an
    asset OpenAEV listed come from its active scans; the ports on any other surface signal from a passive source.
    """
    from app.services.ctem.core.check_results import VALIDATION_EVIDENCE
    from app.services.ctem_case_check_evidence import proves_exposure

    listed = _is_listed(signal)
    active: dict[str, Any] = (
        {listed_assets.PORTS: read.named_ports(_evidence(signal))} if listed else {listed_assets.PORTS: []}
    )
    proven = listed and _evidence(signal).get(OPEN_PORT_UNNAMED) is True
    reported = False
    checked: list[Mapping[str, Any]] = list(found)
    for entry in validations:
        if not isinstance(entry, Mapping) or entry.get("result") != "failed":
            continue
        if not proves_exposure(entry):
            # A failed detection test says a control missed, never that the asset is exposed.
            reported = reported or entry.get("evidence_type") != VALIDATION_EVIDENCE
            continue
        proven = True
        if entry.get("source_mode") == "active":
            # #4306: a port is said open only when an active check read it.
            checked += [p for v in entry.get("open_ports") or [] if (p := read.parse_port_value(v)) is not None]
    active = read.with_ports(active, checked) or active
    open_ports = read.named_ports(active)
    numbers = {p.split("/", 1)[0] for p in open_ports}
    passive = [] if listed else read.named_ports(_evidence(signal))
    for member in members:
        if member is not signal and not _is_listed(member):
            passive += read.named_ports(_evidence(member))
    return Reading(
        open_ports=tuple(open_ports),
        proven=proven,
        reported_ports=tuple(p for p in dict.fromkeys(passive) if p.split("/", 1)[0] not in numbers),
        reported=reported,
    )


def opening_title(signal: Any) -> str | None:
    """The title of the case *signal* opens, ``None`` when the general rule titles it (pure)."""
    subject = subject_of(signal)
    if subject is None:
        return None
    if not _is_listed(signal) and not read.is_unknown_asset(_evidence(signal)) and not nothing_read_open(signal):
        # A host a source saw answering keeps the general title.
        return None
    return title_of(subject, reading_of(signal))


def platform_titles(signal: Any, reading: Reading) -> set[str]:
    """Every title the platform may have written on the case of *signal* up to *reading* (pure).

    The general title over the signal's label, before and after a port was appended to it, and each title of this
    module. The general title of a host a source saw answering is not one to replace.
    """
    from app.services.ctem_exposure_hold import label_without_ports

    subject = subject_of(signal)
    if subject is None:
        return set()
    states = [Reading(), Reading(proven=True), Reading(reported=True)]
    for ports in (reading.open_ports, reading.reported_ports):
        for count in range(1, len(ports) + 1):
            states += [Reading(open_ports=ports[:count]), Reading(reported_ports=ports[:count])]
    titles = {title_of(subject, state) for state in states}
    if opening_title(signal) is not None:
        label = str(getattr(signal, "subject_label", None) or getattr(signal, "subject_ref", None) or "").strip()
        # The source's own line was the label of the cases opened before #4307.
        source_line = " ".join(str(_evidence(signal).get("openaev_message") or "").split())
        titles |= {f"{_CLOSE}{text}"[:TITLE_MAX] for text in (label, label_without_ports(label), source_line) if text}
    return titles


def _wanted(case: Any, signals: Sequence[Any], ports: Mapping[str, list[dict[str, Any]]]) -> tuple[str, bool] | None:
    """``(title, recognised)`` of *case*, ``None`` when it is right or not ours (pure).

    *recognised* is whether the title it carries is one the platform builds from the signal.
    """
    best: tuple[str, bool] | None = None
    for signal in signals:
        subject = subject_of(signal)
        if subject is None:
            continue
        reading = reading_of(
            signal,
            members=signals,
            validations=case.validations or [],
            found=ports.get(str(getattr(signal, "id", "")), []),
        )
        title = title_of(subject, reading)
        if title == case.title:
            return None
        if case.title in platform_titles(signal, reading):
            return title, True
        best = best or (title, False)
    return best


async def _replaceable(db: AsyncSession, case: CtemCase, recognised: bool) -> bool:
    """Whether the title *case* carries is the platform's: built from the signal, or written by this module."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    if recognised:
        return not await loop._title_set_by_someone(db, case)
    event = CtemCaseEvent
    query = (
        select(event.actor, event.to_value, event.reason)
        .where(event.case_id == case.id, event.kind == "title")
        .order_by(event.at.desc())
        .limit(1)
    )
    last = (await db.execute(query)).first()
    return last is not None and tuple(last) == (SYSTEM_ACTOR, case.title, RETITLED)


async def _signals_of(db: AsyncSession, case_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[CtemSignal]]:
    from app.services.ctem_scope_gate import SURFACE_PATHS

    out: dict[uuid.UUID, list[CtemSignal]] = {}
    for start in range(0, len(case_ids), CHUNK):
        rows = await db.execute(
            select(CtemSignal)
            .where(CtemSignal.case_id.in_(case_ids[start : start + CHUNK]), CtemSignal.trigger_path.in_(SURFACE_PATHS))
            .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        )
        for signal in rows.scalars():
            if signal.case_id is not None:
                out.setdefault(signal.case_id, []).append(signal)
    return out


async def _found_ports(db: AsyncSession, signals: Iterable[CtemSignal]) -> dict[str, list[dict[str, Any]]]:
    """The open ports of the active OpenAEV findings on each listed asset, by signal id."""
    from app.services.ctem_exposure_hold import recorded_ports

    by_org: dict[uuid.UUID, list[CtemSignal]] = {}
    for signal in signals:
        if _is_listed(signal) and signal.source_external_id:
            by_org.setdefault(signal.organization_id, []).append(signal)
    out: dict[str, list[dict[str, Any]]] = {}
    for organization_id, listed in by_org.items():
        for start in range(0, len(listed), CHUNK):
            out.update(await recorded_ports(db, organization_id, listed[start : start + CHUNK]))
    return out


async def retitle_drift_case(db: AsyncSession, case: CtemCase, *, now: datetime | None = None) -> bool:
    """Bring the title of *case* to what its checks read; whether it changed. Never raises. The caller commits."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_patch_case_title import set_case_title

    if case.remediation_kind != CLOSE_EXPOSURE or getattr(case, "trigger_path", None) != DRIFT_PATH:
        return False
    if case.state not in OPEN_STATES:
        return False
    try:
        await db.flush()
        async with db.begin_nested():
            signals = (await _signals_of(db, [case.id])).get(case.id, [])
            wanted = _wanted(case, signals, await _found_ports(db, signals))
            if wanted is None or not await _replaceable(db, case, wanted[1]):
                return False
            return await set_case_title(
                db, case, wanted[0], actor=SYSTEM_ACTOR, reason=RETITLED, now=now or datetime.now(UTC)
            )
    except Exception:
        logger.warning("CTEM case %s: its title was not brought to what was read", case.id, exc_info=True)
        return False


async def retitle_open_drift_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """The sweep's pass: bring the open cases still carrying a platform title to what was read; how many changed.

    A few reads whatever the number of cases, then one lock per title to change. With *deadline* it stops before the
    next one, each committed, and says so to *run* (#6914): what is left is changed by the next pass. A case another
    writer holds is skipped.
    """
    now = now or datetime.now(UTC)
    rows = await db.execute(
        select(CtemCase).where(
            CtemCase.vertical == vertical,
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
            CtemCase.remediation_kind == CLOSE_EXPOSURE,
            CtemCase.trigger_path == DRIFT_PATH,
            or_(*(CtemCase.title.startswith(lead, autoescape=True) for lead in _LEADS)),
        )
    )
    cases = list(rows.scalars())
    if not cases:
        return 0
    signals = await _signals_of(db, [c.id for c in cases])
    ports = await _found_ports(db, [s for own in signals.values() for s in own])
    wanted = {c.id: found for c in cases if (found := _wanted(c, signals.get(c.id, []), ports)) is not None}
    # A title not built from the signal is ours only when this module's own event wrote it: read once for all.
    unsure = {c.id: c.title for c in cases if c.id in wanted and not wanted[c.id][1]}
    ours: set[uuid.UUID] = set()
    ids = list(unsure)
    for start in range(0, len(ids), CHUNK):
        written = await db.execute(
            select(CtemCaseEvent.case_id, CtemCaseEvent.to_value).where(
                CtemCaseEvent.case_id.in_(ids[start : start + CHUNK]),
                CtemCaseEvent.kind == "title",
                CtemCaseEvent.reason == RETITLED,
            )
        )
        ours |= {case_id for case_id, title in written.all() if unsure[case_id] == title}
    waiting = [case_id for case_id, (_title, recognised) in wanted.items() if recognised or case_id in ours]
    changed = 0
    for case_id in waiting:
        if deadline is not None and time.monotonic() >= deadline:
            if run is not None:
                run.cut = True
            break
        locked = select(CtemCase).where(CtemCase.id == case_id, CtemCase.state.in_(OPEN_STATES))
        locked = locked.with_for_update(skip_locked=True).execution_options(populate_existing=True)
        held = (await db.execute(locked)).scalar_one_or_none()
        if held is None or not await retitle_drift_case(db, held, now=now):
            continue
        changed += 1
        if events is not None:
            events.verticals.add(held.vertical)
            events.frame(held, "title", now)
        if deadline is not None:
            await db.commit()
    return changed
