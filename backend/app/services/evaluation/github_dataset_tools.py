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

"""Agent tools of the GitHub dataset import (#3420): read a repository, try a
conversion script, import the dataset it produces.

The agent's half of ``services/evaluation/github_dataset_import.py``: each tool calls
the dataset route a person's page calls (``api/v1/datasets_github.py``), as the calling user,
so the routes' rules (administrators only, the sandbox, the import's validation) are
the tools' rules. The ``dataset-import-from-github`` skill says how to use them
together: read the repository, explain what it holds and how it maps onto a dataset,
write the conversion, preview it until the import would accept it, then import.

Part of the evaluation tools (``EVALUATION_TOOL_NAMES``, registered by
``services/builtin_tools/evaluations.py``): withheld while evaluation is off, and offered
to administrators only (``PLATFORM_ADMIN_FUNCTIONS``). None is on the HITL whitelist:
every one reaches GitHub or runs code. The module lives with the import it drives, not
in the generic tool layer, since it names one vendor (invariant 18).
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from app.core.database import async_session
from app.core.utils import format_exception_message
from app.models.user import User
from app.services.evaluation.github_dataset_import import DATASET_IMPORT_TOOLS
from app.tools.base import ToolDefinition
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

GITHUB_DATASET_TOOL_NAMES = frozenset(DATASET_IMPORT_TOOLS)

#: The two that run the conversion script in the code interpreter's sandbox: withheld
#: while the interpreter is off (``build_evaluation_tools``), since they could only fail.
GITHUB_CONVERSION_TOOL_NAMES = frozenset({"preview_github_dataset_conversion", "import_github_dataset"})

_DEFAULT_TREE_LIMIT = 300
_MAX_TREE_LIMIT = 2000
_SOURCE = "builtin:platform"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


async def _admin(db: Any, user_id: str) -> User | str:
    """The calling administrator, or the refusal to return."""
    if not user_id or user_id == "anonymous":
        return "Error: the GitHub dataset import requires an authenticated admin user."
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        return "Error: calling user not found."
    user = (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None:
        return "Error: calling user not found."
    if not user.is_admin:
        return "Error: only admins can import datasets."
    return user


def github_dataset_tools(user_id: str) -> tuple[list[ToolDefinition], dict[str, Any]]:
    """The tools' definitions and handlers, for ``build_evaluation_tools`` to register."""
    from app.api.v1 import datasets_github as datasets_api
    from app.api.v1.schemas.dataset import GitHubConversionPreviewRequest, GitHubImportRequest

    async def _inspect(repository: str, ref: str = "", path_prefix: str = "", limit: int = _DEFAULT_TREE_LIMIT) -> str:
        try:
            async with async_session() as db:
                user = await _admin(db, user_id)
                if isinstance(user, str):
                    return user
                tree = await datasets_api.github_tree(repository=repository, ref=ref or None, _user=user)
        except HTTPException as exc:
            return f"Error: {exc.detail}"
        except Exception as exc:
            logger.error("inspect_github_repository failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the repository could not be read."
        prefix = (path_prefix or "").strip("/")
        files = [f for f in tree["files"] if not prefix or f["path"] == prefix or f["path"].startswith(prefix + "/")]
        shown = max(1, min(int(limit or _DEFAULT_TREE_LIMIT), _MAX_TREE_LIMIT))
        readmes = [f["path"] for f in tree["files"] if f["path"].rsplit("/", 1)[-1].lower().startswith("readme")]
        return _json(
            {
                **{k: tree[k] for k in ("repository", "ref", "commit", "default_branch", "license", "truncated")},
                "file_count": len(files),
                "total_bytes": sum(f["size"] for f in files),
                "readmes": readmes[:20],
                "files": files[:shown],
                "files_omitted": max(0, len(files) - shown),
            }
        )

    async def _read(repository: str, commit: str, path: str) -> str:
        try:
            async with async_session() as db:
                user = await _admin(db, user_id)
                if isinstance(user, str):
                    return user
                preview = await datasets_api.github_file(repository=repository, commit=commit, path=path, _user=user)
        except HTTPException as exc:
            return f"Error: {exc.detail}"
        except Exception as exc:
            logger.error("read_github_file failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the file could not be read."
        return _json(preview)

    def _body(model: type, **fields: Any) -> Any:
        return model(**{k: v for k, v in fields.items() if v not in (None, "")})

    async def _preview(
        repository: str, commit: str, paths: list[str], code: str, ref: str = "", preview_entries: int = 3
    ) -> str:
        try:
            body = _body(
                GitHubConversionPreviewRequest,
                repository=repository,
                commit=commit,
                ref=ref,
                paths=paths,
                code=code,
                preview_entries=max(1, min(int(preview_entries or 3), 50)),
            )
            async with async_session() as db:
                user = await _admin(db, user_id)
                if isinstance(user, str):
                    return user
                result = await datasets_api.github_preview(body=body, user=user, db=db, _ai_gate=None)
        except HTTPException as exc:
            return f"Error: {exc.detail}"
        except ValueError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error("preview_github_dataset_conversion failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the conversion could not be run."
        return _json(result)

    async def _import(
        repository: str,
        commit: str,
        paths: list[str],
        code: str,
        ref: str = "",
        name: str = "",
        is_read_only: bool = False,
    ) -> str:
        try:
            body = _body(
                GitHubImportRequest,
                repository=repository,
                commit=commit,
                ref=ref,
                paths=paths,
                code=code,
                name=name,
                is_read_only=bool(is_read_only),
            )
            async with async_session() as db:
                user = await _admin(db, user_id)
                if isinstance(user, str):
                    return user
                created = await datasets_api.github_import_dataset(body=body, user=user, db=db, _ai_gate=None)
        except HTTPException as exc:
            return f"Error: {exc.detail}"
        except ValueError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error("import_github_dataset failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the dataset could not be imported."
        return _json(
            {
                "dataset_id": created["id"],
                "name": created["name"],
                "family": created["family"],
                "entry_count": created["entry_count"],
                "current_version": created["current_version"],
                "import_source": {k: v for k, v in (created.get("import_source") or {}).items() if k != "script"},
            }
        )

    repository = {"type": "string", "description": "owner/name or the repository's github.com URL."}
    commit = {"type": "string", "description": "The full commit SHA inspect_github_repository returned."}
    paths = {"type": "array", "items": {"type": "string"}, "description": "Files the script reads (≤200, 48 MB)."}
    code = {
        "type": "string",
        "description": (
            "Python run in the sandbox, without network, over the files: read_text, read_json, read_bytes, "
            "list_files, and write_dataset(entries, **dataset) (the dataset-import-from-github skill)."
        ),
    }
    definitions = [
        ToolDefinition(
            name="inspect_github_repository",
            effects=Effects.ASKS,
            source=_SOURCE,
            description=(
                "A public GitHub repository at one commit, to import an evaluation dataset from: the commit SHA "
                "later calls name, its license (null: none stated), READMEs and files with sizes."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repository": repository,
                    "ref": {"type": "string", "description": "Branch, tag or commit; the default branch when empty."},
                    "path_prefix": {"type": "string", "description": "Only the files under this directory."},
                    "limit": {"type": "integer", "default": _DEFAULT_TREE_LIMIT},
                },
                "required": ["repository"],
            },
        ),
        ToolDefinition(
            name="read_github_file",
            effects=Effects.READ,
            answers_data=True,
            source=_SOURCE,
            description=("The first 64 KB of a repository file at a commit, as text (or that it is binary)."),
            input_schema={
                "type": "object",
                "properties": {
                    "repository": repository,
                    "commit": commit,
                    "path": {"type": "string", "description": "The file's path in the repository."},
                },
                "required": ["repository", "commit", "path"],
            },
        ),
        ToolDefinition(
            name="preview_github_dataset_conversion",
            effects=Effects.READ,
            answers_data=True,
            source=_SOURCE,
            description=(
                "Run a conversion script over repository files and check its dataset as the import would, storing "
                "nothing: error, output, validation_error, entry count, first entries. Repeat until both errors are "
                "null."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repository": repository,
                    "commit": commit,
                    "paths": paths,
                    "code": code,
                    "ref": {"type": "string"},
                    "preview_entries": {"type": "integer", "default": 3, "description": "Entries shown, 1 to 50."},
                },
                "required": ["repository", "commit", "paths", "code"],
            },
        ),
        ToolDefinition(
            name="import_github_dataset",
            effects=Effects.ADDS,
            source=_SOURCE,
            description=(
                "Create an evaluation dataset from a conversion the preview accepts, recording its repository, "
                "commit, files and script. Only once the user agreed."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "repository": repository,
                    "commit": commit,
                    "paths": paths,
                    "code": code,
                    "ref": {"type": "string"},
                    "name": {"type": "string", "description": "The dataset's name; the script's when empty."},
                    "is_read_only": {"type": "boolean", "default": False},
                },
                "required": ["repository", "commit", "paths", "code"],
            },
        ),
    ]
    handlers = {
        "inspect_github_repository": _inspect,
        "read_github_file": _read,
        "preview_github_dataset_conversion": _preview,
        "import_github_dataset": _import,
    }
    return definitions, handlers
