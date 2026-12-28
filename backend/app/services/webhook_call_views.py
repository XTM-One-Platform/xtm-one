# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The recorded webhook calls as an administrator reads them, on the page and through an agent.

``webhook_deliveries`` keeps ids; this names them: the integration, assignment,
flow or signal source each call was sent to. One reading for both surfaces, so
they never disagree. The callers check that the reader is an administrator.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import canonical_ip, safe_uuid
from app.services import webhook_deliveries
from app.services.webhook_deliveries import OUTCOMES, VERDICTS, CallFilter

#: The most values one filter may name.
MAX_FILTER_VALUES = 50
#: The most targets a page offers as filter choices, the most called first.
MAX_TARGET_CHOICES = 200


class InvalidCallFilterError(ValueError):
    """A filter that cannot be read, with the sentence to answer."""


def checked_filter(
    *,
    verdicts: Iterable[str] = (),
    outcomes: Iterable[str] = (),
    addresses: Iterable[str] = (),
    run_id: str = "",
    call_id: str = "",
    **rest: Any,
) -> CallFilter:
    """The filter of a read, its values checked: a misspelt one is refused, never read as "nothing found"."""
    verdicts, outcomes = tuple(verdicts), tuple(outcomes)
    for name, given, known in (("verdict", verdicts, VERDICTS), ("outcome", outcomes, OUTCOMES)):
        unknown = [value for value in given if value not in known]
        if unknown:
            raise InvalidCallFilterError(f"Unknown {name} {unknown[0]!r}: use one of {', '.join(known)}.")
    parsed_addresses = []
    for address in addresses:
        try:
            ipaddress.ip_address(address)
        except ValueError:
            raise InvalidCallFilterError(f"{address!r} is not an IP address.") from None
        parsed_addresses.append(canonical_ip(address) or address)
    for name, value in (("run_id", run_id), ("call_id", call_id)):
        if value and safe_uuid(value) is None:
            raise InvalidCallFilterError(f"{name} must be a UUID.")
    wanted = CallFilter(
        verdicts=verdicts,
        outcomes=outcomes,
        addresses=tuple(parsed_addresses),
        run_id=run_id.lower(),
        call_id=call_id.lower(),
        **rest,
    )
    if any(
        len(values) > MAX_FILTER_VALUES
        for values in (wanted.verdicts, wanted.outcomes, wanted.addresses, wanted.providers, wanted.targets)
    ):
        raise InvalidCallFilterError(f"At most {MAX_FILTER_VALUES} values per filter.")
    if wanted.since and wanted.until and wanted.since > wanted.until:
        raise InvalidCallFilterError("The start of the period is after its end.")
    return wanted


def provider_name(provider: str) -> str:
    """The product name of *provider*: an integration, a chat channel or an agent account."""
    from app.api.v1.channel_bots import CHANNEL_BOT_CATALOG
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.services.agent_accounts.providers import get_provider

    entry: Any = PROVIDER_CATALOG.get(provider) or CHANNEL_BOT_CATALOG.get(f"{provider}_bot") or {}
    account = get_provider(provider)
    return str(entry.get("name") or (account.label if account else provider.replace("_", " ").title()))


async def _target_names(db: AsyncSession, targets: Iterable[str]) -> dict[str, str]:
    """The name of each ``kind:id`` target that still exists."""
    from app.models.assignment import Assignment
    from app.models.ctem_webhook_source import CtemWebhookSource
    from app.models.flow import Flow
    from app.models.integration import Integration

    models: dict[str, Any] = {
        "assignment": Assignment,
        "flow": Flow,
        "integration": Integration,
        "ctem_source": CtemWebhookSource,
    }
    wanted: dict[str, set[Any]] = {}
    for target in targets:
        kind, _, value = target.partition(":")
        target_id = safe_uuid(value)
        if kind in models and target_id is not None:
            wanted.setdefault(kind, set()).add(target_id)
    names: dict[str, str] = {}
    for kind, ids in wanted.items():
        model = models[kind]
        for row in (await db.execute(select(model.id, model.name).where(model.id.in_(ids)))).all():
            names[f"{kind}:{row.id}"] = row.name
    return names


async def _run_links(db: AsyncSession, run_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """What each run is, by id: of an assignment or of a flow, and its name. A deleted run is absent."""
    from app.models.assignment import Assignment, AssignmentRun
    from app.models.flow import Flow
    from app.models.flow_run import FlowRun

    ids = {run_id for value in run_ids if (run_id := safe_uuid(value)) is not None}
    if not ids:
        return {}
    links: dict[str, dict[str, Any]] = {}
    assignment_runs = (
        select(AssignmentRun.id, Assignment.name)
        .outerjoin(Assignment, Assignment.id == AssignmentRun.assignment_id)
        .where(AssignmentRun.id.in_(ids))
    )
    for run_id, name in (await db.execute(assignment_runs)).all():
        links[str(run_id)] = {"id": str(run_id), "kind": "assignment", "name": name, "flow_id": None}
    flow_runs = select(FlowRun.id, FlowRun.flow_id, Flow.name).join(Flow, Flow.id == FlowRun.flow_id)
    for run_id, flow_id, name in (await db.execute(flow_runs.where(FlowRun.id.in_(ids)))).all():
        links[str(run_id)] = {"id": str(run_id), "kind": "flow", "name": name, "flow_id": str(flow_id)}
    return links


async def read(
    db: AsyncSession,
    wanted: CallFilter,
    *,
    limit: int,
    offset: int,
    senders: int = 100,
    sort: str = "time",
    descending: bool = True,
) -> dict[str, Any]:
    """The calls *wanted* keeps, named, with their counts. Raises ``CallsUnavailableError``."""
    calls = await webhook_deliveries.read_calls(
        wanted, limit=limit, offset=offset, senders=senders, sort=sort, descending=descending
    )
    targets = dict(list(calls.targets.items())[:MAX_TARGET_CHOICES])
    names = await _target_names(db, {*targets, *(row["target"] for row in calls.rows)})
    links = await _run_links(db, (run_id for row in calls.rows for run_id in row["runs"]))
    return {
        "since": calls.since.isoformat(),
        "until": calls.until.isoformat(),
        "counts_since": calls.counts_since.isoformat(),
        "retention_days": webhook_deliveries.retention_days(),
        "max_records": webhook_deliveries.max_records(),
        "calls": [
            {
                **row,
                "target_name": names.get(row["target"]),
                "provider_name": provider_name(row["provider"]),
                "run_links": [links[run_id] for run_id in row["runs"] if run_id in links],
            }
            for row in calls.rows
        ],
        "total": calls.total,
        "verdicts": calls.verdicts,
        "outcomes": calls.outcomes,
        "providers": [
            {"provider": key, "name": provider_name(key), "count": count} for key, count in calls.providers.items()
        ],
        "targets": [{"target": key, "name": names.get(key), "count": count} for key, count in targets.items()],
        "senders": calls.senders,
        "senders_total": calls.senders_total,
        "left_out": calls.left_out,
        "not_attributed": calls.not_attributed,
        "not_recorded": calls.not_recorded,
    }
