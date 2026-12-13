# SPDX-License-Identifier: Apache-2.0

"""#5251 slice 1: the signals, exposure policy and cases settings get their own tables."""

import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.domain_settings import DOMAIN_SETTINGS_MODELS
from app.services import domain_settings as ds
from app.services import organization_context as oc

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / ("s5251domset01_signals_exposure_policy_cases_settings.py")
)


def _migration() -> Any:
    spec = importlib.util.spec_from_file_location("s5251domset01", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_moved_field_is_a_profile_field_of_one_domain():
    profile_fields = set(oc.OrganizationProfile.model_fields)
    moved = [field for fields in ds.DOMAIN_FIELDS.values() for field in fields]
    assert len(moved) == len(set(moved)), "a field belongs to one domain only"
    assert set(moved) <= profile_fields
    # The organization keeps its identity, business and risk fields.
    assert {"name", "sector", "regions", "size", "pir_ids", "risk_appetite", "currency"}.isdisjoint(moved)


def test_the_migration_copies_the_fields_the_service_names():
    migration = _migration()
    tables = {"signals": "signals_settings", "exposure_policy": "exposure_policy_settings", "cases": "cases_settings"}
    assert set(tables) == set(ds.DOMAIN_FIELDS) == set(DOMAIN_SETTINGS_MODELS)
    for domain, table in tables.items():
        assert migration.DOMAIN_FIELDS[table] == ds.DOMAIN_FIELDS[domain]
        assert DOMAIN_SETTINGS_MODELS[domain].__tablename__ == table


def test_domain_values_keeps_only_the_domain_fields():
    dumped = oc.parse_profile({"name": "Acme", "owned_domains": ["acme.io"], "case_default_owner": "a@acme.io"})
    values = dumped.model_dump(mode="json")
    assert ds.domain_values("signals", values)["owned_domains"] == ["acme.io"]
    assert "name" not in ds.domain_values("signals", values)
    assert ds.domain_values("cases", values)["case_default_owner"] == "a@acme.io"
    assert set(ds.domain_values("exposure_policy", values)) == set(ds.DOMAIN_FIELDS["exposure_policy"])


class _Session:
    """A session double holding one settings row per domain."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)
        for domain, model in DOMAIN_SETTINGS_MODELS.items():
            if isinstance(row, model):
                self.rows[domain] = row

    async def flush(self) -> None:
        return None


@pytest.fixture
def session(monkeypatch) -> _Session:
    db = _Session()

    async def settings_row(_db: Any, domain: str, _org: uuid.UUID) -> Any:
        return db.rows.get(domain)

    monkeypatch.setattr(ds, "settings_row", settings_row)

    async def execute(_statement: Any) -> Any:
        model_domains = {model: domain for domain, model in DOMAIN_SETTINGS_MODELS.items()}
        entity = _statement.column_descriptions[0]["entity"]
        return SimpleNamespace(scalar_one_or_none=lambda: db.rows.get(model_domains[entity]))

    db.execute = execute  # type: ignore[attr-defined]
    return db


async def test_a_profile_save_writes_each_domain_once_and_only_on_change(session: _Session):
    org = uuid.uuid4()
    profile = oc.parse_profile({"owned_domains": ["acme.io"], "posture_target": 80})
    changed = await ds.write_from_profile(session, org, profile, author_user_id=None)  # type: ignore[arg-type]
    assert changed == ["signals", "exposure_policy", "cases"]
    assert session.rows["signals"].settings["owned_domains"] == ["acme.io"]
    assert session.rows["exposure_policy"].settings["posture_target"] == 80
    assert all(row.revision == 1 for row in session.rows.values())
    # The same profile again: nothing changed, no revision raised.
    assert await ds.write_from_profile(session, org, profile, author_user_id=None) == []  # type: ignore[arg-type]
    changed_again = await ds.write_from_profile(  # type: ignore[arg-type]
        session, org, oc.parse_profile({"owned_domains": ["acme.io"], "posture_target": 90}), author_user_id=None
    )
    assert changed_again == ["exposure_policy"]
    assert session.rows["exposure_policy"].revision == 2 and session.rows["signals"].revision == 1


async def test_a_stale_revision_is_refused(session: _Session):
    org = uuid.uuid4()
    await ds.save_settings(session, "cases", org, {"case_default_owner": "a@acme.io"}, author_user_id=None)  # type: ignore[arg-type]
    with pytest.raises(ds.StaleSettingsError):
        await ds.save_settings(  # type: ignore[arg-type]
            session, "cases", org, {"case_default_owner": "b@acme.io"}, author_user_id=None, expected_revision=0
        )
    row = await ds.save_settings(  # type: ignore[arg-type]
        session,
        "cases",
        org,
        {"case_default_owner": "b@acme.io", "name": "x"},
        author_user_id=None,
        expected_revision=1,
    )
    assert row.revision == 2 and row.settings == {"case_default_owner": "b@acme.io"}


def test_an_unknown_domain_is_refused():
    with pytest.raises(ValueError):
        ds._model("organization")


def test_each_domain_has_its_own_settings_path():
    """#5251 slice 2: GET and PUT per domain, off the organization context path."""
    from app.main import application

    routes = {
        (method, route.path) for route in application.routes for method in getattr(route, "methods", set()) or set()
    }
    for path in ("/api/v1/signals/settings", "/api/v1/exposure-policy", "/api/v1/cases/settings"):
        assert ("GET", path) in routes, path
        assert ("PUT", path) in routes, path


async def test_a_save_naming_a_field_of_another_domain_is_refused():
    from fastapi import HTTPException

    from app.api.v1 import domain_settings as api

    body = api.SaveDomainSettingsRequest(settings={"owned_domains": ["acme.io"], "posture_target": 80})
    with pytest.raises(HTTPException) as refused:
        await api._save(None, SimpleNamespace(id=uuid.uuid4()), "signals", body)  # type: ignore[arg-type]
    assert refused.value.status_code == 422
    assert "posture_target" in refused.value.detail
