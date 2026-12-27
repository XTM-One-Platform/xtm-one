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

"""The route importing the files of a GitHub repository into a knowledge base (``kb_import``)."""

import httpx
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_ai_enabled
from app.api.v1.kb_import import import_from_source
from app.api.v1.schemas.knowledge_base import SyncResponse
from app.core.database import get_db
from app.integrations.providers.github.repository_names import normalize_github_repo
from app.models.user import User
from app.services.kb_source_github import GITHUB, sync_github_repo

router = APIRouter()


class SyncGitHubRequest(BaseModel):
    repo: str  # e.g. "owner/repo-name"
    branch: str = "main"
    path: str = ""  # Optional subdirectory

    @field_validator("repo")
    @classmethod
    def normalize_repo(cls, v: str) -> str:
        """Accept full GitHub URLs and extract owner/repo."""
        return normalize_github_repo(v)


def _refused(response: httpx.Response, body: SyncGitHubRequest) -> str:
    if response.status_code == 404:
        return (
            f"Repository '{body.repo}' not found (branch: {body.branch}). "
            "Check the repo name, branch, and that your GitHub integration has access."
        )
    if response.status_code == 403:
        return "GitHub API rate limit exceeded or insufficient permissions. Check your GitHub integration token."
    return f"GitHub API error: {response.status_code}"


@router.post(
    "/{kb_id}/sync/github",
    response_model=SyncResponse,
    status_code=status.HTTP_201_CREATED,
)
async def sync_from_github(
    kb_id: str,
    body: SyncGitHubRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> SyncResponse:
    """Import files from a GitHub repository into the knowledge base."""
    return await import_from_source(
        db,
        user,
        kb_id,
        GITHUB,
        lambda kb: sync_github_repo(db, kb, user.id, repo=body.repo, branch=body.branch, path=body.path),
        refused=lambda response: _refused(response, body),
    )
