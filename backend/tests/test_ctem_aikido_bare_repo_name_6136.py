# SPDX-License-Identifier: Apache-2.0
"""#6136: an Aikido delivery naming its repository by bare name resolves to the owner/name inventory row.

The issue detail (#5596) answers ``code_repo_name="connectors"`` next to ``code_repo_id``; #5579 read no
id once a name was present, so the ``owner/name`` the GitHub sync names the row with was never written
and every Aikido signal parked ``subject_unresolved``. Now the id is read for a bare name, a failed read
falls back to the one non-fork repository of that name, an ambiguity is named, a container's linked
code repository (``linked_code_repo_id``) is added, and a boot repair decides the parked signals again.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

import pytest

from app.integrations.providers.aikido import repo_names as names
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_listeners as listeners
from app.services.organization import profile as oc

TODAY = date(2026, 12, 18)


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    names.clear_cache()


class _Reader:
    def __init__(self, answers: dict[str, Mapping[str, Any] | None]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def __call__(self, _integration_id: str, path: str) -> Mapping[str, Any] | None:
        self.asked.append(path)
        return self.answers.get(path)


def _delivery(**body: Any) -> dict[str, Any]:
    return {
        "event_type": "issue.open.created",
        "payload": {"id": 1418672846, "type": "open_source", "affected_package": "lodash", **body},
    }


def _repo(name: str, *, tags: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "source": "github",
        "category": "source_code",
        "subcategory": "code_repository",
        "tags": tags or [],
    }


def _profile(*repos: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [
                {"name": "Product source code", "criticality": "critical", "asset_names": [r["name"] for r in repos]}
            ],
            "assets_exposure": list(repos),
        }
    )


def _facts(fields: Mapping[str, Any]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="code_flaw",
        lens="inside",
        subject_kind="code",
        subject_ref=str(fields["ref"]),
        source_provider="aikido",
        source_external_id=str(fields["external_id"]),
        evidence=dict(fields["evidence"]),
    )


async def _signal(payload: dict[str, Any], reader: _Reader) -> dict[str, Any]:
    matched = listeners.match("aikido", "issue_open_created", payload)
    assert matched is not None
    fields = matched[1]
    await names.enrich(fields, payload, "int-1", read=reader)
    return fields


BARE = {"code_repo_name": "connectors", "code_repo_id": 1915175}
DETAIL = {
    "/repositories/code/1915175": {"id": 1915175, "name": "connectors", "url": "https://github.com/Org/connectors"}
}


async def test_a_bare_name_with_its_id_resolves_to_owner_name_first() -> None:
    """Acceptance 1."""
    reader = _Reader(DETAIL)
    fields = await _signal(_delivery(**BARE), reader)
    assets = fields["evidence"]["assets"]
    assert assets[0] == "Org/connectors"
    assert "connectors" in assets and "1915175" in assets
    assert fields["evidence"]["code_repo_name"] == "Org/connectors"
    assert names.BARE_REPOSITORY_EVIDENCE not in fields["evidence"]
    decision = gate.decide(_profile(_repo("Org/connectors")), _facts(fields), today=TODAY)
    assert decision.record.get("reason_code") != "subject_unresolved"


async def test_a_bare_ref_becomes_the_owner_name() -> None:
    reader = _Reader(DETAIL)
    payload = _delivery(**BARE)
    matched = listeners.match("aikido", "issue_open_created", payload)
    assert matched is not None
    fields = matched[1]
    fields["ref"] = "connectors"
    await names.enrich(fields, payload, "int-1", read=reader)
    assert fields["ref"] == "Org/connectors"


async def test_a_failed_read_falls_back_to_the_one_repository_of_that_name() -> None:
    """Acceptance 2."""
    fields = await _signal(_delivery(**BARE), _Reader({}))
    assert fields["evidence"][names.BARE_REPOSITORY_EVIDENCE] == ["connectors"]
    decision = gate.decide(_profile(_repo("Org/connectors"), _repo("Org/other")), _facts(fields), today=TODAY)
    assert decision.record.get("reason_code") != "subject_unresolved"


async def test_two_repositories_of_that_name_stay_unresolved_and_say_why() -> None:
    """Acceptance 3."""
    fields = await _signal(_delivery(**BARE), _Reader({}))
    decision = gate.decide(_profile(_repo("OrgA/connectors"), _repo("OrgB/connectors")), _facts(fields), today=TODAY)
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "subject_unresolved"
    assert "ambiguous repository name: connectors (OrgA/connectors, OrgB/connectors)" in decision.reason
    assert decision.record["reason_params"]["ambiguous_repositories"] == 1


async def test_a_fork_is_never_the_fallback() -> None:
    """Acceptance 4."""
    fields = await _signal(_delivery(**BARE), _Reader({}))
    decision = gate.decide(_profile(_repo("Org/connectors", tags=["fork"])), _facts(fields), today=TODAY)
    assert decision.record["reason_code"] == "subject_unresolved"
    resolution = gate.resolve(_profile(_repo("Org/connectors", tags=["fork"])), _facts(fields))
    assert resolution.ambiguous_repositories == []


async def test_an_owner_name_delivery_keeps_its_name() -> None:
    """Acceptance 5; the detail is read for its branch alone (#7583)."""
    reader = _Reader(DETAIL)
    fields = await _signal(_delivery(code_repo_name="Org/connectors", code_repo_id=1915175), reader)
    assert reader.asked == ["/repositories/code/1915175"]
    assert fields["evidence"]["assets"] == ["Org/connectors", "1915175"]


async def test_a_container_adds_its_linked_code_repository_only_when_aikido_names_it() -> None:
    reader = _Reader(
        {
            "/containers/2537407": {
                "id": 2537407,
                "name": "opencti/connector-misp-intel",
                "linked_code_repo_id": "1915175",
            },
            **DETAIL,
        }
    )
    payload = _delivery(container_repo_name="opencti/connector-misp-intel", container_repo_id=2537407)
    fields = await _signal(payload, reader)
    assert fields["evidence"]["assets"][0] == "Org/connectors"
    assert "opencti/connector-misp-intel" in fields["evidence"]["assets"]
    names.clear_cache()
    unlinked = _Reader(
        {"/containers/2537407": {"id": 2537407, "name": "opencti/connector-misp-intel", "linked_code_repo_id": None}}
    )
    fields = await _signal(payload, unlinked)
    assert fields["evidence"]["assets"][0] == "opencti/connector-misp-intel"
    assert unlinked.asked == ["/containers/2537407"]


async def test_a_container_next_to_an_owner_name_code_repository_reads_nothing() -> None:
    reader = _Reader({})
    await _signal(_delivery(code_repo_name="Org/connectors", container_repo_name="img", container_repo_id=5), reader)
    assert reader.asked == []


API_URL = "https://api.github.com/repos/Org/connectors"


def test_an_api_url_next_to_the_web_url_gives_owner_name() -> None:
    """Reopen acceptance 1: Aikido answers the forge API URL in its first URL field."""
    detail = {"id": 1915175, "name": "connectors", "url": API_URL, "html_url": "https://github.com/Org/connectors"}
    assert names.repository_name(detail) == "Org/connectors"


def test_an_api_url_alone_gives_owner_name() -> None:
    """Reopen acceptance 2."""
    assert names.repository_name({"id": 1915175, "name": "connectors", "url": API_URL}) == "Org/connectors"
    assert names.repository_name({"repo_url": "https://github.example.com/api/v3/repos/Org/connectors"}) == (
        "Org/connectors"
    )


def test_a_name_never_starts_with_an_api_segment() -> None:
    assert names.repository_name({"url": "https://gitlab.com/api/v4/projects/42", "name": "connectors"}) == (
        "connectors"
    )
    assert names.repository_name({"full_name": "repos/Org/connectors"}) == "Org/connectors"
    assert names.repository_name({"name": "repos/x"}) == ""
    assert names.repository_name({"web_url": "https://gitlab.com/group/sub/connectors", "url": API_URL}) == (
        "group/sub/connectors"
    )
    assert names.is_api_repository_name("repos/Org/connectors")
    assert not names.is_api_repository_name("Org/connectors")


async def test_a_live_delivery_whose_detail_answers_an_api_url_resolves_to_owner_name() -> None:
    reader = _Reader({"/repositories/code/1915175": {"id": 1915175, "name": "connectors", "url": API_URL}})
    fields = await _signal(_delivery(**BARE), reader)
    assert fields["evidence"]["assets"][0] == "Org/connectors"
    assert fields["evidence"]["code_repo_name"] == "Org/connectors"
    assert not any(str(a).startswith("repos/") for a in fields["evidence"]["assets"])
    decision = gate.decide(_profile(_repo("Org/connectors")), _facts(fields), today=TODAY)
    assert decision.record.get("reason_code") != "subject_unresolved"
