# SPDX-License-Identifier: Apache-2.0

"""#6185: a decision card opens with the agent's own text, whatever the platform adds to it.

On 28 Dec 2026 two cards asking to launch 14 approved steps showed no sentence of the agent: the platform's
line listed every untested technique with its reason and took the whole card. Pinned here, without a database:
- both recorded cards, composed as the gate write composes them;
- every function that adds a platform line to a card: the agent's first sentence opens it;
- the write warning when a card shows none of the agent's context, or leaves some of its sentences off (#7570).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services import work_item_case_decision_fold as fold
from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.core.card_leads import PLATFORM_LEADS, UNANSWERED_LINE
from app.services.ctem.decisions import card_quality as quality
from app.services.ctem.signals import version_card
from app.services.ctem.validation import control_measurement as ctem_control_measurement
from app.services.ctem.validation import execution_failure_link as link
from app.services.ctem.validation import missing_scenario
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import (
    MAX_CONTEXT_CHARS,
    compose_context,
    cut_warnings,
    full_context,
    hidden_context_warning,
    lead_full_context,
    normalize_ask,
)

_SCENARIO = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO}"
_KEY = f"ctem:validation:{uuid.uuid4()}"
_SUBJECT = "The endpoint policy changed on Monday, so the last result no longer proves the block."
_LIMIT = "The run cannot prove the four steps written for another platform."
_BEFORE = "The policy rollout must finish on the test endpoint before the launch."
_FILLER = "The test endpoint is isolated and its owner knows about the run."


def _context(length: int) -> str:
    """An agent context of about *length* characters, its subject first."""
    text = f"{_SUBJECT} {_LIMIT} {_BEFORE}"
    while len(text) + 1 + len(_FILLER) <= length:
        text = f"{text} {_FILLER}"
    return text


def _ask(context: str) -> dict[str, Any]:
    return {
        "question": "Launch the 14 approved steps on the test endpoint?",
        "context": context,
        "options": [
            {"key": "A", "label": "Launch the 14 steps", "effect": "Runs the approved steps on the test endpoint."},
            {"key": "B", "label": "Do not launch", "effect": "Nothing runs and the case stays unproven."},
        ],
        "recommendation": "A",
    }


def _reasons(ids: list[str], why: str) -> dict[str, str]:
    return {i: f"{why} for {i}, as the scenario record explains in its own words at length" for i in ids}


_INCOMPATIBLE = _reasons(["T1003.001", "T1021.002", "T1547.001", "T1569.002"], "the payload needs another platform")
_DISABLED = _reasons(["T1485", "T1486", "T1490"], "the step destroys data")


def _record(**figures: Any) -> dict[str, Any]:
    """The scenario of a case, written and read back as the platform does."""
    rows: list[Any] = []
    scenario_mod.record_scenario(
        cast(Any, SimpleNamespace(add=rows.append)),
        SimpleNamespace(id=uuid.uuid4()),
        {"scenario_id": _SCENARIO, "name": "Emulation", "url": _URL, **figures},
        actor="agent",
    )
    (row,) = rows
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None and scenario_mod.is_partial(found)
    return found


def _first_card() -> dict[str, Any]:
    return _record(
        techniques_total=21,
        techniques_playable=14,
        incompatible_techniques=[{"id": t, "reason": why} for t, why in _INCOMPATIBLE.items()],
        disabled_techniques=[{"id": t, "reason": why} for t, why in _DISABLED.items()],
    )


def _second_card() -> dict[str, Any]:
    return _record(techniques_total=14, techniques_playable=13, missing_techniques=["T1190"])


def _composed(ask: dict[str, Any], found: dict[str, Any]) -> dict[str, Any]:
    out = scenario_mod.complete_ask(ask, found, None, "APT-X", scoped=True, approved=14)
    out = healthcheck.apply_errors(out, [], payload={"verdict_source": "edr_direct"})
    return cast(dict[str, Any], quality.with_unanswered_line(_KEY, out))


@pytest.mark.parametrize(
    ("record", "length", "figure", "reasons"),
    [
        (_first_card, 520, "14 of 21 techniques are playable", [*_INCOMPATIBLE.values(), *_DISABLED.values()]),
        (_second_card, 730, "13 of 14 techniques are playable", []),
    ],
)
def test_the_two_recorded_cards_open_with_the_agent_text(
    record: Callable[[], dict[str, Any]], length: int, figure: str, reasons: list[str]
) -> None:
    ask, found = _ask(_context(length)), record()
    out = _composed(ask, found)
    context = str(out["context"])
    assert context.startswith(f"{_SUBJECT}\n") and figure in context
    assert context.endswith(f"\n{UNANSWERED_LINE}") and len(context) <= MAX_CONTEXT_CHARS
    whole = full_context(out)
    assert all(sentence in whole for sentence in (_SUBJECT, _LIMIT, _BEFORE))
    assert whole.count(_FILLER) == ask["context"].count(_FILLER)
    # The card counts and names the techniques; why each is left out is read under Full context.
    assert all(technique in context for technique in found["incompatible_ids"] + found["disabled_ids"])
    assert all(why in whole and why not in context for why in reasons)
    assert hidden_context_warning(ask, out) == []
    assert _composed(out, found) == out


_VERSION = {"running": "1.24.0", "affected": "< 1.25.3", "fixed": "1.25.3"}
_NOT_PLAYABLE = {"techniques_total": 3, "techniques_playable": 0, "missing_ids": ["T1190"], "playable": False}


@pytest.mark.parametrize(
    "compose",
    [
        pytest.param(lambda a: scenario_mod.complete_ask(a, _first_card(), None, "X", scoped=True), id="scoped"),
        pytest.param(lambda a: _composed(a, _first_card()), id="approved steps"),
        pytest.param(lambda a: scenario_mod.complete_ask(a, _NOT_PLAYABLE, None, "X", scoped=True), id="not playable"),
        pytest.param(lambda a: healthcheck.apply_errors(a, ["SECURITY_SYSTEM_COLLECTOR"]), id="healthcheck failing"),
        pytest.param(lambda a: healthcheck.apply_errors(a, None), id="healthcheck unread"),
        pytest.param(lambda a: healthcheck.apply_errors(a, [], left_out=["Dump memory"]), id="steps left out"),
        pytest.param(lambda a: quality.with_unanswered_line(_KEY, a), id="unanswered"),
        pytest.param(lambda a: ctem_control_measurement.complete_ask(a, 10), id="measurement"),
        pytest.param(lambda a: version_card.complete_ask(a, _VERSION), id="version match"),
        pytest.param(lambda a: link.with_cases_line(a, 3), id="fault of several cases"),
        pytest.param(
            lambda a: fold._with_folded_line(a, [{"key": "k", "title": "A folded card", "text": "Draft."}]),
            id="folded drafts",
        ),
        pytest.param(lambda a: lead_full_context(a, "Assets: web-01.", a["context"], MAX_CONTEXT_CHARS), id="shared"),
    ],
)
def test_every_platform_line_comes_after_the_agent_subject(compose: Callable[[dict[str, Any]], Any]) -> None:
    out = compose(_ask(_context(730)))
    context = str(out["context"])
    assert context.startswith(_SUBJECT) and len(context) <= MAX_CONTEXT_CHARS
    assert context != _context(730), "no platform line was added"
    assert all(sentence in full_context(out) for sentence in (_SUBJECT, _LIMIT, _BEFORE))


@pytest.mark.parametrize("patch_case", [False, True])
@pytest.mark.parametrize("found", [_NOT_PLAYABLE, None])
def test_a_card_with_the_platform_question_opens_with_the_agent_question(
    found: dict[str, Any] | None, patch_case: bool
) -> None:
    ask = _ask(_context(730))
    out = scenario_mod.complete_ask(ask, found or _first_card(), None, "APT-X", patch_case=patch_case)
    # #6211: the agent's question, then its why-now, before any line of the platform.
    assert str(out["context"]).startswith(f"{ask['question']}\n{_SUBJECT}\n")


def test_a_draft_card_kept_for_another_case_opens_with_the_agent_subject() -> None:
    ended, other = str(uuid.uuid4()), str(uuid.uuid4())
    ask = _ask(_context(730))
    card = SimpleNamespace(ask=ask, payload={"ctem_case_ids": [ended, other]}, description="", last_activity_at=None)
    now = datetime.now(UTC)
    assert ctem_case_delete._hand_draft_card(card, ended, ended="closed", now=now) is False
    context = str(card.ask["context"])
    assert context.startswith(f"{_SUBJECT}\nCTEM case {ended} was closed") and len(context) <= MAX_CONTEXT_CHARS
    assert all(sentence in full_context(card.ask) for sentence in (_SUBJECT, _LIMIT, _BEFORE))
    assert ask["context"] == _context(730)


def test_a_card_stored_with_a_platform_line_first_is_put_in_order() -> None:
    stored = _ask(f"Partial scenario: 9 of 14 techniques are playable.\n{_SUBJECT}")
    out = healthcheck.apply_errors(stored, [])
    assert out["context"] == f"{_SUBJECT}\nPartial scenario: 9 of 14 techniques are playable."


def test_no_length_of_a_platform_line_pushes_the_subject_off() -> None:
    line = f"Assets: {'web-01, ' * 300}and more."
    shown, whole = compose_context(line, _context(730), MAX_CONTEXT_CHARS)
    assert shown.startswith(f"{_SUBJECT}\nAssets: web-01") and len(shown) <= MAX_CONTEXT_CHARS
    assert line in whole


def test_a_context_the_platform_alone_wrote_is_kept() -> None:
    shown, whole = compose_context("Assets: web-01.", "", MAX_CONTEXT_CHARS)
    assert shown == whole == "Assets: web-01."


def test_the_writer_is_told_when_the_card_shows_none_of_its_context() -> None:
    ask = _ask(_context(520))
    hidden = {**ask, "context": f"Partial scenario: 14 steps only.\n{UNANSWERED_LINE}", "context_full": ask["context"]}
    (warning,) = hidden_context_warning(ask, hidden)
    assert "none of the context you wrote" in warning and "Full context" in warning
    assert hidden_context_warning(ask, ask) == []
    # Nothing to say of an ask with no context, or of one that repeats the platform's lines alone.
    assert hidden_context_warning(_ask(""), hidden) == []
    assert hidden_context_warning(None, hidden) == [] and hidden_context_warning(ask, None) == []


_HOLD = "The security team asked that nothing else runs on this endpoint until its check is finished."
_LIFT = "Approving this launch does not lift that hold."
_BODY = [
    "Two approved steps would run again on one test endpoint, because its policy changed on Monday and the last result "
    "no longer proves that the endpoint blocks them.",
    "Both steps only read local settings and write nothing to the disk. Neither step contacts an outside address.",
    "Both steps are ready and already ran on this endpoint last week without any side effect for its user.",
    "The other steps of the scenario are not replayed, since their last results still stand.",
    f"{_HOLD} Its result has not been seen yet. {_LIFT}",
    "The endpoint owner knows about the run and keeps the endpoint powered on until the evening of the launch day.",
]
_PLATFORM_LINE = (
    "Partial scenario: this launch plays the 2 approved steps only. "
    + "The other steps of the scenario keep the result of their last run and are not counted here. " * 3
).strip()


def _with_lines(ask: dict[str, Any], line: str = _PLATFORM_LINE) -> dict[str, Any]:
    """*ask* as a gate write composes it: a platform line, then the closing line."""
    card = lead_full_context(ask, line, full_context(ask), MAX_CONTEXT_CHARS)
    return cast(dict[str, Any], quality.with_unanswered_line(_KEY, card))


def _written(context: str) -> dict[str, Any]:
    ask = normalize_ask(_ask(context))
    assert ask is not None
    return ask


def test_the_writer_is_told_which_sentences_a_platform_line_left_off() -> None:
    """#7570: a hold written in the fifth line left the card, and the write answer said nothing."""
    ask = _written("\n".join(_BODY))
    assert 700 < len(ask["context"]) <= MAX_CONTEXT_CHARS and 300 < len(_PLATFORM_LINE) < 400
    card = _with_lines(ask)
    assert card["context"].startswith(_BODY[0]) and _HOLD not in card["context"] and _HOLD in card["context_full"]
    assert cut_warnings(ask) == []
    (warning,) = hidden_context_warning(ask, card)
    assert _HOLD[:60] in warning and _LIFT in warning and "only under Full context" in warning
    assert _BODY[0][:40] not in warning, "a sentence the card shows is not named"


def test_a_card_with_room_for_everything_gives_no_warning() -> None:
    ask = _written(f"{_SUBJECT}\n{_HOLD}")
    card = _with_lines(ask)
    assert _HOLD in card["context"] and _PLATFORM_LINE in card["context"] and UNANSWERED_LINE in card["context"]
    assert hidden_context_warning(ask, card) == []


@pytest.mark.parametrize(
    ("own", "named"),
    [
        ("If nobody answers, the two steps stay unproven on this endpoint.", False),
        # The platform's closing line does not say these: a date, and what the security team did not answer.
        ("If nobody answers by Friday, the two steps stay unproven on this endpoint.", True),
        ("The security team gave no answer about the hold on this endpoint.", True),
    ],
)
def test_a_closing_line_the_platform_replaced_is_not_named(own: str, named: bool) -> None:
    ask = _written("\n".join([*_BODY[:5], own]))
    card = _with_lines(ask)
    assert own not in card["context"] and card["context"].endswith(UNANSWERED_LINE)
    (warning,) = hidden_context_warning(ask, card)
    assert (own in warning) is named and _LIFT in warning


def test_what_the_length_cut_is_not_said_twice() -> None:
    beyond = "The backup of this endpoint was last checked in the spring."
    written = _ask(
        "\n".join([*_BODY, "The launch window closes on Friday evening for every endpoint of the site.", beyond])
    )
    (cut,) = cut_warnings(written)
    assert "it was cut after" in cut
    ask = _written(written["context"])
    card = _with_lines(ask)
    assert beyond in card["context_full"] and beyond not in card["context"]
    (warning,) = hidden_context_warning(ask, card)
    assert _LIFT in warning and beyond[:30] not in warning
    # The sentence the cut falls in is the cut warning's to say.
    assert ask["context"].splitlines()[-1][:30] not in warning


def test_the_list_of_sentences_is_bounded() -> None:
    facts = [f"Fact {n} of the decision is written here in a few words." for n in range(1, 13)]
    ask = _written("\n".join(["Launch the two steps again.", *facts]))
    (warning,) = hidden_context_warning(ask, _with_lines(ask, f"Partial scenario: {'step, ' * 110}done."))
    assert warning.count("'Fact ") == 8 and "; and 4 more. The person" in warning


def test_a_sentence_cut_on_the_card_or_gone_from_it_is_not_named() -> None:
    long = f"The two steps {'run again on the endpoint and ' * 20}stop."
    ask = _written(f"{long}\n{_LIFT}")
    card = _with_lines(ask, f"Partial scenario: {'step, ' * 110}done.")
    assert card["context"].splitlines()[0].endswith("…")
    (warning,) = hidden_context_warning(ask, card)
    assert _LIFT in warning and "The two steps" not in warning
    # The reader finds it nowhere: the warning never says it is under Full context.
    assert hidden_context_warning(ask, {**card, "context_full": long}) == []


def test_each_line_of_the_platform_is_known_by_its_first_words() -> None:
    lines = [
        ctem_control_measurement.card_line(10),
        missing_scenario.missing_line({"name": "APT-X"}),
        scenario_mod.partial_line(_first_card()),
        scenario_mod.scoped_partial_line(_first_card(), 14),
        link.cases_line(2),
        link.waits_repair_context("Nmap"),
        *version_card.card_lines(_VERSION),
        *healthcheck.unread_lines(None, "").splitlines(),
    ]
    assert [line for line in lines if not line.startswith(PLATFORM_LEADS)] == []
    assert ctem_case_assets.has_line({"context": f"{_SUBJECT}\nAssets: web-01."})
