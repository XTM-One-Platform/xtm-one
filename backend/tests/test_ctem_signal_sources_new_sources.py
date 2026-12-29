# SPDX-License-Identifier: Apache-2.0

"""The sources #2436 adds: named, off by default, one listener row each, recorded only once included."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.builtin_agents import CTEM_OPENAEV_LOOP_EVENTS
from app.services.ctem.cases import source_events
from app.services.ctem.signals import listener, source_paths
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signal_sources as sources
from app.services.organization.profile import SignalSourcesSettings

NEW_SOURCES = {
    ("relevant_threat", "opencti", "indicator_sighting"),
    ("code_flaw", "github", "code_scanning"),
    ("credential_leak", "github", "secret_scanning"),
    ("new_exposure", "openaev", "finding_created"),
    ("surface_drift", "openaev", "asset_created"),
    # #3925: Wiz Automation Rule deliveries.
    ("new_vulnerability", "wiz", "vulnerability"),
    ("credential_leak", "wiz", "secret"),
    ("new_exposure", "wiz", "exposure"),
    ("code_flaw", "wiz", "configuration"),
}
#: Default-off sources that are not listener deliveries, so they have no listener row (#3929: runZero sync,
#: Okta risk read, Snyk issues read; #3927 slice 3: Entra ID Protection sync; #3927 slice 4b: EDR sensor coverage;
#: #3927 slice 5: SecurityScorecard ratings; #6849: NodeZero, Picus and AttackIQ results).
NEW_NON_LISTENER_SOURCES = {
    ("surface_drift", "runzero", "sync"),
    ("credential_leak", "okta", "sync"),
    ("code_flaw", "snyk", "sync"),
    ("code_flaw", "prisma_cloud", "sync"),
    ("new_exposure", "prisma_cloud", "sync"),
    ("new_vulnerability", "prisma_cloud", "sync"),
    ("credential_leak", "prisma_cloud", "sync"),
    ("credential_leak", "entra", "sync"),
    ("blind_spot", "xtm_one", "pass"),
    ("third_party_event", "securityscorecard", "sync"),
    ("proven_exploitable", "horizon3", "sync"),
    ("new_vulnerability", "horizon3", "sync"),
    ("credential_leak", "horizon3", "sync"),
    ("proven_exploitable", "picus", "sync"),
    ("mitigation_regression", "picus", "sync"),
    ("proven_exploitable", "attackiq", "sync"),
    ("mitigation_regression", "attackiq", "sync"),
}


def _match(provider: str, event_key: str, payload: Mapping[str, Any]) -> tuple[listener.Listener, dict[str, Any]]:
    found = listeners.match(provider, event_key, payload)
    assert found is not None
    return found


def _profile(
    excluded: dict[str, list[str]] | None = None, included: dict[str, list[str]] | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        signal_sources=SignalSourcesSettings(excluded=excluded or {}, included=included or {}),
    )


def test_every_new_source_is_named_off_by_default_and_has_its_listener_row() -> None:
    declared = {
        (path, s.provider, s.name)
        for path, row in source_paths.PATH_SOURCES.items()
        for s in row
        if not s.default_on and s.kind == "listener"
    }
    assert declared == NEW_SOURCES
    others = {
        (path, s.provider, s.kind)
        for path, row in source_paths.PATH_SOURCES.items()
        for s in row
        if not s.default_on and s.kind != "listener"
    }
    assert others == NEW_NON_LISTENER_SOURCES
    rows = {(r.trigger_path, r.provider, r.source) for r in listeners.LISTENERS if r.source}
    assert rows == NEW_SOURCES


def test_every_named_listener_row_names_a_source_of_its_path() -> None:
    for row in listeners.LISTENERS:
        keys = {s.key for s in source_paths.PATH_SOURCES[row.trigger_path]}
        assert source_paths.source_key(row.provider, "listener", row.source) in keys, row


def test_a_default_off_source_is_excluded_until_included() -> None:
    excluded = sources.parse_excluded(_profile())
    assert sources.is_excluded(excluded, "code_flaw", "github", "listener", "code_scanning")
    assert not sources.is_excluded(excluded, "code_flaw", "github", "listener")
    on = sources.parse_excluded(_profile(included={"code_flaw": ["github:listener:code_scanning"]}))
    assert not sources.is_excluded(on, "code_flaw", "github", "listener", "code_scanning")
    # The Dependabot listener of the same provider is switched apart.
    off = sources.parse_excluded(_profile(excluded={"code_flaw": ["github:listener"]}))
    assert sources.is_excluded(off, "code_flaw", "github", "listener")
    assert sources.is_excluded(off, "code_flaw", "github", "listener", "code_scanning")


def test_an_unreadable_profile_keeps_the_default_off_sources_off() -> None:
    excluded = sources.parse_excluded(None)
    assert sources.is_excluded(excluded, "surface_drift", "openaev", "listener", "asset_created")


def test_the_profile_refuses_a_key_that_is_not_a_source_of_the_path() -> None:
    with pytest.raises(ValueError):
        SignalSourcesSettings(included={"code_flaw": ["github:listener:secret_scanning"]})
    ok = SignalSourcesSettings(included={"credential_leak": ["github:listener:secret_scanning"]})
    assert ok.included == {"credential_leak": ["github:listener:secret_scanning"]}


def test_a_named_source_row_carries_its_key_and_default() -> None:
    bound = sources.BoundSources({("github", "listener")})
    bound.excluded = sources.parse_excluded(_profile())
    rows: dict[str, dict[str, Any]] = {r["key"]: r for r in sources.path_sources("code_flaw", bound)}
    assert rows["github:listener"]["bound"] is True and rows["github:listener"]["default_on"] is True
    named = rows["github:listener:code_scanning"]
    assert named["name"] == "code_scanning" and named["default_on"] is False
    assert named["bound"] is False and named["excluded"] is True and named["available"] is True


def test_the_openaev_platform_source_provisions_the_new_events() -> None:
    assert {"finding_created", "asset_created"} <= set(CTEM_OPENAEV_LOOP_EVENTS)


# ── recorded signals ──


def _secret(action: str = "created") -> dict[str, Any]:
    return {
        "action": action,
        "alert": {
            "number": 4,
            "secret_type": "aws_access_key_id",
            "secret_type_display_name": "AWS Access Key ID",
            "secret": "AKIA-never-read",
            "validity": "active",
            "publicly_leaked": False,
            "html_url": "https://github.com/filigran/portal/security/secret-scanning/4",
        },
        "repository": {"id": 991, "full_name": "filigran/portal"},
    }


def _code(action: str = "created") -> dict[str, Any]:
    return {
        "action": action,
        "alert": {
            "number": 7,
            "html_url": "https://github.com/filigran/portal/security/code-scanning/7",
            "rule": {
                "id": "js/sql-injection",
                "description": "Database query built from user input",
                "security_severity_level": "high",
            },
            "tool": {"name": "CodeQL"},
            "most_recent_instance": {"location": {"path": "src/db.js"}},
        },
        "repository": {"id": 991, "full_name": "filigran/portal"},
    }


def test_a_secret_scanning_alert_is_a_path_10_signal_and_never_carries_the_secret() -> None:
    row, fields = _match("github", "secret_scanning_alert.created", _secret())
    assert (row.trigger_path, row.source) == ("credential_leak", "secret_scanning")
    assert fields["external_id"] == "991:secret:4"
    evidence = fields["evidence"]
    assert evidence["secret_type"] == "AWS Access Key ID" and evidence["validity"] == "active"
    assert evidence["assets"] == ["filigran/portal", "991", "github.com:repository:991"]
    assert "AKIA-never-read" not in repr(fields)


def test_a_code_scanning_alert_is_a_path_3_signal_on_its_repository() -> None:
    row, fields = _match("github", "code_scanning_alert.created", _code())
    assert (row.trigger_path, row.source) == ("code_flaw", "code_scanning")
    assert (fields["external_id"], fields["ref"]) == ("991:code:7", "js/sql-injection")
    evidence = fields["evidence"]
    assert evidence["severity"] == "high" and evidence["tool"] == "CodeQL"
    assert evidence["affected_file"] == "src/db.js"


def test_an_indicator_sighting_is_a_path_2_signal_inside_and_a_vulnerability_sighting_stays_path_1() -> None:
    data: dict[str, Any] = {
        "type": "sighting",
        "id": "sighting--1",
        "sighting_of_ref": "indicator--abc",
        "where_sighted_refs": ["identity--filigran"],
        "count": 3,
    }
    payload = {"type": "create", "data": data}
    row, fields = _match("opencti", "create", payload)
    assert (row.trigger_path, row.lens, row.source) == ("relevant_threat", "inside", "indicator_sighting")
    assert (fields["external_id"], fields["ref"]) == ("sighting--1", "indicator--abc")
    assert fields["evidence"]["where_sighted"] == ["identity--filigran"] and fields["evidence"]["count"] == 3
    data["sighting_of_ref"] = "vulnerability--x"
    row, _ = _match("opencti", "create", payload)
    assert row.trigger_path == "new_vulnerability"


@pytest.mark.parametrize(
    ("event", "resource", "path"),
    [("finding_created", "FINDING", "new_exposure"), ("asset_created", "ASSET", "surface_drift")],
)
def test_an_openaev_finding_or_new_asset_is_recorded_on_its_path(event: str, resource: str, path: str) -> None:
    meta = {"event_type": event, "resource_type": resource, "resource_id": "r-1", "message": "m"}
    # #4307: a created asset is drift only when exposed.
    exposed = {"asset_category": "HOST", "asset_internet_facing": True} if resource == "ASSET" else {}
    payload = {"_openaev_event": {**meta, **exposed}}
    row, fields = _match("openaev", event, payload)
    assert (row.trigger_path, row.source) == (path, event)
    assert fields["external_id"] == "r-1"


async def test_a_new_source_records_nothing_until_it_is_included(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    recorded: list[dict[str, Any]] = []

    async def _excluded(_db: object, _org: object) -> dict[str, set[tuple[str, ...]]]:
        return sources.parse_excluded(_profile())

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *a: object) -> bool:
            return False

    async def _primary(_db: object) -> SimpleNamespace:
        return SimpleNamespace(id="org")

    async def _record(*_a: object, **_k: Any) -> None:
        recorded.append(_k)
        raise RuntimeError("stop after the gate")

    import app.core.database as database
    import app.services.organizations as organizations
    from app.services.ctem.cases import signal_record

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)
    monkeypatch.setattr(signal_record, "record_signal", _record)
    assert await source_events.note_event("github", "code_scanning_alert.created", _code(), verified=True) is False
    assert recorded == []

    async def _included(_db: object, _org: object) -> dict[str, set[tuple[str, ...]]]:
        return sources.parse_excluded(_profile(included={"code_flaw": ["github:listener:code_scanning"]}))

    monkeypatch.setattr(sources, "excluded_sources", _included)
    # A profile save forgets the cached exclusion map (#2583 point 7).
    sources.forget_exclusions()
    await source_events.note_event("github", "code_scanning_alert.created", _code(), verified=True)
    assert len(recorded) == 1 and recorded[0]["signal"].trigger_path == "code_flaw"


async def test_an_excluded_delivery_keeps_its_finding_and_records_no_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2583 point 7, as #4642 changes it: the per-path exclusion is still decided from the cached map
    (no exclusion read), and the delivery records no signal; its finding is kept in the findings layer."""
    from app.core.config import settings
    from app.services import exposure_findings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    kept: list[dict[str, Any]] = []
    recorded: list[Any] = []

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *a: object) -> bool:
            return False

        async def commit(self) -> None:
            return None

    async def _primary(_db: object) -> SimpleNamespace:
        return SimpleNamespace(id="org")

    async def _no_read(*_a: object, **_k: Any) -> Any:
        raise AssertionError("the cached map decides: the exclusions are not read again")

    async def _on(*_a: object, **_k: Any) -> bool:
        return True

    async def _keep(_db: object, **kw: Any) -> exposure_findings.RecordResult:
        kept.append(kw)
        return exposure_findings.RecordResult(written=1)

    async def _record(*_a: object, **kw: Any) -> None:
        recorded.append(kw)

    import app.services.organizations as organizations
    from app.services.ctem.cases import signal_record

    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(sources, "excluded_sources", _no_read)
    monkeypatch.setattr(exposure_findings, "intake_enabled", _on)
    monkeypatch.setattr(exposure_findings, "record", _keep)
    monkeypatch.setattr(signal_record, "record_signal", _record)
    sources.remember_exclusions("org", sources.parse_excluded(_profile()))
    assert (
        await source_events.note_event(
            "github", "code_scanning_alert.created", _code(), verified=True, session_factory=lambda: _Db()
        )
        is False
    )
    assert recorded == [] and len(kept) == 1 and kept[0]["close_gone"] is False
    sources.forget_exclusions()
    assert sources.cached_exclusions() is None


async def test_a_resolved_secret_or_a_fixed_code_alert_closes_its_members(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    closed: list[tuple[str, str]] = []

    async def _close(provider: str, external_id: str) -> int:
        closed.append((provider, external_id))
        return 1

    monkeypatch.setattr(source_events, "close_at_source", _close)
    await source_events.note_event("github", "secret_scanning_alert.resolved", _secret("resolved"), verified=True)
    await source_events.note_event("github", "code_scanning_alert.fixed", _code("fixed"), verified=True)
    assert closed == [("github", "991:secret:4"), ("github", "991:code:7")]
