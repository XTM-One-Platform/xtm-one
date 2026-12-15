"""#5222 S3: the CTEM settings writes of the signals and ctem tiles, and update_organization's refusal.

``update_ctem_signals_settings`` sets the outside lens and the evidence health pass,
``update_ctem_cases_settings`` the prioritization policy rules and the validation
sample; each refuses a path of the other (naming it) and a non-administrator.
``update_organization`` refuses a CTEM setting of the primary profile, naming its write.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.core import database
from app.core.config import settings
from app.services import audit
from app.services.builtin_tools import ctem_settings
from app.services.builtin_tools.ctem_settings import (
    CASES_SETTINGS_UPDATE_TOOL, SIGNALS_SETTINGS_UPDATE_TOOL,
    build_ctem_settings_tools, owned_field_refusal, settings_owner)
from app.services.organization import profile_changes

ADMIN = str(uuid.uuid4())


class _Session:
    def __init__(self, is_admin: bool) -> None:
        self.is_admin = is_admin
        self.committed = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def get(self, _model: Any, _id: Any) -> Any:
        return SimpleNamespace(id=_id, is_admin=self.is_admin)

    async def commit(self) -> None:
        self.committed = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(session=_Session(True), applied=None, audit=None)

    async def _apply(_db: Any, **kwargs: Any) -> dict[str, Any]:
        state.applied = kwargs
        fields = [c["field"] for c in kwargs["changes"]]
        return {"organization_id": str(uuid.uuid4()), "organization": "Acme", "revision": 7, "fields": fields}

    async def _log(_db: Any, **kwargs: Any) -> None:
        state.audit = kwargs

    monkeypatch.setattr(database, "async_session", lambda: state.session)
    monkeypatch.setattr(profile_changes, "apply_changes", _apply)
    monkeypatch.setattr(audit, "log_audit", _log)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    return state


def _handler(name: str) -> Any:
    _defs, executor = build_ctem_settings_tools(user_id=ADMIN)
    return executor.handler(name)


async def test_an_administrator_sets_a_signals_setting(world: SimpleNamespace) -> None:
    answer = await _handler(SIGNALS_SETTINGS_UPDATE_TOOL)(changes=[{"field": "owned_domains", "value": ["a.org"]}])
    assert answer.startswith("Saved revision 7 of the CTEM signals settings: owned_domains.")
    assert world.applied["author_user_id"] == uuid.UUID(ADMIN)
    assert world.audit["entity_type"] == "ctem_settings"
    assert world.session.committed


async def test_an_administrator_sets_a_cases_rule(world: SimpleNamespace) -> None:
    change = {"field": "prioritization_policy.cvss_min", "value": 7.0}
    answer = await _handler(CASES_SETTINGS_UPDATE_TOOL)(changes=[change], revision=6)
    assert answer.startswith("Saved revision 7 of the CTEM cases settings")
    assert world.applied["revision"] == 6


async def test_a_path_of_the_other_tile_is_refused_naming_its_write(world: SimpleNamespace) -> None:
    answer = await _handler(SIGNALS_SETTINGS_UPDATE_TOOL)(
        changes=[{"field": "prioritization_policy.cvss_min", "value": 7.0}]
    )
    assert answer.startswith("Refused:") and CASES_SETTINGS_UPDATE_TOOL in answer
    answer = await _handler(CASES_SETTINGS_UPDATE_TOOL)(changes=[{"field": "sector", "value": "x"}])
    assert answer.startswith("Refused:") and "update_organization" in answer
    assert world.applied is None


async def test_a_non_administrator_is_refused_and_nothing_is_saved(world: SimpleNamespace) -> None:
    world.session = _Session(False)
    answer = await _handler(SIGNALS_SETTINGS_UPDATE_TOOL)(changes=[{"field": "owned_domains", "value": ["a.org"]}])
    assert answer.startswith("Refused: only an administrator")
    assert world.applied is None


async def test_a_validation_error_saves_nothing(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _bad(_db: Any, **_kwargs: Any) -> Any:
        raise profile_changes.ProfileChangeError("'address_ranges': not a CIDR block")

    monkeypatch.setattr(profile_changes, "apply_changes", _bad)
    answer = await _handler(SIGNALS_SETTINGS_UPDATE_TOOL)(changes=[{"field": "address_ranges", "value": ["x"]}])
    assert answer.startswith("Not saved: 'address_ranges'")
    assert not world.session.committed


def test_each_setting_has_one_owner_and_organization_fields_none() -> None:
    assert settings_owner("attack_surface") == SIGNALS_SETTINGS_UPDATE_TOOL
    assert settings_owner("validation_sample_groups") == CASES_SETTINGS_UPDATE_TOOL
    assert settings_owner("prioritization_policy.kev_always_in") == CASES_SETTINGS_UPDATE_TOOL
    for organization_field in ("sector", "primary_assets", "fx_rates", "enterprise_knowledge", "pir_details"):
        assert settings_owner(organization_field) is None
    assert not set(ctem_settings.SIGNALS_WRITABLE) & set(ctem_settings.cases_writable())


def test_update_organization_refuses_a_ctem_setting_and_names_its_write() -> None:
    line = owned_field_refusal([{"field": "sector", "value": "x"}, {"field": "owned_domains", "value": []}])
    assert line is not None and SIGNALS_SETTINGS_UPDATE_TOOL in line
    assert owned_field_refusal([{"field": "sector", "value": "x"}]) is None


async def test_update_organization_refuses_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.builtin_tools import organization_write as module

    async def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:  # pragma: no cover - refused first
        raise AssertionError("apply_changes reached for a CTEM setting")

    monkeypatch.setattr(profile_changes, "apply_changes", _must_not_run)
    _defs, executor = module.build_organization_context_write_tools(user_id=ADMIN, caller_is_admin=True)
    handler: Any = executor.handler(module.ORGANIZATION_UPDATE_TOOL)
    answer = str(await handler(changes=[{"field": "prioritization_policy.cvss_min", "value": 7.0}]))
    assert answer.startswith("Not saved:") and CASES_SETTINGS_UPDATE_TOOL in answer


def test_each_tile_carries_its_write() -> None:
    from app.services.builtin_tools.ctem import (cases_tool_names,
                                                 signals_tool_names)

    assert SIGNALS_SETTINGS_UPDATE_TOOL in signals_tool_names()
    assert CASES_SETTINGS_UPDATE_TOOL in cases_tool_names()
    assert SIGNALS_SETTINGS_UPDATE_TOOL not in cases_tool_names()
