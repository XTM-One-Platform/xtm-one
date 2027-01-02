# SPDX-License-Identifier: Apache-2.0

"""#7583: the flaws a code finding names, the branch of a source entry, and the branches a score covered there (pure)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.aikido import repo_names
from app.services.ctem.assets.settled_devices import Devices
from app.services.ctem.risks import advisory_names, new_facts
from app.services.ctem.risks.decision_subject import Member
from app.services.ctem.scoping import flaw_closes
from app.services.ctem.scoping.advisory_members import SOURCE_BRANCH_EVIDENCE
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals as ctem_signals

OWN, GHSA, CVE = "AIKIDO-2026-1", "GHSA-aaaa-bbbb-cccc", "CVE-2026-1001"


def _signal(kind: str = "code", **evidence: Any) -> Any:
    return SimpleNamespace(subject_kind=kind, subject_ref="xmllib", subject_label="xmllib", evidence=evidence)


@pytest.mark.parametrize(
    ("evidence", "flaws"),
    [
        ({"cve_id": OWN.lower()}, [{OWN}]),
        ({"advisory_id": "SNYK-JS-XMLLIB-1"}, [{"SNYK-JS-XMLLIB-1"}]),
        ({"ghsa_id": GHSA.lower(), "cve_id": CVE}, [{GHSA.upper(), CVE}]),
        ({"ghsa_id": GHSA, "cves": [CVE, "CVE-2026-1002"]}, [{CVE}, {"CVE-2026-1002"}, {GHSA.upper()}]),
        ({"cve_id": "CWE-79"}, []),
        ({"cve_id": "not known"}, []),
        ({"rule": "sql-injection"}, []),
    ],
)
def test_the_flaws_a_finding_names(evidence: dict[str, Any], flaws: list[set[str]]) -> None:
    assert [set(flaw) for flaw in advisory_names.flaws_of(_signal(**evidence))] == flaws


def test_a_signal_that_is_no_code_finding_names_none() -> None:
    assert advisory_names.flaws_of(_signal("asset", cve_id=CVE)) == ()
    assert new_facts.hold_rule(_signal("asset")) == "devices" and new_facts.hold_rule(_signal()) == "flaws"


def _member(signal: str, repository: str) -> Member:
    return Member(("code", "xmllib"), frozenset(), Devices((repository, "1")), {}, signal=signal)


def test_a_branch_only_listed_counts_when_the_case_has_one_repository() -> None:
    record = {"signals": [{"id": "s1", "branch": "main"}, {"id": "s2", "branch": "dev"}], "branches": ["next"]}
    one, two = _member("s1", "org/app"), _member("s2", "org/site")
    there = frozenset({"org/app"})
    assert flaw_closes.covered_there(record, [one], there) == {"main", "dev", "next"}
    assert flaw_closes.covered_there(record, [one, two], there) == {"main"}
    assert flaw_closes.covered_there(record, [two], there) == set()
    assert flaw_closes.covered_there(None, [one], there) == set()


@pytest.mark.parametrize(("detail", "branch"), [({"branch": " support/1.x "}, "support/1.x"), ({}, None)])
async def test_the_branch_of_an_entry_is_read_with_its_name(detail: dict[str, Any], branch: str | None) -> None:
    repo_names.clear_cache()
    asked: list[str] = []

    async def read(_integration: str, path: str) -> dict[str, Any]:
        asked.append(path)
        return {"name": "app", "url": "https://github.com/Org/app", **detail}

    payload = {"event_type": "issue.open.created", "payload": {"id": 1, "type": "open_source", "code_repo_id": 7}}
    for _ in range(2):
        matched = listeners.match("aikido", "issue_open_created", payload)
        assert matched is not None
        await repo_names.enrich(matched[1], payload, "int-1", read=read)
        assert matched[1]["evidence"].get(SOURCE_BRANCH_EVIDENCE) == branch
    assert asked == ["/repositories/code/7"]
    repo_names.clear_cache()


@pytest.mark.parametrize("answer", [{"name": "renamed", "branch": "support/1.x"}, None])
async def test_a_delivery_naming_its_repository_has_its_branch_read_and_keeps_its_name(
    answer: dict[str, Any] | None,
) -> None:
    repo_names.clear_cache()

    async def read(_integration: str, _path: str) -> dict[str, Any] | None:
        return answer

    body = {"id": 1, "type": "open_source", "code_repo_id": 7, "code_repo_name": "Org/app"}
    payload = {"event_type": "issue.open.created", "payload": body}
    matched = listeners.match("aikido", "issue_open_created", payload)
    assert matched is not None
    await repo_names.enrich(matched[1], payload, "int-1", read=read)
    evidence = matched[1]["evidence"]
    assert evidence.get(SOURCE_BRANCH_EVIDENCE) == (answer or {}).get("branch")
    assert evidence["code_repo_name"] == "Org/app" and evidence["assets"] == ["Org/app", "7"]
    assert repo_names.UNRESOLVED_IDS_EVIDENCE not in evidence
    repo_names.clear_cache()


@pytest.mark.parametrize(
    ("entry", "answer", "kept"),
    [
        (7, None, "support/1.x"),
        (7, {"name": "app"}, "support/1.x"),
        (7, {"name": "app", "branch": "support/2.x"}, "support/2.x"),
        (8, None, None),
    ],
    ids=["read failed", "no branch given", "another branch given", "another entry"],
)
@pytest.mark.parametrize("oversized", [False, True])
async def test_a_new_sighting_keeps_the_branch_read_before_on_the_same_entry(
    entry: int, answer: dict[str, Any] | None, kept: str | None, oversized: bool
) -> None:
    async def seen(code_id: int, detail: dict[str, Any] | None) -> dict[str, Any]:
        repo_names.clear_cache()

        async def read(_integration: str, _path: str) -> dict[str, Any] | None:
            return detail

        body = {"id": 1, "type": "open_source", "code_repo_id": code_id, "code_repo_name": "Org/app"}
        payload = {"event_type": "issue.open.created", "payload": body}
        matched = listeners.match("aikido", "issue_open_created", payload)
        assert matched is not None
        await repo_names.enrich(matched[1], payload, "int-1", read=read)
        evidence: dict[str, Any] = matched[1]["evidence"]
        return evidence

    before = await seen(7, {"name": "app", "branch": "support/1.x"})
    again = await seen(entry, answer)
    if oversized:
        again["text"] = "x" * ctem_signals.MAX_EVIDENCE_CHARS
    assert ctem_signals.merge_evidence(before, again).get(SOURCE_BRANCH_EVIDENCE) == kept
    repo_names.clear_cache()
