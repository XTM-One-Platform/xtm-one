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
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_aikido_bare_name_repair as repair
from app.services import ctem_aikido_repo_names as names
from app.services import ctem_scope_gate as gate
from app.services import ctem_signal_listeners as listeners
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


async def test_an_owner_name_delivery_reads_nothing() -> None:
    """Acceptance 5."""
    reader = _Reader(DETAIL)
    fields = await _signal(_delivery(code_repo_name="Org/connectors", code_repo_id=1915175), reader)
    assert reader.asked == []
    assert fields["evidence"]["assets"][0] == "Org/connectors"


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


def _row(evidence: dict[str, Any], state: str = "to_validate") -> Any:
    return SimpleNamespace(subject_ref="connectors", evidence=evidence, state=state)


async def test_the_boot_repair_refreshes_a_parked_signal_and_leaves_a_dismissed_one() -> None:
    """Acceptance 6: the parked signal of test 1 gains owner/name; the selection reads parked ones only."""
    parked_evidence = {
        "assets": ["connectors", "1915175", "opencti/connector-misp-intel", "2537407"],
        "code_repo_name": "connectors",
        "xtm_integration_id": "int-1",
    }
    assert repair.delivery_body(parked_evidence) == {"code_repo_name": "connectors", "code_repo_id": "1915175"}
    row = _row(dict(parked_evidence))
    assert await repair.refresh_evidence(row, read=_Reader(DETAIL)) is True
    assert row.evidence["assets"][0] == "Org/connectors"
    assert row.evidence["code_repo_name"] == "Org/connectors"
    names.clear_cache()
    # A second run finds nothing new: idempotent.
    assert await repair.refresh_evidence(row, read=_Reader(DETAIL)) is False


async def test_the_boot_repair_selects_parked_aikido_signals_only(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    class _Result:
        def scalars(self) -> list[Any]:
            return []

    class _Db:
        async def execute(self, statement: Any) -> _Result:
            seen.append(statement)
            return _Result()

    totals = await repair.redecide_parked(_Db())  # type: ignore[arg-type]
    assert totals == {"parked": 0, "refreshed": 0}
    sql = str(seen[0].compile(compile_kwargs={"literal_binds": True}))
    assert "'aikido'" in sql and "'to_validate'" in sql and "subject_unresolved" in sql
    assert "dismissed" not in sql


def test_the_boot_repair_runs_once_per_version_among_the_upgrade_repairs() -> None:
    from app.services import ctem_upgrade_repairs

    assert repair.UPGRADE_REPAIR_VERSION == "6136"
    assert "ctem-aikido-bare-name-repair" in [name for name, _ in ctem_upgrade_repairs._repairs()]
