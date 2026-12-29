# SPDX-License-Identifier: Apache-2.0

"""#6858: what each source's reader says a finding became, and what it leaves unknown."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.finding_states import FindingStates, HeldFinding, StateRead, compare
from app.integrations.providers.aikido import finding_states as aikido
from app.integrations.providers.openaev import finding_states as openaev
from app.services import exposure_finding_states as states
from app.services.ctem.cases import openaev_deliveries, source_events
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.signals import signal_listeners as listeners
from app.services.exposure_finding_inventory import reader_providers

CVE = "CVE-2026-1000"
NOT_FOUND = "Error: Aikido read an issue failed (HTTP 404 Not Found)"


def _held(issue: str, *, open: bool = True, key: str = CVE, title: str = "") -> HeldFinding:
    return HeldFinding(issue, open, key, title)


# ── every source says how its findings end ──────────────────────────────


def test_every_source_that_delivers_findings_says_how_they_end() -> None:
    declared, readers = states._declared(), reader_providers()
    silent = {row.provider for row in listeners.LISTENERS} - set(declared) - set(readers)
    assert not silent, f"read these whole or declare finding states for them: {sorted(silent)}"
    assert not {p for p, d in declared.items() if d.module} & set(readers), "a source read whole needs no check"


def test_how_the_findings_of_a_source_close() -> None:
    readers = reader_providers()
    found = {p: states.closes_by(p, readers) for p in ("aikido", "openaev", "opencti", "wiz", "github", "defender")}
    assert found == {
        "aikido": "check",
        "openaev": "check",
        "opencti": "none",
        "wiz": "read",
        "github": "read",
        "defender": "read",
    }
    assert FindingStates().how == "none"
    assert states.closes_by("webhook", readers) == "", "a source that says nothing is not said to close"


# ── the shared rule ─────────────────────────────────────────────────────


async def test_the_read_goes_on_where_the_last_one_stopped() -> None:
    read: list[str] = []

    async def one(finding: HeldFinding) -> tuple[str, str]:
        read.append(finding.id)
        return "", ""

    held = [_held(i) for i in ("a", "b", "c")]
    first = await compare(held, {}, is_same=lambda *_: True, read_one=one, limit=2)
    assert (read, first.after, first.states) == (["a", "b"], "b", {})
    second = await compare(held, {}, is_same=lambda *_: True, read_one=one, after=first.after, limit=2)
    assert (read[2:], second.after) == (["c", "a"], "a")
    whole = await compare(held, {}, is_same=lambda *_: True, read_one=one, limit=3)
    assert whole.after == ""


async def test_a_source_that_keeps_failing_is_left_alone() -> None:
    async def one(_finding: HeldFinding) -> tuple[str, str]:
        return "", "HTTP 503"

    read = await compare([_held(str(n)) for n in range(9)], {}, is_same=lambda *_: True, read_one=one, limit=9)
    assert (read.error, read.states, read.after) == ("HTTP 503", {}, "2")


# ── Aikido ──────────────────────────────────────────────────────────────


def _aikido(
    monkeypatch: pytest.MonkeyPatch, details: dict[str, Any], *, listed: Any = (), snoozed: Any = ()
) -> list[str]:
    asked: list[str] = []

    async def request(_method: str, path: str, _action: str, *, params: Any = None) -> tuple[Any, str | None]:
        asked.append(path)
        answer = (
            {"open": listed, "snoozed": snoozed}[params["filter_status"]]
            if path == "/issues/export"
            else details.get(path.rsplit("/", 1)[1], NOT_FOUND)
        )
        if isinstance(answer, str):
            return None, answer
        return SimpleNamespace(data=list(answer) if isinstance(answer, tuple) else answer), None

    async def client(_integration_id: str) -> Any:
        return SimpleNamespace(request=request)

    monkeypatch.setattr(aikido, "_client", client)
    return asked


def _issue(issue: int, status: str, **facts: Any) -> dict[str, Any]:
    return {"id": issue, "status": status, "cve_id": CVE, **facts}


async def test_aikido_says_what_each_missing_issue_became(monkeypatch: pytest.MonkeyPatch) -> None:
    details = {"2": _issue(2, "ignored"), "3": _issue(3, "closed"), "4": _issue(4, "snoozed"), "6": _issue(6, "new")}
    asked = _aikido(monkeypatch, details, listed=[_issue(1, "open")], snoozed=[_issue(5, "snoozed")])
    read = await aikido.read_states("i", [_held(str(n)) for n in range(1, 8)])
    assert read.states == {"1": "open", "5": "open", "2": "ignored", "3": "fixed", "4": "open"}
    assert read.error == "" and "/issues/1" not in asked, "a listed issue is not read again"


@pytest.mark.parametrize(
    ("finding", "issue"),
    [
        (_held("2"), _issue(2, "ignored", cve_id="CVE-2020-1")),
        (_held("2", key="id:2"), _issue(2, "closed")),
        (_held("2"), _issue(9, "closed")),
        (_held("group-2"), _issue(2, "closed")),
    ],
)
async def test_an_id_that_may_be_a_groups_ends_nothing(
    monkeypatch: pytest.MonkeyPatch, finding: HeldFinding, issue: dict[str, Any]
) -> None:
    _aikido(monkeypatch, {"2": issue})
    assert (await aikido.read_states("i", [finding])).states == {}


async def test_a_flaw_with_no_advisory_is_known_by_its_rule_or_its_file(monkeypatch: pytest.MonkeyPatch) -> None:
    held = _held("2", key="id:2", title="SQL injection in src/db.py:10")
    _aikido(monkeypatch, {"2": {"id": 2, "status": "ignored", "cve_id": None, "affected_file": "src/db.py"}})
    assert (await aikido.read_states("i", [held])).states == {"2": "ignored"}


async def test_an_ended_issue_is_open_again_once_listed_open_and_not_while_snoozed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = [_held(i, open=False) for i in ("1", "2", "3")]
    other = _issue(3, "open", cve_id="CVE-2020-1")
    asked = _aikido(monkeypatch, {}, listed=[_issue(1, "open"), other], snoozed=[_issue(2, "snoozed")])
    assert (await aikido.read_states("i", held)).states == {"1": "open"}
    assert set(asked) == {"/issues/export"}


async def test_a_refused_or_cut_aikido_read_ends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _aikido(monkeypatch, {"1": _issue(1, "closed")}, listed="Error: Aikido authentication failed")
    read = await aikido.read_states("i", [_held("1")], after="0")
    assert (read.states, read.after, asked) == ({}, "0", ["/issues/export"]) and read.error

    # The second list failed: what it would name is still read by its own id, never taken as gone.
    _aikido(monkeypatch, {"2": _issue(2, "snoozed")}, listed=[_issue(1, "open")], snoozed="Error: HTTP 500")
    read = await aikido.read_states("i", [_held("1"), _held("2")])
    assert read.states == {"1": "open", "2": "open"} and read.error


async def test_no_credential_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(_integration_id: str) -> None:
        return None

    monkeypatch.setattr(aikido, "_client", none)
    assert await aikido.read_states("i", [_held("1")], after="0") == StateRead(after="0", error="no credential")


# ── OpenAEV ─────────────────────────────────────────────────────────────


def _openaev(
    monkeypatch: pytest.MonkeyPatch, details: dict[str, Any], *, pages: Any = ((),), findings: tuple[str, ...] = ()
) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    async def api(base: str, _headers: Any, _method: str, path: str, _action: str, **kw: Any) -> tuple[Any, Any]:
        asked.append((base, path))
        if path == "/api/findings/search":
            assert kw["json"]["filterGroup"]["filters"][0]["values"] == ["OPEN"]
            page = pages[kw["json"]["page"]] if base == "known" else "Error: OpenAEV authentication failed"
            answer = page if isinstance(page, str) else {"content": [_row(i) for i in page], "totalPages": len(pages)}
        else:
            answer = details.get(path.rsplit("/", 1)[1], "Error: OpenAEV read a finding failed (HTTP 404 Not Found)")
        return (None, answer) if isinstance(answer, str) else (SimpleNamespace(json=lambda: answer), None)

    async def readers(_integration_id: str) -> tuple[str, list[str | None]]:
        return "OpenAEV", ["owner", "unknown", "known"]

    async def connection(_integration_id: str, user_id: str | None) -> tuple[str, Any] | None:
        return None if user_id == "owner" else (str(user_id), {})

    async def is_finding(finding: HeldFinding) -> bool:
        return finding.id in findings

    monkeypatch.setattr(openaev, "_api", api)
    monkeypatch.setattr(openaev, "_is_finding", is_finding)
    monkeypatch.setattr(events, "_readers", readers)
    monkeypatch.setattr(events, "reader_connection", connection)
    return asked


def _row(finding_id: str, status: str | None = None) -> dict[str, Any]:
    row = {"finding_id": finding_id, "finding_type": "cve", "finding_value": CVE, "finding_assets": []}
    return {**row, "finding_status": status} if status else row


async def test_openaev_says_what_each_missing_finding_became(monkeypatch: pytest.MonkeyPatch) -> None:
    details = {"c": _row("c", "RESOLVED"), "d": _row("d", "NOT_REPRODUCED"), "e": _row("e", "OPEN"), "f": _row("f")}
    asked = _openaev(monkeypatch, details, pages=(("a",), ("b",)), findings=("g",))
    read = await openaev.read_states("i", [_held(i) for i in "abcdefgh"] + [_held("z", open=False)])
    assert read.states == {"a": "open", "b": "open", "c": "fixed", "d": "fixed", "e": "open", "g": "deleted"}
    assert {base for base, path in asked if path != "/api/findings/search"} == {"known"}


async def test_a_finding_unknown_to_an_identity_that_lists_none_is_not_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    _openaev(monkeypatch, {}, findings=("g",))
    assert (await openaev.read_states("i", [_held("g")])).states == {}


async def test_a_refused_or_cut_openaev_read_ends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _openaev(monkeypatch, {"a": _row("a", "RESOLVED")}, pages=("Error: OpenAEV access denied",))
    read = await openaev.read_states("i", [_held("a")], after="0")
    assert (read.states, read.after) == ({}, "0") and read.error

    _openaev(monkeypatch, {"b": _row("b", "OPEN")}, pages=(("a",), "Error: HTTP 500"))
    read = await openaev.read_states("i", [_held("a"), _held("b")])
    assert read.states == {"a": "open", "b": "open"} and read.error


# ── the deliveries ──────────────────────────────────────────────────────


@pytest.fixture
def wrote(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    done: list[tuple[str, str, str]] = []

    async def end(provider: str, external_id: str, *, state: str = "fixed", integration_id: str, **_kw: Any) -> int:
        done.append((provider, external_id, state))
        return 1

    async def reopen(provider: str, external_id: str, *, integration_id: str, **_kw: Any) -> int:
        done.append((provider, external_id, "open"))
        return 1

    monkeypatch.setattr(source_events, "end_at_source", end)
    monkeypatch.setattr(source_events, "reopen_at_source", reopen)
    return done


@pytest.mark.parametrize(
    ("event", "body", "expected"),
    [
        ("issue_ignored_manual", {"issue_id": 7}, [("aikido", "7", "ignored")]),
        ("issue_unignored", {"issue_id": 7}, [("aikido", "7", "open")]),
        ("issue_unignored_manual", {"issue_id": 7}, [("aikido", "7", "open")]),
        ("issue_snoozed", {"issue_id": 7}, []),
    ],
)
async def test_an_aikido_delivery_ends_or_reopens_its_issue(
    monkeypatch: pytest.MonkeyPatch, wrote: list[Any], event: str, body: dict[str, Any], expected: list[Any]
) -> None:
    from app.core.config import settings
    from app.services.ctem.signals import signal_sources as ctem_signal_sources

    async def stamp(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(ctem_signal_sources, "note_delivery", stamp)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    assert listeners.records_event("aikido", event) is bool(expected)
    await source_events.note_event("aikido", event, {"payload": body}, verified=True, integration_id="i")
    assert wrote == expected
    await source_events.note_event("aikido", event, {"payload": body}, verified=False, integration_id="i")
    await source_events.note_event("aikido", event, {"payload": body}, verified=True, integration_id="i", replay=True)
    assert wrote == expected


def test_only_an_issue_id_is_exact() -> None:
    from app.integrations.providers.aikido.deliveries import issue_id

    assert issue_id({"payload": {"issue_group_id": 4}}) == "4"
    assert issue_id({"id": 9, "payload": {"issue_group_id": 4}}, exact=True) == ""


@pytest.mark.parametrize(
    ("event", "answer", "expected"),
    [
        ("finding_updated", _row("f", "RESOLVED"), "fixed"),
        ("finding_updated", _row("f", "OPEN"), "open"),
        ("finding_updated", _row("f"), None),
        ("finding_updated", openaev_injects.GONE, None),
        ("finding_deleted", openaev_injects.GONE, "deleted"),
        ("finding_deleted", None, None),
        ("finding_deleted", _row("f", "OPEN"), "open"),
    ],
)
async def test_an_openaev_delivery_is_written_as_openaev_reads_it(
    monkeypatch: pytest.MonkeyPatch, wrote: list[Any], event: str, answer: Any, expected: str | None
) -> None:
    async def read(_integration_id: str, path: str) -> Any:
        assert path == "/api/findings/f"
        return answer

    monkeypatch.setattr(events, "_read_object", read)
    await openaev_deliveries.note_finding_state(event, "f", "i")
    assert wrote == ([("openaev", "f", expected)] if expected else [])
