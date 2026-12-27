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

"""Share a custom dashboard on the XTM Hub: its OpenCTI export, a new resource of a dashboards library.

The library is the Hub's OpenCTI custom dashboards one that the person's Hub
token may publish to (``xtm_hub.publish_hub_resource``: the uploader is the
token's own user, the resource starts inactive until a person activates it on
the Hub), through an XTM Hub integration the person can use.
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.custom_dashboard import CustomDashboard, CustomDashboardPublication

from .publishing import PublishError

logger = logging.getLogger(__name__)

#: The Hub library a dashboard is shared to.
HUB_DASHBOARDS_LIBRARY = "opencti_custom_dashboards"
_HUB_SHORT_DESCRIPTION = 300


async def share_on_hub(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    dashboard: CustomDashboard,
    integration_id: uuid.UUID | str,
    name: str | None = None,
    short_description: str | None = None,
    description: str | None = None,
) -> tuple[CustomDashboardPublication, list[str]]:
    """Publish the dashboard's OpenCTI export on the XTM Hub, as *user_id*; the record and the report."""
    import secrets

    from app.core.egress import egress_route
    from app.integrations.providers.xtm_hub import (
        find_publishable_library,
        hub_api_token,
        library_page_url,
        publish_hub_resource,
        xtm_hub_base_url,
    )
    from app.services.dashboard_definition import upgrade
    from app.services.dashboard_publish import enforce_publish_rate, export_dashboard_file
    from app.services.platform_access import PlatformAccessError, resolve_platform_client

    from .opencti import slug

    await enforce_publish_rate(user_id)
    export = await export_dashboard_file(db, user_id, dashboard, "opencti", name=name)
    version = str(json.loads(export.content).get("openCTI_version") or "")
    title = (name or dashboard.title or "Dashboard").strip()[:200]
    subtitle = upgrade(dashboard.spec).get("description")
    short = " ".join((short_description or subtitle or f"{title}: an OpenCTI dashboard shared from XTM One").split())[
        :_HUB_SHORT_DESCRIPTION
    ]
    try:
        client = await resolve_platform_client(db, user_id, integration_id, "xtm_hub")
    except PlatformAccessError:
        raise PublishError("The XTM Hub integration is not one you can use.") from None
    base_url = xtm_hub_base_url(client.base_url)
    with egress_route(client.route):
        token, err = await hub_api_token(base_url, client.credential)
        library_id = None
        if not err:
            library_id, err = await find_publishable_library(base_url, token, HUB_DASHBOARDS_LIBRARY)
        created = None
        if not err and library_id:
            created, err = await publish_hub_resource(
                base_url,
                token,
                library_id=library_id,
                name=title,
                slug=f"{slug(title) or 'dashboard'}-{secrets.token_hex(3)}",
                short_description=short,
                description=(description or "").strip() or short,
                product_version=version,
                file_bytes=export.content,
                filename=export.filename,
                content_type=export.media_type,
            )
    if err or created is None or library_id is None:
        logger.warning("Dashboard share on the XTM Hub refused: %r", str(err)[:300])
        if err and "UPLOAD" in err:
            raise PublishError(
                "Your XTM Hub account may not publish to an OpenCTI dashboards library: ask for the library's "
                "upload right in your organization."
            ) from None
        raise PublishError("The XTM Hub could not publish the dashboard.") from None
    record = CustomDashboardPublication(
        dashboard_id=dashboard.id,
        revision=dashboard.revision,
        integration_id=client.integration_id,
        target="xtm_hub",
        remote_id=str(created["id"])[:200],
        remote_url=library_page_url(base_url, HUB_DASHBOARDS_LIBRARY, library_id, str(created["id"]))[:1000],
        published_by=user_id,
    )
    db.add(record)
    await db.flush()
    return record, export.notes
