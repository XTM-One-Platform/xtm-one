# SPDX-License-Identifier: Apache-2.0

"""What the API, the licence checks, the URL guard and the MCP layer read from the product registry (#6761).

Each list below was written in the module that now reads ``core/suite_products.py`` or the
integration catalog. It is pinned to the value it had there: it decides what a licence grants,
which link is trusted, which server answers, or it is sent by the API.
"""

from __future__ import annotations

import importlib
import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers

MODULES = ("opencti", "openaev", "opencrq")


def test_a_licence_is_checked_against_the_key_and_the_names_of_its_product() -> None:
    from app.enterprise import platform_license_validator as validator

    assert {
        "opencti": (validator.OPENCTI_CA_PEM, ("opencti",)),
        "openaev": (validator.OPENAEV_CA_PEM, ("openaev", "openbas")),
        "opencrq": (validator.OPENCRQ_PRODUCT_PUBLIC_KEY_PEM, ("opencrq", "opengrc")),
    } == validator.PRODUCT_CA_CERTS


@pytest.mark.parametrize("identifier", ["openbas", "opengrc", "xtm_hub", "jira", "", "OpenCTI"])
@pytest.mark.parametrize("covers_every_module", [True, False])
def test_a_licence_grants_nothing_to_what_is_no_product(identifier: str, covers_every_module: bool) -> None:
    from app.services.xtm_license import xtm_sublicensed_ids

    info: Any = SimpleNamespace(
        covers_every_module=covers_every_module, opencti_ids=["a"], openaev_ids=["b"], opencrq_ids=["c"]
    )
    assert xtm_sublicensed_ids(info, identifier) == []


def test_a_licence_grants_each_product_its_own_ids() -> None:
    from app.services.xtm_license import xtm_sublicensed_ids

    listed: Any = SimpleNamespace(covers_every_module=False, opencti_ids=["a"], openaev_ids=["b"], opencrq_ids=[])
    assert [xtm_sublicensed_ids(listed, module) for module in MODULES] == [["a"], ["b"], []]
    every: Any = SimpleNamespace(covers_every_module=True, opencti_ids=[], openaev_ids=[], opencrq_ids=[])
    assert [xtm_sublicensed_ids(every, module) for module in MODULES] == [["global"]] * 3


def test_the_url_guard_trusts_the_same_platforms() -> None:
    from app.services import url_guard

    assert url_guard.PLATFORM_URL_PROVIDERS == ("opencti", "openaev")
    assert MODULES == url_guard._REGISTERED_PLATFORM_PROVIDERS


def test_the_platform_api_names_the_same_products() -> None:
    from app.api.v1 import platform

    assert frozenset(MODULES) == platform.PRODUCT_PLATFORM_IDENTIFIERS
    assert platform.FORMER_PLATFORM_IDENTIFIERS == {"openbas": "openaev", "opengrc": "opencrq"}
    assert platform.PLATFORM_LINK_IDENTIFIERS == ("opencti", "openaev")
    assert tuple(platform.SubLicenses().modules) == MODULES
    assert all(not coverage.covered for coverage in platform.SubLicenses().modules.values())


@pytest.mark.parametrize(
    ("sent", "named"),
    [("opencti", "OpenCTI"), ("OpenAEV", "OpenAEV"), ("opencrq", "OpenCRQ"), ("openbas", "openbas"), ("Hub", "Hub")],
)
def test_the_host_of_an_embedded_chat_is_named(sent: str, named: str) -> None:
    from app.api.v1.platform import _enrich_page_context

    enriched = _enrich_page_context({"url": "/dashboard"}, Headers({"X-Platform-Product": sent}))
    assert enriched == {"url": "/dashboard", "host_application": named}


def test_a_person_reaches_the_platforms_and_the_hub() -> None:
    from app.services import platform_access

    assert MODULES == platform_access.PLATFORM_PROVIDERS
    assert (*MODULES, "xtm_hub") == platform_access.RESOLVABLE_PROVIDERS


def test_only_opencti_is_read_with_a_header_naming_its_live_graph() -> None:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.integrations.providers.opencti._common import _request_headers

    catalog: dict[str, Any] = dict(PROVIDER_CATALOG)
    declared = {key: entry["live_request_headers"] for key, entry in catalog.items() if "live_request_headers" in entry}
    assert declared == {"opencti": {"opencti-draft-id": ""}}
    bearer = {"Authorization": "Bearer t"}
    assert {**bearer, **declared["opencti"]} == _request_headers(bearer, None)


def test_the_catalog_answer_never_carries_what_only_the_server_reads() -> None:
    from app.api.v1.schemas.integration import ProviderCatalogItem

    assert not {"live_request_headers", "shares_dashboards"} & set(ProviderCatalogItem.model_fields)


def test_the_posture_reads_the_same_products() -> None:
    from app.api.v1 import ctem_metrics

    assert ctem_metrics._POSTURE_PRODUCTS == ("opencti", "openaev")


def test_the_video_card_offers_the_same_products() -> None:
    from app.services.video_studio.templates import CARD_PRODUCTS

    assert ("xtm-one", *MODULES) == CARD_PRODUCTS


def test_the_package_of_each_bridge_keeps_its_names() -> None:
    from app.services.mcp_packages import PACKAGE_TARGETS

    assert tuple(PACKAGE_TARGETS) == ("xtm", *MODULES)
    for key, display in {"opencti": "OpenCTI", "openaev": "OpenAEV", "opencrq": "OpenCRQ"}.items():
        target = PACKAGE_TARGETS[key]
        assert (target.key, target.path, target.server_key, target.display) == (key, key, key, display)
        assert (target.plugin_name, target.skill_name) == (f"xtm-one-{key}", f"{key}-tools")
        assert not target.authored_skill


def test_each_platform_mcp_server_keeps_its_published_operation() -> None:
    from app.api.v1 import mcp_platform

    application = FastAPI()
    application.include_router(mcp_platform.router, prefix="/mcp")
    paths = application.openapi()["paths"]
    assert dict(mcp_platform.PLATFORM_MCP_PROVIDERS) == {
        "opencti": "OpenCTI",
        "openaev": "OpenAEV",
        "opencrq": "OpenCRQ",
    }
    for provider, name in mcp_platform.PLATFORM_MCP_PROVIDERS.items():
        operation = paths[f"/mcp/{provider}"]["post"]
        assert operation["operationId"] == f"mcp_{provider}_endpoint_mcp_{provider}_post"
        assert operation["summary"] == f"Mcp {provider.title()} Endpoint"
        assert operation["description"].startswith(
            f"{name} MCP server \u2013 MCP Streamable HTTP endpoint.\n\nAvailable"
        )
        assert operation["responses"]["200"]["content"] == {"application/json": {"schema": {}}}
    assert paths["/mcp/opencti"]["post"]["description"].endswith(
        "of the native OpenCTI integration (STIX entities, observables,\n"
        "relationships, indicators, containers, labels, markings)."
    )


def test_only_opencti_takes_markings() -> None:
    from app.services import exposure_destinations as destinations
    from app.services import exposure_distribution as distribution

    marked = [m for m in distribution.DESTINATIONS if destinations.MARKINGS_KEY in destinations.filter_keys(m)]
    assert marked == ["opencti"]


def test_only_opencti_counts_legacy_objects() -> None:
    from app.services.ctem.sources.platform_sources import PROVISIONED

    counted = {
        provider
        for (provider, _), spec in PROVISIONED.items()
        if inspect.iscoroutinefunction(getattr(importlib.import_module(spec.module), "legacy_pending", None))
    }
    assert counted == {"opencti"}


@pytest.mark.asyncio
async def test_a_finding_carries_its_page_in_each_product(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import exposure_findings as routes
    from app.services import exposure_finding_openaev_link, exposure_finding_opencrq_link, exposure_findings

    viewer: Any = SimpleNamespace(id=uuid.uuid4())
    asked: list[Any] = []

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def found(_db: Any, _organization: Any, finding_id: Any) -> dict[str, Any]:
        return {"id": finding_id}

    async def crq(_db: Any, _found: Any) -> str:
        return "https://crq.example/f"

    async def aev(_db: Any, _found: Any, user_id: str) -> None:
        asked.append(user_id)

    monkeypatch.setattr(routes, "get_primary", primary)
    monkeypatch.setattr(exposure_findings, "get_finding", found)
    monkeypatch.setattr(exposure_finding_opencrq_link, "opencrq_finding_url", crq)
    monkeypatch.setattr(exposure_finding_openaev_link, "openaev_finding_url", aev)

    async def bases(_db: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr("app.services.inventory.record_links.link_bases", bases)
    db: Any = None
    answer = await routes.get_exposure_finding(uuid.UUID(int=1), db, viewer)
    assert answer == {
        "id": uuid.UUID(int=1),
        "opencrq": {"url": "https://crq.example/f"},
        "openaev": None,
        "source_page": None,
    }
    assert asked == [str(viewer.id)]


def test_the_channels_start_and_stop_with_the_application(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import main

    assert tuple(main.CHANNEL_GATEWAYS) == ("Discord",)
    assert tuple(main.CHANNEL_WORKERS) == ("Teams Graph notification worker",)
    stopped: list[bool] = []
    monkeypatch.setattr("app.channels.teams_graph_worker.shutdown_teams_graph_worker", lambda: stopped.append(True))
    for stop in main.CHANNEL_WORKERS.values():
        stop()
    assert stopped == [True]
