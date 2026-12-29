"""The CTEM matcher at production scale (#4152): the stack is indexed once, never scanned per node.

A view build of an organization with ~8,000 software matched 45 stack Software and 3,000
remediating Software relations by scanning the whole stack for each node (``_stack_matches``):
6-23 s of the "products" step on ctem.one. ``StackMatcher`` answers what ``_stack_matches``
answers, from an index built once. No DB, no network: pure functions.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, SupportsIndex

import pytest

from app.services.ctem.cases import cases_source as source
from app.services.ctem.cases import stack_matcher
from app.services.ctem.reporting import metrics_collector as collector
from app.services.inventory import software_store as sw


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
    assert stack_matcher.StackMatcher(SMALL_STACK)(node) == collector._stack_matches(node, SMALL_STACK)


def test_a_cpe_match_wins_over_an_earlier_name_entry() -> None:
    stack = [_entry("tomcat", vendor="other"), _entry("tomcat", vendor="apache", cpe="cpe:2.3:a:apache:tomcat:9")]
    node = {"name": "tomcat", "vendor": "apache", "cpe": "cpe:2.3:a:apache:tomcat:9"}
    assert stack_matcher.StackMatcher(stack)(node) == collector._stack_matches(node, stack) == stack[1]["label"]


class _CountingStack(list[dict[str, Any]]):
    """A stack that counts its whole walks and its reads by index: the work a build does on it."""

    walks = 0
    reads = 0

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.walks += 1
        return super().__iter__()

    def __getitem__(self, index: SupportsIndex | slice) -> Any:
        self.reads += 1
        return super().__getitem__(index)


def _production_stack(size: int = 8021) -> list[dict[str, Any]]:
    software = [
        {"vendor": f"vendor{i % 400}", "product": f"product {i}", "cpe": "", "versions": [f"{i % 7}.0"]}
        for i in range(size)
    ]
    return sw.matcher_entries(software)


def test_the_issue_build_of_a_production_sized_organization_walks_the_stack_twice_not_per_node() -> None:
    """The stack is walked a constant number of times, never once per node (#4152, #4434).

    The bound is the work done, not the wall clock: a 1.0 s bound failed at 1.09 s on a loaded
    CI runner with no code change. A scan per node (``_stack_matches``) walks the stack once per
    Software and remediating Software, about 6,000 walks here; the indexed build walks it twice.
    """
    stack = _CountingStack(_production_stack())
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
    issues = source.opencti_issues(software, stack, relations, [], fixes)
    assert len(issues) == 1382
    assert any(i.fixed_version for i in issues)
    # Two walks: the label map and the matcher's index, each built once for the build.
    assert stack.walks <= 2, f"the stack was walked {stack.walks} times for {len(software) + len(fixes)} nodes"
    # A match reads only the entries sharing the node's CPE or name: one here, product names being
    # unique; a remediating Software is matched at most twice (as named, then without its version).
    assert stack.reads <= len(software) + 2 * len(fixes), f"{stack.reads} stack entries read by index"
