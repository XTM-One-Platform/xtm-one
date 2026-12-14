# SPDX-License-Identifier: Apache-2.0

"""The Destinations tab per module (#4787): card states, filters, switch, pause and disable."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import exposure_destinations as dest


def _sync(module: str, filters: dict, *, enabled: bool = True, paused_reason: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        source=module,
        section="findings",
        direction="outbound",
        filters=filters,
        enabled=enabled,
        paused_reason=paused_reason,
        frequency="daily",
        hour=6,
        minute=0,
        weekday=0,
        timezone="UTC",
        next_run_at=None,
    )


@pytest.mark.parametrize(
    ("connected", "supported", "sync", "state"),
    [
        (False, True, None, "not_connected"),
        (True, False, None, "not_supported"),
        (True, True, None, "off"),
        (True, True, _sync("opencrq", {}), "off"),
        (True, True, _sync("opencrq", {"findings": True}), "on"),
        (True, True, _sync("opencrq", {"findings": True}, enabled=False), "paused"),
        (True, True, _sync("opencrq", {"findings": True}, paused_reason="token lost"), "paused"),
    ],
)
def test_card_state(connected: bool, supported: bool, sync: object, state: str) -> None:
    assert dest.card_state(connected=connected, supported=supported, sync=sync, module="opencrq") == state


def test_a_module_that_did_not_answer_is_unreachable_never_not_supported() -> None:
    """UX r1 B2 on #4816: a failed capability read is its own state, whatever the switch says."""
    on = _sync("opencrq", {"findings": True})
    for sync in (None, on):
        got = dest.card_state(connected=True, supported=False, sync=sync, module="opencrq", unreachable="timed out")
        assert got == "unreachable"
    assert (
        dest.card_state(connected=False, supported=False, sync=None, module="opencrq", unreachable="timed out")
        == "not_connected"
    )
    assert "unreachable" in dest.STATES


@pytest.mark.asyncio
async def test_openaev_capability_read_keeps_the_cause_of_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import exposure_distribution_openaev as aev

    async def refused(_call: object) -> tuple[bool, str]:
        return False, "OpenAEV settings: connection refused"

    monkeypatch.setattr(aev, "read_capability", refused)
    assert await dest._openaev_serves("http://aev", {}) == (False, "OpenAEV settings: connection refused")


def test_opencti_reads_its_own_switch_key() -> None:
    on = _sync("opencti", {"push_findings": True})
    assert dest.card_state(connected=True, supported=True, sync=on, module="opencti") == "on"
    assert (
        dest.card_state(connected=True, supported=True, sync=_sync("opencti", {"findings": True}), module="opencti")
        == "off"
    )


def test_clean_filters_keeps_the_kinds_the_module_accepts_and_bounds_the_numbers() -> None:
    got = dest.clean_filters(
        "openaev",
        {
            "finding_kinds": ["vulnerability", "secret", "exposure"],
            "finding_providers": [" Tenable ", "defender", ""],
            "finding_kev": True,
            "finding_min_cvss": "7.5",
            "unknown": 1,
        },
    )
    assert got == {
        "finding_kinds": ["exposure", "vulnerability"],  # #5062: every kind but a secret
        "finding_providers": ["defender", "tenable"],
        "finding_kev": True,
        "finding_min_cvss": 7.5,
    }
    with pytest.raises(dest.DestinationRefusedError):
        dest.clean_filters("opencrq", {"finding_min_epss": 2})


TLP_AMBER = "marking-definition--f88d31f6-486f-44da-b317-01333bde0b82"


def test_opencti_takes_the_same_filters_and_its_markings_4944() -> None:
    got = dest.clean_filters(
        "opencti",
        {
            "finding_kinds": ["vulnerability", "code_flaw"],
            "finding_severities": ["Critical", "high"],
            "finding_kev": True,
            "finding_min_cvss": 7,
            "markings": [TLP_AMBER, TLP_AMBER, " "],
        },
    )
    assert got == {
        "markings": [TLP_AMBER],
        "finding_kinds": ["code_flaw", "vulnerability"],  # #5062: OpenCTI counts what it cannot receive
        "finding_severities": ["critical", "high"],
        "finding_kev": True,
        "finding_min_cvss": 7.0,
    }
    # Markings are OpenCTI's alone, and only STIX ids of marking definitions.
    assert "markings" not in dest.clean_filters("openaev", {"markings": [TLP_AMBER]})
    with pytest.raises(dest.DestinationRefusedError):
        dest.clean_filters("opencti", {"markings": ["TLP:AMBER"]})
    with pytest.raises(dest.DestinationRefusedError):
        dest.clean_filters("opencti", {"markings": TLP_AMBER})


def test_saving_opencti_filters_replaces_its_markings_too_4944() -> None:
    stored = {"push_findings": True, "markings": [TLP_AMBER], "finding_kev": True, "tenant_id": "t1"}
    out = dest.switched("opencti", stored, on=True, finding={"finding_min_cvss": 9.0})
    assert out == {"tenant_id": "t1", "finding_min_cvss": 9.0, "push_findings": True}
    # Another module's switch never drops a key it does not own.
    assert dest.switched("openaev", {"markings": [TLP_AMBER]}, on=True, finding={})["markings"] == [TLP_AMBER]


def test_a_saved_marking_keeps_its_label_never_a_raw_id_4961() -> None:
    got = dest.clean_filters(
        "opencti",
        {"markings": [TLP_AMBER], "marking_labels": {TLP_AMBER: " TLP:AMBER ", "marking-definition--other": "X"}},
    )
    # Only the labels of the saved markings are kept.
    assert got == {"markings": [TLP_AMBER], "marking_labels": {TLP_AMBER: "TLP:AMBER"}}
    assert dest.saved_markings(got) == [{"id": TLP_AMBER, "label": "TLP:AMBER"}]
    # A marking saved without a label reads with an empty one: the dialog says it was not read.
    assert dest.saved_markings({"markings": [TLP_AMBER]}) == [{"id": TLP_AMBER, "label": ""}]
    assert "marking_labels" not in dest.clean_filters("opencti", {"marking_labels": {TLP_AMBER: "TLP:AMBER"}})
    # Saving replaces the labels with the markings.
    out = dest.switched("opencti", {"markings": [TLP_AMBER], "marking_labels": {TLP_AMBER: "A"}}, on=True, finding={})
    assert "marking_labels" not in out


def test_switch_replaces_the_finding_filters_and_keeps_the_rest() -> None:
    stored = {"finding_kev": True, "finding_excluded_providers": ["wiz"], "tenant_id": "t1"}
    out = dest.switched("opencrq", stored, on=True, finding={"finding_min_cvss": 9.0})
    assert out == {"finding_min_cvss": 9.0, "finding_excluded_providers": ["wiz"], "tenant_id": "t1", "findings": True}
    assert dest.switched("opencrq", out, on=False)["findings"] is False
    assert dest.switched("opencrq", out, on=False)["finding_min_cvss"] == 9.0


def test_pause_resume_and_disable() -> None:
    sync = _sync("openaev", {"findings": True})
    dest.set_paused(sync, paused=True)
    assert (sync.enabled, sync.next_run_at) == (False, None)
    assert dest.card_state(connected=True, supported=True, sync=sync, module="openaev") == "paused"
    # Disabling a paused destination resumes the sync, so its next run withdraws what was pushed.
    dest.disable(sync, "openaev")
    assert sync.filters["findings"] is False and sync.enabled is True and sync.next_run_at is not None
    assert dest.card_state(connected=True, supported=True, sync=sync, module="openaev") == "off"


@pytest.mark.asyncio
async def test_saving_the_filters_of_a_paused_destination_keeps_it_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review on #4816: Edit filters on a paused card must not resume the push; an off one is switched on."""
    import uuid

    paused = _sync("openaev", {"findings": True, "finding_min_cvss": 5.0}, enabled=False, paused_reason="admin")
    paused.owner_user_id = None

    async def found(_db: object, _module: str) -> SimpleNamespace:
        return paused

    monkeypatch.setattr(dest, "module_sync", found)
    run_as = uuid.uuid4()
    row = await dest.enable(None, "openaev", run_as=run_as, finding={"finding_min_cvss": 9.0})  # type: ignore[arg-type]
    assert row.filters["finding_min_cvss"] == 9.0 and row.owner_user_id == run_as
    assert (row.enabled, row.paused_reason, row.next_run_at) == (False, "admin", None)
    assert dest.card_state(connected=True, supported=True, sync=row, module="openaev") == "paused"

    off = _sync("openaev", {"findings": False}, enabled=False)
    off.owner_user_id = None

    async def found_off(_db: object, _module: str) -> SimpleNamespace:
        return off

    monkeypatch.setattr(dest, "module_sync", found_off)
    row = await dest.enable(None, "openaev", run_as=run_as, finding={})  # type: ignore[arg-type]
    assert row.enabled is True and row.next_run_at is not None
    assert dest.card_state(connected=True, supported=True, sync=row, module="openaev") == "on"


@pytest.mark.asyncio
async def test_a_destination_switched_on_runs_at_the_next_tick_never_at_the_daily_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4990: Enable queues the first push now, for a new sync and for an off one switched on."""
    import uuid
    from datetime import UTC, datetime

    now = datetime(2026, 12, 11, 10, 38, 31, tzinfo=UTC)  # past the 06:00 UTC daily slot
    monkeypatch.setattr(dest, "_now", lambda: now)

    class _Db:
        def __init__(self) -> None:
            self.added: list[object] = []

        def add(self, row: object) -> None:
            self.added.append(row)

    async def absent(_db: object, _module: str) -> None:
        return None

    monkeypatch.setattr(dest, "module_sync", absent)
    db = _Db()
    created = await dest.enable(db, "opencti", run_as=uuid.uuid4(), finding={})  # type: ignore[arg-type]
    assert db.added == [created]
    assert created.next_run_at == now and created.frequency == "daily"
    assert created.filters["push_findings"] is True

    off = _sync("opencti", {"push_findings": False}, enabled=False)
    off.owner_user_id = None

    async def found_off(_db: object, _module: str) -> SimpleNamespace:
        return off

    monkeypatch.setattr(dest, "module_sync", found_off)
    row = await dest.enable(None, "opencti", run_as=uuid.uuid4(), finding={})  # type: ignore[arg-type]
    assert row.enabled is True and row.next_run_at == now

    # #5042: saving the same filters of an on destination that already ran keeps its schedule.
    on = _sync("opencti", {"push_findings": True})
    on.owner_user_id = None
    on.last_run_at = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
    tomorrow = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
    on.next_run_at = tomorrow

    async def found_on(_db: object, _module: str) -> SimpleNamespace:
        return on

    monkeypatch.setattr(dest, "module_sync", found_on)
    row = await dest.enable(None, "opencti", run_as=uuid.uuid4(), finding={})  # type: ignore[arg-type]
    assert row.next_run_at == tomorrow


@pytest.mark.asyncio
async def test_a_filter_save_on_an_on_destination_backfills_at_the_next_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5042: a save that changes what is pushed, or an on destination that never ran, runs now."""
    import uuid
    from datetime import UTC, datetime

    now = datetime(2026, 12, 11, 16, 10, tzinfo=UTC)
    tomorrow = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(dest, "_now", lambda: now)
    current: list[SimpleNamespace] = []

    async def found(_db: object, _module: str) -> SimpleNamespace:
        return current[0]

    monkeypatch.setattr(dest, "module_sync", found)

    def on_sync(**extra: object) -> SimpleNamespace:
        row = _sync("opencti", {"push_findings": True, **extra})
        row.owner_user_id = None
        row.last_run_at = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
        row.next_run_at = tomorrow
        return row

    # A changed filter (a source picked) queues the push now.
    current[:] = [on_sync()]
    row = await dest.enable(  # type: ignore[arg-type]
        None, "opencti", run_as=uuid.uuid4(), finding={"finding_providers": ["wiz"]}
    )
    assert row.next_run_at == now

    # An on destination that never ran (enabled before #4993) runs now on any save.
    never = on_sync()
    never.last_run_at = None
    current[:] = [never]
    row = await dest.enable(None, "opencti", run_as=uuid.uuid4(), finding={})  # type: ignore[arg-type]
    assert row.next_run_at == now

    # A paused destination keeps its pause and schedule: Resume resumes it.
    paused = on_sync()
    paused.enabled = False
    current[:] = [paused]
    row = await dest.enable(  # type: ignore[arg-type]
        None, "opencti", run_as=uuid.uuid4(), finding={"finding_providers": ["wiz"]}
    )
    assert row.next_run_at == tomorrow and row.enabled is False


@pytest.mark.asyncio
async def test_the_card_state_is_read_as_the_run_as_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review on #4816: the viewer may have no connection; the push runs as the sync's run-as user."""
    import uuid

    viewer, run_as = uuid.uuid4(), uuid.uuid4()
    on = _sync("opencrq", {"findings": True})
    on.id, on.owner_user_id = uuid.uuid4(), run_as
    read_as: list[uuid.UUID] = []

    async def found(_db: object, _module: str) -> SimpleNamespace | None:
        return sync_now

    async def ready(_db: object, _module: str, user_id: uuid.UUID) -> tuple[bool, bool, str]:
        read_as.append(user_id)
        return user_id == run_as, True, ""

    monkeypatch.setattr(dest, "module_sync", found)
    monkeypatch.setattr(dest, "readiness", ready)
    monkeypatch.setattr(dest.distribution, "is_destination", lambda _s: False)
    sync_now: SimpleNamespace | None = on
    view = await dest.module_view(None, "opencrq", viewer)  # type: ignore[arg-type]
    assert (view["state"], read_as[-1]) == ("on", run_as)
    sync_now = None
    view = await dest.module_view(None, "opencrq", viewer)  # type: ignore[arg-type]
    assert (view["state"], read_as[-1]) == ("not_connected", viewer)


def _opencrq_answering(monkeypatch: pytest.MonkeyPatch, procedures: list[dict]) -> None:
    """A connected OpenCRQ whose ``procedureManifest`` lists *procedures*."""
    import httpx

    from app.integrations.providers.opencrq import procedure_manifest as pm
    from app.services.inventory import opencrq_primary_assets as crq_context

    async def connection(_db: object, _user_id: str) -> tuple[str, dict[str, str]]:
        return "https://crq.example.com", {}

    document = {"formatVersion": 1, "procedures": procedures, "fingerprint": "ab" * 32}
    monkeypatch.setattr(crq_context, "_opencrq_connection", connection)
    monkeypatch.setattr(
        pm,
        "egress_client",
        lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"result": {"data": document}})),
            **kwargs,
        ),
    )


_PUSH = (
    "supportingAssets.upsertPushedAssets",
    "supportingAssets.withdrawPushedAssets",
    "supportingAssets.upsertPushedEvidence",
    "supportingAssets.withdrawPushedEvidence",
)

#: The push input an OpenCRQ with opencrq#768 declares: it takes ``sameAs`` (#5186).
_SAME_AS_INPUT = {
    "type": "object",
    "properties": {"assets": {"type": "array", "items": {"type": "object", "properties": {"sameAs": {}}}}},
}


def _procedures(paths: tuple[str, ...], *, same_as: bool = True) -> list[dict[str, object]]:
    return [
        {"path": p, "type": "mutation", "input": _SAME_AS_INPUT if same_as and p == _PUSH[0] else None} for p in paths
    ]


@pytest.mark.asyncio
async def test_an_opencrq_serving_the_push_procedures_and_a_subscription_is_supported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4942: OpenCRQ lists events.onDataChanged as a subscription; the card is supported, not refused."""
    import uuid

    procedures = _procedures(_PUSH)
    procedures.append({"path": "events.onDataChanged", "type": "subscription", "input": None})
    _opencrq_answering(monkeypatch, procedures)
    assert await dest.readiness(None, "opencrq", uuid.uuid4()) == (True, True, "")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_opencrq_without_the_evidence_push_is_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    procedures = _procedures(_PUSH[:2])
    _opencrq_answering(monkeypatch, procedures)
    assert await dest.readiness(None, "opencrq", uuid.uuid4()) == (True, False, "")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_opencrq_whose_push_input_lacks_same_as_is_not_supported_5186(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5186: every run refuses an OpenCRQ before opencrq#768, so its findings card reads not supported."""
    import uuid

    _opencrq_answering(monkeypatch, _procedures(_PUSH, same_as=False))
    assert await dest.readiness(None, "opencrq", uuid.uuid4()) == (True, False, "")  # type: ignore[arg-type]


def test_unknown_module_is_refused() -> None:
    with pytest.raises(dest.DestinationRefusedError) as refused:
        dest.check_module("openvas")
    assert refused.value.status == 404
