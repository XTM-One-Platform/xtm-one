# SPDX-License-Identifier: Apache-2.0

"""A CTEM case note keeps dotted hostnames whole in its prose (#4632).

The gate-key token of :func:`ctem_case_audit.readable_note` (#4375) matched any
dotted ``ctem.*`` word and backtracked to a prefix when a ``:``, ``/`` or ``-``
followed, so ``ctem.octi.filigran.io:443`` read ``[1].io:443`` with a truncated
host on the References line. Only a gate of the catalog, or a dotted word named
as a gate or key, moves now; a hostname and its short form stay, as URLs do.
"""

from __future__ import annotations

import pytest

from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS
from app.services.ctem.cases import case_audit as audit


@pytest.mark.parametrize(
    "text",
    [
        "Action 2, ctem.ocrq.filigran.io and ctem.octi.filigran.io: both up.",
        "Hosts ctem.octi.filigran.io/api and ctem.ocrq.filigran.io:443 checked.",
        "Short forms ctem.ocrq and ctem.octi resolve.",
        "Host ctem.octi.filigran.io-staging and ctem.a.b.c.d.e.f answered.",
    ],
)
def test_a_hostname_or_its_short_form_stays_whole_in_the_prose(text: str) -> None:
    assert audit.readable_note(text) == text


def test_a_gate_key_of_the_catalog_still_moves() -> None:
    note = audit.readable_note("Gate ctem.remediation.decision answered.")
    assert note.splitlines()[0] == "Gate [1] answered."
    assert note.endswith("References: [1] Gate ctem.remediation.decision")


@pytest.mark.parametrize("key", CTEM_GATE_KEYS)
def test_every_gate_of_the_catalog_moves_even_unnamed(key: str) -> None:
    note = audit.readable_note(f"Waiting on {key} now.")
    assert key not in note.splitlines()[0]
    assert note.endswith(f"References: [1] {key}")


def test_a_dotted_word_named_as_a_gate_or_backticked_moves() -> None:
    note = audit.readable_note("Checked key ctem.custom.step and `ctem.other.step` today.")
    assert note.splitlines()[0] == "Checked key [1] and [2] today."
    assert note.endswith("References: [1] key ctem.custom.step; [2] ctem.other.step")


def test_an_fqdn_and_its_shorter_dotted_prefix_both_stay_whole() -> None:
    text = "ctem.octi.filigran.io answers; ctem.octi.filigran is the internal name, ctem.octi the alias."
    assert audit.readable_note(text) == text


def test_a_host_already_listed_gets_no_truncated_second_entry() -> None:
    text = "Host ctem.octi.filigran.io:443 is up again.\n\nReferences: [1] ctem.octi.filigran.io"
    note = audit.readable_note(text)
    assert note == text
    assert note.count(audit.REFERENCES_HEAD) == 1
    assert "ctem.octi.filigran;" not in note


def test_a_gate_key_never_backtracks_inside_a_longer_dotted_word() -> None:
    text = "See ctem.remediation.decision.v2 for the draft."
    assert audit.readable_note(text) == text
