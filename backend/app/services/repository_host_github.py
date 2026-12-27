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

"""GitHub as a code host: a repository at one commit, a file, a folder."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from app.integrations.providers.github._common import _API_VERSION, GITHUB_API
from app.integrations.providers.github.repository_archive import GitHubFolder, parse_github_folder_url
from app.services.repository_host_base import (
    FailureKind,
    RepoReader,
    RepositoryHost,
    SourceSyncError,
    check_size,
    classify_failure,
)

_GITHUB_WEB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_RAW_HOST = "raw.githubusercontent.com"
_GITHUB_API_HOST = "api.github.com"

#: Segment inserted by GitHub's web UI between ``owner/repo`` and ``ref/path``.
#: ``tree`` is deliberately absent — it addresses a *directory*, and the
#: contents endpoint answers a directory with a JSON listing rather than file
#: bytes, which would cache a listing as the skill body.
_WEB_REF_MARKERS = frozenset({"blob", "raw", "blame"})

#: Fully-qualified ref prefixes that ``raw.githubusercontent.com`` accepts
#: (``/refs/heads/main/…``).  Consumed as a unit so a branch whose name
#: contains a ``/`` still resolves when written in the fully-qualified form.
_REF_NAMESPACES: tuple[tuple[str, ...], ...] = (
    ("refs", "heads"),
    ("refs", "tags"),
    ("refs", "remotes"),
)


@dataclass(frozen=True, slots=True)
class GitHubFile:
    """A file located inside a GitHub repository.

    ``ref`` is ``None`` when the source URL did not name one: the read then
    tracks the repository's default-branch HEAD, which ``GET
    /repos/{owner}/{repo}/contents/{path}`` serves without a ``ref`` parameter
    and without an extra request to resolve the branch's name.
    """

    owner: str
    repo: str
    path: str
    ref: str | None = None

    def _repo_api(self) -> str:
        # Interpolated into a request URL: encoded so a crafted value cannot
        # inject a new path segment or query.
        return f"{GITHUB_API}/repos/{quote(self.owner, safe='')}/{quote(self.repo, safe='')}"

    def api_url(self, *, ref: str | None = None) -> str:
        """The contents-API URL of the file.

        An explicit *ref* (from ``AgentSkill.source_ref``) wins over the one
        parsed from the URL.  When neither is present the ``ref`` parameter is
        omitted so GitHub serves the repository's **default-branch HEAD** —
        the "latest merged version" contract.
        """
        base = f"{self._repo_api()}/contents/{quote(self.path, safe='/')}"
        effective_ref = ref or self.ref
        return f"{base}?ref={quote(effective_ref, safe='')}" if effective_ref else base

    def headers(self, token: str) -> dict[str, str]:
        """Headers for an authenticated raw-content read of the file.

        ``application/vnd.github.v3.raw`` makes the contents endpoint return the
        file bytes directly instead of a base64-wrapped JSON envelope.
        """
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3.raw",
            "X-GitHub-Api-Version": _API_VERSION,
        }

    async def diagnose_not_found(self, client: Any, headers: Mapping[str, str]) -> FailureKind:
        """Decide whether a 404 on an authenticated fetch is auth- or path-related.

        GitHub hides resources a credential cannot see behind 404 rather than 403,
        so "file renamed" and "token lost access to the repository" are
        indistinguishable from the file request alone.  One extra probe of the
        repository endpoint separates them:

        - repository readable  → the *file path* is genuinely gone (``not_found``,
          so the quarantine still protects the daily HTTP budget)
        - 401/403              → the credential itself is rejected (``auth``)
        - anything else        → ``not_found``, keeping today's behaviour rather
          than inventing a diagnosis (the caller's log names the ambiguity)

        Never raises: a failed probe degrades to ``not_found``.
        """
        try:
            resp = await client.get(self._repo_api(), headers=dict(headers))
        except Exception:
            return "not_found"
        status = getattr(resp, "status_code", None)
        if status in (401, 403):
            return classify_failure(status, getattr(resp, "headers", None))
        return "not_found"


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------


def _split_ref_and_path(segments: list[str], *, known_ref: str | None = None) -> tuple[str | None, str]:
    """Split ``[ref..., path...]`` segments into ``(ref, path)``.

    GitHub URLs are inherently ambiguous here: in
    ``/blob/release/v2/docs/SKILL.md`` the ref could be ``release`` (path
    ``v2/docs/SKILL.md``) or ``release/v2`` (path ``docs/SKILL.md``).  Three
    rules resolve it, in order:

    1. *known_ref* (an explicit ``AgentSkill.source_ref``) wins when the
       segments actually start with it — the only way to be certain about a
       branch name containing a ``/``.
    2. A fully-qualified ``refs/heads/<name>`` prefix is consumed as a unit.
    3. Otherwise the first segment is the ref — the same assumption GitHub's
       own web UI makes when it generates these links.
    """
    if known_ref:
        ref_segments = known_ref.split("/")
        for namespace in ((), *_REF_NAMESPACES):
            end = len(namespace) + len(ref_segments)
            if (
                len(segments) > end
                and tuple(segments[: len(namespace)]) == namespace
                and segments[len(namespace) : end] == ref_segments
            ):
                return known_ref, "/".join(segments[end:])

    for namespace in _REF_NAMESPACES:
        end = len(namespace) + 1
        if len(segments) > end and tuple(segments[: len(namespace)]) == namespace:
            return segments[len(namespace)], "/".join(segments[end:])

    if len(segments) < 2:
        return None, "/".join(segments)
    return segments[0], "/".join(segments[1:])


def parse_github_file_url(url: str | None, *, ref_override: str | None = None) -> GitHubFile | None:
    """Parse *url* into a :class:`GitHubFile`, or ``None``.

    Recognises every shape a user realistically pastes into a URL field:

    - ``https://github.com/{owner}/{repo}/blob/{ref}/{path}`` (web UI link,
      also ``/raw/`` and ``/blame/``)
    - ``https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}``
      (including the ``refs/heads/{branch}`` form)
    - ``https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}``

    Returns ``None`` for anything else (a non-GitHub host, a repository root,
    a Gist, GitHub Enterprise Server) so callers can fall back to the plain
    unauthenticated ``GET`` and public skills keep working unchanged.

    *ref_override* only disambiguates the ref/path split; the returned ``ref``
    still reflects what the URL itself carries when no override matched, and
    callers decide which one wins (see :meth:`GitHubFile.api_url`).
    """
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    segments = [seg for seg in parsed.path.split("/") if seg]

    if host in _GITHUB_WEB_HOSTS:
        # /{owner}/{repo}/{blob|raw|blame|tree}/{ref}/{path...}
        if len(segments) < 5 or segments[2] not in _WEB_REF_MARKERS:
            return None
        owner, repo = segments[0], segments[1]
        ref, path = _split_ref_and_path(segments[3:], known_ref=ref_override)
    elif host == _GITHUB_RAW_HOST:
        # /{owner}/{repo}/{ref}/{path...}
        if len(segments) < 4:
            return None
        owner, repo = segments[0], segments[1]
        ref, path = _split_ref_and_path(segments[2:], known_ref=ref_override)
    elif host == _GITHUB_API_HOST:
        # /repos/{owner}/{repo}/contents/{path...}?ref={ref}
        if len(segments) < 5 or segments[0] != "repos" or segments[3] != "contents":
            return None
        owner, repo = segments[1], segments[2]
        path = "/".join(segments[4:])
        ref_values = parse_qs(parsed.query).get("ref") or []
        ref = ref_values[0] or None if ref_values else None
    else:
        return None

    # ``.git`` suffixes appear in clone URLs pasted by mistake; strip so the
    # API path is valid instead of failing with a confusing 404.
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    if not owner or not repo or not path:
        return None
    return GitHubFile(owner=owner, repo=repo, path=path, ref=ref)


class GitHubReader(RepoReader):
    label = "GitHub"

    def _headers(self, *, raw: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
        }
        if self.access.token:
            headers["Authorization"] = f"Bearer {self.access.token}"
        return headers

    @property
    def _repo_api(self) -> str:
        owner, name = self.repository.split("/", 1)
        return f"{self.access.api_base}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"

    async def head_commit(self, ref: str | None) -> str:
        if not ref:
            meta = (await self._get(self._repo_api, "the repository")).json()
            ref = str(meta.get("default_branch") or "main")
        resp = await self.client.get(
            f"{self._repo_api}/commits/{quote(ref, safe='')}", headers=self._headers(raw=False)
        )
        if resp.status_code == 422:  # GitHub's answer for a ref that does not exist
            raise SourceSyncError(f"The ref '{ref}' does not exist in {self.repository}.")
        if resp.status_code >= 400:
            raise self._http_error(resp, f"the ref '{ref}'")
        data = resp.json()
        sha = data.get("sha") if isinstance(data, dict) else None
        if not sha:
            raise SourceSyncError(f"GitHub returned no commit for the ref '{ref}'.")
        return str(sha)

    async def _tree(self, tree_sha: str, what: str, *, recursive: bool) -> dict[str, Any]:
        params = {"recursive": "1"} if recursive else None
        data = (await self._get(f"{self._repo_api}/git/trees/{tree_sha}", what, params=params)).json()
        return data if isinstance(data, dict) else {}

    async def _subtree_sha(self, sha: str, subpath: str) -> str | None:
        """The tree of *subpath* at commit *sha*, one directory level at a
        time, or ``None`` when it does not exist."""
        current = sha
        walked: list[str] = []
        for segment in subpath.split("/"):
            data = await self._tree(current, f"the directory '{'/'.join(walked) or '/'}'", recursive=False)
            entry = next(
                (i for i in data.get("tree", []) if i.get("path") == segment and i.get("type") == "tree"), None
            )
            if entry is None:
                if data.get("truncated"):
                    raise SourceSyncError(
                        f"The directory '{'/'.join(walked) or '/'}' is too large to list in one read."
                    )
                return None
            current = str(entry["sha"])
            walked.append(segment)
        return current

    async def list_files(self, sha: str, subpath: str) -> list[str]:
        # The recursive read starts at the sub-directory, so a large monorepo
        # syncs as long as the directory holding the tools fits in one read.
        tree_sha = await self._subtree_sha(sha, subpath) if subpath else sha
        if tree_sha is None:
            return []
        data = await self._tree(tree_sha, "the repository tree", recursive=True)
        if data.get("truncated"):
            raise SourceSyncError(
                f"The sub-directory '{subpath}' is too large to list in one read. Set a narrower one."
                if subpath
                else "The repository is too large to list in one read. Set a sub-directory holding the tools."
            )
        prefix = f"{subpath}/" if subpath else ""
        return [f"{prefix}{item['path']}" for item in data.get("tree", []) if item.get("type") == "blob"]

    async def read_file(self, sha: str, path: str) -> bytes:
        if self.access.token:
            url = f"{self._repo_api}/contents/{quote(path)}"
            resp = await self._get(url, path, params={"ref": sha}, raw=True)
        else:
            # Anonymous reads go to the raw host: the API's anonymous budget
            # (60 requests an hour) would not cover a repository of tools.
            url = f"https://{_GITHUB_RAW_HOST}/{self.repository}/{sha}/{quote(path)}"
            resp = await self.client.get(url)
            if resp.status_code >= 400:
                raise self._http_error(resp, path)
        return check_size(resp.content, path)

    def web_url(self, sha: str, path: str) -> str:
        return f"{self.access.web_base}/{self.repository}/tree/{sha}/{quote(path)}"


class GitHubHost(RepositoryHost):
    provider = "github"
    api_base = GITHUB_API
    web_base = "https://github.com"
    reader = GitHubReader
    reads_urls = True

    def repository_segments(self, segments: list[str]) -> list[str]:
        if len(segments) >= 4 and segments[2] in ("tree", "blob"):
            segments = segments[:2]
        if len(segments) != 2:
            raise ValueError("A GitHub repository is written owner/repository.")
        return segments

    def file_at(self, url: str | None, *, ref_override: str | None = None) -> GitHubFile | None:
        return parse_github_file_url(url, ref_override=ref_override)

    def folder_at(self, url: str) -> GitHubFolder:
        return parse_github_folder_url(url)
