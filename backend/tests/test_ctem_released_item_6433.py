"""A loop item a dependency release sets back to open wakes exactly one loop run (#6433).

The dependency sweep reopens a ``ctem:`` item once the items it waits on end,
done or cancelled, with no ``answered`` mark: the Gate answered listener hears
only answers and the loop has no inbox for those keys, so the launch or the
case step the item carries never ran. The "Work item released" listener hears
that release alone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.builtin_agents import (
    BUILTIN_ASSIGNMENTS,
    CTEM_CASE_ASSIGNMENT_NAME,
    CTEM_GATE_ANSWERED,
    CTEM_RELEASED_ITEM,
    CTEM_RELEASED_ORDERING_KEY,
)
from app.agents.gate_answered import INHERIT_SWITCH_FROM_KEY
from app.services.assignment_dispatch import resolve_ordering_key
from app.services.integration_event_filters import payload_filter_reason
from app.services.platform_events import PLATFORM_EVENTS, work_item_data
from app.services.work_item import _dependency_note

_LOOP = "ctem-threat-response-orchestrator"
_FLEETS = {_LOOP: "ctem:f1", "ctem-vuln-prioritization-orchestrator": "ctem:f2"}
_EVENT = "work_item.status_changed"
_NOW = datetime(2026, 12, 21, 17, 36, tzinfo=UTC)


def _item(key: str, *, status: str = "open", payload: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=key,
        title="Launch the approved validation once the hold is lifted",
        status=status,
        priority="high",
        owner_agent_id=uuid.uuid4(),
        created_by_agent_id=None,
        claimed_by_agent_id=None,
        claimed_by_run_id=None,
        blocked_reason=None,
        blocked_on=None,
        blocked_on_refs=None,
        payload=payload or {},
        user_id=None,
        is_company_managed=True,
        workspace_id=None,
        result=None,
    )


def _released(key: str, blocker_status: str, *, payload: dict | None = None) -> dict[str, Any]:
    """The ``work_item.status_changed`` payload the dependency sweep raises for *key*."""
    note = _dependency_note(["H"], {"H": blocker_status}, _NOW)
    assert note is not None and (note.get("unblocked") or note.get("surfaced")), note
    return work_item_data(_item(key, payload=payload), previous_status="blocked", note=note["text"])


def _listeners(slug: str) -> list[dict[str, Any]]:
    """Every assignment of *slug* a work item event can start: its listeners and its inboxes."""
    out = []
    for a in BUILTIN_ASSIGNMENTS:
        if a["agent_slug"] != slug:
            continue
        config = a.get("trigger_config") or {}
        events = config.get("event")
        events = events if isinstance(events, list) else [events]
        if a["trigger_type"] == "work_item" or (a["trigger_type"] == "platform_event" and _EVENT in events):
            out.append(a)
    return out


def _started(slug: str, payload: dict[str, Any]) -> list[str]:
    """The assignments of *slug* the event *payload* starts: a matching listener, or an inbox of its key."""
    names = []
    for a in _listeners(slug):
        config = a["trigger_config"]
        if a["trigger_type"] == "work_item":
            prefix = config.get("correlation_prefix") or ""
            if payload["status"] == "open" and str(payload["correlation_key"]).startswith(prefix):
                names.append(a["name"])
        elif payload_filter_reason(payload, config.get("filter") or {}) is None:
            names.append(a["name"])
    return names


def _released_assignment(slug: str) -> dict[str, Any]:
    found = [a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == slug and a["name"] == CTEM_RELEASED_ITEM]
    assert len(found) == 1, slug
    return found[0]


@pytest.mark.parametrize("slug", sorted(_FLEETS))
@pytest.mark.parametrize("kind", ["case", "launch"])
def test_a_blocker_done_starts_exactly_one_loop_run(slug: str, kind: str) -> None:
    # Acceptance 1: the loop's item L waits on H, owned by another agent; H done.
    case = uuid.uuid4()
    payload = _released(f"{_FLEETS[slug]}:{kind}:{case}", "done")
    assert "answered" not in payload
    assert _started(slug, payload) == [CTEM_RELEASED_ITEM]


@pytest.mark.parametrize("slug", sorted(_FLEETS))
def test_a_blocker_cancelled_starts_exactly_one_loop_run(slug: str) -> None:
    # Acceptance 2: H cancelled releases L too (#762), and one run works it.
    payload = _released(f"{_FLEETS[slug]}:case:{uuid.uuid4()}", "cancelled")
    assert payload["note"].startswith("surfaced:")
    assert _started(slug, payload) == [CTEM_RELEASED_ITEM]


@pytest.mark.parametrize("slug", sorted(_FLEETS))
def test_a_person_answer_runs_gate_answered_once(slug: str) -> None:
    # Acceptance 3: an answered decision is the Gate answered run's alone, never two runs.
    payload = work_item_data(_item(f"ctem:validation:{uuid.uuid4()}"), previous_status="blocked")
    payload["answered"] = True
    assert _started(slug, payload) == [CTEM_GATE_ANSWERED]


@pytest.mark.parametrize("slug", sorted(_FLEETS))
def test_two_items_of_one_case_run_one_at_a_time(slug: str) -> None:
    # Acceptance 4: two items released by one blocker on one case share the case's ordering key,
    # so the second run starts after the first; another case runs beside them.
    config = _released_assignment(slug)["trigger_config"]
    assert config["ordering_key"] == CTEM_RELEASED_ORDERING_KEY
    case = uuid.uuid4()
    first = _released(f"{_FLEETS[slug]}:case:{case}", "done")
    second = _released(f"{_FLEETS[slug]}:launch:{case}", "done")
    other = _released(f"{_FLEETS[slug]}:case:{uuid.uuid4()}", "done")
    for payload in (first, second, other):
        assert _started(slug, payload) == [CTEM_RELEASED_ITEM]
    assert resolve_ordering_key(config, first) == resolve_ordering_key(config, second) == str(case)
    assert resolve_ordering_key(config, other) != str(case)
    # Each run claims its own item first and stops when another run holds it: claimed once.
    prompt = _released_assignment(slug)["prompt"]
    assert prompt.index("claim_work_item") < prompt.index("get_work_item")
    assert "stop there" in prompt and "whichever run goes first" in prompt


@pytest.mark.parametrize("slug", sorted(_FLEETS))
def test_the_re_test_keeps_its_inbox(slug: str) -> None:
    # A released re-test item is dispatched by the fleet's re-test inbox, never a second run.
    payload = _released(f"{_FLEETS[slug]}:retest:{uuid.uuid4()}", "done")
    assert _started(slug, payload) == ["Re-test due"]


@pytest.mark.parametrize("slug", sorted(_FLEETS))
def test_other_transitions_wake_nothing(slug: str) -> None:
    config = _released_assignment(slug)["trigger_config"]
    released = _released(f"{_FLEETS[slug]}:case:{uuid.uuid4()}", "done")
    for other in (
        {**released, "previous_status": "claimed"},
        {**released, "status": "done"},
        {**released, "correlation_key": "opencti:pir-desk:approval:abc"},
    ):
        assert payload_filter_reason(other, config["filter"]) is not None, other


@pytest.mark.parametrize("slug", sorted(_FLEETS))
def test_the_listener_is_seeded_like_its_siblings(slug: str) -> None:
    a = _released_assignment(slug)
    assert a["trigger_config"]["scope"] == "own"
    # A loop run reopening its own item is working it: its own writes wake nothing.
    assert a["ignore_self_triggered_events"] is True
    # Existing installs get it at the next boot with the case listener's switch and run-as.
    assert a[INHERIT_SWITCH_FROM_KEY] == CTEM_CASE_ASSIGNMENT_NAME
    assert a["enabled"] is False and a["admin_opt_in"] is True
    assert a["trigger_config"]["max_concurrent_runs"] > 1


def test_the_event_names_the_case_of_the_item() -> None:
    case = uuid.uuid4()
    assert work_item_data(_item(f"ctem:f1:case:{case}"))["ctem_case_id"] == str(case)
    linked = _item("ctem:f1:launch:hold", payload={"ctem_case_id": str(case)})
    assert work_item_data(linked)["ctem_case_id"] == str(case)
    assert work_item_data(_item("dev:xtm-one-6433"))["ctem_case_id"] is None
    assert CTEM_RELEASED_ORDERING_KEY in PLATFORM_EVENTS[_EVENT]["filter_keys"]
