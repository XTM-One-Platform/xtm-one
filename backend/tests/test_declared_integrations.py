"""Integrations declared by the deployment configuration (#3943).

The loader is generic over the catalog: these tests use a two-provider test
catalog plus the real ``censys`` entry, and an in-memory session stand-in that
records what the loader adds and returns the rows it holds.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.security import decrypt_stored_value
from app.services import declared_integrations as di

_CATALOG: dict[str, dict[str, Any]] = {
    "keyed": {
        "name": "Keyed",
        "auth_type": "api_key",
        "fields": ["api_key"],
        "extra_fields": {"org": "Org", "token2": "A second secret"},
    },
    "open": {"name": "Open", "auth_type": "none", "fields": [], "extra_fields": {}},
}


class _Session:
    """Holds integration rows; the loader's two reads are patched to read them."""

    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> _Session:
    db = _Session()

    async def rows_named(_db: Any, provider: str, name: str) -> list[Any]:
        return [r for r in db.rows if r.provider == provider and r.name == name]

    async def declared_rows(_db: Any) -> list[Any]:
        return [r for r in db.rows if r.declared_source == di.DECLARED]

    async def no_hook(_db: Any, _integration: Any) -> None:
        return None

    monkeypatch.setattr(di, "_rows_named", rows_named)
    monkeypatch.setattr(di, "_declared_rows", declared_rows)

    async def no_update(_db: Any, _integration: Any, _update: Any) -> None:
        return None

    async def owner(_db: Any, owner_id: Any) -> Any:
        return None if owner_id is None else SimpleNamespace(id=owner_id, email="owner@example.test")

    monkeypatch.setattr(di, "_owner", owner)
    monkeypatch.setattr("app.integrations.lifecycle.dispatch_on_connect", no_hook)
    monkeypatch.setattr("app.integrations.lifecycle.dispatch_on_update", no_update)
    return db


def _manual(provider: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(
        provider=provider,
        name=name,
        declared_source=None,
        api_key_enc=None,
        client_id_enc=None,
        client_secret_enc=None,
        extra_config_enc=None,
        status="connected",
    )


async def _apply(db: _Session, entries: list[Any], catalog: dict | None = None) -> di.ApplyReport:
    return await di.apply_declared_integrations(db, entries, owner_id=None, catalog=catalog or _CATALOG)  # type: ignore[arg-type]


async def test_an_entry_is_created_connected_with_its_secret_encrypted(session: _Session) -> None:
    report = await _apply(
        session, [{"provider": "keyed", "name": "Keyed", "config": {"org": "o1"}, "secrets": {"api_key": "k1"}}]
    )
    assert report.created == ["keyed/Keyed"]
    (row,) = session.rows
    assert row.declared_source == di.DECLARED
    assert row.status == "connected"
    assert row.is_company_managed is True
    assert row.api_key_enc != "k1"
    assert decrypt_stored_value(row.api_key_enc) == "k1"
    assert json.loads(decrypt_stored_value(row.extra_config_enc)) == {"org": "o1"}


async def test_a_second_start_changes_nothing_and_a_changed_key_rotates_it(session: _Session) -> None:
    entry = {"provider": "keyed", "name": "Keyed", "config": {"org": "o1"}, "secrets": {"api_key": "k1"}}
    await _apply(session, [entry])
    stored = session.rows[0].api_key_enc

    again = await _apply(session, [entry])
    assert again.unchanged == ["keyed/Keyed"] and not again.updated
    assert session.rows[0].api_key_enc == stored

    rotated = await _apply(session, [{**entry, "secrets": {"api_key": "k2"}}])
    assert rotated.updated == ["keyed/Keyed"]
    assert decrypt_stored_value(session.rows[0].api_key_enc) == "k2"
    assert len(session.rows) == 1


async def test_a_rotation_runs_the_provider_on_update_hook_once(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    calls: list[tuple[str, Any]] = []

    async def on_update(_db: Any, integration: Any, update: Any) -> None:
        calls.append((decrypt_stored_value(integration.api_key_enc), update))

    monkeypatch.setattr("app.integrations.lifecycle.dispatch_on_update", on_update)
    owner_id = uuid.uuid4()
    entry = {"provider": "keyed", "name": "Keyed", "secrets": {"api_key": "k1"}}
    await di.apply_declared_integrations(session, [entry], owner_id=owner_id, catalog=_CATALOG)  # type: ignore[arg-type]
    await di.apply_declared_integrations(session, [entry], owner_id=owner_id, catalog=_CATALOG)  # type: ignore[arg-type]
    assert calls == []  # created, then unchanged: no edit to carry over

    await di.apply_declared_integrations(
        session,  # type: ignore[arg-type]
        [{**entry, "secrets": {"api_key": "k2"}}],
        owner_id=owner_id,
        catalog=_CATALOG,
    )
    ((key, update),) = calls
    assert key == "k2"
    assert update.actor.id == owner_id and update.request is None


async def test_a_failing_on_update_hook_fails_the_pass(session: _Session, monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    async def broken(_db: Any, _integration: Any, _update: Any) -> None:
        raise RuntimeError("feed unreachable")

    owner_id = uuid.uuid4()
    entry = {"provider": "keyed", "name": "Keyed", "secrets": {"api_key": "k1"}}
    await di.apply_declared_integrations(session, [entry], owner_id=owner_id, catalog=_CATALOG)  # type: ignore[arg-type]
    monkeypatch.setattr("app.integrations.lifecycle.dispatch_on_update", broken)
    with pytest.raises(di.DeclaredCarryOverError) as failed:
        await di.apply_declared_integrations(
            session,  # type: ignore[arg-type]
            [{**entry, "secrets": {"api_key": "k2"}}],
            owner_id=owner_id,
            catalog=_CATALOG,
        )
    assert "k2" not in str(failed.value)


async def test_an_integration_created_by_a_person_is_never_touched(session: _Session) -> None:
    manual = _manual("keyed", "Keyed")
    session.rows.append(manual)
    report = await _apply(session, [{"provider": "keyed", "name": "Keyed", "secrets": {"api_key": "k1"}}])
    assert report.skipped_manual == ["keyed/Keyed"]
    assert manual.api_key_enc is None and manual.declared_source is None
    assert len(session.rows) == 1


async def test_an_entry_removed_from_the_source_is_flagged_never_deleted(session: _Session) -> None:
    await _apply(
        session,
        [{"provider": "open", "name": "Feed"}, {"provider": "keyed", "name": "Keyed", "secrets": {"api_key": "k"}}],
    )
    report = await _apply(session, [{"provider": "open", "name": "Feed"}])
    assert report.flagged_removed == ["keyed/Keyed"]
    assert len(session.rows) == 2
    assert {r.name: r.declared_source for r in session.rows} == {"Feed": di.DECLARED, "Keyed": di.REMOVED}


@pytest.mark.parametrize(
    ("entry", "named"),
    [
        ({"provider": "nope", "name": "X"}, "nope: not a provider of the catalog"),
        ({"provider": "keyed", "name": "K"}, "keyed: secret 'api_key' is required"),
        (
            {"provider": "keyed", "name": "K", "secrets": {"api_key": "k"}, "config": {"bogus": 1}},
            "config field 'bogus'",
        ),
        ({"provider": "keyed", "name": "K", "secrets": {"password": "k"}}, "secret 'password'"),
        ({"provider": "keyed", "name": "", "secrets": {"api_key": "k"}}, "keyed: 'name'"),
        (
            {"provider": "keyed", "name": "K", "auth_type": "oauth", "secrets": {"api_key": "k"}},
            "keyed: 'auth_type' oauth",
        ),
        (
            {"provider": "keyed", "name": "K", "secrets": {"api_key": {"env": "XTM_DECLARED_UNSET_FOR_TEST"}}},
            "empty or unset variable",
        ),
        ({"provider": "keyed", "name": "K", "extra": 1, "secrets": {"api_key": "k"}}, "unknown key(s) extra"),
    ],
)
async def test_an_invalid_entry_is_refused_by_provider_and_field_the_rest_applied(
    session: _Session, entry: dict, named: str
) -> None:
    report = await _apply(session, [entry, {"provider": "open", "name": "Feed"}])
    assert len(report.refused) == 1 and named in report.refused[0]
    assert report.created == ["open/Feed"]


async def test_a_refused_entry_keeps_its_declared_row(session: _Session) -> None:
    await _apply(session, [{"provider": "keyed", "name": "Keyed", "secrets": {"api_key": "k"}}])
    report = await _apply(session, [{"provider": "keyed", "name": "Keyed"}])
    assert report.refused and not report.flagged_removed
    assert session.rows[0].declared_source == di.DECLARED


async def test_secrets_come_from_a_file_or_a_variable_and_extra_secrets_ride_the_config(
    session: _Session, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_file = tmp_path / "api-key"
    secret_file.write_text("from-file\n")
    monkeypatch.setenv("XTM_DECLARED_TOKEN2", "from-env")
    await _apply(
        session,
        [
            {
                "provider": "keyed",
                "name": "K",
                "secrets": {"api_key": {"file": str(secret_file)}, "token2": {"env": "XTM_DECLARED_TOKEN2"}},
            }
        ],
    )
    row = session.rows[0]
    assert decrypt_stored_value(row.api_key_enc) == "from-file"
    assert json.loads(decrypt_stored_value(row.extra_config_enc)) == {"token2": "from-env"}


async def test_the_real_catalog_declares_censys_with_no_vendor_logic(session: _Session) -> None:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    report = await di.apply_declared_integrations(
        session,  # type: ignore[arg-type]
        [{"provider": "censys", "name": "Censys", "config": {"organization_id": "org"}, "secrets": {"api_key": "tok"}}],
        owner_id=None,
        catalog=PROVIDER_CATALOG,
    )
    assert report.created == ["censys/Censys"] and not report.refused
    assert session.rows[0].status == "connected"


def test_the_source_reads_a_file_before_the_variable_and_never_quotes_its_text(tmp_path) -> None:
    path = tmp_path / "integrations.json"
    path.write_text(json.dumps({"integrations": [{"provider": "open", "name": "F"}]}))
    assert di.read_source('[{"provider": "x"}]', str(path)) == [{"provider": "open", "name": "F"}]
    assert di.read_source("", "") is None
    with pytest.raises(di.DeclaredIntegrationError) as broken:
        di.read_source('[{"secrets": {"api_key": "s3cr3t"}', "")
    assert "s3cr3t" not in str(broken.value)
    with pytest.raises(di.DeclaredIntegrationError):
        di.read_source('{"provider": "open"}', "")


async def test_no_secret_reaches_the_logs(
    session: _Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.core import config as config_module

    monkeypatch.setattr(
        config_module.settings,
        "xtm_integrations",
        json.dumps([{"provider": "nope", "name": "X", "secrets": {"api_key": "s3cr3t-value"}}]),
    )
    monkeypatch.setattr(config_module.settings, "xtm_integrations_file", "")

    real_apply = di.apply_declared_integrations

    async def apply(_db: Any, raw: list[Any], *, owner_id: Any, after_commit: Any = None) -> di.ApplyReport:
        return await real_apply(session, raw, owner_id=owner_id, catalog=_CATALOG, after_commit=after_commit)  # type: ignore[arg-type]

    class _Ctx:
        async def __aenter__(self) -> Any:
            return SimpleNamespace(commit=_noop)

        async def __aexit__(self, *_a: Any) -> None:
            return None

    async def _noop() -> None:
        return None

    async def owner(_db: Any) -> None:
        return None

    monkeypatch.setattr(di, "apply_declared_integrations", apply)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Ctx())
    monkeypatch.setattr("app.api.v1.helpers.resolve_company_managed_owner_id", owner)
    with caplog.at_level(logging.DEBUG, logger=di.logger.name):
        report = await di.sync_declared_integrations()
    assert report is not None and report.refused
    assert "s3cr3t-value" not in caplog.text
    assert "nope: not a provider of the catalog" in caplog.text


def test_a_declared_row_is_locked_and_a_removed_one_is_not() -> None:
    assert di.declared_refusal(SimpleNamespace(declared_source="declared"), "edited")
    assert di.declared_refusal(SimpleNamespace(declared_source="removed"), "edited") is None
    assert di.declared_refusal(SimpleNamespace(declared_source=None), "deleted") is None
