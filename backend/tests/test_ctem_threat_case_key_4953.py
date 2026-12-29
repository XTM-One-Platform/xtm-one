"""A relevant_threat case keys on the OpenCTI internal id; an update records what it changed (#4953).

A threat signal (an Intrusion Set, Threat Actor, Campaign or Malware) was deduplicated on the
OpenCTI internal id (#2505) but its case keyed on its name: a rename, a merge or a delivery under
another alias opened a second case for one threat. ``fix_of`` now keys it on the internal id and
keeps the former name keys (its name, its label, its aliases) as aliases, so an open case keyed on
a name is joined and no duplicate is opened. An ``update`` delivery records the change clauses of
its OpenCTI message in the evidence (``changes``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.integrations.providers.opencti import deliveries as opencti
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.scoping import fix_resolution, open_cases, opening_pause
from app.services.ctem.signals import signal_listeners as listeners

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
ORG = uuid.uuid4()
INTERNAL = "5f2c9a1e-0b7d-4c3e-9f21-8a6b4d2e1c00"
THREAT_ROW = next(r for r in listeners.LISTENERS if r.trigger_path == "relevant_threat" and r.subject_kind == "threat")


def _delivery(name: str, event: str = "create", message: str = "", **data: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "intrusion-set",
        "id": f"intrusion-set--{uuid.uuid4()}",
        "name": name,
        "extensions": {opencti.OPENCTI_EXTENSION: {"id": INTERNAL}},
        **data,
    }
    return {"type": event, "data": body, "_opencti_event": {"message": message}}


def _signal_from(fields: dict[str, Any], **kw: Any) -> CtemSignal:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="relevant_threat",
        lens="world",
        source_provider="opencti",
        source_external_id=fields["external_id"],
        subject_kind="threat",
        subject_ref=fields["ref"],
        subject_label=fields["label"],
        evidence=fields["evidence"],
        state="confirmed",
        case_id=None,
        updated_at=None,
        decision={"outcome": "case", "state": "confirmed", "severity": "P2", "sla_hours": 72, "scope": {}},
    )
    base.update(kw)
    return cast("CtemSignal", SimpleNamespace(**base))


def _signal(name: str, **data: Any) -> CtemSignal:
    fields = opencti.signal(THREAT_ROW, _delivery(name, **data))
    assert fields is not None
    return _signal_from(fields)


def test_a_rename_keeps_the_case_key() -> None:
    before = fix_resolution.fix_of(_signal("APT-X"))
    after = fix_resolution.fix_of(_signal("Fancy Panda"))
    assert before.key == after.key == f"manual:threat/opencti:{INTERNAL}"
    assert before.kind == after.kind == "manual"
    # The former name key stays an alias, so an open case keyed on it is joined.
    assert "manual:threat/apt-x" in before.aliases
    assert "manual:threat/fancy panda" in after.aliases


def test_an_alias_delivery_carries_every_former_name_key() -> None:
    fix = fix_resolution.fix_of(_signal("Fancy Panda", aliases=["APT-X", "apt-x", "Strontium"]))
    assert fix.key == f"manual:threat/opencti:{INTERNAL}"
    assert set(fix.aliases) == {"manual:threat/fancy panda", "manual:threat/apt-x", "manual:threat/strontium"}


def test_a_signal_with_no_internal_id_keeps_its_name_key() -> None:
    fields = {"external_id": None, "ref": "APT-X", "label": "APT-X", "evidence": {"stix_type": "intrusion-set"}}
    fix = fix_resolution.fix_of(_signal_from(fields))
    assert fix.key == "manual:threat/apt-x"
    assert fix.aliases == ()


def test_an_indicator_sighting_keeps_its_subject_key() -> None:
    fields = {
        "external_id": "sighting-internal",
        "ref": "indicator--1",
        "label": None,
        "evidence": {"stix_type": "sighting", "indicator": "indicator--1"},
    }
    assert fix_resolution.fix_of(_signal_from(fields)).key == "manual:threat/indicator--1"


def test_a_vulnerability_signal_is_untouched() -> None:
    fields = {
        "external_id": INTERNAL,
        "ref": "CVE-2026-1",
        "label": "CVE-2026-1",
        "evidence": {"stix_type": "vulnerability"},
    }
    fix = fix_resolution.fix_of(_signal_from(fields, trigger_path="new_vulnerability", subject_kind="vulnerability"))
    assert fix.key == "patch:vulnerability/cve-2026-1"


def test_an_update_records_what_changed() -> None:
    message = (
        "`admin` updates `Fancy Panda` - replaces `Russia` in `Country` - adds `Windows` in `Targets`"
        " - removes `T1003` in `Uses`"
    )
    fields = opencti.signal(THREAT_ROW, _delivery("Fancy Panda", event="update", message=message))
    assert fields is not None
    assert fields["evidence"]["changes"] == [
        {"action": "replaces", "field": "Country", "value": "Russia"},
        {"action": "adds", "field": "Targets", "value": "Windows"},
        {"action": "removes", "field": "Uses", "value": "T1003"},
    ]


def test_a_count_only_update_or_a_create_records_no_changes() -> None:
    update = opencti.signal(THREAT_ROW, _delivery("X", event="update", message="Update 1 elements"))
    create = opencti.signal(THREAT_ROW, _delivery("X", message="replaces `a` in `B`"))
    assert update is not None and "changes" not in update["evidence"]
    assert create is not None and "changes" not in create["evidence"]


def test_changes_are_bounded() -> None:
    message = " - ".join(f"adds `{'v' * 300}{n}` in `F{n}`" for n in range(15))
    changes = opencti.opencti_changes(message)
    assert len(changes) == opencti.MAX_CHANGES
    assert all(len(c["value"]) == opencti.CHANGE_VALUE_MAX for c in changes)
    assert opencti.opencti_changes(None) == []


def _case(keys: list[str]) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Respond to APT-X",
        remediation_kind="manual",
        keys=keys,
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW - timedelta(days=1),
        trigger_path="relevant_threat",
        risk_scenario_ids=[],
        severity="P2",
        sla_due_at=NOW + timedelta(hours=48),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
        product_label=None,
        created_at=NOW - timedelta(days=1),
    )


class _Session:
    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def get(self, _model: object, case_id: object, **_options: object) -> CtemCase | None:
        return next((c for c in self.cases if c.id == case_id), None)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        cases = self.cases
        return SimpleNamespace(scalars=lambda: iter(cases))


@pytest.fixture(autouse=True)
def _opening_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def take(_vertical: str) -> bool:
        return True

    async def no_lock(*_a: object, **_k: object) -> None:
        return None

    async def route(*_a: object, **_k: object) -> SimpleNamespace:
        from app.services.ctem.cases.case_owner import Route

        return Route()  # nobody to route to (#5271: a real empty route)

    from app.services.ctem.cases import case_owner as ctem_case_owner

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(opening_budget, "take_opening_token", take)
    monkeypatch.setattr(open_cases, "hold_key_lock", no_lock)
    monkeypatch.setattr(ctem_case_owner, "route_for_signal", route)


@pytest.mark.asyncio
async def test_an_open_case_on_the_former_name_key_is_joined_after_a_rename() -> None:
    former = _case(["manual:threat/apt-x"])
    session = _Session([former])
    signal = _signal("Fancy Panda", aliases=["APT-X"])
    case = await case_open.open_from_signal(cast("AsyncSession", session), signal, now=NOW)
    assert case is former
    assert not any(isinstance(r, CtemCase) for r in session.added)
    # The id key is added to the case, so the next delivery matches it directly.
    assert f"manual:threat/opencti:{INTERNAL}" in former.keys


@pytest.mark.asyncio
async def test_an_open_case_on_the_id_key_is_joined_under_any_name() -> None:
    held = _case([f"manual:threat/opencti:{INTERNAL}"])
    session = _Session([held])
    assert await case_open.open_from_signal(cast("AsyncSession", session), _signal("Totally New Name"), now=NOW) is held
    assert not any(isinstance(r, CtemCase) for r in session.added)
