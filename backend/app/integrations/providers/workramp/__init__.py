# SPDX-License-Identifier: Apache-2.0

"""WorkRamp (Learn:Up by Confirm): learning content, people, assignments and academies.

WorkRamp is a learning platform with two surfaces on one REST API: the
enterprise (employee) learning cloud, and Customer Academies addressed by an
``academy_id``. The provider covers the documented reads an agent needs to
tell what a programme holds and how it is used (``_tools.OPERATIONS``): the
content catalog, folders, guides, paths, resources, SCORM, challenges,
events, libraries, users, groups, assignments per content, per user and per
date range, certifications and awards, and the academy trainings, paths and
enrolments, contacts, registrations, certifications and events. Two derived
reads answer "what is built, what is live, what is used":
``get_workramp_content_summary`` (per folder or per item) and
``get_workramp_content_progress`` (one item's completions).

Writes (create or update a user, add one to a group, assign or unassign a
guide or a path, invite academy contacts to a path or a training) are named
with a write verb and ask a person on each call. The public API does not
publish or unpublish content: not offered.

Credential: an API token from the WorkRamp admin console, the region (US or
EU host) and, for the academy tools, the academy id; see ``_client.py`` for
auth, pacing and paging, ``webhooks.py`` for the events.
"""

from __future__ import annotations

from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

from ._client import (PROVIDER, REGION_HOSTS, WorkRampClient,
                      build_workramp_token, parse_workramp_token,
                      resolve_base_url, rows_of, seg, token_from_config)
from ._tools import build_operation_tools, operations
from .webhooks import EVENT_TYPES, TRIGGER_EVENTS, is_delivery, trigger_event

__all__ = [
    "EVENT_TYPES",
    "REGION_HOSTS",
    "TRIGGER_EVENTS",
    "build_tools",
    "build_workramp_token",
    "is_delivery",
    "operations",
    "parse_workramp_token",
    "resolve_base_url",
    "token_from_config",
    "trigger_event",
    "validate_connection",
]


def _is_token_refusal(err: str | None) -> bool:
    """True for the shared 401 / 403 wording of ``safe_request``, never for a timeout or a 5xx."""
    if not err:
        return False
    return f"{PROVIDER} authentication failed" in err or f"{PROVIDER} access denied" in err


async def validate_connection(token: str) -> tuple[bool, str]:
    """Test Connection: read one page of users, then the academy when one is set.

    Names the failing part (token, host, academy); never echoes the token.
    """
    creds = parse_workramp_token(token)
    if creds.missing():
        return False, f"Missing {', '.join(creds.missing())}."
    client = WorkRampClient(creds)
    resp, err = await client.request("GET", "/api/v1/users", "read the users", params={"limit": 1, "page": 1})
    if err or resp is None:
        reason = (err or "No answer").removeprefix("Error: ").strip().rstrip(".")
        if not _is_token_refusal(err):
            return False, f"{PROVIDER} did not answer on {creds.base_url}: {reason}."
        other = next(host for host in REGION_HOSTS.values() if host != creds.base_url)
        return False, (
            f"{PROVIDER} refused the API token on {creds.base_url}: {reason}. A token is valid on its "
            f"own region's host only: if the instance runs on {other}, pick that region."
        )
    message = f"{PROVIDER} is connected on {creds.base_url}"
    if not creds.academy_id:
        return True, message + " (no academy id set: the academy tools take one per call)"
    resp, err = await client.request(
        "GET",
        f"/api/v1/academies/{seg(creds.academy_id)}/trainings",
        "list the academy trainings",
        params={"page": 1, "per_page": 1},
    )
    if err or resp is None:
        reason = (err or "No answer").removeprefix("Error: ")
        return False, f"{message}, but academy {creds.academy_id} answered: {reason}"
    rows, _ = rows_of(resp.data)
    listed = "its trainings are listed" if rows else "it lists no training yet"
    return True, f"{message}; academy {creds.academy_id} is readable: {listed}"


def build_tools(token: str, executor: CallableToolExecutor, **kwargs: Any) -> list[ToolDefinition]:
    """Every WorkRamp tool for the compound ``base_url||academy_id||api_token``.

    Built whatever the credential holds; a missing token is named at call time.
    """
    return build_operation_tools(WorkRampClient(parse_workramp_token(token)), executor)
