# SPDX-License-Identifier: Apache-2.0

"""A CTEM gate card is never refused for a provider key the platform itself wrote (#4818).

``_complete_case_ask`` adds the version match and its exposure proof to a gate
card; the proof names the validation's provider. A provider key is written in
the reader's words (``microsoft_defender`` reads "Microsoft Defender XDR", an
unknown ``some_tool`` reads "Some Tool"), and an internal name left in a
platform line is cleaned with a warning by ``keep_composed_ask_readable``,
never refused by ``ctem_card_quality.refuse_low_quality``: the agent did not
write it. An agent's own snake_case key is still refused, naming its field.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import ctem_version_match as matching
from app.services import work_item
from app.services.ctem_card_quality import (internal_name_check,
                                            refuse_low_quality)
from app.services.decision_ask import keep_composed_ask_readable, normalize_ask

_BELOW = {
    "versions": [{"version": "23.01", "asset_count": 1, "status": "below_fixed"}],
    "asset_count": 1,
    "assets_below_fixed": 1,
    "assets_on_fixed": 0,
    "assets_not_comparable": 0,
}
_ASK = {
    "question": "Open the upgrade tickets for the file servers?",
    "context": "The advisory is exploited in the wild.\nThe case is P1 with a 7-day SLA.",
    "options": [
        {"key": "A", "label": "Open the tickets", "effect": "Opens the change tickets for the upgrade."},
        {"key": "B", "label": "Wait a week", "effect": "Keeps the case open and asks again next week."},
    ],
    "recommendation": "A",
}


def _proof(provider: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "kind": "validation",
        "ref": "9f3c2a71b8e4d605",
        "result": "failed",
        "at": "2026-12-10T20:00:00+00:00",
        "evidence_type": "exposure",
        "conclusive": True,
    }


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


async def _file_gate(monkeypatch: pytest.MonkeyPatch, provider: str) -> tuple[dict[str, Any], list[str]]:
    """The gate card the create path stores for a case proven by *provider*, and its warnings."""
    from app.services import ctem_case_versions

    async def _inventory(_db: Any, _case: Any) -> dict[str, Any]:
        return dict(_BELOW)

    monkeypatch.setattr(ctem_case_versions, "for_case", _inventory)
    case = SimpleNamespace(
        id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="Example NAS",
        fixed_version="24.09",
        validations=[_proof(provider)],
    )
    key = f"ctem:f1:case-mobilize:{case.id}"
    written = normalize_ask(_ASK)
    completed = await work_item._complete_case_ask(_Db(case), key, written)
    readable, warnings = keep_composed_ask_readable(completed, written, internal_name_check(key, written))
    refuse_low_quality(key, readable)
    return readable, warnings


@pytest.mark.parametrize(
    ("key", "name"),
    [
        ("microsoft_defender", "Microsoft Defender XDR"),
        ("microsoft_defender_tvm", "Microsoft Defender XDR"),
        ("openaev", "OpenAEV"),
        ("defender", "Microsoft Defender XDR"),
        ("some_tool", "Some Tool"),
        ("some-tool", "Some Tool"),
        ("Acme Scanner", "Acme Scanner"),
        ("shodan+censys", "Shodan, Censys"),
        ("", ""),
    ],
)
def test_a_provider_key_is_written_in_the_readers_words(key: str, name: str) -> None:
    assert matching.reader_provider_name(key) == name


async def test_a_gate_card_proven_by_microsoft_defender_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance: the mobilize card of a case proven by Microsoft Defender is written, its line in words."""
    readable, warnings = await _file_gate(monkeypatch, "microsoft_defender")
    assert warnings == []
    assert "conclusive exposure validation by Microsoft Defender XDR on 10 Dec 2026" in readable["context"]
    assert "microsoft_defender" not in readable["context"]


async def test_an_unknown_provider_key_is_humanized_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    readable, warnings = await _file_gate(monkeypatch, "some_tool")
    assert warnings == []
    assert "by Some Tool on 10 Dec 2026" in readable["context"]


def test_an_internal_name_in_a_platform_line_is_cleaned_with_a_warning() -> None:
    """The #3262 rule for snake_case: a platform line the agent cannot fix is left off, never refused."""
    key = f"ctem:remediation:{uuid.uuid4()}"
    written = normalize_ask(_ASK)
    composed = {
        **written,
        "context": f"Exposure proven: conclusive exposure validation by odd_provider_key.\n{written['context']}",
    }
    readable, warnings = keep_composed_ask_readable(composed, written, internal_name_check(key, written))
    assert readable["context"] == written["context"]
    assert len(warnings) == 1 and "odd_provider_key" in warnings[0] and "left off the card" in warnings[0]
    refuse_low_quality(key, readable)


def test_a_name_the_agent_wrote_is_not_cleaned_off_its_own_line() -> None:
    key = f"ctem:remediation:{uuid.uuid4()}"
    written = {**normalize_ask(_ASK), "question": "Upgrade python_dateutil on the file servers?"}
    composed = {**written, "context": f"Assets: the hosts running python_dateutil.\n{written['context']}"}
    readable, warnings = keep_composed_ask_readable(composed, written, internal_name_check(key, written))
    assert warnings == [] and readable["context"] == composed["context"]


def test_off_a_gate_the_internal_name_check_does_not_apply() -> None:
    assert internal_name_check("dev:other", _ASK) is None


def test_an_agent_snake_case_key_in_the_context_is_still_refused() -> None:
    key = f"ctem:f1:case-mobilize:{uuid.uuid4()}"
    with pytest.raises(ValueError, match=r"ask\.context holds 'trigger_path', an internal field"):
        refuse_low_quality(key, {**_ASK, "context": "The trigger_path is set on the servers."})


def test_a_platform_line_copied_into_the_ask_is_named_in_the_refusal() -> None:
    """When a refusal matches a line the platform writes, the error says so (#4818)."""
    key = f"ctem:f1:case-mobilize:{uuid.uuid4()}"
    copied = "Exposure proven: conclusive exposure validation by odd_provider_key on 10 Dec 2026."
    with pytest.raises(ValueError, match="in a line the platform writes on the card"):
        refuse_low_quality(key, {**_ASK, "context": f"{copied}\n{_ASK['context']}"})
