"""The owner a CTEM case is routed to (#1736 slice 3, #2452, #2560, #5148).

The majority effective owner of the case's assets (users and groups by reference,
primary assets never count), the tie on criticality, the default then the decider,
and the sweep's capped re-routing.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.assets import signal_assets
from app.services.ctem.cases import case_owner as owner_of
from app.services.inventory import asset_owners
from app.services.inventory.asset_owners import EffectiveOwner, GroupOwner, OwnerRef

IT = uuid.uuid4()
CLOUD = uuid.uuid4()
RISK = uuid.uuid4()
DEFAULT = uuid.uuid4()
EMPLOYEE = uuid.uuid4()
USERS = {
    "it@example.com": IT,
    "cloud@example.com": CLOUD,
    "risk@example.com": RISK,
    "default@example.com": DEFAULT,
    "abdulaziz@example.com": EMPLOYEE,
}
IT_REF = OwnerRef(user_id=IT)
CLOUD_REF = OwnerRef(user_id=CLOUD)
RISK_REF = OwnerRef(user_id=RISK)
PAYMENTS_REF = OwnerRef(group_id=uuid.uuid4())


def _signal(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        organization_id=uuid.uuid4(),
        subject_kind="asset",
        subject_ref="Web-01",
        decision={
            "scope": {
                "sources": [
                    {"from": "asset", "name": "db-02 ", "criticality": "high"},
                    {"from": "asset_group", "name": "web-01", "criticality": "high"},
                    {"from": "primary_asset", "name": "Customer portal", "criticality": "critical"},
                ]
            }
        },
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_asset_names_reads_the_subject_then_the_asset_sources() -> None:
    assert signal_assets.asset_names(_signal()) == ["web-01", "db-02"]
    assert signal_assets.asset_names(_signal(subject_kind="software", decision=None)) == []
    assert signal_assets.asset_names(_signal(subject_kind="software", decision={"scope": "bad"})) == []


def _eff(ref: OwnerRef | None, origin: str | None, via: str = "") -> EffectiveOwner:
    group = GroupOwner(uuid.uuid4(), via, 10, ref) if via else None
    return EffectiveOwner(ref, origin, group)


def test_the_owner_holding_most_assets_takes_the_case_and_the_others_contribute() -> None:
    # #5148: each asset's effective owner counts once; primary assets are no input at all.
    owners = {
        **{uuid.uuid4(): _eff(IT_REF, "asset_group", "All endpoints") for _ in range(5)},
        **{uuid.uuid4(): _eff(CLOUD_REF, "asset_group", "OVHCloud Servers") for _ in range(2)},
    }
    choice = owner_of.pick_case_owner(owners, {})
    assert choice is not None and choice.owner.owner == IT_REF and choice.owner.assets == 5
    assert [h.owner for h in choice.contributors] == [CLOUD_REF]
    route = owner_of.route_of(choice, {}, affected=7)
    assert route.owner == IT
    assert route.reason == "asset group: All endpoints (5 of 7 devices of the case)"
    assert route.contributors == (("user", CLOUD, "asset group: OVHCloud Servers"),)
    assert route.fallback is False
    evidence = json.loads(route.evidence())
    assert evidence["route"] == owner_of.ROUTE_VERSION == 11 and evidence["fallback"] is False


def test_an_owner_set_on_the_asset_itself_is_its_own_basis() -> None:
    owners = {uuid.uuid4(): _eff(RISK_REF, "asset"), uuid.uuid4(): _eff(RISK_REF, "asset")}
    route = owner_of.route_of(owner_of.pick_case_owner(owners, {}), {}, affected=2)
    assert route == owner_of.Route(RISK, "asset owner (2 of 2 devices of the case)")
    assert route.fallback is False
    assert owner_of.basis_of(route.reason) == {"kind": "asset", "assets": 2, "affected": 2}


def test_a_tie_goes_to_the_owner_of_the_most_critical_asset() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    owners = {a: _eff(IT_REF, "asset_group", "Laptops"), b: _eff(CLOUD_REF, "asset_group", "Servers")}
    choice = owner_of.pick_case_owner(
        owners, {a: owner_of.criticality_rank("low"), b: owner_of.criticality_rank("Critical")}
    )
    assert choice is not None and choice.owner.owner == CLOUD_REF


def test_a_tie_left_after_criticality_falls_to_the_default() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    owners = {a: _eff(IT_REF, "asset_group", "Laptops"), b: _eff(CLOUD_REF, "asset_group", "Servers")}
    assert owner_of.pick_case_owner(owners, {a: 3, b: 3}) is None
    assert owner_of.route_of(None, {}, affected=2) == owner_of.Route()


def test_assets_with_no_owner_count_for_nobody() -> None:
    assert owner_of.pick_case_owner({uuid.uuid4(): _eff(None, None)}, {}) is None


def test_a_group_owner_is_the_team_alone_and_a_group_with_no_member_takes_nothing() -> None:
    team = owner_of.Team(PAYMENTS_REF.group_id, "Payments team")  # type: ignore[arg-type]
    owners = {uuid.uuid4(): _eff(PAYMENTS_REF, "asset_group", "Payments servers") for _ in range(3)}
    owners[uuid.uuid4()] = _eff(IT_REF, "asset")
    choice = owner_of.pick_case_owner(owners, {})
    route = owner_of.route_of(choice, {team.id: team}, affected=4)
    # One owner (#5271): the team, no person stored next to it.
    assert route.owner is None and route.team == team and route.contributors == (("user", IT, owner_of.FROM_ASSET),)
    basis = json.loads(route.evidence())["basis"]
    assert basis["kind"] == "asset_group" and basis["team"] == {"id": str(team.id), "name": "Payments team"}
    # No active member: the group takes nothing, the case falls back.
    assert owner_of.route_of(choice, {}, affected=4) == owner_of.Route()


def test_the_criticality_rank() -> None:
    assert [owner_of.criticality_rank(v) for v in ("critical", " HIGH ", "medium", "low", "unknown", None)] == [
        4,
        3,
        2,
        1,
        0,
        0,
    ]


def test_the_default_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    assert owner_of.default_owner_email() == ""
    monkeypatch.setenv("CTEM_CASE_DEFAULT_OWNER", " SecOps@Example.com ")
    assert owner_of.default_owner_email() == "secops@example.com"


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return list(self.rows)

    def scalars(self) -> _Result:
        return self


class Session:
    """Answers the reads in order; collects the rows added."""

    def __init__(self, *reads: list[Any], fail: bool = False) -> None:
        self.reads = list(reads)
        self.fail = fail
        self.added: list[Any] = []

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def execute(self, _statement: object) -> _Result:
        if self.fail:
            raise RuntimeError("inventory unavailable")
        return _Result(self.reads.pop(0) if self.reads else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _no_decider(monkeypatch: pytest.MonkeyPatch, who: tuple[Any, Any] = (None, None)) -> None:
    async def decider(_db: Any) -> tuple[Any, Any]:
        return who

    monkeypatch.setattr(owner_of, "decider_owner", decider)


def _patch_reads(monkeypatch: pytest.MonkeyPatch, assets: Any, effective: Any) -> None:
    """Stand in for the inventory reads of :func:`route_case` (#5148): the case's assets, their effective owners."""
    monkeypatch.setattr(owner_of, "_case_assets", assets)
    if effective is not None:
        monkeypatch.setattr(asset_owners, "effective_owners", effective)


@pytest.mark.asyncio
async def test_route_case_routes_on_the_effective_owners_of_the_affected_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)
    a, b = uuid.uuid4(), uuid.uuid4()
    seen: dict[str, Any] = {}

    async def assets(_db: Any, _org: Any, names: Any) -> Any:
        seen["names"] = list(names)
        return [a, b], {a: 3, b: 1}, {b: {uuid.uuid4()}}, {"mac-a": {a}, "mac-b": {b}}

    async def effective(_db: Any, _org: Any, ids: Any, *, exclude: Any = None) -> Any:
        seen["exclude"] = exclude
        return {a: _eff(IT_REF, "asset_group", "All MacOS x86_64"), b: _eff(IT_REF, "asset")}

    _patch_reads(monkeypatch, assets, effective)
    route = await owner_of.route_case(cast("Any", Session()), uuid.uuid4(), ["mac-a", "mac-b"])
    assert route.owner == IT and route.reason == "asset group: All MacOS x86_64 (2 of 2 devices of the case)"
    assert seen["names"] == ["mac-a", "mac-b"] and b in seen["exclude"]


@pytest.mark.asyncio
async def test_a_failed_inventory_read_falls_to_the_decider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_CASE_DEFAULT_OWNER", "default@example.com")
    _no_decider(monkeypatch, (IT, "fallback: CTEM decider (administrator)"))
    route = await owner_of.route_case(cast("Any", Session(fail=True)), uuid.uuid4(), ["web-01"])
    assert route == owner_of.Route(IT, "fallback: CTEM decider (administrator)")


@pytest.mark.asyncio
async def test_the_default_wins_over_the_decider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_CASE_DEFAULT_OWNER", "default@example.com")
    _no_decider(monkeypatch, (IT, "fallback: CTEM decider (administrator)"))

    async def no_assets(_db: Any, _org: Any, _names: Any) -> Any:
        return [], {}, {}, {}

    _patch_reads(monkeypatch, no_assets, None)
    db = Session([(DEFAULT, "default@example.com")], [])  # the default's lookup: users, then groups
    route = await owner_of.route_case(cast("Any", db), uuid.uuid4(), ["web-01"])
    assert route == owner_of.Route(DEFAULT, owner_of.FROM_DEFAULT)


@pytest.mark.asyncio
async def test_nobody_decides_answers_no_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)
    assert await owner_of.route_case(cast("Any", Session()), None, []) == owner_of.Route()


# --- #2452: the CTEM decider -------------------------------------------------------

SAM = uuid.uuid4()
BOB = uuid.uuid4()
SEED = uuid.uuid4()


def test_the_decider_is_a_decide_group_member_before_an_administrator() -> None:
    assert owner_of.pick_decider([(BOB, "bob@example.com")], [(SAM, "sam@example.com")]) == (
        BOB,
        "fallback: CTEM decider (decide group member)",
    )
    assert owner_of.pick_decider([], [(SAM, "sam@example.com")]) == (SAM, "fallback: CTEM decider (administrator)")
    assert owner_of.pick_decider([], []) == (None, None)


def test_several_deciders_take_the_first_by_creation_and_say_so() -> None:
    owner, how = owner_of.pick_decider([], [(SAM, "sam@example.com"), (BOB, "bob@example.com")])
    assert owner == SAM and how == "fallback: CTEM decider (administrator, first of 2 by account creation)"


def test_the_seed_account_decides_only_when_it_is_alone() -> None:
    people = [(SEED, "admin@filigran.io"), (SAM, "sam@example.com")]
    assert owner_of.pick_decider([], people, "Admin@Filigran.io")[0] == SAM
    assert owner_of.pick_decider([], people[:1], "admin@filigran.io")[0] == SEED


# --- the case read and the sweep ---------------------------------------------------


def test_owner_details_read_the_newest_owner_event() -> None:
    team = uuid.uuid4()
    route = owner_of.Route(
        IT,
        "asset group: All endpoints (3 of 4 affected assets)",
        (("user", CLOUD, "asset group: DNS"), ("group", team, "asset group: Mail")),
    )
    newest = SimpleNamespace(kind="owner", reason=route.reason, evidence=route.evidence())
    older = SimpleNamespace(kind="owner", reason="fallback: CTEM decider (administrator)", evidence=None)
    note = SimpleNamespace(kind="note", reason="x", evidence=None)
    assert owner_of.owner_details([note, newest, older]) == {
        "owner_reason": "asset group: All endpoints (3 of 4 devices of the case)",
        "owner_basis": {"kind": "asset_group", "name": "All endpoints", "assets": 3, "affected": 4},
        # #5271: a team contributor is its group id, never a person.
        "owner_contributors": [
            {"user_id": str(CLOUD), "group_id": None, "via": "asset group: DNS", "group": "DNS"},
            {"user_id": None, "group_id": str(team), "via": "asset group: Mail", "group": "Mail"},
        ],
        # #5355: the one line of why: the routing version that wrote it, no fallback, nobody set it by hand.
        "owner_route": {"version": owner_of.ROUTE_VERSION, "fallback": False, "set_by": None},
    }
    assert owner_of.owner_details([older]) == {
        "owner_reason": "fallback: CTEM decider (administrator)",
        "owner_basis": {"kind": "decider", "source": "administrator", "candidates": 1},
        "owner_contributors": [],
        "owner_route": {"version": None, "fallback": True, "set_by": None},
    }
    assert owner_of.owner_details([]) == {
        "owner_reason": None,
        "owner_basis": None,
        "owner_contributors": [],
        "owner_route": None,
    }


def test_the_basis_is_stored_as_data_and_read_from_older_reasons() -> None:
    """#2571: the case detail words the basis in the reader's language, never the stored sentence."""
    assert owner_of.basis_of("asset group: DNS: shared (2 affected assets)") == {
        "kind": "asset_group",
        "name": "DNS: shared",
        "assets": 2,
        "affected": None,
    }
    assert owner_of.basis_of("primary asset: customer portal") == {"kind": "primary_asset", "name": "customer portal"}
    assert owner_of.basis_of(owner_of.FROM_DEFAULT) == {"kind": "default"}
    assert owner_of.basis_of("fallback: CTEM decider (decide group member, first of 3 by account creation)") == {
        "kind": "decider",
        "source": "decide_group",
        "candidates": 3,
    }
    assert owner_of.basis_of(owner_of.FROM_KEPT) == {"kind": "kept"}
    assert owner_of.basis_of("Taken over") is None and owner_of.basis_of(None) is None
    route = owner_of.Route(IT, "primary asset: customer portal")
    assert json.loads(route.evidence())["basis"] == {"kind": "primary_asset", "name": "customer portal"}
    # A person's change is answered as such; a system event with an unknown reason stays unexplained.
    by_person = SimpleNamespace(kind="owner", actor=str(SAM), reason=None, evidence=None)
    assert owner_of.owner_details([by_person])["owner_basis"] == {"kind": "person"}
    unknown = SimpleNamespace(kind="owner", actor="system", reason="x", evidence=None)
    assert owner_of.owner_details([unknown])["owner_basis"] is None


def _sweep(monkeypatch: pytest.MonkeyPatch, route: owner_of.Route, calls: list[Any]) -> None:
    async def routed(_db: Any, org: Any, names: Any, **kw: Any) -> owner_of.Route:
        calls.append((org, list(names), None, kw.get("decider")))
        return route

    async def no_running(_db: Any, _signal: Any, _case: Any = None) -> list[str]:
        return []

    async def no_marks(_db: Any, _open: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(owner_of, "route_case", routed)
    monkeypatch.setattr(owner_of, "case_asset_names", no_running)
    monkeypatch.setattr(owner_of, "_fallback_marks", no_marks)

    async def no_default(_db: Any, _org: Any) -> str:
        return ""

    monkeypatch.setattr(owner_of, "default_owner", no_default)
    _no_decider(monkeypatch, (SAM, "fallback: CTEM decider (administrator)"))

    from app.services import platform_events

    async def no_publish(*_a: Any, **_k: Any) -> str:
        raise AssertionError("the owner repair publishes no platform event")

    monkeypatch.setattr(platform_events, "publish", no_publish)


@pytest.mark.asyncio
async def test_the_repair_reroutes_a_thousand_open_cases_without_an_event_or_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from app.models.ctem_case import CtemCaseEvent

    calls: list[Any] = []
    route = owner_of.Route(IT, "asset group: All endpoints (1 of 1 affected assets)")
    _sweep(monkeypatch, route, calls)
    org = uuid.uuid4()
    cases = [SimpleNamespace(id=uuid.uuid4(), organization_id=org, owner_user_id=SAM) for _ in range(1000)]
    signal = _signal(organization_id=org)
    db = Session(cases, *([[signal]] * 1000))
    now = datetime(2026, 11, 27, 6, 0, tzinfo=UTC)
    assert await owner_of.route_open_cases(cast("Any", db), now=now, limit=1000) == 1000
    assert all(c.owner_user_id == IT for c in cases)
    events = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert len(events) == 1000 and {e.kind for e in events} == {"owner"} and {e.actor for e in events} == {"system"}
    assert events[0].from_value == str(SAM) and events[0].to_value == str(IT) and events[0].reason == route.reason
    assert json.loads(events[0].evidence or "{}")["route"] == owner_of.ROUTE_VERSION
    # One decider read for the whole pass, handed to every routing.
    assert {c[3] for c in calls} == {(SAM, "fallback: CTEM decider (administrator)")}
    assert calls[0][1] == ["web-01", "db-02"]


@pytest.mark.asyncio
async def test_a_case_with_nobody_to_route_to_keeps_its_owner_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    _sweep(monkeypatch, owner_of.Route(), [])
    kept = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=SAM)
    unowned = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=None)
    db = Session([kept, unowned], [], [])
    # #3892: the same owner is no change, so nothing is recorded; both cases carry their routing mark.
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 0
    assert kept.owner_user_id == SAM and unowned.owner_user_id is None
    assert db.added == []
    assert kept.owner_routed == unowned.owner_routed == f"{owner_of.ROUTED}:unread"


@pytest.mark.asyncio
async def test_the_repair_writes_nothing_when_no_case_is_left() -> None:
    from datetime import UTC, datetime

    db = Session([])
    assert await owner_of.backfill_owners(cast("Any", db), now=datetime.now(UTC)) == 0 and db.added == []


# --- #2577: a platform group as the owning team ---------------------------------------

PAYMENTS = owner_of.Team(uuid.uuid4(), "Payments team")


@pytest.mark.asyncio
async def test_team_owners_find_a_group_with_a_manager_or_a_member_and_read_nothing_for_no_name() -> None:
    gid = uuid.uuid4()
    db = Session([(gid, "Payments team", SAM)], [(gid, "Payments team", BOB)])  # managers, then members
    assert await owner_of.team_owners(cast("Any", db), ["payments team"]) == {
        "payments team": owner_of.Team(gid, "Payments team")
    }
    members_only = Session([], [(gid, "Payments team", BOB)])
    found = await owner_of.team_owners(cast("Any", members_only), ["payments team"])
    assert found["payments team"] == owner_of.Team(gid, "Payments team")
    none = Session(fail=True)
    assert await owner_of.team_owners(cast("Any", none), []) == {}


@pytest.mark.asyncio
async def test_teams_by_id_read_each_group_with_an_active_member() -> None:
    gid = uuid.uuid4()
    db = Session([], [(gid, "Payments team", BOB)])
    assert await owner_of.teams_by_id(cast("Any", db), [gid]) == {gid: owner_of.Team(gid, "Payments team")}
    assert await owner_of.teams_by_id(cast("Any", Session(fail=True)), []) == {}


def test_a_route_names_a_person_or_a_team_never_both() -> None:
    # #5271: the routing never stores a team lead next to its team.
    with pytest.raises(ValueError, match="never both"):
        owner_of.Route(BOB, "asset group: Payments servers (1 of 1 affected assets)", team=PAYMENTS)
    assert owner_of.owner_value(None, PAYMENTS.id) == f"group:{PAYMENTS.id}"
    assert owner_of.owner_value(BOB, None) == str(BOB) and owner_of.owner_value(None, None) is None


@pytest.mark.asyncio
async def test_route_case_names_the_team_of_a_group_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    _no_decider(monkeypatch)
    gid = uuid.uuid4()
    asset = uuid.uuid4()

    async def assets(_db: Any, _org: Any, _names: Any) -> Any:
        return [asset], {}, {}, {"pay-01": {asset}}

    async def effective(_db: Any, _org: Any, _ids: Any, *, exclude: Any = None) -> Any:
        return {asset: _eff(OwnerRef(group_id=gid), "asset_group", "Payments servers")}

    _patch_reads(monkeypatch, assets, effective)
    db = Session([], [(gid, "Payments team", BOB)])  # team managers, then members
    route = await owner_of.route_case(cast("Any", db), uuid.uuid4(), ["pay-01"])
    assert route.owner is None and route.team == owner_of.Team(gid, "Payments team")


@pytest.mark.asyncio
async def test_the_repair_gives_the_case_to_the_team_alone_and_a_kept_owner_keeps_its_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from app.models.ctem_case import CtemCaseEvent

    _sweep(
        monkeypatch, owner_of.Route(None, "asset group: Payments servers (1 of 1 affected assets)", team=PAYMENTS), []
    )
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=SAM, owner_group_id=None)
    db = Session([case], [])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 1
    # One owner (#5271): the team, the person cleared.
    assert case.owner_user_id is None and case.owner_group_id == PAYMENTS.id
    events = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert [(e.from_value, e.to_value) for e in events] == [(str(SAM), f"group:{PAYMENTS.id}")]

    _sweep(monkeypatch, owner_of.Route(), [])
    team = uuid.uuid4()
    kept = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=None, owner_group_id=team)
    db = Session([kept], [])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 0
    assert kept.owner_group_id == team and kept.owner_user_id is None and db.added == []


# --- #3892: no owner event when nothing changed -----------------------------------------

DECIDER = "fallback: CTEM decider (administrator)"


@pytest.mark.asyncio
async def test_a_fallback_case_routed_to_the_same_owner_writes_no_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    _sweep(monkeypatch, owner_of.Route(SAM, DECIDER), [])
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=SAM, owner_group_id=None)
    db = Session([case], [])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 0
    assert db.added == [] and case.owner_user_id == SAM
    assert case.owner_routed.startswith(f"{owner_of.ROUTED}:")


@pytest.mark.asyncio
async def test_an_owner_text_set_to_an_account_writes_one_real_owner_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    from app.models.ctem_case import CtemCaseEvent

    _sweep(monkeypatch, owner_of.Route(IT, "asset group: All endpoints (1 of 1 affected assets)"), [])
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=SAM, owner_group_id=None)
    db = Session([case], [])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 1
    events = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert [(e.from_value, e.to_value) for e in events] == [(str(SAM), str(IT))]
    # An owner from an asset group settles the case for this routing version.
    assert case.owner_routed == owner_of.ROUTED


def test_the_routing_mark_settles_an_owner_and_fingerprints_a_fallback() -> None:
    owned = owner_of.Route(IT, "asset owner (1 of 1 affected assets)")
    assert owner_of.routed_mark(owner_of.Route(IT, "primary asset: billing"), "abc") == owner_of.ROUTED  # pre-#5148
    assert owner_of.routed_mark(owned, "abc") == owner_of.ROUTED
    assert owner_of.routed_mark(owner_of.Route(SAM, DECIDER), "abc") == f"{owner_of.ROUTED}:abc"
    assert owner_of.routed_mark(owner_of.Route(SAM, owner_of.FROM_KEPT), "abc") == f"{owner_of.ROUTED}:abc"


def test_the_fingerprint_moves_only_with_an_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    group = uuid.uuid4()
    base = owner_of.fingerprint_of([("asset_group", "g1", IT, None), ("asset", "k1", None, group)])
    # The same owners in another order, or an unresolved row (no reference), keep it.
    same = owner_of.fingerprint_of(
        [("asset", "k1", None, group), ("asset_group", "g2", None, None), ("asset_group", "g1", IT, None)]
    )
    assert same == base
    # An owner set, changed, or the default owner changed moves it.
    assert owner_of.fingerprint_of([("asset_group", "g1", CLOUD, None), ("asset", "k1", None, group)]) != base
    assert owner_of.fingerprint_of([("asset_group", "g1", IT, None)]) != base
    monkeypatch.setenv("CTEM_CASE_DEFAULT_OWNER", "default@example.com")
    assert owner_of.fingerprint_of([("asset_group", "g1", IT, None), ("asset", "k1", None, group)]) != base


@pytest.mark.asyncio
async def test_the_owner_fingerprint_reads_the_owner_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)

    async def no_default(_db: Any, _org: Any) -> str:
        return ""

    monkeypatch.setattr(owner_of, "default_owner", no_default)
    db = Session([("asset_group", "g1", IT, None)])
    assert await owner_of.owner_fingerprint(cast("Any", db), uuid.uuid4()) == owner_of.fingerprint_of(
        [("asset_group", "g1", IT, None)], ""
    )
    assert await owner_of.owner_fingerprint(cast("Any", Session(fail=True)), uuid.uuid4()) is None
