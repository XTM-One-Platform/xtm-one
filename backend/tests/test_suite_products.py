# SPDX-License-Identifier: Apache-2.0

"""The registry of the suite products (``core/suite_products.py``, #6761).

The names and lists below were written in the modules that now read the registry:
each is pinned to the value it had there, because they are stored, sent by the API
or decide who a call acts as.
"""

from __future__ import annotations

from typing import get_args

from app.core import module_versions
from app.core.suite_products import (
    PRODUCT_IDS,
    PRODUCT_NAMES,
    SUITE_PRODUCTS,
    Can,
    DashboardTarget,
    KnowledgeProductId,
    ProductId,
    Role,
    product_for,
    product_name,
    products_with,
)
from app.services import fleet_run_as, integration_live_writes, module_identity, module_run_as

MODULES = ("opencti", "openaev", "opencrq")


def test_the_ids_and_names_are_the_stored_ones() -> None:
    assert MODULES == PRODUCT_IDS
    assert tuple(product.id for product in SUITE_PRODUCTS) == get_args(ProductId)
    assert dict(PRODUCT_NAMES) == {"opencti": "OpenCTI", "openaev": "OpenAEV", "opencrq": "OpenCRQ"}
    assert product_name("jira") == "jira"


def test_each_role_has_one_product() -> None:
    assert {role: product_for(role).id for role in Role} == {
        Role.THREAT_INTELLIGENCE: "opencti",
        Role.EXPOSURE_VALIDATION: "openaev",
        Role.RISK_QUANTIFICATION: "opencrq",
    }
    assert len({product.role for product in SUITE_PRODUCTS}) == len(SUITE_PRODUCTS)


def test_what_only_some_products_can_do() -> None:
    assert {ability: products_with(ability) for ability in Can} == {
        Can.PUBLISH_DASHBOARDS: ("opencti", "openaev"),
        Can.OPEN_LINKS: ("opencti", "openaev"),
        Can.WRITE_LIVE: ("opencti",),
        Can.REPORT_COMPONENT_VERSIONS: ("opencti",),
        Can.KNOW_SUBJECTS: ("opencti",),
    }
    # Spelled for a type checker and an API schema: the same products, in the same order.
    assert get_args(KnowledgeProductId) == products_with(Can.KNOW_SUBJECTS)
    assert get_args(DashboardTarget) == ("opencti", "opencti-custom-view", "openaev")


def test_a_former_name_is_never_a_product_id() -> None:
    former = {name: product.id for product in SUITE_PRODUCTS for name in product.former_ids}
    assert former == {"openbas": "openaev", "opengrc": "opencrq"}
    assert not set(former) & set(PRODUCT_IDS)


def test_the_modules_that_read_the_registry_answer_as_before() -> None:
    assert module_versions.SUPPORTED_MINIMUM == {"opencti": "7.260306.0", "openaev": "2.4.0", "opencrq": "0.261120.0"}
    assert frozenset(MODULES) == module_identity.MODULE_PROVIDERS
    assert MODULES == fleet_run_as.MODULE_PROVIDERS == module_run_as.MODULES
    assert frozenset({"opencti"}) == integration_live_writes.LIVE_WRITES_PROVIDERS
    assert fleet_run_as.missing_refusal(["opencti", "other"]).startswith(
        "The run-as user has no connected OpenCTI, other integration"
    )
    assert module_run_as.module_label("openaev") == "OpenAEV"
    assert module_run_as.module_label("other") == "other"
