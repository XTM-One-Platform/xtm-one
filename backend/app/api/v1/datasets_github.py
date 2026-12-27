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

"""The dataset routes that read a GitHub repository (#3420).

Mounted under ``/api/v1/datasets`` beside :mod:`app.api.v1.datasets`: the tree and
the files of a repository at one commit, then the conversion script that turns them
into a package. The package itself is checked and stored as any other
(:func:`app.api.v1.datasets.import_dataset_package`).
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin, require_ai_enabled
from app.api.v1 import datasets
from app.api.v1.schemas.dataset import (
    DatasetDetailResponse,
    GitHubConversionPreviewRequest,
    GitHubConversionRequest,
    GitHubImportRequest,
)
from app.core.database import get_db
from app.core.utils import fit_copy_name
from app.models.dataset import Dataset
from app.models.user import User
from app.services.evaluation import github_dataset_import as github_import
from app.services.file_storage import objects_deleted_on_failure

router = APIRouter()

#: What a preview returns of the script's output streams.
_CONVERSION_LOG_CHARS = 20_000


def _github_refusal(exc: github_import.GitHubImportError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.get("/github-tree")
async def github_tree(
    repository: str = Query(..., max_length=300, description="owner/name or a github.com URL"),
    ref: str | None = Query(None, max_length=255, description="Branch, tag or commit; the default branch when absent"),
    _user: User = Depends(require_admin),
):
    """The repository at one commit: its files, default branch and detected license."""
    try:
        snap = await github_import.snapshot(github_import.parse_repository(repository), ref)
    except github_import.GitHubImportError as exc:
        raise _github_refusal(exc) from None
    return {
        "repository": snap.repository.slug,
        "ref": snap.ref,
        "commit": snap.commit,
        "default_branch": snap.default_branch,
        "license": snap.license,
        "truncated": snap.truncated,
        "files": [{"path": f.path, "size": f.size} for f in snap.files],
    }


@router.get("/github-file")
async def github_file(
    repository: str = Query(..., max_length=300),
    commit: str = Query(..., pattern=r"^[0-9a-f]{40}$"),
    path: str = Query(..., min_length=1, max_length=1000),
    _user: User = Depends(require_admin),
):
    """The start of one repository file at *commit*, as text (or that it is binary)."""
    try:
        repo = github_import.parse_repository(repository)
        start = await github_import.read_file(repo, commit, path, max_bytes=github_import.PREVIEW_BYTES)
    except github_import.GitHubImportError as exc:
        raise _github_refusal(exc) from None
    return github_import.file_preview(path, start.content, start.size, truncated=start.capped)


async def _github_conversion(
    body: GitHubConversionRequest, user: User, db: AsyncSession
) -> tuple[github_import.Repository, dict[str, bytes], github_import.Conversion]:
    try:
        repo = github_import.parse_repository(body.repository)
        github_import.require_code_interpreter()
        sources = await github_import.read_files(repo, body.commit, body.paths)
        conversion = await github_import.run_conversion(body.code, sources, user_id=user.id, db=db)
    except github_import.GitHubImportError as exc:
        raise _github_refusal(exc) from None
    # The sandbox records its usage through the session (the OpenSandbox quota):
    # committed now, before any answer, whatever the conversion produced.
    await db.commit()
    return repo, sources, conversion


def _github_default_name(repo: github_import.Repository, commit: str) -> str:
    return fit_copy_name(f"{repo.slug} @ {commit[:7]}", Dataset.__table__.c.name)


@router.post("/github-preview")
async def github_preview(
    body: GitHubConversionPreviewRequest,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
):
    """Run the conversion and check its package as the import would, storing nothing.

    A script that fails or a package the import would refuse is an answer, not an
    error: the traceback, the output and the refusal are what the script's author needs.
    """
    repo, sources, conversion = await _github_conversion(body, user, db)
    result: dict[str, Any] = {
        "stdout": conversion.stdout[-_CONVERSION_LOG_CHARS:],
        "stderr": conversion.stderr[-_CONVERSION_LOG_CHARS:],
        "error": conversion.error,
        "warnings": conversion.warnings,
        "dataset": None,
        "entry_count": 0,
        "entries": [],
        "validation_error": None,
    }
    if conversion.output is None:
        return result
    try:
        manifest, _raw = github_import.build_package(
            conversion.output, sources, default_name=_github_default_name(repo, body.commit)
        )
        datasets.checked_package_manifest(manifest, user)
    except github_import.GitHubImportError as exc:
        result["validation_error"] = exc.message
        return result
    except HTTPException as exc:
        result["validation_error"] = str(exc.detail)
        return result
    names = {f["id"]: f["filename"] for f in manifest["files"]}
    result.update(
        dataset=manifest["dataset"],
        entry_count=len(manifest["entries"]),
        entries=[
            {**{k: v for k, v in entry.items() if k != "files"}, "files": [names[f] for f in entry.get("files", [])]}
            for entry in manifest["entries"][: body.preview_entries]
        ],
    )
    return result


@router.post("/github-import", response_model=DatasetDetailResponse, status_code=status.HTTP_201_CREATED)
async def github_import_dataset(
    body: GitHubImportRequest,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
):
    """Run the conversion and import its package as a new dataset, which records where
    it came from (``import_source``)."""
    repo, sources, conversion = await _github_conversion(body, user, db)
    if conversion.output is None:
        reason = (conversion.error or "").strip().splitlines()[-1:] or conversion.warnings[:1] or ["no output"]
        raise HTTPException(status_code=422, detail=f"The conversion produced no dataset: {reason[0]}")
    try:
        _manifest, raw = github_import.build_package(
            conversion.output,
            sources,
            default_name=_github_default_name(repo, body.commit),
            overrides={"name": body.name, "is_read_only": body.is_read_only},
        )
        _default_branch, license_id = await github_import.repository_info(repo)
    except github_import.GitHubImportError as exc:
        raise _github_refusal(exc) from None
    async with objects_deleted_on_failure(db) as stored_objects:
        package = await datasets.import_dataset_package(
            db, raw, user, stored_objects, source=f"GitHub ({repo.slug})"
        )
        dataset = package.dataset
        dataset.import_source = github_import.import_source(
            repo, commit=body.commit, ref=body.ref, paths=body.paths, code=body.code, license_id=license_id
        )
        await db.commit()
    return await datasets._build_dataset_response(db, dataset, include_entries=True)
