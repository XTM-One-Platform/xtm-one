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
distributor). Pause and resume flip the sync's ``enabled``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import exposure_distribution as distribution

#: The sync filter key that switches each module's findings push on.
SWITCH: dict[str, str] = {"opencrq": "findings", "opencti": "push_findings", "openaev": "findings"}
#: The finding kinds each module accepts (a secret never leaves; OpenCTI pushes CVE vulnerabilities only).
KINDS: dict[str, tuple[str, ...]] = {
    "opencrq": ("vulnerability", "code_flaw"),
    "opencti": ("vulnerability",),
    "openaev": ("vulnerability", "code_flaw"),
}
#: The ``finding_*`` filter keys the Enable dialog may write (OpenCTI reads none of them but the purge list).
FILTER_KEYS: tuple[str, ...] = (
    "finding_kinds",
    "finding_providers",
    "finding_severities",
    "finding_kev",
    "finding_min_cvss",
    "finding_min_epss",
)
SECTION = "assets"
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
        return out
    kinds = [str(k) for k in raw.get("finding_kinds") or [] if str(k) in KINDS[module]]
    if kinds:
        out["finding_kinds"] = sorted(set(kinds))
    for key in ("finding_providers", "finding_severities"):
        values = sorted({str(v).strip().lower() for v in raw.get(key) or [] if str(v).strip()})
        if values:
            out[key] = values[:50]
    if raw.get("finding_kev") is True:
        out["finding_kev"] = True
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
        for key in FILTER_KEYS:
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
    """The outbound ``assets`` sync to *module* (the oldest when several were saved), or ``None``."""
    from app.models.organization_context import OrganizationContextSync as S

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
        from app.services.organization_opencti import opencti_gql

        return not isinstance(await opencti_gql(db, str(user_id)), str), True, ""
    if module == "opencrq":
        from app.integrations.providers.opencrq.procedure_manifest import read_manifest_or_error
        from app.services.exposure_distribution_opencrq import EVIDENCE_PROCEDURE, EVIDENCE_WITHDRAW_PROCEDURE
        from app.services.organization_context_opencrq import _opencrq_connection
        from app.services.organization_context_opencrq_outbound import PUSH_PROCEDURE, WITHDRAW_PROCEDURE

        connection = await _opencrq_connection(db, str(user_id))
        if isinstance(connection, str):
            return False, False, ""
        manifest, error = await read_manifest_or_error(*connection)
        if error:
            return True, False, error
        served = manifest is not None and all(
            manifest.serves(p)
            for p in (PUSH_PROCEDURE, WITHDRAW_PROCEDURE, EVIDENCE_PROCEDURE, EVIDENCE_WITHDRAW_PROCEDURE)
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
        "filterable": module != "opencti",
        "sync_id": str(sync.id) if sync is not None else None,
        "run_as_user_id": str(sync.owner_user_id) if sync is not None and sync.owner_user_id else None,
        "filters": {k: filters[k] for k in FILTER_KEYS if k in filters},
        "destination": distribution.destination_view(sync)
        if sync is not None and distribution.is_destination(sync)
        else None,
    }
    return view


async def preview(db: AsyncSession, module: str, *, run_as: uuid.UUID, finding: Mapping[str, Any]) -> dict[str, Any]:
    """What the next run would push and withdraw with *finding* filters, planned with ``apply=False``."""
    from app.services.organization_context_outbound import run_outbound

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
        "error": stats.error,
        "status_text": distribution.NOT_SUPPORTED if stats.outcome == "not_supported" else "",
    }


async def enable(db: AsyncSession, module: str, *, run_as: uuid.UUID, finding: Mapping[str, Any]) -> Any:
    """Switch findings on for *module* with *finding* filters, the sync created (daily) when absent.

    A destination created or switched on is queued for the scheduler's next tick (#4990), so its first push
    runs within minutes, never at the next daily slot; the daily schedule takes over after that run.
    """
    from app.models.organization_context import OrganizationContextSync
    from app.services import organization_context_sync as syncs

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
    sync.filters = switched(module, sync.filters, on=True, finding=finding)
    sync.owner_user_id = run_as
    if not was_on:
        # Only an off destination is switched on; saving the filters of an on or paused one keeps its
        # pause and schedule as they are (Resume is the control that resumes a paused push).
        sync.enabled = True
        sync.paused_reason = ""
        syncs.queue_now(sync, _now())
    return sync


def set_paused(sync: Any, *, paused: bool) -> None:
    from app.services import organization_context_sync as syncs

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
