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

"""GitLab, gitlab.com or the instance an integration names, as a code host."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from app.integrations.providers.gitlab import GITLAB_DEFAULT_URL, gitlab_api_base
from app.services.repository_host_base import RepoReader, RepositoryHost, SourceSyncError, check_size

#: Most tree pages read (100 entries each).
_MAX_TREE_PAGES = 100
_API_PATH = "/api/v4"


class GitLabReader(RepoReader):
    label = "GitLab"

    def _headers(self, *, raw: bool) -> dict[str, str]:
        headers = {"Accept": "*/*" if raw else "application/json"}
        if self.access.token:
            if self.access.oauth:
                headers["Authorization"] = f"Bearer {self.access.token}"
            else:
                headers["PRIVATE-TOKEN"] = self.access.token
        return headers

    @property
    def _project_api(self) -> str:
        return f"{self.access.api_base}/projects/{quote(self.repository, safe='')}"

    async def head_commit(self, ref: str | None) -> str:
        if not ref:
            meta = (await self._get(self._project_api, "the project")).json()
            ref = str(meta.get("default_branch") or "main")
        data = (
            await self._get(f"{self._project_api}/repository/commits/{quote(ref, safe='')}", f"the ref '{ref}'")
        ).json()
        sha = data.get("id") if isinstance(data, dict) else None
        if not sha:
            raise SourceSyncError(f"GitLab returned no commit for the ref '{ref}'.")
        return str(sha)

    async def list_files(self, sha: str, subpath: str) -> list[str]:
        files: list[str] = []
        page = "1"
        for _ in range(_MAX_TREE_PAGES):
            params = {"ref": sha, "recursive": "true", "per_page": "100", "page": page}
            if subpath:
                params["path"] = subpath
            resp = await self.client.get(
                f"{self._project_api}/repository/tree", params=params, headers=self._headers(raw=False)
            )
            if resp.status_code == 404 and subpath:  # GitLab's answer for a missing directory
                return []
            if resp.status_code >= 400:
                raise self._http_error(resp, "the repository tree")
            files.extend(item["path"] for item in resp.json() if item.get("type") == "blob")
            page = resp.headers.get("x-next-page") or ""
            if not page:
                return files
        raise SourceSyncError("The repository is too large to list. Set a sub-directory holding the tools.")

    async def read_file(self, sha: str, path: str) -> bytes:
        url = f"{self._project_api}/repository/files/{quote(path, safe='')}/raw"
        resp = await self._get(url, path, params={"ref": sha}, raw=True)
        return check_size(resp.content, path)

    def web_url(self, sha: str, path: str) -> str:
        return f"{self.access.web_base}/{self.repository}/-/tree/{sha}/{quote(path)}"


class GitLabHost(RepositoryHost):
    provider = "gitlab"
    api_base = f"{GITLAB_DEFAULT_URL}{_API_PATH}"
    web_base = GITLAB_DEFAULT_URL
    tree_path = "-/tree"
    reader = GitLabReader
    has_instances = True

    def repository_segments(self, segments: list[str]) -> list[str]:
        if len(segments) < 2:
            raise ValueError("A GitLab project is written group/project (subgroups included).")
        return segments

    def instance_bases(self, settings: Mapping[str, Any]) -> tuple[str, str] | None:
        api_base = gitlab_api_base((settings.get("base_url") or "").strip())
        return (api_base, api_base[: -len(_API_PATH)]) if api_base else None
