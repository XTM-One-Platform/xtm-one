"""#5897: ATT&CK split Defense Evasion into Stealth and Defense Impairment; Defender kept DefenseEvasion.

The live catalogue now gives T1221 (Template Injection) the tactic ``stealth``. The detection rule
check maps the catalogue tactics to the Defender categories, so a Stealth or Defense Impairment
technique fits DefenseEvasion, an older catalogue release (defense-evasion) still does, and a
refusal names the category that fits instead of "another tactic".
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import defender as df
from app.tools.base import CallableToolExecutor
from tests.test_defender_detection_rules import _QUERY, _STORED_RULE, _call, _executor, _Graph

_CATALOGUE = {
    "T1221": frozenset({"stealth"}),
    "T1562": frozenset({"defenseimpairment"}),
    "T1027": frozenset({"defenseevasion"}),
    "T1059": frozenset({"execution"}),
    "T9999": frozenset({"somefuturetactic"}),
}

_STORED_STEALTH: dict[str, Any] = {
    **_STORED_RULE,
    "detectionAction": {
        **_STORED_RULE["detectionAction"],
        "alertTemplate": {
            **_STORED_RULE["detectionAction"]["alertTemplate"],
            "category": "DefenseEvasion",
            "mitreTechniques": ["T1221"],
            "tactics": [{"tactic": "DefenseEvasion", "techniques": [{"technique": "T1221"}]}],
        },
    },
}


def _stealth_executor(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> CallableToolExecutor:
    executor = _executor(monkeypatch, graph)

    async def _catalogue() -> dict[str, frozenset[str]]:
        return _CATALOGUE

    monkeypatch.setattr(df, "_technique_tactics", _catalogue)
    return executor


async def _validate_create(executor: CallableToolExecutor, category: str, techniques: list[str]) -> str:
    return await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        category=category,
        mitre_techniques=techniques,
        validate=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("technique", ["T1221", "T1562", "T1027"])
async def test_defense_evasion_accepts_stealth_defense_impairment_and_legacy_techniques(
    monkeypatch: pytest.MonkeyPatch, technique: str
) -> None:
    graph = _Graph()
    executor = _stealth_executor(monkeypatch, graph)

    answer = await _validate_create(executor, "DefenseEvasion", [technique])

    assert answer.startswith("Applicable"), answer
    # The check reads the existing rules (#5915) and compiles the query (#6047), it never writes.
    assert all(c["method"] == "get" or c["url"].endswith("/runHuntingQuery") for c in graph.calls)


@pytest.mark.asyncio
async def test_a_stealth_technique_under_another_category_names_defense_evasion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _stealth_executor(monkeypatch, _Graph())

    answer = await _validate_create(executor, "Execution", ["T1221"])

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "T1221 belongs to the category DefenseEvasion" in answer
    assert "another tactic" not in answer


@pytest.mark.asyncio
async def test_a_tactic_without_a_defender_category_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _stealth_executor(monkeypatch, _Graph())

    answer = await _validate_create(executor, "Execution", ["T9999"])

    assert "the ATT&CK tactic somefuturetactic, which has no Defender category" in answer
    assert "another tactic" not in answer


@pytest.mark.asyncio
async def test_a_title_only_update_keeps_a_stored_stealth_technique(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, _STORED_STEALTH), (200, {}))
    executor = _stealth_executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", alert_title="Renamed")

    assert "updated" in answer and "dropped" not in answer
    patch = next(c for c in graph.calls if c["method"] == "patch")
    template = patch["json"]["detectionAction"]["alertTemplate"]
    assert template["mitreTechniques"] == ["T1221"]
    assert template["tactics"] == [{"tactic": "DefenseEvasion", "techniques": [{"technique": "T1221"}]}]
