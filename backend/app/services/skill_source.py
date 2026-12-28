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

"""Authenticated skill sources — private GitHub repositories.

A URL-based skill (``AgentSkill.url``) is normally fetched with a single
unauthenticated ``GET``.  That works for public ``SKILL.md`` files but always
fails for a file living in a **private** repository: GitHub answers 401 (bad
credentials) or 404 (invisible resource) to an anonymous request, and the skill
eventually lands in the auto-refresh quarantine.

This module adds the missing authenticated path.  A skill may bind a GitHub
:class:`~app.models.integration.Integration` (``AgentSkill.source_integration_id``);
when it does, the fetch is routed through the GitHub *contents* API with an
``Authorization`` header built from that integration's already-encrypted
credential, so **no new secret store is introduced** — the platform reuses the
same per-integration Fernet-encrypted credential every GitHub tool uses.  Both
of the GitHub integration's auth types are accepted: ``api_key`` (a classic or
fine-grained Personal Access Token) and ``oauth`` (an OAuth App / GitHub App
user token, re-read on every refresh so rotation is transparent).

Design notes
------------

**Branch-HEAD tracking, not commit pinning.** ``GET /repos/{owner}/{repo}/contents/{path}``
without a ``ref`` parameter returns the file as of the *default branch's HEAD*,
which is exactly the "always the latest merged version" semantics the customer
workflow (PR review → merge to default branch) needs — and it costs no extra
API round-trip to resolve the default branch name.  A ``ref`` is sent only when
the source URL carries one (``/blob/main/…``) or the skill pins one explicitly
via ``AgentSkill.source_ref``.  Pinning a commit SHA is therefore possible but
never implicit.

**Failure classification.** GitHub overloads its status codes: 403 means both
"forbidden" and "rate limit exhausted", and 404 means both "path is gone" and
"your credential cannot see this repository".
``repository_host_base.classify_failure`` and the file's own
``diagnose_not_found`` separate these so the refresh scheduler can tell
an expired token (recoverable by rotating the credential — must never be
quarantined as a permanently broken URL) apart from a genuinely dead path
(quarantine) apart from a provider outage.

**Secrets never reach a log record.** The credential travels in an
``Authorization`` request header, which is never logged here, and callers log
URLs through ``web_fetch._redact_url_for_log``.  Nothing in this module logs a
request object, a header mapping, or a token.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import EgressRoute, egress_route
from app.core.pinned_transport import is_policy_refusal
from app.core.security import decrypt_value
from app.core.user_destinations import REFUSED_DETAIL, guarded_client
from app.models.integration import Integration
from app.services import repository_hosts
from app.services.integration_user_credentials import is_per_user
from app.services.repository_host_base import classify_failure
from app.services.vault import SecretUnavailableError, reveal_field

__all__ = [
    "SKILL_CONTENT_MAX_BYTES",
    "SkillCredential",
    "SkillCredentialError",
    "fetch_skill_content",
    "frontmatter_bounds",
    "parse_skill_frontmatter",
    "resolve_skill_credential",
    "split_skill_frontmatter",
]


@dataclass(frozen=True, slots=True)
class SkillCredential:
    """A resolved, ready-to-use credential for an authenticated skill fetch.

    ``token`` is decrypted in memory only; ``integration_name`` /
    ``integration_id`` exist so failures can be attributed to a specific
    integration row in logs without ever naming the secret.
    """

    token: str
    integration_id: uuid.UUID
    integration_name: str
    # The integration's relay route: a skill read through a GitHub
    # integration routed through a relay group is fetched through that group.
    route: EgressRoute | None = None


class SkillCredentialError(Exception):
    """The bound integration cannot supply a usable credential.

    Raised for an integration that is missing, of the wrong provider, not
    connected, or holds no token — i.e. every case an operator must fix before
    the fetch can possibly succeed.
    """


# ---------------------------------------------------------------------------
# Credential resolution
# ---------------------------------------------------------------------------


async def resolve_skill_credential(
    db: AsyncSession,
    integration_id: uuid.UUID | str | None,
    *,
    subject: str = "skill",
    rebind_hint: str = "in the skill's catalog settings",
) -> SkillCredential | None:
    """Load and decrypt the credential bound to a skill, or ``None``.

    *subject* and *rebind_hint* word the errors for another unattended reader
    of a private repository that binds a GitHub integration the same way (the
    brand asset source, ``services/brand_asset_source.py``).

    Returns ``None`` when no integration is bound (the skill is public and
    fetched anonymously, exactly as before this feature).  Raises
    :class:`SkillCredentialError` when an integration *is* bound but cannot
    produce a token, so the caller reports a configuration problem instead of
    silently downgrading to an anonymous request that would 404 on a private
    repository.

    Unlike ``kb_sync._get_integration_token`` there is deliberately **no
    auto-discovery fallback** to "any connected GitHub integration": a skill is
    a shared entity whose refresh runs unattended in the scheduler, so the
    credential it uses must be the one an operator explicitly chose and can
    audit — never one silently substituted at fetch time.
    """
    if not integration_id:
        return None
    try:
        as_uuid = uuid.UUID(str(integration_id))
    except (TypeError, ValueError) as exc:
        raise SkillCredentialError(
            f"The {subject}'s source credential reference is not a valid integration id."
        ) from exc

    result = await db.execute(select(Integration).where(Integration.id == as_uuid))
    integration = result.scalar_one_or_none()
    if integration is None:
        raise SkillCredentialError(
            f"The GitHub integration bound to this {subject} no longer exists. Attach another one {rebind_hint}."
        )
    if not repository_hosts.reads_urls(integration.provider):
        raise SkillCredentialError(
            f"Integration '{integration.name}' is a {integration.provider} "
            f"integration; {subject} sources can only authenticate against GitHub."
        )
    if integration.status != "connected":
        raise SkillCredentialError(
            f"GitHub integration '{integration.name}' is not connected "
            f"(status: {integration.status}). Re-authorize it in Integrations."
        )
    # A skill is shared and refreshed unattended: there is no one person whose
    # own account it would act with.
    if is_per_user(integration):
        raise SkillCredentialError(
            f"GitHub integration '{integration.name}' acts with each person's own "
            f"account, so it cannot authenticate a {subject}'s source, which is shared "
            "and refreshed unattended. Attach an integration that shares its account."
        )

    # Both GitHub integration auth types work here, because both end up as a
    # bearer token on the REST API:
    #   - ``oauth``   -> ``access_token_enc``: an OAuth App / GitHub App user
    #     token.  Read fresh on every refresh, so the platform's token-refresh
    #     sweep rotating it is picked up automatically.
    #   - ``api_key`` -> ``api_key_enc``: a Personal Access Token (classic or
    #     fine-grained).  A fine-grained PAT must list the repository and grant
    #     "Contents: Read".
    # OAuth first, mirroring ``kb_sync._get_integration_token`` so an
    # integration holding both resolves the same way everywhere.
    if integration.access_token_enc:
        token = decrypt_value(integration.access_token_enc)
    else:
        try:
            token = await reveal_field(integration, "api_key_enc")
        except SecretUnavailableError as exc:
            raise SkillCredentialError(str(exc)) from None
    if not token:
        raise SkillCredentialError(
            f"GitHub integration '{integration.name}' holds no access token or "
            "API key. Re-authorize it (OAuth / GitHub App) or set a Personal "
            "Access Token in Integrations."
        )
    from app.services.relays import integration_egress_route

    return SkillCredential(
        token=token,
        integration_id=integration.id,
        integration_name=integration.name,
        route=await integration_egress_route(db, integration),
    )


# ---------------------------------------------------------------------------
# Skill content fetching + YAML frontmatter parsing, shared by the skills API,
# the agent builder and the scheduler's refresh
# ---------------------------------------------------------------------------

SKILL_CONTENT_MAX_BYTES = 1 * 1024 * 1024  # 1 MB


def frontmatter_bounds(raw: str) -> tuple[int, int, int] | None:
    """Locate the YAML frontmatter ``---`` delimiters of a SKILL.md, without regex.

    Returns ``(fm_start, close_start, body_start)`` offsets, or *None* when
    there is no frontmatter: ``fm_start`` is right after the opening ``---``
    line, ``close_start`` at the start of the closing ``---`` line and
    ``body_start`` right after it. A delimiter line is ``---`` followed by
    nothing but whitespace, a CR included, so a CRLF file has frontmatter
    too; a ``---something`` line inside the block does not close it.
    """
    if not raw.startswith("---"):
        return None
    first_nl = raw.find("\n")
    if first_nl < 0:
        return None
    if raw[:first_nl].strip() != "---":
        return None
    fm_start = first_nl + 1
    pos = fm_start
    while True:
        idx = raw.find("\n---", pos)
        if idx < 0:
            return None
        after = idx + 4  # skip "\n---"
        end_of_line = raw.find("\n", after)
        trailing = raw[after:] if end_of_line < 0 else raw[after:end_of_line]
        if trailing.strip() == "":
            body_start = end_of_line + 1 if end_of_line >= 0 else len(raw)
            return fm_start, idx + 1, body_start
        pos = idx + 1


async def _validate_skill_url(url: str) -> str:
    """Validate URL for SSRF and return a sanitized copy.

    Ensures scheme is http/https and hostname does not resolve to private,
    loopback, or link-local addresses.  Returns a reconstructed URL so
    callers use the validated value directly.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail="Skill URL must use http or https scheme.",
        )
    host = parsed.hostname
    if not host:
        raise HTTPException(
            status_code=400,
            detail="Skill URL must have a valid hostname.",
        )
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except socket.gaierror:
        raise HTTPException(
            status_code=400,
            detail="Skill URL hostname could not be resolved.",
        ) from None
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                raise HTTPException(
                    status_code=400,
                    detail="Skill URL must not point to private or internal addresses.",
                )
        except ValueError:
            continue

    from urllib.parse import urlunparse

    return urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        )
    )


def parse_skill_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    """:func:`split_skill_frontmatter` of a skill a person or an agent submits.

    Refuses content over :data:`SKILL_CONTENT_MAX_BYTES` with a 400, the limit
    of a skill written through the API, the agent builder or a URL refresh.
    """
    if len(raw.encode("utf-8")) > SKILL_CONTENT_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Skill content exceeds maximum size of {SKILL_CONTENT_MAX_BYTES // (1024 * 1024)} MB.",
        )
    return split_skill_frontmatter(raw)


def split_skill_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    """Extract YAML frontmatter from a SKILL.md file: the one parser.

    Returns ``(metadata_dict, body)`` where *body* is the markdown content
    after the frontmatter block.  If no frontmatter is found, the entire
    text is returned as the body.

    Supports YAML block scalars (``>`` / ``>-`` / ``>+`` folded, ``|`` /
    ``|-`` / ``|+`` literal) so that multi-line descriptions are correctly
    captured; a block ends at the first line indented no deeper than its key.
    No size limit: a skill package's files carry their own
    (``skill_package_manager``).
    """
    bounds = frontmatter_bounds(raw)
    if bounds is None:
        return {}, raw

    fm_start, close_start, body_start = bounds
    body = raw[body_start:]
    meta: dict[str, str] = {}

    lines = raw[fm_start:close_start].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip().strip('"').strip("'")
        if value in _BLOCK_SCALAR_INDICATORS:
            # The block is every following line indented deeper than its key,
            # blank lines included; the first line indented no deeper is the
            # next key, read on the next pass.
            indent = _indentation(line)
            block_lines: list[str] = []
            while i < len(lines) and (not lines[i].strip() or _indentation(lines[i]) > indent):
                block_lines.append(lines[i].strip())
                i += 1
            value = _literal_block(block_lines) if value.startswith("|") else _folded_block(block_lines)
        if key and value:
            meta[key] = value
    return meta, body


#: YAML block scalar indicators: literal ``|`` and folded ``>``, with or without
#: a chomping indicator (strip ``-``, keep ``+``). A frontmatter value is
#: stripped whole, so chomping changes nothing in what is read.
_BLOCK_SCALAR_INDICATORS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})


def _indentation(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _literal_block(lines: list[str]) -> str:
    """A literal block: its lines, one per line."""
    return "\n".join(lines).strip()


def _folded_block(lines: list[str]) -> str:
    """A folded block: lines joined by spaces, a blank line a paragraph break."""
    parts: list[str] = []
    paragraph: list[str] = []
    for line in lines:
        if line:
            paragraph.append(line)
        elif paragraph:
            parts.append(" ".join(paragraph))
            paragraph = []
    if paragraph:
        parts.append(" ".join(paragraph))
    return "\n".join(parts).strip()


async def fetch_skill_content(
    url: str,
    *,
    credential: SkillCredential | None = None,
    source_ref: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Fetch a SKILL.md from *url* and return ``(raw_content, frontmatter)``.

    Without a *credential* this is the historical single anonymous ``GET``.
    With one, the read is routed through the authenticated GitHub contents API
    so a file in a **private** repository resolves, tracking
    *source_ref* — or the repository's default-branch HEAD when it is unset.

    Every connection, a redirect's included, follows
    ``core/user_destinations.py``; an address it refuses is a 400.
    """
    safe_url = await _validate_skill_url(url)
    headers: dict[str, str] | None = None
    request_url = safe_url

    if credential is not None:
        source = repository_hosts.file_at(safe_url, ref_override=source_ref)
        if source is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "A GitHub credential can only be attached to a GitHub "
                    "repository file URL (github.com/<owner>/<repo>/blob/…, "
                    "raw.githubusercontent.com/…, or the contents API). "
                    "Remove the credential, or point the URL at a SKILL.md "
                    "inside a GitHub repository."
                ),
            )
        request_url = source.api_url(ref=source_ref)
        headers = source.headers(credential.token)

    async with guarded_client(timeout=30, follow_redirects=True) as client:
        try:
            with egress_route(credential.route if credential is not None else None):
                resp = await client.get(request_url, headers=headers)
        except httpx.ConnectError as exc:
            if is_policy_refusal(exc):
                raise HTTPException(status_code=400, detail=REFUSED_DETAIL) from exc
            raise
        if headers is not None and resp.status_code >= 400:
            _raise_fetch_error(resp, credential)
        resp.raise_for_status()
        if len(resp.content) > SKILL_CONTENT_MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"Skill content exceeds maximum size of {SKILL_CONTENT_MAX_BYTES // (1024 * 1024)} MB.",
            )
    raw = resp.text
    meta, _ = parse_skill_frontmatter(raw)
    return raw, meta


def _raise_fetch_error(resp: httpx.Response, credential: SkillCredential | None) -> None:
    """Turn a failed authenticated GitHub read into an actionable 4xx.

    The point of validating at create/update time is that the operator learns
    *which* thing is wrong now, instead of finding a quarantined skill later —
    so an expired token, a token that cannot see the repository, and a wrong
    path each get their own message.  The token is never echoed.
    """
    name = credential.integration_name if credential else "unknown"
    kind = classify_failure(resp.status_code, resp.headers)
    if kind == "auth":
        raise HTTPException(
            status_code=422,
            detail=(
                f"GitHub rejected the credential from integration '{name}' "
                f"(HTTP {resp.status_code}). Re-authorize the integration, or "
                "use a token that is still valid."
            ),
        )
    if kind == "rate_limit":
        raise HTTPException(
            status_code=502,
            detail=(
                "GitHub is currently throttling requests for integration "
                f"'{name}' (HTTP {resp.status_code}). Try again shortly."
            ),
        )
    if kind == "not_found":
        raise HTTPException(
            status_code=422,
            detail=(
                "GitHub returned 404 for this file. Either the path does not "
                f"exist on the tracked branch, or the credential from '{name}' "
                "does not grant access to the repository — a private repository "
                "is indistinguishable from a missing one to a token that cannot "
                "see it. Check the path and the integration's repository access."
            ),
        )
    if kind == "transient":
        raise HTTPException(
            status_code=502,
            detail=f"GitHub returned HTTP {resp.status_code}. Try again shortly.",
        )
    raise HTTPException(
        status_code=422,
        detail=f"Failed to fetch the skill from GitHub: HTTP {resp.status_code}.",
    )
