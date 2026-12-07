"""The CTEM matcher at production scale (#4152): the stack is indexed once, never scanned per node.

A view build of an organization with ~8,000 software matched 45 stack Software and 3,000
remediating Software relations by scanning the whole stack for each node (``_stack_matches``):
6-23 s of the "products" step on ctem.one. ``StackMatcher`` answers what ``_stack_matches``
answers, from an index built once. No DB, no network: pure functions.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from app.services import ctem_cases_source as source
from app.services import ctem_metrics_collector as collector
from app.services import organization_software_store as sw


def _entry(product: str, **fields: Any) -> dict[str, Any]:
    software = {"vendor": "", "product": product, "cpe": "", "versions": [], **fields}
    return sw.matcher_entries([software])[0]


SMALL_STACK = [
    _entry("Exchange Server", vendor="Microsoft", cpe="cpe:2.3:a:microsoft:exchange_server:2019"),
    _entry("FortiOS", vendor="Fortinet"),
    _entry("minio", purl="pkg:pypi/minio", versions=["7.2.7"]),
    _entry("minio", vendor="minio"),
    _entry("orion", vendor="solarwinds", os_families=["macos"]),
    _entry("orion"),
]

NODES = [
    {"name": "whatever", "cpe": "CPE:2.3:A:MICROSOFT:EXCHANGE_SERVER:2019"},
    {"name": "fortios", "vendor": "Fortinet"},
    {"name": "FortiOS", "vendor": "Other"},
    {"name": "FortiOS", "cpe": "cpe:2.3:o:other:fortios:7.0"},
    {"name": "minio", "vendor": "minio", "cpe": "cpe:2.3:a:minio:minio:*:*:*:*:*:*:*:*"},
    {"name": "minio"},
    {"name": "orion", "cpe": "cpe:2.3:a:solarwinds:orion:2020.2:*:*:*:*:windows:*:*"},
    {"name": "Orion", "vendor": "solarwinds"},
    {"name": " exchange server ", "vendor": "microsoft"},
    {"name": "nginx"},
    {},
]


@pytest.mark.parametrize("node", NODES)
def test_the_indexed_matcher_answers_what_the_scan_answers(node: dict[str, Any]) -> None:
    assert collector.StackMatcher(SMALL_STACK)(node) == collector._stack_matches(node, SMALL_STACK)


def test_a_cpe_match_wins_over_an_earlier_name_entry() -> None:
    stack = [_entry("tomcat", vendor="other"), _entry("tomcat", vendor="apache", cpe="cpe:2.3:a:apache:tomcat:9")]
    node = {"name": "tomcat", "vendor": "apache", "cpe": "cpe:2.3:a:apache:tomcat:9"}
    assert collector.StackMatcher(stack)(node) == collector._stack_matches(node, stack) == stack[1]["label"]


def _production_stack(size: int = 8021) -> list[dict[str, Any]]:
    software = [
        {"vendor": f"vendor{i % 400}", "product": f"product {i}", "cpe": "", "versions": [f"{i % 7}.0"]}
        for i in range(size)
    ]
    return sw.matcher_entries(software)


def test_the_issue_build_of_a_production_sized_organization_takes_under_a_second() -> None:
    stack = _production_stack()
    software = [
        {"id": f"sw{i}", "name": f"product {i * 97}", "vendor": f"vendor{(i * 97) % 400}", "version": f"{i % 7}.0"}
        for i in range(45)
    ]
    relations = [{"from": {"id": f"sw{i % 45}"}, "to": {"id": f"v{i}", "name": f"CVE-2026-{i}"}} for i in range(1382)]
    fixes = [
        {
            "from": {"name": f"product {(i % 45) * 97} {i % 9}.1", "vendor": f"vendor{((i % 45) * 97) % 400}"},
            "to": {"id": f"v{i % 1382}"},
        }
        for i in range(3000)
    ]
    started = time.perf_counter()
    issues = source.opencti_issues(software, stack, relations, [], fixes)
    elapsed = time.perf_counter() - started
    assert len(issues) == 1382
    assert any(i.fixed_version for i in issues)
    assert elapsed < 1.0, f"opencti_issues took {elapsed:.2f} s at 8,021 software"
