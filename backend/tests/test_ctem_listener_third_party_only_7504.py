"""#7504: the OpenCTI live listener turns on when third-party events are the only OpenCTI events used.

That path has a trigger of its own, scoped to the monitored organizations: the source is judged on the path being
used, not on the main trigger, and with no organization monitored yet it is on and waiting, neither off nor broken.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.signals import signal_sources as catalog
from app.services.ctem.signals import signals, source_status
from app.services.ctem.sources import platform_sources as sources
from app.services.organization import monitoring

from .test_ctem_platform_sources import INTEGRATION, NOW, RUN_AS, FakeDb
from .test_ctem_third_party_listener_2583 import TRACKED, _excluded, _third_party_triggers, world  # noqa: F401

MAIN_PATHS = ("new_vulnerability", "relevant_threat", "credential_leak")
ONLY_THIRD_PARTY = {path: ["opencti:listener"] for path in MAIN_PATHS}
EVERY_PATH_OFF = {**ONLY_THIRD_PARTY, "third_party_event": ["opencti:listener"]}
LATER = NOW + timedelta(hours=1)


class ListenerDb(FakeDb):
    """One that also lists every source, as the scheduler pass and the path reads do."""

    async def execute(self, _statement: Any) -> Any:
        rows = self.rows
        return SimpleNamespace(
            scalar_one_or_none=lambda: rows[0] if rows else None,
            scalars=lambda: SimpleNamespace(all=lambda: rows),
            all=lambda: [(r.provider, r.kind, r.integration_id, r.state, r.enabled) for r in rows],
        )

    async def commit(self) -> None:
        return None


@pytest.fixture
def only_third_party(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:  # noqa: F811
    world["state"]["excluded"] = _excluded(ONLY_THIRD_PARTY)
    refused: dict[str, str] = {}
    client = world["octi"]

    async def answer(query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        for field, reason in refused.items():
            if field in query:
                return {}, reason
        answered: tuple[dict[str, Any], str | None] = await client(query, variables)
        return answered

    async def connection(_db: Any, integration_id: Any, _user_id: Any) -> tuple[Any, str, str]:
        return answer, str(integration_id), "s3cret"

    async def tracked_ids(_db: Any) -> set[str]:
        return {ref["id"] for ref in world["state"]["refs"]}

    monkeypatch.setattr("app.services.opencti_trigger_provisioning.integration_connection", connection)
    monkeypatch.setattr(sources, "_tracked_ids", tracked_ids)
    return {**world, "refused": refused, "db": ListenerDb("opencti")}


async def _enable(db: Any, run_as: Any = RUN_AS) -> Any:
    return await sources.enable(
        db, provider="opencti", kind="listener", integration_id=INTEGRATION, run_as_user_id=run_as, now=NOW
    )


async def test_it_turns_on_with_one_organization_monitored(only_third_party: dict[str, Any]) -> None:
    octi = only_third_party["octi"]
    row = await _enable(only_third_party["db"])
    assert row.enabled and source_status.status_of(row) == ("connected", None)
    assert list(octi.triggers.values()) == _third_party_triggers(octi), "the scoped trigger alone"


async def test_it_turns_on_with_no_organization_monitored_and_says_what_is_missing(
    only_third_party: dict[str, Any],
) -> None:
    octi, state, db = only_third_party["octi"], only_third_party["state"], only_third_party["db"]
    state["refs"] = []
    row = await _enable(db)
    assert row.enabled and not octi.triggers and not octi.notifiers
    told = sources.to_dict(row)
    assert (told["status"], told["reason_code"]) == ("waiting", "no_organization_monitored")
    assert told["fix_route"] == "/ctem/inventory/business?card=tracked_organizations"

    waiting: set[tuple[str, str, str]] = set()
    connected = {"opencti": {str(INTEGRATION)}}
    bound = catalog.BoundSources(await catalog.provisioned_pairs(db, connected, waiting=waiting))
    bound.waiting, bound.excluded = waiting, state["excluded"]
    path = next(p for p in signals.path_catalog(bound=bound, activity={}) if p["id"] == "third_party_event")
    [source] = [s for s in path["sources"] if s["key"] == "opencti:listener"]
    assert source["bound"] and source["no_organization_monitored"]
    assert path["silent_reason"]["code"] == "no_organization_monitored"
    # A path routed to it since, that watches no organization, never says that one is missing.
    bound.excluded = {}
    routed = next(p for p in signals.path_catalog(bound=bound, activity={}) if p["id"] == "new_vulnerability")
    assert not any(s["no_organization_monitored"] for s in routed["sources"])


async def test_the_scheduler_leaves_it_waiting_and_follows_the_organizations(only_third_party: dict[str, Any]) -> None:
    octi, state, db = only_third_party["octi"], only_third_party["state"], only_third_party["db"]
    state["refs"] = []
    row = await _enable(db)
    for hours in (1, 2):
        assert await sources.maintain(db, now=NOW + timedelta(hours=hours)) == 0
        assert source_status.status_of(row)[0] == "waiting"
    state["refs"] = [TRACKED]
    await sources.maintain(db, now=NOW + timedelta(hours=3))
    assert source_status.status_of(row) == ("connected", None) and _third_party_triggers(octi)
    state["refs"] = []
    await sources.maintain(db, now=NOW + timedelta(hours=4))
    assert row.enabled and source_status.status_of(row)[0] == "waiting"
    assert not octi.triggers and not octi.notifiers, "gone with the last organization, the source still on"


async def test_a_refused_trigger_refuses_the_source_and_leaves_nothing(only_third_party: dict[str, Any]) -> None:
    octi, db = only_third_party["octi"], only_third_party["db"]
    only_third_party["refused"]["triggerKnowledgeLiveAdd"] = "FORBIDDEN_ACCESS"
    with pytest.raises(sources.SourceRefusedError, match="FORBIDDEN_ACCESS"):
        await _enable(db)
    assert not octi.triggers and not octi.notifiers, "the notifier made before the refusal goes too"
    [row] = db.rows
    assert not row.enabled and not sources._held(row.state)
    assert source_status.status_of(row) == ("error", "FORBIDDEN_ACCESS")


async def test_a_clean_up_that_fails_is_finished_by_the_next_pass(only_third_party: dict[str, Any]) -> None:
    octi, db, refused = only_third_party["octi"], only_third_party["db"], only_third_party["refused"]
    refused.update(triggerKnowledgeLiveAdd="FORBIDDEN_ACCESS", notifierDelete="OpenCTI is down")
    with pytest.raises(sources.SourceRefusedError, match="FORBIDDEN_ACCESS"):
        await _enable(db)
    [row] = db.rows
    assert octi.notifiers and sources._held(row.state), "what is left in OpenCTI is still named"
    await sources.maintain(db, now=LATER)
    assert octi.notifiers and source_status.reason_code(source_status.status_of(row)[1])[0] == "objects_not_removed"
    refused.clear()
    await sources.maintain(db, now=LATER)
    assert not octi.notifiers and not sources._held(row.state)
    assert source_status.status_of(row) == ("error", "FORBIDDEN_ACCESS"), "why it was refused is kept"


def test_the_objects_of_the_main_trigger_and_of_each_path_stay_named() -> None:
    state = {
        "status": "error",
        "trigger_id": "t-main",
        "paths": {"third_party_event": {"notifier_id": "n-1", "trigger_id": "t-1", "error": "x"}, "other": {}},
    }
    left = {"trigger_id": "t-main", "paths": {"third_party_event": {"notifier_id": "n-1", "trigger_id": "t-1"}}}
    assert sources._objects_missing(state, None) == left
    assert sources._objects_missing(state, state) == {}


async def test_every_path_off_is_still_refused(only_third_party: dict[str, Any]) -> None:
    only_third_party["state"]["excluded"] = _excluded(EVERY_PATH_OFF)
    with pytest.raises(sources.SourceRefusedError, match="set to Not used here: nothing to listen to"):
        await _enable(only_third_party["db"])
    assert not only_third_party["db"].rows[0].enabled


async def test_the_run_as_of_a_waiting_source_changes(only_third_party: dict[str, Any]) -> None:
    only_third_party["state"]["refs"] = []
    db = only_third_party["db"]
    await _enable(db)
    other = INTEGRATION  # any other identity
    row = await _enable(db, run_as=other)
    assert row.enabled and row.run_as_user_id == other and source_status.status_of(row)[0] == "waiting"
    assert "leftover" not in row.state


def test_a_waiting_source_with_a_failed_trigger_reads_its_error() -> None:
    """The trigger of the last organization that OpenCTI refused to remove, or one deleted there, is never hidden."""
    failed = {"status": "error", "error": source_status.TRIGGER_MISSING, "trigger_id": "t-1"}
    state = {"status": source_status.IDLE, "own_paths_used": ["third_party_event"], "paths": {monitoring.PATH: failed}}
    row = SimpleNamespace(enabled=True, state=state)
    assert source_status.status_of(row) == ("error", source_status.TRIGGER_MISSING)
