# SPDX-License-Identifier: Apache-2.0

"""GitHub issues as a ticketing system of the CTEM cases: what it declares to the sync, and its adapter (#5153, #6760).

The sync itself is ``services/ctem_ticketing.py``, its contract ``services/ctem_ticket_contract.py``.
Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar
from urllib.parse import quote

from app.integrations.ticketing import CREATE_PERMISSION_CODE
from app.services.ctem_ticket_contract import (
    RemoteTicket,
    TargetCheck,
    TicketingAdapter,
    TicketingError,
    TicketingProvider,
    sync_maps,
)
from app.services.ctem_ticket_ownership import CORRELATION_LABEL_PREFIX, RemoteBody, refresh_parts

#: A comment body past 65,536 characters is refused.
COMMENT_LIMIT = 65_000
_ISSUE_URL = re.compile(r"^https?://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d+)", re.IGNORECASE)
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")


def parse_key(key: str) -> tuple[str, int]:
    """``owner/name#N`` to (``owner/name``, N); ``("", 0)`` for a key that is not a GitHub issue key."""
    repo, _, number = str(key or "").rpartition("#")
    if not _REPO.fullmatch(repo) or not number.isdigit():
        return "", 0
    return repo, int(number)


def github_status(issue: dict[str, Any], status_map: dict[str, str] | None = None) -> tuple[str, str]:
    """A GitHub issue's case ticket status and its own name: open (in progress once assigned), done, cancelled.

    The target's ``status_map`` is read first on the issue's labels then its state
    name (``open``, ``closed``, ``not_planned``).
    """
    state = str(issue.get("state") or "open")
    reason = str(issue.get("state_reason") or "")
    external = reason if state == "closed" and reason == "not_planned" else state
    custom = {k.casefold(): v for k, v in (status_map or {}).items()}
    for label in issue.get("labels") or []:
        name = str(label.get("name") if isinstance(label, dict) else label or "").casefold()
        if name in custom:
            return custom[name], external
    if external.casefold() in custom:
        return custom[external.casefold()], external
    if state == "closed":
        return ("cancelled" if reason in {"not_planned", "duplicate"} else "done"), external
    return ("in_progress" if issue.get("assignees") else "open"), external


class GitHubIssuesAdapter:
    """GitHub issues as a ticketing system (#5153): the correlation is a label, the key ``owner/name#N``.

    The repository is the target's fixed repository, or (``finding`` mode) the one
    the caller passes for the case. Done is a closed issue (completed), cancelled a
    closed issue ``not_planned``; reopen sets it open again.
    """

    provider: ClassVar[str] = "github"

    def __init__(
        self,
        token: str,
        repository: str,
        *,
        status_map: dict[str, str] | None = None,
        assignee: str = "",
        client_factory: Any = None,
    ):
        self.token = token
        self.repository = repository
        self.status_map = status_map or {}
        self.assignee = assignee
        self._client_factory = client_factory

    def _client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        from app.core.egress import egress_client

        return egress_client(timeout=30)

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        from app.integrations.providers.github import _common as gh

        headers = gh._headers(self.token)
        if method != "get":
            headers = gh._json_headers(headers)
        async with self._client() as client:
            resp, err = await gh.safe_request(
                client, method, f"{gh.GITHUB_API}/{path}", gh._PROVIDER, action, headers=headers, **kwargs
            )
        if err or resp is None:
            text = err or f"GitHub did not answer to {action}"
            low = text.lower()
            if "404" in low or "not found" in low:
                raise TicketingError(
                    text,
                    fix="fix the ticketing repository: it does not exist or the integration cannot read it",
                    fix_code="fix_ticketing_project",
                )
            if "403" in low:
                raise TicketingError(
                    text,
                    fix="grant the GitHub integration the issues write permission on the repository",
                    fix_code=CREATE_PERMISSION_CODE,
                )
            raise TicketingError(text, fix="reconnect the GitHub integration", fix_code="check_integration")
        return resp.json() if getattr(resp, "content", b"") else {}

    def _remote(self, issue: dict[str, Any]) -> RemoteTicket:
        status, external = github_status(issue, self.status_map)
        return RemoteTicket(
            key=f"{self.repository}#{issue.get('number')}",
            url=str(issue.get("html_url") or ""),
            status=status,
            external_status=external,
            title=str(issue.get("title") or ""),
        )

    def _issue_path(self, key: str) -> str:
        repo, number = parse_key(key)
        if not number:
            raise TicketingError(f"{key!r} is not a GitHub issue key", fix="relink the case", fix_code="relink_case")
        return f"repos/{repo}/issues/{number}"

    async def check_target(self) -> TargetCheck:
        if not _REPO.fullmatch(self.repository):
            return TargetCheck(
                ok=False, problem=f"{self.repository!r} is not owner/name", fix_code="fix_ticketing_project"
            )
        try:
            repo = await self._call("get", f"repos/{self.repository}", f"read {self.repository}")
        except TicketingError as exc:
            if exc.fix_code == "fix_ticketing_project":
                return TargetCheck(ok=False, problem=str(exc), fix_code=exc.fix_code)
            return TargetCheck(ok=None, problem=str(exc), fix_code=exc.fix_code)
        if isinstance(repo, dict) and repo.get("has_issues") is False:
            return TargetCheck(
                ok=False, problem=f"{self.repository} has issues turned off", fix_code="fix_ticketing_project"
            )
        return TargetCheck(ok=True)

    async def find(self, correlation: str) -> Any:
        rows = await self._call(
            "get",
            f"repos/{self.repository}/issues",
            "find the CTEM issue",
            params={"labels": correlation, "state": "all", "per_page": 1},
        )
        return self._remote(rows[0]) if isinstance(rows, list) and rows else None

    async def create(self, draft: Any) -> Any:
        body: dict[str, Any] = {
            "title": draft.title,
            "body": draft.description,
            "labels": list(dict.fromkeys([*draft.labels, draft.correlation])),
        }
        if draft.assignee or self.assignee:
            body["assignees"] = [draft.assignee or self.assignee]
        issue = await self._call("post", f"repos/{self.repository}/issues", "create the CTEM issue", json=body)
        if not isinstance(issue, dict) or not issue.get("number"):
            raise TicketingError("GitHub created no issue")
        return self._remote(issue)

    async def update(self, key: str, draft: Any, *, status: str | None = None) -> Any:
        body: dict[str, Any] = {"title": draft.title}
        if status in {"done", "cancelled"}:
            body["state"] = "closed"
            body["state_reason"] = "completed" if status == "done" else "not_planned"
        elif status in {"open", "in_progress"}:
            body["state"] = "open"
        issue = await self._call("patch", self._issue_path(key), f"update {key}", json=body)
        return self._remote(issue if isinstance(issue, dict) else {"number": parse_key(key)[1]})

    async def rewrite_body(self, key: str, draft: Any) -> None:
        """#5688: the issue body alone, in the current Markdown format (the one-time rewrite of an open issue)."""
        await self._call("patch", self._issue_path(key), f"rewrite {key}", json={"body": draft.description})

    async def rewrite_parts(self, key: str, draft: Any, digests: Mapping[str, str]) -> list[str]:
        """#6865: the parts of the issue body still as the sync wrote them (*digests*), every other line kept."""
        issue = await self._call("get", self._issue_path(key), f"read the body of {key}")
        body, parts = refresh_parts(str(issue.get("body") or ""), draft.description, digests)
        if parts:
            await self._call("patch", self._issue_path(key), f"refresh {key}", json={"body": body})
        return parts

    async def rewrite_title(self, key: str, title: str) -> None:
        """#6695: the issue title alone."""
        await self._call("patch", self._issue_path(key), f"rename {key}", json={"title": title})

    async def read_body(self, key: str) -> RemoteBody:
        """#6448: the issue body as it is now, and whether the issue carries a correlation label of the sync."""
        issue = await self._call("get", self._issue_path(key), f"read the body of {key}")
        labels = [label.get("name") if isinstance(label, dict) else label for label in issue.get("labels") or []]
        return RemoteBody(
            text=str(issue.get("body") or ""),
            stamped=any(str(label or "").startswith(CORRELATION_LABEL_PREFIX) for label in labels),
        )

    async def body_untouched(self, key: str) -> bool:
        """#6608: whether GitHub says the issue body was never edited since it was created (GraphQL only)."""
        self._issue_path(key)
        repo, number = parse_key(key)
        owner, _sep, name = repo.partition("/")
        answer = await self._call(
            "post",
            "graphql",
            f"read the history of {key}",
            json={
                "query": "query($owner: String!, $name: String!, $number: Int!) {"
                " repository(owner: $owner, name: $name) { issue(number: $number) { lastEditedAt } } }",
                "variables": {"owner": owner, "name": name, "number": int(number)},
            },
        )
        issue = ((answer.get("data") or {}).get("repository") or {}).get("issue") or {}
        return "lastEditedAt" in issue and issue["lastEditedAt"] is None

    async def comment(self, key: str, text: str) -> None:
        await self._call("post", f"{self._issue_path(key)}/comments", f"comment on {key}", json={"body": text})

    async def add_labels(self, key: str, labels: Sequence[str]) -> None:
        """Add *labels* to the issue *key*, its own labels kept (#5541: a ticket adopted onto a case)."""
        wanted = [label for label in dict.fromkeys(labels) if label]
        if wanted:
            await self._call("post", f"{self._issue_path(key)}/labels", f"label {key}", json={"labels": wanted})

    async def release_marks(self, key: str, left: Sequence[str], reference: str) -> None:
        """#6692: give the issue *reference*, then take the labels *left* off it; any other label stays."""
        issue = await self._call("get", self._issue_path(key), f"read the labels of {key}")
        labels = [str(x.get("name") if isinstance(x, dict) else x) for x in issue.get("labels") or []]
        if reference and reference not in labels:
            await self.add_labels(key, [reference])
        for label in dict.fromkeys(left):
            if label in labels:
                path = f"{self._issue_path(key)}/labels/{quote(label, safe='')}"
                await self._call("delete", path, f"unlabel {key}")

    async def attach(self, key: str, filename: str, text: str) -> None:
        """GitHub issues take no file through the API: the CSV is a comment, cut to the comment limit."""
        room = COMMENT_LIMIT - len(filename) - 20
        await self.comment(key, f"{filename}:\n```csv\n{text[:room]}\n```")

    async def read_status(self, key: str) -> Any:
        return self._remote(await self._call("get", self._issue_path(key), f"read {key}"))


class GitHubTicketing(TicketingProvider):
    """GitHub: the issues of a repository, the behaviour's own or the one the finding is on."""

    key: ClassVar[str] = "github"
    name: ClassVar[str] = "GitHub"
    has_priority = False
    #: The stored code of a missing create permission, shared with the first system that named it.
    fix_codes = (CREATE_PERMISSION_CODE,)
    assignee_is_name = True
    keys_name_repository = True

    async def adapter_of(
        self, integration: Any, token: str, target: Any, *, repository: str = ""
    ) -> TicketingAdapter | str:
        on_finding = getattr(target, "repository_mode", "fixed") == "finding"
        repo = str((repository if on_finding else getattr(target, "repository", "")) or "").strip()
        if not repo:
            return "the GitHub ticketing target names no repository for this case"
        sync = getattr(target, "sync", None)
        return GitHubIssuesAdapter(
            token,
            repo,
            status_map=sync_maps(sync)["status_map"],
            assignee=str(getattr(sync, "assignee", "") or "").strip(),
        )

    def key_in(self, reference: str) -> str:
        """``owner/name#N`` of the URL of an issue or a pull request."""
        found = _ISSUE_URL.match(reference)
        return f"{found.group(1)}#{found.group(2)}" if found else ""

    def repository_of_key(self, key: str) -> str:
        return parse_key(key)[0]

    def destination(self, target: Any) -> tuple[str, str]:
        """The fixed repository; none in ``finding`` mode, where a case names it."""
        if getattr(target, "repository_mode", "fixed") == "finding":
            return "repository", ""
        return "repository", str(getattr(target, "repository", "") or "").strip()


TICKETING = GitHubTicketing()
