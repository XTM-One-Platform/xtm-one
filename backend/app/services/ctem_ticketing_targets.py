# SPDX-License-Identifier: Apache-2.0

"""The routing of a case's tickets to the ticket behaviours (#5153, #5258; ``dev-docs/ctem-ticketing.md`` 1bis).

An organization holds one Default ticket behaviour and at most one per team
(``services/ctem_ticket_behaviors.py``): an integration and where it files (a Jira
project, a ServiceNow assignment group, a GitHub repository fixed or the repository
the finding is on), each with its own ticket behaviour and eligibility. A case's
assets are routed to the behaviour of the asset's owning team (the effective owner
group of ``organization_asset_owners``), else to the Default.

One ticket per (case, behaviour), never per asset: the assets routed to a behaviour
are listed on its one ticket, grouped by owner, and a list too long for the ticket
body is attached as a CSV (:func:`assets_block`). With no team behaviour the Default
is the single target and the case syncs as it always did.

:func:`route` and :func:`assets_block` are pure; :class:`GitHubIssuesAdapter` is the
GitHub provider of the ticketing contract (``ctem_ticketing.TicketingAdapter``).
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar
from urllib.parse import quote

from app.services.ctem_ticket_behaviors import DEFAULT_ID, Behavior, TicketBehaviors
from app.services.ctem_ticket_ownership import CORRELATION_LABEL_PREFIX, RemoteBody

#: A per-target correlation suffix keeps one ticket per (case, target): ``xtm-ctem-<case16>`` + ``-<target>``.
TARGET_SEPARATOR = "-"
#: Asset lines the ticket body lists before the rest goes to the attached CSV.
INLINE_ASSET_LIMIT = 50
#: The heading of the asset block on a ticket.
ASSETS_HEADING = "## Affected assets, by owner"
#: The owner label of assets no team owns.
NO_OWNER = "No owner"


@dataclass(frozen=True)
class AssetFacts:
    """What routing reads of one case asset: its name, effective owner group, asset groups, type and finding source."""

    name: str
    owner_group: str = ""
    owner_label: str = ""
    groups: tuple[str, ...] = ()
    asset_type: str = ""
    finding_source: str = ""
    #: The repository (``owner/name``) the asset's finding is on, for a GitHub target in ``finding`` mode.
    repository: str = ""
    #: The inventory asset id, so the ticket links the asset page (#5688); ``""`` when the inventory holds none.
    asset_id: str = ""


@dataclass
class Routed:
    """The assets one behaviour takes, and why (``owner`` or ``default``)."""

    target: Behavior
    reason: str
    assets: list[AssetFacts] = field(default_factory=list)


def _team_behavior(behaviors: TicketBehaviors, group_id: str) -> Behavior | None:
    """The configured behaviour of the team *group_id*, else ``None``."""
    owned = behaviors.for_team(group_id) if group_id else None
    return owned if owned is not None and owned.configured else None


def target_for(
    behaviors: TicketBehaviors, asset: AssetFacts, case_owner_group: str = ""
) -> tuple[Behavior | None, str]:
    """The one behaviour *asset* routes to and why: its owning team's configured behaviour, else the Default.

    #5541: an asset whose owner has no configured behaviour (or no owner at all) falls back to the
    behaviour of the case owner's team, *case_owner_group*, before the Default.
    """
    owned = _team_behavior(behaviors, asset.owner_group)
    if owned is not None:
        return owned, "owner"
    by_case = _team_behavior(behaviors, case_owner_group)
    if by_case is not None:
        return by_case, "case_owner"
    return behaviors.default(), "default"


def route(behaviors: TicketBehaviors, assets: Sequence[AssetFacts], case_owner_group: str = "") -> list[Routed]:
    """The behaviours a case's *assets* route to, each with its assets, in first-routed order (one ticket each).

    A case with no asset (an exposure on no listed member) takes the case owner team's behaviour
    (#5541), else the Default alone. An asset no behaviour takes (no team behaviour and an empty
    Default) is left out.
    """
    if not assets:
        by_case = _team_behavior(behaviors, case_owner_group)
        if by_case is not None:
            return [Routed(by_case, "case_owner")]
        default = behaviors.default()
        return [Routed(default, "default")] if default is not None else []
    out: dict[str, Routed] = {}
    for asset in assets:
        chosen, reason = target_for(behaviors, asset, case_owner_group)
        if chosen is None:
            continue
        routed = out.setdefault(chosen.id, Routed(chosen, reason))
        routed.assets.append(asset)
    return list(out.values())


def correlation_for(case_correlation: str, target_id: str) -> str:
    """The correlation of the (case, behaviour) ticket: the case's own for the Default, else suffixed by its id.

    The Default keeps the case's own correlation, so every ticket opened before a team
    behaviour existed is found again: no second ticket.
    """
    return case_correlation if target_id == DEFAULT_ID else f"{case_correlation}{TARGET_SEPARATOR}{target_id}"


def grouped_by_owner(assets: Iterable[AssetFacts]) -> list[tuple[str, list[str]]]:
    """The asset names grouped by owner label, owners sorted by name, ``No owner`` last; names sorted, once each."""
    groups: dict[str, list[str]] = {}
    for asset in assets:
        label = asset.owner_label or NO_OWNER
        names = groups.setdefault(label, [])
        if asset.name not in names:
            names.append(asset.name)
    order = sorted((k for k in groups if k != NO_OWNER), key=str.casefold)
    if NO_OWNER in groups:
        order.append(NO_OWNER)
    return [(label, sorted(groups[label], key=str.casefold)) for label in order]


def assets_csv(assets: Iterable[AssetFacts]) -> str:
    """The CSV attached to a ticket whose asset list is too long: owner, asset, type, repository."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["owner", "asset", "type", "repository"])
    for label, names in grouped_by_owner(assets):
        by_name = {a.name: a for a in assets if (a.owner_label or NO_OWNER) == label}
        for name in names:
            a = by_name.get(name)
            writer.writerow([label, name, a.asset_type if a else "", a.repository if a else ""])
    return buf.getvalue()


def assets_block(
    assets: Sequence[AssetFacts], *, limit: int = INLINE_ASSET_LIMIT, base_url: str = ""
) -> tuple[list[str], str]:
    """The ticket's asset lines (grouped by owner) and the CSV to attach when more than *limit* assets are listed.

    Within the limit: every asset inline and no CSV. Past it: the first *limit*
    names inline, one line naming how many more are in the attached CSV, and the
    CSV of every asset. With *base_url* (#5688) each name the inventory knows links its asset page.
    """
    from app.services.ctem_ticketing import asset_url, md_link

    pages = {a.name: asset_url(base_url, a.asset_id) for a in assets if a.asset_id} if base_url else {}
    groups = [(label, [md_link(n, pages.get(n, "")) for n in names]) for label, names in grouped_by_owner(assets)]
    total = sum(len(names) for _, names in groups)
    if total == 0:
        return [], ""
    lines = [ASSETS_HEADING, ""]
    shown = 0
    for label, names in groups:
        room = limit - shown
        if room <= 0:
            break
        part = names[:room]
        lines.append(f"- **{label}** ({len(names)}): " + ", ".join(part) + (" ..." if len(part) < len(names) else ""))
        shown += len(part)
    if total <= limit:
        return lines, ""
    lines += ["", f"{total - shown} more assets in the attached CSV ({total} in all)."]
    return lines, assets_csv(assets)


def uses_team_behaviors(behaviors: TicketBehaviors) -> bool:
    """Whether routing applies: a team behaviour opens tickets; else the Default is the single target, as before."""
    return any(b.configured for b in behaviors.teams)


def _norm(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


async def case_asset_facts(db: Any, case: Any) -> list[AssetFacts]:
    """What routing reads of *case*'s assets (#5153): names from its signals, owner, groups and type from the inventory.

    The names are the ones the case page reads (``ctem_case_owner.case_signal_asset_names``);
    the finding source is the signal's provider and the repository its evidence's. An
    asset the inventory does not hold keeps its name, source and repository: it routes on
    rules and the default. A store that cannot be read answers the names alone.
    """
    import logging

    from sqlalchemy import select

    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_owner import case_signal_asset_names

    case_id = getattr(case, "id", None)
    if case_id is None:
        return []
    facts: dict[str, AssetFacts] = {}
    try:
        async with db.begin_nested():
            signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars().all()
    except Exception:  # the store never breaks a ticket
        logging.getLogger(__name__).info("CTEM case %s routing facts unavailable", case_id, exc_info=True)
        return []
    for signal in signals:
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        repository = str(evidence.get("repository") or "").strip()
        for name in case_signal_asset_names(signal):
            facts.setdefault(
                name,
                AssetFacts(name=name, finding_source=str(signal.source_provider or ""), repository=repository),
            )
    if not facts:
        return []
    try:
        async with db.begin_nested():
            return await _with_inventory(db, getattr(case, "organization_id", None), list(facts.values()))
    except Exception:  # the inventory never breaks a ticket
        logging.getLogger(__name__).info("CTEM case %s inventory facts unavailable", case_id, exc_info=True)
        return list(facts.values())


async def _with_inventory(db: Any, organization_id: Any, assets: list[AssetFacts]) -> list[AssetFacts]:
    """*assets* with the owner group, owner label, asset groups and type the inventory holds for each name."""
    from dataclasses import replace

    from sqlalchemy import select

    from app.models.group import Group
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetGroupMember, OrganizationAssetRecord
    from app.models.user import User
    from app.services.inventory.asset_owners import effective_owners

    if organization_id is None:
        return assets
    by_key = {_norm(a.name): a for a in assets}
    rows = (
        await db.execute(
            select(OrganizationAsset.id, OrganizationAsset.name_key).where(
                OrganizationAsset.organization_id == organization_id,
                OrganizationAsset.name_key.in_(list(by_key)),
            )
        )
    ).all()
    ids = {asset_id: str(key) for asset_id, key in rows}
    if not ids:
        return assets
    types: dict[Any, str] = {}
    groups: dict[Any, set[str]] = {}
    for asset_id, category, group_id in (
        await db.execute(
            select(
                OrganizationAssetRecord.asset_id,
                OrganizationAssetRecord.category,
                OrganizationAssetGroupMember.group_id,
            )
            .outerjoin(
                OrganizationAssetGroupMember, OrganizationAssetGroupMember.record_id == OrganizationAssetRecord.id
            )
            .where(OrganizationAssetRecord.asset_id.in_(list(ids)))
        )
    ).all():
        if category and category != "generic_asset":
            types.setdefault(asset_id, str(category))
        if group_id is not None:
            groups.setdefault(asset_id, set()).add(str(group_id))
    owners = await effective_owners(db, organization_id, list(ids))
    group_ids = {o.owner.group_id for o in owners.values() if o.owner is not None and o.owner.group_id is not None}
    user_ids = {
        o.owner.user_id
        for o in owners.values()
        if o.owner is not None and o.owner.group_id is None and o.owner.user_id is not None
    }
    labels: dict[Any, str] = {}
    if group_ids:
        labels.update((await db.execute(select(Group.id, Group.name).where(Group.id.in_(group_ids)))).all())
    if user_ids:
        labels.update((await db.execute(select(User.id, User.full_name).where(User.id.in_(user_ids)))).all())
    out = dict(by_key)
    for asset_id, key in ids.items():
        base = by_key.get(key)
        if base is None:
            continue
        owner = owners.get(asset_id)
        ref = owner.owner if owner is not None else None
        ref_id = (ref.group_id if ref.group_id is not None else ref.user_id) if ref is not None else None
        out[key] = replace(
            base,
            owner_group=str(ref.group_id) if ref is not None and ref.group_id is not None else "",
            owner_label=str(labels.get(ref_id) or "") if ref_id is not None else "",
            groups=tuple(sorted(groups.get(asset_id, ()))),
            asset_type=types.get(asset_id, base.asset_type),
            asset_id=str(asset_id),
        )
    return list(out.values())


def repository_of(routed: Routed) -> str:
    """The repository a ``finding``-mode GitHub target files in for *routed*: the first asset's that names one."""
    return next((a.repository for a in routed.assets if a.repository), "")


# --- Fleet Ticketing capability (#5153) -----------------------------------------


@dataclass
class Rebound:
    """What :func:`rebind_ticketing_capability` wrote: the agents changed and the targets an agent could not take."""

    agents: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


async def rebind_ticketing_capability(db: Any, ticketing: TicketBehaviors | None) -> Rebound:
    """Bind the Ticketing slot of every fleet member that has one to the integrations of the ticket behaviours.

    Runs on every write of a ticket behaviour (the caller commits). With no
    configured behaviour every ticketing-typed binding is removed (the row reads Not
    configured, never a free bind). An integration that no longer exists is left
    out; a non-company-managed one is skipped on a company-managed agent (named in
    ``skipped``). The audit trail is the behaviour write's audit entry.
    """
    from sqlalchemy import select

    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.models.agent import Agent
    from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember
    from app.models.integration import Integration
    from app.services.fleet_capability_slots import (
        IntegrationRef,
        bound_ids,
        slots_for_role,
        ticketing_bindings,
        ticketing_managed,
    )

    out = Rebound()
    managed = ticketing_managed(ticketing)["ticketing"]
    wanted: list[Any] = []
    for raw in managed.integration_ids:
        try:
            wanted.append(uuid.UUID(raw))
        except ValueError:
            continue
    rows = (await db.execute(select(Integration).where(Integration.id.in_(wanted)))).scalars().all() if wanted else []
    by_id = {str(r.id): r for r in rows}
    refs = [
        IntegrationRef(
            integration_id=iid,
            provider=by_id[iid].provider,
            name=by_id[iid].name,
            company_managed=bool(by_id[iid].is_company_managed),
        )
        for iid in managed.integration_ids
        if iid in by_id
    ]
    query = select(FleetMember).where(FleetMember.role == FLEET_ROLE_MEMBER, FleetMember.agent_id.is_not(None))
    members = (await db.execute(query)).scalars().all()
    agent_ids = {m.agent_id for m in members if "ticketing" in slots_for_role(m.role_label)}
    if not agent_ids:
        return out
    agents = (await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))).scalars().all()
    for agent in sorted(agents, key=lambda a: str(a.id)):
        bindings, skipped = ticketing_bindings(
            agent.integration_bindings, refs, PROVIDER_CATALOG, company_managed_only=bool(agent.is_company_managed)
        )
        out.skipped.extend((agent.name, s.name or s.integration_id) for s in skipped)
        current = {p: sorted(ids) for p, ids in bound_ids(agent.integration_bindings).items() if ids}
        if bindings != current:
            agent.integration_bindings = bindings
            out.agents.append(str(agent.id))
    return out


# --- GitHub issues adapter ------------------------------------------------------

#: GitHub refuses a comment body past 65,536 characters.
GITHUB_COMMENT_LIMIT = 65_000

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
        from app.services.ctem_ticketing import TicketingError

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
                    fix_code="grant_jira_create_permission",
                )
            raise TicketingError(text, fix="reconnect the GitHub integration", fix_code="check_integration")
        return resp.json() if getattr(resp, "content", b"") else {}

    def _remote(self, issue: dict[str, Any]) -> Any:
        from app.services.ctem_ticketing import RemoteTicket

        status, external = github_status(issue, self.status_map)
        return RemoteTicket(
            key=f"{self.repository}#{issue.get('number')}",
            url=str(issue.get("html_url") or ""),
            status=status,
            external_status=external,
            title=str(issue.get("title") or ""),
        )

    def _issue_path(self, key: str) -> str:
        from app.services.ctem_ticketing import TicketingError

        repo, number = parse_key(key)
        if not number:
            raise TicketingError(f"{key!r} is not a GitHub issue key", fix="relink the case", fix_code="relink_case")
        return f"repos/{repo}/issues/{number}"

    async def check_target(self) -> Any:
        from app.services.ctem_ticketing import TargetCheck, TicketingError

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
        from app.services.ctem_ticketing import TicketingError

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
        room = GITHUB_COMMENT_LIMIT - len(filename) - 20
        await self.comment(key, f"{filename}:\n```csv\n{text[:room]}\n```")

    async def read_status(self, key: str) -> Any:
        return self._remote(await self._call("get", self._issue_path(key), f"read {key}"))
