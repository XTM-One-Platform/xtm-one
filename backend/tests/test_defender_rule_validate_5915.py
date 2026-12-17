"""#5915: a custom detection rule check refuses what Defender refuses at create time.

1. Defender takes no MITRE technique under a deprecated, non-ATT&CK category (SuspiciousActivity):
   validate and create refuse it naming the accepted categories, nothing sent to Graph.
2. Defender answers a bare 409 for a display name or alert title already used: validate reads the
   existing rules and names the clashing field and rule; the real create names them from its 409.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.test_defender_detection_rules import _QUERY, _call, _executor, _Graph

_EXISTING = {
    "id": "91",
    "displayName": "Office spawns a script host",
    "detectionAction": {"alertTemplate": {"title": "Template injection X", "category": "DefenseEvasion"}},
}


async def _create(executor: Any, **overrides: Any) -> str:
    arguments: dict[str, Any] = {
        "display_name": "Another rule",
        "query": _QUERY,
        "alert_title": "Another title",
        "category": "DefenseEvasion",
        **overrides,
    }
    return await _call(executor, "create_defender_detection_rule", **arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize("validate", [True, False])
async def test_techniques_under_a_deprecated_category_are_refused(
    monkeypatch: pytest.MonkeyPatch, validate: bool
) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, category="SuspiciousActivity", mitre_techniques=["T1221"], validate=validate)

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "not allowed under the category SuspiciousActivity" in answer
    assert "Reconnaissance" in answer and "Impact" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_deprecated_category_without_technique_stays_applicable(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, {"value": [_EXISTING]}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, category="SuspiciousActivity", validate=True)

    assert answer.startswith("Applicable"), answer
    # Reads only: the rules list and the query compile in advanced hunting (#6047).
    assert all(c["method"] == "get" or c["url"].endswith("/runHuntingQuery") for c in graph.calls)


@pytest.mark.asyncio
async def test_validate_refuses_an_alert_title_already_used(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, {"value": [_EXISTING]}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, alert_title="template injection x", validate=True)

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "alert title" in answer and "rule 91" in answer
    assert all(c["method"] == "get" for c in graph.calls)


@pytest.mark.asyncio
async def test_validate_refuses_a_display_name_already_used(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, {"value": [_EXISTING]}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, display_name="Office spawns a script host", validate=True)

    assert "display name" in answer and "rule 91" in answer


@pytest.mark.asyncio
async def test_validate_reads_every_page_of_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(
        (
            200,
            {
                "value": [],
                "@odata.nextLink": "https://graph.microsoft.com/beta/security/rules/detectionRules?$skip=100",
            },
        ),
        (200, {"value": [_EXISTING]}),
    )
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, alert_title="Template injection X", validate=True)

    assert "rule 91" in answer
    assert len([c for c in graph.calls if c["method"] == "get"]) == 2


@pytest.mark.asyncio
async def test_validate_says_when_the_rules_could_not_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((500, {}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, validate=True)

    assert answer.startswith("Applicable") and "were not checked" in answer


@pytest.mark.asyncio
async def test_a_409_on_create_names_the_clashing_field_and_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    conflict = {
        "error": {"code": "Conflict", "message": "a detection rule with this name, title, or rule ID already exists"}
    }
    graph = _Graph((409, conflict), (200, {"value": [_EXISTING]}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, alert_title="Template injection X")

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "alert title" in answer and "rule 91" in answer
    assert [c["method"] for c in graph.calls] == ["post", "get"]
