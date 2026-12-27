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

"""What a code host declares, and how one of its repositories is read.

One module per host (``repository_host_<host>.py``) speaks that host's API and
declares a :class:`RepositoryHost`; ``repository_hosts`` lists them. The custom
tool sources, the skill sources and the brand asset source read the declaration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol

from app.core.egress import EgressRoute

#: Largest file a :class:`RepoReader` returns.
MAX_FILE_BYTES = 512 * 1024

#: Outcome labels shared by every unattended read and its back-off logic.
#:   ``auth``       – credential is missing, expired, revoked or under-scoped
#:   ``rate_limit`` – throttled / quota exhausted (transient, provider-side)
#:   ``not_found``  – the path itself is gone (permanent without reconfiguration)
#:   ``client``     – any other 4xx (permanent without reconfiguration)
#:   ``transient``  – 5xx / timeout (retry soon)
FailureKind = str


class SourceSyncError(Exception):
    """The source cannot be read at all (credential, repository, ref)."""


def classify_failure(status_code: int, headers: Mapping[str, str] | None = None) -> FailureKind:
    """Classify the HTTP failure of a read from a code host.

    A spent rate limit may be answered with **403** (not only 429), marked with
    ``x-ratelimit-remaining: 0`` or a ``retry-after`` header.  Treating that as
    an auth failure would blame the operator's token for a throttle, so the
    headers are inspected before 401/403 is called an auth problem.
    """
    hdrs = headers or {}
    # httpx response headers are case-insensitive, but a plain dict from a test
    # or another caller is not — normalise so both work.
    remaining = hdrs.get("x-ratelimit-remaining", hdrs.get("X-RateLimit-Remaining"))
    retry_after = hdrs.get("retry-after", hdrs.get("Retry-After"))

    if status_code in (401, 403):
        if remaining == "0" or retry_after:
            return "rate_limit"
        return "auth"
    if status_code in (408, 429):
        return "rate_limit"
    if status_code == 404:
        return "not_found"
    if status_code >= 500:
        return "transient"
    return "client"


# ---------------------------------------------------------------------------
# A repository read at one commit (custom tool sources)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RepoAccess:
    """How to reach a source's repository. ``token`` is decrypted in memory only."""

    provider: str
    api_base: str
    web_base: str
    token: str | None = None
    #: An OAuth token (``Authorization: Bearer``) rather than an access token,
    #: for the hosts that send the two in different headers.
    oauth: bool = False
    route: EgressRoute | None = None
    integration_name: str | None = None


class RepoReader:
    """Reads one repository at one commit."""

    #: What the host is called in an error.
    label: ClassVar[str] = ""

    def __init__(self, access: RepoAccess, repository: str, client: Any) -> None:
        self.access = access
        self.repository = repository
        self.client = client

    async def _get(self, url: str, what: str, *, params: dict[str, str] | None = None, raw: bool = False) -> Any:
        resp = await self.client.get(url, params=params, headers=self._headers(raw=raw))
        if resp.status_code >= 400:
            raise self._http_error(resp, what)
        return resp

    def _http_error(self, resp: Any, what: str) -> SourceSyncError:
        status, name = resp.status_code, self.access.integration_name
        kind = classify_failure(status, resp.headers)
        if kind == "auth":
            who = f"the credential of '{name}'" if name else "an anonymous request"
            return SourceSyncError(f"{self.label} refused {who} (HTTP {status}) while reading {what}.")
        if kind == "rate_limit":
            return SourceSyncError(f"{self.label} is throttling requests (HTTP {status}). The next sync retries.")
        if kind == "not_found":
            hint = "" if name else " A private repository needs a bound integration."
            return SourceSyncError(f"{self.label} returned HTTP 404 for {what}.{hint}")
        return SourceSyncError(f"{self.label} answered HTTP {status} while reading {what}.")

    def _headers(self, *, raw: bool) -> dict[str, str]:  # pragma: no cover - overridden
        raise NotImplementedError

    async def head_commit(self, ref: str | None) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    async def list_files(self, sha: str, subpath: str) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    async def read_file(self, sha: str, path: str) -> bytes:  # pragma: no cover - overridden
        raise NotImplementedError

    def web_url(self, sha: str, path: str) -> str:  # pragma: no cover - overridden
        raise NotImplementedError


def check_size(content: bytes, path: str) -> bytes:
    if len(content) > MAX_FILE_BYTES:
        raise ValueError(f"{path} is larger than {MAX_FILE_BYTES // 1024} KB.")
    return content


# ---------------------------------------------------------------------------
# One file, or one folder, named by its web URL (skill and brand asset sources)
# ---------------------------------------------------------------------------


class RepositoryFile(Protocol):
    """One file of a repository, read with a credential."""

    def api_url(self, *, ref: str | None = None) -> str:
        """The URL to request; *ref* wins over the one the file's own URL names."""

    def headers(self, token: str) -> dict[str, str]:
        """The headers that answer the file's bytes."""

    async def diagnose_not_found(self, client: Any, headers: Mapping[str, str]) -> FailureKind:
        """Whether a 404 means the file is gone or the credential cannot see the repository."""


class RepositoryFolder(Protocol):
    """One folder of a repository, read as the archive of the whole repository."""

    @property
    def owner(self) -> str: ...

    @property
    def repo(self) -> str: ...

    @property
    def ref(self) -> str | None: ...

    @property
    def path(self) -> str: ...

    def archive_url(self) -> str: ...

    def archive_headers(self, token: str) -> dict[str, str]: ...


class RepositoryHost:
    """One code host. ``provider`` is the integration that holds its credential."""

    provider: ClassVar[str]
    api_base: ClassVar[str]
    web_base: ClassVar[str]
    #: The path between a repository's web page and a commit's directory.
    tree_path: ClassVar[str] = "tree"
    reader: ClassVar[type[RepoReader]]
    #: Whether an integration may name its own instance (:meth:`instance_bases`).
    has_instances: ClassVar[bool] = False
    #: Whether a file or a folder named by its web URL can be read with a
    #: credential: the methods below are then called.
    reads_urls: ClassVar[bool] = False

    def repository_segments(self, segments: list[str]) -> list[str]:
        """The repository named by the *segments* of its path or URL; ``ValueError`` when none is."""
        raise NotImplementedError

    def instance_bases(self, settings: Mapping[str, Any]) -> tuple[str, str] | None:
        """The API and web URLs of the instance an integration's *settings* name, ``None`` when invalid."""
        raise NotImplementedError

    def file_at(self, url: str | None, *, ref_override: str | None = None) -> RepositoryFile | None:
        """The file *url* names on this host, ``None`` when it names none."""
        raise NotImplementedError

    def folder_at(self, url: str) -> RepositoryFolder:
        """The folder *url* names on this host; ``ValueError`` when it names none."""
        raise NotImplementedError
