# SPDX-License-Identifier: Apache-2.0

"""#7464 on PostgreSQL: monitoring turned on from XTM One, from the switch to the case.

The requests go through the API, the trigger lands in an in-memory OpenCTI, a delivery is matched as the receiver
matches it, recorded and decided by the real gate. No model is called.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api import deps
from app.api.v1 import organization_monitoring, organizations
from app.core.config import settings
from app.core.database import get_db
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.ctem_signal_source import CtemSignalSource
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services import opencti_trigger_provisioning as prov
from app.services import organizations as orgs
from app.services.ctem.cases import signal_admission, signal_record, source_events
from app.services.ctem.scoping import changed_recheck
from app.services.ctem.signals import signal_filter_keys, signal_inbox, signals, source_status
from app.services.ctem.sources import platform_sources
from app.services.organization import monitoring
from app.services.organization import profile as org_context
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_opencti_trigger_provisioning import FakeOpenCTI

pytestmark = pytest.mark.integration

VAULT = "Secrets vault (Acme Vault)"
MISSING = "GraphQL error: you are not allowed to do this"


class _OpenCTI(FakeOpenCTI):
    """One that knows its organizations, counts what names them and can refuse."""

    def __init__(self) -> None:
        super().__init__()
        self.refuses = ""
        self.reports = 0
        self.incidents: list[str] = []

    async def __call__(self, query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        if self.refuses:
            return {}, self.refuses
        if "XtmStandardId" in query:
            key = (variables or {})["id"]
            return {"stixCoreObject": {"id": key, "standard_id": f"identity--{key}"}}, None
        if "CtemThirdPartyReportCount" in query:
            return {"reports": {"pageInfo": {"globalCount": self.reports}}}, None
        if "CtemResyncTargetingIncidents" in query:
            nodes = [{"node": {"id": f"rel-{i}", "from": {"id": one}}} for i, one in enumerate(self.incidents)]
            return {"stixCoreRelationships": {"edges": nodes, "pageInfo": {"hasNextPage": False}}}, None
        found: tuple[dict[str, Any], str | None] = await super().__call__(query, variables)
        return found


class _World:
    def __init__(self, sessions: Any, octi: _OpenCTI, org: uuid.UUID, people: dict[str, User]) -> None:
        self.sessions, self.octi, self.org, self.people = sessions, octi, org, people

    async def call(self, method: str, path: str, *, who: str = "admin", **kwargs: Any) -> httpx.Response:
        app_ = FastAPI()
        app_.include_router(organization_monitoring.router, prefix="/organizations")
        app_.include_router(organizations.router, prefix="/organizations")
        app_.dependency_overrides[deps.get_current_user] = lambda: self.people[who]

        async def session() -> AsyncIterator[Any]:
            async with self.sessions() as db:
                yield db

        app_.dependency_overrides[get_db] = session
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_), base_url="http://test") as client:
            return await client.request(method, f"/organizations{path}", **kwargs)

    async def track(self, name: str, linked: str | None = "auto", **over: Any) -> uuid.UUID:
        async with self.sessions() as db:
            identity = f"octi-{name.lower().replace(' ', '-')}" if linked == "auto" else linked
            row = await orgs.create_tracked(
                db, name=name, relationship="provider", opencti_organization_id=identity, **over
            )
            await db.commit()
            found: uuid.UUID = row.id
            return found

    async def on(self, *ids: uuid.UUID) -> list[dict[str, Any]]:
        body = {"organization_ids": [str(i) for i in ids], "monitoring": "on"}
        answer = await self.call("POST", "/monitoring", json=body)
        assert answer.status_code == 200, answer.text
        found: list[dict[str, Any]] = answer.json()
        return found

    async def link(self, org: uuid.UUID, *names: str) -> dict[str, Any]:
        answer = await self.call("PUT", f"/{org}/primary-assets", json={"primary_assets": list(names)})
        assert answer.status_code == 200, answer.text
        found: dict[str, Any] = answer.json()
        return found

    async def primary_assets(self, *names: str, renamed: dict[str, str] | None = None) -> None:
        async with self.sessions() as db:
            row = await org_context.current_version(db, self.org)
            raw = {**org_context.profile_json(row), "name": "Us"}
            raw["primary_assets"] = [{"name": n, "criticality": "critical"} for n in names]
            await org_context.save_version(
                db,
                org_context.parse_profile(raw),
                source="form",
                author_user_id=None,
                organization_id=self.org,
                renamed_primary_assets=renamed or {},
            )
            await db.commit()

    def triggers(self) -> list[dict[str, Any]]:
        return [json.loads(t["filters"]) for t in self.octi.triggers.values() if "Third-party" in t["name"]]

    async def state(self) -> dict[str, Any]:
        async with self.sessions() as db:
            return dict((await db.execute(select(CtemSignalSource.state))).scalar_one())

    async def deliver(self, data: dict[str, Any]) -> list[str]:
        """*data* as OpenCTI sends it: matched as the receiver matches it, then recorded; who it named."""
        payload = {"type": "create", "data": data}
        named = signal_inbox.tracked_named(await self.state(), payload)
        await source_events.note_tracked_organizations(payload, named, verified=True, session_factory=self.sessions)
        return named

    async def signals(self) -> list[CtemSignal]:
        async with self.sessions() as db:
            return list((await db.execute(select(CtemSignal).order_by(CtemSignal.created_at))).scalars())


def _report(*names: str, **over: Any) -> dict[str, Any]:
    refs = [f"identity--octi-{n}" for n in names]
    return {
        "type": "report",
        "id": f"report--{uuid.uuid4()}",
        "name": "Breach at a supplier",
        "object_refs": refs,
        **over,
    }


def _incident(target: str, incident: str = "inc-1") -> dict[str, Any]:
    extension = {"id": str(uuid.uuid4()), "source_type": "Incident", "source_ref": incident, "source_value": "Theft"}
    return {
        "type": "relationship",
        "id": f"relationship--{uuid.uuid4()}",
        "relationship_type": "targets",
        "source_ref": f"incident--{incident}",
        "target_ref": f"identity--octi-{target}",
        "extensions": {"extension-definition--ea279b3e-5c71-4632-ac08-831c66a786ba": extension},
    }


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    octi = _OpenCTI()

    async def connection(_db: Any, integration_id: Any, _user_id: Any) -> tuple[Any, str, str]:
        return octi, str(integration_id), "s3cret"

    async def run_as_ok(*_a: Any) -> None:
        return None

    monkeypatch.setattr(prov, "integration_connection", connection)
    monkeypatch.setattr(platform_sources, "_run_as_reason", run_as_ok)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False))
    monkeypatch.setattr(changed_recheck, "_rest", [0.0])
    async with scratch_database("monitor7464", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        people = {
            role: User(id=uuid.uuid4(), email=f"{role}@example.com", full_name=role, role=role)
            for role in ("admin", "user")
        }
        async with db.sessions() as session:
            await (await session.connection()).run_sync(signal_filter_keys.install)
            session.add_all([Organization(id=org, name="Us", role="primary", relationship=None), *people.values()])
            await session.flush()
            integration = Integration(
                id=uuid.uuid4(), provider="opencti", name="OpenCTI", user_id=people["admin"].id, is_company_managed=True
            )
            session.add(integration)
            await session.flush()
            session.add(
                CtemSignalSource(
                    provider="opencti",
                    kind="listener",
                    integration_id=integration.id,
                    enabled=True,
                    run_as_user_id=people["admin"].id,
                    state={"status": "provisioned", "trigger_id": "main", "checked_at": datetime.now(UTC).isoformat()},
                )
            )
            await session.commit()
            for person in people.values():
                await session.refresh(person)
                session.expunge(person)
        built = _World(db.sessions, octi, org, people)
        await built.primary_assets(VAULT, "Payments")
        yield built


async def test_from_the_switch_to_the_case_of_the_linked_primary_asset(world: _World) -> None:
    acme = await world.track("Acme Vault")
    answer = await world.call("PATCH", f"/{acme}", json={"monitoring": "on"})
    assert answer.status_code == 200 and answer.json()["monitoring"] == "on", answer.text
    [filters] = world.triggers()
    assert "octi-acme-vault" in json.dumps(filters)
    detail = (await world.call("GET", f"/{acme}/monitoring")).json()
    assert (detail["state"], detail["blocked_by"], detail["primary_assets"]) == ("connected", None, [])

    await world.link(acme, VAULT)
    assert await world.deliver(_report("acme-vault")) == [str(acme)]
    [signal] = await world.signals()
    assert signal.state == "case_opened", (signal.state, signal.reason_code, signal.decision)
    async with world.sessions() as db:
        [case] = (await db.execute(select(CtemCase))).scalars()
    assert case.id == signal.case_id
    assert signal.decision is not None
    scope = signal.decision["scope"]
    assert (scope["criticality"], scope["primary_asset_basis"]) == ("critical", "proven")


async def test_monitoring_works_with_third_party_events_as_the_only_opencti_events(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#7504: the listener is turned on first, with nobody to watch; the first organization makes the trigger."""
    others = {("opencti", "listener"), ("opencti", "listener", "indicator_sighting")}
    excluded = dict.fromkeys(("new_vulnerability", "relevant_threat", "credential_leak"), others)

    async def only_third_party(*_a: Any) -> dict[str, set[tuple[str, ...]]]:
        return excluded

    monkeypatch.setattr(platform_sources.signal_sources, "excluded_sources", only_third_party)
    acme = await world.track("Acme Vault")

    async def source() -> tuple[str, str | None]:
        async with world.sessions() as db:
            [row] = await platform_sources.rows_of(db, "opencti", "listener")
            assert row.enabled
            return source_status.status_of(row)

    async with world.sessions() as db:
        [row] = await platform_sources.rows_of(db, "opencti", "listener")
        row.enabled, row.state = False, {}
        await platform_sources.enable(
            db,
            provider="opencti",
            kind="listener",
            integration_id=row.integration_id,
            run_as_user_id=world.people["admin"].id,
        )
        await db.commit()
    assert await source() == ("waiting", source_status.NO_ORGANIZATION_MONITORED) and not world.octi.triggers
    window = (await world.call("GET", f"/{acme}/monitoring")).json()
    assert (window["state"], window["blocked_by"]) == ("off", None), "nothing asks to turn the listener on again"

    [answer] = await world.on(acme)
    assert answer["state"] == "connected" and len(world.triggers()) == 1 == len(world.octi.triggers)
    assert await source() == ("connected", None)
    assert (await world.call("PATCH", f"/{acme}", json={"monitoring": "off"})).status_code == 200
    assert not world.octi.triggers and (await source())[0] == "waiting", "the last one gone, the source stays on"


async def test_without_a_link_the_event_is_watched_and_says_what_to_do(world: _World) -> None:
    acme = await world.track("Acme Vault", criticality="critical")
    await world.on(acme)
    await world.deliver(_report("acme-vault"))
    [signal] = await world.signals()
    assert (signal.state, signal.reason_code) == ("watchlist", "no_dependency")
    assert signal.decision is not None
    assert signal.decision["reason"] == "no primary asset is linked to this organization"


async def test_an_event_held_for_want_of_a_link_is_decided_again_once_it_is_saved(world: _World) -> None:
    acme, other = await world.track("Acme Vault"), await world.track("Other Co")
    await world.on(acme, other)
    await world.deliver(_report("acme-vault"))
    await world.deliver(_report("other-co"))
    assert (await world.call("GET", f"/{acme}/monitoring")).json()["held_events"] == 1

    async def recheck() -> dict[str, int]:
        async with world.sessions() as db:
            return await changed_recheck.recheck_changed(db)

    assert await recheck() == {}, "no link was saved: nothing is owed"
    await world.link(acme, VAULT)
    await recheck()
    by_name = {s.subject_ref: s.state for s in await world.signals()}
    assert by_name["Acme Vault"] in ("confirmed", "case_opened") and by_name["Other Co"] == "watchlist"
    assert await recheck() == {}, "decided once, never at every pass"


async def test_a_leak_an_agent_records_about_a_linked_organization_reaches_its_primary_asset(world: _World) -> None:
    await world.link(await world.track("Acme Vault"), VAULT)
    async with world.sessions() as db:
        row, created = await signal_record.record_signal(
            db,
            organization_id=world.org,
            signal=signals.SignalInput(
                trigger_path="credential_leak",
                lens="world",
                source_provider="manual",
                subject_kind="third_party",
                subject_ref="acme  vault",
            ),
            recorded_via="tool",
            recorded_by="agent",
        )
        await signal_admission.evaluate_after_record(db, row, created=created)
        await db.commit()
    [signal] = await world.signals()
    assert signal.decision is not None
    assert signal.decision["reconcile"]["primary_assets_named"] == [VAULT]


async def test_what_does_not_name_the_organization_records_nothing(world: _World) -> None:
    acme = await world.track("Acme Vault")
    async with world.sessions() as db:
        profile = orgs.parse_tracked_profile({"sector": "Finance"})
        await org_context.save_version(db, profile, source="form", author_user_id=None, organization_id=acme)
        await db.commit()
    await world.on(acme)
    # The sector is unknown to this OpenCTI, and it is not asked for: the trigger is there.
    [filters] = world.triggers()
    assert "Finance" not in json.dumps(filters)
    assert await world.deliver(_report("finance-sector")) == []
    assert await world.deliver(_report("someone-else", created_by_ref="identity--octi-acme-vault")) == []
    assert await world.signals() == []


async def test_an_incident_is_recorded_through_its_relationship_once(world: _World) -> None:
    acme = await world.track("Acme Vault")
    await world.on(acme)
    [filters] = world.triggers()
    relationship = filters["filterGroups"][1]["filters"]
    assert [(f["key"][0], f["values"]) for f in relationship[:2]] == [
        ("entity_type", ["targets"]),
        ("fromTypes", ["Incident"]),
    ]
    assert await world.deliver(_incident("acme-vault")) == [str(acme)]
    assert await world.deliver(_incident("acme-vault")) == [str(acme)]
    [signal] = await world.signals()
    assert (signal.evidence["stix_type"], signal.evidence["report"]) == ("incident", "Theft")
    assert signal.source_external_id == f"inc-1:{acme}"
    campaign = _incident("acme-vault")
    campaign["source_ref"] = "campaign--1"
    campaign["extensions"][next(iter(campaign["extensions"]))]["source_type"] = "Campaign"
    await world.deliver(campaign)
    assert len(await world.signals()) == 1


async def test_opencti_refusing_is_said_with_its_error_and_never_connected(world: _World) -> None:
    acme = await world.track("Acme Vault")
    world.octi.refuses = MISSING
    [result] = await world.on(acme)
    assert (result["state"], result["refused"], result["reason_code"]) == ("error", None, "provider_error")
    assert result["reason_params"]["detail"] == MISSING
    world.octi.refuses = ""
    assert (await world.on(acme))[0]["state"] == "connected"


async def test_a_trigger_deleted_or_changed_in_opencti_is_said_on_the_list_until_it_is_back(world: _World) -> None:
    acme, mail = await world.track("Acme Vault"), await world.track("Mail Co")
    await world.on(acme, mail)

    async def read(one: uuid.UUID) -> tuple[str, str | None]:
        found = (await world.call("GET", f"/{one}/monitoring", who="user")).json()
        return found["state"], found["reason_code"]

    async def listed() -> dict[str, tuple[str, str | None]]:
        rows = (await world.call("GET", "/monitoring")).json()
        return {row["organization_id"]: (row["state"], row["reason_code"]) for row in rows}

    fine, missing = ("connected", None), ("error", "trigger_missing")
    kept = dict(world.octi.triggers)
    world.octi.triggers.clear()
    assert await listed() == {str(acme): fine, str(mail): fine}, "nobody has read it yet"
    assert await read(acme) == missing
    assert await listed() == {str(acme): missing, str(mail): missing}, "one trigger for both"
    # Back in OpenCTI: the next read clears it for both.
    world.octi.triggers.update(kept)
    assert await read(mail) == fine
    assert await listed() == {str(acme): fine, str(mail): fine}
    # Its filter changed by hand: only the organization it lost is in error, whoever is read.
    [trigger] = [t for t in world.octi.triggers.values() if "Third-party" in t["name"]]
    trigger["filters"] = trigger["filters"].replace("octi-acme-vault", "someone-else")
    assert await read(mail) == fine
    lost = ("error", "trigger_not_watching")
    assert await listed() == {str(acme): lost, str(mail): fine}
    assert await read(acme) == lost
    # What the window advises: off, then on again.
    for value, state in (("off", "off"), ("on", "connected")):
        assert (await world.call("PATCH", f"/{acme}", json={"monitoring": value})).status_code == 200
        assert (await read(acme))[0] == state
    world.octi.triggers.clear()
    assert await read(acme) == missing
    for value, state in (("off", "off"), ("on", "connected")):
        assert (await world.call("PATCH", f"/{acme}", json={"monitoring": value})).status_code == 200
        assert (await read(acme))[0] == state
    assert await listed() == {str(acme): fine, str(mail): fine}


async def test_a_read_that_failed_is_said_in_the_window_and_never_kept(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = await world.track("Acme Vault")
    await world.on(acme)
    before = await world.state()

    async def silent(*_a: Any) -> Any:
        await asyncio.sleep(5)

    with monkeypatch.context() as patched:
        patched.setattr(monitoring, "READ_SECONDS", 0.01)
        patched.setattr(prov, "trigger_misses", silent)
        detail = (await world.call("GET", f"/{acme}/monitoring")).json()
    assert (detail["state"], detail["reason_code"], detail["fix_route"]) == ("error", "no_answer", "/integrations")
    world.octi.refuses = MISSING
    assert (await world.call("GET", f"/{acme}/monitoring")).json()["reason_code"] == "provider_error"
    assert await world.state() == before
    [status] = (await world.call("GET", "/monitoring")).json()
    assert status["state"] == "connected"


async def test_bulk_turns_on_those_it_can_in_one_reconcile_and_names_the_other(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    reconcile = platform_sources.reconcile_path_objects

    async def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return await reconcile(*args, **kwargs)

    monkeypatch.setattr(platform_sources, "reconcile_path_objects", counted)
    ids = [await world.track("Acme Vault"), await world.track("Unlinked", None), await world.track("Mail Co")]
    results = await world.on(*ids)
    assert [(r["name"], r["state"], r["refused"]) for r in results] == [
        ("Acme Vault", "connected", None),
        ("Unlinked", "off", "not_linked"),
        ("Mail Co", "connected", None),
    ]
    assert len(calls) == 1 and len(world.triggers()) == 1


@pytest.mark.parametrize("path", ["off", "archive", "unlink"])
async def test_the_last_one_leaves_no_trigger_behind(world: _World, path: str) -> None:
    acme, mail = await world.track("Acme Vault"), await world.track("Mail Co")
    await world.on(acme, mail)
    for index, one in enumerate((acme, mail)):
        if path == "archive":
            answer = await world.call("POST", f"/{one}/archive")
        else:
            change = {"monitoring": "off"} if path == "off" else {"opencti_organization_id": None}
            answer = await world.call("PATCH", f"/{one}", json=change)
        assert answer.status_code == 200 and answer.json()["monitoring"] == "off", answer.text
        assert len(world.triggers()) == 1 - index
        if index == 0:
            assert "octi-acme-vault" not in json.dumps(world.triggers()) and "octi-mail-co" in json.dumps(
                world.triggers()
            )
    assert "paths" not in await world.state()
    for status in (await world.call("GET", "/monitoring")).json():
        assert (status["state"], status["reason_code"]) == ("off", None)


async def test_disconnecting_opencti_removes_its_triggers_first(world: _World) -> None:
    await world.on(await world.track("Acme Vault"))
    assert world.triggers()
    async with world.sessions() as db:
        integration = (await db.execute(select(Integration))).scalar_one()
        await platform_sources.release_integrations(db, [integration.id])
        await db.delete(integration)
        await db.commit()
    assert world.triggers() == []


@pytest.mark.parametrize("case", ["not_recorded", "opencti_not_connected", "source_off", "path_off"])
async def test_a_platform_that_cannot_watch_says_which_requirement_is_missing(
    world: _World, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = await world.track("Acme Vault")
    async with world.sessions() as db:
        if case == "not_recorded":
            monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: True))
        elif case == "opencti_not_connected":
            await db.delete((await db.execute(select(Integration))).scalar_one())
        elif case == "source_off":
            (await db.execute(select(CtemSignalSource))).scalar_one().enabled = False
        else:
            row = await org_context.current_version(db, world.org)
            raw = org_context.profile_json(row)
            raw["signal_sources"] = {"excluded": {"third_party_event": ["opencti:listener"]}}
            profile = org_context.parse_profile(raw)
            await org_context.save_version(db, profile, source="form", author_user_id=None, organization_id=world.org)
        await db.commit()
    answer = await world.call("PATCH", f"/{acme}", json={"monitoring": "on"})
    assert answer.status_code == 422, answer.text
    [status] = (await world.call("GET", "/monitoring")).json()
    assert (status["blocked_by"], status["state"], status["monitoring"]) == (case, "off", "off")
    assert (await world.call("GET", f"/{acme}/monitoring")).status_code == 200


async def test_the_preview_counts_what_would_be_recorded_each_incident_once(world: _World) -> None:
    acme = await world.track("Acme Vault")
    world.octi.reports, world.octi.incidents = 12, ["inc-1", "inc-1", "inc-2"]
    answer = await world.call("GET", f"/{acme}/monitoring/preview")
    assert answer.json() == {"window_days": 30, "reports": 12, "incidents": 2, "capped": False}
    unlinked = await world.track("Unlinked", None)
    assert (await world.call("GET", f"/{unlinked}/monitoring/preview")).status_code == 409


async def test_a_reader_sees_the_state_and_changes_nothing(world: _World) -> None:
    acme = await world.track("Acme Vault")
    world.octi.refuses = MISSING
    await world.on(acme)
    read = await world.call("GET", f"/{acme}/monitoring", who="user")
    assert read.status_code == 200 and read.json()["state"] == "error" and MISSING not in read.text
    body = {"organization_ids": [str(acme)], "monitoring": "off"}
    for method, path, kwargs in (
        ("POST", "/monitoring", {"json": body}),
        ("PATCH", f"/{acme}", {"json": {"monitoring": "off"}}),
        ("PUT", f"/{acme}/primary-assets", {"json": {"primary_assets": []}}),
        ("GET", f"/{acme}/monitoring/preview", {}),
    ):
        assert (await world.call(method, path, who="user", **kwargs)).status_code == 403, path


async def test_a_primary_asset_renamed_merged_or_deleted_never_leaves_a_dead_link(world: _World) -> None:
    acme = await world.track("Acme Vault")

    async def linked() -> list[str]:
        found = (await world.call("GET", f"/{acme}/monitoring")).json()
        assert found["unknown_primary_assets"] == []
        names: list[str] = found["primary_assets"]
        return names

    await world.link(acme, VAULT, "Payments")
    await world.primary_assets("Password vault", "Payments", renamed={"Password vault": VAULT})
    assert await linked() == ["Password vault", "Payments"]
    await world.primary_assets("Payments", renamed={"Payments": "Password vault"})
    assert await linked() == ["Payments"]
    await world.primary_assets("Website")
    assert await linked() == []


async def test_linking_keeps_the_services_saved_elsewhere_and_refuses_a_stale_or_unknown_save(world: _World) -> None:
    acme = await world.track("Acme Vault")
    services = [
        {"name": "SSO", "direction": "supplies", "primary_assets": ["Payments"]},
        {"name": "Our API", "direction": "consumes", "primary_assets": ["Payments"]},
    ]
    saved = await world.call("PUT", f"/{acme}/context", json={"profile": {"sector": "Tech", "services": services}})
    revision = saved.json()["revision"]
    body = {"primary_assets": [VAULT], "revision": revision}
    assert (await world.call("PUT", f"/{acme}/primary-assets", json=body)).json()["primary_assets"] == [VAULT]
    kept = (await world.call("GET", f"/{acme}/context")).json()["profile"]
    assert kept["sector"] == "Tech"
    assert [(s["name"], s["direction"], s["primary_assets"]) for s in kept["services"]] == [
        ("SSO", "supplies", []),
        ("Our API", "consumes", ["Payments"]),
        ("Acme Vault", "supplies", [VAULT]),
    ]
    stale = await world.call("PUT", f"/{acme}/primary-assets", json={"primary_assets": [], "revision": revision})
    assert stale.status_code == 409
    unknown = await world.call("PUT", f"/{acme}/primary-assets", json={"primary_assets": ["Nope"]})
    assert unknown.status_code == 422 and "Nope" in unknown.text


async def test_the_scheduled_pass_follows_an_organization_changed_elsewhere(world: _World) -> None:
    acme = await world.track("Acme Vault")
    await world.on(acme)
    async with world.sessions() as db:
        row = (await db.execute(select(CtemSignalSource))).scalar_one()
        assert not platform_sources._due(row.state, datetime.now(UTC) + timedelta(seconds=60))
        organization = await db.get(Organization, acme)
        assert organization is not None
        organization.monitoring = "off"
        await db.flush()
        tracked = await platform_sources._tracked_ids(db)
        assert tracked == set() and platform_sources._path_behind(row.state, tracked)
        await db.rollback()
