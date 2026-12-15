# SPDX-License-Identifier: Apache-2.0

"""AWS as a scheduled inventory source (#3928, slice 1a): native cloud resources and the account group.

Read with the administrator's connected AWS integration (the agent integration of
``app.integrations.providers.aws_security``: region, access key id and secret, SigV4),
read-only, over the services' own APIs:

- EC2 ``DescribeInstances`` (virtual machines), RDS ``DescribeDBInstances`` (databases,
  their engine and version as software), Elastic Load Balancing v2 ``DescribeLoadBalancers``,
  Lambda ``ListFunctions`` (their runtime as software), EKS ``ListClusters`` and S3
  ``ListBuckets``, in each region the source names (the integration's region by default);
- ``asset_groups``: the AWS account the credential belongs to (STS ``GetCallerIdentity``),
  every resource read as its member (the #1556 model).

Each row carries ``cloud_resource_id`` = the resource ARN, the strong identity key Wiz
(#3925) writes bare (its ``providerUniqueId``) for the same resource, so one instance read from AWS and from Wiz merges into
one asset. AWS is registered as a ``cspm`` source. The mapping is pure (no I/O) and tested
on recorded API answers.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

import defusedxml.ElementTree as DefusedET  # type: ignore[import-untyped]
from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead,
                                                         _hostname_and_fqdn,
                                                         _text, has_credential,
                                                         os_family)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

AWS = "aws"
#: The agent integration the source reads with.
PROVIDER = "aws_security"
LABEL = "AWS"
#: What the access key needs, named in the error when AWS refuses.
REQUIRED_PERMISSIONS = (
    "the read-only actions ec2:DescribeInstances, rds:DescribeDBInstances, elasticloadbalancing:DescribeLoadBalancers,"
    " lambda:ListFunctions, eks:ListClusters and s3:ListAllMyBuckets"
)
#: The resource types read as assets -> (category, subcategory) of the asset taxonomy.
RESOURCE_TAXONOMY: dict[str, tuple[str, str]] = {
    "instance": ("host", "virtual_machine"),
    "database": ("cloud_resource", "database"),
    "load_balancer": ("network_device", "load_balancer"),
    "function": ("container_workload", "serverless_function"),
    "kubernetes_cluster": ("container_workload", "kubernetes_cluster"),
    "bucket": ("cloud_resource", "storage"),
}
#: The filters of the assets section, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("resource_type", "regions")
GROUP_FILTERS: tuple[str, ...] = ("search",)
#: The fixed values of those filters.
FILTER_VALUES: dict[str, tuple[str, ...]] = {"resource_type": tuple(RESOURCE_TAXONOMY)}
#: Regions read in one run at most, and pages read per API call at most.
MAX_REGIONS = 20
_MAX_PAGES = 200
#: Members of the account group at most.
MAX_MEMBERS_PER_GROUP = 20000

_EC2_VERSION = "2016-11-15"
_RDS_VERSION = "2014-10-31"
_ELB_VERSION = "2015-12-01"
#: The REST-JSON services read here; every other one answers XML.
_JSON_SERVICES = frozenset({"lambda", "eks"})

#: One signed AWS call: (service, method, region, path, query, form) -> (body bytes, error).
Caller = Callable[[str, str, str, str, dict[str, Any] | None, dict[str, str] | None], Awaitable[tuple[bytes, str]]]

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def _values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw in (None, ""):
        return []
    items = raw if isinstance(raw, list) else str(raw).split(",")
    return [str(v).strip() for v in items if str(v).strip()]


def resource_types(filters: dict[str, Any]) -> list[str]:
    """The resource types a read covers: the picked ones, every type by default."""
    picked = [t.lower() for t in _values(filters, "resource_type") if t.lower() in RESOURCE_TAXONOMY]
    return picked or list(RESOURCE_TAXONOMY)


def regions(filters: dict[str, Any], default_region: str) -> list[str]:
    """The regions a read covers: the picked ones, else the integration's own region."""
    picked = [r.lower() for r in _values(filters, "regions")]
    return list(dict.fromkeys(picked or [default_region or "us-east-1"]))[:MAX_REGIONS]


def _tag_list(tags: dict[str, str]) -> list[str]:
    return [f"{_text(k, 60)}:{_text(v, 60)}" if _text(v, 60) else _text(k, 60) for k, v in tags.items() if k]


def _base_row(
    kind: str, arn: str, name: str, *, region: str, account: str, tags: dict[str, str] | None = None
) -> dict[str, Any]:
    category, subcategory = RESOURCE_TAXONOMY[kind]
    labels = [f"aws:{kind}", "cloud:aws"]
    if region:
        labels.append(f"region:{region}")
    if account:
        labels.append(f"account:{account}")
    labels.extend(_tag_list(tags or {}))
    return {
        "name": _text(name, 200) or arn,
        "category": category,
        "subcategory": subcategory,
        "tags": list(dict.fromkeys(t for t in labels if t))[:50],
        "source": AWS,
        "external_id": _text(arn, 200),
        "cloud_resource_id": _text(arn, 300),
    }


def _environment(tags: dict[str, str]) -> str:
    for key in ("environment", "env", "Environment", "Env"):
        value = str(tags.get(key) or "").strip().lower()
        if value in ("production", "prod"):
            return "production"
        if value in ("staging", "stage", "preprod"):
            return "staging"
        if value in ("development", "dev"):
            return "development"
        if value == "test":
            return "test"
    return ""


def instance_row(item: dict[str, Any], *, region: str, account: str) -> dict[str, Any]:
    """An EC2 instance (as :func:`parse_instances` reads it) as an ``assets`` row, or {} without id."""
    instance_id = _text(item.get("instanceId"), 40)
    if not instance_id:
        return {}
    owner = _text(item.get("ownerId"), 20) or account
    arn = f"arn:aws:ec2:{region}:{owner}:instance/{instance_id}"
    tags: dict[str, str] = item.get("tags") or {}
    row = _base_row("instance", arn, tags.get("Name") or instance_id, region=region, account=owner, tags=tags)
    public_ip, private_ip = _text(item.get("ipAddress"), 64), _text(item.get("privateIpAddress"), 64)
    _hostname, fqdn = _hostname_and_fqdn(_text(item.get("dnsName"), 255))
    state = _text(item.get("state"), 30).lower()
    platform = _text(item.get("platformDetails") or item.get("platform"), 80)
    row.update(
        fqdn=fqdn,
        ip=[ip for ip in (private_ip, public_ip) if ip],
        internet_facing="yes" if public_ip else "no",
        environment=_environment(tags),
        os_family=os_family("Windows" if platform.lower().startswith("windows") else platform.split("/")[0])
        if platform
        else "",
        status="active" if state == "running" else ("inactive" if state in ("stopped", "stopping") else ""),
    )
    return row


def database_row(db: dict[str, Any], *, region: str, account: str) -> dict[str, Any]:
    """An RDS DB instance as an ``assets`` row, or {} without ARN."""
    arn = _text(db.get("DBInstanceArn"), 300)
    if not arn:
        return {}
    row = _base_row("database", arn, db.get("DBInstanceIdentifier") or arn, region=region, account=account)
    public = str(db.get("PubliclyAccessible") or "").lower()
    row.update(
        fqdn=_text(db.get("Address"), 255),
        internet_facing="yes" if public == "true" else ("no" if public == "false" else "unknown"),
    )
    return row


def database_software(db: dict[str, Any]) -> list[dict[str, Any]]:
    engine = _text(db.get("Engine"), 100)
    if not engine:
        return []
    return [{"vendor": "", "product": engine, "version": _text(db.get("EngineVersion"), 100) or "unknown"}]


def load_balancer_row(lb: dict[str, Any], *, region: str, account: str) -> dict[str, Any]:
    """An Elastic Load Balancing v2 load balancer as an ``assets`` row, or {} without ARN."""
    arn = _text(lb.get("LoadBalancerArn"), 300)
    if not arn:
        return {}
    row = _base_row("load_balancer", arn, lb.get("LoadBalancerName") or arn, region=region, account=account)
    scheme = str(lb.get("Scheme") or "").lower()
    row.update(
        fqdn=_text(lb.get("DNSName"), 255).lower(),
        internet_facing="yes" if scheme == "internet-facing" else ("no" if scheme == "internal" else "unknown"),
    )
    return row


def function_row(fn: dict[str, Any], *, region: str, account: str) -> dict[str, Any]:
    """A Lambda function as an ``assets`` row, or {} without ARN."""
    arn = _text(fn.get("FunctionArn"), 300)
    if not arn:
        return {}
    return _base_row("function", arn, fn.get("FunctionName") or arn, region=region, account=account)


def function_software(fn: dict[str, Any]) -> list[dict[str, Any]]:
    runtime = _text(fn.get("Runtime"), 100)
    return [{"vendor": "", "product": runtime, "version": "unknown"}] if runtime else []


def cluster_row(name: str, *, region: str, account: str) -> dict[str, Any]:
    """An EKS cluster (``ListClusters`` names it) as an ``assets`` row, or {} without a name or account."""
    name = _text(name, 100)
    if not name or not account:
        return {}
    arn = f"arn:aws:eks:{region}:{account}:cluster/{name}"
    return _base_row("kubernetes_cluster", arn, name, region=region, account=account)


def bucket_row(bucket: dict[str, Any], *, account: str) -> dict[str, Any]:
    """An S3 bucket as an ``assets`` row, or {} without a name (bucket ARNs carry no region or account)."""
    name = _text(bucket.get("Name"), 63)
    if not name:
        return {}
    return _base_row(
        "bucket", f"arn:aws:s3:::{name}", name, region=_text(bucket.get("BucketRegion"), 30), account=account
    )


def account_group_row(account: str) -> dict[str, Any]:
    """The AWS account as an ``asset_groups`` row, or {} without an account id."""
    account = _text(account, 20)
    if not account:
        return {}
    return {
        "name": f"AWS account {account}",
        "description": "",
        "source": AWS,
        "external_id": f"aws:account:{account}",
        "tags": [f"account:{account}", "cloud:aws"],
    }


# ── Parsing (no I/O) ──────────────────────────────────────────────────


def _xml(body: bytes) -> Element:
    # defusedxml refuses DTD entity declarations (entity expansion, external entities).
    return cast("Element", DefusedET.fromstring(body or b"<empty/>"))


def parse_account(body: bytes) -> str:
    """The account id of an STS ``GetCallerIdentity`` answer (JSON or XML)."""
    text = (body or b"").strip()
    if text.startswith(b"{"):
        result = json.loads(text).get("GetCallerIdentityResponse", {}).get("GetCallerIdentityResult", {})
        return _text(result.get("Account"), 20)
    return _text(_xml(text).findtext(".//{*}Account"), 20)


def parse_instances(body: bytes) -> tuple[list[dict[str, Any]], str]:
    """The instances of one ``DescribeInstances`` page, flat, and the next token."""
    root = _xml(body)
    out: list[dict[str, Any]] = []
    for reservation in root.findall("./{*}reservationSet/{*}item"):
        owner = reservation.findtext("{*}ownerId") or ""
        for item in reservation.findall("./{*}instancesSet/{*}item"):
            tags = {
                t.findtext("{*}key") or "": t.findtext("{*}value") or "" for t in item.findall("./{*}tagSet/{*}item")
            }
            out.append(
                {
                    "ownerId": owner,
                    "instanceId": item.findtext("{*}instanceId") or "",
                    "state": item.findtext("{*}instanceState/{*}name") or "",
                    "privateIpAddress": item.findtext("{*}privateIpAddress") or "",
                    "ipAddress": item.findtext("{*}ipAddress") or "",
                    "dnsName": item.findtext("{*}dnsName") or "",
                    "platformDetails": item.findtext("{*}platformDetails") or item.findtext("{*}platform") or "",
                    "tags": {k: v for k, v in tags.items() if k},
                }
            )
    return out, root.findtext("{*}nextToken") or ""


def parse_databases(body: bytes) -> tuple[list[dict[str, Any]], str]:
    """The DB instances of one ``DescribeDBInstances`` page and the next marker."""
    root = _xml(body)
    out = [
        {
            "DBInstanceIdentifier": db.findtext("{*}DBInstanceIdentifier") or "",
            "DBInstanceArn": db.findtext("{*}DBInstanceArn") or "",
            "Engine": db.findtext("{*}Engine") or "",
            "EngineVersion": db.findtext("{*}EngineVersion") or "",
            "Address": db.findtext("{*}Endpoint/{*}Address") or "",
            "PubliclyAccessible": db.findtext("{*}PubliclyAccessible") or "",
        }
        for db in root.findall(".//{*}DBInstances/{*}DBInstance")
    ]
    return out, root.findtext(".//{*}DescribeDBInstancesResult/{*}Marker") or ""


def parse_load_balancers(body: bytes) -> tuple[list[dict[str, Any]], str]:
    """The load balancers of one ``DescribeLoadBalancers`` page and the next marker."""
    root = _xml(body)
    out = [
        {
            "LoadBalancerArn": lb.findtext("{*}LoadBalancerArn") or "",
            "LoadBalancerName": lb.findtext("{*}LoadBalancerName") or "",
            "DNSName": lb.findtext("{*}DNSName") or "",
            "Scheme": lb.findtext("{*}Scheme") or "",
        }
        for lb in root.findall(".//{*}LoadBalancers/{*}member")
    ]
    return out, root.findtext(".//{*}DescribeLoadBalancersResult/{*}NextMarker") or ""


def parse_buckets(body: bytes) -> tuple[list[dict[str, Any]], str]:
    """The buckets of one ``ListBuckets`` page and the continuation token."""
    root = _xml(body)
    out = [
        {"Name": b.findtext("{*}Name") or "", "BucketRegion": b.findtext("{*}BucketRegion") or ""}
        for b in root.findall("./{*}Buckets/{*}Bucket")
    ]
    return out, root.findtext("{*}ContinuationToken") or ""


def missing_permission_message(error: str) -> str:
    return f"{LABEL} refused the read ({error}): the access key needs {REQUIRED_PERMISSIONS}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the AWS integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), PROVIDER, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether an AWS integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


def signed_caller(token: str) -> tuple[Caller | None, str]:
    """A signed AWS caller for the compound token, and the integration's region (``None`` without keys)."""
    from app.integrations.http import parse_compound_token
    from app.integrations.providers import aws_security

    region, access_key_id, secret = parse_compound_token(token, 3)
    region = (region or "us-east-1").strip() or "us-east-1"
    if not access_key_id or not secret:
        return None, region

    async def call(
        service: str,
        method: str,
        call_region: str,
        path: str,
        query: dict[str, Any] | None,
        form: dict[str, str] | None,
    ) -> tuple[bytes, str]:
        resp, err = await aws_security._signed_request(
            method=method,
            service=service,
            region=call_region,
            access_key_id=access_key_id,
            secret_access_key=secret,
            path=path,
            query=query,
            raw_body=urlencode(form).encode("utf-8") if form else None,
            content_type="application/x-www-form-urlencoded",
            # The query-protocol services and S3 answer XML, which the parsers read.
            extra_headers=None if service in _JSON_SERVICES else {"Accept": "text/xml"},
            action=f"inventory {service}",
        )
        if err or resp is None:
            return b"", err or f"{LABEL}: no answer"
        return resp.content or b"", ""

    return call, region


async def _pages(
    call: Caller,
    service: str,
    region: str,
    action: str,
    version: str,
    parse: Callable[[bytes], tuple[list[dict[str, Any]], str]],
    token_param: str,
) -> tuple[list[dict[str, Any]], str]:
    """Every page of one query-protocol listing (EC2, RDS, ELBv2)."""
    out: list[dict[str, Any]] = []
    token = ""
    for _ in range(_MAX_PAGES):
        form = {"Action": action, "Version": version}
        if token:
            form[token_param] = token
        body, err = await call(service, "POST", region, "/", None, form)
        if err:
            return out, err
        items, token = parse(body)
        out.extend(items)
        if not token:
            break
    return out, ""


async def _rest_pages(
    call: Caller, service: str, region: str, path: str, key: str, token_in: str, token_out: str
) -> tuple[list[Any], str]:
    """Every page of one REST-JSON listing (Lambda, EKS)."""
    out: list[Any] = []
    token = ""
    for _ in range(_MAX_PAGES):
        body, err = await call(service, "GET", region, path, {token_in: token} if token else None, None)
        if err:
            return out, err
        data = json.loads(body or b"{}")
        out.extend(data.get(key) or [])
        token = str(data.get(token_out) or "")
        if not token:
            break
    return out, ""


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, call: Caller | None = None) -> EndpointRead:
    """The resources of the picked types in the picked regions (``limit`` rows at most), read-only."""
    result = EndpointRead()
    try:
        default_call, default_region = signed_caller(token)
        caller = call or default_call
        if caller is None:
            result.error = no_token_message()
            return result
        body, err = await caller(
            "sts", "POST", default_region, "/", None, {"Action": "GetCallerIdentity", "Version": "2011-06-15"}
        )
        if err:
            result.error = missing_permission_message(err)
            return result
        account = parse_account(body)
        kinds = resource_types(filters)
        rows: list[dict[str, Any]] = []
        software: dict[str, list[dict[str, Any]]] = {}
        errors: list[str] = []
        for region in regions(filters, default_region):
            if "instance" in kinds:
                items, err = await _pages(
                    caller, "ec2", region, "DescribeInstances", _EC2_VERSION, parse_instances, "NextToken"
                )
                errors += [err] if err else []
                rows += [r for r in (instance_row(i, region=region, account=account) for i in items) if r]
            if "database" in kinds:
                items, err = await _pages(
                    caller, "rds", region, "DescribeDBInstances", _RDS_VERSION, parse_databases, "Marker"
                )
                errors += [err] if err else []
                for item in items:
                    row = database_row(item, region=region, account=account)
                    if row:
                        rows.append(row)
                        software[row["external_id"]] = database_software(item)
            if "load_balancer" in kinds:
                items, err = await _pages(
                    caller,
                    "elasticloadbalancing",
                    region,
                    "DescribeLoadBalancers",
                    _ELB_VERSION,
                    parse_load_balancers,
                    "Marker",
                )
                errors += [err] if err else []
                rows += [r for r in (load_balancer_row(i, region=region, account=account) for i in items) if r]
            if "function" in kinds:
                items, err = await _rest_pages(
                    caller, "lambda", region, "/2015-03-31/functions/", "Functions", "Marker", "NextMarker"
                )
                errors += [err] if err else []
                for item in items:
                    row = function_row(item, region=region, account=account) if isinstance(item, dict) else {}
                    if row:
                        rows.append(row)
                        software[row["external_id"]] = function_software(item)
            if "kubernetes_cluster" in kinds:
                names, err = await _rest_pages(caller, "eks", region, "/clusters", "clusters", "nextToken", "nextToken")
                errors += [err] if err else []
                rows += [r for r in (cluster_row(str(n), region=region, account=account) for n in names) if r]
        if "bucket" in kinds:  # S3 lists every bucket of the account from one region
            buckets: list[dict[str, Any]] = []
            cont = ""
            for _ in range(_MAX_PAGES):
                body, err = await caller(
                    "s3", "GET", default_region, "/", {"ContinuationToken": cont} if cont else None, None
                )
                if err:
                    errors.append(err)
                    break
                page, cont = parse_buckets(body)
                buckets.extend(page)
                if not cont:
                    break
            rows += [r for r in (bucket_row(b, account=account) for b in buckets) if r]
        if errors:  # a service read in part would retire the resources it missed (#3802): the read stops
            result.error = missing_permission_message(errors[0])
            return result
        unique = list({r["external_id"]: r for r in rows}.values())
        result.total = len(unique)
        result.rows = unique[:limit]
        result.truncated = len(unique) > limit
        kept = {r["external_id"] for r in result.rows}
        result.software = {k: v for k, v in software.items() if k in kept}
    except Exception as exc:  # reported, never guessed
        logger.warning("AWS inventory read failed: %s", format_exception_message(exc))
        result.error = f"{AWS}: {type(exc).__name__}"
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, call: Caller | None = None) -> GroupRead:
    """The AWS account as one asset group, every resource read as its member (#1556 model)."""
    from app.services.inventory.connectors.groups import GroupRead

    result = GroupRead()
    search = " ".join(_values(filters, "search")).lower()
    assets = await read_assets(token, {}, limit=MAX_MEMBERS_PER_GROUP, call=call)
    if assets.error:
        result.error = assets.error
        return result
    accounts = {t.split(":", 1)[1] for r in assets.rows for t in r["tags"] if t.startswith("account:")}
    rows = [
        g for g in (account_group_row(a) for a in sorted(accounts)) if g and (not search or search in g["name"].lower())
    ]
    result.total = len(rows)
    result.truncated = len(rows) > limit
    for row in rows[:limit]:
        account = row["external_id"].rsplit(":", 1)[1]
        result.rows.append(row)
        if assets.truncated:
            result.members_unread.add(row["external_id"])
        else:
            result.members[row["external_id"]] = [
                r["external_id"] for r in assets.rows if f"account:{account}" in r["tags"]
            ]
    return result
