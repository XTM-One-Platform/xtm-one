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

"""What the tools of an integration described by an OpenAPI document take."""

from __future__ import annotations

from typing import Any

from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter


async def _options(build: ToolBuild) -> dict[str, Any] | None:
    """The converted spec (selected tools, authentication option) and the decrypted
    configuration the builder reads; no spec, no tools."""
    from app.integrations.providers.openapi import load_openapi_runtime

    runtime = await load_openapi_runtime(build.db, build.integration) if build.integration is not None else None
    return None if runtime is None else {"openapi_runtime": runtime}


ADAPTER = ToolBuildAdapter(builder_options=_options)
