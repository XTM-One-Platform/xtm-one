# SPDX-License-Identifier: Apache-2.0
"""#5596 slice 2: an Aikido issue delivered by its id alone reads as what it is.

A live Aikido webhook names an issue by its id and type only: its finding read ``aikido issue <id>``,
the Software column stayed empty and the asset was the issue's own ref. The listener now completes the
delivery from the issue detail (``GET /issues/{issue_id}``) before it matches it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from app.integrations.providers.aikido import issue_details as details
from app.integrations.providers.aikido import repo_names as names
from app.services import exposure_findings
from app.services.ctem.cases import source_events
from app.services.ctem.signals import signal_listeners as listeners


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    details.clear_cache()
    names.clear_cache()


class _Reader:
    """A detail double: the answers by path, and the paths it was asked."""

    def __init__(self, answers: dict[str, Mapping[str, Any] | None]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, integration_id: str, path: str) -> Mapping[str, Any] | None:
        self.asked.append((integration_id, path))
        return self.answers.get(path)


_BARE = {"event_type": "issue.open.created", "payload": {"id": 1418672846, "type": "open_source"}}
_DETAIL = {
    "id": 1418672846,
    "type": "open_source",
    "cve_id": "CVE-2025-55182",
    "affected_package": "react-server-dom-webpack",
    "installed_version": "19.1.0",
    "patched_versions": ["19.1.2"],
    "code_repo_id": 4242,
    "severity": "critical",
}


async def _fields(payload: Mapping[str, Any], reader: _Reader) -> dict[str, Any]:
    completed = await details.complete(payload, "int-1", read=reader)
    matched = listeners.match("aikido", "issue_open_created", completed)
    assert matched is not None
    fields = matched[1]
    await names.enrich(fields, completed, "int-1", read=reader)
    return fields


async def test_a_bare_issue_delivery_is_titled_by_its_cve_and_package() -> None:
    reader = _Reader({"/issues/1418672846": _DETAIL, "/repositories/code/4242": {"url": "https://github.com/Org/repo"}})
    fields = await _fields(_BARE, reader)
    assert fields["label"] == "CVE-2025-55182 react-server-dom-webpack 19.1.0 (open source)"
    assert fields["evidence"]["assets"] == ["Org/repo", "4242"]
    assert fields["evidence"]["fixed_version"] == "19.1.2"
    finding = exposure_findings.from_signal_fields(fields, asset_key="Org/repo", trigger_path="code_flaw")
    assert finding is not None
    assert finding.software_product == "react-server-dom-webpack"
    assert finding.installed_version == "19.1.0"
    assert "aikido issue" not in finding.title


async def test_a_delivery_that_names_its_issue_reads_no_detail_and_keeps_its_fields() -> None:
    reader = _Reader({"/issues/7": {"affected_package": "other", "cve_id": "CVE-1"}})
    payload = {
        "event_type": "issue.open.created",
        "payload": {"id": 7, "type": "open_source", "affected_package": "lodash"},
    }
    assert await details.complete(payload, "int-1", read=reader) is payload
    assert reader.asked == []


async def test_the_delivery_wins_over_the_detail() -> None:
    payload = {"payload": {"id": 9, "type": "sast", "severity": "low"}}
    out = details.completed_payload(payload, {"rule": "Hardcoded secret", "affected_file": "a.ts", "severity": "high"})
    assert out["payload"]["severity"] == "low"
    assert out["payload"]["rule"] == "Hardcoded secret"
    assert payload["payload"] == {"id": 9, "type": "sast", "severity": "low"}


async def test_a_failed_or_raising_read_keeps_the_delivery_and_is_cached_per_integration() -> None:
    calls = 0

    async def boom(_i: str, _p: str) -> Mapping[str, Any] | None:
        nonlocal calls
        calls += 1
        raise RuntimeError("down")

    assert await details.complete(_BARE, "int-1", read=boom) is _BARE
    assert await details.complete(_BARE, "int-1", read=boom) is _BARE
    assert calls == 1
    assert await details.complete(_BARE, None, read=boom) is _BARE
    assert calls == 1
    matched = listeners.match("aikido", "issue_open_created", _BARE)
    assert matched is not None and matched[1]["ref"] == "aikido issue 1418672846"


async def test_note_event_completes_an_issue_delivery_before_it_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Mapping[str, Any]] = []

    async def complete(payload: Mapping[str, Any], integration_id: str | None, **_k: Any) -> Mapping[str, Any]:
        seen.append(payload)
        return payload

    def match(_provider: str, _event: str, _payload: Mapping[str, Any]) -> None:
        return None

    from app.core.config import settings

    monkeypatch.setattr(details, "complete", complete)
    monkeypatch.setattr(listeners, "match", match)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    assert await source_events.note_event("aikido", "issue_open_created", _BARE, verified=True) is False
    assert seen == [_BARE]
