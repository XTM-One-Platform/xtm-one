# SPDX-License-Identifier: Apache-2.0

"""The Aikido webhook deliveries as CTEM signals (CTEM-25): the fields of an issue, a CI gate or an image scan.

``ctem_signal_listeners`` holds the table of the events and records; this module reads the payload.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem.cases import source_events
from app.services.ctem.scoping.advisory_members import SOURCE_ENTRY_EVIDENCE
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals.deliveries import SourceDeliveries

from . import issue_details, repo_names

if TYPE_CHECKING:
    from app.services.ctem.signals.listener import Listener

#: The Aikido deliveries that close the members an issue's signals hold on their case.
CLOSING_EVENTS: tuple[str, ...] = ("issue_closed",)
#: #6858: an issue ignored there, and one that is no longer.
IGNORING_EVENTS: tuple[str, ...] = ("issue_ignored_manual",)
REOPENING_EVENTS: tuple[str, ...] = ("issue_unignored", "issue_unignored_manual")

#: Where an Aikido delivery may carry the issue (the body nests it, or not).
_ID_KEYS = ("issue_id", "id", "issue_group_id")
#: Where a CI gate or an image scan carries its own id (the dedupe key of its signal).
_SCAN_ID_KEYS = ("scan_id", "ci_scan_id", "id")
_SUBJECT_KEYS = ("affected_package", "affected_file", "code_repo_name", "container_repo_name", "domain", "title")
#: The repository and image an issue sits on: written to ``evidence.assets``, so the scope
#: gate resolves them to a profile asset row (source ``aikido``, its name or external id)
#: and, through the primary asset's asset names, to the primary asset (CTEM-25). An id the
#: delivery names alone is resolved to its repository name by ``note_event`` (#5579,
#: :mod:`.repo_names`): Aikido's ids match no inventory row.
_ASSET_KEYS = ("code_repo_name", "code_repo_id", "container_repo_name", "container_repo_id")
#: #6580: the ids that name the repository or image entry an issue sits on. Aikido keeps one entry per
#: scanned branch under one repository name, so the entry tells two branches apart where the name does not.
_ENTRY_KEYS = ("code_repo_id", "container_repo_id")
#: Facts copied to the evidence as they are. Never the secret: a ``leaked_secret`` issue
#: keeps its type, file and repository, the source link stays in Aikido.
_FACT_KEYS = (
    "severity",
    "severity_score",
    "type",
    "cve_id",
    "code_repo_name",
    "container_repo_name",
    "affected_package",
    "affected_file",
    "installed_version",
    "status",
)
#: Where a delivery may name the version that fixes the issue (an upgrade case keys on it).
_FIXED_KEYS = ("patched_version", "fixed_version", "fix_version")
#: Counts a scan delivery may carry; when one is present and every one is zero, the scan found nothing.
_ISSUE_COUNT_KEYS = ("issue_count", "issues_count", "new_issues", "open_issues", "open_issue_count")
#: #5284: the Aikido issue types whose finding is a rule in a file (``rule`` and ``affected_file:start_line``).
_RULE_TYPES = frozenset({"sast", "iac", "leaked_secret", "mobile", "scm_security", "ai_pentest", "agentic_review"})
#: #5284: where an Aikido issue sits beyond its code repository (an image, a machine, a cloud, a domain).
_PLACE_KEYS = ("container_repo_name", "virtual_machine_name", "cloud_name", "domain_name", "domain")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def bodies_of(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The objects of a delivery that may carry its issue, the nested one first (pure)."""
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload.get("data")
    return [b for b in (inner, payload) if isinstance(b, dict)]


def issue_id(payload: Mapping[str, Any], *, exact: bool = False) -> str:
    """The Aikido issue id a delivery is about, ``""`` when it names none.

    Without its issue id, the id of its group or of the delivery; *exact* (#6858): neither.
    """
    bodies = bodies_of(payload)
    keys = ("issue_id",) if exact else _ID_KEYS
    return next((str(b[k]) for b in bodies for k in keys if b.get(k) not in (None, "")), "")


def _found_nothing(bodies: list[dict[str, Any]]) -> bool:
    counts = [b[k] for b in bodies for k in _ISSUE_COUNT_KEYS if k in b]
    numbers = [c for c in counts if isinstance(c, int) and not isinstance(c, bool)]
    return bool(numbers) and len(numbers) == len(counts) and not any(numbers)


def issue_label(bodies: list[dict[str, Any]], issue_type: str = "") -> str:
    """#5284: what one Aikido issue is, in the words of its export and webhook fields (pure); ``""`` when none.

    A dependency issue: its CVE, package and installed version; a SAST, IaC or leaked-secret issue: its rule and
    ``file:line`` (never the secret); a container, machine, cloud or domain issue: its package or rule on that
    place. Aikido's issue type ends the label in parentheses; the numeric issue id is never part of it
    (apidocs.aikido.dev ``GET /issues/export``: ``rule``, ``cve_id``, ``affected_package``, ``installed_version``,
    ``affected_file``, ``start_line``, ``container_repo_name``, ``virtual_machine_name``, ``cloud_name``,
    ``domain_name``, ``license_type``, ``type``).
    """

    def first(*keys: str) -> str:
        return next((_text(b.get(k)) for b in bodies for k in keys if _text(b.get(k))), "")

    kind = (issue_type or first("type")).lower()
    rule = first("rule")
    cve = first("cve_id").upper()
    package = " ".join(p for p in (first("affected_package"), first("installed_version")) if p)
    file = first("affected_file")
    line = next((b.get("start_line") for b in bodies if isinstance(b.get("start_line"), int)), None)
    where = f"{file}:{line}" if file and line and not isinstance(line, bool) else file
    place = first(*_PLACE_KEYS)
    if kind in _RULE_TYPES:
        what = rule or package or cve
        label = f"{what} in {where}" if what and where else what or where
    else:
        what = " ".join(p for p in (cve, package) if p) or rule or first("license_type")
        label = f"{what} in {place}" if what and place else what or where or place
    if not label:
        return ""
    return f"{label} ({kind.replace('_', ' ')})" if kind else label


def signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal fields of a delivery *row* matches, ``None`` when it does not (pure)."""
    bodies = bodies_of(payload)
    issue_type = next((_text(b.get("type")).lower() for b in bodies if _text(b.get("type"))), "")
    scan = "scan" in row.object_types
    if scan:
        if _found_nothing(bodies):
            return None
        ids = _SCAN_ID_KEYS
    else:
        if row.object_types and issue_type not in row.object_types:
            return None
        ids = _ID_KEYS
    id_key, external_id = next(((k, str(b[k])) for b in bodies for k in ids if b.get(k) not in (None, "")), ("", ""))
    ref = next((_text(b.get(k)) for b in bodies for k in _SUBJECT_KEYS if _text(b.get(k))), "")
    if not ref and not external_id:
        return None
    event = _text(payload.get("event_type"))
    evidence: dict[str, Any] = {"event": event}
    for body in bodies:
        for key in _FACT_KEYS:
            if body.get(key) not in (None, "") and key not in evidence:
                evidence[key] = body[key]
    assets = [str(b[k]).strip() for b in bodies for k in _ASSET_KEYS if str(b.get(k) or "").strip()]
    if assets:
        evidence["assets"] = list(dict.fromkeys(assets))
    entries = [f"{k}:{v}" for k in _ENTRY_KEYS if (v := next((str(b[k]).strip() for b in bodies if b.get(k)), ""))]
    if entries:
        evidence[SOURCE_ENTRY_EVIDENCE] = " ".join(entries)
    fixed = next((_text(b.get(k)) for b in bodies for k in _FIXED_KEYS if _text(b.get(k))), "")
    if fixed and not scan:
        evidence["fixed_version"] = fixed
    if event == "issue.sla.breached":
        evidence["sla_breached"] = True
    if scan:
        # A gate or a scan is about its repository or image, not one issue: one signal per scan.
        ref = next((_text(b.get(k)) for b in bodies for k in _ASSET_KEYS if _text(b.get(k))), ref)
    # #5284: an issue reads as what it is (rule, CVE, package, file), never its id or its repository alone.
    label = ref if scan else issue_label(bodies, issue_type) or ref
    return {
        "external_id": external_id or None,
        "ref": ref or f"aikido issue {external_id}",
        "label": label or None,
        "evidence": evidence,
        # #6739: a group holds the issue of several repositories, each delivery naming one of them.
        "one_of_several": id_key == "issue_group_id",
    }


async def change_state(event_key: str, payload: Mapping[str, Any], integration_id: str | None, replay: bool) -> None:
    """An issue closed, ignored or no longer ignored at Aikido: the members its signals hold follow."""
    if event_key in CLOSING_EVENTS:
        await source_events.close_at_source("aikido", issue_id(payload))
        return
    # #6858: a delivery naming only an issue group says nothing of one finding. A replay may predate a later state.
    if replay or not integration_id:
        return
    named = issue_id(payload, exact=True)
    if event_key in IGNORING_EVENTS:
        await source_events.end_at_source("aikido", named, state="ignored", integration_id=integration_id)
    else:
        await source_events.reopen_at_source("aikido", named, integration_id=integration_id)


DELIVERIES = SourceDeliveries(
    signal=signal,
    acts_on=(*CLOSING_EVENTS, *IGNORING_EVENTS, *REOPENING_EVENTS),
    act=change_state,
    # #5596: a delivery naming its issue by id alone is completed from the issue detail, so the
    # finding reads as its rule, CVE or package, never ``aikido issue <id>``.
    completes=listeners.AIKIDO_ISSUE_EVENTS,
    complete=lambda payload, integration_id: issue_details.complete(payload, integration_id),
    # #5579: a repository named by Aikido's own id alone is read by its name, which the inventory knows.
    name_subject=lambda fields, payload, integration_id: repo_names.enrich(fields, payload, integration_id),
)
