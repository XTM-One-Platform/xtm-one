# SPDX-License-Identifier: Apache-2.0

"""The Destinations tab per module (#4787): card states, filters, switch, pause and disable."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import exposure_destinations as dest


def _sync(module: str, filters: dict, *, enabled: bool = True, paused_reason: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        source=module,
        section="assets",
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
        "finding_kinds": ["vulnerability"],
        "finding_providers": ["defender", "tenable"],
        "finding_kev": True,
        "finding_min_cvss": 7.5,
    }
    assert dest.clean_filters("opencti", {"finding_kinds": ["vulnerability"]}) == {}
    with pytest.raises(dest.DestinationRefusedError):
        dest.clean_filters("opencrq", {"finding_min_epss": 2})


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


def test_unknown_module_is_refused() -> None:
    with pytest.raises(dest.DestinationRefusedError) as refused:
        dest.check_module("openvas")
    assert refused.value.status == 404
