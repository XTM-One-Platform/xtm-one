"""#6211: golden decision cards from the lab end-to-end before release 1.261218.2 (run 5cc78e5a-c889-4509-a0b8-310ceef400c8).

Release insurance (Sam, 18 Dec 2026): the cards that passed in the lab keep their exact text, and the two refused
compositions stay refused, so CI fails on any future card regression. The validation card lives in
``test_ctem_validation_card_subject_6211.py``. Routing to the case owner group needs the database: it is covered by
the lab, not here.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import ctem_card_quality as quality
from app.services.decision_ask import normalize_ask

_NOT_RELEVANT_KEY = "ctem:scoping-not-relevant:7e328a27-6506-4313-a7cd-423e3a29ccb7"
_REMEDIATION_KEY = "ctem:remediation:2b39806c-cb74-4e66-a835-2f09715825d9"

_NOT_RELEVANT: dict[str, Any] = {
    "question": "Close the Citrix NetScaler session leak case as not relevant?",
    "context": (
        "The Citrix NetScaler session leak was matched to this organization because a NetScaler appliance was found "
        "in the inventory on 16 December. The network team confirmed the appliance was decommissioned last week and "
        "no longer answers on the internet, so nothing is exposed."
    ),
    "options": [
        {
            "key": "A",
            "label": "Close as not relevant",
            "effect": "The case closes as not relevant with the network team's confirmation as evidence; it reopens if "
            "a NetScaler appears again.",
        },
        {
            "key": "B",
            "label": "Keep it open for a scan",
            "effect": "The case stays in scoping and the discovery analyst runs an external scan of the address range "
            "first.",
        },
    ],
    "recommendation": "A",
}

_REMEDIATION: dict[str, Any] = {
    "question": "Which fix should the VPN team apply for the Ivanti Connect Secure authentication bypass?",
    "context": (
        "The Ivanti Connect Secure authentication bypass is exploited in the wild since 12 December and affects the "
        "two VPN gateways the case names. The vendor released fixed version 22.7R2.5; the VPN team owns the gateways "
        "and applies the change."
    ),
    "options": [
        {
            "key": "A",
            "label": "Upgrade both gateways to 22.7R2.5",
            "effect": "The VPN team upgrades in tonight's maintenance window; remote access is down 30 minutes.",
        },
        {
            "key": "B",
            "label": "Apply the vendor mitigation file now",
            "effect": "The VPN team imports the vendor's mitigation file today; no downtime, the upgrade still follows "
            "within 7 days.",
        },
        {
            "key": "C",
            "label": "Accept the risk for 14 days",
            "effect": "Nothing changes on the gateways; the case is reviewed again in 14 days.",
        },
    ],
    "recommendation": "B",
}


def _compose(key: str, ask: dict[str, Any]) -> dict[str, Any]:
    quality.refuse_low_quality(key, ask, written=ask)
    out = quality.with_unanswered_line(key, ask)
    stored = normalize_ask(out)
    assert stored is not None
    return stored


@pytest.mark.parametrize(("key", "ask"), [(_NOT_RELEVANT_KEY, _NOT_RELEVANT), (_REMEDIATION_KEY, _REMEDIATION)])
def test_the_lab_card_keeps_its_exact_text(key: str, ask: dict[str, Any]) -> None:
    card = _compose(key, ask)
    assert card["question"] == ask["question"]
    assert card["context"] == f"{ask['context']}\n{quality.UNANSWERED_LINE}"
    assert [(o["key"], o["label"], o["effect"]) for o in card["options"]] == [
        (o["key"], o["label"], o["effect"]) for o in ask["options"]
    ]
    assert card["recommendation"] == ask["recommendation"]
    # The agent's subject leads, the platform line stands alone at the end.
    assert card["context"].splitlines()[0].startswith(ask["context"].split(".")[0])
    assert card["context"].count(quality.UNANSWERED_LINE) == 1
    assert _compose(key, card) == card


def test_a_card_with_no_effects_is_refused_before_any_write() -> None:
    bad = {
        "question": "Close the case?",
        "context": "It needs a decision.",
        "options": [{"key": "A", "label": "Close", "effect": ""}, {"key": "B", "label": "Keep", "effect": ""}],
        "recommendation": "A",
    }
    with pytest.raises(ValueError, match=r"ask\.options\[A\]\.effect"):
        quality.refuse_low_quality(_NOT_RELEVANT_KEY, bad, written=bad)


def test_an_acronym_the_card_never_spells_out_is_refused() -> None:
    options = [dict(o) for o in _REMEDIATION["options"]]
    options[1]["effect"] = "The VPN team imports the vendor's XML mitigation file today; no downtime."
    bad = {**_REMEDIATION, "options": options}
    with pytest.raises(ValueError, match="'XML'"):
        quality.refuse_low_quality(_REMEDIATION_KEY, bad, written=bad)
