"""A port exposure check with a reachability control (#4305).

An all closed or filtered scan proves nothing alone: a scanner with broken egress reads the same.
With the organization's reachability control scanned in the same run: the control answered makes
the all-filtered result a conclusive not exposed that resolves the case; the control did not
answer is a scanner egress fault, never a case result, alerted once per scanner and UTC day.
The persona recommends a port closure only on an active open read.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agents import builtin_agents as ba
from app.models.ctem_case import CtemCase
from app.services import ctem_case_loop as loop
from app.services import ctem_reachability_control as reach
from app.services import organization_context as oc
from app.services import organization_context_categories as cats

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"


class _Session:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: _Rows())

    def begin_nested(self):
        return _Savepoint()


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Rows(list):
    def all(self) -> list:
        return list(self)


def _case(**kw) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        state=kw.pop("state", "remediating"),
        remediation_kind=kw.pop("remediation_kind", "close_exposure"),
        validations=[],
        **kw,
    )


# --- The control argument ---------------------------------------------------------------


def test_no_control_is_none():
    assert reach.parse_control(None) is None
    assert reach.parse_control({}) is None


def test_a_control_needs_its_target_and_a_boolean_outcome():
    assert reach.parse_control({"target": " www.example.com:443 ", "answered": True}) == {
        "target": "www.example.com:443",
        "answered": True,
        "source": "profile",
    }
    for bad in ({"target": "x"}, {"answered": True}, {"target": "x", "answered": "yes"}, ["x"]):
        with pytest.raises(reach.ControlError):
            reach.parse_control(bad)


def test_the_note_names_the_control_and_its_outcome():
    ok = reach.control_note({"target": "www.example.com:443", "answered": True}, "ports 22, 3389 filtered")
    assert ok == "- Reachability control: www.example.com:443 answered\n- ports 22, 3389 filtered"
    ko = reach.control_note({"target": "www.example.com:443", "answered": False}, "")
    assert ko == "- Reachability control: www.example.com:443 did not answer"


def test_the_control_is_one_list_item_after_the_outcome_line_4805():
    note = "**Exposure confirmed: web-01 answers on 443**\n- Open: 443/tcp"
    out = reach.control_note({"target": "filigran.io", "answered": True, "source": "inventory"}, note)
    assert out.splitlines() == [
        "**Exposure confirmed: web-01 answers on 443**",
        "- Reachability control: filigran.io answered (derived from the inventory)",
        "- Open: 443/tcp",
    ]
    # Written once: a note that already names it is kept as it is.
    assert reach.control_note({"target": "filigran.io", "answered": True}, out) == out
    assert sum(line.startswith("- Reachability control:") for line in out.splitlines()) == 1


# --- Acceptance 1: control OK and all filtered -> conclusive not exposed, the case resolves ----


@pytest.mark.asyncio
async def test_control_answered_and_all_filtered_resolves_not_exposed():
    case = _case()
    control = {"target": "www.example.com:443", "answered": True}
    await loop.record_validation(
        _Session(),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-1",
        result="not_exposed",
        conclusive=True,
        note=reach.control_note(control, "22/tcp filtered, 3389/tcp filtered"),
        now=NOW,
    )
    entry = case.validations[-1]
    assert entry["result"] == "not_exposed" and entry["conclusive"] is True
    assert entry["note"].startswith("- Reachability control: www.example.com:443 answered")
    assert case.state == "resolved" and case.resolution_kind == "not_exposed"


@pytest.mark.asyncio
async def test_without_a_control_an_all_filtered_scan_stays_inconclusive():
    case = _case()
    await loop.record_validation(
        _Session(),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-1",
        result="not_exposed",
        conclusive=False,
        now=NOW,
    )
    assert case.validations[-1]["result"] == loop.INCONCLUSIVE_RESULT
    assert case.state == "remediating"


# --- Acceptance 2: control KO -> no case move, one egress alert per scanner and day ------------


class _AlertSession:
    """Answers the alerts already sent today, then the administrators; keeps the activities added."""

    def __init__(self, admins: list[uuid.UUID]) -> None:
        self.admins = admins
        self.sent: list[dict] = []

    async def execute(self, statement):
        rows = list(self.sent) if "activit" in str(statement).lower() else list(self.admins)
        return SimpleNamespace(scalars=lambda: _Rows(rows))


@pytest.mark.asyncio
async def test_a_dead_control_alerts_once_per_scanner(monkeypatch):
    db = _AlertSession([uuid.uuid4()])
    delivered: list[dict] = []

    async def fake_notify(_db, user_id, **kw):
        delivered.append(kw)
        db.sent.append(kw["extra_data"])

    monkeypatch.setattr("app.services.notify.notify_web_user", fake_notify)
    control = {"target": "www.example.com:443", "answered": False}
    first = await reach.alert_scanner_egress(db, provider="openaev", control=control, now=NOW)
    second = await reach.alert_scanner_egress(db, provider="openaev", control=control, now=NOW)
    other = await reach.alert_scanner_egress(db, provider="nmap", control=control, now=NOW)
    assert (first, second, other) == (True, False, True)
    assert [d["extra_data"]["provider"] for d in delivered] == ["openaev", "nmap"]
    assert delivered[0]["extra_data"]["notification_source"] == reach.EGRESS_ALERT_SOURCE
    assert "cannot reach the internet" in delivered[0]["title"]


@pytest.mark.asyncio
async def test_the_alert_never_raises():
    class _Broken:
        async def execute(self, _statement):
            raise RuntimeError("db down")

    assert (
        await reach.alert_scanner_egress(_Broken(), provider="openaev", control={"target": "t", "answered": False})
        is False
    )


def test_the_tool_offers_the_control_and_never_writes_a_dead_one():
    import inspect

    from app.services.builtin_tools import ctem_cases as tools

    source = inspect.getsource(tools)
    assert '"control": {"type": "object", "description": "Port check {target, answered, source}"}' in source
    # The egress fault returns before record_validation is reached: the case is never written.
    fault = source.index("reach.alert_scanner_egress")
    assert fault < source.index("await case_loop.record_validation(", fault - 2000)


# --- Acceptances 3 and 4: the Loop's recommendation rules ----------------------------------------


def test_the_persona_closes_a_port_only_on_an_active_open_read():
    text = _PERSONA.read_text()
    assert "recommended only when an active check read the port open" in text
    assert "recommend first a re-run with a working scanner" in text
    assert "an ownership or DNS confirmation, never a port closure" in text
    assert "`validation_reachability_controls`" in text
    assert "a scanner egress fault, never a case result" in text
    assert "No control declared: derive one in the same run" in text


# --- The profile field ---------------------------------------------------------------------


def test_the_profile_declares_reachability_controls():
    assert oc.OrganizationProfile().validation_reachability_controls == []
    profile = oc.parse_profile({"validation_reachability_controls": [{"host": "www.example.com"}]})
    assert profile.validation_reachability_controls[0].ports == [443]
    with pytest.raises(ValueError):
        oc.parse_profile({"validation_reachability_controls": [{"host": "x", "ports": [70000]}]})
    assert "validation_reachability_controls" in oc.EXPOSURE_FIELDS
    assert "validation_reachability_controls" not in dict(oc.CONTRACT_FIELDS)
    assert "validation_reachability_controls" in cats.CATEGORY_NAMES
    assert "validation_reachability_controls" in cats.OPTIONAL_CATEGORIES
