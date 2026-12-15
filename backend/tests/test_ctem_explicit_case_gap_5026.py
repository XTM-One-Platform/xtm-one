# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#5026: an explicit case_id accepts the case's own simulation recorded as exposure evidence.

The validation gate records a simulation verdict as ``evidence_type: exposure`` with
``source_mode: active``. #4831 (#4802) dropped such entries from ``case_simulations``, so
``record_ctem_case_detection_gap`` with ``case_id`` refused what the same call without it
recorded, and the case close no longer reached the case's items by simulation.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_case_delete as case_delete
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_cross_case_cancel_4802 import _matches, _sql
from tests.test_ctem_detection_desk_on_case_2393 import (  # noqa: F401
    SIMULATION, _propose, filed, validated)

ASSET = "5d6c1e2a-0b3f-4c8d-9e7a-1f2b3c4d5e6f"
SIM = "3f1c2a40-5b6d-4e7f-8a9b-0c1d2e3f4a5b"


def _active_exposure(ref: str) -> dict[str, Any]:
    """The validation entry the gate writes for a failed simulation (the issue's step 1)."""
    return {
        "provider": "openaev",
        "kind": "validation",
        "ref": ref,
        "result": "failed",
        "scope": "sample",
        "source_mode": "active",
        "evidence_type": "exposure",
        "conclusive": True,
    }


def _case(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {"id": uuid.uuid4(), "validations": [], "attack_path": None, "demo": False}
    base.update(kw)
    return SimpleNamespace(**base)


def test_an_active_exposure_validation_names_its_simulation() -> None:
    entry = _active_exposure(SIM)
    assert case_delete.simulation_of(entry) == SIM
    assert case_delete.case_simulations(_case(validations=[entry])) == [SIM]
    remediation = {**entry, "evidence_type": "remediation"}
    assert case_delete.simulation_of(remediation) == SIM


def test_the_4802_reads_are_still_never_simulations() -> None:
    entries = [
        # An agent-status read with the OpenAEV asset id as its ref.
        {"provider": "openaev", "kind": "agent_status", "ref": ASSET, "source_mode": "active"},
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "source_mode": "passive", "evidence_type": "exposure"},
        # An inventory read.
        {"provider": "openaev", "kind": "inventory", "ref": ASSET, "source_mode": "active"},
        # A passive exposure read, with no source_mode or a passive one.
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "evidence_type": "exposure"},
        {"provider": "openaev", "kind": "retest", "ref": ASSET, "evidence_type": "remediation"},
        # A version read, even marked active.
        {**_active_exposure(ASSET), "running_versions": [{"asset": "a"}]},
        # An active entry whose ref is the module id of an asset it attached.
        {**_active_exposure(ASSET), "assets": [{"asset_id": "x", "source_ids": [{"external_id": ASSET}]}]},
    ]
    assert [case_delete.simulation_of(e) for e in entries] == [None] * len(entries)
    assert case_delete.case_simulations(_case(validations=entries)) == []


def test_closing_the_case_reaches_its_items_by_simulation_again() -> None:
    case = _case(validations=[_active_exposure(SIM)])
    assert SIM in _sql(case)
    own = {"key": "ctem:f1:detection:x", "payload": {case_delete.SIMULATION_LINK_FIELD: SIM}}
    assert _matches(case, own)
    # An item naming another case is still left alone (#4802).
    other = {"key": "x", "payload": {case_delete.SIMULATION_LINK_FIELD: SIM, "ctem_case_id": str(uuid.uuid4())}}
    assert not _matches(case, other)


async def test_an_explicit_case_id_records_the_gap_like_the_path_without_it(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    case_env = validated
    case_env.case.validations = [_active_exposure(SIMULATION)]
    body = json.loads(
        await _propose(
            case_env,
            case_id=str(case_env.case.id),
            inject_id="inj-1",
            asset_id="host-1",
            root_cause="no_rule",
            remediation="x",
        )
    )
    assert body["case_id"] == str(case_env.case.id)
    assert len(filed) == 1


async def test_a_raw_provider_ref_counts_even_when_not_a_simulation_entry(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    """The definition case_ids_for_validation_ref applies: provider and raw ref."""
    case_env = validated
    case_env.case.validations = [{"provider": "openaev", "kind": "retest", "ref": SIMULATION, "source_mode": "passive"}]
    body = json.loads(
        await _propose(
            case_env,
            case_id=str(case_env.case.id),
            inject_id="inj-1",
            asset_id="host-1",
            root_cause="no_rule",
            remediation="x",
        )
    )
    assert body["case_id"] == str(case_env.case.id)


async def test_another_case_simulation_is_refused_with_the_refs_recorded(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    case_env = validated
    case_env.case.validations = [_active_exposure("sim-of-this-case")]
    answer = await _propose(
        case_env,
        case_id=str(case_env.case.id),
        inject_id="inj-1",
        asset_id="host-1",
        root_cause="no_rule",
        remediation="x",
    )
    assert answer.startswith(f"Simulation {SIMULATION} is not a validation of case {case_env.case.id}")
    assert "openaev/validation/sim-of-this-case" in answer and "none" not in answer
    assert filed == [] and case_env.db.commits == 0
    assert not [e for e in case_env.db.added if isinstance(e, CtemCaseEvent)]


@pytest.mark.parametrize("validations", [[], [{"provider": "openaev", "kind": "validation"}]])
async def test_a_case_with_no_ref_still_answers_none(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
    validations: list[dict[str, Any]],
) -> None:
    case_env = validated
    case_env.case.validations = validations
    answer = await _propose(
        case_env,
        case_id=str(case_env.case.id),
        inject_id="inj-1",
        asset_id="host-1",
        root_cause="no_rule",
        remediation="x",
    )
    assert "provider/kind/ref: none" in answer
