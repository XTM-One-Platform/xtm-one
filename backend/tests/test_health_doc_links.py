# SPDX-License-Identifier: Apache-2.0

"""The Documentation link of every health finding opens the platform health page of the public docs (#1348).

Before #1348 the checks stored ``/docs/administration/health#...``, a path the
browser resolved against the platform host, which has no ``/docs`` route: every
link answered "Page not found". A link is now absolute, on the public
documentation; a link stored before is resolved when the findings API reads it.
The platform health page has no section per checker, so a link names the page.
"""

from __future__ import annotations

import pytest

from app.core.docs_links import DOCS_BASE_URL, absolute_docs_link, docs_url
from app.services.health import agent_checks, openaev_checks, opencrq_checks, opencti_checks, platform_checks

CHECK_MODULES = (agent_checks, openaev_checks, opencrq_checks, opencti_checks, platform_checks)

HEALTH_PAGE = "https://filigran.io/docs/xtm-one/administer/platform-health/"


@pytest.mark.parametrize("module", CHECK_MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_every_check_links_the_platform_health_page(module):
    assert module.DOC_LINK == HEALTH_PAGE


@pytest.mark.parametrize("module", CHECK_MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_no_check_links_a_path_of_the_platform_host(module):
    assert module.DOC_LINK.startswith(DOCS_BASE_URL)
    assert module.DOC_LINK.startswith("https://")


def test_docs_url_is_the_directory_form():
    assert docs_url("xtm-one/administer/platform-health") == HEALTH_PAGE
    assert docs_url("xtm-one/administer/platform-health.md") == HEALTH_PAGE
    assert docs_url("xtm-one/administer/platform-health", "read-a-cycle") == f"{HEALTH_PAGE}#read-a-cycle"


@pytest.mark.parametrize(
    ("stored", "served"),
    [
        ("/docs/administration/health#openaev-checks", HEALTH_PAGE),
        ("/docs/administration/platform-health#agent-checks", HEALTH_PAGE),
        ("/docs/xtm-one/use/chat#start", "https://filigran.io/docs/xtm-one/use/chat/#start"),
        ("", ""),
        (HEALTH_PAGE, HEALTH_PAGE),
    ],
)
def test_a_link_stored_before_1348_is_served_absolute(stored, served):
    assert absolute_docs_link(stored) == served
