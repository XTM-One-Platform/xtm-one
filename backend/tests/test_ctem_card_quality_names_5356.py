"""CTEM decision cards: the acronym check reads the case's own names and dotted product names as words (#5356).

``ctem_card_quality.refuse_low_quality`` refused an all-caps threat the case,
its threat package and its scenario all carry, and read ``.NET`` / ``ASP.NET``
as the acronyms ``NET`` and ``ASP``, so the agent renamed the threat away from
the case. A dotted product token is one word; a token one of the case's names
holds (``case_names``, read by ``ctem_gate_order.case_names``) is the matter.
An unexplained acronym stays refused.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import ctem_gate_order
from app.services.ctem_card_quality import _ACRONYM, refuse_low_quality

CASE_ID = uuid.uuid4()
KEY = f"ctem:validation:{CASE_ID}"

ASK = {
    "question": "Do we run the validation scenario on the payment servers?",
    "context": "Ransomware group activity matches three techniques the servers are exposed to; the scenario tests them.",
    "options": [
        {"key": "approve", "label": "Run the validation now", "effect": "The scenario runs on the 4 servers today."},
        {"key": "do_not_run", "label": "Do not run it", "effect": "Nothing runs; the case stays open."},
    ],
    "recommendation": "approve",
}


def _with(context: str) -> dict:
    return {**ASK, "context": context}


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Runs on .NET servers", []),
        ("ASP.NET app", []),
        ("The VB.NET client", []),
        ("The BRP owner agreed.", ["BRP"]),
        ("Agreed by the BRP.", ["BRP"]),
        ("BRP-owned servers and the BRP, then BRP", ["BRP", "BRP"]),
    ],
)
def test_a_dotted_product_name_is_one_word_and_a_full_stop_still_ends_an_acronym(text: str, found: list) -> None:
    assert [m.group(1) for m in _ACRONYM.finditer(text)] == found


def test_a_card_naming_dotted_products_is_accepted() -> None:
    refuse_low_quality(KEY, _with("The .NET servers run the ASP.NET portal the scenario reaches."))


def test_the_case_own_all_caps_name_is_accepted_without_the_question_or_an_expansion() -> None:
    ask = _with("Respond to ARTEX: its loader reached the payment servers.")
    with pytest.raises(ValueError, match="uses 'ARTEX', an acronym the card never spells out"):
        refuse_low_quality(KEY, ask)
    refuse_low_quality(KEY, ask, case_names=["ARTEX loader campaign"])
    effect = {**ASK["options"][0], "effect": "The ARTEX scenario runs on the 4 servers today."}
    refuse_low_quality(KEY, {**ASK, "options": [effect, ASK["options"][1]]}, case_names=["Respond to ARTEX"])


def test_an_unexplained_acronym_outside_the_case_names_stays_refused() -> None:
    with pytest.raises(ValueError, match="uses 'BRP', an acronym the card never spells out"):
        refuse_low_quality(KEY, _with("The BRP owner agreed to the test window."), case_names=["ARTEX", "PRBX"])


class _Db:
    def __init__(self, case: object, events: list) -> None:
        self.case, self.events = case, events

    async def get(self, _model: object, _id: object) -> object:
        return self.case


@pytest.mark.asyncio
async def test_case_names_reads_the_title_product_package_and_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_cases_store

    at = datetime.now(UTC)
    events = [
        SimpleNamespace(kind="threat_package", at=at, to_value="g1", reason="ARTEX", evidence=None, from_value=None),
        SimpleNamespace(
            kind="scenario",
            at=at + timedelta(seconds=1),
            to_value="s1",
            reason="ARTEX emulation",
            evidence=None,
            from_value=None,
        ),
    ]
    case = SimpleNamespace(id=CASE_ID, title="Respond to ARTEX", product_label=".NET Framework")

    async def _events_of(_db: object, ids: list) -> dict:
        return {ids[0]: events}

    monkeypatch.setattr(ctem_cases_store, "events_of", _events_of)
    names = await ctem_gate_order.case_names(_Db(case, events), KEY)
    assert names == ["Respond to ARTEX", ".NET Framework", "ARTEX", "ARTEX emulation"]
    assert await ctem_gate_order.case_names(_Db(None, []), KEY) == []
    assert await ctem_gate_order.case_names(_Db(case, events), "dev:other") == []
