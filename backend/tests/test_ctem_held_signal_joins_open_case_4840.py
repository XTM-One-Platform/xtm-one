"""A held dependency signal an open upgrade case already covers joins that case (#4840).

Seen on a CTEM platform: a case ``Upgrade tar to 8.0.2 in <repo>`` was open, and a new tar CVE whose
fix is 8.0.0 had no EPSS read: the gate held it on the watchlist (``score_missing``) although upgrading
to 8.0.2 fixes it. Admission thresholds decide whether a fix deserves a case, not whether a CVE belongs
to a case that is already open: such a signal now joins the case, its decision says why.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services.ctem.cases import case_open
from app.services.ctem.scoping import admission, case_join, pending_events
from tests.test_ctem_case_upgrade_family_3197 import NOW, _db, _opening_on, _Session, _signal  # noqa: F401 (fixture)

PACKAGE, REPO = "tar", "acme/web"


def _held(fixed: str, code: str = "score_missing", *, repository: str = REPO) -> Any:
    signal = _signal(fixed, repository=repository, package=PACKAGE)
    signal.state = "watchlist"
    signal.decision = {"outcome": "watchlist", "state": "watchlist", "reason_code": code, "reason_params": {}}
    return signal


async def _open_case(session: _Session, fixed: str = "8.0.2") -> Any:
    case = await case_open.open_from_signal(
        _db(session), _signal(fixed, package=PACKAGE), events=pending_events.PendingEvents(), now=NOW
    )
    assert case is not None and case.fixed_version == fixed
    return case


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(admission.ADMISSION_HOLD_CODES))
async def test_a_held_signal_at_or_below_the_case_target_joins_it(code: str) -> None:
    session = _Session()
    case = await _open_case(session)
    signal = _held("8.0.0", code)
    joined = await case_join.join_held_signal(
        _db(session), signal, events=pending_events.PendingEvents(), now=NOW + timedelta(minutes=1)
    )
    assert joined is case
    assert signal.case_id == case.id and signal.state == "case_opened"
    assert f"upgrade:{REPO}/{PACKAGE}@8.0.0" in case.keys
    # The target never moves down, and no second case opens.
    assert case.fixed_version == "8.0.2" and len(session.cases) == 1
    assert signal.decision["reason_code"] == admission.JOINED_OPEN_CASE_CODE
    assert signal.decision["reason_params"]["held_on"] == code
    assert signal.decision["reason"].startswith(f"joined open case upgrade:{REPO}/{PACKAGE}@8.0.2")
    assert "admission thresholds not applied" in signal.decision["reason"]


@pytest.mark.asyncio
async def test_no_open_case_leaves_the_watchlist_unchanged() -> None:
    session = _Session()
    signal = _held("8.0.0")
    before = dict(signal.decision)
    assert await case_join.join_held_signal(_db(session), signal, now=NOW) is None
    assert signal.state == "watchlist" and signal.case_id is None and signal.decision == before


@pytest.mark.asyncio
async def test_a_fixed_version_above_the_case_target_does_not_join() -> None:
    session = _Session()
    case = await _open_case(session)
    signal = _held("8.0.3")
    assert await case_join.join_held_signal(_db(session), signal, now=NOW) is None
    assert signal.state == "watchlist" and signal.case_id is None
    assert f"upgrade:{REPO}/{PACKAGE}@8.0.3" not in case.keys


@pytest.mark.asyncio
async def test_another_repository_or_another_hold_does_not_join() -> None:
    session = _Session()
    await _open_case(session)
    assert await case_join.join_held_signal(_db(session), _held("8.0.0", repository="acme/api"), now=NOW) is None
    # A scope hold (no primary asset, criticality) is not an admission threshold: it stays held.
    assert await case_join.join_held_signal(_db(session), _held("8.0.0", "below_scope_threshold"), now=NOW) is None


def test_the_case_loop_prompt_states_the_join_rule_once() -> None:
    rule = ba.CTEM_DEPENDENCY_CVE_JOIN_RULE
    assert "affected_package, repository, fixed_version" in rule
    for code in admission.ADMISSION_HOLD_CODES:
        assert code in rule
    assert ba.CTEM_F1_CASE_ASSIGNMENT["prompt"].count(rule) == 1
