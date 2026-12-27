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

"""What OpenCRQ's tools take."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.integrations.providers.opencrq.procedure_manifest import Manifest, ProbeLater

logger = logging.getLogger(__name__)


async def _manifest(db: AsyncSession, integration_id: str) -> Manifest | ProbeLater | None:
    """What an integration's OpenCRQ build is given of the instance's procedure manifest.

    An integration no registration owns gets :data:`PROBE`: the provider reads the
    manifest itself at the first call of one of its tools, once per build, never
    here. A registration owns the others: the manifest it stored when that is the
    one it reported last, so the tools the instance cannot serve are withheld at
    build with no request; ``None`` otherwise (none stored yet, or one the platform
    has moved past), every tool offered and no input checked. A registration that
    cannot be read is no answer either, so the provider asks the instance itself.
    """
    from app.core.platform_identity import platform_for_integration, registered_procedure_manifest
    from app.integrations.providers.opencrq.procedure_manifest import PROBE

    try:
        async with db.begin_nested():
            platform = await platform_for_integration(db, integration_id)
            if platform is None:
                return PROBE
            return await registered_procedure_manifest(db, platform)
    except Exception as exc:
        logger.warning(
            "Could not read the platform registration of integration %s: %s",
            integration_id,
            format_exception_message(exc),
        )
        return PROBE


async def _options(build: ToolBuild) -> dict[str, Any]:
    """The connected instance's manifest decides which tools it can serve."""
    return {"opencrq_manifest": await _manifest(build.db, build.integration_id)}


ADAPTER = ToolBuildAdapter(builder_options=_options)
