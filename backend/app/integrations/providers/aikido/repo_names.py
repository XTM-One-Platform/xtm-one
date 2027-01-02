# SPDX-License-Identifier: Apache-2.0

"""Aikido repository ids resolved to the repository they name (#5579).

A live Aikido webhook names an issue's code repository by ``code_repo_id`` alone: Aikido's own
numeric id, a number space no inventory row is keyed on (a GitHub or GitLab repository row is
named ``owner/name`` and keyed by the forge's id, ``inventory/connectors/code.py``). Copied to
``evidence.assets`` as it is, it never matched and every signal parked ``subject_unresolved``.

:func:`enrich` reads the repository detail with the delivering integration's credential
(``GET /repositories/code/{id}``, ``get_aikido_code_repo``; ``GET /containers/{id}`` for an
image, ``get_aikido_container_repo``) and writes its name to ``evidence.assets`` ahead of the id,
in the ``owner/name`` form the code inventory uses. Each answer is cached per integration. A
lookup that fails keeps the signal: the id stays the only asset and the evidence names it under
:data:`UNRESOLVED_IDS_EVIDENCE`, which the scope gate cites in its ``subject_unresolved`` reason.
Never raises.

The purge resync (``providers/aikido/signal_resync.py``) delivers each exported issue through
``note_event`` with its integration, so a replay is resolved the same way as a live delivery.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.services.ctem.scoping.advisory_members import SOURCE_BRANCH_EVIDENCE

logger = logging.getLogger(__name__)

#: The evidence key listing the Aikido ids no repository was found for (``code_repo_id:<id>``).
UNRESOLVED_IDS_EVIDENCE = "unresolved_source_ids"
#: #6136: the evidence key listing the bare code repository names (no owner part) no id read turned into
#: ``owner/name``; the scope gate matches each to the one non-fork ``code_repository`` asset of that name.
BARE_REPOSITORY_EVIDENCE = "bare_repository_names"
#: The id key, the name key it stands for, and the detail path of each repository kind.
REPO_KINDS: tuple[tuple[str, str, str], ...] = (
    ("code_repo_id", "code_repo_name", "/repositories/code/{id}"),
    ("container_repo_id", "container_repo_name", "/containers/{id}"),
)
#: #6136: the container detail field naming the code repository the image is linked to (apidocs.aikido.dev
#: ``GET /containers/{container_repo_id}``: ``linked_code_repo_id``, ``null`` when no code repository is linked).
LINKED_CODE_REPO_KEY = "linked_code_repo_id"
#: How long a resolved name, and a failed lookup, are kept (seconds).
RESOLVED_TTL = 3600.0
FAILED_TTL = 300.0
#: Entries kept at most; the oldest go first.
MAX_ENTRIES = 4096


@dataclass(frozen=True)
class RepositoryDetail:
    """What one id stands for: its name, the code repository an image is linked to, the branch a code repository scans."""

    name: str | None = None
    linked: str | None = None
    branch: str | None = None


#: ``(integration id, id key, repository id)`` to the answer and its expiry on the monotonic clock.
_CACHE: dict[tuple[str, str, str], tuple[RepositoryDetail, float]] = {}

#: Reads one repository detail: ``(integration id, path)`` to the JSON answer, ``None`` when it failed.
DetailReader = Callable[[str, str], Awaitable[Mapping[str, Any] | None]]


def clear_cache() -> None:
    """Forget every cached answer (tests, an integration's credential changed)."""
    _CACHE.clear()


def is_bare_repository_name(name: object) -> bool:
    """#6136: whether a code repository name has no owner part (``connectors``, not ``Org/connectors``; pure)."""
    return isinstance(name, str) and bool(name.strip()) and "/" not in name.strip().strip("/")


def is_api_repository_name(name: object) -> bool:
    """#6136: whether a code repository name is a forge API path (``repos/Org/connectors``, ``api/v4/...``; pure).

    Never an inventory row name: the GitHub and GitLab syncs name a row ``owner/name`` (a group path kept whole).
    """
    if not isinstance(name, str):
        return False
    first = name.strip().strip("/").split("/", 1)[0].lower()
    return first in ("repos", "api")


def api_repository_name(path: str) -> str:
    """#6136: the ``owner/name`` a forge API path names (pure); empty when it names none.

    ``repos/Org/connectors`` (``api.github.com``) and ``api/v3/repos/Org/connectors`` (GitHub Enterprise) give
    ``Org/connectors``; a GitLab ``api/v4/projects/ID`` path names no repository by name and gives nothing.
    """
    segments = [s for s in str(path or "").strip().strip("/").split("/") if s]
    if segments and segments[0].lower() == "api":
        segments = segments[1:]
        if segments and segments[0].lower().startswith("v") and segments[0][1:].isdigit():
            segments = segments[1:]
    if segments and segments[0].lower() == "repos":
        segments = segments[1:]
    if len(segments) < 2 or segments[0].lower() in ("repos", "api", "projects"):
        return ""
    name = "/".join(segments)
    return name[: -len(".git")] if name.endswith(".git") else name


def linked_code_repo_id(detail: Mapping[str, Any]) -> str:
    """#6136: the code repository id a container detail names as its link (pure); ``""`` when none."""
    value = detail.get(LINKED_CODE_REPO_KEY)
    if isinstance(value, bool) or value is None:
        return ""
    text = str(value).strip()
    return text if text.isdigit() else ""


def scanned_branch(detail: Mapping[str, Any]) -> str:
    """#7583: the branch a code repository detail is the scan of (pure); ``""`` when none.

    apidocs.aikido.dev ``GET /repositories/code/{code_repo_id}``: ``branch``, "the branch set up to scan". Aikido keeps
    one repository id per scanned branch.
    """
    value = detail.get("branch")
    return " ".join(value.split())[:200] if isinstance(value, str) else ""


def repository_name(detail: Mapping[str, Any], *, kind: str = "code_repo_id") -> str:
    """The name an inventory row carries for an Aikido repository detail (pure); ``""`` when none.

    A code repository: ``owner/name`` from its forge web URL (``https://github.com/Org/repo``,
    a GitLab group path kept whole), else its ``full_name``, else (#6136) the ``owner/name`` its forge
    API URL names (``https://api.github.com/repos/Org/repo``: the ``repos/`` prefix dropped), else its
    ``name``. A name whose first segment is ``repos`` or ``api`` is never returned. A container
    repository: its ``name`` (the image the container inventory names).
    """

    def text(key: str) -> str:
        value = detail.get(key)
        return value.strip() if isinstance(value, str) else ""

    if kind == "code_repo_id":
        api_paths: list[str] = []
        for key in ("html_url", "web_url", "url", "repo_url"):
            url = text(key)
            if not url:
                continue
            parsed = urlparse(url)
            path = parsed.path.strip("/")
            if path.endswith(".git"):
                path = path[: -len(".git")]
            if path.count("/") < 1:
                continue
            if (parsed.hostname or "").lower().startswith("api.") or is_api_repository_name(path):
                api_paths.append(path)
                continue
            return path
        full_name = text("full_name")
        if is_api_repository_name(full_name):
            api_paths.append(full_name)
            full_name = ""
        elif "/" in full_name.strip("/"):
            return full_name
        for path in api_paths:
            name = api_repository_name(path)
            if name:
                return name
        name = full_name or text("name")
        return "" if is_api_repository_name(name) else name
    return text("name") or text("full_name")


async def _read_detail(integration_id: str, path: str) -> Mapping[str, Any] | None:
    """The detail answer with the credential of the Aikido integration the delivery came on, for its
    owner (``integration.user_id``), ``None`` on any failure. The token only reads one repository
    detail; any other integration, or one of another provider, reads nothing.
    """
    import uuid

    from app.core.database import async_session
    from app.integrations.providers.aikido._client import AikidoClient, parse_aikido_token
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    async with async_session() as db:
        integration = await db.get(Integration, uuid.UUID(str(integration_id)))
        if integration is None or integration.provider != "aikido":
            return None
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, str(integration.id), "aikido", user_id=owner, integ=integration)
    if not token:
        return None
    resp, err = await AikidoClient(parse_aikido_token(token)).request("GET", path, "read a repository detail")
    if err or resp is None or not isinstance(resp.data, Mapping):
        return None
    return resp.data


async def _lookup(
    integration_id: str | None, kind: str, repo_id: str, *, read: DetailReader | None = None
) -> RepositoryDetail:
    """What an Aikido id stands for, cached; an empty answer when unknown."""
    path_template = next((p for k, _name, p in REPO_KINDS if k == kind), "")
    if not integration_id or not repo_id or not path_template or not repo_id.isdigit():
        return RepositoryDetail()
    key = (str(integration_id), kind, repo_id)
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit is not None and hit[1] > now:
        return hit[0]
    found = RepositoryDetail()
    try:
        detail = await (read or _read_detail)(str(integration_id), path_template.format(id=repo_id))
        if detail is not None:
            image = kind == "container_repo_id"
            found = RepositoryDetail(
                name=repository_name(detail, kind=kind) or None,
                linked=(linked_code_repo_id(detail) or None) if image else None,
                branch=None if image else scanned_branch(detail) or None,
            )
    except Exception:
        logger.warning("Aikido %s %s of integration %s not resolved", kind, repo_id, integration_id, exc_info=True)
    if len(_CACHE) >= MAX_ENTRIES:
        for old in sorted(_CACHE, key=lambda k: _CACHE[k][1])[: MAX_ENTRIES // 4]:
            _CACHE.pop(old, None)
    _CACHE[key] = (found, now + (RESOLVED_TTL if found.name else FAILED_TTL))
    return found


async def resolve(
    integration_id: str | None, kind: str, repo_id: str, *, read: DetailReader | None = None
) -> str | None:
    """The repository name an Aikido id stands for on *integration_id*, cached; ``None`` when unknown."""
    return (await _lookup(integration_id, kind, repo_id, read=read)).name


def _first(bodies: list[dict[str, Any]], key: str) -> str:
    return next((str(b[key]).strip() for b in bodies if str(b.get(key) or "").strip()), "")


def _place(fields: dict[str, Any], assets: list[str], name: str, name_key: str, stands_for: tuple[str, ...]) -> None:
    """Put a resolved *name* first in *assets*, in the evidence, and as the ref when the ref named nothing better."""
    evidence = fields["evidence"]
    assets.insert(0, name)
    held = str(evidence.get(name_key) or "").strip()
    if not held or (name_key == "code_repo_name" and (is_bare_repository_name(held) or is_api_repository_name(held))):
        evidence[name_key] = name
    ref = str(fields.get("ref") or "")
    if ref in ("", *stands_for) or ref.startswith("aikido issue "):
        fields["ref"] = name


async def enrich(
    fields: dict[str, Any],
    payload: Mapping[str, Any],
    integration_id: str | None,
    *,
    read: DetailReader | None = None,
) -> None:
    """Write the repository names an Aikido delivery names by id alone to its signal fields; never raises.

    A name is read only for an id whose name key the delivery leaves empty, and (#6136) a code repository id whose
    delivered name has no owner part (``connectors``: the issue detail answers the bare name): the
    ``owner/name`` the repository detail gives goes to ``evidence.assets`` ahead of the bare name, which
    is kept, and becomes the ref when the ref was the bare name. A resolved name goes to
    ``evidence.assets`` ahead of the id (the scope gate matches it to the inventory row) and, for a scan
    or an issue whose ref fell back to ``aikido issue <id>``, becomes the ref. An id that resolves to
    nothing is listed under :data:`UNRESOLVED_IDS_EVIDENCE`; a bare name left unresolved is listed under
    :data:`BARE_REPOSITORY_EVIDENCE`. A container whose detail names its linked code repository
    (``linked_code_repo_id``) adds that repository, when the delivery named no code repository already.

    The branch a code repository detail gives goes to the evidence (#7583). A delivery that names ``owner/name`` and an
    id has the detail read for that branch alone: its name stands, and a failed read leaves nothing unresolved.
    """
    from .deliveries import bodies_of

    try:
        bodies = bodies_of(payload)
        evidence = fields.setdefault("evidence", {})
        assets: list[str] = [str(a) for a in evidence.get("assets") or []]
        unresolved: list[str] = []
        bare: list[str] = []
        code_named = False
        # The code repository first: a container's link is read only when it left no code repository.
        code_name = _first(bodies, "code_repo_name")
        code_id = _first(bodies, "code_repo_id")
        # #6136: a name recorded in a forge API form (``repos/Org/connectors``, written before this fix) is
        # never an inventory name: it leaves the assets and the id is read again, its own path as the fallback.
        api_name = code_name if is_api_repository_name(code_name) else ""
        if api_name:
            assets = [a for a in assets if a != api_name]
            code_name = ""
        if code_name and not is_bare_repository_name(code_name):
            code_named = True
            branch = (await _lookup(integration_id, "code_repo_id", code_id, read=read)).branch
            if branch:
                evidence[SOURCE_BRANCH_EVIDENCE] = branch
        elif code_id or api_name:
            detail = await _lookup(integration_id, "code_repo_id", code_id, read=read)
            name = detail.name
            if detail.branch:
                evidence[SOURCE_BRANCH_EVIDENCE] = detail.branch
            if api_name and (not name or is_bare_repository_name(name)):
                name = api_repository_name(api_name) or name
            if name:
                api_bare = api_repository_name(api_name).rsplit("/", 1)[-1] if api_name else ""
                stands_for = tuple(x for x in (code_id, code_name, api_name, api_bare) if x)
                _place(fields, assets, name, "code_repo_name", stands_for)
                code_named = not is_bare_repository_name(name)
            elif code_id:
                unresolved.append(f"code_repo_id:{code_id}")
        if code_name and is_bare_repository_name(code_name) and not code_named:
            bare.append(code_name)
        container_name = _first(bodies, "container_repo_name")
        container_id = _first(bodies, "container_repo_id")
        if container_id and (not container_name or not code_named):
            image = await _lookup(integration_id, "container_repo_id", container_id, read=read)
            name, linked = image.name, image.linked
            if name and not container_name:
                _place(fields, assets, name, "container_repo_name", (container_id,))
            elif not name and not container_name:
                unresolved.append(f"container_repo_id:{container_id}")
            if linked and not code_named:
                linked_name = await resolve(integration_id, "code_repo_id", linked, read=read)
                if linked_name and not is_bare_repository_name(linked_name):
                    assets.insert(0, linked_name)
                    evidence.setdefault("code_repo_name", linked_name)
                    evidence["linked_code_repo_name"] = linked_name
                    code_named = True
                    bare = [b for b in bare if b.lower() != linked_name.rsplit("/", 1)[-1].lower()]
        if assets or evidence.get("assets"):
            evidence["assets"] = list(dict.fromkeys(assets))
        if unresolved:
            evidence[UNRESOLVED_IDS_EVIDENCE] = unresolved
        if bare:
            evidence[BARE_REPOSITORY_EVIDENCE] = list(dict.fromkeys(bare))
    except Exception:
        logger.warning("Aikido repository ids of a delivery not resolved", exc_info=True)
