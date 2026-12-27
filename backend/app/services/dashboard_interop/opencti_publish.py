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

"""Publishing to OpenCTI (:mod:`.publishing`), as one of its dashboards or as a custom view of an entity type.

A dashboard goes to ``workspaceConfigurationImport(file)`` (OpenCTI checks
EXPLORE_EXUPDATE), a custom view to ``customViewConfigurationImport``
(SETTINGS_SETCUSTOMIZATION), both GraphQL multipart uploads.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import quote

from app.core.suite_products import DashboardTarget

from .opencti import CUSTOM_VIEW_TOKEN, build_custom_view_export, build_dashboard_export
from .publishing import Draft, ExportFile, PublishError, checked_id

logger = logging.getLogger(__name__)

_CUSTOM_VIEW: DashboardTarget = "opencti-custom-view"
TARGETS: tuple[DashboardTarget, ...] = ("opencti", _CUSTOM_VIEW)

_DASHBOARD_IMPORT = """
mutation XtmOneDashboardImport($file: Upload!) {
  workspaceConfigurationImport(file: $file)
}"""
_CUSTOM_VIEW_IMPORT = """
mutation XtmOneCustomViewImport($targetEntityType: String!, $file: Upload!) {
  customViewConfigurationImport(targetEntityType: $targetEntityType, file: $file) { id }
}"""


def _custom_view_entity(definition: dict) -> tuple[str, str] | None:
    """The token and entity type of the OpenCTI entity input the dashboard's OpenCTI widgets read, or ``None``.

    That input is what an OpenCTI custom view reads from its page: the custom view
    import's own input (token ``entity``) first, else the first entity input of a
    single OpenCTI type that a widget reads.
    """
    from app.services.dashboard_definition import summary_widgets
    from app.services.dashboard_tokens import names_in

    widgets = summary_widgets(definition)
    read = set().union(*(names_in(w.get("native")) for w in widgets if w.get("source") == "opencti"))
    candidates = []
    for entry in (definition.get("inputs") or {}).values():
        options = entry.get("options") if isinstance(entry, dict) and isinstance(entry.get("options"), dict) else {}
        types = options.get("entityTypes") or []
        if (
            entry.get("type") == "input.entity"
            and options.get("source") == "opencti"
            and entry.get("token") in read
            and len(types) == 1
        ):
            candidates.append((str(entry["token"]), str(types[0])))
    candidates.sort(key=lambda pair: pair[0] != CUSTOM_VIEW_TOKEN)
    return candidates[0] if candidates else None


def build_file(target: str, draft: Draft) -> ExportFile:
    """The JSON OpenCTI imports as a dashboard, or as a custom view of the type its entity input picks."""
    if target == _CUSTOM_VIEW:
        entity = _custom_view_entity(draft.definition)
        if entity is None:
            raise PublishError(
                "An OpenCTI custom view reads the entity of its page: this dashboard has no OpenCTI entity input of "
                "one type that its OpenCTI widgets read."
            )
        token, target_type = entity
        export, report = build_custom_view_export(
            draft.title, draft.widgets, target_type=target_type, token=token, description=draft.description
        )
    else:
        export, report = build_dashboard_export(
            draft.title, draft.widgets, description=draft.description, inputs=draft.definition.get("inputs") or {}
        )
    content = json.dumps(export, ensure_ascii=False).encode("utf-8")
    return ExportFile(content, f"{draft.file_stem}.json", "application/json", report.notes)


async def send(target: str, client, export: ExportFile) -> tuple[str, str]:
    if target == _CUSTOM_VIEW:
        target_type = json.loads(export.content)["configuration"]["target_entity_type"]
        remote_id = await _upload(
            client, export, _CUSTOM_VIEW_IMPORT, "customViewConfigurationImport", {"targetEntityType": target_type}
        )
        page = f"settings/customization/entity_types/{quote(target_type, safe='')}/custom-views"
    else:
        remote_id = await _upload(client, export, _DASHBOARD_IMPORT, "workspaceConfigurationImport", {})
        page = "workspaces/dashboards"
    return remote_id, f"{client.base_url}/dashboard/{page}/{quote(remote_id, safe='')}"


async def _upload(client, export: ExportFile, mutation: str, field: str, variables: dict) -> str:
    """Send *export* as the ``$file`` of *mutation* (GraphQL multipart request); the id *field* answers."""
    from app.services.dashboard_live._http import request_json

    answer = await request_json(
        "POST",
        f"{client.base_url}/graphql",
        client.headers,
        files={"0": (export.filename, export.content, export.media_type)},
        form={
            "operations": json.dumps({"query": mutation, "variables": {**variables, "file": None}}),
            "map": json.dumps({"0": ["variables.file"]}),
        },
        what="OpenCTI",
    )
    if not isinstance(answer, dict) or answer.get("errors"):
        errors = answer.get("errors") if isinstance(answer, dict) else None
        logger.warning("Dashboard publish: OpenCTI refused the import: %r", str(errors)[:300])
        raise PublishError("OpenCTI could not import the dashboard.")
    data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    created = data.get(field)
    # A custom view comes back as an object, a dashboard as its id.
    return checked_id(created.get("id") if isinstance(created, dict) else created, "OpenCTI")
