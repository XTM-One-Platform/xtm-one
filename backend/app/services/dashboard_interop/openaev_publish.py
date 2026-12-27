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

"""Publishing to OpenAEV (:mod:`.publishing`): its dashboard export, sent to ``POST /api/custom-dashboards/import``.

The import is tenant-scoped when the integration names a tenant; OpenAEV
checks the person's DASHBOARD write.
"""

from __future__ import annotations

from urllib.parse import quote

from app.core.suite_products import DashboardTarget

from .openaev import build_export_zip
from .publishing import Draft, ExportFile, checked_id

TARGETS: tuple[DashboardTarget, ...] = ("openaev",)


def build_file(target: str, draft: Draft) -> ExportFile:
    """The ZIP OpenAEV imports, the simulation and scenario inputs its widgets read as its parameters."""
    from app.services.dashboard_widget_packs import entity_inputs_read

    content, report = build_export_zip(
        draft.title,
        draft.widgets,
        description=draft.description,
        inputs=entity_inputs_read(draft.definition, draft.widgets),
    )
    return ExportFile(content, f"{draft.file_stem}.zip", "application/zip", report.notes)


async def send(target: str, client, export: ExportFile) -> tuple[str, str]:
    from app.services.dashboard_live._http import request_json

    prefix = f"/api/tenants/{quote(client.tenant_id, safe='')}" if client.tenant_id else "/api"
    answer = await request_json(
        "POST",
        f"{client.base_url}{prefix}/custom-dashboards/import",
        client.headers,
        files={"file": (export.filename, export.content, export.media_type)},
        what="OpenAEV",
    )
    remote_id = _created_id(answer)
    return remote_id, f"{client.base_url}/admin/workspaces/custom_dashboards/{quote(remote_id, safe='')}"


def _created_id(answer: object) -> str:
    data = answer.get("data") if isinstance(answer, dict) else None
    if isinstance(data, list):
        data = data[0] if data else None
    return checked_id(data.get("id") if isinstance(data, dict) else None, "OpenAEV")
