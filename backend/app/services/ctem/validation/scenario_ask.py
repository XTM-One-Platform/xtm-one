# SPDX-License-Identifier: Apache-2.0

"""Completing the ask of a scenario."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.scoping import case_history
from app.services.ctem.validation import card_warnings, missing_scenario
from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.ctem.validation import validation_scenario as ctem_validation_scenario

logger = logging.getLogger(__name__)


async def complete_gate_ask(
    db: AsyncSession,
    correlation_key: object,
    ask: Mapping[str, Any] | None,
    *,
    payload: object = None,
    user_id: object = None,
) -> Mapping[str, Any] | None:
    """*ask* completed from its case when it is a validation card, else as given (#2468).

    Never fails a work item write: a case that cannot be read leaves the ask as given. The item's
    *payload* says whether the gate re-tests one atomic test (:func:`is_atomic_gate`, #4913). The scenario's
    OpenAEV healthcheck, read as *user_id* (the item's user), is said first when it reports an error
    (:mod:`ctem_validation_healthcheck`, #5302); a healthcheck that could not be read says so too, with the
    precondition recorded on *payload* (#5507). The recommendation stays the agent's (#7190). Every run
    option carries an unscored sentence while a check fails under OpenAEV scoring (#6091).
    """
    if not ask:
        return ask
    # #6091: the card is completed from the agent's own effects; the unscored sentence is written again below.
    ask = healthcheck.without_unscored(ask)

    case_id = measurement.case_id_of(correlation_key)
    if case_id is None:
        return ask
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, case_id)
        if case is None:
            return ask
        events = (await case_history.events_of(db, [case.id])).get(case.id, [])
    except Exception:  # the card is written whatever the case answers
        logger.info("CTEM validation scenario unavailable for %s", case_id, exc_info=True)
        return ask
    # #5639: the scenario the gate re-tests (named on its payload) and the package recorded with it; on a
    # merged case the newest scenario event may be another threat's.
    found, latest = ctem_validation_scenario.gate_scenario(events, payload)
    package = ctem_validation_scenario.gate_package(events, found, latest)
    if found is None and package is None:
        return ask
    atomic = ctem_validation_scenario.is_atomic_gate(payload)
    # #6101: a step re-test or a build-only gate keeps the agent's card; only the links and the line are added.
    scoped = not atomic and ctem_validation_scenario.keeps_agent_card(ask, payload)
    if found is None and not atomic and not scoped and package and package.get("coverage_id"):
        # #7339: without OpenAEV nothing builds one: the case is validated by a person, or closed on evidence.
        if await missing_scenario.validation_module_absent(db):
            return ctem_validation_scenario.complete_ask(
                missing_scenario.manual_validation_ask(ask), None, package, package.get("name")
            )
        # #4964: the coverage built no scenario yet: never a launch card on a test nobody can open.
        return ctem_validation_scenario.complete_ask(
            missing_scenario.scenario_missing_ask(ask, package), None, package, package.get("name")
        )
    # The threat is what the scenario emulates: the threat package, else the scenario itself; never
    # the case title, which names the remediation (UX round 1 of #2485).
    threat = (package or {}).get("name") or (found or {}).get("name") or None
    checks_ran, version_check_failed = ctem_validation_scenario.case_checks(getattr(case, "validations", None), events)
    out = ctem_validation_scenario.complete_ask(
        ask,
        found,
        package,
        threat,
        patch_case=getattr(case, "remediation_kind", None) in ctem_validation_scenario.PATCH_KINDS,
        checks_ran=checks_ran,
        version_check_failed=version_check_failed,
        atomic=atomic,
        scoped=scoped,
        approved=len(ctem_validation_scenario.approved_inject_ids(payload) or []) if scoped else 0,
    )
    if atomic or not found or not found.get("scenario_id"):
        return out
    out = ctem_validation_scenario._with_other_scenario(out, found, latest)
    errors = await healthcheck.scenario_errors(db, user_id, found["scenario_id"])
    # #6665: read whatever the healthcheck answers: a step with no expectation fails no check and is not run.
    rows = (
        None
        if ctem_validation_scenario.launches_nothing(payload, ask)
        else await healthcheck.scenario_injects(db, user_id, found["scenario_id"])
    )
    left_out = healthcheck.steps_left_out(rows, out.get("options"), payload)
    if errors is not None:
        # #6171: a collector error is judged per inject, against the injects each option plays.
        coverage = (
            await healthcheck.scenario_coverage(db, user_id, rows) if card_warnings.COLLECTOR_CHECK in errors else None
        )
        return healthcheck.apply_errors(out, errors, payload=payload, coverage=coverage, left_out=left_out)
    # #5552: the platform could not read it; a healthcheck the filing agent read and recorded leads instead.
    recorded = healthcheck.recorded_healthcheck(payload)
    if recorded is not None:
        failed, warned = recorded
        return healthcheck.apply_errors(out, failed, payload=payload, warnings=warned, left_out=left_out)
    reason = healthcheck.last_unread_reason()
    return healthcheck.apply_errors(out, None, payload=payload, reason=reason, left_out=left_out)
