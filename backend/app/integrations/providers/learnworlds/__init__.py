# SPDX-License-Identifier: Apache-2.0

"""LearnWorlds: an online school's courses, users, enrolments, progress and sales.

LearnWorlds is an LMS that hosts and sells online courses. The provider reads
the school through the LearnWorlds API v2: courses (with their sections),
bundles and subscription plans, users and their tags, enrolments per user and
per course, progress and completion, certificates, payments, and course
analytics, plus ``get_learnworlds_course_summary`` which answers "what shipped
and what is used" in one call. Writes (users, tags, enrolments) are declared
writes, gated like every integration write.

Credential: the school URL, the API client id and either the client secret
(a bearer is minted with the client credentials grant) or an access token the
admin generated; see ``_client.py`` for auth, pacing, paging and dates.
"""

from __future__ import annotations

from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

from ._client import (CREDENTIAL_TYPES, PROVIDER, LearnWorldsClient,
                      build_learnworlds_token, is_forbidden, is_not_found,
                      normalize_school_url, parse_learnworlds_token,
                      token_from_config)
from ._tools import build_tools as _build_tools

__all__ = [
    "CREDENTIAL_TYPES",
    "build_learnworlds_token",
    "build_tools",
    "normalize_school_url",
    "parse_learnworlds_token",
    "token_from_config",
    "validate_connection",
]


async def validate_connection(token: str) -> tuple[bool, str]:
    """Test Connection: sign in, then read one user and count the courses.

    The failing part is named: the school URL, the client id, the secret or
    access token, or the plan (a school without API access answers 403).
    Never echoes a secret.
    """
    creds = parse_learnworlds_token(token)
    missing = creds.missing()
    if missing:
        hint = " (an https address such as https://academy.example.com)" if "school URL" in missing else ""
        return False, f"Missing {', '.join(missing)}{hint}."
    client = LearnWorldsClient(creds)
    data, err = await client.request("GET", "/courses", "list the courses", params={"page": 1})
    if err:
        message = err.removeprefix("Error: ")
        if is_not_found(message):
            return False, f"No LearnWorlds API at {creds.school_url}: check the school URL. ({message})"
        if is_forbidden(message):
            return False, f"{message} The school's plan may not include API access (Learning Center or above)."
        # A raw API answer naming client_id gets the hint; the mint refusal already names it.
        if "client_id" in message and "client ID" not in message:
            return False, f"{message} Check the client ID."
        return False, message
    meta = data.get("meta") if isinstance(data, dict) else None
    total = meta.get("totalItems") if isinstance(meta, dict) else None
    count = f"{total} course(s)" if isinstance(total, int) else "the course list reads"
    mode = "access token" if creds.credential_type == "access_token" else "client credentials"
    return True, f"{PROVIDER} school {creds.school_url} ({mode}): {count}"


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Every LearnWorlds tool for the compound ``school_url||client_id||credential_type||secret``.

    The tools are built whatever the credential holds; a missing part is
    named at call time, so a half-configured integration says what to fix.
    """
    return _build_tools(LearnWorldsClient(parse_learnworlds_token(token)), executor)
