"""A PIR desk hunt case is keyed on its threat, never on the report the desk read (#6138).

The desk records a top threat with ``dedupe_key`` ``pir-desk:hunt:<threat id>`` and its subject the
threat; it sometimes filled ``source_external_id`` with the OpenCTI report it read. The case then opened
on ``manual:threat/opencti:report--<uuid>`` and every later ``pir-desk:hits:`` signal of the threat,
looked up on the threat id, found no case and waited ``pir_desk_hits_no_case``. The hunt now keys on the
threat whatever the source external id holds, and a case already open on the report key is joined.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents import opencti_pir_desk as desk
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_open
from app.services.ctem.scoping import admission, case_join, fix_resolution, pending_events, threat_keys
from app.services.ctem.scoping import scope_gate as gate
from tests.test_ctem_case_upgrade_family_3197 import NOW, ORG, _db, _opening_on, _Session  # noqa: F401 (fixture)

THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
REPORT = "report--0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
RULE = "c0ffee00-1111-4222-8333-bbbbbbbbbbbb"
THREAT_CASE_KEY = f"manual:threat/opencti:{THREAT}"
REPORT_CASE_KEY = f"manual:threat/opencti:{REPORT}"
CONFIRMED = {
    "outcome": "case",
    "state": "confirmed",
    "severity": "P3",
    "sla_hours": 168,
    "scope": {},
    "reason_code": gate.PIR_DESK_HUNT_CODE,
}


def _signal(dedupe: str, *, source: str | None = REPORT, decision: dict[str, Any] | None = None) -> Any:
    decision = dict(CONFIRMED if decision is None else decision)
    return cast(
        "Any",
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=ORG,
            trigger_path="relevant_threat",
            lens="world",
            source_provider="opencti",
            source_external_id=source,
            subject_kind="threat",
            subject_ref=THREAT,
            subject_label="APT-X",
            dedupe_key=dedupe,
            evidence={"pir": "PIR-1"},
            state=decision.get("state") or "confirmed",
            case_id=None,
            updated_at=None,
            decision=decision,
        ),
    )


def _hunt(**kwargs: Any) -> Any:
    return _signal(f"pir-desk:hunt:{THREAT}", **kwargs)


def _hits(**kwargs: Any) -> Any:
    waiting = {"outcome": "to_validate", "state": "to_validate", "reason_code": gate.PIR_DESK_HITS_NO_CASE_CODE}
    return _signal(f"pir-desk:hits:{RULE}", decision=kwargs.pop("decision", waiting), **kwargs)


@pytest.fixture(autouse=True)
def _no_decision_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_a: object, **_k: object) -> list[Any]:
        return []

    monkeypatch.setattr(case_join, "flag_decisions_on_join", none)


# -- keying (pure) ---------------------------------------------------------------------------------


def test_a_hunt_carrying_the_report_as_source_keys_on_its_threat() -> None:
    signal = _hunt()
    assert threat_keys.opencti_threat_key(signal, "manual") == THREAT_CASE_KEY
    fix = fix_resolution.fix_of(signal)
    assert fix.key == THREAT_CASE_KEY
    # The report key it opened under before is an alias, so a case still open on it is joined.
    assert REPORT_CASE_KEY in fix.aliases


def test_hits_carrying_a_source_id_key_on_the_threat_of_their_subject() -> None:
    signal = _hits()
    assert threat_keys.opencti_threat_key(signal, "manual") == THREAT_CASE_KEY
    assert fix_resolution.fix_of(signal).key == THREAT_CASE_KEY


def test_a_hunt_whose_source_is_its_threat_has_no_extra_alias() -> None:
    for source in (THREAT, THREAT.upper(), None, ""):
        fix = fix_resolution.fix_of(_hunt(source=source))
        assert fix.key == THREAT_CASE_KEY, source
        assert not any(a.startswith("manual:threat/opencti:") for a in fix.aliases), source


def test_a_split_of_such_a_signal_is_keyed_on_the_threat() -> None:
    # A split re-derives the case key from each moved signal with fix_of (ctem_cases_store._split_keys).
    assert fix_resolution.fix_of(_hunt()).key == THREAT_CASE_KEY
    assert fix_resolution.fix_of(_hits()).key == THREAT_CASE_KEY


def test_any_other_opencti_threat_keeps_its_source_external_id() -> None:
    signal = _signal(f"listener:{THREAT}", source="intrusion-set--1234")
    signal.evidence = {"stix_type": "intrusion-set"}
    assert threat_keys.opencti_threat_key(signal, "manual") == "manual:threat/opencti:intrusion-set--1234"
    assert threat_keys.opencti_source_aliases(signal, "manual") == []


# -- the case --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_hunt_opens_a_case_on_the_threat_and_the_hits_join_it() -> None:
    session = _Session()
    hunt = _hunt()
    case = await case_open.open_from_signal(_db(session), hunt, events=pending_events.PendingEvents(), now=NOW)
    assert case is not None and hunt.case_id == case.id
    assert THREAT_CASE_KEY in (case.keys or [])
    assert REPORT_CASE_KEY not in (case.keys or [])

    hits = _hits()
    joined = await case_join.join_threat_hits(_db(session), hits, events=pending_events.PendingEvents(), now=NOW)
    assert joined is case and hits.case_id == case.id
    assert hits.decision["reason_code"] == admission.JOINED_OPEN_CASE_CODE
    assert len(session.cases) == 1


@pytest.mark.asyncio
async def test_a_case_open_on_the_report_key_is_joined_and_gets_the_threat_key() -> None:
    session = _Session()
    former = CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Respond to APT-X",
        remediation_kind="manual",
        keys=[REPORT_CASE_KEY],
        state="new",
        demo=False,
    )
    session.add(former)
    hunt = _hunt()
    case = await case_open.open_from_signal(_db(session), hunt, events=pending_events.PendingEvents(), now=NOW)
    assert case is former and hunt.case_id == former.id
    assert former.keys == [REPORT_CASE_KEY, THREAT_CASE_KEY]
    assert len(session.cases) == 1

    hits = _hits()
    assert (
        await case_join.join_threat_hits(_db(session), hits, events=pending_events.PendingEvents(), now=NOW) is former
    )
    assert hits.decision["reason_code"] == admission.JOINED_OPEN_CASE_CODE


# -- the desk's wording ----------------------------------------------------------------------------


def test_the_desk_never_names_the_report_as_the_source_external_id() -> None:
    text = " ".join(desk._CASE_JOIN.split())
    assert "its source_external_id is the entity's own OpenCTI id or empty" in text
    assert "never the id of the report or Grouping you read it in" in text
