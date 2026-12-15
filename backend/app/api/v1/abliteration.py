# SPDX-License-Identifier: Apache-2.0

"""Abliteration console - the pages of an Abliteration integration (``/integrations/{id}/abliteration``).

The organization's balance, spend limit and month-to-date cost; its costs and
completion usage per day and model; its projects with their spend limits and
API keys; its policies; the models the Project API key may use, and the
platform Abliteration LLM provider the integration feeds with that key.

Who may do what:

* every route: the caller manages the integration (``helpers.can_manage``). An
  integration the caller cannot see is unknown (404); one they see and may not
  manage is a 403. Abliteration is an AI provider, so AI must be on
  (``require_ai_enabled``);
* creating and revoking API keys, setting and removing spend limits: the holder
  of the account - an admin for a company-managed integration, the owner for a
  personal one. A ``config`` grantee may replace the integration's credentials
  but not mint keys or move the organization's spend ceiling;
* feeding the platform LLM provider: an admin, from a company-managed
  integration with a Project API key (``services/abliteration_llm_provider.py``,
  the routes' logic in ``api/v1/integration_llm_feed.py``).

Abliteration's refusals come back as 424 (429 when it rate limits, 404 for an
unknown resource, 409 for a conflict) with ``detail = {code, message}``: a
fixed sentence per kind of failure, naming the Admin API key permission that
is missing on a 403 upstream. Never 401 or 502, which the web client reads as
an expired session and a backend outage.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.api.deps import get_current_user, require_admin, require_ai_enabled
from app.api.v1 import integration_llm_feed as feed_routes
from app.api.v1.helpers import (can_manage, get_user_group_ids,
                                get_user_integration)
from app.api.v1.schemas.abliteration import (ApiKey, ConsoleError, CostGroup,
                                             CostsResponse, CreatedKeyResponse,
                                             CreateKeyRequest, KeysResponse,
                                             Model, ModelsResponse,
                                             OverviewResponse,
                                             PoliciesResponse, Policy, Project,
                                             ProjectsResponse, SpendLimit,
                                             SpendLimitRequest, UsageResponse)
from app.api.v1.schemas.integration_llm_feed import (LinkProviderRequest,
                                                     ProviderModelsRequest)
from app.api.v1.schemas.settings import LLMProviderResponse
from app.core.database import get_db
from app.core.egress import EgressRoute, egress_route
from app.integrations.providers import abliteration as client
from app.models.integration import Integration
from app.models.user import User
from app.services.abliteration_llm_provider import FEED
from app.services.audit import log_audit
from app.services.vault import reveal_field, reveal_json_field
from fastapi import (APIRouter, Depends, HTTPException, Query, Request,
                     Response, status)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter()

_NOT_FOUND = "Integration not found"
_DAYS = Query(30, ge=1, le=client.MAX_DAYS)

_STATUS_BY_KIND = {
    "not_found": status.HTTP_404_NOT_FOUND,
    "conflict": status.HTTP_409_CONFLICT,
    "rate_limited": status.HTTP_429_TOO_MANY_REQUESTS,
}


def _upstream_failure(exc: client.AbliterationError) -> HTTPException:
    logger.info("Abliteration console: %s (%s)", exc.kind, exc.detail[:300])
    return HTTPException(
        status_code=_STATUS_BY_KIND.get(exc.kind, status.HTTP_424_FAILED_DEPENDENCY),
        detail={"code": f"abliteration_{exc.kind}", "message": exc.public_message},
    )


def _console_error(exc: client.AbliterationError) -> ConsoleError:
    logger.info("Abliteration console: %s (%s)", exc.kind, exc.detail[:300])
    return ConsoleError(code=f"abliteration_{exc.kind}", message=exc.public_message)


async def _load(db: AsyncSession, user: User, integration_id: str) -> Integration:
    """The Abliteration integration ``integration_id``, for a caller who manages it."""
    group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, group_ids, is_admin=user.is_admin)
    if integration.provider != client.PROVIDER:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    if not can_manage(user, integration, group_ids):
        raise HTTPException(
            status_code=403,
            detail="Only the people who manage this integration can open its Abliteration console.",
        )
    return integration


async def _route(db: AsyncSession, integration: Integration) -> EgressRoute | None:
    """The integration's relay route (``None``: direct): every call carries the account's credentials,
    so it leaves the way the integration's own calls do."""
    from app.services.relays import integration_egress_route

    return await integration_egress_route(db, integration)


def _is_account_holder(user: User, integration: Integration) -> bool:
    if integration.is_company_managed:
        return user.is_admin
    return user.is_admin or integration.user_id == user.id


def _require_account_holder(user: User, integration: Integration) -> None:
    if not _is_account_holder(user, integration):
        raise HTTPException(
            status_code=403,
            detail=(
                "Only the holder of this Abliteration account can change its keys and spend limits: "
                "an admin for a company-managed integration, its owner otherwise."
            ),
        )


async def _admin_key(integration: Integration) -> str:
    key = ((await reveal_field(integration, "api_key_enc")) or "").strip()
    if not key:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "abliteration_admin_key_missing",
                "message": "This integration has no Admin API key. Add one in the Configuration tab.",
            },
        )
    return key


async def _project_key(integration: Integration) -> str | None:
    """The Project API key of *integration*'s extra config, a vault reference resolved."""
    try:
        extra = await reveal_json_field(integration, "extra_config_enc") if integration.extra_config_enc else None
    except Exception:
        logger.warning("Abliteration integration %s: extra config unreadable", integration.id)
        return None
    value = extra.get(client.PROJECT_KEY_FIELD) if isinstance(extra, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _project_id(project_id: str) -> str:
    if not client.is_valid_resource_id(project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    return project_id


async def _audit(
    db: AsyncSession, *, user: User, integration: Integration, request: Request, summary: str, details: dict
) -> None:
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=summary,
        details={"provider": client.PROVIDER, **details},
        request=request,
    )


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


@router.get("/{integration_id}/abliteration/overview", response_model=OverviewResponse)
async def get_overview(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> OverviewResponse:
    """The organization, its balance, spend limit and month-to-date cost, and the Project API key's credits."""
    integration = await _load(db, user, integration_id)
    admin_key = await _admin_key(integration)
    project_key = await _project_key(integration)

    async def _month_to_date() -> float:
        cost_days, _ = await client.get_costs(admin_key, start_time=client.month_start())
        return round(float(sum(r["amount_usd"] for b in cost_days for r in b["results"])), 6)

    async def _credits() -> dict[str, Any] | None:
        return await client.get_credits(project_key) if project_key else None

    async def _no_limit_is_none() -> dict[str, Any] | None:
        return await client.get_spend_limit(admin_key)

    with egress_route(await _route(db, integration)):
        results = await asyncio.gather(
            client.get_organization(admin_key),
            client.get_balance(admin_key),
            _no_limit_is_none(),
            _month_to_date(),
            _credits(),
            return_exceptions=True,
        )
    parts: dict[str, Any] = {}
    for result, field in zip(
        results, ("organization", "balance", "spend_limit", "month_to_date_usd", "credits"), strict=True
    ):
        error_field = f"{field.removesuffix('_usd')}_error"
        if isinstance(result, client.AbliterationError):
            parts[error_field] = _console_error(result)
        elif isinstance(result, BaseException):
            raise result
        elif result is not None:
            parts[field] = result
    return OverviewResponse(
        **parts,
        **(await feed_routes.feed_status(db, FEED, integration, user)).model_dump(),
        has_project_key=project_key is not None,
        can_manage_account=_is_account_holder(user, integration),
    )


@router.get("/{integration_id}/abliteration/costs", response_model=CostsResponse)
async def get_costs(
    integration_id: str,
    days: int = _DAYS,
    group_by: CostGroup = Query("total"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> CostsResponse:
    """Cost per day over the last ``days``, in total or per project or line item (billing:read)."""
    integration = await _load(db, user, integration_id)
    admin_key = await _admin_key(integration)
    start, day_list = client.window(days)
    try:
        with egress_route(await _route(db, integration)):
            cost_days, truncated = await client.get_costs(admin_key, start_time=start, group_by=group_by)
            names: dict[str, str] = {}
            if group_by == "project":
                try:
                    projects, _ = await client.list_projects(admin_key, include_archived=True)
                    names = {p["id"]: p["name"] or p["id"] for p in projects}
                except client.AbliterationError:
                    names = {}  # Without projects:read, a project is named by its id.
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    summary = client.cost_series(day_list, cost_days, group_by, names)
    return CostsResponse(days=len(day_list), group_by=group_by, truncated=truncated, **summary)


@router.get("/{integration_id}/abliteration/usage", response_model=UsageResponse)
async def get_usage(
    integration_id: str,
    days: int = _DAYS,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> UsageResponse:
    """Completion usage per model and per day over the last ``days`` (billing:read)."""
    integration = await _load(db, user, integration_id)
    admin_key = await _admin_key(integration)
    start, day_list = client.window(days)
    try:
        with egress_route(await _route(db, integration)):
            usage_days, truncated = await client.get_usage(admin_key, start_time=start, by_model=True)
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    summary = client.usage_summary(usage_days)
    return UsageResponse(
        days=len(day_list),
        truncated=truncated,
        daily=client.usage_series(day_list, usage_days, "tokens")["series"],
        **{k: v for k, v in summary.items() if k not in ("columns", "items")},
    )


async def _set_limit(
    integration_id: str, project_id: str | None, body: SpendLimitRequest, request: Request, user: User, db: AsyncSession
) -> SpendLimit:
    integration = await _load(db, user, integration_id)
    _require_account_holder(user, integration)
    admin_key = await _admin_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            limit = await client.set_spend_limit(
                admin_key, body.amount_usd, alert_threshold_percent=body.alert_threshold_percent, project_id=project_id
            )
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    where = f"project {project_id}" if project_id else "the organization"
    await _audit(
        db, user=user, integration=integration, request=request,
        summary=f"Set the Abliteration monthly spend limit of {where} to {limit['amount_usd']} USD from integration '{integration.name}'",
        details={"project_id": project_id, "amount_usd": limit["amount_usd"], "alert_threshold_percent": limit["alert_threshold_percent"]},
    )  # fmt: skip
    await db.commit()
    return SpendLimit(**limit)


async def _delete_limit(
    integration_id: str, project_id: str | None, request: Request, user: User, db: AsyncSession
) -> Response:
    integration = await _load(db, user, integration_id)
    _require_account_holder(user, integration)
    admin_key = await _admin_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            await client.delete_spend_limit(admin_key, project_id)
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    where = f"project {project_id}" if project_id else "the organization"
    await _audit(
        db, user=user, integration=integration, request=request,
        summary=f"Removed the Abliteration monthly spend limit of {where} from integration '{integration.name}'",
        details={"project_id": project_id},
    )  # fmt: skip
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/{integration_id}/abliteration/spend-limit", response_model=SpendLimit)
async def set_organization_spend_limit(
    integration_id: str,
    body: SpendLimitRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> SpendLimit:
    """Set the organization's monthly spend limit (spend_limits:write, the account holder)."""
    return await _set_limit(integration_id, None, body, request, user, db)


@router.delete("/{integration_id}/abliteration/spend-limit", status_code=status.HTTP_204_NO_CONTENT)
async def delete_organization_spend_limit(
    integration_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> Response:
    return await _delete_limit(integration_id, None, request, user, db)


# ---------------------------------------------------------------------------
# Projects and their API keys
# ---------------------------------------------------------------------------


@router.get("/{integration_id}/abliteration/projects", response_model=ProjectsResponse)
async def list_projects(
    integration_id: str,
    days: int = _DAYS,
    include_archived: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> ProjectsResponse:
    """The projects (projects:read), each with its spend limit and its cost over the last ``days`` when the key
    may read them."""
    integration = await _load(db, user, integration_id)
    admin_key = await _admin_key(integration)
    start, day_list = client.window(days)
    try:
        with egress_route(await _route(db, integration)):
            projects, truncated = await client.list_projects(admin_key, include_archived=include_archived)
            limits, costs = await asyncio.gather(
                client.project_spend_limits(admin_key, [p["id"] for p in projects]),
                client.get_costs(admin_key, start_time=start, group_by="project"),
                return_exceptions=True,
            )
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    extra: dict[str, Any] = {}
    for result, field in ((limits, "limits_error"), (costs, "costs_error")):
        if isinstance(result, client.AbliterationError):
            extra[field] = _console_error(result)
        elif isinstance(result, BaseException):
            raise result
    spent: dict[str, float] = {}
    if not isinstance(costs, BaseException):
        for bucket in costs[0]:
            for result in bucket["results"]:
                if result["project_id"]:
                    spent[result["project_id"]] = spent.get(result["project_id"], 0.0) + result["amount_usd"]
    limit_by_id = limits if isinstance(limits, dict) else {}
    return ProjectsResponse(
        days=len(day_list),
        truncated=truncated,
        projects=[
            Project(**{**p, "spend_limit": limit_by_id.get(p["id"]), "cost_usd": round(spent.get(p["id"], 0.0), 6)})
            for p in projects
        ],
        **extra,
    )


@router.put("/{integration_id}/abliteration/projects/{project_id}/spend-limit", response_model=SpendLimit)
async def set_project_spend_limit(
    integration_id: str,
    project_id: str,
    body: SpendLimitRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> SpendLimit:
    return await _set_limit(integration_id, _project_id(project_id), body, request, user, db)


@router.delete(
    "/{integration_id}/abliteration/projects/{project_id}/spend-limit", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_project_spend_limit(
    integration_id: str,
    project_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> Response:
    return await _delete_limit(integration_id, _project_id(project_id), request, user, db)


@router.get("/{integration_id}/abliteration/projects/{project_id}/keys", response_model=KeysResponse)
async def list_project_keys(
    integration_id: str,
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> KeysResponse:
    integration = await _load(db, user, integration_id)
    admin_key = await _admin_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            keys, truncated = await client.list_project_keys(admin_key, _project_id(project_id))
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    return KeysResponse(keys=[ApiKey(**k) for k in keys], truncated=truncated)


@router.post(
    "/{integration_id}/abliteration/projects/{project_id}/keys",
    response_model=CreatedKeyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_project_key(
    integration_id: str,
    project_id: str,
    body: CreateKeyRequest,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> CreatedKeyResponse:
    """Create a Project API key. Its secret is in this answer only."""
    integration = await _load(db, user, integration_id)
    _require_account_holder(user, integration)
    admin_key = await _admin_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            created = await client.create_project_key(
                admin_key, _project_id(project_id), name=body.name, expires_at=body.expires_at
            )
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    secret = created.pop("value")
    await _audit(
        db, user=user, integration=integration, request=request,
        summary=f"Created Abliteration API key '{created['name']}' in project {project_id} from integration '{integration.name}'",
        details={"project_id": project_id, "key_id": created["id"], "expires_at": created["expires_at"]},
    )  # fmt: skip
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return CreatedKeyResponse(key=ApiKey(**created), secret=secret)


@router.delete(
    "/{integration_id}/abliteration/projects/{project_id}/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def revoke_project_key(
    integration_id: str,
    project_id: str,
    key_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> Response:
    """Revoke a Project API key: every client using it stops at once."""
    if not client.is_valid_resource_id(key_id):
        raise HTTPException(status_code=404, detail="API key not found")
    integration = await _load(db, user, integration_id)
    _require_account_holder(user, integration)
    admin_key = await _admin_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            await client.revoke_project_key(admin_key, _project_id(project_id), key_id)
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    await _audit(
        db, user=user, integration=integration, request=request,
        summary=f"Revoked Abliteration API key {key_id} of project {project_id} from integration '{integration.name}'",
        details={"project_id": project_id, "key_id": key_id},
    )  # fmt: skip
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Policies and models
# ---------------------------------------------------------------------------


@router.get("/{integration_id}/abliteration/policies", response_model=PoliciesResponse)
async def list_policies(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> PoliciesResponse:
    """The organization's policies and their state (policies:read). Editing them stays in the Abliteration Console."""
    integration = await _load(db, user, integration_id)
    admin_key = await _admin_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            policies, truncated = await client.list_policies(admin_key)
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    return PoliciesResponse(policies=[Policy(**p) for p in policies], truncated=truncated)


@router.get("/{integration_id}/abliteration/models", response_model=ModelsResponse)
async def list_models(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> ModelsResponse:
    """The models the Project API key's project may use, with their prices and context windows."""
    integration = await _load(db, user, integration_id)
    project_key = await _project_key(integration)
    if project_key is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "abliteration_project_key_required", "message": client.PROJECT_KEY_REQUIRED_MESSAGE},
        )
    try:
        with egress_route(await _route(db, integration)):
            models = await client.list_models(project_key)
    except client.AbliterationError as exc:
        raise _upstream_failure(exc) from exc
    return ModelsResponse(models=[Model(**m) for m in models])


# ---------------------------------------------------------------------------
# Platform LLM provider (admin, company-managed integration with a Project API key)
# ---------------------------------------------------------------------------


def _catalog(db: AsyncSession, integration: Integration) -> feed_routes.CatalogLoader:
    """The models the Project API key's project may use, read on the integration's route."""

    async def load() -> feed_routes.Catalog:
        project_key = await _project_key(integration)
        if project_key is None:
            raise HTTPException(
                status_code=409,
                detail={"code": "abliteration_project_key_required", "message": client.PROJECT_KEY_REQUIRED_MESSAGE},
            )
        try:
            with egress_route(await _route(db, integration)):
                models = await client.list_models(project_key)
        except client.AbliterationError as exc:
            raise _upstream_failure(exc) from exc
        return {m["id"]: {"context_length": m["context_length"]} for m in models if m["available"]}

    return load


@router.post(
    "/{integration_id}/abliteration/llm-provider",
    response_model=LLMProviderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_provider(
    integration_id: str,
    body: LinkProviderRequest,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> LLMProviderResponse:
    """Create the platform Abliteration provider from this integration's Project API key, or adopt one."""
    integration = await _load(db, user, integration_id)
    return await feed_routes.link(
        db, FEED, integration=integration, body=body, catalog=_catalog(db, integration), user=user, request=request
    )


@router.put(
    "/{integration_id}/abliteration/llm-provider/{config_id}/models",
    response_model=LLMProviderResponse,
)
async def update_provider_models(
    integration_id: str,
    config_id: str,
    body: ProviderModelsRequest,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> LLMProviderResponse:
    """The models the platform provider fed by this integration offers."""
    integration = await _load(db, user, integration_id)
    return await feed_routes.update_models(
        db, FEED, integration=integration, config_id=config_id, body=body,
        catalog=_catalog(db, integration), user=user, request=request,
    )  # fmt: skip


@router.delete(
    "/{integration_id}/abliteration/llm-provider/{config_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unlink_provider(
    integration_id: str,
    config_id: str,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> Response:
    """Stop feeding the provider from this integration; it keeps its key and models."""
    integration = await _load(db, user, integration_id)
    await feed_routes.unlink(db, integration=integration, config_id=config_id, user=user, request=request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
