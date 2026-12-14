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

"""Dashboards an integration ships - what an integration pack brings to the Dashboard Studio.

An integration provider may ship one ready-made dashboard, as a file:
``app/data/integration_dashboards/<provider>.json``, a dashboard definition
(version 2, ``dashboard_definition``) whose data sources read that provider:

* every ``integration`` data source names a read tool of the provider and
  **no** ``integration_id``: which integration it reads is the one the
  dashboard is created from (:func:`bind`), so a file moves between
  installations like a widget pack;
* the other sources it may hold read nothing of anyone's (``static``,
  ``derived``): a source pointing at an assignment, an agent, a variable or a
  knowledge base exists on one installation only, and is refused.

Creating it (:func:`create_from_integration`) writes an ordinary dashboard
owned by the person, through ``save_dashboard``: validated, every source
checked against the writer (a read tool of an integration they may use with
their own credential), kept as a version, then opened and edited in the studio
like any other. Each viewer still reads with their own access
(``dashboard_sources``). The dashboard is tagged ``integration`` and
``integration:<provider>``; the integration it reads is in its sources.

An imported integration bundle ships one the same way, as the ``dashboard``
field of its ``metadata.json`` (:data:`BUNDLE_DASHBOARD_KEY`): checked when the
bundle is imported (:func:`check_bundle_dashboard`), its ``integration``
sources naming the bundle's own read tools only, and read back from the
bundle's definition (:func:`provider_dashboard`).

The catalog says which providers ship one (:func:`shipped_summary`,
:func:`dashboard_summary`), so the integration's page offers it; nothing is
seeded at startup.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.custom_dashboard import CustomDashboard
from app.services.custom_dashboard_spec import MAX_TITLE_CHARS, DashboardSpecError
from app.services.dashboard_definition import validate_definition, visualization_count

logger = logging.getLogger(__name__)

DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "data" / "integration_dashboards"
#: Stands in for the integration while a shipped dashboard is checked: never stored.
_UNBOUND = uuid.UUID(int=0)
#: The data sources a shipped dashboard may hold besides ``integration``: they read nothing of anyone's.
_PORTABLE_SOURCE_TYPES = ("integration", "static", "derived")
_PROVIDER_RE = re.compile(r"^[a-z0-9_]{1,60}$")
TAG = "integration"


class IntegrationDashboardError(Exception):
    """A shipped dashboard that cannot be read, or created for this integration; the message says why."""


def _integration_sources(definition: dict) -> list[dict]:
    return [
        source
        for source in (definition.get("dataSources") or {}).values()
        if isinstance(source, dict) and source.get("type") == "integration"
    ]


def bind(definition: dict, integration_id: uuid.UUID | str) -> dict:
    """A copy of *definition* whose every ``integration`` data source reads through *integration_id*."""
    bound = copy.deepcopy(definition)
    for source in _integration_sources(bound):
        source["options"] = {**(source.get("options") or {}), "integration_id": str(integration_id)}
    return bound


def unbind(definition: dict) -> dict:
    """A copy of *definition* with no integration named: how a shipped file is written."""
    loose = copy.deepcopy(definition)
    for source in _integration_sources(loose):
        (source.get("options") or {}).pop("integration_id", None)
    return loose


def check_shipped(document: object, *, where: str = "dashboard") -> dict:
    """A shipped dashboard as a definition with no integration named; :class:`IntegrationDashboardError` otherwise."""
    if not isinstance(document, dict):
        raise IntegrationDashboardError(f"{where}: a dashboard definition is a JSON object")
    sources = document.get("dataSources") or {}
    if not isinstance(sources, dict):
        raise IntegrationDashboardError(f"{where}: dataSources is an object")
    for sid, source in sources.items():
        kind = source.get("type") if isinstance(source, dict) else None
        if kind not in _PORTABLE_SOURCE_TYPES:
            raise IntegrationDashboardError(
                f"{where}: data source '{sid}' is of type {kind!r}; a shipped dashboard reads its integration "
                f"({', '.join(_PORTABLE_SOURCE_TYPES)} sources only)"
            )
        if kind == "integration" and (source.get("options") or {}).get("integration_id"):
            raise IntegrationDashboardError(
                f"{where}: data source '{sid}' names an integration; a shipped dashboard is bound when it is created"
            )
    if not _integration_sources(document):
        raise IntegrationDashboardError(f"{where}: a shipped dashboard reads its integration through at least one source")
    try:
        checked = validate_definition(bind(document, _UNBOUND))
    except DashboardSpecError as exc:
        raise IntegrationDashboardError(f"{where}: {str(exc).splitlines()[-1].strip(' -')}") from None
    return unbind(checked)


@lru_cache(maxsize=1)
def shipped_dashboards() -> dict[str, dict]:
    """provider -> its shipped dashboard, checked; a file that fails its checks is left out and logged."""
    shipped: dict[str, dict] = {}
    for path in sorted(DASHBOARD_DIR.glob("*.json")):
        if not _PROVIDER_RE.fullmatch(path.stem):
            logger.warning("Integration dashboard %s: not named after a provider", path.name)
            continue
        try:
            shipped[path.stem] = check_shipped(json.loads(path.read_text(encoding="utf-8")), where=path.name)
        except (OSError, ValueError, IntegrationDashboardError) as exc:
            logger.warning("Integration dashboard %s refused: %s", path.name, str(exc)[:300])
    return shipped


def shipped_dashboard(provider: str) -> dict | None:
    return shipped_dashboards().get(provider)


#: The ``metadata.json`` field an integration bundle ships its dashboard in.
BUNDLE_DASHBOARD_KEY = "dashboard"
_BUNDLE_WHERE = f"metadata.json field '{BUNDLE_DASHBOARD_KEY}'"


def _bundle_read_tools(metadata: dict) -> set[str]:
    tools = metadata.get("tools")
    if not isinstance(tools, list):
        tools = metadata.get("available_tools")
    return {
        tool["name"].strip()
        for tool in tools or []
        if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool.get("tool_type") == "read"
    }


def check_bundle_dashboard(metadata: object) -> dict | None:
    """The dashboard a bundle's *metadata* ships, checked as a shipped file is; ``None`` when it ships none.

    :class:`IntegrationDashboardError` when it is malformed or one of its sources reads a tool the bundle does
    not declare, or declares as anything but ``read``: a dashboard only reads.
    """
    if not isinstance(metadata, dict) or metadata.get(BUNDLE_DASHBOARD_KEY) is None:
        return None
    checked = check_shipped(metadata[BUNDLE_DASHBOARD_KEY], where=_BUNDLE_WHERE)
    read_tools = _bundle_read_tools(metadata)
    for sid, source in (checked.get("dataSources") or {}).items():
        tool = (source.get("options") or {}).get("tool") if source.get("type") == "integration" else None
        if tool is not None and tool not in read_tools:
            raise IntegrationDashboardError(
                f"{_BUNDLE_WHERE}: data source '{sid}' reads '{tool}', which is not one of the bundle's read tools"
            )
    return checked


def bundle_dashboard(metadata: object) -> dict | None:
    """The dashboard a stored bundle definition ships; ``None`` without one, or when it no longer passes its checks
    (logged: the bundle was imported before a check it now fails)."""
    try:
        return check_bundle_dashboard(metadata)
    except IntegrationDashboardError as exc:
        logger.warning("Bundle dashboard refused: %s", str(exc)[:300])
        return None


async def provider_dashboard(db: AsyncSession, provider: str) -> dict | None:
    """The dashboard *provider* ships: its file for a built-in provider, its bundle's for an enabled imported one."""
    shipped = shipped_dashboard(provider)
    if shipped is not None or not provider.startswith("custom:"):
        # An imported bundle's provider is always ``custom:<slug>``.
        return shipped
    from sqlalchemy import select

    from app.models.custom_integration_definition import CustomIntegrationDefinition

    metadata = (
        await db.execute(
            select(CustomIntegrationDefinition.metadata_json).where(
                CustomIntegrationDefinition.provider_key == provider,
                CustomIntegrationDefinition.enabled.is_(True),
            )
        )
    ).scalar_one_or_none()
    return bundle_dashboard(metadata)


def shipped_summary(provider: str) -> dict[str, Any] | None:
    """What the catalog says of *provider*'s shipped dashboard: its title, description and size; ``None`` without one."""
    return dashboard_summary(shipped_dashboard(provider))


def dashboard_summary(definition: dict | None) -> dict[str, Any] | None:
    """What the catalog says of a provider's dashboard *definition*; ``None`` without one."""
    if definition is None:
        return None
    return {
        "title": definition.get("title"),
        "description": definition.get("description"),
        "visualization_count": visualization_count(definition),
        "tools": sorted({str((s.get("options") or {}).get("tool")) for s in _integration_sources(definition)}),
    }


def _title_for(template_title: str, integration_name: str) -> str:
    """The template's title, the integration named after it when several of a provider may exist."""
    title = f"{template_title} - {integration_name}".strip()
    return title if len(title) <= MAX_TITLE_CHARS else template_title[:MAX_TITLE_CHARS]


async def create_from_integration(db: AsyncSession, *, user_id: uuid.UUID, integration: Any) -> CustomDashboard:
    """Create *integration*'s shipped dashboard for *user_id*, reading through *integration*.

    Raises :class:`IntegrationDashboardError` when its provider ships none, and
    ``DashboardSpecError`` when the writer cannot read through it (a source
    checked against them by ``save_dashboard``). Not committed.
    """
    from app.services.custom_dashboards import clean_tags, save_dashboard

    template = await provider_dashboard(db, str(integration.provider))
    if template is None:
        raise IntegrationDashboardError("This integration ships no dashboard.")
    spec = bind(template, integration.id)
    spec["title"] = _title_for(str(template.get("title") or "Dashboard"), str(integration.name))
    dashboard = await save_dashboard(
        db,
        user_id=user_id,
        spec_payload=spec,
        source="manual",
        summary=f"created from the integration '{integration.name}'",
    )
    dashboard.tags = clean_tags([TAG, f"{TAG}:{integration.provider}"])
    return dashboard


__all__ = [
    "BUNDLE_DASHBOARD_KEY",
    "IntegrationDashboardError",
    "bind",
    "bundle_dashboard",
    "check_bundle_dashboard",
    "check_shipped",
    "create_from_integration",
    "dashboard_summary",
    "provider_dashboard",
    "shipped_dashboard",
    "shipped_dashboards",
    "shipped_summary",
    "unbind",
]
