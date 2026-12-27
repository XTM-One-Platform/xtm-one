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

"""Export a custom dashboard, or publish it to OpenCTI or OpenAEV as one of theirs.

The two directions of the interop (``dashboard_interop``) applied to a stored
dashboard:

* **Export** - the file each platform imports, downloaded: an OpenCTI
  dashboard export (JSON, base64 manifest), an OpenCTI custom view (the same,
  of the entity type the dashboard's entity input picks: the widgets reading it
  read the page's entity, ``SELF_ID``), an OpenAEV dashboard export (ZIP of
  JSON:API), or an XTM One widget pack. Only what the format can hold is
  written; the rest is listed in the report (an OpenCTI dashboard cannot draw
  an OpenAEV widget, nor an XTM One score). An OpenCTI saved filter a widget
  names is written in place (:func:`inline_saved_filters`): its id means
  nothing outside the OpenCTI it was saved in.
* **Publish** - the same file sent through an integration the person can use
  (``platform_access``: their own access - a platform-managed integration acts
  as them, so OpenCTI checks EXPLORE_EXUPDATE, OpenAEV its DASHBOARD write):
  OpenCTI ``workspaceConfigurationImport(file)`` (a custom view:
  ``customViewConfigurationImport``, SETTINGS_SETCUSTOMIZATION), OpenAEV
  ``POST /api/custom-dashboards/import``. What came back is recorded
  (``CustomDashboardPublication``). The platform's copy is its own from then on.

OpenCRQ has no custom dashboards (its dashboards are pages of its app), so a
dashboard is never published there: its OpenCRQ widgets stay XTM One's.

What each platform imports and how it is sent is its own module
(``dashboard_interop.<id>_publish``); sharing on the XTM Hub is
``dashboard_interop.xtm_hub_share``.

Every failure is a :class:`PublishError` with a sentence safe to show; what a
platform said goes to the logs only.
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.suite_products import PRODUCT_IDS, DashboardTarget, product_name
from app.models.custom_dashboard import CustomDashboard, CustomDashboardPublication
from app.services.dashboard_interop.publishing import Draft, ExportFile, ExportFormat, PublishError, publisher_of

logger = logging.getLogger(__name__)

#: Publications per person per minute.
PUBLISHES_PER_MINUTE = 5
#: Files per person per minute whose saved filters are read to be written in place.
SAVED_FILTER_READS_PER_MINUTE = 20


def _widgets(dashboard: CustomDashboard) -> list[dict]:
    """The dashboard's visualizations that have a widget form (content, platform), in reading order."""
    from app.services.dashboard_definition import summary_widgets

    return summary_widgets(dashboard.spec)


async def inline_saved_filters(
    db: AsyncSession, user_id: uuid.UUID, widgets: list[dict], *, only: str | None = None
) -> tuple[list[dict], list[str]]:
    """*widgets* with the platform's saved filters they name read and written in place, and the notes of those left.

    *only*: the one platform whose widgets are read (every one by default).
    Each is read through the widget's integration with *user_id*'s own access
    (``resolve_platform_client``), as a widget is drawn: a file leaves the platform
    the filter was saved in, where its id means nothing. One that cannot be read
    (an integration the person cannot use, a filter they cannot see) keeps its id.
    """
    from app.core.egress import egress_route
    from app.services.dashboard_live import LiveError, live_adapter
    from app.services.platform_access import PlatformAccessError, resolve_platform_client

    def names_saved(widget: dict) -> bool:
        source, native = widget.get("source"), widget.get("native")
        if widget.get("kind") != "platform" or source not in PRODUCT_IDS or not isinstance(native, dict):
            return False
        if only is not None and source != only:
            return False
        names = getattr(live_adapter(source), "names_saved_filter", None)
        return names is not None and names(native)

    if not any(names_saved(w) for w in widgets):
        return widgets, []
    if not await _saved_filter_budget(user_id):
        return widgets, [
            "Saved filters were read too often in the last minute: they keep their ids; export again shortly."
        ]
    out: list[dict] = []
    notes: list[str] = []
    caches: dict[str, dict[str, dict]] = {}
    for widget in widgets:
        native = widget.get("native")
        if not names_saved(widget):
            out.append(widget)
            continue
        integration_id = str(widget.get("integration_id") or "")
        source = str(widget["source"])
        try:
            client = await resolve_platform_client(db, user_id, integration_id, source)
            with egress_route(client.route):
                # Each filter on its own: one that cannot be read keeps its id, the others are written in place.
                resolved = await live_adapter(source).resolve_saved_filters(
                    client, native, caches.setdefault(integration_id, {}), keep_unreadable=True
                )
        except (PlatformAccessError, LiveError) as exc:
            logger.info(
                "Saved filters of widget %r not inlined: %s", str(widget.get("id"))[:80], getattr(exc, "code", "access")
            )
            resolved = native
        out.append({**widget, "native": resolved})
        if names_saved({**widget, "native": resolved}):
            label, platform = widget.get("title") or widget.get("id"), product_name(source)
            notes.append(
                f"Widget '{label}' reads an {platform} saved filter you cannot read: it keeps its id, "
                f"which only that {platform} knows."
            )
    return out, notes


async def _saved_filter_budget(user_id: uuid.UUID) -> bool:
    """Whether *user_id* may have a file's saved filters read now (:data:`SAVED_FILTER_READS_PER_MINUTE`)."""
    from fastapi import HTTPException

    from app.core.rate_limit import enforce_rate_limit

    try:
        await enforce_rate_limit(
            None,
            "dashboard-saved-filter-reads",
            limit=SAVED_FILTER_READS_PER_MINUTE,
            window_seconds=60,
            bucket=str(user_id),
        )
    except HTTPException as exc:
        if exc.status_code == 429:
            return False
        raise
    return True


async def export_dashboard_file(
    db: AsyncSession, user_id: uuid.UUID, dashboard: CustomDashboard, fmt: ExportFormat, *, name: str | None = None
) -> ExportFile:
    """:func:`build_export`, with the saved filters the file would carry read as *user_id* and written in place."""
    found = publisher_of(fmt)
    # A platform's file carries that platform's widgets only, a pack every one.
    widgets, notes = await inline_saved_filters(
        db, user_id, _widgets(dashboard), only=found[0] if found is not None else None
    )
    export = build_export(dashboard, fmt, name=name, widgets=widgets)
    export.notes = [*notes, *export.notes]
    return export


def build_export(
    dashboard: CustomDashboard, fmt: ExportFormat, *, name: str | None = None, widgets: list[dict] | None = None
) -> ExportFile:
    """The file *fmt* imports, from the stored dashboard (or *widgets*, its widgets as they leave); :class:`PublishError` when nothing fits."""
    from app.services.dashboard_definition import upgrade
    from app.services.dashboard_interop import InteropError
    from app.services.dashboard_interop.pack_format import build_pack
    from app.services.dashboard_widget_packs import entity_inputs_read

    draft = Draft(
        title=(name or dashboard.title or "Dashboard").strip(),
        definition=upgrade(dashboard.spec),
        widgets=_widgets(dashboard) if widgets is None else widgets,
    )
    found = publisher_of(fmt)
    if found is not None:
        try:
            return found[1].build_file(fmt, draft)
        except InteropError as exc:
            raise PublishError(str(exc)) from None
    document = build_pack(
        draft.title, draft.description, draft.widgets, entity_inputs_read(draft.definition, draft.widgets)
    )
    return ExportFile(
        json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8"),
        f"{draft.file_stem}.json",
        "application/json",
    )


async def enforce_publish_rate(user_id: uuid.UUID) -> None:
    """:data:`PUBLISHES_PER_MINUTE`, whatever the dashboard is published to."""
    from fastapi import HTTPException

    from app.core.rate_limit import enforce_rate_limit

    try:
        await enforce_rate_limit(
            None, "dashboard-publish", limit=PUBLISHES_PER_MINUTE, window_seconds=60, bucket=str(user_id)
        )
    except HTTPException as exc:
        if exc.status_code == 429:
            raise PublishError("Too many publications in a minute: try again shortly.") from None
        raise


async def publish_dashboard(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    dashboard: CustomDashboard,
    target: DashboardTarget,
    integration_id: uuid.UUID | str,
    name: str | None = None,
) -> tuple[CustomDashboardPublication, list[str]]:
    """Send the dashboard to *target* through *integration_id*, as *user_id*; the record and the report."""
    from app.core.egress import egress_route
    from app.services.dashboard_live import LiveError
    from app.services.platform_access import PlatformAccessError, resolve_platform_client

    found = publisher_of(target)
    if found is None:
        raise PublishError("A dashboard is published to OpenCTI or OpenAEV; OpenCRQ has no custom dashboards.")
    source, publisher = found
    platform = product_name(source)
    # The budget first: nothing is read, not even the file's saved filters, past it.
    await enforce_publish_rate(user_id)
    export = await export_dashboard_file(db, user_id, dashboard, target, name=name)
    try:
        client = await resolve_platform_client(db, user_id, integration_id, source)
    except PlatformAccessError:
        raise PublishError(f"The {platform} integration is not one you can use.") from None
    try:
        with egress_route(client.route):
            remote_id, remote_url = await publisher.send(target, client, export)
    except LiveError as exc:
        reasons = {
            "access_denied": f"{platform} refused: your account may not create dashboards there.",
            "timeout": f"{platform} took too long to answer.",
        }
        raise PublishError(reasons.get(exc.code, f"{platform} could not import the dashboard.")) from None
    record = CustomDashboardPublication(
        dashboard_id=dashboard.id,
        revision=dashboard.revision,
        integration_id=client.integration_id,
        target=target,
        remote_id=remote_id,
        remote_url=remote_url[:1000],
        published_by=user_id,
    )
    db.add(record)
    await db.flush()
    return record, export.notes


def serialize_publication(record: CustomDashboardPublication) -> dict:
    return {
        "id": str(record.id),
        "target": record.target,
        "revision": record.revision,
        "integration_id": str(record.integration_id),
        "remote_id": record.remote_id,
        "remote_url": record.remote_url,
        "published_by": str(record.published_by) if record.published_by else None,
        "published_at": record.published_at.isoformat() if record.published_at else None,
    }


__all__ = ["ExportFile", "PublishError", "build_export", "publish_dashboard", "serialize_publication"]
