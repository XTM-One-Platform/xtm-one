"""A team as the instance default case owner, stored at organization scope (#4963).

The default case owner (``case_default_owner`` of the organization profile, seeded by
``CTEM_CASE_DEFAULT_OWNER``) may name a platform group: the case is that team's, led by
its first active manager. The decider fallback routes to the decide group as a team when
exactly one group decides. A change of the setting moves the owner fingerprint, so the
next sweep routes the open fallback cases again, and writes one audit entry.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import case_owner as owner_of
from app.services.organization import profile as oc

LEAD = uuid.uuid4()
MEMBER = uuid.uuid4()
SOC = owner_of.Team(uuid.uuid4(), "SOC team")


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Result:
    def __init__(self, rows: Any) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return list(self.rows)

    def scalar_one_or_none(self) -> Any:
        return self.rows


class Session:
    """Answers the reads in order."""

    def __init__(self, *reads: Any, fail: bool = False) -> None:
        self.reads = list(reads)
        self.fail = fail

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def execute(self, _statement: object) -> _Result:
        if self.fail:
            raise RuntimeError("unavailable")
        return _Result(self.reads.pop(0) if self.reads else [])


@pytest.mark.asyncio
async def test_a_group_as_the_default_owner_routes_to_that_team_alone() -> None:
    db = Session([(SOC.id, "SOC team")], [(SOC.id, "SOC team", LEAD)], [])
    route = await owner_of._default_route(cast("Any", db), "SOC  Team")
    # One owner (#5271): the team, no person next to it.
    assert route.owner is None and route.team == SOC and route.reason == owner_of.FROM_DEFAULT
    assert route.fallback is True
    basis = json.loads(route.evidence())["basis"]
    assert basis["kind"] == "default" and basis["team"] == {"id": str(SOC.id), "name": "SOC team"}


@pytest.mark.asyncio
async def test_an_email_default_still_routes_to_the_account_and_an_unknown_text_to_nobody() -> None:
    db = Session([(MEMBER, "soc@example.com")], [])  # users, then groups
    assert await owner_of._default_route(cast("Any", db), "SOC@example.com") == owner_of.Route(
        MEMBER, owner_of.FROM_DEFAULT
    )
    assert await owner_of._default_route(cast("Any", Session([])), "no such team") == owner_of.Route()
    assert await owner_of._default_route(cast("Any", Session()), "") == owner_of.Route()


def test_the_stored_setting_wins_and_the_variable_seeds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_CASE_DEFAULT_OWNER", "Seed@example.com")
    assert owner_of.default_owner_of("") == "seed@example.com"
    assert owner_of.default_owner_of(None) == "seed@example.com"
    assert owner_of.default_owner_of(" SOC  team ") == "soc team"


@pytest.mark.asyncio
async def test_the_default_owner_reads_the_profile_and_falls_back_to_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_CASE_DEFAULT_OWNER", "seed@example.com")
    stored = SimpleNamespace(profile={"case_default_owner": "SOC team"})
    assert await owner_of.default_owner(cast("Any", Session(stored)), uuid.uuid4()) == "soc team"
    never_set = SimpleNamespace(profile={})
    assert await owner_of.default_owner(cast("Any", Session(never_set)), uuid.uuid4()) == "seed@example.com"
    assert await owner_of.default_owner(cast("Any", Session(None)), uuid.uuid4()) == "seed@example.com"
    assert await owner_of.default_owner(cast("Any", Session(fail=True)), uuid.uuid4()) == "seed@example.com"


@pytest.mark.asyncio
async def test_route_case_reads_the_default_team(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_decider(_db: Any) -> tuple[Any, ...]:
        raise AssertionError("the default owner answers before the decider")

    monkeypatch.setattr(owner_of, "decider_owner", no_decider)
    gid = SOC.id
    db = Session(
        [(gid, "SOC team")],  # the group the default names (no email: no user read)
        [],  # managers of the group
        [(gid, "SOC team", MEMBER)],  # members
    )
    route = await owner_of.route_case(cast("Any", db), None, [], default="soc team")
    assert route.owner is None and route.team == owner_of.Team(gid, "SOC team")
    assert route.reason == owner_of.FROM_DEFAULT


def test_one_decide_group_is_a_team_and_several_are_not() -> None:
    teams = {"soc team": SOC}
    assert owner_of.decide_team([(SOC.id, "SOC team"), (SOC.id, "SOC team")], teams) == SOC
    other = uuid.uuid4()
    assert owner_of.decide_team([(SOC.id, "SOC team"), (other, "Risk")], teams) is None
    assert owner_of.decide_team([], teams) is None
    # A name another group holds: never a team it does not decide for.
    assert owner_of.decide_team([(other, "SOC team")], teams) is None


@pytest.mark.asyncio
async def test_route_case_routes_to_the_decide_team(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    how = "fallback: CTEM decider (decide group member, first of 2 by account creation)"
    route = await owner_of.route_case(cast("Any", Session()), None, [], decider=(None, how, SOC))
    assert route == owner_of.Route(None, how, team=SOC) and route.team_id == SOC.id
    # A decider read of before #4963 (two values) still routes to the person.
    legacy = await owner_of.route_case(cast("Any", Session()), None, [], decider=(LEAD, how))
    assert legacy == owner_of.Route(LEAD, how)


def test_a_change_of_the_default_owner_moves_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    owners = [("asset_group", "g1", MEMBER, None)]
    base = owner_of.fingerprint_of(owners, "")
    assert owner_of.fingerprint_of(owners, None) == base
    assert owner_of.fingerprint_of(owners, "SOC team") != base
    # Spacing and case of the setting never move it.
    assert owner_of.fingerprint_of(owners, " soc  TEAM ") == owner_of.fingerprint_of(owners, "SOC team")


def test_the_setting_is_a_profile_field_kept_out_of_the_agent_block() -> None:
    profile = oc.parse_profile({"name": "Acme", "case_default_owner": "SOC team"})
    assert profile.case_default_owner == "SOC team"
    assert oc.OrganizationProfile().case_default_owner == ""
    assert "case_default_owner" in oc.EXPOSURE_FIELDS
    assert "case_default_owner" not in dict(oc.CONTRACT_FIELDS)
    assert "case_default_owner" not in oc.agent_dump(profile)


@pytest.mark.asyncio
async def test_a_change_of_the_setting_writes_one_audit_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import organization_profile as api
    from app.services import audit

    written: list[dict[str, Any]] = []

    async def log(_db: Any, **kw: Any) -> None:
        written.append(kw)

    monkeypatch.setattr(audit, "log_audit", log)
    admin = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com")
    profile = SimpleNamespace(case_default_owner="SOC team")
    await api._audit_default_owner(cast("Any", None), cast("Any", admin), {"case_default_owner": ""}, profile)
    assert len(written) == 1
    assert written[0]["details"] == {"field": "case_default_owner", "old": "", "new": "SOC team"}
    assert written[0]["entity_type"] == "ctem_settings"
    # The same value saved again writes nothing.
    await api._audit_default_owner(cast("Any", None), cast("Any", admin), {"case_default_owner": "SOC team"}, profile)
    assert len(written) == 1
