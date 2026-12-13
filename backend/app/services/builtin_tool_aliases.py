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

"""The organization context names of #5188 / #5222, and nothing else.

Every other former built-in id and function name was removed by #5257: the
stored selections were rewritten by migration ``u5257bltnids01`` and every
write path refuses a former id (``builtin_allowed_tools.validate_builtin_tool_ids``).

REMOVED BY #5253 (refactor/5251-organization-context-split): this block is
kept only so the organization context modules that still import it
(``organization_context.py``, ``organization_context_injection.py``) stay
unchanged until that pull request deletes them together with this file.
"""

from __future__ import annotations

#: Organization context function names (#5188); removed by #5253.
RENAMED_BUILTIN_FUNCTIONS: dict[str, str] = {
    "get_organization_context": "get_organization",
    "update_organization_context": "update_organization",
    "upsert_organization_rows": "upsert_inventory_rows",
    "remove_organization_rows": "remove_inventory_rows",
    "run_organization_import": "run_inventory_import",
    "list_organization_syncs": "list_inventory_syncs",
    "create_organization_sync": "create_inventory_sync",
    "update_organization_sync": "update_inventory_sync",
    "run_organization_sync": "run_inventory_sync",
}

#: The organization context group (#5222); removed by #5253.
RENAMED_BUILTIN_GROUPS: dict[str, str] = {
    "organization_context": "inventory",
}


def current_function_name(name: str) -> str:
    """*name* under its current name (organization context names only; removed by #5253)."""
    return RENAMED_BUILTIN_FUNCTIONS.get(name, name)


def current_group_id(tool_id: str) -> str:
    """*tool_id* under its current id (``organization_context`` only; removed by #5253)."""
    return RENAMED_BUILTIN_GROUPS.get(tool_id, tool_id)
