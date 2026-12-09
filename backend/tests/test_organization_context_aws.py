# SPDX-License-Identifier: Apache-2.0

"""AWS as an inventory source (#3928, slice 1a): mapping and reads on recorded AWS answers."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services import organization_context_aws as aws
from app.services import organization_context_import as imp
from app.services import organization_context_wiz as wiz
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES, dedupe_section
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry, AssetGroupEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "eu-west-1||AKIAEXAMPLE||secret"
ACCOUNT = "123456789012"

STS = (
    b'{"GetCallerIdentityResponse": {"GetCallerIdentityResult": '
    b'{"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/inventory"}}}'
)
EC2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<DescribeInstancesResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">
  <reservationSet>
    <item>
      <ownerId>123456789012</ownerId>
      <instancesSet>
        <item>
          <instanceId>i-0abc</instanceId>
          <instanceState><code>16</code><name>running</name></instanceState>
          <privateIpAddress>10.0.0.5</privateIpAddress>
          <ipAddress>203.0.113.10</ipAddress>
          <dnsName>ec2-203-0-113-10.eu-west-1.compute.amazonaws.com</dnsName>
          <platformDetails>Linux/UNIX</platformDetails>
          <tagSet>
            <item><key>Name</key><value>web-01</value></item>
            <item><key>env</key><value>prod</value></item>
          </tagSet>
        </item>
        <item>
          <instanceId>i-0def</instanceId>
          <instanceState><code>80</code><name>stopped</name></instanceState>
          <privateIpAddress>10.0.0.6</privateIpAddress>
          <platformDetails>Windows</platformDetails>
        </item>
      </instancesSet>
    </item>
  </reservationSet>
</DescribeInstancesResponse>"""
RDS = b"""<DescribeDBInstancesResponse xmlns="http://rds.amazonaws.com/doc/2014-10-31/">
  <DescribeDBInstancesResult>
    <DBInstances>
      <DBInstance>
        <DBInstanceIdentifier>orders-db</DBInstanceIdentifier>
        <DBInstanceArn>arn:aws:rds:eu-west-1:123456789012:db:orders-db</DBInstanceArn>
        <Engine>postgres</Engine>
        <EngineVersion>16.3</EngineVersion>
        <Endpoint><Address>orders-db.abc.eu-west-1.rds.amazonaws.com</Address></Endpoint>
        <PubliclyAccessible>false</PubliclyAccessible>
      </DBInstance>
    </DBInstances>
  </DescribeDBInstancesResult>
</DescribeDBInstancesResponse>"""
ELB = b"""<DescribeLoadBalancersResponse xmlns="http://elasticloadbalancing.amazonaws.com/doc/2015-12-01/">
  <DescribeLoadBalancersResult>
    <LoadBalancers>
      <member>
        <LoadBalancerArn>arn:aws:elasticloadbalancing:eu-west-1:123456789012:loadbalancer/app/front/50dc6c</LoadBalancerArn>
        <LoadBalancerName>front</LoadBalancerName>
        <DNSName>front-1.eu-west-1.elb.amazonaws.com</DNSName>
        <Scheme>internet-facing</Scheme>
      </member>
    </LoadBalancers>
  </DescribeLoadBalancersResult>
</DescribeLoadBalancersResponse>"""
LAMBDA = json.dumps(
    {
        "Functions": [
            {
                "FunctionName": "resize",
                "FunctionArn": "arn:aws:lambda:eu-west-1:123456789012:function:resize",
                "Runtime": "python3.12",
            }
        ]
    }
).encode()
EKS = json.dumps({"clusters": ["prod-eks"]}).encode()
S3 = b"""<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Buckets><Bucket><Name>logs-bucket</Name><BucketRegion>eu-west-1</BucketRegion></Bucket></Buckets>
</ListAllMyBucketsResult>"""


class _Recorded:
    """Answers recorded AWS bodies per service and keeps every call."""

    def __init__(self, answers: dict[str, bytes], errors: dict[str, str] | None = None) -> None:
        self.answers = answers
        self.errors = errors or {}
        self.calls: list[tuple[str, str, str, str]] = []

    async def __call__(
        self, service: str, method: str, region: str, path: str, query: Any, form: Any
    ) -> tuple[bytes, str]:
        self.calls.append((service, method, region, path))
        if service in self.errors:
            return b"", self.errors[service]
        return self.answers[service], ""


def _all() -> _Recorded:
    return _Recorded(
        {"sts": STS, "ec2": EC2, "rds": RDS, "elasticloadbalancing": ELB, "lambda": LAMBDA, "eks": EKS, "s3": S3}
    )


def test_aws_is_registered_on_the_inventory() -> None:
    assert "aws" in imp.SECTION_SOURCES["assets"]
    assert "aws" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "aws")] == aws.FILTERS
    assert imp.SOURCE_FILTERS[("asset_groups", "aws")] == aws.GROUP_FILTERS
    assert DISPLAY_NAMES["aws"] == "AWS"
    assert BUILTIN_SOURCE_CLASSES["aws"] == "cspm"
    assert "aws" in ENDPOINT_SOFTWARE_FORMATS


def test_instances_map_to_hosts_keyed_by_arn() -> None:
    items, token = aws.parse_instances(EC2)
    assert token == ""
    web = AssetEntry.model_validate(aws.instance_row(items[0], region="eu-west-1", account=ACCOUNT))
    assert (web.category, web.subcategory) == ("host", "virtual_machine")
    # The ARN is the key Wiz writes (its providerUniqueId, bare) for the same instance.
    assert web.cloud_resource_id == "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc"
    assert web.name == "web-01" and web.environment == "production"
    assert web.internet_facing == "yes" and web.ip == ["10.0.0.5", "203.0.113.10"]
    assert web.fqdn == "ec2-203-0-113-10.eu-west-1.compute.amazonaws.com"
    assert web.os_family == "Linux" and web.status == "active"
    assert {"aws:instance", "cloud:aws", "region:eu-west-1", "account:123456789012", "Name:web-01"} <= set(web.tags)
    stopped = AssetEntry.model_validate(aws.instance_row(items[1], region="eu-west-1", account=ACCOUNT))
    assert stopped.name == "i-0def" and stopped.internet_facing == "no"
    assert stopped.os_family == "Windows" and stopped.status == "inactive"


def test_an_instance_read_from_aws_and_from_wiz_is_one_asset() -> None:
    items, _ = aws.parse_instances(EC2)
    aws_row = aws.instance_row(items[0], region="eu-west-1", account=ACCOUNT)
    wiz_row = wiz.asset_row(
        {
            "id": "wiz-graph-vm-1",
            "name": "web-01",
            "type": "VIRTUAL_MACHINE",
            "properties": {"providerUniqueId": "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc"},
        }
    )
    assert wiz_row["cloud_resource_id"] == aws_row["cloud_resource_id"]
    [canonical] = dedupe_section("assets", [aws_row, wiz_row])
    assert canonical.sources == ["aws", "wiz"]
    assert canonical.explanation().startswith("merged on cloud resource id")


def test_rds_elb_lambda_eks_s3_rows() -> None:
    dbs, _ = aws.parse_databases(RDS)
    db = AssetEntry.model_validate(aws.database_row(dbs[0], region="eu-west-1", account=ACCOUNT))
    assert (db.category, db.subcategory, db.internet_facing) == ("cloud_resource", "database", "no")
    assert aws.database_software(dbs[0]) == [{"vendor": "", "product": "postgres", "version": "16.3"}]
    lbs, _ = aws.parse_load_balancers(ELB)
    lb = AssetEntry.model_validate(aws.load_balancer_row(lbs[0], region="eu-west-1", account=ACCOUNT))
    assert (lb.category, lb.subcategory, lb.internet_facing) == ("network_device", "load_balancer", "yes")
    fn = json.loads(LAMBDA)["Functions"][0]
    assert AssetEntry.model_validate(aws.function_row(fn, region="eu-west-1", account=ACCOUNT)).subcategory == (
        "serverless_function"
    )
    assert aws.function_software(fn) == [{"vendor": "", "product": "python3.12", "version": "unknown"}]
    eks = AssetEntry.model_validate(aws.cluster_row("prod-eks", region="eu-west-1", account=ACCOUNT))
    assert eks.cloud_resource_id == "arn:aws:eks:eu-west-1:123456789012:cluster/prod-eks"
    buckets, _ = aws.parse_buckets(S3)
    bucket = AssetEntry.model_validate(aws.bucket_row(buckets[0], account=ACCOUNT))
    assert bucket.cloud_resource_id == "arn:aws:s3:::logs-bucket" and bucket.subcategory == "storage"
    assert aws.cluster_row("", region="eu-west-1", account=ACCOUNT) == {}


def test_filters_default_to_every_type_and_the_integration_region() -> None:
    assert aws.resource_types({}) == list(aws.RESOURCE_TAXONOMY)
    assert aws.resource_types({"resource_type": ["INSTANCE", "nope"]}) == ["instance"]
    assert aws.regions({}, "eu-west-1") == ["eu-west-1"]
    assert aws.regions({"regions": "us-east-1, eu-west-3,us-east-1"}, "eu-west-1") == ["us-east-1", "eu-west-3"]


@pytest.mark.asyncio
async def test_read_assets_reads_every_service_read_only() -> None:
    call = _all()
    read = await aws.read_assets(TOKEN, {}, limit=100, call=call)
    assert read.error is None
    assert read.total == 7 and not read.truncated
    assert {r["subcategory"] for r in read.rows} == {
        "virtual_machine",
        "database",
        "load_balancer",
        "serverless_function",
        "kubernetes_cluster",
        "storage",
    }
    assert read.software["arn:aws:rds:eu-west-1:123456789012:db:orders-db"][0]["product"] == "postgres"
    # Read-only: only list and describe calls, POST only for the query protocol's form encoding.
    assert {c[0] for c in call.calls} == {"sts", "ec2", "rds", "elasticloadbalancing", "lambda", "eks", "s3"}
    assert all(c[1] == "GET" for c in call.calls if c[0] in ("lambda", "eks", "s3"))
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_a_refused_service_fails_the_read_so_nothing_is_retired() -> None:
    call = _Recorded(
        {"sts": STS, "ec2": EC2, "rds": RDS, "elasticloadbalancing": ELB, "lambda": LAMBDA, "eks": EKS, "s3": S3},
        errors={"lambda": "HTTP 403"},
    )
    read = await aws.read_assets(TOKEN, {}, limit=100, call=call)
    assert read.error and "lambda:ListFunctions" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_picked_types_and_limit() -> None:
    call = _all()
    read = await aws.read_assets(TOKEN, {"resource_type": "instance"}, limit=1, call=call)
    assert {c[0] for c in call.calls} == {"sts", "ec2"}
    assert read.total == 2 and len(read.rows) == 1 and read.truncated


@pytest.mark.asyncio
async def test_no_keys_is_said() -> None:
    read = await aws.read_assets("eu-west-1||||", {}, limit=10)
    assert read.error == aws.no_token_message()


@pytest.mark.asyncio
async def test_account_group_holds_every_resource() -> None:
    read = await aws.read_groups(TOKEN, {}, limit=10, call=_all())
    assert read.error is None and len(read.rows) == 1
    group = AssetGroupEntry.model_validate(read.rows[0])
    assert group.name == "AWS account 123456789012" and group.external_id == "aws:account:123456789012"
    assert len(read.members["aws:account:123456789012"]) == 7
    empty = await aws.read_groups(TOKEN, {"search": "nothing"}, limit=10, call=_all())
    assert empty.rows == []


def test_an_xml_answer_declaring_entities_is_refused() -> None:
    """AWS XML is parsed with defusedxml: a DTD entity declaration (billion laughs, XXE) is refused."""
    from defusedxml import EntitiesForbidden  # type: ignore[import-untyped]

    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]>'
        b"<GetCallerIdentityResponse><Account>&a;</Account></GetCallerIdentityResponse>"
    )
    with pytest.raises(EntitiesForbidden):
        aws.parse_account(bomb)
