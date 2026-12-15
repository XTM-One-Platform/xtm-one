# SPDX-License-Identifier: Apache-2.0

"""The Destinations tab of the signals configuration (#4787): one card per module, live.

Each module (OpenCRQ, OpenCTI, OpenAEV) receives the exposure findings through the outbound ``assets``
sync to it (:mod:`app.services.exposure_distribution`). This module answers, per module, the state the
card shows and the writes its controls make:

- ``not_connected``: the person has no connection to the module (nothing can be enabled);
- ``not_supported``: the module answers it has no push for findings (OpenCRQ without the evidence
  procedures of opencrq#713, OpenAEV without the external-finding ingest of openaev#10472); OpenCTI has
  no module-side check: connected is supported (its push goes through the connector queue);
- ``unreachable``: the module did not answer the capability read (down, a wrong Base URL, a refused
  token); never read as not supported, which needs a definite answer from the module;
- ``off``: no outbound assets sync, or one whose findings switch is off;
- ``on``: the switch is on and the sync runs;
- ``paused``: the switch is on and the sync is paused (nothing pushed, nothing withdrawn).

Enable writes the switch and the ``finding_*`` filters on the module's outbound assets sync, creating
it (daily, as the run-as user) when absent; preview plans the same run with ``apply=False``; disable
switches findings off, so the next run withdraws what XTM One pushed (the closure rule of every
distributor). Pause and resume flip the sync's ``enabled``. Sync now (#5058) queues an on destination's
run for the scheduler's next tick, as Run now does for any organization sync; the card reads
``run_status`` (``queued``, ``running`` or ``None``) until the run lands.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from app.services import exposure_distribution as distribution
from app.services.dashboard_platform import PLATFORM_NAMES
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The sync filter key that switches each module's findings push on.
SWITCH: dict[str, str] = {"opencrq": "findings", "opencti": "push_findings", "openaev": "findings"}
#: The finding kinds a card may select (a secret never leaves). #5062: every other kind, on every module; a
#: finding a module cannot receive yet (no CVE, a kind it has no object for) is counted as a skip with its reason.
_ALL_KINDS: tuple[str, ...] = ("vulnerability", "code_flaw", "misconfiguration", "exposure")
KINDS: dict[str, tuple[str, ...]] = {"opencrq": _ALL_KINDS, "opencti": _ALL_KINDS, "openaev": _ALL_KINDS}
#: The ``finding_*`` filter keys the Enable dialog may write; every module reads them (OpenCTI since #4944).
FILTER_KEYS: tuple[str, ...] = (
    "finding_kinds",
    "finding_providers",
    "finding_severities",
    "finding_kev",
    "finding_min_cvss",
    "finding_min_epss",
    # #5136 asset scope (Sam, 12 Dec 2026), replacing the #5062 cases-only box: ``all``, ``inventory`` (the
    # default: the findings on the inventory's assets, case or not) or ``cases``.
    distribution.SCOPE_FILTER,
)
#: OpenCTI (#4944): the marking definitions (STIX ids) set on every object of the push, chosen in the dialog.
MARKINGS_KEY = "markings"
#: OpenCTI (#4944, UX r1 B1 on #4961): the label of each saved marking as the dialog read it, so the card and the
#: dialog name a saved marking even when OpenCTI is not read (never its raw STIX id).
MARKING_LABELS_KEY = "marking_labels"
#: Markings one push may carry at most.
MAX_MARKINGS = 20
#: Longest marking label kept.
MAX_MARKING_LABEL = 120


def filter_keys(module: str) -> tuple[str, ...]:
    """The sync filter keys the Enable dialog of *module* writes (and replaces as a whole)."""
    return (*FILTER_KEYS, MARKINGS_KEY, MARKING_LABELS_KEY) if module == "opencti" else FILTER_KEYS


def saved_markings(filters: Mapping[str, Any]) -> list[dict[str, str]]:
    """The saved markings of an OpenCTI push as ``{id, label}`` (pure); ``label`` is empty when none was saved."""
    labels = filters.get(MARKING_LABELS_KEY) or {}
    if not isinstance(labels, Mapping):
        labels = {}
    return [{"id": str(m), "label": str(labels.get(m) or "")} for m in filters.get(MARKINGS_KEY) or []]


#: The findings push of a module is its own sync (#5082): a card never reads or writes the inventory (``assets``) sync.
SECTION = "findings"
STATES: tuple[str, ...] = ("not_connected", "unreachable", "not_supported", "off", "on", "paused")


class DestinationRefusedError(ValueError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def check_module(module: str) -> str:
    if module not in distribution.DESTINATIONS:
        raise DestinationRefusedError(404, f"Unknown destination module: {module}")
    return module


def clean_filters(module: str, raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``finding_*`` keys of *raw* the module reads, normalised (pure); unknown keys are dropped."""
    raw = raw or {}
    out: dict[str, Any] = {}
    if module == "opencti":
        markings = raw.get(MARKINGS_KEY) or []
        if not isinstance(markings, list):
            raise DestinationRefusedError(422, f"{MARKINGS_KEY} is not a list")
        wanted = list(dict.fromkeys(str(m).strip() for m in markings if str(m).strip()))
        if any(not m.startswith("marking-definition--") for m in wanted):
            raise DestinationRefusedError(422, f"{MARKINGS_KEY} takes marking definition STIX ids")
        if len(wanted) > MAX_MARKINGS:
            raise DestinationRefusedError(422, f"{MARKINGS_KEY} takes at most {MAX_MARKINGS} markings")
        if wanted:
            out[MARKINGS_KEY] = wanted
            raw_labels = raw.get(MARKING_LABELS_KEY) or {}
            labels = {
                m: str(raw_labels[m]).strip()[:MAX_MARKING_LABEL]
                for m in wanted
                if isinstance(raw_labels, Mapping) and str(raw_labels.get(m) or "").strip()
            }
            if labels:
                out[MARKING_LABELS_KEY] = labels
    kinds = [str(k) for k in raw.get("finding_kinds") or [] if str(k) in KINDS[module]]
    if kinds:
        out["finding_kinds"] = sorted(set(kinds))
    for key in ("finding_providers", "finding_severities"):
        values = sorted({str(v).strip().lower() for v in raw.get(key) or [] if str(v).strip()})
        if values:
            out[key] = values[:50]
    if raw.get("finding_kev") is True:
        out["finding_kev"] = True
    scope = str(raw.get(distribution.SCOPE_FILTER) or "").strip().lower()
    if scope and scope not in distribution.SCOPES:
        raise DestinationRefusedError(422, f"{distribution.SCOPE_FILTER} takes one of {', '.join(distribution.SCOPES)}")
    if scope:
        # Saved when chosen; unsaved, the run applies the default, inventory.
        out[distribution.SCOPE_FILTER] = scope
    for key, top in (("finding_min_cvss", 10.0), ("finding_min_epss", 1.0)):
        value = raw.get(key)
        if value in (None, ""):
            continue
        try:
            number = float(str(value))
        except (TypeError, ValueError):
            raise DestinationRefusedError(422, f"{key} is not a number") from None
        if not 0 <= number <= top:
            raise DestinationRefusedError(422, f"{key} must be between 0 and {top:g}")
        out[key] = number
    return out


def switched(
    module: str, filters: Mapping[str, Any] | None, *, on: bool, finding: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """*filters* with the module's findings switch set to *on*; with *finding*, its ``finding_*`` keys replaced."""
    out = dict(filters or {})
    if finding is not None:
        for key in filter_keys(module):
            out.pop(key, None)
        out.update(finding)
    out[SWITCH[module]] = bool(on)
    return out


def card_state(*, connected: bool, supported: bool, sync: Any | None, module: str, unreachable: str = "") -> str:
    """The state of one module's card (pure); *unreachable* is why the capability read got no answer."""
    if not connected:
        return "not_connected"
    if unreachable:
        return "unreachable"
    if not supported:
        return "not_supported"
    if sync is None or not (getattr(sync, "filters", None) or {}).get(SWITCH[module]):
        return "off"
    paused = not bool(getattr(sync, "enabled", True)) or bool(getattr(sync, "paused_reason", ""))
    return "paused" if paused else "on"


async def module_sync(db: AsyncSession, module: str) -> Any | None:
    """The findings push to *module* (the oldest when several were saved), or ``None`` (#5082: never its inventory sync)."""
    from app.models.organization_profile import OrganizationContextSync as S

    return (
        (
            await db.execute(
                select(S)
                .where(S.direction == "outbound", S.source == module, S.section == SECTION)
                .order_by(S.created_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def readiness(db: AsyncSession, module: str, user_id: uuid.UUID) -> tuple[bool, bool, str]:
    """``(connected, supported, unreachable)`` of *module* for *user_id*.

    *unreachable* is the cause when the capability read got no answer (never read as not supported);
    *supported* is meaningful only when it is empty.
    """
    if module == "opencti":
        from app.services.organization.opencti import opencti_gql

        return not isinstance(await opencti_gql(db, str(user_id)), str), True, ""
    if module == "opencrq":
        from app.integrations.providers.opencrq.procedure_manifest import \
            read_manifest_or_error
        from app.services.exposure_distribution_opencrq import (
            EVIDENCE_PROCEDURE, EVIDENCE_WITHDRAW_PROCEDURE)
        from app.services.inventory.opencrq_primary_assets import \
            _opencrq_connection
        from app.services.inventory.outbound_opencrq import (
            PUSH_PROCEDURE, WITHDRAW_PROCEDURE, accepts_same_as)

        connection = await _opencrq_connection(db, str(user_id))
        if isinstance(connection, str):
            return False, False, ""
        manifest, error = await read_manifest_or_error(*connection)
        if error:
            return True, False, error
        # #5186: an OpenCRQ whose push input lacks ``sameAs`` is refused by every run, so the card reads it unsupported.
        served = (
            manifest is not None
            and all(
                manifest.serves(p)
                for p in (PUSH_PROCEDURE, WITHDRAW_PROCEDURE, EVIDENCE_PROCEDURE, EVIDENCE_WITHDRAW_PROCEDURE)
            )
            and accepts_same_as(manifest)
        )
        return True, served, ""
    from app.services.ctem_metrics_collector import _user_creds

    creds = await _user_creds(db, str(user_id), "openaev")
    if creds is None:
        return False, False, ""
    served, error = await _openaev_serves(*creds)
    return True, served, error


async def _openaev_serves(base_url: str, headers: dict[str, str]) -> tuple[bool, str]:
    from app.integrations.providers.openaev._common import _api
    from app.services import exposure_distribution_openaev as aev

    async def call(method: str, path: str, action: str, body: Any) -> tuple[int, Any, str | None]:
        resp, err = await _api(base_url, headers, method, path, action, json=body, scoped=False)
        if err or resp is None:
            return 0, None, err or "no answer"
        try:
            return resp.status_code, resp.json(), None
        except ValueError:
            return resp.status_code, None, None

    return await aev.read_capability(call)


async def module_view(db: AsyncSession, module: str, user_id: uuid.UUID) -> dict[str, Any]:
    """One card: its state, the sync it rides, its filters, run-as and the counts of its last run.

    The state is read with the connection of the user the push runs as (the sync's run-as user), so a
    destination an administrator enabled as another user keeps its state and its controls; *user_id* (the
    viewer) is read only when no sync exists yet or it has no run-as user.
    """
    sync = await module_sync(db, module)
    reader = getattr(sync, "owner_user_id", None) or user_id
    connected, supported, unreachable = await readiness(db, module, reader)
    filters = dict(getattr(sync, "filters", None) or {}) if sync is not None else {}
    view: dict[str, Any] = {
        "module": module,
        "state": card_state(
            connected=connected, supported=supported, sync=sync, module=module, unreachable=unreachable
        ),
        "unreachable_cause": unreachable,
        "kinds": list(KINDS[module]),
        # #4944: OpenCTI takes the same filters as the other modules, plus the markings of what it pushes.
        "filterable": True,
        "markings_choosable": module == "opencti",
        "sync_id": str(sync.id) if sync is not None else None,
        "run_as_user_id": str(sync.owner_user_id) if sync is not None and sync.owner_user_id else None,
        "filters": {
            **{k: filters[k] for k in filter_keys(module) if k in filters},
            # #5136: the level the run applies, named even on a sync saved before the scope existed.
            distribution.SCOPE_FILTER: distribution.finding_scope(filters),
        },
        "saved_markings": saved_markings(filters) if module == "opencti" else [],
        "destination": distribution.destination_view(sync)
        if sync is not None and distribution.is_destination(sync)
        else None,
        "run_status": await run_status(sync) if sync is not None else None,
    }
    view["waiting_for"] = await waiting_for(db, module) if view["run_status"] == "queued" else None
    return view


async def waiting_for(db: AsyncSession, module: str) -> str | None:
    """The destination a queued run of *module* waits behind (#5592), by its platform name; ``None`` when none.

    The scheduler tick runs the due syncs one after another, so a queued destination starts only when the run
    in progress ends: the card names it instead of promising a minute.
    """
    from app.services.inventory import sync as syncs

    for other in KINDS:
        if other == module:
            continue
        other_sync = await module_sync(db, other)
        if other_sync is not None and await syncs.lock_seconds_left(other_sync.id) is not None:
            return PLATFORM_NAMES[other]
    return None


async def run_status(sync: Any) -> str | None:
    """``running`` while a run of *sync* holds its lock, ``queued`` while it is due, else ``None`` (#5058)."""
    from app.services.inventory import sync as syncs

    if getattr(sync, "id", None) is not None and await syncs.lock_seconds_left(sync.id) is not None:
        return "running"
    due = getattr(sync, "next_run_at", None)
    if due is not None and getattr(sync, "enabled", True) and not getattr(sync, "paused_reason", "") and due <= _now():
        return "queued"
    return None


async def sync_now(sync: Any, module: str) -> bool:
    """Queue the run of an on destination for the scheduler's next tick (#5058); answers whether it queued one.

    The run is the scheduled one (``organization_context_sync.queue_now``, the path Run now takes), never a run
    inside the request. A destination off or paused is refused (409); one already queued or running is left as it is
    (``False``), so a second click never runs it twice.
    """
    from app.services.inventory import sync as syncs

    if not (sync.filters or {}).get(SWITCH[module]):
        raise DestinationRefusedError(409, f"The findings push to {PLATFORM_NAMES[module]} is off: enable it first")
    if not sync.enabled or sync.paused_reason:
        raise DestinationRefusedError(409, f"The findings push to {PLATFORM_NAMES[module]} is paused: resume it first")
    if await run_status(sync) is not None:
        return False
    syncs.queue_now(sync, _now())
    return True


async def opencti_markings(db: AsyncSession, user_id: uuid.UUID) -> list[dict[str, str]]:
    """The marking definitions of the OpenCTI *user_id* reaches, as the Enable dialog offers them (#4944).

    Each is ``{id, label, type}``: ``id`` is the STIX id the push writes in ``object_marking_refs``.
    """
    from app.integrations.providers.opencti.markings import (fetch_markings,
                                                             marking_label,
                                                             marking_type)
    from app.services.organization.opencti import opencti_gql

    gql = await opencti_gql(db, str(user_id))
    if isinstance(gql, str):
        raise DestinationRefusedError(400, f"OpenCTI is not connected for the run-as user: {gql}")
    nodes, err = await fetch_markings(gql)
    if err:
        raise DestinationRefusedError(502, f"OpenCTI did not answer: {err}"[:500])
    out: list[dict[str, str]] = []
    for node in nodes:
        stix_id = str(node.get("standard_id") or "")
        if stix_id.startswith("marking-definition--"):
            out.append({"id": stix_id, "label": marking_label(node), "type": marking_type(node)})
    return out


async def preview(db: AsyncSession, module: str, *, run_as: uuid.UUID, finding: Mapping[str, Any]) -> dict[str, Any]:
    """What the next run would push and withdraw with *finding* filters, planned with ``apply=False``."""
    from app.services.inventory.outbound import run_outbound

    sync = await module_sync(db, module)
    probe = SimpleNamespace(
        id=getattr(sync, "id", None),
        source=module,
        section=SECTION,
        direction="outbound",
        filters=switched(module, getattr(sync, "filters", None), on=True, finding=finding),
        outbound_ids=dict(getattr(sync, "outbound_ids", None) or {}),
        excluded_external_ids=list(getattr(sync, "excluded_external_ids", None) or []),
        enabled=True,
        paused_reason="",
    )
    plan, _ = await run_outbound(db, probe, user_id=run_as, apply=False)
    stats = distribution.run_stats(probe, plan)
    if stats is None:
        return {"state": "error", "push": 0, "withdraw": 0, "error": str(getattr(plan, "error", "") or "")[:500]}
    return {
        "state": stats.outcome,
        "push": stats.pushed + (stats.rejected if stats.error else 0),
        "withdraw": stats.withdrawn,
        "matched": stats.matched,
        "partial": stats.partial,
        "waiting": stats.waiting,
        "in_scope": stats.in_scope,
        "skipped": dict(stats.skipped),
        "error": stats.error,
        "status_text": distribution.NOT_SUPPORTED if stats.outcome == "not_supported" else "",
    }


async def enable(db: AsyncSession, module: str, *, run_as: uuid.UUID, finding: Mapping[str, Any]) -> Any:
    """Switch findings on for *module* with *finding* filters, the sync created (daily) when absent.

    A destination created or switched on is queued for the scheduler's next tick (#4990), so its first push
    runs within minutes, never at the next daily slot; the daily schedule takes over after that run. Saving
    the filters or markings of an on destination queues it too (#5042), so what the save changed (the open
    findings it now selects, the ones it no longer does) reaches the module within minutes; a paused
    destination keeps its pause and schedule (Resume is the control that resumes it).
    """
    from app.models.organization_profile import OrganizationContextSync
    from app.services.inventory import sync as syncs

    sync = await module_sync(db, module)
    if sync is None:
        sync = OrganizationContextSync()
        syncs.define(
            sync,
            owner_id=run_as,
            section=SECTION,
            source=module,
            filters=switched(module, {}, on=True, finding=finding),
            direction="outbound",
        )
        syncs.queue_now(sync, _now())
        db.add(sync)
        return sync
    was_on = bool((sync.filters or {}).get(SWITCH[module]))
    before = dict(sync.filters or {})
    sync.filters = switched(module, sync.filters, on=True, finding=finding)
    sync.owner_user_id = run_as
    if not was_on:
        # An off destination is switched on: its pause is cleared and its first push queued.
        sync.enabled = True
        sync.paused_reason = ""
        syncs.queue_now(sync, _now())
    elif (
        sync.enabled
        and not sync.paused_reason
        and (before != sync.filters or getattr(sync, "last_run_at", None) is None)
    ):
        # #5042: a save that changes what is pushed, or an on destination that never ran, backfills now.
        syncs.queue_now(sync, _now())
    return sync


def set_paused(sync: Any, *, paused: bool) -> None:
    from app.services.inventory import sync as syncs

    sync.enabled = not paused
    sync.paused_reason = ""
    sync.next_run_at = None if paused else syncs.next_run(sync, _now())


def disable(sync: Any, module: str) -> None:
    """Findings off: the next run withdraws what XTM One pushed to *module*.

    A paused sync is resumed, since a paused sync never runs and the findings would stay in the module.
    """
    sync.filters = switched(module, sync.filters, on=False)
    if not sync.enabled or sync.paused_reason:
        set_paused(sync, paused=False)


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime.now(UTC)
