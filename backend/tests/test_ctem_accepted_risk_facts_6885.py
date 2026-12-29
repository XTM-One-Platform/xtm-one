# SPDX-License-Identifier: Apache-2.0

"""#6885: the figures an accepted risk was accepted with, and those nobody can date."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.risks import accepted_risk_facts as figures
from app.services.ctem.risks.accepted_risk_facts import LATER_FACTS, Said
from app.services.ctem.risks.accepted_risk_fill import merged_all_newer

NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


def _facts(cvss: float | None = None, *, kev: bool = False, source: str = "one") -> dict[str, Any]:
    named = source if cvss is not None else ""
    return {"kev": kev, "pir": False, "cvss": cvss, "epss": None, "cvss_source": named, "epss_source": ""}


def test_no_signal_leaves_the_flags_unread() -> None:
    facts, doubt = figures.baseline([])
    assert doubt is None and "kev" not in facts and "pir" not in facts
    assert set(figures.missing(facts)) == set(figures.FIGURES)


def test_what_was_said_at_the_acceptance_wins_over_what_is_said_now() -> None:
    facts, doubt = figures.baseline([Said(_facts(9.8, kev=True), _facts(7.8), "flaw")])
    assert (facts["kev"], facts["cvss"], doubt) == (False, 7.8, None)


def test_a_figure_that_cannot_be_dated_is_recorded_with_a_doubt() -> None:
    facts, doubt = figures.baseline([Said(_facts(9.8, kev=True), label="flaw")])
    assert (facts["kev"], facts["cvss"]) == (True, 9.8)
    assert doubt == {"code": LATER_FACTS, "facts": {"kev": True, "cvss": 9.8}, "signals": ["flaw"]}
    assert figures.doubt_text(doubt).endswith("known exploited, CVSS 9.8.")


def test_a_figure_another_signal_dates_is_no_doubt() -> None:
    said = [Said(_facts(7.8), _facts(7.8)), Said(_facts(8.0), label="again")]
    assert figures.baseline(said)[1] is None


def test_completing_keeps_every_figure_known_and_reads_none_as_missing() -> None:
    stored = {"kev": False, "pir": False, "cvss": None, "epss": 0.1}
    names = figures.missing(stored)
    read, _ = figures.baseline([Said({**_facts(7.8, kev=True), "epss": 0.9, "epss_source": "one"})], names)
    facts = figures.completed(stored, read, names)
    assert names == ("cvss",)
    assert (facts["kev"], facts["cvss"], facts["epss"]) == (False, 7.8, 0.1)
    assert facts["by_source"] == {"cvss": {"one": 7.8}}


def test_one_doubt_of_the_kind_and_the_others_are_kept() -> None:
    first = {"code": LATER_FACTS, "facts": {"kev": True}, "signals": ["a"]}
    second = {"code": LATER_FACTS, "facts": {"cvss": 9.8}, "signals": ["b", "a"]}
    other = {"code": "device_count", "said": 2, "held": 1}
    assert figures.with_doubt([first, other], None) == [first, other]
    joined = {"code": LATER_FACTS, "facts": {"kev": True, "cvss": 9.8}, "signals": ["a", "b"]}
    assert figures.with_doubt([first, other], second) == [other, joined]


@pytest.mark.parametrize(
    ("events", "newer"),
    [
        ([("created", -9), ("created", 1), ("merge", 2)], True),
        ([("created", -9), ("created", 1), ("created", 1), ("merge", 2), ("merge", 3)], True),
        ([("created", -9), ("created", -8), ("merge", -7), ("created", 1), ("merge", 2)], True),
        ([("created", -9), ("created", -8), ("merge", 2)], False),
        ([("created", -9), ("merge", 2)], False),
        ([("created", -9), ("created", -8), ("created", 1), ("merge", 1), ("merge", 2)], False),
        ([("created", -9)], False),
    ],
    ids=[
        "newer",
        "absorbed a newer one",
        "merged before too",
        "older",
        "no created event",
        "absorbed an older one",
        "none",
    ],
)
def test_whether_every_case_merged_since_is_newer(events: list[tuple[str, int]], newer: bool) -> None:
    rows = [SimpleNamespace(kind=kind, at=NOW + timedelta(days=days)) for kind, days in events]
    assert merged_all_newer(rows, NOW) is newer
