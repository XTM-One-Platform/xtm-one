# SPDX-License-Identifier: Apache-2.0

"""A case's checks in steps, and the original proof of each one, for the viewers who may read it (#7475)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_assets
from app.services.ctem.cases import check_source, check_source_types
from app.services.ctem.reporting import validation_steps as steps_of
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.scoping.exposure_rescan import PLAN_NOTE

START = datetime(2026, 1, 1, tzinfo=UTC)
SIMULATION = "11111111-1111-4111-8111-111111111111"
ATOMIC = "22222222-2222-4222-8222-222222222222"
RUN = "33333333-3333-4333-8333-333333333333"
BASES = {"openaev": "https://aev.example"}


def _day(n: int) -> datetime:
    return START + timedelta(days=n)


def _check(day: int, result: str = "failed", **kw: Any) -> dict[str, Any]:
    base = {"provider": "openaev", "kind": "retest", "ref": SIMULATION}
    return {**base, "result": result, "at": _day(day).isoformat(), **kw}


def _event(day: int, kind: str, **kw: Any) -> SimpleNamespace:
    base = {"from_value": None, "to_value": None, "evidence": None, "reason": None}
    return SimpleNamespace(at=_day(day), kind=kind, **{**base, **kw})


def _moved(day: int, before: str, after: str, evidence: str | None = None) -> SimpleNamespace:
    return _event(day, "state", from_value=before, to_value=after, evidence=evidence)


def _viewer(openaev: bool = True, sources: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(openaev=openaev, opencti=False, opencrq=False, check_sources=frozenset(sources))


def test_the_check_that_proves_the_exposure_is_the_first_step_whatever_its_kind() -> None:
    marks = steps_of.steps([_check(1, evidence_type="exposure")], [])
    assert marks == [{"step": "exposure", "earlier": False}]


def test_a_check_after_the_fix_or_after_the_proof_is_a_retest() -> None:
    checks = [_check(1, evidence_type="exposure"), _check(2, "inconclusive"), _check(5, evidence_type="exposure")]
    marks = steps_of.steps(checks, [_event(4, "applied_change")])
    assert [m["step"] for m in marks] == ["exposure", "retest", "retest"]
    assert steps_of.steps([_check(1, "passed", evidence_type="remediation")], [])[0]["step"] == "retest"


@pytest.mark.parametrize("reopened", ["analyzing", "a_retired_status"])
@pytest.mark.parametrize("result", ["passed", "inconclusive", "failed"])
def test_every_check_older_than_the_last_reopening_is_an_earlier_one(result: str, reopened: str) -> None:
    events = [_moved(3, "remediating", "resolved"), _moved(6, "resolved", reopened)]
    marks = steps_of.steps([_check(2, result), _check(7)], events)
    assert [m["earlier"] for m in marks] == [True, False]


def test_the_check_that_reopened_the_case_stays_current() -> None:
    events = [_moved(3, "analyzing", "resolved"), _moved(6, "resolved", "analyzing")]
    assert steps_of.steps([_check(5)], events) == [{"step": "exposure", "earlier": False}]


def test_a_proof_older_than_a_close_stays_current_until_a_newer_check_settles_it() -> None:
    events = [_moved(5, "analyzing", "resolved"), _moved(6, "resolved", "analyzing")]
    old, proof, scan = _check(1, "inconclusive"), _check(4, evidence_type="exposure"), _check(7, "pending")
    assert steps_of.steps([old, proof, scan], events) == [
        {"step": "exposure", "earlier": True},
        {"step": "exposure", "earlier": False},
        {"step": "retest", "earlier": False},
    ]
    # The close is newer than the proof: the proof contradicts no decision.
    assert steps_of.contradiction([old, proof, scan], events) is None
    # A scan that proves nothing leaves the proof current; one that does takes its place.
    for result, folded in (("inconclusive", False), ("passed", True), ("failed", True)):
        marks = steps_of.steps([old, proof, _check(7, result)], events)
        assert [m["earlier"] for m in marks] == [True, folded, False], result


@pytest.mark.parametrize("mark", [{}, {"before_reopening": {"at": _day(6).isoformat()}}])
def test_a_pass_before_the_reopening_folds_the_proof_it_followed(mark: dict[str, Any]) -> None:
    events = [_moved(5, "validating", "resolved"), _moved(6, "resolved", "analyzing")]
    marks = steps_of.steps([_check(3), _check(4, "passed", **mark), _check(7, "pending")], events)
    assert [m["earlier"] for m in marks] == [True, True, False]


def test_a_newer_conclusive_proof_contradicts_a_decision_that_closed_the_case() -> None:
    decided = [_moved(3, "analyzing", "accepted_risk")]
    assert steps_of.contradiction([_check(5)], decided) == {
        "closed_at": _day(3).isoformat(),
        "check_at": _day(5).isoformat(),
    }
    # An inconclusive check says nothing, and a newer pass takes the proof back.
    assert steps_of.contradiction([_check(5, conclusive=False)], decided) is None
    assert steps_of.contradiction([_check(5), _check(6, "passed")], decided) is None
    # A close a check made is no person's decision.
    closed = [_moved(3, "analyzing", "resolved", f"validation openaev {ATOMIC}: passed")]
    assert steps_of.contradiction([_check(5)], closed) is None


def test_a_viewer_who_cannot_read_the_platform_gets_nothing_that_names_its_record() -> None:
    url = f"https://aev.example/admin/simulations/{SIMULATION}"
    check = _check(
        1,
        note=f"read on {SIMULATION}",
        source={"platform": "openaev", "type": "simulation", "id": SIMULATION, "url": url},
        run={"state": "finished", "id": SIMULATION},
        assets=[{"name": "srv-a", "source_ids": [{"source": "openaev", "external_id": "endpoint-1"}]}],
    )
    events = [
        _event(1, "validation", evidence=f"openaev:{SIMULATION}"),
        _event(2, "note", reason=f"validation openaev {SIMULATION}: failed"),
    ]
    served = [{"evidence": e.evidence, "reason": e.reason} for e in events]
    hidden = steps_of.served_checks([check], events, _viewer(openaev=False))
    history = steps_of.shown_events(served, [check], events, _viewer(openaev=False))
    answer = json.dumps([hidden, history])
    assert SIMULATION not in answer and "endpoint-1" not in answer and "aev.example" not in answer
    assert hidden[0]["restricted"] is True and hidden[0]["result"] == "failed"
    assert hidden[0]["assets"] == [{"name": "srv-a"}]
    # The one who reads OpenAEV keeps all of it.
    assert steps_of.served_checks([check], events, _viewer())[0]["ref"] == SIMULATION
    assert steps_of.shown_events(served, [check], events, _viewer()) == served


def test_the_device_table_and_the_versions_do_not_name_a_check_the_viewer_cannot_read() -> None:
    case = SimpleNamespace(validations=[_check(1), _check(2, provider="manual", ref="change-42")])
    row: dict[str, Any] = {"asset": "srv-a", "check": {"provider": "openaev", "ref": SIMULATION, "result": "failed"}}
    answer: dict[str, Any] = {
        "asset_table": {"rows": [row]},
        "running_versions": {
            "validated": [{"provider": "openaev", "ref": SIMULATION}, {"provider": "manual", "ref": "change-42"}]
        },
    }
    rendered = {"validations": steps_of.served_checks(case.validations, [], _viewer(openaev=False))}
    hidden = steps_of.without_records(answer, case, rendered)
    assert SIMULATION not in json.dumps(hidden)
    assert hidden["asset_table"]["rows"][0]["check"] == {"provider": "openaev", "ref": "", "result": "failed"}
    assert hidden["running_versions"]["validated"][1]["ref"] == "change-42"
    # A kept device list is shared by later reads: it is never changed in place.
    assert row["check"]["ref"] == SIMULATION
    readable = {"validations": steps_of.served_checks(case.validations, [], _viewer())}
    assert steps_of.without_records(answer, case, readable) is answer


def test_another_source_is_read_with_an_integration_of_it() -> None:
    check = _check(1, provider="defender", ref="machine-0001")
    assert steps_of.shown(check, _viewer())["ref"] == ""
    assert steps_of.shown(check, _viewer(sources=("defender",)))["ref"] == "machine-0001"


def test_the_issue_number_of_a_stored_plan_note_is_not_served() -> None:
    assert steps_of.shown(_check(1, note=f"{PLAN_NOTE} (#1234)"), _viewer())["note"] == PLAN_NOTE
    assert steps_of.shown(_check(1, note="see ticket (#1234)"), _viewer())["note"] == "see ticket (#1234)"


@pytest.mark.parametrize(
    "raw", [None, "text", {}, {"platform": "openaev"}, {"id": SIMULATION}, {"platform": 3, "id": []}]
)
def test_a_source_that_names_no_record_is_dropped_and_never_refused(raw: object) -> None:
    assert check_source.parse(raw, BASES) is None


def test_a_source_is_kept_with_its_type_and_only_an_address_of_its_platform() -> None:
    given = {"platform": "OpenAEV", "type": "exercise", "id": SIMULATION, "url": "https://evil.example/x"}
    kept = {"platform": "openaev", "type": "simulation", "id": SIMULATION}
    assert check_source.parse(given, BASES) == kept
    url = f"https://aev.example/admin/simulations/{SIMULATION}"
    assert check_source.parse({**given, "url": url}, BASES) == {**kept, "url": url}


async def _links(
    monkeypatch: pytest.MonkeyPatch, checks: list[dict[str, Any]], view: Any, devices: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    async def bases(_db: object) -> dict[str, str]:
        return BASES

    async def runs(_db: object, _user: str, refs: set[str]) -> set[str]:
        return refs & {RUN}

    async def names(_db: object, _organization: object, _names: object) -> dict[str, Any]:
        return devices or {}

    monkeypatch.setattr(steps_of, "link_bases", bases)
    monkeypatch.setattr(steps_of, "_runs", runs)
    monkeypatch.setattr(case_assets, "resolve_names", names)
    rows = steps_of.served_checks(checks, [], view)
    rendered: dict[str, Any] = {"validations": rows, "assets": []}
    db: Any = None
    await steps_of.with_links(db, str(uuid.uuid4()), SimpleNamespace(validations=checks), rendered, view)
    return rows


@pytest.mark.parametrize(
    ("kind", "ident", "path"),
    [("simulation", SIMULATION, "simulations"), ("atomic_test", ATOMIC, "atomic_testings")],
)
async def test_a_check_opens_its_openaev_record(
    monkeypatch: pytest.MonkeyPatch, kind: str, ident: str, path: str
) -> None:
    check = _check(1, ref=ident, source={"platform": "openaev", "type": kind, "id": ident})
    [row] = await _links(monkeypatch, [check], _viewer())
    assert row["link"]["url"].startswith(f"https://aev.example/admin/{path}/{ident}")
    assert (row["link"]["opens"], row["link"]["type"]) == ("record", kind)
    [hidden] = await _links(monkeypatch, [check], _viewer(openaev=False))
    assert "link" not in hidden


async def test_an_openaev_id_of_unknown_kind_opens_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    [row] = await _links(monkeypatch, [_check(1)], _viewer())
    assert "link" not in row


async def test_a_device_check_opens_the_run_that_read_it_and_its_one_device(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _check(1, provider="defender", ref=RUN, run_order=["srv-a"])
    machine = {"srv-a": {"source_ids": [{"source": "defender", "external_id": "m-1"}]}}
    [row] = await _links(monkeypatch, [check], _viewer(sources=("defender",)), machine)
    assert row["link"]["url"] == f"/operations/executions/{RUN}" and row["link"]["opens"] == "run"
    assert "m-1" in row["device_link"]["url"] and row["device_link"]["opens"] == "device"


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows

    def scalar_one_or_none(self) -> Any:
        return self.rows[0]


class _Db:
    """The list read, then the locked row."""

    def __init__(self, case: Any) -> None:
        self.answers = [_Rows([(case.id, case.validations)]), _Rows([case])]

    async def execute(self, _query: object) -> _Rows:
        return self.answers.pop(0)

    async def commit(self) -> None:
        return None


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        ("exercises", {"platform": "openaev", "type": "simulation", "id": SIMULATION}),
        ("atomic-testings", {"platform": "openaev", "type": "atomic_test", "id": SIMULATION}),
        ("", {}),
        (None, None),
    ],
)
async def test_the_kind_of_a_stored_openaev_id_is_asked_once(
    monkeypatch: pytest.MonkeyPatch, held: str | None, expected: dict[str, str] | None
) -> None:
    monkeypatch.setattr(check_source_types, "_asked", {})
    case = SimpleNamespace(id=uuid.uuid4(), validations=[_check(1)], state="analyzing")
    asked: list[str] = []

    async def read(_integration: str, path: str) -> Any:
        asked.append(path)
        if held is None:
            return None
        return {"id": SIMULATION} if held and f"/{held}/" in path else openaev_injects.GONE

    db: Any = _Db(case)
    written = await check_source_types.resolve_types(db, read=read, integration_ids=["i-1"])
    assert written == (0 if expected is None else 1)
    assert case.validations[0].get("source") == expected
    assert (case.state, case.validations[0]["result"]) == ("analyzing", "failed")
    # Answered or not, the next lap does not ask again.
    again: Any = _Db(case)
    count = len(asked)
    assert await check_source_types.resolve_types(again, read=read, integration_ids=["i-1"]) == 0
    assert len(asked) == count
