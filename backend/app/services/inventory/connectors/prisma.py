# SPDX-License-Identifier: Apache-2.0

"""Prisma Cloud as an inventory source (#3929): the cloud resources its CSPM scans and their accounts, read-only.

One source of the ``assets`` section, read with the administrator's connected ``prisma_cloud``
integration (the compound ``api_url||access_key_id||secret_key`` its agent tools use). The read is
``GET /v2/resource/scan_info`` (Asset Explorer): every resource of the cloud accounts the key reaches,
scanned or not, with its cloud, account, region and asset type. An AWS ARN or an Azure resource ID is
kept as ``cloud_resource_id``, the key Wiz and the native cloud sources give the same resource, so a
resource both see is one row. The ``asset_groups`` section answers each cloud account the read
reaches as one group, its resources as members (the AWS account model of #3928). The mapping is
pure (no I/O) and tested on recorded answers.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead, _text,
                                                         has_credential)

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

PRISMA = "prisma_cloud"
LABEL = "Prisma Cloud"
REQUIRED_SCOPE = "an access key whose role reads the Asset Inventory"
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("cloud_platform", "subscription")
#: The clouds a read may keep, as the picker shows them -> Prisma Cloud's ``cloudType``.
CLOUD_TYPES: dict[str, str] = {"AWS": "aws", "Azure": "azure", "GCP": "gcp", "Alibaba": "alibaba_cloud", "OCI": "oci"}
FILTER_VALUES: dict[str, tuple[str, ...]] = {"cloud_platform": tuple(CLOUD_TYPES)}
#: Prisma Cloud's ``cloudType`` -> the name an account group carries.
CLOUD_NAMES: dict[str, str] = {v: k for k, v in CLOUD_TYPES.items()}
PAGE_SIZE = 10000
MAX_PAGES = 20

#: Words of Prisma Cloud's asset type (lower-cased, matched in order) -> (category, subcategory).
#: Key management comes before the registry rule: ``ecr`` is a substring of ``secret``.
TYPE_RULES: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("eks", "aks", "gke", "kubernetes"), ("container_workload", "kubernetes_cluster")),
    (("lambda", "function", "cloud run"), ("container_workload", "serverless_function")),
    (
        ("ec2 instance", "virtual machine", "compute engine instance", "vm instance", "ecs instance"),
        ("host", "virtual_machine"),
    ),
    (("load balancer", "elb"), ("network_device", "load_balancer")),
    (("bucket", "s3", "storage account", "blob", "oss"), ("cloud_resource", "storage")),
    (("rds", "sql", "database", "dynamodb", "cosmos", "redshift", "bigquery"), ("cloud_resource", "database")),
    (("kms", "key vault", "secret"), ("cloud_resource", "secrets_key_mgmt")),
    (("ecr", "container registry", "artifact registry"), ("cloud_resource", "container_registry")),
    (("iam", "role", "user", "service account", "service principal"), ("cloud_resource", "iam_principal")),
    (("sqs", "sns", "pub/sub", "service bus", "event hub"), ("cloud_resource", "messaging_queue")),
    (("vpc", "vnet", "subnet", "security group", "network", "route", "gateway"), ("cloud_resource", "networking")),
)


# ── Mapping (no I/O) ──────────────────────────────────────────────────


def _values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw in (None, ""):
        return []
    items = raw if isinstance(raw, list) else str(raw).split(",")
    return [str(v).strip() for v in items if str(v).strip()]


def asset_taxonomy(asset_type: str) -> tuple[str, str]:
    """The taxonomy of a Prisma Cloud asset type; an unknown type is a cloud resource (other)."""
    words = (asset_type or "").strip().lower()
    for needles, taxonomy in TYPE_RULES:
        if any(n in words for n in needles):
            return taxonomy
    return ("cloud_resource", "cloud_other")


def cloud_key(resource_id: str) -> str:
    """The cross-source key of a resource: an AWS ARN or an Azure resource ID (lower-cased), else empty."""
    value = (resource_id or "").strip()
    if value.startswith("arn:"):
        return value[:300]
    if value.lower().startswith("/subscriptions/"):
        return value.lower()[:300]
    return ""


def asset_row(resource: dict[str, Any]) -> dict[str, Any]:
    """A Prisma Cloud resource as an asset row (source ``prisma_cloud``); {} without an id."""
    resource_id = _text(resource.get("id"), 300)
    account_id = _text(resource.get("accountId"), 100)
    external_id = _text(resource.get("rrn"), 200) or (f"{account_id}:{resource_id}"[:200] if resource_id else "")
    if not external_id:
        return {}
    asset_type = _text(resource.get("assetType"), 80)
    category, subcategory = asset_taxonomy(asset_type)
    cloud = _text(resource.get("cloudType"), 40).lower()
    tags = [f"prisma_type:{asset_type.lower()}"] if asset_type else []
    if cloud:
        tags.append(f"cloud:{cloud}")
    if region := _text(resource.get("regionName") or resource.get("regionId"), 60):
        tags.append(f"region:{region}")
    if account := _text(resource.get("accountName"), 60) or account_id:
        tags.append(f"account:{account}")
    if resource.get("overallPassed") is False:
        tags.append("prisma:policy_failed")
    return {
        "name": (_text(resource.get("name"), 200) or resource_id or external_id)[:200],
        "category": category,
        "subcategory": subcategory,
        "source": PRISMA,
        "external_id": external_id,
        "cloud_resource_id": cloud_key(resource_id),
        "tags": list(dict.fromkeys(tags))[:50],
    }


def account_group_row(resource: dict[str, Any]) -> dict[str, Any]:
    """The cloud account of a resource as an ``asset_groups`` row (source ``prisma_cloud``); {} without an id."""
    account_id = _text(resource.get("accountId"), 100)
    if not account_id:
        return {}
    cloud = _text(resource.get("cloudType"), 40).lower()
    name = _text(resource.get("accountName"), 150) or account_id
    tags = [f"account:{account_id}"] + ([f"cloud:{cloud}"] if cloud else [])
    return {
        "name": f"{name} ({CLOUD_NAMES.get(cloud, cloud)})" if cloud else name,
        "description": "",
        "source": PRISMA,
        "external_id": f"prisma_cloud:account:{account_id}"[:200],
        "tags": tags,
    }


def kept(resource: dict[str, Any], clouds: set[str], accounts: set[str]) -> bool:
    """Whether a resource passes the picked clouds and accounts (empty: every one)."""
    if clouds and _text(resource.get("cloudType"), 40).lower() not in clouds:
        return False
    if accounts:
        names = {_text(resource.get("accountId"), 100).lower(), _text(resource.get("accountName"), 100).lower()}
        if not names & accounts:
            return False
    return True


def scan_params(filters: dict[str, Any], page_token: str = "") -> dict[str, str]:
    """The query of one Asset Explorer page: every resource, scanned or not, one cloud when one is picked."""
    params = {"scan.status": "all", "limit": str(PAGE_SIZE)}
    clouds = [CLOUD_TYPES[c] for c in _values(filters, "cloud_platform") if c in CLOUD_TYPES]
    if len(clouds) == 1:
        params["cloud.type"] = clouds[0]
    if page_token:
        params["pageToken"] = page_token
    return params


def missing_scope_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the connected integration needs {REQUIRED_SCOPE}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Prisma Cloud integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PRISMA)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), PRISMA, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether Prisma Cloud has an integration this administrator may read with (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PRISMA)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    """The cloud accounts the key reaches as asset groups, their resources as members (#3929)."""
    from app.services.inventory.connectors.groups import (
        MAX_MEMBERS_PER_GROUP, GroupRead, matches_search)

    result = GroupRead()
    resources: list[dict[str, Any]] = []
    read = await read_assets(token, {}, limit=MAX_MEMBERS_PER_GROUP, client=client, raw=resources)
    if read.error:
        result.error = read.error
        return result
    groups: dict[str, dict[str, Any]] = {}
    members: dict[str, list[str]] = {}
    for resource, row in zip(resources, read.rows, strict=False):
        group = account_group_row(resource)
        if not group or not matches_search(group["name"], filters):
            continue
        groups.setdefault(group["external_id"], group)
        members.setdefault(group["external_id"], []).append(row["external_id"])
    rows = sorted(groups.values(), key=lambda g: g["name"].casefold())
    result.total = len(rows)
    result.truncated = len(rows) > limit
    for group in rows[:limit]:
        result.rows.append(group)
        if read.truncated:
            # A cut resource read leaves the stored memberships as they are.
            result.members_unread.add(group["external_id"])
        else:
            result.members[group["external_id"]] = list(dict.fromkeys(members[group["external_id"]]))
    return result


async def read_assets(
    token: str,
    filters: dict[str, Any],
    *,
    limit: int,
    client: Any = None,
    raw: list[dict[str, Any]] | None = None,
) -> EndpointRead:
    """Every resource the key reaches (``limit`` at most); a refusal or a cut read fails it whole.

    *raw*, when given, receives the resource of each kept row, in the order of ``rows``.
    """
    from app.core.egress import egress_client
    from app.integrations.http import (TRANSIENT_RETRY_STATUSES,
                                       parse_compound_token, safe_request)
    from app.integrations.providers.prisma_cloud import (build_prisma_headers,
                                                         prisma_api_url,
                                                         request_prisma_token)

    result = EndpointRead()
    raw_url, access_key_id, secret_key = (p.strip() for p in parse_compound_token(token or "", 3, greedy_last=True))
    if not (access_key_id and secret_key):
        result.error = no_token_message()
        return result
    api = prisma_api_url(raw_url)
    clouds = {CLOUD_TYPES[c] for c in _values(filters, "cloud_platform") if c in CLOUD_TYPES}
    accounts = {a.lower() for a in _values(filters, "subscription")}
    count = 0
    try:
        jwt, login_error = await request_prisma_token(api, access_key_id, secret_key)
        if not jwt:
            result.error = f"{LABEL}: login failed ({login_error})"
            return result
        own = client is None
        http = client or egress_client(timeout=120)
        if own:
            http = await http.__aenter__()
        try:
            page_token = ""
            for _page in range(MAX_PAGES):
                resp, err = await safe_request(
                    http,
                    "get",
                    f"{api}/v2/resource/scan_info",
                    LABEL,
                    "read the asset inventory",
                    headers=build_prisma_headers(jwt),
                    params=scan_params(filters, page_token),
                    expected_statuses={401, 403},
                    retry_statuses=TRANSIENT_RETRY_STATUSES,
                )
                if resp is not None and resp.status_code in (401, 403):
                    result.error = missing_scope_message(resp.status_code)
                    return result
                if err or resp is None:
                    result.error = err or f"{PRISMA}: no answer"
                    return result
                body = resp.json()
                body = body if isinstance(body, dict) else {}
                for resource in body.get("resources") or []:
                    if not isinstance(resource, dict) or not kept(resource, clouds, accounts):
                        continue
                    row = asset_row(resource)
                    if not row:
                        continue
                    count += 1
                    if len(result.rows) < limit:
                        result.rows.append(row)
                        if raw is not None:
                            raw.append(resource)
                page_token = _text(body.get("nextPageToken"), 4000)
                if not page_token:
                    break
            else:
                result.error = f"{LABEL}: the inventory is cut at {MAX_PAGES} pages"
                return result
        finally:
            if own:
                await http.__aexit__(None, None, None)
    except Exception as exc:  # reported, never guessed
        logger.warning("Prisma Cloud inventory read failed: %s", format_exception_message(exc))
        result.error = f"{PRISMA}: {type(exc).__name__}"
        return result
    result.total = count
    result.truncated = count > len(result.rows)
    return result
