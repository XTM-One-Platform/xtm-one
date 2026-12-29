# SPDX-License-Identifier: Apache-2.0

"""#6699: a case opened from an OpenAEV object lists the host the reference stands for, never the reference."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_assets, signal_assets
from app.services.ctem.assets import case_check_evidence as checks
from app.services.ctem.assets import object_references as references
from app.services.ctem.assets.listed_names import listed_assets
from app.services.ctem.assets.primary_assets import decision_unmatched_assets, decision_unmatched_assets_more
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as view
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.risks.decision_subject import member_of
from app.services.ctem.scoping import acceptance_cover, fix_resolution
from app.services.ctem.scoping import exposure_rescan as rescan
from app.services.ctem.scoping import scope_gate_store as gate_store
from app.services.ctem.signals import signal_listeners as listeners

ASSET_ID = "85ecc3c5-1e76-4bf2-82d5-7ccef29a4709"
REF = f"openaev asset {ASSET_ID}"
HOST = "host-1.example.com"
MATCHED = {"reconcile": {"assets": [HOST], "unmatched_assets": ["Server One"]}}
UNMATCHED = {"reconcile": {"assets": [], "unmatched_assets": ["Server One", HOST, "8.8.8.8"]}}
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


def _signal(event: str = "asset_created", kind: str = "ASSET", *, decision: Any = None, **facts: Any) -> Any:
    """The signal a real delivery records: what the listener matched, as the store keeps it."""
    exposed = {"asset_category": "HOST", "asset_internet_facing": True} if event == "asset_created" else {}
    meta = {"event_type": event, "resource_type": kind, "resource_id": ASSET_ID, "message": "m", **exposed, **facts}
    found = listeners.match("openaev", event, {"_openaev_event": meta})
    assert found is not None
    row, fields = found
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path=row.trigger_path,
        lens=row.lens,
        source_provider="openaev",
        source_external_id=fields["external_id"],
        subject_kind=row.subject_kind,
        subject_ref=fields["ref"],
        subject_label=fields["label"],
        evidence=fields["evidence"],
        decision=decision,
        first_seen_at=NOW,
        state="to_validate",
    )


def _listed(signal: Any) -> tuple[str, ...]:
    return listed_assets(signal.subject_kind, signal.subject_ref, signal.decision, signal.evidence)


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (REF, ("asset", ASSET_ID)),
        ("OpenAEV  Scenario s-1", ("scenario", "s-1")),
        ("openaev simulation x", ("simulation", "x")),
        ("openaev finding f-1", ("finding", "f-1")),
        (HOST, None),
        ("openaev asset server room", None),
        ("openaev", None),
        (None, None),
    ],
)
def test_one_rule_tells_a_reference_from_a_name(ref: object, expected: tuple[str, str] | None) -> None:
    assert references.object_reference(ref) == expected


def test_a_matched_asset_is_the_only_row() -> None:
    signal = _signal(decision=MATCHED, asset_name="Server One", asset_hostname=HOST)
    assert signal.subject_ref == REF
    assert _listed(signal) == (HOST,)
    assert signal_assets.asset_names(signal) == signal_assets.case_signal_asset_names(signal) == [HOST]
    assert view.signal_detail(signal)["assets"] == []
    # Its other name is that asset, never a host missing from the inventory.
    assert decision_unmatched_assets(MATCHED, signal) == []


def test_a_name_and_a_hostname_that_differ_are_one_row_without_a_match() -> None:
    signal = _signal(decision=UNMATCHED, asset_name="Server One", asset_hostname=HOST, asset_ips=["8.8.8.8"])
    assert _listed(signal) == (HOST,)
    assert signal_assets.case_signal_asset_names(signal) == [HOST]
    assert decision_unmatched_assets(UNMATCHED, signal) == []
    more = {"reconcile": {**UNMATCHED["reconcile"], "unmatched_assets_more": 2}}
    assert decision_unmatched_assets_more(more, signal) == 0


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ({"asset_name": "Server One"}, "Server One"),
        ({"asset_ips": ["8.8.8.8"]}, "8.8.8.8"),
        ({"asset_name": ASSET_ID, "asset_url": "https://app.example.com"}, "https://app.example.com"),
        ({"asset_name": ASSET_ID}, references.UNNAMED_ASSET),
        ({}, references.UNNAMED_ASSET),
    ],
)
def test_an_asset_with_no_hostname_takes_its_name_then_its_address_then_a_sentence(
    facts: dict[str, Any], expected: str
) -> None:
    signal = _signal(decision=None, **facts)
    assert _listed(signal) == (expected,)
    assert ASSET_ID not in expected


@pytest.mark.parametrize(
    ("event", "kind", "facts", "expected"),
    [
        ("asset_stale", "ASSET", {"asset_name": "Server One", "asset_hostname": HOST}, (HOST,)),
        ("critical_asset_reached", "SIMULATION", {}, ()),
        ("scenario_score_degraded", "SCENARIO", {}, ()),
        (
            "scenario_score_degraded",
            "SCENARIO",
            {
                "scenario_target_assets": [
                    {"asset_name": "One", "asset_hostname": "one.example.com"},
                    {"asset_name": "Two", "asset_hostname": "two.example.com"},
                ]
            },
            ("one.example.com", "two.example.com"),
        ),
    ],
)
def test_no_openaev_reference_is_listed(
    event: str, kind: str, facts: dict[str, Any], expected: tuple[str, ...]
) -> None:
    signal = _signal(event, kind, **facts)
    assert signal.subject_ref.startswith("openaev ")
    assert _listed(signal) == expected
    assert signal_assets.case_signal_asset_names(signal) == list(expected)


def test_a_finding_reference_and_real_hosts_stay_as_they_were() -> None:
    assert listed_assets("asset", "openaev finding f-1", None, {"assets": ["x"]}) == ()
    assert listed_assets("asset", "a.example.com", {"reconcile": {"assets": ["b.example.com"]}}, {}) == (
        "a.example.com",
        "b.example.com",
    )
    assert listed_assets("vulnerability", REF, None, {"assets": ["x"]}) == ()


def test_a_reference_an_older_decision_matched_is_never_an_asset() -> None:
    """The old "Add to inventory" declared the reference itself, and later decisions matched that row."""
    signal = _signal(decision={"reconcile": {"assets": [REF]}}, asset_hostname=HOST)
    assert _listed(signal) == (HOST,)
    assert table.gate_assets(signal.decision) == []


def _table(signals: list[Any], *, findings: list[dict[str, Any]] | None = None, **case: Any) -> dict[str, Any]:
    names = list(dict.fromkeys(n for s in signals for n in _listed(s)))
    assets = [{"name": n, "in_inventory": n == HOST, "asset_id": "a-1" if n == HOST else None} for n in names]
    return table.fold(
        affected={"assets": assets},
        findings=findings or [],
        remediation_kind="close_exposure",
        now=NOW,
        **case,
    )


NOT_EXPOSED = {
    "provider": "openaev",
    "kind": "rescan",
    "result": "not_exposed",
    "conclusive": True,
    "at": NOW.isoformat(),
    "scope": "case_assets",
    "asset_count": 1,
}


def test_a_check_on_the_one_real_host_applies_to_the_closed_case() -> None:
    signal = _signal(decision=MATCHED, asset_name="Server One", asset_hostname=HOST)
    answer = _table([signal], validations=[NOT_EXPOSED], case_state="resolved")
    assert [r["name"] for r in answer["rows"]] == [HOST]
    assert answer["total"] == 1
    assert answer["rows"][0]["state"] == "not_exposed"
    assert "no check proves" not in answer["closing"]["text"]
    # The rule itself is unchanged: a check on one asset never speaks for two.
    row = {"name": HOST, "asset_id": "a-1"}
    assert checks.check_of([NOT_EXPOSED], row, kind="close_exposure", total=2) is None


def test_the_finding_of_the_signal_makes_no_second_row() -> None:
    """The exposure finding is stored under the asset's name, the case lists its hostname."""
    signal = _signal(decision=MATCHED, asset_name="Server One", asset_hostname=HOST)
    finding = {"id": "f", "source_provider": "openaev", "external_id": ASSET_ID, "asset_key": "server one"}
    assert table._names_a_reference([finding], [])
    subjects = [("asset", ASSET_ID, _listed(signal))]
    kept, devices = table.with_subject_names([finding], [REF, "other"], subjects)
    assert kept == [{**finding, "asset_name": HOST}]
    # A risk accepted on the reference is accepted on the host the case shows.
    assert devices == [HOST, "other"]
    assert [r["name"] for r in _table([signal], findings=kept)["rows"]] == [HOST]


def test_a_finding_that_names_no_listed_host_of_a_scenario_makes_no_row() -> None:
    ref = {"source_provider": "openaev", "external_id": "s-1", "asset_key": "openaev scenario s-1"}
    linked = {**ref, "asset_id": "a-9"}
    other = {"source_provider": "intune", "external_id": "s-1", "asset_key": "laptop"}
    assert table.with_subject_names([ref, linked, other], [], [("scenario", "s-1", ())]) == ([linked, other], [])
    named = {**ref, "asset_key": "two"}
    assert table.with_subject_names([ref, named], [], [("scenario", "s-1", ("one", "two"))])[0] == [named]
    assert table.with_subject_names([ref], [], [("scenario", "s-1", ("one",))])[0] == [{**ref, "asset_name": "one"}]


def test_a_risk_accepted_per_device_covers_the_host_of_such_a_case() -> None:
    signal = _signal(decision=MATCHED, asset_name="Server One", asset_hostname=HOST)
    _, devices = table.with_subject_names([], [REF], [("asset", ASSET_ID, _listed(signal))])
    answer = _table([signal], accepted_assets=devices)
    assert [(r["name"], r["state"]) for r in answer["rows"]] == [(HOST, "accepted")]


async def test_an_accepted_risk_holds_its_own_asset_never_another_with_the_same_hostname() -> None:
    """The subject a later sighting is matched on stays the stored one: two machines may share a host name."""
    accepted = _signal(asset_hostname=HOST)
    entry = ledger.Entry(
        id=uuid.uuid4(), origin="case", case_id=None, title="Accepted", keys=frozenset({fix_resolution.fix_of(accepted).key}),
        items=tuple(ledger.group_items([(member_of(accepted), "signal:1")])), facts=None, owner_user_id=None,
        owner_group_id=None, owner_name="", expires_at=None,
    )  # fmt: skip

    async def held(signal: Any) -> tuple[ledger.Entry, ...]:
        db: Any = None
        return (await acceptance_cover.covering(db, signal, vertical="cyber", now=NOW, entries=[entry])).held

    assert await held(_signal(asset_hostname=HOST)) == (entry,)
    assert await held(_signal(asset_hostname=HOST, resource_id="11111111-1e76-4bf2-82d5-7ccef29a4709")) == ()


def test_two_assets_that_share_a_hostname_stay_two_cases_and_a_new_sighting_joins_its_own() -> None:
    first = _signal(asset_hostname=HOST)
    second = _signal(asset_hostname=HOST, resource_id="11111111-1e76-4bf2-82d5-7ccef29a4709")
    assert fix_resolution.fix_of(first).key == f"close_exposure:asset/{REF}" == fix_resolution.fix_of(_signal(asset_hostname=HOST)).key
    assert fix_resolution.fix_of(second).key != fix_resolution.fix_of(first).key
    assert _listed(first) == _listed(second) == (HOST,)


def test_add_to_inventory_declares_the_host_never_the_reference() -> None:
    profile = SimpleNamespace(assets_exposure=[], software=[], owned_domains=[])
    rows = [
        _signal(asset_name="Server One", asset_hostname=HOST),
        _signal(asset_name=ASSET_ID),
        _signal("scenario_score_degraded", "SCENARIO"),
    ]
    assert gate_store.inventory_additions(profile, rows)["assets"] == [HOST]


# --- The recurring scan that covers the case (#4301) ---------------------------------------------


def _openaev(calls: list[str]) -> Any:
    async def read(_integration: str, _method: str, path: str, _body: Any) -> Any:
        calls.append(path)
        return {
            f"/api/assets/{ASSET_ID}/injects/search": {
                "content": [{"inject_title": "Nmap port scan", "inject_exercise": "sim-1"}]
            },
            "/api/exercises/sim-1": {"exercise_scenario": "S"},
            "/api/scenarios/S": {"scenario_recurrence": "0 0 3 * * *"},
        }.get(path)

    return read


@pytest.mark.asyncio
async def test_the_covering_scan_is_found_by_the_asset_id() -> None:
    case: Any = SimpleNamespace(
        id=uuid.uuid4(), keys=[fix_resolution.fix_of(_signal(asset_hostname=HOST)).key], validations=[], validation_plan=False
    )
    added: list[Any] = []

    async def no_ports(_statement: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [])

    db: Any = SimpleNamespace(add=added.append, execute=no_ports)
    calls: list[str] = []
    assert await rescan._plan_one(db, case, ["i"], _openaev(calls), NOW) is True
    assert [v["ref"] for v in case.validations] == ["scenario:S"] and case.validation_plan is True
    assert calls[0] == f"/api/assets/{ASSET_ID}/injects/search" and "/api/endpoints/search" not in calls


def test_only_an_asset_reference_is_read_by_its_id() -> None:
    def keys(*values: str) -> Any:
        return SimpleNamespace(keys=[f"close_exposure:asset/{v}" for v in values])

    assert (rescan.case_asset_id(keys(REF)), rescan.case_host(keys(REF))) == (ASSET_ID, None)
    assert (rescan.case_asset_id(keys(HOST)), rescan.case_host(keys(HOST))) == (None, HOST)
    scenario = keys("openaev scenario s-1")
    assert (rescan.case_asset_id(scenario), rescan.case_host(scenario)) == (None, None)
    # A key never puts another path in the request.
    assert rescan.case_asset_id(keys("openaev asset ../x")) is None


# --- The cached views --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_cached_views_are_retired_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database, redis
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs
    from app.services.ctem.reporting import object_reference_views as upgrade

    kept: dict[str, str] = {}
    forgotten: list[str] = []

    class _Redis:
        async def exists(self, key: str) -> bool:
            return key in kept

        async def set(self, key: str, value: str) -> None:
            kept[key] = value

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: ["cyber", "fraud"])

    async def client() -> Any:
        return _Redis()

    async def forget(vertical: str) -> None:
        forgotten.append(vertical)

    monkeypatch.setattr(redis, "redis_client", client)
    monkeypatch.setattr(database, "async_session", _Db)
    monkeypatch.setattr(view_generation, "forget_all_views", forget)
    assert await upgrade.run_upgrade_repair() == 2
    assert await upgrade.run_upgrade_repair() == 0
    assert forgotten == ["cyber", "fraud"]
    assert "ctem-object-reference-views" in [name for name, _ in ctem_upgrade_repairs._repairs()]


def test_the_fold_by_inventory_identity_keeps_one_name() -> None:
    from app.services.ctem.assets.source_issue import SourceIssue

    signal = _signal(decision=MATCHED, asset_name="Server One", asset_hostname=HOST)
    issues = {"s": SourceIssue(source="signal", external_id="s", name="n", assets=_listed(signal))}
    case_assets.fold_found(issues, {HOST: [("a-1", "HOST-1")]})
    assert issues["s"].assets == ("HOST-1",)
