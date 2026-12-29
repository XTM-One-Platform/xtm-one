# SPDX-License-Identifier: Apache-2.0

"""What the inventory answers about its sources, as main 2aa0e6d1 answered it (#6761).

The modules read these facts from the source catalog; the values here are written out, so a change of the
catalog that would move a merge, a published enumeration or a sync direction fails a test.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, get_args

import pytest
from pydantic import BaseModel, ValidationError

from app.api.v1 import organization_profile as api
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_owners, asset_store, outbound, query, source_catalog, sources
from app.services.inventory.connectors import qualys, tenable
from app.services.organization import profile as org_profile

SOURCES = [
    "openaev",
    "opencti",
    "opencrq",
    "intune",
    "defender",
    "tanium",
    "crowdstrike",
    "servicenow",
    "github",
    "gitlab",
    "wiz",
    "aws",
    "azure",
    "runzero",
    "gcp",
    "tenable",
    "qualys",
    "rapid7",
    "kubernetes",
    "entra",
    "okta",
    "prisma_cloud",
    "sentinelone",
    "snyk",
]

#: Field -> the sources and classes in the order their value wins; the ones not listed come last, together.
PRECEDENCE = {
    "os_family": ("mdm", "edr", "openaev", "hand", "*"),
    "os_version": ("mdm", "edr", "openaev", "hand", "*"),
    "os_build": ("mdm", "edr", "openaev", "hand", "*"),
    "software": ("mdm", "edr", "openaev", "*"),
    "criticality": ("opencrq", "hand", "openaev", "opencti", "*"),
    "internet_facing": ("openaev", "opencrq", "hand", "*"),
    "category": ("hand", "openaev", "opencrq", "opencti", "mdm", "edr", "*"),
    "subcategory": ("hand", "openaev", "opencrq", "opencti", "mdm", "edr", "*"),
    "asset_owner": ("hand", "openaev", "opencrq", "opencti", "*"),
    "device_user": ("mdm", "edr", "*"),
}
FALLBACK = ("hand", "openaev", "opencrq", "opencti", "*")
REPOSITORY = {
    "internet_facing": ("scm", "hand", "openaev", "opencrq", "*"),
    "status": ("scm", "hand", "openaev", "opencrq", "opencti", "*"),
}
#: One source per entry of an order.
ONE_OF = {"mdm": "intune", "edr": "defender", "scm": "github", "hand": "manual", "*": "okta"}


def test_the_precedence_tables_are_the_published_ones() -> None:
    assert dict(identity.DEFAULT_PRECEDENCE) == PRECEDENCE
    assert list(identity.DEFAULT_PRECEDENCE) == list(PRECEDENCE)
    assert identity.FALLBACK_PRECEDENCE == FALLBACK
    assert identity.SUBCATEGORY_PRECEDENCE == {"code_repository": REPOSITORY}


def _winners(field: str, order: tuple[str, ...], **extra: Any) -> list[str]:
    """The source shown for *field*, then the one shown once that source is gone, down to the last."""
    left = [ONE_OF.get(entry, entry) for entry in order]
    shown = []
    while left:
        # The least trusted is the last seen, so only the precedence can explain the value shown.
        records = [
            identity.SourceRecord(
                source=source,
                external_id=f"id-{source}",
                fields={field: source, **extra},
                last_seen=datetime(2026, 1, 1 + n, tzinfo=UTC),
            )
            for n, source in enumerate(left)
        ]
        shown.append(identity.resolve_fields(records, local_fields=())[field].source)
        left.remove(shown[-1])
    return shown


@pytest.mark.parametrize("field", [*PRECEDENCE, "status", "hostname"])
def test_each_field_shows_the_value_of_the_most_trusted_source(field: str) -> None:
    order = PRECEDENCE.get(field, FALLBACK)
    assert _winners(field, order) == [ONE_OF.get(entry, entry) for entry in order]


@pytest.mark.parametrize("field", list(REPOSITORY))
def test_the_code_host_is_the_authority_on_a_repository(field: str) -> None:
    order = REPOSITORY[field]
    assert _winners(field, order, subcategory="code_repository") == [ONE_OF.get(entry, entry) for entry in order]


def test_a_platform_a_field_does_not_rank_ties_with_any_other_source() -> None:
    unranked = {
        field: sorted({"openaev", "opencrq", "opencti"} - set(order))
        for field, order in PRECEDENCE.items()
        if {"openaev", "opencrq", "opencti"} - set(order)
    }
    assert unranked == {
        "os_family": ["opencrq", "opencti"],
        "os_version": ["opencrq", "opencti"],
        "os_build": ["opencrq", "opencti"],
        "software": ["opencrq", "opencti"],
        "internet_facing": ["opencti"],
        "device_user": ["openaev", "opencrq", "opencti"],
    }
    for field, platforms in unranked.items():
        order = identity.DEFAULT_PRECEDENCE[field]
        assert {identity._rank(p, order, None) for p in platforms} == {identity._rank("okta", order, None)}


def test_the_class_of_every_source() -> None:
    assert identity.BUILTIN_SOURCE_CLASSES == {
        "intune": "mdm",
        "tanium": "mdm",
        "defender": "edr",
        "crowdstrike": "edr",
        "sentinelone": "edr",
        "servicenow": "cmdb",
        "runzero": "cmdb",
        "github": "scm",
        "gitlab": "scm",
        "snyk": "scm",
        "wiz": "cspm",
        "aws": "cspm",
        "azure": "cspm",
        "gcp": "cspm",
        "kubernetes": "cspm",
        "prisma_cloud": "cspm",
        "tenable": "vm",
        "qualys": "vm",
        "rapid7": "vm",
        "entra": "idp",
        "okta": "idp",
    }
    assert identity.EDR_SOURCES == ("crowdstrike", "defender", "sentinelone")
    assert [identity.source_class(s) for s in ("openaev", "opencrq", "opencti", "csv", "agent:x", "other-cmdb")] == [
        "openaev",
        "opencrq",
        "opencti",
        "hand",
        "agent",
        "other",
    ]


def test_the_groups_of_sources_the_rows_are_read_with() -> None:
    assert frozenset({"opencti", "openaev", "opencrq"}) == org_profile.PLATFORM_SOURCES
    endpoints = frozenset({"intune", "tanium", "defender", "crowdstrike", "sentinelone"})
    assert org_profile.DEVICE_USER_SOURCES == asset_owners.DEVICE_USER_SOURCES == endpoints
    assert frozenset({"opencrq", "openaev"}) == asset_owners.ECHO_SOURCES
    assert (
        frozenset(
            [
                "intune",
                "defender",
                "tanium",
                "github",
                "gitlab",
                "wiz",
                "aws",
                "azure",
                "gcp",
                "tenable",
                "kubernetes",
                "sentinelone",
                "runzero",
                "snyk",
            ]
        )
        == asset_store.ENDPOINT_SOFTWARE_FORMATS
    )


def test_the_name_a_person_reads_for_each_source() -> None:
    assert {key: sources.display_name(key) for key in SOURCES} == {
        "opencti": "OpenCTI",
        "openaev": "OpenAEV",
        "opencrq": "OpenCRQ",
        "intune": "Microsoft Intune",
        "defender": "Microsoft Defender for Endpoint",
        "github": "GitHub",
        "gitlab": "GitLab",
        "crowdstrike": "CrowdStrike",
        "tanium": "Tanium",
        "sentinelone": "SentinelOne",
        "servicenow": "ServiceNow",
        "wiz": "Wiz",
        "aws": "AWS",
        "azure": "Microsoft Azure",
        "runzero": "runZero",
        "gcp": "Google Cloud",
        "tenable": "Tenable",
        "qualys": "Qualys",
        "rapid7": "Rapid7 InsightVM",
        "kubernetes": "Kubernetes",
        "entra": "Microsoft Entra ID",
        "okta": "Okta",
        "prisma_cloud": "Prisma Cloud",
        "snyk": "Snyk",
    }
    assert set(sources.DISPLAY_NAMES) == set(SOURCES)


def test_the_sources_that_would_write_each_category_in_the_order_they_are_listed() -> None:
    assert {category: list(keys) for category, keys in query.CATEGORY_SOURCES.items()} == {
        "host": [
            "aws",
            "azure",
            "crowdstrike",
            "defender",
            "gcp",
            "intune",
            "prisma_cloud",
            "qualys",
            "rapid7",
            "runzero",
            "sentinelone",
            "servicenow",
            "tanium",
            "tenable",
            "wiz",
        ],
        "container_workload": ["aws", "azure", "gcp", "kubernetes", "prisma_cloud", "snyk", "wiz"],
        "cloud_resource": ["aws", "azure", "gcp", "prisma_cloud", "wiz"],
        "web_application": ["azure", "gcp"],
        "network_device": ["aws", "azure", "gcp", "prisma_cloud", "runzero", "servicenow", "tenable"],
        "mobile_device": [
            "crowdstrike",
            "defender",
            "intune",
            "qualys",
            "rapid7",
            "runzero",
            "sentinelone",
            "servicenow",
            "tanium",
            "tenable",
        ],
        "iot_ot_device": ["runzero"],
        "identity": ["entra", "okta"],
        "saas_application": [],
        "ai_target": [],
        "security_platform": [],
        "source_code": ["github", "gitlab", "snyk"],
        "generic_asset": [],
    }


def test_the_directions_of_each_section_and_why_one_is_read_only() -> None:
    both, read, write = ("inbound", "outbound"), ("inbound",), ("outbound",)
    assert {pair: outbound.directions(*pair) for pair in outbound.DIRECTIONS} == {
        ("primary_assets", "opencrq"): (both, ""),
        ("assets", "openaev"): (both, ""),
        ("asset_groups", "openaev"): (both, ""),
        ("pirs", "opencti"): (read, "Planned: OpenCTI PIR writes are not wired for syncs yet."),
        ("assets", "opencti"): (both, ""),
        ("assets", "opencrq"): (both, ""),
        ("software", "openaev"): (read, "OpenAEV software inventory is read from its agents."),
        ("findings", "opencti"): (write, ""),
        ("findings", "opencrq"): (write, ""),
        ("findings", "openaev"): (write, ""),
    }
    assert set(outbound.FINDINGS_SOURCES) == {"opencti", "opencrq", "openaev"}
    assert outbound.directions("assets", "intune") == (read, "This pairing reads only.")


#: What a push's summary carries for every platform, and what each one adds.
_COMMON = {"create", "update", "delete", "skipped", "error"}
_OBJECTS = {
    "software_create",
    "installations_create",
    "installations_delete",
    "software_released",
    "findings_create",
    "findings_delete",
    "findings_matched",
    "findings_planned",
    "findings_partial",
    "findings_waiting",
    "findings_cursor",
    "findings_in_scope",
    "findings_skipped",
    "finding_systems_create",
    "finding_systems_delete",
    "deletions",
    "error_kind",
    "bundles_total",
    "bundles_failed",
    "bundle_errors",
    "findings_failed",
    "push_objects",
    "push_bytes",
    "push_volume",
}


@pytest.mark.parametrize(
    ("platform", "added"),
    [("openaev", set()), ("opencti", _OBJECTS), ("opencrq", {"linked", "repointed", "missing_targets", "withdrawn"})],
)
def test_the_summary_of_a_push_to_each_platform(platform: str, added: set[str]) -> None:
    plan = outbound.OutboundPlan(
        platform=platform, delete=[("k", "a")], linked=[("x", "s")], update=[("a", "n", "high")], withdrawn=2
    )
    summary = plan.summary()
    assert set(summary) == _COMMON | added
    assert summary["update"] == [{f"{platform}_asset_id": "a", "name": "n", "criticality": "high"}]
    assert ("asset_id" in summary["delete"][0]) is (platform == "opencrq")


def test_a_plan_that_names_no_platform_is_one_of_primary_assets() -> None:
    assert outbound.OutboundPlan().platform == "opencrq"


@pytest.mark.parametrize(
    ("model", "body", "empty"),
    [(api.ImportRequest, {"section": "assets"}, False), (api.OrganizationSyncRequest, {"section": "assets"}, True)],
)
def test_the_published_sources_of_a_request_and_its_refusal(
    model: type[BaseModel], body: dict[str, Any], empty: bool
) -> None:
    listed = [*SOURCES, ""] if empty else SOURCES
    published = model.model_json_schema()["properties"]["source"]
    assert published == {
        "enum": listed,
        "title": "Source",
        "type": "string",
        **({"default": ""} if empty else {}),
    }
    for source in listed:
        assert model.model_validate({**body, "source": source}).model_dump()["source"] == source
    with pytest.raises(ValidationError) as refused:
        model.model_validate({**body, "source": "unknown"})
    [error] = refused.value.errors()
    expected = f"{', '.join(repr(s) for s in listed[:-1])} or {listed[-1]!r}"
    assert (error["type"], error["loc"], error["ctx"]) == ("literal_error", ("source",), {"expected": expected})


def _openapi() -> dict[str, Any]:
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(api.router, prefix="/organization")
    return app.openapi()


def test_the_published_sources_of_the_filter_options() -> None:
    [parameter] = [
        p for p in _openapi()["paths"]["/organization/import/options"]["get"]["parameters"] if p["name"] == "source"
    ]
    assert parameter == {
        "name": "source",
        "in": "query",
        "required": True,
        "schema": {"enum": SOURCES, "type": "string", "title": "Source"},
    }


def test_the_published_route_that_reconciles_the_primary_assets() -> None:
    schema = _openapi()
    route = schema["paths"]["/organization/opencrq-sync"]["post"]
    assert route["operationId"] == "sync_organization_context_with_opencrq_organization_opencrq_sync_post"
    assert route["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/OpenCrqSyncRequest")
    assert route["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/OpenCrqSyncResponse")
    assert set(route["responses"]) == {"200", "422"}
    asked = schema["components"]["schemas"]["OpenCrqSyncRequest"]["properties"]
    assert set(asked) == {"apply", "tenant_id", "min_criticality"}


def test_the_published_source_type_is_the_catalog() -> None:
    assert list(get_args(source_catalog.SourceKey)) == [s.key for s in source_catalog.INVENTORY_SOURCES]


@pytest.mark.parametrize(
    ("os_name", "category", "family"),
    [
        ("Microsoft Windows Server 2022 Standard", "host", "Windows"),
        ("Windows 11 Enterprise", "host", "Windows"),
        ("Apple macOS 14.5", "host", "macOS"),
        ("macOS 14.5", "host", "macOS"),
        ("Google Android 15", "mobile_device", "Android"),
        ("Cisco IOS 15.2", "generic_asset", "Cisco IOS 15.2"),
    ],
)
def test_a_scanner_names_a_system_behind_its_publisher_or_not(os_name: str, category: str, family: str) -> None:
    row = tenable.asset_row({"id": "a", "operating_systems": [os_name]})
    assert (row["category"], row["os_family"], row["os_version"]) == (category, family, os_name)
    host = qualys.host_row({"id": "1", "os": os_name})
    assert (host["category"], host["os_family"], host["os_version"]) == (category, family, os_name)
