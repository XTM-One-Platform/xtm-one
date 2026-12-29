# SPDX-License-Identifier: Apache-2.0

"""#6750: the affected ranges a source states for a flaw, from OpenCTI to the gate and the case."""

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import _common as opencti
from app.integrations.providers.opencti import cve_reads
from app.services import ctem_case_versions as case_versions
from app.services.ctem.assets import signal_facts


def _page(*rows: tuple[str, str], after: str | None = None) -> dict[str, Any]:
    edges = [{"node": {"from": {"name": name, "version": version}}} for name, version in rows]
    info = {"hasNextPage": after is not None, "endCursor": after}
    return {"stixCoreRelationships": {"pageInfo": info, "edges": edges}}


def _answers(monkeypatch: pytest.MonkeyPatch, *pages: tuple[Any, str | None]) -> list[Any]:
    asked: list[Any] = []

    async def _graphql(_client: Any, _url: str, _headers: Any, _query: str, variables: dict[str, Any]) -> Any:
        asked.append(variables.get("after"))
        return pages[len(asked) - 1]

    monkeypatch.setattr(opencti, "_graphql", _graphql)
    return asked


async def _read() -> Any:
    return await cve_reads.read_cve_ranges(None, "https://octi.example", {}, ["v1"])  # type: ignore[arg-type]


async def test_every_page_is_read_and_a_software_without_a_range_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _page(("OpenSSL 3.0.0", "<3.0.21"), ("OpenSSL", "*"), after="c1")
    asked = _answers(monkeypatch, (first, None), (_page(("OpenSSL 3.4.0", "<3.4.6")), None))
    assert await _read() == (("OpenSSL 3.0.0", "<3.0.21"), ("OpenSSL 3.4.0", "<3.4.6"))
    assert asked == [None, "c1"]


async def test_a_failed_page_is_not_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, (_page(("OpenSSL 3.0.0", "<3.0.21"), after="c1"), None), (None, "HTTP 502"))
    assert await _read() is None


async def test_a_list_past_the_bound_states_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cve_reads, "BULK_PAGED_RELATIONS_MAX", 1)
    _answers(monkeypatch, (_page(("OpenSSL 3.0.0", "<3.0.21"), after="c1"), None))
    assert await _read() == ()


async def test_several_flaws_state_ranges_only_when_each_does(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _page(("OpenSSL 3.0.0", "<3.0.21"), ("OpenSSL 3.4.0", "<3.4.6"))
    edges = page["stixCoreRelationships"]["edges"]
    for edge, target in zip(edges, ("v1", "v2"), strict=True):
        edge["node"]["to"] = {"id": target}
    _answers(monkeypatch, (page, None), (page, None))
    read = cve_reads.read_cve_ranges
    assert len(await read(None, "https://octi.example", {}, ["v1", "v2"]) or ()) == 2  # type: ignore[arg-type]
    assert await read(None, "https://octi.example", {}, ["v1", "v3"]) == ()  # type: ignore[arg-type]


def test_a_cut_evidence_list_states_nothing() -> None:
    evidence: dict[str, Any] = {"software_versions": ["macOS 0 (<27.2)"]}
    assert signal_facts.evidence_ranges(evidence) == [("macOS 0", "<27.2")]
    assert signal_facts.evidence_ranges({**evidence, "software_versions_total": 40}) == []


def _signal(cve: str, *ranges: tuple[str, str]) -> Any:
    decision = {"reconcile": {"affected_ranges": [list(r) for r in ranges]}}
    return SimpleNamespace(
        subject_kind="vulnerability", subject_ref=cve, subject_label=cve, evidence={}, decision=decision
    )


def test_a_case_reads_ranges_only_when_each_of_its_flaws_states_some() -> None:
    one = _signal("CVE-2026-0001", ("Node.js 24.0.0", "<24.22.1"))
    other = _signal("CVE-2026-0002", ("Node.js 24.0.0", "<24.23.0"))
    both = (("Node.js 24.0.0", "<24.22.1"), ("Node.js 24.0.0", "<24.23.0"))
    assert case_versions.stated_ranges([one, other]) == both
    # A version past the range of one flaw may still be affected by the one that states none.
    assert case_versions.stated_ranges([one, _signal("CVE-2026-0003")]) == ()
