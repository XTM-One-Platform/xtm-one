# SPDX-License-Identifier: Apache-2.0

"""#4292: a live OpenAEV finding is read as a person OpenAEV knows, and labelled readably per type."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import _common as aev
from app.integrations.providers.openaev import deliveries as openaev
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.repairs import openaev_finding_relabel as relabel
from app.services.ctem.scoping import openaev_injects
from app.services.ctem.signals import signal_listeners as listeners

_REFUSED = "Error: OpenAEV authentication failed — the token may be expired or revoked."
_DENIED = "Error: OpenAEV access denied while trying to GET x — insufficient permissions or scopes."


@pytest.fixture
def _live(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    events._ACCEPTED_READER.clear()


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


def _serve(monkeypatch: pytest.MonkeyPatch, ids: list[str | None], answers: dict[str | None, Any]) -> list[str | None]:
    """Readers *ids*; each one's ``_api`` answer: an error text, a body, or absent (no credential)."""
    asked: list[str | None] = []

    async def _readers(integration_id: str) -> tuple[str, list[str | None]]:
        return "OpenAEV ctem", list(ids)

    async def _connection(integration_id: str, user_id: str | None) -> tuple[str, Any] | None:
        return ("https://aev.test", {"who": user_id}) if user_id in answers else None

    async def _api(
        base_url: str, headers: dict[str, Any], method: str, path: str, action: str, **_: Any
    ) -> tuple[Any, str | None]:
        asked.append(headers["who"])
        answer = answers[headers["who"]]
        return (None, answer) if isinstance(answer, str) else (_Resp(answer), None)

    monkeypatch.setattr(events, "_readers", _readers)
    monkeypatch.setattr(events, "reader_connection", _connection)
    monkeypatch.setattr(aev, "_api", _api)
    return asked


def _finding(**raw: Any) -> dict[str, Any]:
    return {"finding_id": "f-1", **raw}


def _delivery(finding_id: str = "f-1", message: str = "[finding] ipv4 created") -> dict[str, Any]:
    return {
        "_openaev_event": {
            "event_type": "finding_created",
            "resource_type": "FINDING",
            "resource_id": finding_id,
            "message": message,
        }
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_a_refused_identity_hands_the_read_to_the_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seed owner of a platform-managed row gets a 401: the next person reads the finding."""
    asked = _serve(
        monkeypatch,
        ["seed", "analyst"],
        {"seed": _REFUSED, "analyst": _finding(finding_type="ipv4", finding_value="10.0.0.7")},
    )
    payload = _delivery()
    assert await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    assert asked == ["seed", "analyst"]
    meta = payload["_openaev_event"]
    assert meta["message"] == "IPV4 10.0.0.7"
    assert "f-1" not in meta["message"]
    assert meta["finding_type"] == "ipv4" and meta["finding_value"] == "10.0.0.7"
    assert meta["openaev_message"] == "[finding] ipv4 created"
    # The identity OpenAEV accepted is remembered for the next read.
    assert events._ACCEPTED_READER["i"] == "analyst"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_an_identity_without_credential_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, [None, "admin"], {"admin": _finding(finding_type="port", finding_value="443")})
    body = await events._read_object("i", "/api/findings/f-1")
    assert body == _finding(finding_type="port", finding_value="443")
    assert asked == ["admin"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_a_read_nobody_could_make_is_logged_and_keeps_the_unread_label(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _serve(monkeypatch, ["seed", "admin"], {"seed": _REFUSED, "admin": _DENIED})
    payload = _delivery("f-9")
    with caplog.at_level(logging.WARNING, logger=events.__name__):
        assert not await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    assert payload["_openaev_event"]["message"] == "[finding] ipv4 created (f-9)"
    assert any("OpenAEV ctem" in r.getMessage() and "refused all 2" in r.getMessage() for r in caplog.records)
    assert "i" not in events._ACCEPTED_READER


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_no_credential_at_all_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _serve(monkeypatch, [None], {})
    with caplog.at_level(logging.WARNING, logger=events.__name__):
        assert await events._read_object("i", "/api/findings/f-1") is None
    assert any("no credential resolved" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_a_not_found_is_gone_and_not_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, ["a", "b"], {"a": "Error: OpenAEV resource not found while trying to GET x.", "b": {}})
    assert await events._read_object("i", "/api/scenarios/s") is openaev_injects.GONE
    assert asked == ["a"]


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, users: dict[Any, Any], sources: list[Any], admins: list[Any]) -> None:
        self.users = users
        self.answers = [sources, admins]

    async def get(self, _model: Any, key: Any) -> Any:
        return self.users.get(key)

    async def execute(self, _statement: Any) -> _Rows:
        return _Rows(self.answers.pop(0))


def _user(email: str, active: bool = True) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), email=email, is_active=active)


@pytest.mark.asyncio
async def test_a_platform_managed_row_reads_as_people_the_seed_owner_last_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "admin_email", "seed@xtm.local", raising=False)
    events._ACCEPTED_READER.clear()
    seed, runner, admin, gone = (
        _user("seed@xtm.local"),
        _user("run@x.io"),
        _user("admin@x.io"),
        _user("old@x.io", False),
    )
    users = {u.id: u for u in (seed, runner, admin, gone)}
    integration = SimpleNamespace(id=uuid.uuid4(), user_id=seed.id, auth_type="platform_managed")
    ids = await events.reader_ids(_Db(users, [runner.id, gone.id], [seed, admin]), integration)  # type: ignore[arg-type]
    assert ids == [str(runner.id), str(admin.id)]
    # The identity OpenAEV accepted last goes first.
    events._ACCEPTED_READER[str(integration.id)] = str(admin.id)
    ids = await events.reader_ids(_Db(users, [runner.id], [admin]), integration)  # type: ignore[arg-type]
    assert ids == [str(admin.id), str(runner.id)]


@pytest.mark.asyncio
async def test_a_stored_credential_is_the_owner_s_as_before() -> None:
    owner = uuid.uuid4()
    integration = SimpleNamespace(id=uuid.uuid4(), user_id=owner, auth_type="api_key")
    assert await events.reader_ids(_Db({}, [], []), integration) == [str(owner)]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kind", "value", "assets", "name", "label"),
    [
        ("ipv4", "10.0.0.7", (), "", "IPV4 10.0.0.7"),
        ("port", "443", ("host-a",), "", "PORT 443 on host-a"),
        (
            "text",
            "chat.corporate.example.com | A: 10.0.0.1, 10.0.0.2 | CNAME: edge.example.net",
            (),
            "discovered_hosts",
            "discovered_hosts chat.corporate.example.com",
        ),
        ("text", "10.0.0.9:22 | A: x", ("srv-1",), "open_ports", "open_ports 10.0.0.9 on srv-1"),
        ("text", "no host here at all", (), "", "TEXT no host here at all"),
        ("text", "", (), "banner", "banner"),
        ("credentials", "admin:secret", ("runner",), "", "CREDENTIALS on runner"),
    ],
)
def test_the_label_is_readable_per_type(kind: str, value: str, assets: tuple[str, ...], name: str, label: str) -> None:
    assert openaev.finding_label(kind, value, assets, name) == label


@pytest.mark.asyncio
@pytest.mark.usefixtures("_live")
async def test_a_text_finding_live_and_resync_share_one_label(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _finding(
        finding_type="text",
        finding_name="discovered_hosts",
        finding_value="chat.corporate.example.com | A: 10.0.0.1 | CNAME: edge.example.net",
        finding_assets=[],
    )
    _serve(monkeypatch, ["a"], {"a": raw})
    payload = _delivery(message="[finding] discovered_hosts created")
    assert await events.stamp_finding_facts("finding_created", payload, integration_id="i", verified=True)
    live = listeners.match("openaev", "finding_created", payload)
    replayed = openaev_resync.finding_delivery(raw, "")
    assert live is not None and replayed is not None
    again = listeners.match("openaev", "finding_created", replayed)
    assert again is not None
    assert live[1]["label"] == again[1]["label"] == "discovered_hosts chat.corporate.example.com"
    evidence = live[1]["evidence"]
    assert evidence["finding_name"] == "discovered_hosts"
    assert evidence["hostnames"][0] == "chat.corporate.example.com" and evidence["ips"] == ["10.0.0.1"]


@pytest.mark.parametrize(
    ("label", "evidence", "candidate"),
    [
        ("[finding] ipv4 created (214d503d)", {"resource_type": "finding"}, True),
        ("Finding 214d503d", {}, True),
        ("IPV4 10.0.0.7", {"finding_type": "ipv4"}, False),
        ("[finding] ipv4 created", {"finding_type": "ipv4"}, True),
        ("chat.example.com | A: 10.0.0.1", {"finding_type": "text"}, True),
        ("discovered_hosts chat.example.com", {"finding_type": "text", "finding_name": "discovered_hosts"}, False),
        ("TEXT chat.example.com", {"finding_type": "text"}, False),
    ],
)
def test_the_backfill_candidates(label: str, evidence: dict[str, Any], candidate: bool) -> None:
    assert relabel.is_candidate(label, evidence) is candidate


def test_the_backfill_writes_the_live_label_and_facts() -> None:
    finding = aev.parse_finding(
        _finding(finding_type="ipv4", finding_value="10.0.0.7", finding_assets=[{"asset_id": "a", "asset_name": "web"}])
    )
    assert finding is not None
    name, evidence = relabel.relabelled(
        finding, {"event": "finding_created", "xtm_integration_id": "i"}, "[finding] x created (f-1)"
    )
    assert name == "IPV4 10.0.0.7 on web"
    assert evidence["message"] == name and evidence["finding_type"] == "ipv4"
    assert evidence["ips"] == ["10.0.0.7"] and evidence["assets"] == ["web"]
    assert evidence["openaev_message"] == "[finding] x created (f-1)"
    assert evidence["xtm_integration_id"] == "i"
    # A second pass finds nothing to do.
    assert not relabel.is_candidate(name, evidence)


def test_a_nameless_text_finding_is_relabelled_once() -> None:
    finding = aev.parse_finding(_finding(finding_type="text", finding_value="chat.example.com | A: 10.0.0.1"))
    assert finding is not None
    old = "chat.example.com | A: 10.0.0.1"
    assert relabel.is_candidate(old, {"finding_type": "text"})
    name, evidence = relabel.relabelled(finding, {"finding_type": "text"}, old)
    assert name == "TEXT chat.example.com" and "finding_name" not in evidence
    # A second pass finds nothing to do, though OpenAEV gave the finding no name.
    assert not relabel.is_candidate(name, evidence)


def test_the_parser_reads_the_finding_name() -> None:
    finding = aev.parse_finding(_finding(finding_type="text", finding_name=" discovered_hosts "))
    assert finding is not None and finding.name == "discovered_hosts"
    assert aev.parse_finding(_finding(finding_type="ipv4")).name == ""  # type: ignore[union-attr]
