# SPDX-License-Identifier: Apache-2.0

"""#4211: a live OpenAEV finding signal is labelled from the finding read, as the resync labels it."""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.signals import signal_listeners as listeners

_GENERIC = "[finding] Cve created"


def _delivery(finding_id: str, message: str | None = _GENERIC) -> dict[str, Any]:
    meta: dict[str, Any] = {"event_type": "finding_created", "resource_type": "FINDING", "resource_id": finding_id}
    if message is not None:
        meta["message"] = message
    return {"_openaev_event": meta}


@pytest.fixture
def _live(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


def _serve(monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
    async def _read(integration_id: str, path: str) -> Any:
        if isinstance(body, Exception):
            raise body
        return body

    monkeypatch.setattr(events, "_read_object", _read)


def _signal(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    return found[1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_a_cve_finding_is_labelled_with_its_value_on_its_asset_as_the_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = {
        "finding_id": "f-1",
        "finding_type": "cve",
        "finding_value": "CVE-2024-0001",
        "finding_assets": [{"asset_id": "a-1", "asset_name": "host-a"}],
    }
    _serve(monkeypatch, raw)
    payload = _delivery("f-1")
    assert await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    fields = _signal(payload)
    assert fields["label"] == "CVE-2024-0001 on host-a"
    replayed = openaev_resync.finding_delivery(raw, "")
    assert replayed is not None
    assert fields["label"] == _signal(replayed)["label"]
    # OpenAEV's generic line stays in the evidence, never in the label.
    assert fields["evidence"]["openaev_message"] == _GENERIC
    assert fields["evidence"]["message"] == "CVE-2024-0001 on host-a"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_a_credential_finding_is_labelled_by_its_type_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(
        monkeypatch,
        {
            "finding_id": "f-2",
            "finding_type": "credentials",
            "finding_value": "admin:secret",
            "finding_assets": [{"asset_id": "a-1", "asset_name": "build-runner"}],
        },
    )
    payload = _delivery("f-2", "[finding] Credentials created")
    assert await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    fields = _signal(payload)
    assert fields["label"] == "CREDENTIALS on build-runner"
    assert "secret" not in repr(fields)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
@pytest.mark.parametrize("body", [None, {"no": "finding"}, RuntimeError("down")])
async def test_an_unreadable_finding_keeps_a_label_naming_its_id(monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
    _serve(monkeypatch, body)
    payload = _delivery("f-3")
    assert not await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    assert _signal(payload)["label"] == f"{_GENERIC} (f-3)"
    bare = _delivery("f-4", None)
    assert not await events.stamp_finding_facts("finding_created", bare, integration_id="i", verified=True)
    assert _signal(bare)["label"] == "Finding f-4"


def test_the_unread_label_never_repeats_the_id() -> None:
    assert events.unread_finding_label("finding f-5 created", "f-5") == "finding f-5 created"
    assert events.unread_finding_label("  ", "f-5") == "Finding f-5"
