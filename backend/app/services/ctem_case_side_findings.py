# SPDX-License-Identifier: Apache-2.0

"""Side findings of a CTEM case become signals, before any close (#4994).

A side finding is an exposure an agent met while working one case that is about another
subject (an identity, an IP, another asset). It used to live only as free text in the case
history, so a close (a person's, an agent's, the re-scope sweep's) lost it. Now:

* the case write carries it structured (``side_findings`` on ``update_ctem_case``): each one is
  recorded at once as a signal through :func:`signal_record.record_signal` (the signal's dedupe key
  joins a subject already recorded, never a duplicate) and one ``side_finding`` history event links
  the signal (``issue`` ``signal:<id>``);
* every close first records the side findings of the case not recorded yet
  (:func:`~app.services.ctem.cases.side_finding_record.record_pending_before_close`); one that still cannot be recorded holds the close;
* a one-off pass at upgrade (:func:`~app.services.ctem.cases.side_finding_record.run_upgrade_repair`, dry run first) reads the notes of the cases
  closed in the last :data:`BACKFILL_DAYS` days and records the side findings an agent marked there.

A side finding keeps its CVE (#5572): ``cves`` (and ``fixed_version``) on the write go to the signal's
evidence, the CVE ids its evidence text names are read into ``evidence.cves`` when the write names
none, and a device finding of a vulnerability path written on a CVE case inherits that case's CVEs.
Without a CVE the loop keyed the device on its own ``patch:asset/<device>`` case, one per device.

#6416: the key also holds what was found (``ctem_signals.finding_discriminator``: ATT&CK technique ids, else a
hash of the title), so two findings on one subject are two signals; a finding that joins a signal already
recorded is answered with that signal's case and state (``joined_case``) so the agent can record it apart.

#6622: it keeps its version the same way (:data:`VERSION_FIELDS` beside the evidence), and the write answers the
signal's state with the gate's reason when it is held (:func:`gate_answer`) and the fields it did not keep.

A ``side_finding`` event: ``from_value`` the trigger path, ``to_value`` :data:`RECORDED`,
:data:`UNRECORDED` or :data:`REFUSED_PREMISE`, ``issue`` the signal when recorded, ``reason`` the finding
as JSON, ``evidence`` why it is not recorded.

#6375: a ``blind_spot`` finding the #4803 premise check refuses is a verdict (:data:`REFUSED_PREMISE`), never
a failure: the close guard does not retry it and it does not hold the close. The close guard records through
the closer's intake (``tool`` for an agent, ``api`` for a person, ``listener`` for a sweep), and every side
finding meets the premise check whatever its intake (``check_premise``): a side finding is an agent's or a
person's claim, never a sensor's, so no retry path bypasses a refusal.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The case history event kind of a side finding.
EVENT_KIND = "side_finding"
#: ``to_value`` of a side finding recorded as a signal (or kept for the replay at resume).
RECORDED = "recorded"
#: ``to_value`` of a side finding whose signal is not recorded yet: the next close records it first.
UNRECORDED = "unrecorded"
#: #6375: ``to_value`` of a ``blind_spot`` finding the #4803 premise check refused: a verdict, never retried.
REFUSED_PREMISE = "refused_premise"
#: #6375: the signal intake of a close guard by the closer's kind: an agent's close is a tool call, a
#: person's an API call; any other closer (the sweeps) records as a listener.
CLOSER_INTAKE: dict[str, str] = {"agent": "tool", "user": "api"}
#: The ``issue`` prefix that links the signal.
SIGNAL_REF = "signal"
#: Side findings one write takes.
MAX_PER_WRITE = 20
#: The ``source`` a side finding without one carries in the case history (and its dedupe key); its signal is
#: stored under :data:`XTM_ONE_SOURCE` (#6238).
DEFAULT_SOURCE = "ctem-case"
#: #6238: the signal source of a side finding that names no integration: XTM One's own case reasoning.
XTM_ONE_SOURCE = "xtm_one"
#: The lead of the refusal of a close a side finding holds.
CLOSE_HELD = "close held: a side finding of this case could not be recorded as a signal"
#: #6622: the version facts a side finding may carry beside its evidence (``fix`` is read as ``fixed_version``).
VERSION_FIELDS = ("fixed_version", "running_version", "installed_version", "version_basis", "version_verified", "fixes")
#: The fields of one side finding.
FIELDS = ("subject", "subject_kind", "trigger_path", "source", "evidence", "cves", *VERSION_FIELDS)
#: #6622: versions kept of one field, and ignored fields one answer names.
MAX_VERSIONS = 20
MAX_IGNORED = 20
#: A CVE id anywhere in a text (#5572).
_CVE_ID = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
#: The evidence keys a signal names its CVEs under (``case_keys.signal_cves`` reads the same).
_CVE_KEYS = ("cve", "cve_id", "cves")
#: The trigger paths of a vulnerability exposure: a device finding on them is the same exposure as its CVE case.
_VULNERABILITY_PATHS = frozenset({"new_vulnerability", "proven_exploitable"})
#: The case key prefix of a per-CVE patch case.
_CVE_CASE_KEY = "patch:vulnerability/"

#: Days of closed cases the backfill reads.
BACKFILL_DAYS = 30
#: The repair version the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4994"
UPGRADE_MARKER_KEY = f"ctem:side-finding-backfill:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-side-finding-backfill"
#: A note line an agent marked as a side finding.
_MARKED_LINE = re.compile(r"\bside[ -]findings?\b", re.IGNORECASE)
_IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
_ACCOUNT = re.compile(r"(?<![\w.@-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?![\w-])")
#: The path and kind a backfilled finding takes: an account is an identity leak, an IP a new exposure.
BACKFILL_IDENTITY = ("credential_leak", "identity")
BACKFILL_ADDRESS = ("new_exposure", "asset")


class SideFindingError(ValueError):
    """A side finding the write refuses (shape, path or kind): nothing is written."""


@dataclass(frozen=True)
class SideFinding:
    """One side finding, as the case write carries it."""

    subject: str
    subject_kind: str
    trigger_path: str
    source: str = DEFAULT_SOURCE
    evidence: dict[str, Any] = field(default_factory=dict)
    #: #6622: the fields of the write that were not kept, named in its answer (never in the case history).
    ignored: tuple[str, ...] = ()

    def as_json(self) -> str:
        return json.dumps(
            {
                "subject": self.subject,
                "subject_kind": self.subject_kind,
                "trigger_path": self.trigger_path,
                "source": self.source,
                "evidence": self.evidence,
            },
            sort_keys=True,
            default=str,
        )


def parse(raw: Any) -> list[SideFinding]:
    """The side findings of a write, each checked against the signal rules; :class:`SideFindingError` otherwise."""
    from app.services import ctem_signals as signals

    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SideFindingError("side_findings must be a list of objects")
    if len(raw) > MAX_PER_WRITE:
        raise SideFindingError(f"side_findings takes at most {MAX_PER_WRITE} per write")
    out: list[SideFinding] = []
    for n, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise SideFindingError(f"side finding {n} must be an object with {', '.join(FIELDS)}")
        evidence = item.get("evidence")
        if isinstance(evidence, str):
            evidence = {"summary": evidence}
        if evidence is not None and not isinstance(evidence, dict):
            raise SideFindingError(f"side finding {n}: evidence must be an object or a text")
        kept, ignored = with_version_facts(with_cves(dict(evidence or {}), item.get("cves")), item)
        finding = SideFinding(
            subject=str(item.get("subject") or "").strip(),
            subject_kind=str(item.get("subject_kind") or "").strip(),
            trigger_path=str(item.get("trigger_path") or "").strip(),
            source=str(item.get("source") or "").strip() or DEFAULT_SOURCE,
            evidence=kept,
            ignored=ignored,
        )
        try:
            signals.normalize(signal_input(finding, case_id=None))
        except signals.SignalError as exc:
            raise SideFindingError(f"side finding {n} ({finding.subject or 'no subject'}): {exc}") from exc
        out.append(finding)
    return out


def _cve_list(raw: Any) -> list[str]:
    """The distinct CVE ids *raw* names (a text or a list of texts), upper case, in order (pure)."""
    values = raw if isinstance(raw, list) else [raw]
    found = [m.group(0).upper() for v in values if isinstance(v, str) for m in _CVE_ID.finditer(v)]
    return list(dict.fromkeys(found))


def evidence_cves(evidence: dict[str, Any]) -> list[str]:
    """The CVE ids an evidence names under its CVE keys (``cve``, ``cve_id``, ``cves``), in order (pure)."""
    found: list[str] = []
    for name in _CVE_KEYS:
        found += _cve_list(evidence.get(name))
    return list(dict.fromkeys(found))


def _text_cves(value: Any, depth: int = 0) -> list[str]:
    """The CVE ids written anywhere in the text values of *value* (nested objects and lists included, pure)."""
    if isinstance(value, str):
        return _cve_list(value)
    if depth > 3:
        return []
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    found: list[str] = []
    for item in items:
        found += _text_cves(item, depth + 1)
    return list(dict.fromkeys(found))


def _versions(raw: Any) -> Any:
    """#6622: the version(s) *raw* holds (a text, a number, or a list of them) as texts, else ``None`` (pure)."""
    values = raw if isinstance(raw, list) else [raw]
    texts = [str(v).strip()[:100] for v in values if isinstance(v, (str, int, float)) and not isinstance(v, bool)]
    found = list(dict.fromkeys(t for t in texts if t))[:MAX_VERSIONS]
    return (found if len(found) > 1 else found[0]) if found else None


def _version_fact(name: str, raw: Any) -> Any:
    """#6622: the value of the version field *name* as the evidence keeps it, ``None`` when it is not usable (pure)."""
    if name == "version_verified":
        return raw if isinstance(raw, bool) else None
    if name == "version_basis":
        return raw.strip()[:100] or None if isinstance(raw, str) else None
    if name == "fixes":
        listed = [raw] if isinstance(raw, dict) else raw
        return [f for f in listed if isinstance(f, dict)] or None if isinstance(listed, list) else None
    return _versions(raw)


def with_version_facts(evidence: dict[str, Any], item: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """#6622: *evidence* with the version facts written beside it on *item*, and the fields of *item* not kept (pure).

    A fact the evidence already states is never overwritten. A field that is not one of :data:`FIELDS`, or whose
    value cannot be read or differs from the evidence's, is named so the answer tells the agent.
    """
    out = dict(evidence)
    ignored = [str(key)[:60] for key in item if key not in FIELDS and key != "fix"]
    for name in VERSION_FIELDS:
        raw = item.get(name)
        if name == "fixed_version" and raw in (None, "", []):
            raw = item.get("fix")
        if raw in (None, "", [], {}):
            continue
        value = _version_fact(name, raw)
        # The gate reads one fixed version, or a list of them (one per release branch) under its own key.
        key = "fixed_versions" if name == "fixed_version" and isinstance(value, list) else name
        if value is not None and out.get(key) in (None, "", [], {}):
            out[key] = value
        elif value is None or (out[key] != value and str(out[key]) != str(raw)):
            ignored.append(name)
    return out, tuple(ignored[:MAX_IGNORED])


def with_cves(evidence: dict[str, Any], cves: Any = None) -> dict[str, Any]:
    """*evidence* with the side finding's CVEs structured under ``cves`` (#5572, pure).

    The CVEs come from the write's ``cves`` (a text or a list), else from the evidence's own CVE keys,
    else from the CVE ids its text names (an agent wrote the CVE in prose only). An evidence naming no CVE
    is unchanged.
    """
    out = dict(evidence)
    named = _cve_list(cves) or evidence_cves(out) or _text_cves(out)
    if named and not evidence_cves(out):
        out["cves"] = named
    elif named and _cve_list(cves):
        out["cves"] = list(dict.fromkeys([*_cve_list(out.get("cves")), *named]))
    return out


def case_cves(case: Any) -> list[str]:
    """The CVE ids a patch case is keyed on (``patch:vulnerability/<cve>`` keys), in order (#5572, pure)."""
    keys = getattr(case, "keys", None) or []
    return _cve_list([k for k in keys if isinstance(k, str) and k.lower().startswith(_CVE_CASE_KEY)])


def inherited(finding: SideFinding, case: Any) -> SideFinding:
    """*finding* with the CVEs of the case it was found on when it names none and is the same exposure (#5572).

    The same exposure is a device (``asset``) on a vulnerability trigger path found on a case keyed on
    its CVEs: the device then joins that CVE's case as a member instead of opening its own
    ``patch:asset/<device>`` case. Any other finding is returned unchanged.
    """
    if finding.subject_kind != "asset" or finding.trigger_path not in _VULNERABILITY_PATHS:
        return finding
    if evidence_cves(finding.evidence):
        return finding
    cves = case_cves(case)
    if not cves:
        return finding
    evidence = dict(finding.evidence)
    evidence["cves"] = cves
    evidence.setdefault("cves_from_case", True)
    return replace(finding, evidence=evidence)


def signal_source(finding: SideFinding) -> str:
    """The source a side finding's signal is stored under (#6238, pure).

    The integration its ``source`` names (``defender``, "Microsoft Intune"), else the integration a control
    reading's evidence says it read (``source_read``), else ``xtm_one``: the case's own reasoning. A case
    label (``ctem-case``, ``ctem-control-reading``), an agent's name or a run id is never a source.
    """
    from app.services import ctem_signals as signals

    return (
        signals.signal_source_key(finding.source)
        or signals.signal_source_key(str(finding.evidence.get("source_read") or ""))
        or XTM_ONE_SOURCE
    )


def signal_input(finding: SideFinding, *, case_id: uuid.UUID | None) -> Any:
    """The signal a side finding records: subject + source make its dedupe key.

    #6238: the signal is stored under :func:`signal_source`; the dedupe key keeps the side finding's own
    ``source`` as before, so a finding recorded again after the change is the same signal, never a second.
    """
    from app.services import ctem_signals as signals
    from app.services.ctem.scoping import control_findings

    evidence = dict(finding.evidence)
    if case_id is not None:
        evidence.setdefault("found_on_case", str(case_id))
    source = signal_source(finding)
    written = " ".join(finding.source.split()).lower()
    if written and written != source:
        evidence.setdefault(signals.SOURCE_WRITTEN_EVIDENCE, written[:300])
    subject = " ".join(finding.subject.split())[:300]
    key: str | None = None
    legacy: str | None = None
    if subject:
        parts = (finding.trigger_path, written[: signals.SOURCE_MAX_CHARS], None, finding.subject_kind, subject)
        cves = signals.evidence_cves(evidence)
        # #6416: what was found joins the key (a technique id, else the title), so two findings on one
        # subject are two signals; the key without it is kept as the legacy one, met for the same finding.
        key = signals.default_dedupe_key(*parts, cves, signals.finding_discriminator(evidence))
        legacy = signals.default_dedupe_key(*parts, cves)
        control = control_findings.control_member_finding(finding.trigger_path, evidence)
        if control and finding.subject_kind == "asset":
            # #6543: a member of a control reading is one signal per device and control; the key it had before
            # is the legacy one, met only for the same control on the same case.
            key, legacy = signals.control_member_key(subject, control), key
    return signals.SignalInput(
        trigger_path=finding.trigger_path,
        source_provider=source,
        subject_kind=finding.subject_kind,
        subject_ref=finding.subject,
        evidence=evidence,
        dedupe_key=key,
        legacy_dedupe_key=legacy if legacy != key else None,
    )


def finding_of(event: Any) -> SideFinding | None:
    """The side finding a history event holds, else None."""
    if getattr(event, "kind", None) != EVENT_KIND:
        return None
    try:
        data = json.loads(getattr(event, "reason", None) or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return SideFinding(
        subject=str(data.get("subject") or ""),
        subject_kind=str(data.get("subject_kind") or ""),
        trigger_path=str(data.get("trigger_path") or ""),
        source=str(data.get("source") or DEFAULT_SOURCE),
        evidence=dict(data.get("evidence") or {}),
    )


def _identity(finding: SideFinding) -> tuple[str, str, str]:
    return (finding.trigger_path, finding.source.lower(), finding.subject.lower())




#: #6622: what a write answers when the scope gate has not decided the signal.
NOT_DECIDED_NOTE = "the scope gate has not decided this signal yet; a scheduled pass decides it"
#: #6622: what a write answers when a re-sighting was not decided again: the verdict shown is the earlier one.
EARLIER_VERDICT_NOTE = "the scope gate did not decide it again on this sighting; this is its earlier verdict"
#: #6622: how an agent gets a finding held for its version decided again.
ADD_VERSION_NOTE = (
    "record it again with the same subject, trigger_path, source, evidence.title and cves, plus running_version "
    "read on that device: the same signal is then decided again"
)


def gate_answer(row: Any, earlier: Any = None) -> dict[str, Any]:
    """#6622: the state of a signal just recorded and, when no case holds it, the gate's reason (pure).

    Read once the gate ran. *earlier* is the decision a re-seen signal carried before: the same ``decided_at``
    after means the gate did not decide it again. A signal the gate has not decided is ``new``, never held.
    """
    from app.services.ctem.assets.stated_versions import has_version_fact

    state = getattr(row, "state", None)
    if not state:
        return {}
    out: dict[str, Any] = {"state": state}
    if state == "new":
        return {**out, "gate_note": NOT_DECIDED_NOTE}
    decision = getattr(row, "decision", None)
    if state not in ("to_validate", "watchlist", "discarded") or not isinstance(decision, dict):
        return out
    out.update({key: decision[key] for key in ("reason_code", "reason") if decision.get(key)})
    if isinstance(earlier, dict) and earlier.get("decided_at") == decision.get("decided_at"):
        out["gate_note"] = EARLIER_VERDICT_NOTE
    if decision.get("reason_code") == "version_not_verified" and not has_version_fact(getattr(row, "evidence", None)):
        out["next"] = ADD_VERSION_NOTE
    return out


async def joined_case(db: AsyncSession, row: Any) -> dict[str, Any]:
    """#6416: the case a re-seen signal belongs to and its state (``None`` both when it is in none).

    Read before the scope gate runs on *row*: a changed claim on a closed case already left that case, which
    ``record_signal`` names on the row it answers.
    """
    from app.models.ctem_case import CtemCase

    left: dict[str, Any] | None = getattr(row, "joined_case", None)
    if left:
        return left
    case_id = getattr(row, "case_id", None)
    case_row = await db.get(CtemCase, case_id) if case_id is not None else None
    if case_row is None:
        return {"case_id": None, "case_state": None, "back_to_gate": False}
    return {"case_id": str(case_row.id), "case_state": case_row.state, "back_to_gate": False}


#: #6416: what a case write answers for a side finding that joined a signal already recorded.
JOINED_NOTE = (
    "this finding joined a signal already recorded on the same subject{case}; if it is a different finding, "
    "record it again with its ATT&CK technique id (evidence.technique) or its own evidence.title"
)
#: #6416: added when that signal's case was closed and the signal went back to the scope gate.
BACK_TO_GATE_NOTE = "; its case was closed, so the signal went back to the scope gate"


def joined_answer(joined: dict[str, Any]) -> dict[str, Any]:
    """#6416: what a write answers for a finding that joined a signal already recorded (:func:`joined_case`). Pure."""
    named = f" and its case {joined['case_id']} ({joined['case_state']})" if joined.get("case_id") else ""
    note = JOINED_NOTE.format(case=named) + (BACK_TO_GATE_NOTE if joined.get("back_to_gate") else "")
    return {"joined_existing_signal": True, "joined_case": joined, "note": note}


def outcome_of(
    finding: SideFinding,
    *,
    ref: str | None,
    case_id: Any = None,
    why: str | None = None,
    refused: bool = False,
    joined: dict[str, Any] | None = None,
    decided: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """#6375: one side finding's outcome as a case write answers it: subject, recorded, signal, case, reason.

    #6622: with *decided* (:func:`gate_answer`) the signal's state and why it is held; its CVEs, which are part
    of its key, so the agent can record the same signal again; and the fields of the write that were not kept.

    #6416: a finding that joined a signal already recorded says so (``joined_existing_signal``), names the
    case that signal was in and its state (``joined_case``), and how to record a different finding apart.
    """
    out: dict[str, Any] = {
        "subject": finding.subject,
        "trigger_path": finding.trigger_path,
        "recorded": why is None,
        "signal": ref,
    }
    if cves := evidence_cves(finding.evidence):
        out["cves"] = cves
    if finding.ignored:
        out["ignored_fields"] = list(finding.ignored)
    if case_id:
        out["case_id"] = str(case_id)
    if decided and not why:
        out.update(decided)
    if joined is not None and not why:
        out.update(joined_answer(joined))
    if why:
        out["status"] = REFUSED_PREMISE if refused else UNRECORDED
        out["why"] = why
    return out


def _event(
    case_id: uuid.UUID,
    actor: str,
    finding: SideFinding,
    *,
    now: datetime,
    ref: str | None,
    why: str | None,
    refused: bool = False,
) -> Any:
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    return CtemCaseEvent(
        case_id=case_id,
        actor=(actor or SYSTEM_ACTOR)[:64],
        kind=EVENT_KIND,
        at=now,
        issue=ref[:220] if ref else None,
        from_value=finding.trigger_path[:300],
        to_value=(REFUSED_PREMISE if refused else UNRECORDED) if why else RECORDED,
        reason=finding.as_json(),
        evidence=why[:2000] if why else None,
    )


async def history_of(db: AsyncSession, case_id: uuid.UUID) -> list[Any]:
    """The side-finding events of a case, oldest first."""
    from app.models.ctem_case import CtemCaseEvent

    rows = await db.execute(
        select(CtemCaseEvent)
        .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == EVENT_KIND)
        .order_by(CtemCaseEvent.at.asc())
    )
    return [e for e in list(rows.scalars()) if getattr(e, "kind", None) == EVENT_KIND]


def unrecorded(history: list[Any]) -> list[SideFinding]:
    """The side findings of *history* whose subject has no recorded event, each once."""
    return [finding for finding, _ in _held(history)]


def _held(history: list[Any]) -> list[tuple[SideFinding, Any]]:
    """Each unrecorded side finding of *history* once, with its latest unrecorded event.

    A finding recorded, or refused by the #4803 premise check (#6375: a verdict), is never held.
    """
    done = {_identity(f) for e in history if e.to_value in (RECORDED, REFUSED_PREMISE) and (f := finding_of(e))}
    out: dict[tuple[str, str, str], tuple[SideFinding, Any]] = {}
    for event in history:
        finding = finding_of(event)
        if finding and event.to_value == UNRECORDED and _identity(finding) not in done:
            first = out.get(_identity(finding))
            out[_identity(finding)] = (first[0] if first else finding, event)
    return list(out.values())




def held_close_message(failed: list[str]) -> str:
    return f"{CLOSE_HELD}: " + "; ".join(failed)


def merge_pending(events: Any, outcomes: list[Any]) -> None:
    """Fold the case events the records answered into *events* (a ``PendingEvents``), raised after the commit."""
    if events is None:
        return
    for outcome in outcomes:
        if outcome is None:
            continue
        events.items.extend(getattr(outcome, "items", []))
        events.verticals.update(getattr(outcome, "verticals", set()))
        events.frames.extend(getattr(outcome, "frames", []))


# -- the one-off backfill at upgrade -------------------------------------------------------------


def marked_findings(note: str) -> list[SideFinding]:
    """The side findings an agent marked in a note: accounts and IPv4 addresses on a line naming a side finding."""
    found: dict[tuple[str, str], SideFinding] = {}
    for line in (note or "").splitlines():
        if not _MARKED_LINE.search(line):
            continue
        excerpt = line.strip()[:500]
        for account in _ACCOUNT.findall(line):
            path, kind = BACKFILL_IDENTITY
            found.setdefault(
                (kind, account.lower()),
                SideFinding(account, kind, path, DEFAULT_SOURCE, {"summary": excerpt, "backfill": "4994"}),
            )
        for address in _IPV4.findall(line):
            path, kind = BACKFILL_ADDRESS
            found.setdefault(
                (kind, address),
                SideFinding(address, kind, path, DEFAULT_SOURCE, {"summary": excerpt, "backfill": "4994"}),
            )
    return list(found.values())




async def _marker(write: bool) -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        if write:
            await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
            return True
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM side-finding backfill: marker not read or written (%s)", format_exception_message(exc))
        return None


