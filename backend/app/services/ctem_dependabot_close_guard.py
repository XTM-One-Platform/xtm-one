# SPDX-License-Identifier: Apache-2.0

"""Read the pinned version before a Dependabot ``fixed`` / ``auto_dismissed`` delivery closes a case (#4207).

GitHub marks a Dependabot alert ``fixed`` from its dependency graph, and that
verdict can be wrong: a manifest that drops out of the graph closes its alerts
while the default branch still pins the vulnerable version. ``auto_dismissed``
is a rule, not a person. Before either closes the case members of the alert's
signal (``ctem_case_loop.close_signal_members``), this module reads the version
the alert's manifest pins on the default branch and compares it with the
alert's vulnerable range and first patched version:

- manifest gone, package no longer in it, or every pinned version patched:
  :data:`CLOSE`, the validation note names the version read and the commit;
- a pinned version still in the vulnerable range, or the package still there
  with no version this module can read: :data:`CONTRADICTION`, the members stay
  open and the case records a ``source_contradiction`` event for the analyst;
- the repository or the manifest could not be read (no credential, an API
  error): :data:`UNREAD`, nothing closes and the next delivery or sync tries again.

A person's ``dismissed`` closes as before: it never comes here. Reads only
(the contents and commits REST API of the repository); nothing is written to GitHub.
The GitLab sync applies the same rule from the dependency list it read
(:func:`gitlab_still_pinned`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import tomllib
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from packaging.version import InvalidVersion, Version

logger = logging.getLogger(__name__)

#: The verdicts of :func:`check`.
CLOSE = "close"
CONTRADICTION = "contradiction"
UNREAD = "unread"

#: The case event kind written when the source says fixed and the code says otherwise (20 characters, the column).
CONTRADICTION_KIND = "source_contradiction"

#: The Dependabot deliveries whose closing verdict is checked against the manifest (a person's ``dismissed`` is not).
GUARDED_EVENTS: tuple[str, ...] = ("dependabot_alert.fixed", "dependabot_alert.auto_dismissed")

_MAX_VERSIONS = 20


@dataclass(frozen=True)
class Verdict:
    """What :func:`check` decided, the note a close writes and the facts a contradiction records."""

    action: str
    note: str = ""
    facts: dict[str, Any] = field(default_factory=dict)


def _norm(name: str) -> str:
    """A package name compared across ecosystems: lower case, runs of ``-``, ``_`` and ``.`` read as one ``-``."""
    return re.sub(r"[-_.]+", "-", (name or "").strip().lower())


def _clean(version: Any) -> str:
    return str(version or "").strip().lstrip("=v").strip()


def _from_toml_lock(text: str, package: str) -> list[str] | None:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    rows = data.get("package")
    if not isinstance(rows, list):
        return None
    return [_clean(r.get("version")) for r in rows if isinstance(r, dict) and _norm(str(r.get("name"))) == package]


def _from_package_lock(data: Mapping[str, Any], package: str) -> list[str]:
    found: list[str] = []
    packages = data.get("packages")
    if isinstance(packages, dict):
        for key, row in packages.items():
            name = str(row.get("name") or key.rsplit("node_modules/", 1)[-1]) if isinstance(row, dict) else ""
            if key and _norm(name) == package:
                found.append(_clean(row.get("version")))
    legacy = data.get("dependencies")
    if isinstance(legacy, dict):
        for name, row in legacy.items():
            if _norm(name) == package and isinstance(row, dict):
                found.append(_clean(row.get("version")))
    return found


def _from_json_lock(text: str, package: str) -> list[str] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if "packages" in data and isinstance(data.get("packages"), list):  # composer.lock
        rows = [*data.get("packages", []), *(data.get("packages-dev") or [])]
        return [_clean(r.get("version")) for r in rows if isinstance(r, dict) and _norm(str(r.get("name"))) == package]
    if "default" in data or "develop" in data:  # Pipfile.lock
        found = []
        for group in ("default", "develop"):
            for name, row in (data.get(group) or {}).items():
                if _norm(name) == package and isinstance(row, dict):
                    found.append(_clean(row.get("version")))
        return found
    return _from_package_lock(data, package)


def _yarn_name(head: str) -> str:
    """``lodash@^4.17.0`` -> ``lodash``; ``@babel/core@npm:7.0.0`` -> ``@babel/core``."""
    at = head.find("@", 1)
    return head[:at] if at > 0 else head


def _from_lines(path: str, text: str, package: str) -> list[str]:
    """Line formats: requirements files, yarn.lock, pnpm-lock.yaml, go.mod / go.sum, Gemfile.lock."""
    found: list[str] = []
    name = path.rsplit("/", 1)[-1].lower()
    if name == "yarn.lock":
        current = False
        for line in text.splitlines():
            if line and not line.startswith((" ", "#")):
                heads = [h.strip().strip('"') for h in line.rstrip(":").split(",")]
                current = any(_norm(_yarn_name(h)) == package for h in heads)
            elif current:
                match = re.match(r'\s+version:?\s+"?([^"\s]+)"?', line)
                if match:
                    found.append(_clean(match.group(1)))
                    current = False
        return found
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        for pattern in (
            r"^([A-Za-z0-9_.\-\[\]]+?)(?:\[[^\]]*\])?\s*===?\s*([^\s;,]+)",  # requirements: name==1.2.3
            r"^/?(@?[^@\s(]+)@([0-9][^\s:()]*)",  # pnpm-lock: /name@1.2.3 or name@1.2.3:
            r"^([^\s(]+)\s+\(([0-9][^)\s]*)\)$",  # Gemfile.lock: name (1.2.3)
            r"^(?:require\s+)?([a-z0-9.\-]+\.[a-z]+/\S+)\s+v([0-9]\S*?)(?:/go\.mod)?$",  # go.mod / go.sum
        ):
            match = re.match(pattern, line)
            if match and _norm(match.group(1)) == package:
                found.append(_clean(match.group(2).split(" ")[0]))
                break
    return found


def pinned_versions(path: str, text: str, package: str) -> list[str] | None:
    """The versions *path* pins for *package* (pure): ``None`` when the package is not in it.

    An empty list: the package is named but no version could be read (a format this
    module does not parse, a range in a manifest that is not a lock file).
    """
    wanted = _norm(package)
    if not wanted or text is None:
        return None
    lower = path.lower()
    found: list[str] | None = None
    if lower.endswith((".lock", ".toml")) and not lower.endswith(("yarn.lock", "gemfile.lock", "composer.lock")):
        found = _from_toml_lock(text, wanted)
    if found is None and lower.endswith((".json", "composer.lock", "pipfile.lock")):
        found = _from_json_lock(text, wanted)
    if found is None:
        found = _from_lines(path, text, wanted)
    found = [v for v in dict.fromkeys(found) if v][:_MAX_VERSIONS] if found else []
    if found:
        return found
    # Named but not read: the package is still there, its version unknown.
    named = re.search(rf"(?<![A-Za-z0-9_.\-]){re.escape(package.strip())}(?![A-Za-z0-9_\-])", text, re.I)
    return [] if named else None


_OPS = ("<=", ">=", "==", "!=", "<", ">", "=")


def _parse(version: str) -> Version | None:
    try:
        return Version(version)
    except InvalidVersion:
        return None


def _in_range(version: Version, range_text: str) -> bool | None:
    for raw in range_text.split(","):
        term = raw.strip()
        if not term:
            continue
        op = next((o for o in _OPS if term.startswith(o)), "=")
        bound = _parse(term[len(op) :].strip() if term.startswith(op) else term)
        if bound is None:
            return None
        ok = {
            "<=": version <= bound,
            ">=": version >= bound,
            "<": version < bound,
            ">": version > bound,
            "!=": version != bound,
        }.get(op, version == bound)
        if not ok:
            return False
    return True


def still_vulnerable(versions: Iterable[str], vulnerable_range: str, patched: str) -> bool | None:
    """Whether any of *versions* is still vulnerable (pure); ``None`` when one cannot be compared.

    The vulnerable range decides when GitHub gives one (``< 4.2.1``, ``>= 1.0, < 2.0``,
    ``= 3.29.0``); otherwise a version below the first patched one is vulnerable.
    """
    fixed = _parse(_clean(patched)) if patched else None
    unknown = False
    for raw in versions:
        version = _parse(_clean(raw))
        if version is None:
            unknown = True
            continue
        verdict = _in_range(version, vulnerable_range) if vulnerable_range.strip() else None
        if verdict is None and fixed is not None:
            verdict = version < fixed
        if verdict is None:
            unknown = True
        elif verdict:
            return True
    return None if unknown else False


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _alert_facts(payload: Mapping[str, Any]) -> dict[str, str]:
    alert = _obj(payload.get("alert"))
    repository = _obj(payload.get("repository"))
    dependency = _obj(alert.get("dependency"))
    package = _obj(dependency.get("package"))
    vulnerability = _obj(alert.get("security_vulnerability"))
    patched = vulnerability.get("first_patched_version")
    return {
        "repository": str(repository.get("full_name") or "").strip(),
        "default_branch": str(repository.get("default_branch") or "").strip(),
        "manifest": str(dependency.get("manifest_path") or "").strip(),
        "package": str(package.get("name") or "").strip(),
        "vulnerable_range": str(vulnerability.get("vulnerable_version_range") or "").strip(),
        "patched": str((patched or {}).get("identifier") or "").strip() if isinstance(patched, dict) else "",
        "alert": str(alert.get("number") or ""),
    }


#: ``(commit sha, manifest text or None when absent)``; raises on any read that failed.
Fetch = Callable[[str, str, str], Awaitable[tuple[str, str | None]]]


class ReadFailedError(Exception):
    """The repository or the manifest could not be read: nothing closes on doubt."""


def decide(facts: Mapping[str, str], sha: str, text: str | None) -> Verdict:
    """The verdict for an alert whose manifest on the default branch read *text* at *sha* (pure)."""
    where = f"{facts['manifest']} at {sha[:12]}" if sha else facts["manifest"]
    if text is None:
        return Verdict(CLOSE, f"closed at source: {facts['manifest']} no longer on the default branch ({sha[:12]})")
    versions = pinned_versions(facts["manifest"], text, facts["package"])
    if versions is None:
        return Verdict(CLOSE, f"closed at source: {facts['package']} no longer in {where}")
    vulnerable = still_vulnerable(versions, facts["vulnerable_range"], facts["patched"]) if versions else None
    shown = ", ".join(versions) or "unreadable"
    if vulnerable is False:
        return Verdict(CLOSE, f"closed at source: {facts['package']} {shown} in {where} (patched {facts['patched']})")
    detail = {
        "repository": facts["repository"],
        "alert": facts["alert"],
        "manifest": facts["manifest"],
        "package": facts["package"],
        "pinned": shown,
        "patched": facts["patched"],
        "vulnerable_range": facts["vulnerable_range"],
        "sha": sha,
    }
    reason = (
        f"GitHub says fixed but {where} still pins {facts['package']} {shown}"
        f" (vulnerable {facts['vulnerable_range'] or 'range unknown'}, patched {facts['patched'] or 'unknown'})"
    )
    return Verdict(CONTRADICTION, reason[:300], detail)


async def check(payload: Mapping[str, Any], integration_id: str | None, *, fetch: Fetch | None = None) -> Verdict:
    """Read the alert's manifest on the default branch and decide; never raises (an error is :data:`UNREAD`)."""
    facts = _alert_facts(payload)
    if not (facts["repository"] and facts["manifest"] and facts["package"]):
        return Verdict(UNREAD, "the delivery names no repository, manifest or package")
    reader = fetch or _fetcher(integration_id)
    try:
        sha, text = await reader(facts["repository"], facts["default_branch"], facts["manifest"])
    except Exception as exc:  # never close on doubt
        logger.warning(
            "CTEM Dependabot alert %s#%s left open: %s not read (%s)",
            facts["repository"],
            facts["alert"],
            facts["manifest"],
            str(exc)[:200] or type(exc).__name__,
        )
        return Verdict(UNREAD, str(exc)[:200] or type(exc).__name__)
    return decide(facts, sha, text)


def _fetcher(integration_id: str | None) -> Fetch:
    async def _fetch(repository: str, branch: str, manifest: str) -> tuple[str, str | None]:
        token = await _token(integration_id)
        if not token:
            raise ReadFailedError("no GitHub credential to read the repository")
        return await read_manifest(token, repository, branch, manifest)

    return _fetch


async def _token(integration_id: str | None) -> str | None:
    """The token of the GitHub integration the delivery came on, else of a connected one, for its owner."""
    from app.core.database import async_session
    from app.models.integration import Integration
    from app.services.ctem_signal_sources import platform_connected_ids
    from app.services.integration_tools import _get_token

    async with async_session() as db:
        candidates: list[str] = []
        with contextlib.suppress(TypeError, ValueError):
            candidates.append(str(uuid.UUID(str(integration_id))))
        candidates += sorted((await platform_connected_ids(db, ("github",))).get("github") or set())
        for candidate in dict.fromkeys(candidates):
            integration = await db.get(Integration, uuid.UUID(candidate))
            if integration is None or integration.provider != "github":
                continue
            owner = str(integration.user_id) if integration.user_id else None
            token = await _get_token(db, candidate, "github", user_id=owner, integ=integration)
            if token:
                return str(token).strip()
    return None


async def read_manifest(
    token: str, repository: str, branch: str, manifest: str, *, client: Any = None
) -> tuple[str, str | None]:
    """``(commit sha, text)`` of *manifest* on *branch* (the default branch when empty); text ``None`` when absent."""
    from app.core.egress import egress_client
    from app.services.organization_context_code import GITHUB, GITHUB_API, _get, _headers

    repo = "/".join(quote(part, safe="") for part in repository.split("/", 1))
    headers = _headers(GITHUB, token)
    own = client is None
    http = client or egress_client(timeout=30)
    try:
        if own:
            http = await http.__aenter__()
        ref = quote(branch, safe="") if branch else "HEAD"
        commit = await _get(http, f"{GITHUB_API}/repos/{repo}/commits/{ref}", headers)
        if commit.status_code >= 400:
            raise ReadFailedError(f"HTTP {commit.status_code} on the default branch of {repository}")
        sha = str((commit.json() or {}).get("sha") or "")
        if not sha:
            raise ReadFailedError(f"no commit on the default branch of {repository}")
        path = "/".join(quote(part, safe="") for part in manifest.split("/"))
        raw = {**headers, "Accept": "application/vnd.github.raw+json"}
        resp = await _get(http, f"{GITHUB_API}/repos/{repo}/contents/{path}?ref={sha}", raw)
        if resp.status_code == 404:
            return sha, None
        if resp.status_code >= 400:
            raise ReadFailedError(f"HTTP {resp.status_code} on {manifest}")
        return sha, resp.text
    finally:
        if own:
            await http.__aexit__(None, None, None)


def gitlab_still_pinned(evidence: Mapping[str, Any], software: Iterable[Mapping[str, Any]]) -> str | None:
    """The version a GitLab project still lists for a finding it no longer reports, ``None`` when gone or bumped (pure).

    GitLab dropping a vulnerability while the dependency list still holds the package at
    the version the finding was recorded on is the same contradiction as a wrong ``fixed``.
    """
    package = _norm(str(evidence.get("affected_package") or ""))
    version = _clean(evidence.get("installed_version"))
    if not package:
        return None
    for row in software:
        if _norm(str(row.get("product") or "")) == package and (not version or _clean(row.get("version")) == version):
            return _clean(row.get("version")) or "unknown"
    return None
