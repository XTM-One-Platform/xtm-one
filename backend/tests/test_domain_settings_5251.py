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
from app.services.organization import profile as oc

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


#: Fields s5251domset01 (applied, never edited) copies that a later migration moves out of
#: the table: ``ticketing`` leaves cases_settings for ticket_behaviors in t5258tbeh01 (#5258).
_MOVED_OUT_LATER: dict[str, tuple[str, ...]] = {"cases_settings": ("ticketing",)}
#: Fields born in the table after s5251domset01, which has nothing to copy for them (#7459).
_ADDED_LATER = {"asset_retention"}


def test_the_migration_copies_the_fields_the_service_names():
    migration = _migration()
    tables = {"signals": "signals_settings", "exposure_policy": "exposure_policy_settings", "cases": "cases_settings"}
    assert set(tables) == set(ds.DOMAIN_FIELDS) == set(DOMAIN_SETTINGS_MODELS)
    for domain, table in tables.items():
        copied = tuple(name for name in ds.DOMAIN_FIELDS[domain] if name not in _ADDED_LATER)
        assert migration.DOMAIN_FIELDS[table] == copied + _MOVED_OUT_LATER.get(table, ())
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


# Slice 2b: the readers take the moved fields from the tables, the profile JSON only for a field none holds.


def _held(monkeypatch, values: dict[str, Any]) -> None:
    async def stored_fields(_db: Any, _org: object) -> dict[str, Any]:
        return dict(values)

    monkeypatch.setattr(ds, "stored_fields", stored_fields)


async def test_the_tables_win_over_the_profile_json_for_a_moved_field(monkeypatch):
    _held(monkeypatch, {"posture_target": 70, "case_default_owner": "table@acme.io"})
    row = SimpleNamespace(
        id=uuid.uuid4(),
        version=None,
        organization_id=uuid.uuid4(),
        profile={"name": "Acme", "posture_target": 40, "owned_domains": ["acme.io"]},
    )
    profile = await oc.settings_profile(None, row)  # type: ignore[arg-type]
    assert profile.posture_target == 70
    assert profile.case_default_owner == "table@acme.io"
    # A field no table holds keeps the profile's value; an organization field is never touched.
    assert profile.owned_domains == ["acme.io"] and profile.name == "Acme"


async def test_a_stored_value_the_model_refuses_keeps_the_profile(monkeypatch):
    _held(monkeypatch, {"posture_target": 400})
    row = SimpleNamespace(organization_id=uuid.uuid4(), profile={"posture_target": 40})
    assert (await oc.settings_profile(None, row)).posture_target == 40  # type: ignore[arg-type]


async def test_no_row_answers_the_defaults(monkeypatch):
    _held(monkeypatch, {"posture_target": 70})
    assert (await oc.settings_profile(None, None)).posture_target is None  # type: ignore[arg-type]
    assert await ds.stored_profile(None, None) == {}


async def test_the_raw_readers_see_the_table_values(monkeypatch):
    _held(monkeypatch, {"case_decision_fallback": "group:" + str(uuid.uuid4())})
    row = SimpleNamespace(organization_id=uuid.uuid4(), profile={"name": "Acme", "case_decision_fallback": ""})
    raw = await ds.stored_profile(None, row)
    assert raw["name"] == "Acme" and raw["case_decision_fallback"].startswith("group:")


async def test_stored_fields_never_reads_without_a_real_session():
    """A test double or an unknown organization answers nothing, the profile's values stand."""
    assert await ds.stored_fields(SimpleNamespace(), uuid.uuid4()) == {}
    assert await ds.stored_fields(None, None) == {}


def test_the_stored_profile_json_keeps_no_settings_field():
    """#5251 S2c: a save stores the organization's own fields; the settings live in their tables alone."""
    dumped = oc.parse_profile({"name": "Acme", "posture_target": 70, "owned_domains": ["acme.io"]}).model_dump(
        mode="json"
    )
    kept = ds.without_settings(dumped)
    assert kept["name"] == "Acme"
    assert not set(kept) & ds.SETTINGS_FIELDS
    every = {f for fields in ds.DOMAIN_FIELDS.values() for f in fields}
    assert every == ds.SETTINGS_FIELDS


def test_full_profile_lays_the_attached_settings_over_the_stored_json():
    from app.models.organization_profile import OrganizationProfileRecord

    row = OrganizationProfileRecord(organization_id=uuid.uuid4(), revision=3, profile={"name": "Acme"})
    assert row.full_profile == {"name": "Acme"}  # never attached: the JSON as stored
    ds.remember(row, {"posture_target": 70})
    assert row.full_profile == {"name": "Acme", "posture_target": 70}
    assert oc.profile_json(row) == row.full_profile
    assert oc.profile_json(None) == {}
    # A row double without the property answers its profile.
    assert oc.profile_json(SimpleNamespace(profile={"name": "B"})) == {"name": "B"}


async def test_an_attached_row_is_read_without_another_query(monkeypatch):
    from app.models.organization_profile import OrganizationProfileRecord

    async def no_read(_db: Any, _org: object) -> dict[str, Any]:
        raise AssertionError("the attached row is read again")

    row = OrganizationProfileRecord(id=uuid.uuid4(), organization_id=uuid.uuid4(), revision=2, profile={"name": "Acme"})
    ds.remember(row, {"posture_target": 55, "case_default_owner": "o@acme.io"})
    monkeypatch.setattr(ds, "stored_fields", no_read)
    profile = await oc.settings_profile(None, row)  # type: ignore[arg-type]
    assert profile.posture_target == 55 and profile.case_default_owner == "o@acme.io"
    assert oc.cached_profile(row).posture_target == 55
    # Another settings value on the same revision is a new cache entry, never the old parse.
    ds.remember(row, {"posture_target": 60})
    assert oc.cached_profile(row).posture_target == 60


def test_the_migration_strips_the_copied_keys_only_where_the_row_exists():
    module = _migration()
    assert "EXISTS (SELECT 1 FROM {table}" in module._STRIP
    assert callable(module.strip_profile_settings)


def test_the_migration_strips_the_asset_lists_only_once_the_records_are_imported():
    """#5251 S4a: the records own the asset and group rows; before their import the JSON lists stay."""
    module = _migration()
    assert set(module.RECORD_LIST_FIELDS) == oc.RECORD_LIST_FIELDS
    assert "organization_asset_imports" in module._STRIP_LISTS
    assert callable(module.strip_record_lists)


class _Version(SimpleNamespace):
    pass


async def test_a_profile_without_the_lists_is_never_applied_to_the_records(monkeypatch):
    """#5251 S4a: a stored profile JSON that no longer carries the lists removes no record on catch-up."""
    from app.services.inventory import asset_records as records

    applied: list[Any] = []

    async def imported_version(_db: Any, _org: Any) -> int:
        return 1

    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def apply(*args: Any, **kwargs: Any) -> None:
        applied.append(args)

    monkeypatch.setattr(records, "imported_version", imported_version)
    monkeypatch.setattr(records, "_lock", nothing)
    monkeypatch.setattr(records, "mark_version", nothing)
    monkeypatch.setattr(records, "apply_profile_lists", apply)
    org = uuid.uuid4()
    await records._catch_up(None, org, _Version(version=2, profile={"name": "Acme"}))  # type: ignore[arg-type]
    assert applied == []
    await records._catch_up(None, org, _Version(version=3, profile={"name": "Acme", "assets_exposure": []}))  # type: ignore[arg-type]
    assert len(applied) == 1
