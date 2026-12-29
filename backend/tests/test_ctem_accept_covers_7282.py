# SPDX-License-Identifier: Apache-2.0

"""#7282: the line of a decision card that says what accepting the risk covers, whatever the card carries beside it."""

from __future__ import annotations

from typing import Any

from app.services.ctem.assets.settled_devices import Devices
from app.services.ctem.core.card_leads import ACCEPT_COVERS_LEAD, FOLDED_CONTEXT_LEAD
from app.services.ctem.decisions.accept_card import covers_text
from app.services.ctem.decisions.gate_answer import ACCEPT_RISK_GATE, proposed_reason
from app.services.ctem.risks.accepted_risks import (
    DEVICES,
    EVERYWHERE,
    NO_DEVICE,
    OFFER_KEY,
    Item,
    carry_offer,
    offers_more,
    stored_item,
)
from app.services.decision_ask import MAX_CONTEXT_CHARS, compose_context

A, B = "CVE-2026-1001", "CVE-2026-1002"


def _item(*cves: str, names: tuple[str, ...] = ("srv-a",), where: str = DEVICES) -> Item:
    return Item(cves=frozenset(cves), where=where, devices=Devices(names))


def test_past_a_few_names_the_line_gives_the_count_and_the_first_ones() -> None:
    names = [f"srv-{n:02d}" for n in range(40)]
    assert covers_text([_item(A)], names, {}, ()) == (
        "Accepting covers 40 devices: srv-00, srv-01, srv-02, srv-03, srv-04 and 35 more."
    )


def test_an_identifier_no_person_reads_is_counted_and_not_shown() -> None:
    text = covers_text([_item(A)], ["0a1b2c3d4e5f6071", "srv-a"], {}, ())
    assert text == "Accepting covers 2 devices: srv-a and 1 more."
    assert covers_text([_item(A)], ["0a1b2c3d4e5f6071"], {}, ()) == "Accepting covers 1 device."


def test_the_count_survives_every_cut() -> None:
    line = covers_text([_item(A, B)], [f"server-{n}.example.com" for n in range(60)], {}, ())
    folded = f"{FOLDED_CONTEXT_LEAD}3 folded cards ({'a drafted rule, ' * 60})."
    shown, whole = compose_context(folded, f"{'The server is isolated ' * 30}.\n{line}", MAX_CONTEXT_CHARS)
    assert len(shown) <= MAX_CONTEXT_CHARS and "Accepting covers 60 devices and 2 flaws." in shown
    assert line in whole


def test_what_an_accepted_case_covers_everywhere_is_said() -> None:
    text = covers_text([_item(A, names=(), where=EVERYWHERE)], [], {}, (), already=True)
    assert text.startswith(f"Accepting covers 1 flaw: {A}. Part of it is accepted on every device.")
    assert "accepted already" in text


def test_a_case_that_names_nothing_says_so() -> None:
    assert covers_text([], [], {}, ()) == "Accepting covers this case alone: it names no flaw and no device."
    findings = [Item(issues=frozenset({"scanner:1", "scanner:2"}), where=NO_DEVICE)]
    assert covers_text(findings, [], {}, ()) == "Accepting covers 2 findings."


def test_the_line_is_never_the_reason_of_the_acceptance() -> None:
    ask = {"context": f"The server is isolated.\n{ACCEPT_COVERS_LEAD}1 device: srv-a.\nNo fix exists."}
    assert proposed_reason(ACCEPT_RISK_GATE, ask, None) == "The server is isolated. No fix exists."


def test_only_the_platform_writes_the_offer() -> None:
    stored: dict[str, Any] = {OFFER_KEY: {"items": [1]}}
    forged = {"note": "x", OFFER_KEY: {"items": []}}
    assert carry_offer(forged, stored) == {"note": "x", **stored}
    assert carry_offer(forged, {}) == {"note": "x"}
    assert carry_offer(None, stored) is None


def test_an_offer_covers_more_only_when_it_adds_a_flaw_or_a_device() -> None:
    def offer(*items: Item) -> dict[str, Any]:
        return {"items": [stored_item(item) for item in items]}

    two = offer(_item(A, names=("srv-a", "lap-c")))
    assert offers_more(two, offer(_item(A))) and not offers_more(offer(_item(A)), two)
    assert offers_more(offer(_item(A, B)), offer(_item(A)))
