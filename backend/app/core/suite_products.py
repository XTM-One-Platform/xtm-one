# SPDX-License-Identifier: Apache-2.0

"""The products of the Filigran suite that register with XTM One, described once (#6761).

A generic layer never names one of them (architecture invariant 18). It asks here:

* :data:`PRODUCT_IDS` and :data:`PRODUCT_NAMES` when every product is served the same way;
* :func:`products_with` when it serves the products that can do one thing (:class:`Can`);
* :func:`product_for` when a step belongs to one part of the suite (:class:`Role`): the
  threat intelligence product, the exposure validation product, the risk product.

A new product is one entry of :data:`SUITE_PRODUCTS`; a new ability is a member of
:class:`Can` on the products that have it. What a product *does* (its API, its forms, its
checks) stays in its own adapter: this table holds facts, never behaviour, and imports
nothing of the platform, so that models, schemas and services can all read it.

The ids are stored in the database, sent by the API and used in URLs: they never change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, get_args

#: The id of a product: ``Integration.provider`` and ``PlatformRegistration.platform_identifier``.
#: The one place that spells the ids for a type checker and an API schema.
ProductId = Literal["opencti", "openaev", "opencrq"]
#: What a dashboard is exported to and published as in a product that can (:attr:`Can.PUBLISH_DASHBOARDS`):
#: a dashboard of its own, or a custom view of one of its entity types.
DashboardTarget = Literal["opencti", "opencti-custom-view", "openaev"]
#: The products an investigation asks what is already known (:attr:`Can.KNOW_SUBJECTS`): the id is also
#: the kind of that source, stored in a run and in a pack.
KnowledgeProductId = Literal["opencti"]


class Role(StrEnum):
    """The part of the suite a product holds: each role has exactly one product."""

    THREAT_INTELLIGENCE = "threat_intelligence"
    EXPOSURE_VALIDATION = "exposure_validation"
    RISK_QUANTIFICATION = "risk_quantification"


class Can(StrEnum):
    """What only some products of the suite can do."""

    #: Holds dashboards of its own that XTM One reads and publishes to.
    PUBLISH_DASHBOARDS = "publish_dashboards"
    #: Holds pages a link of XTM One opens for a person.
    OPEN_LINKS = "open_links"
    #: Writes through a draft a person reviews, unless a binding is set to write live.
    WRITE_LIVE = "write_live"
    #: Reports the version of each of its components (connectors, workers).
    REPORT_COMPONENT_VERSIONS = "report_component_versions"
    #: Holds what is already known of an indicator or an actor: an investigation reads it before anything else.
    KNOW_SUBJECTS = "know_subjects"


@dataclass(frozen=True, slots=True)
class SuiteProduct:
    """One product, as XTM One knows it whatever its version."""

    id: ProductId
    #: The name a person reads.
    name: str
    role: Role
    #: The oldest release XTM One supports: the first one that registers with it.
    supported_since: str
    #: Ids it had before a rename. A licence issued under one stays valid until it is
    #: reissued; a registration under one is refused (#5257).
    former_ids: tuple[str, ...] = ()
    can: frozenset[Can] = field(default=frozenset())


#: Every product, in the order a list of them is shown.
SUITE_PRODUCTS: tuple[SuiteProduct, ...] = (
    SuiteProduct(
        id="opencti",
        name="OpenCTI",
        role=Role.THREAT_INTELLIGENCE,
        supported_since="7.260306.0",
        can=frozenset(
            {
                Can.PUBLISH_DASHBOARDS,
                Can.OPEN_LINKS,
                Can.WRITE_LIVE,
                Can.REPORT_COMPONENT_VERSIONS,
                Can.KNOW_SUBJECTS,
            }
        ),
    ),
    SuiteProduct(
        id="openaev",
        name="OpenAEV",
        role=Role.EXPOSURE_VALIDATION,
        supported_since="2.4.0",
        former_ids=("openbas",),
        can=frozenset({Can.PUBLISH_DASHBOARDS, Can.OPEN_LINKS}),
    ),
    SuiteProduct(
        id="opencrq",
        name="OpenCRQ",
        role=Role.RISK_QUANTIFICATION,
        supported_since="0.261120.0",
        former_ids=("opengrc",),
    ),
)

#: The id of every product, in order.
PRODUCT_IDS: tuple[ProductId, ...] = get_args(ProductId)
#: Id -> the name a person reads.
PRODUCT_NAMES: MappingProxyType[str, str] = MappingProxyType({p.id: p.name for p in SUITE_PRODUCTS})

_BY_ROLE = MappingProxyType({p.role: p for p in SUITE_PRODUCTS})


def product_name(product_id: str) -> str:
    """The name of *product_id*, or the id itself when it is no product of the suite."""
    return PRODUCT_NAMES.get(product_id, product_id)


def products_with(ability: Can) -> tuple[ProductId, ...]:
    """The ids of the products that have *ability*, in order."""
    return tuple(p.id for p in SUITE_PRODUCTS if ability in p.can)


def product_for(role: Role) -> SuiteProduct:
    """The product that holds *role*."""
    return _BY_ROLE[role]
