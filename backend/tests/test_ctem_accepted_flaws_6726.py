# SPDX-License-Identifier: Apache-2.0

"""#6726: on a key an accepted case holds, the recompute routes each issue by what the acceptance covers (pure)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases as rules

KEY = "upgrade:vendor/product@latest"
A, B = "CVE-2026-1001", "CVE-2026-1002"


def _issue(ext: str, cve: str | None, *, fixed: str | None = None) -> SourceIssue:
    return SourceIssue(
        source="opencti", external_id=ext, name=cve or ext, cve=cve, product="Product", vendor="Vendor",
        fixed_version=fixed,
    )  # fmt: skip


def _accepted(members: dict[str, bool] | None = None, **over: Any) -> rules.CaseSnapshot:
    covered = rules.AcceptedFlaws({A: None}, frozenset({"opencti:a"}))
    values: dict[str, Any] = {"id": "accepted", "keys": [KEY], "state": "accepted_risk", "accepted": covered}
    return rules.CaseSnapshot(members=members or {"opencti:a": True}, **{**values, **over})


def _open(members: dict[str, bool] | None = None, **over: Any) -> rules.CaseSnapshot:
    return rules.CaseSnapshot(**{"id": "open", "keys": [KEY], "state": "new", "members": members or {}, **over})


def _plans(cases: list[rules.CaseSnapshot], *issues: SourceIssue) -> dict[str | None, rules.CasePlan]:
    return {p.case_id: p for p in rules.plan_recompute(cases, issues)}


def test_a_new_flaw_asks_for_a_case_of_its_own() -> None:
    plans = _plans([_accepted()], _issue("a", A), _issue("b", B))
    assert plans[None].add == ["opencti:b"]
    assert (plans["accepted"].add, plans["accepted"].new_state) == ([], None)


@pytest.mark.parametrize("accepted_first", [True, False])
def test_two_cases_on_one_key_each_keep_their_flaw(accepted_first: bool) -> None:
    cases = [_accepted(), _open({"opencti:b": True})]
    plans = _plans(cases if accepted_first else cases[::-1], _issue("a", A), _issue("b", B))
    assert set(plans) == {"accepted", "open"}
    for plan in plans.values():
        assert (plan.add, plan.reopen, plan.resolve, plan.add_keys) == ([], [], [], [])


@pytest.mark.parametrize("accepted_first", [True, False])
def test_the_open_case_of_the_key_comes_before_a_resolved_one(accepted_first: bool) -> None:
    cases = [_accepted(), _open(id="old", state="resolved"), _open()]
    plans = _plans(cases if accepted_first else cases[::-1], _issue("b", B))
    assert plans["open"].add == ["opencti:b"] and plans["old"].add == []


def test_a_member_that_joined_after_the_acceptance_never_comes_back_under_it() -> None:
    plans = _plans([_accepted({"opencti:a": True, "opencti:b": False})], _issue("a", A), _issue("b", B))
    assert plans["accepted"].reopen == [] and plans["accepted"].leave == ["opencti:b"]
    assert plans[None].add == ["opencti:b"]


def test_a_pin_a_merge_brought_is_no_acceptance() -> None:
    held = {"opencti:a": True, "opencti:b": True}
    plans = _plans([_accepted(held, pinned_issues=["opencti:a", "opencti:b"])], _issue("a", A), _issue("b", B))
    assert plans["accepted"].leave == ["opencti:b"] and plans[None].add == ["opencti:b"]


def test_a_covered_flaw_that_comes_back_stays_accepted() -> None:
    plans = _plans([_accepted({"opencti:a": False})], _issue("a", A))
    assert set(plans) == {"accepted"} and plans["accepted"].reopen == ["opencti:a"]


def test_a_covered_flaw_under_another_member_id_stays_accepted() -> None:
    assert set(_plans([_accepted()], _issue("a2", A))) == {"accepted"}


def test_an_issue_with_no_cve_is_compared_by_its_id() -> None:
    covered = rules.AcceptedFlaws(members=frozenset({"opencti:x"}))
    plans = _plans([_accepted({"opencti:x": True}, accepted=covered)], _issue("x", None), _issue("y", None))
    assert plans[None].add == ["opencti:y"] and plans["accepted"].add == []


def test_a_new_flaw_that_moves_the_target_does_not_move_the_accepted_case() -> None:
    held = _accepted(keys=["upgrade:vendor/product@1.2"])
    plans = _plans([held], _issue("a", A, fixed="1.2"), _issue("b", B, fixed="1.3"))
    assert plans["accepted"].add_keys == [] and plans["accepted"].remediation is None
    assert plans[None].add == ["opencti:b"]
    # The fix of the accepted flaw alone moves its case, as before.
    alone = _plans([held], _issue("a", A, fixed="1.4"))
    assert alone["accepted"].add_keys == ["upgrade:vendor/product@1.4"]


def test_a_case_that_is_not_accepted_takes_every_issue_of_its_key() -> None:
    plans = _plans([_open({"opencti:a": True})], _issue("a", A), _issue("b", B))
    assert set(plans) == {"open"} and plans["open"].add == ["opencti:b"]


def test_a_covered_flaw_on_another_asset_goes_to_the_gate() -> None:
    covered = rules.AcceptedFlaws({A: frozenset({"srv-a"})})
    same, other = (replace(_issue("a", A), assets=names) for names in (("SRV-A",), ("srv-a", "lap-b")))
    assert (covered.covers(same), covered.covers(other)) == (True, False)
