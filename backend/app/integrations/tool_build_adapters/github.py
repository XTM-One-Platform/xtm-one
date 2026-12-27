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

"""What GitHub's tools take."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.core.security import decrypt_json
from app.core.utils import format_exception_message
from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter

if TYPE_CHECKING:
    from app.models.integration import Integration

logger = logging.getLogger(__name__)


def _installations(integ: Integration) -> dict[str, list[str]]:
    """Return non-secret GitHub account/install metadata for binding logs."""
    if not integ.extra_config_enc:
        return {}

    try:
        extra = decrypt_json(integ.extra_config_enc)
        if not isinstance(extra, dict):
            return {}
        installs = extra.get("installations", [])
        if not installs and extra.get("installation_id"):
            installs = [{"id": extra.get("installation_id")}]

        if not isinstance(installs, list):
            return {}

        install_ids: list[str] = []
        account_logins: list[str] = []
        account_types: list[str] = []

        for inst in installs:
            if not isinstance(inst, dict):
                continue
            install_id = str(inst.get("id", "")).strip()
            account_login = str(inst.get("account_login", "")).strip()
            account_type = str(inst.get("account_type", "")).strip()
            if install_id:
                install_ids.append(install_id)
            if account_login:
                account_logins.append(account_login)
            if account_type:
                account_types.append(account_type)

        return {
            "github_installation_ids": sorted(set(install_ids)),
            "github_account_logins": sorted(set(account_logins)),
            "github_account_types": sorted(set(account_types)),
        }
    except Exception as exc:
        # Non-critical (metadata for logs only) but should never silently
        # vanish — without this log, broken GitHub installation rows
        # produce empty audit fields with no visible cause.
        logger.warning(
            "Failed to extract GitHub installation metadata for integration %s: %s",
            integ.id,
            format_exception_message(exc),
            exc_info=True,
        )
        return {}


def _make_github_self_action_recorder(
    integration_id: str,
) -> Callable[[str, int], Awaitable[None]]:
    """Create a self-action recorder bound to a specific GitHub integration.

    Passed to the GitHub tool builder so its write tools can flag the
    ``(integration, repo, issue/PR number)`` they just mutated. The webhook
    receiver then drops the resulting echo event for assignments that opted into
    ``ignore_self_triggered_events``. See ``services/github_echo.py``.
    """

    async def _record(repo: str, number: int) -> None:
        from app.services.github_echo import record_self_action

        await record_self_action(integration_id, repo, number)

    return _record


def _make_record_pull_request_fn(
    context: dict[str, Any],
) -> Callable[..., Awaitable[str]] | None:
    """The ``record_pull_request`` callback a code host's create-PR tool gets.

    Bound to the agent and the person the run acts for: the pull request is
    named on the work item under the item's own write rules, as the agent's
    ``update_work_item`` would. ``None`` without an agent (no work item to
    write as), so the tool then offers no ``work_item_id``.
    """
    agent_id = context.get("agent_id")
    if not agent_id:
        return None
    user_id = context.get("user_id") or None

    async def _record(
        work_item_id: str,
        repo: str,
        number: int,
        head_branch: str | None = None,
        head_sha: str | None = None,
        url: str | None = None,
        draft: bool | None = None,
    ) -> str:
        from app.core.database import async_session
        from app.models.agent import Agent
        from app.services.company_managed_writes import (
            CompanyManagedWriteRefusedError,
            agent_writer,
        )
        from app.services.work_item import get_work_item
        from app.services.work_item_preflight import work_item_write_refusal
        from app.services.work_item_pull_requests import record_pull_request

        try:
            # A cancelled item takes no pull request: the run is told to stop (#11554).
            refusal = work_item_write_refusal(await get_work_item(work_item_id, user_id=user_id))
            if refusal:
                return f"Not named on the work item: {refusal}"
            async with async_session() as db:
                agent = await db.get(Agent, uuid.UUID(str(agent_id)))
            writer = agent_writer(
                is_company_managed=bool(agent and agent.is_company_managed),
                agent_id=uuid.UUID(str(agent_id)),
            )
            item = await record_pull_request(
                work_item_id,
                user_id=user_id,
                writer=writer,
                repo=repo,
                number=number,
                head_branch=head_branch,
                head_sha=head_sha,
                url=url,
                draft=draft,
            )
        except (ValueError, CompanyManagedWriteRefusedError) as exc:
            return f"Not named on work item {work_item_id}: {exc}"
        except Exception as exc:
            logger.warning(
                "Could not name %s#%s on work item %s: %s",
                repo,
                number,
                work_item_id,
                format_exception_message(exc),
            )
            return f"Not named on work item {work_item_id}: it could not be updated"
        if item is None:
            return f"Not named on work item {work_item_id}: not found or not writable"
        return (
            f"Named on work item {work_item_id}: it is dispatched to its owner again "
            "when this PR's CI completes; the items blocked on it wait for this PR's "
            "deployment when the platform observes this repository's deployments"
        )

    return _record


def _make_work_item_write_check_fn(context: dict[str, Any]) -> Callable[[str], Awaitable[str | None]] | None:
    """The ``check_work_item`` callback create_github_pr calls before it writes (#11554).

    Answers the refusal text for a cancelled work item, ``None`` to go ahead
    (an open, done or unreadable item: a failed read never blocks). ``None``
    without an agent, like :func:`_make_record_pull_request_fn`.
    """
    if not context.get("agent_id"):
        return None
    user_id = context.get("user_id") or None

    async def _check(work_item_id: str) -> str | None:
        from app.services.work_item import get_work_item
        from app.services.work_item_preflight import work_item_write_refusal

        try:
            return work_item_write_refusal(await get_work_item(work_item_id, user_id=user_id))
        except Exception as exc:
            logger.warning(
                "Could not read work item %s before a write: %s", work_item_id, format_exception_message(exc)
            )
            return None

    return _check


def _make_park_full_ci_fn(context: dict[str, Any]) -> Callable[..., Awaitable[bool]] | None:
    """The ``park_full_ci`` callback merge_github_pr gets (#12069).

    Bound to the person the run acts for: their credential runs the parked
    pull request's full CI again at its base's green. ``None`` without one.
    """
    user_id = str(context.get("user_id") or "").strip()
    if not user_id:
        return None

    async def _park(repo: str, base: str, workflow: str, number: int, head_sha: str) -> bool:
        from app.services.full_ci_parking import park

        return await park("github", repo, base, workflow, number, head_sha, user_id)

    return _park


def _make_branch_lease_check_fn(context: dict[str, Any]) -> Callable[[str, str], Awaitable[str | None]] | None:
    """The ``check_branch_lease`` callback the GitHub branch-moving tools get.

    Bound to the calling run (``context["run_id"]``) and its person: a branch
    another LIVE run leases (``hold="take"``) answers the refusal text, so the
    write stands down. ``None`` outside a run: there is no holder to compare.
    """
    run_id = str(context.get("run_id") or "").strip()
    if not run_id:
        return None
    user_id = context.get("user_id") or None

    async def _check(repo: str, branch: str) -> str | None:
        from app.services.shared_state_pull_requests import branch_lease_refusal, live_branch_lease

        lease = await live_branch_lease(repo, branch, user_id=user_id, run_id=run_id)
        return branch_lease_refusal(repo, branch, lease) if lease else None

    return _check


def _make_record_push_fn(
    context: dict[str, Any],
    record: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]] | None:
    """The ``record_push`` callback the GitHub commit tools get (#9819).

    Names the open pull request a commit was pushed to on the work item the
    run was dispatched for (``context["work_item_id"]``, written by the
    assignment engine from the dispatcher's own record), so the run's end parks
    the item on that pull request instead of releasing it with nothing to wait
    for. ``None`` without a dispatched item.
    """
    work_item_id = str(context.get("work_item_id") or "").strip()
    if record is None or not work_item_id:
        return None

    async def _record_push(
        repo: str,
        number: int,
        head_branch: str | None = None,
        head_sha: str | None = None,
        url: str | None = None,
        draft: bool | None = None,
    ) -> str:
        return await record(work_item_id, repo, number, head_branch, head_sha, url, draft)

    return _record_push


async def _options(build: ToolBuild) -> dict[str, Any]:
    from app.integrations.providers.github.scope import repo_scope_from_bindings

    options: dict[str, Any] = {
        # Each mutated issue or PR leaves a short-lived marker, so an assignment with
        # ``ignore_self_triggered_events`` drops the webhook echo of its own writes.
        "self_action_recorder": _make_github_self_action_recorder(build.integration_id),
    }
    record_pull_request = _make_record_pull_request_fn(build.context)
    if record_pull_request is not None:
        options["record_pull_request"] = record_pull_request
    callbacks = {
        # No pull request is opened for a cancelled work item (#11554).
        "check_work_item": _make_work_item_write_check_fn(build.context) if record_pull_request is not None else None,
        "record_push": _make_record_push_fn(build.context, record_pull_request),
        "park_full_ci": _make_park_full_ci_fn(build.context),
        "check_branch_lease": _make_branch_lease_check_fn(build.context),
        # An enforced repository Scope(s) is a hard boundary on the tools.
        "repo_scope": repo_scope_from_bindings(build.element_scope),
    }
    options.update({name: value for name, value in callbacks.items() if value is not None})
    return options


ADAPTER = ToolBuildAdapter(
    builder_options=_options,
    log_field_names=("github_installation_ids", "github_account_logins", "github_account_types"),
    log_fields=_installations,
)
