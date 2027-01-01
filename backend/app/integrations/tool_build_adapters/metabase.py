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

"""What Metabase's tools take: the person they act as."""

from __future__ import annotations

from typing import Any

from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter


async def _options(build: ToolBuild) -> dict[str, Any]:
    """The run's person, and whether an account without SSO may act as its email."""
    allow_local = await build.extra_value("allow_local_accounts")
    return {
        "person_id": str(build.context.get("user_id") or ""),
        "allow_local_accounts": allow_local.strip().lower() == "true",
    }


ADAPTER = ToolBuildAdapter(builder_options=_options)
