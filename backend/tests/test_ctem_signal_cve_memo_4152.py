# SPDX-License-Identifier: Apache-2.0

"""The OpenCTI lookup of the signal CVEs is reused across view builds (#4152).

On ctem.one (build 8159f94, 1,941 members) the signals step was the slowest of a warm case view
build, 2.3 s after the products answered: the lookup resolved the viewer's OpenCTI credentials and
read the Vulnerabilities and their remediations at every build. It is now held per viewer, OpenCTI
and CVE set, served stale while read again in the background, never kept when OpenCTI failed.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session


class _Session:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(source, "_signal_cve_memo", {})
    monkeypatch.setattr(source, "_SIGNAL_CVE_REFRESHES", {})
    monkeypatch.setattr(own_session, "open_session", _Session)

    async def creds(db, user_id, provider):
        return "https://opencti.example", {"Authorization": f"Bearer {user_id}"}

    monkeypatch.setattr(source, "_viewer_creds", creds)


def _lookups(monkeypatch, answers: list) -> list[list[str]]:
    asked: list[list[str]] = []

    async def lookup(base_url, headers, wanted):
        asked.append(list(wanted))
        return answers.pop(0)

    monkeypatch.setattr(source, "_lookup_signal_cves", lookup)
    return asked


def _enriched(monkeypatch) -> list[tuple]:
    seen: list[tuple] = []

    def enrich(issues, cves, vulns, remediations=()):
        seen.append((list(vulns), list(remediations)))
        return issues

    monkeypatch.setattr(source, "enrich_signal_issues", enrich)
    return seen


class _Issue:
    def __init__(self, member_id: str) -> None:
        self.member_id = member_id


def test_the_key_names_the_viewer_the_opencti_and_the_cve_set() -> None:
    a = source.signal_cve_key("u1", "https://o", ["CVE-1", "cve-2"])
    assert a == source.signal_cve_key("u1", "https://o", ["CVE-2", "CVE-1"])
    assert a != source.signal_cve_key("u2", "https://o", ["CVE-1", "CVE-2"])
    assert a != source.signal_cve_key("u1", "https://other", ["CVE-1", "CVE-2"])
    assert a != source.signal_cve_key("u1", "https://o", ["CVE-1"])


@pytest.mark.asyncio
async def test_a_fresh_lookup_answers_the_next_build_without_reading_opencti(monkeypatch) -> None:
    asked = _lookups(monkeypatch, [([{"id": "v1"}], [{"id": "r1"}])])
    seen = _enriched(monkeypatch)
    cves = {"signal:1": ["CVE-2026-1"]}
    for _ in range(2):
        await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    assert asked == [["CVE-2026-1"]]
    assert seen == [([{"id": "v1"}], [{"id": "r1"}])] * 2


@pytest.mark.asyncio
async def test_a_stale_lookup_answers_while_it_is_read_again(monkeypatch) -> None:
    asked = _lookups(monkeypatch, [([{"id": "v1"}], []), ([{"id": "v2"}], [])])
    seen = _enriched(monkeypatch)
    monkeypatch.setattr(source, "_SIGNAL_CVE_MEMO_SECONDS", 0.0)
    monkeypatch.setattr(source, "_SIGNAL_CVE_STALE_SECONDS", 60.0)
    cves = {"signal:1": ["CVE-2026-1"]}
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    assert seen[1] == ([{"id": "v1"}], [])  # the held one answered
    await asyncio.gather(*list(source._SIGNAL_CVE_REFRESHES.values()))
    assert len(asked) == 2
    key = source.signal_cve_key("u1", "https://opencti.example", ["CVE-2026-1"])
    assert source._signal_cve_memo[key][1] == ([{"id": "v2"}], [])


@pytest.mark.asyncio
async def test_a_failed_lookup_is_never_kept(monkeypatch) -> None:
    asked = _lookups(monkeypatch, [None, ([{"id": "v1"}], [])])
    seen = _enriched(monkeypatch)
    cves = {"signal:1": ["CVE-2026-1"]}
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    assert len(asked) == 2
    assert seen == [([], []), ([{"id": "v1"}], [])]


@pytest.mark.asyncio
async def test_a_viewer_without_opencti_is_not_looked_up(monkeypatch) -> None:
    asked = _lookups(monkeypatch, [])
    seen = _enriched(monkeypatch)

    async def none(db, user_id, provider):
        return None

    monkeypatch.setattr(source, "_viewer_creds", none)
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], {"signal:1": ["CVE-2026-1"]})
    assert asked == []
    assert seen == [([], [])]


@pytest.mark.asyncio
async def test_a_lookup_from_opencti_releases_the_connection_first(monkeypatch) -> None:
    order: list[str] = []

    async def release(db):
        order.append("release")

    async def lookup(base_url, headers, wanted):
        order.append("lookup")
        return [{"id": "v1"}], []

    monkeypatch.setattr(source, "release_before_network", release)
    monkeypatch.setattr(source, "_lookup_signal_cves", lookup)
    _enriched(monkeypatch)
    cves = {"signal:1": ["CVE-2026-1"]}
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    await source._enrich_signals(object(), "u1", [_Issue("signal:1")], cves)
    assert order == ["release", "lookup"]  # a memo hit touches neither the pool nor OpenCTI
