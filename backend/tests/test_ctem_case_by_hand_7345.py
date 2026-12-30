# SPDX-License-Identifier: Apache-2.0
"""A person takes a case to its end from its page (#7345).

The fixed version a person records is the case's fix, with who and where they read it; an update refuses a field it
does not know; a passing test says why it closes no upgrade; no history line carries an issue number.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_asset_table, person_fix, validation_record
from app.services.ctem.cases import cases as rules
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.reporting import cases_view
from tests.test_ctem_cases_api import api  # noqa: F401 (the shared API fixture)
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _case
from tests.test_ctem_macos_case_lines_6694 import _fold

PERSON = "3b1c0d6e-0000-4000-8000-000000000001"


class _Db:
    """The history of one case: what is added is what the next read finds."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, _statement: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [r for r in self.added if r.kind == person_fix.KIND])


@pytest.fixture(autouse=True)
def _no_open_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_args: Any, **_kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(person_fix.decision_recheck, "flag_open_decisions", _none)


def _fix_case(kind: str, **kw: Any) -> Any:
    fields = {"state": "remediating", "remediation_kind": kind, "product_label": "nginx", "fixed_version": None}
    return _case(**{**fields, "fixed_versions": {}, **kw})


async def _record(db: _Db, case: Any, version: str, *, minutes: int = 0, **kw: Any) -> None:
    given = {"product": None, "source": "vendor advisory", "actor": PERSON, **kw}
    await person_fix.record(cast("Any", db), case, version=version, now=NOW + timedelta(minutes=minutes), **given)


@pytest.mark.parametrize("kind", ["patch", "upgrade", "manual"])
async def test_the_recorded_version_is_the_fix_of_the_case_with_who_and_where(kind: str) -> None:
    db, case = _Db(), _fix_case(kind)
    await _record(db, case, "1.27.4")
    assert case_asset_table.known_fix(case) == "1.27.4"
    entry = person_fix.view(case, db.added, [])
    assert entry["refusal"] is None and entry["named_by_sources"] == []
    assert entry["person"] == {
        "version": "1.27.4",
        "product": "nginx",
        "source": "vendor advisory",
        "by": PERSON,
        "at": NOW.isoformat(),
    }


async def test_the_devices_are_compared_with_it_and_the_ask_goes_away() -> None:
    db, case = _Db(), _fix_case("patch")
    row, table = _fold(case, versions=["nginx 1.27.4"], status="not_comparable")
    assert row["state"] == "fix_unknown" and "fixed version" in table["closing"]["decision"]
    await _record(db, case, "1.27.4")
    row, table = _fold(case, versions=["nginx 1.27.4"], status="fixed")
    assert row["state"] == "fixed" and not table["closing"].get("decision")
    row, _table = _fold(case, versions=["nginx 1.20.0"], status="below_fixed")
    assert row["state"] != "fix_unknown" and row["fixed_version"] == "1.27.4"


@pytest.mark.parametrize("kind", ["patch", "upgrade"])
async def test_recording_again_corrects_the_persons_own_version_down_too(kind: str) -> None:
    db, case = _Db(), _fix_case(kind)
    await _record(db, case, "1.29.0")
    await _record(db, case, "1.27.4", minutes=1)
    assert case.fixed_version == "1.27.4"
    assert db.added[-1].from_value == "1.29.0"
    assert person_fix.view(case, db.added, [])["person"]["version"] == "1.27.4"


async def test_a_version_a_source_names_later_is_shown_beside_it() -> None:
    db, case = _Db(), _fix_case("upgrade")
    await _record(db, case, "1.27.4")
    issues = [{"fixed_version": "1.27.5"}, {"fixed_version": "1.27.4"}, {"fixed_version": None}]
    assert person_fix.view(case, db.added, issues)["named_by_sources"] == ["1.27.5"]
    case.fixed_version = "1.27.5"  # what a retarget writes
    entry = person_fix.view(case, db.added, [])
    assert (entry["person"]["version"], entry["named_by_sources"]) == ("1.27.4", ["1.27.5"])
    assert entry["refusal"] == person_fix.NAMED_BY_SOURCE


async def test_a_patch_case_takes_the_missing_product_and_keeps_the_sources_fix() -> None:
    db, case = _Db(), _fix_case("patch", fixed_versions={"openssl": "3.0.15"}, fixed_version="3.0.15")
    with pytest.raises(rules.CaseRuleError, match="already names the fix"):
        await _record(db, case, "3.0.14", product="openssl")
    assert db.added == []
    await _record(db, case, "1.27.4", product="nginx")
    assert case.fixed_versions == {"openssl": "3.0.15", "nginx": "1.27.4"}


@pytest.mark.parametrize(
    ("fields", "given", "said"),
    [
        ({"remediation_kind": "config"}, {}, "no version closes this case"),
        ({"state": "resolved"}, {}, "reopen it"),
        ({"fixed_version": "1.27.5"}, {}, "already names the fixed version"),
        ({}, {"version": "latest"}, "not a version"),
        ({}, {"source": " "}, "where the fixed version comes from"),
        ({"product_label": None}, {}, "name the product"),
    ],
)
async def test_a_refused_version_writes_nothing(fields: dict[str, Any], given: dict[str, Any], said: str) -> None:
    db, case = _Db(), _fix_case("upgrade", **fields)
    held = case.fixed_version
    with pytest.raises(rules.CaseRuleError, match=said):
        await _record(db, case, **{"version": "1.27.4", **given})
    assert db.added == [] and case.fixed_version == held


async def test_the_page_records_it_and_reads_it_back(api):  # noqa: F811
    api.case.remediation_kind, api.case.fixed_version, api.case.fixed_versions = "upgrade", None, {}
    api.case.product_label = "nginx"
    body = {"fixed_version": "1.27.4", "fixed_version_source": "vendor advisory"}
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["fixed_version"] == "1.27.4"


@pytest.mark.parametrize(
    ("held", "version", "code", "fix"),
    [(None, "latest", "invalid_version", None), ("1.27.5", "1.27.4", "named_by_source", "1.27.5")],
)
async def test_a_refused_version_answers_a_code_the_page_words(
    api: Any,  # noqa: F811
    held: str | None,
    version: str,
    code: str,
    fix: str | None,
) -> None:
    api.case.remediation_kind, api.case.fixed_version, api.case.fixed_versions = "upgrade", held, {}
    async with api.client as client:
        body = {"fixed_version": version, "fixed_version_source": "vendor advisory"}
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json=body)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert (detail["code"], detail["fix"]) == (code, fix) and detail["message"]
    assert api.db.commits == 0


@pytest.mark.parametrize("path", ["{id}", "bulk"])
async def test_an_unknown_field_is_refused_with_its_name(api, path: str):  # noqa: F811
    async with api.client as client:
        if path == "bulk":
            response = await client.post(
                "/api/v1/ctem-cases/bulk", json={"case_ids": [str(api.case.id)], "fixed_version": "1.0"}
            )
        else:
            response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"note": "x", "stat": "resolved"})
    assert response.status_code == 422
    assert ("fixed_version" if path == "bulk" else "stat") in response.text
    assert api.db.commits == 0


@pytest.mark.parametrize(
    ("evidence_type", "state", "result"), [(None, "validating", "inconclusive"), ("remediation", "resolved", "passed")]
)
async def test_a_pass_on_an_upgrade_says_why_it_closes_nothing(
    monkeypatch: pytest.MonkeyPatch, evidence_type: str | None, state: str, result: str
) -> None:
    async def _nothing(*_args: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(validation_record, "_left_open", _nothing)
    monkeypatch.setattr(validation_record.close_cancel, "cancel_on_close", _nothing)
    db, case = _Db(), _fix_case("upgrade", state="validating", validations=[])
    await validation_record.record_validation(
        cast("Any", db),
        case,
        provider="manual",
        kind="manual",
        ref="CHG-1",
        result="passed",
        evidence_type=evidence_type,
        actor=PERSON,
        actor_kind="user",
        now=NOW,
    )
    entry = case.validations[-1]
    assert (case.state, entry["result"]) == (state, result)
    assert ("not_conclusive_reason" in entry) is (evidence_type is None)
    # The history says why in plain words; the field to send next is for the caller alone.
    [event] = [r for r in db.added if r.kind == "validation"]
    assert event.reason == (validation_record.TEST_PROVES_NO_FIX if evidence_type is None else None)
    assert "evidence_type" in entry.get("not_conclusive_reason", "evidence_type")


def test_no_history_line_carries_an_issue_number() -> None:
    plain = cases_view.plain_reason
    assert plain(PERSON, "Priority taken from the merged cases (#5690): due date") == (
        "Priority taken from the merged cases: due date"
    )
    assert plain(SYSTEM_ACTOR, "duplicate open case of the same fix (#2558)") == "duplicate open case of the same fix"
    assert plain(PERSON, "see our ticket (#4242)") == "see our ticket (#4242)"
    row = CtemCaseEvent(actor=SYSTEM_ACTOR, kind="note", at=NOW, reason="rolled up per group (#3202)")
    assert cases_view.plain_reason(row.actor, row.reason) == "rolled up per group"
